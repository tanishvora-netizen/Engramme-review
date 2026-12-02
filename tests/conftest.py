import os
import subprocess
import sys
import time
import urllib.request

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.api import AppState, build_app
from app.db import create_pool, ensure_schema
from app.engine import Engine
from app.model import PERMANENT, RESTORES
from app.scheduler import Scheduler
from app.store import Store
from memkit.sidecar import DEFAULT_CONFIG
from tests.helpers import TEST_DATABASE_URL, admin_config, free_port, fresh_schema, running, sidecar_client


@pytest.fixture
async def pg():
    async with fresh_schema() as (schema, _):
        pool = await create_pool(TEST_DATABASE_URL, timeout_s=10, server_settings={"search_path": schema})
        try:
            await ensure_schema(pool)
            yield pool
        finally:
            await pool.close()


@pytest.fixture
def store(pg):
    return Store(pg, PERMANENT)


@pytest.fixture
def restoring_store(pg):
    return Store(pg, RESTORES)


@pytest.fixture(scope="session")
def _sidecar_process():
    port = free_port()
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
    await admin_config(_sidecar_process, **DEFAULT_CONFIG)
    return _sidecar_process


@pytest.fixture
async def engine(store, sidecar_url):
    async with sidecar_client(sidecar_url) as sidecar, running(Engine(store, sidecar, Scheduler())) as engine:
        yield engine


@pytest.fixture
async def client(store, engine):
    async with TestClient(TestServer(build_app(AppState(store, engine, ready=True)))) as c:
        yield c


@pytest.fixture
async def unready_client():
    async with TestClient(TestServer(build_app(AppState()))) as c:
        yield c
