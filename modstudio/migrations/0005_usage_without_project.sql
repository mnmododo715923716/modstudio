-- Model calls that belong to no project yet (one-sentence requirement drafts, 2026-11-08) are billed too:
-- usage_records.project_id becomes nullable. SQLite cannot drop NOT NULL in place, so the table is rebuilt.
CREATE TABLE usage_records_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT REFERENCES projects(id),
    task_id TEXT REFERENCES tasks(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    purpose TEXT NOT NULL,
    session_id TEXT,
    source TEXT NOT NULL CHECK (source IN ('result', 'transcript', 'backfill')),
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    models TEXT NOT NULL DEFAULT '{}',
    price_input REAL NOT NULL,
    price_output REAL NOT NULL,
    price_cache_write REAL NOT NULL,
    price_cache_read REAL NOT NULL,
    cost_usd REAL NOT NULL,
    dedupe_key TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL
);
INSERT INTO usage_records_new (id, project_id, task_id, user_id, purpose, session_id, source, input_tokens, output_tokens,
    cache_creation_tokens, cache_read_tokens, models, price_input, price_output, price_cache_write, price_cache_read, cost_usd,
    dedupe_key, created_at)
SELECT id, project_id, task_id, user_id, purpose, session_id, source, input_tokens, output_tokens, cache_creation_tokens,
    cache_read_tokens, models, price_input, price_output, price_cache_write, price_cache_read, cost_usd, dedupe_key, created_at
FROM usage_records;
DROP TABLE usage_records;
ALTER TABLE usage_records_new RENAME TO usage_records;
CREATE INDEX usage_project_idx ON usage_records(project_id, created_at);
CREATE INDEX usage_task_idx ON usage_records(task_id);
CREATE INDEX usage_user_idx ON usage_records(user_id);
CREATE INDEX usage_purpose_idx ON usage_records(user_id, purpose, created_at);
