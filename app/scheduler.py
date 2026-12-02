"""Decides which sidecar call runs next. Pure bookkeeping: no I/O, no asyncio, and no clock
(callers pass `now`).

Work waits in three lanes. A lane is a line of FIFO queues that take turns:

- live: one queue per (user, source) holding BULK_THRESHOLD items or fewer
- bulk: the same queues while they hold more, i.e. a backfill or a replay
- consolidate: one queue per user of topics whose debounce has run out

Each next_job call takes the next slot in CYCLE (live, live, live, bulk, bulk, consolidate),
exactly one slot per call. If the slot's lane has nothing ready it falls back to another lane,
in the order FALLBACK gives: an empty extraction slot goes to the other extraction lane before
consolidation, and an empty consolidate slot goes to live, then bulk. So:

- while any item waits, summaries get at most one call in six (a summary built while its
  user's items still wait is mostly rebuilt soon after), and every call when none waits;
- live gets at least three calls in six whenever it has work, so a live item waits only a few
  calls behind a backfill;
- a backfill gets at least two calls in six while live work keeps arriving.

next_job returns None only if nothing is ready in any lane.
"""

from __future__ import annotations

import heapq
import math
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Any

from app.model import ItemKey

QueueId = tuple[str, str]  # (user_id, source_id)
TopicKey = tuple[str, str]  # (user_id, topic)


@dataclass(frozen=True)
class ExtractJob:
    key: ItemKey


@dataclass(frozen=True)
class ConsolidateJob:
    user_id: str
    topic: str


Job = ExtractJob | ConsolidateJob


@dataclass
class _Marks:
    first: float  # first mark since the topic was last dispatched
    last: float


class Scheduler:
    BULK_THRESHOLD = 32
    QUIET_S = 0.5  # a topic is ready once it has gone this long without a mark,
    MAX_WAIT_S = 5.0  # or this long after its first mark, however often it is marked
    CYCLE = ("live", "live", "live", "bulk", "bulk", "consolidate")
    FALLBACK = {  # the lanes a slot tries, in order
        "live": ("live", "bulk", "consolidate"),
        "bulk": ("bulk", "live", "consolidate"),
        "consolidate": ("consolidate", "live", "bulk"),
    }

    def __init__(self) -> None:
        # Each lane maps a queue's id to the queue. The lane's order is the order queues take
        # turns in, and a queue leaves its lane when it empties. live and bulk are keyed by
        # (user_id, source_id) and hold ItemKeys; consolidate is keyed by user_id and holds topics.
        self._lanes: dict[str, OrderedDict[Any, deque]] = {
            "live": OrderedDict(),
            "bulk": OrderedDict(),
            "consolidate": OrderedDict(),
        }
        self._turn = 0  # index into CYCLE

        self._queued: set[ItemKey] = set()
        self._running_items: set[ItemKey] = set()
        self._added_while_running: set[ItemKey] = set()

        self._dirty: dict[TopicKey, _Marks] = {}
        self._running_topics: set[TopicKey] = set()
        # A min-heap of (ready_at, user_id, topic), one entry per mark. An entry whose topic was
        # marked again since is stale; it is skipped when it comes up.
        self._timers: list[tuple[float, str, str]] = []

    def add_item(self, key: ItemKey) -> None:
        if key in self._queued:
            return
        if key in self._running_items:
            self._added_while_running.add(key)  # done() queues it again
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
            if job.key in self._queued:  # queued again since the run ended: keep its place
                return
            self._enqueue(job.key, front=True)
        else:
            key = (job.user_id, job.topic)
            self._running_topics.discard(key)
            # It sat out its debounce before the failed call, so a first mark at -inf keeps it
            # ready whatever marks come next.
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
            if key in self._dirty:  # marked while it ran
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
            heapq.heappop(self._timers)  # stale, or the topic is running and done() sets a new one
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
        self._update_lane(queue_id)

    def _update_lane(self, queue_id: QueueId) -> None:
        """Move a queue that crossed BULK_THRESHOLD to the back of the other lane."""
        live, bulk = self._lanes["live"], self._lanes["bulk"]
        if queue_id in live and len(live[queue_id]) > self.BULK_THRESHOLD:
            bulk[queue_id] = live.pop(queue_id)
        elif queue_id in bulk and len(bulk[queue_id]) <= self.BULK_THRESHOLD:
            live[queue_id] = bulk.pop(queue_id)

    def _take_item(self, lane: str) -> ExtractJob | None:
        if not self._lanes[lane]:
            return None
        queue_id, key = _take_turn(self._lanes[lane])
        self._update_lane(queue_id)
        self._queued.remove(key)
        self._running_items.add(key)
        return ExtractJob(key)

    def _take_topic(self, now: float) -> ConsolidateJob | None:
        lane = self._lanes["consolidate"]
        while lane:
            user_id, topic = _take_turn(lane)
            key = (user_id, topic)
            # Not ready if it was marked again after joining the lane. That mark's timer
            # brings it back.
            if self._is_ready(key, now):
                del self._dirty[key]
                self._running_topics.add(key)
                return ConsolidateJob(user_id, topic)
        return None

    def _wake_topics(self, now: float) -> None:
        """Move topics whose debounce has run out into their user's queue in the consolidate lane."""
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


def _take_turn(lane: OrderedDict) -> tuple[Any, Any]:
    """Pop the head of the queue whose turn it is, and send that queue to the back of the line."""
    queue_id, queue = lane.popitem(last=False)
    head = queue.popleft()
    if queue:
        lane[queue_id] = queue
    return queue_id, head
