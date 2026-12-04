"""Tests for the Check Lab Against Intent Job, with the demo lab, the recorded ceos output, and a scripted model."""

import importlib
import importlib.util
import tempfile
import unittest
from unittest import mock

from celery.exceptions import SoftTimeLimitExceeded
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from nautobot.apps.choices import JobResultStatusChoices, LogLevelChoices
from nautobot.apps.jobs import get_job
from nautobot.apps.testing import TransactionTestCase, create_job_result_and_run_job
from nautobot.dcim.models import Device, Interface
from nautobot.extras.models import GitRepository, Status
from nautobot.ipam.models import Namespace

from containerlab_orchestrator import lab_check
from containerlab_orchestrator.ai_integration import AI_MODELS_APP
from containerlab_orchestrator.build import build_lab
from containerlab_orchestrator.choices import LabStatusChoices
from containerlab_orchestrator.clab_client import ClabApiClient, ClabApiError
from containerlab_orchestrator.constants import AI_TOOL_READ_TIMEOUT, APP_NAME, HOST_TIMEOUT_MESSAGE
from containerlab_orchestrator.inspection import Found, InspectRead
from containerlab_orchestrator.jobs import NO_CHANGE_MESSAGE
from containerlab_orchestrator.management.commands import generate_containerlab_orchestrator_test_data as demo
from containerlab_orchestrator.models import Lab, LabNode
from containerlab_orchestrator.show_commands import DEFAULT_COMMANDS, EXEC_RESULT_MESSAGE, exec_command_line
from containerlab_orchestrator.tests import test_ai_planner
from containerlab_orchestrator.tests.fixtures import create_lab_statuses, grant_permission
from containerlab_orchestrator.tests.test_ai_planner import scripted_chat_model, tool_call
from containerlab_orchestrator.tests.test_ai_tools import exec_response
from containerlab_orchestrator.tests.test_app_config import DEFAULT_SETTINGS
from containerlab_orchestrator.tests.test_check_rules import recorded
from containerlab_orchestrator.tests.test_generate_test_data import write_backups

AI_CHECKER_MODULE = "containerlab_orchestrator.ai_checker"
RECORDED_NODES = ("dc1-leaf1", "dc1-spine1")
"""The demo nodes with recorded ceos output. The tests run only these two nodes."""

COMMANDS = {exec_command_line("ceos", command): command for command in DEFAULT_COMMANDS["ceos"]}
"""The default ceos command of each exec command line."""

LEAF1_LLDP_ROW = 4
"""The row of the dc1-leaf1 LLDP failure after the cable delete: four skipped Linux hosts come first."""


def recorded_exec(name, node, command_line):
    """Return the exec response of clab-api-server with the recorded stdout of the command on the node."""
    return exec_response(f"clab-{name}-{node}", stdout=recorded(node, COMMANDS[command_line]))


def checker_user(username, skip=(), device_constraints=None):
    """Return a new user with the permissions of the Job, except the lab actions or the targets in `skip`."""
    user = get_user_model().objects.create_user(username=username)
    for action in ("view", "change"):
        if action not in skip:
            grant_permission(user, Lab, action)
    grant_permission(user, Device, "view", device_constraints)
    grant_permission(user, LabNode, "view")
    if "agent" not in skip:
        grant_permission(user, apps.get_model(AI_MODELS_APP, "AIAgent"), "view")
    return user


@unittest.skipUnless(
    apps.is_installed(AI_MODELS_APP) and importlib.util.find_spec("langchain") is not None,
    "The checker needs the ai-agents extra.",
)
class CheckLabAgainstIntentTestCase(TransactionTestCase):  # pylint: disable=too-many-public-methods
    """Run the Job on the demo lab, Deployed, with dc1-leaf1 and dc1-spine1 running. The agent runs tools on threads."""

    @classmethod
    def setUpClass(cls):
        """Skip when the app did not register the Job, then import the checker."""
        if get_job(f"{AI_CHECKER_MODULE}.CheckLabAgainstIntent") is None:
            raise unittest.SkipTest("The Job is registered only when enable_ai_integration is True.")
        super().setUpClass()
        cls.checker = importlib.import_module(AI_CHECKER_MODULE)

    def setUp(self):
        """Make the demo lab, build it, set it Deployed, and patch the container list and the exec call."""
        super().setUp()
        create_lab_statuses()
        Namespace.objects.get_or_create(name=demo.NAMESPACE_NAME)
        git_root = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(git_root.cleanup)
        with override_settings(GIT_ROOT=git_root.name), mock.patch.object(GitRepository, "sync"):
            with mock.patch.object(demo, "ensure_git_repository", side_effect=write_backups):
                call_command("generate_containerlab_orchestrator_test_data", stdout=mock.Mock())
        self.lab = build_lab(Lab.objects.get(name=demo.LAB_NAME)).lab
        deployed = Status.objects.get_for_model(Lab).get(name=LabStatusChoices.DEPLOYED)
        Lab.objects.filter(pk=self.lab.pk).update(status=deployed)
        self.agent = test_ai_planner.AIPlannerTestCase.create_agent("Lab checker")
        self.user = checker_user("checker")
        containers = [{"nodeName": node, "state": "running"} for node in RECORDED_NODES]
        self.enterContext(
            mock.patch.object(lab_check, "read_containers", return_value=InspectRead(containers, Found.LISTED, []))
        )
        self.exec = self.enterContext(mock.patch.object(ClabApiClient, "exec", side_effect=recorded_exec))
        self.chat_model_for = None

    def run_job(self, messages=None, user=None):
        """Run the Job on the demo lab with a chat model that answers with the messages, and return the Job Result."""
        model = scripted_chat_model(messages or ["Done."])
        with mock.patch(f"{AI_MODELS_APP}.services.agents.chat_model_for", return_value=model) as chat_model_for:
            job_result = create_job_result_and_run_job(
                AI_CHECKER_MODULE,
                "CheckLabAgainstIntent",
                username=(user or self.user).username,
                lab=self.lab.pk,
                agent=self.agent.pk,
            )
        self.chat_model_for = chat_model_for
        return job_result

    @staticmethod
    def logs(job_result, level):
        """Return the messages of the Job log entries at the level."""
        return list(job_result.job_log_entries.filter(log_level=level).values_list("message", flat=True))

    def last_check(self):
        """Return the stored report of the demo lab."""
        return Lab.objects.get(pk=self.lab.pk).last_check

    def delete_leaf1_uplink(self):
        """Delete the cable from dc1-spine1 Ethernet1 to dc1-leaf1 Ethernet49, as example E2 does."""
        Interface.objects.get(device__name="dc1-spine1", name="Ethernet1").cable.delete()

    def assert_refused(self, job_result, message):
        """Check that the Job failed with the message before an exec call and a model call, and wrote no report."""
        self.assertJobResultStatus(job_result, JobResultStatusChoices.STATUS_FAILURE)
        self.assertIn(message, self.logs(job_result, LogLevelChoices.LOG_FAILURE))
        self.exec.assert_not_called()
        self.chat_model_for.assert_not_called()
        self.assertEqual(self.last_check(), {})

    def test_job_writes_a_pass_report_and_runs_no_agent_for_a_clean_lab(self):
        job_result = self.run_job()
        self.assertJobResultStatus(job_result)
        report = self.last_check()
        self.assertEqual(report["result"], lab_check.PASS)
        self.assertEqual(report["job_result_id"], str(job_result.pk))
        self.assertEqual(report["agent"], "Lab checker")
        self.assertEqual(report["counts"], {"pass": 15, "fail": 0, "skipped": 8, "error": 0})
        self.assertIn(
            "Node dc1-host1 has kind linux, which has no allowed show commands.",
            [row["reason"] for row in report["checks"]],
        )
        self.assertEqual(self.exec.call_count, 8)
        self.chat_model_for.assert_not_called()
        self.assertIn(
            self.checker.CHECKED_MESSAGE.format(lab=self.lab, result="pass", **report["counts"]),
            self.logs(job_result, LogLevelChoices.LOG_SUCCESS),
        )

    def test_job_writes_a_fail_report_with_agent_explanations(self):
        self.delete_leaf1_uplink()
        explanations = [{"row": LEAF1_LLDP_ROW, "text": "The cable is missing in Nautobot."}]
        show = tool_call("run_show_command", {"node": "dc1-leaf1", "command": "show lldp neighbors | json"})
        submit = tool_call("submit_explanations", {"explanations": explanations})
        job_result = self.run_job([show, submit, "Done."])
        self.assertJobResultStatus(job_result)
        report = self.last_check()
        self.assertEqual(report["result"], lab_check.FAIL)
        failed = [
            (row["node"], row["subject"], row.get("explanation")) for row in report["checks"] if row["result"] == "fail"
        ]
        self.assertEqual(
            failed,
            [("dc1-leaf1", "Ethernet49", "The cable is missing in Nautobot."), ("dc1-spine1", "Ethernet1", None)],
        )
        self.assertEqual(report["checks"][LEAF1_LLDP_ROW]["subject"], "Ethernet49")
        infos = self.logs(job_result, LogLevelChoices.LOG_INFO)
        self.assertIn(
            self.checker.AGENT_EXEC_MESSAGE.format(command="show lldp neighbors | json", node="dc1-leaf1", code=0),
            infos,
        )
        self.assertTrue(any(line.startswith("The last answer of the agent:") for line in infos))

    def test_job_skips_a_node_whose_device_the_user_cannot_view(self):
        visible = list(Device.objects.exclude(name="dc1-spine1").values_list("name", flat=True))
        user = checker_user("restricted", device_constraints={"name__in": visible})
        job_result = self.run_job(user=user)
        self.assertJobResultStatus(job_result)
        rows = [row for row in self.last_check()["checks"] if row["node"] == "dc1-spine1"]
        self.assertEqual(
            rows,
            [
                {
                    "node": "dc1-spine1",
                    "check": "",
                    "subject": "dc1-spine1",
                    "result": lab_check.SKIPPED,
                    "reason": lab_check.HIDDEN_DEVICE_MESSAGE.format(node="dc1-spine1"),
                    "command": "",
                    "return_code": None,
                }
            ],
        )
        self.assertEqual({call.args[1] for call in self.exec.call_args_list}, {"dc1-leaf1"})

    def test_job_writes_an_incomplete_report_when_no_node_is_checkable(self):
        lab_check.read_containers.return_value = InspectRead([], Found.NONE_LEFT, [])
        job_result = self.run_job()
        self.assertJobResultStatus(job_result)
        report = self.last_check()
        self.assertEqual((report["result"], report["counts"]["skipped"]), (lab_check.INCOMPLETE, 10))
        self.exec.assert_not_called()
        self.chat_model_for.assert_not_called()

    def test_job_writes_the_report_with_no_explanations_when_the_agent_fails(self):
        self.delete_leaf1_uplink()
        failing = mock.Mock(**{"invoke.side_effect": ValueError("model down")})
        blank = tool_call("submit_explanations", {"explanations": [{"row": LEAF1_LLDP_ROW, "text": " "}]})
        no_langchain = ImproperlyConfigured("LangChain is not installed.")
        cases = (
            ("build_agent", {"return_value": failing}, None, "The agent run failed: ValueError: model down."),
            ("build_agent", {"side_effect": self.checker.AgentBuildError("No model.")}, None, "No model."),
            ("require_langchain", {"side_effect": no_langchain}, None, "LangChain is not installed."),
            ("build_agent", {"wraps": self.checker.build_agent}, ["Done."], self.checker.NOT_SUBMITTED_REASON),
            ("build_agent", {"wraps": self.checker.build_agent}, [blank, "Done."], self.checker.NOT_SUBMITTED_REASON),
        )
        for target, patch_arguments, messages, reason in cases:
            with self.subTest(reason=reason), mock.patch.object(self.checker, target, **patch_arguments):
                job_result = self.run_job(messages)
                self.assertJobResultStatus(job_result)
                self.assertIn(
                    self.checker.NO_EXPLANATION_MESSAGE.format(reason=reason.rstrip(".")),
                    self.logs(job_result, LogLevelChoices.LOG_WARNING),
                )
                report = self.last_check()
                self.assertEqual(report["result"], lab_check.FAIL)
                self.assertFalse(any("explanation" in row for row in report["checks"]))

    def test_job_runs_no_agent_when_the_intent_is_too_large(self):
        self.delete_leaf1_uplink()
        with mock.patch.object(self.checker, "intent_text", return_value=("{}", True)):
            job_result = self.run_job()
        self.assertJobResultStatus(job_result)
        too_large = self.checker.INTENT_TOO_LARGE_MESSAGE.format(lab=self.lab)
        self.assertIn(too_large, self.logs(job_result, LogLevelChoices.LOG_WARNING))
        self.assertEqual(self.last_check()["result"], lab_check.FAIL)
        self.chat_model_for.assert_not_called()

    def test_job_gives_error_rows_for_a_host_error_and_an_unusable_result_and_explains_them(self):
        def exec_with_errors(name, node, command_line):
            if node == "dc1-leaf1" and COMMANDS[command_line] == "show lldp neighbors | json":
                raise ClabApiError("Host demo-clab: the exec failed.")
            if node == "dc1-spine1" and COMMANDS[command_line] == "show ip bgp summary | json":
                return {}
            return recorded_exec(name, node, command_line)

        self.exec.side_effect = exec_with_errors
        submit = tool_call("submit_explanations", {"explanations": [{"row": LEAF1_LLDP_ROW, "text": "Host error."}]})
        job_result = self.run_job([submit, "Done."])
        self.assertJobResultStatus(job_result)
        report = self.last_check()
        errors = [(row["node"], row["check"], row["reason"]) for row in report["checks"] if row["result"] == "error"]
        self.assertEqual(
            errors,
            [
                ("dc1-leaf1", "lldp", "Host demo-clab: the exec failed."),
                ("dc1-spine1", "bgp", EXEC_RESULT_MESSAGE.format(node="dc1-spine1")),
            ],
        )
        self.assertEqual(
            (report["result"], report["checks"][LEAF1_LLDP_ROW]["explanation"]), ("incomplete", "Host error.")
        )
        self.chat_model_for.assert_called_once()

    def test_job_skips_the_rest_of_a_node_after_a_host_timeout(self):
        def exec_with_timeout(name, node, command_line):
            if node == "dc1-leaf1":
                raise ClabApiError("no response. The lab state is unknown. Run Inspect.", timed_out=True)
            return recorded_exec(name, node, command_line)

        self.exec.side_effect = exec_with_timeout
        with mock.patch.object(self.checker, "ClabApiClient", wraps=ClabApiClient) as client_class:
            job_result = self.run_job()
        self.assertJobResultStatus(job_result)
        client_class.assert_called_once_with(self.lab.host, read_timeout=AI_TOOL_READ_TIMEOUT)
        self.assertEqual([call.args[1] for call in self.exec.call_args_list].count("dc1-leaf1"), 1)
        errors = {
            (row["check"], row["reason"])
            for row in self.last_check()["checks"]
            if row["node"] == "dc1-leaf1" and row["result"] == lab_check.ERROR
        }
        timeout_text = HOST_TIMEOUT_MESSAGE.format(host=self.lab.host.name)
        self.assertEqual(errors, {(check, timeout_text) for check in lab_check.CHECKS})

    def test_job_fails_with_no_report_when_the_show_commands_reach_the_time_limit(self):
        self.exec.side_effect = SoftTimeLimitExceeded()
        job_result = self.run_job()
        self.assertJobResultStatus(job_result, JobResultStatusChoices.STATUS_FAILURE)
        self.assertIn(
            f"The show commands of lab {self.lab} did not finish in 900 seconds. The Job wrote no report.",
            self.logs(job_result, LogLevelChoices.LOG_FAILURE),
        )
        self.assertEqual(self.last_check(), {})
        self.chat_model_for.assert_not_called()

    def test_job_refuses_access_status_hidden_agent_bindings_subagents_budget_and_node_limit_before_an_exec_call(self):
        models = {name: apps.get_model(AI_MODELS_APP, name) for name in ("AIAgentSubagent", "AIUsageBudget")}
        no_change = NO_CHANGE_MESSAGE.format(lab=self.lab, verb="check")
        self.assert_refused(self.run_job(user=checker_user("viewer", skip=["change"])), no_change)
        self.assert_refused(
            self.run_job(user=checker_user("no-agent", skip=["agent"])), self.checker.HIDDEN_AGENT_MESSAGE
        )
        test_ai_planner.AIPlannerTestCase.bind_tool(
            self.agent, "clab_list_host_images", kind="registered", module="x", writable=False
        )
        allowed = ", ".join(sorted(self.checker.CHECKER_TOOLS))
        refused = self.checker.ai_agent_run.REFUSED_BINDINGS_MESSAGE.format(
            agent=self.agent, names="clab_list_host_images", allowed=allowed
        )
        self.assert_refused(self.run_job(), refused)
        apps.get_model(AI_MODELS_APP, "AIAgentTool").objects.all().delete()
        subagent = models["AIAgentSubagent"].objects.create(
            parent=self.agent, subagent=test_ai_planner.AIPlannerTestCase.create_agent("Helper")
        )
        self.assert_refused(self.run_job(), self.checker.ai_agent_run.SUBAGENTS_MESSAGE.format(agent=self.agent))
        subagent.delete()
        grant_permission(self.user, models["AIUsageBudget"], "view")
        budget = models["AIUsageBudget"].objects.create(name="Spent", period="day", token_limit=0, agent=self.agent)
        self.assert_refused(self.run_job(), self.checker.ai_agent_run.BUDGET_MESSAGE.format(budgets="Spent"))
        budget.delete()
        with override_settings(PLUGINS_CONFIG={APP_NAME: {**DEFAULT_SETTINGS, "max_check_nodes": 1}}):
            self.assert_refused(self.run_job(), lab_check.TOO_MANY_NODES_MESSAGE.format(lab=self.lab, count=2, limit=1))
        built = Status.objects.get_for_model(Lab).get(name=LabStatusChoices.BUILT)
        Lab.objects.filter(pk=self.lab.pk).update(status=built)
        self.assert_refused(
            self.run_job(), lab_check.NOT_DEPLOYED_MESSAGE.format(lab=self.lab.name, status=LabStatusChoices.BUILT)
        )

    def test_job_writes_no_report_when_the_lab_changes_during_the_run(self):
        def exec_then_change(*arguments):
            Lab.objects.filter(pk=self.lab.pk).update(last_updated=timezone.now())
            return recorded_exec(*arguments)

        self.exec.side_effect = exec_then_change
        job_result = self.run_job()
        self.assertJobResultStatus(job_result, JobResultStatusChoices.STATUS_FAILURE)
        self.assertIn(
            lab_check.CHECK_CHANGED_MESSAGE.format(lab=self.lab), self.logs(job_result, LogLevelChoices.LOG_FAILURE)
        )
        self.assertEqual(self.last_check(), {})

    def test_job_agent_phase_writes_one_thread_and_one_usage_record_for_each_model_call(self):
        self.delete_leaf1_uplink()
        submit = tool_call("submit_explanations", {"explanations": [{"row": LEAF1_LLDP_ROW, "text": "No cable."}]})
        self.assertJobResultStatus(self.run_job([submit, "Done."]))
        thread = apps.get_model(AI_MODELS_APP, "AIAgentThread").objects.get(agent=self.agent)
        records = apps.get_model(AI_MODELS_APP, "AIUsageRecord").objects.filter(agent=self.agent)
        self.assertEqual(list(records.values_list("thread", flat=True)), [thread.pk, thread.pk])

    def test_job_time_limit_text_gives_the_seconds_that_are_left_for_the_agent(self):
        self.assertEqual((self.checker.SOFT_TIME_LIMIT, self.checker.CheckLabAgainstIntent.Meta.time_limit), (900, 960))
        self.delete_leaf1_uplink()
        timed_out = mock.Mock(**{"invoke.side_effect": SoftTimeLimitExceeded()})
        clock = mock.Mock(**{"monotonic.side_effect": [1000.0, 1300.5]})
        with mock.patch.object(self.checker, "build_agent", return_value=timed_out):
            with mock.patch.object(self.checker, "time", clock):
                job_result = self.run_job()
        self.assertIn(
            "The agent gave no explanation: The agent did not finish in 600 seconds.",
            self.logs(job_result, LogLevelChoices.LOG_WARNING),
        )

    def test_job_runs_no_agent_when_the_failed_rows_are_too_large(self):
        self.delete_leaf1_uplink()
        with mock.patch.object(self.checker, "TEXT_LIMIT", 100):
            job_result = self.run_job()
        self.assertJobResultStatus(job_result)
        too_large = f"The failed rows of lab {self.lab} are too large for the agent. The report has no explanations."
        self.assertIn(too_large, self.logs(job_result, LogLevelChoices.LOG_WARNING))
        self.assertEqual(self.last_check()["result"], lab_check.FAIL)
        self.chat_model_for.assert_not_called()
