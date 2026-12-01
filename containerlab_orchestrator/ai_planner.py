"""Check the lab plan that an AI agent submits, before the Plan Lab From Request Job writes it.

The module imports LangChain only inside functions, so that the app starts with nautobot-ai-models and no LangChain.
"""

import threading
import uuid

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import close_old_connections
from nautobot.dcim.models import Device
from nautobot.extras.models import DynamicGroup
from nautobot_ai_models.choices import AIToolKindChoices
from nautobot_ai_models.services.agents import named_bindings

from containerlab_orchestrator import ai_tools
from containerlab_orchestrator.build import _check_device_count, _device_limit
from containerlab_orchestrator.jobs import error_lines
from containerlab_orchestrator.models import Lab
from containerlab_orchestrator.selection import selected_devices
from containerlab_orchestrator.subnets import overlapping_lab_count
from containerlab_orchestrator.validators import subnet_node_room, validate_ipv4_network

name = "Containerlab Orchestrator"  # pylint: disable=invalid-name

PLANNER_TOOLS = frozenset(
    {
        "clab_find_devices",
        "clab_list_device_groups",
        "clab_free_mgmt_subnet",
        "clab_list_labs",
        "clab_get_lab_topology",
        "clab_get_lab_inspect",
        "clab_list_unmapped_devices",
    }
)
"""The read-only lab tools that the planner agent may call. clab_list_host_images calls the host, so it is not one."""

NO_SOURCE_MESSAGE = "Give a device filter, a Dynamic Group ID, or both."
"""The answer for a plan with no device filter and no Dynamic Group."""

NO_GROUP_MESSAGE = "No Dynamic Group with that ID that you can view."
"""The answer for a Dynamic Group ID that is not a UUID, does not exist, or that the user cannot view."""

OVERLAP_MESSAGE = "Subnet {subnet} overlaps {count} labs on host {host}."
"""The answer for a subnet that overlaps labs on the host. It names no lab."""

ROOM_MESSAGE = "Subnet {subnet} has room for {room} nodes. The plan selects {count} devices. Use a larger subnet."
"""The answer for a subnet with too few node addresses for the devices."""

ACCEPTED_MESSAGE = "Accepted: lab {name}, {count} devices, subnet {subnet}."
"""The answer for a plan that passes all checks."""


def _is_allowed(binding):
    """Return True if the binding is a registered lab tool of the allow-list."""
    tool = binding.ai_tool
    return (
        tool is not None
        and tool.job_id is None
        and tool.kind == AIToolKindChoices.REGISTERED
        and tool.module == ai_tools.__name__
        and tool.name in PLANNER_TOOLS
    )


def _refused_bindings(agent):
    """Return the sorted wire names of the available bindings of the agent that are not on the allow-list."""
    return sorted(wire_name for wire_name, binding in named_bindings(agent).items() if not _is_allowed(binding))


def _has_subagents(agent):
    """Return True if the agent has a subagent."""
    return agent.subagent_bindings.exists()


class AcceptedPlan:
    """The values of the last plan that submit_lab_plan accepted, shared safely between threads."""

    def __init__(self):
        """Start with no accepted plan."""
        self._lock = threading.Lock()
        self._values = None

    def accept(self, values):
        """Keep a copy of the values as the accepted plan."""
        with self._lock:
            self._values = dict(values)

    def clear(self):
        """Forget the accepted plan."""
        with self._lock:
            self._values = None

    @property
    def values(self):
        """Return a copy of the accepted values, or None."""
        with self._lock:
            return None if self._values is None else dict(self._values)


def _viewable_group(dynamic_group_id, user):
    """Return the Dynamic Group of the ID that the user can view.

    Raises:
        ValidationError: If the ID is not a UUID, or no such group that the user can view exists.
    """
    try:
        group_pk = uuid.UUID(str(dynamic_group_id))
    except ValueError as error:
        raise ValidationError(NO_GROUP_MESSAGE) from error
    group = DynamicGroup.objects.restrict(user, "view").filter(pk=group_pk).first()
    if group is None:
        raise ValidationError(NO_GROUP_MESSAGE)
    return group


def _check_subnet(host, mgmt_subnet):
    """Reject a subnet that is not valid, or that overlaps a lab on the host."""
    validate_ipv4_network(mgmt_subnet)
    count = overlapping_lab_count(host, mgmt_subnet)
    if count:
        raise ValidationError(OVERLAP_MESSAGE.format(subnet=mgmt_subnet, count=count, host=host))


def _checked_plan(host, user, lab_name, mgmt_subnet, device_filter, dynamic_group_id):  # pylint: disable=too-many-arguments
    """Return the values of a valid plan and no messages, or None and the messages. Write nothing.

    The device selection reads the cached members of the Dynamic Group. The build refreshes the cache later.
    """
    try:
        if not device_filter and not dynamic_group_id:
            raise ValidationError(NO_SOURCE_MESSAGE)
        group = None if not dynamic_group_id else _viewable_group(dynamic_group_id, user)
        _check_subnet(host, mgmt_subnet)
        lab = Lab(
            host=host, name=lab_name, mgmt_subnet=mgmt_subnet, device_filter=device_filter or {}, dynamic_group=group
        )
        lab.set_create_defaults(user)
        lab.full_clean()
        devices = list(
            selected_devices(device_filter or {}, group, Device.objects.none(), lab_name, user, refresh_group=False)
        )
        _check_device_count(lab_name, devices, _device_limit())
        room = subnet_node_room(mgmt_subnet)
        if len(devices) > room:
            raise ValidationError(ROOM_MESSAGE.format(subnet=mgmt_subnet, room=room, count=len(devices)))
    except (ValidationError, ImproperlyConfigured) as error:
        return None, error_lines(error)
    values = {
        "name": lab_name,
        "mgmt_subnet": mgmt_subnet,
        "device_filter": device_filter or {},
        "dynamic_group": group,
        "device_count": len(devices),
    }
    return values, []


def _submit_tool(host, user, accepted, tool):
    """Return the submit_lab_plan tool of one run, made with the LangChain `tool` decorator.

    The agent can run the tool on a thread of its own. There, the tool closes its database connection when it ends.
    """
    job_thread = threading.get_ident()

    @tool
    def submit_lab_plan(
        name: str,  # pylint: disable=redefined-outer-name
        mgmt_subnet: str,
        device_filter: dict | None = None,
        dynamic_group_id: str | None = None,
    ) -> str:
        """Submit the lab plan when you are sure. Give a lab name, a management subnet from clab_free_mgmt_subnet, and a device filter, a Dynamic Group ID, or both. The answer is Accepted, or the errors to fix. A rejected plan replaces the last accepted plan."""
        try:
            values, messages = _checked_plan(host, user, name, mgmt_subnet, device_filter, dynamic_group_id)
        finally:
            if threading.get_ident() != job_thread:
                close_old_connections()
        if values is None:
            accepted.clear()
            return " ".join(messages)
        accepted.accept(values)
        return ACCEPTED_MESSAGE.format(name=name, count=values["device_count"], subnet=mgmt_subnet)

    return submit_lab_plan
