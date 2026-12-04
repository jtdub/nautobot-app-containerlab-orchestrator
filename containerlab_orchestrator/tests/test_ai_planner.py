"""Tests for the checks of the lab plan that an AI agent submits to the Plan Lab From Request Job."""

import importlib
import importlib.util
import threading
import unittest
import uuid
from unittest import mock

from celery.exceptions import SoftTimeLimitExceeded
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from nautobot.apps.choices import JobResultStatusChoices, LogLevelChoices
from nautobot.apps.testing import TransactionTestCase, create_job_result_and_run_job
from nautobot.dcim.models import Device, Location
from nautobot.extras.models import DynamicGroup, ExternalIntegration, JobResult, ObjectChange, Status
from nautobot.extras.registry import registry

from containerlab_orchestrator.ai_integration import AI_MODELS_APP, AI_PLANNER_MODULE
from containerlab_orchestrator.build import BUILT_STATUS_MESSAGE, TOO_MANY_DEVICES_MESSAGE, build_lab
from containerlab_orchestrator.choices import LabStatusChoices
from containerlab_orchestrator.clab_client import ClabApiClient
from containerlab_orchestrator.constants import APP_NAME
from containerlab_orchestrator.jobs import NO_CHANGE_MESSAGE
from containerlab_orchestrator.models import ContainerlabHost, Lab
from containerlab_orchestrator.selection import (
    EMPTY_SELECTION_MESSAGE,
    HIDDEN_DEVICES_MESSAGE,
    MATCH_ALL_GROUP_MESSAGE,
    NOT_DEVICE_GROUP_MESSAGE,
)
from containerlab_orchestrator.subnets import NO_FREE_SUBNET_MESSAGE, POOL_SETTING_MESSAGE
from containerlab_orchestrator.sync import LAB_JOBS_MODULE
from containerlab_orchestrator.tests import test_jobs
from containerlab_orchestrator.tests.fixtures import (
    create_containerlab_hosts,
    create_lab_devices,
    create_lab_statuses,
    create_labs,
    grant_permission,
)
from containerlab_orchestrator.tests.test_ai_job_tools import lab_job
from containerlab_orchestrator.tests.test_app_config import DEFAULT_SETTINGS
from containerlab_orchestrator.tests.test_topology import TopologyTestCase
from containerlab_orchestrator.validators import CIDR_MESSAGE

NEW_SUBNET = "172.20.30.0/24"
"""A subnet that no lab on clab01 uses."""
FREE_SUBNET = "172.20.0.0/24"
"""The first /24 of the default pool that no lab on clab01 uses."""
HOST_TABLE = ContainerlabHost._meta.db_table
"""The table that the Job locks before it saves the lab."""
AI_AGENT_RUN_MODULE = "containerlab_orchestrator.ai_agent_run"
"""The module of the shared agent run steps. It imports nautobot_ai_models, so the tests import it late."""


SCRIPTED_USAGE = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
"""The token usage of each answer of the scripted chat model."""


def scripted_chat_model(messages, model="planner-model", with_usage=True, provider=""):
    """Return a fake chat model that answers with the messages in order and accepts any tool binding.

    The callbacks get `model` as the model ID, and `provider`, if given, as the ls_provider value. With `with_usage`,
    each answer with no token usage gets SCRIPTED_USAGE.
    """
    fake_chat_models = importlib.import_module("langchain_core.language_models.fake_chat_models")
    message_class = importlib.import_module("langchain_core.messages").AIMessage

    class ScriptedChatModel(fake_chat_models.GenericFakeChatModel):  # pylint: disable=too-few-public-methods
        """A GenericFakeChatModel with a model ID, whose bind_tools returns the model, so that an agent can use it."""

        model: str
        provider: str = ""

        def bind_tools(self, tools, *, tool_choice=None, **kwargs):  # pylint: disable=unused-argument
            """Return the model with no change."""
            return self

        def _get_ls_params(self, stop=None, **kwargs):
            """Return the tracing values, with `provider` as ls_provider if it is given."""
            params = super()._get_ls_params(stop=stop, **kwargs)
            return {**params, "ls_provider": self.provider} if self.provider else params

    answers = [message_class(message) if isinstance(message, str) else message for message in messages]
    if with_usage:
        answers = [
            answer.model_copy(update={"usage_metadata": answer.usage_metadata or SCRIPTED_USAGE}) for answer in answers
        ]
    return ScriptedChatModel(messages=iter(answers), model=model, provider=provider)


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
        cls.agent_run = importlib.import_module(AI_AGENT_RUN_MODULE)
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

    def test_accepted_plan_value_keeps_the_same_dynamic_group_instance(self):
        group = DynamicGroup.objects.create(
            name="Lab leaves", content_type=ContentType.objects.get_for_model(Device), filter={"role": ["leaf"]}
        )
        accepted = self.planner.AcceptedPlan()
        accepted.accept({"name": "lab-new", "dynamic_group": group})
        self.assertIs(accepted.value["dynamic_group"], group)
        self.assertIs(accepted.values["dynamic_group"], group)

    def test_submit_lab_plan_names_the_free_subnet_tool_of_the_job(self):
        tool = self.planner._submit_tool(  # pylint: disable=protected-access
            self.hosts[0], self.user, self.planner.AcceptedPlan(), self.tool
        )
        self.assertIn("a management subnet from free_mgmt_subnet_on_host", tool.description)
        self.assertNotIn("clab_free_mgmt_subnet", tool.description)

    def test_unexpected_check_error_clears_the_accepted_plan(self):
        accepted = self.planner.AcceptedPlan()
        self.submit_plan(accepted=accepted, device_filter={"role": ["leaf"]})
        self.assertIsNotNone(accepted.values)
        with mock.patch.object(self.planner, "_checked_plan", side_effect=ValueError("NUL byte")):
            with self.assertRaises(ValueError):
                self.submit_plan(accepted=accepted, device_filter={"role": ["leaf"]})
        self.assertIsNone(accepted.values)

    @staticmethod
    def create_agent(name):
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

    @staticmethod
    def bind_tool(agent, name, **fields):
        """Enable the AI Tool record of the name with the fields, and bind it to the agent."""
        record, _ = apps.get_model(AI_MODELS_APP, "AITool").objects.update_or_create(
            name=name, defaults={"enabled": True, **fields}
        )
        apps.get_model(AI_MODELS_APP, "AIAgentTool").objects.create(agent=agent, ai_tool=record)

    def test_refused_bindings_names_each_binding_that_is_not_on_the_allow_list(self):
        agent = self.create_agent("Lab planner")
        for name in self.planner.PLANNER_TOOLS:
            bind_registered_tool(agent, name)
        self.assertEqual(self.planner._refused_bindings(agent), [])  # pylint: disable=protected-access
        bind_registered_tool(agent, "clab_list_host_images")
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


def bind_registered_tool(agent, name):
    """Bind the read-only AI Tool of the name that this app registers to the agent."""
    kinds = importlib.import_module(f"{AI_MODELS_APP}.choices").AIToolKindChoices
    module = importlib.import_module(AI_AGENT_RUN_MODULE).ai_tools.__name__
    AIPlannerTestCase.bind_tool(agent, name, kind=kinds.REGISTERED, module=module, writable=False, job=None)


def submit_call(**arguments):
    """Return an AI message that calls submit_lab_plan for a leaf lab, with the arguments changed."""
    plan = {"name": "lab-new", "mgmt_subnet": NEW_SUBNET, "device_filter": {"role": ["leaf"]}, **arguments}
    return tool_call("submit_lab_plan", plan)


def tool_call(name, arguments):
    """Return an AI message that calls the tool of the name with the arguments."""
    message_class = importlib.import_module("langchain_core.messages").AIMessage
    return message_class("", tool_calls=[{"name": name, "args": arguments, "id": f"call-{name}"}])


def job_user(username, skip=(), add_constraints=None, change_constraints=None):
    """Return a new user with the permissions of the Job, except the actions or the objects in `skip`."""
    user = AIPlannerTestCase.planner_user(username)
    lab_constraints = {"add": add_constraints, "view": None, "change": change_constraints}
    for action, constraints in lab_constraints.items():
        if action not in skip:
            grant_permission(user, Lab, action, constraints=constraints)
    for target, model in (("host", ContainerlabHost), ("agent", apps.get_model(AI_MODELS_APP, "AIAgent"))):
        if target not in skip:
            grant_permission(user, model, "view")
    return user


@unittest.skipUnless(
    apps.is_installed(AI_MODELS_APP) and importlib.util.find_spec("langchain") is not None,
    "The planner needs the ai-agents extra.",
)
class PlanLabFromRequestJobBase(TransactionTestCase):
    """Run the Plan Lab From Request Job with a scripted chat model. The agent runs tools on other threads."""

    @classmethod
    def setUpClass(cls):
        """Skip when the app did not register the Job, then import the planner."""
        if f"{AI_PLANNER_MODULE}.PlanLabFromRequest" not in registry["jobs"]:
            raise unittest.SkipTest("The Job is registered only when enable_ai_integration is True.")
        super().setUpClass()
        cls.planner = importlib.import_module(AI_PLANNER_MODULE)
        cls.agent_run = importlib.import_module(AI_AGENT_RUN_MODULE)

    def setUp(self):
        """Create the hosts, the devices, the labs, an agent, and a user with all permissions of the Job."""
        super().setUp()
        create_lab_statuses()
        self.lab_devices = create_lab_devices()
        self.hosts = create_containerlab_hosts()
        create_labs(self.hosts, self.lab_devices)
        self.agent = AIPlannerTestCase.create_agent("Lab planner")
        self.user = job_user("planner")
        self.chat_model_for = None

    def run_job(self, messages=None, user=None, chat_models=None):
        """Run the Job on clab01 with the agent, the user, and a chat model that answers with the messages.

        With no messages, the model submits a leaf lab plan, then answers. `chat_models` replaces the model of the
        agent and of each fallback model, in this order.
        """
        chat_models = chat_models or [scripted_chat_model(messages or [submit_call(), "Done."])]
        with mock.patch(f"{AI_MODELS_APP}.services.agents.chat_model_for", side_effect=chat_models) as chat_model_for:
            job_result = create_job_result_and_run_job(
                AI_PLANNER_MODULE,
                "PlanLabFromRequest",
                username=(user or self.user).username,
                lab_request="Two leaf switches.",
                host=self.hosts[0].pk,
                agent=self.agent.pk,
            )
        self.chat_model_for = chat_model_for
        return job_result

    @staticmethod
    def worker_connection():
        """Return a list of the thread IDs that close the connection, and a connection mock that adds to it."""
        closed_on = []

        def close_worker_connection():
            closed_on.append(threading.get_ident())
            connection.close()

        return closed_on, mock.Mock(**{"close.side_effect": close_worker_connection})

    def assert_refused(self, job_result, message):
        """Check that the Job failed with the message, made no lab, and called no model."""
        self.assert_failed_with(job_result, message)
        self.chat_model_for.assert_not_called()

    def assert_failed_with(self, job_result, message):
        """Check that the Job failed with the message and made no lab."""
        self.assertJobResultStatus(job_result, JobResultStatusChoices.STATUS_FAILURE)
        self.assertIn(message, test_jobs.BuildLabTopologyJobTestCase.messages(job_result, LogLevelChoices.LOG_FAILURE))
        self.assertFalse(Lab.objects.filter(name="lab-new").exists())


class PlanLabFromRequestJobTestCase(PlanLabFromRequestJobBase):
    """Plan, save, and build a lab with the Job, and refuse the runs that the Job must not do."""

    def test_job_makes_a_planned_lab_owned_by_the_user_then_builds_it(self):
        closed_on, worker_connection = self.worker_connection()
        fake_model = importlib.import_module("langchain_core.language_models.fake_chat_models").GenericFakeChatModel
        messages = [tool_call("free_mgmt_subnet_on_host", {}), submit_call(mgmt_subnet=FREE_SUBNET), "Done."]
        generate_answer = fake_model._generate  # pylint: disable=protected-access
        with (
            mock.patch.object(self.planner, "build_lab", wraps=build_lab) as build,
            mock.patch.object(self.planner, "connection", worker_connection),
            mock.patch.object(self.planner, "free_mgmt_subnet", wraps=self.planner.free_mgmt_subnet) as free_subnet,
            mock.patch.object(fake_model, "_generate", autospec=True, side_effect=generate_answer) as generate,
        ):
            job_result = self.run_job(messages)
        self.assertJobResultStatus(job_result)
        free_subnet.assert_called_once_with(self.hosts[0])
        first_message = generate.call_args_list[0].args[1][-1].content
        self.assertEqual(first_message, self.planner.FIRST_MESSAGE.format(host="clab01", request="Two leaf switches."))
        self.assertEqual(build.call_args.args[0].status.name, LabStatusChoices.PLANNED)
        lab = Lab.objects.get(name="lab-new")
        self.assertEqual(
            (lab.owner, lab.status.name, lab.mgmt_subnet), (self.user, LabStatusChoices.BUILT, FREE_SUBNET)
        )
        self.assertEqual(set(lab.lab_nodes.values_list("node_name", flat=True)), {"leaf1", "leaf2"})
        made = self.planner.MADE_LAB_MESSAGE.format(lab=lab, host=lab.host, subnet=FREE_SUBNET, nodes=2, links=0)
        success = job_result.job_log_entries.get(log_level=LogLevelChoices.LOG_SUCCESS, message=made)
        self.assertEqual(success.log_object, str(lab))
        self.assertEqual(len(closed_on), 2)
        self.assertNotIn(threading.get_ident(), closed_on)

    def test_job_logs_unmapped_devices_and_stub_nodes_with_counts_and_caps(self):
        leaf1, spine1 = self.lab_devices["leaf1"], self.lab_devices["spine1"]
        TopologyTestCase.connect(
            TopologyTestCase.add_interfaces(leaf1, "Ethernet1")[0],
            TopologyTestCase.add_interfaces(spine1, "Ethernet1")[0],
        )
        with mock.patch.object(self.planner, "REPORT_NAME_LIMIT", 1):
            job_result = self.run_job()
        info = test_jobs.BuildLabTopologyJobTestCase.messages(job_result, LogLevelChoices.LOG_INFO)
        self.assertIn(self.planner.UNMAPPED_MESSAGE.format(count=2, names="leaf1"), info)
        self.assertIn(self.planner.STUB_MESSAGE.format(count=1, names="stub-spine1"), info)

    def test_job_with_a_request_that_matches_no_device_makes_no_lab(self):
        no_match = submit_call(device_filter={"name": ["no-such-device"]})
        job_result = self.run_job([no_match, "No device matches the request."])
        answer = "```\nNo device matches the request.\n```"
        self.assert_failed_with(job_result, self.planner.NO_PLAN_MESSAGE.format(answer=answer))

    def test_last_answer_is_cut_to_2000_characters_in_a_code_block(self):
        job_result = self.run_job(["x" * 2500])
        answer = f"```\n{'x' * 2000}\n```"
        self.assertIn(
            self.planner.LAST_ANSWER_MESSAGE.format(answer=answer),
            test_jobs.BuildLabTopologyJobTestCase.messages(job_result, LogLevelChoices.LOG_INFO),
        )

    def test_job_refuses_an_agent_with_a_binding_off_the_allow_list_before_a_model_call(self):
        AIPlannerTestCase.bind_tool(
            self.agent, "clab_deploy_lab", kind="job", module=LAB_JOBS_MODULE, job=lab_job("DeployLab")
        )
        job_result = self.run_job()
        allowed = ", ".join(sorted(self.planner.PLANNER_TOOLS))
        message = self.planner.REFUSED_BINDINGS_MESSAGE.format(
            agent=self.agent, names="clab_deploy_lab", allowed=allowed
        )
        self.assert_refused(job_result, message)
        apps.get_model(AI_MODELS_APP, "AIAgentTool").objects.filter(agent=self.agent).delete()
        specialist = AIPlannerTestCase.create_agent("Device finder")
        apps.get_model(AI_MODELS_APP, "AIAgentSubagent").objects.create(parent=self.agent, subagent=specialist)
        job_result = self.run_job()
        self.assert_refused(job_result, self.planner.SUBAGENTS_MESSAGE.format(agent=self.agent))

    def test_job_starts_no_lab_job_and_calls_no_host(self):
        lab_job_results = JobResult.objects.filter(job_model__module_name=LAB_JOBS_MODULE)
        result_count = lab_job_results.count()
        with mock.patch.object(ClabApiClient, "__init__", return_value=None) as client:
            job_result = self.run_job()
        self.assertJobResultStatus(job_result)
        client.assert_not_called()
        self.assertEqual(lab_job_results.count(), result_count)

    def test_job_refuses_a_user_without_add_view_or_change_on_lab(self):
        for action in ("add", "view", "change"):
            with self.subTest(action=action):
                job_result = self.run_job(user=job_user(f"no-{action}", skip=[action]))
                self.assert_refused(job_result, self.planner.LAB_PERMISSION_MESSAGE)

    def test_job_refuses_a_user_who_cannot_view_the_host_or_the_agent(self):
        for target in ("host", "agent"):
            with self.subTest(target=target):
                job_result = self.run_job(user=job_user(f"no-{target}", skip=[target]))
                self.assert_refused(job_result, self.planner.HIDDEN_INPUT_MESSAGE)

    def test_job_makes_no_lab_when_the_add_constraint_does_not_match(self):
        user = job_user("other-labs-only", add_constraints={"name": "other-lab"})
        self.assert_failed_with(self.run_job(user=user), self.planner.ADD_CONSTRAINT_MESSAGE)
        user = job_user("no-build", change_constraints={"name": "other-lab"})
        no_build = NO_CHANGE_MESSAGE.format(lab="lab-new", verb="build")
        self.assert_failed_with(self.run_job(user=user), no_build)

    def test_job_refuses_when_a_budget_of_the_agent_or_a_fallback_model_is_spent(self):
        fallback = apps.get_model(AI_MODELS_APP, "AIModel").objects.create(
            provider=self.agent.model.provider, name="fallback-model"
        )
        apps.get_model(AI_MODELS_APP, "AIAgentFallback").objects.create(agent=self.agent, model=fallback)
        budget_model = apps.get_model(AI_MODELS_APP, "AIUsageBudget")
        budgets = budget_model.objects
        grant_permission(self.user, budget_model, "view")
        for scope in ({"agent": self.agent}, {"model": self.agent.model}, {"model": fallback}):
            with self.subTest(scope=scope):
                budgets.all().delete()
                budget = budgets.create(name="Spent", period="day", token_limit=0, **scope)
                job_result = self.run_job()
                self.assert_refused(job_result, self.agent_run.BUDGET_MESSAGE.format(budgets=budget))
        budgets.all().delete()
        budgets.create(name="Visible", period="day", token_limit=0, agent=self.agent)
        budgets.create(name="Hidden", period="day", token_limit=0, model=fallback)
        user = job_user("some-budgets")
        grant_permission(user, budget_model, "view", constraints={"name": "Visible"})
        expected = [
            self.agent_run.BUDGET_MESSAGE.format(budgets="Visible"),
            self.agent_run.HIDDEN_BUDGETS_MESSAGE.format(count=1),
        ]
        self.assert_refused(self.run_job(user=user), " ".join(expected))

    def test_job_reports_a_missing_langchain_with_the_ai_agents_line(self):
        def missing_langchain():
            try:
                raise ImportError("No module named 'langchain'")
            except ImportError as error:
                raise ImproperlyConfigured("Install nautobot-ai-models[agents].") from error

        with mock.patch.object(self.planner, "require_langchain", side_effect=missing_langchain):
            job_result = self.run_job()
        message = self.agent_run.MISSING_PACKAGE_MESSAGE.format(error="ImportError: No module named 'langchain'")
        self.assert_failed_with(job_result, message)
        failures = test_jobs.BuildLabTopologyJobTestCase.messages(job_result, LogLevelChoices.LOG_FAILURE)
        self.assertFalse(any("nautobot-ai-models[agents]" in line for line in failures))

    def test_job_reports_an_agent_build_error_a_model_error_and_the_soft_time_limit(self):
        recursion_error = importlib.import_module("langgraph.errors").GraphRecursionError
        for patch, message in (
            ({"side_effect": self.planner.AgentBuildError("The agent is disabled.")}, "The agent is disabled."),
            (
                {"return_value": mock.Mock(**{"invoke.side_effect": ValueError("model down")})},
                self.agent_run.RUN_FAILED_MESSAGE.format(error_type="ValueError", error="model down"),
            ),
            (
                {"return_value": mock.Mock(**{"invoke.side_effect": SoftTimeLimitExceeded()})},
                self.planner.TIME_LIMIT_MESSAGE,
            ),
            (
                {"return_value": mock.Mock(**{"invoke.side_effect": recursion_error("Recursion limit reached.")})},
                self.planner.ITERATION_LIMIT_MESSAGE.format(max_iterations=self.agent.max_iterations),
            ),
        ):
            with self.subTest(message=message), mock.patch.object(self.planner, "build_agent", **patch):
                self.assert_failed_with(self.run_job(), message)

    def test_job_fails_and_says_a_plan_was_accepted_when_the_run_then_reaches_the_limit(self):
        type(self.agent).objects.filter(pk=self.agent.pk).update(max_iterations=4)
        free_subnet = tool_call("free_mgmt_subnet_on_host", {})
        job_result = self.run_job([submit_call(), free_subnet, free_subnet, free_subnet, "Done."])
        reason = self.agent_run.CALL_LIMIT_MESSAGE.format(max_iterations=4)
        self.assert_failed_with(
            job_result, self.planner.PLAN_NOT_FINISHED_MESSAGE.format(name="lab-new", reason=reason)
        )
        failures = test_jobs.BuildLabTopologyJobTestCase.messages(job_result, LogLevelChoices.LOG_FAILURE)
        self.assertNotIn(self.planner.ITERATION_LIMIT_MESSAGE.format(max_iterations=4), failures)

    def test_free_subnet_tool_answers_a_full_pool_and_a_bad_pool_setting(self):
        fake_model = importlib.import_module("langchain_core.language_models.fake_chat_models").GenericFakeChatModel
        generate_answer = fake_model._generate  # pylint: disable=protected-access
        closed_on = []

        def close_worker_connection():
            closed_on.append(threading.get_ident())
            connection.close()

        worker_connection = mock.Mock(**{"close.side_effect": close_worker_connection})
        for pool, tool_answer in (
            ("172.20.21.0/24", NO_FREE_SUBNET_MESSAGE.format(pool="172.20.21.0/24", host=self.hosts[0])),
            ("172.20.21.0/28", POOL_SETTING_MESSAGE),
        ):
            closed_on.clear()
            plugins_config = {**settings.PLUGINS_CONFIG, APP_NAME: {**DEFAULT_SETTINGS, "mgmt_subnet_pool": pool}}
            with (
                self.subTest(pool=pool),
                override_settings(PLUGINS_CONFIG=plugins_config),
                mock.patch.object(self.planner, "connection", worker_connection),
                mock.patch.object(fake_model, "_generate", autospec=True, side_effect=generate_answer) as generate,
            ):
                job_result = self.run_job([tool_call("free_mgmt_subnet_on_host", {}), "No subnet."])
                self.assertEqual(generate.call_args_list[1].args[1][-1].content, tool_answer)
                answer = "```\nNo subnet.\n```"
                self.assert_failed_with(job_result, self.planner.NO_PLAN_MESSAGE.format(answer=answer))
                self.assertEqual(len(closed_on), 1)
                self.assertNotIn(threading.get_ident(), closed_on)

    def test_job_takes_the_next_free_subnet_when_the_planned_one_is_now_in_use(self):
        checked_plan = self.planner._checked_plan  # pylint: disable=protected-access
        planned_status = Status.objects.get_for_model(Lab).get(name=LabStatusChoices.PLANNED)

        def checked_then_taken(*arguments):
            result = checked_plan(*arguments)
            Lab.objects.create(
                name="lab-taken", host=self.hosts[0], owner=self.user, status=planned_status, mgmt_subnet=NEW_SUBNET
            )
            return result

        with mock.patch.object(self.planner, "_checked_plan", side_effect=checked_then_taken):
            with CaptureQueriesContext(connection) as queries:
                job_result = self.run_job()
            self.assertJobResultStatus(job_result)
            host_locks = [query for query in queries if "FOR UPDATE" in query["sql"] and HOST_TABLE in query["sql"]]
            self.assertEqual(len(host_locks), 1)
            self.assertEqual(Lab.objects.get(name="lab-new").mgmt_subnet, FREE_SUBNET)
            self.assertIn(
                self.planner.SUBNET_CHANGED_MESSAGE.format(old=NEW_SUBNET, new=FREE_SUBNET),
                test_jobs.BuildLabTopologyJobTestCase.messages(job_result, LogLevelChoices.LOG_INFO),
            )
            Lab.objects.filter(name__in=["lab-new", "lab-taken"]).delete()
            with mock.patch.object(self.planner, "subnet_node_room", side_effect=[253, 1]):
                job_result = self.run_job()
            room = self.planner.ROOM_MESSAGE.format(subnet=FREE_SUBNET, room=1, count=2)
            self.assert_failed_with(job_result, room)
            Lab.objects.filter(name="lab-taken").delete()
            with override_settings(
                PLUGINS_CONFIG={
                    **settings.PLUGINS_CONFIG,
                    APP_NAME: {**DEFAULT_SETTINGS, "mgmt_subnet_pool": NEW_SUBNET},
                }
            ):
                job_result = self.run_job()
        self.assert_failed_with(job_result, NO_FREE_SUBNET_MESSAGE.format(pool=NEW_SUBNET, host=self.hosts[0]))

    def test_job_keeps_the_planned_lab_when_the_build_fails(self):
        with mock.patch.object(self.planner, "build_lab", side_effect=ValidationError(BUILT_STATUS_MESSAGE)):
            job_result = self.run_job()
        self.assertJobResultStatus(job_result, JobResultStatusChoices.STATUS_FAILURE)
        lab = Lab.objects.get(name="lab-new")
        self.assertEqual(lab.status.name, LabStatusChoices.PLANNED)
        failure = job_result.job_log_entries.get(log_level=LogLevelChoices.LOG_FAILURE, message=BUILT_STATUS_MESSAGE)
        self.assertEqual(failure.log_object, str(lab))

    def test_job_logs_the_build_warnings(self):
        def build_with_a_warning(lab, user):
            return build_lab(lab, user)._replace(warnings=["Check the cable of leaf1."])

        with mock.patch.object(self.planner, "build_lab", side_effect=build_with_a_warning):
            job_result = self.run_job()
        self.assertJobResultStatus(job_result)
        self.assertEqual(
            test_jobs.BuildLabTopologyJobTestCase.messages(job_result, LogLevelChoices.LOG_WARNING),
            ["Check the cable of leaf1."],
        )


class PlanLabFromRequestUsageTestCase(PlanLabFromRequestJobBase):
    """Check the AI Agent Thread and the AI Usage Records that each run of the Job writes."""

    def setUp(self):
        """Read the thread statuses, and add the thread and the records of the agent."""
        super().setUp()
        self.statuses = importlib.import_module(f"{AI_MODELS_APP}.choices").AIAgentThreadStatusChoices
        self.threads = apps.get_model(AI_MODELS_APP, "AIAgentThread").objects.filter(agent=self.agent)
        self.records = apps.get_model(AI_MODELS_APP, "AIUsageRecord").objects.filter(agent=self.agent)

    @staticmethod
    def warnings(job_result):
        """Return the warning log lines of the Job Result."""
        return test_jobs.BuildLabTopologyJobTestCase.messages(job_result, LogLevelChoices.LOG_WARNING)

    def test_job_writes_one_thread_with_status_completed(self):
        self.assertJobResultStatus(self.run_job())
        thread = self.threads.get()
        self.assertEqual(thread.status, self.statuses.COMPLETED)
        self.assertGreaterEqual(thread.finished_at, thread.started_at)

    def test_job_writes_one_usage_record_for_each_model_call(self):
        details = {"input_token_details": {"cache_read": 4}, "output_token_details": {"reasoning": 2}}
        first_usage = {**SCRIPTED_USAGE, **details}
        first_answer = submit_call().model_copy(update={"usage_metadata": first_usage})
        job_result = self.run_job([first_answer, "Done."])
        self.assertJobResultStatus(job_result)
        thread = self.threads.get()
        fields = ("thread", "model", "input_tokens", "output_tokens", "cached_input_tokens", "reasoning_tokens")
        self.assertEqual(
            list(self.records.order_by("recorded_at").values_list(*fields, "usage_payload")),
            [
                (thread.pk, self.agent.model.pk, 10, 5, 4, 2, first_usage),
                (thread.pk, self.agent.model.pk, 10, 5, 0, 0, SCRIPTED_USAGE),
            ],
        )
        self.assertEqual(self.warnings(job_result), [])

    def test_usage_record_names_the_fallback_model_that_answered(self):
        fallback = apps.get_model(AI_MODELS_APP, "AIModel").objects.create(
            provider=self.agent.model.provider, name="fallback-model"
        )
        apps.get_model(AI_MODELS_APP, "AIAgentFallback").objects.create(agent=self.agent, model=fallback)
        primary = scripted_chat_model([])
        answering = scripted_chat_model([submit_call(), "Done."], model="fallback-model")
        with mock.patch.object(type(primary), "_generate", side_effect=ValueError("The primary model is down.")):
            job_result = self.run_job(chat_models=[primary, answering])
        self.assertJobResultStatus(job_result)
        self.assertEqual(list(self.records.values_list("model__name", flat=True)), ["fallback-model"] * 2)
        self.assertEqual(self.warnings(job_result), [])

    def shared_name_fallback(self, agent_type, fallback_type):
        """Give the agent model the provider type, and add a fallback model of the same name on a new provider."""
        provider_model = apps.get_model(AI_MODELS_APP, "AIProvider")
        provider_model.objects.filter(pk=self.agent.model.provider.pk).update(provider_type=agent_type)
        other = provider_model.objects.create(
            name="Other provider",
            external_integration=self.agent.model.provider.external_integration,
            provider_type=fallback_type,
        )
        fallback = apps.get_model(AI_MODELS_APP, "AIModel").objects.create(provider=other, name="planner-model")
        apps.get_model(AI_MODELS_APP, "AIAgentFallback").objects.create(agent=self.agent, model=fallback)
        return fallback

    def test_ls_provider_picks_the_fallback_model_that_shares_the_name_of_the_agent_model(self):
        fallback = self.shared_name_fallback("openai", "anthropic")
        primary = scripted_chat_model([], provider="openai")
        answering = scripted_chat_model([submit_call(), "Done."], provider="anthropic")
        with mock.patch.object(type(primary), "_generate", side_effect=ValueError("The primary model is down.")):
            job_result = self.run_job(chat_models=[primary, answering])
        self.assertJobResultStatus(job_result)
        self.assertEqual(list(self.records.values_list("model", flat=True)), [fallback.pk] * 2)
        self.assertEqual(self.warnings(job_result), [])

    def test_shared_model_name_that_ls_provider_cannot_split_logs_one_warning(self):
        self.shared_name_fallback("openai", "openai_compatible")
        primary = scripted_chat_model([], provider="openai")
        answering = scripted_chat_model([submit_call(), "Done."], provider="openai")
        with mock.patch.object(type(primary), "_generate", side_effect=ValueError("The primary model is down.")):
            job_result = self.run_job(chat_models=[primary, answering])
        self.assertJobResultStatus(job_result)
        self.assertEqual(list(self.records.values_list("model", flat=True)), [self.agent.model.pk] * 2)
        shared = self.agent_run.SHARED_NAME_MESSAGE.format(name="planner-model", model=self.agent.model)
        self.assertEqual(self.warnings(job_result), [shared])

    def test_unknown_model_id_logs_one_warning(self):
        job_result = self.run_job(chat_models=[scripted_chat_model([submit_call(), "Done."], model="other-model")])
        self.assertJobResultStatus(job_result)
        self.assertEqual(list(self.records.values_list("model__name", flat=True)), ["planner-model"] * 2)
        unknown = self.agent_run.UNKNOWN_MODEL_MESSAGE.format(model_id="other-model", model=self.agent.model)
        self.assertEqual(self.warnings(job_result), [unknown])

    def test_thread_status_is_failed_when_the_model_call_raises_or_times_out(self):
        for error in (ValueError("model down"), SoftTimeLimitExceeded()):
            built = mock.Mock(**{"invoke.side_effect": error})
            with (
                self.subTest(error=type(error).__name__),
                mock.patch.object(self.planner, "build_agent", return_value=built),
            ):
                self.assertJobResultStatus(self.run_job(), JobResultStatusChoices.STATUS_FAILURE)
                thread = self.threads.get()
                self.assertEqual(thread.status, self.statuses.FAILED)
                self.assertGreaterEqual(thread.finished_at, thread.started_at)
                thread.delete()

    def test_thread_status_is_failed_when_the_run_fails_after_an_accepted_plan(self):
        type(self.agent).objects.filter(pk=self.agent.pk).update(max_iterations=4)
        free_subnet = tool_call("free_mgmt_subnet_on_host", {})
        job_result = self.run_job([submit_call(), free_subnet, free_subnet, free_subnet, "Done."])
        reason = self.agent_run.CALL_LIMIT_MESSAGE.format(max_iterations=4)
        self.assert_failed_with(
            job_result, self.planner.PLAN_NOT_FINISHED_MESSAGE.format(name="lab-new", reason=reason)
        )
        self.assertEqual(self.threads.get().status, self.statuses.FAILED)

    def test_a_thread_save_error_after_the_run_logs_a_warning_after_the_recorder_warnings(self):
        thread_model = apps.get_model(AI_MODELS_APP, "AIAgentThread")
        validated_save = thread_model.validated_save
        saves = []

        def save_then_fail(thread, *args, **kwargs):
            saves.append(thread.status)
            if len(saves) > 1:
                raise ValueError("database down")
            return validated_save(thread, *args, **kwargs)

        chat_model = scripted_chat_model([submit_call(), "Done."], model="other-model")
        with mock.patch.object(thread_model, "validated_save", autospec=True, side_effect=save_then_fail):
            job_result = self.run_job(chat_models=[chat_model])
        self.assertJobResultStatus(job_result)
        self.assertTrue(Lab.objects.filter(name="lab-new").exists())
        unknown = self.agent_run.UNKNOWN_MODEL_MESSAGE.format(model_id="other-model", model=self.agent.model)
        save_error = self.agent_run.THREAD_SAVE_ERROR_MESSAGE.format(error_type="ValueError", error="database down")
        self.assertEqual(self.warnings(job_result), [unknown, save_error])

    def test_a_usage_record_write_error_does_not_stop_the_run(self):
        with mock.patch(f"{AI_MODELS_APP}.services.usage.record", side_effect=ValueError("database down")):
            job_result = self.run_job()
        self.assertJobResultStatus(job_result)
        self.assertTrue(Lab.objects.filter(name="lab-new").exists())
        self.assertEqual(self.threads.get().status, self.statuses.COMPLETED)
        write_error = self.agent_run.WRITE_ERROR_MESSAGE.format(error_type="ValueError", error="database down")
        self.assertEqual(self.warnings(job_result), [write_error])

    def test_no_usage_metadata_logs_one_warning(self):
        job_result = self.run_job(chat_models=[scripted_chat_model([submit_call(), "Done."], with_usage=False)])
        self.assertJobResultStatus(job_result)
        self.assertFalse(self.records.exists())
        self.assertEqual(self.warnings(job_result), [self.agent_run.NO_USAGE_MESSAGE])

    def test_usage_with_a_missing_token_count_or_no_message_counts_as_no_usage(self):
        thread = apps.get_model(AI_MODELS_APP, "AIAgentThread").objects.create(agent=self.agent)
        recorder = self.agent_run.usage_recorder(thread, self.agent)
        outputs = importlib.import_module("langchain_core.outputs")
        answer = importlib.import_module("langchain_core.messages").AIMessage("Done.")
        no_output_tokens = answer.model_copy(update={"usage_metadata": {"input_tokens": 10, "total_tokens": 10}})
        generations = [[outputs.ChatGeneration(message=no_output_tokens)], [outputs.Generation(text="Done.")]]
        run_id = uuid.uuid4()
        recorder.on_chat_model_start({}, [], run_id=run_id, metadata={"ls_model_name": "planner-model"})
        recorder.on_llm_end(outputs.LLMResult(generations=generations), run_id=run_id)
        self.assertFalse(self.records.exists())
        self.assertEqual(recorder.warnings, {"usage": self.agent_run.NO_USAGE_MESSAGE})

    def test_spent_budget_counts_the_usage_of_an_earlier_run(self):
        budget_model = apps.get_model(AI_MODELS_APP, "AIUsageBudget")
        grant_permission(self.user, budget_model, "view")
        budget = budget_model.objects.create(name="Thirty tokens", period="day", token_limit=30, agent=self.agent)
        self.assertJobResultStatus(self.run_job())
        Lab.objects.filter(name="lab-new").delete()
        self.assert_refused(self.run_job(), self.agent_run.BUDGET_MESSAGE.format(budgets=budget))

    def test_usage_recorder_closes_its_connection_off_the_job_thread(self):
        closed_on, worker_connection = self.worker_connection()
        thread = apps.get_model(AI_MODELS_APP, "AIAgentThread").objects.create(agent=self.agent)
        recorder = self.agent_run.usage_recorder(thread, self.agent)
        outputs = importlib.import_module("langchain_core.outputs")
        answer = importlib.import_module("langchain_core.messages").AIMessage("Done.", usage_metadata=SCRIPTED_USAGE)
        run_id = uuid.uuid4()
        recorder.on_chat_model_start({}, [], run_id=run_id, metadata={"ls_model_name": "planner-model"})
        worker = threading.Thread(
            target=recorder.on_llm_end,
            args=(outputs.LLMResult(generations=[[outputs.ChatGeneration(message=answer)]]),),
            kwargs={"run_id": run_id},
        )
        with mock.patch(f"{AI_AGENT_RUN_MODULE}.connection", worker_connection):
            worker.start()
            worker.join()
        self.assertEqual(closed_on, [worker.ident])
        self.assertEqual(self.records.get().model, self.agent.model)
