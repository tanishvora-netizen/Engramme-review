# Memory service design

The service turns each user's source items into atomic and summary memories, and keeps them correct through edits, deletes, disconnects, and crashes. Postgres 16 holds all state with its default durability settings, so a commit is on disk before it returns. One Python 3.12 asyncio process serves HTTP on port 8080 and runs up to `SIDECAR_MAX_INFLIGHT` sidecar jobs, 20 by default. The [README](../README.md) has the summary and the decisions table, and [verification.md](verification.md) records what was run and measured. Part 2 is in [STATISTICS.md](../STATISTICS.md).

## Data model and lineage

`app/schema.sql` creates what is missing on every start:

```sql
items (user_id, source_id, item_id PRIMARY KEY,
       version           bigint,  -- newest accepted version
       kind              text,    -- 'upsert' or 'delete'
       content           text,    -- NULL once deleted or forgotten
       forgotten_version bigint,  -- the tombstone, NULL if not forgotten
       derived_version   bigint,  -- version whose facts are applied, 0 if none
       facts             jsonb,   -- [{fact_key, topic, text}] applied at derived_version
       seq               bigserial)  -- arrival order
  INDEX items_pending ON (seq)
    WHERE kind = 'upsert' AND forgotten_version IS NULL AND derived_version < version
sources (user_id, source_id PRIMARY KEY, connected boolean)  -- no row reads as connected
atomics (user_id, fact_key PRIMARY KEY, id, topic, text, embedding real[])
  INDEX atomics_id ON (user_id, id)
backers (user_id, fact_key, source_id, item_id PRIMARY KEY)
  INDEX backers_item ON (user_id, source_id, item_id)
summaries (user_id, topic PRIMARY KEY, id, text, embedding real[],
           member_keys text[] CHECK (cardinality(member_keys) >= 3))  -- sorted
dirty_topics (user_id, topic PRIMARY KEY, gen bigint, first_marked, last_marked)
SEQUENCE dirty_gen
```

Item rows are never deleted. An item is pending, and waits for extraction, while it matches the `items_pending` predicate. A forget leaves `derived_version` alone, so the predicate also tests `forgotten_version IS NULL`.

`backers` is the lineage, with one row for each item that currently states a fact. Its primary key finds the items behind a fact, and `backers_item` finds the facts of an item. A summary stores only the `fact_key`s it was built from.

A memory ID is `mem_a_` or `mem_s_` plus 20 hex digits of SHA-256 over the user and the `fact_key` or topic. Two items that state one fact insert the same atomic, and `ON CONFLICT DO NOTHING` absorbs the race. An atomic keeps its ID while any item backs it, and a summary keeps its ID across rebuilds.

### Tombstones and the redelete policy

The tombstone is `items.forgotten_version`. Tombstones never expire. `model.decide_event` follows the harness's `Reference.apply_event`:

1. No row: apply.
2. `version <= row.version`: ignore. Duplicates, stale events, and backfill replays stop here.
3. A forgotten row under `permanent`: ignore. Under `newer_version_restores`, clear the tombstone and apply if `version > forgotten_version`.
4. Otherwise: apply.

`takehome.json` declares `permanent`, so a newer upstream edit of a forgotten item stops at step 3.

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

An atomic's `lineage.items` are its live backers. A summary's `lineage.memories` are its member atomics, and its `lineage.items` are their distinct live backers, from a `LATERAL` subquery per summary. An atomic that gains or loses a source therefore never needs a `consolidate` call. Each read path is one statement, so under READ COMMITTED it sees one snapshot. Reads take no locks.

### Clean reads before cleanup

The rule filters only disconnects, which keep every row for a later connect. An upstream delete or a user forget instead purges, in its own transaction, the item's backers, each atomic left without one, and every summary built from such an atomic. One forget can delete up to five summaries, one for each topic of the item's facts. The filter costs a join on every read, and the purge costs a few deletes per forget.

## Locks

A memory change first takes the user's lock, `pg_advisory_xact_lock(hashtextextended(user_id, 0))`, held until commit or rollback. Memory changes therefore serialize per user and run in parallel across users. Rows in `atomics`, `backers`, `summaries`, and `dirty_topics` change only under that lock. Every transaction takes its locks in one order: the user lock, the item row, then the `sources` row.

| Transaction | Locks, in order |
| --- | --- |
| Upsert event | Item row, `sources` row |
| Upstream delete event | User, item row, `sources` row |
| User forget | User, item row |
| Disconnect or connect | User, `sources` row |
| Extraction commit | User, item row |
| Consolidation commit | User |

For a new item, the row lock is the insert's unique-index lock, and for a known item it is `SELECT ... FOR UPDATE`. A plain upsert changes no memory, so it skips the user lock, and a backfill's upserts wait only on their own rows. Disconnect and connect never lock item rows, because an upsert holds its item row while it inserts the `sources` row.

Both harness races meet on the item row. A forget that commits before an edit of the same item makes the edit find the tombstone. A forget that commits after the edit tombstones the edit's version, which is never extracted. An edit during an extraction makes the extraction commit discard its result.

## What a 2xx promises

A write handler commits its transaction, queues in memory the work the write left, and only then replies 200. After a crash, the startup scan finds that work in the tables. Only a malformed request gets a 400. An unexpected error is a JSON 500, never a 4xx, because the harness treats a 4xx other than 429 as final.

## Write paths

### `POST /v1/events`

`Store.ingest` runs one transaction:

1. For a delete event, take the user lock.
2. Insert the item row with `ON CONFLICT DO NOTHING`. A new upsert row is pending at `derived_version = 0`, and a new delete row starts at `derived_version = version`. If the insert succeeds, skip to step 6.
3. Otherwise lock the row `FOR UPDATE` and apply `decide_event`. On ignore, commit with no change.
4. For an upsert, set `version`, `kind`, and `content`, and clear `forgotten_version`. `facts` stays, so reads show the old atomics until the extraction commits.
5. For a delete, apply the fact diff from `facts` to the empty set. Set `version`, `kind`, and `derived_version = version`, and clear `content`, `facts`, and `forgotten_version`.
6. Add the `sources` row if it is missing, and commit. `ON CONFLICT DO NOTHING` never overwrites a disconnect.

### The fact diff

`Store._apply_facts` runs under the user lock and compares the old and new facts by `fact_key`:

1. Delete the item's backer rows for the removed facts.
2. In a second statement, which sees those deletes, delete each removed atomic with no backer left, and any summary of its topic that lists it.
3. Insert each added atomic with its embedding, using `ON CONFLICT DO NOTHING`, and the item's backer row.
4. Mark dirty the topic of each removed or added fact. A mark upserts the `dirty_topics` row with a new `gen` from `dirty_gen`.

A fact in both versions is untouched, so its atomic keeps its ID through an edit.

### `DELETE /v1/users/{u}/items/{s}/{i}`

`Store.forget_item` takes the user lock and inserts a version-0 tombstone if the item is unknown. Otherwise it locks the row, applies the fact diff from `facts` to the empty set, sets `forgotten_version = version`, and clears `content` and `facts`.

### Disconnect and connect

`Store.set_connected` takes the user lock, upserts the `sources` row with the new flag, and marks dirty every topic with a backer in the source. A disconnect before the source's first event inserts the row, so that event cannot reconnect the source. After a connect, the atomics are visible at once, and summaries follow through consolidation.

## Background jobs

A job is one attempt at one extraction or one consolidation. It holds a slot from its first read to its commit, so at most `SIDECAR_MAX_INFLIGHT` sidecar calls are in flight. A queued job holds a key, never a version or content.

### Extraction

1. Read `version` and `content` if the item is still pending. Otherwise end.
2. Call `extract(content)`.
3. In `commit_extraction`, take the user lock and lock the item row. If the item is still pending at the same `version`, apply the fact diff from `facts` to the result, and set `derived_version` and `facts`. Otherwise discard the result, and queue the item again if it is pending at a newer version.

An item sits in at most one queue or running job, so a burst of edits wastes at most one call.

### Consolidation

1. In one statement, read the topic's visible atomics sorted by `fact_key`, the summary's `member_keys`, and the dirty row's `gen`.
2. Below 3 atomics, or with keys equal to `member_keys`, skip the call. Otherwise call `consolidate`.
3. In `commit_topic`, take the user lock and read the visible keys again. If they changed, discard the result and mark the topic again in memory. Otherwise delete the summary below 3 keys, or store the new one if the call ran. Then delete the dirty row if its `gen` is unchanged.

`consolidate` is deterministic and ignores order, so an unchanged key set means a correct result. A mark during the job changes `gen`, so the row stays and the topic runs again. A change that only adds or removes a backer marks the topic, but its job makes no call.

### Retries and timeouts

| Failure | Outcome |
| --- | --- |
| 429, any 5xx, connection error, 30 s timeout, malformed 200 body | Retry |
| Unexpected exception in the job, such as a Postgres error | Retry, log the traceback |
| Any other status, such as 400 | Log and drop the job |

A retry gives back its slot, sleeps 50 ms doubling up to 2 s, times a random factor from 0.5 to 1.5, and goes to the front of its queue. Retries have no limit, and the engine logs a warning at the eighth failure in a row. The commit checks above reject any result whose input changed, so no slow or retried call commits a stale result. A dropped job leaves its item pending, or its topic dirty, until the next write to it or the next restart.

The client opens a new TCP connection for each call, because reused connections stalled on a delayed ACK. [verification.md](verification.md) has the cause and the measurements.

## Scheduling under the rate limit

The dispatcher starts a job whenever a slot is free and `Scheduler.next_job` returns one. Work waits in three lanes, each a line of FIFO queues that take turns:

- `live`: one queue per user and source, while it holds 32 items or fewer.
- `bulk`: the same queues while they hold more than 32.
- `consolidate`: one queue per user, of topics whose debounce has ended.

A queue that crosses 32 moves to the back of the other lane. The queue at the head of a lane gives up one job and goes to the back. A retried job goes to the front of its own queue.

Each `next_job` call takes the next slot of the cycle `live`, `live`, `live`, `bulk`, `bulk`, `consolidate`. If that lane has nothing ready, the call falls back in a fixed order:

| Slot | Lanes tried, in order |
| --- | --- |
| `live` | `live`, `bulk`, `consolidate` |
| `bulk` | `bulk`, `live`, `consolidate` |
| `consolidate` | `consolidate`, `live`, `bulk` |

No slot idles while any lane has work. Of every six jobs started, `live` gets at least three whenever it has work, and `bulk` at least two. A live event from another source never waits behind a backfill, and the backfill never starves. `consolidate` gets at most one while any item waits, at least one whenever a topic is ready, and all six when no item waits. A summary built while its user's items still wait is usually rebuilt soon after, so the cap saves calls.

### Debounce

Every write that can change a topic's visible key set marks the topic, and the scheduler keeps the first and last mark times in memory. The topic is ready at `min(last + 0.5 s, first + 5 s)`, where `first` is the first mark since its last dispatch. A topic never runs twice at once. A mark during a run starts a new timer when the run ends, and a topic whose call failed is ready again after its backoff.

## Read paths

- `GET /recall` loads the user's visible memories in one statement. Python scores each with `cosine(embed(q), embedding)` and returns the top `k` by score, then by `id`. `k` defaults to 10 and is clamped to 1 to 100.
- `GET /memories` loads the same set, keeps the memories whose `id` sorts after `cursor`, and returns `limit` of them, 500 by default, clamped to 1 to 1,000. `next_cursor` is the page's last `id`, or null at the end. Every page loads the full set, so a full listing costs pages times memories.
- `GET /memories/{id}` picks the atomic or the summary query by ID prefix.

## Startup and crash recovery

Every state change is one transaction, so `kill -9` leaves either the whole commit or nothing, and all pending work is in the tables. `python -m app` starts in this order:

1. Listen on port 8080. Every route, `/v1/health` included, returns 503 until step 5.
2. Open the pool, retrying every 0.5 s until Postgres accepts connections.
3. Run `schema.sql`.
4. In `Engine.recover`, queue every pending item in `seq` order and mark every `dirty_topics` row in memory. There is no source filter, so items of a disconnected source are extracted before a connect.
5. Start the dispatcher and set the ready flag.

If step 3 or 4 fails, the process drops the pool, waits 1 s, and starts again at step 2. Recovered topics get new timers, so each is ready 0.5 s after recovery. A call in flight at the kill runs again from its first read and gives the same result.

## At 100 times the data

The README says what breaks first. In code, app processes would share the 20 slots through 20 advisory lock keys and claim pending items with `FOR UPDATE SKIP LOCKED`. `_apply_facts` would store each summary's item lineage, and `GET /memories` would page in SQL with `WHERE id > $cursor ORDER BY id LIMIT $limit`.
