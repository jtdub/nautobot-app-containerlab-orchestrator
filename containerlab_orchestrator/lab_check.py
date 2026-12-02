"""The report of a lab check: the node skip reasons, the lab result, and the write to the lab.

This module imports no AI module, so the app loads it when the AI integration is off.
"""

from collections import Counter

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from nautobot.apps.config import get_app_settings_or_config

from containerlab_orchestrator.choices import LabStatusChoices
from containerlab_orchestrator.constants import APP_NAME
from containerlab_orchestrator.deploy import lock_lab
from containerlab_orchestrator.inspection import read_containers
from containerlab_orchestrator.show_commands import WRAPPERS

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

NO_DEVICE_MESSAGE = "Node {node} has no device in Nautobot."
"""The reason for a node whose device was deleted."""

NOT_RUNNING_MESSAGE = "Node {node} does not run on the host."
"""The reason for a node with no running container."""

CHECK_LAB_DELETED_MESSAGE = "Lab {lab} was deleted during the check. The Job wrote no report."
"""The error for a lab row that is gone when the report is written."""

CHECK_CHANGED_MESSAGE = "Lab {lab} changed during the check. The Job wrote no report. Run the Job again."
"""The error for a lab that changed or left the Deployed status during the check."""

TOO_MANY_NODES_MESSAGE = "Lab {lab} has {count} nodes to check. The limit is {limit}. Raise the max_check_nodes setting."
"""The error for a lab with more checkable nodes than the max_check_nodes setting allows."""

NODE_LIMIT_SETTING_MESSAGE = "The max_check_nodes setting must be an integer of 1 or more."
"""The error for a max_check_nodes setting that is not valid."""


def skip_reason(node, running_names):
    """Return the reason that the node is not checkable, or "" for a checkable node.

    The order of the reasons is: stub, no device, kind with no wrapper, not running.

    Args:
        node: The LabNode row.
        running_names: The node names that run on the host now.
    """
    if node.is_stub:
        return NO_COMMANDS_MESSAGE.format(node=node.node_name, kind=node.kind)
    if node.device_id is None:
        return NO_DEVICE_MESSAGE.format(node=node.node_name)
    if node.kind.lower() not in WRAPPERS:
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


def checkable_nodes(lab, running_names):
    """Return the checkable nodes of the lab, and one skipped row for each other node, in node name order."""
    nodes = []
    rows = []
    for node in lab.lab_nodes.order_by("node_name"):
        reason = skip_reason(node, running_names)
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
