"""The Check Lab Against Intent Job: fixed rules check a deployed lab, and an AI agent explains each failure."""

import json
import time

from celery.exceptions import SoftTimeLimitExceeded
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.utils import timezone
from nautobot.apps.jobs import Job, ObjectVar, register_jobs
from nautobot_ai_models.models import AIAgent
from nautobot_ai_models.services.agents import AgentBuildError, build_agent, require_langchain

from containerlab_orchestrator import ai_agent_run, inspection
from containerlab_orchestrator.check_agent_tools import ExecLog, explanations_tool, intent_tool, lab_exec_tool
from containerlab_orchestrator.check_rules import CHECK_COMMANDS, linked_ports, node_rows
from containerlab_orchestrator.choices import LabStatusChoices
from containerlab_orchestrator.clab_client import ClabApiClient, ClabApiError
from containerlab_orchestrator.constants import AI_TOOL_READ_TIMEOUT, HOST_TIMEOUT_MESSAGE, TEXT_LIMIT
from containerlab_orchestrator.jobs import error_lines, fail_access
from containerlab_orchestrator.lab_check import (
    ERROR,
    FAIL,
    NOT_DEPLOYED_MESSAGE,
    check_node_limit,
    checkable_nodes,
    intent_text,
    lab_intent,
    live_states,
    report,
    write_check_report,
)
from containerlab_orchestrator.models import Lab
from containerlab_orchestrator.show_commands import KIND_GROUPS, exec_command_line, exec_result

name = "Containerlab Orchestrator"  # pylint: disable=invalid-name

CHECKER_TOOLS = frozenset({"clab_list_labs", "clab_get_lab_topology", "clab_get_lab_inspect"})
"""The registered tools that the checker agent may bind. The Job gives it its own show command tool."""

SOFT_TIME_LIMIT = 900
"""The seconds that the Job can take before Celery stops it."""

HIDDEN_AGENT_MESSAGE = "You cannot view the agent that you selected."
"""The failure for an agent that the user cannot view."""

CHECK_FIRST_MESSAGE = (
    "Lab {lab} failed some checks against Nautobot. Fixed rules made the rows below, and you cannot change a result.\n"
    "For each row with result fail or error, find the cause. Use nautobot_intent and run_show_command. "
    "Then call submit_explanations with one short text for each row.\n"
    "Rows:\n{rows}"
)
"""The first message to the agent. It gives the failed and error rows with their row numbers."""

NO_EXPLANATION_MESSAGE = "The agent gave no explanation: {reason}."
"""The warning for an agent phase that adds no explanation to the report."""

NOT_SUBMITTED_REASON = "it did not call submit_explanations with valid explanations"
"""The reason for an agent run that ended with no accepted explanations."""

INTENT_TOO_LARGE_MESSAGE = "The intent of lab {lab} is too large for the agent. The report has no explanations."
"""The warning for an intent that is too large to send to the agent."""

ROWS_TOO_LARGE_MESSAGE = "The failed rows of lab {lab} are too large for the agent. The report has no explanations."
"""The warning for failed rows that are too large to send to the agent."""

AGENT_EXEC_MESSAGE = "The agent ran {command} on node {node}: return code {code}."
"""The log line of each show command that the agent ran."""

CHECK_TIME_LIMIT_MESSAGE = (
    f"The show commands of lab {{lab}} did not finish in {SOFT_TIME_LIMIT} seconds. The Job wrote no report."
)
"""The failure for show commands that use all the time of the Job."""

CHECKED_MESSAGE = (
    "Checked lab {lab}: {result}. {pass} passed, {fail} failed, {skipped} skipped, {error} errors. "
    "Open the lab to see the report."
)
"""The success line of the Job. A fail or incomplete result is a success too, because the check ran."""


def _host_error_text(lab, error):
    """Return the error text of a failed exec call: the host timeout text, or the message of the error."""
    if error.timed_out and not error.connection_closed:
        return HOST_TIMEOUT_MESSAGE.format(host=lab.host.name)
    return error.message


def _outputs(client, lab, node):
    """Run each check command of the node kind, and return the ExecResult or the error text of each command.

    After a host timeout, the remaining commands of the node do not run and get the same error text.
    """
    commands = list(CHECK_COMMANDS[KIND_GROUPS[node.kind.lower()]].values())
    outputs = {}
    for position, command in enumerate(commands):
        try:
            response = client.exec(lab.name, node.node_name, exec_command_line(node.kind, command))
            outputs[command] = exec_result(response, node.node_name)
        except ClabApiError as error:
            outputs[command] = _host_error_text(lab, error)
            if error.timed_out:
                outputs.update(dict.fromkeys(commands[position + 1 :], outputs[command]))
                break
        except ValueError as error:
            outputs[command] = str(error)
    return outputs


def _check_rows(client, lab, user):
    """Run the show commands of each checkable node, and return the rows, the checkable count, and the intent.

    Returns:
        The rows in node order, the count of checkable nodes, and the intent.

    Raises:
        ValidationError: If the container list cannot be read, or the lab has more checkable nodes than the limit.
        ImproperlyConfigured: If a setting of the check is not valid.
    """
    states = live_states(client, lab)
    running_names = {node for node, state in states.items() if state == inspection.RUNNING}
    nodes, rows = checkable_nodes(lab, user, running_names)
    check_node_limit(lab, len(nodes))
    intent = lab_intent(lab, user, running_names)
    ports = linked_ports(lab.topology_yaml)
    for node in nodes:
        outputs = _outputs(client, lab, node)
        rows.extend(
            node_rows(node.node_name, node.kind, intent[node.node_name], outputs, ports.get(node.node_name, set()))
        )
    rows.sort(key=lambda row: row["node"])
    return rows, len(nodes), intent


def _failed_rows_text(rows):
    """Return each failed and error row as one line of JSON with its row index."""
    failed = (json.dumps({"row": index, **row}) for index, row in enumerate(rows) if row["result"] in (FAIL, ERROR))
    return "\n".join(failed)


def _seconds_left(started):
    """Return the seconds of the soft time limit that are left after the monotonic time `started`."""
    return max(0, SOFT_TIME_LIMIT - int(time.monotonic() - started))


class CheckLabAgainstIntent(Job):
    """Run show commands on each node of a deployed lab, compare them with Nautobot, and write a report to the lab."""

    lab = ObjectVar(
        model=Lab, query_params={"status": LabStatusChoices.DEPLOYED}, description="The deployed lab to check."
    )
    agent = ObjectVar(model=AIAgent, description="The agent that explains failed checks.")

    class Meta:  # pylint: disable=too-few-public-methods
        """Job metadata."""

        name = "Check Lab Against Intent"
        description = (
            "Run show commands on each node of a deployed lab, compare them with Nautobot, and write a pass or fail "
            "report to the lab. An AI agent explains each failure. The Job changes only the stored check report."
        )
        has_sensitive_variables = False
        soft_time_limit = SOFT_TIME_LIMIT
        time_limit = SOFT_TIME_LIMIT + 60

    def run(self, lab, agent):  # pylint: disable=arguments-differ
        """Check the user, the lab, and the agent, run the checks, let the agent explain failures, and write the report.

        Returns:
            The result and the row counts of the report, or None if the Job failed.
        """
        run_start = time.monotonic()
        if fail_access(self, lab, "check", owner_check=False):
            return None
        refusal = self._refusal(lab, agent)
        if refusal:
            self.fail(refusal, extra={"object": lab})
            return None
        started = lab.last_updated
        client = ClabApiClient(lab.host, read_timeout=AI_TOOL_READ_TIMEOUT)
        try:
            rows, checkable_count, intent = _check_rows(client, lab, self.user)
        except (ValidationError, ImproperlyConfigured) as error:
            return self._fail_lines(error, lab)
        except SoftTimeLimitExceeded:
            self.fail(CHECK_TIME_LIMIT_MESSAGE.format(lab=lab), extra={"object": lab})
            return None
        finally:
            client.close()
        if any(row["result"] in (FAIL, ERROR) for row in rows):
            for index, text in self._explanations(lab, agent, rows, intent, run_start).items():
                rows[index]["explanation"] = text
        check_report = report(rows, checkable_count, agent, str(self.job_result.pk), timezone.now())
        try:
            write_check_report(lab, check_report, started)
        except ValidationError as error:
            return self._fail_lines(error, lab)
        counts = check_report["counts"]
        self.logger.success(
            CHECKED_MESSAGE.format(lab=lab, result=check_report["result"], **counts), extra={"object": lab}
        )
        return {"result": check_report["result"], **counts}

    def _refusal(self, lab, agent):
        """Return the reason that the Job must not check the lab with the agent, or an empty string."""
        if lab.status.name != LabStatusChoices.DEPLOYED:
            return NOT_DEPLOYED_MESSAGE.format(lab=lab.name, status=lab.status.name)
        if not AIAgent.objects.restrict(self.user, "view").filter(pk=agent.pk).exists():
            return HIDDEN_AGENT_MESSAGE
        refused = ai_agent_run.refused_bindings(agent, CHECKER_TOOLS)
        if refused:
            allowed = ", ".join(sorted(CHECKER_TOOLS))
            return ai_agent_run.REFUSED_BINDINGS_MESSAGE.format(agent=agent, names=", ".join(refused), allowed=allowed)
        if ai_agent_run.has_subagents(agent):
            return ai_agent_run.SUBAGENTS_MESSAGE.format(agent=agent)
        return ai_agent_run.budget_refusal(agent, self.user)

    def _explanations(self, lab, agent, rows, intent, run_start):  # pylint: disable=too-many-arguments
        """Run the agent on the failed and error rows, and return its accepted explanations by row index.

        The Job drops a blank explanation. A run that cannot start, fails, or gives no explanation logs a warning.
        The agent gets the seconds of the time limit that the show commands did not use.
        """
        if intent_text(intent)[1]:
            too_large = INTENT_TOO_LARGE_MESSAGE.format(lab=lab)
            self.logger.warning(too_large)
            return {}
        failed_rows = _failed_rows_text(rows)
        if len(failed_rows) > TEXT_LIMIT:
            too_large = ROWS_TOO_LARGE_MESSAGE.format(lab=lab)
            self.logger.warning(too_large)
            return {}
        accepted, log = ai_agent_run.Accepted(), ExecLog()
        try:
            _, tool = require_langchain()
            tools = [
                lab_exec_tool(lab, self.user, log, tool),
                intent_tool(intent, tool),
                explanations_tool(rows, accepted, tool),
            ]
            built = build_agent(agent, extra_tools=tools, user=self.user)
        except (AgentBuildError, ImportError, ImproperlyConfigured) as error:
            return self._no_explanation(ai_agent_run.build_failure(error))
        run = ai_agent_run.invoke_agent(
            self, built, agent, CHECK_FIRST_MESSAGE.format(lab=lab, rows=failed_rows), _seconds_left(run_start)
        )
        self._log_exec_calls(log)
        if run.reason:
            return self._no_explanation(run.reason)
        return self._accepted_explanations(run, accepted)

    def _accepted_explanations(self, run, accepted):
        """Log the last answer of the agent, and return its accepted explanations that are not blank, by row index."""
        answer = ai_agent_run.code_block(run.answer["messages"][-1].text[: ai_agent_run.ANSWER_LIMIT])
        last_answer = ai_agent_run.LAST_ANSWER_MESSAGE.format(answer=answer)
        self.logger.info(last_answer)
        explained = {index: text for index, text in (accepted.value or {}).items() if text.strip()}
        return explained or self._no_explanation(NOT_SUBMITTED_REASON)

    def _log_exec_calls(self, log):
        """Log each show command that the agent ran, with its return code."""
        for node, command, code in log.entries:
            ran = AGENT_EXEC_MESSAGE.format(command=command, node=node, code=code)
            self.logger.info(ran)

    def _no_explanation(self, reason):
        """Log that the agent gave no explanation for the reason, and return no explanations."""
        warning = NO_EXPLANATION_MESSAGE.format(reason=reason.rstrip("."))
        self.logger.warning(warning)
        return {}

    def _fail_lines(self, error, lab):
        """Fail the Job with one log line for each message of the error, and return None."""
        for line in error_lines(error):
            self.fail(line, extra={"object": lab})


register_jobs(CheckLabAgainstIntent)
