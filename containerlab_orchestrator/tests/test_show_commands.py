"""Tests for the allow list of show commands and the exec helpers."""

import ast
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings
from nautobot.apps.testing import TestCase

from containerlab_orchestrator import show_commands
from containerlab_orchestrator.constants import APP_NAME
from containerlab_orchestrator.show_commands import (
    COMMAND_PATTERN,
    DEFAULT_COMMANDS,
    DENY_WORDS,
    EXEC_RESULT_MESSAGE,
    SETTING_COMMAND_MESSAGE,
    SETTING_DENIED_MESSAGE,
    SETTING_KIND_MESSAGE,
    SETTING_TYPE_MESSAGE,
    ExecResult,
    allowed_commands,
    exec_command_line,
    exec_result,
)
from containerlab_orchestrator.tests.test_app_config import DEFAULT_SETTINGS

APP_PACKAGE = "containerlab_orchestrator"
APP_DIR = Path(show_commands.__file__).resolve().parent
AI_MODELS_PACKAGE = "nautobot_ai_models"
LAB_CHECK_MODULES = ("show_commands.py", "lab_check.py", "check_rules.py", "check_agent_tools.py")
"""The lab check modules that must load with no AI module."""


def with_extra_commands(value):
    """Return an override of the app settings with extra_show_commands set to the value."""
    return override_settings(PLUGINS_CONFIG={APP_NAME: {**DEFAULT_SETTINGS, "extra_show_commands": value}})


def imported_names(path):
    """Return the module names that the file imports, with each name of a `from` import as a possible submodule."""
    names = set()
    for statement in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(statement, ast.Import):
            names.update(alias.name for alias in statement.names)
        elif isinstance(statement, ast.ImportFrom) and statement.module:
            names.add(statement.module)
            names.update(f"{statement.module}.{alias.name}" for alias in statement.names)
    return names


def app_module_path(name):
    """Return the file of the app module with the name, or None if it is not an app module."""
    parts = name.split(".")
    if parts[0] != APP_PACKAGE:
        return None
    base = APP_DIR.joinpath(*parts[1:])
    for path in (base.with_suffix(".py"), base / "__init__.py"):
        if parts[1:] and path.is_file():
            return path
    return None


class LabCheckImportsTestCase(TestCase):
    """Test that the lab check modules load with no AI module."""

    def test_lab_check_modules_import_no_ai_module(self):
        pending = [APP_DIR / name for name in LAB_CHECK_MODULES]
        seen = set()
        while pending:
            path = pending.pop()
            if path in seen:
                continue
            seen.add(path)
            names = imported_names(path)
            with self.subTest(module=path.name):
                self.assertFalse({name for name in names if name.split(".")[0] == AI_MODELS_PACKAGE})
            pending.extend(filter(None, map(app_module_path, names)))
        self.assertIn(APP_DIR / "topology.py", seen)


class AllowedCommandsTestCase(TestCase):
    """Test the allow list of each node kind."""

    def test_allowed_commands_joins_the_defaults_and_the_setting_for_the_kind_group(self):
        setting = {
            "ceos": ["  show ip route | json ", "show version | json"],
            "srl": ["show system lldp neighbor | as json", "show acl summary"],
            "nokia_srlinux": ["show platform chassis | as json", " show acl summary"],
        }
        with with_extra_commands(setting):
            self.assertEqual(allowed_commands("ceos"), (*DEFAULT_COMMANDS["ceos"], "show ip route | json"))
            self.assertEqual(allowed_commands("Ceos"), allowed_commands("ceos"))
            srlinux = (*DEFAULT_COMMANDS["srlinux"], "show acl summary", "show platform chassis | as json")
            self.assertEqual(allowed_commands("srl"), srlinux)
            self.assertEqual(allowed_commands("nokia_srlinux"), srlinux)
            self.assertEqual(allowed_commands("linux"), ())

    def test_allowed_commands_returns_the_defaults_with_an_empty_setting(self):
        with with_extra_commands({}):
            self.assertEqual(allowed_commands("ceos"), DEFAULT_COMMANDS["ceos"])
            self.assertEqual(allowed_commands("srl"), DEFAULT_COMMANDS["srlinux"])

    def test_allowed_commands_rejects_a_kind_with_no_wrapper_and_a_bad_command(self):
        cases = {
            "a list": (["show version | json"], SETTING_TYPE_MESSAGE),
            "a string list": ({"ceos": "show version | json"}, SETTING_TYPE_MESSAGE),
            "an integer command": ({"ceos": [1]}, SETTING_TYPE_MESSAGE),
            "a kind with no wrapper": (
                {"linux": ["show version"]},
                SETTING_KIND_MESSAGE.format(kind="linux"),
            ),
        }
        for command in (
            "configure terminal",
            "show run | redirect flash:x",
            "show version; reload",
            "show 'version'",
            'show "version"',
            "show version\nreload",
            "show interfaces Ethernet1:1",
            "show version | json | json",
            "show version | text",
            "show",
        ):
            cases[repr(command)] = ({"ceos": [command]}, SETTING_COMMAND_MESSAGE.format(command=command))
        for case, (setting, message) in cases.items():
            with self.subTest(case=case):
                with with_extra_commands(setting):
                    for kind in ("ceos", "linux"):
                        with self.assertRaises(ImproperlyConfigured) as context:
                            allowed_commands(kind)
                        self.assertEqual(str(context.exception), message)

    def test_allowed_commands_rejects_a_command_with_a_deny_word(self):
        for command in (
            "show running-config",
            "show startup-config",
            "show tech-support",
            "show management api http-commands key",
            "show Running-Config | json",
            "show run",
            "show runn",
            "show running",
            "show running-conf",
            "show run all",
            "show start",
            "show startup",
            "show tech",
            "show conf",
            "show snmp community",
            "show snmp comm",
            "show RUN | json",
            "show hist",
            "show aa",
            "show fl",
        ):
            with self.subTest(command=command):
                with with_extra_commands({"srl": [command]}):
                    with self.assertRaises(ImproperlyConfigured) as context:
                        allowed_commands("srl")
                self.assertEqual(str(context.exception), SETTING_DENIED_MESSAGE.format(command=command))

    def test_default_commands_pass_the_pattern_and_the_deny_list(self):
        self.assertEqual(set(DEFAULT_COMMANDS), set(show_commands.KIND_GROUPS.values()))
        for group, commands in DEFAULT_COMMANDS.items():
            for command in commands:
                with self.subTest(group=group, command=command):
                    self.assertTrue(COMMAND_PATTERN.fullmatch(command))
                    self.assertFalse([word for word in DENY_WORDS if word in command.lower()])
        with with_extra_commands({}):
            self.assertEqual(allowed_commands("ceos"), DEFAULT_COMMANDS["ceos"])
            self.assertEqual(allowed_commands("srl"), DEFAULT_COMMANDS["srlinux"])
        with with_extra_commands({"ceos": list(DEFAULT_COMMANDS["ceos"]), "srl": list(DEFAULT_COMMANDS["srlinux"])}):
            self.assertEqual(allowed_commands("ceos"), DEFAULT_COMMANDS["ceos"])
            self.assertEqual(allowed_commands("srl"), DEFAULT_COMMANDS["srlinux"])


class ExecHelpersTestCase(TestCase):
    """Test the command line and the result of one exec call."""

    def test_exec_command_line_quotes_the_command_and_refuses_a_command_off_the_list(self):
        with with_extra_commands({"srl": ["show acl summary"]}):
            self.assertEqual(
                exec_command_line("ceos", "show lldp neighbors | json"),
                "Cli -p 15 -c 'show lldp neighbors | json'",
            )
            self.assertEqual(
                exec_command_line("nokia_srlinux", "show version | as json"), "sr_cli 'show version | as json'"
            )
            self.assertEqual(exec_command_line("SRL", "show acl summary"), "sr_cli 'show acl summary'")
            for kind, command in (
                ("ceos", "show running-config"),
                ("ceos", " show version | json"),
                ("ceos", "show acl summary"),
                ("linux", "show version | json"),
            ):
                with self.subTest(kind=kind, command=command):
                    with self.assertRaises(ValueError):
                        exec_command_line(kind, command)

    def test_exec_result_reads_one_result_and_rejects_each_other_shape(self):
        item = {"cmd": ["sr_cli", "show version | as json"], "return-code": 1, "stdout": "out", "stderr": "err"}
        self.assertEqual(
            exec_result({"clab-lab1-srl1": [item, {**item, "return-code": 0}]}, "srl1"),
            ExecResult(return_code=1, stdout="out", stderr="err"),
        )
        bad_shapes = {
            "empty": {},
            "two keys": {"a": [item], "b": [item]},
            "empty list": {"a": []},
            "a dict value": {"a": item},
            "an item that is not a dict": {"a": ["text"]},
            "no return code": {"a": [{"stdout": "", "stderr": ""}]},
            "no stdout": {"a": [{"return-code": 0, "stderr": ""}]},
            "no stderr": {"a": [{"return-code": 0, "stdout": ""}]},
            "a text return code": {"a": [{**item, "return-code": "0"}]},
            "a bool return code": {"a": [{**item, "return-code": True}]},
            "a null stdout": {"a": [{**item, "stdout": None}]},
            "a list stderr": {"a": [{**item, "stderr": []}]},
            "a list": [item],
            "null": None,
        }
        for case, response in bad_shapes.items():
            with self.subTest(case=case):
                with self.assertRaises(ValueError) as context:
                    exec_result(response, "srl1")
                self.assertEqual(str(context.exception), EXEC_RESULT_MESSAGE.format(node="srl1"))
