# Verification: the public harness against `docker compose`

Date: 2026-12-02. Docker Engine 29.9.3, Docker Compose v5.7.1, all on one Linux machine. Runs 1
to 7 and the heavier crash test used app code at commit `cbd6c6f`. The performance work below
changed the sidecar client to open one fresh connection per call (see
[H1](#h1-why-a-sidecar-call-took-166-ms)); run 8 is the harness after that change.

Every run below used the stack as `docker compose up` starts it from the repo root, with no
other setup (detached with `-d` for runs 1 to 6; attached, as a grader runs it, for run 7),
then the harness from the repo root (so `--config takehome.json` and `--compose-dir .`
resolve). The `crash` scenario SIGKILLs every container without
`takehome.persistent=true` (only `app`), waits 0.3 s, runs `docker compose up -d`, four times,
then waits for health and checks convergence.

**Result: every run passed.** 6 full runs of all 8 scenarios (48/48, run 8 after the H1
change), 3 extra `crash` runs, 1 `basic` from an empty database, and 4 runs of a heavier crash
test. No harness failures, so no fixes for them.

One note on this machine only: its network intercepts TLS, so pip inside `docker build` could
not verify PyPI. So the local `python:3.12-slim` tag was pointed at the official image plus this
machine's CA bundle (and `PIP_CERT` pointing at it). The repo's `Dockerfile` is unchanged by
this; on a normal machine `docker compose up` builds it as is.

## How to reproduce

```bash
docker compose up -d --build            # or `docker compose up` in another terminal
starter-kit/harness run --scenario all [--seed N]
starter-kit/harness run --scenario crash
.venv/bin/python scripts/crash_stress.py [seed]   # the heavier crash test below
```

## Runs

Columns: duration of the scenario; events the harness had acknowledged; "converged" is how long
the service took to match the reference model after the step named; sidecar counts are
extract / consolidate calls completed, then 429s, 503s (the sidecar's injected 2% failures,
all retried) and 400s.

### 1. `starter-kit/harness run --scenario all` (random seed 401247): 8/8 passed, 67 s

| Scenario | Result | Duration | Events | Converged | Other | Sidecar ext / cons / 429 / 503 / 400 |
| --- | --- | --- | --- | --- | --- | --- |
| basic | PASS | 1.1s | 45 | after ingest 1.0s | | 45 / 9 / 0 / 0 / 0 |
| dupes | PASS | 3.9s | 969 | after duplicate deliveries 3.1s | | 320 / 43 / 0 / 9 / 0 |
| reorder | PASS | 2.7s | 773 | after out-of-order versions 2.1s | | 184 / 25 / 0 / 4 / 0 |
| cross-source | PASS | 3.3s | 240 | after cross-source ingest 3.1s | 72 facts in several sources | 240 / 18 / 0 / 4 / 0 |
| edit | PASS | 5.5s | 297 | first versions 3.1s; edits 2.1s | | 274 / 32 / 0 / 6 / 0 |
| backfill | PASS | 28.5s | 3020 | after backfill 17.3s | **live events recallable, p95 0.51s** | 3020 / 8 / 0 / 69 / 0 |
| delete | PASS | 5.8s | 268 | ingest 3.1s; deletes and disconnects 0.0s; reconnect and backfill 0.0s | 2632 read probes | 240 / 20 / 0 / 6 / 0 |
| crash | PASS | 16.1s | 524 | after crashes 0.0s | 4 kills | 217 / 19 / 0 / 8 / 0 |

### 2. `starter-kit/harness run --scenario all --seed 1`: 8/8 passed, 69 s

| Scenario | Result | Duration | Events | Converged | Other | Sidecar ext / cons / 429 / 503 / 400 |
| --- | --- | --- | --- | --- | --- | --- |
| basic | PASS | 2.1s | 45 | after ingest 2.0s | | 45 / 9 / 0 / 1 / 0 |
| dupes | PASS | 4.0s | 950 | after duplicate deliveries 3.1s | | 320 / 40 / 0 / 5 / 0 |
| reorder | PASS | 2.7s | 827 | after out-of-order versions 2.1s | | 185 / 26 / 0 / 6 / 0 |
| cross-source | PASS | 3.3s | 240 | after cross-source ingest 3.1s | 72 facts in several sources | 240 / 18 / 0 / 7 / 0 |
| edit | PASS | 5.5s | 302 | first versions 3.1s; edits 2.1s | | 275 / 27 / 0 / 4 / 0 |
| backfill | PASS | 27.3s | 3020 | after backfill 16.1s | **live events recallable, p95 0.31s** | 3020 / 9 / 0 / 57 / 0 |
| delete | PASS | 6.8s | 268 | ingest 3.1s; deletes and disconnects 0.0s; reconnect and backfill 1.0s | 2568 read probes | 240 / 20 / 0 / 4 / 0 |
| crash | PASS | 17.3s | 541 | after crashes 0.0s | 4 kills | 224 / 18 / 0 / 8 / 0 |

### 3. `starter-kit/harness run --scenario all --seed 2`: 8/8 passed, 71 s

| Scenario | Result | Duration | Events | Converged | Other | Sidecar ext / cons / 429 / 503 / 400 |
| --- | --- | --- | --- | --- | --- | --- |
| basic | PASS | 2.1s | 45 | after ingest 2.0s | | 45 / 9 / 0 / 1 / 0 |
| dupes | PASS | 4.0s | 985 | after duplicate deliveries 3.2s | | 320 / 39 / 0 / 8 / 0 |
| reorder | PASS | 2.8s | 814 | after out-of-order versions 2.1s | | 192 / 29 / 0 / 4 / 0 |
| cross-source | PASS | 3.3s | 240 | after cross-source ingest 3.1s | 72 facts in several sources | 240 / 18 / 0 / 4 / 0 |
| edit | PASS | 5.5s | 297 | first versions 3.1s; edits 2.1s | | 273 / 28 / 0 / 10 / 0 |
| backfill | PASS | 28.4s | 3020 | after backfill 17.2s | **live events recallable, p95 0.53s** | 3020 / 9 / 0 / 65 / 0 |
| delete | PASS | 6.8s | 269 | ingest 3.1s; deletes and disconnects 0.0s; reconnect and backfill 1.1s | 2369 read probes | 240 / 20 / 0 / 9 / 0 |
| crash | PASS | 18.1s | 544 | after crashes 0.0s | 4 kills | 214 / 18 / 0 / 4 / 0 |

### 4. `starter-kit/harness run --scenario all --seed 3`: 8/8 passed, 70 s

| Scenario | Result | Duration | Events | Converged | Other | Sidecar ext / cons / 429 / 503 / 400 |
| --- | --- | --- | --- | --- | --- | --- |
| basic | PASS | 2.1s | 45 | after ingest 2.0s | | 45 / 9 / 0 / 1 / 0 |
| dupes | PASS | 5.1s | 968 | after duplicate deliveries 4.2s | | 320 / 42 / 0 / 6 / 0 |
| reorder | PASS | 2.8s | 793 | after out-of-order versions 2.1s | | 185 / 24 / 0 / 7 / 0 |
| cross-source | PASS | 3.4s | 240 | after cross-source ingest 3.1s | 72 facts in several sources | 240 / 18 / 0 / 4 / 0 |
| edit | PASS | 5.6s | 302 | first versions 3.1s; edits 2.1s | | 274 / 30 / 0 / 6 / 0 |
| backfill | PASS | 28.6s | 3020 | after backfill 17.4s | **live events recallable, p95 0.30s** | 3020 / 8 / 0 / 69 / 0 |
| delete | PASS | 5.8s | 262 | ingest 3.1s; deletes and disconnects 0.0s; reconnect and backfill 0.0s | 2307 read probes | 240 / 18 / 0 / 4 / 0 |
| crash | PASS | 16.3s | 553 | after crashes 0.0s | 4 kills | 220 / 19 / 0 / 3 / 0 |

### 5. `starter-kit/harness run --scenario crash`, three times

| Seed | Result | Duration | Events | Converged | Kills | Sidecar ext / cons / 429 / 503 / 400 |
| --- | --- | --- | --- | --- | --- | --- |
| 170029 | PASS | 17.6s | 549 | after crashes 0.0s | 4 | 216 / 18 / 0 / 1 / 0 |
| 360403 | PASS | 15.5s | 521 | after crashes 0.0s | 4 | 214 / 19 / 0 / 6 / 0 |
| 939713 | PASS | 14.1s | 540 | after crashes 0.0s | 4 | 219 / 18 / 0 / 7 / 0 |

### 6. Clean start: `docker compose down -v && docker compose up -d --build && starter-kit/harness run --scenario basic`

PASS (seed 318177), 16 s for the whole command, from deleting the database volume to the end
of the scenario. `basic` converged 2.0 s after ingest; sidecar 45 / 9 / 0 / 0 / 0. So a fresh
machine needs nothing beyond `docker compose up`.

### 7. The grader's exact flow: `docker compose down -v`, then `docker compose up` (attached, in another terminal), then `starter-kit/harness run --scenario all`

8/8 passed (seed 251618), 69 s. The attached `docker compose up` kept running through the four
kills (it printed `app-1 exited with code 137` each time) while the harness's own
`docker compose up -d` restarted `app`.

| Scenario | Result | Duration | Events | Converged | Other | Sidecar ext / cons / 429 / 503 / 400 |
| --- | --- | --- | --- | --- | --- | --- |
| basic | PASS | 2.1s | 45 | after ingest 2.0s | | 45 / 9 / 0 / 0 / 0 |
| dupes | PASS | 5.0s | 931 | after duplicate deliveries 4.2s | | 320 / 42 / 0 / 10 / 0 |
| reorder | PASS | 2.8s | 820 | after out-of-order versions 2.1s | | 184 / 30 / 0 / 6 / 0 |
| cross-source | PASS | 3.3s | 240 | after cross-source ingest 3.1s | 72 facts in several sources | 240 / 18 / 0 / 5 / 0 |
| edit | PASS | 5.5s | 296 | first versions 3.1s; edits 2.1s | | 270 / 28 / 0 / 4 / 0 |
| backfill | PASS | 27.5s | 3020 | after backfill 16.3s | **live events recallable, p95 0.30s** | 3020 / 8 / 0 / 74 / 0 |
| delete | PASS | 5.8s | 273 | ingest 3.1s; deletes and disconnects 0.0s; reconnect and backfill 0.0s | 2598 read probes | 240 / 18 / 0 / 5 / 0 |
| crash | PASS | 16.7s | 541 | after crashes 0.0s | 4 kills | 220 / 18 / 0 / 4 / 0 |

### 8. After the sidecar client change: `starter-kit/harness run --scenario all` (random seed 391975): 8/8 passed

| Scenario | Result | Duration | Events | Converged | Other | Sidecar ext / cons / 429 / 503 / 400 |
| --- | --- | --- | --- | --- | --- | --- |
| basic | PASS | 2.1s | 45 | after ingest 2.0s | | 45 / 9 / 0 / 0 / 0 |
| dupes | PASS | 4.1s | 965 | after duplicate deliveries 3.1s | | 320 / 37 / 0 / 7 / 0 |
| reorder | PASS | 2.9s | 815 | after out-of-order versions 2.1s | | 181 / 25 / 0 / 5 / 0 |
| cross-source | PASS | 3.3s | 240 | after cross-source ingest 3.1s | 71 facts in several sources | 240 / 18 / 0 / 4 / 0 |
| edit | PASS | 4.5s | 294 | first versions 2.1s; edits 2.1s | | 274 / 27 / 0 / 4 / 0 |
| backfill | PASS | 22.1s | 3020 | after backfill 10.9s | **live events recallable, p95 0.30s** | 3020 / 13 / 0 / 65 / 0 |
| delete | PASS | 6.9s | 268 | ingest 3.1s; deletes and disconnects 0.0s; reconnect and backfill 1.0s | 2411 read probes | 240 / 20 / 0 / 2 / 0 |
| crash | PASS | 15.1s | 545 | after crashes 0.0s | 4 kills | 224 / 19 / 0 / 3 / 0 |

`backfill` converged 10.9 s after its 3,000 items, against 16.1 to 17.4 s in runs 1 to 4 and 7:
extraction is faster (see H1).

## A heavier crash test

The public `crash` scenario sends about 500 events, and the service finishes them before the
first kill: the app's startup log shows most of its restarts recovering 0 pending items (once
17 or 18 dirty topics). So it proves the restart path but barely exercises recovery.
`scripts/crash_stress.py` reuses the harness's workload, reference model and process control
to send about 7,000 events (2,400 items, up to 3 versions each, with duplicates), then forget
a fifth of the items and disconnect and reconnect one source, while it SIGKILLs the app six
times. It then checks convergence against the reference exactly as `crash` does.

| Seed | Result | Duration | Events | Converged after crashes | Kills | Pending items recovered at each restart | Sidecar ext / cons / 429 / 503 / 400 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 7 | PASS | 30.9s | 7093 | 12.7s | 6 | 1325, 1537, 1714, 1763, 1828, 1740 | 2227 / 29 / 0 / 54 / 0 |
| 8 | PASS | 30.2s | 7188 | 10.7s | 6 | 1219, 1431, 1831, 1850, 1685, 1152 | 2239 / 28 / 0 / 53 / 0 |
| 9 | PASS | 30.2s | 7157 | 8.5s | 6 | 1638, 1883, 1628, 1241, 1047, 940 | 2251 / 34 / 0 / 53 / 0 |
| 10 | PASS | 30.6s | 7240 | 9.7s | 6 | 1498, 1772, 1851, 1860, 1829, 1453 | 2285 / 32 / 0 / 47 / 0 |

(Seeds 7 to 9 ran from a scratch copy of the script; seed 10 ran `scripts/crash_stress.py`
itself. Each restart also requeued 20 to 24 dirty topics.)

## Other observations

- **Restart to ready takes about 50 ms.** The app logs `starting`, then `recovered N pending
  items and M dirty topics`, then `ready`, 40 to 70 ms apart, even with 1,800 pending items.
- **No connections leak across kills.** After the four kills of run 1 Postgres had 11 client
  connections (the `psql` session that counted them included), and after 30 more kills (runs 2
  to 5 and the first heavier test) 21: each killed app's connections close with it.
- **A Postgres restart under a running app is survived** (not a harness scenario; `db` is
  persistent): after `docker compose restart db`, the next writes returned 200 and were
  extracted. asyncpg logged one warning while it reopened its connections.
- **Stopping.** `app` exits 0 on SIGTERM (`docker compose down`, or Ctrl+C on an attached
  `docker compose up`). The kit's sidecar does not handle SIGTERM as PID 1, so Docker kills
  it after its 10 s grace period (exit 137); that only slows `docker compose down`.
- The sidecar never returned 429 in any run: the service keeps at most 20 calls in flight. This
  held after the H1 change too, in run 8 and in every load-test run below.

## Performance floor

The take-home's floor: with 200,000 items across 500 users on a laptop, ingest sustains at least
200 events/s and recall p95 stays under 150 ms. A live event must be recallable within 5 s
(p95) even while a 20,000-item backfill runs for another source. And the service must converge
within 10 s plus 1 s per 100 events (the harness's deadline, counted from the last
acknowledgement).

**Result: every target met, in one full run of 200,000 items across 500 users.**

| Target | Floor | Measured | What limits it |
| --- | --- | --- | --- |
| Ingest, acknowledged events/s | 200 | **1,695/s** for the main 180,000 (10 s windows 1,610 to 1,769); 1,462/s for the 20,000 backfill | The app's single Python process: 89% to 100% of one core while ingesting |
| Recall p95 (p99), whole run, 35,802 samples | 150 ms | **27.4 ms** (57.0 ms) | Each recall loads all of the user's ~380 memories (12.6 ms of SQL); the rest is queueing in the shared event loop |
| Recall p95 (p99) while the 180,000 were sent | 150 ms | 20.6 ms (34.3 ms) | as above, but users were still small: extraction lags ingest |
| Live event recallable during the 20,000-item backfill, p95 of 20 | 5 s | **0.74 s** (p50 0.36 s, max 0.94 s) | A free slot and one sidecar call (50 to 200 ms); the 0.25 s polling step quantizes it |
| Converged after the main 180,000 events | 1,810 s | **1,536 s** (extraction drained at 1,515 s) | Sidecar slots: 148 completed calls/s, of which consolidation took about 30% at first and 13% to 19% later (24% overall) |
| Converged after the backfill (20,020 events) | 210 s | **134 s** (drained at 133 s) | Sidecar slots, nearly all spent on extraction (137 items/s) |

Machine: 4 vCPUs (Intel Xeon @ 2.10 GHz), 15 GiB RAM, no swap, Linux 6.18, Docker Engine 29.9.3,
Compose v5.7.1. The load generator ran on the same machine, outside Docker, so the numbers
include its CPU use. Load average 1.1 at the start (the harness had just run).

### How to reproduce

```bash
docker compose up -d --build
.venv/bin/python scripts/loadtest.py --users 500 --items 200000 --concurrency 32 --seed 2026 --out results.json
```

It prints each number above and ends with a PASS or FAIL line per target. It takes about 31
minutes, almost all of it waiting for extraction. `--duration-s N` stops the main ingest after
N seconds, for shorter runs.

### What the load test does

`scripts/loadtest.py` builds its workload with the harness's `Workload` and checks the end state
with the harness's reference model and `compare_user`. User IDs are new on every run.

1. **Main ingest.** 180,000 upserts, 360 per user, each to a random one of the three sources,
   sent by 32 concurrent writers. A writer retries a 429, a 5xx or a connection error, as the
   harness's client does. Each user has 10 topics of 40 facts, so a user ends with about 380
   memories, about one per item. (The harness's scenarios draw from at most 48 facts a user.)
2. **Drain.** Wait until the sidecar has completed one extraction per acknowledged item (every
   item is a new version 1, so each is extracted exactly once). Then list every user's memories
   and compare them with the reference model until all 500 match. In this run that check
   started only once extraction had drained, and re-checked only the users that still
   differed, 8 at a time. The harness polls from the last acknowledgement and re-checks every
   user on every pass, one at a time, so it keeps the service busier during the whole drain
   (our 500-user check alone took Postgres to 1.9 cores). The 15% convergence margin below may
   therefore be optimistic. The script now polls the way the harness does.
3. **Backfill.** 20,000 upserts for one user's `gdrive`. One second in, 20 live events go out
   0.5 s apart to `gmail`, alternating the backfill's user and another user. Each is polled with
   recall every 0.25 s until its fact comes back. This is the harness's `backfill` scenario
   with 20,000 items instead of 3,000. Then drain and check both users again.
4. **Checks.** Exact-fact recall for 200 users; list cost; the backfill user's reads.

A separate process samples recall 20 times a second from the first event to the end of step 3:
a random user, one of that user's facts as the query, `k=10`. It is open loop, so a slow reply
does not delay the next request. It is not the process that sends events, so the sender's CPU
use cannot inflate read latencies.

The 200,000 items are split 180,000 + 20,000 so that the live probes run as the floor
describes them: a quiet source while another source backfills. During the main drain every
source holds about 120 queued items, and a new event waits behind its own source's queue (each
queue is FIFO).

### Did it measure what we think?

- **Every write landed.** 200,020 events (the 20 probes included), all answered 200, no retries,
  no errors. The sidecar completed exactly 200,020 extractions, one per item.
- **The end state is right.** All 500 users matched the reference model after the main drain,
  and the backfill phase's two users after the backfill. Exact-fact recall found the fact in the
  top 5 for 200 of 200 users.
- **Every read was real.** 35,802 recall samples at 20.0/s, no errors, none skipped. Each reply
  was parsed.
- **The load generator was not the limit.** The sender used 36% of one core while the app
  used 89% to 100% of one. The recall sampler used 28 CPU-seconds over the run.
- **The run started clean.** The script waits until the sidecar sees no calls for 2 s, then
  resets the sidecar's counters.
- **One full run.** It is not repeated (31 minutes). The calibration runs below show the
  spread: two runs of 40,000 items with different seeds converged at 364.7 s and 364.5 s.

### Ingest: 1,695 events/s, bound by the app's one process

An acknowledged event is one Postgres transaction (insert the item, record the source,
commit). The app runs it in one Python process. During the main ingest the app container used
89% to 100% of one core (docker stats, every 5 s). A separate profiled run (py-spy, 40,000
items, not one of the reported runs) found the event loop 96% busy, split into: the event loop
and socket reads, asyncpg's protocol included, about 40%; aiohttp parsing, routing and answering
requests 24%; the background extraction and consolidation jobs 17%; `post_event` 10% (half of it
in `Store.ingest`); and asyncpg resetting each connection on its release to the pool 7%. No
single piece dominates. Postgres used about one core during ingest. The floor needs 200/s; this
is 8.5 times that.

Ingest gets slower when extraction gets faster: both share the one event loop. Before the H1
change the same 30,000-item calibration acknowledged 2,200/s; after it, 1,762/s.

### Recall: 27.4 ms p95, bound by loading every memory of the user

A recall loads every visible memory of the user in one SQL statement (12.6 ms in Postgres for a
user with 365 memories), scores them in Python (4 to 9 ms) and returns the top 10. Users here
hold 373 to 384 memories.

| Window | Samples | p50 | p95 | p99 | max |
| --- | --- | --- | --- | --- | --- |
| Main ingest (106 s) | 2,125 | 13.1 ms | 20.6 ms | 34.3 ms | 179.0 ms |
| Main ingest, last quarter | 531 | 13.5 ms | 21.3 ms | 27.3 ms | 51.8 ms |
| Main drain, convergence checks included (1,537 s) | 30,726 | 14.5 ms | 24.5 ms | 55.8 ms | 257.1 ms |
| Backfill sends and probes (14 s) | 273 | 44.5 ms | 68.0 ms | 90.6 ms | 113.7 ms |
| Backfill drain (134 s) | 2,678 | 22.0 ms | 33.4 ms | 52.6 ms | 593.9 ms |
| Whole run | 35,802 | 15.0 ms | 27.4 ms | 57.0 ms | 593.9 ms |

Recall shares the app's one event loop with ingest and the 20 extraction jobs, so its tail is
queueing behind them. During the main ingest users were still small: extraction lags ingest,
and only about 10,600 of the 180,000 items had been extracted when the ingest ended. So that
window measures recall on users with few memories. The backfill window is the only one with
both full-size users and writes in flight (1,460/s). Its p95 of 68 ms, against 24.5 ms in the
main drain, is unexplained: no measurement here isolates the cause. It is not the backfill
user's own recall: during those 14 s almost none of its 20,000 items had been extracted, and
its backer rows are written only at extraction, so its recall was still ordinary-sized. The
594 ms maximum, in the backfill drain, is most likely a sample that drew the backfill user
late in its drain, when its recall approached the 0.65 s measured below.

**The backfill user's reads are slow.** That user ends with 20,370 items, 421 memories and
summaries whose lineage lists up to 2,706 items. Its recall took 624 ms (p50 of 20) and listing
its memories 799 ms. `EXPLAIN ANALYZE` puts 654 ms in Postgres: 530 ms of it is the summaries'
lineage, where each of the 11 summaries rescans all 56,878 of the user's backer rows (about
47 ms each, spilled to temporary files at the default 4 MB `work_mem`). The floor's users have
about 400 items, and the harness's `backfill` user 3,000, so the floor does not reach this. A
user with tens of thousands of items would wait more than the 150 ms budget for every read.

**List pagination** costs a full load per page: the service loads every visible memory and then
slices the page. For a user with about 380 memories, `limit=500` (one page) took 22 ms (p50 of
20 users); `limit=50` took 8 pages of 18 ms, 152 ms in all. That is fine at this size and grows
with pages times memories.

### Live events: 0.74 s p95 during a 20,000-item backfill

A live event's queue holds one item, so the scheduler serves it within the next few calls: the
cycle gives three turns in six to such queues, ahead of the backfill's queue. Then one sidecar
call (50 to 200 ms) and the commit. The poller recalls right after the acknowledgement and then
every 0.25 s, and a recall took about 45 ms in this window (p50 of the sampled recalls). So the
latencies are quantized by poll: 11 probes were found on the second poll (0.32 to 0.40 s), 8 on
the third (0.65 to 0.74 s) and 1 on the fourth (0.94 s). Each probe's extraction had committed
within roughly 0.3, 0.6 or 0.9 s of its acknowledgement. One sidecar call takes 50 to 200 ms;
we did not measure where the rest went (waiting for a slot, a 503 and its retry, or the event
loop, busy with 1,460 writes/s). The split is not by user: the probes alternate users 10 and
10. When the backfill's sends finished, 13.7 s in and after the last probe was found, about
19,400 of the acknowledged items were still waiting to be extracted. The script now also
records the latencies per user and the backlog at the moment the last probe is found.

### Convergence: 1,536 s of a 1,810 s deadline, bound by sidecar slots and consolidation

Extraction runs only through the sidecar: 20 calls in flight, each 50 to 200 ms (mean 125 ms).
That caps it at 160 calls/s. The service completed 148 calls/s while it had work (median of
the 60 s windows; 145 to 150 in the main drain after its first two minutes, picked out by
hand, while the script's printed range of 95.6 to 149.9 also counted ingest and partial
windows; the script now prints the drain's own range), plus 2% failed calls (503) that also
hold a slot for their full latency. By arithmetic, the remaining 6% is time a job holds its
slot outside the call: reading the item, connecting, and committing the result.

Consolidation shares those calls. In this run the scheduler's cycle was live, live, live, bulk,
bulk, consolidate, skipping empty lanes. At first every source held more than 32 queued items, so
every queue was in the bulk lane and consolidation got one turn in three: extraction ran at 100
to 107 items/s for the first 15 minutes. As queues shrank below 32 they moved to the live lane,
consolidation's share fell toward one in six, and extraction rose to 120 to 129 items/s. Over the
run, extraction averaged 111 items/s (180,000 items in 1,622 s from the first acknowledgement).

Most of that consolidation was wasted. 5,000 topics were rebuilt 57,463 times, about 11 each,
and only the last rebuild of each one counts. Each extraction marks its topics dirty again, and
a topic becomes ready once it has been quiet for 0.5 s.

The margin is 274 s, 15%. If all 200,000 items came in one batch at this ingest speed, extraction
would finish about 1,680 s after the last acknowledgement, against 2,010 s: about the same 15%
(an estimate, not measured). If consolidation kept exactly one turn in six while items wait,
extraction would run at about 123 items/s (5/6 of 148) and the main drain would take about
1,350 s instead of 1,515 s (also an estimate). The scheduler now does this: an empty extraction
turn goes to the other extraction lane before consolidation, so summaries get at most one call
in six while any item waits. The numbers in this section were measured before that change.

After the backfill: 20,020 events converged in 134 s against 210 s. Extraction ran at about 137
items/s there, because consolidation had almost nothing to do: one user's 10 topics, each
rebuilt at most every 5 s.

### H1: why a sidecar call took 166 ms

Before this change each sidecar call took about 166 ms end to end, against the sidecar's 125 ms
mean latency. So 20 slots gave about 117 calls/s instead of 160.

The cause is Nagle's algorithm on the sidecar and delayed ACK on our client. The kit's sidecar
uses Python's `http.server`, which writes a reply's headers and body in two separate sends, with
Nagle on. The body is small, so Nagle holds it until the headers are acknowledged. On a reused
(keep-alive) connection Linux delays that ACK by its minimum delayed-ACK timeout, 40 ms. On a
new connection Linux acknowledges at once.

**Micro-benchmark** (no app): 800 `/v1/extract` calls, 20 at a time, from inside the app
container to the sidecar (the app's own network path), 5 rounds per variant in alternating
order. "Gap" is the time between the reply's headers and its body arriving.

| Client | Calls/s, median [range] | Mean latency | Gap |
| --- | --- | --- | --- |
| aiohttp, keep-alive (before) | 116.9 [116.5, 117.7] | 168.2 ms | |
| aiohttp, `force_close=True` (after) | 156.1 [153.4, 157.2] | 125.5 ms | |
| raw sockets, keep-alive | 118.0 [116.6, 118.4] | 166.1 ms | 41.6 ms |
| raw sockets, keep-alive, `TCP_QUICKACK` after each request | 155.9 [155.4, 158.5] | 125.7 ms | 0.0 ms |
| raw sockets, new connection per call | 156.0 [154.7, 157.6] | 126.2 ms | 0.0 ms |

The ranges do not overlap. A reused connection adds 41.6 ms per call, close to that 40 ms
timeout. A new connection, or `TCP_QUICKACK`, removes it. The fixed client reaches 156
of the 160 calls/s ceiling.

**The change:** `app/sidecar.py` opens a fresh connection per call (`force_close=True`). We
chose it over `TCP_QUICKACK` because that option is Linux-only and the kernel clears it, so it
would have to be set again between reading each reply's headers and its body. The cost is a TCP
handshake per call (under 1 ms here) and closed sockets in TIME_WAIT. The sidecar closes first,
so those sit on the sidecar's side: up to about 7,300 during the full run, and at most 127 on
the app's side. In the micro-benchmark 3 of 4,000 calls got a 429: the client sent its next
call before the sidecar's thread released its slot. The service never got a 429 in any run
here, most likely because it commits to Postgres and reads the next item between calls. A 429
is retried anyway.

**Test:** `test_calls_do_not_wait_for_a_delayed_ack` makes 20 calls in a row to a zero-latency
sidecar. Before the change the median call took 44 ms; it must now take under 20 ms (about 1 ms
here).

**End to end** (load test, 100 users, 30,000 items, seed 11, one run each): completed sidecar
calls/s while extracting went from 113.0 to 149.3 (60 s windows 110.3 to 114.6, then 139.8 to
150.0). Extraction drained 338 s after the last acknowledgement before the change, 252 s after.
Before the change this run missed its 310 s convergence deadline; after, it converged at 256 s.

### Calibration runs

All with `--backfill-items 0`, before the full run. Consolidation share is consolidations over
all completed calls.

| Run | Client | Users × items | Ack rate | Sidecar calls/s | Consolidation share | Drained | Converged | Deadline | Recall p95 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A1 (seed 11) | keep-alive | 100 × 300 | 2,200/s | 113.0 | 25.0% | 338 s | **no** (still out of date at 340 s) | 310 s | 19.6 ms |
| B1 (seed 11) | fresh connection | 100 × 300 | 1,762/s | 149.3 | 24.6% | 252 s | 256 s | 310 s | 21.6 ms |
| C1 (seed 12) | fresh connection | 500 × 80 | 1,763/s | 149.2 | 27.8% | 330 s | 365 s | 410 s | 29.7 ms |
| profiled (seed 13) | fresh connection | 500 × 80 | 1,736/s | 148.5 | 27.8% | 332 s | 365 s | 410 s | 27.7 ms |

C1 converged 35 s after extraction drained: at the end all 5,000 topics need a final rebuild,
about 5,000 calls at 148/s.
