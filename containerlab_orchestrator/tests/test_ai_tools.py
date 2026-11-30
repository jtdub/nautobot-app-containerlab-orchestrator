"""Tests for the read-only lab tools that nautobot-ai-models agents call."""

import json
from unittest import mock

import requests
import yaml
from django.contrib.auth import get_user_model
from django.test import override_settings
from nautobot.apps.testing import TestCase
from nautobot.dcim.models import Device, Platform
from nautobot.extras.models import Status
from nautobot_ai_models.choices import AIToolKindChoices
from nautobot_ai_models.models import AITool
from nautobot_ai_models.services.tool_records import sync_tool_records
from nautobot_ai_models.tools import get_registered_tool, tools_from_module

from containerlab_orchestrator import ai_tools
from containerlab_orchestrator.ai_tools import (
    AI_TOOL_READ_TIMEOUT,
    HOST_TIMEOUT_MESSAGE,
    IMAGE_LIST_MESSAGE,
    ITEM_LIST_LIMIT,
    LAB_LIST_LIMIT,
    NO_HOST_MESSAGE,
    NO_INSPECT_MESSAGE,
    NO_LAB_MESSAGE,
    NO_TOPOLOGY_MESSAGE,
    TEXT_LIMIT,
    clab_get_lab_inspect,
    clab_get_lab_topology,
    clab_list_host_images,
    clab_list_labs,
    clab_list_unmapped_devices,
)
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

READ_ONLY_TOOLS = (
    "clab_list_labs",
    "clab_get_lab_topology",
    "clab_get_lab_inspect",
    "clab_list_unmapped_devices",
    "clab_list_host_images",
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


class AIToolsTestCase(TestCase):
    """Call the read-only lab tools as users with different view permissions."""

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
        registered = tools_from_module(ai_tools.__name__)
        self.assertEqual(set(READ_ONLY_TOOLS), set(registered))
        sync_tool_records(
            registered,
            kind=AIToolKindChoices.REGISTERED,
            existing=AITool.objects.filter(kind=AIToolKindChoices.REGISTERED),
        )
        records = AITool.objects.filter(name__in=READ_ONLY_TOOLS)
        self.assertEqual(set(records.values_list("name", flat=True)), set(READ_ONLY_TOOLS))
        for record in records:
            with self.subTest(name=record.name):
                self.assertEqual(record.kind, AIToolKindChoices.REGISTERED)
                self.assertFalse(record.writable)
                self.assertNotIn("user", record.argument_schema.get("properties", {}))

    def test_registered_list_labs_filters_by_the_user(self):
        registered = get_registered_tool("clab_list_labs")
        self.assertTrue(registered.takes_user)
        alice_ids = [lab["id"] for lab in json.loads(registered.callable(user=self.alice))["labs"]]
        admin_ids = [lab["id"] for lab in json.loads(registered.callable(user=self.admin))["labs"]]
        self.assertEqual(alice_ids, [str(self.lab_a.pk)])
        self.assertEqual(sorted(admin_ids), sorted(str(lab.pk) for lab in (self.lab_a, self.lab_b, self.lab_a_clab02)))

    def test_list_labs_returns_id_name_status_and_host(self):
        self.assertEqual(
            self.call(clab_list_labs, user=self.alice),
            {
                "labs": [{"id": str(self.lab_a.pk), "name": "lab-a", "status": "Planned", "host": "clab01"}],
                "count": 1,
                "more": 0,
            },
        )

    def test_list_labs_returns_an_empty_list_to_a_user_who_views_no_lab(self):
        nobody = get_user_model().objects.create_user(username="nobody")
        self.assertEqual(self.call(clab_list_labs, user=nobody), {"labs": [], "count": 0, "more": 0})

    def test_list_labs_returns_50_labs_and_the_count_of_the_rest(self):
        status = Status.objects.get_for_model(Lab).get(name="Planned")
        Lab.objects.bulk_create(
            Lab(name=f"bulk-{number:02d}", host=self.hosts[2], status=status, mgmt_subnet="10.99.0.0/24")
            for number in range(LAB_LIST_LIMIT)
        )
        output = self.call(clab_list_labs, user=self.admin)
        self.assertEqual(len(output["labs"]), LAB_LIST_LIMIT)
        self.assertEqual((output["count"], output["more"]), (LAB_LIST_LIMIT, 3))

    def test_get_lab_topology_hides_a_lab_that_the_user_cannot_view(self):
        store_yaml(self.lab_b, TOPOLOGY_WITH_CONFIGS)
        self.assertEqual(clab_get_lab_topology(str(self.lab_b.pk), user=self.alice), NO_LAB_MESSAGE)
        self.assertNotIn("lab-b", NO_LAB_MESSAGE)

    def test_get_lab_topology_refuses_an_id_that_is_not_a_uuid(self):
        for lab_id in ("lab-a", "", "1"):
            with self.subTest(lab_id=lab_id):
                self.assertEqual(clab_get_lab_topology(lab_id, user=self.admin), NO_LAB_MESSAGE)

    def test_get_lab_topology_hides_a_lab_that_does_not_exist(self):
        lab_id = str(self.lab_b.pk)
        self.lab_b.delete()
        self.assertEqual(clab_get_lab_topology(lab_id, user=self.admin), NO_LAB_MESSAGE)

    def test_get_lab_topology_removes_startup_configs(self):
        store_yaml(self.lab_a, TOPOLOGY_WITH_CONFIGS)
        output = self.call(clab_get_lab_topology, str(self.lab_a.pk), user=self.alice)
        self.assertEqual((output["lab"], output["host"], output["truncated"]), ("lab-a", "clab01", False))
        self.assertNotIn("hostname leaf1", output["topology_yaml"])
        self.assertNotIn("s3cret", output["topology_yaml"])
        nodes = yaml.safe_load(output["topology_yaml"])["topology"]["nodes"]
        self.assertEqual(nodes["leaf1"], {"kind": "ceos", "image": "ceos:4.32.0F", "enforce-startup-config": True})
        self.assertEqual(nodes["stub-wan1"], {"kind": "linux", "image": "alpine:latest"})

    def test_get_lab_topology_truncates_a_large_topology(self):
        nodes = {f"node{number:04d}": {"kind": "linux", "image": "alpine:latest"} for number in range(1000)}
        store_yaml(self.lab_a, yaml.safe_dump({"name": "lab-a", "topology": {"nodes": nodes}}))
        output = self.call(clab_get_lab_topology, str(self.lab_a.pk), user=self.alice)
        self.assertTrue(output["truncated"])
        self.assertEqual(len(output["topology_yaml"]), TEXT_LIMIT)

    def test_get_lab_topology_says_when_the_lab_has_no_build(self):
        self.assertEqual(
            clab_get_lab_topology(str(self.lab_a.pk), user=self.alice), NO_TOPOLOGY_MESSAGE.format(lab="lab-a")
        )

    def test_get_lab_inspect_hides_a_lab_that_the_user_cannot_view(self):
        Lab.objects.filter(pk=self.lab_b.pk).update(last_inspect={"containers": []})
        self.assertEqual(clab_get_lab_inspect(str(self.lab_b.pk), user=self.alice), NO_LAB_MESSAGE)
        self.assertEqual(clab_get_lab_inspect("not-a-uuid", user=self.alice), NO_LAB_MESSAGE)

    def test_get_lab_inspect_says_when_there_is_no_inspect(self):
        self.assertEqual(
            clab_get_lab_inspect(str(self.lab_a.pk), user=self.alice), NO_INSPECT_MESSAGE.format(lab="lab-a")
        )

    def test_get_lab_inspect_returns_the_last_inspect(self):
        inspect = {"lab-a": [{"name": "clab-lab-a-leaf1", "state": "running"}]}
        Lab.objects.filter(pk=self.lab_a.pk).update(last_inspect=inspect)
        self.assertEqual(
            self.call(clab_get_lab_inspect, str(self.lab_a.pk), user=self.alice),
            {"lab": "lab-a", "host": "clab01", "last_inspect": inspect, "truncated": False},
        )

    def test_get_lab_inspect_truncates_a_large_result(self):
        inspect = {"lab-a": [{"name": f"clab-lab-a-node{number:04d}", "state": "running"} for number in range(1000)]}
        Lab.objects.filter(pk=self.lab_a.pk).update(last_inspect=inspect)
        output = self.call(clab_get_lab_inspect, str(self.lab_a.pk), user=self.alice)
        self.assertNotIn("last_inspect", output)
        self.assertTrue(output["truncated"])
        self.assertEqual(output["last_inspect_text"], json.dumps(inspect)[:TEXT_LIMIT])


class UnmappedDevicesToolTestCase(TestCase):
    """Call clab_list_unmapped_devices as users with different view permissions."""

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
        output = json.loads(clab_list_unmapped_devices(str(self.lab_a.pk), user=self.alice))
        expected = [
            {"id": str(self.devices[name].pk), "name": name, "device_type": "Lab switch", "platform": None}
            for name in ("leaf1", "leaf2")
        ]
        self.assertEqual(output, {"lab": "lab-a", "devices": expected, "count": 2, "more": 0})

    def test_list_unmapped_devices_caps_the_devices(self):
        grant_permission(self.alice, Device, "view")
        with mock.patch.object(ai_tools, "ITEM_LIST_LIMIT", 1):
            output = json.loads(clab_list_unmapped_devices(str(self.lab_a.pk), user=self.alice))
        self.assertEqual([device["name"] for device in output["devices"]], ["leaf1"])
        self.assertEqual((output["count"], output["more"]), (1, 1))

    def test_list_unmapped_devices_refuses_when_the_lab_selects_hidden_devices(self):
        grant_permission(self.alice, Device, "view", constraints={"name": "leaf1"})
        output = clab_list_unmapped_devices(str(self.lab_a.pk), user=self.alice)
        self.assertEqual(output, "You cannot view 2 of the devices that lab lab-a selects.")
        for hidden in ("leaf2", "spine1"):
            self.assertNotIn(hidden, output)

    def test_list_unmapped_devices_hides_a_lab_that_the_user_cannot_view(self):
        grant_permission(self.alice, Device, "view")
        for lab_id in (str(self.lab_b.pk), "not-a-uuid"):
            with self.subTest(lab_id=lab_id):
                self.assertEqual(clab_list_unmapped_devices(lab_id, user=self.alice), NO_LAB_MESSAGE)

    def test_list_unmapped_devices_returns_a_mapping_error_as_text(self):
        grant_permission(self.alice, Device, "view")
        settings = {**DEFAULT_SETTINGS, "default_node_mapping": {"kind": "linux"}}
        with override_settings(PLUGINS_CONFIG={APP_NAME: settings}):
            output = clab_list_unmapped_devices(str(self.lab_a.pk), user=self.alice)
        self.assertEqual(output, "The default_node_mapping setting must be a dict with a kind and an image.")


class HostImagesToolTestCase(TestCase):
    """Call clab_list_host_images against a mocked transport."""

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
                self.assertEqual(clab_list_host_images(host, user=self.user), NO_HOST_MESSAGE)
        self.assertNotIn("clab02", NO_HOST_MESSAGE)
        self.send.assert_not_called()

    def test_list_host_images_returns_the_client_error_as_text(self):
        cases = {
            "login failure": (
                [fake_response(401, {"error": "bad credentials"})],
                "Host clab01: POST /login returned HTTP 401: bad credentials",
            ),
            "list that is not in the expected shape": (
                [login_response(), fake_response(200, [])],
                IMAGE_LIST_MESSAGE.format(host="clab01"),
            ),
        }
        for case, (responses, expected) in cases.items():
            with self.subTest(case=case):
                self.send.side_effect = responses
                self.close.reset_mock()
                self.assertEqual(clab_list_host_images("clab01", user=self.user), expected)
                self.close.assert_called_once()

    def test_list_host_images_reports_a_timeout(self):
        self.send.side_effect = requests.ReadTimeout("read timed out")
        output = clab_list_host_images("clab01", user=self.user)
        self.assertEqual(output, HOST_TIMEOUT_MESSAGE.format(host="clab01"))
        self.assertEqual(output, "Host clab01 did not answer in 30 seconds.")
        self.assertEqual(self.send.call_args.kwargs["timeout"], (10, AI_TOOL_READ_TIMEOUT))
        self.close.assert_called_once()

    def test_list_host_images_caps_the_images_and_closes_the_client(self):
        images = [{"repoTags": [f"image{number:03d}:latest"]} for number in range(ITEM_LIST_LIMIT + 3)]
        self.send.side_effect = [login_response(), fake_response(200, {"images": images})]
        output = json.loads(clab_list_host_images("clab01", user=self.user))
        self.assertEqual(
            output, {"host": "clab01", "images": images[:ITEM_LIST_LIMIT], "count": ITEM_LIST_LIMIT, "more": 3}
        )
        self.assertEqual(
            [call.kwargs["timeout"] for call in self.send.call_args_list], [(10, AI_TOOL_READ_TIMEOUT)] * 2
        )
        self.close.assert_called_once()
