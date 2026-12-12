CREATE TABLE IF NOT EXISTS platform_users (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS key_policies (
    account INTEGER PRIMARY KEY REFERENCES billing_accounts(id),
    user_id INTEGER REFERENCES platform_users(id), enabled INTEGER NOT NULL DEFAULT 1,
    expires_at INTEGER, models TEXT, concurrency INTEGER NOT NULL DEFAULT 0,
    rpm INTEGER NOT NULL DEFAULT 0, daily_seconds INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS api_calls (
    id INTEGER PRIMARY KEY, account INTEGER REFERENCES billing_accounts(id),
    at REAL NOT NULL, method TEXT NOT NULL, route TEXT NOT NULL, status INTEGER, metered INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS calls_by_key ON api_calls(account,at);
CREATE TABLE IF NOT EXISTS platform_settings(name TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS model_settings(model TEXT PRIMARY KEY,enabled INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS node_models(node TEXT PRIMARY KEY REFERENCES nodes(id),profiles TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS generation_requests (
    job TEXT PRIMARY KEY REFERENCES jobs(id), request TEXT NOT NULL, requirements TEXT NOT NULL,
    prepare_after REAL NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS uploaded_assets (
    id TEXT PRIMARY KEY, account INTEGER NOT NULL REFERENCES billing_accounts(id),
    mime TEXT NOT NULL, body BLOB NOT NULL, created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS callback_log (
    id INTEGER PRIMARY KEY, event_id TEXT NOT NULL, task TEXT NOT NULL, at INTEGER NOT NULL,
    attempt INTEGER NOT NULL, delivered INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS video_results (
    task TEXT PRIMARY KEY REFERENCES seedance_tasks(id), backend TEXT NOT NULL, object_key TEXT,
    metadata TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_objects (object_key TEXT PRIMARY KEY, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS execution_records (
    id INTEGER PRIMARY KEY, job TEXT NOT NULL REFERENCES jobs(id), at REAL NOT NULL,
    node TEXT, status TEXT NOT NULL, snapshot TEXT
);
CREATE INDEX IF NOT EXISTS execution_history ON execution_records(job,id);
CREATE TABLE IF NOT EXISTS legacy_models(node TEXT PRIMARY KEY REFERENCES nodes(id),profiles TEXT NOT NULL);
