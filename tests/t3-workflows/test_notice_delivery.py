import json
import os
import re
import subprocess
import sys
import sqlite3
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parents[2]/"dot_local/share/agent-harness/workflow_clients/notice_delivery.py"


sys.path.insert(0, str(HOOK.parent))
from notice_delivery import IMMEDIATE_RE, due, format_correction
from notice_usage import rates, usage


class Policy(unittest.TestCase):
    def test_format_correction(self):
        self.assertEqual(format_correction('new\nOriginal: old'), 'new\nCorrection. Original: old')
        flagged = 'new\nCorrection (original not given)'
        for text in ('new', 'new\nOriginal: '):
            self.assertEqual(format_correction(text), flagged + '.')
        for text in (flagged, flagged + '.'):
            self.assertEqual(format_correction(text), text)

    def test_only_a_leading_review_heading_with_a_colon_is_immediate(self):
        for text in ("ready for review: #1372", "Ready for review: first draft", "READY FOR REVIEW: first draft"):
            self.assertIsNotNone(IMMEDIATE_RE.match(text), text)
        for text in ("Status: ready for review: first draft", "Ready for review later", "Ready for review"):
            self.assertIsNone(IMMEDIATE_RE.match(text), text)

    def test_windows_and_price(self):
        self.assertFalse(due(1, 600, 20))
        self.assertTrue(due(1, 600, 10))
        self.assertTrue(due(480, 1680, 20))
        self.assertTrue(due(480, 1080, 10))
        self.assertFalse(due(480, 1081, 20))
        self.assertEqual(rates(dict(input_tokens=1, cache_read_input_tokens=2,
                                    cache_creation_input_tokens=3, output_tokens=4)), 136/1e6)


class Delivery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.state = self.home/'agent-ops'
        self.state.mkdir()
        (self.state/'coordinator-thread-id').write_text('coord')
        (self.home/'.t3/workflows').mkdir(parents=True)
        (self.home/'.t3/workflows/decision.ts').write_text('const MAIN_THREAD_ID = "main-chat";')
        self.calls = self.home/'calls'
        self.calls.touch()
        cli = self.home/'t3'
        cli.write_text('#!/bin/sh\ntest ! -f "$HOME/fail" || exit 1\necho "$3" >> "$HOME/calls"\ncat >> "$HOME/calls"\n')
        cli.chmod(0o700)
        self.send('20')

    def send(self, *args, text='', ok=True, extra_env=None):
        env = dict(os.environ, HOME=str(self.home), T3CODE_THREAD_ID='source', AGENT_COORDINATOR_THREAD_ID='coord',
                   XDG_STATE_HOME=str(self.home), PATH=str(self.home)+':'+os.environ['PATH'])
        env.pop('T3_ACP_MCP_NODE', None)
        env.pop('T3_ACP_MCP_ENTRYPOINT', None)
        if extra_env:
            env.update(extra_env)
        result = subprocess.run([sys.executable, '-IB', HOOK, *args],
                                env=env, text=True, input=text, capture_output=True)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result

    def deliveries(self):
        return re.sub(r'Earlier update \(.*?\). Later corrections take precedence. ', '',
                      re.sub(r'\nJob: .+\nSeat: as \S+(?=\n|$)', '', self.calls.read_text())).replace('Agent update from source:\n','').splitlines()

    def history(self):
        data = self.home/'.t3/userdata'
        data.mkdir()
        db = data/'statev2.sqlite'
        with sqlite3.connect(db) as conn:
            conn.executescript("""
                CREATE TABLE received(thread_id TEXT, created_at TEXT, payload_json TEXT);
                CREATE VIEW orchestration_v2_projection_messages AS
                    SELECT thread_id, 'user' role, created_at, payload_json FROM received;
            """)
        return db

    def test_catch_up_skips_main_until_rollback(self):
        self.send('catch-up')
        (self.state/'notice-hour').write_text(datetime.now(timezone.utc).isoformat())
        self.send('main','routine',text='still saved')
        self.send('coordinator','routine',text='due')
        self.send('tick')
        self.send('main','now',text='urgent')
        self.send('main','correction',text='new\nOriginal: still saved')
        self.assertEqual(self.deliveries(), ['coord','due','main-chat','urgent','main-chat','new','Correction. Original: still saved'])
        self.send('20')
        (self.state/'notice-last-check').unlink()
        self.send('tick')
        self.assertEqual(self.deliveries()[-5:], ['main-chat','still saved','','new','Correction. Original: still saved'])

    def test_correction_stays_with_saved_news_after_clear(self):
        self.send('catch-up')
        self.send('main','routine',text='old')
        self.send('main','correction',text='new\nOriginal: old')
        self.assertEqual(self.deliveries(), ['main-chat','new','Correction. Original: old'])
        self.calls.write_text('')
        saved = json.loads((self.state/'waiting-main.json').read_text())
        self.assertEqual([item['text'] for item in saved], ['old', 'new\nCorrection. Original: old'])

    def test_unconfirmed_main_correction_can_be_saved_after_receipt(self):
        self.send('main', 'routine', text='old')
        bridge = self.home/'bridge'
        bridge.write_text('#!/bin/sh\ncat >> "$HOME/calls"\necho truncated\n')
        bridge.chmod(0o700)
        text = 'revised\nCorrection (original not given).'
        result = self.send('main', 'correction', text=text, ok=False,
                           extra_env={'T3_ACP_MCP_NODE': str(bridge)})
        self.assertIn('main save-correction', result.stderr)
        self.assertIn('do not resend', result.stderr)
        self.assertEqual(json.loads(self.calls.read_text())['message'].splitlines()[1:-2], text.splitlines())
        queue = self.state/'waiting-main.json'
        self.assertEqual(len(json.loads(queue.read_text())), 1)
        self.send('main', 'save-correction', text=text)
        self.assertEqual([m['text'] for m in json.loads(queue.read_text())], ['old', text])
        self.assertEqual(self.calls.read_text().count('revised'), 1)

    def test_preflagged_correction_needs_only_one_warning(self):
        self.send('coordinator', 'correction', text='new\nCorrection (original not given)')
        self.assertEqual(self.calls.read_text().count('original not given'), 1)

    def test_native_correction_save_never_sends(self):
        self.send('catch-up')
        self.send('main', 'save-correction', text='no news')
        self.assertFalse((self.state/'waiting-main.json').exists())
        self.send('main', 'routine', text='old')
        self.send('main', 'save-correction', text='new\nOriginal: old')
        self.assertEqual(self.deliveries(), [])
        saved = json.loads((self.state/'waiting-main.json').read_text())
        self.assertEqual([item['text'] for item in saved], ['old', 'new\nCorrection. Original: old'])
        self.send('direct')
        self.calls.write_text('')
        self.send('main', 'save-correction', text='direct')
        self.assertEqual(self.deliveries(), [])

    def test_failed_log_does_not_prevent_save_after_delivery(self):
        self.send('main', 'routine', text='old')
        log = self.state/'workflows.jsonl'
        log.unlink()
        log.mkdir()
        result = self.send('main', 'correction', text='new')
        self.assertIn('Notice log unavailable', result.stderr)
        self.assertEqual(self.deliveries(), ['main-chat', 'new', 'Correction (original not given).'])
        saved = json.loads((self.state/'waiting-main.json').read_text())
        self.assertEqual(len(saved), 2)

    def test_failed_correction_save_retries_only_storage(self):
        self.send('main', 'routine', text='old')
        blocked = self.state/'waiting-main.tmp'
        blocked.mkdir()
        text = 'new\nOriginal: old'
        for action in ('correction', 'save-correction'):
            failed = self.send('main', action, text=text, ok=False)
            self.assertIn('main save-correction', failed.stderr)
            self.assertIn('do not resend', failed.stderr)
        blocked.rmdir()
        self.send('main', 'save-correction', text=text)
        self.assertEqual(self.deliveries(), ['main-chat', 'new', 'Correction. Original: old'])
        saved = json.loads((self.state/'waiting-main.json').read_text())
        self.assertEqual([item['text'] for item in saved], ['old', 'new\nCorrection. Original: old'])

    def test_main_correction_reaches_bridge_before_routine_lock(self):
        import fcntl
        import socket
        from concurrent.futures import ThreadPoolExecutor

        self.send('main', 'routine', text='old')
        bridge = self.home/'bridge'
        bridge.write_text("""#!/usr/bin/env python3
import os, socket, sys
with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
    sock.sendto(sys.stdin.buffer.read(), os.environ['RECEIPT'])
print('{"structuredContent":{"delivery":"steered"}}')
""")
        bridge.chmod(0o700)
        address = str(self.home/'receipt')
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receipt, ThreadPoolExecutor(1) as pool:
            receipt.bind(address)
            receipt.settimeout(15)
            with (self.state/'notice.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                sent = pool.submit(self.send, 'main', 'correction', text='new\nOriginal: old',
                                   extra_env={'T3_ACP_MCP_NODE': str(bridge), 'RECEIPT': address})
                payload = json.loads(receipt.recv(4096))
                self.assertEqual(payload['threadId'], 'main-chat')
                self.assertEqual(payload['mode'], 'steer')
                self.assertIn('new\nCorrection. Original: old', payload['message'])
            sent.result()
        self.assertEqual(self.deliveries(), [])
        saved = json.loads((self.state/'waiting-main.json').read_text())
        self.assertEqual([item['text'] for item in saved], ['old', 'new\nCorrection. Original: old'])

    def test_correction_after_rollback_travels_with_waiting_news(self):
        self.send('catch-up')
        self.send('main','routine',text='old')
        self.send('20')
        self.send('main','correction',text='new\nOriginal: old')
        self.assertEqual(self.deliveries(), ['main-chat','new','Correction. Original: old'])
        self.calls.write_text('')
        (self.state/'notice-hour').write_text(datetime.now(timezone.utc).isoformat())
        self.send('tick')
        self.assertEqual(self.deliveries(), ['main-chat','old','','new','Correction. Original: old'])

    def test_retry_next_bundle_and_empty_flush(self):
        self.history()
        self.send('main', 'routine', text='first')
        self.assertEqual(self.calls.read_text(), '')
        (self.home/'fail').touch()
        self.send('flush', ok=False)
        (self.home/'fail').unlink()
        self.send('main', 'routine', text='second')
        self.send('flush')
        self.send('flush')
        self.assertEqual(self.deliveries(), ['main-chat', 'first', '', 'second'])
        named = re.findall(r'as source at (\S+Z)', self.calls.read_text().splitlines()[-2])
        self.assertEqual(len(named), 2, 'the source may have changed its job between the two updates')
        self.assertLess(named[0], named[1])

    def test_correction_reports_missing_quote_and_never_waits(self):
        self.send('main','correction',text='Revised to four')
        self.send('main','correction',text='Revised to five\nOriginal: Revised to four')
        self.assertEqual(self.deliveries(), ['main-chat', 'Revised to four', 'Correction (original not given).',
                                            'main-chat', 'Revised to five', 'Correction. Original: Revised to four'])

    def test_failed_send_warns_once_against_duplicate_delivery(self):
        self.send('direct')
        (self.home/'fail').touch()
        for purpose in ('routine', 'now', 'correction'):
            with self.subTest(purpose=purpose):
                result = self.send('main', purpose, text='update', ok=False)
                self.assertIn('t3 exit 1', result.stderr)
                self.assertEqual(result.stderr.count('do not send again'), 1)
                self.assertNotIn('retry', result.stderr)

    def test_explicit_retry_during_lock(self):
        db = self.history()
        (self.home/'fail').touch()
        self.send('coordinator','correction',text='updated',ok=False)
        (self.home/'fail').unlink()
        with sqlite3.connect(db) as locked:
            locked.execute('BEGIN EXCLUSIVE')
            self.send('coordinator','correction',text='updated')
        self.assertEqual(self.calls.read_text().count('updated'),1)

    def test_second_correction_during_lock(self):
        db = self.history()
        self.send('coordinator','routine',text='unrelated news')
        with sqlite3.connect(db) as locked:
            locked.execute('BEGIN EXCLUSIVE')
            self.send('coordinator','correction',text='First correction\nOriginal: old estimate')
            self.send('coordinator','correction',text='Second correction\nOriginal: revised estimate')
        self.assertEqual(self.deliveries(), ['coord','First correction','Correction. Original: old estimate',
                                             'coord','Second correction','Correction. Original: revised estimate'])
        self.send('flush')
        self.assertEqual(self.deliveries()[-2:], ['coord','unrelated news'])

    def test_recorded_delivery_survives_lost_acknowledgement(self):
        db = self.history()
        # The destination accepted the bundle, but the client exited without confirmation.
        cli = self.home/'t3'
        cli.write_text("""#!/usr/bin/env python3
import json, sqlite3, sys
from datetime import datetime, timezone
from pathlib import Path
with (Path.home()/'calls').open('a') as calls:
    print(sys.argv[3], file=calls)
if sys.argv[3] == 'main-chat':
    sys.exit(0)
with sqlite3.connect(Path.home()/'.t3/userdata/statev2.sqlite') as db:
    db.execute('insert into received values(?,?,?)',
               (sys.argv[3], datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z'), json.dumps({'text':sys.stdin.read()})))
    first = db.execute('select count(*) from received').fetchone()[0] == 1
sys.exit(int(first))
""")
        self.send('coordinator','routine','--job','AGENT-7',text='old estimate')
        self.send('coordinator','routine',text='new estimate')
        self.send('flush',ok=False)
        with sqlite3.connect(db) as conn:
            self.assertIn('new estimate', conn.execute('select payload_json from received').fetchone()[0])
        self.send('coordinator','routine',text='later update')
        with sqlite3.connect(db) as locked:
            locked.execute('BEGIN EXCLUSIVE')
            self.send('flush', ok=False)
            self.send('main','now',text='urgent')
            self.assertEqual(self.calls.read_text().splitlines(), ['coord', 'main-chat'])
        self.send('flush')
        with sqlite3.connect(db) as conn:
            rows = [json.loads(r[0])['text'] for r in conn.execute("select payload_json from received where thread_id='coord'")]
        self.assertEqual(len(rows), 2)
        self.assertRegex(rows[0], r'\nJob: AGENT-7, as source at \S+Z\nSeat: as coord\n\Z')
        self.assertIn('old estimate', rows[0])
        self.assertIn('new estimate', rows[0])
        self.assertNotIn('estimate', rows[1])
        self.assertRegex(rows[1], r'Agent update from source:\nlater update\nJob: as source at \S+Z\nSeat: as coord\n\Z')
        self.assertNotIn('old estimate', rows[1])
        self.assertNotIn('new estimate', rows[1])

    def test_real_tick_retries_and_measures_both_chats(self):
        data = self.home/'.t3/userdata'
        data.mkdir()
        past = datetime.now(timezone.utc).replace(minute=0,second=0,microsecond=0)-timedelta(hours=1)
        at = past.isoformat()
        with sqlite3.connect(data/'statev2.sqlite') as db:
            db.executescript("""
                CREATE TABLE incoming(at TEXT);
                CREATE VIEW orchestration_v2_projection_messages AS
                    SELECT 'coord' thread_id,'user' role,at created_at,'turn' run_id,'{}' payload_json FROM incoming;
                CREATE VIEW orchestration_v2_projection_runs AS
                    SELECT 'turn' run_id,'p' provider_thread_id,min(at) requested_at FROM incoming;
                CREATE VIEW orchestration_v2_projection_provider_threads AS
                    SELECT 'p' provider_thread_id,'{"nativeThreadRef":{"nativeId":"abc"}}' payload_json;
            """)
            later = (past+timedelta(hours=1)).isoformat()
            db.executemany("INSERT INTO incoming VALUES(?)", [(at,), (at,), (later,)])
            self.assertEqual(list(usage(db,'coord',later[:13],(past+timedelta(hours=2)).isoformat()[:13])), [])
        project = self.home/'.claude/projects/sample'
        project.mkdir(parents=True)
        row = dict(type='assistant',timestamp=at,message=dict(id='a',usage=dict(input_tokens=100,output_tokens=20)))
        (project/'abc.jsonl').write_text((json.dumps(row)+'\n')*2)
        self.send('main','routine',text='waiting')
        (self.home/'fail').touch()
        self.send('tick',ok=False)
        (self.home/'fail').unlink()
        self.send('main','routine',text='another')
        self.send('tick')
        self.send('tick')
        self.assertEqual(self.deliveries(), ['main-chat','waiting','','another'])
        rows = list(map(json.loads, (self.state/'workflows.jsonl').read_text().splitlines()))
        self.assertEqual([(r['chat'],r['turns'],r['estimated_usd']) for r in rows if r['action']=='notice-hour'],
                         [('main',0,0),('coordinator',1,.001)])

    def test_failed_switch_keeps_history_but_correction_goes_direct(self):
        self.history()
        self.send('coordinator', 'routine', text='original')
        (self.home/'fail').touch()
        self.send('direct', ok=False)
        self.assertEqual((self.state/'notice-minutes').read_text(), '20')
        (self.home/'fail').unlink()
        self.send('coordinator', 'correction', text='revision\nOriginal: original')
        self.assertEqual(self.deliveries(), ['coord','revision','Correction. Original: original'])
        self.send('flush')
        self.assertEqual(self.deliveries(),
                         ['coord','revision','Correction. Original: original','coord','original'])

    def test_direct_and_correction(self):
        self.send('main', 'routine', text='original')
        self.send('coordinator', 'routine', text='later')
        self.send('coordinator', 'now', text='urgent')
        self.assertEqual(self.deliveries(), ['coord','urgent'])
        self.send('main', 'now', text='correction of “original”')
        self.send('direct')
        self.send('coordinator', 'routine', text='direct')
        self.send('flush')
        self.assertEqual(self.deliveries(),
                         ['coord','urgent','main-chat','correction of “original”','main-chat','original','coord','later','coord','direct'])
        rows = (self.state/'workflows.jsonl').read_text()
        self.assertNotIn('original', rows)
        self.assertIn('Later corrections take precedence', self.calls.read_text())

    def test_main_queue_stays_until_unread_store_retires_it(self):
        self.send('catch-up')
        self.send('main', 'routine', text='keep until unread store confirms')
        self.send('flush')
        self.assertEqual(self.deliveries(), ['main-chat', 'keep until unread store confirms'])
        saved = json.loads((self.state/'waiting-main.json').read_text())
        self.assertEqual(len(saved), 1)
        self.assertTrue(saved[0].get('chat_delivered'))
        self.send('flush')
        self.assertEqual(self.deliveries(), ['main-chat', 'keep until unread store confirms'])

    def test_urgent_steers_via_acp_mcp_and_falls_back_to_cli(self):
        attempts = self.home/'attempts'
        node = self.home/'bridge'
        node.write_text("""#!/usr/bin/env python3
import json, os, sys
assert sys.argv[1:] == ['acp-mcp-call', 't3_thread_send', '-']
assert os.environ['ELECTRON_RUN_AS_NODE'] == '1'
payload = json.load(sys.stdin)
assert payload['mode'] == 'steer' and payload['threadId'] == 'coord'
with open(os.environ['HOME']+'/attempts', 'a') as f:
    print(payload['message'].splitlines()[1], file=f)
print(os.environ['REPLY'])
""")
        node.chmod(0o700)
        env = {'T3_ACP_MCP_NODE': str(node), 'REPLY': '{"structuredContent":{"delivery":"steered"}}'}
        self.send('coordinator', 'routine', text='Stop completed yesterday', extra_env=env)
        self.assertFalse(attempts.exists())
        saved = json.loads((self.state/'waiting-coordinator.json').read_text())
        self.assertEqual([item['text'] for item in saved], ['Stop completed yesterday'])
        self.send('coordinator', 'now', text='Stop now', extra_env=env)
        self.send('coordinator', 'correction', text='Corrected', extra_env=env)
        env['REPLY'] = '{"structuredContent":{"delivery":"queued"}}'
        queued = self.send('coordinator', 'now', text='Busy', extra_env=env)
        self.assertIn('queued, not read yet', queued.stderr)
        env['REPLY'] = 'truncated'
        unknown = self.send('coordinator', 'now', text='Lost reply', extra_env=env, ok=False)
        self.assertIn('unconfirmed', unknown.stderr)
        self.assertIn('do not resend', unknown.stderr)
        self.assertIn('report the failed delivery', unknown.stderr)
        self.assertNotIn('retry', unknown.stderr)
        self.assertEqual(self.calls.read_text(), '')
        env['REPLY'] = '{"isError":true}'
        fallback = self.send('coordinator', 'now', text='Rejected', extra_env=env)
        self.assertIn('queued, not read yet', fallback.stderr)
        self.assertEqual(attempts.read_text().splitlines(), ['Stop now', 'Corrected', 'Busy', 'Lost reply', 'Rejected'])
        self.assertEqual(self.deliveries(), ['coord', 'Rejected'])
        self.assertIn('queued, not read yet', self.send('coordinator', 'now', text='No bridge').stderr)
        self.assertEqual(self.deliveries(), ['coord', 'Rejected', 'coord', 'No bridge'])

        events = [json.loads(line) for line in (self.state/'workflows.jsonl').read_text().splitlines()]
        self.assertEqual([(e['delivery_mode'], e['outcome']) for e in events if 'delivery_mode' in e], [
            ('steered', 'sent'), ('steered', 'sent'), ('queued', 'queued'),
            ('unknown', 'unconfirmed'), ('cli-queue', 'queued'), ('cli-queue', 'queued')])

    def _route_in_subproc(self, args, extra_env=None):
        env = dict(os.environ, HOME=str(self.home), T3CODE_THREAD_ID='mcp:lead-1',
                   AGENT_COORDINATOR_THREAD_ID='mcp:coord', XDG_STATE_HOME=str(self.home),
                   ASK_OWNER_T3_DB=str(self.home/'.t3/userdata/statev2.sqlite'))
        if extra_env:
            env.update(extra_env)
        code = (
            f"import json, sys; sys.path.insert(0, {json.dumps(str(HOOK.parent))}); "
            f"import notice_delivery; print(json.dumps(notice_delivery.route({json.dumps(args)})))"
        )
        res = subprocess.run([sys.executable, '-IB', '-c', code], env=env, text=True, capture_output=True, check=True)
        return json.loads(res.stdout)

    def test_coordinator_route_bundles_routine_and_passes_alarms_main_and_answers(self):
        # 1. Ordinary unprefixed lead send lands directly in waiting-coordinator.json with plain notice naming ANSWER:.
        reply = self._route_in_subproc({'threadId': 'mcp:coord', 'message': 'Card opened, resting for decisions.'})
        self.assertIsNotNone(reply)
        self.assertIn('do not resend, unless it is urgent', reply)
        self.assertIn('URGENT:', reply)
        self.assertIn('ANSWER:', reply)
        queued = json.loads((self.state/'waiting-coordinator.json').read_text())
        self.assertEqual([item['text'] for item in queued], ['Card opened, resting for decisions.'])

        # 2. Real alarms, urgent orders, Main, and ANSWER: replies never land in the bundle.
        for args, env in [
            ({'threadId': 'mcp:coord', 'message': "[Automatic, Homelab Lead's storage alarm, no model] STOP"}, None),
            ({'threadId': 'mcp:coord', 'message': 'Urgent, this computer is overloaded again.'}, None),
            ({'threadId': 'mcp:coord', 'message': '[alert-steward] EtcdNodeCpuBusy on omarchy, worsening.'}, None),
            ({'threadId': 'mcp:coord', 'message': 'Stop codex now'}, None),
            ({'threadId': 'mcp:coord', 'message': 'Agent 772 urgent order', 'mode': 'steer'}, None),
            ({'threadId': 'mcp:coord', 'message': 'Correction to a number I gave you at 23:38.'}, None),
            ({'threadId': 'mcp:coord', 'message': 'ANSWER: yes, it can wait.'}, None),
            ({'threadId': 'mcp:coord', 'message': 'Michael, verbatim: go ahead.'}, {'T3CODE_THREAD_ID': 'main-chat'}),
        ]:
            self.assertIsNone(self._route_in_subproc(args, env), f"Expected immediate pass for {args}")
        self.assertEqual(len(json.loads((self.state/'waiting-coordinator.json').read_text())), 1)

        # 3. A second ordinary update also queues, and scheduled tick delivers both together in one send to coord.
        self.assertIsNotNone(self._route_in_subproc({'threadId': 'mcp:coord', 'message': 'Status update: PR is green.'}))
        (self.state/'notice-hour').write_text(datetime.now(timezone.utc).isoformat())
        self.send('tick')
        delivered = self.deliveries()
        self.assertEqual(delivered.count('coord'), 1)
        self.assertEqual(
            [m for m in delivered if m and m != 'coord' and not m.startswith('Agent update from ')],
            ['Card opened, resting for decisions.', 'Status update: PR is green.'],
        )

    def test_replace_key_keeps_only_newest_unsent_entry(self):
        self.send('coordinator', 'routine', text='keep unrelated update')
        self.send('coordinator', 'routine', '--replace', 'slot-open', text='Resume AGENT-684. Room on lead.')
        self.send('coordinator', 'routine', '--replace', 'slot-open', text='Resume AGENT-684. Room on google-opus.')
        self.send('coordinator', 'routine', '--replace', 'slot-open', text='Resume AGENT-684. Check manually.')
        pending = json.loads((self.state/'waiting-coordinator.json').read_text())
        self.assertEqual([item['text'] for item in pending], ['keep unrelated update', 'Resume AGENT-684. Check manually.'])
        self.send('flush')
        delivered = self.deliveries()
        self.assertIn('keep unrelated update', delivered)
        self.assertIn('Resume AGENT-684. Check manually.', delivered)
        self.assertNotIn('Resume AGENT-684. Room on lead.', delivered)
        self.assertNotIn('Resume AGENT-684. Room on google-opus.', delivered)

        # An entry belonging to an attempted (unconfirmed) bundle is preserved until history lookup, then deduplicated on retry.
        self.history()
        self.send('coordinator', 'routine', '--replace', 'slot-open', text='Resume AGENT-700 (in-flight).')
        (self.home/'fail').touch()
        self.send('flush', ok=False)
        (self.home/'fail').unlink()
        self.send('coordinator', 'routine', '--replace', 'slot-open', text='Resume AGENT-700 (newer).')
        pending2 = json.loads((self.state/'waiting-coordinator.json').read_text())
        self.assertEqual([item['text'] for item in pending2], ['Resume AGENT-700 (in-flight).', 'Resume AGENT-700 (newer).'])
        self.send('flush')
        delivered2 = self.deliveries()
        self.assertIn('Resume AGENT-700 (newer).', delivered2)
        self.assertNotIn('Resume AGENT-700 (in-flight).', delivered2)


if __name__ == "__main__":
    unittest.main()
