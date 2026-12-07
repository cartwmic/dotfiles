#!/usr/bin/env python3
"""askOwner: the one way a workflow asks the owner, and the one writer of workflows.jsonl (workflow_clients/ask-owner.ts).

The wrapper runs against the same strict stand-in for the T3 runtime as the t3_workflows tests (harness_lib.py, its PRELUDE), with `t3 thread send` replaced by a recorder
(ASK_OWNER_T3_BIN), so no run ever messages a real thread. Also here: the mutation tests of the static ban on a bare `ask` (ask_ban.py).

    python3 tests/t3-workflows/test_ask_owner.py
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ask_ban  # noqa: E402
from harness_lib import REPO, run_harness  # noqa: E402

ASK_OWNER = REPO / "dot_local/share/agent-harness/workflow_clients/ask-owner.ts"

# Common setup for the scenarios: the wrapper loaded through the same loader the deployed-file tests use, and a probe that runs a generator as one workflow run.
SETUP = r"""
runScenario(async () => {
const harness = (p) => path.join(repoRoot, 'dot_local/share/agent-harness', p);
const aoMod = loadTs(harness('workflow_clients/ask-owner.ts'), globals);
const { runCommand } = loadTs(harness('agent_check/intent-check.ts'), globals);
const ao = aoMod.makeAskOwner(T3, { Effect, Schema, runCommand }, { workflow: 'probe' });
const ctx = { run: 'r1', threadId: 'coord-thread', threadSource: 'env' };
const probe = async (gen) => { seenSteps = new Set(); seenAgents = new Set(); return await runEffectSync(Effect.gen(gen)); };
const wrapperRows = () => logRows().filter((r) => r.stage === 'ask-owner');
const resetAll = () => { setSendMode('ok'); asks.length = 0; script.beforeAsk = null; script.timeoutAsks = new Set(); script.answer = () => 'approve'; fs.rmSync(path.join(tmpState, 'agent-ops'), { recursive: true, force: true }); fs.writeFileSync(t3SendLog, ''); };
"""

TAIL = r"""
console.log(JSON.stringify(out));
});
"""


def scenario(name, body):
    return run_harness(name, SETUP + "const out = {};\n" + body + TAIL)


class AskOwner(unittest.TestCase):
    def test_the_notice_goes_first_with_the_title_links_choices_and_the_answer_is_logged(self):
        scenario("ask-first", r"""
resetAll();
let sendsAtAsk = -1;
script.beforeAsk = () => { sendsAtAsk = sends().length; };
script.answer = () => 'merge';
const answer = await probe(function* () {
  return yield* ao.askOwner('approve-x', { title: 'Approve X?', links: [{ label: 'Pull Request', url: 'https://example.test/pr/1' }], choices: [{ value: 'merge', description: 'go on' }, { value: 'hold' }] }, ctx);
});
same(sendsAtAsk, 1, 'the notice was sent before the ask card opened');
same(sends().length, 1, 'one notice');
const sent = sends()[0];
same(sent.args, ['thread', 'send', 'coord-thread', '-'], 't3 arguments (the message goes on stdin)');
for (const want of ['probe', 'r1', 'approve-x', 'Approve X?', 'https://example.test/pr/1', 'merge', 'hold']) if (!sent.stdin.includes(want)) fail(`the notice lacks ${want}: ${sent.stdin}`);
same(asks.length, 1, 'one ask');
same(asks[0].opts.title, 'Approve X?', 'a delivered notice leaves the card title alone');
same(answer._tag, 'Some', 'the answer is what T3.ask returned');
const rows = wrapperRows();
same(rows.map((r) => r.outcome), ['ask-notified', 'ask-answered'], 'rows');
for (const r of rows) { same(r.workflow, 'probe', 'workflow'); same(r.run, 'r1', 'run'); if (typeof r.utc !== 'string' || Number.isNaN(Date.parse(r.utc))) fail('row has no utc'); }
same([rows[0].notified, rows[0].threadId, rows[0].threadIdSource, rows[0].ask], [true, 'coord-thread', 'env', 'approve-x'], 'ask-notified fields');
same([rows[1].choice, typeof rows[1].waitMs], ['merge', 'number'], 'ask-answered fields');
""")

    def test_a_failed_notice_still_opens_the_ask_and_says_so(self):
        scenario("ask-notify-failed", r"""
resetAll();
setSendMode('fail');
await probe(function* () { return yield* ao.askOwner('approve-x', { title: 'Approve X?', choices: [] }, ctx); });
same(asks.length, 1, 'the ask still opened');
if (!asks[0].opts.title.startsWith('NOT NOTIFIED: the notice to the Coordinator thread failed')) fail(`card title: ${asks[0].opts.title}`);
if (!asks[0].opts.title.endsWith('Approve X?')) fail('the original title is kept');
const rows = wrapperRows();
same(rows.map((r) => r.outcome), ['notify-failed', 'ask-notified', 'ask-answered'], 'rows');
same(rows[1].notified, false, 'ask-notified says it was not delivered');
if (!rows[0].outcome.endsWith('-failed')) fail('notify-failed must end in -failed so the watchdog counts it');
""")

    def test_no_thread_id_logs_a_skip_and_marks_the_card(self):
        scenario("ask-no-thread", r"""
resetAll();
await probe(function* () { return yield* ao.askOwner('steward-flag', { title: 'Flag', choices: [] }, { run: 'r2', threadId: '', threadSource: 'none' }); });
same(sends().length, 0, 'nothing sent without a thread id');
same(asks[0].opts.title, 'NOT NOTIFIED: no Coordinator thread id\nFlag', 'card');
same(wrapperRows().map((r) => r.outcome), ['notify-skipped', 'ask-notified', 'ask-answered'], 'rows');
""")

    def test_an_unanswered_ask_logs_a_timeout(self):
        scenario("ask-timeout", r"""
resetAll();
script.timeoutAsks = new Set(['steward-flag']);
const answer = await probe(function* () { return yield* ao.askOwner('steward-flag', { title: 'Flag', choices: [] }, ctx); });
same(answer._tag, 'None', 'T3.ask answered none');
const last = wrapperRows().pop();
same([last.outcome, last.choice], ['ask-answered', 'timeout'], 'logged as a timeout');
""")

    def test_step_names_derive_from_the_ask_name_so_two_asks_in_one_run_never_collide(self):
        scenario("ask-names", r"""
resetAll();
stepNames.length = 0;
await probe(function* () {
  yield* ao.askOwner('repair-stop-gaps-r2', { title: 'a', choices: [] }, ctx);
  yield* ao.askOwner('repair-stop-gaps-r3', { title: 'b', choices: [] }, ctx);
  return 1;
});
const mine = stepNames.filter((n) => /repair-stop/.test(n));
same(mine, ['notify-repair-stop-gaps-r2', 'log-ask-repair-stop-gaps-r2', 'notify-repair-stop-gaps-r3', 'log-ask-repair-stop-gaps-r3'], 'step names');
same(sends().length, 2, 'one notice per ask');
// the journal rejects a name used twice in one run: asking the same name twice must throw, not send a second silent notice
let threw = false;
try { await probe(function* () { yield* ao.askOwner('same', { title: 'a', choices: [] }, ctx); yield* ao.askOwner('same', { title: 'a', choices: [] }, ctx); }); } catch (e) { threw = /used twice/.test(String(e.message)); }
same(threw, true, 'a repeated ask name is refused by the journal');
""")

    def test_every_side_effect_sits_inside_a_journaled_step(self):
        # The stand-in has no replay, so this reads what a replay depends on: every log row is written only while a step is running (the send sits in the same step as its row).
        scenario("ask-in-steps", r"""
resetAll();
const seenInStep = [];
const realAppend = fs.appendFileSync;
fs.appendFileSync = function (file, ...rest) { if (String(file).endsWith('workflows.jsonl')) seenInStep.push(inStep); return realAppend.call(fs, file, ...rest); };
try {
  await probe(function* () { yield* ao.askOwner('a', { title: 't', choices: [] }, ctx); yield* ao.notifyRunEnd(ctx, { outcome: 'completed', summary: 's' }); });
} finally { fs.appendFileSync = realAppend; }
if (seenInStep.length < 3) fail(`expected at least 3 row writes, saw ${seenInStep.length}`);
if (!seenInStep.every(Boolean)) fail(`a row was written outside a journaled step: ${JSON.stringify(seenInStep)}`);
""")

    def test_run_end_notice_goes_once_and_never_changes_the_outcome(self):
        scenario("ask-run-end", r"""
resetAll();
await probe(function* () { yield* ao.notifyRunEnd(ctx, { outcome: 'review-failed', summary: 'two reviewers failed', branch: 'change/x', worktreePath: '/tmp/wt' }); });
same(sends().length, 1, 'one run-end notice');
for (const want of ['probe', 'r1', 'review-failed', 'two reviewers failed', 'change/x', '/tmp/wt']) if (!sends()[0].stdin.includes(want)) fail(`run-end notice lacks ${want}`);
same(wrapperRows().map((r) => r.outcome), ['run-end-notified'], 'rows');
resetAll();
setSendMode('fail');
const res = await probe(function* () { return yield* ao.notifyRunEnd(ctx, { outcome: 'completed', summary: '' }); });
same(res.ok, false, 'a lost notice is reported, not thrown');
same(wrapperRows().map((r) => r.outcome), ['notify-failed'], 'rows after a lost notice');
resetAll();
await probe(function* () { yield* ao.notifyRunEnd({ run: 'r3', threadId: '', threadSource: 'none' }, { outcome: 'completed', summary: '' }); });
same([sends().length, wrapperRows().map((r) => r.outcome)], [0, ['notify-skipped']], 'no thread: skipped, logged');
""")

    def test_thread_id_comes_from_the_payload_then_the_env_then_the_file(self):
        scenario("ask-thread-id", r"""
resetAll();
const file = path.join(tmpState, 'agent-ops', 'coordinator-thread-id');
const clear = () => { delete process.env.AGENT_COORDINATOR_THREAD_ID; fs.rmSync(file, { force: true }); };
clear();
same(aoMod.readThreadId(undefined), { threadId: '', source: 'none' }, 'nothing set');
fs.mkdirSync(path.dirname(file), { recursive: true });
fs.writeFileSync(file, 'file-thread\n');
same(aoMod.readThreadId(undefined), { threadId: 'file-thread', source: 'file' }, 'file');
process.env.AGENT_COORDINATOR_THREAD_ID = 'env-thread';
same(aoMod.readThreadId(undefined), { threadId: 'env-thread', source: 'env' }, 'env beats file');
same(aoMod.readThreadId(' payload-thread '), { threadId: 'payload-thread', source: 'payload' }, 'payload beats env');
same(aoMod.readThreadId('has space'), { threadId: 'env-thread', source: 'env' }, 'a payload id with a space is not an id');
const step = await probe(function* () { return yield* ao.resolveThread(undefined); });
same(step, { ok: true, threadId: 'env-thread', source: 'env' }, 'the journaled step');
clear();
const none = await probe(function* () { return yield* ao.resolveThread(''); });
same(none.ok, false, 'no id: not ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
""")

    def test_the_t3_binary_override_order(self):
        scenario("ask-bin", r"""
const keep = { a: process.env.ASK_OWNER_T3_BIN, b: process.env.T3CODE_CLI_PATH };
process.env.ASK_OWNER_T3_BIN = '/x/ask-owner-t3'; process.env.T3CODE_CLI_PATH = '/x/cli-path';
same(aoMod.t3Bin(), '/x/ask-owner-t3', 'ASK_OWNER_T3_BIN first');
delete process.env.ASK_OWNER_T3_BIN;
same(aoMod.t3Bin(), '/x/cli-path', 'then T3CODE_CLI_PATH');
delete process.env.T3CODE_CLI_PATH;
if (!aoMod.t3Bin().endsWith('/.local/bin/t3')) fail(`default ${aoMod.t3Bin()}`);
process.env.ASK_OWNER_T3_BIN = keep.a;
""")

    def test_the_helper_imports_no_other_harness_file_so_the_deployed_loader_resolves_it(self):
        # ts_loader.js (and T3's own loader) rewrite only imports of ../.local/share/agent-harness/<folder>/<file>.ts; a relative import from a helper would fail there.
        text = ASK_OWNER.read_text(encoding="utf-8")
        imports = re.findall(r"^import .* from \"([^\"]+)\";", text, re.M)
        self.assertTrue(imports, "the helper imports node modules")
        for module in imports:
            self.assertTrue(module.startswith("node:"), f"ask-owner.ts imports {module}: inject it into makeAskOwner instead")
        exports = re.findall(r"^export (\w+)", text, re.M)
        self.assertEqual(sorted(set(exports) - {"function", "interface"}), [], "only `export function` and `export interface`: ts_loader.js rewrites no other export")


class AskBan(unittest.TestCase):
    """Mutation tests on fixture strings: each spelling of a bare ask must be caught, and the wrapper and prose must not be."""

    def test_every_way_to_reach_t3_ask_is_caught(self):
        bad = [
            'const r = yield* ask("x", {});',
            'const r = yield* ask ("x", {});',
            'const r = yield* ask<Answer>("x", {});',
            'const r = yield* T3.ask("x", {});',
            'const r = yield* T3?.ask("x", {});',
            'const r = yield* T3["ask"]("x", {});',
            "const r = yield* T3['ask']('x', {});",
            "const a = T3.ask;",
            "const { workflow, step, ask } = T3;",
            "const { ask: tell } = T3;",
            'import { ask as tell } from "somewhere";',
            "const a = ask;",
            "run(step, ask)",
            "const { agent,\n  ask } = T3;",
            "const x = `${ask('x', {})}`;",
        ]
        for src in bad:
            with self.subTest(src=src):
                self.assertTrue(ask_ban.violations(src), f"not caught: {src}")

    def test_the_wrapper_prose_and_other_words_are_not_flagged(self):
        fine = [
            'const r = yield* askOwner("x", {}, ctx);',
            "const { workflow, step, agent } = T3;",
            '// every ask( goes through the wrapper\nconst a = 1;',
            '/* ask(\n) */ const a = 1;',
            'const p = "every explicit ask (said outright)";',
            "const p = `an ask ( inside a template ${1 + 1}`;",
            "const tasks = 1; const asked = 2; const bask = 3; const ask_ = 4; const $ask = 5;",
            "interface Asks { asks: string[] }",
        ]
        for src in fine:
            with self.subTest(src=src):
                self.assertEqual(ask_ban.violations(src), [], f"wrongly flagged: {src}")

    def test_the_wrapper_file_is_the_only_one_exempt(self):
        self.assertEqual(ask_ban.ALLOWED, {"ask-owner.ts"})
        self.assertTrue(ask_ban.violations(ASK_OWNER.read_text(encoding="utf-8")), "the wrapper itself does read T3.ask, which is why it alone is exempt")

    def test_no_workflow_or_harness_helper_reaches_t3_ask_except_through_the_wrapper(self):
        # the live tree: every callers converted, so a bare `ask` anywhere in dot_t3/workflows or the harness helpers is a failure (CI refuses it)
        self.assertEqual(ask_ban.scan_tree(REPO), {})

    def test_the_scan_names_a_workflow_that_goes_back_to_a_bare_ask(self):
        import shutil
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "dot_t3/workflows").mkdir(parents=True)
            (root / "dot_local/share/agent-harness/workflow_clients").mkdir(parents=True)
            for f in (REPO / "dot_t3/workflows").glob("*.ts"):
                shutil.copy(f, root / "dot_t3/workflows" / f.name)
            shutil.copy(ASK_OWNER, root / "dot_local/share/agent-harness/workflow_clients/ask-owner.ts")
            self.assertEqual(ask_ban.scan_tree(root), {})
            stew = root / "dot_t3/workflows/stewards.ts"
            stew.write_text(stew.read_text(encoding="utf-8").replace("helpers.askOwner(", "ask(", 1), encoding="utf-8")
            found = ask_ban.scan_tree(root)
            self.assertEqual(list(found), ["dot_t3/workflows/stewards.ts"])
            # and a new helper that reads T3.ask is caught too, in a file the scan has never seen
            (root / "dot_local/share/agent-harness/workflow_clients/other.ts").write_text("const a = T3.ask;\n", encoding="utf-8")
            self.assertIn("dot_local/share/agent-harness/workflow_clients/other.ts", ask_ban.scan_tree(root))


if __name__ == "__main__":
    unittest.main()
