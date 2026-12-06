"""Console entry point for the hub service."""

import asyncio
import logging
import os
import signal
import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import uvicorn
from agent_hub_common import HubSettings
from agent_hub_common.config import log_level_from_env
from agent_hub_common.logging_setup import setup_hub_logging, uvicorn_log_config
from agent_hub_common.startup import stage
from agent_hub_common.stdio import escape_unencodable_output

from .app import create_app

logger = logging.getLogger(__name__)

# How long `robomate up` waits for the child hub to bind and run startup
# before it fails fast instead of hanging (#301). The parent already holds
# the checkout lock and has written hub.json, so a silent child would leave
# stale state that `down` must then report.
_START_TIMEOUT_S = 30.0


async def serve_http(
    settings: HubSettings,
    sockets: list[socket.socket],
    hub_info: Mapping[str, Any],
    on_started: Callable[[], None],
) -> None:
    """Serve the HTTP-only hub."""

    # Uvicorn's records reach the root logger's stderr and file handlers
    # (#652), so `robomate up`, which serves through this function too, cannot
    # drift from the `hub` entry point.
    log_config = uvicorn_log_config(settings.log_level)
    server: HubServer
    app = create_app(
        settings, hub_info=hub_info, shutdown=lambda: setattr(server, "should_exit", True)
    )
    stage("app created")
    server = HubServer(
        uvicorn.Config(
            app,
            host=settings.host,
            port=settings.port,
            log_config=log_config,
            access_log=False,
            timeout_graceful_shutdown=2,
            proxy_headers=False,
        )
    )
    # Wake every waiter on the hub's shared signals as shutdown starts, so each
    # ends inside the 2 s grace period instead of being cancelled after it and
    # logged as an ASGI error (#522, #764): the store's long-poll holds return
    # their normal timeout result, and the merge gate's poll sleep and forge
    # reads (plus submit's forge preflight) cancel and return their stopped
    # result. `create_app` builds the one `Signals` shared by all three.
    server.on_shutdown_start = app.state.store.begin_shutdown
    stage("server configured")
    serving = asyncio.create_task(server.serve(sockets=sockets))
    try:
        deadline = time.monotonic() + _START_TIMEOUT_S
        while not server.started:
            if serving.done():
                await serving
                raise RuntimeError("HTTP server stopped before startup")
            if time.monotonic() >= deadline:
                serving.cancel()
                await asyncio.gather(serving, return_exceptions=True)
                raise RuntimeError(
                    f"hub did not start serving within {_START_TIMEOUT_S:g} s; "
                    "check stderr, hub.json, the database, the guides directory, "
                    "and whether the port is already bound (#301)"
                )
            await asyncio.sleep(0.01)
        on_started()
        await serving
    finally:
        server.should_exit = True
        await asyncio.gather(serving, return_exceptions=True)


class HubServer(uvicorn.Server):
    """Handle signals while allowing application cleanup."""

    # Set by `serve_http` once the app (and its store) exist. Called before
    # uvicorn starts its graceful-shutdown wait (#522).
    on_shutdown_start: Callable[[], None] | None = None

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        if self.on_shutdown_start is not None:
            self.on_shutdown_start()
        await super().shutdown(sockets=sockets)

    async def on_tick(self, counter: int) -> bool:
        # Windows' Proactor can close a listener on an accept error (#690).
        # asyncio.Server.is_serving() still returns True after losing the socket.
        # Proactor shutdown can close it again safely. Selector loops keep the
        # listener open on accept errors and need a valid descriptor at shutdown.
        for listener in self.servers:
            if any(sock.fileno() == -1 for sock in listener.sockets or ()):
                message = "HTTP listening socket closed unexpectedly. Shutting down the hub."
                logger.error(message)
                raise RuntimeError(message)
        return await super().on_tick(counter)

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        if threading.current_thread() is not threading.main_thread():
            yield
            return

        def stop(signum: int, frame: object) -> None:
            if self.should_exit and signum == signal.SIGINT:
                self.force_exit = True
            self.should_exit = True

        previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            yield
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    async def main_loop(self) -> None:
        try:
            await super().main_loop()
        except BaseException:
            # Uvicorn does not run shutdown when its main loop raises.
            await self.shutdown()
            raise


def main() -> None:
    escape_unencodable_output()
    # A provisional stderr-only setup before `from_env`, which itself logs (a
    # relative XDG_STATE_HOME warning): that record must be formatted like
    # every other instead of falling through to logging.lastResort (#652
    # r1-3). The second call, with the resolved file, replaces these handlers.
    # The warning still cannot reach the file — it reports which state
    # directory to use, before any file path exists.
    setup_hub_logging(log_level_from_env(os.environ), None)
    settings = HubSettings.from_env()
    # One shared setup with `robomate up` (#652): the level and the persistent
    # log file come from the settings both entry points read.
    setup_hub_logging(settings.log_level, settings.log_file)
    with socket.socket(socket.AF_INET6 if ":" in settings.host else socket.AF_INET) as sock:
        sock.bind((settings.host, settings.port))
        sock.listen()
        asyncio.run(serve_http(settings, [sock], {"hub_id": uuid.uuid4().hex}, lambda: None))


if __name__ == "__main__":
    main()
