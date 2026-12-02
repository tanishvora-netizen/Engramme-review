import os
import secrets

import asyncpg
import pytest

from app.db import create_pool, ensure_schema
from app.model import PERMANENT, RESTORES
from app.store import Store

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "postgres://postgres:test@localhost:5433/postgres")


@pytest.fixture
async def pg():
    """A pool on a fresh schema t_<hex>, dropped after the test. Start the DB with scripts/test-db.sh."""
    schema = "t_" + secrets.token_hex(8)
    admin = await asyncpg.connect(TEST_DATABASE_URL)
    await admin.execute(f"CREATE SCHEMA {schema}")
    try:
        pool = await create_pool(TEST_DATABASE_URL, timeout_s=10, server_settings={"search_path": schema})
        try:
            await ensure_schema(pool)
            yield pool
        finally:
            await pool.close()
    finally:
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()


@pytest.fixture
def store(pg):
    return Store(pg, PERMANENT)


@pytest.fixture
def restoring_store(pg):
    return Store(pg, RESTORES)
