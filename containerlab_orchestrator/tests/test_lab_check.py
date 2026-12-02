"""Tests for the report of a lab check and its write to the lab."""

import uuid
from datetime import datetime, timezone

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase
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

CHECKED_AT = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)
STORED_REPORT = {"result": "pass", "checks": []}


def check_row(result, node="leaf1", check="interface"):
    """Return one check row with the result."""
    return {"node": node, "check": check, "subject": "Ethernet1", "result": result, "reason": ""}


class SkipReasonTestCase(SimpleTestCase):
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


class LabResultTestCase(SimpleTestCase):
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
