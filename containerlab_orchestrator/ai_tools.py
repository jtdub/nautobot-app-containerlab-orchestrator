"""Read-only lab tools for nautobot-ai-models agents.

Only `register_ai_integration` imports this module: when `enable_ai_integration` is True and nautobot-ai-models is
installed. Each tool returns JSON text or one message. The docstrings are what the model reads.
"""

import json
import uuid

import yaml
from nautobot_ai_models.tools import register_ai_tool

from containerlab_orchestrator.models import Lab

LAB_LIST_LIMIT = 50
"""The most labs that `clab_list_labs` returns."""

TEXT_LIMIT = 20000
"""The most characters of topology or inspect text that a tool returns."""

NO_LAB_MESSAGE = "No lab with that ID that you can view."
"""The answer for a lab that does not exist or that the user cannot view. It names no lab."""

NO_TOPOLOGY_MESSAGE = "Lab {lab} has no topology. Run Build Lab Topology."
"""The answer for a lab with no build."""

NO_INSPECT_MESSAGE = "Lab {lab} has no inspect result. Run Inspect Lab."
"""The answer for a lab with no inspect result."""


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
