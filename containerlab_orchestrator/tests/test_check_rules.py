"""Tests for the rule table of a lab check and the ceos output parsers."""

import json
from pathlib import Path

from django.test import SimpleTestCase

from containerlab_orchestrator.check_rules import (
    COMMAND_ERROR_MESSAGE,
    PARSERS,
    UNREADABLE_OUTPUT_MESSAGE,
    linked_ports,
    node_rows,
)
from containerlab_orchestrator.show_commands import DEFAULT_COMMANDS, ExecResult

FIXTURES = Path(__file__).resolve().parent / "fixtures"
LLDP, INTERFACES, BGP, OSPF, VERSION = DEFAULT_COMMANDS["ceos"]
CHECK_COMMANDS = {"lldp": LLDP, "interface": INTERFACES, "bgp": BGP, "ospf": OSPF}
EMPTY_OUTPUTS = {
    LLDP: {"lldpNeighbors": []},
    INTERFACES: {"interfaceStatuses": {}},
    BGP: {"vrfs": {}},
    OSPF: {"vrfs": {}},
    VERSION: {},
}


def recorded(node, command):
    """Return the recorded stdout of the ceos command on the node."""
    words = command.removesuffix(" | json").replace(" ", "_")
    return (FIXTURES / f"ceos_{node}_{words}.json").read_text(encoding="utf-8")


def recorded_outputs(node):
    """Return the recorded ExecResult of each default ceos command of the node."""
    return {command: ExecResult(0, recorded(node, command), "") for command in DEFAULT_COMMANDS["ceos"]}


def outputs(**changes):
    """Return an ExecResult with empty JSON for each default command, with the given check outputs."""
    data = dict(EMPTY_OUTPUTS)
    for check, value in changes.items():
        data[CHECK_COMMANDS[check]] = value
    return {command: ExecResult(0, json.dumps(value), "") for command, value in data.items()}


def peer(node, nos_name, checkable=True, device=None):
    """Return the intent of a peer node."""
    return {
        "node": node,
        "device": device or node,
        "interface": f"Nautobot-{nos_name}",
        "nos_name": nos_name,
        "checkable": checkable,
    }


def interface(nos_name, peer_intent, enabled=True, mgmt_only=False):
    """Return the intent of one linked interface."""
    return {
        "name": f"Nautobot-{nos_name}",
        "container_name": f"eth{nos_name.removeprefix('Ethernet')}",
        "nos_name": nos_name,
        "enabled": enabled,
        "mgmt_only": mgmt_only,
        "peer": peer_intent,
    }


def intent(*interfaces):
    """Return the intent of the node leaf1 with the interfaces."""
    return {"node": "leaf1", "device": "leaf1", "kind": "ceos", "interfaces": list(interfaces)}


def neighbor(port, device, neighbor_port):
    """Return one ceos LLDP neighbor."""
    return {"port": port, "neighborDevice": device, "neighborPort": neighbor_port, "ttl": 120}


def status(up, enabled=True):
    """Return the ceos status of one interface."""
    link = "connected" if up else "notconnect"
    return {"linkStatus": link if enabled else "disabled", "lineProtocolStatus": "up" if up else "down"}


def bgp(peers):
    """Return ceos BGP summary output with the peers."""
    return {"vrfs": {"default": {"peers": peers}}}


def ospf(entries):
    """Return ceos OSPF neighbor output with the entries."""
    return {"vrfs": {"default": {"instList": {"1": {"ospfNeighborEntries": entries}}}}}


def ospf_entry(router_id, state, dr_state):
    """Return one ceos OSPF neighbor entry on Ethernet49."""
    return {"routerId": router_id, "interfaceName": "Ethernet49", "adjacencyState": state, "drState": dr_state}


def rows_of(intent_node, node_outputs, ports=frozenset({"eth49", "eth50", "eth1"})):
    """Return the rows of leaf1, as (check, subject, result, reason) tuples."""
    return [
        (row["check"], row["subject"], row["result"], row["reason"])
        for row in node_rows("leaf1", "ceos", intent_node, node_outputs, ports)
    ]


class CeosParsersTestCase(SimpleTestCase):
    """Test the ceos parsers on the recorded output."""

    def test_ceos_parsers_read_the_recorded_output(self):
        parsers = PARSERS["ceos"]
        self.assertIn(
            ("Ethernet1", "dc1-leaf1", "Ethernet49"), parsers["lldp"](json.loads(recorded("dc1-spine1", LLDP)))
        )
        leaf_lldp = parsers["lldp"](json.loads(recorded("dc1-leaf1", LLDP)))
        self.assertIn(("Ethernet49", "dc1-spine1", "Ethernet1"), leaf_lldp)
        self.assertIn(("Ethernet50", "dc1-spine2", "Ethernet1"), leaf_lldp)
        interfaces = parsers["interface"](json.loads(recorded("dc1-leaf1", INTERFACES)))
        self.assertEqual(interfaces["Ethernet49"], (True, True))
        sessions = parsers["bgp"](json.loads(recorded("dc1-spine1", BGP)))
        self.assertTrue(sessions)
        self.assertTrue(all(state == "Established" and not admin_down for _, state, admin_down in sessions))
        for node in ("dc1-spine1", "dc1-leaf1"):
            with self.subTest(node=node):
                self.assertIsInstance(parsers["ospf"](json.loads(recorded(node, OSPF))), list)


class LldpRulesTestCase(SimpleTestCase):
    """Test the LLDP rows of the rule table."""

    def test_lldp_passes_for_the_peer_name_and_port_of_the_cable(self):
        node_intent = intent(interface("Ethernet49", peer("spine1", "Ethernet1", device="dc1-spine1")))
        found = outputs(lldp={"lldpNeighbors": [neighbor("Ethernet49", "DC1-Spine1.lab.example", "ethernet1")]})
        self.assertEqual(rows_of(node_intent, found)[0], ("lldp", "Ethernet49", "pass", ""))

    def test_lldp_fails_for_no_neighbor_or_another_neighbor(self):
        node_intent = intent(interface("Ethernet49", peer("spine1", "Ethernet1")))
        cases = {
            "no neighbor": ([], "Expected spine1 Ethernet1. Found no neighbor."),
            "another neighbor": (
                [neighbor("Ethernet49", "spine2", "Ethernet1")],
                "Expected spine1 Ethernet1. Found spine2 Ethernet1.",
            ),
            "another port": (
                [neighbor("Ethernet49", "spine1", "Ethernet2")],
                "Expected spine1 Ethernet1. Found spine1 Ethernet2.",
            ),
        }
        for case, (neighbors, reason) in cases.items():
            with self.subTest(case=case):
                rows = rows_of(node_intent, outputs(lldp={"lldpNeighbors": neighbors}))
                self.assertEqual(rows[0], ("lldp", "Ethernet49", "fail", reason))

    def test_lldp_fails_for_a_neighbor_on_a_port_with_no_cable(self):
        found = outputs(
            lldp={
                "lldpNeighbors": [
                    neighbor("Ethernet49", "spine1", "Ethernet1"),
                    neighbor("Management0", "spine1", "Management0"),
                ]
            }
        )
        self.assertEqual(
            rows_of(intent(), found),
            [
                (
                    "lldp",
                    "Ethernet49",
                    "fail",
                    "Neighbor spine1 Ethernet1 is on Ethernet49. Nautobot has no cable on Ethernet49.",
                )
            ],
        )
        self.assertEqual(rows_of(intent(), found, ports=frozenset()), [])

    def test_lldp_gives_no_row_for_a_peer_that_is_not_checkable_a_stub_or_a_hidden_peer(self):
        node_intent = intent(
            interface("Ethernet1", peer("host1", "eth1", checkable=False)),
            interface("Ethernet49", {"stub": True, "device": "wan1", "interface": "Gi0/1"}),
            interface("Ethernet50", {"hidden": True}),
        )
        rows = rows_of(
            node_intent,
            outputs(
                interface={
                    "interfaceStatuses": {port: status(True) for port in ("Ethernet1", "Ethernet49", "Ethernet50")}
                }
            ),
        )
        self.assertEqual({row[0] for row in rows}, {"interface"})


class InterfaceRulesTestCase(SimpleTestCase):
    """Test the interface rows of the rule table."""

    def test_interface_rows_compare_the_oper_state_with_enabled_in_nautobot(self):
        cases = (
            (True, True, "pass", ""),
            (True, False, "fail", "Ethernet1 is down. Nautobot has it enabled."),
            (False, False, "pass", ""),
        )
        for enabled, up, result, reason in cases:
            with self.subTest(enabled=enabled, up=up):
                node_intent = intent(interface("Ethernet1", peer("host1", "eth1", checkable=False), enabled=enabled))
                rows = rows_of(
                    node_intent, outputs(interface={"interfaceStatuses": {"Ethernet1": status(up, enabled)}})
                )
                self.assertEqual(rows, [("interface", "Ethernet1", result, reason)])

    def test_interface_fails_when_up_and_disabled_in_nautobot(self):
        node_intent = intent(interface("Ethernet50", peer("host1", "eth1", checkable=False), enabled=False))
        rows = rows_of(node_intent, outputs(interface={"interfaceStatuses": {"Ethernet50": status(True)}}))
        self.assertEqual(rows, [("interface", "Ethernet50", "fail", "Ethernet50 is up. Nautobot has it disabled.")])

    def test_interface_that_the_node_does_not_show_is_down(self):
        node_intent = intent(interface("Ethernet1", peer("host1", "eth1", checkable=False)))
        rows = rows_of(node_intent, outputs())
        self.assertEqual(rows, [("interface", "Ethernet1", "fail", "Ethernet1 is down. Nautobot has it enabled.")])

    def test_interface_gives_no_row_for_a_mgmt_only_port_or_a_port_that_is_not_linked(self):
        node_intent = intent(interface("Ethernet1", {"hidden": True}, mgmt_only=True))
        found = outputs(interface={"interfaceStatuses": {"Ethernet1": status(True), "Ethernet2": status(False)}})
        self.assertEqual(rows_of(node_intent, found), [])


class SessionRulesTestCase(SimpleTestCase):
    """Test the BGP and OSPF rows of the rule table."""

    def test_bgp_established_passes_and_other_states_fail(self):
        found = outputs(bgp=bgp({"10.1.0.0": {"peerState": "Established"}, "10.1.0.8": {"peerState": "Active"}}))
        self.assertEqual(
            rows_of(intent(), found),
            [("bgp", "10.1.0.0", "pass", ""), ("bgp", "10.1.0.8", "fail", "BGP peer 10.1.0.8 is Active.")],
        )

    def test_bgp_admin_down_is_skipped(self):
        found = outputs(bgp=bgp({"10.1.0.0": {"peerState": "Idle", "peerStateIdleReason": "Admin"}}))
        self.assertEqual(rows_of(intent(), found), [("bgp", "10.1.0.0", "skipped", "BGP peer 10.1.0.0 is admin down.")])

    def test_ospf_full_passes_and_other_states_fail(self):
        found = outputs(
            ospf=ospf(
                [
                    ospf_entry("10.0.0.1", "full", "DR"),
                    ospf_entry("10.0.0.2", "init", "DROTHER"),
                    ospf_entry("10.0.0.3", "2Ways", "BDR"),
                ]
            )
        )
        self.assertEqual(
            rows_of(intent(), found),
            [
                ("ospf", "10.0.0.1", "pass", ""),
                ("ospf", "10.0.0.2", "fail", "OSPF neighbor 10.0.0.2 on Ethernet49 is init."),
                ("ospf", "10.0.0.3", "fail", "OSPF neighbor 10.0.0.3 on Ethernet49 is 2Ways."),
            ],
        )

    def test_ospf_two_way_between_drothers_passes(self):
        found = outputs(ospf=ospf([ospf_entry("10.0.0.4", "2Ways", "DROTHER")]))
        self.assertEqual(rows_of(intent(), found), [("ospf", "10.0.0.4", "pass", "")])

    def test_node_with_no_bgp_and_no_ospf_session_gets_no_session_row(self):
        self.assertEqual(rows_of(intent(), outputs()), [])


class CommandErrorTestCase(SimpleTestCase):
    """Test the error rows of a command that gives no usable output."""

    def test_command_error_gives_one_error_row(self):
        node_intent = intent(interface("Ethernet49", peer("spine1", "Ethernet1")))
        cases = {
            "error text": ("Host h: no answer in time.", "Host h: no answer in time.", None),
            "return code": (
                ExecResult(1, "", "% Invalid input"),
                COMMAND_ERROR_MESSAGE.format(command=LLDP, node="leaf1", code=1),
                1,
            ),
            "not JSON": (
                ExecResult(0, "Port Neighbor", ""),
                UNREADABLE_OUTPUT_MESSAGE.format(command=LLDP, node="leaf1"),
                0,
            ),
            "wrong shape": (
                ExecResult(0, '{"lldpNeighbors": 5}', ""),
                UNREADABLE_OUTPUT_MESSAGE.format(command=LLDP, node="leaf1"),
                0,
            ),
            "missing key": (
                ExecResult(0, '{"lldpNeighbors": [{"port": "Ethernet49"}]}', ""),
                UNREADABLE_OUTPUT_MESSAGE.format(command=LLDP, node="leaf1"),
                0,
            ),
        }
        for case, (output, reason, code) in cases.items():
            with self.subTest(case=case):
                node_outputs = {**outputs(interface={"interfaceStatuses": {"Ethernet49": status(True)}}), LLDP: output}
                rows = [
                    row
                    for row in node_rows("leaf1", "ceos", node_intent, node_outputs, {"eth49"})
                    if row["check"] == "lldp"
                ]
                self.assertEqual(
                    rows,
                    [
                        {
                            "node": "leaf1",
                            "check": "lldp",
                            "subject": "leaf1",
                            "result": "error",
                            "reason": reason,
                            "command": LLDP,
                            "return_code": code,
                        }
                    ],
                )


class CleanDemoTestCase(SimpleTestCase):
    """Test the rows of the recorded output of the demo lab."""

    def test_clean_demo_output_gives_only_pass_and_no_lldp_row_for_linux_peers(self):
        leaf_intent = {
            "node": "dc1-leaf1",
            "device": "dc1-leaf1",
            "kind": "ceos",
            "interfaces": [
                interface("Ethernet1", peer("dc1-host1", "eth1", checkable=False)),
                interface("Ethernet49", peer("dc1-spine1", "Ethernet1")),
                interface("Ethernet50", peer("dc1-spine2", "Ethernet1")),
            ],
        }
        rows = node_rows("dc1-leaf1", "ceos", leaf_intent, recorded_outputs("dc1-leaf1"), {"eth1", "eth49", "eth50"})

        self.assertEqual({row["result"] for row in rows}, {"pass"})
        self.assertEqual(
            [(row["check"], row["subject"]) for row in rows if row["check"] in ("lldp", "interface")],
            [
                ("lldp", "Ethernet49"),
                ("lldp", "Ethernet50"),
                ("interface", "Ethernet1"),
                ("interface", "Ethernet49"),
                ("interface", "Ethernet50"),
            ],
        )
        self.assertTrue(all(row["command"] in DEFAULT_COMMANDS["ceos"] for row in rows))
        self.assertTrue(all(row["return_code"] == 0 for row in rows))


class LinkedPortsTestCase(SimpleTestCase):
    """Test the container ports of each node in the stored topology."""

    def test_linked_ports_reads_the_link_endpoints_of_each_node(self):
        topology_yaml = (
            "name: demo\ntopology:\n  links:\n"
            "  - endpoints: [leaf1:eth49, spine1:eth1]\n"
            "  - endpoints: [host1:eth1, leaf1:eth1]\n"
            "  - endpoints: [bad]\n"
        )
        self.assertEqual(
            linked_ports(topology_yaml),
            {"leaf1": {"eth49", "eth1"}, "spine1": {"eth1"}, "host1": {"eth1"}},
        )
        self.assertEqual(linked_ports("[not, a, topology"), {})
        self.assertEqual(linked_ports(""), {})
