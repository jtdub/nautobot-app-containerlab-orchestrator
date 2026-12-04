"""Tests for the rule table of a lab check and the ceos and SR Linux output parsers."""

import json
from pathlib import Path
from unittest.mock import patch

from nautobot.apps.testing import TestCase

from containerlab_orchestrator import check_rules, lab_check
from containerlab_orchestrator.check_rules import PARSERS, linked_ports, node_rows
from containerlab_orchestrator.show_commands import DEFAULT_COMMANDS, ExecResult

FIXTURES = Path(__file__).resolve().parent / "fixtures"
LLDP, INTERFACES, BGP, OSPF, VERSION = DEFAULT_COMMANDS["ceos"]
CHECK_COMMANDS = {"lldp": LLDP, "interface": INTERFACES, "bgp": BGP, "ospf": OSPF}
EMPTY_OUTPUTS = {LLDP: {"lldpNeighbors": []}, INTERFACES: {"interfaceStatuses": {}}, BGP: {"vrfs": {}}}
EMPTY_OUTPUTS.update({OSPF: {"vrfs": {}}, VERSION: {}})


def recorded(node, command, group="ceos"):
    """Return the fixture stdout of the command of the command list on the node."""
    words = command.removesuffix(" | json").removesuffix(" | as json").replace(" ", "_")
    return (FIXTURES / f"{group}_{node}_{words}.json").read_text(encoding="utf-8")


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
    return {"node": node, "device": device or node, "interface": "x", "nos_name": nos_name, "checkable": checkable}


HOST = peer("host1", "eth1", checkable=False)


def interface(nos_name, peer_intent, enabled=True, mgmt_only=False):
    """Return the intent of one linked interface."""
    return {"nos_name": nos_name, "enabled": enabled, "mgmt_only": mgmt_only, "peer": peer_intent}


def intent(*interfaces):
    """Return the intent of the node leaf1 with the interfaces."""
    return {"node": "leaf1", "device": "leaf1", "kind": "ceos", "interfaces": list(interfaces)}


def neighbor(port, device, neighbor_port):
    """Return one ceos LLDP neighbor."""
    return {"port": port, "neighborDevice": device, "neighborPort": neighbor_port, "ttl": 120}


def statuses(*ports, up=True):
    """Return ceos interface status output with the ports, each up or down."""
    state = {"linkStatus": "connected", "lineProtocolStatus": "up" if up else "down"}
    return {"interfaceStatuses": {port: state for port in ports}}


def bgp(peers):
    """Return ceos BGP summary output with the peers."""
    return {"vrfs": {"default": {"peers": peers}}}


def ospf(entries):
    """Return ceos OSPF neighbor output with the entries."""
    return {"vrfs": {"default": {"instList": {"1": {"ospfNeighborEntries": entries}}}}}


def ospf_entry(router_id, state, dr_state):
    """Return one ceos OSPF neighbor entry on Ethernet49."""
    return {"routerId": router_id, "interfaceName": "Ethernet49", "adjacencyState": state, "drState": dr_state}


def rows_of(intent_node, node_outputs, ports=frozenset({"eth49", "eth50", "eth1"}), kind="ceos"):
    """Return the rows of leaf1, as (check, subject, result, reason) tuples."""
    return [
        (row["check"], row["subject"], row["result"], row["reason"])
        for row in node_rows("leaf1", kind, intent_node, node_outputs, ports)
    ]


class CeosParsersTestCase(TestCase):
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


class LldpRulesTestCase(TestCase):
    """Test the LLDP rows of the rule table."""

    def test_lldp_passes_for_the_peer_name_and_port_of_the_cable(self):
        node_intent = intent(interface("Ethernet49", peer("spine1", "Ethernet1", device="dc1-spine1")))
        found = outputs(lldp={"lldpNeighbors": [neighbor("Ethernet49", "DC1-Spine1.lab.example", "ethernet1")]})
        self.assertEqual(rows_of(node_intent, found)[0], ("lldp", "Ethernet49", "pass", ""))

    def test_lldp_name_match_ignores_the_domain_only_when_one_name_has_none(self):
        cases = {"spine1.dc2": "fail", "spine1": "pass", "SPINE1.DC1": "pass"}
        for peer_device, result in cases.items():
            with self.subTest(peer_device=peer_device):
                node_intent = intent(interface("Ethernet49", peer(peer_device, "Ethernet1")))
                found = outputs(lldp={"lldpNeighbors": [neighbor("Ethernet49", "spine1.dc1", "Ethernet1")]})
                self.assertEqual(rows_of(node_intent, found)[0][2], result)

    def test_lldp_fails_for_no_neighbor_or_another_neighbor(self):
        node_intent = intent(interface("Ethernet49", peer("spine1", "Ethernet1")))
        cases = {
            "no neighbor": ([], "no neighbor"),
            "another neighbor": ([neighbor("Ethernet49", "spine2", "Ethernet1")], "spine2 Ethernet1"),
            "another port": ([neighbor("Ethernet49", "spine1", "Ethernet2")], "spine1 Ethernet2"),
        }
        for case, (neighbors, reason) in cases.items():
            with self.subTest(case=case):
                rows = rows_of(node_intent, outputs(lldp={"lldpNeighbors": neighbors}))
                self.assertEqual(rows[0], ("lldp", "Ethernet49", "fail", f"Expected spine1 Ethernet1. Found {reason}."))

    def test_lldp_fails_for_a_neighbor_on_a_port_with_no_cable(self):
        found = outputs(
            lldp={
                "lldpNeighbors": [
                    neighbor("Ethernet49", "spine1", "Ethernet1"),
                    neighbor("Management0", "spine1", "Management0"),
                ]
            }
        )
        reason = "Neighbor spine1 Ethernet1 is on Ethernet49. Nautobot has no cable on Ethernet49."
        self.assertEqual(rows_of(intent(), found), [("lldp", "Ethernet49", "fail", reason)])
        self.assertEqual(rows_of(intent(), found, ports=frozenset()), [])

    def test_lldp_gives_no_row_for_a_peer_that_is_not_checkable_a_stub_or_a_hidden_peer(self):
        node_intent = intent(
            interface("Ethernet1", HOST),
            interface("Ethernet49", {"stub": True, "device": "wan1", "interface": "Gi0/1"}),
            interface("Ethernet50", {"hidden": True}),
        )
        ports = ("Ethernet1", "Ethernet49", "Ethernet50")
        lldp = {"lldpNeighbors": [neighbor(port, "spine9", "Ethernet9") for port in ports]}
        rows = rows_of(node_intent, outputs(lldp=lldp, interface=statuses(*ports)))
        self.assertEqual({row[0] for row in rows}, {"interface"})


class InterfaceRulesTestCase(TestCase):
    """Test the interface rows of the rule table."""

    def test_interface_rows_compare_the_oper_state_with_enabled_in_nautobot(self):
        down = "Ethernet1 is down. Nautobot has it enabled."
        cases = {
            "up and enabled": (True, statuses("Ethernet1"), "pass", ""),
            "down and enabled": (True, statuses("Ethernet1", up=False), "fail", down),
            "down and disabled": (False, statuses("Ethernet1", up=False), "pass", ""),
            "not shown and enabled": (True, statuses(), "fail", down),
            "not shown and disabled": (False, statuses(), "pass", ""),
        }
        for case, (enabled, found, result, reason) in cases.items():
            with self.subTest(case=case):
                node_intent = intent(interface("Ethernet1", HOST, enabled=enabled))
                self.assertEqual(
                    rows_of(node_intent, outputs(interface=found)), [("interface", "Ethernet1", result, reason)]
                )

    def test_interface_fails_when_up_and_disabled_in_nautobot(self):
        rows = rows_of(intent(interface("Ethernet50", HOST, enabled=False)), outputs(interface=statuses("Ethernet50")))
        self.assertEqual(rows, [("interface", "Ethernet50", "fail", "Ethernet50 is up. Nautobot has it disabled.")])

    def test_interface_gives_no_row_for_a_mgmt_only_port_or_a_port_that_is_not_linked(self):
        node_intent = intent(interface("Ethernet1", {"hidden": True}, mgmt_only=True))
        found = outputs(interface=statuses("Ethernet1", "Ethernet2"))
        self.assertEqual(rows_of(node_intent, found), [])


class SessionRulesTestCase(TestCase):
    """Test the BGP and OSPF rows of the rule table."""

    def test_bgp_established_passes_and_other_states_fail(self):
        found = outputs(bgp=bgp({"10.1.0.0": {"peerState": "Established"}, "10.1.0.8": {"peerState": "Active"}}))
        self.assertEqual(
            rows_of(intent(), found),
            [
                ("bgp", "10.1.0.0", "pass", ""),
                ("bgp", "10.1.0.8", "fail", "BGP peer 10.1.0.8 is Active. Expected Established."),
            ],
        )

    def test_bgp_admin_down_is_skipped(self):
        found = outputs(bgp=bgp({"10.1.0.0": {"peerState": "Idle", "peerStateIdleReason": "Admin"}}))
        self.assertEqual(rows_of(intent(), found), [("bgp", "10.1.0.0", "skipped", "BGP peer 10.1.0.0 is admin down.")])

    def test_ospf_full_passes_and_other_states_fail(self):
        entries = [ospf_entry("10.0.0.1", "full", "DR"), ospf_entry("10.0.0.2", "init", "DROTHER")]
        found = outputs(ospf=ospf([*entries, ospf_entry("10.0.0.3", "2Ways", "BDR")]))
        self.assertEqual(
            rows_of(intent(), found),
            [
                ("ospf", "10.0.0.1", "pass", ""),
                ("ospf", "10.0.0.2", "fail", "OSPF neighbor 10.0.0.2 on Ethernet49 is init. Expected Full."),
                ("ospf", "10.0.0.3", "fail", "OSPF neighbor 10.0.0.3 on Ethernet49 is 2Ways. Expected Full."),
            ],
        )

    def test_ospf_two_way_between_drothers_passes(self):
        found = outputs(ospf=ospf([ospf_entry("10.0.0.4", "2Ways", "DROTHER")]))
        self.assertEqual(rows_of(intent(), found), [("ospf", "10.0.0.4", "pass", "")])

    def test_ospf_two_way_fails_for_a_role_that_is_not_drother(self):
        for role in ("P2P", ""):
            with self.subTest(role=role):
                found = outputs(ospf=ospf([ospf_entry("10.0.0.5", "2Ways", role)]))
                self.assertEqual(
                    rows_of(intent(), found),
                    [("ospf", "10.0.0.5", "fail", "OSPF neighbor 10.0.0.5 on Ethernet49 is 2Ways. Expected Full.")],
                )

    def test_ospf_two_way_fails_for_no_role(self):
        neighbors = [("10.0.0.6", "Ethernet49", "two-way", None)]
        with patch.dict(PARSERS["ceos"], {"ospf": lambda data: neighbors}):
            rows = rows_of(intent(), outputs())
        self.assertEqual(
            rows, [("ospf", "10.0.0.6", "fail", "OSPF neighbor 10.0.0.6 on Ethernet49 is two-way. Expected Full.")]
        )

    def test_node_with_no_bgp_and_no_ospf_session_gets_no_session_row(self):
        self.assertEqual(rows_of(intent(), outputs()), [])


class CommandErrorTestCase(TestCase):
    """Test the error rows of a command that gives no usable output."""

    def test_command_error_gives_one_error_row(self):
        node_intent = intent(interface("Ethernet49", peer("spine1", "Ethernet1")))
        bad = check_rules.UNREADABLE_OUTPUT_MESSAGE.format
        null_neighbor = {"lldpNeighbors": [neighbor("Ethernet49", None, "Ethernet1")]}
        cases = {
            "error text": (LLDP, "Host h: no answer in time.", "Host h: no answer in time.", None),
            "empty error text": (LLDP, "", bad(command=LLDP, node="leaf1"), None),
            "return code": (
                LLDP,
                ExecResult(1, "", "% Invalid"),
                check_rules.COMMAND_ERROR_MESSAGE.format(command=LLDP, node="leaf1", code=1),
                1,
            ),
            "not JSON": (LLDP, ExecResult(0, "Port Neighbor", ""), bad(command=LLDP, node="leaf1"), 0),
            "wrong shape": (LLDP, ExecResult(0, '{"lldpNeighbors": 5}', ""), bad(command=LLDP, node="leaf1"), 0),
            "missing key": (
                LLDP,
                ExecResult(0, '{"lldpNeighbors": [{"port": "Ethernet49"}]}', ""),
                bad(command=LLDP, node="leaf1"),
                0,
            ),
            "null LLDP neighbor": (
                LLDP,
                ExecResult(0, json.dumps(null_neighbor), ""),
                bad(command=LLDP, node="leaf1"),
                0,
            ),
            "null BGP state": (
                BGP,
                ExecResult(0, json.dumps(bgp({"10.1.0.0": {"peerState": None}})), ""),
                bad(command=BGP, node="leaf1"),
                0,
            ),
        }
        for case, (command, output, reason, code) in cases.items():
            with self.subTest(case=case):
                node_outputs = {**outputs(interface=statuses("Ethernet49")), command: output}
                rows = node_rows("leaf1", "ceos", node_intent, node_outputs, {"eth49"})
                check = "lldp" if command == LLDP else "bgp"
                expected = {"node": "leaf1", "check": check, "subject": "leaf1", "result": "error", "reason": reason}
                self.assertEqual(
                    [row for row in rows if row["check"] == check],
                    [{**expected, "command": command, "return_code": code}],
                )


class CleanDemoTestCase(TestCase):
    """Test the rows of the recorded output of the demo lab."""

    def test_clean_demo_output_gives_only_pass_and_no_lldp_row_for_linux_peers(self):
        cables = [("Ethernet1", HOST), ("Ethernet49", peer("dc1-spine1", "Ethernet1"))]
        leaf_intent = intent(
            *(interface(port, far) for port, far in [*cables, ("Ethernet50", peer("dc1-spine2", "Ethernet1"))])
        )
        rows = node_rows("dc1-leaf1", "ceos", leaf_intent, recorded_outputs("dc1-leaf1"), {"eth1", "eth49", "eth50"})

        self.assertEqual({row["result"] for row in rows}, {"pass"})
        self.assertEqual(
            [(row["check"], row["subject"]) for row in rows if row["check"] in ("lldp", "interface")],
            [("lldp", "Ethernet49"), ("lldp", "Ethernet50")] + [("interface", f"Ethernet{n}") for n in (1, 49, 50)],
        )
        self.assertTrue(all(row["command"] in DEFAULT_COMMANDS["ceos"] for row in rows))
        self.assertTrue(all(row["return_code"] == 0 for row in rows))


class CheckCommandsTestCase(TestCase):
    """Test the default command of each ceos check."""

    def test_ceos_check_commands_are_the_expected_commands(self):
        self.assertEqual(
            check_rules.CHECK_COMMANDS["ceos"],
            {
                "lldp": "show lldp neighbors | json",
                "interface": "show interfaces status | json",
                "bgp": "show ip bgp summary | json",
                "ospf": "show ip ospf neighbor | json",
            },
        )


class LinkedPortsTestCase(TestCase):
    """Test the container ports of each node in the stored topology."""

    def test_linked_ports_reads_the_link_endpoints_of_each_node(self):
        topology_yaml = (
            "name: demo\ntopology:\n  links:\n"
            "  - endpoints: [leaf1:eth49, spine1:eth1]\n"
            "  - endpoints: [host1:eth1, leaf1:eth1]\n"
            "  - endpoints: [bad]\n"
        )
        self.assertEqual(
            linked_ports(topology_yaml), {"leaf1": {"eth49", "eth1"}, "spine1": {"eth1"}, "host1": {"eth1"}}
        )
        self.assertEqual(linked_ports("[not, a, topology"), {})
        self.assertEqual(linked_ports(""), {})


SRL_LLDP, SRL_INTERFACES, SRL_BGP, SRL_OSPF, SRL_VERSION = DEFAULT_COMMANDS["srlinux"]
SRL_COMMANDS = {"lldp": SRL_LLDP, "interface": SRL_INTERFACES, "bgp": SRL_BGP, "ospf": SRL_OSPF}
SRL_PORTS = frozenset({"e1-49", "e1-50", "e1-1"})
SPINE = peer("spine1", "ethernet-1/1", device="dc1-spine1")
UNNAMED = {"Name": "ethernet-1/49", "Neighbor": "00:00:5E:00:53:01", "Neighbor Port": "ethernet-1/1"}
"""An SR Linux LLDP neighbor that sends no system name."""
NAMED = {"Name": "ethernet-1/49", "Neighbor System Name": "dc1-spine1", "Neighbor Port": "ethernet-1/1"}
"""An SR Linux LLDP neighbor that sends a system name and no chassis ID."""


def srl_outputs(changes):
    """Return an ExecResult for each default SR Linux command: an empty report, or the given check output."""
    data = {command: {} for command in DEFAULT_COMMANDS["srlinux"]}
    for check, value in changes.items():
        data[SRL_COMMANDS[check]] = value
    return {command: ExecResult(0, json.dumps(value), "") for command, value in data.items()}


def unreadable(command):
    """Return the reason of the error row for SR Linux output of the command that the check cannot read."""
    return check_rules.UNREADABLE_OUTPUT_MESSAGE.format(command=command, node="leaf1")


def srl_lldp(*neighbors):
    """Return SR Linux LLDP neighbor output with the (port, system name, neighbor port) neighbors."""
    return {
        "LLDP-Interface": [
            {"Name": port, "Neighbor": "00:00:5E:00:53:01", "Neighbor System Name": name, "Neighbor Port": far}
            for port, name, far in neighbors
        ]
    }


def srl_ports(*ports, oper="up"):
    """Return SR Linux interface brief output with the ports, each admin enabled and in the oper state."""
    return {"IfBrief": [{"Port": port, "Admin State": "enable", "Oper State": oper} for port in ports]}


def srl_bgp(*sessions):
    """Return SR Linux BGP neighbor output with the (peer, state, flags) sessions."""
    state = [{"Net-Inst": "default", "Peer": ip, "Flags": flags, "State": value} for ip, value, flags in sessions]
    return {"neighbor summary": [{"network-instance": "default", "state": state}]}


def srl_ospf(*neighbors):
    """Return SR Linux OSPF neighbor output with the (router ID, state) neighbors on ethernet-1/49.0."""
    brief = [{"Interface-Name": "ethernet-1/49.0", "Rtr Id": rtr, "State": state, "Pri": 1} for rtr, state in neighbors]
    return {"instances": [{"netinst": "default", "name": "main", "neighbors_brief": brief}]}


class SrlinuxTestCase(TestCase):
    """Test the SR Linux parsers and the rule table for SR Linux output."""

    def test_srlinux_parsers_read_the_fixture_output(self):
        parsers = PARSERS["srlinux"]
        for node, far in (("srl1", "srl2"), ("srl2", "srl1")):
            with self.subTest(node=node):
                read = {
                    check: json.loads(recorded(node, command, "srlinux")) for check, command in SRL_COMMANDS.items()
                }
                self.assertEqual(parsers["lldp"](read["lldp"]), [("ethernet-1/1", far, "ethernet-1/1")])
                self.assertEqual(parsers["interface"](read["interface"])["ethernet-1/1"], (True, True))
                self.assertEqual(parsers["interface"](read["interface"])["ethernet-1/2"], (False, False))
                self.assertEqual([state for _, state, _ in parsers["bgp"](read["bgp"])], ["established"])
                self.assertEqual([state for _, _, state, _ in parsers["ospf"](read["ospf"])], ["full"])
                self.assertIsInstance(json.loads(recorded(node, SRL_VERSION, "srlinux")), dict)

    def test_srlinux_nos_name_maps_e1_1_to_ethernet_1_1(self):
        self.assertEqual(lab_check.nos_name("nokia_srlinux", "e1-1"), "ethernet-1/1")
        self.assertEqual(lab_check.nos_name("SRL", "e1-49"), "ethernet-1/49")

    def test_rule_table_gives_each_row_for_srlinux_output(self):
        cabled = intent(interface("ethernet-1/49", SPINE))
        mgmt_only = intent(interface("ethernet-1/49", HOST, mgmt_only=True))
        enabled = intent(interface("ethernet-1/49", HOST))
        disabled = intent(interface("ethernet-1/49", HOST, enabled=False))
        down = [("interface", "fail", "ethernet-1/49 is down. Nautobot has it enabled.")]
        up = srl_ports("ethernet-1/49")
        bad = unreadable(SRL_LLDP)
        expected_spine = "Expected dc1-spine1 ethernet-1/1."
        cases = {
            "lldp pass": (
                cabled,
                {"lldp": srl_lldp(("ethernet-1/49", "DC1-Spine1.lab", "ethernet-1/1")), "interface": up},
                [("lldp", "pass", ""), ("interface", "pass", "")],
            ),
            "lldp other neighbor": (
                cabled,
                {"lldp": srl_lldp(("ethernet-1/49", "spine2", "ethernet-1/1")), "interface": up},
                [("lldp", "fail", f"{expected_spine} Found spine2 ethernet-1/1."), ("interface", "pass", "")],
            ),
            "lldp no neighbor": (
                cabled,
                {"interface": up},
                [("lldp", "fail", f"{expected_spine} Found no neighbor."), ("interface", "pass", "")],
            ),
            "lldp no cable": (
                intent(),
                {"lldp": srl_lldp(("ethernet-1/49", "spine1", "ethernet-1/1"), ("mgmt0", "spine1", "mgmt0"))},
                [
                    (
                        "lldp",
                        "fail",
                        "Neighbor spine1 ethernet-1/1 is on ethernet-1/49. Nautobot has no cable on ethernet-1/49.",
                    )
                ],
            ),
            "interface down": (enabled, {"interface": srl_ports("ethernet-1/49", oper="down")}, down),
            "interface not shown": (enabled, {}, down),
            "interface up and disabled": (
                disabled,
                {"interface": up},
                [("interface", "fail", "ethernet-1/49 is up. Nautobot has it disabled.")],
            ),
            "interface down and disabled": (
                disabled,
                {"interface": srl_ports("ethernet-1/49", oper="down")},
                [("interface", "pass", "")],
            ),
            "interface mgmt only": (mgmt_only, {"interface": up}, []),
            "bgp": (
                intent(),
                {
                    "bgp": srl_bgp(
                        ("10.0.0.1", "established", "S"), ("10.0.0.3", "active", "S"), ("10.0.0.5", "idle", "-S")
                    )
                },
                [
                    ("bgp", "pass", ""),
                    ("bgp", "fail", "BGP peer 10.0.0.3 is active. Expected Established."),
                    ("bgp", "skipped", "BGP peer 10.0.0.5 is admin down."),
                ],
            ),
            "ospf": (
                intent(),
                {"ospf": srl_ospf(("10.255.0.2", "full"), ("10.255.0.3", "init"), ("10.255.0.4", "two-way"))},
                [
                    ("ospf", "pass", ""),
                    ("ospf", "fail", "OSPF neighbor 10.255.0.3 on ethernet-1/49.0 is init. Expected Full."),
                    ("ospf", "fail", "OSPF neighbor 10.255.0.4 on ethernet-1/49.0 is two-way. Expected Full."),
                ],
            ),
            "null system name": (
                cabled,
                {"lldp": srl_lldp(("ethernet-1/49", None, "ethernet-1/1")), "interface": up},
                [
                    ("lldp", "fail", f"{expected_spine} Found 00:00:5E:00:53:01 ethernet-1/1."),
                    ("interface", "pass", ""),
                ],
            ),
            "system name and no chassis ID": (
                cabled,
                {"lldp": {"LLDP-Interface": [NAMED]}, "interface": up},
                [("lldp", "pass", ""), ("interface", "pass", "")],
            ),
            "unknown lldp report key": (intent(), {"lldp": {"other": []}}, [("lldp", "error", bad)]),
            "unknown interface report key": (
                enabled,
                {"interface": {"other": []}},
                [("interface", "error", unreadable(SRL_INTERFACES))],
            ),
            "unknown bgp report key": (intent(), {"bgp": {"other": []}}, [("bgp", "error", unreadable(SRL_BGP))]),
            "unknown ospf report key": (intent(), {"ospf": {"other": []}}, [("ospf", "error", unreadable(SRL_OSPF))]),
            "missing key": (
                intent(),
                {"lldp": {"LLDP-Interface": [{"Name": "ethernet-1/49"}]}},
                [("lldp", "error", bad)],
            ),
            "wrong shape": (intent(), {"lldp": {"LLDP-Interface": 5}}, [("lldp", "error", bad)]),
            "object in place of a list": (intent(), {"lldp": {"LLDP-Interface": {}}}, [("lldp", "error", bad)]),
            "no system name": (
                cabled,
                {"lldp": {"LLDP-Interface": [UNNAMED]}, "interface": up},
                [
                    ("lldp", "fail", f"{expected_spine} Found 00:00:5E:00:53:01 ethernet-1/1."),
                    ("interface", "pass", ""),
                ],
            ),
        }
        for case, (node_intent, changes, expected) in cases.items():
            with self.subTest(case=case):
                rows = rows_of(node_intent, srl_outputs(changes), SRL_PORTS, "nokia_srlinux")
                self.assertEqual([(check, result, reason) for check, _, result, reason in rows], expected)
