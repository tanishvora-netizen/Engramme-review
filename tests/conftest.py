import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.request

import asyncpg
import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.api import AppState, build_app
from app.db import create_pool, ensure_schema
from app.engine import Engine
from app.model import PERMANENT, RESTORES
from app.scheduler import Scheduler
from app.sidecar import SidecarClient
from app.store import Store
from memkit.sidecar import DEFAULT_CONFIG
from tests.helpers import TEST_DATABASE_URL, admin_config, running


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


@pytest.fixture(scope="session")
def _sidecar_process():
    """One `python -m memkit.sidecar` subprocess for the whole session, on a free port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [sys.executable, "-m", "memkit.sidecar"],
        env={**os.environ, "MEMKIT_PORT": str(port)},
        stdout=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                with urllib.request.urlopen(f"{url}/v1/health", timeout=1) as r:
                    if r.status == 200:
                        break
            except OSError:
                pass
            if proc.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("memkit sidecar did not become healthy")
            time.sleep(0.05)
        yield url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


@pytest.fixture
async def sidecar_url(_sidecar_process):
    """The session sidecar's URL, with config reset to the defaults before the test."""
    await admin_config(_sidecar_process, **DEFAULT_CONFIG)
    return _sidecar_process


@pytest.fixture
async def engine(store, sidecar_url):
    """An Engine on the test store and sidecar, its dispatcher running as a task until teardown."""
    sidecar = SidecarClient(sidecar_url)
    try:
        async with running(Engine(store, sidecar, Scheduler())) as engine:
            yield engine
    finally:
        await sidecar.close()


@pytest.fixture
async def client(store, engine):
    """An HTTP test client on the API, wired to the test store and the running engine, ready for traffic."""
    async with TestClient(TestServer(build_app(AppState(store, engine, ready=True)))) as c:
        yield c


@pytest.fixture
async def unready_client():
    """An HTTP test client on the API as it is before startup finishes: no store, no engine, not ready."""
    async with TestClient(TestServer(build_app(AppState()))) as c:
        yield c
