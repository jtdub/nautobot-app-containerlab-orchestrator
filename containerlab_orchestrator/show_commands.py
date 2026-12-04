"""The show commands that the app may run on a lab node, and the exec helpers.

The exec endpoint of clab-api-server splits the command line with shlex and runs it with no shell. So each kind
needs a CLI wrapper, and only exact commands of the allow list run. This module imports no AI module.
"""

import re
import shlex
from typing import NamedTuple

from django.core.exceptions import ImproperlyConfigured
from nautobot.apps.config import get_app_settings_or_config

from containerlab_orchestrator.constants import APP_NAME
from containerlab_orchestrator.topology import SRL_KINDS

WRAPPERS = {"ceos": ("Cli", "-p", "15", "-c"), **{kind: ("sr_cli",) for kind in sorted(SRL_KINDS)}}
"""The CLI program and its options that run one show command in a node of each kind."""

KIND_GROUPS = {"ceos": "ceos", **{kind: "srlinux" for kind in sorted(SRL_KINDS)}}
"""The command list of each kind. The SR Linux kinds share one list."""

DEFAULT_COMMANDS = {
    "ceos": (
        "show lldp neighbors | json",
        "show interfaces status | json",
        "show ip bgp summary | json",
        "show ip ospf neighbor | json",
        "show version | json",
    ),
    "srlinux": (
        "show system lldp neighbor | as json",
        "show interface brief | as json",
        "show network-instance default protocols bgp neighbor | as json",
        "show network-instance default protocols ospf neighbor | as json",
        "show version | as json",
    ),
}
"""The show commands of each command list that need no setting."""

COMMAND_PATTERN = re.compile(r"^show [A-Za-z0-9 ._/-]+( \| (json|as json))?$")
"""The form of an allowed command. Only a last `| json` or `| as json` pipe is allowed, so no command writes a file."""

DENY_WORDS = ("config", "secret", "password", "key", "tech-support", "aaa", "history", "file", "flash", "bash")
"""Words that the lowercase text of an allowed command must not hold."""

PROTECTED_WORDS = ("running-config", "startup-config", "tech-support", "configuration", "configure", "community")
"""Words that no word of an allowed command may start, as with DENY_WORDS.

The CLI accepts a short form of a word, such as `show run`.
"""

JSON_SUFFIX = re.compile(r" \| (json|as json)$")
"""The JSON tail of a command, which the check of short forms ignores."""

SETTING_TYPE_MESSAGE = "extra_show_commands: the value must map each kind to a list of commands."
"""The error for an extra_show_commands value that is not a mapping of lists of text."""

SETTING_KIND_MESSAGE = "extra_show_commands: kind {kind} has no CLI wrapper. Use ceos, nokia_srlinux, or srl."
"""The error for an extra_show_commands kind with no wrapper."""

SETTING_COMMAND_MESSAGE = "extra_show_commands: the command {command!r} is not a show command that the app allows."
"""The error for an extra_show_commands command that does not match COMMAND_PATTERN."""

SETTING_DENIED_MESSAGE = (
    "extra_show_commands: the command {command!r} can show the config or secrets of the node. "
    "The app does not allow it."
)
"""The error for an extra_show_commands command that holds a word of DENY_WORDS."""

EXEC_RESULT_MESSAGE = (
    "Node {node} gave no usable exec result. Its kind may not support exec, or the exec failed on the host."
)
"""The error for an exec response that does not hold one result."""


class ExecResult(NamedTuple):
    """The result of one command in one node."""

    return_code: int
    stdout: str
    stderr: str


def _is_denied(command):
    """Return True if the command holds a word of DENY_WORDS, or a short form of a word of either list."""
    text = command.lower()
    if any(word in text for word in DENY_WORDS):
        return True
    words = JSON_SUFFIX.sub("", text).split()[1:]
    return any(refused.startswith(word) for word in words for refused in (*PROTECTED_WORDS, *DENY_WORDS))


def _extra_commands():
    """Return the extra_show_commands setting as a mapping of each command list to its stripped commands.

    Raises:
        ImproperlyConfigured: If the setting has a bad shape, a kind with no wrapper, or a command that is not allowed.
    """
    setting = get_app_settings_or_config(APP_NAME, "extra_show_commands")
    if not isinstance(setting, dict):
        raise ImproperlyConfigured(SETTING_TYPE_MESSAGE)
    extra = {}
    for kind, commands in setting.items():
        if not isinstance(commands, list) or not all(isinstance(command, str) for command in commands):
            raise ImproperlyConfigured(SETTING_TYPE_MESSAGE)
        group = KIND_GROUPS.get(kind.lower()) if isinstance(kind, str) else None
        if group is None:
            raise ImproperlyConfigured(SETTING_KIND_MESSAGE.format(kind=kind))
        for command in (command.strip() for command in commands):
            if not COMMAND_PATTERN.fullmatch(command):
                raise ImproperlyConfigured(SETTING_COMMAND_MESSAGE.format(command=command))
            if _is_denied(command):
                raise ImproperlyConfigured(SETTING_DENIED_MESSAGE.format(command=command))
            extra.setdefault(group, []).append(command)
    return extra


def allowed_commands(kind):
    """Return the exact show commands that may run on a node of the kind, or () for a kind with no wrapper.

    Raises:
        ImproperlyConfigured: If the extra_show_commands setting is not valid.
    """
    extra = _extra_commands()
    group = KIND_GROUPS.get(kind.lower())
    if group is None:
        return ()
    return tuple(dict.fromkeys((*DEFAULT_COMMANDS[group], *extra.get(group, ()))))


def exec_command_line(kind, command):
    """Return the command line that runs the show command in the CLI of the kind.

    Raises:
        ValueError: If the command is not on the allow list of the kind.
    """
    if command not in allowed_commands(kind):
        raise ValueError(f"The command {command!r} is not allowed on kind {kind}.")
    return shlex.join([*WRAPPERS[kind.lower()], command])


def exec_result(response, node):
    """Return the first result of an exec response for one node.

    Raises:
        ValueError: With EXEC_RESULT_MESSAGE, if the response does not hold exactly one container with a result.
    """
    results = next(iter(response.values())) if isinstance(response, dict) and len(response) == 1 else None
    item = results[0] if isinstance(results, list) and results else None
    if isinstance(item, dict):
        return_code, stdout, stderr = item.get("return-code"), item.get("stdout"), item.get("stderr")
        valid_code = isinstance(return_code, int) and not isinstance(return_code, bool)
        if valid_code and isinstance(stdout, str) and isinstance(stderr, str):
            return ExecResult(return_code, stdout, stderr)
    raise ValueError(EXEC_RESULT_MESSAGE.format(node=node))
