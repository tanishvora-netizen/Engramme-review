"""Every SQL transaction and read. The only module that talks to Postgres.

Locking (spec, Concurrency model): a plain upsert locks only its item row. Anything that
changes memories takes the user's advisory lock first, then the item row FOR UPDATE, so
memory changes serialize per user and the lock order is the same everywhere.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

import asyncpg
from memkit.core import embed

from app.model import (
    MIN_FACTS,
    Action,
    Event,
    Fact,
    ItemKey,
    ItemState,
    Memory,
    atomic_id,
    decide_event,
    diff_facts,
    summary_id,
)


@dataclass(frozen=True)
class IngestResult:
    pending: bool  # the item now waits for extraction
    dirty_topics: frozenset[str]


@dataclass(frozen=True)
class ExtractionCommit:
    applied: bool
    still_pending: bool  # discarded as stale while the item still needs extraction: re-queue it
    dirty_topics: frozenset[str]


@dataclass(frozen=True)
class TopicState:
    facts: tuple[Fact, ...]  # the topic's visible atomics, sorted by fact_key
    summary_keys: tuple[str, ...] | None  # member_keys of the stored summary; None if there is none
    gen: int  # the dirty row's gen; 0 if the topic is not dirty


_ITEM = "user_id = $1 AND source_id = $2 AND item_id = $3"
_PENDING = "kind = 'upsert' AND forgotten_version IS NULL AND derived_version < version"

_INSERT_ITEM = """
INSERT INTO items (user_id, source_id, item_id, version, kind, content, derived_version)
VALUES ($1, $2, $3, $4, $5, $6, $7)
ON CONFLICT (user_id, source_id, item_id) DO NOTHING
RETURNING true
"""

# The tombstone a user forget leaves for an item never seen: version 0, nothing applied, and
# forgotten at 0, the version the reference records. kind is 'delete' because it has no content.
_INSERT_TOMBSTONE = """
INSERT INTO items (user_id, source_id, item_id, version, kind, content, forgotten_version, derived_version)
VALUES ($1, $2, $3, 0, 'delete', NULL, 0, 0)
ON CONFLICT (user_id, source_id, item_id) DO NOTHING
RETURNING true
"""


# Visibility (spec, "Visibility (the read rule)"). Each read below is one statement built from
# these pieces, so it sees one snapshot.

# Live backers of user $1: a backer is live unless its source is disconnected. A missing
# sources row reads as connected.
_LIVE = """
live AS (
    SELECT b.fact_key, b.source_id, b.item_id
    FROM backers b
    LEFT JOIN sources s ON s.user_id = b.user_id AND s.source_id = b.source_id
    WHERE b.user_id = $1 AND s.connected IS NOT FALSE
)"""

# Visible atomics of user $1, each with its live backers: an atomic is visible if it has one.
_VISIBLE = """
visible AS (
    SELECT a.id, a.topic, a.text, a.fact_key, a.embedding,
           array_agg(l.source_id ORDER BY l.source_id, l.item_id) AS item_sources,
           array_agg(l.item_id ORDER BY l.source_id, l.item_id) AS item_ids
    FROM atomics a
    JOIN live l ON l.fact_key = a.fact_key
    WHERE a.user_id = $1
    GROUP BY a.user_id, a.fact_key
)"""

_ATOMICS = """
SELECT 'atomic' AS kind, v.id, v.topic, v.text, v.fact_key, v.embedding, v.item_sources, v.item_ids,
       '{}'::text[] AS members
FROM visible v"""

# A summary is visible if every one of its member_keys is a visible atomic. Its members are
# those atomics, and its items are the union of their live backers.
_SUMMARIES = """
SELECT 'summary' AS kind, s.id, s.topic, s.text, NULL AS fact_key, s.embedding, u.item_sources, u.item_ids,
       ARRAY(SELECT v.id FROM visible v WHERE v.fact_key = ANY(s.member_keys) ORDER BY v.id) AS members
FROM summaries s
CROSS JOIN LATERAL (
    SELECT array_agg(b.source_id ORDER BY b.source_id, b.item_id) AS item_sources,
           array_agg(b.item_id ORDER BY b.source_id, b.item_id) AS item_ids
    FROM (SELECT DISTINCT l.source_id, l.item_id FROM live l WHERE l.fact_key = ANY(s.member_keys)) b
) u
WHERE s.user_id = $1 AND s.member_keys <@ ARRAY(SELECT v.fact_key FROM visible v)"""

_WITH_VISIBLE = f"WITH {_LIVE}, {_VISIBLE}"
_VISIBLE_MEMORIES = f"{_WITH_VISIBLE} {_ATOMICS} UNION ALL {_SUMMARIES} ORDER BY id"
_ONE_MEMORY = {  # by ID prefix
    "mem_a_": f"{_WITH_VISIBLE} {_ATOMICS} WHERE v.id = $2",
    "mem_s_": f"{_WITH_VISIBLE} {_SUMMARIES} AND s.id = $2",
}

# Topic $2 of user $1 for consolidation: its visible atomics, its summary's member_keys and
# its dirty gen.
_LOAD_TOPIC = f"""
WITH {_LIVE}
SELECT coalesce(jsonb_agg(jsonb_build_object('fact_key', a.fact_key, 'topic', a.topic, 'text', a.text)), '[]')
           AS facts,
       (SELECT member_keys FROM summaries WHERE user_id = $1 AND topic = $2) AS summary_keys,
       coalesce((SELECT gen FROM dirty_topics WHERE user_id = $1 AND topic = $2), 0) AS gen
FROM atomics a
WHERE a.user_id = $1 AND a.topic = $2 AND EXISTS (SELECT 1 FROM live l WHERE l.fact_key = a.fact_key)
"""


def _memory(row: asyncpg.Record) -> Memory:
    return Memory(
        id=row["id"],
        kind=row["kind"],
        topic=row["topic"],
        text=row["text"],
        fact_key=row["fact_key"],
        items=tuple(zip(row["item_sources"], row["item_ids"])),
        members=tuple(row["members"]),
        embedding=tuple(row["embedding"]),
    )


async def _load_topic(conn: asyncpg.Connection | asyncpg.Pool, user_id: str, topic: str) -> TopicState:
    row = await conn.fetchrow(_LOAD_TOPIC, user_id, topic)
    summary_keys = row["summary_keys"]
    return TopicState(
        facts=tuple(sorted(_load_facts(row["facts"]), key=lambda f: f.fact_key)),
        summary_keys=None if summary_keys is None else tuple(summary_keys),
        gen=row["gen"],
    )


def _dump_facts(facts: Iterable[Fact]) -> str:
    return json.dumps([f.to_dict() for f in facts])


def _load_facts(raw: str) -> list[Fact]:
    return [Fact.from_dict(d) for d in json.loads(raw)]


async def _lock_user(conn: asyncpg.Connection, user_id: str) -> None:
    """Serialize every memory change of one user. Released at commit or rollback."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", user_id)


async def _ensure_source(conn: asyncpg.Connection, user_id: str, source_id: str) -> None:
    """Record the source as connected if it is new. Never overwrites an earlier disconnect."""
    await conn.execute(
        "INSERT INTO sources (user_id, source_id, connected) VALUES ($1, $2, true) ON CONFLICT DO NOTHING",
        user_id, source_id,
    )


class Store:
    def __init__(self, pool: asyncpg.Pool, policy: str):
        self.pool = pool
        self.policy = policy

    # --- writes ---------------------------------------------------------------------------------

    async def ingest(self, event: Event) -> IngestResult:
        """POST /v1/events in one transaction. An upsert only stores the content (the item is
        then pending); a delete removes the item's facts now."""
        user_id, source_id, item_id = key = event.key
        is_delete = event.kind == "delete"
        async with self.pool.acquire() as conn, conn.transaction():
            if is_delete:
                await _lock_user(conn, user_id)  # it changes memories: user lock before the item row
            # A delete of an unknown item has no facts to remove; it is applied (derived) at once.
            inserted = await conn.fetchval(
                _INSERT_ITEM, *key, event.version, event.kind, event.content, event.version if is_delete else 0
            )
            if inserted:
                await _ensure_source(conn, user_id, source_id)
                return IngestResult(pending=not is_delete, dirty_topics=frozenset())

            # The row exists (item rows are never deleted). Lock it and check the version.
            row = await conn.fetchrow(
                f"SELECT version, forgotten_version, facts FROM items WHERE {_ITEM} FOR UPDATE", *key
            )
            action = decide_event(ItemState(row["version"], row["forgotten_version"]), event.version, self.policy)
            if action is Action.IGNORE:
                return IngestResult(pending=False, dirty_topics=frozenset())
            # APPLY, or RESTORE (clear the tombstone). A forgotten item has no applied facts left,
            # so restoring it changes no memory by itself.
            await _ensure_source(conn, user_id, source_id)
            if not is_delete:
                # The applied facts stay until this version is extracted (edits converge eventually).
                await conn.execute(
                    f"UPDATE items SET version = $4, kind = 'upsert', content = $5, forgotten_version = NULL"
                    f" WHERE {_ITEM}",
                    *key, event.version, event.content,
                )
                return IngestResult(pending=True, dirty_topics=frozenset())
            dirty = await self._apply_facts(conn, user_id, source_id, item_id, _load_facts(row["facts"]), [])
            await conn.execute(
                f"UPDATE items SET version = $4, kind = 'delete', content = NULL, forgotten_version = NULL,"
                f" derived_version = $4, facts = '[]' WHERE {_ITEM}",
                *key, event.version,
            )
            return IngestResult(pending=False, dirty_topics=frozenset(dirty))

    async def forget_item(self, key: ItemKey) -> frozenset[str]:
        """DELETE /v1/users/{u}/items/{s}/{i} (user forget) in one transaction. Returns the dirty topics.

        The item's applied facts are removed now (its backers, any atomic left with none, and
        any summary built from such an atomic), so reads are clean once this commits. The row
        stays as a tombstone with content and facts cleared. Idempotent.
        """
        user_id, source_id, item_id = key
        async with self.pool.acquire() as conn, conn.transaction():
            await _lock_user(conn, user_id)
            # An item never seen gets a tombstone, so later events for it are judged by the
            # redelete policy like those of any forgotten item.
            if await conn.fetchval(_INSERT_TOMBSTONE, *key):
                return frozenset()
            # Lock the row: a concurrent edit commits either before this reads the row (then
            # forgotten_version = version below covers the edit's version) or after this commits
            # (then it finds the tombstone).
            row = await conn.fetchrow(f"SELECT facts FROM items WHERE {_ITEM} FOR UPDATE", *key)
            dirty = await self._apply_facts(conn, user_id, source_id, item_id, _load_facts(row["facts"]), [])
            await conn.execute(
                f"UPDATE items SET forgotten_version = version, content = NULL, facts = '[]' WHERE {_ITEM}", *key
            )
            return frozenset(dirty)

    async def set_connected(self, user_id: str, source_id: str, connected: bool) -> frozenset[str]:
        """Disconnect or connect a source in one transaction. Returns the dirty topics.

        Item rows and their facts are kept: the read rule hides or shows the source's backers
        the moment this commits. Every topic with a backer in the source may change its visible
        fact set, so it is marked dirty. Never locks item rows: ingest locks an item row and then
        the sources row, so taking them in the other order here could deadlock.
        """
        async with self.pool.acquire() as conn, conn.transaction():
            await _lock_user(conn, user_id)  # marking topics dirty needs it
            # An upsert, so a disconnect before the source's first event sticks (ingest never
            # overwrites this row).
            await conn.execute(
                "INSERT INTO sources (user_id, source_id, connected) VALUES ($1, $2, $3)"
                " ON CONFLICT (user_id, source_id) DO UPDATE SET connected = excluded.connected",
                user_id, source_id, connected,
            )
            rows = await conn.fetch(
                "SELECT DISTINCT a.topic FROM backers b"
                " JOIN atomics a ON a.user_id = b.user_id AND a.fact_key = b.fact_key"
                " WHERE b.user_id = $1 AND b.source_id = $2",
                user_id, source_id,
            )
            dirty = frozenset(r["topic"] for r in rows)
            if dirty:
                await self._mark_dirty(conn, user_id, dirty)
            return dirty

    async def commit_extraction(self, key: ItemKey, version: int, facts: Sequence[Fact]) -> ExtractionCommit:
        """Apply an extraction of `version` only if the item is still pending at that version;
        otherwise discard it as stale."""
        user_id, source_id, item_id = key
        async with self.pool.acquire() as conn, conn.transaction():
            await _lock_user(conn, user_id)
            row = await conn.fetchrow(
                f"SELECT version, facts, {_PENDING} AS pending FROM items WHERE {_ITEM} FOR UPDATE", *key
            )
            if row is None:
                return ExtractionCommit(applied=False, still_pending=False, dirty_topics=frozenset())
            if not row["pending"] or row["version"] != version:
                return ExtractionCommit(applied=False, still_pending=row["pending"], dirty_topics=frozenset())
            dirty = await self._apply_facts(conn, user_id, source_id, item_id, _load_facts(row["facts"]), facts)
            await conn.execute(
                f"UPDATE items SET derived_version = $4, facts = $5::jsonb WHERE {_ITEM}",
                *key, version, _dump_facts(facts),
            )
            return ExtractionCommit(applied=True, still_pending=False, dirty_topics=frozenset(dirty))

    async def commit_topic(
        self, user_id: str, topic: str, gen: int, keys: tuple[str, ...], summary_text: str | None
    ) -> bool:
        """Spec, consolidation step 4: apply a consolidation built from the fact keys `keys` only
        if they are still exactly the topic's visible facts; otherwise discard it (False).

        Below MIN_FACTS the summary is deleted. A None `summary_text` keeps the stored summary,
        for when the fact set already matches it; if the stored summary was not built from
        exactly `keys`, there is nothing right to keep, so nothing is committed (False). The
        dirty row is cleared only if no mark came after the one with `gen`, so a newer change
        still gets its own consolidation.
        """
        async with self.pool.acquire() as conn, conn.transaction():
            await _lock_user(conn, user_id)
            current = await _load_topic(conn, user_id, topic)
            member_keys = sorted(keys)
            if [f.fact_key for f in current.facts] != member_keys:
                return False
            if len(member_keys) < MIN_FACTS:
                await conn.execute("DELETE FROM summaries WHERE user_id = $1 AND topic = $2", user_id, topic)
            elif summary_text is None:
                if current.summary_keys != tuple(member_keys):
                    return False
            else:
                await conn.execute(
                    """
                    INSERT INTO summaries (user_id, topic, id, text, embedding, member_keys)
                    VALUES ($1, $2, $3, $4, $5, $6)
                    ON CONFLICT (user_id, topic) DO UPDATE
                    SET text = excluded.text, embedding = excluded.embedding, member_keys = excluded.member_keys
                    """,
                    user_id, topic, summary_id(user_id, topic), summary_text, embed(summary_text), member_keys,
                )
            await conn.execute(
                "DELETE FROM dirty_topics WHERE user_id = $1 AND topic = $2 AND gen = $3", user_id, topic, gen
            )
            return True

    @staticmethod
    async def _apply_facts(
        conn: asyncpg.Connection,
        user_id: str,
        source_id: str,
        item_id: str,
        old: Sequence[Fact],
        new: Sequence[Fact],
    ) -> set[str]:
        """Spec, "Applying a fact diff". Caller holds the user lock. Returns the topics touched."""
        removed, added = diff_facts(old, new)
        if removed:
            removed_keys = [f.fact_key for f in removed]
            await conn.execute(
                f"DELETE FROM backers WHERE {_ITEM} AND fact_key = ANY($4::text[])",
                user_id, source_id, item_id, removed_keys,
            )
            # A separate statement, so it sees the backer rows deleted above. An atomic left with
            # no backer at all is deleted, and so is any summary of its topic built from it.
            await conn.execute(
                """
                WITH orphans AS (
                    DELETE FROM atomics a
                    WHERE a.user_id = $1 AND a.fact_key = ANY($2::text[])
                      AND NOT EXISTS (SELECT 1 FROM backers b WHERE b.user_id = a.user_id AND b.fact_key = a.fact_key)
                    RETURNING a.fact_key, a.topic
                )
                DELETE FROM summaries s USING orphans o
                WHERE s.user_id = $1 AND s.topic = o.topic AND o.fact_key = ANY(s.member_keys)
                """,
                user_id, removed_keys,
            )
        if added:
            # The atomic may already exist (another item states the fact); then it keeps its row and ID.
            await conn.executemany(
                "INSERT INTO atomics (user_id, fact_key, id, topic, text, embedding)"
                " VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT DO NOTHING",
                [(user_id, f.fact_key, atomic_id(user_id, f.fact_key), f.topic, f.text, embed(f.text)) for f in added],
            )
            await conn.execute(
                "INSERT INTO backers (user_id, fact_key, source_id, item_id)"
                " SELECT $1::text, unnest($2::text[]), $3::text, $4::text ON CONFLICT DO NOTHING",
                user_id, [f.fact_key for f in added], source_id, item_id,
            )
        dirty = {f.topic for f in removed} | {f.topic for f in added}
        if dirty:
            await Store._mark_dirty(conn, user_id, dirty)
        return dirty

    @staticmethod
    async def _mark_dirty(conn: asyncpg.Connection, user_id: str, topics: Iterable[str]) -> None:
        """Give each topic a fresh gen and set last_marked; first_marked is set only when the row is new."""
        await conn.execute(
            """
            INSERT INTO dirty_topics (user_id, topic, gen, first_marked, last_marked)
            SELECT $1::text, topic, nextval('dirty_gen'), now(), now() FROM unnest($2::text[]) AS topic
            ON CONFLICT (user_id, topic)
            DO UPDATE SET gen = excluded.gen, last_marked = excluded.last_marked
            """,
            user_id, sorted(set(topics)),
        )

    # --- work discovery -------------------------------------------------------------------------

    async def load_for_extraction(self, key: ItemKey) -> tuple[int, str] | None:
        """(version, content) of the item if it is pending, else None."""
        row = await self.pool.fetchrow(f"SELECT version, content FROM items WHERE {_ITEM} AND {_PENDING}", *key)
        return (row["version"], row["content"]) if row else None

    async def pending_items(self) -> list[ItemKey]:
        """Every pending item in arrival order. No source filter: an item edited while its source
        is disconnected must still be extracted before reconnect."""
        rows = await self.pool.fetch(f"SELECT user_id, source_id, item_id FROM items WHERE {_PENDING} ORDER BY seq")
        return [tuple(r) for r in rows]

    async def dirty_topics(self) -> list[tuple[str, str]]:
        rows = await self.pool.fetch("SELECT user_id, topic FROM dirty_topics ORDER BY first_marked, user_id, topic")
        return [tuple(r) for r in rows]

    async def load_topic(self, user_id: str, topic: str) -> TopicState:
        """Spec, consolidation step 1, read as one snapshot."""
        return await _load_topic(self.pool, user_id, topic)

    # --- reads ----------------------------------------------------------------------------------

    async def visible_memories(self, user_id: str) -> list[Memory]:
        """Every visible memory of the user, atomics and summaries, ordered by id."""
        return [_memory(r) for r in await self.pool.fetch(_VISIBLE_MEMORIES, user_id)]

    async def get_memory(self, user_id: str, memory_id: str) -> Memory | None:
        """One memory under the same visibility rule as visible_memories; None if not visible."""
        sql = _ONE_MEMORY.get(memory_id[:6])
        if sql is None:
            return None
        row = await self.pool.fetchrow(sql, user_id, memory_id)
        return _memory(row) if row else None
