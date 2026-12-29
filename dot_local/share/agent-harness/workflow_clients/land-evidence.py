"""Read T3's recorded decision or exact completed agent turn. No thread defaults."""
import json
import re
import subprocess
from pathlib import Path
import sqlite3
import sys


def main_thread_id():
    """Read the same trusted Main destination as the decision workflow and its replays."""
    source = (Path.home() / ".t3/workflows/decision.ts").read_text()
    thread, = re.findall(r'^const MAIN_THREAD_ID\s*=\s*"([a-zA-Z0-9._:-]+)"', source, re.MULTILINE)
    return thread


def from_owner_sign_in(message_id):
    """Did the owner's own outside sign-in, such as the voice assistant, send this message? T3 writes the sign-in into the id.

    The private file holds that sign-in's id. Without the file no outside sign-in speaks for the owner."""
    path = Path.home() / ".config/agent-harness/owner-sign-in"
    sign_in = path.read_text().strip() if path.is_file() else ""
    return bool(sign_in) and message_id.startswith(f"message:mcp:client%3A{sign_in}:")


def common_dir(root):
    if not (root / ".git").exists():
        return None
    result = subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            capture_output=True, text=True, check=False)
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else None


def project_id(db, checkout):
    root = Path(checkout).resolve()
    projects = [(key, Path(folder).resolve()) for key, folder in db.execute(
        "SELECT project_id, workspace_root FROM projection_projects WHERE deleted_at IS NULL")]
    matches = [key for key, folder in projects if folder == root]
    if not matches:
        common = common_dir(root)
        if common:
            matches = [key for key, folder in projects if folder == common.parent]
            if not matches:
                matches = [key for key, folder in projects if common_dir(folder) == common]
    if len(matches) != 1:
        raise ValueError("Expected one T3 project for this checkout")
    return matches[0]


def is_open_thread(db, thread_id):
    bare = thread_id.removeprefix("mcp:")
    if not bare:
        return False
    return db.execute("""
      SELECT 1 FROM orchestration_v2_projection_threads
      WHERE thread_id IN (?, ?)
        AND archived_at IS NULL AND deleted_at IS NULL
        AND (NOT json_valid(payload_json) OR json_extract(payload_json, '$.settledAt') IS NULL)
      LIMIT 1""", (bare, f"mcp:{bare}")).fetchone() is not None


def evidence(db, kind, args):
    if kind == "before-choice":
        run, thread = args
        row = db.execute("SELECT workflow, input_json FROM workflow_runs WHERE run_id=?", (run,)).fetchone()
        if not row:
            return False
        if row[0] != "decision":
            return True
        choices = json.loads(row[1]).get("choices") or []
        if not any(isinstance(c, dict) and c.get("jobs") for c in choices):
            return True
        return thread.removeprefix("mcp:") == main_thread_id() and bool(answer_evidence(db, json.load(sys.stdin))["answeredBy"])
    if kind == "job-owner":
        return bool(answer_evidence(db, json.load(sys.stdin))["answeredBy"])
    if kind == "main":
        return main_thread_id()
    if kind == "review-lead":
        run, = args
        row = db.execute("""
          SELECT json_extract(input_json, '$.notifyThreadId') FROM workflow_runs
          WHERE workflow='review' AND run_id=?""", (run,)).fetchone()
        tid = row[0] if row and isinstance(row[0], str) else ""
        return tid if tid and is_open_thread(db, tid) else ""
    if kind == "open-thread":
        tid, = args
        return tid if isinstance(tid, str) and tid and is_open_thread(db, tid) else ""
    if kind == "project":
        checkout, = args
        return project_id(db, checkout)
    if kind == "review-panel":
        run, repo, pr, head = args
        row = db.execute("""
          SELECT s.result_json FROM workflow_steps s JOIN workflow_runs r ON r.run_id=s.run_id
          WHERE s.run_id=? AND r.workflow='review' AND s.name='review-panel' AND s.kind='step'
            AND s.status='completed' AND json_extract(r.input_json,'$.repo')=?
            AND json_extract(r.input_json,'$.pr')=?""", (run, repo, int(pr))).fetchone()
        if row:
            panel = json.loads(json.loads(row[0])).get("value")
            if panel and panel.get("head") == head:
                return panel["accounts"]
        return None
    if kind == "review-thread":
        run, step, model = args
        row = db.execute("""
          SELECT s.thread_id FROM workflow_steps s JOIN orchestration_v2_projection_runs r
          ON r.run_id=s.turn_id AND r.thread_id=s.thread_id
          WHERE s.run_id=? AND s.name=? AND s.kind='agent'
            AND s.status='completed' AND r.status='completed'
            AND json_extract(r.payload_json, '$.modelSelection.model')=?""", (run, step, model)).fetchone()
        return row[0] if row and is_open_thread(db, row[0]) else ""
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
    if kind in ("withdrawal", "duplicate"):
        card, prefix, *expected = args
        rows = db.execute("""
          SELECT w.run_id, w.status, json_extract(w.input_json, '$.key'), w.result_json, s.status, s.result_json
          FROM workflow_runs w LEFT JOIN workflow_steps s ON s.run_id=w.run_id AND s.name='decision'
          WHERE w.workflow='decision' AND instr(json_extract(w.input_json, '$.key'), ?)=1""", (prefix,))
        withdrawal = None
        for run, status, key, result, step, reply in rows:
            if status != 'completed' or step != 'completed' or not result or not reply:
                return None
            outcome, answer = json.loads(result), json.loads(reply)
            if kind == "duplicate" and run != card and outcome.get("outcome") == "answered":
                continue
            if (outcome.get("outcome") not in ("withdrawn", "timeout") or outcome.get("key") != key
                    or outcome.get("choice") != "" or set(answer) != {"withdrawn"}):
                return None
            reason = answer["withdrawn"].get("reason")
            if not isinstance(reason, str) or not reason.strip():
                return None
            if run == card and (not expected or expected == [key]):
                withdrawal = dict(card=card, reason=reason)
        if kind == "duplicate" and withdrawal:
            previous = evidence(db, "answer", [prefix])
            return previous and dict(id=previous["id"], key=previous["key"])
        return withdrawal
    if kind == "answer":
        # The newest answer to any card whose key starts so, or null. One without a time comes first: it may be the newest.
        # Reads completed decision steps even while the workflow is still delivering the reply (before w.status='completed'),
        # and never lets an unproven "approve" (empty answeredBy) shadow an earlier non-"approve" answer.
        prefix, = args
        rows = db.execute("""
          SELECT w.run_id, w.status, w.input_json, w.result_json, s.result_json
          FROM workflow_runs w JOIN workflow_steps s ON s.run_id=w.run_id
          WHERE w.workflow='decision' AND s.name='decision' AND s.status='completed'
            AND json_type(s.result_json, '$.choice')='text' AND json_extract(s.result_json, '$.choice')!=''
            AND (w.status!='completed' OR json_extract(w.result_json, '$.outcome')='answered')
            AND instr(json_extract(w.input_json, '$.key'), ?)=1
          ORDER BY julianday(json_extract(s.result_json, '$.answeredAt')) DESC NULLS FIRST""", (prefix,)).fetchall()
        newest = None
        for run_id, status, input_json, result_json, step_json in rows:
            question, answer = json.loads(input_json), json.loads(step_json)
            if status == 'completed':
                if not result_json:
                    continue
                result = json.loads(result_json)
                if (result.get('outcome') != 'answered' or result.get('choice') != answer.get('choice')
                        or question.get('key') != result.get('key')):
                    continue
            data = _build_card(db, run_id, question, answer)
            if newest is None:
                newest = data
            if data['choice'] != 'approve' or data['answeredBy']:
                return data
        return newest
    if kind == "card":
        card, = args
        row = db.execute("""
          SELECT w.input_json, w.result_json, s.result_json
          FROM workflow_runs w JOIN workflow_steps s ON s.run_id=w.run_id
          WHERE w.run_id=? AND w.workflow='decision' AND w.status='completed'
            AND s.name='decision' AND s.status='completed'""", (card,)).fetchone()
        if row:
            question, result, answer = map(json.loads, row)
            if (result['outcome'] != 'answered' or result['choice'] != answer['choice']
                    or question['key'] != result['key']):
                raise ValueError("unanswered or inconsistent decision")
            return _build_card(db, card, question, answer)
    raise ValueError("No completed T3 evidence for " + kind)


def _build_card(db, card, question, answer):
    choices = [v if isinstance(v, str) else v['value'] for v in question['choices']]
    data = dict(id=card, key=question['key'], decision=question['decision'], choices=choices,
                choice=answer['choice'], reason=answer.get('reason'), answeredBy='',
                answeredAt=answer.get('answeredAt'))
    data.update(answer_evidence(db, answer))
    return data


def answer_evidence(db, answer):
    data = {"answeredBy": ""}
    if answer.get('answeredBy') and answer.get('answeredBySession') and db.execute("""
            SELECT 1 FROM auth_sessions WHERE session_id=? AND revoked_at IS NULL
              AND client_device_type IN ('desktop', 'mobile')""", (answer['answeredBySession'],)).fetchone():
        data['answeredBy'] = 'owner'
    elif (answer.get('answeredBy') == 'Main' and isinstance(answer.get('ownerMessage'), str)
          and answer['ownerMessage'].strip()):
        message = db.execute("""
          SELECT json_extract(payload_json, '$.text') FROM orchestration_v2_projection_messages
          WHERE message_id=? AND thread_id=? AND role='user'
            AND (? OR (json_extract(payload_json, '$.createdBy')='user'
                       AND json_extract(payload_json, '$.creationSource') IN ('mobile','web')))
            AND json_type(payload_json, '$.text')='text'
            AND julianday(created_at)<julianday(?)
          """, (answer['ownerMessage'], main_thread_id(), from_owner_sign_in(answer['ownerMessage']),
                answer['answeredAt'])).fetchone()
        if message and isinstance(message[0], str) and message[0].strip():
            data.update(answeredBy='Main', ownerMessage=answer['ownerMessage'], messageText=message[0])
    return data


if __name__ == "__main__":
    db_path = Path.home() / ".t3/userdata/statev2.sqlite"
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
        print(json.dumps(evidence(db, sys.argv[1], sys.argv[2:])))
