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
  const db = path.join(tmpRoot, 'ledger #1?.sqlite');
  const openRuns = ['running','queued','starting','preparing','waiting'];
  const activeItems = ['command_execution','dynamic_tool','subagent'].flatMap(type =>
    ['pending','running','waiting'].map(status => ({thread:type+'-'+status, type, status})));
  const live = [...openRuns, ...activeItems.map(i => i.thread), 'child','link','ask'];
  const idle = ['done','finished-running','empty','settled-link','unrelated'];
  makeT3Db(db, {
    threads: [...live.concat(idle).map(id => ({id})), {id:'gone', deleted:true}],
    runs: [
      ...openRuns.map(status => ({id:status, thread:status, status})),
      {id:'finished', thread:'finished-running', status:'running', done:true},
      {id:'done', thread:'done', status:'completed', done:true},
      {id:'gone', thread:'gone', status:'running'},
    ],
    requests: [{thread:'ask', status:'pending'}, {thread:'done', status:'answered'}],
    subagents: [
      {id:'active', thread:'child', status:'running'},
      {id:'inactive', thread:'done', status:'idle'},
    ],
    items: [
      ...activeItems,
      {thread:'link', type:'link_request', status:'waiting'},
      {thread:'settled-link', type:'link_request', status:'completed'},
      {thread:'unrelated', type:'message', status:'waiting'},
      ...['command_execution','dynamic_tool','subagent'].map(type => ({thread:'done', type, status:'completed'})),
    ],
  });
  const t3Bin = fakeBin('ledger-thread', `[ "$*" = "thread show --messages 1 --json absent" ] || exit 9
echo '{"thread":{"activeRunId":"active"}}'`);
  const paths = {t3Db: db, sqliteBin:'sqlite3', t3Bin};
  for (const id of live) same(await threadLiveState(paths, id), 'live', id);
  for (const id of idle) same(await threadLiveState(paths, id), 'idle', id);
  for (const id of ['gone','absent']) same(await threadLiveState(paths, id), 'missing', id);
  same(await threadLiveState({...paths, t3Db: db+'.absent'}, 'absent'), 'live', 'no database');
  same(await threadLiveState({...paths, sqliteBin:'/nonexistent/sqlite3'}, 'absent'), 'live', 'no sqlite');
  const broken = path.join(tmpRoot, 'broken.sqlite');
  fs.writeFileSync(broken, 'unreadable');
  await require('node:assert/strict').rejects(threadLiveState({...paths, t3Db:broken}, 'absent'), /sqlite3/);
  console.log(JSON.stringify({ok:true}));
});
""")
        self.assertTrue(result["ok"])

    def test_thread_read_rearms_only_after_a_clean_scan(self):
        result = run_harness("watchdog-thread-recovery", r"""
runScenario(async () => {
  const {watchdogPaths} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
  const paths = watchdogPaths('', '');
  fs.mkdirSync(path.dirname(paths.alertedPath), {recursive:true});
  const brokenDb = path.join(tmpRoot, 'broken.sqlite');
  fs.writeFileSync(brokenDb, 'invalid projection');
  process.env.WATCHDOG_T3_DB = brokenDb;
  const owners = fakeBin('owners', `case "$2" in
    workstreams) echo '[{"name":"work","pane":"t3:one"}]' ;;
    asks) echo '[]' ;;
  esac`);
  const empty = fakeBin('empty', 'echo "[]"');
  const key = 'thread-read:ledger:work:one';
  const scan = async (ledger, fresh, keys, why) => {
    process.env.WATCHDOG_LEDGER_BIN = ledger;
    const found = await watchdogMod.scanCandidates(Date.now());
    const saved = JSON.parse(fs.readFileSync(paths.alertedPath, 'utf8'));
    same([found.sourceErrors, found.ongoingSourceErrors, found.ongoingSourceErrorKeys,
      Object.keys(saved.sourceErrorKeys).sort()], [fresh, keys.length, keys, keys], why);
  };
  await scan(owners, 1, [key], 'first owner read fails');
  await scan(fakeBin('broken', 'exit 1'), 1, ['ledger',key], 'ledger failure hides the owner');
  await scan(owners, 0, [key], 'same failure after ledger recovery');
  await scan(fakeBin('no-asks', '[ "$2" = workstreams ] || exit 1; echo "[]"'),
    1, ['ledger-asks',key], 'failed asks cannot clear an owner');
  fs.writeFileSync(paths.openItemsPath, '{');
  await scan(empty, 1, ['open-gates',key], 'failed gates cannot clear an owner');
  fs.writeFileSync(paths.openItemsPath, '{"items":{}}');
  process.env.STEWARD_WATCHDOG_LIVENESS = '0';
  await scan(empty, 0, ['open-gates',key], 'disabled scan cannot confirm recovery');
  delete process.env.STEWARD_WATCHDOG_LIVENESS;
  await scan('/nonexistent/ledger', 0, [key], 'missing ledger cannot clear an owner');
  await scan(empty, 0, [], 'clean empty ledger clears the owner');
  await scan(owners, 1, [key], 'failure recurs after recovery');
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
