"""Tests for the allow list of show commands and the exec helpers."""

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from containerlab_orchestrator import show_commands
from containerlab_orchestrator.constants import APP_NAME
from containerlab_orchestrator.show_commands import (
    COMMAND_PATTERN,
    DEFAULT_COMMANDS,
    DENY_WORDS,
    SETTING_COMMAND_MESSAGE,
    SETTING_DENIED_MESSAGE,
    SETTING_KIND_MESSAGE,
    SETTING_TYPE_MESSAGE,
    allowed_commands,
)
from containerlab_orchestrator.tests.test_app_config import DEFAULT_SETTINGS


def with_extra_commands(value):
    """Return an override of the app settings with extra_show_commands set to the value."""
    return override_settings(PLUGINS_CONFIG={APP_NAME: {**DEFAULT_SETTINGS, "extra_show_commands": value}})


class AllowedCommandsTestCase(SimpleTestCase):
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
