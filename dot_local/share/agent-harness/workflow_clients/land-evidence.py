"""Read T3's recorded decision or exact completed agent turn. No thread defaults."""
import json
import os
from pathlib import Path
import sqlite3
import sys


def evidence(db, kind, args):
    if kind == "project":
        path, = args
        row = db.execute("SELECT project_id FROM projection_projects WHERE workspace_root=? AND deleted_at IS NULL",
                         (path,)).fetchone()
        if not row:
            row = db.execute("SELECT project_id FROM orchestration_v2_projection_threads WHERE thread_id=?",
                             (os.environ.get("T3CODE_THREAD_ID"),)).fetchone()
        if row:
            return row[0]
    if kind == "review":
        run, step, thread = args
        row = db.execute("""
          SELECT json_extract(r.payload_json, '$.modelSelection.model'),
                 json_extract(r.payload_json, '$.executedModel'),
                 json_extract(r.payload_json, '$.activeAttemptId'), r.run_id
          FROM workflow_steps s JOIN orchestration_v2_projection_runs r
          ON r.run_id=s.turn_id AND r.thread_id=s.thread_id
          WHERE s.run_id=? AND s.name=? AND s.thread_id=? AND s.kind='agent'
            AND s.status='completed' AND r.status='completed'""", (run, step, thread)).fetchone()
        if row:
            requested, executed, attempt, turn = row
            # This T3 release projects executedModel from the provider turn.
            # The agent's own structured reply is never identity evidence.
            if executed is None and attempt:
                models = db.execute("""
                  SELECT DISTINCT json_extract(t.payload_json, '$.model')
                  FROM orchestration_v2_projection_run_attempts a
                  JOIN orchestration_v2_projection_provider_turns t
                    ON t.run_attempt_id=a.attempt_id AND t.thread_id=a.thread_id
                  WHERE a.attempt_id=? AND a.thread_id=? AND a.status='completed'
                    AND t.status='completed' AND a.run_id=?""", (attempt, thread, turn)).fetchall()
                if len(models) == 1:
                    executed = models[0][0]
            if isinstance(executed, str) and executed.strip():
                return dict(model=requested, executedModel=executed)
    if kind == "card":
        card, = args
        row = db.execute("""
          SELECT w.input_json, w.result_json, s.result_json, s.started_at
          FROM workflow_runs w JOIN workflow_steps s ON s.run_id=w.run_id
          WHERE w.run_id=? AND w.workflow='decision' AND w.status='completed'
            AND s.name='decision' AND s.status='completed'""", (card,)).fetchone()
        if row:
            question, result, answer = map(json.loads, row[:3])
            if (result['outcome'] != 'answered' or result['choice'] != answer['choice']
                    or question['key'] != result['key']):
                raise ValueError("unanswered or inconsistent decision")
            choices = [v if isinstance(v, str) else v['value'] for v in question['choices']]
            data = dict(id=card, key=result['key'], decision=question['decision'], choices=choices,
                        choice=result['choice'], reason=answer.get('reason'), answeredBy='')
            if answer.get('answeredBy') and answer.get('answeredBySession') and db.execute("""
                    SELECT 1 FROM auth_sessions WHERE session_id=? AND revoked_at IS NULL
                      AND client_device_type IN ('desktop', 'mobile')""", (answer['answeredBySession'],)).fetchone():
                data['answeredBy'] = 'owner'
            elif answer.get('answeredBy') == 'Main' and answer.get('ownerMessage'):
                message = db.execute("""
                  SELECT json_extract(payload_json, '$.text') FROM orchestration_v2_projection_messages
                  WHERE message_id=? AND thread_id=? AND role='user'
                    AND json_extract(payload_json, '$.createdBy')='user'
                    AND json_extract(payload_json, '$.creationSource') IN ('mobile','web')
                    AND julianday(created_at)>julianday(?) AND julianday(created_at)<julianday(?)
                    AND NOT EXISTS (
                      SELECT 1 FROM workflow_steps other WHERE other.name='decision' AND other.run_id<>?
                      AND json_extract(other.result_json, '$.ownerMessage')=message_id
                    )""", (answer['ownerMessage'], 'a6ef7baf-c273-4a3e-91f8-535cef4d7aaf',
                            row[3], answer['answeredAt'], card)).fetchone()
                if message:
                    data.update(answeredBy='Main', ownerMessage=answer['ownerMessage'], messageText=message[0])
            return data
    raise ValueError("No completed T3 evidence for " + kind)


if __name__ == "__main__":
    db_path = Path.home() / ".t3/userdata/statev2.sqlite"
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
        print(json.dumps(evidence(db, sys.argv[1], sys.argv[2:])))
