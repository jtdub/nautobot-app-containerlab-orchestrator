"""The report of a lab check: the node skip reasons, the lab result, the write to the lab, and the exec tool steps.

This module imports no AI module, so the app loads it when the AI integration is off.
"""

import json
import re
from collections import Counter

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from nautobot.apps.config import get_app_settings_or_config

from containerlab_orchestrator.choices import LabStatusChoices
from containerlab_orchestrator.clab_client import ClabApiError
from containerlab_orchestrator.constants import APP_NAME, HOST_TIMEOUT_MESSAGE, TEXT_LIMIT
from containerlab_orchestrator.deploy import lock_lab
from containerlab_orchestrator.inspection import read_containers
from containerlab_orchestrator.mapper import resolve_mapping
from containerlab_orchestrator.models import LabNode
from containerlab_orchestrator.show_commands import WRAPPERS, allowed_commands, exec_command_line, exec_result
from containerlab_orchestrator.topology import (
    SRL_KINDS,
    _name_problem,
    _node_order,
    _visible_device_pks,
    linkable_cables,
)

CHECKS = ("lldp", "interface", "bgp", "ospf")
"""The checks of each node, in report order."""

PASS = "pass"  # noqa: S105
FAIL = "fail"
SKIPPED = "skipped"
ERROR = "error"
INCOMPLETE = "incomplete"

ROW_RESULTS = (PASS, FAIL, SKIPPED, ERROR)
"""The results of one check row."""

NOT_DEPLOYED_MESSAGE = "Lab {lab} is {status}. Show commands run only on a Deployed lab."
"""The answer for a show command on a lab that is not Deployed."""

NO_NODE_MESSAGE = "Lab {lab} has no node {node}."
"""The answer for a show command on a node that the lab does not have."""

NO_COMMANDS_MESSAGE = "Node {node} has kind {kind}, which has no allowed show commands."
"""The reason for a stub node or a node of a kind with no CLI wrapper."""

REFUSED_COMMAND_MESSAGE = "The command is not allowed on node {node}. Allowed commands: {commands}."
"""The answer of an exec tool for a command that is not on the allow list of the node kind."""

NO_DEVICE_MESSAGE = "Node {node} has no device in Nautobot."
"""The reason for a node whose device was deleted."""

HIDDEN_DEVICE_MESSAGE = "You cannot view the device of node {node}."
"""The reason for a node whose device the user cannot view."""

NOT_RUNNING_MESSAGE = "Node {node} does not run on the host."
"""The reason for a node with no running container."""

CHECK_LAB_DELETED_MESSAGE = "Lab {lab} was deleted during the check. The Job wrote no report."
"""The error for a lab row that is gone when the report is written."""

CHECK_CHANGED_MESSAGE = "Lab {lab} changed during the check. The Job wrote no report. Run the Job again."
"""The error for a lab that changed or left the Deployed status during the check."""

TOO_MANY_NODES_MESSAGE = (
    "Lab {lab} has {count} nodes to check. The limit is {limit}. Raise the max_check_nodes setting."
)
"""The error for a lab with more checkable nodes than the max_check_nodes setting allows."""

NODE_LIMIT_SETTING_MESSAGE = "The max_check_nodes setting must be an integer of 1 or more."
"""The error for a max_check_nodes setting that is not valid."""

CEOS_PORT = re.compile(r"eth(\d+)(?:_(\d+))?")
"""A ceos container interface name ethA or breakout port ethA_B, which the node calls EthernetA or EthernetA/B."""

SRL_PORT = re.compile(r"e(\d+)-(\d+)")
"""An SR Linux container interface name eA-B, which the node calls ethernet-A/B."""


def _has_commands(node):
    """Return True if the kind of the node has a CLI wrapper."""
    return node.kind.lower() in WRAPPERS


def skip_reason(node, running_names, visible_device_ids):
    """Return the reason that the node is not checkable, or "" for a checkable node.

    The order of the reasons is: stub, no device, device that the user cannot view, kind with no wrapper, not running.

    Args:
        node: The LabNode row.
        running_names: The node names that run on the host now.
        visible_device_ids: The pks of the devices that the user can view.
    """
    if node.is_stub:
        return NO_COMMANDS_MESSAGE.format(node=node.node_name, kind=node.kind)
    if node.device_id is None:
        return NO_DEVICE_MESSAGE.format(node=node.node_name)
    if node.device_id not in visible_device_ids:
        return HIDDEN_DEVICE_MESSAGE.format(node=node.node_name)
    if not _has_commands(node):
        return NO_COMMANDS_MESSAGE.format(node=node.node_name, kind=node.kind)
    if node.node_name not in running_names:
        return NOT_RUNNING_MESSAGE.format(node=node.node_name)
    return ""


def live_states(client, lab):
    """Return the container state of each node name that the host lists for the lab. Write nothing.

    Raises:
        ValidationError: If the inspect call fails, as `read_containers` raises it.
    """
    return {
        container["nodeName"]: container.get("state")
        for container in read_containers(client, lab).containers
        if isinstance(container, dict) and isinstance(container.get("nodeName"), str)
    }


def checkable_nodes(lab, user, running_names):
    """Return the checkable nodes of the lab, and one skipped row for each other node, in node name order.

    A node whose device the user cannot view is not checkable. `lab_intent` with the same arguments has a key for
    each checkable node.

    Args:
        lab: The lab.
        user: The user whose view permission on devices limits the check, or None for no limit.
        running_names: The node names that run on the host now.
    """
    lab_nodes = list(lab.lab_nodes.order_by("node_name"))
    visible_device_ids = _visible_device_pks({node.device_id for node in lab_nodes if node.device_id}, user)
    nodes = []
    rows = []
    for node in lab_nodes:
        reason = skip_reason(node, running_names, visible_device_ids)
        if reason:
            rows.append(
                {
                    "node": node.node_name,
                    "check": "",
                    "subject": node.node_name,
                    "result": SKIPPED,
                    "reason": reason,
                    "command": "",
                    "return_code": None,
                }
            )
        else:
            nodes.append(node)
    return nodes, rows


def check_node_limit(lab, count):
    """Refuse a check of more nodes than the max_check_nodes setting allows.

    Raises:
        ImproperlyConfigured: If the setting is not an integer of 1 or more.
        ValidationError: If the count is more than the setting.
    """
    limit = get_app_settings_or_config(APP_NAME, "max_check_nodes")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ImproperlyConfigured(NODE_LIMIT_SETTING_MESSAGE)
    if count > limit:
        raise ValidationError(TOO_MANY_NODES_MESSAGE.format(lab=lab, count=count, limit=limit))


def nos_name(kind, container_name):
    """Return the name of the interface on the node.

    A ceos ethA is EthernetA, a ceos breakout port ethA_B is EthernetA/B, and an SR Linux eA-B is ethernet-A/B.
    """
    kind = kind.lower()
    if kind == "ceos" and (match := CEOS_PORT.fullmatch(container_name)):
        return f"Ethernet{match[1]}/{match[2]}" if match[2] else f"Ethernet{match[1]}"
    if kind in SRL_KINDS and (match := SRL_PORT.fullmatch(container_name)):
        return f"ethernet-{match[1]}/{match[2]}"
    return container_name


def _peer_intents(pairs, nodes, running_names, container_names):
    """Return the peer intent of each linked interface, with the builder rule that a link needs a valid name on each end."""
    peers = {}
    for pair in pairs:
        ends = [pair.local, pair.far] if pair.internal else [pair.local]
        if any(_name_problem(end, container_names) for end in ends):
            continue
        if not pair.internal:
            peers[pair.local] = {"stub": True, "device": pair.far.parent.name, "interface": pair.far.name}
            continue
        for end, far in ((pair.local, pair.far), (pair.far, pair.local)):
            far_node = nodes[far.parent.pk]
            peers[end] = {
                "node": far_node.node_name,
                "device": far_node.device.name,
                "interface": far.name,
                "nos_name": nos_name(far_node.kind, container_names[far]),
                "checkable": not skip_reason(far_node, running_names, nodes.keys()),
            }
    return peers


def _visible_nodes(lab, user):
    """Return the lab nodes that are not stubs and have a device that the user can view, by device pk."""
    device_nodes = list(lab.lab_nodes.filter(is_stub=False, device__isnull=False).select_related("device"))
    visible_device_ids = _visible_device_pks({node.device_id for node in device_nodes}, user)
    return {node.device_id: node for node in device_nodes if node.device_id in visible_device_ids}


def lab_intent(lab, user, running_names):
    """Return the Nautobot intent of each checkable node of the lab, by node name.

    The intent uses the cable rules of the topology builder. A node whose device the user cannot view gets no intent,
    and as a peer it is `{"hidden": true}`, with no name. A stub peer gives the outside device and interface.

    Args:
        lab: The lab.
        user: The user whose view permission on devices limits the intent, or None for no limit.
        running_names: The node names that run on the host now.

    Raises:
        ImproperlyConfigured: If a device has no mapping and the default_node_mapping setting is not valid.
    """
    nodes = _visible_nodes(lab, user)
    devices = sorted((node.device for node in nodes.values()), key=_node_order)
    mappings = {device.pk: resolve_mapping(device) for device in devices}
    pairs, container_names = linkable_cables(devices, mappings, user, [])
    linked = {end for pair in pairs for end in (pair.local, pair.far)}
    peers = {
        interface: {"hidden": True}
        for interface in container_names.keys() - linked
        if not _name_problem(interface, container_names)
    }
    peers.update(_peer_intents(pairs, nodes, running_names, container_names))
    intent = {
        node.node_name: {"node": node.node_name, "device": node.device.name, "kind": node.kind, "interfaces": []}
        for node in sorted(nodes.values(), key=lambda node: node.node_name)
        if not skip_reason(node, running_names, nodes.keys())
    }
    for interface, peer in peers.items():
        node = nodes[interface.parent.pk]
        if node.node_name in intent:
            intent[node.node_name]["interfaces"].append(
                {
                    "name": interface.name,
                    "container_name": container_names[interface],
                    "nos_name": nos_name(node.kind, container_names[interface]),
                    "enabled": interface.enabled,
                    "mgmt_only": interface.mgmt_only,
                    "peer": peer,
                }
            )
    return intent


def intent_text(intent):
    """Return the intent as JSON text of TEXT_LIMIT characters or less, and True if the text is cut."""
    text = json.dumps(intent)
    return text[:TEXT_LIMIT], len(text) > TEXT_LIMIT


def lab_result(rows, checkable_count):
    """Return fail if a row failed, else incomplete if no node is checkable or a row is an error, else pass."""
    results = {row["result"] for row in rows}
    if FAIL in results:
        return FAIL
    if not checkable_count or ERROR in results:
        return INCOMPLETE
    return PASS


def report(rows, checkable_count, agent_name, job_result_id, checked_at):
    """Return the report that the lab stores in `last_check`.

    Args:
        rows: The check rows, in node order and then check order.
        checkable_count: The count of nodes that the Job checked.
        agent_name: The name of the agent of the run.
        job_result_id: The ID of the Job Result of the run.
        checked_at: The aware time of the check.
    """
    counts = Counter(row["result"] for row in rows)
    return {
        "result": lab_result(rows, checkable_count),
        "checked_at": checked_at.isoformat(),
        "agent": str(agent_name),
        "job_result_id": str(job_result_id),
        "counts": {result: counts[result] for result in ROW_RESULTS},
        "checks": rows,
    }


def write_check_report(lab, check_report, started_last_updated):
    """Store the report on the locked lab row, and keep its last update time.

    Raises:
        ValidationError: If the lab row is gone, changed after the start of the check, or is not Deployed.
    """
    with transaction.atomic():
        locked = lock_lab(lab, CHECK_LAB_DELETED_MESSAGE)
        if locked.last_updated != started_last_updated or locked.status.name != LabStatusChoices.DEPLOYED:
            raise ValidationError(CHECK_CHANGED_MESSAGE.format(lab=lab))
        locked.last_check = check_report
        locked.save(update_fields=["last_check"])


def show_command_refusal(lab, user, node, command):
    """Return the node row of the lab and the refusal text of the exec tools for a stripped command.

    The order of the checks is: Deployed lab, node in the lab that the user can view, stub or kind with no wrapper,
    allow list.

    Returns:
        A tuple of the node row, or None, and the refusal text. The text is empty when the command can run.
    """
    if lab.status.name != LabStatusChoices.DEPLOYED:
        return None, NOT_DEPLOYED_MESSAGE.format(lab=lab.name, status=lab.status.name)
    lab_node = LabNode.objects.restrict(user, "view").filter(lab=lab, node_name=node).first()
    if lab_node is None:
        return None, NO_NODE_MESSAGE.format(lab=lab.name, node=node)
    if lab_node.is_stub or not _has_commands(lab_node):
        return lab_node, NO_COMMANDS_MESSAGE.format(node=lab_node.node_name, kind=lab_node.kind)
    try:
        commands = allowed_commands(lab_node.kind)
    except ImproperlyConfigured as error:
        return lab_node, str(error)
    if command not in commands:
        return lab_node, REFUSED_COMMAND_MESSAGE.format(node=lab_node.node_name, commands=", ".join(commands))
    return lab_node, ""


def show_command_output(client, lab, lab_node, command, limit):
    """Run an allowed command on the node, close the client, and return the answer text and the return code.

    The answer is JSON with each text cut at `limit` characters, or the error text. The return code is None on an error.
    """
    try:
        response = client.exec(lab.name, lab_node.node_name, exec_command_line(lab_node.kind, command))
        result = exec_result(response, lab_node.node_name)
    except ClabApiError as error:
        if error.timed_out and not error.connection_closed:
            return HOST_TIMEOUT_MESSAGE.format(host=lab.host.name), None
        return error.message, None
    except ValueError as error:
        return str(error), None
    finally:
        client.close()
    answer = {
        "lab": lab.name,
        "node": lab_node.node_name,
        "command": command,
        "return_code": result.return_code,
        "stdout": result.stdout[:limit],
        "stderr": result.stderr[:limit],
        "stdout_truncated": len(result.stdout) > limit,
        "stderr_truncated": len(result.stderr) > limit,
    }
    return json.dumps(answer), result.return_code
