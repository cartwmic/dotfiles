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
    if kind in ("history", "answer"):
        # A completed step can carry a refusal before delivery finishes. Only a finished workflow can authorize release.
        rows = db.execute("""
          SELECT w.run_id, w.status, w.input_json, w.result_json, s.result_json
          FROM workflow_runs w LEFT JOIN workflow_steps s
            ON s.run_id=w.run_id AND s.name='decision' AND s.status='completed'
          WHERE w.workflow='decision' AND instr(json_extract(w.input_json, '$.key'), ?)=1
          ORDER BY julianday(json_extract(s.result_json, '$.answeredAt')) DESC NULLS FIRST""", args)
        newest = fallback = None
        pending, withdrawn, unopened = False, {}, []
        for run, status, request, result, reply in rows:
            q, out, step = json.loads(request), json.loads(result or '{}'), json.loads(reply or '{}')
            done = status == 'completed'
            matches = done and out.get('key') == q['key']
            if matches and reply is None and out.get('outcome') in ('off', 'off-undelivered') and out.get('choice') == '':
                unopened.append(run)
                continue
            reason = (step.get('withdrawn') or {}).get('reason')
            if (matches and out.get('outcome') in ('withdrawn', 'timeout') and out.get('choice') == ''
                    and set(step) == {'withdrawn'} and isinstance(reason, str) and reason.strip()):
                withdrawn[run] = dict(key=q['key'], reason=reason)
                continue
            pending |= not done
            if not isinstance(step.get('choice'), str) or not step['choice'] or (done and not (
                    matches and out.get('outcome') == 'answered' and out.get('choice') == step['choice'])):
                pending = True
                continue
            if newest is None:
                card = _build_card(db, run, q, step)
                fallback = fallback or card
                if card['choice'] != 'approve' or card['answeredBy']:
                    newest = card
        answer = newest or fallback
        return answer if kind == 'answer' else dict(answer=answer, pending=pending, withdrawn=withdrawn, unopened=unopened)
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
    if question.get("item"):
        data["item"] = question["item"]
    if answer.get('answeredBy') and answer.get('answeredBySession') and db.execute("""
            SELECT 1 FROM auth_sessions WHERE session_id=? AND revoked_at IS NULL
              AND client_device_type IN ('desktop', 'mobile')""", (answer['answeredBySession'],)).fetchone():
        data['answeredBy'] = 'owner'
    elif (answer.get('answeredBy') == 'Main' and isinstance(answer.get('ownerMessage'), str)
          and answer['ownerMessage'].strip()):
        message = owner_message(db, answer['ownerMessage'], answer['answeredAt'])
        if message:
            data.update(answeredBy='Main', ownerMessage=answer['ownerMessage'], messageText=message)
    return data


def owner_message(db, mid, before):
    message = db.execute("""
      SELECT json_extract(payload_json, '$.text') FROM orchestration_v2_projection_messages
      WHERE message_id=? AND thread_id=? AND role='user'
        AND (? OR (json_extract(payload_json, '$.createdBy')='user'
                   AND json_extract(payload_json, '$.creationSource') IN ('mobile','web')))
        AND json_type(payload_json, '$.text')='text'
        AND julianday(created_at)<julianday(?)
      """, (mid, main_thread_id(), from_owner_sign_in(mid), before)).fetchone()
    return message[0] if message and isinstance(message[0], str) and message[0].strip() else None


if __name__ == "__main__":
    if sys.argv[1] == "decision-key":
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from card_story import existing_decision
        print(json.dumps(existing_decision(sys.argv[2])))
        sys.exit(0)
    db_path = Path.home() / ".t3/userdata/statev2.sqlite"
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
        print(json.dumps(evidence(db, sys.argv[1], sys.argv[2:])))
