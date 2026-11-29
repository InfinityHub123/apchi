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
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from app.adapters.gateway import Backend, GatewayAdapter
from app.adapters.kubernetes import KubernetesAdapter
from app.adapters.trino import QueryProgress
from app.config import Settings, TrinoCluster
from app.sections.base import Cluster
from app.sections.server_configuration import CONFIG_PROPERTIES, secret_key

logger = logging.getLogger(__name__)

_KEY = "backends.json"

#: Reports name this many queries and count the rest.
_LISTED = 5

#: Trino's own default for query.client.timeout: how long a query waits for its client to ask
#: for results before Trino abandons it. Measured on 483: abandoned between 273s and 303s.
_TRINO_CLIENT_TIMEOUT = 300.0

#: Something the drain says while it waits, for whoever is watching the Apply.
Report = Callable[[str], Awaitable[None]]


def _queries(count: int) -> str:
    return "query" if count == 1 else "queries"


def _duration(seconds: float) -> str:
    seconds = max(0, round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {seconds}s" if seconds else f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m" if minutes else f"{hours}h"


def _seconds(value: str) -> float:
    """A Trino duration (`300s`, `5m`, `1.5h`) in seconds."""
    units = {"ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
    for unit in sorted(units, key=len, reverse=True):
        if value.endswith(unit):
            return float(value[: -len(unit)]) * units[unit]
    raise ValueError(value)


def _describe(
    query: QueryProgress,
    first: tuple[float, float] | None,
    now: float,
    abandon_after: float,
) -> str:
    """What one query is waiting on, as far as Trino can tell.

    Its progress is computation, not reading: it reaches 100 while a slow client still reads,
    and nothing Trino reports says how much a client has read. So a query at 100 is described
    by its client alone -- when it last read, and when Trino abandons it if it never reads
    again.
    """
    if query.state in ("QUEUED", "WAITING_FOR_RESOURCES", "DISPATCHING", "PLANNING", "STARTING"):
        phase = query.state.lower().replace("_", " ")
    elif query.progress is not None and query.progress < 100:
        phase = f"computing, {query.progress:.0f}% done"
        if first is not None and query.progress > first[1] and now > first[0]:
            rate = (query.progress - first[1]) / (now - first[0])
            phase += f", roughly {_duration((100 - query.progress) / rate)} left"
    else:
        phase = "computed; its client is reading the results"
    if query.last_read is not None:
        since = (datetime.now(UTC) - query.last_read).total_seconds()
        phase += (
            f", client last read {_duration(since)} ago (abandoned by Trino in "
            f"{_duration(abandon_after - since)} unless it reads again)"
        )
    return f"{query.query_id} {phase}"


def _points_at(backend: Backend, member: TrinoCluster) -> bool:
    addresses = {member.url, member.external_url} - {None}
    return backend.proxy_to.rstrip("/") in {str(a).rstrip("/") for a in addresses}


class Drain:
    """One rollout's record of the backends it took out of routing, by cluster."""

    def __init__(
        self,
        gateway: GatewayAdapter,
        kubernetes: KubernetesAdapter,
        settings: Settings,
        report: Report | None = None,
    ) -> None:
        self._gateway = gateway
        self._kubernetes = kubernetes
        self._settings = settings
        self._record: dict[str, list[str]] | None = None
        self._reporter = report

    async def _report(self, detail: str) -> None:
        logger.info("%s", detail)
        if self._reporter is not None:
            await self._reporter(detail)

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
        name = cluster.member.name
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + settings.gateway_drain_timeout_seconds
        abandon_after = await self._client_timeout(cluster)
        first_seen: dict[str, tuple[float, float]] = {}
        reported: float | None = None
        while unfinished := await cluster.trino.unfinished():
            now = loop.time()
            for query in unfinished:
                if query.progress is not None:
                    first_seen.setdefault(query.query_id, (now, query.progress))
            if now >= deadline:
                # Restarted anyway: a query that never ends must not hold a rollout forever.
                await self._report(
                    f"{name}: restarting with {len(unfinished)} unfinished "
                    f"{_queries(len(unfinished))} after {_duration(now - started)}, the drain "
                    "timeout; they end with the restart"
                )
                logger.warning(
                    "%s still has %d unfinished queries after %ss; restarting it anyway",
                    name,
                    len(unfinished),
                    settings.gateway_drain_timeout_seconds,
                )
                return
            if reported is None or now - reported >= settings.gateway_drain_report_seconds:
                reported = now
                await self._report(
                    f"{name}: out of gateway routing for {_duration(now - started)}, waiting on "
                    f"{len(unfinished)} unfinished {_queries(len(unfinished))} (restarts anyway "
                    f"in {_duration(deadline - now)}): "
                    + "; ".join(
                        _describe(q, first_seen.get(q.query_id), now, abandon_after)
                        for q in unfinished[:_LISTED]
                    )
                    + (
                        f"; and {len(unfinished) - _LISTED} more"
                        if len(unfinished) > _LISTED
                        else ""
                    )
                )
            await asyncio.sleep(settings.gateway_drain_poll_seconds)
        if reported is not None:
            await self._report(
                f"{name}: every query finished after {_duration(loop.time() - started)}; restarting"
            )

    async def _client_timeout(self, cluster: Cluster) -> float:
        """Trino's query.client.timeout, as the configuration Apchi rendered sets it."""
        rendered = await self._kubernetes.read_secret(
            self._settings.server_configuration_secret_name
        )
        for line in rendered.get(secret_key(CONFIG_PROPERTIES), "").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "query.client.timeout":
                with contextlib.suppress(ValueError):
                    return _seconds(value.strip())
        return _TRINO_CLIENT_TIMEOUT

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

    Named as the chart names the cluster's backend, in Apchi's routing group, pointed at the
    address clients reach it by. An existing backend is never moved or rewritten: a backend is
    in one routing group only, and one somebody else made is theirs.
    """
    existing = {b.name: b for b in await gateway.backends()}
    added: list[str] = []
    for member in settings.clusters:
        url = member.external_url or member.url
        if member.backend in existing:
            if existing[member.backend].proxy_to.rstrip("/") != url.rstrip("/"):
                logger.warning(
                    "gateway backend %s points at %s, not %s; left as it is",
                    member.backend,
                    existing[member.backend].proxy_to,
                    url,
                )
            continue
        await gateway.add(
            Backend(
                name=member.backend,
                proxy_to=url,
                active=True,
                routing_group=settings.gateway_routing_group,
                external_url=url,
            )
        )
        added.append(member.backend)
    if added:
        logger.info("registered clusters with trino gateway", extra={"added": added})
    return added
