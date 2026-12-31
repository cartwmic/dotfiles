"""Local chat delivery for the T3 gate and scheduled check."""
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

def state_dir():
    return Path(os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state')/'agent-ops'


STATE = state_dir()
INTERVAL = STATE/'notice-minutes'
CHATS = ('main', 'coordinator')
IMMEDIATE_RE = re.compile(
    r'^(urgent|blocked|for michael|stop|correction|answer)\b|^ready for review:|\[alert-steward\]|\[automatic,',
    re.IGNORECASE,
)


def _bare(thread_id):
    return (thread_id or '').strip().removeprefix('mcp:')


def enqueue(chat, text, purpose='routine'):
    os.umask(0o077)
    st = state_dir()
    st.mkdir(parents=True, exist_ok=True)
    entry = dict(id=uuid.uuid4().hex, at=time.time(), text=text,
                 sender=os.environ.get('T3CODE_THREAD_ID') or 'local agent', routine=True)
    with (st/'notice.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        queue = st/('waiting-'+chat+'.json')
        pending = json.loads(queue.read_text()) if queue.exists() else []
        pending.append(entry)
        save(queue, json.dumps(pending))
        log('notice', 'queued', chat=chat, purpose=purpose, ids=[entry['id']])
    return entry


def destination(chat):
    if chat == 'coordinator':
        return (os.environ.get('AGENT_COORDINATOR_THREAD_ID') or (state_dir()/'coordinator-thread-id').read_text()).strip()
    source = (Path.home()/'.t3/workflows/decision.ts').read_text()
    thread, = re.findall(r'^const MAIN_THREAD_ID\s*=\s*"([a-zA-Z0-9._:-]+)"', source, re.MULTILINE)
    return thread


def setting(path=None):
    try:
        return (path or (state_dir()/'notice-minutes')).read_text().strip()
    except (OSError, ValueError):
        return ''


def interval():
    return {'10': 10, '20': 20, 'catch-up': 20}.get(setting(), 0)


def route(args):
    minutes = interval()
    if not minutes:
        return None
    for chat in CHATS:
        try:
            target = destination(chat)
        except (OSError, ValueError):
            continue
        purpose = str(args.get("clientRequestId", "")).partition("-")[0]
        if chat == "coordinator":
            if _bare(args.get("threadId")) != _bare(target):
                continue
            msg = str(args.get("message", "")).strip()
            if not msg:
                return None
            try:
                main_thread = _bare(destination("main"))
            except (OSError, ValueError):
                main_thread = ""
            sender = _bare(os.environ.get("T3CODE_THREAD_ID"))
            if (
                args.get("freshContext") is True
                or args.get("mode") == "steer"
                or purpose in ("now", "urgent", "correction")
                or bool(IMMEDIATE_RE.match(msg))
                or (main_thread and sender == main_thread)
            ):
                log("notice-route", "immediate", chat=chat)
                return None
            enqueue("coordinator", msg, purpose=purpose or "routine")
            log("notice-route", "queued", chat=chat, purpose=purpose or "default")
            return (
                f"Saved and delivered together every {minutes} minutes (do not resend, unless it is urgent: "
                "then send it again starting with URGENT:, BLOCKED:, CORRECTION:, FOR MICHAEL:, STOP:, or ANSWER:, "
                "or send it with mode steer). Programs without that tool can pipe the message to python3 -IB ~/.local/share/agent-harness/workflow_clients/notice_delivery.py coordinator now."
            )
        if args["threadId"] != target:
            continue
        if args.get("freshContext") is True or purpose != "routine" or str(args["message"]).startswith("URGENT:"):
            log("notice-route", "immediate", chat=chat)
            return None
        log("notice-route", "redirect", chat=chat, purpose=purpose)
        return (f"Pipe the message to python3 -IB ~/.local/share/agent-harness/workflow_clients/notice_delivery.py {chat} {purpose}. "
                "For urgent or uncertain messages use ordinary thread delivery.")
    return None


def log(action, outcome, **fields):
    st = state_dir()
    st.mkdir(parents=True, exist_ok=True)
    with (st/'workflows.jsonl').open('a') as stream:
        print(json.dumps(dict(utc=datetime.now(timezone.utc).isoformat(), workflow='chat-notices',
                              action=action, outcome=outcome, **fields), separators=(',', ':')), file=stream)


def log_receipt(*args, **fields):
    try:
        log(*args, **fields)
    except OSError as exc:
        print(f'Notice log unavailable ({type(exc).__name__}). Do not retry for a log failure.', file=sys.stderr)


def body(entries):
    def render(entry):
        when = datetime.fromtimestamp(entry['at'], timezone.utc).isoformat(timespec='seconds')
        label = f"Earlier update ({when}). Later corrections take precedence. " if entry.get('routine') else ''
        return label + 'Agent update from ' + entry['sender'] + ':\n' + entry['text']
    return '\n\n'.join(map(render, entries))


def job_lines(target, entries):
    """What each update is about: the item its sender named, else what the sending chat worked on then. Updates about several jobs name each."""
    def job(entry):
        sender = target if ' ' in entry['sender'] else entry['sender']
        when = datetime.fromtimestamp(entry['at'], timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        return entry.get('job') or 'as %s at %s' % (sender, when)
    return '\nJob: %s\nSeat: as %s' % (', '.join(dict.fromkeys(map(job, entries))), target)


def unconfirmed(chat, pending):
    unsent_idx = [i for i, item in enumerate(pending) if not item.get('chat_delivered')]
    attempts = [k for k, idx in enumerate(unsent_idx, 1) if 'attempted' in pending[idx]]
    if not attempts:
        return pending
    try:
        target = destination(chat).removeprefix('mcp:')
        db = Path(os.environ.get('ASK_OWNER_T3_DB') or Path.home()/'.t3/userdata/statev2.sqlite')
        with sqlite3.connect(db.as_uri()+'?mode=ro', uri=True, timeout=1) as conn:
            for end in reversed(attempts):
                subset = [pending[i] for i in unsent_idx[:end]]
                found = conn.execute("""SELECT 1 FROM orchestration_v2_projection_messages
                    WHERE thread_id IN (?1,?2) AND role='user' AND created_at>=?3
                    AND (rtrim(json_extract(payload_json,'$.text'),char(10))=?4 OR instr(json_extract(payload_json,'$.text'),?4||char(10)||'Job: ')=1) LIMIT 1""",
                    (target, 'mcp:'+target, subset[-1]['attempted'], body(subset))).fetchone()
                if found:
                    log('notice', 'confirmed', chat=chat, ids=[item['id'] for item in subset])
                    if chat == 'main':
                        for i in unsent_idx[:end]:
                            pending[i]['chat_delivered'] = True
                            pending[i].pop('attempted', None)
                        return pending
                    return pending[end:]
    except (sqlite3.Error, OSError, ValueError):
        return None
    return pending


def send_steer(target, text):
    node = os.environ.get('T3_ACP_MCP_NODE', '').strip()
    if not node:
        return '', 'no bridge'
    entry = os.environ.get('T3_ACP_MCP_ENTRYPOINT', '').strip()
    cmd = [node] + ([entry] if entry else []) + ['acp-mcp-call', 't3_thread_send', '-']
    payload = json.dumps({'threadId': target, 'message': text, 'mode': 'steer'})
    try:
        result = subprocess.run(cmd, input=payload, env=dict(os.environ, ELECTRON_RUN_AS_NODE='1'),
                                text=True, capture_output=True, timeout=15)
    except OSError as exc:
        return '', type(exc).__name__
    except (ValueError, subprocess.TimeoutExpired) as exc:
        return 'unknown', type(exc).__name__
    try:
        reply = json.loads(result.stdout)
    except ValueError:
        return 'unknown', 'unreadable response'
    if isinstance(reply, dict):
        if reply.get('isError') is True:
            return '', 'steer rejected'
        content = reply.get('structuredContent')
        if isinstance(content, dict) and content.get('delivery') in ('steered', 'started', 'queued'):
            return content['delivery'], ''
    return 'unknown', 'unconfirmed response'


def send(chat, purpose, entries):
    started = time.time()
    text = body(entries)
    urgent = purpose in ('now', 'correction')
    mode = reason = error = ''
    try:
        target = destination(chat)
        if not target:
            raise ValueError('missing destination')
        text += job_lines(target, entries)
        if urgent:
            mode, reason = send_steer(target, text)
        if not mode:
            mode = 'cli-queue'
            result = subprocess.run(['t3','thread','send',target,'-'], input=text+'\n',
                                    text=True, capture_output=True, timeout=15)
            if result.returncode:
                error = f't3 exit {result.returncode}'
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        error = type(exc).__name__
        if urgent and isinstance(exc, subprocess.TimeoutExpired):
            mode = 'unknown'
    outcome = 'sent'
    if mode == 'unknown':
        outcome = 'unconfirmed'
        print('Delivery unconfirmed. Check the destination and do not resend. If missing, report the failed delivery.', file=sys.stderr)
        if chat == 'main' and purpose == 'correction':
            print('If receipt is confirmed, pipe the same input to python3 -IB ~/.local/share/agent-harness/workflow_clients/notice_delivery.py main save-correction.', file=sys.stderr)
    elif error:
        outcome = 'retry' if purpose == 'bundle' else 'failed'
        print(f'{error}. Check the destination and do not send again. If missing, report the failed delivery.', file=sys.stderr)
    elif urgent and mode in ('queued', 'cli-queue'):
        outcome = 'queued'
        print('queued, not read yet', file=sys.stderr)
    log_receipt('notice', outcome, error=error, chat=chat, purpose=purpose, delivery_mode=mode,
        steer_error=reason, count=len(entries), ids=[entry['id'] for entry in entries],
        oldest_seconds=round(started-entries[0]['at'], 3), duration_ms=round(1000*(time.time()-started)))
    return outcome in ('sent', 'queued')


def save(path, text):
    draft = path.with_suffix('.tmp')
    with open(draft, "w", opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        stream.write(text)
    draft.replace(path)


def due(previous, now, minutes):
    return not previous or round((now - previous) / 600) >= minutes // 10


def format_correction(text):
    revised, _, original = text.partition('\nOriginal:')
    original = original.strip()
    missing = 'Correction (original not given)'
    if not original and revised.rstrip('.').endswith(missing):
        return text
    quote = 'Correction. Original: ' + original if original else missing + '.'
    return revised.rstrip() + '\n' + quote


def deliver(args):
    command = args[0]
    replace_key = purpose = ''
    entry = None
    job = args.pop() if len(args) > 3 and args[-2] == '--job' else ''
    if job:
        args.pop()
    if command in CHATS:
        if len(args) == 4 and args[2] == '--replace' and args[3].strip():
            purpose, replace_key = args[1], args[3].strip()
        else:
            purpose, = args[1:]
        save_only = args == ['main', 'save-correction']
        if save_only:
            purpose = 'correction'
        if purpose not in ('routine', 'now', 'correction'):
            raise ValueError('Use routine, now or correction')
        text = sys.stdin.read().strip()
        if not text:
            raise ValueError('Empty message')
        if purpose == 'correction':
            text = format_correction(text)
        entry = dict(id=uuid.uuid4().hex, at=time.time(), text=text, sender=os.environ.get('T3CODE_THREAD_ID') or 'local agent')
        if job:
            entry['job'] = job
        if not save_only and purpose != 'routine':
            sent = send(command, purpose, [entry])
            if not sent or command != 'main' or purpose != 'correction':
                return sent
    elif args not in (['10'], ['20'], ['catch-up'], ['direct'], ['flush'], ['tick']):
        raise ValueError('Use main|coordinator routine|correction|now with text on stdin, main save-correction, or catch-up|20|10|direct|flush|tick')
    try:
        return collect(command, purpose, entry, replace_key)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        if purpose != 'correction':
            raise
        print(f'Correction save failed ({type(exc).__name__}). Retry only main save-correction with the same input; do not resend.', file=sys.stderr)
        return False


def collect(command, purpose, entry, replace_key):
    with (STATE/'notice.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if command in ('10','20','catch-up'):
            save(INTERVAL, command)
            log('notice-setting', command)
            return True
        minutes = interval()
        if command in CHATS and not minutes:
            return purpose == 'correction' or send(command, purpose, [entry])
        if command == 'tick' and minutes:
            last = STATE/'notice-last-check'
            previous = float(last.read_text()) if last.exists() else 0
            now = time.time()
            if not due(previous, now, minutes):
                return True
            save(last, str(now))
        ok = True
        for chat in ([command] if command in CHATS else CHATS):
            if command == 'tick' and chat == 'main' and setting() == 'catch-up':
                continue
            queue = STATE/('waiting-'+chat+'.json')
            pending = json.loads(queue.read_text()) if queue.exists() else []
            if command in CHATS:
                unsent = [item for item in pending if not item.get('chat_delivered')]
                if purpose == 'correction' and not unsent:
                    return True
                entry['routine'] = True
                if replace_key:
                    entry['replace_key'] = replace_key
                    last_att = max((i for i, item in enumerate(pending) if 'attempted' in item), default=-1)
                    pending = [item for i, item in enumerate(pending)
                               if i <= last_att or item.get('chat_delivered') or item.get('replace_key') != replace_key]
                pending.append(entry)
                save(queue, json.dumps(pending))
                log_receipt('notice', 'queued', chat=chat, purpose=purpose, ids=[entry['id']])
                return True
            pending = unconfirmed(chat, pending)
            if pending is None:
                log('notice', 'retry', chat=chat, error='history unavailable')
                if command == 'tick' and minutes:
                    last.unlink(missing_ok=True)
                ok = False
                continue
            to_send = [item for item in pending if not item.get('chat_delivered')]
            if not to_send:
                if chat == 'main' and pending:
                    save(queue, json.dumps(pending))
                else:
                    queue.unlink(missing_ok=True)
                continue
            # After history confirms an earlier attempt was not delivered, keep only the newest entry per replace_key before retrying.
            last_for_key = {item['replace_key']: i for i, item in enumerate(pending)
                            if not item.get('chat_delivered') and item.get('replace_key')}
            if last_for_key:
                pending = [item for i, item in enumerate(pending)
                           if item.get('chat_delivered') or not item.get('replace_key') or last_for_key[item['replace_key']] == i]
                to_send = [item for item in pending if not item.get('chat_delivered')]
            to_send[-1].setdefault('attempted', datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z'))
            save(queue, json.dumps(pending))
            if send(chat, 'bundle', to_send):
                if chat == 'main':
                    for item in to_send:
                        item['chat_delivered'] = True
                        item.pop('attempted', None)
                    save(queue, json.dumps(pending))
                else:
                    queue.unlink()
            else:
                if command == 'tick' and minutes:
                    last.unlink(missing_ok=True)
                ok = False
        if command == 'direct':
            if ok:
                save(INTERVAL, '0')
                log('notice-setting', command)
            else:
                print('Could not drain queued notices. Delivery setting unchanged.', file=sys.stderr)
        return ok


def measure():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from notice_usage import usage
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    marker = STATE/'notice-hour'
    start = datetime.fromisoformat(marker.read_text()) if marker.exists() else end-timedelta(hours=1)
    if start >= end:
        return
    with sqlite3.connect((Path.home()/'.t3/userdata/statev2.sqlite').as_uri()+'?mode=ro', uri=True) as db:
        for chat in CHATS:
            records = {row['hour']: row for row in usage(db, destination(chat), start.isoformat()[:13], end.isoformat()[:13])}
            cursor = start
            while cursor < end:
                hour = cursor.isoformat()[:13]
                row = records.get(hour, dict(hour=hour, turns=0, estimated_usd=0))
                log('notice-hour', 'measured', chat=chat, **row)
                cursor += timedelta(hours=1)
    save(marker, end.isoformat())


def main(args):
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True)
    if args != ['tick']:
        return 0 if deliver(args) else 1
    ok = True
    if INTERVAL.exists():
        ok = deliver(args)
        measure()
    reports_ok = True
    sync = Path.home()/'.local/bin/agent-host-sync'
    follow = Path.home()/'.config/agent-harness/agent-host-follow'
    if sync.is_file() and follow.is_file() and follow.read_text().strip() == 'on':
        reports_ok = subprocess.run([sync, 'reports']).returncode == 0
    return 0 if ok and reports_ok else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
