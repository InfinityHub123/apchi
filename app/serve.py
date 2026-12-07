"""Apchi's entrypoint: HTTP, and HTTPS beside it when it is configured, in one process.

One process because an Apply is in-process state -- the runner holds the task and the
Candidate lock -- so a second process would run a second pipeline against the same Cluster
(§22). Two listeners because each is reached by something different: HTTP by the probes and
whatever runs in the namespace, HTTPS by a router that passes TLS through or re-encrypts it.

The application starts once, before either listener takes a request, and shuts down once,
after both have finished theirs. Neither listener runs it: two would run it twice, and one
would close MongoDB while the other was still serving.
"""

import asyncio
import contextlib
import signal
from collections.abc import Iterator

import uvicorn
from fastapi import FastAPI

#: What the image has always listened on, and what the chart's probes and Service reach.
HTTP_PORT = 8000


class _Listener(uvicorn.Server):
    """A uvicorn server that leaves signals to `serve`.

    uvicorn installs its own handlers and, once it has stopped, raises the signal again to
    end the process -- which would end it before the application's shutdown, run after both
    listeners stop, had happened.
    """

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def _listener(
    app: FastAPI, port: int, certificate_file: str | None = None, key_file: str | None = None
) -> _Listener:
    # log_config=None keeps the logging Apchi configured as it was created: uvicorn's default
    # would put its own handlers back, past the redaction filter.
    return _Listener(
        uvicorn.Config(
            app,
            host="0.0.0.0",
            port=port,
            lifespan="off",
            log_config=None,
            ssl_certfile=certificate_file,
            ssl_keyfile=key_file,
        )
    )


async def serve(app: FastAPI, http_port: int = HTTP_PORT) -> None:
    settings = app.state.settings
    listeners = [_listener(app, http_port)]
    if settings.https_port is not None:
        listeners.append(
            _listener(
                app,
                settings.https_port,
                settings.https_certificate_file,
                settings.https_key_file,
            )
        )

    def stop() -> None:
        for listener in listeners:
            listener.should_exit = True

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop)
    async with app.router.lifespan_context(app):
        await asyncio.gather(*(listener.serve() for listener in listeners))


if __name__ == "__main__":
    from app.main import app

    asyncio.run(serve(app))
