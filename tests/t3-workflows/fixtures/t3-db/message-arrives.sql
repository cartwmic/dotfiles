-- A message that reached its thread, as T3 records it. test_decision.py fills in THREAD_ID and PAYLOAD_HEX (made-up values).
INSERT INTO orchestration_v2_projection_messages (message_id, thread_id, role, streaming, created_at, updated_at, payload_json)
VALUES (hex(randomblob(8)), 'THREAD_ID', 'user', 0, 'now', 'now', cast(x'PAYLOAD_HEX' AS TEXT));
