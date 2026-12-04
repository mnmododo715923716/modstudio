CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    disabled INTEGER NOT NULL DEFAULT 0,
    max_projects INTEGER,
    created_at REAL NOT NULL
);

CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    last_seen REAL NOT NULL
);

CREATE TABLE login_attempts (
    username TEXT NOT NULL,
    ip TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX login_attempts_idx ON login_attempts(username, ts);

CREATE TABLE projects (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    mod_id TEXT NOT NULL,
    package TEXT NOT NULL,
    mod_version TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    profile_id TEXT NOT NULL,
    minecraft TEXT NOT NULL,
    loader TEXT NOT NULL,
    loader_version TEXT NOT NULL,
    claude_session_id TEXT,
    latest_build_id INTEGER,
    latest_verified_build_id INTEGER,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0,
    create_request_id TEXT NOT NULL,
    UNIQUE (owner_id, mod_id),
    UNIQUE (owner_id, create_request_id)
);

CREATE TABLE claude_sessions (
    id INTEGER PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    session_id TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('new', 'resumed', 'rebuilt_from_summary')),
    parent_session_id TEXT,
    task_id TEXT,
    transcript_persisted INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    UNIQUE (project_id, session_id)
);

CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL CHECK (kind IN ('create', 'develop', 'repair')),
    prompt TEXT NOT NULL,
    state TEXT NOT NULL,
    phase_detail TEXT NOT NULL DEFAULT '',
    client_request_id TEXT NOT NULL,
    upload_ids TEXT NOT NULL DEFAULT '[]',
    attempt INTEGER NOT NULL DEFAULT 0,
    supervisor_id TEXT,
    container_id TEXT,
    container_name TEXT,
    heartbeat_at REAL,
    deadline REAL,
    event_cursor INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    exit_reason TEXT,
    exit_code INTEGER,
    result_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    UNIQUE (project_id, client_request_id)
);
-- Only one non-terminal task per project, enforced by the database (not a Python lock).
CREATE UNIQUE INDEX tasks_one_active_per_project ON tasks(project_id)
    WHERE state IN ('queued', 'dispatched', 'running', 'initializing', 'starting_desktop', 'building',
                    'repairing', 'validating', 'starting_game', 'testing', 'cancelling');
CREATE INDEX tasks_state_idx ON tasks(state, created_at);

CREATE TABLE task_events (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    seq INTEGER NOT NULL,
    ts REAL NOT NULL,
    type TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (task_id, seq)
);

CREATE TABLE messages (
    id INTEGER PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    task_id TEXT,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'platform', 'build')),
    content TEXT NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}',
    dedupe_key TEXT UNIQUE,
    created_at REAL NOT NULL
);
CREATE INDEX messages_project_idx ON messages(project_id, id);

CREATE TABLE uploads (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    display_name TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    encoding TEXT NOT NULL,
    kind TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE builds (
    id INTEGER PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    task_id TEXT NOT NULL REFERENCES tasks(id),
    attempt INTEGER NOT NULL,
    build_no INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('candidate', 'verified', 'test_failed', 'rejected')),
    test_status TEXT NOT NULL DEFAULT 'pending',
    jar_name TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    log_path TEXT,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    commit_sha TEXT NOT NULL,
    tree_sha TEXT,
    minecraft TEXT NOT NULL,
    loader TEXT NOT NULL,
    loader_version TEXT NOT NULL,
    jdk INTEGER,
    mod_version TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    inspection TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    UNIQUE (task_id, attempt),
    UNIQUE (project_id, build_no)
);

CREATE TABLE test_results (
    id INTEGER PRIMARY KEY,
    build_id INTEGER REFERENCES builds(id),
    task_id TEXT NOT NULL REFERENCES tasks(id),
    attempt INTEGER NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL DEFAULT '{}',
    evidence TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL,
    UNIQUE (task_id, attempt)
);

CREATE TABLE supervisors (
    id TEXT PRIMARY KEY,
    last_seen REAL NOT NULL,
    info TEXT NOT NULL DEFAULT '{}'
);
