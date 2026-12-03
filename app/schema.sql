CREATE TABLE IF NOT EXISTS items (
    user_id           text   NOT NULL,
    source_id         text   NOT NULL,
    item_id           text   NOT NULL,
    version           bigint NOT NULL,
    kind              text   NOT NULL CHECK (kind IN ('upsert', 'delete')),
    content           text,
    forgotten_version bigint,
    derived_version   bigint NOT NULL DEFAULT 0,
    facts             jsonb  NOT NULL DEFAULT '[]',
    seq               bigserial,
    PRIMARY KEY (user_id, source_id, item_id)
);
CREATE INDEX IF NOT EXISTS items_pending ON items (seq)
    WHERE kind = 'upsert' AND forgotten_version IS NULL AND derived_version < version;

CREATE TABLE IF NOT EXISTS sources (
    user_id   text    NOT NULL,
    source_id text    NOT NULL,
    connected boolean NOT NULL,
    PRIMARY KEY (user_id, source_id)
);

CREATE TABLE IF NOT EXISTS atomics (
    user_id   text   NOT NULL,
    fact_key  text   NOT NULL,
    id        text   NOT NULL,
    topic     text   NOT NULL,
    text      text   NOT NULL,
    embedding real[] NOT NULL,
    PRIMARY KEY (user_id, fact_key)
);
CREATE INDEX IF NOT EXISTS atomics_id ON atomics (user_id, id);

CREATE TABLE IF NOT EXISTS backers (
    user_id   text NOT NULL,
    fact_key  text NOT NULL,
    source_id text NOT NULL,
    item_id   text NOT NULL,
    PRIMARY KEY (user_id, fact_key, source_id, item_id)
);
CREATE INDEX IF NOT EXISTS backers_item ON backers (user_id, source_id, item_id);

CREATE TABLE IF NOT EXISTS summaries (
    user_id     text   NOT NULL,
    topic       text   NOT NULL,
    id          text   NOT NULL,
    text        text   NOT NULL,
    embedding   real[] NOT NULL,
    member_keys text[] NOT NULL,
    PRIMARY KEY (user_id, topic)
);
-- Added as a migration, so a table created before this check gets it too.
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

CREATE SEQUENCE IF NOT EXISTS dirty_gen;

CREATE TABLE IF NOT EXISTS dirty_topics (
    user_id      text        NOT NULL,
    topic        text        NOT NULL,
    gen          bigint      NOT NULL,
    first_marked timestamptz NOT NULL,
    last_marked  timestamptz NOT NULL,
    PRIMARY KEY (user_id, topic)
);
