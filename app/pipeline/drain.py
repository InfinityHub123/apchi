"""Taking a cluster out of Trino Gateway's routing while its coordinator restarts.

The Gateway sends a new query only to a backend that is active, and keeps routing a running
query's follow-up requests by query id whatever the backend's state. So a deactivated cluster
gets no new work and finishes what it has, and a restart once `/v1/query` shows nothing
unfinished ends nobody's query.

Several backends can point at one cluster, each in its own routing group, and Apchi owns only
the one it registered. It turns off every backend pointing at the cluster, because one left on
keeps sending queries the restart would end. It turns back on only the ones it turned off,
because one an Operator had already turned off is theirs to turn back on.

What it turned off is in a ConfigMap, written once per rollout before the first backend is
touched and deleted once every one is back on. An Apchi that dies in between leaves the record
behind, and the next rollout or rollback picks it up. Kept in memory, a crash would leave
backends off with nothing to say which.
"""

import asyncio
import json
import logging

from app.adapters.gateway import Backend, GatewayAdapter
from app.adapters.kubernetes import KubernetesAdapter
from app.config import Settings, TrinoCluster
from app.sections.base import Cluster

logger = logging.getLogger(__name__)

_KEY = "backends.json"


def _points_at(backend: Backend, member: TrinoCluster) -> bool:
    addresses = {member.url, member.external_url} - {None}
    return backend.proxy_to.rstrip("/") in {str(a).rstrip("/") for a in addresses}


class Drain:
    """One rollout's record of the backends it took out of routing, by cluster."""

    def __init__(
        self, gateway: GatewayAdapter, kubernetes: KubernetesAdapter, settings: Settings
    ) -> None:
        self._gateway = gateway
        self._kubernetes = kubernetes
        self._settings = settings
        self._record: dict[str, list[str]] | None = None

    async def _stored(self) -> dict[str, list[str]]:
        data = await self._kubernetes.read_config_map(self._settings.gateway_drain_config_map)
        return dict(json.loads(data[_KEY])) if _KEY in data else {}

    async def record(self) -> None:
        """Note every active backend pointing at each cluster, before turning any off.

        Merged with a record an earlier rollout left: its backends may be off still, and they
        are no longer active to be found.
        """
        if self._record is not None:
            return
        record = await self._stored()
        backends = await self._gateway.backends()
        for member in self._settings.clusters:
            found = [b.name for b in backends if b.active and _points_at(b, member)]
            record[member.name] = sorted(set(record.get(member.name, [])) | set(found))
        await self._kubernetes.write_config_map(
            self._settings.gateway_drain_config_map, {_KEY: json.dumps(record, sort_keys=True)}
        )
        logger.info(
            "recorded the gateway backends a rollout may turn off", extra={"backends": record}
        )
        self._record = record

    async def load(self) -> bool:
        """Pick up a record an earlier rollout left. True when there was one."""
        if self._record is None:
            stored = await self._stored()
            if stored:
                self._record = stored
        return self._record is not None

    async def take_out(self, cluster: Cluster) -> None:
        """Turn the cluster's backends off and wait for its queries to finish."""
        await self.record()
        assert self._record is not None
        for name in self._record.get(cluster.member.name, []):
            await self._gateway.deactivate(name)
        logger.info("took %s out of gateway routing", cluster.member.name)
        await self._wait_for_queries(cluster)

    async def _wait_for_queries(self, cluster: Cluster) -> None:
        settings = self._settings
        deadline = asyncio.get_running_loop().time() + settings.gateway_drain_timeout_seconds
        while (unfinished := await cluster.trino.unfinished_queries()) > 0:
            if asyncio.get_running_loop().time() >= deadline:
                # Restarted anyway: a query that never ends must not hold a rollout forever.
                logger.warning(
                    "%s still has %d unfinished queries after %ss; restarting it anyway",
                    cluster.member.name,
                    unfinished,
                    settings.gateway_drain_timeout_seconds,
                )
                return
            await asyncio.sleep(settings.gateway_drain_poll_seconds)

    async def bring_back(self, member: str) -> None:
        """Turn the cluster's recorded backends on again, and wait until the Gateway routes to
        them. One deleted meanwhile is skipped.

        The Gateway routes a new query only to a backend its own health check has passed, and an
        activated one is PENDING until the next check. Taking the next cluster out before then
        leaves nothing to route to: measured on Gateway 22, a query in that window is answered
        500, "Number of active backends found zero".
        """
        if self._record is None:
            return
        existing = {b.name for b in await self._gateway.backends()}
        back = [name for name in self._record.get(member, []) if name in existing]
        for name in back:
            await self._gateway.activate(name)
        deadline = (
            asyncio.get_running_loop().time() + self._settings.gateway_healthy_timeout_seconds
        )
        for name in back:
            while not await self._gateway.healthy(name):
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError(
                        f"trino gateway never passed backend {name} healthy after it was turned "
                        f"back on, within {self._settings.gateway_healthy_timeout_seconds}s"
                    )
                await asyncio.sleep(self._settings.gateway_drain_poll_seconds)
        logger.info("brought %s back into gateway routing", member)

    async def finish(self) -> None:
        """Every recorded backend back on, then the record deleted. A no-op with no record."""
        if not await self.load():
            return
        assert self._record is not None
        for member in self._record:
            await self.bring_back(member)
        await self._kubernetes.delete_config_map(self._settings.gateway_drain_config_map)
        self._record = None


async def register(gateway: GatewayAdapter, settings: Settings) -> list[str]:
    """Add a backend for each cluster the Gateway has none of Apchi's for.

    Named after the cluster, in Apchi's routing group, pointed at the address clients reach it
    by. An existing backend is never moved or rewritten: a backend is in one routing group
    only, and one somebody else made is theirs.
    """
    existing = {b.name: b for b in await gateway.backends()}
    added: list[str] = []
    for member in settings.clusters:
        url = member.external_url or member.url
        if member.name in existing:
            if existing[member.name].proxy_to.rstrip("/") != url.rstrip("/"):
                logger.warning(
                    "gateway backend %s points at %s, not %s; left as it is",
                    member.name,
                    existing[member.name].proxy_to,
                    url,
                )
            continue
        await gateway.add(
            Backend(
                name=member.name,
                proxy_to=url,
                active=True,
                routing_group=settings.gateway_routing_group,
                external_url=url,
            )
        )
        added.append(member.name)
    if added:
        logger.info("registered clusters with trino gateway", extra={"added": added})
    return added
