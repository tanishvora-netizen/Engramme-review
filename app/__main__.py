"""`python -m app`: the service.

The HTTP server listens from the first moment, so /v1/health can answer 503 while the backend
starts in this order: open the pool (retrying until Postgres accepts connections) -> create the
schema -> engine.recover() (queue the work a killed process left) -> start the dispatcher ->
ready. Until ready every route answers 503, which the harness retries.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import signal

import asyncpg
from aiohttp import web

from app.api import AppState, build_app
from app.config import Config, load_config
from app.db import create_pool, ensure_schema
from app.engine import Engine
from app.scheduler import Scheduler
from app.sidecar import SidecarClient
from app.store import Store

log = logging.getLogger("app")

# Pool connections beyond the engine's sidecar slots (each running job may hold one), for API
# requests: the harness keeps up to 32 in flight.
POOL_HEADROOM = 32
STARTUP_RETRY_S = 1.0


async def serve(config: Config, stop: asyncio.Event) -> None:
    """Serve until `stop` is set. If the dispatcher fails, sets `stop` and raises its error."""
    state = AppState()
    runner = web.AppRunner(build_app(state), access_log=None)
    await runner.setup()
    backend = None
    try:
        await web.TCPSite(runner, port=config.port).start()
        log.info("listening on port %d", config.port)
        backend = asyncio.create_task(_run_backend(config, state))
        backend.add_done_callback(lambda _: stop.set())  # it ends only by failing
        await stop.wait()
    finally:
        state.ready = False
        await runner.cleanup()  # finish the requests in flight before the pool closes
        if backend is not None:
            backend.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await backend  # raises the dispatcher's error, if that is why it ended


async def _run_backend(config: Config, state: AppState) -> None:
    """Start the backend, mark the service ready, then run the dispatcher until cancelled."""
    sidecar = SidecarClient(config.memkit_url)
    try:
        pool, engine = await _start(config, sidecar, state)
        try:
            dispatcher = asyncio.create_task(engine.run())
            state.ready = True
            log.info("ready")
            await dispatcher  # runs until cancelled; cancelling this cancels it too
        finally:
            await pool.close()
    finally:
        await sidecar.close()


async def _start(config: Config, sidecar: SidecarClient, state: AppState) -> tuple[asyncpg.Pool, Engine]:
    """The startup order, retried from the top until it completes. Postgres may come up late or
    restart meanwhile (a compose restart after kill -9); crashing would only restart-loop."""
    while True:
        pool = await create_pool(
            config.database_url, timeout_s=math.inf, max_size=config.max_inflight + POOL_HEADROOM
        )
        try:
            await ensure_schema(pool)
            store = Store(pool, config.policy)
            engine = Engine(store, sidecar, Scheduler(), config.max_inflight)
            await engine.recover()
        except BaseException as exc:
            pool.terminate()
            if not isinstance(exc, Exception):
                raise  # cancelled: the service is stopping
            log.exception("startup failed; retrying in %.0f s", STARTUP_RETRY_S)
            await asyncio.sleep(STARTUP_RETRY_S)
            continue
        state.store, state.engine = store, engine
        return pool, engine


async def _main(config: Config) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await serve(config, stop)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = load_config(os.environ)
    log.info("starting: %s", config.describe())
    asyncio.run(_main(config))


if __name__ == "__main__":
    main()
