-- Thirteen synthetic T3 threads for SeatsFromT3 in ../test_audit_scripts.py, one per way a thread gets its seat. Load it into the tables make_home creates.
-- The expected seats are in that test. No row comes from a real store.
create temp table seated (tid text, instance text, title text, payload text, brief text, extra text);
insert into seated values
  ('lead-claudeAgent', 'claudeAgent', 'Lead one',         '{"createdBy": "agent"}', 'Seat: Lead · model x', '{}'),
  ('lead-codex',       'codex',       'Lead two',         '{"createdBy": "agent"}', 'Seat: Lead · model x', '{}'),
  ('lead-antigravity', 'antigravity', 'Lead three',       '{"createdBy": "agent"}', 'Seat: Lead · model x', '{}'),
  ('lead-cursor',      'cursor',      'Lead four',        '{"createdBy": "agent"}', 'Seat: Lead · model x', '{}'),
  ('lead-pi',          'pi',          'Lead five',        '{"createdBy": "agent"}', 'Seat: Lead · model x', '{}'),
  ('lead-old',         'seat-lead',   'Lead six',         '{}',                     'Seat: scout', '{}'),
  ('lead-no-seat',     'claudeAgent', 'Lead seven',       '{"createdBy": "agent"}', 'Own the export and report back.', '{}'),
  ('builder-old',      'seat-builder', 'Export part one', '{"createdBy": "agent"}', 'Own the export and report back.', '{}'),
  ('builder',          'claudeAgent', 'Export part two',  '{"createdBy": "agent"}', 'Seat: Builder, x', '{}'),
  ('reviewer',         'codex',       'Export check',     '{"createdBy": "agent"}', 'Seat: Reviewer astra, x', '{}'),
  ('planner',          'claudeAgent', 'Export outline',   '{"createdBy": "agent"}', 'Seat: planner. Model: x', '{}'),
  ('helper',           'claudeAgent', 'A helper',         '{"createdBy": "agent", "lineage": {"relationshipToParent": "subagent", "parentThreadId": "lead-no-seat"}}', 'Own the export and report back.', '{}'),
  ('scheduled',        'claudeAgent', 'A scheduled job',  '{"createdBy": "agent"}', 'Own the export and report back.', '{"scheduledTaskId": "scheduled-task:1"}');

insert into orchestration_v2_projection_threads
  select tid, title, '2026-11-20T10:00:00.000Z', null, null, instance, json_set(payload, '$.providerInstanceId', instance) from seated;
-- The first message, sent before the audit window. The padding makes it long enough to count as a brief.
insert into orchestration_v2_projection_messages
  select 'm1-' || tid, tid, 'r0-' || tid, '2026-11-20T10:00:00.000Z', 'user',
         json_patch(json_object('createdBy', 'agent', 'text', brief || char(10) || replace(hex(zeroblob(400)), '0', 'x')), extra) from seated;
-- Inside the window, a later message quotes another seat's line: only the first message names the thread's own seat.
insert into orchestration_v2_projection_messages
  select 'm2-' || tid, tid, 'r1-' || tid, '2026-12-03T10:00:00.000Z', 'user', json_object('createdBy', 'agent', 'text', 'Seat: reviewer' || char(10) || 'quoted') from seated;
insert into orchestration_v2_projection_provider_threads
  select tid, instance, json_object('providerInstanceId', instance, 'nativeThreadRef', json_object('nativeId', 's-' || tid)) from seated;
insert into orchestration_v2_projection_runs
  select 'r1-' || tid, tid, 'failed', '2026-12-03T10:00:00.000Z', '2026-12-03T10:10:00.000Z', instance,
         json_object('startedAt', '2026-12-03T10:00:01.000Z', 'userMessageId', 'm2-' || tid, 'providerInstanceId', instance) from seated;
drop table seated;
