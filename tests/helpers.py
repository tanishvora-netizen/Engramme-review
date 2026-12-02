"""Shared test helpers (R4: every test module imports from here, not from conftest)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import random

import aiohttp
from harness_lib.checks import compare_user
from harness_lib.reference import expected_state
from harness_lib.workload import SOURCES, Workload
from memkit import core

from app.model import Event, Fact, ItemKey, Memory
from app.store import TopicState

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "postgres://postgres:test@localhost:5433/postgres")

# Topic project:atlas and four of its facts.
ATLAS = "project:atlas"
A = "Ana is leading the Atlas project."
B = "Ben joined the Atlas project."
C = "The Atlas project deadline is March 3."
D = "The Atlas project budget is 500 dollars."
SUMMARY = "Project Atlas: ..."

# R21, R38: API.md's IDs are letters, digits and '-', Unicode ones included. The service also caps
# them at 200 characters. WIDE_ID is 200 letters of 4 UTF-8 bytes each, the most bytes an ID can take
# (mathematical alphanumerics: glibc collates them fast, unlike CJK Extension B).
WIDE_ID = "".join(random.Random(38).choices([chr(c) for c in range(0x1D400, 0x1D800) if chr(c).isalnum()], k=200))
VALID_IDS = ["u1", "gmail", "item-17", "basic-123456-ab12-u0", "-", "AZaz09", "u-\u00e9", "u\u4e2d", "u\u0661",
             "x" * 200, WIDE_ID]
INVALID_IDS = [  # one per character class outside the grammar, then one past the cap
    "", "u_1", "u.1", "u 1", "u\t1", "u1\n", "u\u00a0", "u/1", "u:1", "u@1", "u+1", "u%41", "u\U0001f600",
    "u\x00", "\ud800", "x" * 201,
]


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
    user_id, source_id, item_id = key
    return Event(user_id, source_id, item_id, version, kind, content)


async def seed(store, key: ItemKey, *texts: str, version: int = 1):
    """Ingest the joined texts, then commit their extraction."""
    await store.ingest(ev(key, version, content=" ".join(texts)))
    return await store.commit_extraction(key, version, facts(*texts))


def keys(st) -> tuple[str, ...]:
    """The fact keys of a TopicState (Task 3), in its order."""
    return tuple(f.fact_key for f in st.facts)


async def summarize(store, user_id: str = "u1", text: str = SUMMARY) -> TopicState:
    """One consolidation commit for topic ATLAS as it is now. Returns the state it was built from."""
    st = await store.load_topic(user_id, ATLAS)
    assert await store.commit_topic(user_id, ATLAS, st.gen, keys(st), text)
    return st


def texts(memories: list[Memory]) -> set[str]:
    return {m.text for m in memories}


def summaries(memories: list[Memory]) -> list[Memory]:
    return [m for m in memories if m.kind == "summary"]


async def admin_config(url: str, **changes) -> dict:
    """POST /admin/config on the test sidecar. Tests only: the app never calls /admin/*."""
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{url}/admin/config", json=changes) as r:
            assert r.status == 200, await r.text()
            return await r.json()


async def admin_stats(url: str) -> dict:
    """GET /admin/stats on the test sidecar."""
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{url}/admin/stats") as r:
            assert r.status == 200, await r.text()
            return await r.json()


async def admin_reset_stats(url: str) -> dict:
    """POST /admin/stats/reset on the test sidecar. The sidecar_url fixture resets config, not stats."""
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{url}/admin/stats/reset", json={}) as r:
            assert r.status == 200, await r.text()
            return await r.json()


# --- the oracle: the harness's reference model ---------------------------------------------------


def problems(user_id: str, live_items: dict[ItemKey, str], memories: list[Memory]) -> list[str]:
    """What the harness would report for this user: [] when the memories match the reference."""
    return compare_user(user_id, expected_state(live_items), [m.to_json() for m in memories])


def make_items(seed: int, users: int, per_user: int) -> dict[ItemKey, str]:
    """Item contents the way the harness writes them: per user, a pool of 3 topics with 5 facts each,
    and items stating 1 to 4 of those facts among noise sentences."""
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
    """Run the engine's dispatcher as a task for the duration of the block."""
    task = asyncio.create_task(engine.run())
    try:
        yield engine
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
