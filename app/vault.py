"""Vault's KV version 2: where secret values live, each write a new version (ADR-0012).

Git holds a reference to a value and the version it was written as, so an earlier commit
still names the values it ran with.
"""

import re
import ssl
from pathlib import Path

import httpx

#: Where a Kubernetes pod finds its service account's token.
SERVICE_ACCOUNT_TOKEN = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")


class Vault:
    def __init__(
        self,
        url: str,
        mount: str,
        prefix: str,
        *,
        token: str | None = None,
        role: str | None = None,
        verify: ssl.SSLContext | bool = True,
    ) -> None:
        self.mount = mount
        self.prefix = prefix.strip("/")
        self._token = token
        self._role = role
        self._http = httpx.AsyncClient(base_url=url.rstrip("/"), verify=verify, timeout=30)

    async def _headers(self) -> dict[str, str]:
        if self._token is None:
            # Kubernetes auth: trade the pod's service account token for a Vault token.
            response = await self._http.post(
                "/v1/auth/kubernetes/login",
                json={"role": self._role, "jwt": SERVICE_ACCOUNT_TOKEN.read_text()},
            )
            response.raise_for_status()
            self._token = response.json()["auth"]["client_token"]
        return {"X-Vault-Token": self._token}

    def _url(self, path: str) -> str:
        return f"/v1/{self.mount}/data/{self.prefix}/{path}"

    def placeholder(self, path: str, version: int) -> str:
        """Where a secret value goes in a file: the Argo CD Vault Plugin puts the value there."""
        return f"<path:{self.mount}/data/{self.prefix}/{path}#value#{version}>"

    def placeholders(self, content: str) -> list[tuple[str, str, int]]:
        """Each placeholder of this Vault's in `content`: its text, path and version."""
        pattern = re.compile(
            rf"<path:{re.escape(self.mount)}/data/{re.escape(self.prefix)}/([^#>]+)#value#(\d+)>"
        )
        return [(m.group(0), m.group(1), int(m.group(2))) for m in pattern.finditer(content)]

    async def write(self, path: str, value: str) -> int:
        """Store `value` as a new version at `path`, and return that version."""
        response = await self._http.post(
            self._url(path), json={"data": {"value": value}}, headers=await self._headers()
        )
        response.raise_for_status()
        return int(response.json()["data"]["version"])

    async def read(self, path: str, version: int) -> str:
        response = await self._http.get(
            self._url(path), params={"version": version}, headers=await self._headers()
        )
        response.raise_for_status()
        return str(response.json()["data"]["data"]["value"])

    async def aclose(self) -> None:
        await self._http.aclose()
