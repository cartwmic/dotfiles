"""Ledger owner reads and the lifetime of watchdog source errors."""
import unittest

from harness_lib import run_harness


class WatchdogSourceErrors(unittest.TestCase):
    def test_distinct_owners_keep_their_order_after_prefix_removal(self):
        owners = run_harness("ledger-owners", r"""
const {holdSnapshot} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const rows = [
  {pane:'one', conversation:'one'}, {pane:'t3:one', conversation:'one'},
  {pane:'t3:one', conversation:'t3:one'}, {pane:'two', conversation:'t3:one'},
];
console.log(JSON.stringify(holdSnapshot(rows, '', 0, {}).items.map(item => item.owner)));
""")
        self.assertEqual(owners, [["one"], ["one"], ["one"], ["two", "one"]])

    def test_sqlite_live_states_and_cli_only_when_unavailable(self):
        result = run_harness("ledger-live", r"""
runScenario(async () => {
  const {threadLiveState} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
  delete process.env.WATCHDOG_T3_BIN;
  const db = path.join(tmpRoot, 'ledger #1?.sqlite');
  execFileSync('sqlite3', ['-bail', db, `
    CREATE TABLE fixture_rows(id TEXT, payload TEXT, deleted TEXT, run TEXT, completed TEXT, request TEXT);
    INSERT INTO fixture_rows VALUES
      ('work','{}',NULL,'running',NULL,NULL), ('queue','{}',NULL,'queued',NULL,NULL),
      ('start','{}',NULL,'starting',NULL,NULL), ('prepare','{}',NULL,'preparing',NULL,NULL),
      ('waiting-run','{}',NULL,'waiting',NULL,NULL),
      ('finished-running','{}',NULL,'running','2026-12-20T00:00:00Z',NULL),
      ('bg','{"pendingBackgroundTasks":[{}]}',NULL,NULL,NULL,NULL),
      ('wait','{"blockedOnThreadWait":true}',NULL,NULL,NULL,NULL),
      ('ask','{}',NULL,NULL,NULL,'pending'),
      ('done','{"pendingBackgroundTasks":[],"blockedOnThreadWait":false}',NULL,'completed','2026-12-20T00:00:00Z','answered'),
      ('gone','{}','2026-12-01','running',NULL,NULL);
    CREATE VIEW orchestration_v2_projection_threads AS
      SELECT id thread_id, payload payload_json, deleted deleted_at FROM fixture_rows;
    CREATE VIEW orchestration_v2_projection_runs AS
      SELECT id thread_id, run status, completed completed_at FROM fixture_rows;
    CREATE VIEW orchestration_v2_projection_runtime_requests AS
      SELECT id thread_id, request status FROM fixture_rows;
  `]);
  const t3Bin = fakeBin('ledger-thread', `[ "$*" = "thread show --messages 1 --json absent" ] || exit 9
echo '{"thread":{"activeRunId":"active"}}'`);
  const paths = {t3Db: db, sqliteBin:'sqlite3', t3Bin};
  for (const id of ['work','queue','start','prepare','waiting-run','bg','wait','ask'])
    same(await threadLiveState(paths, id), 'live', id);
  same(await threadLiveState(paths, 'done'), 'idle', 'settled');
  same(await threadLiveState(paths, 'finished-running'), 'idle', 'completed_at clears open run');
  for (const id of ['gone','absent']) same(await threadLiveState(paths, id), 'missing', id);
  same(await threadLiveState({...paths, t3Db: db+'.absent'}, 'absent'), 'live', 'no database');
  same(await threadLiveState({...paths, sqliteBin:'/nonexistent/sqlite3'}, 'absent'), 'live', 'no sqlite');
  const broken = path.join(tmpRoot, 'broken.sqlite');
  fs.writeFileSync(broken, 'unreadable');
  await require('node:assert/strict').rejects(threadLiveState({...paths, t3Db:broken}, 'absent'), /sqlite3/);
  process.env.WATCHDOG_T3_BIN = t3Bin;
  same(await threadLiveState(paths, 'absent'), 'live', 'explicit CLI override');
  console.log(JSON.stringify({ok:true}));
});
""")
        self.assertTrue(result["ok"])

    def test_only_new_and_recurrent_sources_alert(self):
        result = run_harness("watchdog-source-errors", r"""
runScenario(async () => {
  const {watchdogPaths} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
  const paths = watchdogPaths('', '');
  fs.mkdirSync(path.dirname(paths.alertedPath), {recursive:true});
  fs.writeFileSync(paths.openItemsPath, '{');
  const ledger = fakeBin('broken-ledger', 'exit 1');
  process.env.WATCHDOG_LEDGER_BIN = ledger;
  const scan = async () => {
    const found = await watchdogMod.scanCandidates(Date.now());
    same(found.livenessFlagged, 0, 'no stall on a failed read');
    const details = found.details.filter(d => d.startsWith('source-error '));
    same(details.length, found.sourceErrors, 'one detail per new source');
    const saved = JSON.parse(fs.readFileSync(paths.alertedPath, 'utf8'));
    same(found.ongoingSourceErrors, Object.keys(saved.sourceErrorKeys).length, 'ongoing count tracks current failures');
    same(found.ongoingSourceErrorKeys, Object.keys(saved.sourceErrorKeys).sort(), 'ongoing keys track current failures');
    return [found.sourceErrors, Object.keys(saved.sourceErrorKeys).sort()];
  };
  same(await scan(), [2, ['ledger','open-gates']], 'two failures');
  same(await scan(), [0, ['ledger','open-gates']], 'unchanged failures');
  fs.writeFileSync(paths.openItemsPath, '{"items":{}}');
  same(await scan(), [0, ['ledger']], 'one source recovered');
  process.env.WATCHDOG_LEDGER_BIN = fakeBin('healthy-ledger', 'echo "[]"');
  same(await scan(), [0, []], 'both recovered');
  process.env.WATCHDOG_LEDGER_BIN = ledger;
  same(await scan(), [1, ['ledger']], 'recurrence');

  // A query error is unknown, never a missing handoff. Keys distinguish owners of the same item.
  delete process.env.WATCHDOG_T3_BIN;
  process.env.WATCHDOG_T3_DB = path.join(tmpRoot, 'bad-projection.sqlite');
  fs.writeFileSync(process.env.WATCHDOG_T3_DB, 'invalid projection');
  process.env.WATCHDOG_LEDGER_BIN = fakeBin('owners', `case "$2" in
    workstreams) echo '[{"name":"work","pane":"t3:one","conversation":"two"}]' ;;
    asks) echo '[]' ;;
  esac`);
  const keys = ['thread-read:ledger:work:one','thread-read:ledger:work:two'];
  same(await scan(), [2, keys], 'separate owner read failures');
  same(await scan(), [0, keys], 'repeated owner failures');
  console.log(JSON.stringify({ok:true}));
});
""")
        self.assertTrue(result["ok"])


if __name__ == "__main__":
    unittest.main()
