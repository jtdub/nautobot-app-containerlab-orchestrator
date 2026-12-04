"""Read-only lab tools for nautobot-ai-models agents.

Only `register_ai_integration` imports this module: when `enable_ai_integration` is True and nautobot-ai-models is
installed. Each tool returns JSON text or one message. The docstrings are what the model reads.
"""

import json
import uuid

import yaml
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured, ValidationError
from nautobot.dcim.models import Device
from nautobot.extras.models import DynamicGroup
from nautobot_ai_models.tools import register_ai_tool

from containerlab_orchestrator.choices import LabStatusChoices
from containerlab_orchestrator.clab_client import ClabApiClient, ClabApiError
from containerlab_orchestrator.constants import TEXT_LIMIT
from containerlab_orchestrator.mapper import unmapped_devices
from containerlab_orchestrator.models import ContainerlabHost, Lab, LabNode
from containerlab_orchestrator.selection import select_devices, validate_device_filter
from containerlab_orchestrator.show_commands import WRAPPERS, allowed_commands, exec_command_line, exec_result
from containerlab_orchestrator.subnets import NO_FREE_SUBNET_MESSAGE, free_mgmt_subnet, subnet_pool
from containerlab_orchestrator.validators import validate_json_object

LAB_LIST_LIMIT = 50
"""The most labs that `clab_list_labs` returns."""

ITEM_LIST_LIMIT = 100
"""The most devices, groups, or images that a list tool returns."""

AI_TOOL_READ_TIMEOUT = 30
"""Seconds that the login and the request of a host tool wait for a response."""

NO_LAB_MESSAGE = "No lab with that ID that you can view."
"""The answer for a lab that does not exist or that the user cannot view. It names no lab."""

NO_HOST_MESSAGE = "No host with that name that you can view."
"""The answer for a host that does not exist or that the user cannot view. It names no host."""

HOST_TIMEOUT_MESSAGE = f"Host {{host}} did not answer in {AI_TOOL_READ_TIMEOUT} seconds."
"""The answer for a host that sends no response in time."""

IMAGE_LIST_MESSAGE = "Host {host} returned an image list that the tool cannot read."
"""The answer for an image list of the host that is not in the expected shape."""

NO_TOPOLOGY_MESSAGE = "Lab {lab} has no topology. Run Build Lab Topology."
"""The answer for a lab with no build."""

NO_INSPECT_MESSAGE = "Lab {lab} has no inspect result. Run Inspect Lab."
"""The answer for a lab with no inspect result."""

NOT_DEPLOYED_MESSAGE = "Lab {lab} is {status}. Show commands run only on a Deployed lab."
"""The answer for a show command on a lab that is not Deployed."""

NO_NODE_MESSAGE = "Lab {lab} has no node {node}."
"""The answer for a show command on a node that the lab does not have."""

NO_COMMANDS_MESSAGE = "Node {node} has kind {kind}, which has no allowed show commands."
"""The answer for a show command on a stub node or on a node of a kind with no CLI wrapper."""

REFUSED_COMMAND_MESSAGE = "The command is not allowed on node {node}. Allowed commands: {commands}."
"""The answer for a command that is not on the allow list of the node kind."""


def _viewable_lab(lab_id, user):
    """Return the lab with the ID if the user can view it, else None."""
    try:
        uuid.UUID(str(lab_id))
    except ValueError:
        return None
    return Lab.objects.restrict(user, "view").select_related("host", "status").filter(pk=lab_id).first()


def _without_startup_configs(topology_yaml):
    """Return the topology YAML with the startup-config key removed from each node."""
    topology = yaml.safe_load(topology_yaml) or {}
    nodes = (topology.get("topology") or {}).get("nodes") or {}
    for node in nodes.values():
        if isinstance(node, dict):
            node.pop("startup-config", None)
    return yaml.safe_dump(topology, sort_keys=False)


@register_ai_tool(writable=False, takes_user=True)
def clab_list_labs(*, user) -> str:
    """List the containerlab labs that you can view, with the ID, status, and host of each lab. Use the ID in the other lab tools."""
    labs = Lab.objects.restrict(user, "view").select_related("host", "status")
    total = labs.count()
    shown = [
        {"id": str(lab.pk), "name": lab.name, "status": lab.status.name, "host": lab.host.name}
        for lab in labs[:LAB_LIST_LIMIT]
    ]
    return json.dumps({"labs": shown, "count": len(shown), "more": total - len(shown)})


@register_ai_tool(writable=False, takes_user=True)
def clab_get_lab_topology(lab_id: str, *, user) -> str:
    """Return the containerlab topology YAML of one lab, without startup configs. Send the lab ID from clab_list_labs."""
    lab = _viewable_lab(lab_id, user)
    if lab is None:
        return NO_LAB_MESSAGE
    if not lab.topology_yaml:
        return NO_TOPOLOGY_MESSAGE.format(lab=lab.name)
    text = _without_startup_configs(lab.topology_yaml)
    return json.dumps(
        {
            "lab": lab.name,
            "host": lab.host.name,
            "topology_yaml": text[:TEXT_LIMIT],
            "truncated": len(text) > TEXT_LIMIT,
        }
    )


@register_ai_tool(writable=False, takes_user=True)
def clab_get_lab_inspect(lab_id: str, *, user) -> str:
    """Return the last inspect result of one lab: the node states from the containerlab host. Send the lab ID from clab_list_labs."""
    lab = _viewable_lab(lab_id, user)
    if lab is None:
        return NO_LAB_MESSAGE
    if not lab.last_inspect:
        return NO_INSPECT_MESSAGE.format(lab=lab.name)
    output = {"lab": lab.name, "host": lab.host.name, "last_inspect": lab.last_inspect, "truncated": False}
    text = json.dumps(lab.last_inspect)
    if len(text) > TEXT_LIMIT:
        del output["last_inspect"]
        output.update(last_inspect_text=text[:TEXT_LIMIT], truncated=True)
    return json.dumps(output)


@register_ai_tool(writable=False, takes_user=True)
def clab_list_unmapped_devices(lab_id: str, *, user) -> str:
    """List the devices of one lab that have no node mapping. A deploy makes a default node for each of them. Send the lab ID from clab_list_labs."""
    lab = _viewable_lab(lab_id, user)
    if lab is None:
        return NO_LAB_MESSAGE
    try:
        unmapped = unmapped_devices(select_devices(lab, user, refresh_group=False))
    except ValidationError as error:
        return " ".join(error.messages)
    except ImproperlyConfigured as error:
        return str(error)
    total = unmapped.count()
    shown = [
        {
            "id": str(device.pk),
            "name": device.name,
            "device_type": device.device_type.model,
            "platform": device.platform.name if device.platform else None,
        }
        for device in unmapped.select_related("device_type", "platform")[:ITEM_LIST_LIMIT]
    ]
    return json.dumps({"lab": lab.name, "devices": shown, "count": len(shown), "more": total - len(shown)})


@register_ai_tool(writable=False, takes_user=True)
def clab_list_host_images(host: str, *, user) -> str:
    """List the container images on one containerlab host. Send the host name."""
    clab_host = ContainerlabHost.objects.restrict(user, "view").filter(name=host).first()
    if clab_host is None:
        return NO_HOST_MESSAGE
    client = ClabApiClient(clab_host, read_timeout=AI_TOOL_READ_TIMEOUT)
    try:
        response = client.list_images()
    except ClabApiError as error:
        return HOST_TIMEOUT_MESSAGE.format(host=clab_host.name) if error.timed_out else error.message
    finally:
        client.close()
    images = response.get("images") if isinstance(response, dict) else None
    if not isinstance(images, list):
        return IMAGE_LIST_MESSAGE.format(host=clab_host.name)
    shown = images[:ITEM_LIST_LIMIT]
    return json.dumps({"host": clab_host.name, "images": shown, "count": len(shown), "more": len(images) - len(shown)})


@register_ai_tool(writable=False, takes_user=True)
def clab_find_devices(device_filter: dict, *, user) -> str:
    """Find the devices that a Nautobot device filter selects, for example {"location": ["DFW"], "role": ["spine"]}. Use the filter keys of the Nautobot device list."""
    try:
        validate_json_object(device_filter)
        devices = validate_device_filter(device_filter).qs.restrict(user, "view")
    except ValidationError as error:
        return " ".join(error.messages)
    total = devices.count()
    shown = [
        {
            "id": str(device.pk),
            "name": device.name,
            "role": device.role.name if device.role else None,
            "location": device.location.name if device.location else None,
            "platform": device.platform.name if device.platform else None,
            "device_type": device.device_type.model,
        }
        for device in devices.select_related("role", "location", "platform", "device_type")[:ITEM_LIST_LIMIT]
    ]
    return json.dumps({"devices": shown, "count": len(shown), "more": total - len(shown)})


@register_ai_tool(writable=False, takes_user=True)
def clab_list_device_groups(*, user) -> str:
    """List the Dynamic Groups of devices that you can view, with the ID, name, and description of each group. Send a group ID to submit_lab_plan."""
    groups = DynamicGroup.objects.restrict(user, "view").filter(content_type=ContentType.objects.get_for_model(Device))
    total = groups.count()
    shown = [
        {"id": str(group.pk), "name": group.name, "description": group.description}
        for group in groups[:ITEM_LIST_LIMIT]
    ]
    return json.dumps({"groups": shown, "count": len(shown), "more": total - len(shown)})


@register_ai_tool(writable=False, takes_user=True)
def clab_free_mgmt_subnet(host: str, *, user) -> str:
    """Return a free /24 management subnet on one containerlab host. No other lab on the host uses it. Send the host name."""
    clab_host = ContainerlabHost.objects.restrict(user, "view").filter(name=host).first()
    if clab_host is None:
        return NO_HOST_MESSAGE
    try:
        subnet = free_mgmt_subnet(clab_host)
    except ImproperlyConfigured as error:
        return str(error)
    if subnet is None:
        return NO_FREE_SUBNET_MESSAGE.format(pool=subnet_pool(), host=clab_host.name)
    return json.dumps({"host": clab_host.name, "mgmt_subnet": subnet})


def _show_command_node(lab_id, node, user):
    """Return the lab and the node row that a show command can run on, or the refusal text.

    Returns:
        A tuple of the lab, the node row, and the refusal text. The refusal text is empty when the node is usable.
    """
    lab = _viewable_lab(lab_id, user)
    if lab is None:
        return None, None, NO_LAB_MESSAGE
    if lab.status.name != LabStatusChoices.DEPLOYED:
        return lab, None, NOT_DEPLOYED_MESSAGE.format(lab=lab.name, status=lab.status.name)
    lab_node = LabNode.objects.restrict(user, "view").filter(lab=lab, node_name=node).first()
    if lab_node is None:
        return lab, None, NO_NODE_MESSAGE.format(lab=lab.name, node=node)
    if lab_node.is_stub or lab_node.kind.lower() not in WRAPPERS:
        return lab, lab_node, NO_COMMANDS_MESSAGE.format(node=lab_node.node_name, kind=lab_node.kind)
    return lab, lab_node, ""


def _command_refusal(lab_node, command):
    """Return the refusal text when the stripped command is not on the allow list of the node kind, else an empty text."""
    try:
        commands = allowed_commands(lab_node.kind)
    except ImproperlyConfigured as error:
        return str(error)
    if command not in commands:
        return REFUSED_COMMAND_MESSAGE.format(node=lab_node.node_name, commands=", ".join(commands))
    return ""


@register_ai_tool(writable=False, takes_user=True)
def clab_run_show_command(lab_id: str, node: str, command: str, *, user) -> str:
    """Run one allowed show command on one node of a Deployed lab, and return the output. Send the lab ID from clab_list_labs, the node name, and the exact command. A refused command gives the allowed commands for the node. After a host error, run clab_get_lab_inspect to see the state of the node."""
    lab, lab_node, refusal = _show_command_node(lab_id, node, user)
    if refusal:
        return refusal
    command = command.strip()
    refusal = _command_refusal(lab_node, command)
    if refusal:
        return refusal
    client = ClabApiClient(lab.host, read_timeout=AI_TOOL_READ_TIMEOUT)
    try:
        result = exec_result(
            client.exec(lab.name, lab_node.node_name, exec_command_line(lab_node.kind, command)), lab_node.node_name
        )
    except ClabApiError as error:
        if error.timed_out and not error.connection_closed:
            return HOST_TIMEOUT_MESSAGE.format(host=lab.host.name)
        return error.message
    except ValueError as error:
        return str(error)
    finally:
        client.close()
    return json.dumps(
        {
            "lab": lab.name,
            "node": lab_node.node_name,
            "command": command,
            "return_code": result.return_code,
            "stdout": result.stdout[:TEXT_LIMIT],
            "stderr": result.stderr[:TEXT_LIMIT],
            "stdout_truncated": len(result.stdout) > TEXT_LIMIT,
            "stderr_truncated": len(result.stderr) > TEXT_LIMIT,
        }
    )
