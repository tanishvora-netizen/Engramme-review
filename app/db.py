"""Connection pool and schema setup."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

import asyncpg

log = logging.getLogger(__name__)

SCHEMA_SQL = (Path(__file__).parent / "schema.sql").read_text()
RETRY_INTERVAL_S = 0.5


async def create_pool(dsn: str, *, timeout_s: float = 120.0, **kwargs) -> asyncpg.Pool:
    """Open a pool, retrying every 0.5 s until Postgres accepts connections or timeout_s passes.

    The app can start before Postgres is ready (compose restart after kill -9), so any
    connection error is retried; the last one is raised once the time is up.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            return await asyncpg.create_pool(dsn, **kwargs)
        except Exception as exc:
            if time.monotonic() >= deadline:
                raise
            log.warning("database not ready (%s: %s); retrying", type(exc).__name__, exc)
            await asyncio.sleep(RETRY_INTERVAL_S)


async def ensure_schema(pool: asyncpg.Pool) -> None:
    """Create any missing tables and indexes. Safe to run on every start."""
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(SCHEMA_SQL)
