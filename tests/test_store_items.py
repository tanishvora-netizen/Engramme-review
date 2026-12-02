import asyncio

from memkit.core import embed

from app.db import ensure_schema
from app.model import atomic_id
from app.store import ExtractionCommit
from tests.helpers import A, B, C, ev, facts, seed, texts


def key_of(text: str) -> str:
    return facts(text)[0].fact_key


# --- the brief's tests -------------------------------------------------------------------------

async def test_new_upsert_is_pending_and_duplicates_are_noops(store):
    k = ("u1", "gmail", "i1")
    assert (await store.ingest(ev(k, 1, content=A))).pending
    assert not (await store.ingest(ev(k, 1, content=A))).pending      # duplicate
    assert not (await store.ingest(ev(k, 1, content=B))).pending      # equal version, different content
    assert await store.load_for_extraction(k) == (1, A)


async def test_same_fact_from_two_sources_is_one_memory(store):
    for k in [("u1", "gmail", "i1"), ("u1", "gcal", "i2")]:
        await store.ingest(ev(k, 1, content=A))
        await store.commit_extraction(k, 1, facts(A))
    [m] = await store.visible_memories("u1")
    assert m.kind == "atomic" and set(m.items) == {("gmail", "i1"), ("gcal", "i2")}


async def test_edit_keeps_ids_of_unchanged_facts(store):
    k = ("u1", "gmail", "i1")
    await store.ingest(ev(k, 1, content=f"{A} {B}")); await store.commit_extraction(k, 1, facts(A, B))
    ids = {m.text: m.id for m in await store.visible_memories("u1")}
    await store.ingest(ev(k, 2, content=f"{A} {C}")); r = await store.commit_extraction(k, 2, facts(A, C))
    after = {m.text: m.id for m in await store.visible_memories("u1")}
    assert after[A] == ids[A] and B not in after and C in after and r.applied


async def test_unchanged_facts_mark_nothing_dirty(store):          # Review Focus 5
    k = ("u1", "gmail", "i1")
    await store.ingest(ev(k, 1, content=A)); await store.commit_extraction(k, 1, facts(A))
    await store.ingest(ev(k, 2, content=A + " Thanks for the update."))
    r = await store.commit_extraction(k, 2, facts(A))
    assert r.applied and r.dirty_topics == frozenset()


async def test_stale_extraction_is_discarded(store):
    k = ("u1", "gmail", "i1")
    await store.ingest(ev(k, 1, content=A)); await store.ingest(ev(k, 2, content=B))
    r = await store.commit_extraction(k, 1, facts(A))
    assert not r.applied and r.still_pending and await store.visible_memories("u1") == []


async def test_upstream_delete_removes_facts_now_and_orders_versions(store):
    k = ("u1", "gmail", "i1")
    await store.ingest(ev(k, 1, content=A)); await store.commit_extraction(k, 1, facts(A))
    r = await store.ingest(ev(k, 2, kind="delete"))
    assert not r.pending and r.dirty_topics and await store.visible_memories("u1") == []
    assert not (await store.ingest(ev(k, 1, content=A))).pending
    assert (await store.ingest(ev(k, 3, content=A))).pending


async def test_concurrent_duplicate_ingest_is_safe(store):
    k = ("u1", "gmail", "i1")
    results = await asyncio.gather(*[store.ingest(ev(k, 1, content=A)) for _ in range(20)])
    assert sum(r.pending for r in results) == 1 and await store.pending_items() == [k]


# --- schema, reads and edge cases --------------------------------------------------------------

async def test_ensure_schema_is_idempotent(pg, store):
    await ensure_schema(pg)
    await ensure_schema(pg)
    await seed(store, ("u1", "gmail", "i1"), A)
    assert texts(await store.visible_memories("u1")) == {A}


async def test_atomic_memory_fields_and_get_memory(store):
    k = ("u1", "gmail", "i1")
    await seed(store, k, A)
    [m] = await store.visible_memories("u1")
    assert (m.id, m.kind, m.topic, m.text, m.fact_key, m.items, m.members) == (
        atomic_id("u1", key_of(A)), "atomic", "project:atlas", A, key_of(A), (("gmail", "i1"),), ())
    assert len(m.embedding) == 64 and max(abs(x - y) for x, y in zip(m.embedding, embed(A))) < 1e-6
    assert await store.get_memory("u1", m.id) == m
    assert await store.get_memory("u2", m.id) is None                  # IDs are scoped by user
    assert await store.get_memory("u1", "mem_a_0000") is None and await store.get_memory("u1", "junk") is None
    await store.ingest(ev(k, 2, kind="delete"))
    assert await store.get_memory("u1", m.id) is None


async def test_upstream_delete_of_one_backer_keeps_fact_and_id(store):
    await seed(store, ("u1", "gmail", "i1"), A)
    await seed(store, ("u1", "gcal", "i2"), A)
    [before] = await store.visible_memories("u1")
    r = await store.ingest(ev(("u1", "gmail", "i1"), 2, kind="delete"))
    [after] = await store.visible_memories("u1")
    assert after.id == before.id and after.items == (("gcal", "i2"),)
    assert r.dirty_topics == frozenset({"project:atlas"})


async def test_delete_of_unknown_item_blocks_older_versions(store):
    k = ("u1", "gmail", "i1")
    r = await store.ingest(ev(k, 2, kind="delete"))
    assert not r.pending and r.dirty_topics == frozenset()
    assert not (await store.ingest(ev(k, 2, content=A))).pending
    assert (await store.ingest(ev(k, 3, content=A))).pending and await store.pending_items() == [k]


async def test_upsert_after_upstream_delete_extracts_from_nothing(store):
    k = ("u1", "gmail", "i1")
    await seed(store, k, A)
    await store.ingest(ev(k, 2, kind="delete"))
    await store.ingest(ev(k, 3, content=B))
    assert await store.load_for_extraction(k) == (3, B)
    r = await store.commit_extraction(k, 3, facts(B))
    assert r.applied and texts(await store.visible_memories("u1")) == {B}


async def test_commit_is_idempotent_and_ignores_unknown_items(store):
    k = ("u1", "gmail", "i1")
    assert await store.commit_extraction(k, 1, facts(A)) == ExtractionCommit(False, False, frozenset())
    await store.ingest(ev(k, 1, content=A))
    first = await store.commit_extraction(k, 1, facts(A))
    again = await store.commit_extraction(k, 1, facts(A))
    assert first == ExtractionCommit(True, False, frozenset({"project:atlas"}))
    assert again == ExtractionCommit(False, False, frozenset())
    assert await store.load_for_extraction(k) is None and await store.pending_items() == []


async def test_pending_items_follow_arrival_order(store):
    ks = [("u1", "gmail", "i3"), ("u2", "gcal", "i1"), ("u1", "gmail", "i2")]
    for k in ks:
        await store.ingest(ev(k, 1, content=A))
    await store.commit_extraction(ks[1], 1, facts(A))
    assert await store.pending_items() == [ks[0], ks[2]]


async def test_dirty_marks_bump_gen_and_keep_first_marked(store, pg):
    await seed(store, ("u1", "gmail", "i1"), A)
    assert await store.dirty_topics() == [("u1", "project:atlas")]
    first = await pg.fetchrow("SELECT gen, first_marked, last_marked FROM dirty_topics")
    await seed(store, ("u1", "gcal", "i2"), A)                           # a lineage-only change still marks
    second = await pg.fetchrow("SELECT gen, first_marked, last_marked FROM dirty_topics")
    assert second["gen"] == first["gen"] + 1 and second["first_marked"] == first["first_marked"]
    assert second["last_marked"] > first["last_marked"]


async def test_disconnected_source_is_kept_and_hidden(store, pg):     # R2: ingest never reconnects
    await pg.execute("INSERT INTO sources (user_id, source_id, connected) VALUES ('u1', 'gmail', false)")
    await seed(store, ("u1", "gmail", "i1"), A, B)
    await seed(store, ("u1", "gcal", "i2"), A)
    connected = dict(await pg.fetch("SELECT source_id, connected FROM sources WHERE user_id = 'u1'"))
    assert connected == {"gmail": False, "gcal": True}
    [m] = await store.visible_memories("u1")
    assert m.text == A and m.items == (("gcal", "i2"),)
    assert await store.get_memory("u1", atomic_id("u1", key_of(B))) is None


async def test_losing_last_backer_deletes_summaries_that_contain_it(store, pg):   # R1
    await seed(store, ("u1", "gmail", "i1"), A, B)
    await seed(store, ("u1", "gmail", "i2"), C)
    await seed(store, ("u1", "gcal", "i3"), B)
    # A summary built before C existed: its members are A and B only.
    await pg.execute(
        "INSERT INTO summaries (user_id, topic, id, text, embedding, member_keys) VALUES ($1, $2, $3, $4, $5, $6)",
        "u1", "project:atlas", "mem_s_x", "Project Atlas: ...", embed("x"), sorted([key_of(A), key_of(B)]))
    count = "SELECT count(*) FROM summaries"
    await store.ingest(ev(("u1", "gmail", "i2"), 2, kind="delete"))      # C is gone, but not a member
    assert await pg.fetchval(count) == 1
    await store.ingest(ev(("u1", "gmail", "i1"), 2, content=A))
    await store.commit_extraction(("u1", "gmail", "i1"), 2, facts(A))   # B still backed by gcal/i3
    assert await pg.fetchval(count) == 1
    await store.ingest(ev(("u1", "gcal", "i3"), 2, kind="delete"))       # B loses its last backer
    assert await pg.fetchval(count) == 0


async def test_restores_policy_reopens_a_tombstoned_item(pg, store, restoring_store):
    k = ("u1", "gmail", "i1")
    await seed(store, k, A)
    # The state a user forget leaves (Task 4 implements forget_item): facts and lineage gone, derived stale.
    await pg.execute("UPDATE items SET forgotten_version = version, content = NULL, facts = '[]'")
    await pg.execute("DELETE FROM backers")
    await pg.execute("DELETE FROM atomics")
    assert not (await restoring_store.ingest(ev(k, 1, content=A))).pending
    assert not (await store.ingest(ev(k, 2, content=B))).pending        # permanent: the tombstone wins
    assert await store.load_for_extraction(k) is None and await store.pending_items() == []
    assert (await restoring_store.ingest(ev(k, 2, content=B))).pending
    assert await restoring_store.load_for_extraction(k) == (2, B)
    r = await restoring_store.commit_extraction(k, 2, facts(B))
    assert r.applied and texts(await restoring_store.visible_memories("u1")) == {B}


# --- races --------------------------------------------------------------------------------------

async def test_concurrent_add_and_remove_of_a_shared_fact_keeps_it(store):
    for n in range(10):
        u = f"u{n}"
        k1, k2 = (u, "gmail", "i1"), (u, "gcal", "i2")
        await seed(store, k1, A)
        await store.ingest(ev(k1, 2, content="Nothing to see.")); await store.ingest(ev(k2, 1, content=A))
        await asyncio.gather(store.commit_extraction(k1, 2, []), store.commit_extraction(k2, 1, facts(A)))
        [m] = await store.visible_memories(u)
        assert m.items == (("gcal", "i2"),)


async def test_concurrent_upstream_delete_and_commit_end_deleted(store):
    for n in range(10):
        k = (f"u{n}", "gmail", "i1")
        await store.ingest(ev(k, 1, content=A))
        await asyncio.gather(store.commit_extraction(k, 1, facts(A)), store.ingest(ev(k, 2, kind="delete")))
        assert await store.visible_memories(k[0]) == [] and await store.load_for_extraction(k) is None


async def test_concurrent_edit_and_commit_leave_newest_pending(store):
    for n in range(10):
        k = (f"u{n}", "gmail", "i1")
        await store.ingest(ev(k, 1, content=A))
        await asyncio.gather(store.commit_extraction(k, 1, facts(A)), store.ingest(ev(k, 2, content=B)))
        assert await store.load_for_extraction(k) == (2, B)
