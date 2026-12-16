#!/usr/bin/env python3
"""Journeys for merge-gate's obligations step.

ObligationGateJourney runs the merge-gate path with shims for `obl` and record.ts (the harness shims). The mode file, the blocking
rules and the workflow log are the real ones. Each case runs in its own process, so no mode, shim or merge state carries over.

RealChain runs the kernel chain for real, without the merge-gate harness: record.ts, `obl evaluate`, owner-answers on a
scratch T3-shaped store, and receipts from proof_run.py. Not yet covered: the merge-gate path itself with real binaries
(the harness fakes the PR head, so record.ts cannot see the PR's commit there), the Plane refusal comment, and report exit codes.

    python3 tests/t3-workflows/test_obligation_gate_journey.py
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_t3_workflows import run_harness  # noqa: E402

PRELUDE = r"""
const modeFile = path.join(process.env.HOME, '.config', 'agent-harness', 'obligations-mode');
const setMode = (m) => { if (m === null) fs.rmSync(modeFile, { force: true }); else fs.writeFileSync(modeFile, m); };
const oblWith = (body) => { const f = path.join(tmpRoot, 'obl-' + Math.random().toString(36).slice(2)); fs.writeFileSync(f, '#!/bin/sh\n' + body + '\n', { mode: 0o755 }); return f; };
const JPR = 'https://github.com/cartwmic/scratch/pull/7';
const gate = async () => (await runAsync('merge-gate', { project: '/tmp', prUrl: JPR, changeRecord: writeRecord() })).result;
const oblGateRows = () => logRows().filter((r) => r.action === 'obligations');
const oblLog = path.join(tmpRoot, 'obl.jsonl');
process.env.OBL_LOG = oblLog;
const oblRows = () => (fs.existsSync(oblLog) ? fs.readFileSync(oblLog, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) : []);
const recordJs = (body) => { const f = path.join(tmpRoot, 'record-' + Math.random().toString(36).slice(2) + '.js'); fs.writeFileSync(f, body); return f; };
"""


def scenario(name, body):
    return run_harness(name, "runScenario(async () => {\n" + PRELUDE + body + "\nconsole.log(JSON.stringify({ ok: true }));\n});\n")


class ObligationGateJourney(unittest.TestCase):
    def test_enforce_with_holding_obl_merges(self):
        scenario("obl-holds", r"""
setMode('enforce\n');
const out = await gate();
same(out.merged, true, 'enforce with a holding verdict merges');
same(oblGateRows().pop().verdict, 'holds', 'the gate logs the holding verdict');
""")

    def test_enforce_blocks_an_unmet_row(self):
        scenario("obl-unmet-enforce", r"""
setMode('enforce\n');
process.env.MERGE_GATE_OBL_BIN = oblWith('echo "VERDICT unmet"\nexit 1');
const out = await gate();
same(out.merged, false, 'enforce blocks an unmet row');
same([oblGateRows().pop().verdict, oblGateRows().pop().gate], ['unmet', 'blocked'], 'the gate logs the unmet verdict as blocked');
""")

    def test_report_lets_an_unmet_row_through(self):
        scenario("obl-unmet-report", r"""
setMode('report\n');
process.env.MERGE_GATE_OBL_BIN = oblWith('echo "VERDICT unmet"\nexit 1');
const out = await gate();
same(out.merged, true, 'report continues on the current rules');
""")

    def test_a_missing_mode_file_blocks(self):
        scenario("mode-missing", r"""
setMode(null);
const out = await gate();
same(out.merged, false, 'a missing mode file blocks');
same(oblGateRows().pop().cause, 'obligations-mode-invalid', 'the cause is obligations-mode-invalid');
""")

    def test_an_invalid_mode_value_blocks_in_report_too(self):
        scenario("mode-bogus", r"""
setMode('warn\n');
const out = await gate();
same(out.merged, false, 'a mode other than report or enforce blocks');
""")

    def test_a_missing_obl_is_an_execution_failure_in_both_modes(self):
        scenario("obl-missing", r"""
setMode('report\n');
process.env.MERGE_GATE_OBL_BIN = path.join(tmpRoot, 'no-such-obl');
const out = await gate();
same([out.merged, oblGateRows().pop().cause], [false, 'obligations-exec-failure'], 'report: a missing obl blocks');
same(oblRows().map((r) => [r.cmd, r.outcome, r.verdict, r.gate]), [['gate', 'execution-failure', 'exec-failure', 'blocked']], 'one gate row, cli names');
""")

    def test_a_missing_mode_file_writes_one_gate_row(self):
        scenario("mode-row", r"""
setMode(null);
await gate();
same(oblRows().map((r) => [r.cmd, r.outcome, r.verdict, r.cause]), [['gate', 'bad-input', 'mode-invalid', 'obligations-mode-invalid']], 'one row: bad-input');
""")

    def test_obl_bad_input_logs_one_row_not_two(self):
        scenario("obl-bad-input", r"""
setMode('enforce\n');
process.env.MERGE_GATE_OBL_BIN = oblWith('echo "{\\"cmd\\":\\"evaluate\\",\\"outcome\\":\\"bad-input\\"}" >> "$OBL_LOG"\necho "BAD-INPUT missing"\nexit 2');
const out = await gate();
same(out.merged, false, 'enforce blocks a bad-input obl run');
same(oblRows().map((r) => [r.cmd, r.outcome]), [['evaluate', 'bad-input']], 'obl wrote its one row; the gate adds none');
""")

    def test_a_refused_record_continues_in_report_with_its_cause(self):
        scenario("record-refused-report", r"""
setMode('report\n');
process.env.MERGE_GATE_RECORD_TS = recordJs("console.log('BLOCKED no-worktree'); process.exit(1);");
const out = await gate();
same(out.merged, true, 'report continues past a refused record');
same(oblRows().map((r) => [r.cmd, r.outcome, r.verdict, r.cause, r.gate]), [['gate', 'refused', 'record-refused', 'obligations-record-no-worktree', 'continued']], 'one row, the record.ts cause kept');
""")


# RealChain: record.ts, obl, owner-answers and proof_run.py run for real. Only the PR, the store and the suite pair are built here:
# a scratch git repo whose origin is the shared-bar dotfiles remote, receipts from the real proof_run.py, and a store with the
# three T3 tables the exporter reads. Nothing is copied from the live T3 store.
REPO = Path(__file__).resolve().parents[2]
KERNEL = REPO / "dot_local" / "share" / "agent-harness" / "obligation_kernel"
WF = "wf-real-chain-1"
INTENT = hashlib.sha256(b"approved intent").hexdigest()
SUITE_CMD = ["sh", "-c", "echo 'Ran 3 tests'; echo; echo 'OK (skipped=0)'"]
BARE_OK_CMD = ["sh", "-c", "echo 'Ran 3 tests'; echo; echo 'OK'"]
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env={**os.environ, **GIT_ENV}).stdout.strip()


def proof_receipt(tmp, cmd, skip_parser="unittest-counted"):
    # The real proof_run.py; returns whether it passed and the OBL-RECEIPT JSON it printed last.
    nonce = "n" + hashlib.sha1(repr((cmd, os.getpid())).encode()).hexdigest()[:12]
    out = subprocess.run([sys.executable, str(KERNEL / "proof_run.py"), "--nonce", nonce, "--skip-parser", skip_parser, "--", *cmd],
                         capture_output=True, text=True, cwd=str(tmp))
    line = [ln for ln in out.stdout.splitlines() if ln.startswith("OBL-RECEIPT ")][-1]
    return out.returncode == 0, json.loads(line[len("OBL-RECEIPT "):])


class RealChain(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "remote", "add", "origin", "https://github.com/cartwmic/dotfiles.git")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "f.txt").write_text("change\n")
        git(self.repo, "add", "f.txt")
        git(self.repo, "commit", "-q", "-m", "change")
        self.head = git(self.repo, "rev-parse", "HEAD")
        self.tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        self.state = self.tmp / "state"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "owner-answers").symlink_to(REPO / "dot_local" / "bin" / "executable_owner-answers")
        (self.bin / "obl").write_text(f"#!/bin/sh\nexec node --experimental-strip-types '{KERNEL / 'cli.ts'}' \"$@\"\n")
        (self.bin / "obl").chmod(0o755)
        self.store = self.tmp / "statev2.sqlite"
        self.set_store(session="mobile")
        self.suite(SUITE_CMD)

    def tearDown(self):
        self._td.cleanup()

    def env(self):
        return {**os.environ, "PATH": f"{self.bin}:{os.environ.get('PATH', '')}", "XDG_STATE_HOME": str(self.state),
                "OBL_T3_STORE": str(self.store), "OBL_LOG": str(self.tmp / "obl.jsonl"), "OBLIGATIONS_MODE": "enforce"}

    def set_store(self, session="mobile", message=None):
        if self.store.exists():
            self.store.unlink()
        con = sqlite3.connect(self.store)
        con.executescript("""
          CREATE TABLE workflow_steps (run_id TEXT, name TEXT, kind TEXT, started_at TEXT, result_json TEXT);
          CREATE TABLE auth_sessions (session_id TEXT, client_device_type TEXT);
          CREATE TABLE orchestration_v2_projection_messages (message_id TEXT, created_at TEXT, payload_json TEXT);
        """)
        result = {"choice": "approve", "answeredAt": "2026-12-16T10:05:00.000Z", "answeredBy": "Michael"}
        if session is not None:
            con.execute("INSERT INTO auth_sessions VALUES ('s1', ?)", (session,))
            result["answeredBySession"] = "s1"
        if message is not None:
            con.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?)", message)
            result["ownerMessage"] = message[0]
        con.execute("INSERT INTO workflow_steps VALUES (?, 'approve-plan', 'ask', '2026-12-16T10:00:00.000Z', ?)", (WF, json.dumps(result)))
        con.commit()
        con.close()

    def suite(self, cmd):
        # Two real proof_run.py receipts, wrapped the way suite-proof writes them, and the pair that names them.
        sr = self.state / "agent-ops" / "suite-receipts"
        sr.mkdir(parents=True, exist_ok=True)
        legs = []
        for i in range(2):
            ok, receipt = proof_receipt(self.tmp, cmd)
            key = hashlib.sha256(f"leg-{i}-{cmd}".encode()).hexdigest()
            doc = {"ok": ok, "key": key, "suite": "tests/t3-workflows", "tree": self.tree,
                   "obl": {"inputs": {"head": self.head, "tree": self.tree, "parser": "unittest-counted"}, "receipt": receipt}}
            (sr / f"{key}.json").write_text(json.dumps(doc))
            legs.append({"key": key})
        pairs = self.state / "agent-ops" / "suite-pairs"
        pairs.mkdir(parents=True, exist_ok=True)
        raw = json.dumps({"suite": "tests/t3-workflows", "head": self.head, "base": self.base, "tree": self.tree, "legs": legs}).encode()
        self.pair_key = hashlib.sha256(raw).hexdigest()
        (pairs / f"{self.pair_key}.json").write_bytes(raw)

    def record(self, *, diff_cut=False, suite=True):
        rec = {"head": self.head, "baseSha": self.base, "expectedReviewers": ["reviewer-a"], "reviewSource": {"kind": "full"},
               "workflowId": WF, "approvedIntentSha": INTENT, "worktreePath": str(self.repo),
               "reviews": [{"name": "reviewer-a", "verdict": "pass", "diffCut": diff_cut}]}
        if suite:
            rec["suiteProof"] = {"outcome": "pass", "key": self.pair_key}
        p = self.tmp / "record.json"
        p.write_text(json.dumps(rec))
        return p

    def chain(self, record):
        out = self.tmp / "out"
        rec = subprocess.run(["node", "--experimental-strip-types", str(KERNEL / "record.ts"), "--record", str(record), "--pr-head", self.head,
                              "--out", str(out), "--repo", str(self.repo)], capture_output=True, text=True, env=self.env())
        self.assertEqual(rec.returncode, 0, rec.stdout + rec.stderr)
        return subprocess.run(["obl", "evaluate", "--contract", str(out / "contract.json"), "--evidence", str(out / "evidence.json"),
                               "--target", str(out / "target.json"), "--owner-answers", str(out / "owner-answers.json")],
                              capture_output=True, text=True, env=self.env())

    def assert_blocked(self, obl, cause):
        # The kernel's verdict is "unproven" for a refused row (not "holds"), and exit 1 says the evidence was refused.
        self.assertNotEqual(obl.returncode, 0, obl.stdout + obl.stderr)
        self.assertNotIn("VERDICT holds", obl.stdout)
        self.assertIn(f"causes={cause}", obl.stdout)

    def test_real_chain_holds(self):
        obl = self.chain(self.record())
        self.assertEqual(obl.returncode, 0, obl.stdout + obl.stderr)
        self.assertIn("VERDICT holds", obl.stdout)
        # One row each: record.ts logs its own call to obl-record.jsonl, and `obl evaluate` logs its verdict to obl.jsonl.
        record_rows = (self.state / "agent-harness" / "obl-record.jsonl").read_text().splitlines()
        self.assertEqual(len(record_rows), 1)
        rows = [json.loads(ln) for ln in (self.tmp / "obl.jsonl").read_text().splitlines()]
        self.assertEqual([(r["cmd"], r["verdict"]) for r in rows], [("evaluate", "holds")])

    def test_no_suite_receipt_blocks(self):
        self.assert_blocked(self.chain(self.record(suite=False)), "missing/no-evidence")

    def test_bare_ok_workflow_receipt_blocks(self):
        ok, _ = proof_receipt(self.tmp, BARE_OK_CMD)
        self.assertFalse(ok, "the real proof_run.py must refuse a bare OK under unittest-counted")
        self.suite(BARE_OK_CMD)
        self.assert_blocked(self.chain(self.record()), "missing/no-evidence")

    def test_judge_with_diffcut_true_blocks(self):
        self.assert_blocked(self.chain(self.record(diff_cut=True)), "truncated")

    def test_agent_answered_card_without_session_blocks(self):
        self.set_store(session=None)
        self.assert_blocked(self.chain(self.record()), "missing/owner-unverified")

    def test_owner_relay_from_mobile_holds(self):
        self.set_store(session=None, message=("m2", "2026-12-16T10:02:00.000Z", json.dumps({"createdBy": "user", "creationSource": "mobile", "text": "approve"})))
        obl = self.chain(self.record())
        self.assertEqual(obl.returncode, 0, obl.stdout + obl.stderr)
        self.assertIn("VERDICT holds", obl.stdout)

    def test_server_relay_blocks(self):
        self.set_store(session=None, message=("m1", "2026-12-16T10:02:00.000Z", json.dumps({"createdBy": "user", "creationSource": "server", "text": "approve"})))
        self.assert_blocked(self.chain(self.record()), "missing/owner-unverified")


if __name__ == "__main__":
    unittest.main(verbosity=2)
