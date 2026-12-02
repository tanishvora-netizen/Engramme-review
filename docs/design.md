# Memory service design

The service turns each user's source items into atomic and summary memories. Postgres 16 holds all state with `fsync` and `synchronous_commit` left on, so a commit is on disk before it returns. `POSTGRES_INITDB_ARGS` in `docker-compose.yml` and `scripts/test-db.sh` sets C collation, so text compares in byte order. Under `en_US.utf8`, comparing IDs in some writing systems takes time quadratic in their length. The setting applies only when initdb creates the data volume.

One Python 3.12 asyncio process serves HTTP on port 8080 and runs up to `SIDECAR_MAX_INFLIGHT` sidecar jobs, 20 by default. The [README](../README.md) has the summary and the decisions table, and [verification.md](verification.md) records what was run and measured. Part 2 is in [STATISTICS.md](../STATISTICS.md).

## Data model and lineage

`app/schema.sql` creates what is missing on every start:

```sql
items (user_id, source_id, item_id,
       version           bigint,  -- newest accepted version
       kind              text,    -- 'upsert' or 'delete'
       content           text,    -- NULL once deleted or forgotten
       forgotten_version bigint,  -- the tombstone, NULL if not forgotten
       derived_version   bigint,  -- version whose facts are applied, 0 if none
       facts             jsonb,   -- facts applied at derived_version
       seq               bigserial,  -- arrival order
       PRIMARY KEY (user_id, source_id, item_id))
  INDEX items_pending ON (seq)
    WHERE kind = 'upsert' AND forgotten_version IS NULL AND derived_version < version
sources (user_id, source_id, connected boolean,  -- no row reads as connected
         PRIMARY KEY (user_id, source_id))
atomics (user_id, fact_key, id, topic, text, embedding real[],
         PRIMARY KEY (user_id, fact_key))
  INDEX atomics_id ON (user_id, id)
backers (user_id, fact_key, source_id, item_id,
         PRIMARY KEY (user_id, fact_key, source_id, item_id))
  INDEX backers_item ON (user_id, source_id, item_id)
summaries (user_id, topic, id, text, embedding real[],
           member_keys text[] CHECK (cardinality(member_keys) >= 3),  -- sorted
           PRIMARY KEY (user_id, topic))
dirty_topics (user_id, topic, gen bigint, first_marked, last_marked,
              PRIMARY KEY (user_id, topic))
SEQUENCE dirty_gen
```

An item is pending extraction while it matches the `items_pending` predicate. A forget leaves `derived_version` alone, so the predicate also tests `forgotten_version IS NULL`.

`backers` is the lineage, with one row for each pair of a fact and an item that currently states it. Its primary key finds the items behind a fact, and `backers_item` finds the facts of an item.

A memory ID is `mem_a_` or `mem_s_` plus 20 hex digits of SHA-256 over the user and the `fact_key` or topic. When a second item states a fact, `ON CONFLICT DO NOTHING` keeps the existing atomic and its ID. A rebuild upserts the summary on `(user_id, topic)`, so its ID never changes either.

### Tombstones and the redelete policy

The tombstone is `items.forgotten_version`. Only a restore clears it, and item rows are never deleted, so under `permanent` a tombstone lasts forever. `model.decide_event` follows the harness's `Reference.apply_event`:

1. No row: apply.
2. `version <= row.version`: ignore. Duplicates and stale events stop here.
3. A forgotten row under `permanent`: ignore. Under `newer_version_restores`, clear the tombstone and apply if `version > forgotten_version`.
4. Otherwise: apply.

`takehome.json` declares `permanent`. A reconnect backfill of a forgotten item stops at step 2 when it replays the same version, and at step 3 when it carries a newer one.

## The read rule

Every read builds on two CTEs in `store.py`, where `$1` is the user:

```sql
WITH live AS (   -- a backer is live unless its source is disconnected
  SELECT b.* FROM backers b LEFT JOIN sources s
    ON s.user_id = b.user_id AND s.source_id = b.source_id
  WHERE b.user_id = $1 AND s.connected IS NOT FALSE
), visible AS (  -- an atomic is visible if it has a live backer
  SELECT a.*, array_agg(l.source_id), array_agg(l.item_id)
  FROM atomics a JOIN live l ON l.fact_key = a.fact_key
  WHERE a.user_id = $1 GROUP BY a.user_id, a.fact_key
)
SELECT ... FROM visible
UNION ALL
SELECT ... FROM summaries s  -- visible if every member atomic is visible
WHERE s.user_id = $1 AND s.member_keys <@ ARRAY(SELECT fact_key FROM visible)
ORDER BY id
```

An atomic's `lineage.items` are its live backers. A summary's `lineage.memories` are its member atomics, and its `lineage.items` are their distinct live backers, from a `LATERAL` subquery per summary. Each read path is one statement, so under READ COMMITTED it sees one snapshot. Reads take no locks.

### Clean reads before cleanup

The rule filters only disconnects, which keep every row for a later connect. An upstream delete or a user forget instead purges, in the request's transaction, the item's backers, each atomic left without one, and every summary built from such an atomic. One forget can delete up to five summaries, one for each topic of the item's facts. The filter costs a join per read, and the purge a few deletes per forget.

## Locks

A memory change first takes the user's lock, `pg_advisory_xact_lock(hashtextextended(user_id, 0))`, held until commit. Rows in `atomics`, `backers`, `summaries`, and `dirty_topics` change only under that lock. Every transaction takes its locks in one order: the user lock, the item row, then the `sources` row.

| Transaction | Locks, in order |
| --- | --- |
| Upsert event | Item row, `sources` row |
| Upstream delete event | User, item row, `sources` row |
| User forget | User, item row |
| Disconnect or connect | User, `sources` row |
| Extraction commit | User, item row |
| Consolidation commit | User |

For a new item, the row lock is the insert's unique-index lock, and for a known item it is `SELECT ... FOR UPDATE`. A plain upsert changes no memory, so it skips the user lock. A backfill's upserts therefore wait only on their own item rows, and on the `sources` row while a connect or disconnect of the same source runs. Disconnect and connect never lock item rows, because an upsert holds its item row while it inserts the `sources` row.

Two races serialize on the item row: an edit and a forget of one item at once, and an edit during the item's extraction. If the forget commits first, the edit finds the tombstone. If the edit commits first, the forget tombstones the edit's version, which is never extracted. In the second, the extraction commit discards its stale result.

## What a 2xx promises

A write handler commits its transaction, queues in memory the work the write left, and only then replies 200. After a crash, startup finds that work in the tables. Only a malformed request gets a 400, such as an ID that is empty, longer than 200 characters, or holds a NUL or a lone surrogate, which Postgres text cannot store. An ID may hold any other character, and an unexpected error is a JSON 500, never a 4xx, because the harness treats a 4xx other than 429 as final.

## Write paths

### `POST /v1/events`

`Store.ingest` runs one transaction:

1. For a delete event, take the user lock.
2. Insert the item row with `ON CONFLICT DO NOTHING`. A new upsert row is pending at `derived_version = 0`, and a new delete row starts at `derived_version = version`. If the insert succeeds, add the `sources` row with `ON CONFLICT DO NOTHING`, which never overwrites a disconnect, and commit.
3. Otherwise lock the row `FOR UPDATE` and apply `decide_event`. On ignore, commit with no change. On apply, add the `sources` row the same way.
4. For an upsert, set `version`, `kind`, and `content`, and clear `forgotten_version`. `facts` stays, so reads show the old atomics until the extraction commits.
5. For a delete, apply the fact diff from `facts` to the empty set. Set `version`, `kind`, and `derived_version = version`, and clear `content`, `facts`, and `forgotten_version`.

### The fact diff

`Store._apply_facts` runs under the user lock and compares the old and new facts by `fact_key`:

1. Delete the item's backer rows for the removed facts.
2. In a second statement, which sees those deletes, delete each removed atomic with no backer left, and any summary of its topic that lists it.
3. Insert each added atomic with its embedding, using `ON CONFLICT DO NOTHING`, and the item's backer row.
4. Mark dirty the topic of each removed or added fact. A mark upserts the `dirty_topics` row with a new `gen` from `dirty_gen`.

### `DELETE /v1/users/{u}/items/{s}/{i}`

`Store.forget_item` takes the user lock and inserts a version-0 tombstone if the item is unknown. Otherwise it locks the row, applies the fact diff from `facts` to the empty set, sets `forgotten_version = version`, and clears `content` and `facts`.

### Disconnect and connect

`Store.set_connected` takes the user lock, upserts the `sources` row with the new flag, and marks dirty every topic with a backer in the source. A disconnect before the source's first event inserts the row, so that event cannot reconnect the source. A connect sets the flag back, so the read rule shows the atomics at once, and the dirty marks rebuild the summaries.

## Background jobs

A job is one attempt at one extraction or one consolidation. It holds a slot from its first read to its commit, so at most `SIDECAR_MAX_INFLIGHT` sidecar calls are in flight.

### Extraction

1. Read `version` and `content` if the item is still pending. Otherwise end.
2. Call `extract(content)`.
3. In `commit_extraction`, take the user lock and lock the item row. If the item is still pending at the same `version`, apply the fact diff from `facts` to the result, and set `derived_version` and `facts`. Otherwise discard the result, and queue the item again if it is pending at a newer version.

An item sits in at most one queue or running job, so a burst of edits wastes at most one call.

### Consolidation

1. In one statement, read the topic's visible atomics sorted by `fact_key`, the summary's `member_keys`, and the dirty row's `gen`.
2. Below 3 atomics, or with keys equal to `member_keys`, skip the call. Otherwise call `consolidate`.
3. In `commit_topic`, take the user lock and read the visible keys again. Discard the result and mark the topic again in memory if the keys changed, or if no call ran and the stored `member_keys` no longer equal them. Otherwise delete the summary below 3 keys, or store the new one if the call ran. Then delete the dirty row if its `gen` is unchanged.

A mark during the job changes `gen`, so the row stays and the topic runs again. A change that only adds or removes a backer marks the topic, but its job makes no call.

### Retries and timeouts

| Failure | Outcome |
| --- | --- |
| 429, any 5xx, connection error, 30 s timeout, malformed 200 body | Retry |
| Unexpected exception, such as a Postgres error | Retry, log the traceback |
| Any other status, such as 400 | Log and drop the job |

A retry gives back its slot, sleeps 50 ms doubling up to 2 s, times a random factor from 0.5 to 1.5, and goes to the front of its queue. Retries have no limit. After eight failed sidecar calls in a row across all jobs, the engine warns once that the sidecar may be down. The next result or non-retryable status logs that it is back. A job that fails eight times outside the sidecar logs one warning of its own. A dropped job leaves its item pending, or its topic dirty, until the next write to it or the next restart.

The client opens a new TCP connection for each call. [verification.md](verification.md) explains why.

## Scheduling under the rate limit

Whenever a slot is free, the dispatcher asks `Scheduler.next_job` for a job. Work waits in three lanes, each a line of FIFO queues that take turns, one job per turn:

- `live`: one queue per user and source, while it holds 32 items or fewer.
- `bulk`: the same queues while they hold more than 32.
- `consolidate`: one queue per user, of topics whose debounce has ended.

A queue that crosses 32 moves to the back of the other lane.

Each `next_job` call takes the next slot of the cycle `live`, `live`, `live`, `bulk`, `bulk`, `consolidate`. If that lane has nothing ready, the call falls back in a fixed order:

| Slot | Lanes tried, in order |
| --- | --- |
| `live` | `live`, `bulk`, `consolidate` |
| `bulk` | `bulk`, `live`, `consolidate` |
| `consolidate` | `consolidate`, `live`, `bulk` |

No slot idles while any lane has work. `bulk` keeps two turns in six while live work arrives, so a backfill never starves. Only the `consolidate` slot tries `consolidate` before an extraction lane. So while any item waits, summaries get at most one turn in six, and at least one when a topic is ready.

### How long a live event waits

A live event waits for a slot to free, then for one turn of every other non-empty `live` queue, and for the `bulk` and `consolidate` turns in between. A queue that becomes non-empty joins the back of the lane, and a queue serves one item per turn, so a second event in the same queue waits a further round. A retried call goes back to the front of its queue, but a queue it left empty rejoins the back of the lane. The wait therefore grows with the number of non-empty queues of 32 items or fewer, not with the size of a backfill. [verification.md](verification.md#live-events-during-a-wide-ingest) has the measurements behind these numbers.

- A concentrated backfill, the harness's `backfill` scenario, is one long queue in `bulk`, so `live` holds little more than the live events' own queues. Live events were recallable in 0.30 s at p95 in the harness, and in 0.73 s at p95 beside a 20,000-item backfill.
- A wide ingest at a moderate rate is the slow case. At 200 events/s over 500 users and 3 sources, extraction completes about 130 items/s, so the backlog grows by about 70 items/s, spread as a few items over up to 1,500 queues, all in `live`. A round of about 1,400 queues took about 11 s, and a lone live event sent 60 s into the ingest waited 11.4 s at p95. From 1 s in, while the queues were still filling, a lone event waited 4.3 s at p95. Probes sent to two users in turn, as the harness sends them, waited 35.4 s at p95 and 43.9 s at most, because each user's queue held several of them.
- A faster wide ingest is no better. As fast as the writers could send, 1,438 events/s, every queue held items within seconds, and probes sent as the harness sends them, from 1 s in, waited 44.1 s at p95 and 44.2 s at most. Most were found 40 to 55 s into the ingest, about when the busy queues passed 32 items and moved to `bulk`. Once the ingest stops, each queue moves back to `live` as it drains to 32 items, so the slow case should return until the backlog is gone; that part was not measured.

A fix, not implemented: serve only the first item of a newly non-empty queue from `live`, and move a queue that is still non-empty after its turn to `bulk`. `live` then holds only queues whose first item has not run yet, so a live event waits behind other new arrivals rather than behind every backlogged queue, and a backlog of any size shares the `bulk` turns.

### Debounce

Every write that can change a topic's visible key set marks the topic, and the scheduler keeps the first and last mark times in memory. The topic is ready at `min(last + 0.5 s, first + 5 s)`, where `first` is the first mark since its last dispatch. A topic never runs twice at once. A mark during a run starts a new timer when the run ends, and a topic whose call failed is ready again after its backoff.

## Read paths

- `GET /recall` loads the user's visible memories in one statement. Python scores each with `cosine(embed(q), embedding)` and returns the top `k` by score, then by `id`. `k` is clamped to 1 to 100, default 10.
- `GET /memories` runs the same statement for every page. Python keeps the memories whose `id` sorts after `cursor` and returns `limit` of them, 500 by default, clamped to 1 to 1,000. `next_cursor` is the page's last `id`, or null at the end.

## Startup and crash recovery

`python -m app` starts in this order:

1. Listen on port 8080. Every route, `/v1/health` included, returns 503 until step 5.
2. Open the pool, retrying every 0.5 s until Postgres accepts connections.
3. Run `schema.sql`.
4. In `Engine.recover`, queue every pending item in `seq` order and mark every `dirty_topics` row in memory. There is no source filter, so items are extracted even while their source is disconnected.
5. Start the dispatcher and set the ready flag.

If step 3 or 4 fails, the process drops the pool, waits 1 s, and starts again at step 2. Recovered topics get new timers, so each is ready 0.5 s after recovery. A call in flight at a kill left no commit, so its item is still pending or its topic still dirty, and step 4 queues it again.

## At 100 times the data

With several app processes, each job would hold one of 20 `pg_try_advisory_lock` keys for the duration of its sidecar call, and workers would claim pending items with `FOR UPDATE SKIP LOCKED`. Stored summary lineage would need updates in `_apply_facts`, `set_connected`, and `commit_topic`, because backers, connections, and members all change it. `GET /memories` would page in SQL with `WHERE id > $cursor ORDER BY id LIMIT $limit`.
