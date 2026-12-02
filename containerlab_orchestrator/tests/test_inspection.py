"""Tests for the inspect service that reads the containers of a lab on its host."""

from unittest import mock

from celery.exceptions import SoftTimeLimitExceeded
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from nautobot.extras.models import Status

from containerlab_orchestrator.build import build_lab
from containerlab_orchestrator.choices import LabStatusChoices
from containerlab_orchestrator.clab_client import ClabApiError
from containerlab_orchestrator.deploy import (
    BAD_TOPOLOGY_MESSAGE,
    NO_TOPOLOGY_MESSAGE,
    RENAMED_MESSAGE,
    STATUS_MISSING_MESSAGE,
    UNKNOWN_CONTAINERS_WARNING,
    error_text,
)
from containerlab_orchestrator.destroy import NOT_FOUND_WARNING
from containerlab_orchestrator.inspection import (
    HELPERS_NOT_FOUND,
    HELPERS_WARNING,
    INSPECT_DELETED_MESSAGE,
    INSPECT_GUARD_MESSAGE,
    INSPECT_NOT_OWNED_MESSAGE,
    INSPECT_RESULT_MESSAGE,
    INSPECT_STATUS_MESSAGE,
    NO_MATCH_WARNING,
    NOT_RUNNING_WARNING,
    inspect_lab,
    inspect_on_host,
    inspect_statuses,
)
from containerlab_orchestrator.models import Lab, LabNode
from containerlab_orchestrator.tests.test_build import BuildLabTestCase
from containerlab_orchestrator.tests.test_deploy import (
    LOCKED_LAB_READ,
    OLD_ADDRESS,
    OLD_CHECK,
    OLD_INSPECT,
    PLANNED_ADDRESSES,
)

HOST_USER = "clab-user"
START_STATUSES = (
    LabStatusChoices.BUILT,
    LabStatusChoices.DEPLOYED,
    LabStatusChoices.FAILED,
    LabStatusChoices.DESTROYED,
)
SEED_ROWS = {"arista1": ("old", "old", OLD_ADDRESS), "leaf1": ("old", "old", OLD_ADDRESS)}
CLEARED_ROWS = {name: ("", "", address) for name, address in PLANNED_ADDRESSES.items()}
RUNNING_ROWS = {name: ("running", f"id-{name}", address) for name, address in PLANNED_ADDRESSES.items()}


def inspect_error(status, server_message=None, timed_out=False):
    """Return the ClabApiError of an inspect call that got this HTTP status."""
    return ClabApiError(
        f"Host clab01: GET /api/v1/labs/build-lab returned HTTP {status}: {server_message or 'Not Found'}",
        status_code=status,
        server_message=server_message,
        timed_out=timed_out,
    )


def plain_not_found():
    """Return the 404 error of a host that has no container of the lab."""
    return inspect_error(404, "lab 'build-lab' not found")


class InspectLabTestCase(BuildLabTestCase):  # pylint: disable=too-many-ancestors
    """Base class with the Deployed lab build-lab, old node state, and a mocked client whose nodes run."""

    def setUp(self):
        """Build the lab, set Deployed, seed old values, and mock a client that lists a running container per row."""
        super().setUp()
        build_lab(self.lab)
        self._seed(LabStatusChoices.DEPLOYED)
        patcher = mock.patch("containerlab_orchestrator.inspection.ClabApiClient", autospec=True)
        self.client_class = patcher.start()
        self.addCleanup(patcher.stop)
        self.client_mock = self.client_class.return_value
        self.client_mock.username = HOST_USER
        self.containers = [
            {
                "name": f"clab-build-lab-{row.node_name}",
                "nodeName": row.node_name,
                "state": "running",
                "container_id": f"id-{row.node_name}",
                "owner": HOST_USER,
                "image": row.image,
                "ipv4_address": f"{PLANNED_ADDRESSES[row.node_name]}/24",
            }
            for row in LabNode.objects.filter(lab=self.lab).order_by("node_name")
        ]
        self.client_mock.inspect.return_value = self.containers

    def _seed(self, status):
        """Set the status, an old stored inspect result, and an old state, container ID, and address on each row."""
        self._set_status(status)
        Lab.objects.filter(pk=self.lab.pk).update(last_inspect=OLD_INSPECT)
        LabNode.objects.filter(lab=self.lab).update(state="old", container_id="old", mgmt_ipv4=OLD_ADDRESS)

    def _lab(self):
        """Return the saved row of the lab."""
        return Lab.objects.get(pk=self.lab.pk)

    def _node_rows(self):
        """Return the state, the container ID, and the management address of each node row by node name."""
        return {name: (row.state, row.container_id, row.mgmt_ipv4) for name, row in self._rows().items()}

    def _state(self):
        """Return the status name, the last update time, the stored inspect result, and the node rows of the lab."""
        lab = self._lab()
        return lab.status.name, lab.last_updated, lab.last_inspect, self._node_rows()

    def _inspect_quietly(self):
        """Run the inspect, and ignore a ValidationError."""
        try:
            inspect_lab(self.lab)
        except ValidationError:
            pass

    def _assert_fails_with(self, messages):
        """Assert that the inspect fails with these messages, and return the error."""
        with self.assertRaises(ValidationError) as raised:
            inspect_lab(self.lab)
        self.assertEqual(raised.exception.messages, messages)
        return raised.exception

    def _assert_changes_nothing(self, messages):
        """Assert that the inspect fails with these messages and does not change the lab, and return the error."""
        before = self._state()
        error = self._assert_fails_with(messages)
        self.assertEqual(self._state(), before)
        return error


class InspectLabResultTestCase(InspectLabTestCase):  # pylint: disable=too-many-ancestors
    """Test the status, the node rows, the stored inspect result, and the warnings of an inspect that succeeds."""

    def test_all_running_sets_deployed_and_writes_the_rows(self):
        for status in START_STATUSES:
            with self.subTest(status=status):
                self._seed(status)
                self.client_class.reset_mock()
                result = inspect_lab(self.lab)
                lab = self._lab()
                self.assertEqual(lab.status.name, LabStatusChoices.DEPLOYED)
                self.assertEqual(self._node_rows(), RUNNING_ROWS)
                self.assertEqual(lab.last_inspect, self.containers)
                self.assertEqual(
                    (result.lab, result.node_count, result.running_count, result.warnings), (lab, 2, 2, [])
                )
                self.client_class.assert_called_once_with(lab.host)
                self.assertEqual(
                    self.client_mock.method_calls,
                    [mock.call.login(), mock.call.inspect("build-lab"), mock.call.close()],
                )

    def test_node_not_running_or_missing_sets_failed(self):
        arista1, leaf1 = self.containers
        cases = {
            "leaf1 exited": ([arista1, {**leaf1, "state": "exited"}], "leaf1", 1),
            "leaf1 missing": ([arista1], "leaf1", 1),
            "both stopped": ([{**arista1, "state": "paused"}, {**leaf1, "state": "exited"}], "arista1, leaf1", 0),
        }
        for case, (containers, nodes, running) in cases.items():
            with self.subTest(case=case):
                self._seed(LabStatusChoices.DEPLOYED)
                self.client_mock.inspect.return_value = containers
                result = inspect_lab(self.lab)
                self.assertEqual(self._lab().status.name, LabStatusChoices.FAILED)
                self.assertEqual(result.warnings, [NOT_RUNNING_WARNING.format(lab=self.lab, nodes=nodes)])
                self.assertEqual((result.node_count, result.running_count), (2, running))

    def test_inspect_clears_last_check_only_when_the_status_leaves_deployed(self):
        arista1, leaf1 = self.containers
        cases = {
            "all running": (self.containers, LabStatusChoices.DEPLOYED, OLD_CHECK),
            "leaf1 exited": ([arista1, {**leaf1, "state": "exited"}], LabStatusChoices.FAILED, {}),
            "no container": ([], LabStatusChoices.DESTROYED, {}),
        }
        for case, (containers, status, last_check) in cases.items():
            with self.subTest(case=case):
                self._seed(LabStatusChoices.DEPLOYED)
                Lab.objects.filter(pk=self.lab.pk).update(last_check=OLD_CHECK)
                self.client_mock.inspect.return_value = containers
                inspect_lab(self.lab)
                self.assertEqual((self._lab().status.name, self._lab().last_check), (status, last_check))

    def test_plain_not_found_clears_the_rows(self):
        cases = (
            (LabStatusChoices.DEPLOYED, LabStatusChoices.DESTROYED),
            (LabStatusChoices.FAILED, LabStatusChoices.DESTROYED),
            (LabStatusChoices.BUILT, LabStatusChoices.BUILT),
            (LabStatusChoices.DESTROYED, LabStatusChoices.DESTROYED),
        )
        self.client_mock.inspect.side_effect = plain_not_found()
        for start, expected in cases:
            with self.subTest(start=start):
                self._seed(start)
                result = inspect_lab(self.lab)
                self.assertEqual((self._lab().status.name, self._lab().last_inspect), (expected, []))
                self.assertEqual(self._node_rows(), CLEARED_ROWS)
                self.assertEqual(result.warnings, [NOT_FOUND_WARNING.format(host=self.lab.host, lab=self.lab)])

    def test_empty_list_is_the_same_as_no_lab(self):
        self.client_mock.inspect.return_value = []
        result = inspect_lab(self.lab)
        self.assertEqual((self._lab().status.name, self._lab().last_inspect), (LabStatusChoices.DESTROYED, []))
        self.assertEqual(self._node_rows(), CLEARED_ROWS)
        self.assertEqual((result.running_count, result.warnings), (0, []))

    def test_helper_containers_only_set_failed(self):
        self.client_mock.inspect.side_effect = inspect_error(404, "Lab 'build-lab' not found.")
        for start in START_STATUSES:
            with self.subTest(start=start):
                self._seed(start)
                result = inspect_lab(self.lab)
                self.assertEqual((self._lab().status.name, self._lab().last_inspect), (LabStatusChoices.FAILED, []))
                self.assertEqual(self._node_rows(), CLEARED_ROWS)
                self.assertEqual(result.warnings, [HELPERS_WARNING.format(host=self.lab.host, lab=self.lab)])

    def test_unknown_containers_warn_and_keep_deployed(self):
        unknown = {"name": "clab-build-lab-old1", "nodeName": "old1", "owner": HOST_USER}
        self.client_mock.inspect.return_value = [*self.containers, unknown]
        result = inspect_lab(self.lab)
        self.assertEqual(self._lab().status.name, LabStatusChoices.DEPLOYED)
        self.assertEqual(
            result.warnings,
            [UNKNOWN_CONTAINERS_WARNING.format(host=self.lab.host, lab=self.lab, names="clab-build-lab-old1")],
        )

    def test_strong_match_compares_the_normalized_image(self):
        arista1, leaf1 = self.containers
        containers = [{**arista1, "image": f"docker.io/library/{arista1['image']}"}, leaf1, "not a container"]
        self.client_mock.inspect.return_value = containers
        for start in (LabStatusChoices.BUILT, LabStatusChoices.DESTROYED):
            with self.subTest(start=start):
                self._seed(start)
                result = inspect_lab(self.lab)
                self.assertEqual((self._lab().status.name, result.warnings), (LabStatusChoices.DEPLOYED, []))
                self.assertEqual((self._lab().last_inspect, self._node_rows()), (containers, RUNNING_ROWS))

    def test_write_is_narrow_and_locks_the_row(self):
        cases = (
            (LabStatusChoices.FAILED, self.containers, LabStatusChoices.DEPLOYED),
            (LabStatusChoices.BUILT, plain_not_found(), LabStatusChoices.BUILT),
        )
        for start, response, expected in cases:
            with self.subTest(start=start):
                self._seed(start)
                before = self._lab().last_updated
                self.client_mock.inspect.side_effect = [response]
                with mock.patch.object(Lab, "save", autospec=True, side_effect=Lab.save) as save:
                    with CaptureQueriesContext(connection) as queries:
                        inspect_lab(self.lab)
                self.assertEqual(self._lab().status.name, expected)
                self.assertEqual(save.call_count, 1)
                self.assertEqual(
                    save.call_args.kwargs, {"update_fields": ["status", "last_inspect", "last_check", "last_updated"]}
                )
                self.assertGreater(self._lab().last_updated, before)
                self.assertTrue(any(LOCKED_LAB_READ.search(query["sql"]) for query in queries.captured_queries))

    def test_write_rolls_back_the_rows(self):
        before = self._state()
        with mock.patch.object(Lab, "save", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                inspect_lab(self.lab)
        self.assertEqual(self._state(), before)
        self.assertEqual(self._node_rows(), SEED_ROWS)

    def test_changed_lab_writes_nothing(self):
        def set_failed():
            self._set_status(LabStatusChoices.FAILED)

        def save_lab():
            Lab.objects.get(pk=self.lab.pk).save()

        def destroy_and_deploy_again():
            for name in (LabStatusChoices.DESTROYED, LabStatusChoices.DEPLOYED):
                lab = Lab.objects.get(pk=self.lab.pk)
                lab.status = Status.objects.get(name=name)
                lab.save(job_fields=True)

        for change in (set_failed, save_lab, destroy_and_deploy_again):
            with self.subTest(change=change.__name__):
                self._seed(LabStatusChoices.DEPLOYED)

                def change_then_list(_name, change=change):
                    change()
                    return self.containers

                self.client_mock.inspect.side_effect = change_then_list
                self._assert_fails_with([INSPECT_GUARD_MESSAGE.format(lab=self.lab)])
                self.assertEqual((self._lab().last_inspect, self._node_rows()), (OLD_INSPECT, SEED_ROWS))

    def test_deleted_lab_fails_with_message(self):
        def delete_then_list(_name):
            Lab.objects.filter(pk=self.lab.pk).delete()
            return self.containers

        self.client_mock.inspect.side_effect = delete_then_list
        self._assert_fails_with([INSPECT_DELETED_MESSAGE.format(lab=self.lab)])
        self.assertFalse(Lab.objects.filter(pk=self.lab.pk).exists())

    def test_client_is_closed(self):
        server_error = inspect_error(500, "lab 'build-lab' not found")
        login_error = inspect_error(401, "invalid credentials")
        cases = {
            "list": (None, None, None),
            "plain 404": (None, plain_not_found(), None),
            "500 with the not-found text": (None, server_error, [error_text(server_error)]),
            "login error": (login_error, None, [error_text(login_error)]),
        }
        for case, (login_side_effect, inspect_side_effect, messages) in cases.items():
            with self.subTest(case=case):
                self._seed(LabStatusChoices.DEPLOYED)
                before = self._state()
                self.client_mock.reset_mock()
                self.client_mock.login.side_effect = login_side_effect
                self.client_mock.inspect.side_effect = inspect_side_effect
                if messages:
                    self._assert_fails_with(messages)
                    self.assertEqual(self._state(), before)
                else:
                    inspect_lab(self.lab)
                self.client_mock.close.assert_called_once_with()


class InspectLabFailureTestCase(InspectLabTestCase):  # pylint: disable=too-many-ancestors
    """Test the checks before any API call, and the inspect results that change nothing or keep the status."""

    def test_planned_lab_fails_with_no_api_call(self):
        self._seed(LabStatusChoices.PLANNED)
        before = self._state()
        status = Status.objects.get(name=LabStatusChoices.PLANNED)
        self._assert_fails_with([INSPECT_STATUS_MESSAGE.format(lab=self.lab, status=status)])
        self.client_class.assert_not_called()
        self.assertEqual(self._state(), before)

    def test_missing_status_fails_with_no_api_call(self):
        lab_type = ContentType.objects.get_for_model(Lab)
        for name in (LabStatusChoices.DEPLOYED, LabStatusChoices.FAILED, LabStatusChoices.DESTROYED):
            with self.subTest(status=name):
                status = Status.objects.get(name=name)
                status.content_types.remove(lab_type)
                try:
                    self._assert_changes_nothing([STATUS_MISSING_MESSAGE.format(status=name)])
                finally:
                    status.content_types.add(lab_type)
                self.client_class.assert_not_called()

    def test_topology_check_fails_with_no_api_call(self):
        topology_yaml = self._lab().topology_yaml
        cases = {
            "renamed": ({"name": "build-lab2"}, RENAMED_MESSAGE.format(lab="build-lab2")),
            "no topology": ({"topology_yaml": ""}, NO_TOPOLOGY_MESSAGE.format(lab=self.lab)),
            "not valid YAML": ({"topology_yaml": "name: [x"}, BAD_TOPOLOGY_MESSAGE.format(lab=self.lab)),
        }
        for case, (change, message) in cases.items():
            with self.subTest(case=case):
                Lab.objects.filter(pk=self.lab.pk).update(name="build-lab", topology_yaml=topology_yaml)
                Lab.objects.filter(pk=self.lab.pk).update(**change)
                self._assert_changes_nothing([message])
                self.client_class.assert_not_called()

    def test_login_error_changes_nothing(self):
        login_error = inspect_error(401, "invalid credentials")
        self.client_mock.login.side_effect = login_error
        error = self._assert_changes_nothing([error_text(login_error)])
        self.assertIs(error.__cause__, login_error)
        self.client_mock.inspect.assert_not_called()

    def test_errors_change_nothing(self):
        not_owned = INSPECT_NOT_OWNED_MESSAGE.format(host=self.lab.host, lab=self.lab)
        cases = {
            "not-owned 404": (inspect_error(404, "lab 'build-lab' not found or not owned by user"), not_owned),
            "404 with other text": (inspect_error(404, "lab 'build-lab' is gone"), None),
            "404 with no text": (inspect_error(404), None),
            "300": (inspect_error(300, "Multiple Choices"), None),
            "401": (inspect_error(401, "token expired"), None),
            "409": (inspect_error(409, "conflict"), None),
            "500": (inspect_error(500, "internal error"), None),
            "500 with the not-owned text": (inspect_error(500, "lab 'build-lab' not found or not owned by user"), None),
            "read timeout": (ClabApiError("Host clab01: no response came in 300 seconds.", timed_out=True), None),
            "no connection": (ClabApiError("Host clab01: cannot reach http://clab01: ConnectionError."), None),
            "no status": (ClabApiError("Host clab01: the lab name is not valid."), None),
        }
        for case, (inspect_failure, message) in cases.items():
            with self.subTest(case=case):
                self.client_mock.inspect.side_effect = inspect_failure
                error = self._assert_changes_nothing([message or error_text(inspect_failure)])
                self.assertIs(error.__cause__, inspect_failure)
                self.assertEqual(self._lab().status.name, LabStatusChoices.DEPLOYED)

    def test_unreadable_result_changes_nothing(self):
        not_json = ClabApiError("Host clab01: GET /api/v1/labs/build-lab returned a response that is not JSON.", 200)
        cases = {"a dict": [{"build-lab": []}], "a JSON string": ["x"], "not JSON": not_json}
        for case, response in cases.items():
            with self.subTest(case=case):
                self.client_mock.inspect.side_effect = response
                error = self._assert_changes_nothing([INSPECT_RESULT_MESSAGE.format(host=self.lab.host, lab=self.lab)])
                self.assertIs(error.__cause__, response if case == "not JSON" else None)

    def test_foreign_result_changes_nothing(self):
        arista1, leaf1 = self.containers
        no_owner = {key: value for key, value in leaf1.items() if key != "owner"}
        cases = {
            "other user": [arista1, {**leaf1, "owner": "other-user"}],
            "no owner": [arista1, no_owner],
            "empty owner": [arista1, {**leaf1, "owner": ""}],
            "owner in another case": [arista1, {**leaf1, "owner": HOST_USER.upper()}],
        }
        for start in (LabStatusChoices.DEPLOYED, LabStatusChoices.BUILT):
            for case, containers in cases.items():
                with self.subTest(start=start, case=case):
                    self._seed(start)
                    self.client_mock.inspect.return_value = containers
                    self._assert_changes_nothing([INSPECT_NOT_OWNED_MESSAGE.format(host=self.lab.host, lab=self.lab)])

    def test_no_strong_match_keeps_built_and_destroyed(self):
        arista1, leaf1 = self.containers
        no_match = NO_MATCH_WARNING.format(host=self.lab.host, lab=self.lab)
        old1 = {**leaf1, "name": "clab-build-lab-old1", "nodeName": "old1"}
        sshx = {"name": "clab-build-lab-sshx", "nodeName": "", "owner": HOST_USER, "image": "sshx"}
        listed = {"name": "clab-build-lab-x", "nodeName": ["x"], "owner": HOST_USER, "image": "x"}
        cases = {
            "node name that is not a row": ([arista1, leaf1, old1], ["clab-build-lab-old1"]),
            "row with no item": ([arista1], []),
            "another image": ([arista1, {**leaf1, "image": "other:1"}], []),
            "no image": ([arista1, {**leaf1, "image": None}], []),
            "two items with one node name": ([arista1, leaf1, {**leaf1, "name": "clab-build-lab-leaf1-b"}], []),
            "tool container": ([arista1, leaf1, sshx], ["clab-build-lab-sshx"]),
            "node name that is a list": ([arista1, leaf1, listed], ["clab-build-lab-x"]),
        }
        for start in (LabStatusChoices.BUILT, LabStatusChoices.DESTROYED):
            for case, (containers, unknown) in cases.items():
                with self.subTest(start=start, case=case):
                    self._seed(start)
                    self.client_mock.inspect.return_value = containers
                    result = inspect_lab(self.lab)
                    unknown_warnings = [
                        UNKNOWN_CONTAINERS_WARNING.format(host=self.lab.host, lab=self.lab, names=name)
                        for name in unknown
                    ]
                    self.assertEqual(result.warnings, [*unknown_warnings, no_match])
                    self.assertEqual((self._lab().status.name, self._lab().last_inspect), (start, containers))
                    self.assertEqual(self._node_rows()["arista1"], RUNNING_ROWS["arista1"])
        with self.subTest(start=LabStatusChoices.DEPLOYED, case="another image"):
            self._seed(LabStatusChoices.DEPLOYED)
            self.client_mock.inspect.return_value = cases["another image"][0]
            result = inspect_lab(self.lab)
            self.assertEqual((self._lab().status.name, result.warnings), (LabStatusChoices.DEPLOYED, []))

    def test_soft_time_limit_changes_nothing(self):
        cases = {
            "login": (self.client_mock.login, SoftTimeLimitExceeded()),
            "inspect": (self.client_mock.inspect, SoftTimeLimitExceeded()),
        }
        for case, (method, limit) in cases.items():
            with self.subTest(case=case):
                before = self._state()
                method.side_effect = limit
                try:
                    with self.assertRaises(SoftTimeLimitExceeded) as raised:
                        inspect_lab(self.lab)
                finally:
                    method.side_effect = None
                self.assertIs(raised.exception, limit)
                self.assertEqual(self._state(), before)
        with self.subTest(case="write"):
            before = self._state()
            with mock.patch.object(Lab, "save", side_effect=SoftTimeLimitExceeded):
                with self.assertRaises(SoftTimeLimitExceeded):
                    inspect_lab(self.lab)
            self.assertEqual(self._state(), before)

    def test_server_text_is_cut(self):
        server_error = inspect_error(500, "x" * 599 + "MARKER")
        self.client_mock.inspect.side_effect = server_error
        error = self._assert_changes_nothing([error_text(server_error)])
        self.assertNotIn("MARKER", error.messages[0])
        self.assertIn("x" * 500, error.messages[0])


class InspectLabSkipTestCase(InspectLabTestCase):  # pylint: disable=too-many-ancestors
    """Test the inspect with skip_unchanged, which does not save a lab with no change."""

    def setUp(self):
        """Add an uptime text to each container, and inspect one time, so the lab holds the current values."""
        super().setUp()
        for container in self.containers:
            container["status"] = "Up 1 hours"
        inspect_lab(self.lab)

    def _fresh_lab(self):
        """Return a fresh read of the lab, as the job reads it at its start."""
        return Lab.objects.select_related("status", "host").get(pk=self.lab.pk)

    def _inspect(self, skip_unchanged=True):
        """Inspect a fresh read of the lab with the mocked client, and return the result."""
        return inspect_on_host(self.client_mock, self._fresh_lab(), inspect_statuses(), skip_unchanged=skip_unchanged)

    def _list(self, **changes):
        """Make the mocked client list a copy of the containers, with these keys changed in each container."""
        self.client_mock.inspect.return_value = [dict(container, **changes) for container in self.containers]

    def _make_current(self):
        """Set Deployed, and inspect the current containers, so the lab holds the current values."""
        self._set_status(LabStatusChoices.DEPLOYED)
        self.client_mock.inspect.return_value = self.containers
        inspect_lab(self.lab)

    def _set_row(self, **values):
        """Change the node row of the second container, with no change to the stored inspect result."""
        LabNode.objects.filter(lab=self.lab, node_name=self.containers[1]["nodeName"]).update(**values)

    def test_no_change_does_not_save(self):
        before = self._state()
        result = self._inspect()
        self.assertEqual(self._state(), before)
        self.assertEqual((result.node_count, result.running_count, result.warnings), (2, 2, []))
        self.assertIs(result.saved, False)

    def test_status_text_only_is_no_change(self):
        before = self._state()
        self._list(status="Up 2 hours")
        result = self._inspect()
        self.assertIs(result.saved, False)
        self.assertEqual(self._state(), before)
        self.assertEqual([item["status"] for item in self._lab().last_inspect], ["Up 1 hours", "Up 1 hours"])

    def test_reordered_list_is_no_change(self):
        self.containers += [
            {"name": f"clab-build-lab-helper-{name}", "nodeName": "", "owner": HOST_USER} for name in ("a", "b")
        ]
        self._make_current()
        before = self._state()
        self.client_mock.inspect.return_value = [dict(container) for container in reversed(self.containers)]
        result = self._inspect()
        self.assertIs(result.saved, False)
        self.assertEqual(self._state(), before)

    def test_each_change_saves(self):
        first, second = self.containers

        def list_changed(key, value):
            self.client_mock.inspect.return_value = [first, dict(second, **{key: value})]

        changes = {
            "container state": (lambda: list_changed("state", "exited"), LabStatusChoices.FAILED),
            "container ID": (lambda: list_changed("container_id", "id-new"), LabStatusChoices.DEPLOYED),
            "container address": (lambda: list_changed("ipv4_address", "172.20.30.99/24"), LabStatusChoices.DEPLOYED),
            "container image": (lambda: list_changed("image", "other:1"), LabStatusChoices.DEPLOYED),
            "row state": (lambda: self._set_row(state="old"), LabStatusChoices.DEPLOYED),
            "row container ID": (lambda: self._set_row(container_id="old"), LabStatusChoices.DEPLOYED),
            "row address": (lambda: self._set_row(mgmt_ipv4=OLD_ADDRESS), LabStatusChoices.DEPLOYED),
            "status": (lambda: self._set_status(LabStatusChoices.FAILED), LabStatusChoices.DEPLOYED),
            "item that is not a dict": (
                lambda: setattr(self.client_mock.inspect, "return_value", [*self.containers, "extra"]),
                LabStatusChoices.DEPLOYED,
            ),
        }
        for case, (change, expected_status) in changes.items():
            with self.subTest(case=case):
                self._make_current()
                change()
                before = self._lab().last_updated
                result = self._inspect()
                self.assertIs(result.saved, True)
                self.assertGreater(self._lab().last_updated, before)
                self.assertEqual(self._lab().status.name, expected_status)
                self.assertEqual(self._lab().last_inspect, self.client_mock.inspect.return_value)

    def test_empty_list_after_an_empty_result_saves(self):
        self._set_status(LabStatusChoices.FAILED)
        Lab.objects.filter(pk=self.lab.pk).update(last_inspect={})
        LabNode.objects.filter(lab=self.lab).update(state="", container_id="")
        before = self._lab().last_updated
        self.client_mock.inspect.side_effect = inspect_error(404, HELPERS_NOT_FOUND.format(lab="build-lab"))
        result = self._inspect()
        self.assertIs(result.saved, True)
        self.assertEqual((self._lab().status.name, self._lab().last_inspect), (LabStatusChoices.FAILED, []))
        self.assertGreater(self._lab().last_updated, before)

    def test_skip_option_adds_one_query(self):
        counts = {}
        for skip_unchanged in (False, True):
            self._make_current()
            self._list(state="exited")
            with CaptureQueriesContext(connection) as queries:
                result = self._inspect(skip_unchanged=skip_unchanged)
            self.assertIs(result.saved, True)
            counts[skip_unchanged] = len(queries.captured_queries)
        self.assertEqual(counts[True], counts[False] + 1)
        self._make_current()
        for _ in range(2):
            before = self._lab().last_updated
            inspect_lab(self.lab)
            self.assertGreater(self._lab().last_updated, before)

    def test_no_change_keeps_the_lab_guard(self):
        changed = {}

        def save_then_list(_name):
            Lab.objects.get(pk=self.lab.pk).save()
            changed["state"] = self._state()
            return [dict(container) for container in self.containers]

        for skip_unchanged in (False, True):
            with self.subTest(skip_unchanged=skip_unchanged):
                self._make_current()
                lab = self._fresh_lab()
                self.client_mock.inspect.side_effect = save_then_list
                try:
                    with self.assertRaises(ValidationError) as raised:
                        inspect_on_host(self.client_mock, lab, inspect_statuses(), skip_unchanged=skip_unchanged)
                finally:
                    self.client_mock.inspect.side_effect = None
                self.assertEqual(raised.exception.messages, [INSPECT_GUARD_MESSAGE.format(lab=self.lab)])
                self.assertEqual(self._state(), changed["state"])
                self.assertGreater(changed["state"][1], lab.last_updated)
