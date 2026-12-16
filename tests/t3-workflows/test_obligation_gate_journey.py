#!/usr/bin/env python3
"""Journey: merge-gate's obligations step on the real gate path (the change-record route), one scenario per case.

Only `obl` and record.ts are stand-ins here (the harness shims). The mode file, the blocking rules and the workflow log are the real ones.
Each case runs in its own process, so no mode, shim or merge state carries over.

    python3 tests/t3-workflows/test_obligation_gate_journey.py
"""
from __future__ import annotations

import sys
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
