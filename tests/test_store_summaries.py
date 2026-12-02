import asyncio

import asyncpg
import pytest
from memkit.core import embed

from app.db import ensure_schema
from app.model import summary_id
from app.store import TopicState
from tests.helpers import ATLAS, SUMMARY, A, B, C, D, ev, facts, keys, seed, summaries, summarize


def by_key(*texts: str) -> list[str]:
    return [f.text for f in sorted(facts(*texts), key=lambda f: f.fact_key)]


async def set_connected(pg, source_id: str, connected: bool) -> None:
    """Flip the flag the read rule uses (Task 4 adds the real disconnect and connect)."""
    await pg.execute("UPDATE sources SET connected = $2 WHERE user_id = 'u1' AND source_id = $1", source_id, connected)


async def drop_all_facts(store, key, version: int) -> None:
    """Edit the item so it states no fact, and commit that extraction."""
    await store.ingest(ev(key, version, content="Nothing about Atlas."))
    assert (await store.commit_extraction(key, version, [])).applied


# --- the brief's tests -------------------------------------------------------------------------

async def test_summary_lineage_is_union_of_members(store):
    await seed(store, ("u1", "gmail", "i1"), A, B); await seed(store, ("u1", "gcal", "i2"), C)
    st = await store.load_topic("u1", ATLAS)
    assert [f.text for f in st.facts] == by_key(A, B, C) and st.summary_keys is None and st.gen > 0
    assert await store.commit_topic("u1", ATLAS, st.gen, keys(st), SUMMARY)
    [summ] = summaries(await store.visible_memories("u1"))
    assert set(summ.items) == {("gmail", "i1"), ("gcal", "i2")} and len(summ.members) == 3
    assert await store.dirty_topics() == []


async def test_commit_topic_rejects_changed_fact_set(store):
    await seed(store, ("u1", "gmail", "i1"), A, B, C)
    st = await store.load_topic("u1", ATLAS)
    await seed(store, ("u1", "gcal", "i2"), D)
    assert not await store.commit_topic("u1", ATLAS, st.gen, keys(st), "stale")
    assert not summaries(await store.visible_memories("u1"))
    assert await store.dirty_topics() == [("u1", ATLAS)]


async def test_newer_mark_keeps_topic_dirty(store):
    await seed(store, ("u1", "gmail", "i1"), A, B, C)
    st = await store.load_topic("u1", ATLAS)
    await seed(store, ("u1", "gcal", "i2"), A)                  # backer-only change: same facts, newer mark
    assert await store.commit_topic("u1", ATLAS, st.gen, keys(st), SUMMARY)
    assert ("u1", ATLAS) in await store.dirty_topics()
    [summ] = summaries(await store.visible_memories("u1"))
    assert set(summ.items) == {("gmail", "i1"), ("gcal", "i2")}  # lineage is read-time: no rebuild needed


async def test_losing_a_member_deletes_summary_in_same_transaction(store):
    await seed(store, ("u1", "gmail", "i1"), A, B); await seed(store, ("u1", "gcal", "i2"), C)
    await summarize(store)
    await drop_all_facts(store, ("u1", "gcal", "i2"), 2)        # C loses its only backer
    assert not summaries(await store.visible_memories("u1"))
    # Deleted, not just hidden: when C comes back, the old summary does not.
    await seed(store, ("u1", "gcal", "i2"), C, version=3)
    assert not summaries(await store.visible_memories("u1"))
    assert (await store.load_topic("u1", ATLAS)).summary_keys is None


async def test_below_three_facts_deletes_summary(store):
    await seed(store, ("u1", "gmail", "i1"), A, B); await seed(store, ("u1", "gcal", "i2"), C)
    await summarize(store)
    await drop_all_facts(store, ("u1", "gcal", "i2"), 2)        # the summary is already gone
    st = await store.load_topic("u1", ATLAS)
    assert [f.text for f in st.facts] == by_key(A, B) and st.summary_keys is None
    assert await store.commit_topic("u1", ATLAS, st.gen, keys(st), None)
    assert not summaries(await store.visible_memories("u1")) and await store.dirty_topics() == []


# --- load_topic, commit_topic and the read rule ------------------------------------------------

async def test_summary_fields_get_memory_and_load_topic(store):
    assert await store.load_topic("u1", ATLAS) == TopicState(facts=(), summary_keys=None, gen=0)
    await seed(store, ("u1", "gmail", "i1"), A, B); await seed(store, ("u1", "gcal", "i2"), C)
    st = await summarize(store)
    memories = await store.visible_memories("u1")
    [summ] = summaries(memories)
    atomic_ids = {m.id for m in memories if m.kind == "atomic"}
    assert (summ.id, summ.kind, summ.topic, summ.text, summ.fact_key) == (
        summary_id("u1", ATLAS), "summary", ATLAS, SUMMARY, None)
    assert set(summ.members) == atomic_ids and summ.items == (("gcal", "i2"), ("gmail", "i1"))
    expected = embed(SUMMARY)
    assert len(summ.embedding) == len(expected) and max(abs(x - y) for x, y in zip(summ.embedding, expected)) < 1e-6
    assert [m.id for m in memories] == sorted(m.id for m in memories) and len(memories) == 4
    assert await store.get_memory("u1", summ.id) == summ
    assert await store.get_memory("u2", summ.id) is None                # IDs are scoped by user
    assert await store.get_memory("u1", "mem_s_0000") is None
    assert await store.load_topic("u1", ATLAS) == TopicState(facts=st.facts, summary_keys=keys(st), gen=0)


async def test_unchanged_fact_set_keeps_summary_and_clears_dirty(store):
    await seed(store, ("u1", "gmail", "i1"), A, B, C)
    await summarize(store)
    await seed(store, ("u1", "gcal", "i2"), A)                  # marks the topic; the fact set is unchanged
    st = await store.load_topic("u1", ATLAS)
    assert st.summary_keys == keys(st) and st.gen > 0
    assert await store.commit_topic("u1", ATLAS, st.gen, keys(st), None)
    [summ] = summaries(await store.visible_memories("u1"))
    assert summ.text == SUMMARY and await store.dirty_topics() == []


async def test_rebuild_replaces_summary_in_place(store):
    await seed(store, ("u1", "gmail", "i1"), A, B, C)
    await summarize(store)
    [before] = summaries(await store.visible_memories("u1"))
    await seed(store, ("u1", "gcal", "i2"), D)
    [stale] = summaries(await store.visible_memories("u1"))     # every member is still visible
    assert stale == before
    await summarize(store, text="Project Atlas: v2")
    [after] = summaries(await store.visible_memories("u1"))
    assert after.id == before.id and after.text == "Project Atlas: v2" and len(after.members) == 4
    assert set(after.items) == {("gmail", "i1"), ("gcal", "i2")}


async def test_summary_visibility_follows_live_backers(store, pg):
    await seed(store, ("u1", "gmail", "i1"), A, B); await seed(store, ("u1", "gcal", "i2"), C)
    await seed(store, ("u1", "gdrive", "i3"), A)
    await summarize(store)
    sid = summary_id("u1", ATLAS)
    assert set((await store.get_memory("u1", sid)).items) == {("gmail", "i1"), ("gcal", "i2"), ("gdrive", "i3")}
    await set_connected(pg, "gdrive", False)                    # A keeps a live backer in gmail
    assert set((await store.get_memory("u1", sid)).items) == {("gmail", "i1"), ("gcal", "i2")}
    await set_connected(pg, "gcal", False)                      # C has no live backer left
    assert await store.get_memory("u1", sid) is None and not summaries(await store.visible_memories("u1"))
    await set_connected(pg, "gcal", True)                       # back at once, with no rebuild
    assert len((await store.get_memory("u1", sid)).members) == 3


async def test_below_three_visible_deletes_a_hidden_summary(store, pg):
    await seed(store, ("u1", "gmail", "i1"), A, B); await seed(store, ("u1", "gcal", "i2"), C)
    await summarize(store)
    await set_connected(pg, "gcal", False)                      # hides C, and so the summary
    st = await store.load_topic("u1", ATLAS)
    assert [f.text for f in st.facts] == by_key(A, B) and len(st.summary_keys) == 3
    assert await store.commit_topic("u1", ATLAS, st.gen, keys(st), None)
    await set_connected(pg, "gcal", True)
    assert not summaries(await store.visible_memories("u1"))    # deleted, so it does not come back
    assert (await store.load_topic("u1", ATLAS)).summary_keys is None


async def test_gen_is_never_reused_after_the_dirty_row_is_cleared(store):   # R14
    await seed(store, ("u1", "gmail", "i1"), A)
    old = await store.load_topic("u1", ATLAS)
    assert await store.commit_topic("u1", ATLAS, old.gen, keys(old), None)
    assert await store.dirty_topics() == []
    await seed(store, ("u1", "gcal", "i2"), A)                  # marks the topic again: a new dirty row
    assert (await store.load_topic("u1", ATLAS)).gen > old.gen
    assert await store.commit_topic("u1", ATLAS, old.gen, keys(old), None)  # a late duplicate of the old job
    assert await store.dirty_topics() == [("u1", ATLAS)]


async def test_keeping_the_summary_requires_it_to_match_the_fact_set(store):    # R16
    await seed(store, ("u1", "gmail", "i1"), A, B, C)
    st = await store.load_topic("u1", ATLAS)
    assert not await store.commit_topic("u1", ATLAS, st.gen, keys(st), None)   # there is no summary to keep
    assert await store.dirty_topics() == [("u1", ATLAS)] and not summaries(await store.visible_memories("u1"))
    await summarize(store)
    await seed(store, ("u1", "gcal", "i2"), D)
    st = await store.load_topic("u1", ATLAS)
    assert not await store.commit_topic("u1", ATLAS, st.gen, keys(st), None)   # the summary lacks D
    assert await store.dirty_topics() == [("u1", ATLAS)]
    [summ] = summaries(await store.visible_memories("u1"))
    assert len(summ.members) == 3


async def test_a_summary_needs_three_members_even_on_an_existing_table(pg):    # R16
    insert = (
        "INSERT INTO summaries (user_id, topic, id, text, embedding, member_keys)"
        " VALUES ('u1', 'project:atlas', 'mem_s_x', 'x', '{}', $1)"
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await pg.execute(insert, ["a", "b"])
    # A database created before the check gets it on the next start, and starting again is a no-op.
    await pg.execute("ALTER TABLE summaries DROP CONSTRAINT summaries_min_members")
    await ensure_schema(pg); await ensure_schema(pg)
    with pytest.raises(asyncpg.CheckViolationError):
        await pg.execute(insert, ["a", "b"])
    await pg.execute(insert, ["a", "b", "c"])


# --- races --------------------------------------------------------------------------------------

async def test_concurrent_commit_topic_and_new_fact_leave_topic_dirty(store):
    for n in range(10):
        u = f"u{n}"
        await seed(store, (u, "gmail", "i1"), A, B, C)
        st = await store.load_topic(u, ATLAS)
        await store.ingest(ev((u, "gcal", "i2"), 1, content=D))
        await asyncio.gather(
            store.commit_topic(u, ATLAS, st.gen, keys(st), SUMMARY),
            store.commit_extraction((u, "gcal", "i2"), 1, facts(D)),
        )
        assert (u, ATLAS) in await store.dirty_topics()
        assert all(len(s.members) == 3 for s in summaries(await store.visible_memories(u)))
