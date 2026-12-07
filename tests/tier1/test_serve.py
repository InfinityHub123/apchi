"""Apchi's entrypoint (#339): HTTP, and HTTPS beside it when configured, in one process with one
application startup and one shutdown.

Against real sockets and a real TLS handshake, with a stand-in application: what is under test
is how the listeners and the application's lifespan are put together, not Apchi's routes.
"""

import asyncio
import os
import signal
import socket
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.config import Settings
from app.serve import serve
from tests.certificates import tls_chain


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _application(events: list[str], https_port: int | None, tls_dir: Path) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        events.append("startup")
        app.state.ready = True
        yield
        events.append("shutdown")

    app = FastAPI(lifespan=lifespan)
    app.state.settings = SimpleNamespace(
        https_port=https_port,
        https_certificate_file=str(tls_dir / "tls.crt"),
        https_key_file=str(tls_dir / "tls.key"),
    )

    @app.get("/ready")
    async def ready() -> dict[str, bool]:
        # What the real application's routes need: everything its lifespan set up.
        events.append("request")
        return {"ready": app.state.ready}

    return app


async def _until_answers(url: str, **client: object) -> httpx.Response:
    async with httpx.AsyncClient(**client) as http:  # type: ignore[arg-type]
        for _ in range(100):
            try:
                return await http.get(url)
            except httpx.ConnectError:
                await asyncio.sleep(0.05)
    raise AssertionError(f"nothing answered on {url}")


@pytest.fixture
def tls_dir(tmp_path: Path) -> Path:
    chain = tls_chain(server_name="localhost")
    (tmp_path / "tls.crt").write_bytes(chain.server)
    (tmp_path / "tls.key").write_bytes(chain.server_key)
    (tmp_path / "ca.crt").write_bytes(chain.ca)
    return tmp_path


async def test_both_listeners_serve_one_application_started_once_and_stopped_last(
    tls_dir: Path,
) -> None:
    events: list[str] = []
    http_port, https_port = _free_port(), _free_port()
    running = asyncio.create_task(serve(_application(events, https_port, tls_dir), http_port))

    plain = await _until_answers(f"http://127.0.0.1:{http_port}/ready")
    trusting = ssl.create_default_context(cafile=str(tls_dir / "ca.crt"))
    secure = await _until_answers(f"https://localhost:{https_port}/ready", verify=trusting)

    assert plain.json() == secure.json() == {"ready": True}
    # SIGTERM is what Kubernetes sends; both listeners stop, then the application shuts down.
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(running, 10)
    assert events == ["startup", "request", "request", "shutdown"]


async def test_without_https_there_is_one_plain_listener(tls_dir: Path) -> None:
    events: list[str] = []
    http_port = _free_port()
    running = asyncio.create_task(serve(_application(events, None, tls_dir), http_port))

    assert (await _until_answers(f"http://127.0.0.1:{http_port}/ready")).status_code == 200
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(running, 10)
    assert events == ["startup", "request", "shutdown"]


def test_an_https_port_without_its_certificate_is_refused() -> None:
    with pytest.raises(ValueError, match="go together"):
        Settings(https_port=8443, https_certificate_file="/tls.crt")
