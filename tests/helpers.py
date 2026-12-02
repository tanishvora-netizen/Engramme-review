"""Shared test helpers (R4: every test module imports from here, not from conftest)."""

from __future__ import annotations

import aiohttp
from memkit import core

from app.model import Event, Fact, ItemKey, Memory
from app.store import TopicState

# Topic project:atlas and four of its facts.
ATLAS = "project:atlas"
A = "Ana is leading the Atlas project."
B = "Ben joined the Atlas project."
C = "The Atlas project deadline is March 3."
D = "The Atlas project budget is 500 dollars."
SUMMARY = "Project Atlas: ..."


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
