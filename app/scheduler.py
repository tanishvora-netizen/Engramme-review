"""Decides which sidecar call runs next. Pure bookkeeping: no I/O, no asyncio, and no clock
(callers pass `now`). A queue gets one `live` turn when it becomes non-empty and then drains in
`bulk`, so an event that starts a queue waits behind other new queues, never a round of every
backlog. An event that joins a queue already in `bulk` waits for that queue's turns there."""

from __future__ import annotations

import heapq
import math
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Any

from app.model import ItemKey

TopicKey = tuple[str, str]


@dataclass(frozen=True)
class ExtractJob:
    key: ItemKey


@dataclass(frozen=True)
class ConsolidateJob:
    user_id: str
    topic: str


Job = ExtractJob | ConsolidateJob


@dataclass(frozen=True)
class _Marks:
    first: float
    last: float


class Scheduler:
    """A (user, source) queue sits in `live` until its first turn after it becomes non-empty. If it
    still holds items, it then waits at the back of `bulk` until it empties, so a backlog spread over
    many queues shares the `bulk` turns instead of delaying the events that start new queues."""

    QUIET_S = 0.5
    MAX_WAIT_S = 5.0
    CYCLE = ("live", "live", "live", "bulk", "bulk", "consolidate")
    FALLBACK = {
        "live": ("live", "bulk", "consolidate"),
        "bulk": ("bulk", "live", "consolidate"),
        "consolidate": ("consolidate", "live", "bulk"),
    }

    def __init__(self) -> None:
        self._lanes: dict[str, OrderedDict[Any, deque]] = {
            "live": OrderedDict(),
            "bulk": OrderedDict(),
            "consolidate": OrderedDict(),
        }
        self._turn = 0

        self._queued: set[ItemKey] = set()
        self._running_items: set[ItemKey] = set()
        self._added_while_running: set[ItemKey] = set()

        self._dirty: dict[TopicKey, _Marks] = {}
        self._running_topics: set[TopicKey] = set()
        self._timers: list[tuple[float, str, str]] = []

    def add_item(self, key: ItemKey) -> None:
        if key in self._queued:
            return
        if key in self._running_items:
            self._added_while_running.add(key)
            return
        self._enqueue(key)

    def mark_topic(self, user_id: str, topic: str, now: float) -> None:
        key = (user_id, topic)
        marks = self._dirty.get(key)
        self._dirty[key] = _Marks(first=marks.first if marks else now, last=now)
        self._set_timer(key)

    def next_job(self, now: float) -> Job | None:
        self._wake_topics(now)
        slot = self.CYCLE[self._turn]
        self._turn = (self._turn + 1) % len(self.CYCLE)
        for lane in self.FALLBACK[slot]:
            job = self._take_topic(now) if lane == "consolidate" else self._take_item(lane)
            if job is not None:
                return job
        return None

    def requeue_front(self, job: Job, now: float) -> None:
        """Put a job whose call failed back at the front of its queue. Call it instead of done():
        it ends the run too."""
        if isinstance(job, ExtractJob):
            self._running_items.discard(job.key)
            self._added_while_running.discard(job.key)
            if job.key in self._queued:
                return
            self._enqueue(job.key, front=True)
        else:
            key = (job.user_id, job.topic)
            self._running_topics.discard(key)
            # first=-inf: the topic already sat out its debounce, so it stays ready whatever marks come next.
            self._dirty[key] = _Marks(first=-math.inf, last=now)
            self._lanes["consolidate"].setdefault(job.user_id, deque()).appendleft(job.topic)

    def done(self, job: Job) -> None:
        if isinstance(job, ExtractJob):
            self._running_items.discard(job.key)
            if job.key in self._added_while_running:
                self._added_while_running.remove(job.key)
                self._enqueue(job.key)
        else:
            key = (job.user_id, job.topic)
            self._running_topics.discard(key)
            if key in self._dirty:
                self._set_timer(key)

    def next_ready_at(self, now: float) -> float | None:
        """The earliest time a dirty topic is ready, or None if no topic can become ready.

        Returns `now` when a topic already waits in the consolidate lane. Timers of topics marked
        again or running are stale; they are discarded here.
        """
        self._wake_topics(now)
        if self._lanes["consolidate"]:
            return now
        while self._timers:
            at, user_id, topic = self._timers[0]
            if self._is_ready((user_id, topic), at):
                return at
            heapq.heappop(self._timers)
        return None

    def size(self) -> int:
        """Queued items plus dirty topics. Running jobs are the engine's to count."""
        return len(self._queued) + len(self._dirty)

    def _enqueue(self, key: ItemKey, front: bool = False) -> None:
        queue_id = key[:2]
        lane = self._lanes["bulk"] if queue_id in self._lanes["bulk"] else self._lanes["live"]
        queue = lane.setdefault(queue_id, deque())
        if front:
            queue.appendleft(key)
        else:
            queue.append(key)
        self._queued.add(key)

    def _take_item(self, lane: str) -> ExtractJob | None:
        if not self._lanes[lane]:
            return None
        _, key = _take_turn(self._lanes[lane], rejoin=self._lanes["bulk"])
        self._queued.remove(key)
        self._running_items.add(key)
        return ExtractJob(key)

    def _take_topic(self, now: float) -> ConsolidateJob | None:
        lane = self._lanes["consolidate"]
        while lane:
            user_id, topic = _take_turn(lane, rejoin=lane)
            key = (user_id, topic)
            # A topic marked again since it joined the lane is dropped here; that mark's timer adds it back.
            if self._is_ready(key, now):
                del self._dirty[key]
                self._running_topics.add(key)
                return ConsolidateJob(user_id, topic)
        return None

    def _wake_topics(self, now: float) -> None:
        lane = self._lanes["consolidate"]
        while self._timers and self._timers[0][0] <= now:
            _, user_id, topic = heapq.heappop(self._timers)
            if self._is_ready((user_id, topic), now) and topic not in lane.get(user_id, ()):
                lane.setdefault(user_id, deque()).append(topic)

    def _set_timer(self, key: TopicKey) -> None:
        heapq.heappush(self._timers, (self._ready_at(key), *key))

    def _ready_at(self, key: TopicKey) -> float:
        marks = self._dirty[key]
        return min(marks.last + self.QUIET_S, marks.first + self.MAX_WAIT_S)

    def _is_ready(self, key: TopicKey, at: float) -> bool:
        return key in self._dirty and key not in self._running_topics and self._ready_at(key) <= at


def _take_turn(lane: OrderedDict, rejoin: OrderedDict) -> tuple[Any, Any]:
    """Pop the head of the first queue in `lane`. A queue that still holds items goes to the back of `rejoin`."""
    queue_id, queue = lane.popitem(last=False)
    head = queue.popleft()
    if queue:
        rejoin[queue_id] = queue
    return queue_id, head
