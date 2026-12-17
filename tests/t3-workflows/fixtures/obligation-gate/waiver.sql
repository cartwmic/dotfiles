-- Synthetic owner message and answer for the waiver journey's temporary store.
INSERT INTO orchestration_v2_projection_messages VALUES (
    'm-db-1', '2026-12-16T10:02:00.000Z',
    '{"createdBy": "user", "creationSource": "web", "text": "override judge-reviewer-a on aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa."}'
);
INSERT INTO workflow_steps VALUES (
    'wf-db', 'waive-step', 'ask', '2026-12-16T10:00:00.000Z',
    '{"choice": "override", "answeredAt": "2026-12-16T10:05:00.000Z", "answeredBy": "Michael", "ownerMessage": "m-db-1"}'
);
