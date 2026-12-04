"""Tests for the agent run steps that the AI Jobs share."""

import importlib
import importlib.util
import unittest
from unittest import mock

from celery.exceptions import SoftTimeLimitExceeded
from django.apps import apps
from django.test import SimpleTestCase
from nautobot.apps.testing import TransactionTestCase

from containerlab_orchestrator.ai_integration import AI_MODELS_APP
from containerlab_orchestrator.tests import test_ai_planner
from containerlab_orchestrator.tests.test_ai_planner import SCRIPTED_USAGE, scripted_chat_model

AI_AGENT_RUN_MODULE = "containerlab_orchestrator.ai_agent_run"
"""The module of the shared agent run steps. It imports nautobot_ai_models, so the tests import it late."""

NEEDS_AGENTS = unittest.skipUnless(
    apps.is_installed(AI_MODELS_APP) and importlib.util.find_spec("langchain") is not None,
    "The agent run needs the ai-agents extra.",
)
"""Skip a test case when nautobot-ai-models or LangChain is not installed."""


@NEEDS_AGENTS
class AcceptedTestCase(SimpleTestCase):
    """Keep the last accepted value between threads."""

    def test_accepted_keeps_a_deep_copy_of_a_list(self):
        accepted = importlib.import_module(AI_AGENT_RUN_MODULE).Accepted()
        self.assertIsNone(accepted.value)
        rows = [{"node": "leaf1", "result": "fail"}]
        accepted.accept(rows)
        rows[0]["result"] = "pass"
        value = accepted.value
        value[0]["result"] = "error"
        self.assertEqual(accepted.value, [{"node": "leaf1", "result": "fail"}])
        accepted.clear()
        self.assertIsNone(accepted.value)


@NEEDS_AGENTS
class AgentRunTestCase(TransactionTestCase):
    """Check the bindings of an agent, and run an agent with its thread and its usage records."""

    @classmethod
    def setUpClass(cls):
        """Import the agent run module and the nautobot-ai-models names."""
        super().setUpClass()
        cls.agent_run = importlib.import_module(AI_AGENT_RUN_MODULE)
        cls.kinds = importlib.import_module(f"{AI_MODELS_APP}.choices").AIToolKindChoices
        cls.statuses = importlib.import_module(f"{AI_MODELS_APP}.choices").AIAgentThreadStatusChoices

    def setUp(self):
        """Create an agent, and a Job mock that keeps its log calls."""
        super().setUp()
        self.agent = test_ai_planner.AIPlannerTestCase.create_agent("Lab checker")
        self.job = mock.Mock()
        self.threads = apps.get_model(AI_MODELS_APP, "AIAgentThread").objects.filter(agent=self.agent)
        self.records = apps.get_model(AI_MODELS_APP, "AIUsageRecord").objects.filter(agent=self.agent)

    def invoke(self, built, soft_time_limit=600):
        """Run the built agent on one message with the Job mock, and return the AgentRun."""
        return self.agent_run.invoke_agent(self.job, built, self.agent, "Check the lab.", soft_time_limit)

    def test_refused_bindings_uses_the_allow_list_that_the_caller_gives(self):
        registered = {
            "kind": self.kinds.REGISTERED,
            "module": self.agent_run.ai_tools.__name__,
            "writable": False,
            "job": None,
        }
        for name in ("clab_list_labs", "clab_get_lab_topology"):
            test_ai_planner.AIPlannerTestCase.bind_tool(self.agent, name, **registered)
        refused_bindings = self.agent_run.refused_bindings
        self.assertEqual(refused_bindings(self.agent, frozenset({"clab_list_labs", "clab_get_lab_topology"})), [])
        self.assertEqual(refused_bindings(self.agent, frozenset({"clab_list_labs"})), ["clab_get_lab_topology"])
        self.assertEqual(refused_bindings(self.agent, frozenset()), ["clab_get_lab_topology", "clab_list_labs"])

    def test_invoke_agent_returns_the_answer_and_marks_the_thread_completed(self):
        build_agent = importlib.import_module(f"{AI_MODELS_APP}.services.agents").build_agent
        with mock.patch(
            f"{AI_MODELS_APP}.services.agents.chat_model_for", return_value=scripted_chat_model(["All checks pass."])
        ):
            run = self.invoke(build_agent(self.agent))
        self.assertEqual((run.reason, run.iteration_limit), ("", False))
        self.assertEqual(run.answer["messages"][-1].text, "All checks pass.")
        thread = self.threads.get()
        self.assertEqual(thread.status, self.statuses.COMPLETED)
        self.assertGreaterEqual(thread.finished_at, thread.started_at)
        self.assertEqual(
            list(self.records.values_list("thread", "input_tokens", "output_tokens")),
            [(thread.pk, SCRIPTED_USAGE["input_tokens"], SCRIPTED_USAGE["output_tokens"])],
        )
        self.job.fail.assert_not_called()
        self.job.logger.warning.assert_not_called()

    def test_invoke_agent_returns_the_reason_and_marks_the_thread_failed(self):
        recursion_error = importlib.import_module("langgraph.errors").GraphRecursionError
        call_limit = self.agent_run.CALL_LIMIT_MESSAGE.format(max_iterations=self.agent.max_iterations)
        for error, reason, iteration_limit in (
            (ValueError("model down"), "The agent run failed: ValueError: model down.", False),
            (recursion_error("Recursion limit reached."), call_limit, True),
        ):
            with self.subTest(error=type(error).__name__):
                run = self.invoke(mock.Mock(**{"invoke.side_effect": error}))
                self.assertEqual(run, self.agent_run.AgentRun(None, reason, iteration_limit))
                thread = self.threads.get()
                self.assertEqual(thread.status, self.statuses.FAILED)
                self.assertGreaterEqual(thread.finished_at, thread.started_at)
                thread.delete()
        self.job.fail.assert_not_called()

    def test_invoke_agent_saves_no_thread_when_the_usage_recorder_fails(self):
        with mock.patch(f"{AI_AGENT_RUN_MODULE}.usage_recorder", side_effect=RuntimeError("no recorder")):
            with self.assertRaises(RuntimeError):
                self.invoke(mock.Mock())
        self.assertFalse(self.threads.exists())

    def test_invoke_agent_time_limit_text_uses_the_given_seconds(self):
        run = self.invoke(mock.Mock(**{"invoke.side_effect": SoftTimeLimitExceeded()}), soft_time_limit=900)
        self.assertEqual(run.reason, "The agent did not finish in 900 seconds.")
        self.assertFalse(run.iteration_limit)
        self.assertEqual(self.threads.get().status, self.statuses.FAILED)
        self.job.fail.assert_not_called()
