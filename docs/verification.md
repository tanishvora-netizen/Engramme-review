# Verification: the public harness against `docker compose`

Date: 2026-12-02. App code at commit `cbd6c6f` (this task changed no app code). Docker Engine
29.9.3, Docker Compose v5.7.1, all on one Linux machine.

Every run below used the stack as `docker compose up` starts it from the repo root, with no
other setup (detached with `-d` for runs 1 to 6; attached, as a grader runs it, for run 7),
then the harness from the repo root (so `--config takehome.json` and `--compose-dir .`
resolve). The `crash` scenario SIGKILLs every container without
`takehome.persistent=true` (only `app`), waits 0.3 s, runs `docker compose up -d`, four times,
then waits for health and checks convergence.

**Result: every run passed.** 5 full runs of all 8 scenarios (40/40), 3 extra `crash` runs, 1
`basic` from an empty database, and 4 runs of a heavier crash test. No failures, so no fixes.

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
- The sidecar never returned 429 in any run: the service keeps at most 20 calls in flight.
