import base64
import json
from urllib.parse import urlparse

import requests as _requests

from cli import Cli
from utility.log import Log

from .agent import Agent
from .auth import Auth
from .operator import Operator
from .policy import Policy
from .secrets import Secrets
from .server import Server

LOG = Log(__name__)

# Vault /v1/sys/health returns these when the API is up but not "active".
_HEALTH_OK_CODES = {200, 429, 472, 473, 501, 503}


class Vault(Cli):
    """CLI wrapper for HashiCorp Vault operations.

    Provides a consistent interface for interacting with a containerized
    Vault server via REST API and SSH for system-level operations.

    REST API calls (init, unseal, secrets, auth, policy) are made over SSH
    to ``127.0.0.1`` on the Vault host so the Jenkins executor does not need
    inbound access to client port 8200 (required on IBM Cloud). Direct HTTP
    from the executor is kept as a fallback. System-level operations
    (container lifecycle, agent install/config) continue to run over SSH.
    """

    def __init__(self, nodes, vault_url="http://127.0.0.1:8200"):
        super(Vault, self).__init__(nodes)
        self.vault_url = vault_url
        self.token = None
        self.operator = Operator(parent=self)
        self.secrets = Secrets(parent=self)
        self.auth = Auth(parent=self)
        self.policy = Policy(parent=self)
        self.server = Server(parent=self)
        self.agent = Agent(parent=self)

    def _vault_node(self):
        """Return the CephNode that hosts (or can reach) the Vault server."""
        return self.ctx[0] if isinstance(self.ctx, list) else self.ctx

    def _local_api_base(self):
        """API base URL as seen from the Vault host (loopback)."""
        parsed = urlparse(self.vault_url)
        port = parsed.port or 8200
        return f"http://127.0.0.1:{port}"

    def _request(self, method, path, data=None, token_required=True):
        """Make an HTTP request to the Vault REST API.

        Prefers SSH + localhost on the Vault host so Jenkins need not open
        client:8200. Falls back to direct ``requests`` from the executor.

        Args:
            method: HTTP method (GET, POST, DELETE, LIST).
            path: API path (e.g. "/v1/sys/init").
            data: JSON-serialisable payload for POST requests.
            token_required: Include X-Vault-Token header when True.

        Returns:
            Parsed JSON response as a dict, or {} for empty responses.
        """
        try:
            return self._request_via_ssh(
                method, path, data=data, token_required=token_required
            )
        except Exception as ssh_exc:
            LOG.warning(
                f"Vault API via SSH failed ({ssh_exc}); trying direct HTTP to "
                f"{self.vault_url}"
            )
            return self._request_direct(
                method, path, data=data, token_required=token_required
            )

    def _request_direct(self, method, path, data=None, token_required=True):
        """Vault REST call from the executor host to ``self.vault_url``."""
        url = f"{self.vault_url}{path}"
        headers = {}
        if token_required and self.token:
            headers["X-Vault-Token"] = self.token

        LOG.debug(f"Vault API (direct): {method} {url}")
        resp = _requests.request(method, url, json=data, headers=headers, timeout=30)
        resp.raise_for_status()

        if resp.status_code == 204 or not resp.content:
            return {}
        return resp.json()

    def _request_via_ssh(self, method, path, data=None, token_required=True):
        """Vault REST call via SSH curl to 127.0.0.1 on the Vault host."""
        node = self._vault_node()
        url = f"{self._local_api_base()}{path}"
        http_method = method.upper()

        header_args = ["-H 'Content-Type: application/json'"]
        if token_required and self.token:
            header_args.append(f"-H 'X-Vault-Token: {self.token}'")

        data_pipe = ""
        data_arg = ""
        if data is not None:
            payload_b64 = base64.b64encode(json.dumps(data).encode("utf-8")).decode(
                "ascii"
            )
            data_pipe = f"echo '{payload_b64}' | base64 -d | "
            data_arg = "-d @-"

        # Append HTTP code on the last line for status handling.
        cmd = (
            f"{data_pipe}curl -sS --connect-timeout 5 --max-time 30 "
            f"-w '\\n%{{http_code}}' -X {http_method} "
            f"{' '.join(header_args)} {data_arg} '{url}'"
        )
        LOG.debug(f"Vault API (SSH): {http_method} {url}")
        out, err = node.exec_command(sudo=True, cmd=cmd, timeout=60)
        out = (out or "").strip()
        if not out:
            raise RuntimeError(f"Empty response from Vault via SSH: stderr={err!r}")

        lines = out.split("\n")
        code_str = lines[-1].strip()
        body = "\n".join(lines[:-1]).strip()
        try:
            status = int(code_str)
        except ValueError as exc:
            raise RuntimeError(
                f"Could not parse Vault HTTP status from SSH curl output: {out!r}"
            ) from exc

        if status >= 400:
            raise RuntimeError(
                f"Vault API {http_method} {path} failed via SSH "
                f"(HTTP {status}): {body or err}"
            )

        if status == 204 or not body:
            return {}
        return json.loads(body)

    def health(self, **kw):
        """Check the health of the Vault server.

        Returns:
            dict: Vault health status.
        """
        return self._request("GET", "/v1/sys/health", token_required=False)

    def probe_local_health(self, timeout: int = 5) -> int:
        """Return Vault health HTTP code via SSH to localhost, or raise.

        Treats sealed / uninitialized codes as reachable.
        """
        node = self._vault_node()
        url = f"{self._local_api_base()}/v1/sys/health"
        cmd = (
            f"curl -sS -o /dev/null -w '%{{http_code}}' "
            f"--connect-timeout {timeout} --max-time {timeout} '{url}' || true"
        )
        out, _ = node.exec_command(sudo=True, cmd=cmd, timeout=timeout + 10)
        code_str = (out or "").strip()
        if not code_str.isdigit():
            raise RuntimeError(f"Vault localhost health probe failed: {out!r}")
        code = int(code_str)
        if code not in _HEALTH_OK_CODES:
            raise RuntimeError(f"Vault localhost health returned HTTP {code}")
        return code
