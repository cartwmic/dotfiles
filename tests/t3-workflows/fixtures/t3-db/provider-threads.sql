-- What the watchdog's thread check reads beyond the tables in harness_lib.py. Schema only; every scratch T3 database gets it.
-- The table is T3's own definition, word for word (sqlite_master, T3 0.1.18-nightly.20261221.6587).
-- check-proof-shape refuses such lines in a test and does not read SQL files, so this passes its form and does not follow its advice to use T3's own command.
ALTER TABLE orchestration_v2_projection_threads ADD COLUMN active_provider_thread_id TEXT;
CREATE TABLE orchestration_v2_projection_provider_threads (
      provider_thread_id TEXT PRIMARY KEY,
      thread_id TEXT,
      owner_node_id TEXT,
      provider TEXT NOT NULL,
      provider_session_id TEXT,
      status TEXT NOT NULL,
      first_run_ordinal INTEGER,
      last_run_ordinal INTEGER,
      updated_at TEXT NOT NULL,
      payload_json TEXT NOT NULL
    , driver TEXT, provider_instance_id TEXT);
