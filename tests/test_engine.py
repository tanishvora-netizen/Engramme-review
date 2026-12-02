import asyncio
import logging

import pytest
from memkit import core

from app.engine import WARN_AFTER_FAILURES, Engine
from app.model import Fact
from app.scheduler import Scheduler
from app.sidecar import InvalidRequestError, RetryableError, SidecarClient
from tests.helpers import (
    A,
    B,
    C,
    D,
    admin_config,
    admin_reset_stats,
    admin_stats,
    ev,
    live,
    make_items,
    problems,
    running,
    seed,
)


async def ingest_all(store, engine, items):
    for key, content in items.items():
        await store.ingest(ev(key, 1, content=content))
        engine.notify_item(key)


async def assert_converged(store, items):
    """Every user's memories match the reference, and no background work is left in the database."""
    for user in sorted({k[0] for k in items}):
        assert problems(user, live(items, user), await store.visible_memories(user)) == []
    assert await store.pending_items() == []
    assert await store.dirty_topics() == []


def extract_locally(content: str) -> list[Fact]:
    """Test-only stand-in for an extraction that committed before a crash."""
    return [Fact(m.fact_key, m.topic, m.text) for m in core.extract(content)]


class FailingSidecar:
    """Wraps a SidecarClient: the first `failures` calls raise `exc` instead of reaching the sidecar."""

    def __init__(self, real: SidecarClient, failures: int, exc: Exception):
        self.real, self.failures, self.exc = real, failures, exc

    def _maybe_fail(self):
        if self.failures > 0:
            self.failures -= 1
            raise self.exc

    async def extract(self, content):
        self._maybe_fail()
        return await self.real.extract(content)

    async def consolidate(self, facts):
        self._maybe_fail()
        return await self.real.consolidate(facts)


async def test_converges_to_reference(engine, store):
    items = make_items(seed=1, users=3, per_user=15)
    await ingest_all(store, engine, items)
    assert await engine.drain(30)
    await assert_converged(store, items)


async def test_converges_under_heavy_failure(engine, store, sidecar_url):
    await admin_config(sidecar_url, failure_rate=0.3)
    await admin_reset_stats(sidecar_url)
    items = make_items(seed=2, users=3, per_user=15)
    await ingest_all(store, engine, items)
    assert await engine.drain(60)
    await assert_converged(store, items)
    assert (await admin_stats(sidecar_url))["transient_failures"] > 0  # the retry path really ran


async def test_never_exceeds_slot_limit(engine, store, sidecar_url):
    # Lift the sidecar's own cap, so its peak_concurrency counts our calls instead of being held
    # at 20 by its 429s.
    await admin_config(sidecar_url, max_concurrency=1000, latency_min_ms=300, latency_max_ms=300)
    await admin_reset_stats(sidecar_url)
    items = make_items(seed=3, users=2, per_user=100)
    await ingest_all(store, engine, items)
    assert await engine.drain(60)
    await assert_converged(store, items)
    peak = (await admin_stats(sidecar_url))["peak_concurrency"]
    assert 15 <= peak <= 20  # the slots are used, and never exceeded


async def test_recover_picks_up_pending_work(store, sidecar_url):
    items = make_items(seed=4, users=2, per_user=15)
    # Before the "crash", with no engine running: every item is ingested; t4-u0's items were also
    # extracted, so its topics are dirty but never consolidated; t4-u1's items are all pending.
    for key, content in items.items():
        await store.ingest(ev(key, 1, content=content))
        if key[0] == "t4-u0":
            await store.commit_extraction(key, 1, extract_locally(content))
    assert {u for u, _ in await store.dirty_topics()} == {"t4-u0"}
    assert {k[0] for k in await store.pending_items()} == {"t4-u1"}

    sidecar = SidecarClient(sidecar_url)
    try:
        engine = Engine(store, sidecar, Scheduler())
        await engine.recover()
        async with running(engine):
            assert await engine.drain(30)
    finally:
        await sidecar.close()
    await assert_converged(store, items)


async def wait_for_calls(sidecar_url, op: str, n: int):
    """Wait until the sidecar has received n `op` calls."""

    async def poll():
        while (await admin_stats(sidecar_url))[f"{op}_calls"] < n:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), 5)


# Without the notify, only the engine's own check of the stale commit can bring the change in.
@pytest.mark.parametrize("notify", [True, False], ids=["notified", "unnotified"])
async def test_edit_during_extraction_converges_to_newest_version(engine, store, sidecar_url, notify):
    await admin_config(sidecar_url, latency_min_ms=300, latency_max_ms=300, failure_rate=0.0)
    await admin_reset_stats(sidecar_url)
    key = ("u1", "gmail", "e1")
    await store.ingest(ev(key, 1, content=A))
    engine.notify_item(key)
    await wait_for_calls(sidecar_url, "extract", 1)
    await store.ingest(ev(key, 2, content=B))  # v1's result will be stale when it comes back
    if notify:
        engine.notify_item(key)
    assert await engine.drain(10)
    await assert_converged(store, {key: B})
    assert (await admin_stats(sidecar_url))["extract_calls"] == 2  # one stale call, then v2's


@pytest.mark.parametrize("notify", [True, False], ids=["notified", "unnotified"])
async def test_fact_change_during_consolidation_converges(engine, store, sidecar_url, notify):
    await admin_config(sidecar_url, latency_min_ms=300, latency_max_ms=300, failure_rate=0.0)
    await admin_reset_stats(sidecar_url)
    k1, k2 = ("u1", "gmail", "c1"), ("u1", "gdrive", "c2")
    engine.notify_topics("u1", (await seed(store, k1, A, B, C)).dirty_topics)
    await wait_for_calls(sidecar_url, "consolidate", 1)
    dirty = (await seed(store, k2, D)).dirty_topics  # the summary in flight is now one fact short
    if notify:
        engine.notify_topics("u1", dirty)
    assert await engine.drain(10)
    await assert_converged(store, {k1: f"{A} {B} {C}", k2: D})
    assert (await admin_stats(sidecar_url))["consolidate_calls"] == 2  # one stale call, then the rebuild


async def test_unchanged_topics_make_no_sidecar_calls(engine, store, sidecar_url):
    items = make_items(seed=5, users=2, per_user=10)
    await ingest_all(store, engine, items)
    assert await engine.drain(30)
    await admin_reset_stats(sidecar_url)
    for user in {k[0] for k in items}:
        engine.notify_topics(user, {m.topic for m in await store.visible_memories(user)})
    assert await engine.drain(30)
    stats = await admin_stats(sidecar_url)
    assert stats["extract_calls"] == stats["consolidate_calls"] == 0
    await assert_converged(store, items)


async def test_converges_after_forget_and_disconnect(engine, store):
    items = make_items(seed=6, users=2, per_user=15)
    await ingest_all(store, engine, items)
    assert await engine.drain(30)

    remaining = dict(items)
    for user in sorted({k[0] for k in items}):
        forgotten = next(k for k in items if k[0] == user)
        engine.notify_topics(user, await store.forget_item(forgotten))
        del remaining[forgotten]
    user, source = next(iter(remaining))[:2]
    engine.notify_topics(user, await store.set_connected(user, source, False))
    remaining = {k: v for k, v in remaining.items() if k[:2] != (user, source)}
    assert await engine.drain(30)
    await assert_converged(store, remaining)


async def test_unexpected_exception_is_retried_and_dispatcher_survives(store, sidecar_url, caplog):
    await admin_config(sidecar_url, failure_rate=0.0)
    items = make_items(seed=7, users=1, per_user=10)
    sidecar = SidecarClient(sidecar_url)
    try:
        engine = Engine(store, FailingSidecar(sidecar, 5, RuntimeError("boom")), Scheduler())
        async with running(engine):
            await ingest_all(store, engine, items)
            assert await engine.drain(30)
    finally:
        await sidecar.close()
    await assert_converged(store, items)
    assert "boom" in caplog.text


async def test_invalid_request_drops_the_job(store, caplog):
    key = ("u1", "gmail", "i1")
    await store.ingest(ev(key, 1, content=A))
    engine = Engine(store, FailingSidecar(None, 1, InvalidRequestError("400 bad input")), Scheduler())
    with caplog.at_level(logging.ERROR):
        async with running(engine):
            engine.notify_item(key)
            assert await engine.drain(5)  # not retried
    assert "400 bad input" in caplog.text
    assert await store.pending_items() == [key]


async def test_drain_waits_for_jobs_backing_off(store):
    key = ("u1", "gmail", "i1")
    await store.ingest(ev(key, 1, content=A))
    sidecar = SidecarClient("http://127.0.0.1:1")  # nothing listens: every call is retryable
    try:
        engine = Engine(store, sidecar, Scheduler())
        async with running(engine):
            engine.notify_item(key)
            assert not await engine.drain(1.0)
    finally:
        await sidecar.close()


class ScriptedSidecar:
    """A local stand-in for the sidecar. Call n fails with a RetryableError if script[n] is "F"; any
    other call answers at once with memkit's own result. Nothing awaits, so the engine sees the
    outcomes in call order."""

    def __init__(self, script: str):
        self.script, self.calls = script, 0

    def _next(self):
        n, self.calls = self.calls, self.calls + 1
        if self.script[n:n + 1] == "F":
            raise RetryableError("503 scripted")

    async def extract(self, content):
        self._next()
        return extract_locally(content)

    async def consolidate(self, facts):
        self._next()
        return core.consolidate([core.AtomicMemory(f.fact_key, f.topic, f.text) for f in facts]).text


def warnings_in(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "app.engine" and r.levelno == logging.WARNING]


async def test_each_sidecar_outage_warns_once_and_once_on_recovery(store, caplog, monkeypatch):
    monkeypatch.setattr("app.engine.backoff_delay", lambda attempt, rng: 0.0)
    items = make_items(seed=8, users=2, per_user=15)
    # Flaky first: 7 failures, then an answer, so every job fails many times but no 8 calls in a row
    # do. Then two outages, with a few answers between them.
    n = WARN_AFTER_FAILURES
    sidecar = ScriptedSidecar(("F" * (n - 1) + "S") * 20 + "F" * 5 * n + "S" * 5 + "F" * 5 * n)
    engine = Engine(store, sidecar, Scheduler())
    with caplog.at_level(logging.WARNING, logger="app.engine"):
        async with running(engine):
            await ingest_all(store, engine, items)
            assert await engine.drain(30)
    assert sidecar.calls > len(sidecar.script)   # the whole script ran
    await assert_converged(store, items)
    warnings = warnings_in(caplog)
    assert len(warnings) == 4, warnings
    assert all("sidecar calls in a row have failed" in w for w in warnings[0::2]), warnings
    assert all("sidecar is answering again" in w for w in warnings[1::2]), warnings


async def test_a_job_failing_outside_the_sidecar_is_stuck_not_an_outage(store, caplog, monkeypatch):
    monkeypatch.setattr("app.engine.backoff_delay", lambda attempt, rng: 0.0)
    items = make_items(seed=9, users=1, per_user=5)
    stuck, fails = next(iter(items)), 3 * WARN_AFTER_FAILURES
    commit = store.commit_extraction

    async def failing_commit(key, *args):
        nonlocal fails
        if key == stuck and fails:
            fails -= 1
            raise ConnectionResetError("the database went away")
        return await commit(key, *args)

    monkeypatch.setattr(store, "commit_extraction", failing_commit)
    engine = Engine(store, ScriptedSidecar(""), Scheduler())   # every sidecar call answers
    with caplog.at_level(logging.WARNING, logger="app.engine"):
        async with running(engine):
            await ingest_all(store, engine, items)
            assert await engine.drain(30)
    assert fails == 0
    await assert_converged(store, items)
    [warning] = warnings_in(caplog)
    assert "keeps failing" in warning and repr(stuck) in warning and "ConnectionResetError" in warning


class DueNowScheduler(Scheduler):
    """For its first `polls` dispatches, says a topic is due now but hands out no job."""

    def __init__(self, polls: int):
        super().__init__()
        self.polls, self.dispatches = polls, 0

    def next_job(self, now):
        self.dispatches += 1
        return None

    def next_ready_at(self, now):
        return now if self.dispatches < self.polls else None


async def test_dispatcher_yields_while_a_job_is_due_now():
    scheduler = DueNowScheduler(polls=10_000)
    async with running(Engine(None, None, scheduler)):
        await asyncio.sleep(0)
        assert scheduler.dispatches < 10_000, "the dispatcher spun without letting other tasks run"
