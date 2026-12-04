"""The rule table of a lab check, and the parsers of the show output of each kind.

Fixed rules give each check row its result, so each run gives the same result. This module imports no AI module.
"""

import json
from functools import partial

from containerlab_orchestrator.graph import _endpoint, _yaml_links
from containerlab_orchestrator.lab_check import CHECKS, ERROR, FAIL, PASS, SKIPPED, nos_name
from containerlab_orchestrator.show_commands import DEFAULT_COMMANDS, KIND_GROUPS

COMMAND_ERROR_MESSAGE = "Command {command} on node {node} gave return code {code}."
"""The reason of an error row for a command with a return code that is not 0."""

UNREADABLE_OUTPUT_MESSAGE = "Command {command} on node {node} gave output that the check cannot read."
"""The reason of an error row for output that is not JSON of the expected shape."""

LLDP_EXPECTED_MESSAGE = "Expected {peer} {peer_port}. Found {found}."
LLDP_NO_CABLE_MESSAGE = "Neighbor {name} {port} is on {local}. Nautobot has no cable on {local}."
NO_NEIGHBOR_TEXT = "no neighbor"
INTERFACE_DOWN_MESSAGE = "{port} is down. Nautobot has it enabled."
INTERFACE_UP_MESSAGE = "{port} is up. Nautobot has it disabled."
BGP_ADMIN_DOWN_MESSAGE = "BGP peer {peer} is admin down."
BGP_STATE_MESSAGE = "BGP peer {peer} is {state}. Expected Established."
OSPF_STATE_MESSAGE = "OSPF neighbor {id} on {interface} is {state}. Expected Full."

BGP_ESTABLISHED = "established"
OSPF_FULL = "full"
OSPF_TWO_WAY = ("2way", "2ways", "twoway")
"""The spellings of the OSPF 2-Way state, in lowercase with no dash and no space."""

DR_OTHER = "drother"
"""The OSPF role of a neighbor that is not the DR and not the BDR, in lowercase."""


def _texts(*values):
    """Return the values when each is a string.

    Raises:
        TypeError: If a value is not a string, so that the output gives an error row.
    """
    if not all(isinstance(value, str) for value in values):
        raise TypeError("The output has a value that is not text.")
    return values


def _ceos_lldp(data):
    """Return the LLDP neighbors of ceos output as (local_port, neighbor_name, neighbor_port) tuples."""
    return [_texts(item["port"], item["neighborDevice"], item["neighborPort"]) for item in data["lldpNeighbors"]]


def _ceos_interfaces(data):
    """Return the (admin_up, oper_up) state of each port of ceos output."""
    states = {}
    for port, status in data["interfaceStatuses"].items():
        _, link, protocol = _texts(port, status["linkStatus"], status["lineProtocolStatus"])
        states[port] = (link != "disabled", protocol == "up")
    return states


def _ceos_bgp(data):
    """Return the BGP sessions of the default VRF of ceos output as (peer, state, admin_down) tuples."""
    peers = data["vrfs"].get("default", {}).get("peers", {})
    return [
        (*_texts(peer, item["peerState"]), item["peerState"] == "Idle" and item.get("peerStateIdleReason") == "Admin")
        for peer, item in peers.items()
    ]


def _ceos_ospf(data):
    """Return the OSPF neighbors of the default VRF of ceos output as (neighbor_id, interface, state, role) tuples."""
    instances = data["vrfs"].get("default", {}).get("instList", {})
    return [
        _texts(item["routerId"], item["interfaceName"], item["adjacencyState"], item["drState"])
        for instance in instances.values()
        for item in instance["ospfNeighborEntries"]
    ]


def _srlinux_list(data, key):
    """Return the list of the key in SR Linux output.

    SR Linux leaves out the list of a report with no entry.

    Raises:
        TypeError: If the value is not a list, so that the output gives an error row.
    """
    items = data.get(key, [])
    if not isinstance(items, list):
        raise TypeError(f"The output has a {key} value that is not a list.")
    return items


def _srlinux_report(data, key):
    """Return the list of the top-level key of an SR Linux report.

    Raises:
        KeyError: If the report is not empty and does not have the key, so that the output gives an error row.
    """
    if data and key not in data:
        raise KeyError(key)
    return _srlinux_list(data, key)


def _srlinux_lldp(data):
    """Return the LLDP neighbors of SR Linux output as (local_port, neighbor_name, neighbor_port) tuples.

    A neighbor that sends no system name gets its chassis ID as the name.
    """
    return [
        _texts(item["Name"], item.get("Neighbor System Name") or item["Neighbor"], item["Neighbor Port"])
        for item in _srlinux_report(data, "LLDP-Interface")
    ]


def _srlinux_interfaces(data):
    """Return the (admin_up, oper_up) state of each port of SR Linux output."""
    states = {}
    for item in _srlinux_report(data, "IfBrief"):
        port, admin, oper = _texts(item["Port"], item["Admin State"], item["Oper State"])
        states[port] = (admin == "enable", oper == "up")
    return states


def _srlinux_bgp(data):
    """Return the BGP sessions of SR Linux output as (peer, state, admin_down) tuples.

    The flag "-" marks admin down.
    """
    sessions = []
    for instance in _srlinux_report(data, "neighbor summary"):
        for item in _srlinux_list(instance, "state"):
            peer, state, flags = _texts(item["Peer"], item["State"], item["Flags"])
            sessions.append((peer, state, "-" in flags))
    return sessions


def _srlinux_ospf(data):
    """Return the OSPF neighbors of SR Linux output as (neighbor_id, interface, state, role) tuples.

    The SR Linux report shows no DR or BDR role, so the role is None and a 2-Way neighbor fails.
    """
    return [
        (*_texts(item["Rtr Id"], item["Interface-Name"], item["State"]), None)
        for instance in _srlinux_report(data, "instances")
        for item in _srlinux_list(instance, "neighbors_brief")
    ]


PARSERS = {
    "ceos": {"lldp": _ceos_lldp, "interface": _ceos_interfaces, "bgp": _ceos_bgp, "ospf": _ceos_ospf},
    "srlinux": {"lldp": _srlinux_lldp, "interface": _srlinux_interfaces, "bgp": _srlinux_bgp, "ospf": _srlinux_ospf},
}
"""The parser of each check, by command list. Each parser reads the JSON output of one default command."""

CHECK_COMMANDS = {group: dict(zip(CHECKS, DEFAULT_COMMANDS[group])) for group in PARSERS}
"""The default command of each check, by command list."""


def linked_ports(topology_yaml):
    """Return the container ports of each node that are an endpoint of a link in the topology YAML.

    A YAML that the app cannot read gives no ports.
    """
    ports = {}
    for item in _yaml_links(topology_yaml) or []:
        endpoints = item.get("endpoints") if isinstance(item, dict) else None
        for node, port in filter(None, map(_endpoint, endpoints if isinstance(endpoints, list) else [])):
            ports.setdefault(node, set()).add(port)
    return ports


def _row(base, subject, result, reason):
    """Return a check row: the node, check, command, and return code of the base, with the subject and result."""
    return {**base, "subject": subject, "result": result, "reason": reason}


def _short_name(name):
    """Return the name in lowercase, with any domain after the first dot removed."""
    return name.split(".", 1)[0].lower()


def _same_host(found, expected):
    """Return True if the names are equal, or if one name has no domain and the short names are equal."""
    found, expected = found.lower(), expected.lower()
    one_bare_name = "." not in found or "." not in expected
    return found == expected or (one_bare_name and _short_name(found) == _short_name(expected))


def _cable_lldp_row(row, interface, seen):
    """Return the LLDP row of a cable to a checkable peer, from the (name, port) neighbors on the local port."""
    peer, local = interface["peer"], interface["nos_name"]
    expected = (peer["node"], peer["device"])
    if any(
        any(_same_host(name, other) for other in expected) and port.lower() == peer["nos_name"].lower()
        for name, port in seen
    ):
        return row(local, PASS, "")
    text = ", ".join(f"{name} {port}" for name, port in seen) or NO_NEIGHBOR_TEXT
    return row(local, FAIL, LLDP_EXPECTED_MESSAGE.format(peer=peer["device"], peer_port=peer["nos_name"], found=text))


def _lldp_rows(row, neighbors, interfaces, linked_nos_names):
    """Return the LLDP rows: one for each cable to a checkable peer, and one for each neighbor on an uncabled port."""
    found = {}
    for local, name, port in neighbors:
        found.setdefault(local.lower(), []).append((name, port))
    rows = [
        _cable_lldp_row(row, interface, found.get(interface["nos_name"].lower(), []))
        for interface in interfaces
        if interface["peer"].get("checkable")
    ]
    cabled = {interface["nos_name"].lower() for interface in interfaces}
    for local in sorted(linked_nos_names, key=lambda port: (len(port), port)):
        if local.lower() not in cabled:
            rows.extend(
                row(local, FAIL, LLDP_NO_CABLE_MESSAGE.format(name=name, port=port, local=local))
                for name, port in found.get(local.lower(), [])
            )
    return rows


def _interface_rows(row, states, interfaces):
    """Return one row for each linked interface that is not management-only.

    A port that the node does not show is down.
    """
    rows = []
    for interface in (interface for interface in interfaces if not interface["mgmt_only"]):
        port, enabled = interface["nos_name"], interface["enabled"]
        oper_up = states.get(port, (False, False))[1]
        message = "" if oper_up == enabled else (INTERFACE_DOWN_MESSAGE if enabled else INTERFACE_UP_MESSAGE)
        rows.append(row(port, FAIL if message else PASS, message.format(port=port)))
    return rows


def _bgp_row(row, peer, state, admin_down):
    """Return the row of one BGP session: pass when Established, skipped when admin down, else fail."""
    if admin_down:
        return row(peer, SKIPPED, BGP_ADMIN_DOWN_MESSAGE.format(peer=peer))
    if state.lower() == BGP_ESTABLISHED:
        return row(peer, PASS, "")
    return row(peer, FAIL, BGP_STATE_MESSAGE.format(peer=peer, state=state))


def _ospf_row(row, neighbor_id, interface, state, role):
    """Return the row of one OSPF neighbor: pass when Full, or 2-Way with a DROTHER role, else fail.

    A role of None or of any other value needs Full.
    """
    normal_state = state.lower().replace("-", "").replace(" ", "")
    if normal_state == OSPF_FULL or (normal_state in OSPF_TWO_WAY and (role or "").lower() == DR_OTHER):
        return row(neighbor_id, PASS, "")
    return row(neighbor_id, FAIL, OSPF_STATE_MESSAGE.format(id=neighbor_id, interface=interface, state=state))


def _parsed(node, command, output, parser):
    """Return the parsed output, or the reason of the error row and the return code.

    Returns:
        A (parsed, reason, return_code) tuple. `parsed` is None when `reason` is set.
    """
    if isinstance(output, str):
        return None, output or UNREADABLE_OUTPUT_MESSAGE.format(command=command, node=node), None
    code = output.return_code
    if code != 0:
        return None, COMMAND_ERROR_MESSAGE.format(command=command, node=node, code=code), code
    try:
        return parser(json.loads(output.stdout)), "", code
    except (ValueError, KeyError, TypeError, AttributeError):
        return None, UNREADABLE_OUTPUT_MESSAGE.format(command=command, node=node), code


def node_rows(node, kind, intent_node, outputs, ports):
    """Return the check rows of one node, in check order.

    Args:
        node: The node name.
        kind: The containerlab kind of the node.
        intent_node: The intent of the node, as `lab_check.lab_intent` gives it.
        outputs: The ExecResult or the error text of each default command of the kind.
        ports: The container ports of the node that are an endpoint of a link in the stored topology.
    """
    group = KIND_GROUPS.get(kind.lower())
    linked_nos_names = {nos_name(kind, port) for port in ports}
    interfaces = intent_node["interfaces"]
    rows = []
    for check, command in CHECK_COMMANDS.get(group, {}).items():
        parsed, reason, return_code = _parsed(node, command, outputs[command], PARSERS[group][check])
        row = partial(_row, {"node": node, "check": check, "command": command, "return_code": return_code})
        if reason:
            rows.append(row(node, ERROR, reason))
        elif check == "lldp":
            rows.extend(_lldp_rows(row, parsed, interfaces, linked_nos_names))
        elif check == "interface":
            rows.extend(_interface_rows(row, parsed, interfaces))
        elif check == "bgp":
            rows.extend(_bgp_row(row, *session) for session in parsed)
        else:
            rows.extend(_ospf_row(row, *neighbor) for neighbor in parsed)
    return rows
