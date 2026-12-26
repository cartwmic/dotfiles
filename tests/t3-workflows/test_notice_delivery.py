import json
import os
import subprocess
import sys
import sqlite3
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parents[2]/"dot_local/share/agent-harness/workflow_clients/notice_delivery.py"


sys.path.insert(0, str(HOOK.parent))
from notice_delivery import due
from notice_usage import rates, usage


class Policy(unittest.TestCase):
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

    def send(self, *args, text='', ok=True):
        result = subprocess.run([sys.executable, '-IB', HOOK, *args],
                                env=dict(os.environ, HOME=str(self.home), T3CODE_THREAD_ID='source', AGENT_COORDINATOR_THREAD_ID='coord', XDG_STATE_HOME=str(self.home),
                                         PATH=str(self.home)+':'+os.environ['PATH']),
                                text=True, input=text, capture_output=True)
        self.assertEqual(result.returncode == 0, ok, result.stderr)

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
        self.assertEqual(self.calls.read_text().replace('Agent update from source:\n','').splitlines(), ['main-chat', 'first', '', 'second'])

    def test_recorded_delivery_survives_lost_acknowledgement(self):
        db = self.history()
        # The destination accepted the bundle, but the client exited without confirmation.
        cli = self.home/'t3'
        cli.write_text("""#!/usr/bin/env python3
import json, sqlite3, sys
from datetime import datetime, timezone
from pathlib import Path
with sqlite3.connect(Path.home()/'.t3/userdata/statev2.sqlite') as db:
    db.execute('insert into received values(?,?,?)',
               (sys.argv[3], datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z'), json.dumps({'text':sys.stdin.read()})))
    first = db.execute('select count(*) from received').fetchone()[0] == 1
sys.exit(int(first))
""")
        self.send('coordinator','routine',text='old estimate')
        self.send('coordinator','correction',text='new estimate',ok=False)
        with sqlite3.connect(db) as conn:
            self.assertIn('new estimate', conn.execute('select payload_json from received').fetchone()[0])
        self.send('coordinator','routine',text='later update')
        from unittest.mock import patch
        with patch.dict(os.environ, ASK_OWNER_T3_DB=str(self.home/'unavailable.sqlite')):
            self.send('flush', ok=False)
            self.send('main','now',text='urgent')
        with sqlite3.connect(db) as conn:
            self.assertEqual(conn.execute('select thread_id from received order by rowid').fetchall(),
                             [('coord',), ('main-chat',)])
        self.send('flush')
        with sqlite3.connect(db) as conn:
            rows = [json.loads(r[0])['text'] for r in conn.execute("select payload_json from received where thread_id='coord'")]
        self.assertEqual(len(rows), 2)
        self.assertIn('old estimate', rows[0])
        self.assertIn('new estimate', rows[0])
        self.assertEqual(rows[1], 'Agent update from source:\nlater update\n')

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
        self.assertEqual(self.calls.read_text().splitlines(), ['main-chat','Agent update from source:', 'waiting','','Agent update from source:', 'another'])
        rows = list(map(json.loads, (self.state/'workflows.jsonl').read_text().splitlines()))
        self.assertEqual([(r['chat'],r['turns'],r['estimated_usd']) for r in rows if r['action']=='notice-hour'],
                         [('main',0,0),('coordinator',1,.001)])

    def test_failed_switch_does_not_split_a_correction(self):
        self.send('coordinator', 'routine', text='original')
        (self.home/'fail').touch()
        self.send('direct', ok=False)
        self.assertEqual((self.state/'notice-minutes').read_text(), '20')
        (self.home/'fail').unlink()
        self.send('coordinator', 'correction', text='correction')
        self.send('flush')
        self.assertEqual(self.calls.read_text().replace('Agent update from source:\n','').splitlines(),
                         ['coord','original','','correction'])

    def test_direct_and_correction(self):
        self.send('main', 'routine', text='original')
        self.send('coordinator', 'routine', text='later')
        self.send('coordinator', 'now', text='urgent')
        self.assertEqual(self.calls.read_text().replace('Agent update from source:\n','').splitlines(), ['coord','urgent'])
        self.send('main', 'correction', text='correction')
        self.send('direct')
        self.send('coordinator', 'routine', text='direct')
        self.send('flush')
        self.assertEqual(self.calls.read_text().replace('Agent update from source:\n','').splitlines(),
                         ['coord','urgent','main-chat','original','','correction','coord','later','coord','direct'])
        rows = (self.state/'workflows.jsonl').read_text()
        self.assertNotIn('original', rows)
        self.assertTrue(any(json.loads(line).get('count') == 2 for line in rows.splitlines()))


if __name__ == "__main__":
    unittest.main()
