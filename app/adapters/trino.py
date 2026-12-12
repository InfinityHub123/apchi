"""The validation probe's Trino: plaintext, on the pod network, with no access control.

The official client is synchronous, so statements go through a threadpool.
"""

import logging
import re
import time

import httpx
from fastapi.concurrency import run_in_threadpool

logger = logging.getLogger(__name__)

#: How long a catalog gets to answer `SHOW SCHEMAS`. A blackholed host otherwise holds it for
#: the JDBC connect timeout and three client attempts.
_REACHABILITY_SECONDS = 10.0


class Trino:
    def __init__(self, url: str) -> None:
        self._url = url.rstrip("/")

    def _execute(self, sql: str, shown: str, timeout: float | None = None) -> list[str]:
        import trino

        started = time.monotonic()
        patience = {"request_timeout": timeout, "max_attempts": 1} if timeout else {}
        connection = trino.dbapi.connect(host=self._url, user="apchi", source="apchi", **patience)
        try:
            cursor = connection.cursor()
            cursor.execute(sql)
            return [str(row[0]) for row in cursor.fetchall()]
        finally:
            connection.close()
            logger.debug("trino: %s in %dms", shown, round((time.monotonic() - started) * 1000))

    async def is_starting(self) -> bool | None:
        """None when the coordinator cannot be reached at all."""
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                response = await client.get(f"{self._url}/v1/info")
                response.raise_for_status()
        except httpx.HTTPError:
            return None
        return bool(response.json().get("starting", True))

    async def create_catalog(self, name: str, connector: str, properties: dict[str, str]) -> None:
        """Values are never logged: they include the secret ones."""
        if not re.fullmatch(r"[a-z0-9_-]+", connector):
            raise ValueError(f"unusable connector name: {connector!r}")
        statement = f"CREATE CATALOG {_identifier(name)} USING {connector}"
        values = ", ".join(f"{_identifier(k)} = {_literal(v)}" for k, v in properties.items())
        sql = f"{statement} WITH ({values})" if values else statement
        await run_in_threadpool(self._execute, sql, statement)

    async def reach(self, catalog: str) -> None:
        """`SHOW SCHEMAS`, which makes a catalog connect: `CREATE CATALOG` does not."""
        sql = f"SHOW SCHEMAS FROM {_identifier(catalog)}"
        await run_in_threadpool(self._execute, sql, sql, _REACHABILITY_SECONDS)


def _identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"
