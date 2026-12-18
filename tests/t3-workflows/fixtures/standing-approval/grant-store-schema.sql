-- SYNTHETIC: minimal T3 store schema matching installed statev2.sqlite columns for AGENT-441 journeys only.
-- No live T3 database is copied or written.
CREATE TABLE workflow_runs (
  run_id TEXT PRIMARY KEY,
  idempotency_key TEXT,
  workflow TEXT,
  status TEXT,
  input_json TEXT,
  result_json TEXT,
  ended_at TEXT
);
CREATE TABLE workflow_waits (
  token TEXT PRIMARY KEY,
  run_id TEXT,
  name TEXT,
  workflow TEXT,
  key TEXT,
  schema_json TEXT,
  request_json TEXT,
  opened_at TEXT,
  signalled_at TEXT,
  woke_json TEXT
);
CREATE TABLE workflow_steps (
  run_id TEXT,
  name TEXT,
  kind TEXT,
  status TEXT,
  started_at TEXT,
  result_json TEXT,
  ended_at TEXT
);
CREATE TABLE auth_sessions (
  session_id TEXT PRIMARY KEY,
  client_device_type TEXT,
  revoked_at TEXT
);
CREATE TABLE orchestration_v2_projection_messages (
  message_id TEXT PRIMARY KEY,
  created_at TEXT,
  payload_json TEXT
);
