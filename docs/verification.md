# Verification of the memory service

I ran everything here on 2026-12-02, on the one Linux machine that [Environment](#environment)
describes. A few numbers come from commands I ran by hand, outside the harness and the repo's
scripts, and the text marks each of them as manual.

## Summary

All 72 scenario runs in 9 full harness runs passed, and so did 3 extra runs of `crash` and 1 run
of `basic` from an empty database. A heavier crash test, `scripts/crash_stress.py`, passed all 6
of its runs. No run needed a fix. The load test, `scripts/loadtest.py`, ran three full runs of
200,000 items across 500 users, two 60 s load tests, probe runs that send live events during a
wide ingest, and calibration runs. On the submitted code:

- The full load test met every target. Ingest ran at 1,465 events/s against a floor of 200, and
  recall p95 was 53.0 ms against 150 ms. During a 20,000-item backfill, a live event became
  recallable in 0.98 s at p95, against 5 s. The service converged 1,529 s after the main ingest,
  against a deadline of 1,810 s.
- During a wide ingest, spread over every user and source, live events can miss the 5 s target. At
  200 events/s, a lone event sent 20 to 30 s in waited 9.4 to 10.7 s, and lone events sent from 60 s
  in waited 0.26 s. At 1,370 events/s, 12 of 20 probes sent the way the harness sends them were not
  recallable within 60 s. [Live events during a wide ingest](#live-events-during-a-wide-ingest) has
  the runs.
- The 60 s load test got one 429 from the sidecar in about 124,000 calls, and the full load test
  got four in about 240,000. The service retried each. It keeps at most 20 calls in flight, and
  no harness run and no load test under the previous lane rule got a 429. [The 60 s load test on
  the submitted code](#the-60-s-load-test-on-the-submitted-code) gives the likely cause.

The app code changed between runs, so each section names the code it ran:

1. Runs 1 to 7 and the first four heavier crash tests ran the code before any performance work.
2. Run 8 came after the sidecar client began to open a new connection for each call, as
   [H1](#h1-why-a-sidecar-call-took-166-ms) explains.
3. Run 9 came after the scheduler's lane cycle changed, as [the scheduler
   change](#the-scheduler-change-before-and-after) explains.
4. The lane rule changed last. Every earlier run used the previous lane rule, which kept a user
   and source queue in `live` while it held 32 items or fewer. The submitted code keeps a queue in
   `live` only until its first turn, as [the design](design.md#how-long-a-live-event-waits)
   explains. [The final run with the previous lane rule](#final-run-with-the-previous-lane-rule)
   found that live events missed the 5 s target during a wide ingest. [The final run on the
   submitted code](#final-run-on-the-submitted-code) repeats it and adds the full load test. Each
   final run used a new clone on a new database volume.

## How to reproduce the harness runs

Every run started the stack the way `docker compose up` starts it from the repo root, with no
other setup. Runs 1 to 6 used `docker compose up -d`, and run 7 used an attached `docker compose
up` in another terminal, as the README describes. The harness ran from the repo root, so its
defaults `--config takehome.json` and `--compose-dir .` found the repo's files.

Run these commands from the repo root. The last one needs the README's virtual environment.

```bash
docker compose up -d --build            # or `docker compose up` in another terminal
starter-kit/harness run --scenario all [--seed N]
starter-kit/harness run --scenario crash
.venv/bin/python scripts/crash_stress.py [seed]   # the heavier crash test below
```

## Harness runs

Every scenario passed. Each table has one row per scenario:

- Duration is how long the scenario ran, and Events counts the events the harness had
  acknowledged.
- Converged is how long the service took to match the reference model after each step the
  harness checks, which for most scenarios is the last one. `edit` reports its first versions and
  then its edits. `delete` reports its ingest, its deletes and disconnects, and its reconnect and
  backfill.
- Other is the scenario's own measure. For `backfill` it is the p95 time for a live event to
  become recallable.
- Extract and Consolidate count completed sidecar calls. The 503 column counts the sidecar's
  injected 2% failures, which the service retried. No harness run got a 429 or a 400.

The `crash` scenario kills and restarts the app four times. Each time, it SIGKILLs every
container without the label `takehome.persistent=true`, which here is only `app`, waits 0.3 s,
and runs `docker compose up -d`. After the last restart, it waits for the health check and checks
convergence.

### Run 1, all scenarios with random seed 401247

`starter-kit/harness run --scenario all` passed 8 of 8 scenarios in 67 s.

| Scenario | Duration | Events | Converged | Other | Extract | Consolidate | 503 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| basic | 1.1s | 45 | 1.0s |  | 45 | 9 | 0 |
| dupes | 3.9s | 969 | 3.1s |  | 320 | 43 | 9 |
| reorder | 2.7s | 773 | 2.1s |  | 184 | 25 | 4 |
| cross-source | 3.3s | 240 | 3.1s | 72 facts in several sources | 240 | 18 | 4 |
| edit | 5.5s | 297 | 3.1s; 2.1s |  | 274 | 32 | 6 |
| backfill | 28.5s | 3020 | 17.3s | p95 0.51s | 3020 | 8 | 69 |
| delete | 5.8s | 268 | 3.1s; 0.0s; 0.0s | 2632 read probes | 240 | 20 | 6 |
| crash | 16.1s | 524 | 0.0s | 4 kills | 217 | 19 | 8 |

### Run 2, all scenarios with seed 1

`starter-kit/harness run --scenario all --seed 1` passed 8 of 8 scenarios in 69 s.

| Scenario | Duration | Events | Converged | Other | Extract | Consolidate | 503 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| basic | 2.1s | 45 | 2.0s |  | 45 | 9 | 1 |
| dupes | 4.0s | 950 | 3.1s |  | 320 | 40 | 5 |
| reorder | 2.7s | 827 | 2.1s |  | 185 | 26 | 6 |
| cross-source | 3.3s | 240 | 3.1s | 72 facts in several sources | 240 | 18 | 7 |
| edit | 5.5s | 302 | 3.1s; 2.1s |  | 275 | 27 | 4 |
| backfill | 27.3s | 3020 | 16.1s | p95 0.31s | 3020 | 9 | 57 |
| delete | 6.8s | 268 | 3.1s; 0.0s; 1.0s | 2568 read probes | 240 | 20 | 4 |
| crash | 17.3s | 541 | 0.0s | 4 kills | 224 | 18 | 8 |

### Run 3, all scenarios with seed 2

`starter-kit/harness run --scenario all --seed 2` passed 8 of 8 scenarios in 71 s.

| Scenario | Duration | Events | Converged | Other | Extract | Consolidate | 503 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| basic | 2.1s | 45 | 2.0s |  | 45 | 9 | 1 |
| dupes | 4.0s | 985 | 3.2s |  | 320 | 39 | 8 |
| reorder | 2.8s | 814 | 2.1s |  | 192 | 29 | 4 |
| cross-source | 3.3s | 240 | 3.1s | 72 facts in several sources | 240 | 18 | 4 |
| edit | 5.5s | 297 | 3.1s; 2.1s |  | 273 | 28 | 10 |
| backfill | 28.4s | 3020 | 17.2s | p95 0.53s | 3020 | 9 | 65 |
| delete | 6.8s | 269 | 3.1s; 0.0s; 1.1s | 2369 read probes | 240 | 20 | 9 |
| crash | 18.1s | 544 | 0.0s | 4 kills | 214 | 18 | 4 |

### Run 4, all scenarios with seed 3

`starter-kit/harness run --scenario all --seed 3` passed 8 of 8 scenarios in 70 s.

| Scenario | Duration | Events | Converged | Other | Extract | Consolidate | 503 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| basic | 2.1s | 45 | 2.0s |  | 45 | 9 | 1 |
| dupes | 5.1s | 968 | 4.2s |  | 320 | 42 | 6 |
| reorder | 2.8s | 793 | 2.1s |  | 185 | 24 | 7 |
| cross-source | 3.4s | 240 | 3.1s | 72 facts in several sources | 240 | 18 | 4 |
| edit | 5.6s | 302 | 3.1s; 2.1s |  | 274 | 30 | 6 |
| backfill | 28.6s | 3020 | 17.4s | p95 0.30s | 3020 | 8 | 69 |
| delete | 5.8s | 262 | 3.1s; 0.0s; 0.0s | 2307 read probes | 240 | 18 | 4 |
| crash | 16.3s | 553 | 0.0s | 4 kills | 220 | 19 | 3 |

### Run 5, `crash` three times

`starter-kit/harness run --scenario crash` passed each time, with 4 kills per run.

| Seed | Duration | Events | Converged | Extract | Consolidate | 503 |
| --- | --- | --- | --- | --- | --- | --- |
| 170029 | 17.6s | 549 | 0.0s | 216 | 18 | 1 |
| 360403 | 15.5s | 521 | 0.0s | 214 | 19 | 6 |
| 939713 | 14.1s | 540 | 0.0s | 219 | 18 | 7 |

### Run 6, `basic` from an empty database

`docker compose down -v && docker compose up -d --build && starter-kit/harness run --scenario basic`
passed with seed 318177. The whole command took 16 s, from deleting the database volume to the
end of the scenario. `basic` converged 2.0 s after ingest, with 45 extractions, 9
consolidations, and no 503.

So the stack needs no setup beyond `docker compose up` on an empty database volume. The images
and the build cache were already on this machine, so the run does not show a first build on a
new machine.

### Run 7, the README's flow from an empty database

I ran `docker compose down -v`, then an attached `docker compose up` in another terminal, then
`starter-kit/harness run --scenario all`. All 8 scenarios passed with seed 251618, in 69 s. The
attached `docker compose up` kept running through the four kills. Each time, it printed `app-1
exited with code 137` while the harness's own `docker compose up -d` restarted `app`.

| Scenario | Duration | Events | Converged | Other | Extract | Consolidate | 503 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| basic | 2.1s | 45 | 2.0s |  | 45 | 9 | 0 |
| dupes | 5.0s | 931 | 4.2s |  | 320 | 42 | 10 |
| reorder | 2.8s | 820 | 2.1s |  | 184 | 30 | 6 |
| cross-source | 3.3s | 240 | 3.1s | 72 facts in several sources | 240 | 18 | 5 |
| edit | 5.5s | 296 | 3.1s; 2.1s |  | 270 | 28 | 4 |
| backfill | 27.5s | 3020 | 16.3s | p95 0.30s | 3020 | 8 | 74 |
| delete | 5.8s | 273 | 3.1s; 0.0s; 0.0s | 2598 read probes | 240 | 18 | 5 |
| crash | 16.7s | 541 | 0.0s | 4 kills | 220 | 18 | 4 |

### Run 8, all scenarios after the sidecar client change

`starter-kit/harness run --scenario all` passed 8 of 8 scenarios with random seed 391975.

| Scenario | Duration | Events | Converged | Other | Extract | Consolidate | 503 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| basic | 2.1s | 45 | 2.0s |  | 45 | 9 | 0 |
| dupes | 4.1s | 965 | 3.1s |  | 320 | 37 | 7 |
| reorder | 2.9s | 815 | 2.1s |  | 181 | 25 | 5 |
| cross-source | 3.3s | 240 | 3.1s | 71 facts in several sources | 240 | 18 | 4 |
| edit | 4.5s | 294 | 2.1s; 2.1s |  | 274 | 27 | 4 |
| backfill | 22.1s | 3020 | 10.9s | p95 0.30s | 3020 | 13 | 65 |
| delete | 6.9s | 268 | 3.1s; 0.0s; 1.0s | 2411 read probes | 240 | 20 | 2 |
| crash | 15.1s | 545 | 0.0s | 4 kills | 224 | 19 | 3 |

`backfill` converged 10.9 s after its 3,000 items, against 16.1 to 17.4 s in runs 1 to 4 and 7,
because extraction is faster after the change.

### Run 9, all scenarios after the scheduler change

`starter-kit/harness run --scenario all` passed 8 of 8 scenarios with random seed 1195. The app
code had both performance changes, and nothing later.

| Scenario | Duration | Events | Converged | Other | Extract | Consolidate | 503 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| basic | 1.1s | 45 | 1.0s |  | 45 | 9 | 0 |
| dupes | 4.1s | 963 | 3.1s |  | 320 | 35 | 7 |
| reorder | 2.8s | 834 | 2.1s |  | 184 | 25 | 5 |
| cross-source | 3.3s | 240 | 3.1s | 72 facts in several sources | 240 | 18 | 3 |
| edit | 4.5s | 299 | 2.1s; 2.1s |  | 275 | 30 | 8 |
| backfill | 22.0s | 3020 | 10.8s | p95 0.55s | 3020 | 9 | 51 |
| delete | 6.8s | 261 | 3.1s; 0.0s; 1.0s | 2354 read probes | 240 | 20 | 7 |
| crash | 12.0s | 544 | 0.0s | 4 kills | 213 | 18 | 5 |

## A heavier crash test

The public `crash` scenario sends about 500 events, and the service finishes them before the
first kill. At most of its restarts the app's startup log showed 0 pending items, and once 17 or
18 dirty topics. So `crash` tests the restart path but hardly tests recovery.

`scripts/crash_stress.py` reuses the harness's workload, reference model, and process control.
It sends about 7,000 events, for 2,400 items with up to 3 versions each and with duplicates.
Then it forgets a fifth of the items, and disconnects and reconnects one source. Meanwhile it
SIGKILLs the app six times. At the end it checks convergence against the reference model, as
`crash` does. Every run passed.

| Seed | Duration | Events | Converged after crashes | Pending items recovered at each restart | Extract | Consolidate | 503 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 7 | 30.9s | 7093 | 12.7s | 1325, 1537, 1714, 1763, 1828, 1740 | 2227 | 29 | 54 |
| 8 | 30.2s | 7188 | 10.7s | 1219, 1431, 1831, 1850, 1685, 1152 | 2239 | 28 | 53 |
| 9 | 30.2s | 7157 | 8.5s | 1638, 1883, 1628, 1241, 1047, 940 | 2251 | 34 | 53 |
| 10 | 30.6s | 7240 | 9.7s | 1498, 1772, 1851, 1860, 1829, 1453 | 2285 | 32 | 47 |

Seeds 7 to 9 ran a scratch copy of the script that is not in the repo, so those three runs
cannot be replayed. Seed 10 ran the committed script, so `python scripts/crash_stress.py 10`
sends the same workload again. The kills land at different points in each run, so the pending
counts differ between replays. Each restart also requeued 20 to 24 dirty topics.

## Manual observations

I made these observations by hand, from logs and from commands outside the harness and the
scripts.

- Restart to ready takes about 50 ms. The app logs `starting`, then `recovered N pending items
  and M dirty topics`, then `ready`. In the logs I read, these lines were 40 to 70 ms apart, even
  with 1,800 pending items.
- No connections leak across kills. I counted the client connections in Postgres with `psql`,
  and each count includes that `psql` session. Postgres had 11 after the four kills of run 1, and
  21 after 30 more kills in runs 2 to 5 and the first heavier test.
- The app survives a Postgres restart, which no harness scenario tests because `db` is
  persistent. After `docker compose restart db`, the next writes returned 200 and were extracted.
  asyncpg logged one warning while it reopened its connections.
- `docker compose down` no longer waits for the sidecar. `app` exits 0 on SIGTERM, which both
  `docker compose down` and Ctrl+C on an attached `docker compose up` send. The kit's sidecar ran
  Python as PID 1, which ignores SIGTERM, so Docker killed it with exit 137 after the 10 s grace
  period. `docker-compose.yml` now gives `memkit` an init process with `init: true`. `docker
  compose stop memkit` then took 0.26 s instead of 10.3 s, and the sidecar exited with 143
  instead of 137.

## Performance floor

The take-home sets these targets for 200,000 items across 500 users on a laptop:

- Ingest sustains at least 200 events/s.
- Recall p95 stays under 150 ms.
- A live event is recallable within 5 s at p95, even while a 20,000-item backfill runs for
  another source.
- The service converges within 10 s plus 1 s per 100 events, counted from the last
  acknowledgement. This is the harness's deadline.

The submitted code met every target in [the full run with seed
2026](#the-full-load-test-on-the-submitted-code). Two earlier full runs with the same seed, under
the previous lane rule, also met every target. They are the before and after columns of [the
scheduler change](#the-scheduler-change-before-and-after). The table compares the final run with
the second of them, and the subsections after it describe that second run unless they say
otherwise.

These full runs measured live events only beside a concentrated backfill. During a wide ingest,
live events on the submitted code miss the 5 s target early on, still 39 s in at 200 events/s,
and when several pile up in one queue, as [Live events during a wide
ingest](#live-events-during-a-wide-ingest) shows.

| Target | Floor | Submitted code | Previous lane rule | What limits it |
| --- | --- | --- | --- | --- |
| Ingest, acknowledged events/s | 200 | 1,465/s for the main 180,000 (10 s windows 1,414 to 1,531), and 1,343/s for the 20,000 backfill | 1,725/s (10 s windows 1,680 to 1,791), and 1,472/s | The app's one Python process, which used 87% to 102% of one core while ingesting in the earlier run |
| Recall p95 (p99), whole run | 150 ms | 53.0 ms (78.8 ms), 36,204 samples | 44.8 ms (60.3 ms), 34,361 samples | Each recall loads all of the user's memories, about 380. The rest is queueing in the event loop and Postgres, which also serve the convergence polling |
| Recall p95 (p99), worst window, the backfill sends | 150 ms | 83.4 ms (117.5 ms) | 74.8 ms (185.8 ms) | Unexplained, as the recall section below describes |
| Recall p95 (p99) while the 180,000 were sent | 150 ms | 23.0 ms (31.5 ms) | 20.4 ms (39.9 ms) | As for the whole run. Users were still small, because extraction lags ingest |
| Live event recallable during the 20,000-item backfill, p95 of 20 | 5 s | 0.98 s (p50 0.66 s, max 0.99 s) | 0.73 s (p50 0.36 s, max 0.94 s) | One sidecar call. For the backfill's own user, I suspect its commit also waits on that user's lock. The 0.25 s polling step rounds both up to the next poll |
| Converged after the main 180,000 events | 1,810 s | 1,529 s (extraction drained at 1,482 s) | 1,461 s (drained at 1,428 s) | Sidecar slots. They completed 135 calls/s in the final run and 139 in the earlier one, and consolidation took 16.2% and 15.9% of them |
| Converged after the backfill (20,020 events) | 210 s | 144 s (drained at 144 s) | 139 s (drained at 139 s) | Sidecar slots, nearly all spent on extraction, at 137 and 141 items/s |

The load generator ran on the same machine as the stack, outside Docker, so the numbers include
its CPU use. Before the earlier run, the load average was 1.25, because the harness had just
run, and the database held 435,574 item rows, 834 MB in all, from earlier runs. Before the final
run, the database held the rows of run 11 and probe runs 1 to 4, about 175,000 items by their
event counts.

### How to reproduce the load test

```bash
docker compose up -d --build
.venv/bin/python scripts/loadtest.py --users 500 --items 200000 --concurrency 32 --seed 2026 --out results.json
```

The run takes about 30 minutes, almost all of it spent waiting for extraction. The script prints
each number above and ends with one verdict line per check, marked PASS, FAIL, or SKIP. SKIP
marks a check that is printed but not gated. That is a recall window outside the sends with too
few samples for a p95, or the ingest rate of a run that `--rate` paces. `--duration-s
N` stops the main ingest after N seconds. `--probes-during-main` also sends live probes during
the main ingest, and `--rate N` paces that ingest. [Live events during a wide
ingest](#live-events-during-a-wide-ingest) uses both.

### What the load test does

`scripts/loadtest.py` builds its workload with the harness's `Workload`, and checks the end state
with the harness's reference model and `compare_user`. User IDs are new on every run.

1. In the main ingest, 32 concurrent writers send 180,000 upserts, 360 per user, each to a
   random one of the three sources. A writer retries a 429, a 5xx, or a connection error, as the
   harness's client does. Each user has 10 topics of 40 facts, so a user ends with about 380
   memories, about one per item. The harness's scenarios draw from at most 48 facts per user.
2. In the drain, the script polls convergence from the last acknowledgement, as the harness's
   `wait_for_convergence` does. Each pass lists every user's memories in pages of 500, one call at
   a time, and compares each user with the reference model. It pauses up to 1 s between passes and
   stops when one pass finds no difference. Unlike the harness, the script computes the expected
   state once per user, not on every pass, which saves the load generator's CPU and does not
   change what the service sees. It also records when the sidecar has completed one extraction per
   acknowledged item. Every item is a new version 1, so each is extracted exactly once.
3. In the backfill, the script sends 20,000 upserts for one user's `gdrive`. This is the harness's
   `backfill` scenario with 20,000 items instead of 3,000. One second in, 20 live events go out
   0.5 s apart to `gmail`, for the backfill's user and another user in turn, and the script polls
   recall for each every 0.25 s until its fact comes back. Then it drains and checks both users
   again.
4. Last, the script checks exact-fact recall for 200 users, the cost of a list, and the backfill
   user's reads.

From the first event to the end of step 3, a separate process samples recall 20 times a second.
Each sample asks for `k=10` with one of a random user's facts as the query. The sampler is open
loop, so a slow reply does not delay the next request, and it sends no events, so the sender's
CPU use cannot inflate read latencies.

I split the 200,000 items into 180,000 and 20,000 so that the live probes run the way the floor
describes them, from a quiet source while another source backfills. During the main drain, every
source holds about 120 queued items, and a new event there waits behind its own source's FIFO
queue.

### Checks that the load test measured what it reports

- Every write landed. 200,020 events, the 20 probes included, all got a 200, with no retries and
  no errors. The sidecar completed exactly 200,020 extractions, one per item.
- The end state is right. All 500 users matched the reference model after the main drain, and
  the backfill phase's two users matched it after the backfill. Exact-fact recall found the fact
  in the top 5 for 200 of 200 users.
- Every read was real. The sampler took 34,361 recall samples at 20.0/s, with no errors and none
  skipped, and it parsed each reply.
- The load generator was not the limit. The sender used 36% of one core while the app used 87% to
  102% of one. The recall sampler used 28 CPU-seconds over the run.
- The run started clean. The script waits until the sidecar sees no calls for 2 s, then resets
  the sidecar's counters. A manual check before the run found no pending item and no dirty topic
  in Postgres.
- Each run takes 30 minutes, so each code version has one full run. The three runs with seed 2026,
  before the scheduler change, after it, and on the submitted code, ingested at 1,695/s, 1,725/s,
  and 1,465/s. Two calibration runs of 40,000 items with different seeds converged at 364.7 s and
  364.5 s.

### Ingest reached 1,725 events/s, limited by the app's one process

An acknowledged event is one Postgres transaction, which inserts the item, records the source,
and commits. The app runs it in its one Python process. During the main ingest, manual `docker
stats` samples every 5 s put the app container at 87% to 102% of one core, with a median of 96%,
and Postgres at about one core.

A manual profile with py-spy, on a separate 40,000-item run that is not one of the reported runs,
found the event loop 96% busy. No single piece dominates the busy time:

- The event loop and socket reads, asyncpg's protocol included, took about 40%.
- aiohttp parsing, routing, and answering requests took 24%.
- The background extraction and consolidation jobs took 17%.
- `post_event` took 10%, half of it in `Store.ingest`.
- asyncpg resetting each connection on its release to the pool took 7%.

The floor needs 200/s, and the service ingested 8.6 times that. Ingest gets slower when
extraction gets faster, because both share the one event loop. The same 30,000-item calibration
acknowledged 2,200/s before the H1 change and 1,762/s after it.

### Recall p95 was 44.8 ms, limited by loading every memory of the user

A recall loads every visible memory of the user in one SQL statement, scores them in Python, and
returns the top 10. Manual timings put the statement at 12.6 ms in Postgres, with `EXPLAIN
ANALYZE`, for a user with 365 memories, and the scoring at 4 to 9 ms. Users here hold 373 to 384
memories.

| Window | Samples | p50 | p95 | p99 | max |
| --- | --- | --- | --- | --- | --- |
| Main ingest (104 s) | 2,087 | 12.7 ms | 20.4 ms | 39.9 ms | 150.7 ms |
| Main ingest, last quarter | 521 | 13.1 ms | 21.4 ms | 38.3 ms | 78.3 ms |
| Main drain, with convergence polling (1,461 s) | 29,215 | 18.5 ms | 43.7 ms | 57.5 ms | 130.1 ms |
| Backfill sends and probes (14 s) | 271 | 43.3 ms | 74.8 ms | 185.8 ms | 268.4 ms |
| Backfill drain (139 s) | 2,788 | 22.8 ms | 52.9 ms | 109.6 ms | 421.0 ms |
| Whole run | 34,361 | 18.9 ms | 44.8 ms | 60.3 ms | 421.0 ms |

Recall shares the app's one event loop and Postgres with everything else, so its tail is
queueing, and the windows differ in what else runs. During the main ingest, users were still
small. Only about 10,600 of the 180,000 items had been extracted when the ingest ended.

During the main drain, users were full size, and the convergence check listed all 500 of them,
one after another, for the whole drain. Recall p95 was 43.7 ms there, against 24.5 ms in the run
before the scheduler change, whose check was lighter. The polling is the likely cause, but the
job mix and the database size also changed, as [the scheduler
change](#the-scheduler-change-before-and-after) lists. A harness that polls this way adds the
same load.

The backfill sends are the only window with both full-size users and writes in flight, at
1,470/s. Nothing I measured explains its p95 of 75 ms, or the 68 ms of the earlier run. It is not
the backfill user's own recall, because almost none of that user's 20,000 items had been
extracted yet, and the service writes a user's backer rows only at extraction. One candidate,
not measured, is that the backfill's extraction jobs queue on that user's lock, which the next
section describes, while each holds a pooled database connection.

The 421 ms maximum, in the backfill drain, is probably a sample that drew the backfill user late
in its drain, when that user's recall approached the 0.64 s measured below.

The backfill user's reads are slow. That user ends with 20,370 items and 421 memories, and its
summaries' lineage lists up to 2,706 items. Its recall took 642 ms at p50 of 20, and a list of
its memories took 740 ms. A manual `EXPLAIN ANALYZE`, on the earlier run's identical user, puts
654 ms in Postgres. Of that, 530 ms is the summaries' lineage. Each of the 11 summaries rescans
all 56,878 of the user's backer rows, about 47 ms each, and spills to temporary files at the
default 4 MB `work_mem`. The floor's users have about 400 items, and the harness's `backfill`
user has 3,000, so the floor does not reach this. A user with tens of thousands of items would
wait more than the 150 ms budget for every read.

List pagination costs a full load per page, because the service loads every visible memory and
then slices out the page. For a user with about 380 memories, `limit=500` returned the one page
in 22 ms, at p50 of 20 users. `limit=50` took 8 pages of 18.5 ms, 148 ms in all. That is fine at
this size, and the cost grows with pages times memories.

### Live events were recallable in 0.73 s at p95 during a 20,000-item backfill

A live event's queue holds one item, and during this backfill `live` held few other queues. The
cycle gives three turns in six to `live`, ahead of the backfill's queue in `bulk`, so the
scheduler served each live event within the next few calls. Then come one sidecar call of 50 to
200 ms and the commit. The poller recalls right after the acknowledgement and then every 0.25 s,
so each latency lands on a poll. The second poll comes at about 0.33 s, the third at 0.65 s, and
the fourth at 0.94 s.

| User | Second poll | Third poll | Fourth poll |
| --- | --- | --- | --- |
| The other user (10 probes) | 9 (0.32 to 0.36 s) | 1 (0.66 s) | 0 |
| The backfill's own user (10 probes) | 1 (0.36 s) | 8 (0.63 to 0.73 s) | 1 (0.94 s) |

The backfill user's probes were seen about one poll later. Recall is not the cause, because when
the last probe was found, 11.3 s in, 16,080 acknowledged items were not yet extracted, so that
user's recall was still ordinary-sized. I think its commit waited for the user's lock. Every
extraction commit takes its user's advisory lock, and here 20 slots are committing backfill
items of that one user. No measurement timed the probes' own commits. The evidence is a
separate, unreported manual run of the load test, during which a shell loop counted the
connections waiting on an advisory lock about 4 times a second:

```bash
.venv/bin/python scripts/loadtest.py --users 20 --items 8000 --backfill-items 6000 --probes 20 --seed 5
# alongside, in a loop:
docker exec engramme-db-1 psql -U postgres -At -c "SELECT count(*) FILTER (WHERE wait_event_type = 'Lock' AND wait_event = 'advisory') FROM pg_stat_activity"
```

Throughout the backfill's 3.9 s of sends, 6 to 14 connections, median 12, were waiting on an
advisory lock. Almost none waited after the sends, when commits are fast again. In that run most
probes went out after the sends, and the second poll found the backfill user's probes 7 times in
10 and the other user's 9 times in 10. In the full run, all 20 probes went out during the
backfill's 13.6 s of sends.

The run before the scheduler change did not record probes per user. Its probes landed 11 on the
second poll, 8 on the third, and 1 on the fourth, nearly the same shape as this run's 10, 9, and
1.

### Convergence took 1,461 s of a 1,810 s deadline, limited by sidecar slots

Extraction runs only through the sidecar, with 20 calls in flight, each 50 to 200 ms and 125 ms
on average. That caps extraction at 160 calls/s. During the main drain the service completed 139
calls/s, the median of the drain's full 60 s windows, which ranged from 137.8 to 146.7. Another
2% of calls failed with a 503, each holding a slot for its full latency. The rest of the gap is
time that a job holds its slot outside the call, to read the item, connect, and commit. The run
before the scheduler change completed 148 calls/s, and [the scheduler
change](#the-scheduler-change-before-and-after) gives my unmeasured hypothesis for the drop.

Consolidation took one call in six while items waited. That was 34,032 consolidations against
180,000 extractions, or 15.9% of completed calls. Extraction ran at 118 items/s, the median of
the drain's 60 s windows, which ranged from 115.9 to 124.7. From the first acknowledgement to the
drain, it averaged 117 items/s. The 5,000 topics were rebuilt 6.8 times each on average. Only the
last rebuild of each topic counts. Each extraction marks its topics dirty again, and a topic is
ready once it has been quiet for 0.5 s.

The margin to the deadline is 349 s, or 19%. If all 200,000 items came in one batch at this
ingest speed, I estimate that extraction would finish about 1,590 s after the last
acknowledgement and convergence about 30 s later, against a deadline of 2,010 s. The margin
would again be about 19%. I did not measure this.

After the backfill, 20,020 events converged in 139 s against a deadline of 210 s. Extraction ran
at 141 items/s there, because consolidation had almost nothing to do. It made 25 rebuilds, of
one user's 10 topics, each rebuilt at most every 5 s.

### The scheduler change, before and after

The dispatcher's cycle is `live`, `live`, `live`, `bulk`, `bulk`, `consolidate`. Before the
change, a call skipped past empty lanes. With no live queue, the cycle became `bulk`, `bulk`,
`consolidate`, and summaries got one call in three. That happened for the first 15 minutes of the
main drain, while every source held more than 32 queued items. Now each call takes exactly one
slot of the cycle, and an empty extraction slot goes to the other extraction lane before
consolidation. So summaries get at most one call in six while any item waits, and every call when
none waits. `live` keeps at least three calls in six whenever it has work.

The table compares the main phase of one run each, with 180,000 items and seed 2026.

| | Before the scheduler change | After it |
| --- | --- | --- |
| Consolidations (rebuilds) | 57,450 (see below) | 34,032 |
| Consolidation share of completed calls | 24.2% | 15.9% |
| Rebuilds per topic (5,000 topics) | 11.5 | 6.8 |
| Completed sidecar calls/s in the drain | 148 | 139 |
| Extractions/s, first acknowledgement to drained | 111 | 117 |
| Extraction drained after the last acknowledgement | 1,515 s | 1,428 s |
| Converged after the last acknowledgement (deadline 1,810 s) | 1,536 s (15% margin) | 1,461 s (19% margin) |

The before column's 57,450 consolidations come from a manual read of the sidecar's counters just
after the main phase converged, when the backfill phase had begun and 316 of its items had been
extracted. The whole run, backfill included, made 57,463, so the main phase made between 57,437
and 57,450. The share and the rebuilds per topic use 57,450.

Three other things changed between the two runs, so the table does not isolate the scheduler:

- Before, the convergence check started once extraction had drained, and it re-checked only the
  users that still differed, 8 at a time. After, it polled the way the harness does, for the
  whole drain.
- Fewer of the calls were consolidations, and a consolidation job and an extraction job can
  spend different times holding a slot outside the call.
- The second run started with 435,574 item rows, 834 MB, left by earlier runs. The first started
  with about 158,000, because a manual count found 358,162 rows after it, and it had added
  200,020.

The completed calls/s fell from 148 to 139, about 6%. I think the heavier convergence check
caused most of that, but I did not measure it, and the CPU numbers only partly support it. A
manual replay of the polling alone, against an otherwise idle service with full-size users, made
41.6 list calls/s and used 37% of the app's core and 69% of a core in Postgres. In manual `docker
stats` samples during the two drains, the app's median rose from 44% of a core to 73%, 29 points
and close to the polling's cost. Postgres rose from 47% to 81%, only 34 points and about half of
the polling's cost.

If I am right, the scheduler change gained more than the 75 s in the table. At 148 calls/s and a
15.9% consolidation share, extraction would run at about 124 items/s and drain about 1,350 s
after the last acknowledgement. Either way, the earlier run's 15% margin was measured with the
lighter check, which differs from how the harness polls.

### H1. Why a sidecar call took 166 ms

H1 is the first hypothesis I tested for the slow extraction, and the measurements below confirm
it. Before this change, each sidecar call took about 166 ms end to end, against the sidecar's
125 ms mean latency, so 20 slots gave about 117 calls/s instead of 160.

The cause is Nagle's algorithm on the sidecar together with delayed ACK on the app's client. The
kit's sidecar uses Python's `http.server`, which writes a reply's headers and body in two
separate sends, with Nagle on. The body is small, so Nagle holds it until the headers are
acknowledged. On a reused keep-alive connection, Linux delays that ACK by its minimum
delayed-ACK timeout, 40 ms. On a new connection, Linux acknowledges at once.

A manual micro-benchmark with no app shows the delay. It made 800 `/v1/extract` calls, 20 at a
time, from inside the app container to the sidecar, the app's own network path, for 5 rounds per
variant in alternating order. Gap is the time from the arrival of the reply's headers to the
arrival of its body.

| Client | Calls/s, median [range] | Mean latency | Gap |
| --- | --- | --- | --- |
| aiohttp, keep-alive (before) | 116.9 [116.5, 117.7] | 168.2 ms | |
| aiohttp, `force_close=True` (after) | 156.1 [153.4, 157.2] | 125.5 ms | |
| raw sockets, keep-alive | 118.0 [116.6, 118.4] | 166.1 ms | 41.6 ms |
| raw sockets, keep-alive, `TCP_QUICKACK` after each request | 155.9 [155.4, 158.5] | 125.7 ms | 0.0 ms |
| raw sockets, new connection per call | 156.0 [154.7, 157.6] | 126.2 ms | 0.0 ms |

The ranges do not overlap. A reused connection adds 41.6 ms per call, close to that 40 ms
timeout. A new connection, or `TCP_QUICKACK`, removes it. The fixed client reaches 156 of the
160 calls/s ceiling.

So `app/sidecar.py` now sets `force_close=True`, and the client opens a new connection per call.
I chose that over `TCP_QUICKACK`, which is Linux-only and which the kernel clears, so the client
would have to set it again between reading each reply's headers and its body. The cost is a TCP
handshake per call, under 1 ms here, and closed sockets in `TIME_WAIT`. The sidecar closes first,
so those sockets sit on its side. Manual counts during the full runs found up to about 7,300
there, and at most 195 on the app's side. In the micro-benchmark, 3 of 4,000 calls got a 429,
because the client sent its next call before the sidecar's thread released its slot. Under the
previous lane rule the service never got a 429, probably because it commits to Postgres and reads
the next item between calls. It retries a 429 anyway.

`test_calls_do_not_wait_for_a_delayed_ack` guards the fix. It makes 20 calls in a row to a
zero-latency sidecar and requires a median under 20 ms. The median was 44 ms before the change
and is about 1 ms now.

Calibration runs A1 and B1 below show the gain end to end, with 100 users, 30,000 items, and
seed 11. Completed sidecar calls/s while extracting rose from 113.0 to 149.3, with 60 s windows
of 110.3 to 114.6 before and 139.8 to 150.0 after. A1 drained 338 s after the last
acknowledgement and missed its 310 s convergence deadline. B1 drained at 252 s and converged at
256 s.

### Calibration runs

These runs all used `--backfill-items 0`. They ran before the scheduler change, with the
earlier, lighter convergence check. Consolidation share is consolidations divided by all
completed calls.

| Run | Client | Users × items | Ack rate | Sidecar calls/s | Consolidation share | Drained | Converged | Deadline | Recall p95 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A1 (seed 11) | keep-alive | 100 × 300 | 2,200/s | 113.0 | 25.0% | 338 s | no (still out of date at 340 s) | 310 s | 19.6 ms |
| B1 (seed 11) | fresh connection | 100 × 300 | 1,762/s | 149.3 | 24.6% | 252 s | 256 s | 310 s | 21.6 ms |
| C1 (seed 12) | fresh connection | 500 × 80 | 1,763/s | 149.2 | 27.8% | 330 s | 365 s | 410 s | 29.7 ms |
| profiled (seed 13) | fresh connection | 500 × 80 | 1,736/s | 148.5 | 27.8% | 332 s | 365 s | 410 s | 27.7 ms |

C1 converged 35 s after extraction drained. At the end, all 5,000 topics need a final rebuild,
which is about 5,000 calls at 148/s.

## Final run with the previous lane rule

These runs used the code as it was before the lane rule changed. Both stacks use ports 8080 and 7070,
so I stopped the main checkout's stack with `docker compose stop` and cloned the repository into
a new directory. Compose named the project after that directory, so it created a new `db-data`
volume with the C collation from `docker-compose.yml`:

```console
$ docker exec final-clone-db-1 psql -U postgres -At -c "SELECT datname, datcollate, datctype FROM pg_database"
postgres|C|C.UTF-8
template1|C|C.UTF-8
template0|C|C.UTF-8
```

I ran these commands from the clone's root, with the README's virtual environment:

```bash
docker compose up -d --build
./starter-kit/harness run --scenario all
.venv/bin/python scripts/crash_stress.py 10
.venv/bin/python scripts/loadtest.py --users 500 --items 24000 --backfill-items 0 --rate 200 --probes-during-main --seed 43
.venv/bin/python scripts/loadtest.py --users 500 --items 24000 --backfill-items 0 --rate 200 --probes-during-main --probe-users 20 --seed 45
.venv/bin/python scripts/loadtest.py --users 500 --items 24000 --backfill-items 0 --rate 200 --probes-during-main --probe-users 20 --probe-start-s 60 --seed 46
.venv/bin/python scripts/loadtest.py --duration-s 60 --probes-during-main --seed 47
docker compose down -v
```

I added the load test's `--probe-users` option after the first probe run and pulled it into the
clone before the second. It touched only `scripts/loadtest.py`, so the app image stayed the same.
Between those two runs, a 1,000-item check of the new option also ran against the clone's stack.

### Run 10, all scenarios with the previous lane rule

`./starter-kit/harness run --scenario all` passed 8 of 8 scenarios with random seed 748202, in
61 s.

| Scenario | Duration | Events | Converged | Other | Extract | Consolidate | 503 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| basic | 1.1s | 45 | 1.0s |  | 45 | 8 | 0 |
| dupes | 4.1s | 961 | 3.1s |  | 320 | 37 | 7 |
| reorder | 2.9s | 802 | 2.1s |  | 185 | 24 | 4 |
| cross-source | 3.4s | 240 | 3.1s | 72 facts in several sources | 240 | 18 | 5 |
| edit | 5.6s | 300 | 3.1s; 2.1s |  | 274 | 28 | 6 |
| backfill | 22.1s | 3020 | 10.8s | p95 0.30s | 3020 | 7 | 63 |
| delete | 5.9s | 264 | 3.1s; 0.0s; 0.0s | 2520 read probes | 240 | 19 | 3 |
| crash | 16.2s | 532 | 0.0s | 4 kills | 223 | 19 | 5 |

### The heavier crash test with the previous lane rule

`scripts/crash_stress.py 10` passed. Each restart also requeued 24 dirty topics.

| Seed | Duration | Events | Converged after crashes | Pending items recovered at each restart | Extract | Consolidate | 503 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 10 | 29.3s | 7240 | 7.6s | 1307, 1512, 1572, 1598, 1588, 1482 | 2382 | 30 | 58 |

### Live events during a wide ingest with the previous lane rule

The harness's `backfill` scenario concentrates its load in one user's source. Under this rule,
that source's queue passed 32 items and moved to `bulk`, so a live event shared `live` with
almost nothing. The floor's 200,000 items can also arrive spread over every user and source, and
these runs send live probes during such an ingest.

`--probes-during-main` sends 20 probes the way the harness's `backfill` does, 0.5 s apart, each a
new `gmail` item with a unique fact. Recall is polled at the acknowledgement and every 0.25 s
after it. The probes start `--probe-start-s` into the main ingest, 1 s by default, and go to
extra users that get no other items. With the default `--probe-users 2`, they alternate two
users, as the harness's do. With `--probe-users 20`, each probe is a lone event in a queue of its
own. `--rate 200` paces the main ingest at the floor's 200 events/s.

| Probe run | Seed | Main ingest | Probes start | Probe users | p50 | p95 | max |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 43 | 200/s for 120 s, 24,000 items | 1 s in | 2, as in the harness | 6.87 s | 35.42 s | 43.93 s |
| 2 | 45 | 200/s for 120 s, 24,000 items | 1 s in | 20, one per probe | 3.06 s | 4.31 s | 4.56 s |
| 3 | 46 | 200/s for 120 s, 24,000 items | 60 s in | 20, one per probe | 11.40 s | 11.44 s | 22.56 s |
| 4 | 47 | 1,438/s for 60 s, 86,278 items | 1 s in | 2, as in the harness | 42.88 s | 44.05 s | 44.15 s |

Probe runs 1 to 3 held 200 events/s in every 10 s window. Every event got a 200, and each run
converged 107 to 110 s after the last acknowledgement, against a deadline of 250 s. Extraction
completed about 128 items/s during the ingest, and consolidation took 25% of completed calls.
Probe run 4 is the 60 s load test below.

A manual shell loop counted, every 2 s, the user and source pairs with pending items, split at
32 items. A pending item includes one whose job is running, and the sample times are accurate to
about 1 s.

```bash
docker exec final-clone-db-1 psql -U postgres -At -c "SELECT count(*) FILTER (WHERE n <= 32), count(*) FILTER (WHERE n > 32), coalesce(sum(n), 0) FROM (SELECT count(*) AS n FROM items WHERE kind = 'upsert' AND forgotten_version IS NULL AND derived_version < version GROUP BY user_id, source_id) q"
```

In probe runs 1 to 3, no pair ever held more than 32 items, so every non-empty queue was in
`live`. The backlog grew by about 70 items/s, to about 8,600 items in 1,480 queues when the
ingest ended. The number of queues grew the same way in all three runs: about 50 to 80 queues 2
s into the ingest, 490 to 550 at 11 s, 970 to 1,010 at 26 s, about 1,370 at 60 s, and about 1,440
at 80 s.

So a lone event waited about one round of the `live` queues. In probe run 2 the wait grew from
0.77 s for the first probe to 4.56 s for the last, while the queues grew from about 50 to about
720. That p95 of 4.31 s understates the exposure at the floor's rate, because the queues were
still filling. In probe run 3, with 1,360 to 1,460 queues, 19 of the 20 probes waited 11.15 to
11.44 s, one round at about 125 `live` calls/s. The 20th waited 22.56 s, two rounds. I did not
check why. A likely cause is that its call failed with one of the sidecar's injected 503s, so the
retry's queue, which the failed call had left empty, rejoined the back of the lane.

The harness's pattern compounds. In probe run 1, each probe user got a probe every second. Once a
round took longer than that, a probe found the user's previous probe still queued, and a queue
serves one item per round, so each probe waited about one round more than the one before. One
user's ten probes took 0.77, 1.27, 1.52, 2.55, 4.33, 6.87, 10.95, 16.39, 22.69, and 29.95 s. The
other's took 1.02, 3.05, 4.33, 6.61, 9.67, 14.47, 20.35, 27.44, 35.42, and 43.93 s.

A faster ingest was no better. In probe run 4, every queue held items within seconds. The first
probe waited 7.45 s and the next ones longer, and 16 of the 20 were found 40 to 55 s into the
ingest. That matches when the busy queues should pass 32 items and move to `bulk`, at about 0.9
net items/s per queue, but this run sampled no queue counts.

The submitted code's lane rule came out of these runs, and [its final
run](#live-events-during-a-wide-ingest) repeats them.

### The 60 s load test with the previous lane rule

`loadtest.py --duration-s 60 --probes-during-main --seed 47` ran the full pipeline: the main
ingest for 60 s at full speed, its drain, the 20,000-item backfill with its probes, and the
checks. It also sent probe run 4 during the main ingest. Its verdict failed only on that line:

```text
[floor] PASS  ingest 1410 events/s acknowledged (floor 200)
[floor] PASS  recall p95 61.2 ms in the worst window, backfill (whole run 35.5 ms; floor 150 ms)
[floor] PASS  no write errors (0)
[floor] PASS  recall errors 0
[floor] PASS  main ingest converged after 729 s (deadline 873 s)
[floor] FAIL  live events recallable during the main ingest, p95 44.05 s (floor 5 s)
[floor] PASS  live events recallable during the backfill, p95 0.91 s (floor 5 s)
[floor] PASS  backfill converged after 145 s (deadline 210 s)
```

[The 60 s load test on the submitted code](#the-60-s-load-test-on-the-submitted-code) has the
rest of this run's numbers, beside the submitted code's.

## Final run on the submitted code

This run used the submitted lane rule, which [the design](design.md#how-long-a-live-event-waits)
explains. I stopped the main checkout's stack with `docker compose stop`, cloned the repository
into a new directory, and started the clone's stack there. Compose created a new `db-data` volume
with the C collation:

```console
$ docker exec <clone>-db-1 psql -U postgres -At -c "SELECT datname, datcollate, datctype FROM pg_database"
postgres|C|C.UTF-8
template1|C|C.UTF-8
template0|C|C.UTF-8
```

I ran these commands from the clone's root, in this order, with the README's virtual
environment. Each load test also wrote its results to a file with `--out`.

```bash
docker compose up -d --build
./starter-kit/harness run --scenario all
.venv/bin/python scripts/loadtest.py --users 500 --items 24000 --backfill-items 0 --rate 200 --probes-during-main --seed 43
.venv/bin/python scripts/loadtest.py --users 500 --items 24000 --backfill-items 0 --rate 200 --probes-during-main --probe-users 20 --seed 45
.venv/bin/python scripts/loadtest.py --users 500 --items 24000 --backfill-items 0 --rate 200 --probes-during-main --probe-users 20 --probe-start-s 60 --seed 46
.venv/bin/python scripts/loadtest.py --duration-s 60 --probes-during-main --seed 47
.venv/bin/python scripts/loadtest.py --users 500 --items 200000 --concurrency 32 --seed 2026
.venv/bin/python scripts/crash_stress.py 10
.venv/bin/python scripts/loadtest.py --users 500 --items 24000 --backfill-items 0 --rate 200 --probes-during-main --probe-users 20 --probe-start-s 20 --seed 48
docker compose down -v
```

### Run 11, all scenarios on the submitted code

`./starter-kit/harness run --scenario all` passed 8 of 8 scenarios with random seed 339986, in
61 s.

| Scenario | Duration | Events | Converged | Other | Extract | Consolidate | 503 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| basic | 1.1s | 45 | 1.0s |  | 45 | 9 | 1 |
| dupes | 4.2s | 964 | 3.2s |  | 320 | 36 | 7 |
| reorder | 3.0s | 860 | 2.1s |  | 184 | 25 | 5 |
| cross-source | 3.4s | 240 | 3.1s | 72 facts in several sources | 240 | 18 | 4 |
| edit | 5.6s | 296 | 3.1s; 2.1s |  | 275 | 29 | 8 |
| backfill | 22.2s | 3020 | 11.0s | p95 0.32s | 3020 | 6 | 69 |
| delete | 5.8s | 267 | 3.1s; 0.0s; 0.0s | 1964 read probes | 240 | 19 | 5 |
| crash | 15.3s | 541 | 0.0s | 4 kills | 221 | 18 | 3 |

### The heavier crash test on the submitted code

`scripts/crash_stress.py 10` passed. Each restart also requeued 24 dirty topics.

| Seed | Duration | Events | Converged after crashes | Pending items recovered at each restart | Extract | Consolidate | 503 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 10 | 29.7s | 7240 | 6.5s | 1135, 1418, 1517, 1530, 1510, 1456 | 2434 | 27 | 55 |

### Live events during a wide ingest

Probe runs 1 to 4 repeat the runs of [the previous lane
rule](#live-events-during-a-wide-ingest-with-the-previous-lane-rule), with the same commands and
seeds. Probe run 5 is new. It sends lone events from 20 s in, to see how long the slow start of a
wide ingest lasts.

| Probe run | Seed | Main ingest | Probes start | Probe users | p95, previous rule | p50 | p95 | max |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 43 | 200/s for 120 s, 24,000 items | 1 s in | 2, as in the harness | 35.42 s | 1.78 s | 4.83 s | 5.34 s |
| 2 | 45 | 200/s for 120 s, 24,000 items | 1 s in | 20, one per probe | 4.31 s | 3.56 s | 14.71 s | 15.45 s |
| 3 | 46 | 200/s for 120 s, 24,000 items | 60 s in | 20, one per probe | 11.44 s | 0.26 s | 0.26 s | 0.26 s |
| 4 | 47 | 1,370/s for 60 s, 82,230 items | 1 s in | 2, as in the harness | 44.05 s | 60 s or more | 60 s or more | 60 s or more |
| 5 | 48 | 200/s for 120 s, 24,000 items | 20 s in | 20, one per probe | not run | 10.16 s | 10.67 s | 18.52 s |

The load test stops polling a probe after 60 s and records 60 s, and in probe run 4, 12 of the 20
probes were not recallable by then. Probe runs 1, 2, 3, and 5 held 200 events/s in every 10 s
window. Every event got a 200, and each run converged 104 to 109 s after the last
acknowledgement, against a deadline of 250 s. Consolidation took 25% of completed calls. Probe
run 4 is the 60 s load test below.

Once a wide ingest has run for a minute, a lone event is found on the first poll. In probe run 3,
all 20 probes were found 0.25 to 0.26 s after the acknowledgement. Under the previous rule, 19 of
them had waited one round of about 1,400 `live` queues.

At 200 events/s, the harness's pattern stays under 5 s at p95. In probe run 1 the waits no longer
grew probe by probe, and the two users' probes took at most 5.34 s and 4.83 s.

Early in a wide ingest, lone events waited 0.5 to 10.7 s, and three of them 14.7 to 18.5 s. In
probe run 2 the wait grew from 0.51 s for the first probe, 1.0 s in, to 6.84 s for the last, 10.6
s in. In probe run 5, lone events sent 20 to 30 s in waited 9.4 to 10.7 s. The last of them, sent
29.6 s in, was found 39.0 s in, so `live` was still behind then. No run sent probes between 30
and 60 s in, and the previous rule was not measured between 11 and 60 s in. Nearly every event in
the first seconds starts a queue, so queues join `live` at close to 200 per second. Once `bulk`
and `consolidate` have work, `live` gets three turns in six, which I estimate at about 70
calls/s. In the only earlier run with lone events this early, under the previous rule, the wait
grew from 0.77 s to 4.56 s. No queue had passed 32 items in that phase, so `bulk` was empty and
`live` also took the `bulk` turns.

Three lone probes waited far longer than their neighbours. In probe run 2, the probes sent 9.1 s
and 9.6 s in took 14.71 s and 15.45 s, and the two sent after them were found first. In probe run
5, the probe sent 23.0 s in took 18.52 s, against about 10.4 s for the probes around it. In this
scheduler, an item is overtaken that way only when its call fails and its emptied queue goes back
to the end of `live`. The app logged no warning or error in the whole final run, so the likely
cause is the sidecar's injected 503 replies. I did not check this.

An unpaced wide ingest is worse for the harness's pattern. In probe run 4, at 1,370 events/s,
the manual loop below counted 1,000 queues with pending items in its first sample and all of
them, 1,502, within 11 s. The first probe waited 11.79 s. Each later probe joined its user's queue
while an earlier probe still waited there, so after the queue's first turn it waited in `bulk`,
one probe per round. One user's probes were found 12.8, 28.1, 43.2, and 58.9 s into the ingest,
and the other's 18.7, 33.9, 49.4, and 64.2 s in, so a round of `bulk` took about 15 s.

A manual shell loop counted, every 2 s during every probe run, the user and source pairs with
pending items, the items pending, and the largest queue:

```bash
docker exec <clone>-db-1 psql -U postgres -At -c "SELECT count(*), coalesce(sum(n), 0), coalesce(max(n), 0) FROM (SELECT count(*) AS n FROM items WHERE kind = 'upsert' AND forgotten_version IS NULL AND derived_version < version GROUP BY user_id, source_id) q"
```

Times count from the first sample that found a pending item, so they run about 1 s behind the
ingest. In probe runs 1, 2, 3, and 5, the count rose to about 420 queues at 6 s, 700 at 13 s, and
1,000 at 26 s. It peaked at 1,219 to 1,266 between 38 and 43 s, and then held at about 1,040 to
1,100 until the ingest ended with about 8,500 items pending. No queue held more than 19 items.
Under the previous rule the count reached about 1,440 at 80 s, with a similar backlog. I did not
check why. A likely reason is that a queue that empties is served from `live` as soon as it gets
an item, so it rarely builds a backlog.

A paced run cannot measure how fast the service ingests. Probe run 1 paces event i at i / 200 s,
so it reaches 200 events/s only if the last acknowledgement arrives within about 5 ms of the last
event's scheduled send time. Its 24,000 acknowledgements spanned 120.0013 s, or 199.998 events/s,
and its verdict printed `FAIL  ingest 200 events/s acknowledged (floor 200)`. The other paced
runs, under both rules, spanned 119.9987 to 119.9998 s, and every full 10 s window held 200 to
202 events/s. The load test now prints that check as SKIP when `--rate` is set. On probe run 1's
saved results, its verdict prints `SKIP  ingest 200 events/s acknowledged (not gated: paced at
200/s)` and passes.

### The 60 s load test on the submitted code

`loadtest.py --duration-s 60 --probes-during-main --seed 47` ran the full pipeline, as in [the
previous lane rule's run](#the-60-s-load-test-with-the-previous-lane-rule). It also sent probe
run 4 during the main ingest. Its verdict failed only on that line:

```text
[floor] PASS  ingest 1369 events/s acknowledged (floor 200)
[floor] PASS  recall p95 56.4 ms in the worst window, backfill (whole run 33.7 ms; floor 150 ms)
[floor] PASS  no write errors (0)
[floor] PASS  recall errors 0
[floor] PASS  main ingest converged after 702 s (deadline 832 s)
[floor] FAIL  live events recallable during the main ingest, p95 60.00 s (floor 5 s)
[floor] PASS  live events recallable during the backfill, p95 0.75 s (floor 5 s)
[floor] PASS  backfill converged after 142 s (deadline 210 s)
```

| Measure | Submitted code | Previous lane rule |
| --- | --- | --- |
| Main ingest | 82,230 events in 60.0 s, 1,370/s (10 s windows 1,295 to 1,429) | 86,278 events in 60.0 s, 1,438/s (10 s windows 1,363 to 1,557) |
| Main drain | Extraction drained 664 s and converged 702 s after the last acknowledgement, deadline 832 s. 137 completed calls/s, the median of the 60 s windows, 18.9% of them consolidations | Drained 688 s, converged 729 s, deadline 873 s. 139 calls/s, 18.5% consolidations |
| Backfill | 20,000 events in 14.7 s, 1,364/s. Drained 140 s and converged 142 s after the last acknowledgement, deadline 210 s | 15.4 s, 1,303/s. Drained 143 s, converged 145 s |
| Live events during the backfill, p95 of 20 | 0.75 s (p50 0.34 s, max 1.19 s). The backfill's own user 0.62 to 1.19 s, the other user 0.30 to 0.34 s | 0.91 s (p50 0.62 s, max 1.04 s). The backfill's own user 0.62 to 1.04 s, the other user 0.31 to 0.64 s |
| Recall p95 (p99), whole run | 33.7 ms (57.5 ms), 18,384 samples | 35.5 ms (58.2 ms), 18,978 samples |
| Recall p95 (p99), main ingest | 26.1 ms (37.9 ms), 1,200 samples | 24.0 ms (44.8 ms), 1,200 samples |
| Recall p95 (p99), backfill sends | 56.4 ms (95.4 ms), 294 samples | 61.2 ms (102.4 ms), 307 samples |
| Writes | 102,270 replies, all 200, no retries | 106,318, all 200, no retries |
| Sidecar | 102,270 extractions, one per item, 19,198 consolidations, 2,485 injected 503s, one 429 | 106,318 extractions, one per item, 19,559 consolidations, 2,640 503s, no 429 |
| Checks | Exact-fact recall in the top 5 for 200 of 200 users. The backfill user, with 20,183 items and 420 memories, had a recall p50 of 617 ms and a list of 722 ms | 200 of 200. The backfill user, with 20,195 items and 420 memories, had a recall p50 of 580 ms and a list of 734 ms |

The one 429 is the first in any run recorded here, and the service retried it. The dispatcher
still keeps at most 20 calls in flight, so the likely cause is the one
[H1](#h1-why-a-sidecar-call-took-166-ms) describes, a new call that reached the sidecar before its
thread had released the previous call's slot. I did not check this.

### The full load test on the submitted code

`loadtest.py --users 500 --items 200000 --concurrency 32 --seed 2026` passed every check:

```text
[floor] PASS  ingest 1451 events/s acknowledged (floor 200)
[floor] PASS  recall p95 83.4 ms in the worst window, backfill (whole run 53.0 ms; floor 150 ms)
[floor] PASS  no write errors (0)
[floor] PASS  recall errors 0
[floor] PASS  main ingest converged after 1529 s (deadline 1810 s)
[floor] PASS  live events recallable during the backfill, p95 0.98 s (floor 5 s)
[floor] PASS  backfill converged after 144 s (deadline 210 s)
```

[Performance floor](#performance-floor) compares its headline numbers with the earlier run on the
same seed. This table has the rest.

| Measure | Submitted code | Previous lane rule |
| --- | --- | --- |
| Main drain | 135.1 completed calls/s, the median of the 60 s windows (129.5 to 142.8), and 113.2 extractions/s. 34,890 consolidations, 16.2% of completed calls | 139.3 calls/s (137.8 to 146.7), 118.1 extractions/s. 34,032 consolidations, 15.9% |
| Recall p95 (p99), main drain | 52.8 ms (75.0 ms), 30,571 samples | 43.7 ms (57.5 ms), 29,215 samples |
| Recall p95 (p99), backfill drain | 64.1 ms (130.1 ms), 2,877 samples | 52.9 ms (109.6 ms), 2,788 samples |
| Live events during the backfill, by user | The backfill's own user 0.67 to 0.99 s, the other user 0.34 to 0.66 s | 0.36 to 0.94 s, and 0.32 to 0.66 s |
| Writes | 200,020 replies, all 200, no retries | The same |
| Sidecar | 200,020 extractions, one per item, 34,919 consolidations, 4,665 injected 503s, and four 429s | 200,020, 34,057, 4,780, and no 429 |
| Checks | Exact-fact recall in the top 5 for 200 of 200 users. The backfill user, with 20,370 items and 421 memories, had a recall p50 of 588 ms and a list of 680 ms | 200 of 200. Recall p50 642 ms, list 740 ms |

This run was slower than the earlier one on most measures, and within the floor on all of them.
Three things changed between the two runs: the lane rule, the database, and the app changes made
after the earlier run, such as the ID checks. The database was a new C-collated volume with about
175,000 item rows, against 435,574 rows under `en_US.utf8`. I did not measure which change caused
the difference. The paced probe runs above, on the same stack, drained at 143.1 to 144.5
completed calls/s, and their counterparts under the previous rule at 142.2 to 144.5.

## Environment

All runs used one machine with 4 vCPUs of an Intel Xeon at 2.10 GHz, 15 GiB RAM, and no swap. It
ran Linux 6.18, Docker Engine 29.9.3, and Docker Compose v5.7.1.

Every run before the two final runs used a database volume created before `docker-compose.yml`
set the C collation. A volume keeps the collation it was created with, so those runs compared
text with the default `en_US.utf8`. Each final run used a new volume, whose databases all had
`datcollate` C.

The machine's network intercepts TLS, so pip inside `docker build` could not verify PyPI. To
build the images, I pointed the local `python:3.12-slim` tag at the official image with this
machine's CA bundle added, and set `PIP_CERT` to that bundle. The repo's `Dockerfile` has none of
this. On a machine whose network does not intercept TLS, `docker compose up` builds the
`Dockerfile` as it is.
