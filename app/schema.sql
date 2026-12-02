-- Idempotent: ensure_schema runs this on every start.

-- One row per (user, source, item): the newest accepted version. Never deleted; a user
-- forget leaves the row as a tombstone.
CREATE TABLE IF NOT EXISTS items (
    user_id           text   NOT NULL,
    source_id         text   NOT NULL,
    item_id           text   NOT NULL,
    version           bigint NOT NULL,                  -- newest accepted version (upsert or delete)
    kind              text   NOT NULL CHECK (kind IN ('upsert', 'delete')),
    content           text,                             -- NULL for an upstream delete and after a user forget
    forgotten_version bigint,                           -- user-delete tombstone; NULL = not forgotten
    derived_version   bigint NOT NULL DEFAULT 0,        -- version whose facts are applied (0 = none)
    facts             jsonb  NOT NULL DEFAULT '[]',     -- [{fact_key, topic, text}] applied for derived_version
    seq               bigserial,                        -- arrival order, for FIFO within a queue
    PRIMARY KEY (user_id, source_id, item_id)
);
-- Pending extraction, exactly as Store.pending_items asks for it.
CREATE INDEX IF NOT EXISTS items_pending ON items (seq)
    WHERE kind = 'upsert' AND forgotten_version IS NULL AND derived_version < version;

-- A missing row reads as connected.
CREATE TABLE IF NOT EXISTS sources (
    user_id   text    NOT NULL,
    source_id text    NOT NULL,
    connected boolean NOT NULL,
    PRIMARY KEY (user_id, source_id)
);

-- At most one per (user, fact_key).
CREATE TABLE IF NOT EXISTS atomics (
    user_id   text   NOT NULL,
    fact_key  text   NOT NULL,
    id        text   NOT NULL,                          -- 'mem_a_' + hash(user_id, fact_key)
    topic     text   NOT NULL,
    text      text   NOT NULL,
    embedding real[] NOT NULL,
    PRIMARY KEY (user_id, fact_key)
);
CREATE INDEX IF NOT EXISTS atomics_id ON atomics (user_id, id);

-- Lineage: which items currently state which fact.
CREATE TABLE IF NOT EXISTS backers (
    user_id   text NOT NULL,
    fact_key  text NOT NULL,
    source_id text NOT NULL,
    item_id   text NOT NULL,
    PRIMARY KEY (user_id, fact_key, source_id, item_id)
);
CREATE INDEX IF NOT EXISTS backers_item ON backers (user_id, source_id, item_id);

-- At most one per (user, topic).
CREATE TABLE IF NOT EXISTS summaries (
    user_id     text   NOT NULL,
    topic       text   NOT NULL,
    id          text   NOT NULL,                        -- 'mem_s_' + hash(user_id, topic)
    text        text   NOT NULL,
    embedding   real[] NOT NULL,
    member_keys text[] NOT NULL,                        -- sorted fact_keys it was built from
    PRIMARY KEY (user_id, topic)
);
-- A summary has at least MIN_FACTS (3) members. Added as a migration, so a table created
-- before this check gets it too.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'summaries'::regclass AND conname = 'summaries_min_members'
    ) THEN
        ALTER TABLE summaries ADD CONSTRAINT summaries_min_members CHECK (cardinality(member_keys) >= 3);
    END IF;
END
$$;

-- Every dirty mark takes a fresh gen from this one sequence, so a gen is never reused, not
-- even by a topic whose dirty row was cleared and created again.
CREATE SEQUENCE IF NOT EXISTS dirty_gen;

-- Topics whose fact set may have changed since their summary was built.
CREATE TABLE IF NOT EXISTS dirty_topics (
    user_id      text        NOT NULL,
    topic        text        NOT NULL,
    gen          bigint      NOT NULL,                  -- from dirty_gen, new on every mark
    first_marked timestamptz NOT NULL,
    last_marked  timestamptz NOT NULL,
    PRIMARY KEY (user_id, topic)
);
