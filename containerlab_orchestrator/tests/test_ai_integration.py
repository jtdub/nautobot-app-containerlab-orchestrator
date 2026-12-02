"""Tests for the switch and the hook that give the lab tools to nautobot-ai-models."""

import ast
import importlib
import unittest
from pathlib import Path
from unittest import mock

from django.apps import apps
from django.test import SimpleTestCase, override_settings

from containerlab_orchestrator import ai_integration
from containerlab_orchestrator.ai_integration import (
    AI_JOB_TOOLS_MODULE,
    AI_MODELS_APP,
    NOT_INSTALLED_WARNING,
    register_ai_integration,
)
from containerlab_orchestrator.constants import APP_NAME
from containerlab_orchestrator.tests.test_app_config import DEFAULT_SETTINGS

APP_DIR = Path(ai_integration.__file__).resolve().parent
AI_MODULES = {"ai_tools.py", "ai_job_tools.py", "ai_planner.py", "ai_agent_run.py", "ai_checker.py"}
"""The only app modules that may import nautobot_ai_models."""


def with_setting(value):
    """Return an override of the app settings with enable_ai_integration set to the value."""
    return override_settings(PLUGINS_CONFIG={APP_NAME: {**DEFAULT_SETTINGS, "enable_ai_integration": value}})


class RegisterAIIntegrationTestCase(SimpleTestCase):
    """Call register_ai_integration with each value of the setting, with and without nautobot-ai-models."""

    def register(self, setting, installed):
        """Call the hook with the setting and the installed state, and return the patched import_module."""
        with with_setting(setting), mock.patch.object(ai_integration.apps, "is_installed", return_value=installed):
            with mock.patch.object(ai_integration, "import_module") as import_module:
                register_ai_integration(apps.get_app_config(APP_NAME))
        return import_module

    def test_register_ai_integration_imports_nothing_when_the_setting_is_off(self):
        with self.assertNoLogs(ai_integration.logger):
            self.register(False, installed=True).assert_not_called()

    def test_register_ai_integration_imports_nothing_when_the_setting_is_not_true(self):
        for value in ("True", 1, "yes"):
            with self.subTest(value=value):
                self.register(value, installed=True).assert_not_called()

    def test_register_ai_integration_imports_nothing_when_ai_models_is_not_installed(self):
        with self.assertLogs(ai_integration.logger, level="WARNING") as logs:
            self.register(True, installed=False).assert_not_called()
        self.assertEqual([record.getMessage() for record in logs.records], [NOT_INSTALLED_WARNING])

    def test_register_ai_integration_imports_the_checker_in_order(self):
        with mock.patch.object(ai_integration.apps, "is_installed", return_value=True) as is_installed:
            with with_setting(True), mock.patch.object(ai_integration, "import_module") as import_module:
                with mock.patch.object(ai_integration, "nautobot_database_ready"):
                    register_ai_integration(apps.get_app_config(APP_NAME))
        is_installed.assert_called_once_with(AI_MODELS_APP)
        self.assertEqual(
            import_module.call_args_list,
            [
                mock.call("containerlab_orchestrator.ai_tools"),
                mock.call("containerlab_orchestrator.ai_planner"),
                mock.call("containerlab_orchestrator.ai_checker"),
                mock.call("containerlab_orchestrator.ai_job_tools"),
            ],
        )

    @unittest.skipUnless(apps.is_installed(AI_MODELS_APP), "The handler needs nautobot-ai-models.")
    def test_register_ai_integration_connects_the_handler_only_when_the_setting_is_on_and_ai_models_is_installed(self):
        app_config = apps.get_app_config(APP_NAME)
        write_job_tools = importlib.import_module(AI_JOB_TOOLS_MODULE).write_job_tools
        for setting, installed, connected in ((False, True, False), (True, False, False), (True, True, True)):
            with self.subTest(setting=setting, installed=installed):
                with (
                    with_setting(setting),
                    mock.patch.object(ai_integration.apps, "is_installed", return_value=installed),
                ):
                    with mock.patch.object(ai_integration, "nautobot_database_ready") as database_ready:
                        register_ai_integration(app_config)
                if connected:
                    database_ready.connect.assert_called_once_with(write_job_tools, sender=app_config)
                else:
                    database_ready.connect.assert_not_called()

    def test_only_the_ai_modules_import_nautobot_ai_models(self):
        modules = [path for path in APP_DIR.rglob("*.py") if "tests" not in path.relative_to(APP_DIR).parts]
        self.assertIn(APP_DIR / "ai_integration.py", modules)
        importers = set()
        for path in modules:
            for statement in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(statement, ast.Import):
                    names = [alias.name for alias in statement.names]
                elif isinstance(statement, ast.ImportFrom):
                    names = [statement.module or ""]
                else:
                    continue
                if any(name.split(".")[0] == AI_MODELS_APP for name in names):
                    importers.add(path.name)
        self.assertIn("ai_tools.py", importers)
        self.assertLessEqual(importers, AI_MODULES)
