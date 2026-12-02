# Memory service

Video walkthrough: \<link to be added\>

This repository holds both parts of the Engramme take-home.

- Part 1 is a memory service built on Postgres and one async Python process. The code is in `app/` and the tests are in `tests/`.
- Part 2, the statistics exercise, is in [STATISTICS.md](STATISTICS.md).
- The starter kit is vendored in `starter-kit/`. It holds the sidecar, the public harness, and [API.md](starter-kit/API.md).

The full design is in [docs/design.md](docs/design.md), and what I ran and measured is in [docs/verification.md](docs/verification.md).

## Run the service and the harness

You need the following:

- Docker with the Compose plugin. The first `docker compose up` pulls `postgres:16` and `python:3.12-slim` and installs packages from PyPI. It also creates the `db-data` volume with C collation, which Postgres sets only on a fresh volume.
- Python 3.10 or newer for the harness, which uses only the standard library.
- Python 3.12 or newer for the tests and the scripts, because `requirements-dev.txt` pins numpy 2.5.5, which requires it.
- Ports 8080 and 7070 free on the host.

Start the stack from the repo root:

```bash
docker compose up
```

Wait until the `app` container logs `ready`. Then, in a second terminal, run the public harness from the repo root:

```bash
./starter-kit/harness run --scenario all
```

The harness reads `takehome.json` from the current directory, and the `crash` scenario runs `docker compose` there, so run it from the repo root. To run one scenario, pass its name, such as `--scenario basic`. To replay a workload, pass `--seed N`. `./starter-kit/harness list` prints the scenario names.

Compose mounts `takehome.json` read-only into the `app` container, so the service and the harness read the same file. The service reads the redelete policy once, at start. If you change the policy, restart the service with `docker compose restart app`.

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

Every harness run passed, and on the submitted code the full load test met every target of the performance floor. [docs/verification.md](docs/verification.md) records those runs and a heavier crash test. To run the crash test and the load tests, use the repo root, the running stack, and the virtual environment:

```bash
python scripts/crash_stress.py [seed]
python scripts/loadtest.py --users 500 --items 200000 --concurrency 32
python scripts/loadtest.py --users 500 --items 24000 --backfill-items 0 --rate 200 --probes-during-main
```

Expect the full load test to run for more than 20 minutes. At the sidecar's 125 ms mean latency, 20 slots extract 200,000 items in about 21 minutes. The last command takes about 4 minutes. It measures live events during a wide ingest at 200 events/s, the case in the known limitations. Because `--rate` paces the ingest, that run cannot show how fast the service ingests, so its verdict prints the ingest check as SKIP.

## Design and decisions

Postgres is the source of truth. Every write is one transaction that commits before the service replies. Background jobs call the sidecar and commit a result only if its input is unchanged. [docs/design.md](docs/design.md) has the schema, the locks, and each write path.

### Process and storage layout

`db` runs Postgres 16 on a named volume, and `memkit` runs the sidecar. Both carry `takehome.persistent=true`, so the harness kills and restarts only `app`. The app is one Python 3.12 asyncio process with an aiohttp server on port 8080, an asyncpg pool, the in-memory scheduler, and up to 20 jobs.

I chose Postgres because transactions make crash safety and races simple to get right, and recovery is two queries. SQLite allows one writer. State in memory with an append-only log needs its own durability code and a replay that grows with the data.

### Data model and lineage

Six tables in `app/schema.sql` hold the state. `items` keeps each item's newest version, its applied facts, and its tombstone. `atomics` and `summaries` are the memories, and `backers` is the lineage, with one row per atomic and per item that states its fact. `sources` and `dirty_topics` track connections and pending rebuilds. Memory IDs hash the user with the `fact_key` or with the topic, so an atomic keeps its ID while any item states its fact, and a summary keeps its ID across rebuilds.

A read shows an atomic if one of its backers comes from a connected source, and those backers are its lineage. A read shows a summary only if every atomic the summary was built from is shown. I compute the summary's item lineage at read time, as the union of theirs, so an atomic that gains or loses a source never needs a `consolidate` call, but reads slow down for users with tens of thousands of items. Each read is one SQL statement, so it sees one snapshot.

### What a 2xx promises

A 2xx means the write's transaction has committed, and Postgres's default settings flush each commit to disk. For an upsert, the 2xx means the event is stored, or ignored as a duplicate, an older version, or an event for a forgotten item. After a 2xx for an upstream delete, a user delete, or a disconnect, every later read is already clean. Every write is idempotent, and only a malformed request gets a 400.

I reply once the write commits and extract in the background, because extraction cannot keep up with ingest. 20 slots at the sidecar's 125 ms mean latency allow about 160 calls/s, below the 200 events/s ingest floor.

### Edits, deletes, and clean reads

An edit's extraction job diffs the new facts against the applied ones by `fact_key`, so a fact in both versions keeps its atomic and its ID. A removed fact loses the item's backer row. An atomic left with no backer is deleted in the same transaction, with any summary built from it. Every touched topic is marked dirty. Until the job commits, reads show the old atomics.

An upstream delete or a user delete applies the same diff against an empty set, in the request's transaction and with no sidecar call. An atomic that another item still backs stays, without the deleted item in its lineage. I purge synchronously because an item has at most five facts, so the purge is small, and reads need no tombstone check. A disconnect is filtered at read time instead. Disconnect and connect then each change one row and mark topics dirty, connect makes no extract calls, and every read pays one join.

### Tombstones and reconnects

The tombstone is the item row's `forgotten_version`. It never expires, because an expired tombstone would let a later replay bring a forgotten item back, and a tombstone is one small row. I set `redelete_policy` to `permanent`, so an item the user deleted never comes back, even when a newer version arrives. The user's explicit delete outranks an upstream edit. Otherwise a routine edit at the source would bring back what the user removed.

A disconnect keeps the source's items and atomics. A connect sets the source's flag back and marks its topics dirty, so its atomics return at once. The backfill that follows replays existing versions, which the version check ignores, and the tombstone keeps a forgotten item out.

### Concurrency

Memory changes take an advisory lock per user, because atomics are shared between a user's items but never between users. A plain upsert changes no memory, so it locks only its item row and its `sources` row. A backfill's upserts do not wait on each other, though an upsert can wait on a concurrent connect or disconnect of the same source.

### Scheduling under the rate limit

A dispatcher hands out 20 slots, so at most 20 sidecar calls are in flight. Work waits in three lanes. `live` holds each user and source queue from when it becomes non-empty until its first turn. A queue that still holds items after that turn waits in `bulk` until it empties. `consolidate` holds each user's ready dirty topics. Free slots follow the cycle `live`, `live`, `live`, `bulk`, `bulk`, `consolidate`, and a turn whose lane has nothing ready goes to another lane, extraction lanes first. While items wait, `live` gets at least three calls in six when it has work, and `bulk` at least two. `consolidate` gets at most one, and at least one whenever a topic is ready. I rejected one FIFO queue, which puts live events behind a backfill, and strict priority for live events, which can starve the backfill.

A live event that starts a queue waits one turn for each queue that started before it and has not had its turn yet. A backlog in `bulk` does not add to that wait. A minute into a wide ingest at 200 events/s, a lone live event became recallable in 0.26 s. My earlier rule kept every queue of 32 items or fewer in `live`, so about 1,400 queues sat there, and a lone live event took 11.4 s at p95. Beside the harness's concentrated backfill, live events took 0.32 s at p95. Two cases are still slow, as [Known limitations](#known-limitations) describes.

A dirty topic is ready for a rebuild after 0.5 s without a change, or 5 s after its first change, so a burst into one topic costs a rebuild every few seconds, not one per item.

### Retries and stale results

A 429, a 5xx, a connection error, a timeout, a malformed reply, or an unexpected error in the job is retried without a cap, because a cap would strand work after a long sidecar outage. A retry frees its slot, backs off with jitter, and goes to the front of its queue. Any other status is logged and the job is dropped.

A queued job holds a key, never a version. It reads the newest input when it starts, and its commit takes the user's lock and checks that input again. If the input changed, the job discards the result and runs again. The calls are deterministic, so an unchanged input means a correct result, and this one check covers edits, deletes, and retries without cancelling any running call.

Each sidecar call opens a new TCP connection. The kit's sidecar writes each reply's headers and body in two sends with Nagle's algorithm on, so on a reused connection every reply waited for a delayed ACK. [docs/verification.md](docs/verification.md#h1-why-a-sidecar-call-took-166-ms) has the measurements. The cost is many sockets in `TIME_WAIT` on the sidecar's side under load.

### Crash recovery

Every state change is one transaction, so a SIGKILL leaves nothing half-derived. Pending work is in the tables: the items that wait for extraction, and the `dirty_topics` rows. On start the process retries until Postgres answers, creates any missing tables, queues all pending work, and starts the dispatcher. Until then every route returns 503, `/v1/health` included. Calls in flight at the kill run again and return the same deterministic results.

## At 100× the data

At 100 times the floor, the service holds 20 million items. At about 160 calls/s, extracting them takes about 35 hours, and only a larger sidecar budget changes that. Beyond the sidecar, what breaks depends on what grows.

- With 100 times the users at about 400 items each, the single process becomes the limit. Several app processes would claim pending items with `FOR UPDATE SKIP LOCKED`, and each job would hold one of 20 `pg_try_advisory_lock` keys during its sidecar call. More users also mean more queues that start at once when a wide ingest begins, and a longer round of `bulk`. Both already delay some live events at the floor, as the known limitations describe.
- With 100 times the items per user, about 40,000 each, reads become the limit. I would store summary lineage at write time, because each read now rescans the user's backers once per summary. `GET /memories` would paginate in SQL, and recall would use pgvector with an HNSW index. Consolidation would wait until the user's backlog drains, because each extraction marks topics dirty again.

## Known limitations

- One process does all the work. Ingest, reads, and the background jobs share one event loop on one core, so heavy ingest slows extraction, and reads queue behind both.
- A backlog drains only as fast as the sidecar's 20 slots allow. A job also holds its slot while it reads its input and commits, so some slot time goes to Postgres instead of the sidecar. [docs/verification.md](docs/verification.md) has the measured drain rate and the margin to the harness's convergence deadline at the floor's load.
- Consolidation repeats work during a long drain, because each extraction marks its topics dirty again. The scheduler limits the waste to one call in six while items wait.
- Reads slow down as a user's item count grows, because each summary's lineage rescans the user's backer rows. The floor has about 400 items per user, and a user with tens of thousands gets recall and list times above the 150 ms budget.
- `GET /memories` loads every visible memory of the user for each page, so its cost grows with pages times memories. Recall scores every visible memory in Python, which is fine at hundreds of memories but not at 100 times as many.
- When an atomic loses its last backer, any summary built from it is deleted. The topic has no summary until the debounce ends and one `consolidate` call rebuilds it.
- Early in a wide ingest, a live event can take more than 5 s to become recallable. Nearly every event then starts a queue, so queues join `live` faster than its three turns in six serve them. At 200 events/s across 500 users and 3 sources, lone live events sent 20 to 30 s in waited 9.4 to 10.7 s. Three waited 14.7 to 18.5 s, probably because a failed call sent each back to the end of `live`. My earlier rule did better this early. Under it, lone events sent from 1 s in waited 4.3 s at p95.
- Live events that pile up in one queue wait in `bulk`, one per round, and during a wide ingest a round spans every backlogged queue. The harness's `backfill` probes, one per second to each of two users, pile up once one waits longer than a second. At 200 events/s they took 4.8 s at p95, just under the 5 s target. At an unpaced 1,370 events/s, a round of `bulk` took about 15 s, and 12 of 20 probes were not recallable within 60 s. [docs/design.md](docs/design.md#how-long-a-live-event-waits) explains both slow cases.
- A new event for a source in the middle of a backfill waits behind that source's backlog, because each user and source has one FIFO queue.
- A disconnected source still uses sidecar slots. Its events are extracted so that a reconnect is instant, though no read can see the results meanwhile.
- An unexpected error in a job, such as a code bug, is retried forever with backoff, so that job never ends. After 8 such failures the job logs one warning. Separately, the engine warns once after 8 failed sidecar calls in a row across all jobs, and once when the sidecar answers again.
- The numbers in [docs/verification.md](docs/verification.md) come from a single machine, with the load generator on the same host.
- The public `crash` scenario is small, so its restarts find little pending work. `scripts/crash_stress.py` adds a heavier test that kills the app while many items are pending.

## Part 2: statistics

[STATISTICS.md](STATISTICS.md) has the answers to all three levels, the derivations, and a simulation that checks them. To run the simulation, use the virtual environment:

```bash
python stats/simulate.py
```
