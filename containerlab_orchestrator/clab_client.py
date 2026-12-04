"""Client for the clab-api-server REST API."""

import json
import re
from urllib.parse import quote

import requests
import yaml
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from nautobot.apps.choices import SecretsGroupAccessTypeChoices, SecretsGroupSecretTypeChoices
from nautobot.apps.config import get_app_settings_or_config
from nautobot.apps.exceptions import SecretError
from urllib3.exceptions import ProtocolError

from containerlab_orchestrator.constants import APP_NAME

CONNECT_TIMEOUT = 10
"""Seconds to wait for the TCP and TLS connection to the server."""

ERROR_BODY_LIMIT = 200
"""Characters of a response body that an error message shows."""

SERVER_DEPLOY_MARGIN = 300
"""Seconds that clab-api-server gives a deploy or a destroy after the containerlab timeout."""

DEPLOY_TRANSFER_MARGIN = 60
"""Seconds that a deploy call waits after the server budget, for the transfer of the response."""

OWNER_CHECK_MARGIN = 120
"""Seconds of the owner check that clab-api-server runs before a destroy, outside its timeout."""

MAX_CLAB_TIMEOUT = 7200
"""The largest containerlab timeout in seconds that clab-api-server accepts."""

LAB_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")
"""The lab name rule of clab-api-server."""

NODE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
"""The node name rule of clab-api-server. It also keeps a comma out of the `nodes` filter of the exec call."""

SECRET_READ_MESSAGE = "Host {host}: cannot read the HTTP(S) {secret_type}. Check the credentials of host {host}."  # noqa: S105
"""The error for an HTTP(S) secret of the host that the job cannot read."""


class ClabApiError(Exception):
    """A clab-api-server call failed.

    Args:
        message: The text for the job log. It never holds a secret value.
        status_code: The HTTP status, or None when no response came.
        server_message: The JSON `error` text of the server, or None.
        timed_out: True when the server got the request but sent no response in time.
        unreachable: True when the job cannot reach the server.
        connection_closed: True when the connection closed before a response came. timed_out is then also True.
    """

    def __init__(  # pylint: disable=too-many-arguments
        self,
        message,
        status_code=None,
        server_message=None,
        timed_out=False,
        unreachable=False,
        connection_closed=False,
    ):
        """Keep the message and the details of the failure."""
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.server_message = server_message
        self.timed_out = timed_out
        self.unreachable = unreachable
        self.connection_closed = connection_closed


class ClabApiClient:
    """Call the clab-api-server of one ContainerlabHost.

    One client for each job. Not thread-safe.
    """

    def __init__(self, host, read_timeout=None):
        """Prepare a session that uses the TLS, proxy, and timeout settings of the host and of Nautobot.

        Args:
            host: The ContainerlabHost to call.
            read_timeout: Seconds that the login and each request wait for a response. None uses the
                request_timeout setting.
        """
        self.host = host
        self.base_url = host.remote_url.rstrip("/")
        self.token = None
        self.username = None
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.verify = host.verify_ssl
        self.session.proxies = dict(settings.HTTP_PROXIES or {})
        self.timeout = (CONNECT_TIMEOUT, read_timeout or get_app_settings_or_config(APP_NAME, "request_timeout"))

    def close(self):
        """Close the HTTP session."""
        self.session.close()

    def login(self):
        """Log in with the HTTP(S) credentials of the host, and keep the token and the host user.

        Raises:
            ClabApiError: If a secret is not available, or the server returns no token.
        """
        username = self._read_secret(SecretsGroupSecretTypeChoices.TYPE_USERNAME)
        password = self._read_secret(SecretsGroupSecretTypeChoices.TYPE_PASSWORD)
        response = self._send("POST", "/login", json={"username": username, "password": password})
        self._raise_for_status(response, "POST", "/login")
        body = self._json(response, "POST", "/login")
        token = body.get("token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise ClabApiError(f"Host {self.host}: login returned no token.", status_code=response.status_code)
        self.token = token
        self.username = username

    def list_images(self):
        """Return the container images on the host."""
        return self._request("GET", "/api/v1/images")

    def deploy(self, name, topology_yaml, reconfigure=False):
        """Deploy the lab from its topology YAML and return the server result.

        The call sends the request timeout setting, to a maximum of MAX_CLAB_TIMEOUT, as the containerlab timeout. It
        waits for that timeout plus the server and transfer margins, so the server reports its own result first.

        Args:
            name: The lab name. It must be equal to the `name` in the topology.
            topology_yaml: The containerlab topology as YAML text.
            reconfigure: True to destroy and deploy a lab that exists.
        """
        self._lab_path(name)
        topology = self._parse_topology(name, topology_yaml)
        clab_timeout = self._clab_timeout()
        return self._request(
            "POST",
            "/api/v1/labs",
            read_timeout=clab_timeout + SERVER_DEPLOY_MARGIN + DEPLOY_TRANSFER_MARGIN,
            params={"reconfigure": "true" if reconfigure else "false", "timeout": f"{clab_timeout}s"},
            json={"topologyContent": topology},
        )

    def inspect(self, name):
        """Return the details of the lab."""
        return self._request("GET", self._lab_path(name))

    def destroy(self, name, cleanup=False):
        """Destroy the lab and return the server result.

        The call sends the containerlab timeout as deploy() does. It waits for that timeout plus the server, owner
        check, and transfer margins.

        Args:
            name: The lab name.
            cleanup: True to remove the lab directory on the host.
        """
        path = self._lab_path(name)
        clab_timeout = self._clab_timeout()
        return self._request(
            "DELETE",
            path,
            read_timeout=clab_timeout + SERVER_DEPLOY_MARGIN + OWNER_CHECK_MARGIN + DEPLOY_TRANSFER_MARGIN,
            params={"cleanup": "true" if cleanup else "false", "timeout": f"{clab_timeout}s"},
        )

    def exec(self, name, node, command):
        """Run the command in one node of the lab and return the server result.

        Raises:
            ClabApiError: If the lab or node name is not valid, or the call fails.
        """
        path = self._lab_path(name)
        if not isinstance(node, str) or not NODE_NAME_PATTERN.fullmatch(node):
            raise ClabApiError(f"Host {self.host}: the node name {node!r} is not valid.")
        return self._request("POST", f"{path}/exec", params={"nodes": node}, json={"command": command})

    def _clab_timeout(self):
        """Return the containerlab timeout in seconds: the request timeout setting, to a maximum of MAX_CLAB_TIMEOUT."""
        return min(self.timeout[1], MAX_CLAB_TIMEOUT)

    def _read_secret(self, secret_type):
        """Return the HTTP(S) secret of this type from the Secrets Group of the host."""
        try:
            return self.host.secrets_group.get_secret_value(
                SecretsGroupAccessTypeChoices.TYPE_HTTP, secret_type, obj=self.host
            )
        except (ObjectDoesNotExist, SecretError):
            pass
        raise ClabApiError(SECRET_READ_MESSAGE.format(host=self.host, secret_type=secret_type))

    def _auth_headers(self):
        """Return the header that sends the current token."""
        return {"Authorization": f"Bearer {self.token}"}

    def _send(self, method, path, read_timeout=None, **kwargs):
        """Send one request and return the response.

        A read_timeout of None uses the request timeout setting.

        Raises:
            ClabApiError: If no response came. The error does not chain the transport exception.
        """
        failure = None
        read_timeout = read_timeout or self.timeout[1]
        try:
            return self.session.request(
                method, f"{self.base_url}{path}", timeout=(CONNECT_TIMEOUT, read_timeout), **kwargs
            )
        except requests.RequestException as error:
            failure = error
        if isinstance(failure, requests.ReadTimeout):
            raise ClabApiError(
                f"Host {self.host}: {method} {path} was sent, but no response came in {read_timeout} seconds. "
                "The lab state is unknown. Run Inspect.",
                timed_out=True,
            )
        if (
            isinstance(failure, requests.ConnectionError)
            and failure.args
            and isinstance(failure.args[0], ProtocolError)
        ):
            raise ClabApiError(
                f"Host {self.host}: {method} {path} was sent, but the connection closed before a response came. "
                "The lab state is unknown.",
                timed_out=True,
                connection_closed=True,
            )
        raise ClabApiError(
            f"Host {self.host}: cannot reach {self.base_url}: {type(failure).__name__}.", unreachable=True
        )

    def _request(self, method, path, read_timeout=None, **kwargs):
        """Send an authenticated request and return the parsed JSON.

        Log in first when the client has no token. After a 401 with an earlier token, log in again and retry once.
        The read timeout applies to the request, not to the login.
        """
        logged_in_now = self.token is None
        if logged_in_now:
            self.login()
        response = self._send(method, path, read_timeout, headers=self._auth_headers(), **kwargs)
        if response.status_code == 401 and not logged_in_now:
            self.login()
            response = self._send(method, path, read_timeout, headers=self._auth_headers(), **kwargs)
        self._raise_for_status(response, method, path)
        return self._json(response, method, path)

    @staticmethod
    def _server_message(response):
        """Return the JSON `error` text of the response, or None."""
        try:
            body = response.json()
        except ValueError:
            return None
        error = body.get("error") if isinstance(body, dict) else None
        return error if isinstance(error, str) and error else None

    def _raise_for_status(self, response, method, path):
        """Raise ClabApiError when the response has an HTTP error status."""
        if response.ok:
            return
        server_message = self._server_message(response)
        detail = server_message or response.text[:ERROR_BODY_LIMIT]
        raise ClabApiError(
            f"Host {self.host}: {method} {path} returned HTTP {response.status_code}: {detail}",
            status_code=response.status_code,
            server_message=server_message,
        )

    def _json(self, response, method, path):
        """Return the parsed JSON body of the response."""
        try:
            return response.json()
        except ValueError:
            pass
        raise ClabApiError(
            f"Host {self.host}: {method} {path} returned a response that is not JSON.",
            status_code=response.status_code,
        )

    def _lab_path(self, name):
        """Return the API path of the lab.

        Raises:
            ClabApiError: If the name does not match the lab name rule of the server.
        """
        if not isinstance(name, str) or not LAB_NAME_PATTERN.fullmatch(name):
            raise ClabApiError(
                f"Host {self.host}: the lab name {name!r} is not valid. Use 1 to 128 letters, digits, '_', or '-'."
            )
        return f"/api/v1/labs/{quote(name, safe='')}"

    def _parse_topology(self, name, topology_yaml):
        """Return the topology as a mapping that JSON can encode.

        Raises:
            ClabApiError: If the YAML is not valid, is not a mapping, has another name, or holds a value
                that JSON cannot encode.
        """
        topology = None
        valid_yaml = False
        try:
            topology = yaml.safe_load(topology_yaml)
            valid_yaml = True
        except yaml.YAMLError:
            pass
        if not valid_yaml:
            raise ClabApiError(f"Host {self.host}: the topology of lab {name!r} is not valid YAML.")
        if not isinstance(topology, dict):
            raise ClabApiError(f"Host {self.host}: the topology of lab {name!r} is not a YAML mapping.")
        if topology.get("name") != name:
            raise ClabApiError(
                f"Host {self.host}: the topology name {topology.get('name')!r} is not equal to the lab name {name!r}."
            )
        try:
            json.dumps(topology, allow_nan=False)
        except (TypeError, ValueError):
            pass
        else:
            return topology
        raise ClabApiError(f"Host {self.host}: the topology of lab {name!r} holds a value that JSON cannot encode.")
