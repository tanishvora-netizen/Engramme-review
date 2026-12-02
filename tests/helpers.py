"""Shared test helpers (R4: every test module imports from here, not from conftest)."""

from __future__ import annotations

from memkit import core

from app.model import Event, Fact, ItemKey, Memory

# Topic project:atlas and four of its facts.
ATLAS = "project:atlas"
A = "Ana is leading the Atlas project."
B = "Ben joined the Atlas project."
C = "The Atlas project deadline is March 3."
D = "The Atlas project budget is 500 dollars."


def facts(*texts: str) -> list[Fact]:
    out = []
    for text in texts:
        match = core.match_fact(text)
        assert match is not None, f"not a fact sentence: {text!r}"
        out.append(Fact(core.fact_key_for(text), match.topic, text))
    return out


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


def texts(memories: list[Memory]) -> set[str]:
    return {m.text for m in memories}


def summaries(memories: list[Memory]) -> list[Memory]:
    return [m for m in memories if m.kind == "summary"]
