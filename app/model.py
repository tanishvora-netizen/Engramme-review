"""Pure domain types and rules: no I/O, no database, no sidecar."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Literal

ItemKey = tuple[str, str, str]  # (user_id, source_id, item_id)

PERMANENT = "permanent"
RESTORES = "newer_version_restores"
MIN_FACTS = 3  # a topic gets a summary only with at least this many visible atomics

EVENT_KINDS = ("upsert", "delete")
MAX_VERSION = 2**63 - 1  # the largest Postgres BIGINT
ID_FIELDS = ("user_id", "source_id", "item_id")
# Even at 4 UTF-8 bytes a character, three IDs stay under Postgres's btree row limit (about 2,700 bytes).
MAX_ID_LENGTH = 200


@dataclass(frozen=True)
class Event:
    user_id: str
    source_id: str
    item_id: str
    version: int
    kind: Literal["upsert", "delete"]
    content: str | None

    @property
    def key(self) -> ItemKey:
        return (self.user_id, self.source_id, self.item_id)

    @classmethod
    def parse(cls, body: object) -> Event:
        """Validate a POST /v1/events body. Extra keys (e.g. occurred_at) are ignored."""
        if not isinstance(body, dict):
            raise ValueError("event body must be a JSON object")
        ids = []
        for field in ID_FIELDS:
            value = body.get(field)
            if not isinstance(value, str) or not value:
                raise ValueError(f"{field} must be a non-empty string")
            check_id(field, value)
            ids.append(value)
        version = body.get("version")
        # bool is a subclass of int, so check the exact type. Versions are stored as BIGINT.
        if type(version) is not int or not 0 < version <= MAX_VERSION:
            raise ValueError(f"version must be an integer from 1 to {MAX_VERSION}")
        kind = body.get("kind")
        if kind not in EVENT_KINDS:
            raise ValueError("kind must be 'upsert' or 'delete'")
        content = None
        if kind == "upsert":
            content = body.get("content")
            if not isinstance(content, str):
                raise ValueError("content must be a string for an upsert")
            check_storable("content", content)
        return cls(*ids, version=version, kind=kind, content=content)


def check_id(field: str, value: str) -> None:
    """Raise ValueError unless `value` is an ID as API.md defines them: letters, digits and '-', at
    most MAX_ID_LENGTH characters long. Unicode letters and digits count: API.md describes what the
    harness sends, and a 400 is final to it, so this rejects only what is clearly not an ID."""
    if not 0 < len(value) <= MAX_ID_LENGTH or not all(c.isalnum() or c == "-" for c in value):
        raise ValueError(f"{field} must be 1 to {MAX_ID_LENGTH} letters, digits or '-'")


def check_storable(field: str, value: str) -> None:
    """Raise ValueError if Postgres text cannot hold `value`: it has a NUL character, or a lone
    surrogate (which JSON can carry as an escape, but UTF-8 cannot encode)."""
    if "\x00" in value:
        raise ValueError(f"{field} must not contain NUL characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{field} must not contain lone surrogates") from None


@dataclass(frozen=True)
class Fact:
    fact_key: str
    topic: str
    text: str

    def to_dict(self) -> dict:
        return {"fact_key": self.fact_key, "topic": self.topic, "text": self.text}

    @classmethod
    def from_dict(cls, d: dict) -> Fact:
        return cls(fact_key=d["fact_key"], topic=d["topic"], text=d["text"])


@dataclass(frozen=True)
class ItemState:
    version: int  # newest accepted version (0 for a forget of an item never seen)
    forgotten_version: int | None  # user-delete tombstone; None = not forgotten


class Action(Enum):
    IGNORE = "ignore"  # duplicate, stale, or blocked by a tombstone
    APPLY = "apply"
    RESTORE = "restore"  # apply and clear the tombstone


def decide_event(current: ItemState | None, version: int, policy: str) -> Action:
    """What to do with an event at `version` for an item in state `current`.

    Mirrors harness_lib.reference.Reference.apply_event.
    """
    if current is None:
        return Action.APPLY
    if version <= current.version:
        return Action.IGNORE
    if current.forgotten_version is not None:
        if policy == PERMANENT or version <= current.forgotten_version:
            return Action.IGNORE
        return Action.RESTORE
    return Action.APPLY


def _by_key(facts: Iterable[Fact]) -> dict[str, Fact]:
    out: dict[str, Fact] = {}
    for fact in facts:
        out.setdefault(fact.fact_key, fact)
    return out


def diff_facts(old: Sequence[Fact], new: Sequence[Fact]) -> tuple[list[Fact], list[Fact]]:
    """(removed, added) by fact_key. Facts present in both are untouched."""
    old_by_key, new_by_key = _by_key(old), _by_key(new)
    removed = [f for k, f in old_by_key.items() if k not in new_by_key]
    added = [f for k, f in new_by_key.items() if k not in old_by_key]
    return removed, added


def _hash20(user_id: str, part: str) -> str:
    return hashlib.sha256(f"{user_id}\x00{part}".encode()).hexdigest()[:20]


def atomic_id(user_id: str, fact_key: str) -> str:
    return "mem_a_" + _hash20(user_id, fact_key)


def summary_id(user_id: str, topic: str) -> str:
    return "mem_s_" + _hash20(user_id, topic)


@dataclass(frozen=True)
class Memory:
    id: str
    kind: Literal["atomic", "summary"]
    topic: str
    text: str
    fact_key: str | None  # atomics only
    items: tuple[tuple[str, str], ...]  # live (source_id, item_id) backers
    members: tuple[str, ...]  # summaries only: atomic memory IDs
    embedding: tuple[float, ...]

    def to_json(self, score: float | None = None) -> dict:
        """The API.md memory object."""
        out: dict = {"id": self.id, "kind": self.kind, "topic": self.topic, "text": self.text}
        if self.kind == "atomic":
            out["fact_key"] = self.fact_key
        out["lineage"] = {
            "items": [{"source_id": s, "item_id": i} for s, i in self.items],
            "memories": list(self.members),
        }
        if score is not None:
            out["score"] = score
        return out
