"""Drives the running service through the scenarios the video walkthrough shows.

Run from the repo root with the compose stack up (Python from the venv, which has aiohttp and
the starter kit):

    .venv/bin/python scripts/demo.py <step> [--url http://localhost:8080]

Steps, in the order `all` runs them:

    shared-fact           two sources state one fact: one memory, both items in its lineage
    edit                  an edit re-derives the summary; facts still stated keep their IDs
    live-during-backfill  a live event is recallable within seconds while 20,000 items drain
    forget                delete one source of a shared fact, then the other
    reconnect             a deleted item stays forgotten through disconnect, reconnect, replay
    crash                 SIGKILL mid-backfill: nothing acknowledged is lost, and it converges

Each step creates its own user (demo-<step>-<random>), so any step can be re-run without
resetting the database. What the service should hold after each write comes from the public
harness's reference model. `crash` runs `docker compose` in the repo root, so run it on the
machine that hosts the stack.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import secrets
import sys
import textwrap
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import aiohttp
from harness_lib.checks import compare_user, facts_in_text
from harness_lib.reference import Reference
from harness_lib.workload import Event, Workload

REPO = Path(__file__).resolve().parent.parent
POLL_S = 0.1
REPORT_EVERY_S = 3.0
SETTLE_TIMEOUT_S = 30.0
WRITE_DEADLINE_S = 120.0  # long enough to retry a write across an app restart
REQUEST_TIMEOUT_S = 30.0
COMPOSE_TIMEOUT_S = 120.0
BACKFILL_ITEMS = 20_000
CRASH_ITEMS = 3_000
CRASH_KILL_AFTER = 1_000  # acknowledgements before the kill
# A wrongly accepted event would wait in a one-item live queue, which the scheduler serves within
# a few calls even while a backfill drains, so its extraction would land in well under a second.
# 5 s also covers several retries of a failed call (backoff doubles from 50 ms).
HOLD_S = 5.0

SHARED_FACT = "Ana is leading the Atlas project."
LIVE_FACT = "Omar is flying to Lima on March 3."
ATLAS_DOC = "Ben joined the Atlas project. The Atlas project budget is 120000 dollars."
DRIVE_DOCS = {
    "doc-1": "Ana is leading the Atlas project. Ben joined the Atlas project.",
    "doc-2": "Chen is flying to Osaka on May 3. The hotel in Osaka is booked for May 3.",
    "doc-3": "The Atlas project deadline is March 14.",
}
OSAKA_EDIT = "Chen is flying to Osaka on May 5. The hotel in Osaka is booked for May 5."


class DemoFailed(Exception):
    """A step did not see what it expected. main() prints it without a traceback."""


# Output. Colour only on a terminal, so a saved transcript stays plain text.

_COLOUR = sys.stdout.isatty() and "NO_COLOR" not in os.environ


def _style(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOUR else text


def bold(text: str) -> str:
    return _style("1", text)


def dim(text: str) -> str:
    return _style("2", text)


def green(text: str) -> str:
    return _style("32", text)


def red(text: str) -> str:
    return _style("31", text)


def caption(text: str) -> None:
    print("\n" + bold("> " + text))


def note(text: str) -> None:
    print("  " + text)


def outcome(text: str) -> None:
    print("\n" + green("= " + text))


def short(memory_id: str) -> str:
    return memory_id[:14]  # the kind prefix and 8 hex digits: unique enough to tell them apart


def lineage_items(memory: dict) -> list[str]:
    return sorted(f"{i['source_id']}/{i['item_id']}" for i in memory["lineage"]["items"])


def lineage_text(memory: dict, limit: int = 4) -> str:
    items = lineage_items(memory)
    shown = ", ".join(items[:limit])
    return shown if len(items) <= limit else f"{shown} and {len(items) - limit:,} more"


def show(memories: list[dict]) -> None:
    """Atomics as one line each (id, text, lineage), then summaries."""
    if not memories:
        note(dim("(no memories)"))
        return
    atomics = sorted((m for m in memories if m["kind"] == "atomic"), key=lambda m: (m["topic"], m["text"]))
    width = max((len(m["text"]) for m in atomics), default=0)
    for memory in atomics:
        note(f"{short(memory['id'])}  {memory['text']:<{width}}  {dim('<- ' + lineage_text(memory))}")
    for memory in sorted((m for m in memories if m["kind"] == "summary"), key=lambda m: m["topic"]):
        show_summary(memory)


def show_summary(summary: dict) -> None:
    indent = " " * 18  # lines up with the text column of show()
    first, *rest = textwrap.wrap(summary["text"], 84)
    note(f"{short(summary['id'])}  {first}")
    for line in rest:
        print(indent + line)
    members = ", ".join(short(m) for m in sorted(summary["lineage"]["memories"]))
    print(indent + dim(f"merges {members}"))
    print(indent + dim(f"<- {lineage_text(summary)}"))


def atomic_with_text(memories: list[dict], text: str) -> dict:
    for memory in memories:
        if memory["kind"] == "atomic" and memory["text"] == text:
            return memory
    raise DemoFailed(f"no memory states {text!r}")


def summary_of(memories: list[dict], topic: str) -> dict:
    for memory in memories:
        if memory["kind"] == "summary" and memory["topic"] == topic:
            return memory
    raise DemoFailed(f"no summary for topic {topic}")


def items_in_lineage(memories: list[dict], source_id: str) -> set[str]:
    return {i["item_id"] for m in memories for i in m["lineage"]["items"] if i["source_id"] == source_id}


# Waiting. A check returns None once satisfied, or else a reason that says what is still missing.

Check = Callable[[], Awaitable[str | None]]


async def wait_until(what: str, check: Check, timeout_s: float = SETTLE_TIMEOUT_S, poll_s: float = POLL_S) -> float:
    """Poll `check` until it is satisfied and return how many seconds that took. A long wait
    prints the check's reason every few seconds; a timeout fails the step with it."""
    print(f"  waiting for {what} ...", end="", flush=True)
    start = time.monotonic()
    next_report = REPORT_EVERY_S
    reported = False
    while True:
        reason = await check()
        elapsed = time.monotonic() - start
        if reason is None:
            print(f"  ok after {elapsed:.1f} s" if reported else f" ok ({elapsed:.2f} s)")
            return elapsed
        if elapsed >= timeout_s:
            print(("  " if reported else " ") + red("timed out"))
            raise DemoFailed(f"gave up after {timeout_s:.0f} s waiting for {what}: {reason}")
        if elapsed >= next_report:
            if not reported:
                print()
            print(dim(f"    {elapsed:5.1f} s  {reason}"))
            reported = True
            next_report += REPORT_EVERY_S
        await asyncio.sleep(poll_s)


async def hold(what: str, check: Check, seconds: float = HOLD_S) -> None:
    """Check for `seconds` that `check` stays satisfied. Showing that something does not come
    back needs a window: a wrongly accepted event would only surface after its extraction."""
    print(f"  checking for {seconds:.0f} s that {what} ...", end="", flush=True)
    deadline = time.monotonic() + seconds
    reads = 0
    while time.monotonic() < deadline:
        reason = await check()
        reads += 1
        if reason is not None:
            print(" " + red("no"))
            raise DemoFailed(f"{what} stopped holding: {reason}")
        await asyncio.sleep(POLL_S)
    print(f" ok ({reads} reads)")


def _q(part: str) -> str:
    return quote(part, safe="")


class Service:
    """The HTTP API. Writes are retried until acknowledged, as a source would retry them (that
    carries them across an app restart); reads fail the step on any unexpected status."""

    def __init__(self, session: aiohttp.ClientSession, url: str):
        self._session = session
        self.url = url.rstrip("/")
        self.retried_writes = 0

    async def send(self, event: Event) -> None:
        await self._write("POST", "/v1/events", event.to_json())

    async def forget(self, user_id: str, source_id: str, item_id: str) -> None:
        await self._write("DELETE", f"/v1/users/{_q(user_id)}/items/{_q(source_id)}/{_q(item_id)}")

    async def set_connected(self, user_id: str, source_id: str, connected: bool) -> None:
        action = "connect" if connected else "disconnect"
        await self._write("POST", f"/v1/users/{_q(user_id)}/sources/{_q(source_id)}/{action}")

    async def recall(self, user_id: str, query: str, k: int = 5) -> list[dict]:
        body = await self._read(f"/v1/users/{_q(user_id)}/recall", q=query, k=k)
        return body["memories"]

    async def memory(self, user_id: str, memory_id: str) -> dict | None:
        return await self._read(f"/v1/users/{_q(user_id)}/memories/{_q(memory_id)}", allow_404=True)

    async def memories(self, user_id: str) -> list[dict]:
        found: list[dict] = []
        cursor = None
        while True:
            page = {"limit": 1000} | ({"cursor": cursor} if cursor else {})
            body = await self._read(f"/v1/users/{_q(user_id)}/memories", **page)
            found += body["memories"]
            cursor = body["next_cursor"]
            if cursor is None:
                return found

    async def health(self) -> str:
        """The health endpoint's status code, or why nothing answered."""
        try:
            async with self._session.get(self.url + "/v1/health", timeout=aiohttp.ClientTimeout(total=2)) as resp:
                return str(resp.status)
        except aiohttp.ClientConnectorError as exc:
            return "connection refused" if isinstance(exc.os_error, ConnectionRefusedError) else str(exc.os_error)
        except (aiohttp.ClientError, TimeoutError) as exc:
            return f"no answer ({type(exc).__name__})"

    async def _write(self, method: str, path: str, body: dict | None = None) -> None:
        deadline = time.monotonic() + WRITE_DEADLINE_S
        delay = 0.05
        while True:
            try:
                async with self._session.request(method, self.url + path, json=body) as resp:
                    if 200 <= resp.status < 300:
                        return
                    if resp.status < 500 and resp.status != 429:
                        raise DemoFailed(f"{method} {path} returned {resp.status}: {(await resp.text())[:200]}")
            except (aiohttp.ClientError, TimeoutError):
                pass  # the app is down or restarting: retry
            if time.monotonic() > deadline:
                raise DemoFailed(f"{method} {path} was not acknowledged within {WRITE_DEADLINE_S:.0f} s")
            self.retried_writes += 1
            await asyncio.sleep(delay * random.uniform(0.5, 1.5))
            delay = min(2 * delay, 2.0)

    async def _read(self, path: str, allow_404: bool = False, **params) -> dict | None:
        async with self._session.get(self.url + path, params=params) as resp:
            if resp.status == 404 and allow_404:
                return None
            if resp.status != 200:
                raise DemoFailed(f"GET {path} returned {resp.status}: {(await resp.text())[:200]}")
            return await resp.json()


def declared_policy() -> str:
    return json.loads((REPO / "takehome.json").read_text())["redelete_policy"]


class DemoUser:
    """A fresh user for one step. Each acknowledged write is also applied to the harness's
    reference model, which then says exactly what the service should hold."""

    def __init__(self, service: Service, step: str):
        self.id = f"demo-{step}-{secrets.token_hex(3)}"
        self.service = service
        self.reference = Reference(declared_policy())

    def event(self, source_id: str, item_id: str, content: str, version: int = 1) -> Event:
        occurred_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        return Event(self.id, source_id, item_id, version, "upsert", content, occurred_at)

    async def upsert(self, source_id: str, item_id: str, content: str, version: int = 1) -> None:
        event = self.event(source_id, item_id, content, version)
        await self.service.send(event)
        self.reference.apply_event(event)
        note(f"POST   event {source_id}/{item_id} v{version}  " + dim(f'"{content}"'))

    async def send_all(self, events: list[Event], concurrency: int, acks: list[tuple[float, Event]]) -> None:
        """Send with `concurrency` writers, appending (time acknowledged, event) to `acks`."""
        remaining = iter(events)

        async def writer() -> None:
            for event in remaining:
                await self.service.send(event)
                acks.append((time.monotonic(), event))
                self.reference.apply_event(event)

        await asyncio.gather(*(writer() for _ in range(concurrency)))

    async def forget(self, source_id: str, item_id: str) -> None:
        await self.service.forget(self.id, source_id, item_id)
        self.reference.user_delete((self.id, source_id, item_id))
        note(f"DELETE item {source_id}/{item_id}")

    async def disconnect(self, source_id: str) -> None:
        await self.service.set_connected(self.id, source_id, False)
        self.reference.disconnect(self.id, source_id)
        note(f"POST   disconnect {source_id}")

    async def connect(self, source_id: str) -> None:
        await self.service.set_connected(self.id, source_id, True)
        self.reference.connect(self.id, source_id)
        note(f"POST   connect {source_id}")

    async def memories(self) -> list[dict]:
        return await self.service.memories(self.id)

    async def mismatch(self) -> str | None:
        """None if the service holds exactly what the reference model expects, else the first difference."""
        problems = compare_user(self.id, self.reference.user_state(self.id), await self.memories())
        return problems[0] if problems else None

    async def settled(self) -> list[dict]:
        """Wait until the service holds exactly the expected memories, and return them."""
        await wait_until("the memories to match the expected state", self.mismatch)
        return await self.memories()


def start_step(service: Service, step: str, title: str) -> DemoUser:
    user = DemoUser(service, step)
    print("\n" + bold(f"{step}: {title}"))
    print(dim(f"user {user.id}"))
    return user


def backfill_events(user: DemoUser, source_id: str, count: int) -> list[Event]:
    """Items shaped like the harness's backfill scenario: each states 1 to 5 facts drawn from a
    pool of 6 topics with 8 facts each, plus filler sentences."""
    workload = Workload(random.Random(), user.id)
    pool = workload.fact_pool(6, 8)
    return [
        user.event(source_id, f"doc-{n}", workload.content(workload.pick_facts(pool))) for n in range(1, count + 1)
    ]


async def wait_for_sender(sender: asyncio.Task, acks: list[tuple[float, Event]], total: int, what: str) -> float:
    async def unfinished() -> str | None:
        if sender.done():
            sender.result()  # raises if a write failed
            return None
        return f"{len(acks):,} of {total:,} acknowledged"

    return await wait_until(what, unfinished, timeout_s=600)


async def shared_fact(service: Service) -> None:
    user = start_step(service, "shared-fact", "two sources state one fact, and it becomes one memory")

    caption("Gmail: a message says Ana is leading Atlas")
    await user.upsert("gmail", "msg-1", f"{SHARED_FACT} Thanks for the update.")
    show(await user.settled())

    caption("Calendar: an invite states the same fact, and a deadline")
    await user.upsert("gcal", "evt-1", f"{SHARED_FACT} The Atlas project deadline is March 14.")
    memories = await user.settled()
    show(memories)

    shared = atomic_with_text(memories, SHARED_FACT)
    outcome(f"one memory, {short(shared['id'])}, holds the fact; its lineage lists both items: {lineage_text(shared)}")


async def edit(service: Service) -> None:
    user = start_step(service, "edit", "an edit re-derives the summary, and facts still stated keep their IDs")

    caption("Two items state four Atlas facts, so the topic gets a summary")
    await user.upsert("gmail", "msg-1", f"{SHARED_FACT} Thanks for the update.")
    await user.upsert("gdrive", "doc-1", f"{ATLAS_DOC} The Atlas project deadline is March 14.")
    before = await user.settled()
    show(before)

    caption("gdrive/doc-1 is edited upstream: the deadline moves from March 14 to April 2")
    await user.upsert("gdrive", "doc-1", f"{ATLAS_DOC} The Atlas project deadline is April 2.", version=2)
    after = await user.settled()
    show(after)

    caption("Memory IDs before and after the edit")
    counts = compare_ids(before, after)
    outcome(
        f"facts still stated kept their IDs ({counts['kept']} kept, {counts['removed']} dropped, {counts['new']} new), "
        "and the summary was re-derived under the same ID"
    )


def compare_ids(before: list[dict], after: list[dict]) -> Counter:
    """Print each memory's ID before and after, and count each status. Fails if a fact stated
    both times changed ID."""

    def label(memory: dict) -> str:
        return memory["text"] if memory["kind"] == "atomic" else f"summary of {memory['topic']}"

    old = {label(m): m for m in before}
    new = {label(m): m for m in after}
    labels = sorted(old.keys() | new.keys(), key=lambda name: (name.startswith("summary of "), name))
    width = max(map(len, labels))
    note(dim(f"{'memory':<{width}}  {'before':<14}  after"))
    counts: Counter = Counter()
    for name in labels:
        was, now = old.get(name), new.get(name)
        if was and now and was["id"] != now["id"]:
            status = "ID CHANGED"
        elif was and now and was["kind"] == "summary":
            status = "same ID, text re-derived" if was["text"] != now["text"] else "unchanged"
        elif was and now:
            status = "kept"
        else:
            status = "removed" if was else "new"
        counts[status] += 1
        ids = [short(m["id"]) if m else "-" for m in (was, now)]
        note(f"{name:<{width}}  {ids[0]:<14}  {ids[1]:<14}  {red(status) if status == 'ID CHANGED' else status}")
    if counts["ID CHANGED"]:
        raise DemoFailed("a memory changed ID although its fact is still stated")
    return counts


async def live_during_backfill(service: Service) -> None:
    user = start_step(
        service,
        "live-during-backfill",
        f"a live event is recallable within seconds while a {BACKFILL_ITEMS:,}-item backfill drains",
    )

    caption(f"Drive backfill: {BACKFILL_ITEMS:,} items for this user")
    acks: list[tuple[float, Event]] = []
    sender = asyncio.create_task(user.send_all(backfill_events(user, "gdrive", BACKFILL_ITEMS), 32, acks))
    took = await wait_for_sender(sender, acks, BACKFILL_ITEMS, "the backfill to be acknowledged")
    waiting = BACKFILL_ITEMS - len(items_in_lineage(await user.memories(), "gdrive"))
    note(f"{BACKFILL_ITEMS:,} acknowledged in {took:.1f} s ({BACKFILL_ITEMS / took:,.0f} events/s)")
    note(f"{waiting:,} of them wait for extraction (an item counts once it is in some memory's lineage)")

    caption("Gmail: one live message arrives while the backfill drains")
    await user.upsert("gmail", "msg-1", f"{LIVE_FACT} Sent from my phone.")

    async def not_recalled() -> str | None:
        hits = await service.recall(user.id, LIVE_FACT, k=3)
        return None if any(is_live_hit(h) for h in hits) else "not in the top 3 yet"

    elapsed = await wait_until("recall to return it", not_recalled)
    # Counted just after the hit, so this slightly understates the backlog at that moment.
    waiting = BACKFILL_ITEMS - len(items_in_lineage(await user.memories(), "gdrive"))
    hits = await service.recall(user.id, LIVE_FACT, k=3)
    show([h for h in hits if is_live_hit(h)])
    outcome(
        f"recallable {elapsed:.2f} s after its 2xx, with {waiting:,} of {BACKFILL_ITEMS:,} backfill items "
        "still waiting for extraction (by lineage)"
    )
    note(dim("The backfill keeps draining in the background."))


def is_live_hit(memory: dict) -> bool:
    return memory["text"] == LIVE_FACT and "gmail/msg-1" in lineage_items(memory)


async def forget(service: Service) -> None:
    user = start_step(
        service, "forget", "deleting one source keeps a shared memory; deleting the last removes it at once"
    )

    caption("Gmail and Calendar both say Ana is leading Atlas; with Drive, Atlas has four facts and a summary")
    await user.upsert("gmail", "msg-1", f"{SHARED_FACT} Thanks for the update.")
    await user.upsert("gcal", "evt-1", f"{SHARED_FACT} Looping in the team.")
    await user.upsert("gdrive", "doc-1", f"{ATLAS_DOC} The Atlas project deadline is March 14.")
    memories = await user.settled()
    show(memories)
    shared = atomic_with_text(memories, SHARED_FACT)
    summary_before = summary_of(memories, "project:atlas")

    caption("The user deletes gmail/msg-1, one of the fact's two sources")
    await user.forget("gmail", "msg-1")
    still = await service.memory(user.id, shared["id"])
    if still is None:
        raise DemoFailed(f"{short(shared['id'])} disappeared although gcal/evt-1 still states it")
    if lineage_items(still) != ["gcal/evt-1"]:
        raise DemoFailed(f"{short(shared['id'])} should list only gcal/evt-1 now, but lists {lineage_text(still)}")
    note(f"GET    memory {short(shared['id'])} -> 200")
    show([still])

    caption("The user deletes gcal/evt-1, the fact's last source")
    await user.forget("gcal", "evt-1")
    await check_gone_at_once(service, user, shared["id"], summary_before["id"])

    caption("The Atlas summary is re-derived from the three facts left")
    memories = await user.settled()
    summary_after = summary_of(memories, "project:atlas")
    note("before:")
    show_summary(summary_before)
    note("after:")
    show_summary(summary_after)
    outcome(
        f"the fact went with its last source, and the summary went from {len(summary_before['lineage']['memories'])} "
        f"to {len(summary_after['lineage']['memories'])} facts"
    )


async def check_gone_at_once(service: Service, user: DemoUser, memory_id: str, summary_id: str) -> None:
    """Reads sent right after the delete's 2xx: none may show the forgotten fact."""
    acked = time.monotonic()

    def since() -> str:
        return dim(f"({1000 * (time.monotonic() - acked):.0f} ms after the delete's 2xx)")

    if await service.memory(user.id, memory_id) is not None:
        raise DemoFailed(f"{short(memory_id)} is still readable after its last source was deleted")
    note(f"GET    memory {short(memory_id)} -> 404  {since()}")

    hits = await service.recall(user.id, SHARED_FACT, k=10)
    leaks = [h for h in hits if SHARED_FACT in facts_in_text(h["text"])]
    if leaks:
        raise DemoFailed(f"recall still returns the forgotten fact in {short(leaks[0]['id'])}")
    top = f'top hit "{hits[0]["text"][:48]}"' if hits else "no hits"
    note(f'GET    recall "{SHARED_FACT}" -> no memory states it, {top}  {since()}')

    summary = await service.memory(user.id, summary_id)
    if summary is None:
        note(f"GET    memory {short(summary_id)} (the summary) -> 404: it merged the fact, so it went too  {since()}")
    elif SHARED_FACT in facts_in_text(summary["text"]):
        raise DemoFailed("the summary still states the forgotten fact")
    else:
        note(f"GET    memory {short(summary_id)} (the summary) -> 200, already re-derived without the fact")


async def reconnect(service: Service) -> None:
    user = start_step(service, "reconnect", "a deleted item stays forgotten through disconnect, reconnect and replay")
    policy = declared_policy()

    caption("Drive holds three documents")
    for item_id, content in DRIVE_DOCS.items():
        await user.upsert("gdrive", item_id, content)
    show(await user.settled())

    caption("The user deletes gdrive/doc-2, the Osaka trip")
    await user.forget("gdrive", "doc-2")
    show(await user.settled())

    caption("The user disconnects Drive: its memories are hidden, not deleted")
    await user.disconnect("gdrive")
    show(await user.settled())

    caption("The user reconnects Drive, and Drive replays all three documents")
    await user.connect("gdrive")
    for item_id, content in DRIVE_DOCS.items():
        await user.upsert("gdrive", item_id, content)
    show(await user.settled())
    await hold("nothing from gdrive/doc-2 comes back", user.mismatch)

    caption(f'Drive sends a newer version of doc-2; takehome.json says "redelete_policy": "{policy}"')
    await user.upsert("gdrive", "doc-2", OSAKA_EDIT, version=2)
    memories = await user.settled()
    await hold("the memories still match the expected state", user.mismatch)
    show(memories)
    restored = "doc-2" in items_in_lineage(memories, "gdrive")
    outcome(
        "doc-1 and doc-3 came back on reconnect; doc-2 stayed forgotten through the replay"
        + (", and its newer version restored it" if restored else " and its newer version")
    )


async def crash(service: Service) -> None:
    user = start_step(service, "crash", "SIGKILL mid-backfill loses nothing acknowledged, and processing converges")

    caption(f"Drive backfill: {CRASH_ITEMS:,} items, 16 writes in flight")
    acks: list[tuple[float, Event]] = []
    sender = asyncio.create_task(user.send_all(backfill_events(user, "gdrive", CRASH_ITEMS), 16, acks))

    async def too_few_acks() -> str | None:
        if sender.done():
            sender.result()  # raises if a write failed
        return None if len(acks) >= CRASH_KILL_AFTER else f"{len(acks):,} acknowledged"

    await wait_until(f"{CRASH_KILL_AFTER:,} acknowledgements", too_few_acks)
    extracted = len(items_in_lineage(await user.memories(), "gdrive"))
    note(f"{len(acks):,} acknowledged so far, {extracted:,} extracted")

    caption("Kill the app with SIGKILL while it ingests and extracts")
    await compose("kill", "-s", "SIGKILL", "app")
    # The old process is dead once the command returns: anything acknowledged by then came from it.
    killed_at = time.monotonic()
    before_kill = {event.item_id for at, event in acks if at < killed_at}
    note(f"GET    health -> {await service.health()}")
    note(f"{len(before_kill):,} events were acknowledged before the kill")
    # No write can be acknowledged while the app is down, so a sender that is done now finished first.
    sending = not sender.done()
    if not sending:
        sender.result()  # raises if a write failed
        note(f"the sender had finished all {CRASH_ITEMS:,} writes before the kill, so the kill hit extraction only")

    caption("Restart the app" + ("; the sender keeps retrying the writes it has not had a 2xx for" if sending else ""))
    restarted_at = time.time()
    await compose("up", "-d", "app")
    await wait_until("GET /v1/health to return 200", healthy(service))
    recovered = await recovery_log_line(restarted_at)
    if recovered:
        note(f"app log, counting every user's work: {recovered}")
    if sending:
        await wait_for_sender(sender, acks, CRASH_ITEMS, "the rest of the backfill to be acknowledged")
    note(
        f"{len(acks):,} acknowledged: {len(before_kill):,} before the kill, {len(acks) - len(before_kill):,} after; "
        f"{service.retried_writes:,} write attempts were retried"
    )

    caption("Every acknowledged item reaches memory, and the result matches the reference model")

    async def not_converged() -> str | None:
        memories = await user.memories()
        if not compare_user(user.id, user.reference.user_state(user.id), memories):
            return None
        return f"{len(items_in_lineage(memories, 'gdrive')):,} of {CRASH_ITEMS:,} items extracted"

    await wait_until("the memories to match the reference model", not_converged, timeout_s=300, poll_s=0.5)
    memories = await user.memories()
    missing = before_kill - items_in_lineage(memories, "gdrive")
    if missing:
        example = sorted(missing)[0]
        raise DemoFailed(f"{len(missing)} items acknowledged before the kill are not in memory, e.g. {example}")
    atomics = sum(m["kind"] == "atomic" for m in memories)
    outcome(
        f"all {len(before_kill):,} items acknowledged before the kill are in memory, and the memories of all "
        f"{CRASH_ITEMS:,} items ({atomics} atomic, {len(memories) - atomics} summaries) match the reference model"
    )


def healthy(service: Service) -> Check:
    async def check() -> str | None:
        status = await service.health()
        return None if status == "200" else f"health answered {status}"

    return check


async def compose(*args: str) -> None:
    """Run `docker compose <args>` in the repo root. Prints the command while it waits for it,
    then how long it took. Fails the step if it does not exit within COMPOSE_TIMEOUT_S."""
    command = f"docker compose {' '.join(args)}"
    print(f"  $ {command} ...", end="", flush=True)
    start = time.monotonic()
    try:
        process = await asyncio.create_subprocess_exec(
            "docker", "compose", *args, cwd=REPO, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except FileNotFoundError:
        print(" " + red("failed"))
        raise DemoFailed("docker was not found; the crash step needs the compose stack on this machine") from None
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), COMPOSE_TIMEOUT_S)
    except TimeoutError:
        process.kill()
        await process.wait()
        print(" " + red("timed out"))
        raise DemoFailed(f"{command} did not exit within {COMPOSE_TIMEOUT_S:.0f} s") from None
    if process.returncode != 0:
        print(" " + red("failed"))
        raise DemoFailed(f"{command} failed: {stderr.decode().strip()[-300:]}")
    print(f" done ({time.monotonic() - start:.1f} s)")


async def recovery_log_line(since: float) -> str | None:
    """The restarted app's startup log line that counts the work it found waiting."""
    process = await asyncio.create_subprocess_exec(
        "docker", "compose", "logs", "--no-log-prefix", "--since", str(int(since)), "app",
        cwd=REPO, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), COMPOSE_TIMEOUT_S)
    except TimeoutError:
        process.kill()
        await process.wait()
        return None  # the log line is shown only as context, so skip it
    lines = [line for line in stdout.decode().splitlines() if ": recovered " in line]
    return lines[-1].split(": ", 1)[1] if lines else None


STEPS: dict[str, Callable[[Service], Awaitable[None]]] = {
    "shared-fact": shared_fact,
    "edit": edit,
    "live-during-backfill": live_during_backfill,
    "forget": forget,
    "reconnect": reconnect,
    "crash": crash,
}


async def run(url: str, steps: list[Callable[[Service], Awaitable[None]]]) -> None:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)) as session:
        service = Service(session, url)
        status = await service.health()
        if status != "200":
            raise DemoFailed(f"the health check at {service.url} failed ({status}); is the stack up?")
        for step in steps:
            await step(service)


def main() -> int:
    parser = argparse.ArgumentParser(description="Drive the memory service through the video walkthrough.")
    parser.add_argument("step", choices=[*STEPS, "all"])
    parser.add_argument("--url", default="http://localhost:8080", help="the service's base URL")
    args = parser.parse_args()
    steps = list(STEPS.values()) if args.step == "all" else [STEPS[args.step]]
    try:
        asyncio.run(run(args.url, steps))
    except DemoFailed as exc:
        print("\n" + red(f"FAILED: {exc}"))
        return 1
    except aiohttp.ClientError as exc:
        print("\n" + red(f"FAILED: lost contact with the service at {args.url}: {exc}"))
        return 1
    except TimeoutError:
        print("\n" + red(f"FAILED: the service at {args.url} did not answer within {REQUEST_TIMEOUT_S:.0f} s"))
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
