-- Token usage per Claude Code run and its cost at the prices in force when it was recorded.
CREATE TABLE usage_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL REFERENCES projects(id),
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
CREATE INDEX usage_project_idx ON usage_records(project_id, created_at);
CREATE INDEX usage_task_idx ON usage_records(task_id);
CREATE INDEX usage_user_idx ON usage_records(user_id);
