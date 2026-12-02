"""`python -m app`: the service."""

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
        backend.add_done_callback(lambda _: stop.set())
        await stop.wait()
    finally:
        state.ready = False
        # Before the backend closes the pool, because the handlers still in flight use it.
        await runner.cleanup()
        if backend is not None:
            backend.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await backend


async def _run_backend(config: Config, state: AppState) -> None:
    sidecar = SidecarClient(config.memkit_url, config.max_inflight)
    try:
        pool, store, engine = await _start(config, sidecar)
        state.store, state.engine = store, engine
        try:
            dispatcher = asyncio.create_task(engine.run())
            state.ready = True
            log.info("ready")
            await dispatcher
        finally:
            await pool.close()
    finally:
        await sidecar.close()


async def _start(config: Config, sidecar: SidecarClient) -> tuple[asyncpg.Pool, Store, Engine]:
    while True:
        pool = await create_pool(
            config.database_url, timeout_s=math.inf, max_size=config.max_inflight + POOL_HEADROOM
        )
        try:
            await ensure_schema(pool)
            store = Store(pool, config.policy)
            engine = Engine(store, sidecar, Scheduler(), config.max_inflight)
            await engine.recover()
        except Exception:
            pool.terminate()
            log.exception("startup failed; retrying in %.0f s", STARTUP_RETRY_S)
            await asyncio.sleep(STARTUP_RETRY_S)
            continue
        except BaseException:
            pool.terminate()
            raise
        return pool, store, engine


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
