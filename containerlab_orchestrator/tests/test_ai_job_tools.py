"""Tests for the AI Tool records of the lab Jobs that migrate writes for nautobot-ai-models."""

import importlib
import unittest
from unittest import mock

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import override_settings
from nautobot.apps.config import get_app_settings_or_config
from nautobot.apps.testing import TestCase
from nautobot.extras.models import Job

from containerlab_orchestrator.ai_integration import AI_MODELS_APP, ENABLE_AI_INTEGRATION
from containerlab_orchestrator.constants import APP_NAME
from containerlab_orchestrator.jobs import REPLACE_HELP
from containerlab_orchestrator.sync import LAB_JOBS_MODULE
from containerlab_orchestrator.tests.fixtures import grant_permission

TOOL_JOBS = {
    "clab_build_lab_topology": "BuildLabTopology",
    "clab_inspect_lab": "InspectLab",
    "clab_deploy_lab": "DeployLab",
    "clab_redeploy_lab": "RedeployLab",
    "clab_destroy_lab": "DestroyLab",
}
"""The name of each Job tool record, and the class name of the lab Job that it starts."""

WRITABLE_TOOLS = {"clab_deploy_lab", "clab_redeploy_lab", "clab_destroy_lab"}
"""The Job tool records that change a containerlab host."""


def lab_job(class_name):
    """Return the Job row of the lab Job class."""
    return Job.objects.get(module_name=LAB_JOBS_MODULE, job_class_name=class_name)


def with_new_tools_enabled(value):
    """Return an override of the nautobot-ai-models settings with new_tools_enabled set to the value."""
    ai_models_settings = {**settings.PLUGINS_CONFIG[AI_MODELS_APP], "new_tools_enabled": value}
    return override_settings(PLUGINS_CONFIG={**settings.PLUGINS_CONFIG, AI_MODELS_APP: ai_models_settings})


@unittest.skipUnless(apps.is_installed(AI_MODELS_APP), "The Job tool records need nautobot-ai-models.")
class AIJobToolsTestCase(TestCase):
    """Give the tests the Job tool module and the nautobot-ai-models names, which exist only with the extra."""

    @classmethod
    def setUpClass(cls):
        """Import the Job tool module and the nautobot-ai-models helpers."""
        super().setUpClass()
        cls.ai_job_tools = importlib.import_module("containerlab_orchestrator.ai_job_tools")
        agents = importlib.import_module(f"{AI_MODELS_APP}.services.agents")
        cls.job_refusal = staticmethod(agents._job_refusal)  # pylint: disable=protected-access
        cls.kinds = importlib.import_module(f"{AI_MODELS_APP}.choices").AIToolKindChoices
        cls.ai_tool_model = apps.get_model(AI_MODELS_APP, "AITool")

    def write_job_tools(self, **kwargs):
        """Call write_job_tools as the database ready signal does."""
        self.ai_job_tools.write_job_tools(sender=None, **kwargs)


class MigrateJobToolsTestCase(AIJobToolsTestCase):
    """Read the records that the migrate of the test database wrote."""

    def test_migrate_wrote_the_job_records_when_the_setting_is_on(self):
        records = self.ai_tool_model.objects.filter(kind=self.kinds.JOB, name__startswith="clab_")
        if get_app_settings_or_config(APP_NAME, ENABLE_AI_INTEGRATION) is True:
            self.assertEqual(
                {record.name: record.job.job_class_name for record in records.select_related("job")}, TOOL_JOBS
            )
        else:
            self.assertFalse(records.exists())


class WriteJobToolsTestCase(AIJobToolsTestCase):
    """Call write_job_tools on a database with no clab_* AI Tool record."""

    def setUp(self):
        """Delete the clab_* AI Tool records that the migrate wrote."""
        super().setUp()
        self.ai_tool_model.objects.filter(name__startswith="clab_").delete()

    def records(self):
        """Return the clab_* AI Tool records by name."""
        return {record.name: record for record in self.ai_tool_model.objects.filter(name__startswith="clab_")}

    def test_write_job_tools_creates_a_job_record_for_each_lab_job(self):
        self.write_job_tools()
        records = self.records()
        self.assertEqual(set(records), set(TOOL_JOBS))
        for name, record in records.items():
            with self.subTest(name=name):
                self.assertEqual(record.kind, self.kinds.JOB)
                self.assertEqual(record.job, lab_job(TOOL_JOBS[name]))
                self.assertIsNone(record.git_repository)
                self.assertEqual(record.module, LAB_JOBS_MODULE)
                self.assertEqual(record.argument_schema, {})
                self.assertEqual(record.definition_fingerprint, "")
                self.assertIsNotNone(record.last_seen_at)
                record.validated_save()

    def test_write_job_tools_does_nothing_when_the_state_has_no_ai_tool_model(self):
        def get_model(app_label, model_name):
            if app_label == AI_MODELS_APP:
                raise LookupError(model_name)
            return Job

        self.write_job_tools(apps=mock.Mock(get_model=mock.Mock(side_effect=get_model)))
        self.assertEqual(self.records(), {})

    def test_deploy_redeploy_and_destroy_records_are_writable(self):
        self.write_job_tools()
        for name, record in self.records().items():
            with self.subTest(name=name):
                self.assertEqual(record.writable, name in WRITABLE_TOOLS)
                self.assertEqual(record.advertised_read_only, name not in WRITABLE_TOOLS)

    def test_job_record_description_starts_with_the_job_description_and_gives_the_argument_shape(self):
        self.write_job_tools()
        for name, record in self.records().items():
            with self.subTest(name=name):
                self.assertTrue(record.description.startswith(record.job.description))
                self.assertIn(self.ai_job_tools.ARGUMENT_SHAPE, record.description)
        self.assertIn(REPLACE_HELP, self.records()["clab_deploy_lab"].description)

    def test_writable_job_records_are_created_disabled(self):
        with with_new_tools_enabled(True):
            self.write_job_tools()
        for name in WRITABLE_TOOLS:
            with self.subTest(name=name):
                self.assertFalse(self.records()[name].enabled)

    def test_read_only_job_records_follow_new_tools_enabled(self):
        for value in (True, False):
            with self.subTest(new_tools_enabled=value):
                self.ai_tool_model.objects.filter(name__startswith="clab_").delete()
                with with_new_tools_enabled(value):
                    self.write_job_tools()
                records = self.records()
                self.assertEqual(records["clab_build_lab_topology"].enabled, value)
                self.assertEqual(records["clab_inspect_lab"].enabled, value)

    def test_write_job_tools_keeps_a_changed_enabled_and_writable(self):
        self.write_job_tools()
        self.ai_tool_model.objects.filter(name="clab_deploy_lab").update(enabled=True, writable=False)
        self.ai_tool_model.objects.filter(name="clab_inspect_lab").update(enabled=False, writable=True)
        self.write_job_tools()
        records = self.records()
        self.assertEqual((records["clab_deploy_lab"].enabled, records["clab_deploy_lab"].writable), (True, False))
        self.assertEqual((records["clab_inspect_lab"].enabled, records["clab_inspect_lab"].writable), (False, True))

    def test_write_job_tools_skips_a_missing_job(self):
        missing = {**self.ai_job_tools.JOB_TOOLS, "MissingLab": ("clab_missing_lab", False)}
        with mock.patch.object(self.ai_job_tools, "JOB_TOOLS", missing):
            with self.assertLogs(self.ai_job_tools.logger, level="WARNING") as logs:
                self.write_job_tools()
        self.assertEqual(set(self.records()), set(TOOL_JOBS))
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [self.ai_job_tools.MISSING_JOB_WARNING % ("MissingLab", "clab_missing_lab")],
        )

    def test_write_job_tools_leaves_a_record_of_another_kind_or_job(self):
        other_kind = self.ai_tool_model.objects.create(name="clab_build_lab_topology", kind=self.kinds.REGISTERED)
        other_job = self.ai_tool_model.objects.create(
            name="clab_deploy_lab", kind=self.kinds.JOB, job=lab_job("InspectLab"), enabled=True
        )
        with self.assertLogs(self.ai_job_tools.logger, level="WARNING") as logs:
            self.write_job_tools()
        records = self.records()
        self.assertEqual(
            (records["clab_build_lab_topology"].kind, records["clab_build_lab_topology"].job),
            (
                self.kinds.REGISTERED,
                None,
            ),
        )
        self.assertEqual(
            (records["clab_deploy_lab"].job, records["clab_deploy_lab"].enabled), (lab_job("InspectLab"), True)
        )
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [self.ai_job_tools.OTHER_RECORD_WARNING % tool.name for tool in (other_kind, other_job)],
        )

    def test_write_job_tools_adds_a_deleted_record_again(self):
        self.write_job_tools()
        self.ai_tool_model.objects.filter(name="clab_destroy_lab").delete()
        self.write_job_tools()
        record = self.records()["clab_destroy_lab"]
        self.assertEqual((record.job, record.writable, record.enabled), (lab_job("DestroyLab"), True, False))

    def test_job_tool_refuses_a_user_without_run_job_permission(self):
        job = lab_job("DeployLab")
        job.enabled = True
        job.save()
        user = get_user_model().objects.create_user(username="agent-user")
        self.assertEqual(self.job_refusal(job, user), f"You do not have permission to run '{job.name}'.")
        grant_permission(user, Job, "run")
        user = get_user_model().objects.get(pk=user.pk)
        self.assertIsNone(self.job_refusal(job, user))
