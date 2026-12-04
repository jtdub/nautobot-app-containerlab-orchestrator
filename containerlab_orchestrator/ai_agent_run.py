"""The agent run steps that the AI Jobs share: the binding and budget checks, the run, its thread, and its records.

Import no LangChain at the module level. Import no module that registers a Job.
"""

import copy
import re
import threading
from typing import NamedTuple

from celery.exceptions import SoftTimeLimitExceeded
from django.db import connection
from django.utils import timezone
from nautobot_ai_models.choices import AIAgentThreadStatusChoices, AIToolKindChoices
from nautobot_ai_models.models import AIAgentThread, AIUsageBudget
from nautobot_ai_models.services import usage
from nautobot_ai_models.services.agents import fallback_models, named_bindings, run_config
from nautobot_ai_models.services.usage import exceeded_budgets

from containerlab_orchestrator import ai_tools

ANSWER_LIMIT = 2000
"""The most characters of the last answer of the agent that the Job logs."""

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

TIME_LIMIT_TEMPLATE = "The agent did not finish in {seconds} seconds."
"""The failure for an agent run that reached the soft time limit of the Job."""

CALL_LIMIT_MESSAGE = "The agent reached its limit of {max_iterations} model calls."
"""The reason for an agent run that reached the max_iterations value of the agent."""

LAST_ANSWER_MESSAGE = "The last answer of the agent:\n\n{answer}"
"""The log line with the last answer of the agent, in a code block."""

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


class Accepted:
    """The last value that a tool of the agent accepted, shared safely between threads."""

    def __init__(self):
        """Start with no accepted value."""
        self._lock = threading.Lock()
        self._value = None

    def accept(self, value):
        """Keep a deep copy of the value as the accepted value."""
        with self._lock:
            self._value = copy.deepcopy(value)

    def clear(self):
        """Forget the accepted value."""
        with self._lock:
            self._value = None

    @property
    def value(self):
        """Return a deep copy of the accepted value, or None."""
        with self._lock:
            return copy.deepcopy(self._value)


class AgentRun(NamedTuple):
    """The result of one agent run."""

    answer: dict | None
    """The final LangGraph state, or None if the run failed."""

    reason: str
    """The failure text of the run, or an empty string if the run finished."""

    iteration_limit: bool
    """True if the run reached the max_iterations value of the agent."""


def is_allowed(binding, allowed_tools):
    """Return True if the binding is a registered lab tool of the allow-list."""
    tool = binding.ai_tool
    return (
        tool is not None
        and tool.job_id is None
        and tool.kind == AIToolKindChoices.REGISTERED
        and tool.module == ai_tools.__name__
        and tool.name in allowed_tools
    )


def refused_bindings(agent, allowed_tools):
    """Return the sorted wire names of the available bindings of the agent that are not on the allow-list."""
    return sorted(
        wire_name for wire_name, binding in named_bindings(agent).items() if not is_allowed(binding, allowed_tools)
    )


def has_subagents(agent):
    """Return True if the agent has a subagent."""
    return agent.subagent_bindings.exists()


def agent_models(agent):
    """Return the model of the agent, then each available fallback model."""
    return [agent.model, *(binding.model for binding in fallback_models(agent))]


def _ls_provider(model):
    """Return the ls_provider value that the chat model of the AI model gives to the callbacks."""
    provider_type = model.provider.provider_type
    return LS_PROVIDER_OF_TYPE.get(provider_type, provider_type)


def usage_recorder(thread, agent):
    """Return a LangChain callback handler that writes one AI Usage Record on the thread for each model call.

    The handler keeps its warnings in `warnings`, one for each kind, for the Job to log after the run. Off the Job
    thread, it closes its database connection after each call.
    """
    from langchain_core.callbacks import BaseCallbackHandler  # pylint: disable=import-outside-toplevel

    models_by_name = {}
    for model in agent_models(agent):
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


def code_block(text):
    """Return the text as a Markdown code block, with a fence that the text cannot close."""
    longest_run = max((len(run) for run in re.findall("`+", text)), default=0)
    fence = "`" * max(3, longest_run + 1)
    return f"{fence}\n{text}\n{fence}"


def budget_refusal(agent, user):
    """Return the failure for the spent budgets of the agent, its model, and its fallback models, or "".

    The failure names only the budgets that the user can view, and gives the count of the others.
    """
    spent_pks = {budget.pk for model in agent_models(agent) for budget in exceeded_budgets(agent, model)}
    names = sorted(str(budget) for budget in AIUsageBudget.objects.restrict(user, "view").filter(pk__in=spent_pks))
    lines = [BUDGET_MESSAGE.format(budgets=", ".join(names))] if names else []
    if len(spent_pks) > len(names):
        lines.append(HIDDEN_BUDGETS_MESSAGE.format(count=len(spent_pks) - len(names)))
    return " ".join(lines)


def build_failure(error):
    """Return the failure text of an agent build error, with the ai-agents install line for a missing package."""
    missing = error if isinstance(error, ImportError) else error.__cause__
    if isinstance(missing, ImportError):
        return MISSING_PACKAGE_MESSAGE.format(error=f"{type(missing).__name__}: {missing}")
    return str(error)


def invoke_agent(job, built, agent, first_message, soft_time_limit):
    """Run the built agent on the first message, and return the AgentRun. Do not fail the Job.

    The run writes one AI Agent Thread, which ends completed or failed, and one AI Usage Record for each model call.
    The Job logs the warnings of the run.
    """
    thread = AIAgentThread(agent=agent)
    recorder = usage_recorder(thread, agent)
    thread.validated_save()
    thread.status = AIAgentThreadStatusChoices.FAILED
    try:
        config = {**run_config(agent), "callbacks": [recorder]}
        answer = built.invoke({"messages": [{"role": "user", "content": first_message}]}, config=config)
        thread.status = AIAgentThreadStatusChoices.COMPLETED
        return AgentRun(answer, "", False)
    except SoftTimeLimitExceeded:
        return AgentRun(None, TIME_LIMIT_TEMPLATE.format(seconds=soft_time_limit), False)
    except RecursionError:
        return AgentRun(None, CALL_LIMIT_MESSAGE.format(max_iterations=agent.max_iterations), True)
    except Exception as error:  # pylint: disable=broad-exception-caught
        return AgentRun(None, RUN_FAILED_MESSAGE.format(error_type=type(error).__name__, error=error), False)
    finally:
        thread.finished_at = timezone.now()
        for warning in recorder.warnings.values():
            job.logger.warning(warning)
        try:
            thread.validated_save()
        except Exception as error:  # pylint: disable=broad-exception-caught
            job.logger.warning(THREAD_SAVE_ERROR_MESSAGE.format(error_type=type(error).__name__, error=error))
