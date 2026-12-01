"""Tests for the management subnet pool and the overlap check of the labs on a host."""

from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings
from nautobot.apps.testing import TestCase
from nautobot.extras.models import Status

from containerlab_orchestrator.choices import LabStatusChoices
from containerlab_orchestrator.constants import APP_NAME
from containerlab_orchestrator.models import Lab
from containerlab_orchestrator.subnets import (
    POOL_SETTING_MESSAGE,
    free_mgmt_subnet,
    overlapping_lab_count,
    subnet_pool,
)
from containerlab_orchestrator.tests.fixtures import create_containerlab_hosts, create_lab_devices, create_labs
from containerlab_orchestrator.tests.test_app_config import DEFAULT_SETTINGS


def pool_settings(pool):
    """Return the app settings with this mgmt_subnet_pool value."""
    return override_settings(PLUGINS_CONFIG={APP_NAME: {**DEFAULT_SETTINGS, "mgmt_subnet_pool": pool}})


class SubnetsTestCase(TestCase):
    """Test the free subnet and the overlap count against the labs of each host."""

    @classmethod
    def setUpTestData(cls):
        cls.hosts = create_containerlab_hosts()
        cls.lab_a, cls.lab_b, cls.lab_a_clab02 = create_labs(cls.hosts, create_lab_devices())
        cls.planned = Status.objects.get(name=LabStatusChoices.PLANNED)

    def make_lab(self, host, mgmt_subnet):
        """Return a saved Planned lab on the host with this subnet."""
        return Lab.objects.create(
            name=f"subnet-{Lab.objects.count() + 1}", host=host, status=self.planned, mgmt_subnet=mgmt_subnet
        )

    def test_overlapping_lab_count_counts_labs_on_the_same_host_only(self):
        clab01, clab02, clab03 = self.hosts[0], self.hosts[1], self.hosts[2]
        self.assertEqual(overlapping_lab_count(clab01, "172.20.0.0/16"), 2)
        self.assertEqual(overlapping_lab_count(clab01, "172.20.22.0/24"), 1)
        self.assertEqual(overlapping_lab_count(clab01, "10.10.0.0/30"), 0)
        self.assertEqual(overlapping_lab_count(clab02, "10.10.0.0/16"), 1)
        self.assertEqual(overlapping_lab_count(clab03, "172.20.0.0/16"), 0)

    def test_overlapping_lab_count_counts_a_lab_that_the_user_cannot_view(self):
        alice = get_user_model().objects.get(username="alice")
        self.assertFalse(Lab.objects.restrict(alice, "view").filter(pk=self.lab_b.pk).exists())
        self.assertEqual(overlapping_lab_count(self.hosts[0], "172.20.22.0/24"), 1)

    def test_overlapping_lab_count_skips_a_stored_subnet_that_is_not_valid(self):
        bad_lab = self.make_lab(self.hosts[2], "10.60.0.0/24")
        Lab.objects.filter(pk=bad_lab.pk).update(mgmt_subnet="not-a-subnet")
        self.assertEqual(overlapping_lab_count(self.hosts[2], "10.0.0.0/8"), 0)

    def test_free_mgmt_subnet_skips_a_used_and_an_overlapping_subnet(self):
        clab01, clab02 = self.hosts[0], self.hosts[1]
        self.make_lab(clab01, "172.20.0.0/24")
        self.make_lab(clab01, "172.20.1.128/25")
        self.make_lab(clab02, "172.20.2.0/24")
        self.assertEqual(free_mgmt_subnet(clab01), "172.20.2.0/24")
        self.assertEqual(free_mgmt_subnet(clab02), "172.20.0.0/24")

    def test_free_mgmt_subnet_returns_none_when_the_pool_is_full(self):
        self.make_lab(self.hosts[2], "10.50.0.0/25")
        with pool_settings("10.50.0.0/24"):
            self.assertIsNone(free_mgmt_subnet(self.hosts[2]))
            self.assertEqual(free_mgmt_subnet(self.hosts[1]), "10.50.0.0/24")

    def test_subnet_pool_rejects_a_pool_smaller_than_a_24(self):
        for pool in ("10.0.0.0/25", "10.0.0.1/24", "not-a-subnet", "224.0.0.0/8", 1, None):
            with self.subTest(pool=pool), pool_settings(pool):
                with self.assertRaisesMessage(ImproperlyConfigured, POOL_SETTING_MESSAGE):
                    subnet_pool()

    def test_subnet_pool_accepts_a_24_and_a_larger_pool(self):
        for pool in ("10.0.0.0/24", "10.0.0.0/8"):
            with self.subTest(pool=pool), pool_settings(pool):
                self.assertEqual(str(subnet_pool()), pool)
