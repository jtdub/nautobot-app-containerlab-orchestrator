"""Tests for the read-only lab tools that nautobot-ai-models agents call."""

import json

import yaml
from django.contrib.auth import get_user_model
from nautobot.apps.testing import TestCase
from nautobot.extras.models import Status
from nautobot_ai_models.choices import AIToolKindChoices
from nautobot_ai_models.models import AITool
from nautobot_ai_models.services.tool_records import sync_tool_records
from nautobot_ai_models.tools import get_registered_tool, tools_from_module

from containerlab_orchestrator import ai_tools
from containerlab_orchestrator.ai_tools import (
    LAB_LIST_LIMIT,
    NO_INSPECT_MESSAGE,
    NO_LAB_MESSAGE,
    NO_TOPOLOGY_MESSAGE,
    TEXT_LIMIT,
    clab_get_lab_inspect,
    clab_get_lab_topology,
    clab_list_labs,
)
from containerlab_orchestrator.models import Lab
from containerlab_orchestrator.tests.fixtures import (
    create_containerlab_hosts,
    create_lab_devices,
    create_labs,
    grant_permission,
    store_yaml,
)

READ_ONLY_TOOLS = ("clab_list_labs", "clab_get_lab_topology", "clab_get_lab_inspect")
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
        self.assertEqual(
            sorted(admin_ids), sorted(str(lab.pk) for lab in (self.lab_a, self.lab_b, self.lab_a_clab02))
        )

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
