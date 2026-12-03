"""Load test for the performance floor, against the running compose stack.

The floor: with 200,000 items across 500 users, ingest sustains at least 200 events/s and
recall p95 stays under 150 ms; a live event is recallable within 5 s (p95) even while a
20,000-item backfill runs for another source; and the service converges within 10 s plus 1 s
per 100 events (the harness's convergence deadline).

The run, with fresh user IDs every time:

1. Main ingest: `items - backfill_items` upserts spread evenly over the users and their three
   sources, sent by `concurrency` workers that retry the way the harness's client does.
2. Drain: wait until the sidecar has completed one extraction per acknowledged item, then
   until every user's memories match the harness's reference model.
3. Backfill: `backfill_items` upserts for one user's gdrive source. One second in, `probes`
   live events (gmail, alternating that user and another) go out 0.5 s apart, and each is
   polled with recall every 0.25 s until its fact shows up, as the harness's backfill scenario
   does. Then drain again and check both users.
4. Checks at full scale: exact-fact recall hits, list pagination cost, the heavy user's reads.

With --probes-during-main, `probes` live events also go out during the main ingest, starting
`probe_start_s` in, the same way as in step 3. They go to `probe_users` extra users (two, as in the
harness) that get no other items, so each probe's (user, source) queue holds only probes. They
measure how long a live event waits while the ingest is spread over every user and source, not
concentrated in one backfill. With `--probe-users` equal to `--probes`, every probe has a queue of
its own, so no probe waits behind an earlier one.
--rate paces the main ingest at that many events/s; without it the writers send as fast as they
can. A paced run cannot show how fast the service ingests, so its verdict skips the ingest check.

A separate process samples recall at `recall_rate` requests/s from the first event to the end
of step 3. It is open loop (a slow reply does not delay the next request), and it is not the
process that sends events, so the sender's CPU use cannot inflate the read latencies.

Run from the repo root with the stack up (Python from the venv, which has aiohttp and the kit):
    .venv/bin/python scripts/loadtest.py --users 500 --items 200000 --concurrency 32
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import multiprocessing as mp
import os
import random
import secrets
import statistics
import sys
import time
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable

import aiohttp
from harness_lib.checks import compare_user, convergence_deadline, facts_in_text
from harness_lib.reference import expected_state
from harness_lib.workload import PROJECTS, SOURCES, Event, Workload

WINDOW_S = 10.0
WRITE_DEADLINE_S = 180.0  # the harness's: a write not acknowledged by then is an error
PROBE_TIMEOUT_S = 60.0  # the harness's poller gives up after this
MIN_GATED_SAMPLES = math.ceil(100 / (100 - 95))  # the smallest n whose nearest-rank p95 is not the maximum
JSON_HEADERS = {"Content-Type": "application/json"}
ItemKey = tuple[str, str, str]


def _q(part: str) -> str:
    return urllib.parse.quote(part, safe="")


def pct(values: Iterable[float], p: float) -> float:
    """The p-th percentile by nearest rank, as the harness computes its p95."""
    s = sorted(values)
    return s[max(0, math.ceil(p / 100 * len(s)) - 1)] if s else math.nan


def ms(seconds: float) -> str:
    return f"{1000 * seconds:.1f} ms"


class Writer:
    """Sends writes the way the harness's client does: 429, 5xx and connection errors are
    retried with backoff (50 ms doubling to 2 s, jittered) until acknowledged; any other 4xx,
    or no acknowledgement within 180 s, is an error."""

    def __init__(self, session: aiohttp.ClientSession, base_url: str):
        self.session = session
        self.base_url = base_url
        self.acks: list[float] = []
        self.retries = 0
        self.statuses: Counter = Counter()
        self.errors: list[str] = []

    async def send(self, event: Event) -> bool:
        body = json.dumps(event.to_json())
        deadline = time.monotonic() + WRITE_DEADLINE_S
        delay = 0.05
        while True:
            try:
                async with self.session.post(self.base_url + "/v1/events", data=body, headers=JSON_HEADERS) as resp:
                    raw = await resp.read()
                    self.statuses[resp.status] += 1
                    if 200 <= resp.status < 300:
                        self.acks.append(time.monotonic())
                        return True
                    if 400 <= resp.status < 500 and resp.status != 429:
                        self.errors.append(f"{event.key}: {resp.status} {raw[:200]!r}")
                        return False
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.statuses[type(exc).__name__] += 1
            if time.monotonic() > deadline:
                self.errors.append(f"{event.key}: not acknowledged within {WRITE_DEADLINE_S:.0f}s")
                return False
            self.retries += 1
            await asyncio.sleep(delay * (0.5 + random.random()))
            delay = min(2 * delay, 2.0)

    async def send_all(
        self, events: Iterable[Event], concurrency: int, stop_at: float | None = None, rate: float | None = None
    ) -> list[Event]:
        """Send `events` with `concurrency` workers; with `rate`, event i goes out no earlier than
        i / rate seconds after the start."""
        it = enumerate(events)
        start = time.monotonic()
        acked: list[Event] = []

        async def worker() -> None:
            for i, event in it:
                if rate:
                    await asyncio.sleep(max(0.0, start + i / rate - time.monotonic()))
                if stop_at is not None and time.monotonic() >= stop_at:
                    return
                if await self.send(event):
                    acked.append(event)

        await asyncio.gather(*(worker() for _ in range(concurrency)))
        return acked


def recall_sampler(base_url: str, rate: float, queries: dict[str, list[str]], stop, conn) -> None:
    try:
        samples, skipped = asyncio.run(_sample_recall(base_url, rate, queries, stop))
    except KeyboardInterrupt:  # Ctrl+C reaches the whole process group; the parent reports it
        return
    conn.send({"samples": samples, "skipped": skipped, "cpu_s": time.process_time()})
    conn.close()


async def _sample_recall(base_url: str, rate: float, queries: dict[str, list[str]], stop) -> tuple[list, int]:
    rng = random.Random()
    users = sorted(queries)
    samples: list[tuple[float, float, int, int]] = []
    tasks: set[asyncio.Task] = set()
    skipped = 0
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout, connector=aiohttp.TCPConnector(limit=0)) as session:

        async def one(user: str, text: str) -> None:
            start = time.monotonic()
            status, n = -1, -1
            try:
                url = f"{base_url}/v1/users/{_q(user)}/recall?q={_q(text)}&k=10"
                async with session.get(url) as resp:
                    body = await resp.json(content_type=None)
                    status = resp.status
                    if status == 200:
                        n = len(body["memories"])
            except Exception:
                status = -1
            samples.append((start, time.monotonic() - start, status, n))

        next_at = time.monotonic()
        while not stop.is_set():
            now = time.monotonic()
            if now < next_at:
                await asyncio.sleep(next_at - now)
                continue
            next_at += 1.0 / rate
            if len(tasks) >= 200:
                skipped += 1
                continue
            user = rng.choice(users)
            task = asyncio.create_task(one(user, rng.choice(queries[user])))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        await asyncio.gather(*tasks)
    return samples, skipped


@dataclass
class Probes:
    """Live probes sent by LoadTest.start_probes. `latencies` fills in as the polls find them."""

    users: tuple[str, ...]
    events: list[Event] = field(default_factory=list)
    sent: list[tuple[int, str, float, int]] = field(default_factory=list)  # (index, user, acked at, unextracted)
    latencies: dict[int, float] = field(default_factory=dict)  # by probe index
    found: list[tuple[float, int]] = field(default_factory=list)  # (at, unextracted then)
    polls: list[asyncio.Task] = field(default_factory=list)


class LoadTest:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.base_url = args.base_url.rstrip("/")
        self.sidecar_url = args.sidecar_url.rstrip("/")
        seed = args.seed if args.seed is not None else secrets.randbelow(2**31)
        self.seed = seed
        self.rng = random.Random(seed)
        self.run_id = f"lt{secrets.token_hex(3)}"
        self.workload = Workload(self.rng, self.run_id)
        self.users = [self.workload.user_id(i) for i in range(args.users)]
        self.pools = {u: self.workload.fact_pool(args.topics, args.facts_per_topic) for u in self.users}
        self.items: dict[str, dict[ItemKey, str]] = {u: {} for u in self.users}
        self.probe_users: list[str] = []
        if args.probes_during_main:
            self.probe_users = [self.workload.user_id(args.users + i) for i in range(args.probe_users)]
            self.items.update({u: {} for u in self.probe_users})
        self.expected: dict[str, object] = {}
        self.phases: list[tuple[str, float, float]] = []
        self.stats: list[tuple[float, dict]] = []
        self.out: dict = {"run_id": self.run_id, "seed": seed, "args": vars(args), "cpus": os.cpu_count()}

    def main_events(self, n: int) -> list[Event]:
        owners = [self.users[i % len(self.users)] for i in range(n)]
        self.rng.shuffle(owners)
        wl = self.workload
        return [
            wl.upsert(wl.new_item_key(u, self.rng.choice(SOURCES)), 1, wl.pick_facts(self.pools[u])) for u in owners
        ]

    def record(self, events: Iterable[Event]) -> None:
        for event in events:
            self.items[event.user_id][event.key] = event.content
            self.expected.pop(event.user_id, None)

    async def http_json(self, session: aiohttp.ClientSession, method: str, url: str, body: dict | None = None):
        async with session.request(method, url, json=body) as resp:
            return resp.status, await resp.json(content_type=None)

    async def poll_stats(self, session: aiohttp.ClientSession) -> None:
        while True:
            try:
                _, stats = await self.http_json(session, "GET", self.sidecar_url + "/admin/stats")
                self.stats.append((time.monotonic(), stats))
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                pass
            await asyncio.sleep(1.0)

    def latest(self, key: str) -> int:
        return self.stats[-1][1][key] if self.stats else 0

    async def wait_idle(self, session: aiohttp.ClientSession) -> None:
        for _ in range(60):
            _, a = await self.http_json(session, "GET", self.sidecar_url + "/admin/stats")
            await asyncio.sleep(2.0)
            _, b = await self.http_json(session, "GET", self.sidecar_url + "/admin/stats")
            if (a["extract_calls"], a["consolidate_calls"]) == (b["extract_calls"], b["consolidate_calls"]):
                return
            print("waiting: the service is still calling the sidecar for earlier work", flush=True)
        raise SystemExit("the service never went idle; is another load running?")

    async def wait_extracted(self, target: int, since: float, limit_s: float) -> float | None:
        while time.monotonic() - since < limit_s:
            if self.latest("extract_completed") >= target:
                return self.stats[-1][0] - since
            await asyncio.sleep(0.5)
        return None

    async def list_all(
        self, session: aiohttp.ClientSession, user: str, limit: int = 1000
    ) -> tuple[list[dict], list[float]]:
        memories: list[dict] = []
        cursor = None
        latencies = []
        while True:
            url = f"{self.base_url}/v1/users/{_q(user)}/memories?limit={limit}"
            if cursor:
                url += f"&cursor={_q(cursor)}"
            t0 = time.monotonic()
            async with session.get(url) as resp:
                body = await resp.json(content_type=None)
                if resp.status != 200:
                    raise RuntimeError(f"list {user}: {resp.status} {body}")
            latencies.append(time.monotonic() - t0)
            memories.extend(body["memories"])
            cursor = body["next_cursor"]
            if not cursor:
                return memories, latencies

    def expected_state(self, user: str):
        if user not in self.expected:
            self.expected[user] = expected_state(self.items[user])
        return self.expected[user]

    async def check_user(self, session: aiohttp.ClientSession, user: str) -> list[str]:
        try:
            memories, _ = await self.list_all(session, user, limit=500)  # the harness's page size
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
            return [f"{user}: {exc!r}"]
        return compare_user(user, self.expected_state(user), memories)

    async def wait_converged(
        self, session: aiohttp.ClientSession, users: list[str], since: float, deadline_s: float
    ) -> tuple[bool, float, list[str]]:
        """(converged, seconds from `since`, problems), polled as the harness's
        wait_for_convergence does: every user on every pass, one list call at a time, then a
        pause of up to 1 s, from the last acknowledgement until a pass finds no problem."""
        while True:
            problems: list[str] = []
            for user in users:
                problems.extend(await self.check_user(session, user))
            elapsed = time.monotonic() - since
            if not problems:
                return True, elapsed, []
            if elapsed >= deadline_s:
                return False, elapsed, problems[:20]
            await asyncio.sleep(min(1.0, max(0.0, deadline_s - elapsed)))

    async def recall(
        self, session: aiohttp.ClientSession, user: str, text: str, k: int = 10
    ) -> tuple[list[dict], float, int]:
        t0 = time.monotonic()
        async with session.get(f"{self.base_url}/v1/users/{_q(user)}/recall?q={_q(text)}&k={k}") as resp:
            raw = await resp.read()
            latency = time.monotonic() - t0
            if resp.status != 200:
                raise RuntimeError(f"recall {user}: {resp.status} {raw[:200]!r}")
        return json.loads(raw)["memories"], latency, len(raw)

    async def drain_and_converge(
        self, session, label: str, users: list[str], phase_start: float, sent_end: float, n_events: int
    ) -> dict:
        deadline = convergence_deadline(n_events)
        target = sum(len(v) for v in self.items.values())
        drained_task = asyncio.create_task(self.wait_extracted(target, sent_end, limit_s=max(2 * deadline, 120.0)))
        ok, converged_s, problems = await self.wait_converged(session, users, sent_end, deadline)
        drained = await drained_task
        print(f"[{label}] extraction drained {drained:.1f} s after the last ack" if drained is not None
              else f"[{label}] extraction did NOT drain", flush=True)
        print(f"[{label}] converged: {ok} after {converged_s:.1f} s (deadline {deadline:.0f} s)", flush=True)
        for p in problems[:5]:
            print(f"    {p}")
        out = {"drained_s": drained, "converged": ok, "converged_s": converged_s,
               "deadline_s": deadline, "problems": problems}
        out["sidecar"] = self.phase_sidecar(label, phase_start, sent_end, sent_end + (drained or converged_s),
                                            sent_end + converged_s)
        return out

    def stats_at(self, t: float) -> dict:
        before = [s for at, s in self.stats if at <= t]
        return before[-1] if before else self.stats[0][1]

    def phase_sidecar(self, label: str, start: float, drain_start: float, drain_end: float, end: float) -> dict:
        a, b = self.stats_at(start), self.stats_at(end)
        extractions = b["extract_completed"] - a["extract_completed"]
        rebuilds = b["consolidate_completed"] - a["consolidate_completed"]
        windows = []
        samples = [(t, s) for t, s in self.stats if drain_start <= t <= drain_end]
        if samples:
            t0, s0 = samples[0]
            for t, s in samples:
                if t - t0 >= 60:
                    ext = s["extract_completed"] - s0["extract_completed"]
                    cons = s["consolidate_completed"] - s0["consolidate_completed"]
                    windows.append({"calls_per_s": (ext + cons) / (t - t0), "extract_per_s": ext / (t - t0)})
                    t0, s0 = t, s
        share = rebuilds / (extractions + rebuilds) if extractions + rebuilds else math.nan
        line = (f"[{label}] sidecar, first send to converged: {extractions} extractions, {rebuilds} consolidations "
                f"({100 * share:.1f}% of completed calls)")
        if windows:
            calls = sorted(w["calls_per_s"] for w in windows)
            ext = sorted(w["extract_per_s"] for w in windows)
            line += (f"; drain, per full 60 s window: completed calls/s median {statistics.median(calls):.1f} "
                     f"[{calls[0]:.1f}..{calls[-1]:.1f}], extractions/s median {statistics.median(ext):.1f} "
                     f"[{ext[0]:.1f}..{ext[-1]:.1f}]")
        print(line, flush=True)
        return {"extractions": extractions, "consolidations": rebuilds, "consolidation_share": share,
                "drain_windows": windows}

    async def run(self) -> dict:
        args = self.args
        n_backfill = min(args.backfill_items, args.items)
        main = self.main_events(args.items - n_backfill)
        heavy, other = self.users[0], self.users[1 % len(self.users)]
        wl = self.workload
        backfill = [wl.upsert(wl.new_item_key(heavy, "gdrive"), 1, wl.pick_facts(self.pools[heavy]))
                    for _ in range(n_backfill)]
        print(f"run {self.run_id} (seed {self.seed}): {len(self.users)} users, {len(main)} main + "
              f"{len(backfill)} backfill items, concurrency {args.concurrency}; {os.cpu_count()} CPUs", flush=True)

        timeout = aiohttp.ClientTimeout(total=60)
        write_conn = aiohttp.TCPConnector(limit=args.concurrency + args.probes + 8)
        async with aiohttp.ClientSession(timeout=timeout, connector=write_conn) as wsession, \
                aiohttp.ClientSession(timeout=timeout, connector=aiohttp.TCPConnector(limit=64)) as rsession:
            await self.wait_idle(rsession)
            await self.http_json(rsession, "POST", self.sidecar_url + "/admin/stats/reset", {})
            poller = asyncio.create_task(self.poll_stats(rsession))
            writer = Writer(wsession, self.base_url)

            ctx = mp.get_context("spawn")
            stop = ctx.Event()
            parent_conn, child_conn = ctx.Pipe(duplex=False)
            queries = {u: [f for topic in self.pools[u] for f in topic] for u in self.users}
            sampler = ctx.Process(target=recall_sampler,
                                  args=(self.base_url, args.recall_rate, queries, stop, child_conn), daemon=True)
            sampler.start()
            child_conn.close()  # the child holds its own copy; now recv() sees EOF if the child dies

            cpu0, t0 = time.process_time(), time.monotonic()
            stop_at = t0 + args.duration_s if args.duration_s else None
            sent_at: list[tuple[float, float]] = []

            async def send_main() -> list[Event]:
                acked = await writer.send_all(main, args.concurrency, stop_at, args.rate)
                sent_at.append((time.monotonic(), time.process_time()))
                return acked

            sender = asyncio.create_task(send_main())
            probes = None
            if self.probe_users:
                await asyncio.sleep(args.probe_start_s)
                probes = await self.start_probes(writer, rsession, tuple(self.probe_users), amount=8_000_000)
            acked = await sender
            t1, cpu1 = sent_at[0]
            self.record(acked)
            self.phases.append(("main ingest", t0, t1))
            self.out["main"] = self.ingest_summary("main ingest", writer.acks, t0, t1, len(acked),
                                                   cpu_s=cpu1 - cpu0)

            last_write, n_events = t1, len(acked)
            if probes:
                self.record(probes.events)
                last_write = max([t1] + [at for _, _, at, _ in probes.sent])
                n_events += len(probes.events)
            converge = self.drain_and_converge(rsession, "main", self.users + self.probe_users, t0, last_write,
                                               n_events)
            if probes:
                converged, _ = await asyncio.gather(converge, asyncio.gather(*probes.polls))
                self.out["main"]["live_probes"] = self.probe_summary("main", probes, t0)
            else:
                converged = await converge
            self.out["main"].update(converged)
            t2 = time.monotonic()
            self.phases.append(("main drain", t1, t2))

            if backfill:
                self.out["backfill"] = await self.backfill_phase(writer, rsession, backfill, heavy, other)
            stop.set()
            try:
                child = parent_conn.recv()
            except EOFError:
                sampler.join()
                raise SystemExit(f"the recall sampler process died (exit code {sampler.exitcode})") from None
            sampler.join()

            self.out["checks"] = await self.final_checks(rsession, heavy)
            poller.cancel()

        self.out["recall_sampler"] = self.recall_summary(child)
        self.out["sidecar"] = self.sidecar_summary()
        self.out["writes"] = {"statuses": {str(k): v for k, v in writer.statuses.items()},
                              "retries": writer.retries, "errors": writer.errors[:20],
                              "n_errors": len(writer.errors)}
        print(f"[writes] replies {dict(writer.statuses)}, retries {writer.retries}, errors {len(writer.errors)}")
        return self.out

    def ingest_summary(self, label: str, acks: list[float], t0: float, t1: float, n: int, cpu_s: float) -> dict:
        span = t1 - t0
        n_windows = max(1, math.ceil(span / WINDOW_S))
        counts = [0] * n_windows
        for a in acks:
            if t0 <= a <= t1:
                counts[min(n_windows - 1, int((a - t0) / WINDOW_S))] += 1
        widths = [min(WINDOW_S, span - i * WINDOW_S) for i in range(n_windows)]
        windows = [round(c / w, 1) if w > 0 else 0.0 for c, w in zip(counts, widths)]
        full = windows[:-1] if len(windows) > 1 else windows
        rate = n / span if span else math.nan
        print(f"[{label}] {n} events acked in {span:.1f} s: {rate:.1f} events/s "
              f"(10 s windows: min {min(full):.0f}, median {statistics.median(full):.0f}, max {max(full):.0f}); "
              f"sender CPU {cpu_s:.1f} s ({100 * cpu_s / span:.0f}% of one core)", flush=True)
        print(f"[{label}] events/s per 10 s window: {' '.join(f'{w:.0f}' for w in windows)}", flush=True)
        return {"events": n, "seconds": span, "events_per_s": rate, "windows_per_s": windows,
                "sender_cpu_s": cpu_s}

    async def start_probes(self, writer: Writer, rsession, users: tuple[str, ...], amount: int) -> Probes:
        """Send `probes` live events 0.5 s apart, to `users` in turn, each a new gmail item with a
        unique fact, as the harness's backfill scenario does. Each is polled with recall from its
        acknowledgement, then every 0.25 s, until its fact shows up. Returns once the last probe is
        sent; the polls go on in `Probes.polls`."""
        wl = self.workload
        probes = Probes(users=users)

        async def poll(i: int, user: str, fact: str, acked_at: float) -> None:
            while time.monotonic() - acked_at < PROBE_TIMEOUT_S:
                try:
                    results, _, _ = await self.recall(rsession, user, fact)
                except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError):
                    results = []
                if any(fact in facts_in_text(str(m.get("text", ""))) for m in results):
                    probes.latencies[i] = time.monotonic() - acked_at
                    acked_so_far = len(writer.acks)
                    try:
                        _, stats = await self.http_json(rsession, "GET", self.sidecar_url + "/admin/stats")
                        probes.found.append((time.monotonic(), acked_so_far - stats["extract_completed"]))
                    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError):
                        pass
                    return
                await asyncio.sleep(0.25)
            probes.latencies[i] = PROBE_TIMEOUT_S

        for i in range(self.args.probes):
            user = users[i % len(users)]
            fact = wl.fact("project", self.rng.choice(PROJECTS), amount=amount + i)
            event = wl.upsert(wl.new_item_key(user, "gmail"), 1, [fact])
            if await writer.send(event):
                acked_at = time.monotonic()
                probes.events.append(event)
                # The sidecar's counters are polled once a second, so this backlog lags by up to 1 s.
                probes.sent.append((i, user, acked_at, len(writer.acks) - self.latest("extract_completed")))
                probes.polls.append(asyncio.create_task(poll(i, user, fact, acked_at)))
            await asyncio.sleep(0.5)
        return probes

    def probe_summary(self, label: str, probes: Probes, phase_t0: float) -> dict:
        """Call once every poll has ended."""
        latencies = [probes.latencies[i] for i, *_ in probes.sent]
        by_user = {u: sorted(probes.latencies[i] for i, user, *_ in probes.sent if user == u) for u in probes.users}
        last_found = max(probes.found, default=(math.nan, -1))
        out = {
            "latencies_s": sorted(latencies), "by_user_s": by_user,
            "p50_s": pct(latencies, 50), "p95_s": pct(latencies, 95), "max_s": max(latencies, default=math.nan),
            "in_send_order": [{"user": user, "acked_s": at - phase_t0, "latency_s": probes.latencies[i],
                               "unextracted_at_ack": backlog} for i, user, at, backlog in probes.sent],
            "last_found_s": last_found[0] - phase_t0, "unextracted_when_last_found": last_found[1],
        }
        print(f"[{label}] live probes: {len(latencies)} recallable after p50 {out['p50_s']:.2f} s, "
              f"p95 {out['p95_s']:.2f} s, max {out['max_s']:.2f} s", flush=True)
        print(f"[{label}] live probes in send order, as acknowledged s into the phase -> s to recallable "
              f"(acknowledged items not yet extracted at the ack): "
              + ", ".join(f"{p['acked_s']:.1f}->{p['latency_s']:.2f} ({p['unextracted_at_ack']})"
                          for p in out["in_send_order"]), flush=True)
        return out

    async def backfill_phase(self, writer: Writer, rsession, backfill: list[Event], heavy: str, other: str) -> dict:
        args = self.args
        n_before = len(writer.acks)
        t0 = time.monotonic()
        sent_at: list[float] = []

        async def send_backfill() -> list[Event]:
            acked = await writer.send_all(backfill, args.concurrency)
            sent_at.append(time.monotonic())
            return acked

        sender = asyncio.create_task(send_backfill())
        await asyncio.sleep(1.0)
        probes = await self.start_probes(writer, rsession, (heavy, other), amount=9_000_000)
        acked = await sender
        await asyncio.gather(*probes.polls)
        t1 = time.monotonic()
        self.record(acked)
        self.record(probes.events)
        self.phases.append(("backfill", t0, t1))
        summary = self.ingest_summary("backfill sends", writer.acks[n_before:], t0, sent_at[0], len(acked),
                                      cpu_s=math.nan)
        live = self.probe_summary("backfill", probes, t0)
        summary["live_latencies_s"] = live["latencies_s"]
        summary["live_latencies_by_user_s"] = {"backfill user": live["by_user_s"][heavy],
                                               "other user": live["by_user_s"][other]}
        summary["live_p50_s"], summary["live_p95_s"] = live["p50_s"], live["p95_s"]
        summary["unextracted_when_last_probe_found"] = live["unextracted_when_last_found"]
        last_probe_ack = probes.sent[-1][2] if probes.sent else t0
        print(f"[backfill] the last probe was acknowledged {last_probe_ack - t0:.1f} s into the backfill, whose "
              f"sends took {sent_at[0] - t0:.1f} s; when the last probe was found ({live['last_found_s']:.1f} s in), "
              f"{live['unextracted_when_last_found']} acknowledged items were not yet extracted", flush=True)
        last_write = max(sent_at[0], last_probe_ack)
        summary.update(await self.drain_and_converge(rsession, "backfill", [heavy, other], t0, last_write,
                                                     len(acked) + len(probes.events)))
        self.phases.append(("backfill drain", t1, time.monotonic()))
        return summary

    async def final_checks(self, session, heavy: str) -> dict:
        rng = random.Random(self.seed)
        out: dict = {}
        light = [u for u in self.users if u != heavy and self.items[u]] or [heavy]

        hits, misses, lat = 0, [], []
        for user in rng.sample(light, min(200, len(light))):
            atomics = sorted(self.expected_state(user).atomics.values(), key=lambda a: a.fact_key)
            text = rng.choice(atomics).text
            results, latency, _ = await self.recall(session, user, text, k=5)
            lat.append(latency)
            if any(text in facts_in_text(str(m.get("text", ""))) for m in results):
                hits += 1
            else:
                misses.append((user, text))
        out["exact_recall"] = {"hits": hits, "tries": hits + len(misses), "misses": misses[:5],
                               "p50_ms": 1000 * pct(lat, 50), "p95_ms": 1000 * pct(lat, 95)}
        print(f"[checks] exact-fact recall in top 5: {hits}/{hits + len(misses)} "
              f"(quiet service: p50 {ms(pct(lat, 50))}, p95 {ms(pct(lat, 95))})")

        sizes, one_page, paged_total, paged_page, n_pages = [], [], [], [], []
        for user in rng.sample(light, min(20, len(light))):
            memories, _ = await self.list_all(session, user, limit=1000)
            sizes.append(len(memories))
            t0 = time.monotonic()
            _, pages = await self.list_all(session, user, limit=500)
            one_page.append(time.monotonic() - t0)
            t0 = time.monotonic()
            _, pages = await self.list_all(session, user, limit=50)
            paged_total.append(time.monotonic() - t0)
            paged_page.extend(pages)
            n_pages.append(len(pages))
        out["list"] = {"memories_per_user": sizes, "limit500_p50_ms": 1000 * pct(one_page, 50),
                       "limit500_max_ms": 1000 * max(one_page), "limit50_pages_median": statistics.median(n_pages),
                       "limit50_page_p50_ms": 1000 * pct(paged_page, 50),
                       "limit50_total_p50_ms": 1000 * pct(paged_total, 50)}
        print(f"[checks] memories per user ({len(sizes)} users): min {min(sizes)}, "
              f"median {statistics.median(sizes)}, max {max(sizes)}; "
              f"list limit=500: p50 {ms(pct(one_page, 50))}; limit=50: "
              f"{statistics.median(n_pages)} pages, {ms(pct(paged_page, 50))} per page, "
              f"{ms(pct(paged_total, 50))} for all")

        memories, pages = await self.list_all(session, heavy, limit=1000)
        heavy_lat, sizes_b = [], []
        facts = [f for topic in self.pools[heavy] for f in topic]
        for _ in range(20):
            _, latency, nbytes = await self.recall(session, heavy, rng.choice(facts))
            heavy_lat.append(latency)
            sizes_b.append(nbytes)
        lineage = max((len(m["lineage"]["items"]) for m in memories), default=0)
        out["heavy_user"] = {"items": len(self.items[heavy]), "memories": len(memories),
                             "max_lineage_items": lineage, "list_ms": 1000 * sum(pages),
                             "recall_p50_ms": 1000 * pct(heavy_lat, 50), "recall_max_ms": 1000 * max(heavy_lat),
                             "recall_bytes_median": statistics.median(sizes_b)}
        print(f"[checks] heavy user: {len(self.items[heavy])} items, {len(memories)} memories, largest lineage "
              f"{lineage} items; list {ms(sum(pages))}; recall p50 {ms(pct(heavy_lat, 50))}, "
              f"max {ms(max(heavy_lat))}, {statistics.median(sizes_b) / 1000:.0f} kB per reply")
        return out

    def recall_summary(self, child: dict) -> dict:
        samples = child["samples"]
        out = {"skipped": child["skipped"], "sampler_cpu_s": child["cpu_s"], "phases": {}}
        errors = sum(1 for s in samples if s[2] != 200)
        phases = list(self.phases)
        if phases:
            main = next((p for p in phases if p[0] == "main ingest"), None)
            if main:
                _, lo, hi = main
                phases.append(("main ingest, last quarter", hi - (hi - lo) / 4, hi))
            phases.append(("whole run", phases[0][1], max(p[2] for p in self.phases)))
        for name, lo, hi in phases:
            lat = [s[1] for s in samples if lo <= s[0] < hi and s[2] == 200]
            if not lat:
                continue
            row = {"n": len(lat), "rate_per_s": len(lat) / (hi - lo), "p50_ms": 1000 * pct(lat, 50),
                   "p95_ms": 1000 * pct(lat, 95), "p99_ms": 1000 * pct(lat, 99), "max_ms": 1000 * max(lat)}
            out["phases"][name] = row
            print(f"[recall] {name:26s} n={row['n']:6d} ({row['rate_per_s']:.1f}/s)  p50 {row['p50_ms']:6.1f} ms"
                  f"  p95 {row['p95_ms']:6.1f} ms  p99 {row['p99_ms']:6.1f} ms  max {row['max_ms']:6.1f} ms")
        out["errors"] = errors
        print(f"[recall] errors {errors}, skipped {child['skipped']}, sampler CPU {child['cpu_s']:.1f} s")
        return out

    def sidecar_summary(self) -> dict:
        final = self.stats[-1][1] if self.stats else {}
        print(f"[sidecar] totals since the reset: {final}")
        return {"final": final}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base-url", default="http://localhost:8080")
    parser.add_argument("--sidecar-url", default="http://localhost:7070")
    parser.add_argument("--users", type=int, default=500)
    parser.add_argument("--items", type=int, default=200_000, help="total items, the backfill included")
    parser.add_argument("--concurrency", type=int, default=32, help="writers in flight, as the harness's 32 threads")
    parser.add_argument("--duration-s", type=float, default=None, help="stop the main ingest after this long")
    parser.add_argument("--backfill-items", type=int, default=20_000)
    parser.add_argument("--probes", type=int, default=20)
    parser.add_argument("--probes-during-main", action="store_true",
                        help="also send the live probes during the main ingest, to two users with no other items")
    parser.add_argument("--probe-users", type=int, default=2,
                        help="with --probes-during-main, how many extra users the probes go to in turn")
    parser.add_argument("--probe-start-s", type=float, default=1.0,
                        help="with --probes-during-main, how far into the main ingest the probes start")
    parser.add_argument("--rate", type=float, default=None,
                        help="pace the main ingest at this many events/s (default: as fast as the writers go)")
    parser.add_argument("--recall-rate", type=float, default=20.0, help="recall requests per second, throughout")
    parser.add_argument("--topics", type=int, default=10, help="topics per user (fact pool)")
    parser.add_argument("--facts-per-topic", type=int, default=40, help="facts per topic (fact pool)")
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--out", help="write the results here as JSON")
    args = parser.parse_args()

    try:
        results = asyncio.run(LoadTest(args).run())
    except KeyboardInterrupt:
        print("interrupted; no results", file=sys.stderr)
        return 130
    if args.out:
        with open(args.out, "w") as f:
            json.dump(results, f, indent=1, default=str)
    return 0 if verdict(results) else 1


def verdict(results: dict) -> bool:
    main, backfill = results["main"], results.get("backfill")
    sends = [main] + ([backfill] if backfill else [])
    ack_rate = sum(p["events"] for p in sends) / sum(p["seconds"] for p in sends)
    paced = results.get("args", {}).get("rate")
    checks: list[tuple[str, bool | None]] = [
        (f"ingest {ack_rate:.0f} events/s acknowledged (not gated: paced at {paced:g}/s)", None) if paced
        else (f"ingest {ack_rate:.0f} events/s acknowledged (floor 200)", ack_rate >= 200)
    ]
    windows = results["recall_sampler"]["phases"]
    send_windows = ["main ingest"] + (["backfill"] if backfill else [])
    samples = {name: 0 for name in send_windows} | {name: row["n"] for name, row in windows.items()}
    p95s = {name: windows[name]["p95_ms"] for name, n in samples.items() if n >= MIN_GATED_SAMPLES}
    if p95s:
        worst = max(p95s, key=p95s.get)
        checks.append((f"recall p95 {p95s[worst]:.1f} ms in the worst window, {worst} "
                       f"(whole run {p95s.get('whole run', math.nan):.1f} ms; floor 150 ms)", p95s[worst] < 150))
    checks += [(f"recall p95, {name} (not gated, n={n})", False if name in send_windows else None)
               for name, n in samples.items() if n < MIN_GATED_SAMPLES]
    checks += [
        (f"no write errors ({results['writes']['n_errors']})", not results["writes"]["n_errors"]),
        (f"recall errors {results['recall_sampler']['errors']}", not results["recall_sampler"]["errors"]),
        (f"main ingest converged after {main['converged_s']:.0f} s (deadline {main['deadline_s']:.0f} s)",
         main["converged"]),
    ]
    probes = main.get("live_probes")
    if probes:
        checks.append((f"live events recallable during the main ingest, p95 {probes['p95_s']:.2f} s (floor 5 s)",
                       probes["p95_s"] <= 5.0))
    if backfill:
        checks += [
            (f"live events recallable during the backfill, p95 {backfill['live_p95_s']:.2f} s (floor 5 s)",
             backfill["live_p95_s"] <= 5.0),
            (f"backfill converged after {backfill['converged_s']:.0f} s (deadline {backfill['deadline_s']:.0f} s)",
             backfill["converged"]),
        ]
    for text, ok in checks:
        print(f"[floor] {'SKIP' if ok is None else 'PASS' if ok else 'FAIL'}  {text}")
    return all(ok or ok is None for _, ok in checks)


if __name__ == "__main__":
    sys.exit(main())
