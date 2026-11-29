"""Trino Gateway's backend API.

Every endpoint used here needs the Gateway's `API` role. A backend is one row keyed by its
name, in exactly one routing group; activating and deactivating go by that name and touch no
other row, even one with the same URL.
"""

import logging
from typing import Protocol, runtime_checkable

import httpx
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from app.config import Settings
from app.trust import verification

logger = logging.getLogger(__name__)


class Backend(BaseModel):
    # The Gateway adds fields of its own, tags among them, that Apchi has no use for.
    model_config = ConfigDict(extra="ignore", alias_generator=to_camel, populate_by_name=True)

    name: str
    proxy_to: str
    active: bool
    routing_group: str
    external_url: str | None = None


@runtime_checkable
class GatewayAdapter(Protocol):
    async def backends(self) -> list[Backend]: ...

    async def add(self, backend: Backend) -> None: ...

    async def activate(self, name: str) -> bool: ...

    async def deactivate(self, name: str) -> bool: ...

    async def healthy(self, name: str) -> bool: ...


class Gateway:
    def __init__(self, settings: Settings) -> None:
        assert settings.gateway_url is not None
        self._base = settings.gateway_url.rstrip("/")
        self._auth: httpx.Auth | None = None
        self._headers: dict[str, str] = {}
        if settings.gateway_token is not None:
            self._headers["Authorization"] = f"Bearer {settings.gateway_token}"
        elif settings.gateway_username is not None and settings.gateway_password is not None:
            self._auth = httpx.BasicAuth(settings.gateway_username, settings.gateway_password)
        self._verification = verification(settings.ca_file)

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base,
            auth=self._auth,
            headers=self._headers,
            timeout=10,
            verify=self._verification,
        )

    async def backends(self) -> list[Backend]:
        async with self._client() as client:
            response = await client.get("/gateway/backend/all")
        logger.debug("gateway: GET /gateway/backend/all -> %s", response.status_code)
        response.raise_for_status()
        return [Backend.model_validate(item) for item in response.json()]

    async def add(self, backend: Backend) -> None:
        async with self._client() as client:
            response = await client.post(
                "/gateway/backend/modify/add",
                json=backend.model_dump(by_alias=True) | {"tags": []},
            )
        logger.debug("gateway: add %s -> %s", backend.name, response.status_code)
        response.raise_for_status()

    async def activate(self, name: str) -> bool:
        """False when the Gateway has no backend of that name."""
        return await self._toggle("activate", name)

    async def deactivate(self, name: str) -> bool:
        return await self._toggle("deactivate", name)

    async def healthy(self, name: str) -> bool:
        """Whether the Gateway's own health check passes the backend, which is what it routes new
        queries by. An activated backend is PENDING until its next check."""
        async with self._client() as client:
            response = await client.get(f"/api/public/backends/{name}/state")
        response.raise_for_status()
        status = response.json().get("trinoStatus")
        logger.debug("gateway: %s is %s", name, status)
        return bool(status == "HEALTHY")

    async def _toggle(self, action: str, name: str) -> bool:
        async with self._client() as client:
            response = await client.post(f"/gateway/backend/{action}/{name}")
        logger.debug("gateway: %s %s -> %s", action, name, response.status_code)
        if response.status_code == 404:
            return False
        response.raise_for_status()
        return True
