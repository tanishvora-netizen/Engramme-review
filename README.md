# Memory service

Video walkthrough: \<link to be added\>

This repository holds both parts of the Engramme take-home.

- Part 1 is a memory service built on Postgres and one async Python process. The code is in `app/` and the tests are in `tests/`.
- Part 2, the statistics exercise, is in [STATISTICS.md](STATISTICS.md).
- The starter kit is vendored in `starter-kit/`. It holds the sidecar, the public harness, and [API.md](starter-kit/API.md).

The full design is in [docs/design.md](docs/design.md). What was run and measured is in [docs/verification.md](docs/verification.md).

## Run the service and the harness

You need the following:

- Docker with the Compose plugin. The first `docker compose up` pulls `postgres:16` and `python:3.12-slim` and installs packages from PyPI.
- Python 3.12 or newer, for the harness, the tests, and the scripts. The harness itself uses only the standard library.
- Ports 8080 and 7070 free on the host.

Start the stack from the repo root:

```bash
docker compose up
```

Wait until the `app` container logs `ready`. Then, in a second terminal, run the public harness from the repo root:

```bash
./starter-kit/harness run --scenario all
```

Run it from the repo root because the harness reads `takehome.json` from the current directory, and the `crash` scenario runs `docker compose` there. To run one scenario, pass its name, such as `--scenario basic`. To replay a workload, pass `--seed N`. `./starter-kit/harness list` prints the scenario names.

The app image contains a copy of `takehome.json`. If you change the redelete policy, rebuild the image with `docker compose up --build`.

## Run the tests

The tests need Postgres on `localhost:5433`. `scripts/test-db.sh` starts a throwaway `postgres:16` container named `engramme-test-db` there. The tests start their own sidecar process, so the compose stack can be up or down.

```bash
scripts/test-db.sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt -e starter-kit
pytest
```

To use another database, set `TEST_DATABASE_URL`. To remove the test database, run `docker stop engramme-test-db`.

## Run the demo

`scripts/demo.py` drives the running stack through the live parts of the video. Run it from the repo root, with the stack up and the virtual environment from the previous section active:

```bash
python scripts/demo.py <step>
```

The steps are `shared-fact`, `edit`, `live-during-backfill`, `forget`, `reconnect`, `crash`, and `all`. Each step creates its own user, so you can re-run a step without resetting the database. Each step also applies its writes to the harness's reference model, waits for the service to match it, and exits 1 if the service does not match in time.

Run `crash` on its own, once the stack is idle. It SIGKILLs and restarts the `app` container with `docker compose`. A backlog from an earlier step, such as the 20,000 items that `live-during-backfill` sends, makes it take much longer to converge. `all` runs `crash` last, right after the other steps.

## Verification

[docs/verification.md](docs/verification.md) records these runs:

- Full runs of every public scenario against the stack that `docker compose up` starts, one of them from an empty database.
- `scripts/crash_stress.py`, a heavier crash test. It sends 2,400 items with up to three versions each, deletes a fifth of them, and disconnects and reconnects a source, while it SIGKILLs the app six times.
- `scripts/loadtest.py`, the performance floor: 200,000 items across 500 users. It measures the ingest rate, recall latency, the time for a live event to become recallable during a 20,000-item backfill, and the time to converge. It checks each number against its target.
- The measurements behind the choice to open a new TCP connection for each sidecar call.

To run the two scripts, use the repo root, the running stack, and the virtual environment:

```bash
python scripts/crash_stress.py [seed]
python scripts/loadtest.py --users 500 --items 200000 --concurrency 32
```

The load test takes more than 20 minutes. 200,000 extractions through 20 sidecar slots of 50 to 200 ms each cannot finish sooner.

## Design summary

Postgres is the source of truth. Every write is one transaction that commits before the service replies. Background jobs call the sidecar and commit a result only if its input has not changed since the call started.

### Data model and lineage

Six tables in `app/schema.sql` hold the state:

- `items`: one row per user, source, and item. It keeps the newest version and its content, the version whose facts are applied (`derived_version`), those facts, and the user-delete tombstone (`forgotten_version`).
- `sources`: whether each source is connected.
- `atomics`: one row per user and `fact_key`.
- `summaries`: one row per user and topic, with the sorted `member_keys` it was built from.
- `backers`: the lineage, with one row per fact and per item that states it.
- `dirty_topics`: the topics whose facts may have changed.

An upsert waits for extraction while its `derived_version` is below its `version` and it is not forgotten. A memory ID is a hash of the user and the `fact_key`, or of the user and the topic. A fact therefore keeps its ID while any item states it, and a summary keeps its ID across rebuilds.

A read shows an atomic if at least one of its backers comes from a connected source. Its lineage lists those backers. A read shows a summary only if every one of its `member_keys` is shown. Its item lineage is the union of its members' lineage, computed at read time. So a fact that gains or loses a source never needs a `consolidate` call. Each read is one SQL statement and sees one snapshot.

### What a 2xx promises

A 2xx means the write's transaction has committed, and Postgres's default settings flush each commit to disk. For an upsert, the 2xx means the event is stored, or ignored as a duplicate, an older version, or an event for a forgotten item. Extraction follows in the background. After a 2xx for an upstream delete, a user delete, or a disconnect, every later read is already clean. Every write is idempotent.

### Edits and deletes

An upsert with a newer version stores its content. The extraction job then diffs the new facts against the applied ones by `fact_key`. A fact in both versions keeps its atomic and its ID. A removed fact loses the item's backer row. An atomic left with no backer is deleted in the same transaction, along with any summary built from it. Each touched topic is marked dirty for consolidation. Until the job commits, reads show the old version's facts.

An upstream delete and a user delete apply the same diff against an empty set inside the request's transaction, with no sidecar call. A fact that another item still states keeps its atomic, without the deleted item in its lineage.

### Clean reads before cleanup

A user delete purges synchronously. An item has at most five facts, so the purge is a few row deletes. A disconnect is filtered at read time instead. The read rule ignores backers from a disconnected source. Every fact with no other connected source drops out of reads at once, and so does every summary that contains one. The disconnect writes one row and marks the affected topics dirty. In exchange, every read pays a join against `sources`.

### Tombstones and reconnects

A user delete leaves the item's row as a tombstone, with its content and facts cleared. For an item the service has never seen, it inserts one. `takehome.json` sets `redelete_policy` to `permanent`, so the service ignores every later event for that item. Tombstones never expire, because an expired tombstone would let a replay bring the item back.

A disconnect keeps the source's items and facts. A connect sets the flag back and marks the same topics dirty, so the source's atomics return at once with no extraction. The backfill after a connect replays existing versions, and the version check ignores them. The tombstone keeps a forgotten item out of the backfill. Events for a disconnected source are still stored and extracted.

### Scheduling under the rate limit

A dispatcher hands out 20 slots, so at most 20 sidecar calls are in flight. Work waits in three lanes:

- `live`: one queue per user and source, while it holds 32 items or fewer.
- `bulk`: the same queues while they hold more than 32, as during a backfill.
- `consolidate`: one queue per user of dirty topics that are ready.

Each free slot takes the next turn in the cycle `live`, `live`, `live`, `bulk`, `bulk`, `consolidate`. Queues in a lane take turns, and each queue is FIFO. A turn whose lane has nothing ready goes to the other lanes, extraction lanes first. So while items wait, `live` gets at least three calls in six when it has work, `bulk` at least two, and `consolidate` at most one. A live event waits for a few calls, never for the backfill.

A dirty topic is ready after 0.5 s without a change, or 5 s after its first change. A burst into one topic costs a rebuild every few seconds. The job skips the sidecar call when the topic's facts already match its summary.

### Retries and stale results

A 429, a 5xx, a connection error, a timeout, a malformed reply, or an unexpected error in the job is retried. Any other 4xx is logged and the job is dropped. A retry frees its slot, backs off from 50 ms up to 2 s with jitter, and goes to the front of its queue. There is no retry limit, because both calls are deterministic.

A queued job holds a key, never a version, and reads the newest input when it starts. Its commit takes the user's lock and checks that input again. An extraction commits only if the item still waits at the version the job read. A consolidation commits only if the topic's visible facts still equal the facts it sent. Otherwise the job discards the result and runs again, so a slow call never commits a stale result. Each dirty mark takes a new number from a sequence, and a consolidation clears the dirty row only if no newer mark came.

### Crash recovery

Every state change is one transaction, so a SIGKILL leaves nothing half-derived. Pending work is in the tables: the items that wait for extraction, and the `dirty_topics` rows. On start the process retries until Postgres answers, creates any missing tables, queues all pending work, and starts the dispatcher. Only then does `/v1/health` return 200, and every route returns 503 until then. Calls that were in flight at the kill run again. They are deterministic, so they give the same memories.

### Process and storage layout

`docker compose up` starts three containers:

- `memkit`, the kit's sidecar.
- `db`, Postgres 16 with a named volume.
- `app`, the service.

`db` and `memkit` carry `takehome.persistent=true`, so the harness kills and restarts only `app`. The app is one Python 3.12 process on asyncio. It runs an aiohttp server on port 8080, an asyncpg pool, the in-memory scheduler, and up to 20 jobs. It computes embeddings with the kit's `memkit.core.embed`. Memory changes for one user serialize on a Postgres advisory lock keyed by the user. A plain upsert does not take that lock, so a backfill's writes run in parallel.

### At 100× the data

The sidecar budget stays at 20 calls, so a backfill 100 times larger takes 100 times longer to extract, and the lane cycle matters more. These parts would change:

- Several app processes would claim work from Postgres with `SELECT ... FOR UPDATE SKIP LOCKED` and share the 20 slots through a central counter.
- The tables would be partitioned by user.
- Recall would use pgvector with an HNSW index instead of exact cosine in Python.
- Summary lineage would be stored at write time, and `GET /memories` would paginate in SQL.
- Ingest would batch events into fewer commits.
- Consolidation would wait while the topic's user still has items to extract.

## Decisions

| Decision | Alternative | Why |
| --- | --- | --- |
| Postgres holds all state. One async Python process serves HTTP and runs the background jobs. | SQLite in the app process, or state in memory with an append-only log. | Transactions make crash safety and races simple to get right, and recovery is two queries. SQLite allows one writer. A log needs its own durability code and a replay that grows with the data. |
| Acknowledge an event once it commits, and extract in the background. | Extract before replying. | 20 slots at the sidecar's 125 ms mean latency allow about 160 calls/s, below the 200 events/s ingest floor. |
| Memory changes take a per-user advisory lock. A plain upsert locks only its item row. | One global writer, or a lock per atomic. | Atomics are shared between a user's items but never between users. A backfill's upserts do not wait on each other. |
| `redelete_policy` is `permanent`. | `newer_version_restores`. | The user's explicit delete outranks an upstream edit. Otherwise a routine edit at the source would bring back what the user removed. |
| A user delete purges the item's facts in the delete's transaction. | Hide forgotten items at read time and purge later. | An item has at most five facts, so the purge is small, and reads need no tombstone check. |
| A disconnect is filtered at read time. | Purge on disconnect and extract again on connect. | Disconnect and connect each change one row and mark topics dirty, and connect makes no sidecar calls. Every read pays one join. |
| Summary lineage is computed at read time. | Store each summary's items. | A fact that gains or loses a source never needs a `consolidate` call. Reads get slower for users with tens of thousands of items. |
| Rebuild a summary only when its visible facts change, after 0.5 s of quiet or 5 s at most. | Rebuild on every change. | A burst into one topic costs a rebuild every few seconds, not one per item. |
| Three lanes in a weighted cycle, with queues taking turns inside each lane. | One FIFO queue, or strict priority for live events. | One FIFO puts live events behind a backfill. Strict priority can starve the backfill. |
| Commit a sidecar result only if its input is unchanged, and retry without a limit. | Cancel a running call when its input changes, and cap retries. | The calls are deterministic, so an unchanged input means a correct result. One check at commit, under the user's lock, covers edits, deletes, and retries. A cap would strand work after a long sidecar outage. |
| Keep tombstones forever. | Expire them. | An expired tombstone would let a later replay bring a forgotten item back. A tombstone is one small row. |
| Open a new TCP connection for each sidecar call. | Reuse keep-alive connections. | The kit's sidecar writes each reply's headers and body separately with Nagle's algorithm on. On a reused connection, every reply waited for a delayed ACK. [docs/verification.md](docs/verification.md) has the measurements. |

## Known limitations

- One process does all the work. Ingest, reads, and the background jobs share one event loop on one core. Heavy ingest slows extraction, and reads queue behind both.
- The sidecar's 20 slots set how fast a backlog drains. A job also holds its slot while it reads its input and commits, so some slot time goes to Postgres instead of the sidecar. [docs/verification.md](docs/verification.md) has the measured drain rate and the margin to the harness's convergence deadline at the floor's load.
- Consolidation repeats work during a long drain. Each extraction marks its topics dirty again, so a topic is rebuilt many times before its final version. The scheduler limits the waste to one call in six while items wait.
- Reads slow down as a user's item count grows, because each summary's lineage rescans the user's backer rows. The floor has about 400 items per user. A user with tens of thousands of items gets recall and list times above the 150 ms budget.
- `GET /memories` loads every visible memory of the user for each page, then returns one page. The cost grows with pages times memories.
- Recall scores every visible memory of the user in Python. A full scan is fine at hundreds of memories, but not at 100 times as many.
- Edits converge, but not at once. Until an edit is extracted, reads show the old facts. When a fact loses its last item, any summary that contains it is deleted in the same transaction. The topic then has no summary until the debounce ends and one `consolidate` call rebuilds it.
- A disconnected source still uses sidecar slots. Its events are extracted so that a reconnect is instant, though no read can see the results meanwhile.
- Under `permanent`, an item the user deleted never comes back, even when a newer version arrives. Its tombstone row stays forever.
- A new connection per sidecar call leaves many sockets in `TIME_WAIT` on the sidecar's side under load.
- The performance numbers come from a single machine, with the load generator on the same host.
- The public `crash` scenario is small, so its restarts find little pending work. `scripts/crash_stress.py` adds a heavier test that kills the app while many items are pending.

## Part 2: statistics

[STATISTICS.md](STATISTICS.md) has the answers to all three levels, the derivations, and a simulation that checks them. To run the simulation, use the virtual environment:

```bash
python stats/simulate.py
```
