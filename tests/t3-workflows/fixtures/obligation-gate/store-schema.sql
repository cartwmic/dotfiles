-- SYNTHETIC: these rows and this schema are a minimal fake store for the obligation-gate journey only.
-- The live T3 store is never copied or written.
CREATE TABLE workflow_steps (run_id TEXT, name TEXT, kind TEXT, started_at TEXT, result_json TEXT);
CREATE TABLE auth_sessions (session_id TEXT, client_device_type TEXT);
CREATE TABLE orchestration_v2_projection_messages (message_id TEXT, created_at TEXT, payload_json TEXT);
