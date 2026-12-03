"""Background work: a dispatcher hands sidecar slots to the jobs the Scheduler picks."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from collections.abc import Iterable

from app.model import MIN_FACTS, ItemKey
from app.scheduler import ExtractJob, Job, Scheduler
from app.sidecar import InvalidRequestError, RetryableError, SidecarClient, backoff_delay
from app.store import Store

log = logging.getLogger(__name__)

OUTAGE_AFTER_FAILURES = 8
STUCK_AFTER_ERRORS = 8


class Engine:
    def __init__(self, store: Store, sidecar: SidecarClient, scheduler: Scheduler, max_inflight: int = 20):
        self._store = store
        self._sidecar = sidecar
        self._scheduler = scheduler
        self._max_inflight = max_inflight
        self._inflight = 0
        self._backing_off = 0
        self._failures: dict[Job, int] = {}
        self._errors: dict[Job, int] = {}
        self._sidecar_failures = 0
        self._wake = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()
        self._rng = random.Random()

    async def recover(self) -> None:
        """Queue the work a previous process left behind: pending items and dirty topics."""
        items = await self._store.pending_items()
        topics = await self._store.dirty_topics()
        for key in items:
            self._scheduler.add_item(key)
        now = time.monotonic()
        for user_id, topic in topics:
            self._scheduler.mark_topic(user_id, topic, now)
        self._wake.set()
        log.info("recovered %d pending items and %d dirty topics", len(items), len(topics))

    def notify_item(self, key: ItemKey) -> None:
        """The item may need extraction. Call after the write that made it pending commits."""
        self._scheduler.add_item(key)
        self._wake.set()

    def notify_topics(self, user_id: str, topics: Iterable[str]) -> None:
        """The topics' visible fact sets may have changed. Call after the write commits."""
        now = time.monotonic()
        for topic in topics:
            self._scheduler.mark_topic(user_id, topic, now)
        self._wake.set()

    async def run(self) -> None:
        """Start jobs whenever a slot is free and one is ready. Runs until cancelled; cancelling
        it also cancels the jobs it started."""
        try:
            while True:
                self._wake.clear()
                wait_s = self._dispatch()
                if wait_s is None or wait_s > 0:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._wake.wait(), wait_s)
                else:
                    await asyncio.sleep(0)
        finally:
            for task in self._tasks:
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def _dispatch(self) -> float | None:
        now = time.monotonic()
        while self._inflight < self._max_inflight:
            job = self._scheduler.next_job(now)
            if job is None:
                ready_at = self._scheduler.next_ready_at(now)
                return None if ready_at is None else ready_at - now
            self._inflight += 1
            task = asyncio.create_task(self._run_job(job))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return None

    async def drain(self, timeout_s: float) -> bool:
        """Test helper: wait until no job is queued, running or backing off. False on timeout."""
        deadline = time.monotonic() + timeout_s
        while self._scheduler.size() or self._inflight or self._backing_off:
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.01)
        return True

    async def _run_job(self, job: Job) -> None:
        try:
            retry = await self._attempt(job)
        finally:
            self._inflight -= 1
            self._wake.set()
        if not retry:
            self._failures.pop(job, None)
            self._errors.pop(job, None)
            self._scheduler.done(job)
            return
        failures = self._failures[job] = self._failures.get(job, 0) + 1
        self._backing_off += 1
        try:
            await asyncio.sleep(backoff_delay(failures - 1, self._rng))
        finally:
            self._backing_off -= 1
        self._scheduler.requeue_front(job, time.monotonic())
        self._wake.set()

    def _sidecar_failed(self) -> None:
        self._sidecar_failures += 1
        if self._sidecar_failures == OUTAGE_AFTER_FAILURES:
            log.warning("%d sidecar calls in a row have failed; it may be down. Still retrying, with no more"
                        " warnings until it answers", self._sidecar_failures)

    def _sidecar_answered(self) -> None:
        if self._sidecar_failures >= OUTAGE_AFTER_FAILURES:
            log.warning("the sidecar is answering again, after %d failed calls in a row", self._sidecar_failures)
        self._sidecar_failures = 0

    async def _attempt(self, job: Job) -> bool:
        try:
            if isinstance(job, ExtractJob):
                await self._extract(job.key)
            else:
                await self._consolidate(job.user_id, job.topic)
        except RetryableError as exc:
            self._sidecar_failed()
            log.debug("%s will retry: %s", job, exc)
            return True
        except InvalidRequestError as exc:
            self._sidecar_answered()
            log.error("%s dropped: the sidecar rejected its input: %s", job, exc)
        except Exception as exc:
            log.exception("%s failed unexpectedly; will retry", job)
            errors = self._errors[job] = self._errors.get(job, 0) + 1
            if errors == STUCK_AFTER_ERRORS:
                log.warning("%s keeps failing: %d errors outside the sidecar since it last succeeded, the last a %s;"
                            " still retrying", job, errors, type(exc).__name__)
            return True
        return False

    async def _extract(self, key: ItemKey) -> None:
        loaded = await self._store.load_for_extraction(key)
        if loaded is None:
            return
        version, content = loaded
        facts = await self._sidecar.extract(content)
        self._sidecar_answered()
        result = await self._store.commit_extraction(key, version, facts)
        if result.still_pending:
            self.notify_item(key)
        if result.dirty_topics:
            self.notify_topics(key[0], result.dirty_topics)

    async def _consolidate(self, user_id: str, topic: str) -> None:
        state = await self._store.load_topic(user_id, topic)
        keys = tuple(f.fact_key for f in state.facts)
        if len(keys) < MIN_FACTS or keys == state.summary_keys:
            text = None
        else:
            text = await self._sidecar.consolidate(state.facts)
            self._sidecar_answered()
        if not await self._store.commit_topic(user_id, topic, state.gen, keys, text):
            self.notify_topics(user_id, [topic])
