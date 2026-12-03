from __future__ import annotations

import asyncio
import contextlib
import os
import random
import secrets
import socket

import aiohttp
import asyncpg
from harness_lib.checks import compare_user
from harness_lib.reference import expected_state
from harness_lib.workload import SOURCES, Workload
from memkit import core

from app.model import Event, Fact, ItemKey, Memory
from app.sidecar import SidecarClient
from app.store import TopicState

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "postgres://postgres:test@localhost:5433/postgres")

ATLAS = "project:atlas"
A = "Ana is leading the Atlas project."
B = "Ben joined the Atlas project."
C = "The Atlas project deadline is March 3."
D = "The Atlas project budget is 500 dollars."
SUMMARY = "Project Atlas: ..."

WIDE_ID = "".join(random.Random(38).choices([chr(c) for c in range(0x1D400, 0x1D800) if chr(c).isalnum()], k=200))
VALID_IDS = ["u1", "gmail", "item-17", "basic-123456-ab12-u0", "-", "AZaz09", "u-\u00e9", "u\u4e2d", "u\u0661",
             "u_1", "u.1", "u 1", "u\t1", "u1\n", "u\u00a0", "u/1", "u:1", "u@1", "u+1", "u%41", "u?1", "u#1",
             "u\U0001f600", "x" * 200, "\U0001f600" * 200, WIDE_ID]
INVALID_IDS = ["", "u\x00", "\x00", "\ud800", "u\udfff", "x" * 201, "\U0001f600" * 201]


def facts(*texts: str) -> list[Fact]:
    out = []
    for text in texts:
        match = core.match_fact(text)
        assert match is not None, f"not a fact sentence: {text!r}"
        out.append(Fact(core.fact_key_for(text), match.topic, text))
    return out


def key_of(text: str) -> str:
    return facts(text)[0].fact_key


def ev(key: ItemKey, version: int, kind: str = "upsert", content: str | None = None) -> Event:
    return Event(*key, version, kind, content)


async def seed(store, key: ItemKey, *texts: str, version: int = 1):
    await store.ingest(ev(key, version, content=" ".join(texts)))
    return await store.commit_extraction(key, version, facts(*texts))


def keys(st) -> tuple[str, ...]:
    return tuple(f.fact_key for f in st.facts)


async def summarize(store, user_id: str = "u1", text: str = SUMMARY) -> TopicState:
    st = await store.load_topic(user_id, ATLAS)
    assert await store.commit_topic(user_id, ATLAS, st.gen, keys(st), text)
    return st


def texts(memories: list[Memory]) -> set[str]:
    return {m.text for m in memories}


def summaries(memories: list[Memory]) -> list[Memory]:
    return [m for m in memories if m.kind == "summary"]


async def _admin(method: str, url: str, body: dict | None = None) -> dict:
    async with aiohttp.ClientSession() as s, s.request(method, url, json=body) as r:
        assert r.status == 200, await r.text()
        return await r.json()


async def admin_config(url: str, **changes) -> dict:
    return await _admin("POST", f"{url}/admin/config", changes)


async def admin_stats(url: str) -> dict:
    return await _admin("GET", f"{url}/admin/stats")


async def admin_reset_stats(url: str) -> dict:
    return await _admin("POST", f"{url}/admin/stats/reset", {})


def problems(user_id: str, live_items: dict[ItemKey, str], memories: list[Memory]) -> list[str]:
    return compare_user(user_id, expected_state(live_items), [m.to_json() for m in memories])


def make_items(seed: int, users: int, per_user: int) -> dict[ItemKey, str]:
    w = Workload(random.Random(seed), f"t{seed}")
    items: dict[ItemKey, str] = {}
    for n in range(users):
        user_id = w.user_id(n)
        pool = w.fact_pool(3, 5)
        for _ in range(per_user):
            items[w.new_item_key(user_id, w.rng.choice(SOURCES))] = w.content(w.pick_facts(pool))
    return items


def live(items: dict[ItemKey, str], user_id: str) -> dict[ItemKey, str]:
    return {k: v for k, v in items.items() if k[0] == user_id}


@contextlib.asynccontextmanager
async def running(engine):
    task = asyncio.create_task(engine.run())
    try:
        yield engine
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@contextlib.asynccontextmanager
async def sidecar_client(url: str, **kwargs):
    client = SidecarClient(url, **kwargs)
    try:
        yield client
    finally:
        await client.close()


@contextlib.asynccontextmanager
async def fresh_schema():
    schema = "t_" + secrets.token_hex(8)
    admin = await asyncpg.connect(TEST_DATABASE_URL)
    await admin.execute(f"CREATE SCHEMA {schema}")
    try:
        yield schema, admin
    finally:
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
