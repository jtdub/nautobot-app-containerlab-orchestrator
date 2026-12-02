"""Tests for the containerlab_orchestrator web UI."""

import json
import re
import unittest
import uuid

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from nautobot.apps.choices import JobResultStatusChoices
from nautobot.apps.testing import TestCase, TransactionTestCase, ViewTestCases, create_job_result_and_run_job
from nautobot.dcim.models import Device, DeviceType, Manufacturer, Platform
from nautobot.extras.models import ObjectChange, Status

from containerlab_orchestrator.choices import LabStatusChoices, NodeMappingConfigSourceChoices
from containerlab_orchestrator.models import ContainerlabHost, InterfaceMapping, Lab, LabNode, NodeMapping
from containerlab_orchestrator.tables import InterfaceMappingTable
from containerlab_orchestrator.tests.fixtures import (
    create_containerlab_hosts,
    create_http_secrets_group,
    create_interface_mappings,
    create_lab_devices,
    create_lab_nodes,
    create_labs,
    create_node_mappings,
)
from containerlab_orchestrator.views import NO_CHECK_TEXT

HOST_LIST_URL_NAME = "plugins:containerlab_orchestrator:containerlabhost_list"
NODE_MAPPING_LIST_URL_NAME = "plugins:containerlab_orchestrator:nodemapping_list"
LAB_LIST_URL_NAME = "plugins:containerlab_orchestrator:lab_list"
DUPLICATE_LAB_NAME_MESSAGE = "A lab with this name already exists on this host."
INTERFACE_ROWS_PREFIX = "interface_mappings"
ARISTA_PHYSICAL_NAMES = ("GigabitEthernet0/1", "GigabitEthernet0/2", "GigabitEthernet0/10")
NODE_MAPPING_EDIT_PERMISSIONS = (
    "containerlab_orchestrator.add_nodemapping",
    "containerlab_orchestrator.change_nodemapping",
    "containerlab_orchestrator.view_nodemapping",
    "dcim.view_devicetype",
)
LAB_DETAIL_PERMISSIONS = (
    "containerlab_orchestrator.view_lab",
    "containerlab_orchestrator.view_labnode",
    "dcim.view_device",
    "extras.view_dynamicgroup",
)


def node_mapping_post_data(mapping, **changes):
    """Return the edit form POST data of a node mapping, with the given field changes."""
    data = {
        "device_type": mapping.device_type_id or "",
        "platform": mapping.platform_id or "",
        "kind": mapping.kind,
        "image": mapping.image,
        "node_type": mapping.node_type,
        "cpu": mapping.cpu or "",
        "memory": mapping.memory,
        "env": json.dumps(mapping.env),
        "overrides": json.dumps(mapping.overrides),
        "config_source": mapping.config_source,
        "config_template": mapping.config_template,
    }
    data.update(changes)
    return data


def formset_post_data(rows, initial_count):
    """Return the POST data of the interface rows formset for the given row dictionaries."""
    data = {
        f"{INTERFACE_ROWS_PREFIX}-TOTAL_FORMS": len(rows),
        f"{INTERFACE_ROWS_PREFIX}-INITIAL_FORMS": initial_count,
        f"{INTERFACE_ROWS_PREFIX}-MIN_NUM_FORMS": 0,
        f"{INTERFACE_ROWS_PREFIX}-MAX_NUM_FORMS": 1000,
    }
    for index, row in enumerate(rows):
        for key in ("id", "node_mapping", "physical_name", "container_name", "DELETE"):
            data[f"{INTERFACE_ROWS_PREFIX}-{index}-{key}"] = row.get(key, "")
    return data


def existing_row(row, **changes):
    """Return the POST row dictionary of a saved interface row, with the given changes."""
    return {
        "id": row.pk,
        "node_mapping": row.node_mapping_id,
        "physical_name": row.physical_name,
        "container_name": row.container_name,
        **changes,
    }


def interface_pairs(mapping):
    """Return the physical and container name pairs of a node mapping, in the model order."""
    return list(mapping.interface_mappings.values_list("physical_name", "container_name"))


class ContainerlabHostViewTestCase(ViewTestCases.PrimaryObjectViewTestCase):  # pylint: disable=too-many-ancestors
    """Run the generic Nautobot UI view tests on ContainerlabHost."""

    model = ContainerlabHost

    @classmethod
    def setUpTestData(cls):
        create_containerlab_hosts()
        cls.secrets_group = create_http_secrets_group("View credentials")
        cls.form_data = {
            "name": "clab-view-01",
            "remote_url": "http://clab-view-01:8080",
            "verify_ssl": False,
            "secrets_group": cls.secrets_group.pk,
            "description": "View host",
        }
        cls.update_data = {
            "name": "clab-view-02",
            "remote_url": "https://clab-view-02:8080",
            "verify_ssl": True,
            "secrets_group": cls.secrets_group.pk,
            "description": "Edited host",
        }
        cls.bulk_edit_data = {
            "description": "Bulk edited host",
            "verify_ssl": False,
            "secrets_group": cls.secrets_group.pk,
        }

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_list_filtered_by_verify_ssl_shows_only_matching_hosts(self):
        self.add_permissions("containerlab_orchestrator.view_containerlabhost")

        response = self.client.get(self._get_url("list"), {"verify_ssl": "True"}, headers={"HX-Request": "true"})

        self.assertHttpStatus(response, 200)
        for host in ContainerlabHost.objects.all():
            with self.subTest(host=host.name):
                if host.verify_ssl:
                    self.assertContains(response, host.get_absolute_url())
                else:
                    self.assertNotContains(response, host.get_absolute_url())


class ContainerlabHostBulkEditJobTestCase(TransactionTestCase):
    """Run the bulk edit system job on ContainerlabHost.

    The job writes its log through a second database connection, so this test commits its data.
    The job log hides each word "Secret", so the test looks for the rest of the message.
    """

    def setUp(self):
        super().setUp()
        create_containerlab_hosts()

    def test_bulk_edit_to_incomplete_secrets_group_fails(self):
        host = ContainerlabHost.objects.get(name="clab01")
        original_group = host.secrets_group
        incomplete_group = create_http_secrets_group("Bulk edit no password", password=False)

        job_result = create_job_result_and_run_job(
            "nautobot.core.jobs.bulk_actions",
            "BulkEditObjects",
            content_type=ContentType.objects.get_for_model(ContainerlabHost).pk,
            edit_all=False,
            filter_query_params={},
            pk_list=[str(host.pk)],
            form_data={"pk": [str(host.pk)], "secrets_group": str(incomplete_group.pk)},
        )

        self.assertJobResultStatus(job_result, JobResultStatusChoices.STATUS_FAILURE)
        self.assertIn(
            "must have an HTTP(S) password",
            " ".join(job_result.job_log_entries.values_list("message", flat=True)),
        )
        host.refresh_from_db()
        self.assertEqual(host.secrets_group, original_group)


class ContainerlabHostDiscoveryTestCase(TestCase):
    """Test that a user finds the hosts through the menu and the global search."""

    @classmethod
    def setUpTestData(cls):
        create_containerlab_hosts()

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_navigation_menu_has_containerlab_hosts_item(self):
        self.add_permissions("containerlab_orchestrator.view_containerlabhost")

        response = self.client.get(reverse("home"))

        self.assertContains(response, "Containerlab Hosts")
        self.assertContains(response, f'href="{reverse(HOST_LIST_URL_NAME)}"')

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_navigation_menu_hides_containerlab_hosts_item_without_permission(self):
        response = self.client.get(reverse("home"))

        self.assertNotContains(response, f'href="{reverse(HOST_LIST_URL_NAME)}"')

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_global_search_returns_host(self):
        self.add_permissions("containerlab_orchestrator.view_containerlabhost")
        host = ContainerlabHost.objects.get(name="clab02")

        response = self.client.get(
            reverse("search"),
            {"q": "clab02", "model": "containerlab_orchestrator.containerlabhost"},
            HTTP_HX_REQUEST="true",
        )

        self.assertContains(response, host.get_absolute_url())
        self.assertNotContains(response, ContainerlabHost.objects.get(name="clab01").get_absolute_url())


class NodeMappingViewTestCase(  # pylint: disable=too-many-ancestors
    ViewTestCases.GetObjectViewTestCase,
    ViewTestCases.GetObjectChangelogViewTestCase,
    ViewTestCases.GetObjectNotesViewTestCase,
    ViewTestCases.CreateObjectViewTestCase,
    ViewTestCases.EditObjectViewTestCase,
    ViewTestCases.DeleteObjectViewTestCase,
    ViewTestCases.ListObjectsViewTestCase,
    ViewTestCases.BulkEditObjectsViewTestCase,
    ViewTestCases.BulkDeleteObjectsViewTestCase,
):
    """Run the generic Nautobot UI view tests on NodeMapping.

    The list leaves out the bulk rename tests of PrimaryObjectViewTestCase. Their setUp skips every test of a model
    with no name field, and NodeMapping has no name field.
    """

    model = NodeMapping

    @classmethod
    def setUpTestData(cls):
        create_node_mappings()
        device_type = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.create(name="Cisco"), model="CSR1000v"
        )
        cls.form_data = {
            "device_type": device_type.pk,
            "kind": "ceos",
            "image": "ceos:4.32.0F",
            "env": '{"A": "1"}',
            "overrides": "{}",
            "config_source": NodeMappingConfigSourceChoices.NONE,
            "config_template": "",
        }
        cls.update_data = {**cls.form_data, "image": "ceos:4.33.0F"}
        cls.bulk_edit_data = {"image": "ceos:4.34.0F", "config_source": NodeMappingConfigSourceChoices.NONE}

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_detail_page_says_env_is_not_secret(self):
        self.add_permissions("containerlab_orchestrator.view_nodemapping")
        mapping = NodeMapping.objects.get(device_type__model="DCS-7280")

        response = self.client.get(mapping.get_absolute_url())

        self.assertBodyContains(response, "ENVIRONMENT VARIABLES (NOT SECRET)")
        self.assertBodyContains(response, "CLAB_MGMT_VRF")

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_list_shows_config_source_label(self):
        self.add_permissions("containerlab_orchestrator.view_nodemapping")

        response = self.client.get(self._get_url("list"), headers={"HX-Request": "true"})

        self.assertBodyContains(response, "None (kind default)")


class NodeMappingBulkEditJobTestCase(TransactionTestCase):
    """Run the bulk edit system job on NodeMapping.

    The job writes its log through a second database connection, so this test commits its data.
    """

    def setUp(self):
        super().setUp()
        create_node_mappings()

    def test_bulk_edit_clears_config_source_to_lab_default(self):
        mapping = NodeMapping.objects.get(device_type__model="7220 IXR-D3")

        job_result = create_job_result_and_run_job(
            "nautobot.core.jobs.bulk_actions",
            "BulkEditObjects",
            content_type=ContentType.objects.get_for_model(NodeMapping).pk,
            edit_all=False,
            filter_query_params={},
            pk_list=[str(mapping.pk)],
            form_data={"pk": [str(mapping.pk)], "_nullify": ["config_source"]},
        )

        self.assertJobResultStatus(job_result, JobResultStatusChoices.STATUS_SUCCESS)
        mapping.refresh_from_db()
        self.assertEqual(mapping.config_source, "")


class NodeMappingImportJobTestCase(TransactionTestCase):
    """Run the CSV import system job on NodeMapping.

    The job writes its log through a second database connection, so this test commits its data.
    """

    def test_csv_import_creates_platform_mappings_with_env(self):
        csv_data = "\n".join(
            (
                "platform,kind,image,env",
                'csv-platform-1,linux,alpine:3.20,"{""A"": ""1""}"',
                'csv-platform-2,linux,alpine:3.21,"{""B"": ""2""}"',
                'csv-platform-3,linux,alpine:3.22,"{""C"": ""3""}"',
            )
        )
        for number in range(1, 4):
            Platform.objects.create(name=f"csv-platform-{number}")

        job_result = create_job_result_and_run_job(
            "nautobot.core.jobs",
            "ImportObjects",
            content_type=ContentType.objects.get_for_model(NodeMapping).pk,
            csv_data=csv_data,
        )

        self.assertJobResultStatus(job_result, JobResultStatusChoices.STATUS_SUCCESS)
        self.assertEqual(NodeMapping.objects.get(platform__name="csv-platform-2").env, {"B": "2"})
        self.assertEqual(NodeMapping.objects.filter(platform__name__startswith="csv-platform-").count(), 3)


class NodeMappingDiscoveryTestCase(TestCase):
    """Test that a user finds the node mappings through the menu."""

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_navigation_menu_has_node_mappings_item(self):
        self.add_permissions("containerlab_orchestrator.view_nodemapping")

        response = self.client.get(reverse("home"))

        self.assertContains(response, "Node Mappings")
        self.assertContains(response, f'href="{reverse(NODE_MAPPING_LIST_URL_NAME)}"')

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_navigation_menu_hides_node_mappings_item_without_permission(self):
        response = self.client.get(reverse("home"))

        self.assertNotContains(response, f'href="{reverse(NODE_MAPPING_LIST_URL_NAME)}"')


class NodeMappingInterfaceRowsViewTestCase(TestCase):
    """Test the interface rows on the node mapping create and edit form."""

    @classmethod
    def setUpTestData(cls):
        node_mappings = create_node_mappings()
        create_interface_mappings(node_mappings)
        cls.arista, cls.nokia, _ = node_mappings
        cls.free_device_type = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.create(name="Cisco"), model="CSR1000v"
        )

    def setUp(self):
        super().setUp()
        self.add_permissions(*NODE_MAPPING_EDIT_PERMISSIONS)
        self.add_url = reverse("plugins:containerlab_orchestrator:nodemapping_add")
        self.edit_url = reverse("plugins:containerlab_orchestrator:nodemapping_edit", kwargs={"pk": self.arista.pk})

    def arista_rows(self):
        """Return the POST row dictionaries of the three saved Arista rows."""
        return [existing_row(self.arista.interface_mappings.get(physical_name=name)) for name in ARISTA_PHYSICAL_NAMES]

    def edit_post_data(self):
        """Return an Arista edit POST that keeps row 1, changes row 2, deletes row 3, and adds GigabitEthernet0/3."""
        first, second, tenth = self.arista_rows()
        return {
            **node_mapping_post_data(self.arista),
            **formset_post_data(
                [
                    first,
                    {**second, "container_name": "eth3"},
                    {**tenth, "DELETE": "on"},
                    {"physical_name": "GigabitEthernet0/3", "container_name": "eth4"},
                ],
                initial_count=3,
            ),
        }

    def test_create_with_two_rows_saves_mapping_and_rows(self):
        data = {
            **node_mapping_post_data(self.arista, device_type=self.free_device_type.pk),
            **formset_post_data(
                [
                    {"physical_name": "GigabitEthernet1", "container_name": "eth1"},
                    {"physical_name": "GigabitEthernet2", "container_name": "eth2"},
                ],
                initial_count=0,
            ),
        }

        response = self.client.post(self.add_url, data)

        self.assertHttpStatus(response, 302)
        mapping = NodeMapping.objects.get(device_type=self.free_device_type)
        self.assertEqual(interface_pairs(mapping), [("GigabitEthernet1", "eth1"), ("GigabitEthernet2", "eth2")])

    def test_edit_changes_deletes_and_adds_rows(self):
        response = self.client.post(self.edit_url, self.edit_post_data())

        self.assertHttpStatus(response, 302)
        self.assertEqual(
            interface_pairs(self.arista),
            [("GigabitEthernet0/1", "eth1"), ("GigabitEthernet0/2", "eth3"), ("GigabitEthernet0/3", "eth4")],
        )

    def test_edit_with_duplicate_new_rows_shows_formset_error_and_saves_nothing(self):
        duplicates = {
            "physical_name": [("GigabitEthernet0/20", "eth20"), ("GigabitEthernet0/20", "eth21")],
            "container_name": [("GigabitEthernet0/20", "eth20"), ("GigabitEthernet0/21", "eth20")],
        }
        before = interface_pairs(self.arista)
        for field_name, pairs in duplicates.items():
            with self.subTest(field_name=field_name):
                new_rows = [{"physical_name": physical, "container_name": container} for physical, container in pairs]
                data = {
                    **node_mapping_post_data(self.arista, image="ceos:4.99.0F"),
                    **formset_post_data(self.arista_rows() + new_rows, initial_count=3),
                }

                response = self.client.post(self.edit_url, data)

                self.assertHttpStatus(response, 200)
                self.assertBodyContains(response, "Please correct the duplicate data for")
                self.assertEqual(interface_pairs(self.arista), before)
                self.arista.refresh_from_db()
                self.assertEqual(self.arista.image, "ceos:4.32.0F")

    def test_create_with_bad_container_name_shows_row_error_and_saves_nothing(self):
        data = {
            **node_mapping_post_data(self.arista, device_type=self.free_device_type.pk),
            **formset_post_data([{"physical_name": "GigabitEthernet1", "container_name": "eth 1"}], initial_count=0),
        }

        response = self.client.post(self.add_url, data)

        self.assertHttpStatus(response, 200)
        self.assertBodyContains(response, "Fix the errors in the interface rows.")
        self.assertBodyContains(
            response, "The container interface name must contain only printable characters and no spaces."
        )
        self.assertBodyContains(response, 'value="eth 1"')
        self.assertFalse(NodeMapping.objects.filter(device_type=self.free_device_type).exists())

    def test_edit_with_bad_kind_keeps_typed_rows(self):
        data = {
            **node_mapping_post_data(self.arista, kind="Ceos"),
            **formset_post_data(
                self.arista_rows() + [{"physical_name": "GigabitEthernet0/3", "container_name": "eth4"}],
                initial_count=3,
            ),
        }

        response = self.client.post(self.edit_url, data)

        self.assertHttpStatus(response, 200)
        self.assertBodyContains(response, "start with a letter.")
        self.assertBodyContains(response, 'value="GigabitEthernet0/3"')
        self.assertFalse(self.arista.interface_mappings.filter(physical_name="GigabitEthernet0/3").exists())

    def test_edit_with_bad_kind_and_no_formset_data_has_no_management_form_error(self):
        response = self.client.post(self.edit_url, node_mapping_post_data(self.arista, kind="Ceos"))

        self.assertHttpStatus(response, 200)
        self.assertBodyContains(response, "start with a letter.")
        self.assertNotContains(response, "ManagementForm data is missing")

    @unittest.skipUnless(
        connection.vendor == "mysql", "Only the MySQL default collation ignores case in a unique index."
    )
    def test_new_rows_that_differ_only_in_case_show_error_on_mysql(self):
        data = {
            **node_mapping_post_data(self.nokia),
            **formset_post_data(
                [
                    {"physical_name": "ethernet-1/1", "container_name": "eth1"},
                    {"physical_name": "ethernet-1/2", "container_name": "ETH1"},
                ],
                initial_count=0,
            ),
        }

        response = self.client.post(
            reverse("plugins:containerlab_orchestrator:nodemapping_edit", kwargs={"pk": self.nokia.pk}), data
        )

        self.assertHttpStatus(response, 200)
        self.assertBodyContains(response, "Names that differ only in case or accent count as the same name.")
        self.assertFalse(self.nokia.interface_mappings.exists())

    def test_add_page_shows_one_empty_interface_row(self):
        response = self.client.get(self.add_url)

        self.assertHttpStatus(response, 200)
        self.assertBodyContains(response, "Interface Mappings")
        self.assertBodyContains(response, f'name="{INTERFACE_ROWS_PREFIX}-TOTAL_FORMS" value="1"')
        self.assertBodyContains(response, f'name="{INTERFACE_ROWS_PREFIX}-0-physical_name"')

    def test_edit_page_row_inputs_have_no_browser_required_check(self):
        response = self.client.get(self.edit_url)

        row_input_pattern = rf'<input[^>]*name="{INTERFACE_ROWS_PREFIX}-\d+-(?:physical|container)_name"[^>]*>'
        row_inputs = re.findall(row_input_pattern, response.content.decode())
        self.assertEqual(len(row_inputs), 8)
        for row_input in row_inputs:
            with self.subTest(row_input=row_input):
                self.assertNotIn("required", row_input)

    def test_edit_page_row_script_counts_deleted_rows_and_names_delete_button(self):
        response = self.client.get(self.edit_url)

        self.assertContains(response, f"const rowCount = $('.dynamic-formset-{INTERFACE_ROWS_PREFIX}').length;")
        self.assertContains(response, f"$('#id_{INTERFACE_ROWS_PREFIX}-TOTAL_FORMS').val(rowCount);")
        self.assertContains(response, '<span class="visually-hidden">Delete interface row</span>')

    def test_edit_keeps_new_and_changed_rows_when_an_earlier_row_is_deleted(self):
        first, second, tenth = self.arista_rows()
        data = {
            **node_mapping_post_data(self.arista),
            **formset_post_data(
                [
                    {**first, "DELETE": "on"},
                    {**second, "container_name": "eth3"},
                    tenth,
                    {"physical_name": "GigabitEthernet0/5", "container_name": "eth5"},
                ],
                initial_count=3,
            ),
        }

        response = self.client.post(self.edit_url, data)

        self.assertHttpStatus(response, 302)
        self.assertEqual(
            interface_pairs(self.arista),
            [("GigabitEthernet0/2", "eth3"), ("GigabitEthernet0/5", "eth5"), ("GigabitEthernet0/10", "eth10")],
        )

    def test_edit_page_shows_interface_rows(self):
        response = self.client.get(self.edit_url)

        self.assertHttpStatus(response, 200)
        self.assertBodyContains(response, "<strong>Node mapping</strong>")
        self.assertBodyContains(response, "Interface Mappings")
        self.assertBodyContains(response, 'value="GigabitEthernet0/10"')
        self.assertBodyContains(response, f'name="{INTERFACE_ROWS_PREFIX}-TOTAL_FORMS"')

    def test_change_log_tab_lists_row_changes_from_the_form(self):
        self.client.post(self.edit_url, self.edit_post_data())
        self.add_permissions("extras.view_objectchange")

        response = self.client.get(
            reverse("plugins:containerlab_orchestrator:nodemapping_changelog", kwargs={"pk": self.arista.pk})
        )

        self.assertHttpStatus(response, 200)
        for row_text in ("GigabitEthernet0/2 → eth3", "GigabitEthernet0/3 → eth4", "GigabitEthernet0/10 → eth10"):
            self.assertBodyContains(response, row_text)
        row_change = ObjectChange.objects.get(
            changed_object_type=ContentType.objects.get_for_model(InterfaceMapping),
            object_repr="GigabitEthernet0/3 → eth4",
        )
        self.assertHttpStatus(self.client.get(row_change.get_absolute_url()), 200)


@override_settings(EXEMPT_VIEW_PERMISSIONS=[])
class NodeMappingInterfacePanelTestCase(TestCase):
    """Test the Interface Mappings panel on the node mapping detail page."""

    @classmethod
    def setUpTestData(cls):
        node_mappings = create_node_mappings()
        create_interface_mappings(node_mappings)
        cls.arista, cls.nokia, _ = node_mappings

    def get_detail_page(self, mapping=None):
        """Return the response of the detail page of a node mapping, by default the Arista mapping."""
        return self.client.get((mapping or self.arista).get_absolute_url())

    def assertEditInterfacesLink(self, response, mapping):  # pylint: disable=invalid-name
        """Assert that one link element holds the edit URL of the mapping and the label Edit interfaces."""
        edit_url = reverse("plugins:containerlab_orchestrator:nodemapping_edit", kwargs={"pk": mapping.pk})
        link = re.compile(rf'<a href="{re.escape(edit_url)}"[^>]*>\s*<span[^>]*></span>\s*Edit interfaces\s*</a>')
        self.assertRegex(response.content.decode(), link)

    def test_panel_shows_rows_and_edit_button_with_change_permission(self):
        self.add_permissions(
            "containerlab_orchestrator.view_nodemapping",
            "containerlab_orchestrator.view_interfacemapping",
            "containerlab_orchestrator.change_nodemapping",
        )

        response = self.get_detail_page()

        self.assertHttpStatus(response, 200)
        self.assertBodyContains(response, "Interface Mappings")
        self.assertBodyContains(response, "GigabitEthernet0/10")
        self.assertBodyContains(response, "eth10")
        self.assertEditInterfacesLink(response, self.arista)

    def test_panel_of_mapping_with_no_rows_shows_empty_table_and_edit_button(self):
        self.add_permissions(
            "containerlab_orchestrator.view_nodemapping",
            "containerlab_orchestrator.view_interfacemapping",
            "containerlab_orchestrator.change_nodemapping",
        )

        response = self.get_detail_page(self.nokia)

        self.assertHttpStatus(response, 200)
        self.assertBodyContains(response, "Interface Mappings")
        self.assertNotContains(response, "GigabitEthernet0/10")
        self.assertEditInterfacesLink(response, self.nokia)

    @override_settings(PAGINATE_COUNT=2)
    def test_panel_shows_all_rows_when_rows_exceed_page_size(self):
        self.add_permissions(
            "containerlab_orchestrator.view_nodemapping", "containerlab_orchestrator.view_interfacemapping"
        )

        response = self.get_detail_page()

        for physical_name in ARISTA_PHYSICAL_NAMES:
            with self.subTest(physical_name=physical_name):
                self.assertBodyContains(response, physical_name)

    def test_panel_sorts_rows_by_the_sort_parameter(self):
        self.add_permissions(
            "containerlab_orchestrator.view_nodemapping", "containerlab_orchestrator.view_interfacemapping"
        )

        response = self.client.get(self.arista.get_absolute_url(), {"sort": "-physical_name"})

        body = response.content.decode()
        self.assertLess(body.index("GigabitEthernet0/10"), body.index("GigabitEthernet0/2"))

    def test_panel_hides_edit_button_without_change_permission(self):
        self.add_permissions(
            "containerlab_orchestrator.view_nodemapping", "containerlab_orchestrator.view_interfacemapping"
        )

        response = self.get_detail_page()

        self.assertBodyContains(response, "GigabitEthernet0/10")
        self.assertNotContains(response, "Edit interfaces")

    def test_panel_hides_rows_without_interface_view_permission(self):
        self.add_permissions("containerlab_orchestrator.view_nodemapping")

        response = self.get_detail_page()

        self.assertBodyContains(response, "Interface Mappings")
        self.assertNotContains(response, "GigabitEthernet0/10")


class InterfaceMappingTableTestCase(TestCase):
    """Test the sort order of the interface rows table."""

    def test_sort_by_physical_name_uses_natural_interface_order(self):
        node_mappings = create_node_mappings()
        create_interface_mappings(node_mappings)
        arista = node_mappings[0]
        for order_by, expected in (
            ("physical_name", list(ARISTA_PHYSICAL_NAMES)),
            ("-physical_name", list(reversed(ARISTA_PHYSICAL_NAMES))),
        ):
            with self.subTest(order_by=order_by):
                table = InterfaceMappingTable(arista.interface_mappings.all(), order_by=order_by)

                self.assertEqual([row.record.physical_name for row in table.rows], expected)


def create_lab_view_data():
    """Return the hosts, the lab devices, and the labs, with node rows on the labs."""
    hosts = create_containerlab_hosts()
    lab_devices = create_lab_devices()
    labs = create_labs(hosts, lab_devices)
    create_lab_nodes(labs, lab_devices)
    return hosts, lab_devices, labs


class LabViewTestCase(ViewTestCases.PrimaryObjectViewTestCase):  # pylint: disable=too-many-ancestors
    """Run the generic Nautobot UI view tests on Lab, and test the owner and the status on the forms."""

    model = Lab

    @classmethod
    def setUpTestData(cls):
        cls.hosts, cls.lab_devices, cls.labs = create_lab_view_data()
        cls.form_data = {
            "name": "view-lab",
            "host": cls.hosts[2].pk,
            "mgmt_subnet": "192.168.60.0/24",
            "config_source": NodeMappingConfigSourceChoices.NONE,
            "device_filter": '{"role": ["leaf"]}',
            "devices": [cls.lab_devices["leaf1"].pk],
        }
        cls.update_data = {**cls.form_data, "name": "view-lab-2", "mgmt_subnet": "192.168.61.0/24"}
        cls.bulk_edit_data = {"config_source": NodeMappingConfigSourceChoices.GOLDEN_CONFIG_BACKUP}

    def setUp(self):
        super().setUp()
        self.lab_a, self.lab_b, self.lab_a_clab02 = self.labs

    @override_settings(EXEMPT_VIEW_PERMISSIONS=["*"])
    def test_create_sets_owner_and_planned_status(self):
        self.add_permissions("containerlab_orchestrator.add_lab")

        add_page = self.client.get(self._get_url("add"))
        response = self.client.post(self._get_url("add"), self.form_data)

        self.assertNotContains(add_page, 'name="owner"')
        self.assertNotContains(add_page, 'name="status"')
        self.assertHttpStatus(response, 302)
        lab = Lab.objects.get(name="view-lab")
        self.assertEqual(lab.owner, self.user)
        self.assertEqual(lab.status.name, LabStatusChoices.PLANNED)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=["*"])
    def test_edit_keeps_owner_and_status(self):
        self.add_permissions("containerlab_orchestrator.change_lab")
        data = {
            "name": "lab-b-edit",
            "host": self.lab_b.host_id,
            "mgmt_subnet": self.lab_b.mgmt_subnet,
            "config_source": self.lab_b.config_source,
            "dynamic_group": self.lab_b.dynamic_group_id,
            "device_filter": "{}",
            "devices": [device.pk for device in self.lab_b.devices.all()],
        }

        response = self.client.post(self._get_url("edit", self.lab_b), data)

        self.assertHttpStatus(response, 302)
        self.lab_b.refresh_from_db()
        self.assertEqual(self.lab_b.name, "lab-b-edit")
        self.assertEqual(self.lab_b.owner.username, "bob")
        self.assertEqual(self.lab_b.status.name, LabStatusChoices.BUILT)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=["*"])
    def test_duplicate_name_shows_form_error(self):
        self.add_permissions("containerlab_orchestrator.add_lab")
        data = {
            "name": "LAB-A",
            "host": self.hosts[0].pk,
            "mgmt_subnet": "192.168.70.0/24",
            "config_source": NodeMappingConfigSourceChoices.NONE,
        }
        lab_count = Lab.objects.count()

        response = self.client.post(self._get_url("add"), data)

        self.assertHttpStatus(response, 200)
        self.assertBodyContains(response, DUPLICATE_LAB_NAME_MESSAGE)
        self.assertEqual(Lab.objects.count(), lab_count)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=["*"])
    def test_detail_page_shows_lab_fields(self):
        self.add_permissions("containerlab_orchestrator.view_lab")

        response = self.client.get(self.lab_b.get_absolute_url())

        self.assertHttpStatus(response, 200)
        for text in ("lab-b", "bob", LabStatusChoices.BUILT, "clab01", "172.20.22.0/28", "Jinja2 template"):
            with self.subTest(text=text):
                self.assertBodyContains(response, text)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_list_filtered_by_status_and_owner(self):
        self.add_permissions("containerlab_orchestrator.view_lab")
        cases = (({"status": LabStatusChoices.BUILT}, self.lab_b), ({"owner": "carol"}, self.lab_a_clab02))
        for query, expected_lab in cases:
            with self.subTest(query=query):
                response = self.client.get(self._get_url("list"), query, headers={"HX-Request": "true"})

                self.assertHttpStatus(response, 200)
                for lab in self.labs:
                    if lab == expected_lab:
                        self.assertContains(response, lab.get_absolute_url())
                    else:
                        self.assertNotContains(response, lab.get_absolute_url())

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_list_has_no_import_button(self):
        self.add_permissions("containerlab_orchestrator.view_lab", "containerlab_orchestrator.add_lab")

        response = self.client.get(self._get_url("list"))

        self.assertContains(response, self._get_url("add"))
        self.assertNotContains(response, "ImportObjects")

    @override_settings(EXEMPT_VIEW_PERMISSIONS=["*"])
    def test_create_without_planned_status_shows_banner(self):
        self.add_permissions("containerlab_orchestrator.add_lab")
        Status.objects.get(name=LabStatusChoices.PLANNED).content_types.remove(ContentType.objects.get_for_model(Lab))

        response = self.client.post(self._get_url("add"), self.form_data)

        self.assertHttpStatus(response, 200)
        self.assertBodyContains(response, "failed validation")
        self.assertBodyContains(response, "The Planned status is not available for labs.")
        self.assertFalse(Lab.objects.filter(name="view-lab").exists())


class LabDiscoveryTestCase(TestCase):
    """Test that a user finds the labs through the menu and the global search."""

    @classmethod
    def setUpTestData(cls):
        _, _, cls.labs = create_lab_view_data()

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_navigation_menu_has_labs_item(self):
        self.add_permissions("containerlab_orchestrator.view_lab")

        response = self.client.get(reverse("home"))

        self.assertContains(response, "Labs")
        self.assertContains(response, f'href="{reverse(LAB_LIST_URL_NAME)}"')

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_navigation_menu_hides_labs_item_without_permission(self):
        response = self.client.get(reverse("home"))

        self.assertNotContains(response, f'href="{reverse(LAB_LIST_URL_NAME)}"')

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_global_search_returns_lab(self):
        self.add_permissions("containerlab_orchestrator.view_lab")
        lab_a, lab_b, lab_a_clab02 = self.labs

        response = self.client.get(
            reverse("search"),
            {"q": "lab-b", "model": "containerlab_orchestrator.lab"},
            HTTP_HX_REQUEST="true",
        )

        self.assertContains(response, lab_b.get_absolute_url())
        self.assertNotContains(response, lab_a.get_absolute_url())
        self.assertNotContains(response, lab_a_clab02.get_absolute_url())


@override_settings(EXEMPT_VIEW_PERMISSIONS=[])
class LabDetailPageTestCase(TestCase):
    """Test the selection panels, the Devices table, and the Nodes table on the lab page."""

    @classmethod
    def setUpTestData(cls):
        _, cls.lab_devices, cls.labs = create_lab_view_data()
        cls.lab_a = cls.labs[0]

    def setUp(self):
        super().setUp()
        self.add_permissions(*LAB_DETAIL_PERMISSIONS)

    def get_lab_a_page(self, query=None):
        """Return the response of the lab-a (clab01) page."""
        return self.client.get(self.lab_a.get_absolute_url(), query)

    def test_detail_page_shows_lab_selection_and_nodes(self):
        response = self.get_lab_a_page()

        for text in (
            "alice",
            LabStatusChoices.PLANNED,
            "clab01",
            "172.20.21.0/24",
            "&quot;role&quot;",
            "spine1",
            "leaf1",
            "stub-wan1",
            "172.20.21.4",
            ">Lab vendor Lab switch</a>",
            "<strong>SELECTION</strong>",
            "<strong>DEVICE FILTER</strong>",
            "<strong>Devices</strong>",
            "<strong>Nodes</strong>",
        ):
            with self.subTest(text=text):
                self.assertBodyContains(response, text)

    def test_selection_panel_shows_dynamic_group(self):
        lab_b = self.labs[1]
        leaf_group = self.lab_devices["leaf_group"]

        response = self.client.get(lab_b.get_absolute_url())

        self.assertBodyContains(response, "Leaf devices")
        self.assertBodyContains(response, f'href="{leaf_group.get_absolute_url()}"')

    def test_nodes_table_shows_stub_kind_image_and_state(self):
        response = self.get_lab_a_page()

        for text in (
            'href="?sort=is_stub"',
            'href="?sort=kind"',
            'href="?sort=image"',
            'href="?sort=state"',
            "ceos:4.32.0F",
            "alpine:latest",
            "running",
        ):
            with self.subTest(text=text):
                self.assertBodyContains(response, text)
        self.assertBodyContains(response, '<i class="mdi mdi-check-bold" title="Yes"></i>', count=1)

    def test_panels_show_only_rows_the_user_can_view(self):
        self.remove_permissions("containerlab_orchestrator.view_labnode", "dcim.view_device")

        response = self.get_lab_a_page()

        self.assertBodyContains(response, "<strong>Devices</strong>")
        self.assertBodyContains(response, "<strong>Nodes</strong>")
        self.assertNotContains(response, "stub-wan1")
        self.assertNotContains(response, f'href="{self.lab_devices["spine1"].get_absolute_url()}"')

    def get_devices_card(self, query=None):
        """Return the HTML of the Devices card of the lab-a (clab01) page."""
        body = self.get_lab_a_page(query).content.decode()
        devices_card_start = body.index("<strong>Devices</strong>")
        return body[devices_card_start : body.find("card-header", devices_card_start)]

    def test_devices_panel_links_unnamed_device(self):
        leaf1 = self.lab_devices["leaf1"]
        unnamed = Device.objects.create(
            name=None, device_type=leaf1.device_type, location=leaf1.location, status=leaf1.status, role=leaf1.role
        )
        self.lab_a.devices.set([unnamed])

        devices_card = self.get_devices_card()

        self.assertIn(f'href="{unnamed.get_absolute_url()}"', devices_card)
        self.assertIn("Unnamed device", devices_card)

    def test_devices_panel_sorts_names_in_natural_order(self):
        leaf1 = self.lab_devices["leaf1"]
        leaf10 = Device.objects.create(
            name="leaf10", device_type=leaf1.device_type, location=leaf1.location, status=leaf1.status, role=leaf1.role
        )
        self.lab_a.devices.set([self.lab_devices["leaf2"], leaf10])

        devices_card = self.get_devices_card({"sort": "name"})

        self.assertLess(devices_card.index("leaf2"), devices_card.index("leaf10"))

    @override_settings(PAGINATE_COUNT=2)
    def test_panels_show_all_rows_when_rows_exceed_page_size(self):
        device_link_counts_in_both_tables = {"leaf1": 2, "leaf2": 1, "spine1": 2}
        self.lab_a.devices.set([self.lab_devices[name] for name in device_link_counts_in_both_tables])

        response = self.get_lab_a_page()

        for node_name in ("leaf1", "spine1", "stub-wan1"):
            with self.subTest(node_name=node_name):
                self.assertBodyContains(response, node_name)
        for name, count in device_link_counts_in_both_tables.items():
            with self.subTest(device=name):
                self.assertContains(response, f'href="{self.lab_devices[name].get_absolute_url()}"', count=count)

    def test_nodes_panel_sorts_by_the_sort_parameter(self):
        response = self.get_lab_a_page({"sort": "-node_name"})

        body = response.content.decode()
        nodes_card_start = body.index("<strong>Nodes</strong>")
        nodes_card = body[nodes_card_start : body.find("card-header", nodes_card_start)]
        self.assertLess(nodes_card.index("stub-wan1"), nodes_card.index("leaf1"))

    def test_detail_page_query_count_does_not_grow_with_rows(self):
        self.lab_a.devices.set([self.lab_devices[name] for name in ("leaf1", "leaf2", "spine1")])
        self.assertHttpStatus(self.get_lab_a_page(), 200)
        with CaptureQueriesContext(connection) as few_rows:
            self.assertHttpStatus(self.get_lab_a_page(), 200)
        LabNode.objects.bulk_create(
            LabNode(
                lab=self.lab_a,
                node_name=f"node-{number:02d}",
                device=self.lab_devices["leaf1"],
                kind="linux",
                image="alpine:latest",
            )
            for number in range(1, 21)
        )

        with CaptureQueriesContext(connection) as many_rows:
            response = self.get_lab_a_page()

        self.assertBodyContains(response, "node-20")
        self.assertLessEqual(len(many_rows), len(few_rows))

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
            '<span class="badge bg-danger">fail</span>',
            "Dec. 1, 2026",
            "Lab checker",
            "3 passed, 1 failed, 2 skipped, 0 errors.",
            "<th>Return code</th>",
            "<td>leaf1</td>",
            "<td>Ethernet1 is down. Nautobot has it enabled.</td>",
            "<td>The peer port is shut.</td>",
            "<td>show interfaces status | json</td>",
            "<td>0</td>",
        ):
            with self.subTest(text=text):
                self.assertIn(text, card)
        self.assertNotIn(NO_CHECK_TEXT, card)

    def test_last_check_panel_escapes_html_and_links_the_job_result(self):
        script = "<script>alert(1)</script>"
        job_result_id = self.store_check(node=script, reason=script, explanation=f"<b>{script}</b>")

        card = self.get_last_check_card()

        self.assertNotIn(script, card)
        self.assertNotIn("<b>", card)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", card)
        self.assertIn(f'href="{reverse("extras:jobresult", kwargs={"pk": job_result_id})}"', card)

    def test_lab_node_url_opens_lab_page(self):
        node = LabNode.objects.get(lab=self.lab_a, node_name="stub-wan1")

        self.assertEqual(node.get_absolute_url(), self.lab_a.get_absolute_url())
