"""The Plan Lab From Request Job, in which an AI agent plans a lab and the Job code writes it. Import no LangChain."""

import json
import re
import threading
import uuid

from celery.exceptions import SoftTimeLimitExceeded
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import connection, transaction
from django.utils import timezone
from nautobot.apps.jobs import Job, ObjectVar, TextVar, register_jobs
from nautobot.dcim.models import Device
from nautobot.extras.models import DynamicGroup
from nautobot_ai_models.choices import AIAgentThreadStatusChoices, AIToolKindChoices
from nautobot_ai_models.models import AIAgent, AIAgentThread, AIUsageBudget
from nautobot_ai_models.services import usage
from nautobot_ai_models.services.agents import (
    AgentBuildError,
    build_agent,
    fallback_models,
    named_bindings,
    require_langchain,
    run_config,
)
from nautobot_ai_models.services.usage import exceeded_budgets

from containerlab_orchestrator import ai_tools
from containerlab_orchestrator.build import _check_device_count, _device_limit, build_lab
from containerlab_orchestrator.jobs import error_lines, lab_access_message
from containerlab_orchestrator.mapper import unmapped_devices
from containerlab_orchestrator.models import ContainerlabHost, Lab
from containerlab_orchestrator.selection import select_devices, selected_devices
from containerlab_orchestrator.subnets import (
    NO_FREE_SUBNET_MESSAGE,
    free_mgmt_subnet,
    overlapping_lab_count,
    subnet_pool,
)
from containerlab_orchestrator.validators import subnet_node_room, validate_ipv4_network

name = "Containerlab Orchestrator"  # pylint: disable=invalid-name

PLANNER_TOOLS = frozenset(
    {
        "clab_find_devices",
        "clab_list_device_groups",
        "clab_free_mgmt_subnet",
        "clab_list_labs",
        "clab_get_lab_topology",
        "clab_get_lab_inspect",
        "clab_list_unmapped_devices",
    }
)
"""The read-only lab tools that the planner agent may call. clab_list_host_images calls the host, so it is not one."""

NO_SOURCE_MESSAGE = "Give a device filter, a Dynamic Group ID, or both."
"""The answer for a plan with no device filter and no Dynamic Group."""

NO_GROUP_MESSAGE = "No Dynamic Group with that ID that you can view."
"""The answer for a Dynamic Group ID that is not a UUID, does not exist, or that the user cannot view."""

OVERLAP_MESSAGE = "Subnet {subnet} overlaps {count} labs on host {host}."
"""The answer for a subnet that overlaps labs on the host. It names no lab."""

ROOM_MESSAGE = "Subnet {subnet} has room for {room} nodes. The plan selects {count} devices. Use a larger subnet."
"""The answer for a subnet with too few node addresses for the devices."""

ACCEPTED_MESSAGE = "Accepted: lab {name}, {count} devices, subnet {subnet}."
"""The answer for a plan that passes all checks."""


def _is_allowed(binding):
    """Return True if the binding is a registered lab tool of the allow-list."""
    tool = binding.ai_tool
    return (
        tool is not None
        and tool.job_id is None
        and tool.kind == AIToolKindChoices.REGISTERED
        and tool.module == ai_tools.__name__
        and tool.name in PLANNER_TOOLS
    )


def _refused_bindings(agent):
    """Return the sorted wire names of the available bindings of the agent that are not on the allow-list."""
    return sorted(wire_name for wire_name, binding in named_bindings(agent).items() if not _is_allowed(binding))


def _has_subagents(agent):
    """Return True if the agent has a subagent."""
    return agent.subagent_bindings.exists()


class AcceptedPlan:
    """The values of the last plan that submit_lab_plan accepted, shared safely between threads."""

    def __init__(self):
        """Start with no accepted plan."""
        self._lock = threading.Lock()
        self._values = None

    def accept(self, values):
        """Keep a copy of the values as the accepted plan."""
        with self._lock:
            self._values = dict(values)

    def clear(self):
        """Forget the accepted plan."""
        with self._lock:
            self._values = None

    @property
    def values(self):
        """Return a copy of the accepted values, or None."""
        with self._lock:
            return None if self._values is None else dict(self._values)


def _viewable_group(dynamic_group_id, user):
    """Return the Dynamic Group of the ID that the user can view.

    Raises:
        ValidationError: If the ID is not a UUID, or no such group that the user can view exists.
    """
    try:
        group_pk = uuid.UUID(str(dynamic_group_id))
    except ValueError as error:
        raise ValidationError(NO_GROUP_MESSAGE) from error
    group = DynamicGroup.objects.restrict(user, "view").filter(pk=group_pk).first()
    if group is None:
        raise ValidationError(NO_GROUP_MESSAGE)
    return group


def _checked_plan(host, user, lab_name, mgmt_subnet, device_filter, dynamic_group_id):  # pylint: disable=too-many-arguments
    """Return the values of a valid plan and no messages, or None and the messages. Write nothing.

    The device selection reads the cached members of the Dynamic Group. The build refreshes the cache later.
    """
    try:
        if not device_filter and not dynamic_group_id:
            raise ValidationError(NO_SOURCE_MESSAGE)
        device_filter = device_filter or {}
        group = _viewable_group(dynamic_group_id, user) if dynamic_group_id else None
        validate_ipv4_network(mgmt_subnet)
        overlap_count = overlapping_lab_count(host, mgmt_subnet)
        if overlap_count:
            raise ValidationError(OVERLAP_MESSAGE.format(subnet=mgmt_subnet, count=overlap_count, host=host))
        lab = Lab(host=host, name=lab_name, mgmt_subnet=mgmt_subnet, device_filter=device_filter, dynamic_group=group)
        lab.set_create_defaults(user)
        lab.full_clean()
        devices = list(
            selected_devices(device_filter, group, Device.objects.none(), lab_name, user, refresh_group=False)
        )
        _check_device_count(lab_name, devices, _device_limit())
        room = subnet_node_room(mgmt_subnet)
        if len(devices) > room:
            raise ValidationError(ROOM_MESSAGE.format(subnet=mgmt_subnet, room=room, count=len(devices)))
    except (ValidationError, ImproperlyConfigured) as error:
        return None, error_lines(error)
    values = {
        "name": lab_name,
        "mgmt_subnet": mgmt_subnet,
        "device_filter": device_filter,
        "dynamic_group": group,
        "device_count": len(devices),
    }
    return values, []


def _submit_tool(host, user, accepted, tool):
    """Return the submit_lab_plan tool of one run, made with the LangChain `tool` decorator.

    The agent can run the tool on a thread of its own. There, the tool closes its database connection when it ends.
    """
    job_thread = threading.get_ident()

    @tool
    def submit_lab_plan(
        name: str,  # pylint: disable=redefined-outer-name
        mgmt_subnet: str,
        device_filter: dict | None = None,
        dynamic_group_id: str | None = None,
    ) -> str:
        """Submit the lab plan when you are sure. Give a lab name, a management subnet from free_mgmt_subnet_on_host, and a device filter, a Dynamic Group ID, or both. The answer is Accepted, or the errors to fix. A rejected plan replaces the last accepted plan."""
        accepted.clear()
        try:
            values, messages = _checked_plan(host, user, name, mgmt_subnet, device_filter, dynamic_group_id)
        finally:
            if threading.get_ident() != job_thread:
                connection.close()
        if values is None:
            return " ".join(messages)
        accepted.accept(values)
        return ACCEPTED_MESSAGE.format(name=name, count=values["device_count"], subnet=mgmt_subnet)

    return submit_lab_plan


ANSWER_LIMIT = 2000
"""The most characters of the last answer of the agent that the Job logs."""

REPORT_NAME_LIMIT = 100
"""The most names in each list of the report."""

SOFT_TIME_LIMIT = 600
"""The seconds that the agent run can take before Celery stops it."""

LAB_PERMISSION_MESSAGE = "You need the add, view, and change permissions on labs to run this Job."
"""The failure for a user who cannot add, view, or change labs."""

HIDDEN_INPUT_MESSAGE = "You cannot view the host or the agent that you selected."
"""The failure for a host or an agent that the user cannot view. It names neither."""

REFUSED_BINDINGS_MESSAGE = (
    "Agent {agent} binds tools that this Job does not run: {names}. Bind only these tools: {allowed}."
)
"""The failure for an agent with a binding that is not on the allow-list."""

SUBAGENTS_MESSAGE = "Agent {agent} has subagents. This Job runs one agent only."
"""The failure for an agent with a subagent."""

BUDGET_MESSAGE = "These AI usage budgets are spent: {budgets}."
"""The failure for a spent budget of the agent or of one of its models that the user can view."""

HIDDEN_BUDGETS_MESSAGE = "Spent AI usage budgets that you cannot view: {count}."
"""The failure for spent budgets that the user cannot view. It names none of them."""

MISSING_PACKAGE_MESSAGE = "{error}. Install nautobot-containerlab-orchestrator[ai-agents]."
"""The failure for LangChain or a provider client that is not installed."""

RUN_FAILED_MESSAGE = "The agent run failed: {error_type}: {error}."
"""The failure for an error in the agent run."""

TIME_LIMIT_MESSAGE = f"The agent did not finish in {SOFT_TIME_LIMIT} seconds."
"""The failure for an agent run that reached the soft time limit."""

ITERATION_LIMIT_MESSAGE = (
    "The agent reached its limit of {max_iterations} model calls and made no lab plan. "
    "Make the request more exact, or raise Max iterations on the agent."
)
"""The failure for an agent run that reached the max_iterations value of the agent."""

CALL_LIMIT_MESSAGE = "The agent reached its limit of {max_iterations} model calls."
"""The reason in PLAN_NOT_FINISHED_MESSAGE for an agent run that reached the max_iterations value of the agent."""

PLAN_NOT_FINISHED_MESSAGE = (
    "The agent accepted lab plan {name}, but the run did not finish. {reason} The Job made no lab. Run the Job again."
)
"""The failure for an agent run that failed after submit_lab_plan accepted a plan."""

FIRST_MESSAGE = "The lab is for containerlab host {host}. The request:\n\n{request}"
"""The first message to the agent. It names the host of the Job, because the request may not name it."""

LAST_ANSWER_MESSAGE = "The last answer of the agent:\n\n{answer}"
"""The log line with the last answer of the agent, in a code block."""

NO_PLAN_MESSAGE = "The agent made no lab plan. Its last answer:\n\n{answer}"
"""The failure for a run in which submit_lab_plan accepted no plan, or the last plan was rejected."""

SUBNET_CHANGED_MESSAGE = "Subnet {old} is now in use. The lab uses {new}."
"""The log line for a planned subnet that another lab took before the save."""

ADD_CONSTRAINT_MESSAGE = "Your add permission on labs does not allow this lab."
"""The failure for a lab that the add constraints of the user do not match."""

MADE_LAB_MESSAGE = (
    "Made lab {lab} on host {host} with management subnet {subnet}: {nodes} nodes, {links} links. "
    "Open the lab to see the topology graph. It is not deployed."
)
"""The success line of the Job."""

UNMAPPED_MESSAGE = "Devices with no node mapping, which get the default node: {count}. {names}"
"""The report line of the devices with no node mapping."""

STUB_MESSAGE = "Stub nodes: {count}. {names}"
"""The report line of the stub nodes."""

UNKNOWN_MODEL_MESSAGE = (
    "The model ID {model_id} is not the name of the agent model or of a fallback model. "
    "The AI usage records name the agent model {model}."
)
"""The warning for a model ID that names no model of the agent. The Job logs it one time for each run."""

NO_USAGE_MESSAGE = "The model gave no token usage for a call. The Job wrote no AI usage record for that call."
"""The warning for a model call with no token usage. The Job logs it one time for each run."""

WRITE_ERROR_MESSAGE = "The Job could not write an AI usage record: {error_type}: {error}. The run continues."
"""The warning for a usage record that the Job could not save. The Job logs it one time for each run."""

SHARED_NAME_MESSAGE = (
    "More than one model of the agent has the name {name}. The AI usage records of these models name {model}."
)
"""The warning for a model ID that names more than one model of the agent. The Job logs it one time for each run."""

THREAD_SAVE_ERROR_MESSAGE = "The Job could not save the AI agent thread: {error_type}: {error}."
"""The warning for an AI agent thread that the Job could not save at the end of the run."""

LS_PROVIDER_OF_TYPE = {"openai_compatible": "openai"}
"""The ls_provider value of each provider type whose chat model class gives a value that is not the type."""


def _agent_models(agent):
    """Return the model of the agent, then each available fallback model."""
    return [agent.model, *(binding.model for binding in fallback_models(agent))]


def _ls_provider(model):
    """Return the ls_provider value that the chat model of the AI model gives to the callbacks."""
    provider_type = model.provider.provider_type
    return LS_PROVIDER_OF_TYPE.get(provider_type, provider_type)


def _usage_recorder(thread, agent):
    """Return a LangChain callback handler that writes one AI Usage Record on the thread for each model call.

    The handler keeps its warnings in `warnings`, one for each kind, for the Job to log after the run. Off the Job
    thread, it closes its database connection after each call.
    """
    from langchain_core.callbacks import BaseCallbackHandler  # pylint: disable=import-outside-toplevel

    models_by_name = {}
    for model in _agent_models(agent):
        models_by_name.setdefault(model.name, []).append((_ls_provider(model), model))
    job_thread = threading.get_ident()

    class UsageRecorder(BaseCallbackHandler):
        """Write the token usage of each model call of one run."""

        def __init__(self):
            """Start with no model ID and no warning."""
            super().__init__()
            self.model_ids = {}
            self.warnings = {}

        def on_chat_model_start(self, serialized, messages, *, run_id, metadata=None, **kwargs):
            """Keep the model ID and the ls_provider value of the call."""
            metadata = metadata or {}
            self.model_ids[run_id] = (metadata.get("ls_model_name"), metadata.get("ls_provider"))

        def on_llm_end(self, response, *, run_id, **kwargs):
            """Write one usage record for each generation of the call that has token usage."""
            model = self._model(*self.model_ids.pop(run_id, (None, None)))
            try:
                for generations in response.generations:
                    for generation in generations:
                        self._record(model, getattr(getattr(generation, "message", None), "usage_metadata", None))
            finally:
                if threading.get_ident() != job_thread:
                    connection.close()

        def _model(self, model_id, ls_provider):
            """Return the model of the agent that made the call, or the first match, and keep a warning if unsure."""
            named = models_by_name.get(model_id)
            if not named:
                self.warnings.setdefault("model", UNKNOWN_MODEL_MESSAGE.format(model_id=model_id, model=agent.model))
                return agent.model
            same_provider = [model for provider, model in named if provider == ls_provider]
            if len(named) > 1 and len(same_provider) == 1:
                return same_provider[0]
            if len(named) > 1:
                self.warnings.setdefault("shared", SHARED_NAME_MESSAGE.format(name=model_id, model=named[0][1]))
            return named[0][1]

        def _record(self, model, usage_metadata):
            """Write the usage record of one generation, or keep a warning."""
            if not usage_metadata or not {"input_tokens", "output_tokens"} <= usage_metadata.keys():
                self.warnings.setdefault("usage", NO_USAGE_MESSAGE)
                return
            try:
                usage.record(
                    thread,
                    agent,
                    model,
                    input_tokens=usage_metadata["input_tokens"],
                    output_tokens=usage_metadata["output_tokens"],
                    cached_input_tokens=(usage_metadata.get("input_token_details") or {}).get("cache_read") or 0,
                    reasoning_tokens=(usage_metadata.get("output_token_details") or {}).get("reasoning") or 0,
                    usage_payload=usage_metadata,
                )
            except Exception as error:  # pylint: disable=broad-exception-caught
                self.warnings.setdefault(
                    "write", WRITE_ERROR_MESSAGE.format(error_type=type(error).__name__, error=error)
                )

    return UsageRecorder()


def _free_subnet_tool(host, tool):
    """Return the free_mgmt_subnet_on_host tool of one run, bound to the host of the Job.

    The agent can run the tool on a thread of its own. There, the tool closes its database connection when it ends.
    """
    job_thread = threading.get_ident()

    @tool
    def free_mgmt_subnet_on_host() -> str:
        """Return a free /24 management subnet on the containerlab host of this lab. No other lab on the host uses it."""
        try:
            subnet = free_mgmt_subnet(host)
            if subnet is None:
                return NO_FREE_SUBNET_MESSAGE.format(pool=subnet_pool(), host=host)
            return json.dumps({"host": host.name, "mgmt_subnet": subnet})
        except ImproperlyConfigured as error:
            return str(error)
        finally:
            if threading.get_ident() != job_thread:
                connection.close()

    return free_mgmt_subnet_on_host


def _code_block(text):
    """Return the text as a Markdown code block, with a fence that the text cannot close."""
    longest_run = max((len(run) for run in re.findall("`+", text)), default=0)
    fence = "`" * max(3, longest_run + 1)
    return f"{fence}\n{text}\n{fence}"


def _budget_refusal(agent, user):
    """Return the failure for the spent budgets of the agent, its model, and its fallback models, or "".

    The failure names only the budgets that the user can view, and gives the count of the others.
    """
    spent_pks = {budget.pk for model in _agent_models(agent) for budget in exceeded_budgets(agent, model)}
    names = sorted(str(budget) for budget in AIUsageBudget.objects.restrict(user, "view").filter(pk__in=spent_pks))
    lines = [BUDGET_MESSAGE.format(budgets=", ".join(names))] if names else []
    if len(spent_pks) > len(names):
        lines.append(HIDDEN_BUDGETS_MESSAGE.format(count=len(spent_pks) - len(names)))
    return " ".join(lines)


def _build_failure(error):
    """Return the failure text of an agent build error, with the ai-agents install line for a missing package."""
    missing = error if isinstance(error, ImportError) else error.__cause__
    if isinstance(missing, ImportError):
        return MISSING_PACKAGE_MESSAGE.format(error=f"{type(missing).__name__}: {missing}")
    return str(error)


def _save_lab(job, host, plan):
    """Save the accepted plan as a Planned lab of the Job user, under a lock of the host row, and return it.

    If another lab took the planned subnet, the lab gets the next free /24 of the pool. The lock orders the runs
    of this Job only. A lab that a person saves does not take it.

    Raises:
        ValidationError: If no free subnet fits, the lab is not valid, or the user may not add or build it.
        ImproperlyConfigured: If the mgmt_subnet_pool setting is not valid.
    """
    with transaction.atomic():
        locked_host = ContainerlabHost.objects.select_for_update().get(pk=host.pk)
        subnet = plan["mgmt_subnet"]
        if overlapping_lab_count(locked_host, subnet):
            new_subnet = free_mgmt_subnet(locked_host)
            if new_subnet is None:
                raise ValidationError(NO_FREE_SUBNET_MESSAGE.format(pool=subnet_pool(), host=locked_host))
            room = subnet_node_room(new_subnet)
            if plan["device_count"] > room:
                raise ValidationError(ROOM_MESSAGE.format(subnet=new_subnet, room=room, count=plan["device_count"]))
            job.logger.info(SUBNET_CHANGED_MESSAGE.format(old=subnet, new=new_subnet))
            subnet = new_subnet
        lab = Lab(
            host=locked_host,
            name=plan["name"],
            mgmt_subnet=subnet,
            device_filter=plan["device_filter"],
            dynamic_group=plan["dynamic_group"],
        )
        lab.set_create_defaults(job.user)
        lab.validated_save()
        if not Lab.objects.restrict(job.user, "add").filter(pk=lab.pk).exists():
            raise ValidationError(ADD_CONSTRAINT_MESSAGE)
        access_message = lab_access_message(lab, job.user, "build")
        if access_message:
            raise ValidationError(access_message)
    return lab


def _report(job, lab):
    """Log the count and the names of the devices with no node mapping, and of the stub nodes of the lab."""
    unmapped = unmapped_devices(select_devices(lab, job.user, refresh_group=False)).order_by("name")
    stubs = lab.lab_nodes.filter(is_stub=True).order_by("node_name")
    for message, names in (
        (UNMAPPED_MESSAGE, list(unmapped.values_list("name", flat=True))),
        (STUB_MESSAGE, list(stubs.values_list("node_name", flat=True))),
    ):
        job.logger.info(message.format(count=len(names), names=", ".join(names[:REPORT_NAME_LIMIT])))


class PlanLabFromRequest(Job):
    """Let an AI agent plan a lab from a request in plain language, then save the lab and build its topology."""

    lab_request = TextVar(label="Request", description="What lab you want, in plain language.")
    host = ObjectVar(model=ContainerlabHost, description="The containerlab host of the lab.")
    agent = ObjectVar(model=AIAgent, description="The agent that plans the lab.")

    class Meta:  # pylint: disable=too-few-public-methods
        """Job metadata."""

        name = "Plan Lab From Request"
        description = "An AI agent makes a Planned lab from your request and builds its topology. It does not deploy."
        has_sensitive_variables = False
        soft_time_limit = SOFT_TIME_LIMIT
        time_limit = SOFT_TIME_LIMIT + 60

    def run(self, lab_request, host, agent):  # pylint: disable=arguments-differ
        """Check the user and the agent, run the agent, save the accepted plan, build the lab, and report.

        Returns:
            The node and link counts of the build, or None if the Job failed.
        """
        refusal = self._refusal(host, agent)
        if refusal:
            self.fail(refusal)
            return None
        accepted = AcceptedPlan()
        answer = self._run_agent(lab_request, host, agent, accepted)
        if answer is None:
            return None
        last_answer = _code_block(answer["messages"][-1].text[:ANSWER_LIMIT])
        self.logger.info(LAST_ANSWER_MESSAGE.format(answer=last_answer))
        plan = accepted.values
        if plan is None:
            self.fail(NO_PLAN_MESSAGE.format(answer=last_answer))
            return None
        return self._save_and_build(host, plan)

    def _run_agent(self, lab_request, host, agent, accepted):
        """Build the agent with the two tools of the run, run it on the request, and return its final state, or None."""
        try:
            _, tool = require_langchain()
            submit = _submit_tool(host, self.user, accepted, tool)
            free_subnet = _free_subnet_tool(host, tool)
            built = build_agent(agent, extra_tools=[submit, free_subnet], user=self.user)
        except (AgentBuildError, ImportError, ImproperlyConfigured) as error:
            self.fail(_build_failure(error))
            return None
        return self._invoke(built, agent, FIRST_MESSAGE.format(host=host, request=lab_request), accepted)

    def _invoke(self, built, agent, first_message, accepted):
        """Run the built agent on the first message, and return its final state, or None.

        The run writes one AI Agent Thread, which ends completed or failed, and one AI Usage Record for each model call.
        """
        thread = AIAgentThread(agent=agent)
        thread.validated_save()
        recorder = _usage_recorder(thread, agent)
        thread.status = AIAgentThreadStatusChoices.FAILED
        try:
            config = {**run_config(agent), "callbacks": [recorder]}
            answer = built.invoke({"messages": [{"role": "user", "content": first_message}]}, config=config)
            thread.status = AIAgentThreadStatusChoices.COMPLETED
            return answer
        except SoftTimeLimitExceeded:
            reason = no_plan_reason = TIME_LIMIT_MESSAGE
        except RecursionError:
            reason = CALL_LIMIT_MESSAGE.format(max_iterations=agent.max_iterations)
            no_plan_reason = ITERATION_LIMIT_MESSAGE.format(max_iterations=agent.max_iterations)
        except Exception as error:  # pylint: disable=broad-exception-caught
            reason = no_plan_reason = RUN_FAILED_MESSAGE.format(error_type=type(error).__name__, error=error)
        finally:
            thread.finished_at = timezone.now()
            for warning in recorder.warnings.values():
                self.logger.warning(warning)
            try:
                thread.validated_save()
            except Exception as error:  # pylint: disable=broad-exception-caught
                save_error = THREAD_SAVE_ERROR_MESSAGE.format(error_type=type(error).__name__, error=error)
                self.logger.warning(save_error)
        plan = accepted.values
        self.fail(
            no_plan_reason if plan is None else PLAN_NOT_FINISHED_MESSAGE.format(name=plan["name"], reason=reason)
        )
        return None

    def _refusal(self, host, agent):
        """Return the reason that the Job must not run the agent for the user, or an empty string."""
        if not self.user.has_perms([f"containerlab_orchestrator.{action}_lab" for action in ("add", "view", "change")]):
            return LAB_PERMISSION_MESSAGE
        if not (
            ContainerlabHost.objects.restrict(self.user, "view").filter(pk=host.pk).exists()
            and AIAgent.objects.restrict(self.user, "view").filter(pk=agent.pk).exists()
        ):
            return HIDDEN_INPUT_MESSAGE
        refused = _refused_bindings(agent)
        if refused:
            allowed = ", ".join(sorted(PLANNER_TOOLS))
            return REFUSED_BINDINGS_MESSAGE.format(agent=agent, names=", ".join(refused), allowed=allowed)
        if _has_subagents(agent):
            return SUBAGENTS_MESSAGE.format(agent=agent)
        return _budget_refusal(agent, self.user)

    def _save_and_build(self, host, plan):
        """Save the plan as a lab, build it, and log the result. Keep the lab when the build fails."""
        try:
            lab = _save_lab(self, host, plan)
        except (ValidationError, ImproperlyConfigured) as error:
            self._fail_lines(error)
            return None
        try:
            result = build_lab(lab, self.user)
        except (ValidationError, ImproperlyConfigured) as error:
            self._fail_lines(error, extra={"object": lab})
            return None
        lab = result.lab
        for warning in result.warnings:
            self.logger.warning(warning, extra={"object": lab})
        made = MADE_LAB_MESSAGE.format(
            lab=lab, host=lab.host, subnet=lab.mgmt_subnet, nodes=result.node_count, links=result.link_count
        )
        self.logger.success(made, extra={"object": lab})
        _report(self, lab)
        return {"nodes": result.node_count, "links": result.link_count}

    def _fail_lines(self, error, **kwargs):
        """Fail the Job with one log line for each message of the error."""
        for line in error_lines(error):
            self.fail(line, **kwargs)


register_jobs(PlanLabFromRequest)
