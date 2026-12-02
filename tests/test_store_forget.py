import asyncio

from app.model import atomic_id
from tests.helpers import ATLAS, A, B, C, ev, facts, key_of, seed, summaries, summarize, texts

PARIS = "Ana is flying to Paris on May 4."


async def assert_forgotten(store, key) -> None:
    user_id, source_id, item_id = key
    assert all((source_id, item_id) not in m.items for m in await store.visible_memories(user_id))
    assert await store.load_for_extraction(key) is None and key not in await store.pending_items()


async def test_forget_one_of_two_backers_keeps_fact(store):
    await seed(store, ("u1", "gmail", "i1"), A)
    await seed(store, ("u1", "gcal", "i2"), A)
    [before] = await store.visible_memories("u1")
    assert await store.forget_item(("u1", "gmail", "i1")) == frozenset({ATLAS})
    [after] = await store.visible_memories("u1")
    assert after.id == before.id and after.items == (("gcal", "i2"),)


async def test_forget_last_backer_removes_fact_and_summary_immediately(store, pg):
    await seed(store, ("u1", "gmail", "i1"), A, B)
    await seed(store, ("u1", "gcal", "i2"), C)
    await summarize(store)
    assert await store.forget_item(("u1", "gcal", "i2")) == frozenset({ATLAS})
    vis = await store.visible_memories("u1")
    assert texts(vis) == {A, B} and not summaries(vis)
    assert await store.get_memory("u1", atomic_id("u1", key_of(C))) is None
    assert await pg.fetchval("SELECT count(*) FROM summaries") == 0


async def test_forget_is_idempotent_and_unknown_items_are_tombstoned(store, pg):
    k = ("u1", "gmail", "never-seen")
    assert await store.forget_item(k) == frozenset()
    assert await store.forget_item(k) == frozenset()
    assert not (await store.ingest(ev(k, 5, content=A))).pending
    row = await pg.fetchrow("SELECT kind, version, derived_version, forgotten_version, content FROM items")
    assert tuple(row) == ("delete", 0, 0, 0, None)
    known = ("u1", "gmail", "i1")
    await seed(store, known, A, B)
    assert await store.forget_item(known) == frozenset({ATLAS})
    assert await store.forget_item(known) == frozenset()
    assert await store.visible_memories("u1") == []


async def test_restores_policy_accepts_newer_version(restoring_store):
    k = ("u1", "gmail", "i1")
    await seed(restoring_store, k, A)
    await restoring_store.forget_item(k)
    assert not (await restoring_store.ingest(ev(k, 1, content=A))).pending
    assert (await restoring_store.ingest(ev(k, 2, content=B))).pending
    assert (await restoring_store.commit_extraction(k, 2, facts(B))).applied
    assert texts(await restoring_store.visible_memories("u1")) == {B}
    unknown = ("u1", "gmail", "i2")
    await restoring_store.forget_item(unknown)
    assert (await restoring_store.ingest(ev(unknown, 1, content=C))).pending


async def test_forget_during_extraction_discards_result(store):
    k = ("u1", "gmail", "i1")
    await store.ingest(ev(k, 1, content=A))
    await store.forget_item(k)
    r = await store.commit_extraction(k, 1, facts(A))
    assert not r.applied and not r.still_pending
    assert await store.visible_memories("u1") == [] and await store.load_for_extraction(k) is None


async def test_concurrent_edit_and_forget_end_forgotten(store):
    for n in range(20):
        for edit_first in (True, False):
            k = (f"u{n}-{edit_first}", "gmail", "i1")
            await seed(store, k, A)
            edit, forget = store.ingest(ev(k, 2, content=f"{A} {B}")), store.forget_item(k)
            await asyncio.gather(*((edit, forget) if edit_first else (forget, edit)))
            await assert_forgotten(store, k)
            assert not (await store.commit_extraction(k, 2, facts(A, B))).applied
            assert await store.visible_memories(k[0]) == []


# Sessions queued behind `holder`: blocked by it, or by a session already queued behind it (a
# second waiter on a row waits for the first waiter's tuple lock, not for the holder).
QUEUED_BEHIND = """
WITH RECURSIVE queued(pid) AS (
    SELECT pid FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid))
    UNION
    SELECT a.pid FROM pg_stat_activity a JOIN queued q ON q.pid = ANY(pg_blocking_pids(a.pid))
)
SELECT count(*) FROM queued
"""


async def lock_waiters(pg, holder: int, n: int) -> None:
    async with asyncio.timeout(5):
        while await pg.fetchval(QUEUED_BEHIND, holder) < n:
            await asyncio.sleep(0.005)


async def test_edit_and_forget_end_forgotten_in_either_commit_order(store, pg):
    for edit_first in (True, False):
        k = (f"u-{edit_first}", "gmail", "i1")
        await seed(store, k, A)
        edit, forget = store.ingest(ev(k, 2, content=f"{A} {B}")), store.forget_item(k)
        async with pg.acquire() as conn, conn.transaction():
            await conn.execute("SELECT 1 FROM items WHERE user_id = $1 FOR UPDATE", k[0])
            first = asyncio.create_task(edit if edit_first else forget)
            await lock_waiters(pg, conn.get_server_pid(), 1)
            second = asyncio.create_task(forget if edit_first else edit)
            await lock_waiters(pg, conn.get_server_pid(), 2)
        await asyncio.gather(first, second)     # row lock waiters are served in arrival order
        forgotten = await pg.fetchval("SELECT forgotten_version FROM items WHERE user_id = $1", k[0])
        assert forgotten == (2 if edit_first else 1)
        await assert_forgotten(store, k)
        assert not (await store.commit_extraction(k, 2, facts(A, B))).applied
        assert await store.visible_memories(k[0]) == []


async def test_disconnect_hides_and_connect_restores(store):
    await seed(store, ("u1", "gmail", "i1"), A, B)
    await seed(store, ("u1", "gcal", "i2"), B, C)
    await summarize(store)
    dirty = await store.set_connected("u1", "gmail", False)
    vis = await store.visible_memories("u1")
    assert A not in texts(vis) and all(source != "gmail" for m in vis for source, _ in m.items)
    assert not summaries(vis) and dirty == frozenset({ATLAS})
    assert await store.get_memory("u1", atomic_id("u1", key_of(A))) is None
    assert ("u1", ATLAS) in await store.dirty_topics()
    assert await store.set_connected("u1", "gmail", True) == frozenset({ATLAS})
    vis = await store.visible_memories("u1")
    assert A in texts(vis) and len(summaries(vis)) == 1
    assert await store.pending_items() == []


async def test_disconnect_before_first_event_sticks(store):
    await store.set_connected("u1", "gcal", False)
    await seed(store, ("u1", "gcal", "i1"), A)
    assert await store.visible_memories("u1") == []


async def test_items_of_disconnected_sources_stay_pending(store):
    await store.set_connected("u1", "gmail", False)
    await store.ingest(ev(("u1", "gmail", "i1"), 1, content=A))
    assert await store.pending_items() == [("u1", "gmail", "i1")]


async def test_disconnect_marks_every_topic_backed_by_the_source(store):
    await seed(store, ("u1", "gmail", "i1"), A, PARIS)
    await seed(store, ("u1", "gcal", "i2"), B)
    assert await store.set_connected("u1", "gmail", False) == frozenset({ATLAS, "trip:paris"})
    assert await store.set_connected("u1", "gdrive", False) == frozenset()


async def test_forget_while_disconnected_stays_forgotten_after_connect(store):
    k = ("u1", "gmail", "i1")
    await seed(store, k, A)
    await store.set_connected("u1", "gmail", False)
    await store.forget_item(k)
    await store.set_connected("u1", "gmail", True)
    assert not (await store.ingest(ev(k, 1, content=A))).pending
    assert await store.visible_memories("u1") == []


async def test_set_connected_never_waits_for_item_rows(store, pg):
    await seed(store, ("u1", "gmail", "i1"), A)
    async with pg.acquire() as conn, conn.transaction():
        await conn.execute("SELECT 1 FROM items FOR UPDATE")
        assert await asyncio.wait_for(store.set_connected("u1", "gmail", False), timeout=5) == frozenset({ATLAS})
