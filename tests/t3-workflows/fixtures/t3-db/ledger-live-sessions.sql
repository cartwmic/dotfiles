-- Made-up harness sessions for test_sqlite_live_states_and_cli_only_when_unavailable, and the background tasks each still waits on.
INSERT INTO orchestration_v2_projection_provider_threads (provider_thread_id, thread_id, provider, status, updated_at, payload_json) VALUES
  ('s1', 'background', 'test', 'idle', '2026-01-01T00:00:00.000Z', '{"pendingBackgroundTasks":[{"taskId":"t1"}]}'),
  ('s2', 'background-done', 'test', 'idle', '2026-01-01T00:00:00.000Z', '{"pendingBackgroundTasks":[]}'),
  ('s3', 'old-session', 'test', 'idle', '2026-01-01T00:00:00.000Z', '{"pendingBackgroundTasks":[]}'),
  ('s0', 'old-session', 'test', 'idle', '2026-01-01T00:00:00.000Z', '{"pendingBackgroundTasks":[{"taskId":"t0"}]}');
UPDATE orchestration_v2_projection_threads SET active_provider_thread_id = 's1' WHERE thread_id = 'background';
UPDATE orchestration_v2_projection_threads SET active_provider_thread_id = 's2' WHERE thread_id = 'background-done';
UPDATE orchestration_v2_projection_threads SET active_provider_thread_id = 's3' WHERE thread_id = 'old-session';
