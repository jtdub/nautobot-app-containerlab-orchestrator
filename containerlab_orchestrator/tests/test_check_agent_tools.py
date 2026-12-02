"""Tests for the Job-local agent tools of the lab check."""

import importlib
import importlib.util
import json
import threading
import unittest
from unittest import mock

from django.apps import apps
from django.db import connection
from nautobot.apps.testing import TestCase
from nautobot.extras.models import Status

from containerlab_orchestrator import check_agent_tools
from containerlab_orchestrator.ai_integration import AI_MODELS_APP
from containerlab_orchestrator.check_agent_tools import (
    AGENT_TEXT_LIMIT,
    EXPLANATIONS_ACCEPTED_MESSAGE,
    EXPLANATIONS_TYPE_MESSAGE,
    ROW_INDEX_MESSAGE,
    TEXT_MESSAGE,
    ExecLog,
    explanations_tool,
    intent_tool,
    lab_exec_tool,
)
from containerlab_orchestrator.choices import LabStatusChoices
from containerlab_orchestrator.clab_client import ClabApiError
from containerlab_orchestrator.constants import AI_TOOL_READ_TIMEOUT
from containerlab_orchestrator.lab_check import ERROR, FAIL, PASS, SKIPPED, intent_text
from containerlab_orchestrator.models import Lab, LabNode
from containerlab_orchestrator.show_commands import allowed_commands
from containerlab_orchestrator.tests.fixtures import (
    create_containerlab_hosts,
    create_lab_devices,
    create_lab_nodes,
    create_labs,
)
from containerlab_orchestrator.tests.test_ai_tools import exec_response

ROWS = [{"result": result} for result in (PASS, FAIL, SKIPPED, ERROR)]
"""Check rows: row 1 failed and row 3 is an error, so only these two take an explanation."""


@unittest.skipUnless(
    apps.is_installed(AI_MODELS_APP) and importlib.util.find_spec("langchain") is not None,
    "The agent tools need the ai-agents extra.",
)
class CheckAgentToolsTestCase(TestCase):
    """Call the Job-local tools with the LangChain tool decorator and a patched ClabApiClient."""

    @classmethod
    def setUpClass(cls):
        """Import the LangChain tool decorator and the holder of accepted values."""
        super().setUpClass()
        cls.tool = staticmethod(importlib.import_module("langchain_core.tools").tool)
        cls.accepted_class = importlib.import_module("containerlab_orchestrator.ai_agent_run").Accepted

    def setUp(self):
        """Make lab-a Deployed with its nodes and a Linux host, and patch the client class of the tools."""
        super().setUp()
        devices = create_lab_devices()
        labs = create_labs(create_containerlab_hosts(), devices)
        create_lab_nodes(labs, devices)
        self.lab_a = labs[0]
        deployed = Status.objects.get_for_model(Lab).get(name=LabStatusChoices.DEPLOYED)
        Lab.objects.filter(pk__in=[labs[0].pk, labs[1].pk]).update(status=deployed)
        self.lab_a.refresh_from_db()
        LabNode.objects.create(lab=self.lab_a, node_name="host1", kind="linux", image="alpine:latest")
        self.client_class = self.enterContext(mock.patch.object(check_agent_tools, "ClabApiClient", autospec=True))
        self.host_client = self.client_class.return_value
        self.log = ExecLog()
        self.run_show = lab_exec_tool(self.lab_a, self.log, self.tool)

    def show(self, node, command):
        """Call run_show_command of lab-a and return its answer."""
        return self.run_show.invoke({"node": node, "command": command})

    def test_lab_exec_tool_refuses_a_node_of_another_lab_a_command_off_the_list_and_a_stub(self):
        refused = "The command is not allowed on node leaf1. Allowed commands: {}.".format(
            ", ".join(allowed_commands("ceos"))
        )
        cases = {
            "node of another lab": ("leaf2", "show version | json", "Lab lab-a has no node leaf2."),
            "config command": ("leaf1", "configure terminal", refused),
            "other case": ("leaf1", "SHOW VERSION | JSON", refused),
            "inner spaces": ("leaf1", "show  version | json", refused),
            "stub node": (
                "stub-wan1",
                "show version | json",
                "Node stub-wan1 has kind linux, which has no allowed show commands.",
            ),
            "kind with no wrapper": (
                "host1",
                "show version | json",
                "Node host1 has kind linux, which has no allowed show commands.",
            ),
        }
        self.assertEqual(self.run_show.name, "run_show_command")
        self.assertEqual(set(self.run_show.args), {"node", "command"})
        for case, (node, command, expected) in cases.items():
            with self.subTest(case=case):
                self.assertEqual(self.show(node, command), expected)
        built = Status.objects.get_for_model(Lab).get(name=LabStatusChoices.BUILT)
        Lab.objects.filter(pk=self.lab_a.pk).update(status=built)
        self.assertEqual(
            self.show("leaf1", "show version | json"), "Lab lab-a is Built. Show commands run only on a Deployed lab."
        )
        self.client_class.assert_not_called()
        self.assertEqual(self.log.entries, [])

    def test_lab_exec_tool_cuts_output_at_8000_and_logs_each_call(self):
        self.assertEqual(AGENT_TEXT_LIMIT, 8000)
        self.host_client.exec.side_effect = [
            exec_response("clab-lab-a-leaf1", stdout="o" * 8001, stderr="e" * 8000),
            ClabApiError("Host clab01: POST /api/v1/labs/lab-a/exec returned HTTP 404: node not found"),
        ]
        output = json.loads(self.show("leaf1", " show version | json "))
        self.assertEqual(
            output,
            {
                "lab": "lab-a",
                "node": "leaf1",
                "command": "show version | json",
                "return_code": 0,
                "stdout": "o" * 8000,
                "stderr": "e" * 8000,
                "stdout_truncated": True,
                "stderr_truncated": False,
            },
        )
        self.client_class.assert_called_with(self.lab_a.host, read_timeout=AI_TOOL_READ_TIMEOUT)
        self.host_client.exec.assert_called_with("lab-a", "leaf1", "Cli -p 15 -c 'show version | json'")
        self.assertEqual(
            self.show("spine1", "show lldp neighbors | json"),
            "Host clab01: POST /api/v1/labs/lab-a/exec returned HTTP 404: node not found",
        )
        self.assertEqual(self.host_client.close.call_count, 2)
        self.assertEqual(
            self.log.entries, [("leaf1", "show version | json", 0), ("spine1", "show lldp neighbors | json", None)]
        )

    def submit(self, accepted, explanations):
        """Call submit_explanations for ROWS and return its answer."""
        return explanations_tool(ROWS, accepted, self.tool).invoke({"explanations": explanations})

    def test_explanations_tool_accepts_valid_items_and_refuses_each_bad_item(self):
        accepted = self.accepted_class()
        self.assertEqual(explanations_tool(ROWS, accepted, self.tool).name, "submit_explanations")
        answer = self.submit(accepted, [{"row": 1, "text": "Cable to spine1 is down."}, {"row": 3, "text": "t" * 500}])
        self.assertEqual(answer, EXPLANATIONS_ACCEPTED_MESSAGE.format(count=2))
        self.assertEqual(answer, "Accepted: explanations for 2 rows.")
        self.assertEqual(accepted.value, {1: "Cable to spine1 is down.", 3: "t" * 500})
        cases = {
            "pass row": ({"row": 0, "text": "a"}, "Row 0 is not a failed or error row."),
            "skipped row": ({"row": 2, "text": "a"}, ROW_INDEX_MESSAGE.format(row=2)),
            "missing row": ({"row": 9, "text": "a"}, ROW_INDEX_MESSAGE.format(row=9)),
            "negative row": ({"row": -1, "text": "a"}, ROW_INDEX_MESSAGE.format(row=-1)),
            "text row": ({"row": "1", "text": "a"}, ROW_INDEX_MESSAGE.format(row="1")),
            "bool row": ({"row": True, "text": "a"}, ROW_INDEX_MESSAGE.format(row=True)),
            "list row": ({"row": [1], "text": "a"}, ROW_INDEX_MESSAGE.format(row=[1])),
            "long text": (
                {"row": 1, "text": "t" * 501},
                "The text of row 1 must be a string of 500 characters or less.",
            ),
            "number text": ({"row": 1, "text": 5}, TEXT_MESSAGE.format(row=1)),
            "no row": ({"text": "a"}, "Send a list of objects with row and text."),
            "extra key": ({"row": 1, "text": "a", "result": "pass"}, EXPLANATIONS_TYPE_MESSAGE),
        }
        for case, (item, expected) in cases.items():
            with self.subTest(case=case):
                self.assertEqual(self.submit(accepted, [item]), expected)
        self.assertEqual(
            self.submit(accepted, [{"row": 0, "text": "a"}, {"row": 1, "text": "t" * 501}]),
            "Row 0 is not a failed or error row.\nThe text of row 1 must be a string of 500 characters or less.",
        )

    def test_rejected_explanations_keep_the_last_accepted(self):
        accepted = self.accepted_class()
        self.submit(accepted, [{"row": 1, "text": "First."}])
        self.submit(accepted, [{"row": 3, "text": "Second."}, {"row": 0, "text": "Pass row."}])
        self.assertEqual(accepted.value, {1: "First."})
        self.submit(accepted, [{"row": 3, "text": "Third."}])
        self.assertEqual(accepted.value, {3: "Third."})

    def test_intent_tool_returns_the_intent_text(self):
        intent = {"lab": "lab-a", "nodes": [{"node": "leaf1", "device": "leaf1", "kind": "ceos", "interfaces": []}]}
        nautobot_intent = intent_tool(intent, self.tool)
        self.assertEqual(nautobot_intent.name, "nautobot_intent")
        self.assertEqual(nautobot_intent.args, {})
        self.assertEqual(nautobot_intent.invoke({}), intent_text(intent)[0])

    def test_tools_close_the_connection_off_the_job_thread(self):
        closed_on = []

        def close_worker_connection():
            closed_on.append(threading.get_ident())
            connection.close()

        worker_connection = mock.Mock(**{"close.side_effect": close_worker_connection})
        calls = {
            "run_show_command": (self.run_show, {"node": "leaf1", "command": "configure terminal"}),
            "nautobot_intent": (intent_tool({}, self.tool), {}),
            "submit_explanations": (
                explanations_tool(ROWS, self.accepted_class(), self.tool),
                {"explanations": [{"row": 1, "text": "a"}]},
            ),
        }
        with mock.patch.object(check_agent_tools, "connection", worker_connection):
            for name, (agent_tool, arguments) in calls.items():
                with self.subTest(tool=name):
                    closed_on.clear()
                    agent_tool.invoke(arguments)
                    self.assertEqual(closed_on, [])
                    worker = threading.Thread(target=agent_tool.invoke, args=(arguments,))
                    worker.start()
                    worker.join()
                    self.assertEqual(len(closed_on), 1)
                    self.assertNotIn(threading.get_ident(), closed_on)


class ExecLogTestCase(unittest.TestCase):
    """Test the log of exec calls."""

    def test_exec_log_returns_a_copy_of_the_entries(self):
        log = ExecLog()
        log.add("leaf1", "show version | json", 0)
        entries = log.entries
        entries.append(("spine1", "show version | json", 0))
        self.assertEqual(log.entries, [("leaf1", "show version | json", 0)])
