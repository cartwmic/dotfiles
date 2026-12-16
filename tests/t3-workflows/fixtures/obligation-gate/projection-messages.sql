-- SYNTHETIC: these two owner messages are fake rows for the obligation-gate journey only.
-- The live T3 store is never copied or written.
INSERT INTO orchestration_v2_projection_messages VALUES ('m1', '2026-12-16T10:02:00.000Z', '{"createdBy": "user", "creationSource": "server", "text": "approve"}');
INSERT INTO orchestration_v2_projection_messages VALUES ('m2', '2026-12-16T10:02:00.000Z', '{"createdBy": "user", "creationSource": "mobile", "text": "approve"}');
