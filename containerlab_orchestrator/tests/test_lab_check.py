"""Tests for the report of a lab check and its write to the lab."""

import json
import uuid
from datetime import datetime, timezone
from unittest import mock

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.test import override_settings
from django.urls import reverse
from nautobot.apps.testing import TestCase
from nautobot.circuits.models import Circuit, CircuitTermination, CircuitType, Provider
from nautobot.extras.models import Status

from containerlab_orchestrator import topology
from containerlab_orchestrator.choices import LabStatusChoices
from containerlab_orchestrator.constants import APP_NAME, TEXT_LIMIT
from containerlab_orchestrator.inspection import Found, InspectRead
from containerlab_orchestrator.lab_check import (
    CHECK_CHANGED_MESSAGE,
    CHECK_LAB_DELETED_MESSAGE,
    FAIL,
    HIDDEN_DEVICE_MESSAGE,
    INCOMPLETE,
    NO_COMMANDS_MESSAGE,
    NO_DEVICE_MESSAGE,
    NODE_LIMIT_SETTING_MESSAGE,
    NOT_RUNNING_MESSAGE,
    PASS,
    SKIPPED,
    TOO_MANY_NODES_MESSAGE,
    check_node_limit,
    checkable_nodes,
    intent_text,
    lab_intent,
    lab_result,
    live_states,
    nos_name,
    report,
    skip_reason,
    write_check_report,
)
from containerlab_orchestrator.models import InterfaceMapping, Lab, LabNode
from containerlab_orchestrator.tests.fixtures import create_containerlab_hosts, create_lab_devices
from containerlab_orchestrator.tests.test_topology import TopologyTestCase
from containerlab_orchestrator.tests.test_views import LAB_DETAIL_PERMISSIONS, create_lab_view_data
from containerlab_orchestrator.views import NO_CHECK_TEXT

CHECKED_AT = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)
STORED_REPORT = {"result": "pass", "checks": []}


def check_row(result, node="leaf1", check="interface"):
    """Return one check row with the result."""
    return {"node": node, "check": check, "subject": "Ethernet1", "result": result, "reason": ""}


class SkipReasonTestCase(TestCase):
    """Test the reason that a node is not checkable."""

    def test_skip_reason_follows_the_order_stub_no_device_hidden_kind_not_running(self):
        device_id, hidden_id = uuid.uuid4(), uuid.uuid4()
        cases = {
            "stub of a kind with no wrapper, not running": (
                LabNode(node_name="wan1", is_stub=True, kind="linux"),
                NO_COMMANDS_MESSAGE.format(node="wan1", kind="linux"),
            ),
            "no device, kind with no wrapper, not running": (
                LabNode(node_name="leaf1", kind="linux"),
                NO_DEVICE_MESSAGE.format(node="leaf1"),
            ),
            "device that the user cannot view, kind with no wrapper, not running": (
                LabNode(node_name="host9", device_id=hidden_id, kind="linux"),
                HIDDEN_DEVICE_MESSAGE.format(node="host9"),
            ),
            "kind with no wrapper, not running": (
                LabNode(node_name="host1", device_id=device_id, kind="linux"),
                NO_COMMANDS_MESSAGE.format(node="host1", kind="linux"),
            ),
            "not running": (
                LabNode(node_name="spine9", device_id=device_id, kind="ceos"),
                NOT_RUNNING_MESSAGE.format(node="spine9"),
            ),
            "checkable, kind in another case": (LabNode(node_name="leaf1", device_id=device_id, kind="Ceos"), ""),
            "checkable SR Linux": (LabNode(node_name="leaf1", device_id=device_id, kind="srl"), ""),
        }
        for case, (node, expected) in cases.items():
            with self.subTest(case=case):
                self.assertEqual(skip_reason(node, {"leaf1", "wan1", "host1"}, {device_id}), expected)


class LiveStateTestCase(TestCase):
    """Test the read of the live containers and the node limit."""

    def test_live_states_reads_the_containers_and_writes_nothing(self):
        client, lab = mock.Mock(), Lab(name="check-lab")
        containers = [
            {"nodeName": "leaf1", "state": "running"},
            {"nodeName": "leaf2", "state": "exited"},
            {"state": "running"},
            "not a container",
        ]
        with (
            mock.patch(
                "containerlab_orchestrator.lab_check.read_containers",
                return_value=InspectRead(containers, Found.LISTED, []),
            ) as read,
            self.assertNumQueries(0),
        ):
            states = live_states(client, lab)

        read.assert_called_once_with(client, lab)
        self.assertEqual(states, {"leaf1": "running", "leaf2": "exited"})

    def test_check_node_limit_refuses_more_nodes_than_the_setting(self):
        lab = Lab(name="check-lab")
        with override_settings(PLUGINS_CONFIG={APP_NAME: {"max_check_nodes": 2}}):
            check_node_limit(lab, 2)
            with self.assertRaisesMessage(ValidationError, TOO_MANY_NODES_MESSAGE.format(lab=lab, count=3, limit=2)):
                check_node_limit(lab, 3)
        for value in (0, True, "20"):
            with self.subTest(value=value):
                with override_settings(PLUGINS_CONFIG={APP_NAME: {"max_check_nodes": value}}):
                    with self.assertRaisesMessage(ImproperlyConfigured, NODE_LIMIT_SETTING_MESSAGE):
                        check_node_limit(lab, 1)


class NosNameTestCase(TestCase):
    """Test the name of an interface on the node."""

    def test_nos_name_maps_ceos_breakout_and_srlinux_names_and_keeps_each_other_name(self):
        cases = (
            ("ceos", "eth3", "Ethernet3"),
            ("ceos", "eth1_1", "Ethernet1/1"),
            ("ceos", "eth12_4", "Ethernet12/4"),
            ("ceos", "eth1_", "eth1_"),
            ("Ceos", "Ethernet1", "Ethernet1"),
            ("srl", "e1-2", "ethernet-1/2"),
            ("nokia_srlinux", "e1-1-1", "e1-1-1"),
            ("linux", "eth1", "eth1"),
        )
        for kind, container_name, expected in cases:
            with self.subTest(kind=kind, container_name=container_name):
                self.assertEqual(nos_name(kind, container_name), expected)


class LabResultTestCase(TestCase):
    """Test the result of the whole lab and the stored report."""

    def test_lab_result_is_fail_incomplete_or_pass(self):
        cases = {
            "one fail": ([check_row("pass"), check_row("fail"), check_row("error")], 1, FAIL),
            "no checkable node": ([check_row("skipped")], 0, INCOMPLETE),
            "one error and no fail": ([check_row("pass"), check_row("error")], 1, INCOMPLETE),
            "only pass and skipped": ([check_row("pass"), check_row("skipped")], 2, PASS),
            "checkable node with no row": ([], 1, PASS),
        }
        for case, (rows, checkable_count, expected) in cases.items():
            with self.subTest(case=case):
                self.assertEqual(lab_result(rows, checkable_count), expected)

    def test_report_has_the_counts_and_string_ids(self):
        rows = [check_row("pass"), check_row("pass"), check_row("fail"), check_row("skipped", node="host1")]
        job_result_id = uuid.uuid4()

        value = report(rows, 1, "Lab checker", job_result_id, CHECKED_AT)

        self.assertEqual(
            value,
            {
                "result": FAIL,
                "checked_at": "2026-12-01T09:30:00+00:00",
                "agent": "Lab checker",
                "job_result_id": str(job_result_id),
                "counts": {"pass": 2, "fail": 1, "skipped": 1, "error": 0},
                "checks": rows,
            },
        )


class WriteCheckReportTestCase(TestCase):
    """Test the write of a report to the locked lab row."""

    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(
            name="check-lab",
            host=create_containerlab_hosts()[0],
            status=Status.objects.get_for_model(Lab).get(name=LabStatusChoices.DEPLOYED),
            mgmt_subnet="172.20.40.0/24",
        )

    def _saved(self):
        """Return the saved row of the lab."""
        return Lab.objects.get(pk=self.lab.pk)

    def test_write_check_report_keeps_last_updated(self):
        started = self._saved().last_updated

        write_check_report(self.lab, STORED_REPORT, started)

        saved = self._saved()
        self.assertEqual(saved.last_check, STORED_REPORT)
        self.assertEqual(saved.last_updated, started)

    def test_write_check_report_refuses_a_changed_lab_a_lab_not_deployed_and_a_deleted_lab(self):
        started = self._saved().last_updated
        changed = CHECK_CHANGED_MESSAGE.format(lab=self.lab)
        with self.subTest(case="changed"):
            Lab.objects.filter(pk=self.lab.pk).update(last_updated=CHECKED_AT)
            with self.assertRaisesMessage(ValidationError, changed):
                write_check_report(self.lab, STORED_REPORT, started)
            self.assertEqual(self._saved().last_check, {})
        with self.subTest(case="not deployed"):
            Lab.objects.filter(pk=self.lab.pk).update(
                last_updated=started, status=Status.objects.get(name=LabStatusChoices.FAILED)
            )
            with self.assertRaisesMessage(ValidationError, changed):
                write_check_report(self.lab, STORED_REPORT, started)
            self.assertEqual(self._saved().last_check, {})
        with self.subTest(case="deleted"):
            Lab.objects.filter(pk=self.lab.pk).delete()
            with self.assertRaisesMessage(ValidationError, CHECK_LAB_DELETED_MESSAGE.format(lab=self.lab)):
                write_check_report(self.lab, STORED_REPORT, started)

    def test_checkable_nodes_gives_skipped_rows_for_each_other_node(self):
        device = create_lab_devices()["leaf1"]
        for name, kind, extra in (
            ("leaf1", "ceos", {"device": device}),
            ("leaf2", "srl", {"device": device}),
            ("host1", "linux", {"device": device}),
            ("stub-wan1", "linux", {"is_stub": True}),
            ("spine1", "ceos", {}),
        ):
            LabNode.objects.create(lab=self.lab, node_name=name, kind=kind, image="ceos:4.37.0F", **extra)

        nodes, rows = checkable_nodes(self.lab, None, {"leaf1", "host1", "stub-wan1", "spine1"})

        self.assertEqual([node.node_name for node in nodes], ["leaf1"])
        self.assertEqual(
            [(row["node"], row["result"], row["reason"]) for row in rows],
            [
                ("host1", SKIPPED, NO_COMMANDS_MESSAGE.format(node="host1", kind="linux")),
                ("leaf2", SKIPPED, NOT_RUNNING_MESSAGE.format(node="leaf2")),
                ("spine1", SKIPPED, NO_DEVICE_MESSAGE.format(node="spine1")),
                ("stub-wan1", SKIPPED, NO_COMMANDS_MESSAGE.format(node="stub-wan1", kind="linux")),
            ],
        )
        self.assertEqual(
            rows[0],
            {
                "node": "host1",
                "check": "",
                "subject": "host1",
                "result": SKIPPED,
                "reason": NO_COMMANDS_MESSAGE.format(node="host1", kind="linux"),
                "command": "",
                "return_code": None,
            },
        )

    def test_checkable_nodes_skips_a_node_whose_device_the_user_cannot_view(self):
        devices = create_lab_devices()
        for name in ("leaf1", "leaf2"):
            LabNode.objects.create(
                lab=self.lab, node_name=name, kind="ceos", image="ceos:4.37.0F", device=devices[name]
            )
        self.add_permissions("dcim.view_device", constraints={"name": "leaf1"})

        nodes, rows = checkable_nodes(self.lab, self.user, {"leaf1", "leaf2"})

        self.assertEqual([node.node_name for node in nodes], ["leaf1"])
        self.assertEqual(
            [(row["node"], row["result"], row["reason"], row["command"]) for row in rows],
            [("leaf2", SKIPPED, HIDDEN_DEVICE_MESSAGE.format(node="leaf2"), "")],
        )

    def test_lab_save_keeps_last_check(self):
        Lab.objects.filter(pk=self.lab.pk).update(last_check=STORED_REPORT)
        stale = Lab.objects.get(pk=self.lab.pk)
        stale.last_check = {}
        stale.mgmt_subnet = "172.20.41.0/24"

        stale.validated_save()

        saved = self._saved()
        self.assertEqual((saved.mgmt_subnet, saved.last_check), ("172.20.41.0/24", STORED_REPORT))


class LabIntentTestCase(TopologyTestCase):
    """Test the Nautobot intent of a lab: two ceos nodes, one SR Linux node, one Linux host, and one stub."""

    RUNNING = frozenset({"arista1", "arista2", "nokia1", "host1", "stub-wan1"})

    @classmethod
    def setUpTestData(cls):
        """Create the lab nodes and the cables between them, to one outside device, and to one hidden device."""
        super().setUpTestData()
        InterfaceMapping.objects.create(
            node_mapping=cls.nokia_mapping, physical_name="ethernet-1/1", container_name="e1-1"
        )
        cls.host1, cls.wan1, cls.wan2 = (cls.add_device(name) for name in ("host1", "wan1", "wan2"))
        cls.lab = Lab.objects.create(
            name="intent-lab",
            host=create_containerlab_hosts()[0],
            status=Status.objects.get_for_model(Lab).get(name=LabStatusChoices.DEPLOYED),
            mgmt_subnet="172.20.41.0/24",
        )
        for device, kind in (
            (cls.arista1, "ceos"),
            (cls.arista2, "Ceos"),
            (cls.nokia1, "nokia_srlinux"),
            (cls.host1, "linux"),
        ):
            LabNode.objects.create(lab=cls.lab, node_name=device.name, device=device, kind=kind, image="image:1")
        LabNode.objects.create(lab=cls.lab, node_name="stub-wan1", is_stub=True, kind="linux", image="alpine:latest")
        cls.cable(cls.arista1, "GigabitEthernet0/1", cls.arista2, "GigabitEthernet0/2")
        cls.cable(cls.arista1, "GigabitEthernet0/2", cls.nokia1, "ethernet-1/1")
        cls.cable(cls.arista1, "GigabitEthernet0/10", cls.host1, "eth0")
        cls.cable(cls.arista2, "GigabitEthernet0/1", cls.wan1, "GigabitEthernet0/1")
        cls.cable(cls.arista2, "Ethernet9", cls.wan2, "Uplink-secret")
        cls.connect(
            *(cls.add_interfaces(device, "Management1", mgmt_only=True)[0] for device in (cls.arista1, cls.arista2))
        )
        cls.breakout_local = cls.cable(cls.arista1, "Ethernet20", cls.arista2, "Ethernet20")[0]
        (cls.circuit_local,) = cls.add_interfaces(cls.nokia1, "ethernet-1/9")
        circuit = Circuit.objects.create(
            cid="intent-circuit",
            provider=Provider.objects.create(name="Intent provider"),
            circuit_type=CircuitType.objects.create(name="Intent transit"),
            status=Status.objects.get_for_model(Circuit).first(),
        )
        cls.connect(
            cls.circuit_local, CircuitTermination.objects.create(circuit=circuit, term_side="A", location=cls.site1)
        )

    @classmethod
    def cable(cls, local_device, local_name, far_device, far_name):
        """Return the local and the far interface of a new cable between the two devices."""
        (local,) = cls.add_interfaces(local_device, local_name)
        (far,) = cls.add_interfaces(far_device, far_name)
        cls.connect(local, far)
        return local, far

    @staticmethod
    def interfaces(intent, node):
        """Return the intent of each interface of the node, by its Nautobot name."""
        return {interface["name"]: interface for interface in intent[node]["interfaces"]}

    def test_lab_intent_gives_the_peer_the_container_name_and_the_nos_name(self):
        intent = lab_intent(self.lab, None, self.RUNNING)

        self.assertEqual(list(intent), ["arista1", "arista2", "nokia1"])
        self.assertEqual(
            {key: intent["nokia1"][key] for key in ("node", "device", "kind")},
            {"node": "nokia1", "device": "nokia1", "kind": "nokia_srlinux"},
        )
        self.assertEqual(
            self.interfaces(intent, "arista1")["GigabitEthernet0/1"],
            {
                "name": "GigabitEthernet0/1",
                "container_name": "eth1",
                "nos_name": "Ethernet1",
                "enabled": True,
                "mgmt_only": False,
                "peer": {
                    "node": "arista2",
                    "device": "arista2",
                    "interface": "GigabitEthernet0/2",
                    "nos_name": "Ethernet2",
                    "checkable": True,
                },
            },
        )
        nokia = self.interfaces(intent, "nokia1")["ethernet-1/1"]
        self.assertEqual((nokia["container_name"], nokia["nos_name"]), ("e1-1", "ethernet-1/1"))
        self.assertEqual(nokia["peer"]["node"], "arista1")
        self.assertEqual(self.interfaces(intent, "arista2")["Ethernet9"]["nos_name"], "Ethernet3")

    def test_lab_intent_hides_a_peer_that_the_user_cannot_view(self):
        self.add_permissions("dcim.view_device", constraints={"name__in": ["arista1", "arista2", "wan1"]})

        intent = lab_intent(self.lab, self.user, self.RUNNING)

        self.assertEqual(self.interfaces(intent, "arista2")["Ethernet9"]["peer"], {"hidden": True})
        self.assertEqual(list(intent), ["arista1", "arista2"])
        for name in ("GigabitEthernet0/2", "GigabitEthernet0/10"):
            with self.subTest(interface=name):
                self.assertEqual(self.interfaces(intent, "arista1")[name]["peer"], {"hidden": True})
        for hidden_name in ("nokia1", "host1", "ethernet-1/1"):
            self.assertNotIn(hidden_name, json.dumps(intent))
        self.assertNotIn("wan2", json.dumps(intent))
        self.assertNotIn("Uplink-secret", json.dumps(intent))
        self.assertEqual(
            self.interfaces(lab_intent(self.lab, None, self.RUNNING), "arista2")["Ethernet9"]["peer"],
            {"stub": True, "device": "wan2", "interface": "Uplink-secret"},
        )

    def test_lab_intent_leaves_out_a_hidden_peer_interface_with_a_host_variable_marker(self):
        self.add_permissions("dcim.view_device", constraints={"name__in": ["arista1", "arista2", "wan1"]})
        InterfaceMapping.objects.create(
            node_mapping=self.arista_mapping, physical_name="Ethernet9", container_name="eth${X}"
        )

        intent = lab_intent(self.lab, self.user, self.RUNNING)

        self.assertNotIn("Ethernet9", self.interfaces(intent, "arista2"))
        self.assertEqual(self.interfaces(intent, "arista2")["GigabitEthernet0/1"]["peer"]["device"], "wan1")

    def test_lab_intent_has_each_node_that_checkable_nodes_gives_for_a_restricted_user(self):
        self.add_permissions("dcim.view_device", constraints={"name__in": ["arista1", "arista2", "wan1"]})

        nodes, rows = checkable_nodes(self.lab, self.user, self.RUNNING)
        intent = lab_intent(self.lab, self.user, self.RUNNING)

        self.assertEqual([node.node_name for node in nodes], list(intent))
        self.assertEqual(
            {row["node"]: row["reason"] for row in rows if row["node"] in ("nokia1", "host1")},
            {
                "nokia1": HIDDEN_DEVICE_MESSAGE.format(node="nokia1"),
                "host1": HIDDEN_DEVICE_MESSAGE.format(node="host1"),
            },
        )

    def test_lab_intent_leaves_out_mgmt_only_breakout_and_non_interface_cables(self):
        real_peers = topology._cable_peers  # pylint: disable=protected-access

        def breakout_peers(termination):
            peers = real_peers(termination)
            return peers * 2 if termination.pk == self.breakout_local.pk else peers

        with mock.patch.object(topology, "_cable_peers", side_effect=breakout_peers):
            intent = lab_intent(self.lab, None, self.RUNNING)

        self.assertEqual(
            set(self.interfaces(intent, "arista1")),
            {"GigabitEthernet0/1", "GigabitEthernet0/2", "GigabitEthernet0/10"},
        )
        self.assertEqual(set(self.interfaces(intent, "nokia1")), {"ethernet-1/1"})

        with self.subTest(case="container name with a host variable marker"):
            InterfaceMapping.objects.filter(node_mapping=self.nokia_mapping, physical_name="ethernet-1/1").update(
                container_name="eth${X}"
            )
            intent = lab_intent(self.lab, None, self.RUNNING)
            self.assertEqual(
                set(self.interfaces(intent, "arista1")), {"GigabitEthernet0/1", "GigabitEthernet0/10", "Ethernet20"}
            )
            self.assertEqual(self.interfaces(intent, "nokia1"), {})

    def test_lab_intent_marks_stub_and_linux_peers(self):
        intent = lab_intent(self.lab, None, self.RUNNING)

        self.assertEqual(
            self.interfaces(intent, "arista1")["GigabitEthernet0/10"]["peer"],
            {"node": "host1", "device": "host1", "interface": "eth0", "nos_name": "eth1", "checkable": False},
        )
        self.assertEqual(
            self.interfaces(intent, "arista2")["GigabitEthernet0/1"]["peer"],
            {"stub": True, "device": "wan1", "interface": "GigabitEthernet0/1"},
        )

    def test_lab_intent_marks_a_peer_that_does_not_run_not_checkable(self):
        intent = lab_intent(self.lab, None, self.RUNNING - {"arista2"})

        self.assertEqual(list(intent), ["arista1", "nokia1"])
        self.assertEqual(
            self.interfaces(intent, "arista1")["GigabitEthernet0/1"]["peer"],
            {
                "node": "arista2",
                "device": "arista2",
                "interface": "GigabitEthernet0/2",
                "nos_name": "Ethernet2",
                "checkable": False,
            },
        )

    def test_intent_text_marks_a_cut_intent(self):
        small = {"leaf1": {"node": "leaf1", "interfaces": []}}
        self.assertEqual(intent_text(small), (json.dumps(small), False))

        text, cut = intent_text({"leaf1": {"node": "leaf1", "interfaces": ["x" * TEXT_LIMIT]}})

        self.assertEqual((len(text), cut), (TEXT_LIMIT, True))


class LastCheckPanelTestCase(TestCase):
    """Test the Last check panel on the lab page."""

    @classmethod
    def setUpTestData(cls):
        cls.lab_a = create_lab_view_data()[2][0]

    def setUp(self):
        super().setUp()
        self.add_permissions(*LAB_DETAIL_PERMISSIONS)

    def get_lab_a_page(self):
        """Return the response of the lab-a (clab01) page."""
        return self.client.get(self.lab_a.get_absolute_url())

    def get_last_check_card(self):
        """Return the HTML of the Last check card of the lab-a (clab01) page."""
        body = self.get_lab_a_page().content.decode()
        start = body.index("<strong>LAST CHECK</strong>")
        return body[start : body.find("card-header", start)]

    def store_check(self, **changes):
        """Store a fail report with one failed row on lab-a, with the given changes, and return the Job Result ID."""
        job_result_id = str(uuid.uuid4())
        row = {
            "node": "leaf1",
            "check": "interface",
            "subject": "Ethernet1",
            "result": "fail",
            "reason": "Ethernet1 is down. Nautobot has it enabled.",
            "command": "show interfaces status | json",
            "return_code": 0,
            "explanation": "The peer port is shut.",
        }
        check = {
            "result": "fail",
            "checked_at": "2026-12-01T09:30:00+00:00",
            "agent": "Lab checker",
            "job_result_id": job_result_id,
            "counts": {"pass": 3, "fail": 1, "skipped": 2, "error": 0},
            "checks": [{**row, **changes}],
        }
        Lab.objects.filter(pk=self.lab_a.pk).update(last_check=check)
        return job_result_id

    def test_lab_page_shows_the_last_check_panel_and_the_empty_text(self):
        with self.subTest(case="no check"):
            self.assertIn(NO_CHECK_TEXT, self.get_last_check_card())
        self.store_check()
        card = self.get_last_check_card()
        for text in (
            '<span class="badge text-bg-danger">fail</span>',
            "Dec. 1, 2026",
            "Lab checker",
            "3 passed, 1 failed, 2 skipped, 0 errors.",
            '<table class="table table-hover nb-table-headings">',
            '<th class="text-body-secondary">Return code</th>',
            "<td>leaf1</td>",
            "<td>Ethernet1 is down. Nautobot has it enabled.</td>",
            "<td>The peer port is shut.</td>",
            "<td>show interfaces status | json</td>",
            "<td>0</td>",
        ):
            with self.subTest(text=text):
                self.assertIn(text, card)
        self.assertNotIn(NO_CHECK_TEXT, card)

    def test_last_check_badges_use_text_bg_classes_with_readable_text(self):
        for result, badge in ((PASS, "text-bg-success"), (INCOMPLETE, "text-bg-secondary")):
            with self.subTest(result=result):
                self.store_check()
                check = Lab.objects.get(pk=self.lab_a.pk).last_check
                Lab.objects.filter(pk=self.lab_a.pk).update(last_check={**check, "result": result})
                self.assertIn(f'<span class="badge {badge}">{result}</span>', self.get_last_check_card())

    def test_last_check_panel_escapes_html_and_links_the_job_result(self):
        script = "<script>alert(1)</script>"
        job_result_id = self.store_check(node=script, reason=script, explanation=f"<b>{script}</b>")

        card = self.get_last_check_card()

        self.assertNotIn(script, card)
        self.assertNotIn("<b>", card)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", card)
        self.assertIn(f'href="{reverse("extras:jobresult", kwargs={"pk": job_result_id})}"', card)

    def test_lab_page_shows_the_empty_text_for_a_bad_stored_report(self):
        for check in (
            {"checked_at": None, "checks": ["x"], "job_result_id": ""},
            {
                "result": "pass",
                "checked_at": "2026-13-45T00:00:00+00:00",
                "job_result_id": str(uuid.uuid4()),
                "checks": [],
            },
            {"result": "pass", "job_result_id": str(uuid.uuid4()), "checks": ["x"]},
            {"result": "pass", "job_result_id": "", "checks": []},
            ["not", "a", "dict"],
        ):
            with self.subTest(check=check):
                Lab.objects.filter(pk=self.lab_a.pk).update(last_check=check)
                response = self.get_lab_a_page()
                self.assertEqual(response.status_code, 200)
                self.assertIn(NO_CHECK_TEXT, self.get_last_check_card())
