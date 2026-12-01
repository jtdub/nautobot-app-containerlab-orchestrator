"""Tests for the read-only lab tools that nautobot-ai-models agents call."""

import importlib
import json
import unittest
from unittest import mock

import requests
import yaml
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from nautobot.apps.testing import TestCase
from nautobot.dcim.models import Device, Location, Platform
from nautobot.extras.models import DynamicGroup, Status

from containerlab_orchestrator.constants import APP_NAME
from containerlab_orchestrator.models import ContainerlabHost, Lab, NodeMapping
from containerlab_orchestrator.tests.fixtures import (
    create_containerlab_hosts,
    create_lab_devices,
    create_labs,
    grant_permission,
    patch_secret_variables,
    store_yaml,
)
from containerlab_orchestrator.tests.test_app_config import DEFAULT_SETTINGS
from containerlab_orchestrator.tests.test_clab_client import fake_response, login_response

AI_MODELS_APP = "nautobot_ai_models"
"""The app label of nautobot-ai-models, an optional extra."""

READ_ONLY_TOOLS = (
    "clab_list_labs",
    "clab_get_lab_topology",
    "clab_get_lab_inspect",
    "clab_list_unmapped_devices",
    "clab_list_host_images",
    "clab_find_devices",
    "clab_list_device_groups",
    "clab_free_mgmt_subnet",
)
"""The names of the read-only tools that this module registers."""

TOPOLOGY_WITH_CONFIGS = """name: lab-a
topology:
  nodes:
    leaf1:
      kind: ceos
      image: ceos:4.32.0F
      startup-config: "hostname leaf1\\nusername admin secret s3cret"
      enforce-startup-config: true
    stub-wan1: {kind: linux, image: alpine:latest}
  links:
    - endpoints: ["leaf1:eth1", "stub-wan1:eth1"]
"""
"""A topology YAML in which one node has a startup config."""


@unittest.skipUnless(apps.is_installed(AI_MODELS_APP), "The tools need nautobot-ai-models.")
class AIToolsTestCase(TestCase):
    """Call the read-only lab tools as users with different view permissions."""

    @classmethod
    def setUpClass(cls):
        """Import the tools and the nautobot-ai-models helpers, which exist only with the extra."""
        super().setUpClass()
        cls.ai_tools = importlib.import_module("containerlab_orchestrator.ai_tools")
        cls.ai_registry = importlib.import_module(f"{AI_MODELS_APP}.tools")
        cls.tool_records = importlib.import_module(f"{AI_MODELS_APP}.services.tool_records")
        cls.kinds = importlib.import_module(f"{AI_MODELS_APP}.choices").AIToolKindChoices

    def setUp(self):
        """Create the hosts, the labs, and the users: alice views her own labs, admin views all labs."""
        super().setUp()
        self.hosts = create_containerlab_hosts()
        self.lab_a, self.lab_b, self.lab_a_clab02 = create_labs(self.hosts, create_lab_devices())
        self.users = {user.username: user for user in get_user_model().objects.all()}
        self.alice = self.users["alice"]
        grant_permission(self.alice, Lab, "view", constraints={"owner__username": "alice"})
        self.admin = get_user_model().objects.create_user(username="lab-admin")
        grant_permission(self.admin, Lab, "view")

    @staticmethod
    def call(tool, *args, **kwargs):
        """Call the tool and return its JSON output as a dict."""
        return json.loads(tool(*args, **kwargs))

    def test_sync_tool_records_writes_a_read_only_record_for_each_tool(self):
        ai_tool = apps.get_model(AI_MODELS_APP, "AITool")
        registered = self.ai_registry.tools_from_module(self.ai_tools.__name__)
        self.assertEqual(set(READ_ONLY_TOOLS), set(registered))
        self.tool_records.sync_tool_records(
            registered,
            kind=self.kinds.REGISTERED,
            existing=ai_tool.objects.filter(kind=self.kinds.REGISTERED),
        )
        records = ai_tool.objects.filter(name__in=READ_ONLY_TOOLS)
        self.assertEqual(set(records.values_list("name", flat=True)), set(READ_ONLY_TOOLS))
        for record in records:
            with self.subTest(name=record.name):
                self.assertEqual(record.kind, self.kinds.REGISTERED)
                self.assertFalse(record.writable)
                self.assertNotIn("user", record.argument_schema.get("properties", {}))
        find_devices = records.get(name="clab_find_devices")
        self.assertEqual(find_devices.argument_schema["properties"]["device_filter"], {"type": "object"})

    def test_registered_list_labs_filters_by_the_user(self):
        registered = self.ai_registry.get_registered_tool("clab_list_labs")
        self.assertTrue(registered.takes_user)
        alice_ids = [lab["id"] for lab in json.loads(registered.callable(user=self.alice))["labs"]]
        admin_ids = [lab["id"] for lab in json.loads(registered.callable(user=self.admin))["labs"]]
        self.assertEqual(alice_ids, [str(self.lab_a.pk)])
        self.assertEqual(sorted(admin_ids), sorted(str(lab.pk) for lab in (self.lab_a, self.lab_b, self.lab_a_clab02)))

    def test_list_labs_returns_id_name_status_and_host(self):
        self.assertEqual(
            self.call(self.ai_tools.clab_list_labs, user=self.alice),
            {
                "labs": [{"id": str(self.lab_a.pk), "name": "lab-a", "status": "Planned", "host": "clab01"}],
                "count": 1,
                "more": 0,
            },
        )

    def test_list_labs_returns_an_empty_list_to_a_user_who_views_no_lab(self):
        nobody = get_user_model().objects.create_user(username="nobody")
        self.assertEqual(self.call(self.ai_tools.clab_list_labs, user=nobody), {"labs": [], "count": 0, "more": 0})

    def test_list_labs_returns_50_labs_and_the_count_of_the_rest(self):
        status = Status.objects.get_for_model(Lab).get(name="Planned")
        Lab.objects.bulk_create(
            Lab(name=f"bulk-{number:02d}", host=self.hosts[2], status=status, mgmt_subnet="10.99.0.0/24")
            for number in range(self.ai_tools.LAB_LIST_LIMIT)
        )
        output = self.call(self.ai_tools.clab_list_labs, user=self.admin)
        self.assertEqual(len(output["labs"]), self.ai_tools.LAB_LIST_LIMIT)
        self.assertEqual((output["count"], output["more"]), (self.ai_tools.LAB_LIST_LIMIT, 3))

    def test_get_lab_topology_hides_a_lab_that_the_user_cannot_view(self):
        store_yaml(self.lab_b, TOPOLOGY_WITH_CONFIGS)
        self.assertEqual(
            self.ai_tools.clab_get_lab_topology(str(self.lab_b.pk), user=self.alice), self.ai_tools.NO_LAB_MESSAGE
        )
        self.assertNotIn("lab-b", self.ai_tools.NO_LAB_MESSAGE)

    def test_get_lab_topology_refuses_an_id_that_is_not_a_uuid(self):
        for lab_id in ("lab-a", "", "1"):
            with self.subTest(lab_id=lab_id):
                self.assertEqual(
                    self.ai_tools.clab_get_lab_topology(lab_id, user=self.admin), self.ai_tools.NO_LAB_MESSAGE
                )

    def test_get_lab_topology_hides_a_lab_that_does_not_exist(self):
        lab_id = str(self.lab_b.pk)
        self.lab_b.delete()
        self.assertEqual(self.ai_tools.clab_get_lab_topology(lab_id, user=self.admin), self.ai_tools.NO_LAB_MESSAGE)

    def test_get_lab_topology_removes_startup_configs(self):
        store_yaml(self.lab_a, TOPOLOGY_WITH_CONFIGS)
        output = self.call(self.ai_tools.clab_get_lab_topology, str(self.lab_a.pk), user=self.alice)
        self.assertEqual((output["lab"], output["host"], output["truncated"]), ("lab-a", "clab01", False))
        self.assertNotIn("hostname leaf1", output["topology_yaml"])
        self.assertNotIn("s3cret", output["topology_yaml"])
        nodes = yaml.safe_load(output["topology_yaml"])["topology"]["nodes"]
        self.assertEqual(nodes["leaf1"], {"kind": "ceos", "image": "ceos:4.32.0F", "enforce-startup-config": True})
        self.assertEqual(nodes["stub-wan1"], {"kind": "linux", "image": "alpine:latest"})

    def test_get_lab_topology_truncates_a_large_topology(self):
        nodes = {f"node{number:04d}": {"kind": "linux", "image": "alpine:latest"} for number in range(1000)}
        store_yaml(self.lab_a, yaml.safe_dump({"name": "lab-a", "topology": {"nodes": nodes}}))
        output = self.call(self.ai_tools.clab_get_lab_topology, str(self.lab_a.pk), user=self.alice)
        self.assertTrue(output["truncated"])
        self.assertEqual(len(output["topology_yaml"]), self.ai_tools.TEXT_LIMIT)

    def test_get_lab_topology_says_when_the_lab_has_no_build(self):
        self.assertEqual(
            self.ai_tools.clab_get_lab_topology(str(self.lab_a.pk), user=self.alice),
            self.ai_tools.NO_TOPOLOGY_MESSAGE.format(lab="lab-a"),
        )

    def test_get_lab_inspect_hides_a_lab_that_the_user_cannot_view(self):
        Lab.objects.filter(pk=self.lab_b.pk).update(last_inspect={"containers": []})
        self.assertEqual(
            self.ai_tools.clab_get_lab_inspect(str(self.lab_b.pk), user=self.alice), self.ai_tools.NO_LAB_MESSAGE
        )
        self.assertEqual(
            self.ai_tools.clab_get_lab_inspect("not-a-uuid", user=self.alice), self.ai_tools.NO_LAB_MESSAGE
        )

    def test_get_lab_inspect_says_when_there_is_no_inspect(self):
        self.assertEqual(
            self.ai_tools.clab_get_lab_inspect(str(self.lab_a.pk), user=self.alice),
            self.ai_tools.NO_INSPECT_MESSAGE.format(lab="lab-a"),
        )

    def test_get_lab_inspect_returns_the_last_inspect(self):
        inspect = {"lab-a": [{"name": "clab-lab-a-leaf1", "state": "running"}]}
        Lab.objects.filter(pk=self.lab_a.pk).update(last_inspect=inspect)
        self.assertEqual(
            self.call(self.ai_tools.clab_get_lab_inspect, str(self.lab_a.pk), user=self.alice),
            {"lab": "lab-a", "host": "clab01", "last_inspect": inspect, "truncated": False},
        )

    def test_get_lab_inspect_truncates_a_large_result(self):
        inspect = {"lab-a": [{"name": f"clab-lab-a-node{number:04d}", "state": "running"} for number in range(1000)]}
        Lab.objects.filter(pk=self.lab_a.pk).update(last_inspect=inspect)
        output = self.call(self.ai_tools.clab_get_lab_inspect, str(self.lab_a.pk), user=self.alice)
        self.assertNotIn("last_inspect", output)
        self.assertTrue(output["truncated"])
        self.assertEqual(output["last_inspect_text"], json.dumps(inspect)[: self.ai_tools.TEXT_LIMIT])


@unittest.skipUnless(apps.is_installed(AI_MODELS_APP), "The tools need nautobot-ai-models.")
class UnmappedDevicesToolTestCase(TestCase):
    """Call clab_list_unmapped_devices as users with different view permissions."""

    @classmethod
    def setUpClass(cls):
        """Import the tools, which exist only with the nautobot-ai-models extra."""
        super().setUpClass()
        cls.ai_tools = importlib.import_module("containerlab_orchestrator.ai_tools")

    def setUp(self):
        """Create lab-a, which selects leaf1, leaf2, and spine1, and map spine1 through its Platform."""
        super().setUp()
        self.devices = create_lab_devices()
        self.lab_a, self.lab_b, _ = create_labs(create_containerlab_hosts(), self.devices)
        self.alice = get_user_model().objects.get(username="alice")
        grant_permission(self.alice, Lab, "view", constraints={"owner__username": "alice"})
        linux = Platform.objects.create(name="linux")
        NodeMapping.objects.create(platform=linux, kind="linux", image="alpine:latest")
        Device.objects.filter(pk=self.devices["spine1"].pk).update(platform=linux)

    def test_list_unmapped_devices_returns_devices_with_no_node_mapping(self):
        grant_permission(self.alice, Device, "view")
        output = json.loads(self.ai_tools.clab_list_unmapped_devices(str(self.lab_a.pk), user=self.alice))
        expected = [
            {"id": str(self.devices[name].pk), "name": name, "device_type": "Lab switch", "platform": None}
            for name in ("leaf1", "leaf2")
        ]
        self.assertEqual(output, {"lab": "lab-a", "devices": expected, "count": 2, "more": 0})

    def test_list_unmapped_devices_caps_the_devices(self):
        grant_permission(self.alice, Device, "view")
        with mock.patch.object(self.ai_tools, "ITEM_LIST_LIMIT", 1):
            output = json.loads(self.ai_tools.clab_list_unmapped_devices(str(self.lab_a.pk), user=self.alice))
        self.assertEqual([device["name"] for device in output["devices"]], ["leaf1"])
        self.assertEqual((output["count"], output["more"]), (1, 1))

    def test_list_unmapped_devices_refuses_when_the_lab_selects_hidden_devices(self):
        grant_permission(self.alice, Device, "view", constraints={"name": "leaf1"})
        output = self.ai_tools.clab_list_unmapped_devices(str(self.lab_a.pk), user=self.alice)
        self.assertEqual(output, "You cannot view 2 of the devices that lab lab-a selects.")
        for hidden in ("leaf2", "spine1"):
            self.assertNotIn(hidden, output)

    def test_list_unmapped_devices_counts_all_devices_for_a_user_with_no_device_permission(self):
        output = self.ai_tools.clab_list_unmapped_devices(str(self.lab_a.pk), user=self.alice)
        self.assertEqual(output, "You cannot view 3 of the devices that lab lab-a selects.")

    def test_list_unmapped_devices_reads_cached_group_members_and_writes_nothing(self):
        bob = get_user_model().objects.get(username="bob")
        grant_permission(bob, Device, "view")
        grant_permission(bob, Lab, "view")
        with mock.patch.object(DynamicGroup, "update_cached_members") as update_cached_members:
            output = json.loads(self.ai_tools.clab_list_unmapped_devices(str(self.lab_b.pk), user=bob))
        update_cached_members.assert_not_called()
        self.assertEqual([device["name"] for device in output["devices"]], ["leaf1", "leaf2"])

    def test_list_unmapped_devices_reads_a_group_of_unknown_type(self):
        bob = get_user_model().objects.get(username="bob")
        grant_permission(bob, Device, "view")
        grant_permission(bob, Lab, "view")
        DynamicGroup.objects.filter(pk=self.devices["leaf_group"].pk).update(group_type="unknown")
        output = json.loads(self.ai_tools.clab_list_unmapped_devices(str(self.lab_b.pk), user=bob))
        self.assertEqual(output["count"], 2)

    def test_list_unmapped_devices_query_count_does_not_grow_with_the_devices(self):
        grant_permission(self.alice, Device, "view")
        leaf1 = self.devices["leaf1"]

        def count_queries():
            with CaptureQueriesContext(connection) as queries:
                output = json.loads(self.ai_tools.clab_list_unmapped_devices(str(self.lab_a.pk), user=self.alice))
            return len(queries), output["count"]

        count_queries()
        before, _ = count_queries()
        for number in range(3, 13):
            Device.objects.create(
                name=f"leaf{number}",
                device_type=leaf1.device_type,
                location=leaf1.location,
                status=leaf1.status,
                role=leaf1.role,
            )
        self.assertEqual(count_queries(), (before, 12))

    def test_list_unmapped_devices_hides_a_lab_that_the_user_cannot_view(self):
        grant_permission(self.alice, Device, "view")
        for lab_id in (str(self.lab_b.pk), "not-a-uuid"):
            with self.subTest(lab_id=lab_id):
                self.assertEqual(
                    self.ai_tools.clab_list_unmapped_devices(lab_id, user=self.alice), self.ai_tools.NO_LAB_MESSAGE
                )

    def test_list_unmapped_devices_returns_a_mapping_error_as_text(self):
        grant_permission(self.alice, Device, "view")
        settings = {**DEFAULT_SETTINGS, "default_node_mapping": {"kind": "linux"}}
        with override_settings(PLUGINS_CONFIG={APP_NAME: settings}):
            output = self.ai_tools.clab_list_unmapped_devices(str(self.lab_a.pk), user=self.alice)
        self.assertEqual(output, "The default_node_mapping setting must be a dict with a kind and an image.")


@unittest.skipUnless(apps.is_installed(AI_MODELS_APP), "The tools need nautobot-ai-models.")
class HostImagesToolTestCase(TestCase):
    """Call clab_list_host_images against a mocked transport."""

    @classmethod
    def setUpClass(cls):
        """Import the tools, which exist only with the nautobot-ai-models extra."""
        super().setUpClass()
        cls.ai_tools = importlib.import_module("containerlab_orchestrator.ai_tools")

    def setUp(self):
        """Create the hosts, a user who views clab01 only, and the patches of the secrets, transport, and close."""
        super().setUp()
        self.enterContext(patch_secret_variables())
        create_containerlab_hosts()
        self.user = get_user_model().objects.create_user(username="host-viewer")
        grant_permission(self.user, ContainerlabHost, "view", constraints={"name": "clab01"})
        self.send = self.enterContext(mock.patch.object(requests.adapters.HTTPAdapter, "send", autospec=True))
        self.close = self.enterContext(mock.patch.object(requests.Session, "close", autospec=True))

    def test_list_host_images_refuses_a_host_that_the_user_cannot_view(self):
        for host in ("clab02", "no-such-host"):
            with self.subTest(host=host):
                self.assertEqual(
                    self.ai_tools.clab_list_host_images(host, user=self.user), self.ai_tools.NO_HOST_MESSAGE
                )
        self.assertNotIn("clab02", self.ai_tools.NO_HOST_MESSAGE)
        self.send.assert_not_called()

    def test_list_host_images_returns_the_client_error_as_text(self):
        cases = {
            "login failure": (
                [fake_response(401, {"error": "bad credentials"})],
                "Host clab01: POST /login returned HTTP 401: bad credentials",
            ),
            "list that is not in the expected shape": (
                [login_response(), fake_response(200, [])],
                self.ai_tools.IMAGE_LIST_MESSAGE.format(host="clab01"),
            ),
        }
        for case, (responses, expected) in cases.items():
            with self.subTest(case=case):
                self.send.side_effect = responses
                self.close.reset_mock()
                self.assertEqual(self.ai_tools.clab_list_host_images("clab01", user=self.user), expected)
                self.close.assert_called_once()

    def test_list_host_images_reports_a_timeout(self):
        self.send.side_effect = requests.ReadTimeout("read timed out")
        output = self.ai_tools.clab_list_host_images("clab01", user=self.user)
        self.assertEqual(output, self.ai_tools.HOST_TIMEOUT_MESSAGE.format(host="clab01"))
        self.assertEqual(output, "Host clab01 did not answer in 30 seconds.")
        self.assertEqual(self.send.call_args.kwargs["timeout"], (10, self.ai_tools.AI_TOOL_READ_TIMEOUT))
        self.close.assert_called_once()

    def test_list_host_images_caps_the_images_and_closes_the_client(self):
        images = [{"repoTags": [f"image{number:03d}:latest"]} for number in range(self.ai_tools.ITEM_LIST_LIMIT + 3)]
        self.send.side_effect = [login_response(), fake_response(200, {"images": images})]
        output = json.loads(self.ai_tools.clab_list_host_images("clab01", user=self.user))
        self.assertEqual(
            output,
            {
                "host": "clab01",
                "images": images[: self.ai_tools.ITEM_LIST_LIMIT],
                "count": self.ai_tools.ITEM_LIST_LIMIT,
                "more": 3,
            },
        )
        self.assertEqual(
            [call.kwargs["timeout"] for call in self.send.call_args_list],
            [(10, self.ai_tools.AI_TOOL_READ_TIMEOUT)] * 2,
        )
        self.close.assert_called_once()


@unittest.skipUnless(apps.is_installed(AI_MODELS_APP), "The tools need nautobot-ai-models.")
class LabPlanToolsTestCase(TestCase):
    """Call the tools that find devices, list device groups, and give a free subnet, as users with limits."""

    @classmethod
    def setUpClass(cls):
        """Import the tools and the subnet helpers, which exist only with the nautobot-ai-models extra."""
        super().setUpClass()
        cls.ai_tools = importlib.import_module("containerlab_orchestrator.ai_tools")
        cls.subnets = importlib.import_module("containerlab_orchestrator.subnets")

    def setUp(self):
        """Create the devices, the hosts, and the labs. Alice views the device leaf1 and the host clab01 only."""
        super().setUp()
        self.devices = create_lab_devices()
        create_labs(create_containerlab_hosts(), self.devices)
        self.alice = get_user_model().objects.get(username="alice")
        grant_permission(self.alice, Device, "view", constraints={"name": "leaf1"})
        grant_permission(self.alice, ContainerlabHost, "view", constraints={"name": "clab01"})
        self.admin = get_user_model().objects.create_user(username="plan-admin")
        grant_permission(self.admin, Device, "view")
        grant_permission(self.admin, DynamicGroup, "view")

    def test_find_devices_returns_only_viewable_devices_and_the_hidden_count(self):
        output = self.ai_tools.clab_find_devices({"role": ["leaf"]}, user=self.alice)
        leaf1 = {
            "id": str(self.devices["leaf1"].pk),
            "name": "leaf1",
            "role": "leaf",
            "location": "Lab site",
            "platform": None,
            "device_type": "Lab switch",
        }
        self.assertEqual(json.loads(output), {"devices": [leaf1], "count": 1, "more": 0, "hidden": 1})
        self.assertNotIn("leaf2", output)

    def test_find_devices_returns_filter_errors_as_text(self):
        cases = {
            "bad value": ({"role": ["nope"]}, "role: Select a valid choice. nope is not one of the available choices."),
            "two errors": (
                {"rolez": "x", "role": ["nope"]},
                "role: Select a valid choice. nope is not one of the available choices. rolez: Unknown filter field.",
            ),
            "not an object": ("role=leaf", 'Enter a JSON object, for example {"key": "value"}.'),
        }
        for case, (device_filter, expected) in cases.items():
            with self.subTest(case=case):
                self.assertEqual(self.ai_tools.clab_find_devices(device_filter, user=self.admin), expected)

    def test_find_devices_caps_the_list_at_100(self):
        self.assertEqual(self.ai_tools.ITEM_LIST_LIMIT, 100)
        with mock.patch.object(self.ai_tools, "ITEM_LIST_LIMIT", 1):
            output = json.loads(self.ai_tools.clab_find_devices({"role": ["leaf"]}, user=self.admin))
        self.assertEqual([device["name"] for device in output["devices"]], ["leaf1"])
        self.assertEqual((output["count"], output["more"], output["hidden"]), (1, 1, 0))

    def test_list_device_groups_returns_only_viewable_device_groups(self):
        DynamicGroup.objects.create(name="Lab sites", content_type=ContentType.objects.get_for_model(Location))
        device_groups = DynamicGroup.objects.filter(content_type=ContentType.objects.get_for_model(Device))
        output = json.loads(self.ai_tools.clab_list_device_groups(user=self.admin))
        names = {group["name"] for group in output["groups"]}
        self.assertEqual(names, set(device_groups.values_list("name", flat=True)))
        self.assertTrue({"Leaf devices", "Spine devices"} <= names)
        self.assertNotIn("Lab sites", names)
        self.assertEqual((output["count"], output["more"]), (device_groups.count(), 0))
        grant_permission(self.alice, DynamicGroup, "view", constraints={"name": "Leaf devices"})
        leaf_group = self.devices["leaf_group"]
        self.assertEqual(
            json.loads(self.ai_tools.clab_list_device_groups(user=self.alice)),
            {
                "groups": [{"id": str(leaf_group.pk), "name": "Leaf devices", "description": ""}],
                "count": 1,
                "more": 0,
            },
        )

    def test_list_device_groups_caps_the_list(self):
        with mock.patch.object(self.ai_tools, "ITEM_LIST_LIMIT", 1):
            output = json.loads(self.ai_tools.clab_list_device_groups(user=self.admin))
        device_groups = DynamicGroup.objects.filter(content_type=ContentType.objects.get_for_model(Device))
        self.assertEqual((len(output["groups"]), output["count"], output["more"]), (1, 1, device_groups.count() - 1))

    def test_free_mgmt_subnet_hides_a_host_that_the_user_cannot_view(self):
        for host in ("clab02", "no-such-host"):
            with self.subTest(host=host):
                self.assertEqual(
                    self.ai_tools.clab_free_mgmt_subnet(host, user=self.alice), self.ai_tools.NO_HOST_MESSAGE
                )
        self.assertEqual(
            json.loads(self.ai_tools.clab_free_mgmt_subnet("clab01", user=self.alice)),
            {"host": "clab01", "mgmt_subnet": "172.20.0.0/24"},
        )

    def test_free_mgmt_subnet_message_names_no_lab(self):
        settings = {**DEFAULT_SETTINGS, "mgmt_subnet_pool": "172.20.21.0/24"}
        with override_settings(PLUGINS_CONFIG={APP_NAME: settings}):
            output = self.ai_tools.clab_free_mgmt_subnet("clab01", user=self.alice)
        self.assertEqual(output, "No free /24 subnet in 172.20.21.0/24 on host clab01.")
        self.assertNotIn("lab-a", output)

    def test_free_mgmt_subnet_tool_returns_the_setting_error_as_text(self):
        settings = {**DEFAULT_SETTINGS, "mgmt_subnet_pool": "10.0.0.0/25"}
        with override_settings(PLUGINS_CONFIG={APP_NAME: settings}):
            output = self.ai_tools.clab_free_mgmt_subnet("clab01", user=self.alice)
        self.assertEqual(output, self.subnets.POOL_SETTING_MESSAGE)
