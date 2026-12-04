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

from containerlab_orchestrator.choices import LabStatusChoices
from containerlab_orchestrator.clab_client import ClabApiError
from containerlab_orchestrator.constants import APP_NAME
from containerlab_orchestrator.models import ContainerlabHost, Lab, LabNode, NodeMapping
from containerlab_orchestrator.show_commands import EXEC_RESULT_MESSAGE, SETTING_KIND_MESSAGE, allowed_commands
from containerlab_orchestrator.tests.fixtures import (
    create_containerlab_hosts,
    create_lab_devices,
    create_lab_nodes,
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
    "clab_run_show_command",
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

    def test_find_devices_returns_only_viewable_devices_and_no_hidden_count(self):
        output = self.ai_tools.clab_find_devices({"role": ["leaf"]}, user=self.alice)
        leaf1 = {
            "id": str(self.devices["leaf1"].pk),
            "name": "leaf1",
            "role": "leaf",
            "location": "Lab site",
            "platform": None,
            "device_type": "Lab switch",
        }
        self.assertEqual(json.loads(output), {"devices": [leaf1], "count": 1, "more": 0})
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
        self.assertEqual(output, {"devices": output["devices"], "count": 1, "more": 1})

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


def exec_response(container, return_code=0, stdout="", stderr=""):
    """Return an exec response of clab-api-server with one result for the container."""
    return {container: [{"cmd": ["Cli"], "return-code": return_code, "stdout": stdout, "stderr": stderr}]}


@unittest.skipUnless(apps.is_installed(AI_MODELS_APP), "The tools need nautobot-ai-models.")
class RunShowCommandToolTestCase(TestCase):
    """Call clab_run_show_command with a patched ClabApiClient."""

    @classmethod
    def setUpClass(cls):
        """Import the tools, which exist only with the nautobot-ai-models extra."""
        super().setUpClass()
        cls.ai_tools = importlib.import_module("containerlab_orchestrator.ai_tools")

    def setUp(self):
        """Make lab-a of alice Deployed with its nodes and a Linux host, and patch the client class of the tools."""
        super().setUp()
        devices = create_lab_devices()
        self.lab_a, self.lab_b, self.lab_srl = create_labs(create_containerlab_hosts(), devices)
        create_lab_nodes([self.lab_a, self.lab_b, self.lab_srl], devices)
        deployed = Status.objects.get_for_model(Lab).get(name=LabStatusChoices.DEPLOYED)
        Lab.objects.filter(pk=self.lab_a.pk).update(status=deployed)
        LabNode.objects.create(lab=self.lab_a, node_name="host1", kind="linux", image="alpine:latest")
        self.alice = get_user_model().objects.get(username="alice")
        grant_permission(self.alice, Lab, "view", constraints={"owner__username": "alice"})
        grant_permission(self.alice, LabNode, "view")
        self.admin = get_user_model().objects.create_user(username="exec-admin")
        grant_permission(self.admin, Lab, "view")
        grant_permission(self.admin, LabNode, "view")
        self.client_class = self.enterContext(mock.patch.object(self.ai_tools, "ClabApiClient", autospec=True))
        self.host_client = self.client_class.return_value

    def run_show(self, node, command, lab=None, user=None):
        """Call the tool on lab-a as alice, or on the given lab as the given user."""
        lab_id = str((lab or self.lab_a).pk)
        return self.ai_tools.clab_run_show_command(lab_id, node, command, user=user or self.alice)

    def refusals(self):
        """Return each refused call as its case and (lab ID, user, node, command, expected text)."""
        lab_a, lab_b, alice, admin = str(self.lab_a.pk), str(self.lab_b.pk), self.alice, self.admin
        version = "show version | json"
        return {
            "config command": (
                lab_a,
                alice,
                "leaf1",
                "configure terminal",
                self.ai_tools.REFUSED_COMMAND_MESSAGE.format(
                    node="leaf1", commands=", ".join(allowed_commands("ceos"))
                ),
            ),
            "hidden lab": (lab_b, alice, "leaf2", version, self.ai_tools.NO_LAB_MESSAGE),
            "not a uuid": ("not-a-uuid", alice, "leaf1", version, self.ai_tools.NO_LAB_MESSAGE),
            "not deployed": (
                lab_b,
                admin,
                "leaf2",
                version,
                "Lab lab-b is Built. Show commands run only on a Deployed lab.",
            ),
            "missing node": (lab_a, alice, "leaf9", version, "Lab lab-a has no node leaf9."),
            "stub node": (
                lab_a,
                alice,
                "stub-wan1",
                version,
                "Node stub-wan1 has kind linux, which has no allowed show commands.",
            ),
            "kind with no wrapper": (
                lab_a,
                alice,
                "host1",
                version,
                "Node host1 has kind linux, which has no allowed show commands.",
            ),
        }

    def call_refusal(self, lab_id, user, node, command, expected):
        """Call the tool for one refusal case and check its answer."""
        self.assertEqual(self.ai_tools.clab_run_show_command(lab_id, node, command, user=user), expected)

    def test_run_show_command_refuses_a_config_command_and_lists_the_allowed_commands(self):
        expected = self.ai_tools.REFUSED_COMMAND_MESSAGE.format(
            node="leaf1", commands=", ".join(allowed_commands("ceos"))
        )
        self.assertEqual(
            expected,
            "The command is not allowed on node leaf1. Allowed commands: show lldp neighbors | json, "
            "show interfaces status | json, show ip bgp summary | json, show ip ospf neighbor | json, "
            "show version | json.",
        )
        for command in (
            "configure terminal",
            "show running-config",
            "show lldp neighbors",
            "SHOW VERSION | JSON",
            "show  version | json",
            "show version | as json",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.run_show("leaf1", command), expected)

    def test_run_show_command_hides_a_lab_that_the_user_cannot_view(self):
        for lab_id in (str(self.lab_b.pk), str(self.lab_srl.pk), "not-a-uuid", ""):
            with self.subTest(lab_id=lab_id):
                output = self.ai_tools.clab_run_show_command(lab_id, "leaf1", "show version | json", user=self.alice)
                self.assertEqual(output, "No lab with that ID that you can view.")

    def test_run_show_command_refuses_a_lab_that_is_not_deployed_a_missing_node_and_a_stub_node(self):
        cases = self.refusals()
        for case in ("not deployed", "missing node", "stub node"):
            with self.subTest(case=case):
                self.call_refusal(*cases[case])

    def test_run_show_command_hides_a_node_that_the_user_cannot_view(self):
        lab_viewer = get_user_model().objects.create_user(username="lab-viewer")
        grant_permission(lab_viewer, Lab, "view")
        grant_permission(lab_viewer, LabNode, "view", constraints={"node_name": "spine1"})
        self.assertEqual(
            self.run_show("leaf1", "show version | json", user=lab_viewer),
            self.ai_tools.NO_NODE_MESSAGE.format(lab="lab-a", node="leaf1"),
        )
        self.client_class.assert_not_called()

    def test_run_show_command_refuses_a_kind_with_no_wrapper(self):
        self.assertEqual(
            self.run_show("host1", "show version | json"),
            self.ai_tools.NO_COMMANDS_MESSAGE.format(node="host1", kind="linux"),
        )

    def test_run_show_command_returns_the_output_of_the_node(self):
        self.host_client.exec.return_value = exec_response("clab-lab-a-leaf1", stdout='{"version": "4.37.0F"}')
        output = json.loads(self.run_show("leaf1", "  show version | json "))
        self.assertEqual(
            output,
            {
                "lab": "lab-a",
                "node": "leaf1",
                "command": "show version | json",
                "return_code": 0,
                "stdout": '{"version": "4.37.0F"}',
                "stderr": "",
                "stdout_truncated": False,
                "stderr_truncated": False,
            },
        )
        self.client_class.assert_called_once_with(self.lab_a.host, read_timeout=self.ai_tools.AI_TOOL_READ_TIMEOUT)
        self.host_client.exec.assert_called_once_with("lab-a", "leaf1", "Cli -p 15 -c 'show version | json'")
        self.host_client.close.assert_called_once()

    def test_run_show_command_uses_the_cli_of_the_node_kind(self):
        self.host_client.exec.return_value = exec_response("clab-lab-a-leaf1", return_code=1, stderr="error")
        output = json.loads(self.run_show("leaf1", "show version | as json", self.lab_srl, self.admin))
        self.assertEqual((output["return_code"], output["stderr"]), (1, "error"))
        self.host_client.exec.assert_called_once_with("lab-a", "leaf1", "sr_cli 'show version | as json'")
        LabNode.objects.filter(lab=self.lab_a, node_name="leaf1").update(kind="Ceos")
        self.host_client.exec.reset_mock()
        json.loads(self.run_show("leaf1", "show version | json"))
        self.host_client.exec.assert_called_once_with("lab-a", "leaf1", "Cli -p 15 -c 'show version | json'")

    def test_run_show_command_reports_an_unusable_result_a_timeout_and_a_host_error(self):
        host_error = "Host clab01: POST /api/v1/labs/lab-a/exec returned HTTP 404: node not found"
        closed_error = "Host clab01: POST /api/v1/labs/lab-a/exec was sent, but the connection closed."
        cases = {
            "empty response": ({}, EXEC_RESULT_MESSAGE.format(node="leaf1")),
            "two containers": (
                {**exec_response("clab-lab-a-leaf1"), **exec_response("clab-lab-a-spine1")},
                EXEC_RESULT_MESSAGE.format(node="leaf1"),
            ),
            "timeout": (
                ClabApiError("read timed out", timed_out=True),
                "Host clab01 did not answer in 30 seconds.",
            ),
            "host error": (ClabApiError(host_error, status_code=404), host_error),
            "closed connection": (
                ClabApiError(closed_error, timed_out=True, connection_closed=True),
                closed_error,
            ),
        }
        for case, (answer, expected) in cases.items():
            with self.subTest(case=case):
                self.host_client.reset_mock()
                if isinstance(answer, Exception):
                    self.host_client.exec.side_effect = answer
                else:
                    self.host_client.exec.side_effect = None
                    self.host_client.exec.return_value = answer
                self.assertEqual(self.run_show("leaf1", "show version | json"), expected)
                self.host_client.close.assert_called_once()

    def test_run_show_command_cuts_stdout_and_stderr_with_separate_flags(self):
        limit = self.ai_tools.TEXT_LIMIT
        self.assertEqual(limit, 20000)
        cases = {
            "long stdout": ("o" * (limit + 1), "e", (True, False)),
            "long stderr": ("o", "e" * (limit + 5), (False, True)),
            "both at the limit": ("o" * limit, "e" * limit, (False, False)),
        }
        for case, (stdout, stderr, flags) in cases.items():
            with self.subTest(case=case):
                self.host_client.exec.return_value = exec_response("clab-lab-a-leaf1", stdout=stdout, stderr=stderr)
                output = json.loads(self.run_show("leaf1", "show version | json"))
                self.assertEqual((output["stdout"], output["stderr"]), (stdout[:limit], stderr[:limit]))
                self.assertEqual((output["stdout_truncated"], output["stderr_truncated"]), flags)

    def test_run_show_command_returns_the_setting_error_as_text(self):
        settings = {**DEFAULT_SETTINGS, "extra_show_commands": {"linux": ["show version"]}}
        with override_settings(PLUGINS_CONFIG={APP_NAME: settings}):
            output = self.run_show("leaf1", "show version | json")
        self.assertEqual(output, SETTING_KIND_MESSAGE.format(kind="linux"))
        self.client_class.assert_not_called()

    def test_run_show_command_accepts_a_command_of_the_setting(self):
        settings = {**DEFAULT_SETTINGS, "extra_show_commands": {"ceos": ["show ip route vrf all"]}}
        self.host_client.exec.return_value = exec_response("clab-lab-a-leaf1")
        with override_settings(PLUGINS_CONFIG={APP_NAME: settings}):
            output = json.loads(self.run_show("leaf1", "show ip route vrf all"))
        self.assertEqual(output["command"], "show ip route vrf all")
        self.host_client.exec.assert_called_once_with("lab-a", "leaf1", "Cli -p 15 -c 'show ip route vrf all'")

    def test_run_show_command_makes_no_host_call_on_a_refusal(self):
        for case, arguments in self.refusals().items():
            with self.subTest(case=case):
                self.call_refusal(*arguments)
        self.client_class.assert_not_called()
