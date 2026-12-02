"""Read the containers of a Nautobot lab on its host, and record the node state and the lab status."""

import enum
from http import HTTPStatus
from typing import NamedTuple

from django.core.exceptions import ValidationError
from django.db import transaction
from nautobot.extras.models import Status

from containerlab_orchestrator.choices import LabStatusChoices
from containerlab_orchestrator.clab_client import ClabApiClient, ClabApiError
from containerlab_orchestrator.deploy import (
    error_text,
    lab_status,
    lock_lab,
    normalize_image,
    stored_nodes,
    write_node_state,
)
from containerlab_orchestrator.destroy import DESTROY_STATUSES, NOT_FOUND_WARNING, NOT_OWNED_NOT_FOUND, PLAIN_NOT_FOUND
from containerlab_orchestrator.models import Lab

INSPECT_STATUSES = frozenset(
    {LabStatusChoices.BUILT, LabStatusChoices.DEPLOYED, LabStatusChoices.FAILED, LabStatusChoices.DESTROYED}
)
"""The lab statuses that an inspect starts from."""

MATCH_STATUSES = frozenset({LabStatusChoices.BUILT, LabStatusChoices.DESTROYED})
"""The start statuses that need a strong match before a status write."""

INSPECT_STATUS_MESSAGE = "Lab {lab} is {status}. The job inspects only a Built, Deployed, Failed, or Destroyed lab."
"""The error for a lab whose status cannot inspect."""

HELPERS_NOT_FOUND = "Lab '{lab}' not found."
"""The server text of a 404 for a lab that has only internal helper containers on the host."""

HELPERS_WARNING = (
    "Host {host} has only helper containers of lab {lab}. Run Inspect Lab again. "
    "If the result does not change, run Destroy Lab."
)
"""The warning for an inspect that found only the internal helper containers of the lab."""

NOT_RUNNING_WARNING = "Lab {lab} has nodes with no running container: {nodes}."
"""The warning for node rows whose container is missing or does not run."""

NO_MATCH_WARNING = (
    "Host {host} runs a lab named {lab} that does not match the build of lab {lab}. The job did not change the status."
)
"""The warning for a container list that does not match the node rows of a Built or Destroyed lab."""

INSPECT_NOT_OWNED_MESSAGE = (
    "Host {host} has a lab named {lab} that another user of the host owns. The job did not read it. "
    "Check the credentials of host {host}."
)
"""The error for an inspect that found a lab of another user of the host."""

INSPECT_RESULT_MESSAGE = "Host {host} returned an inspect result for lab {lab} that the job cannot read."
"""The error for an inspect result that is not in the expected shape."""

INSPECT_GUARD_MESSAGE = "Lab {lab} changed while the job ran, so the job wrote nothing. Run the job again."
"""The error for a lab row that changed after the job read it."""

INSPECT_DELETED_MESSAGE = "Lab {lab} was deleted while the job ran."
"""The error for a lab row that was deleted before the inspect write."""

INSPECT_TIME_LIMIT_MESSAGE = "Lab {lab}: the job time limit stopped the inspect. The lab did not change."
"""The message for an inspect that the Celery soft time limit stopped."""

RUNNING = "running"
"""The container state of a node that runs."""

CONTAINER_STATUS_KEY = "status"
"""The container key with the uptime text, which changes on each inspect."""


class Found(enum.Enum):
    """What the inspect call found on the host."""

    LISTED = "listed"
    NONE_LEFT = "none left"
    HELPERS_LEFT = "helpers left"


class InspectStatuses(NamedTuple):
    """The statuses that an inspect sets."""

    deployed: Status
    failed: Status
    destroyed: Status


class InspectResult(NamedTuple):
    """The saved lab, the node and running counts, the warnings, and True if the job saved the lab."""

    lab: Lab
    node_count: int
    running_count: int
    warnings: list
    saved: bool = True


class InspectRead(NamedTuple):
    """The container list, what the inspect call found, and the warnings of the call."""

    containers: list
    found: Found
    warnings: list


def inspect_lab(lab):
    """Read the containers of the lab on its host, and write the node rows, the stored result, and the status.

    Raises:
        ValidationError: If the lab cannot inspect, its stored topology is not valid, a client call fails, another
            user of the host owns the lab, or the lab changed during the job.
    """
    current = Lab.objects.select_related("status", "host").get(pk=lab.pk)
    if current.status.name not in INSPECT_STATUSES:
        raise ValidationError(INSPECT_STATUS_MESSAGE.format(lab=current, status=current.status))
    statuses = inspect_statuses()
    stored_nodes(current)
    client = ClabApiClient(current.host)
    try:
        client.login()
        return inspect_on_host(client, current, statuses)
    except ClabApiError as error:
        raise ValidationError(error_text(error)) from error
    finally:
        client.close()


def inspect_statuses():
    """Return the Deployed, Failed, and Destroyed statuses of labs.

    Raises:
        ValidationError: If labs cannot have one of the statuses.
    """
    available = Status.objects.get_for_model(Lab)
    return InspectStatuses(
        lab_status(available, LabStatusChoices.DEPLOYED),
        lab_status(available, LabStatusChoices.FAILED),
        lab_status(available, LabStatusChoices.DESTROYED),
    )


def inspect_on_host(client, lab, statuses, skip_unchanged=False):
    """Inspect the lab with a client that is logged in, and write the result.

    With `skip_unchanged` True, the job does not save a lab with no change. The order of the containers and the
    `status` key of each container do not count.
    """
    return write_inspect(lab, statuses, read_containers(client, lab), skip_unchanged)


def read_containers(client, lab):
    """Return the container list, what the call found, and the warnings of the inspect call as an InspectRead.

    Raises:
        ValidationError: If the inspect call fails with an error that does not tell what the host has, the result is
            not a list, or another user of the host owns the lab.
    """
    unreadable = INSPECT_RESULT_MESSAGE.format(host=lab.host, lab=lab)
    try:
        containers = client.inspect(lab.name)
    except ClabApiError as error:
        if error.status_code == HTTPStatus.NOT_FOUND:
            if error.server_message == PLAIN_NOT_FOUND.format(lab=lab.name):
                return InspectRead([], Found.NONE_LEFT, [NOT_FOUND_WARNING.format(host=lab.host, lab=lab)])
            if error.server_message == HELPERS_NOT_FOUND.format(lab=lab.name):
                return InspectRead([], Found.HELPERS_LEFT, [HELPERS_WARNING.format(host=lab.host, lab=lab)])
            if error.server_message == NOT_OWNED_NOT_FOUND.format(lab=lab.name):
                raise ValidationError(INSPECT_NOT_OWNED_MESSAGE.format(host=lab.host, lab=lab)) from error
        if HTTPStatus.OK <= (error.status_code or 0) < HTTPStatus.MULTIPLE_CHOICES:
            raise ValidationError(unreadable) from error
        raise ValidationError(error_text(error)) from error
    if not isinstance(containers, list):
        raise ValidationError(unreadable)
    _check_owner(client, lab, containers)
    return InspectRead(containers, Found.LISTED if containers else Found.NONE_LEFT, [])


def _check_owner(client, lab, containers):
    """Make sure that the host user owns each container of the list.

    Raises:
        ValidationError: If a container has an owner that is not the host user, or has no owner.
    """
    if any(isinstance(container, dict) and container.get("owner") != client.username for container in containers):
        raise ValidationError(INSPECT_NOT_OWNED_MESSAGE.format(host=lab.host, lab=lab))


def _strong_match(containers, rows):
    """Return True if the containers and the node rows match one to one by node name and image."""
    images = {}
    for container in containers:
        if not isinstance(container, dict):
            continue
        node_name, image = container.get("nodeName"), container.get("image")
        if not isinstance(node_name, str) or not isinstance(image, str) or node_name in images:
            return False
        images[node_name] = normalize_image(image)
    return images == {row.node_name: normalize_image(row.image) for row in rows}


def write_inspect(lab, statuses, read, skip_unchanged=False):
    """Write the node rows, the stored inspect result, and the status in one transaction on the locked lab row.

    A new status other than Deployed clears the stored check report. With `skip_unchanged` True, the job does not save
    a lab with no change.

    Raises:
        ValidationError: If the lab row is gone, or its status or last update time changed after the job read it.
    """
    containers, found, warnings = read
    with transaction.atomic():
        locked = lock_lab(lab, INSPECT_DELETED_MESSAGE)
        if locked.status_id != lab.status_id or locked.last_updated != lab.last_updated:
            raise ValidationError(INSPECT_GUARD_MESSAGE.format(lab=lab))
        before = (
            _snapshot(locked.status_id, locked.lab_nodes.order_by("node_name"), locked.last_inspect)
            if skip_unchanged
            else None
        )
        written = write_node_state(locked, locked.topology_yaml, containers, warnings)
        running = [row.node_name for row in written.rows if row.state == RUNNING]
        not_running = sorted({row.node_name for row in written.rows} - set(running))
        matched = (
            found is not Found.LISTED
            or lab.status.name not in MATCH_STATUSES
            or _strong_match(containers, written.rows)
        )
        new_status = _new_status(lab, statuses, found, not_running) if matched else None
        if not matched:
            warnings.append(NO_MATCH_WARNING.format(host=lab.host, lab=lab))
        if new_status == statuses.failed and found is Found.LISTED and not_running:
            warnings.append(NOT_RUNNING_WARNING.format(lab=lab, nodes=", ".join(not_running)))
        if new_status:
            locked.status = new_status
        if new_status and new_status != statuses.deployed:
            locked.last_check = {}
        saved = not skip_unchanged or _snapshot(locked.status_id, written.rows, locked.last_inspect) != before
        if saved:
            locked.save(update_fields=["status", "last_inspect", "last_check", "last_updated"])
    return InspectResult(locked, len(written.rows), len(running), warnings, saved)


def _snapshot(status_id, rows, last_inspect):
    """Return the values that the no change rule compares."""
    return status_id, _row_values(rows), _normal_inspect(last_inspect)


def _row_values(rows):
    """Return the node name, the state, the container ID, and the management address of each row, in order."""
    return tuple((row.node_name, row.state, row.container_id, row.mgmt_ipv4) for row in rows)


def _normal_inspect(value):
    """Return a stored inspect result in a form that ignores the container order and the uptime text.

    Remove the `status` key from each dict item, and sort the dict items by node name, then container name. The
    other items follow in their order. A value that is not a list stays the same.
    """
    if not isinstance(value, list):
        return value
    items = [item for item in value if isinstance(item, dict)]
    others = [item for item in value if not isinstance(item, dict)]
    normal = [{key: item_value for key, item_value in item.items() if key != CONTAINER_STATUS_KEY} for item in items]
    normal.sort(key=lambda item: (str(item.get("nodeName", "")), str(item.get("name", ""))))
    return normal + others


def _new_status(lab, statuses, found, not_running):
    """Return the status that the inspect result sets, or None to keep the status."""
    if found is Found.HELPERS_LEFT:
        return statuses.failed
    if found is Found.NONE_LEFT:
        return statuses.destroyed if lab.status.name in DESTROY_STATUSES else None
    return statuses.failed if not_running else statuses.deployed
