"""Tests for the checks of the lab plan that an AI agent submits to the Plan Lab From Request Job."""

import importlib
import importlib.util
import unittest
import uuid
from unittest import mock

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from nautobot.apps.testing import TransactionTestCase
from nautobot.dcim.models import Device, Location
from nautobot.extras.models import DynamicGroup, ExternalIntegration, ObjectChange

from containerlab_orchestrator.ai_integration import AI_MODELS_APP
from containerlab_orchestrator.build import TOO_MANY_DEVICES_MESSAGE
from containerlab_orchestrator.constants import APP_NAME
from containerlab_orchestrator.models import Lab
from containerlab_orchestrator.selection import (
    EMPTY_SELECTION_MESSAGE,
    HIDDEN_DEVICES_MESSAGE,
    MATCH_ALL_GROUP_MESSAGE,
    NOT_DEVICE_GROUP_MESSAGE,
)
from containerlab_orchestrator.sync import LAB_JOBS_MODULE
from containerlab_orchestrator.tests.fixtures import (
    create_containerlab_hosts,
    create_lab_devices,
    create_lab_statuses,
    create_labs,
    grant_permission,
)
from containerlab_orchestrator.tests.test_ai_job_tools import lab_job
from containerlab_orchestrator.tests.test_app_config import DEFAULT_SETTINGS
from containerlab_orchestrator.validators import CIDR_MESSAGE

AI_PLANNER_MODULE = "containerlab_orchestrator.ai_planner"
NEW_SUBNET = "172.20.30.0/24"
"""A subnet that no lab on clab01 uses."""


def scripted_chat_model(messages):
    """Return a fake chat model that answers with the messages in order and accepts any tool binding."""
    fake_chat_models = importlib.import_module("langchain_core.language_models.fake_chat_models")

    class ScriptedChatModel(fake_chat_models.GenericFakeChatModel):  # pylint: disable=too-few-public-methods
        """A GenericFakeChatModel whose bind_tools returns the model, so that an agent can use it."""

        def bind_tools(self, tools, *, tool_choice=None, **kwargs):  # pylint: disable=unused-argument
            """Return the model with no change."""
            return self

    return ScriptedChatModel(messages=iter(messages))


@unittest.skipUnless(
    apps.is_installed(AI_MODELS_APP) and importlib.util.find_spec("langchain") is not None,
    "The planner needs the ai-agents extra.",
)
class AIPlannerTestCase(TransactionTestCase):
    """Submit lab plans and check agent bindings. The agent runs tools on other threads, so the tests commit data."""

    @classmethod
    def setUpClass(cls):
        """Import the planner, the LangChain tool decorator, and the nautobot-ai-models names."""
        super().setUpClass()
        cls.planner = importlib.import_module(AI_PLANNER_MODULE)
        cls.kinds = importlib.import_module(f"{AI_MODELS_APP}.choices").AIToolKindChoices
        _, tool = importlib.import_module(f"{AI_MODELS_APP}.services.agents").require_langchain()
        cls.tool = staticmethod(tool)

    def setUp(self):
        """Create the hosts, the devices, the labs, and a user who can view all devices and Dynamic Groups."""
        super().setUp()
        create_lab_statuses()
        self.lab_devices = create_lab_devices()
        self.hosts = create_containerlab_hosts()
        create_labs(self.hosts, self.lab_devices)
        self.user = self.planner_user("planner")

    @staticmethod
    def planner_user(username, device_constraints=None):
        """Return a new user who can view the devices that the constraints allow, and all Dynamic Groups."""
        user = get_user_model().objects.create_user(username=username)
        grant_permission(user, Device, "view", constraints=device_constraints)
        grant_permission(user, DynamicGroup, "view")
        return user

    def submit_plan(self, user=None, accepted=None, **arguments):
        """Call submit_lab_plan for clab01 with a new lab name and a free subnet, and return its answer."""
        tool = self.planner._submit_tool(  # pylint: disable=protected-access
            self.hosts[0], user or self.user, accepted or self.planner.AcceptedPlan(), self.tool
        )
        return tool.invoke({"name": "lab-new", "mgmt_subnet": NEW_SUBNET, **arguments})

    def test_submit_lab_plan_refuses_an_empty_selection(self):
        accepted = self.planner.AcceptedPlan()
        self.assertEqual(
            self.submit_plan(accepted=accepted, device_filter={"name": ["no-such-device"]}),
            EMPTY_SELECTION_MESSAGE.format(lab="lab-new"),
        )
        self.assertEqual(self.submit_plan(accepted=accepted), self.planner.NO_SOURCE_MESSAGE)
        self.assertIsNone(accepted.values)

    def test_submit_lab_plan_refuses_hidden_devices_a_hidden_group_and_a_missing_group(self):
        one_leaf_user = self.planner_user("one-leaf", device_constraints={"name": "leaf1"})
        self.assertEqual(
            self.submit_plan(user=one_leaf_user, device_filter={"role": ["leaf"]}),
            HIDDEN_DEVICES_MESSAGE.format(count=1, lab="lab-new"),
        )
        no_group_user = get_user_model().objects.create_user(username="no-group")
        grant_permission(no_group_user, Device, "view")
        leaf_group_id = str(self.lab_devices["leaf_group"].pk)
        for user, group_id in (
            (no_group_user, leaf_group_id),
            (self.user, str(uuid.uuid4())),
            (self.user, "not-a-uuid"),
        ):
            with self.subTest(user=user.username, group_id=group_id):
                self.assertEqual(self.submit_plan(user=user, dynamic_group_id=group_id), self.planner.NO_GROUP_MESSAGE)

    def test_submit_lab_plan_refuses_a_group_of_other_objects_and_a_match_all_group(self):
        location_group = DynamicGroup.objects.create(
            name="Lab sites",
            content_type=ContentType.objects.get_for_model(Location),
            filter={"name": ["Lab site"]},
        )
        all_devices_group = DynamicGroup.objects.create(
            name="All devices", content_type=ContentType.objects.get_for_model(Device), filter={}
        )
        self.assertEqual(
            self.submit_plan(dynamic_group_id=str(location_group.pk)), f"dynamic_group: {NOT_DEVICE_GROUP_MESSAGE}"
        )
        self.assertEqual(
            self.submit_plan(dynamic_group_id=str(all_devices_group.pk)),
            f"dynamic_group: All devices: {MATCH_ALL_GROUP_MESSAGE}",
        )

    def test_submit_lab_plan_returns_filter_errors(self):
        self.assertEqual(
            self.submit_plan(device_filter={"bogus": ["x"], "role": ["leaf"]}),
            "device_filter: bogus: Unknown filter field.",
        )

    def test_submit_lab_plan_refuses_an_overlapping_subnet_and_names_no_lab(self):
        answer = self.submit_plan(mgmt_subnet="172.20.0.0/16", device_filter={"role": ["leaf"]})
        self.assertEqual(answer, "Subnet 172.20.0.0/16 overlaps 2 labs on host clab01.")
        self.assertNotIn("lab-a", answer)
        self.assertNotIn("lab-b", answer)
        self.assertEqual(
            self.submit_plan(mgmt_subnet="172.20.30.1/24", device_filter={"role": ["leaf"]}),
            CIDR_MESSAGE,
        )

    def test_submit_lab_plan_refuses_a_duplicate_name(self):
        leaf_filter = {"role": ["leaf"]}
        answer = self.submit_plan(name="LAB-A", device_filter=leaf_filter)
        self.assertIn("name: A lab with this name already exists on this host.", answer)
        self.assertIn(
            'name: Use 1 to 128 letters, digits, "_", or "-".',
            self.submit_plan(name="lab new", device_filter=leaf_filter),
        )

    def test_submit_lab_plan_refuses_more_devices_than_the_limit_and_the_room(self):
        all_roles = {"role": ["leaf", "spine"]}
        with override_settings(
            PLUGINS_CONFIG={**settings.PLUGINS_CONFIG, APP_NAME: {**DEFAULT_SETTINGS, "max_lab_devices": 2}}
        ):
            self.assertEqual(
                self.submit_plan(device_filter=all_roles),
                TOO_MANY_DEVICES_MESSAGE.format(lab="lab-new", count=3, limit=2),
            )
        self.assertEqual(
            self.submit_plan(mgmt_subnet="172.20.30.0/30", device_filter=all_roles),
            "Subnet 172.20.30.0/30 has room for 1 nodes. The plan selects 3 devices. Use a larger subnet.",
        )

    def test_submit_lab_plan_writes_no_row_and_no_object_change(self):
        group = self.lab_devices["spine_group"]
        group.update_cached_members()
        lab_count, change_count = Lab.objects.count(), ObjectChange.objects.count()
        with CaptureQueriesContext(connection) as queries:
            answer = self.submit_plan(device_filter={"role": ["leaf"]}, dynamic_group_id=str(group.pk))
        self.assertEqual(answer, f"Accepted: lab lab-new, 3 devices, subnet {NEW_SUBNET}.")
        writes = [
            query["sql"]
            for query in queries
            if query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        self.assertEqual(writes, [])
        self.assertEqual((Lab.objects.count(), ObjectChange.objects.count()), (lab_count, change_count))

    def test_rejected_submission_clears_the_accepted_plan(self):
        accepted = self.planner.AcceptedPlan()
        self.assertEqual(
            self.submit_plan(accepted=accepted, device_filter={"role": ["leaf"]}),
            f"Accepted: lab lab-new, 2 devices, subnet {NEW_SUBNET}.",
        )
        self.assertEqual(
            accepted.values,
            {
                "name": "lab-new",
                "mgmt_subnet": NEW_SUBNET,
                "device_filter": {"role": ["leaf"]},
                "dynamic_group": None,
                "device_count": 2,
            },
        )
        self.submit_plan(accepted=accepted, device_filter={"bogus": ["x"]})
        self.assertIsNone(accepted.values)

    def test_unexpected_check_error_clears_the_accepted_plan(self):
        accepted = self.planner.AcceptedPlan()
        self.submit_plan(accepted=accepted, device_filter={"role": ["leaf"]})
        self.assertIsNotNone(accepted.values)
        with mock.patch.object(self.planner, "_checked_plan", side_effect=ValueError("NUL byte")):
            with self.assertRaises(ValueError):
                self.submit_plan(accepted=accepted, device_filter={"role": ["leaf"]})
        self.assertIsNone(accepted.values)

    def create_agent(self, name):
        """Return a saved AI Agent with a chat model."""
        integration, _ = ExternalIntegration.objects.get_or_create(
            name="Planner LLM", defaults={"remote_url": "https://llm.example.com"}
        )
        provider, _ = apps.get_model(AI_MODELS_APP, "AIProvider").objects.get_or_create(
            name="Planner provider", defaults={"external_integration": integration}
        )
        model, _ = apps.get_model(AI_MODELS_APP, "AIModel").objects.get_or_create(
            provider=provider, name="planner-model"
        )
        return apps.get_model(AI_MODELS_APP, "AIAgent").objects.create(
            name=name, system_prompt="Plan labs.", model=model
        )

    def bind_tool(self, agent, name, **fields):
        """Enable the AI Tool record of the name with the fields, and bind it to the agent."""
        record, _ = apps.get_model(AI_MODELS_APP, "AITool").objects.update_or_create(
            name=name, defaults={"enabled": True, **fields}
        )
        apps.get_model(AI_MODELS_APP, "AIAgentTool").objects.create(agent=agent, ai_tool=record)

    def test_refused_bindings_names_each_binding_that_is_not_on_the_allow_list(self):
        agent = self.create_agent("Lab planner")
        registered = {
            "kind": self.kinds.REGISTERED,
            "module": self.planner.ai_tools.__name__,
            "writable": False,
            "job": None,
        }
        for name in self.planner.PLANNER_TOOLS:
            self.bind_tool(agent, name, **registered)
        self.assertEqual(self.planner._refused_bindings(agent), [])  # pylint: disable=protected-access
        self.bind_tool(agent, "clab_list_host_images", **registered)
        tools = apps.get_model(AI_MODELS_APP, "AITool").objects
        tools.filter(name="clab_list_labs").update(module="other_app.ai_tools")
        tools.filter(name="clab_get_lab_inspect").update(kind=self.kinds.JOB)
        tools.filter(name="clab_list_unmapped_devices").update(job=lab_job("InspectLab"))
        self.bind_tool(agent, "clab_deploy_lab", kind=self.kinds.JOB, module=LAB_JOBS_MODULE, job=lab_job("DeployLab"))
        self.assertEqual(
            self.planner._refused_bindings(agent),  # pylint: disable=protected-access
            ["clab_deploy_lab", "clab_get_lab_inspect", "clab_list_host_images", "clab_list_labs"]
            + ["clab_list_unmapped_devices"],
        )

    def test_has_subagents_refuses_an_agent_with_a_subagent(self):
        supervisor, specialist = self.create_agent("Lab planner"), self.create_agent("Device finder")
        self.assertFalse(self.planner._has_subagents(supervisor))  # pylint: disable=protected-access
        apps.get_model(AI_MODELS_APP, "AIAgentSubagent").objects.create(parent=supervisor, subagent=specialist)
        self.assertTrue(self.planner._has_subagents(supervisor))  # pylint: disable=protected-access
