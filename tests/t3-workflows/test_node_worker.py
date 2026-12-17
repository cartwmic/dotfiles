#!/usr/bin/env python3
"""Contract test for node_worker.py: running scenarios in one long-lived node gives what a fresh node per scenario gives.

Each case runs the same script twice, once in the worker and once with T3_WF_NODE_ISOLATED=1 (a fresh node, the way back), and compares. A scenario that
leaves its environment, a global, an `exit` listener or an exit code behind must not change the next one; a failure, a process.exit and an unhandled
rejection must come back as a non-zero return code with their text on stderr; a scenario past its timeout must raise and leave the worker usable.
The real scenarios are the suite's other tests; the whole suite passes in both modes.

    python3 tests/t3-workflows/test_node_worker.py
"""
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import harness_lib
import node_worker


def both(src, argv=(), timeout=30, env=None):
    """(worker answer, fresh-node answer) of the same script."""
    with mock.patch.dict(os.environ, {"T3_WF_NODE_ISOLATED": "0"}):
        shared = node_worker.run_node(src, list(argv), timeout, env)
    with mock.patch.dict(os.environ, {"T3_WF_NODE_ISOLATED": "1"}):
        fresh = node_worker.run_node(src, list(argv), timeout, env)
    return shared, fresh


class NodeWorker(unittest.TestCase):
    def test_a_scenario_leaves_nothing_behind_for_the_next_one(self):
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "exit-ran"
            polluter = (
                "process.env.POLLUTE = '1'; delete process.env.T3_WF_PROBE; globalThis.leaked = 1; process.exitCode = 3;\n"
                f"process.on('exit', () => require('node:fs').writeFileSync({json.dumps(str(marker))}, 'ran'));\n"
                "process.argv.push('extra'); console.log('first line'); console.error('to stderr');\n"
            )
            probe = (
                "console.log(JSON.stringify({ pollute: process.env.POLLUTE ?? null, probe: process.env.T3_WF_PROBE, leaked: typeof globalThis.leaked,\n"
                "  argv: process.argv.slice(1), exitCode: process.exitCode === undefined ? null : process.exitCode, listeners: process.listenerCount('exit') }));\n"
            )
            env = None
            for mode in ("0", "1"):
                with self.subTest(isolated=mode), mock.patch.dict(os.environ, {"T3_WF_NODE_ISOLATED": mode, "T3_WF_PROBE": "kept"}):
                    marker.unlink(missing_ok=True)
                    first = node_worker.run_node(polluter, ["a"], 30, env)
                    self.assertEqual((first.returncode, first.stdout, first.stderr), (3, "first line\n", "to stderr\n"))
                    self.assertEqual(marker.read_text(), "ran", "the exit listener runs when the scenario ends")
                    second = node_worker.run_node(probe, ["b"], 30, env)
                    self.assertEqual(second.returncode, 0)
                    self.assertEqual(json.loads(second.stdout), {"pollute": None, "probe": "kept", "leaked": "undefined", "argv": ["b"], "exitCode": None, "listeners": 0})

    def test_a_failure_an_exit_and_an_unhandled_rejection_return_non_zero_with_their_text(self):
        cases = {
            "throw": ("throw new Error('boom-sentinel');", "boom-sentinel", 1),
            "exit": ("console.error('before exit'); process.exit(3);", "before exit", 3),
            "rejection": ("Promise.reject(new Error('late-sentinel'));", "late-sentinel", 1),
        }
        for name, (src, text, rc) in cases.items():
            shared, fresh = both(src)
            for label, got in (("worker", shared), ("fresh", fresh)):
                with self.subTest(case=name, mode=label):
                    self.assertEqual(got.returncode, rc)
                    self.assertIn(text, got.stderr)

    def test_the_last_stdout_line_is_the_answer_and_a_failed_scenario_does_not_spoil_the_next(self):
        shared, fresh = both("console.log('noise'); console.log(JSON.stringify({ ok: true, n: process.argv[1] }));", ["7"])
        self.assertEqual(shared.stdout.splitlines()[-1], fresh.stdout.splitlines()[-1])
        self.assertEqual(json.loads(shared.stdout.splitlines()[-1]), {"ok": True, "n": "7"})
        with mock.patch.dict(os.environ, {"T3_WF_NODE_ISOLATED": "0"}):
            self.assertEqual(node_worker.run_node("process.exit(9)", [], 30).returncode, 9)
            self.assertEqual(node_worker.run_node("console.log('fine')", [], 30).stdout, "fine\n")

    def test_a_scenario_past_its_timeout_raises_and_the_worker_serves_the_next(self):
        src = "globalThis.__scenarioDone = new Promise((resolve) => setTimeout(resolve, 20000));"
        with mock.patch.dict(os.environ, {"T3_WF_NODE_ISOLATED": "0"}):
            with self.assertRaises(subprocess.TimeoutExpired):
                node_worker.run_node(src, [], 0.5)
            self.assertEqual(node_worker.run_node("console.log('again')", [], 30).stdout, "again\n")


_SQLITE_PARITY_LIB = r"""
const _cp = globals.require('node:child_process');
const _normTmp = (s) => String(s ?? '').split(tmpRootReal).join('<TMP>').split(tmpRoot).join('<TMP>');
const _runSql = (bin, args, opts, input) => new Promise((resolve) => {
  const ch = _cp.execFile(bin, args, opts, (err, stdout, stderr) => {
    resolve({
      hasErr: !!err,
      code: err ? (err.code === undefined ? null : err.code) : 0,
      killed: err ? !!err.killed : false,
      signal: err ? (err.signal === undefined ? null : err.signal) : null,
      errMsg: err ? _normTmp(err.message || '') : '',
      stdout: String(stdout ?? ''),
      stderr: _normTmp(stderr ?? ''),
    });
  });
  if (ch && ch.stdin) {
    ch.stdin.on('error', () => {});
    if (input !== undefined) ch.stdin.end(input);
    else ch.stdin.end();
  }
});
const _mkScratchDb = (name, sql) => {
  const db = path.join(tmpRoot, name);
  const tmp = db + '.tmp';
  fs.rmSync(tmp, { force: true });
  fs.rmSync(tmp + '-journal', { force: true });
  execFileSync('sqlite3', ['-bail', tmp], { input: sql });
  fs.renameSync(tmp, db);
  return db;
};
const _sqlOpts = (over = {}) => ({ timeout: 10000, encoding: 'utf8', maxBuffer: 1048576, env: { ...process.env }, ...over });
"""


def _run_sqlite_scenario(scenario, body, isolated, env=None, timeout=60):
    """Run a PRELUDE + body scenario in node_worker with explicit T3_WF_NODE_ISOLATED (zero mocks)."""
    with tempfile.TemporaryDirectory() as td:
        private_tmp = Path(td) / "tmp"
        private_tmp.mkdir()
        stats_file = Path(td) / "sqlite-stats.jsonl"
        merged_env = {
            "SEATS_POLICY_PATH": str(harness_lib.SEATS / "seats.json"),
            "GATE_MOVERS_PATH": str(harness_lib.REPO / "dot_local/share/agent-harness/workflow_clients/gate-movers.json"),
            "TMPDIR": str(private_tmp),
            "T3_WF_SQLITE_STATS_FILE": str(stats_file),
            **(env or {}),
            "T3_WF_NODE_ISOLATED": isolated,
        }
        argv = [
            str(harness_lib.WF_DIR),
            str(harness_lib.APPROVALS),
            str(harness_lib.TS_LOADER),
            str(harness_lib.MODELS),
            scenario,
        ]
        prev = os.environ.get("T3_WF_NODE_ISOLATED")
        os.environ["T3_WF_NODE_ISOLATED"] = isolated
        try:
            res = harness_lib.run_scenario_node(_SQLITE_PARITY_LIB + body, argv, timeout, merged_env)
        finally:
            if prev is None:
                os.environ.pop("T3_WF_NODE_ISOLATED", None)
            else:
                os.environ["T3_WF_NODE_ISOLATED"] = prev
        stats = [json.loads(line) for line in stats_file.read_text(encoding="utf-8").splitlines() if line.strip()] if stats_file.exists() else []
    if res.returncode != 0 or "OBL-CROSSCHECK-FAIL" in res.stderr:
        raise AssertionError(f"{scenario} (isolated={isolated}) failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}")
    return json.loads(res.stdout.strip().splitlines()[-1]), stats


def _both_sqlite(scenario, body, env=None, timeout=60):
    warm_out, warm_stats = _run_sqlite_scenario(scenario, body, "0", env=env, timeout=timeout)
    fresh_out, fresh_stats = _run_sqlite_scenario(scenario, body, "1", env=env, timeout=timeout)
    return (warm_out, warm_stats[0]), (fresh_out, fresh_stats[0])


def _wait_pids_gone(pids, deadline_s=2.0):
    deadline = time.monotonic() + deadline_s
    for pid in pids:
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            except PermissionError:
                break
            if time.monotonic() >= deadline:
                raise AssertionError(f"sqlite3 worker pid {pid} still alive after {deadline_s} s")
            time.sleep(0.02)


class SqliteWarmParity(unittest.TestCase):
    @staticmethod
    def _parity_tuple(r):
        return (r["code"], r["killed"], r["signal"], r["stdout"], r["stderr"])

    def test_exact_stdout_stderr_exit_ordering_and_first_call_fresh(self):
        body = r"""
runScenario(async () => {
  const db = _mkScratchDb('parity1.sqlite', `
    CREATE TABLE scratch_rows (
      id INTEGER PRIMARY KEY,
      title TEXT,
      notes TEXT,
      payload_json TEXT NOT NULL,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      deleted_at TEXT
    );
    INSERT INTO scratch_rows VALUES (1, 'alpha', NULL, '{"k":[1,2]}', '2026-12-01T10:00:00Z', '2026-12-01T10:05:00Z', NULL);
    INSERT INTO scratch_rows VALUES (2, 'café — 🚀', 'line1' || char(10) || 'line2', '{"k":[]}', '2026-12-02T11:00:00Z', '2026-12-02T11:05:00Z', '2026-12-03T00:00:00Z');
    INSERT INTO scratch_rows VALUES (3, 'beta', 'plain', '{"n":3}', '2026-12-03T12:00:00Z', '2026-12-03T12:05:00Z', NULL);
  `);
  const qA = (minId) => `.timeout 3000\nSELECT id, title, notes, payload_json, replace(created_at, 'T', ' ') AS ts, updated_at, deleted_at FROM scratch_rows WHERE id >= ${minId} ORDER BY id DESC, title ASC;\n`;
  const qB = (id) => `.timeout 3000\nSELECT id, title FROM scratch_rows WHERE id = ${id} ORDER BY id;\n`;
  const results = [];
  for (const minId of [0, 1, 2]) results.push(await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), qA(minId)));
  for (const id of [999, 998]) results.push(await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), qB(id)));
  console.log(JSON.stringify({ results }));
});
"""
        (warm, w_stats), (fresh, f_stats) = _both_sqlite("watchdog", body)
        self.assertEqual(len(warm["results"]), 5)
        for i, (w_res, f_res) in enumerate(zip(warm["results"], fresh["results"])):
            with self.subTest(call=i):
                self.assertEqual(self._parity_tuple(w_res), self._parity_tuple(f_res))
        self.assertEqual([r["id"] for r in json.loads(warm["results"][0]["stdout"])], [3, 2, 1])
        self.assertEqual(warm["results"][3]["stdout"], "")
        self.assertEqual((w_stats["realLaunches"], w_stats["warmCalls"], w_stats["workerStarts"]), (2, 3, 1))
        self.assertEqual(len(w_stats["familiesSeen"]), 2)
        self.assertEqual((f_stats["realLaunches"], f_stats["warmCalls"], f_stats["workerStarts"]), (5, 0, 0))

    def test_atomic_file_replacement_sees_new_rows(self):
        body = r"""
runScenario(async () => {
  const db = _mkScratchDb('replace.sqlite', "CREATE TABLE scratch_rows(id INT, tag TEXT); INSERT INTO scratch_rows VALUES (1, 'v1');");
  const q = ".timeout 3000\nSELECT id, tag FROM scratch_rows ORDER BY id;\n";
  const r1 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q);
  const r2 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q);
  _mkScratchDb('replace.sqlite', "CREATE TABLE scratch_rows(id INT, tag TEXT); INSERT INTO scratch_rows VALUES (1, 'v2'), (2, 'v2b');");
  const r3 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q);
  console.log(JSON.stringify({ results: [r1, r2, r3] }));
});
"""
        (warm, w_stats), (fresh, _) = _both_sqlite("watchdog", body)
        for i, (w_res, f_res) in enumerate(zip(warm["results"], fresh["results"])):
            with self.subTest(call=i):
                self.assertEqual(self._parity_tuple(w_res), self._parity_tuple(f_res))
        self.assertEqual(json.loads(warm["results"][1]["stdout"]), [{"id": 1, "tag": "v1"}])
        self.assertEqual(json.loads(warm["results"][2]["stdout"]), [{"id": 1, "tag": "v2"}, {"id": 2, "tag": "v2b"}])
        self.assertEqual((w_stats["realLaunches"], w_stats["warmCalls"], w_stats["workerStarts"]), (1, 2, 1))

    def test_lock_release_and_locked_db_exact_error_parity_without_replay(self):
        body = r"""
runScenario(async () => {
  const db = _mkScratchDb('locked.sqlite', "CREATE TABLE scratch_rows(id INT, val TEXT); INSERT INTO scratch_rows VALUES (1, 'ok');");
  const q = ".timeout 50\nSELECT id, val FROM scratch_rows ORDER BY id;\n";
  const r1 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q);
  const r2 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q);
  const locker = require('node:child_process').spawn('sqlite3', ['-batch', db], { stdio: ['pipe', 'pipe', 'pipe'] });
  const locked = await new Promise((resolve, reject) => {
    let out = '';
    let err = '';
    locker.stdout.on('data', (d) => {
      out += d.toString('utf8');
      if (out.includes('LOCKED\n')) resolve(true);
    });
    locker.stderr.on('data', (d) => { err += d.toString('utf8'); });
    locker.on('exit', (code) => reject(new Error(`locker exited early (${code}): ${err}`)));
    locker.stdin.write("BEGIN EXCLUSIVE;\nSELECT 'LOCKED';\n");
  });
  const r3 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q);
  await new Promise((resolve) => {
    locker.once('close', resolve);
    locker.stdin.end("COMMIT;\n.quit\n");
  });
  const r4 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q);
  console.log(JSON.stringify({ locked, results: [r1, r2, r3, r4] }));
});
"""
        (warm, w_stats), (fresh, _) = _both_sqlite("watchdog", body)
        self.assertTrue(warm["locked"])
        for i, (w_res, f_res) in enumerate(zip(warm["results"], fresh["results"])):
            with self.subTest(call=i):
                self.assertEqual(self._parity_tuple(w_res), self._parity_tuple(f_res))
        self.assertEqual(warm["results"][2]["code"], 1)
        self.assertEqual(warm["results"][2]["stdout"], "")
        self.assertEqual(warm["results"][2]["stderr"], "Parse error near line 2: database is locked (5)\n")
        self.assertEqual(json.loads(warm["results"][3]["stdout"]), [{"id": 1, "val": "ok"}])
        self.assertEqual((w_stats["realLaunches"], w_stats["warmCalls"], w_stats["workerStarts"]), (1, 3, 2))

    def test_boundary_alternate_binary_and_maxbuffer_parity(self):
        with tempfile.TemporaryDirectory() as alt_dir:
            alt_bin = Path(alt_dir) / "sqlite3"
            shutil.copy2(shutil.which("sqlite3"), alt_bin)
            body = r"""
runScenario(async () => {
  const altDir = process.env.TEST_ALT_SQLITE_DIR;
  const altBin = process.env.TEST_ALT_SQLITE_BIN;
  const realCanon = canonicalSqlite3;
  const goodDb = _mkScratchDb('good.sqlite', "CREATE TABLE scratch_rows(id INT, label TEXT); INSERT INTO scratch_rows VALUES (1, 'one');");
  const badDb = path.join(tmpRoot, 'bad.sqlite');
  fs.writeFileSync(badDb, 'this is not a database');
  const missingDb = path.join(tmpRoot, 'missing.sqlite');
  const relName = 'rel.sqlite';
  _mkScratchDb(relName, "CREATE TABLE scratch_rows(id INT); INSERT INTO scratch_rows VALUES (7);");
  const qGood = ".timeout 3000\nSELECT id, label FROM scratch_rows ORDER BY id;\n";

  const results = {};
  results.badDb = await _runSql('sqlite3', ['-readonly', '-json', badDb], _sqlOpts(), qGood);
  results.missingDb = await _runSql('sqlite3', ['-readonly', '-json', missingDb], _sqlOpts(), qGood);
  results.missingExe = await _runSql('/nonexistent/sqlite3', ['-readonly', '-json', goodDb], _sqlOpts(), qGood);
  results.altExplicit1 = await _runSql(altBin, ['-readonly', '-json', goodDb], _sqlOpts(), qGood);
  results.altExplicit2 = await _runSql(altBin, ['-readonly', '-json', goodDb], _sqlOpts(), qGood);
  const altEnv = { ...process.env, PATH: altDir + path.delimiter + (process.env.PATH || '') };
  results.altPath1 = await _runSql('sqlite3', ['-readonly', '-json', goodDb], _sqlOpts({ env: altEnv }), qGood);
  results.altPath2 = await _runSql('sqlite3', ['-readonly', '-json', goodDb], _sqlOpts({ env: altEnv }), qGood);
  results.canonUnderAltPath = await _runSql(realCanon, ['-readonly', '-json', goodDb], _sqlOpts({ env: altEnv }), qGood);
  results.relDb1 = await _runSql('sqlite3', ['-readonly', '-json', relName], _sqlOpts({ cwd: tmpRoot }), ".timeout 3000\nSELECT id FROM scratch_rows;\n");
  results.relDb2 = await _runSql('sqlite3', ['-readonly', '-json', relName], _sqlOpts({ cwd: tmpRoot }), ".timeout 3000\nSELECT id FROM scratch_rows;\n");
  results.shortTimeoutOk = await _runSql('sqlite3', ['-readonly', '-json', goodDb], _sqlOpts({ timeout: 200 }), qGood);
  const slowQuery = ".timeout 3000\nWITH RECURSIVE n(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM n WHERE x < 1000000000) SELECT max(x) FROM n;\n";
  results.shortTimeoutSlow = await _runSql('sqlite3', ['-readonly', '-json', goodDb], _sqlOpts({ timeout: 200 }), slowQuery);

  results.maxBufWarmup = await _runSql('sqlite3', ['-readonly', '-json', goodDb], _sqlOpts({ maxBuffer: 65536 }), ".timeout 3000\nSELECT printf('%010d', 0) AS x;\n");
  results.maxBufExact = await _runSql('sqlite3', ['-readonly', '-json', goodDb], _sqlOpts({ maxBuffer: 65536 }), ".timeout 3000\nSELECT printf('%065525d', 0) AS x;\n");
  results.maxBufOver = await _runSql('sqlite3', ['-readonly', '-json', goodDb], _sqlOpts({ maxBuffer: 65536 }), ".timeout 3000\nSELECT printf('%065526d', 0) AS x;\n");

  // The output size of a plain read can also change while the worker is live.
  const read = ".timeout 3000\nSELECT x FROM growing;\n";
  for (const [key, n] of [['rowWarmup', 10], ['rowExact', 65525], ['rowOver', 65526]]) {
    const db = _mkScratchDb('growing.sqlite', `CREATE TABLE growing AS SELECT printf('%0${n}d', 0) AS x;`);
    results[key] = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts({ maxBuffer: 65536 }), read);
  }

  const uncertain = [
    ["pragma", ".timeout 3000\nPRAGMA user_version;\n"],
    ["insert", ".timeout 3000\nINSERT INTO scratch_rows VALUES (99, 'x');\n"],
    ["multiStmt", ".timeout 3000\nSELECT 1; SELECT 2;\n"],
    ["dotCmd", ".timeout 3000\n.tables\n"],
    ["comment", ".timeout 3000\n-- comment\nSELECT 1 AS a;\n"],
    ["replaceStmt", ".timeout 3000\nREPLACE INTO scratch_rows VALUES (1, 'z');\n"],
    ["badTimeoutCmd", ".timeout 0\nSELECT 1 AS a;\n"],
    ["noSemicolon", ".timeout 3000\nSELECT 1 AS a\n"],
  ];
  results.uncertain = [];
  for (const [label, sql] of uncertain) {
    results.uncertain.push([label, await _runSql('sqlite3', ['-readonly', '-json', goodDb], _sqlOpts(), sql)]);
  }
  console.log(JSON.stringify({ results }));
});
"""
            env = {"TEST_ALT_SQLITE_DIR": alt_dir, "TEST_ALT_SQLITE_BIN": str(alt_bin)}
            (warm, w_stats), (fresh, _) = _both_sqlite("watchdog", body, env=env)
        for key in (
            "badDb", "missingDb", "missingExe", "altExplicit1", "altExplicit2",
            "altPath1", "altPath2", "canonUnderAltPath", "relDb1", "relDb2",
            "shortTimeoutOk", "shortTimeoutSlow", "maxBufWarmup", "maxBufExact", "maxBufOver",
            "rowWarmup", "rowExact", "rowOver",
        ):
            with self.subTest(case=key):
                self.assertEqual(self._parity_tuple(warm["results"][key]), self._parity_tuple(fresh["results"][key]))
        self.assertTrue(warm["results"]["shortTimeoutSlow"]["killed"])
        self.assertTrue(warm["results"]["shortTimeoutSlow"]["hasErr"])
        for key in ("maxBufOver", "rowOver"):
            self.assertEqual(len(warm["results"][key]["stdout"].encode("utf-8")), 65536)
            self.assertEqual(warm["results"][key]["code"], "ERR_CHILD_PROCESS_STDIO_MAXBUFFER")
        self.assertEqual(warm["results"]["rowExact"]["code"], 0)
        self.assertEqual(len(warm["results"]["rowExact"]["stdout"].encode("utf-8")), 65536)
        self.assertEqual(len(warm["results"]["maxBufExact"]["stdout"].encode("utf-8")), 65536)
        self.assertEqual(warm["results"]["maxBufOver"]["code"], "ERR_CHILD_PROCESS_STDIO_MAXBUFFER")
        self.assertEqual(fresh["results"]["maxBufOver"]["code"], "ERR_CHILD_PROCESS_STDIO_MAXBUFFER")
        self.assertIn("stdout maxBuffer length exceeded", warm["results"]["maxBufOver"]["errMsg"])
        self.assertIn("stdout maxBuffer length exceeded", fresh["results"]["maxBufOver"]["errMsg"])
        self.assertEqual(warm["results"]["maxBufOver"]["stderr"], "")
        for (w_label, w_res), (f_label, f_res) in zip(warm["results"]["uncertain"], fresh["results"]["uncertain"]):
            with self.subTest(uncertain=w_label):
                self.assertEqual(w_label, f_label)
                self.assertEqual(self._parity_tuple(w_res), self._parity_tuple(f_res))
        # Missing executable, two explicit alternatives, two PATH overrides and
        # the canonical path under an overridden PATH all stay one-shot.
        self.assertEqual(w_stats["skippedByReason"]["non-canonical-bin"], 6)
        self.assertEqual(w_stats["skippedByReason"]["short-timeout"], 2)
        self.assertEqual(w_stats["familiesSeen"], ["SELECT x FROM growing;"])
        self.assertEqual(w_stats["warmCalls"], 2)
        self.assertEqual(w_stats["workerStarts"], 1)

    def test_inflight_failure_no_replay_exact_error_and_recovery(self):
        body = r"""
runScenario(async () => {
  const mkBothTables = () => _mkScratchDb('fail.sqlite', "CREATE TABLE scratch_rows(id INT, label TEXT); INSERT INTO scratch_rows VALUES (1, 'ok');");
  const db = mkBothTables();
  const q1 = ".timeout 3000\nSELECT id, label FROM scratch_rows ORDER BY id;\n";
  // Whitespace is normalized. A different ordering exercises a second family.
  const qMulti = ".timeout 3000\nSELECT id,\n       label\nFROM scratch_rows\nORDER BY id DESC;\n";

  const a1 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q1);
  const a2 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q1);
  _mkScratchDb('fail.sqlite', "CREATE TABLE other_tbl(id INT);");
  const a3Fail = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q1);
  mkBothTables();
  const a4Recover = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q1);

  const b1 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), qMulti);
  const b2 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), qMulti);
  _mkScratchDb('fail.sqlite', "CREATE TABLE other_tbl(id INT);");
  const b3Fail = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), qMulti);
  mkBothTables();
  const b4Recover = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), qMulti);

  console.log(JSON.stringify({ results: [a1, a2, a3Fail, a4Recover, b1, b2, b3Fail, b4Recover] }));
});
"""
        (warm, w_stats), (fresh, _) = _both_sqlite("watchdog", body)
        for i, (w_res, f_res) in enumerate(zip(warm["results"], fresh["results"])):
            with self.subTest(call=i):
                self.assertEqual(self._parity_tuple(w_res), self._parity_tuple(f_res))
        self.assertEqual(warm["results"][2]["code"], 1)
        self.assertEqual(warm["results"][2]["stderr"], "Parse error near line 2: no such table: scratch_rows\n")
        self.assertEqual(warm["results"][6]["code"], 1)
        self.assertEqual(warm["results"][6]["stderr"], "Parse error near line 2: no such table: scratch_rows\n")
        self.assertEqual(json.loads(warm["results"][3]["stdout"]), [{"id": 1, "label": "ok"}])
        self.assertEqual(json.loads(warm["results"][7]["stdout"]), [{"id": 1, "label": "ok"}])
        self.assertEqual((w_stats["realLaunches"], w_stats["warmCalls"], w_stats["workerStarts"]), (2, 6, 3))

    def test_process_cleanup_after_teardown_and_timeout(self):
        normal_body = r"""
runScenario(async () => {
  const db = _mkScratchDb('cleanup.sqlite', "CREATE TABLE scratch_rows(id INT); INSERT INTO scratch_rows VALUES (1);");
  const q = ".timeout 3000\nSELECT id FROM scratch_rows;\n";
  const r1 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q);
  const r2 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q);
  console.log(JSON.stringify({ results: [r1, r2] }));
});
"""
        _, normal_stats = _run_sqlite_scenario("watchdog", normal_body, "0")
        self.assertEqual(len(normal_stats[0]["workerPids"]), 1)
        _wait_pids_gone(normal_stats[0]["workerPids"])

        timeout_body = r"""
runScenario(async () => {
  const db = _mkScratchDb('timeout.sqlite', "CREATE TABLE nums(n INT); INSERT INTO nums VALUES (0);");
  const q = ".timeout 3000\nSELECT count(*) AS c FROM nums a, nums b, nums c, nums d WHERE a.n + b.n + c.n + d.n = -1;\n";
  const r1 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q);
  const rows150 = "CREATE TABLE nums(n INT);\n" + Array.from({ length: 150 }, (_, i) => `INSERT INTO nums VALUES (${i});`).join("\n");
  _mkScratchDb('timeout.sqlite', rows150);
  const r2 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts({ timeout: 1000 }), q);
  _mkScratchDb('timeout.sqlite', "CREATE TABLE nums(n INT); INSERT INTO nums VALUES (0);");
  const r3 = await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q);
  console.log(JSON.stringify({ results: [r1, r2, r3] }));
});
"""
        t_out, t_stats = _run_sqlite_scenario("watchdog", timeout_body, "0")
        self.assertEqual(t_out["results"][1]["killed"], True)
        self.assertEqual(t_out["results"][1]["signal"], "SIGTERM")
        self.assertEqual(json.loads(t_out["results"][2]["stdout"]), [{"c": 0}])
        self.assertEqual((t_stats[0]["realLaunches"], t_stats[0]["warmCalls"], t_stats[0]["workerStarts"]), (1, 2, 2))
        self.assertEqual(len(t_stats[0]["workerPids"]), 2)
        _wait_pids_gone(t_stats[0]["workerPids"])

    def test_non_watchdog_scenario_stays_oneshot(self):
        body = r"""
runScenario(async () => {
  const db = _mkScratchDb('gate.sqlite', "CREATE TABLE scratch_rows(id INT, label TEXT); INSERT INTO scratch_rows VALUES (1, 'a'), (2, 'b');");
  const q = ".timeout 3000\nSELECT id, label FROM scratch_rows ORDER BY id;\n";
  const results = [];
  for (let i = 0; i < 4; i++) results.push(await _runSql('sqlite3', ['-readonly', '-json', db], _sqlOpts(), q));
  console.log(JSON.stringify({ results }));
});
"""
        wd_out, wd_stats = _run_sqlite_scenario("watchdog", body, "0")
        st_out, st_stats = _run_sqlite_scenario("stewards", body, "0")
        for i, (w_res, s_res) in enumerate(zip(wd_out["results"], st_out["results"])):
            with self.subTest(call=i):
                self.assertEqual(self._parity_tuple(w_res), self._parity_tuple(s_res))
        self.assertEqual((wd_stats[0]["realLaunches"], wd_stats[0]["warmCalls"], wd_stats[0]["workerStarts"]), (1, 3, 1))
        self.assertEqual((st_stats[0]["realLaunches"], st_stats[0]["warmCalls"], st_stats[0]["workerStarts"]), (4, 0, 0))
        self.assertEqual(st_stats[0]["skippedByReason"].get("non-watchdog-scenario"), 4)


def tearDownModule():
    node_worker.close()


if __name__ == "__main__":
    unittest.main()
