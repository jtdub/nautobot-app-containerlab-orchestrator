"""Tests for the report of a lab check and its write to the lab."""

import uuid
from datetime import datetime, timezone

from django.core.exceptions import ValidationError
from django.urls import reverse
from nautobot.apps.testing import TestCase
from nautobot.extras.models import Status

from containerlab_orchestrator.choices import LabStatusChoices
from containerlab_orchestrator.lab_check import (
    CHECK_CHANGED_MESSAGE,
    CHECK_LAB_DELETED_MESSAGE,
    FAIL,
    INCOMPLETE,
    NO_COMMANDS_MESSAGE,
    NO_DEVICE_MESSAGE,
    NOT_RUNNING_MESSAGE,
    PASS,
    lab_result,
    report,
    skip_reason,
    write_check_report,
)
from containerlab_orchestrator.models import Lab, LabNode
from containerlab_orchestrator.tests.fixtures import create_containerlab_hosts
from containerlab_orchestrator.tests.test_views import LAB_DETAIL_PERMISSIONS, create_lab_view_data
from containerlab_orchestrator.views import NO_CHECK_TEXT

CHECKED_AT = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)
STORED_REPORT = {"result": "pass", "checks": []}


def check_row(result, node="leaf1", check="interface"):
    """Return one check row with the result."""
    return {"node": node, "check": check, "subject": "Ethernet1", "result": result, "reason": ""}


class SkipReasonTestCase(TestCase):
    """Test the reason that a node is not checkable."""

    def test_skip_reason_follows_the_order_stub_no_device_kind_not_running(self):
        device_id = uuid.uuid4()
        cases = {
            "stub of a kind with no wrapper, not running": (
                LabNode(node_name="wan1", is_stub=True, kind="linux"),
                NO_COMMANDS_MESSAGE.format(node="wan1", kind="linux"),
            ),
            "no device, kind with no wrapper, not running": (
                LabNode(node_name="leaf1", kind="linux"),
                NO_DEVICE_MESSAGE.format(node="leaf1"),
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
                self.assertEqual(skip_reason(node, {"leaf1", "wan1", "host1"}), expected)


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

    def test_lab_save_keeps_last_check(self):
        Lab.objects.filter(pk=self.lab.pk).update(last_check=STORED_REPORT)
        stale = Lab.objects.get(pk=self.lab.pk)
        stale.last_check = {}
        stale.mgmt_subnet = "172.20.41.0/24"

        stale.validated_save()

        saved = self._saved()
        self.assertEqual((saved.mgmt_subnet, saved.last_check), ("172.20.41.0/24", STORED_REPORT))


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
