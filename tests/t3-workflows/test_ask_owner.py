#!/usr/bin/env python3
"""askOwner: the one way a workflow asks the owner, and the one writer of workflows.jsonl (workflow_clients/ask-owner.ts).

The wrapper runs against the same strict stand-in for the T3 runtime as the t3_workflows tests (harness_lib.py, its PRELUDE), with `t3 thread send` replaced by a recorder
(ASK_OWNER_T3_BIN), so no run ever messages a real thread. Also here: the mutation tests of the static ban on a bare `ask` (ask_ban.py).

    python3 tests/t3-workflows/test_ask_owner.py
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ask_ban  # noqa: E402
from harness_lib import REPO, run_harness  # noqa: E402

ASK_OWNER = REPO / "dot_local/share/agent-harness/workflow_clients/ask-owner.ts"
DECISION_ANSWER = REPO / "dot_local/bin/executable_decision-answer"

# A stand-in for the T3 wait that decision-answer signals. It delivers only to the run and the card it waits on (the WAIT_T3_RUN and WAIT_T3_NAME env values); anything else is kept, as T3 keeps it.
WAIT_T3 = """#!PYTHON
import json, os, sys
args = sys.argv[1:]
with open(os.environ["WAIT_T3_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"argv": args}) + "\\n")
run = args[args.index("--run") + 1]
wait = args[args.index("--wait") + 1]
if run == os.environ["WAIT_T3_RUN"] and wait == os.environ["WAIT_T3_NAME"]:
    print("Delivered.")
else:
    print("Kept until a run waits for it.")
"""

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
// A t3 stand-in that answers per thread id: `rules[id] = stderr line` exits 1 with that line on stderr, an id with no rule exits 0. Every call is logged to its own file.
// `relay` scripts the reply to a `--wait` send: { code, stdout, stderr }; `__NONCE__` in stdout is replaced by the NONCE line of the message on stdin.
const fakeT3 = (rules, relay) => {
  const dir = fs.mkdtempSync(path.join(tmpRoot, 'fake-t3-'));
  const log = path.join(dir, 'calls.jsonl');
  const bin = path.join(dir, 't3');
  fs.writeFileSync(bin, `#!${process.execPath}
const fs = require('fs');
const rules = ${JSON.stringify(rules)};
const relay = ${JSON.stringify(relay || null)};
let inp = '';
process.stdin.on('data', (d) => { inp += d; }).on('end', () => {
  const id = process.argv[4];
  fs.appendFileSync(${JSON.stringify(log)}, JSON.stringify({ id, stdin: inp, argv: process.argv.slice(2) }) + '\\n');
  if (relay && process.argv.includes('--wait')) {
    const nonce = (/^NONCE: (.*)$/m.exec(inp) || [])[1] || '';
    if (relay.stderr) process.stderr.write(relay.stderr);
    process.stdout.write(String(relay.stdout || '').split('__NONCE__').join(nonce));
    process.exit(relay.code || 0);
  }
  if (Object.prototype.hasOwnProperty.call(rules, id)) { process.stderr.write(rules[id] + '\\nsecond line\\n'); process.exit(1); }
  process.exit(0);
});
`, { mode: 0o755 });
  const calls = () => (fs.existsSync(log) ? fs.readFileSync(log, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) : []);
  return { bin, calls };
};
const withT3 = async (rules, fn, relay) => {
  const keep = process.env.ASK_OWNER_T3_BIN;
  const f = fakeT3(rules, relay);
  process.env.ASK_OWNER_T3_BIN = f.bin;
  try { return await fn(f.calls); } finally { process.env.ASK_OWNER_T3_BIN = keep; }
};
const BARE = '73124055-f673-4d34-b32d-76e7b74320f2';
const FULL = 'mcp:' + BARE;
const notFound = (id, sug) => `Thread ${id} was not found. Did you mean \`${sug}\`?`;
const RELAY = 'relay-thread';
const ENV = 'env-dummy';
const stateOps = () => path.join(tmpState, 'agent-ops');
// The relay file (lines given) and the Coordinator thread id file; `null` skips a file.
const setRelay = (lines, coord = 'coord-thread') => {
  fs.mkdirSync(stateOps(), { recursive: true });
  if (lines !== null) fs.writeFileSync(path.join(stateOps(), 'coordinator-relay-thread-id'), lines);
  if (coord !== null) fs.writeFileSync(path.join(stateOps(), 'coordinator-thread-id'), coord + '\n');
};
const GOOD_RELAY = `${RELAY}\n${ENV}\n`;
const relayedReply = { code: 0, stdout: JSON.stringify({ output: { status: 'relayed', error: '', nonce: '__NONCE__' } }) };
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
// 'approve-x' has no row in the mover table, so it counts as an owner gate: the notice is one line that also names gate-park (B2 fold).
if (sent.stdin.trim().includes('\n')) fail(`an owner gate's notice is not one line: ${sent.stdin}`);
if (!sent.stdin.includes("gate-park 'approve-x'")) fail(`an owner gate's notice lacks the gate-park hint: ${sent.stdin}`);
same(asks.length, 1, 'one ask');
same(asks[0].opts.title, 'Approve X?', 'a delivered notice leaves the card title alone');
same(answer._tag, 'Some', 'the answer is what T3.ask returned');
const rows = wrapperRows();
same(rows.map((r) => r.outcome), ['ask-notified', 'ask-answered'], 'rows');
for (const r of rows) { same(r.workflow, 'probe', 'workflow'); same(r.run, 'r1', 'run'); if (typeof r.utc !== 'string' || Number.isNaN(Date.parse(r.utc))) fail('row has no utc'); }
same([rows[0].notified, rows[0].threadId, rows[0].threadIdSource, rows[0].ask], [true, 'coord-thread', 'env', 'approve-x'], 'ask-notified fields');
same([rows[1].choice, typeof rows[1].waitMs], ['merge', 'number'], 'ask-answered fields');
""")

    def test_a_bare_string_choice_prints_as_itself_not_undefined(self):
        scenario("ask-bare-string-choices", r"""
const text = aoMod.askNoticeText('probe', 'r1', 'x', { title: 'T', choices: ['a', 'b'] });
if (!text.includes('Choices: a; b')) fail(`bare string choices: ${text}`);
if (text.includes('undefined')) fail(`the notice prints undefined: ${text}`);
const mixed = aoMod.askNoticeText('probe', 'r1', 'x', { title: 'T', choices: ['a', { value: 'b', description: 'bee' }] });
if (!mixed.includes('Choices: a; b — bee')) fail(`mixed choices: ${mixed}`);
""")

    def test_an_owner_null_or_unknown_gate_notice_is_one_line_and_an_agent_or_card_notice_keeps_the_full_text(self):
        scenario("ask-notice-mover", r"""
const full = { title: 'T', links: [{ label: 'PR', url: 'https://example.test/pr/1' }], choices: ['a', 'b'] };
for (const mover of ['owner', null, 'unknown']) {
  const one = aoMod.askNoticeText('probe', 'r1', 'approve-plan', { ...full, mover });
  if (one.includes('\n')) fail(`mover ${mover}: the notice is not one line: ${one}`);
  for (const want of ['probe', 'r1', 'approve-plan', "gate-park 'approve-plan' --by <you> --recommend"]) if (!one.includes(want)) fail(`mover ${mover}: the notice lacks ${want}: ${one}`);
}
for (const mover of ['agent', 'card']) {
  const kept = aoMod.askNoticeText('probe', 'r1', 'x', { ...full, mover });
  if (kept.split('\n')[1] !== 'T') fail(`mover ${mover}: the title line is missing: ${kept}`);
  if (!kept.includes('Choices: a; b') || !kept.includes('https://example.test/pr/1')) fail(`mover ${mover}: the full notice was cut: ${kept}`);
  if (kept.includes('gate-park')) fail(`mover ${mover}: an agent or card notice names gate-park: ${kept}`);
}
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

    def test_notify_false_sends_no_notice_and_leaves_the_title_alone_and_the_default_still_sends(self):
        scenario("ask-notify-false", r"""
// notify: false: nothing is sent, the title has no prefix, T3.ask never sees `notify`, and the row the watchdog counts as a wait is still written
for (const mode of ['ok', 'fail']) {
  resetAll();
  setSendMode(mode);
  await probe(function* () { return yield* ao.askOwner('decision', { title: 'D?', choices: [], notify: false }, ctx); });
  same(sends().length, 0, `notify:false sends nothing (sends ${mode})`);
  same(asks.map((a) => a.opts.title), ['D?'], 'the title carries no NOT NOTIFIED prefix');
  same('notify' in asks[0].opts, false, 'T3.ask is not given the wrapper-only option');
  const rows = wrapperRows();
  same(rows.map((r) => r.outcome), ['ask-notified', 'ask-answered'], 'no notify-skipped or notify-failed row');
  same([rows[0].ask, rows[0].notified, rows[0].notifyOff], ['decision', false, true], 'ask-notified is written for the watchdog');
}
// no Coordinator thread id and notify:false: still no skip row and no prefix
resetAll();
await probe(function* () { return yield* ao.askOwner('decision', { title: 'D?', choices: [], notify: false }, { run: 'r2', threadId: '', threadSource: 'none' }); });
same([asks[0].opts.title, wrapperRows().map((r) => r.outcome)], ['D?', ['ask-notified', 'ask-answered']], 'no thread id, notify:false');
// the default (omitted, or true) still sends one notice
for (const opts of [{}, { notify: true }]) {
  resetAll();
  await probe(function* () { return yield* ao.askOwner('decision', { title: 'D?', choices: [], ...opts }, ctx); });
  same(sends().length, 1, `a notice is sent by default ${JSON.stringify(opts)}`);
  same('notify' in asks[0].opts, false, 'T3.ask is not given notify');
  same(wrapperRows().map((r) => r.outcome), ['ask-notified', 'ask-answered'], 'rows');
  same(wrapperRows()[0].notified, true, 'notified');
}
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

    def test_a_good_id_is_sent_once_with_no_retry_fields(self):
        scenario("ask-retry-good", r"""
resetAll();
await withT3({}, async (calls) => {
  const res = await aoMod.sendToThread(runCommand, FULL, 'hello');
  same(res, { ok: true, detail: '', route: 'direct' }, 'result');
  same(calls().map((c) => c.id), [FULL], 'sent once, as given');
});
""")

    def test_a_bare_id_that_t3_rejects_with_a_suggestion_is_retried_once_and_the_row_shows_it(self):
        scenario("ask-retry-ok", r"""
resetAll();
await withT3({ [BARE]: notFound(BARE, FULL) }, async (calls) => {
  const res = await aoMod.sendToThread(runCommand, BARE, 'hello');
  same(res, { ok: true, detail: '', route: 'direct', threadIdUsed: FULL, retriedFrom: BARE }, 'result');
  same(calls().map((c) => [c.id, c.stdin]), [[BARE, 'hello'], [FULL, 'hello']], 'the id as given first, then the suggestion, same message');
  // a run-end notice and an ask notice both log the retry
  resetAll();
  await aoMod.sendRunEndNotice(runCommand, 'probe', { run: 'r1', threadId: BARE, threadSource: 'payload' }, { outcome: 'max-rounds', summary: 's' });
  let rows = wrapperRows();
  same(rows.map((r) => r.outcome), ['run-end-notified'], 'run-end rows');
  same([rows[0].threadId, rows[0].threadIdUsed, rows[0].retriedFrom], [BARE, FULL, BARE], 'run-end-notified carries the retry');
  resetAll();
  await probe(function* () { return yield* ao.askOwner('approve-x', { title: 'Approve X?', choices: [] }, { run: 'r1', threadId: BARE, threadSource: 'payload' }); });
  rows = wrapperRows();
  same(rows.map((r) => r.outcome), ['ask-notified', 'ask-answered'], 'ask rows');
  same([rows[0].notified, rows[0].threadIdUsed, rows[0].retriedFrom], [true, FULL, BARE], 'ask-notified carries the retry');
  same(asks[0].opts.title, 'Approve X?', 'the card is not marked NOT NOTIFIED');
});
""")

    def test_a_failing_retry_reports_both_failures_bounded_and_never_retries_twice(self):
        scenario("ask-retry-fails", r"""
resetAll();
await withT3({ [BARE]: notFound(BARE, FULL), [FULL]: 'Thread is archived. Did you mean `mcp:other-thread`? ' + 'x'.repeat(400) }, async (calls) => {
  const res = await aoMod.sendToThread(runCommand, BARE, 'hello');
  same(res.ok, false, 'not ok');
  same([res.threadIdUsed, res.retriedFrom], [FULL, BARE], 'the retry is named');
  if (!res.detail.includes(`Did you mean \`${FULL}\``)) fail(`the first failure lost its suggestion: ${res.detail}`);
  if (!res.detail.includes('retry with') || !res.detail.includes('archived')) fail(`the retry failure is missing: ${res.detail}`);
  if (res.detail.length > 300) fail(`detail is ${res.detail.length} characters`);
  same(calls().map((c) => c.id), [BARE, FULL], 'one retry, no second retry even though the retry also suggested an id');
  resetAll();
  await aoMod.sendRunEndNotice(runCommand, 'probe', { run: 'r1', threadId: BARE, threadSource: 'payload' }, { outcome: 'max-rounds' });
  const rows = wrapperRows();
  same(rows.map((r) => r.outcome), ['notify-failed'], 'rows');
  same([rows[0].threadIdUsed, rows[0].retriedFrom], [FULL, BARE], 'notify-failed carries the retry');
  if (!rows[0].detail.includes(FULL)) fail('the log row keeps the suggestion');
});
""")

    def test_no_suggestion_an_equal_suggestion_or_a_non_thread_like_one_means_no_retry(self):
        scenario("ask-retry-none", r"""
resetAll();
const cases = {
  'no suggestion': `Thread ${BARE} is busy`,
  'the same id': notFound(BARE, BARE),
  'a non-thread-like suggestion': notFound(BARE, 'run the setup wizard'),
  'an empty suggestion': 'Did you mean ``?',
};
for (const [what, line] of Object.entries(cases)) {
  await withT3({ [BARE]: line }, async (calls) => {
    const res = await aoMod.sendToThread(runCommand, BARE, 'hello');
    same([res.ok, res.threadIdUsed, res.retriedFrom], [false, undefined, undefined], `${what}: failed, no retry fields`);
    if (!res.detail.startsWith('t3 exit 1: ')) fail(`${what}: ${res.detail}`);
    same(calls().map((c) => c.id), [BARE], `${what}: sent once`);
  });
}
// a missing binary never throws and never retries
const saved = process.env.ASK_OWNER_T3_BIN;
process.env.ASK_OWNER_T3_BIN = path.join(tmpRoot, 'no-such-t3');
const gone = await aoMod.sendToThread(runCommand, BARE, 'hello');
process.env.ASK_OWNER_T3_BIN = saved;
same([gone.ok, gone.detail], [false, 'could not run t3 (missing binary or timeout)'], 'missing binary');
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


class RelayRoute(unittest.TestCase):
    """The pod's relay: with `agent-ops/coordinator-relay-thread-id` present a notice for the Coordinator goes to the relay thread, and counts as delivered only on a structured `relayed` reply that echoes the nonce."""

    def test_the_relay_send_builds_the_argv_and_the_message_and_a_relayed_reply_is_ok(self):
        scenario("relay-ok", r"""
resetAll();
setRelay(GOOD_RELAY);
const body = 'line one\n----- BODY -----\nline  three  \n';
await withT3({}, async (calls) => {
  const res = await aoMod.sendToThread(runCommand, 'coord-thread', body);
  same(res, { ok: true, detail: '', route: 'relay' }, 'result');
  const c = calls();
  same(c.length, 1, 'one call');
  const schema = path.join(stateOps(), 'relay-reply.schema.json');
  same(c[0].argv, ['thread', 'send', '--wait', '--json', '--output-schema', schema, RELAY, '-'], 'argv');
  const lines = c[0].stdin.split('\n');
  same(lines[0], `RELAY-TO-COORDINATOR env=${ENV} thread=coord-thread`, 'first line');
  if (!/^NONCE: \S+$/.test(lines[1])) fail(`nonce line: ${lines[1]}`);
  if (!lines[2].startsWith('INSTRUCTION: ') || !lines[2].includes('t3_thread_send') || !lines[2].includes('threadId=coord-thread') || !lines[2].includes(`environmentId=${ENV}`)) fail(`instruction: ${lines[2]}`);
  same(lines[3], '----- BODY -----', 'delimiter');
  same(lines.slice(4).join('\n'), body, 'the body is byte for byte, even when it holds the delimiter');
  const parsed = JSON.parse(fs.readFileSync(schema, 'utf8'));
  same([parsed.type, parsed.required, parsed.additionalProperties], ['object', ['status', 'error', 'nonce'], false], 'schema file');
}, relayedReply);
""")

    def test_rows_of_a_relayed_notice_say_route_relay(self):
        scenario("relay-rows", r"""
resetAll();
setRelay(GOOD_RELAY);
await withT3({}, async () => {
  await probe(function* () { return yield* ao.askOwner('approve-x', { title: 'Approve X?', choices: [] }, ctx); });
  let rows = wrapperRows();
  same(rows.map((r) => r.outcome), ['ask-notified', 'ask-answered'], 'ask rows');
  same([rows[0].notified, rows[0].route], [true, 'relay'], 'ask-notified');
  same(asks[0].opts.title, 'Approve X?', 'card untouched');
  resetAll();
  setRelay(GOOD_RELAY);
  await aoMod.sendRunEndNotice(runCommand, 'probe', ctx, { outcome: 'completed', summary: 's' });
  rows = wrapperRows();
  same([rows[0].outcome, rows[0].route], ['run-end-notified', 'relay'], 'run-end row');
}, relayedReply);
""")

    def test_any_other_reply_is_not_ok_is_one_call_and_names_the_route(self):
        scenario("relay-not-ok", r"""
const cases = {
  'status failed with an error': [{ code: 0, stdout: JSON.stringify({ output: { status: 'failed', error: 'Thread not found\nsecond line', nonce: '__NONCE__' } }) }, 'relay reply: Thread not found'],
  'status failed without an error': [{ code: 0, stdout: JSON.stringify({ output: { status: 'failed', error: '', nonce: '__NONCE__' } }) }, 'relay reply: status failed'],
  'a nonce of another notice': [{ code: 0, stdout: JSON.stringify({ output: { status: 'relayed', error: '', nonce: 'someone-else' } }) }, 'relay nonce mismatch'],
  'the reply is not JSON': [{ code: 0, stdout: 'relayed\n' }, 'relay reply not JSON'],
  'no output key': [{ code: 0, stdout: JSON.stringify({ status: 'relayed' }) }, 'relay reply: no output (relay thread missing the standing instruction?)'],
  'output is null': [{ code: 0, stdout: JSON.stringify({ output: null }) }, 'relay reply: no output (relay thread missing the standing instruction?)'],
  'stdout is JSON null': [{ code: 0, stdout: 'null' }, 'relay reply not JSON'],
  'stdout is a JSON array': [{ code: 0, stdout: '[]' }, 'relay reply not JSON'],
  'stdout is a JSON string': [{ code: 0, stdout: JSON.stringify('relayed') }, 'relay reply not JSON'],
  'output is an array': [{ code: 0, stdout: JSON.stringify({ output: [] }) }, 'relay reply not JSON'],
  'an output that is a bare string': [{ code: 0, stdout: JSON.stringify({ output: 'relayed' }) }, 'relay reply not JSON'],
  'empty stdout, exit 0': [{ code: 0, stdout: '' }, 'relay reply empty'],
  'exit 1': [{ code: 1, stdout: '', stderr: 'run failed\nmore' }, 'relay t3 exit 1: run failed'],
  'exit 2 with empty stderr uses the stdout line': [{ code: 2, stdout: 'waiting for an answer\nx', stderr: '' }, 'relay t3 exit 2: waiting for an answer'],
  'exit 2 with nothing': [{ code: 2, stdout: '', stderr: '' }, 'relay t3 exit 2: (no output)'],
};
for (const [what, [reply, detail]] of Object.entries(cases)) {
  resetAll();
  setRelay(GOOD_RELAY);
  await withT3({}, async (calls) => {
    const res = await aoMod.sendToThread(runCommand, 'coord-thread', 'hello');
    same([res.ok, res.route, res.detail], [false, 'relay', detail], what);
    same(calls().length, 1, `${what}: no retry`);
    await aoMod.sendRunEndNotice(runCommand, 'probe', ctx, { outcome: 'completed' });
    const row = wrapperRows().pop();
    same([row.outcome, row.route, row.detail], ['notify-failed', 'relay', detail], `${what}: row`);
  }, reply);
}
// the notice failing leaves the card marked
resetAll();
setRelay(GOOD_RELAY);
await withT3({}, async () => {
  await probe(function* () { return yield* ao.askOwner('approve-x', { title: 'Approve X?', choices: [] }, ctx); });
  if (!asks[0].opts.title.startsWith('NOT NOTIFIED: the notice to the Coordinator thread failed')) fail(`card: ${asks[0].opts.title}`);
  same(wrapperRows().map((r) => [r.outcome, r.route]), [['notify-failed', 'relay'], ['ask-notified', 'relay'], ['ask-answered', undefined]], 'rows');
}, { code: 0, stdout: 'not json' });
""")

    def test_the_detail_is_bounded_and_a_missing_binary_or_a_throwing_runner_still_says_relay(self):
        scenario("relay-detail", r"""
resetAll();
setRelay(GOOD_RELAY);
await withT3({}, async () => {
  const res = await aoMod.sendToThread(runCommand, 'coord-thread', 'hello');
  same(res.detail, 'relay reply: ' + 'e'.repeat(80), 'the error is cut to 80 characters');
}, { code: 0, stdout: JSON.stringify({ output: { status: 'failed', error: 'e'.repeat(500), nonce: '__NONCE__' } }) });
const saved = process.env.ASK_OWNER_T3_BIN;
process.env.ASK_OWNER_T3_BIN = path.join(tmpRoot, 'no-such-t3');
const gone = await aoMod.sendToThread(runCommand, 'coord-thread', 'hello');
process.env.ASK_OWNER_T3_BIN = saved;
same([gone.ok, gone.route, gone.detail], [false, 'relay', 'could not run t3 (missing binary or timeout)'], 'missing binary');
const boom = async () => { throw new Error('runner exploded'); };
const thrown = await aoMod.sendToThread(boom, 'coord-thread', 'hello');
same([thrown.ok, thrown.route, thrown.detail], [false, 'relay', 'runner exploded'], 'a throwing runner');
await aoMod.sendRunEndNotice(boom, 'probe', ctx, { outcome: 'completed' });
same(wrapperRows().pop().route, 'relay', 'the row on the catch path');
""")

    def test_the_timeouts_are_180_seconds_on_the_relay_and_30_on_the_direct_route(self):
        scenario("relay-timeouts", r"""
resetAll();
const seen = [];
const spy = async (bin, args, opts) => {
  seen.push(opts.timeout);
  const nonce = (/^NONCE: (.*)$/m.exec(opts.input || '') || [])[1] || '';
  return { code: 0, stdout: JSON.stringify({ output: { status: 'relayed', error: '', nonce } }), stderr: '' };
};
setRelay(GOOD_RELAY);
same((await aoMod.sendToThread(spy, 'coord-thread', 'hi')).route, 'relay', 'relay route');
setRelay(null, 'coord-thread');
fs.rmSync(path.join(stateOps(), 'coordinator-relay-thread-id'));
same((await aoMod.sendToThread(spy, 'coord-thread', 'hi')).route, 'direct', 'direct route');
same(seen, [180000, 30000], 'timeouts');
""")

    def test_without_a_valid_relay_file_or_for_another_target_the_send_is_direct(self):
        scenario("relay-direct", r"""
const bad = {
  'no relay file': null,
  'one line': 'relay-thread\n',
  'three lines': 'relay-thread\nenv-dummy\nextra\n',
  'a blank second line': 'relay-thread\n\n',
  'an empty file': '',
  'a bad shape': 'relay thread\nenv-dummy\n',
};
for (const [what, lines] of Object.entries(bad)) {
  resetAll();
  setRelay(lines);
  await withT3({}, async (calls) => {
    const res = await aoMod.sendToThread(runCommand, 'coord-thread', 'hello');
    same([res.ok, res.route], [true, 'direct'], what);
    same(calls().map((c) => c.argv), [['thread', 'send', 'coord-thread', '-']], `${what}: argv`);
  });
}
// a valid relay, but the target is not the Coordinator's thread
resetAll();
setRelay(GOOD_RELAY);
await withT3({}, async (calls) => {
  const res = await aoMod.sendToThread(runCommand, 'lead-thread', 'hello');
  same([res.ok, res.route], [true, 'direct'], 'another target');
  same(calls().map((c) => c.argv), [['thread', 'send', 'lead-thread', '-']], 'another target argv');
});
// the Coordinator id file missing, or only "mcp:"
for (const [what, coord] of Object.entries({ 'no coordinator file': null, 'mcp: only': 'mcp:' })) {
  resetAll();
  setRelay(GOOD_RELAY, coord);
  const target = coord === null ? 'coord-thread' : 'mcp:';
  await withT3({}, async (calls) => {
    const res = await aoMod.sendToThread(runCommand, target, 'hello');
    same(res.route, 'direct', what);
  });
}
""")

    def test_a_bare_id_and_its_mcp_form_both_match_the_coordinator_file(self):
        scenario("relay-mcp-forms", r"""
for (const [fileId, target] of [['mcp:' + BARE, BARE], [BARE, 'mcp:' + BARE], ['mcp:' + BARE, 'mcp:' + BARE]]) {
  resetAll();
  setRelay(GOOD_RELAY, fileId);
  await withT3({}, async (calls) => {
    const res = await aoMod.sendToThread(runCommand, target, 'hello');
    same([res.ok, res.route], [true, 'relay'], `${fileId} vs ${target}`);
    same(calls()[0].stdin.split('\n')[0], `RELAY-TO-COORDINATOR env=${ENV} thread=${fileId}`, 'thread= carries the id as the coordinator file holds it');
  }, relayedReply);
}
""")

    def test_direct_rows_carry_route_direct(self):
        scenario("direct-rows", r"""
resetAll();
await probe(function* () { return yield* ao.askOwner('approve-x', { title: 'Approve X?', choices: [] }, ctx); });
same(wrapperRows()[0].route, 'direct', 'ask-notified');
resetAll();
setSendMode('fail');
await aoMod.sendRunEndNotice(runCommand, 'probe', ctx, { outcome: 'completed' });
same(wrapperRows()[0].route, 'direct', 'notify-failed');
""")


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

    def test_a_regex_literal_with_a_backtick_does_not_blind_the_scan(self):
        # the old strip() opened a template at the backtick inside the regex and read the rest of the file as prose
        self.assertTrue(ask_ban.violations('const re = /`/;\nconst r = yield* T3.ask("x", {});\n'), "a planted T3.ask after a regex literal was missed")
        self.assertTrue(ask_ban.violations('const a = b / c;\nconst r = yield* T3.ask("x", {});\n'), "a division was read as a regex literal")
        self.assertEqual(ask_ban.violations("const re = /[/`]+/g;\nconst p = 1;\n"), [])

    def test_a_planted_t3_ask_at_the_end_of_stewards_fails_the_tree_scan(self):
        import shutil
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "dot_t3/workflows").mkdir(parents=True)
            (root / "dot_local/share/agent-harness/workflow_clients").mkdir(parents=True)
            for f in (REPO / "dot_t3/workflows").glob("*.ts"):
                shutil.copy(f, root / "dot_t3/workflows" / f.name)
            shutil.copy(ASK_OWNER, root / "dot_local/share/agent-harness/workflow_clients/ask-owner.ts")
            stew = root / "dot_t3/workflows/stewards.ts"
            # a backtick in a regex near the top, then a raw T3.ask at the very end: the old scan missed it
            stew.write_text("const re = /`/;\n" + stew.read_text(encoding="utf-8") + "\nexport const raw = () => T3.ask(\"x\", {});\n", encoding="utf-8")
            self.assertEqual(list(ask_ban.scan_tree(root)), ["dot_t3/workflows/stewards.ts"])


# ---- gate movers (step 1): who answers each gate, the ask row, the title, the missing table, and the ban over both roots ----

GATE_MOVERS_REL = "dot_local/share/agent-harness/workflow_clients/gate-movers.json"
CASES = REPO / "tests/t3-workflows/gate_mover_cases.json"


def _scratch_violations(edits, table_extra=None):
    """Copy the two scanned roots to a scratch tree, apply (relpath, old, new) edits, and return scan_movers' violations."""
    import json
    import shutil
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="gate-movers-scratch-"))
    try:
        for rel in ("dot_t3/workflows", "dot_local/share/agent-harness"):
            shutil.copytree(REPO / rel, tmp / rel)
        for rel, old, new in edits:
            f = tmp / rel
            text = f.read_text(encoding="utf-8")
            assert text.count(old) == 1, f"{rel}: {old!r} must occur once"
            f.write_text(text.replace(old, new), encoding="utf-8")
        if table_extra is not None:
            t = tmp / GATE_MOVERS_REL
            data = json.loads(t.read_text(encoding="utf-8"))
            data["gates"].update(table_extra)
            t.write_text(json.dumps(data), encoding="utf-8")
        return ask_ban.scan_movers(tmp)["violations"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class GateMovers(unittest.TestCase):
    def test_every_askowner_name_in_the_tree_has_exactly_one_mover_entry(self):
        r = ask_ban.scan_movers(REPO)
        self.assertEqual(r["violations"], [])
        # both roots are scanned: the workflows and the workflow clients
        self.assertIn("dot_t3/workflows/change.ts", r["scanned"])
        self.assertIn("dot_local/share/agent-harness/workflow_clients/plane-item.ts", r["scanned"])

    def test_the_suffix_of_a_change_ts_name_is_read_from_its_const_and_no_f_form_reaches_an_ask(self):
        src = (REPO / "dot_t3/workflows/change.ts").read_text(encoding="utf-8")
        lines = src.split("\n")
        # plan-blockers${sfx} at change.ts:2165 reads the nearest `const sfx` above it (1961), not the -f one at 2723
        line = next(i + 1 for i, t in enumerate(lines) if "`plan-blockers${sfx}`" in t)
        self.assertEqual(ask_ban.expand_name("plan-blockers${sfx}", src, line), ["plan-blockers", "plan-blockers-o1"])
        names = [n for t, ln in ask_ban.ask_sites(src) for n in ask_ban.expand_name(t, src, ln)]
        self.assertFalse([n for n in names if re.search(r"-f\d", n)], names)

    def test_a_new_gate_name_with_no_entry_fails_the_scan(self):
        out = _scratch_violations([("dot_t3/workflows/decision.ts", 'askOwner("decision"', 'askOwner("unlisted-gate"')])
        self.assertTrue(any("'unlisted-gate': no exact entry" in v for v in out), out)

    def test_an_extra_suffix_on_a_known_gate_fails_the_scan(self):
        out = _scratch_violations([("dot_t3/workflows/decision.ts", 'askOwner("decision"', 'askOwner("approve-plan-extra"')])
        self.assertTrue(any("'approve-plan-extra': no exact entry" in v for v in out), out)

    def test_a_name_that_cannot_be_read_fails_the_scan(self):
        out = _scratch_violations([("dot_t3/workflows/decision.ts", 'askOwner("decision"', "askOwner(gateName()")])
        self.assertTrue(any("neither a string nor a template literal" in v for v in out), out)

    def test_a_key_with_no_call_site_fails_the_scan(self):
        out = _scratch_violations([], table_extra={"ghost-gate": {"suffix": "", "mover": "owner", "pageBacked": False}})
        self.assertEqual(out, [f"{GATE_MOVERS_REL}: stale key 'ghost-gate' has no askOwner call"])

    def test_an_ask_in_a_workflow_client_fails_the_scan_too(self):
        import shutil
        import tempfile

        tmp = Path(tempfile.mkdtemp(prefix="gate-movers-client-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        for rel in ("dot_t3/workflows", "dot_local/share/agent-harness"):
            shutil.copytree(REPO / rel, tmp / rel)
        with (tmp / "dot_local/share/agent-harness/workflow_clients/plane-item.ts").open("a", encoding="utf-8") as fh:
            fh.write('\nexport function zz() { return askOwner("unlisted-helper", {}, {}); }\n')
        out = ask_ban.scan_movers(tmp)["violations"]
        self.assertTrue(any("workflow_clients/plane-item.ts" in v and "'unlisted-helper': no exact entry" in v for v in out), out)

    def test_a_raw_t3_ask_in_a_workflow_client_is_still_banned(self):
        import shutil
        import tempfile

        tmp = Path(tempfile.mkdtemp(prefix="gate-movers-raw-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        for rel in ("dot_t3/workflows", "dot_local/share/agent-harness"):
            shutil.copytree(REPO / rel, tmp / rel)
        with (tmp / "dot_local/share/agent-harness/workflow_clients/plane-item.ts").open("a", encoding="utf-8") as fh:
            fh.write('\nexport const raw = () => T3.ask("x", {});\n')
        self.assertIn("dot_local/share/agent-harness/workflow_clients/plane-item.ts", ask_ban.scan_tree(tmp))

    def test_the_shared_cases_give_the_same_mover_in_python(self):
        import importlib.machinery
        import importlib.util
        import json

        loader = importlib.machinery.SourceFileLoader("open_items_gate_mover", str(REPO / "dot_local/bin/executable_open-items"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        table = json.loads((REPO / GATE_MOVERS_REL).read_text(encoding="utf-8"))["gates"]
        for c in json.loads(CASES.read_text(encoding="utf-8"))["cases"]:
            want = None if c["key"] is None else {"key": c["key"], "mover": c["mover"], "pageBacked": c["pageBacked"]}
            self.assertEqual(mod.gate_mover(c["name"], table), want, c["name"])

    def test_the_shared_cases_give_the_same_mover_in_typescript(self):
        scenario("gate-movers-cases", r"""
const table = aoMod.loadGateMovers(harness('workflow_clients/gate-movers.json'));
same(table !== null, true, 'the table loads');
const cases = JSON.parse(fs.readFileSync(path.join(repoRoot, 'tests/t3-workflows/gate_mover_cases.json'), 'utf8')).cases;
for (const c of cases) {
  const got = aoMod.gateMover(c.name, table);
  const want = c.key === null ? null : { key: c.key, mover: c.mover, pageBacked: c.pageBacked };
  same(got, want, 'mover of ' + c.name);
}
""")

    def test_the_ask_row_names_the_mover_and_link_count_and_an_agent_gate_says_so_on_its_card(self):
        scenario("gate-mover-row", r"""
resetAll();
process.env.GATE_MOVERS_PATH = harness('workflow_clients/gate-movers.json');
await probe(function* () { return yield* ao.askOwner('repair-stop-gaps-r3', { title: 'Repair stop', links: [{ label: 'PR', url: 'https://example.test/pr/9' }] }, ctx); });
same(asks[0].opts.title, 'Agent gate, not yours: Repair stop', 'an agent gate is titled as not the owner\'s');
await probe(function* () { return yield* ao.askOwner('approve-merge', { title: 'Merge?' }, ctx); });
same(asks[1].opts.title, 'Merge?', 'an owner gate keeps its title');
const rows = wrapperRows().filter((r) => r.outcome === 'ask-notified');
same(rows.map((r) => [r.ask, r.mover, r.linkCount]), [['repair-stop-gaps-r3', 'agent', 1], ['approve-merge', 'owner', 0]], 'mover and linkCount on the rows');
delete process.env.GATE_MOVERS_PATH;
""")

    def test_a_missing_table_still_opens_the_ask_with_a_visible_row_and_no_mover(self):
        scenario("gate-movers-missing", r"""
resetAll();
const missing = path.join(tmpState, 'no-such-gate-movers.json');
process.env.GATE_MOVERS_PATH = missing;
await probe(function* () { return yield* ao.askOwner('approve-merge', { title: 'Merge?' }, ctx); });
same(asks.length, 1, 'the ask still opens');
same(asks[0].opts.title, 'Merge?', 'no title prefix without a mover');
const movers = wrapperRows().filter((r) => r.outcome === 'gate-movers-missing');
same(movers.map((r) => [r.ask, r.reason, r.path]), [['approve-merge', 'missing', missing]], 'one visible row names the missing table');
same(wrapperRows().find((r) => r.outcome === 'ask-notified').mover, null, 'the ask row has mover null');
delete process.env.GATE_MOVERS_PATH;
""")

    def test_an_unknown_ask_name_writes_a_null_mover_and_gets_no_prefix(self):
        scenario("gate-mover-unknown", r"""
resetAll();
process.env.GATE_MOVERS_PATH = harness('workflow_clients/gate-movers.json');
await probe(function* () { return yield* ao.askOwner('unknown-ask', { title: 'Mystery' }, ctx); });
same(asks[0].opts.title, 'Mystery', 'an unknown gate gets no title prefix');
same(wrapperRows().filter((r) => r.outcome === 'ask-notified').map((r) => [r.ask, r.mover]), [['unknown-ask', null]], 'the row has a null mover');
delete process.env.GATE_MOVERS_PATH;
""")

    def test_a_malformed_table_still_opens_the_ask_with_a_malformed_row_and_no_mover(self):
        scenario("gate-movers-malformed", r"""
resetAll();
const broken = path.join(tmpState, 'broken-gate-movers.json');
fs.writeFileSync(broken, '{not json');
process.env.GATE_MOVERS_PATH = broken;
await probe(function* () { return yield* ao.askOwner('approve-merge', { title: 'Merge?' }, ctx); });
same(asks.length, 1, 'the ask still opens');
same(asks[0].opts.title, 'Merge?', 'no title prefix without a mover');
const movers = wrapperRows().filter((r) => r.outcome === 'gate-movers-missing');
same(movers.map((r) => [r.ask, r.reason, r.path]), [['approve-merge', 'malformed', broken]], 'one row says the table is malformed');
same(wrapperRows().find((r) => r.outcome === 'ask-notified').mover, null, 'the ask row has mover null');
delete process.env.GATE_MOVERS_PATH;
""")

    def test_a_table_with_a_bad_suffix_regex_is_malformed_and_never_throws_in_gate_mover(self):
        scenario("gate-movers-bad-regex", r"""
resetAll();
const badRegex = path.join(tmpState, 'bad-regex-gate-movers.json');
fs.writeFileSync(badRegex, JSON.stringify({ gates: { 'approve-merge': { suffix: '(', mover: 'owner', pageBacked: true } } }));
process.env.GATE_MOVERS_PATH = badRegex;
await probe(function* () { return yield* ao.askOwner('approve-merge', { title: 'Merge?' }, ctx); });
same(asks.length, 1, 'the ask still opens');
const movers = wrapperRows().filter((r) => r.outcome === 'gate-movers-missing');
same(movers.map((r) => [r.ask, r.reason]), [['approve-merge', 'malformed']], 'a bad suffix is a malformed table, not a throw');
same(wrapperRows().find((r) => r.outcome === 'ask-notified').mover, null, 'the ask row has mover null');
delete process.env.GATE_MOVERS_PATH;
""")

    def test_every_name_the_tree_can_give_has_a_shared_case(self):
        import json

        cases = {c["name"] for c in json.loads(CASES.read_text(encoding="utf-8"))["cases"]}
        names: set[str] = set()
        for f in ask_ban.scanned_files(REPO):
            src = f.read_text(encoding="utf-8")
            for tmpl, line in ask_ban.ask_sites(src):
                names.update(ask_ban.expand_name(tmpl, src, line))
        self.assertEqual(sorted(names - cases), [], "a name the tree can give has no case in gate_mover_cases.json")

    def test_an_old_notify_journal_without_a_mover_replays_with_no_prefix(self):
        scenario("gate-movers-replay", r"""
resetAll();
script.replayJournal = { 'notify-approve-merge': { notified: true, startedAtMs: 1, reason: '' } };
await probe(function* () { return yield* ao.askOwner('approve-merge', { title: 'Merge?' }, ctx); });
same(asks[0].opts.title, 'Merge?', 'a journal from before the mover field gets no title prefix');
script.replayJournal = null;
""")



# The standing-delegation tests: the fake ledger records each call; LEDGER_OUT / LEDGER_CODE are its text and exit code (read at each spawn, so a test can change them between calls).
DELEGATE_SETUP = r"""
resetAll();
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
const fakeLedger = () => {
  const dir = fs.mkdtempSync(path.join(tmpRoot, 'fake-ledger-'));
  const bin = path.join(dir, 'ledger');
  const log = path.join(dir, 'calls.txt');
  fs.writeFileSync(bin, '#!/bin/sh\necho "$@" >> "' + log + '"\nprintf "%s" "$LEDGER_OUT"\nexit "${LEDGER_CODE:-0}"\n', { mode: 0o755 });
  return { bin, calls: () => (fs.existsSync(log) ? fs.readFileSync(log, 'utf8').trim().split('\n').filter(Boolean) : []) };
};
const L = fakeLedger();
process.env.LEDGER_BIN = L.bin;
process.env.LEDGER_OUT = '[active]';
process.env.LEDGER_CODE = '0';
const setSwitch = (v) => { script.store.clear(); if (v !== undefined) script.store.set('standing-delegation', v); };
const ownerOpts = { title: 'Approve plan?', links: [{ label: 'Plan', url: 'https://example.test/plan' }], choices: [{ value: 'approve', description: 'go' }, { value: 'revise', requireReason: true }, { value: 'stop' }] };
const delegate = (over) => ({ clean: true, grant: '56', escalated: false, inputs: { plan: 'p.md' }, ...over });
const esc = { flag: false };
const ctxE = { ...ctx, t3RunId: 'T1', delegation: { grant: '56', isEscalated: () => esc.flag, markEscalated: () => { esc.flag = true; } } };
const answered = () => wrapperRows().filter((r) => r.outcome === 'ask-answered');
"""


class DelegatedAsk(unittest.TestCase):
    def test_switch_off_absent_or_any_other_value_opens_the_owner_card_unchanged_with_no_ledger_call(self):
        scenario("delegate-switch-off", DELEGATE_SETUP + r"""
for (const v of [undefined, 'off', 'ON', 'on ']) {
  asks.length = 0; setSendMode('ok'); L.calls(); setSwitch(v);
  script.answer = () => ({ choice: 'approve', reason: '' });
  await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts, delegate: delegate() }, ctx); });
  same(asks.map((a) => a.name), ['approve-plan'], 'switch ' + v + ': only the owner card opens');
  same(asks[0].opts.title, ownerOpts.title, 'switch ' + v + ': the title is unchanged');
  same(L.calls(), [], 'switch ' + v + ': no ledger call');
  const row = answered().pop();
  same([row.answeredBy, row.delegated, row.fallthrough], ['owner', false, 'switch off'], 'switch ' + v + ': the row says why');
}
""")

    def test_unclean_runs_and_any_false_fact_fall_through_before_the_ledger_is_read(self):
        scenario("delegate-facts", DELEGATE_SETUP + r"""
setSwitch('on');
const cases = [[{ clean: false }, 'unclean'], [{ grant: '' }, 'no grant'], [{ grant: 'abc' }, 'no grant'], [{ escalated: true }, 'escalated']];
for (const [over, want] of cases) {
  asks.length = 0; L.calls();
  await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts, delegate: delegate(over) }, ctxE); });
  same(asks.map((a) => a.name), ['approve-plan'], want + ': the owner card only');
  same(answered().pop().fallthrough, want, want + ': the row says why');
  same(L.calls(), [], want + ': no ledger call');
}
await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts, delegate: delegate() }, { ...ctx, delegation: { grant: '56', isEscalated: () => true, markEscalated: () => {} } }); });
same(answered().pop().fallthrough, 'escalated', 'a run already escalated stays with Michael');
""")

    def test_a_judge_go_on_a_clean_granted_card_answers_it_and_the_row_says_judge(self):
        scenario("delegate-go", DELEGATE_SETUP + r"""
setSwitch('on'); esc.flag = false;
script.answer = (n) => (n === 'delegated-approve-plan' ? { choice: 'approve', reason: 'Matches grant 56: the plan is in scope.' } : { choice: 'approve', reason: '' });
const answer = await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts, delegate: delegate() }, ctxE); });
same(asks.map((a) => a.name), ['delegated-approve-plan'], 'the delegated card only');
same(answer._tag === 'Some' ? answer.value.choice : '', 'approve', 'the judge answer is the answer');
same(L.calls(), ['show grant 56', 'show grant 56'], 'the grant is read before the card and again after the answer');
const sent = sends();
same(sent.length, 1, 'one notice, to the Coordinator thread');
same(sent[0].args, ['thread', 'send', 'coord-thread', '-'], 'the notice goes to the Coordinator');
if (!sent[0].stdin.includes('Delegated card `delegated-approve-plan` under grant 56, T3 run T1')) fail('the notice lacks the delegated text: ' + sent[0].stdin);
const card = asks[0].opts;
same(card.title.split('\n')[0], 'Delegated under grant 56: read the grant words with `ledger show grant 56`', 'first line of the card');
same(card.links, ownerOpts.links, 'the owner card links are kept');
same(card.choices.map((c) => c.value), ['approve', 'revise', 'escalate'], 'stop is dropped and escalate added');
same(card.choices.every((c) => c.requireReason === true), true, 'every choice needs a reason');
same([card.data.grant, card.data.gate, card.data.inputs.plan], ['56', 'approve-plan', 'p.md'], 'the card data names the grant, the gate and the inputs');
same(card.timeout, undefined, 'the delegated card has no timer of its own: a silent judge waits as an owner card waits (ask 1551)');
const notified = wrapperRows().filter((r) => r.outcome === 'ask-notified' && r.ask === 'delegated-approve-plan');
same(notified.length, 1, 'the delegated card writes one ask-notified row, so the watchdog counts the wait');
same([notified[0].notified, notified[0].threadId], [true, 'coord-thread'], 'the row says the notice was delivered to the Coordinator thread');
same(esc.flag, false, 'a judge go does not escalate the run');
const row = answered().pop();
same([row.ask, row.answeredBy, row.fallthrough, row.delegated, row.grant, row.t3RunId], ['delegated-approve-plan', 'judge', null, true, '56', 'T1'], 'the row');
same(row.reason, 'Matches grant 56: the plan is in scope.', 'the reason is on the row');
""")

    def test_a_roster_passes_only_when_every_rostered_reviewer_has_one_passing_review(self):
        scenario("roster-passed", DELEGATE_SETUP + r"""
const ok = (n) => ({ name: n, verdict: 'pass' });
const rp = aoMod.rosterPassed;
same(rp(['opus', 'neon'], [ok('opus'), ok('neon')]), true, 'both rostered reviewers passed');
same(rp(['opus'], [ok('opus')]), true, 'a roster of one is one review, not a count of two');
same(rp(['opus', 'neon'], [ok('opus')]), false, 'one passing review does not stand for the pair');
same(rp(['opus', 'neon'], [ok('opus'), { name: 'neon', verdict: 'fail' }]), false, 'a failing review');
same(rp(['opus', 'neon'], [ok('opus'), ok('opus')]), false, 'the same reviewer twice is not two reviewers');
same(rp(['opus'], [ok('opus'), { name: 'astra', verdict: 'fail' }]), false, 'an unrostered review that failed still blocks');
same(rp(['opus'], [ok('opus'), ok('astra')]), false, 'an extra passing review that is not on the roster');
same(rp(['opus', 'neon'], [ok('opus'), ok('astra')]), false, 'a pass from someone off the roster does not stand for a rostered reviewer');
same(rp(['opus', 'opus'], [ok('opus'), ok('opus')]), false, 'a duplicate name on the roster');
same(rp(['opus', ' opus'], [ok('opus'), ok('opus')]), false, 'a duplicate name on the roster after trimming');
same(rp(['opus', 'neon'], [ok('opus'), { ...ok('neon'), failed: true }]), false, 'a pass flagged failed');
same(rp(['opus', 'neon'], [ok('opus'), { ...ok('neon'), invalidDeferral: true }]), false, 'a pass flagged invalidDeferral');
same(rp(['opus', 'neon'], [ok('opus'), { ...ok('neon'), failed: false, invalidDeferral: false }]), true, 'explicit false flags are fine');
same(rp([], [ok('opus')]), false, 'an empty roster');
same(rp(undefined, [ok('opus')]), false, 'no roster');
same(rp(['opus'], []), false, 'no reviews');
same(rp(['opus', 'neon', 'astra'], [ok('opus'), ok('neon')]), false, 'a third rostered reviewer with no review');
""")

    def test_a_card_of_a_run_with_no_t3_run_id_goes_to_the_owner_with_no_notice_and_no_ledger_read(self):
        scenario("delegate-no-run-id", DELEGATE_SETUP + r"""
setSwitch('on'); esc.flag = false;
await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts, delegate: delegate() }, { ...ctx, delegation: { grant: '56', isEscalated: () => false, markEscalated: () => {} } }); });
same(asks.map((a) => a.name), ['approve-plan'], 'the owner card only');
same(answered().pop().fallthrough, 'no T3 run id', 'the row says why');
same(L.calls(), [], 'no ledger call');
same(sends().filter((s) => s.stdin.includes('Delegated card')).length, 0, 'no delegated notice: a judge could not answer it');
""")

    def test_the_notice_the_judge_reads_names_the_card_and_run_that_decision_answer_signals(self):
        out = scenario("delegate-notice-to-answer", DELEGATE_SETUP + r"""
setSwitch('on'); esc.flag = false;
script.answer = () => ({ choice: 'approve', reason: 'stands in for the judge' });
await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts, delegate: delegate() }, ctxE); });
out.notice = sends().map((s) => s.stdin).find((t) => t.includes('Delegated card'));
out.waitName = asks[0].name;
out.runId = ctxE.t3RunId;
""")
        notice = out["notice"]
        run = re.search(r"--run (\S+)", notice).group(1)
        wait = re.search(r"--wait ([^\s`]+)", notice).group(1)
        ident = re.search(r"--id ([^\s`]+)", notice).group(1)
        self.assertEqual((run, wait), (out["runId"], out["waitName"]), notice)
        self.assertEqual(ident, f"ans-{run}-{wait}", "the notice gives the answer id the card needs: one per card")
        tmp = Path(tempfile.mkdtemp(prefix="notice-answer-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        fake = tmp / "t3"
        fake.write_text(WAIT_T3.replace("PYTHON", sys.executable), encoding="utf-8")
        fake.chmod(0o755)
        env = {**os.environ, "DECISION_T3_BIN": str(fake), "DECISION_CLI_LOG": str(tmp / "decision-cli.jsonl"), "XDG_STATE_HOME": str(tmp / "state"),
               "WAIT_T3_LOG": str(tmp / "t3-calls.jsonl"), "WAIT_T3_RUN": out["runId"], "WAIT_T3_NAME": out["waitName"]}

        def judge_answers(to_run, to_wait, to_id, reason):
            # The judge's command, as the notice gives it: the reason on stdin.
            return subprocess.run([sys.executable, str(DECISION_ANSWER), "send", "--run", to_run, "--wait", to_wait, "--id", to_id, "--choice", "approve", "--reason-stdin"],
                                  input=reason + "\n", capture_output=True, text=True, env=env, timeout=120)

        reason = "Judge under grant 56: the plan is in scope."
        done = judge_answers(run, wait, ident, reason)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "Delivered."), done.stderr)
        sent = [json.loads(line)["argv"] for line in (tmp / "t3-calls.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sent[-1][:7], ["workflow", "signal", "--run", "T1", "--wait", "delegated-approve-plan", "--id"], sent)
        self.assertEqual(json.loads(sent[-1][-1]), {"choice": "approve", "reason": reason})
        # The owner's card has the bare gate name. A judge aimed at that name is kept, not delivered to the owner's card.
        kept = judge_answers(run, "approve-plan", ident, reason)
        self.assertEqual((kept.returncode, kept.stdout.strip()), (3, "Kept until a run waits for it."), kept.stderr)

    def test_a_judge_escalate_or_a_bad_answer_falls_through_to_the_owner_card_and_escalates_the_run(self):
        scenario("delegate-fallthrough", DELEGATE_SETUP + r"""
setSwitch('on');
const bad = [[{ choice: 'escalate', reason: 'judge error: timeout' }, 'judge escalate'], [{ choice: 'approve', reason: '  ' }, 'empty reason'], [{ choice: 'stop', reason: 'no' }, 'choice not allowed']];
for (const [judge, want] of bad) {
  asks.length = 0; esc.flag = false;
  script.answer = (n) => (n === 'delegated-approve-plan' ? judge : { choice: 'approve', reason: '' });
  const answer = await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts, delegate: delegate() }, ctxE); });
  same(asks.map((a) => a.name), ['delegated-approve-plan', 'approve-plan'], want + ': the owner card opens after the delegated one');
  same(answer._tag, 'Some', want + ': Michael answers the owner card');
  const rows = answered().slice(-2);
  same(rows.map((r) => [r.ask, r.answeredBy, r.fallthrough, r.delegated]), [['delegated-approve-plan', 'judge-rejected', want, true], ['approve-plan', 'owner', want, false]], want + ': two rows');
  same(esc.flag, true, want + ': the run is escalated');
}
""")

    def test_a_revoked_or_unknown_grant_or_a_missing_ledger_falls_through_before_the_card(self):
        scenario("delegate-grant", DELEGATE_SETUP + r"""
setSwitch('on');
const cases = [['[revoked]', '0', 'grant revoked'], ['', '1', 'grant unknown']];
for (const [out, code, want] of cases) {
  asks.length = 0; esc.flag = false; process.env.LEDGER_OUT = out; process.env.LEDGER_CODE = code;
  await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts, delegate: delegate() }, ctxE); });
  same(asks.map((a) => a.name), ['approve-plan'], want + ': the owner card only');
  same(answered().pop().fallthrough, want, want);
}
process.env.LEDGER_OUT = '[active]'; process.env.LEDGER_CODE = '0';
const keepBin = process.env.LEDGER_BIN; process.env.LEDGER_BIN = '/nonexistent/ledger-for-test';
asks.length = 0; esc.flag = false;
await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts, delegate: delegate() }, ctxE); });
same(answered().pop().fallthrough, 'grant unavailable', 'a missing ledger binary');
same(asks.map((a) => a.name), ['approve-plan'], 'a missing ledger binary: the owner card only');
process.env.LEDGER_BIN = keepBin;
""")

    def test_no_coordinator_thread_or_a_silent_judge_keeps_the_card_with_michael(self):
        scenario("delegate-notice-silent", DELEGATE_SETUP + r"""
setSwitch('on');
delete process.env.AGENT_COORDINATOR_THREAD_ID;
asks.length = 0;
await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts, delegate: delegate() }, ctxE); });
same(asks.map((a) => a.name), ['approve-plan'], 'no Coordinator id: the owner card only');
same(answered().pop().fallthrough, 'notice failed', 'no Coordinator id: notice failed');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
asks.length = 0; esc.flag = false;
script.timeoutAsks = new Set(['delegated-approve-plan']);
const silent = await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts, delegate: delegate() }, ctxE); });
script.timeoutAsks = new Set();
same(asks.map((a) => a.name), ['delegated-approve-plan', 'approve-plan'], 'a card that a caller gave a timeout, and the judge let it run out: the owner card follows');
same(silent._tag, 'Some', 'the owner answers after the delegated card timed out');
// A notice that did not go opens no delegated card, so it writes no wait row (nothing would close it); the owner card follows.
asks.length = 0; esc.flag = false;
const waitRows = () => wrapperRows().filter((r) => r.outcome === 'ask-notified' && r.ask === 'delegated-approve-plan').length;
const waitBefore = waitRows();
setSendMode('fail');
await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts, delegate: delegate() }, ctxE); });
setSendMode('ok');
same(asks.map((a) => a.name), ['approve-plan'], 'a failed notice: the owner card only');
same(waitRows(), waitBefore, 'a failed notice writes no wait row for the delegated card');
""")

    def test_the_switch_turned_off_or_the_grant_revoked_while_the_card_is_open_falls_through(self):
        scenario("delegate-recheck", DELEGATE_SETUP + r"""
setSwitch('on');
script.answer = (n) => (n === 'delegated-approve-plan' ? { choice: 'approve', reason: 'ok' } : { choice: 'approve', reason: '' });
script.beforeAsk = (n) => { if (n === 'delegated-approve-plan') script.store.set('standing-delegation', 'off'); };
asks.length = 0;
await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts, delegate: delegate() }, ctxE); });
same(answered()[0].fallthrough, 'switch off after answer', 'switch turned off');
script.beforeAsk = (n) => { if (n === 'delegated-approve-plan') process.env.LEDGER_OUT = '[revoked]'; };
setSwitch('on'); asks.length = 0; esc.flag = false;
await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts, delegate: delegate() }, ctxE); });
script.beforeAsk = null; process.env.LEDGER_OUT = '[active]';
same(answered().pop().fallthrough, 'grant revoked after answer', 'grant revoked after the answer');
same(answered().filter((r) => r.delegated).pop().answeredBy, 'judge-rejected', 'the row says the judge was rejected');
""")

    def test_the_notice_step_result_holds_the_gate_grant_inputs_and_card_name_so_a_later_reader_can_find_the_card(self):
        # `t3 workflow show --json` keeps only a step's result, and an ask step's result is the answer alone. So the notice step carries the card's facts.
        # The check reads the result the way T3 keeps it: the fields the step declares, nothing else.
        scenario("delegate-notice-result", DELEGATE_SETUP + r"""
setSwitch('on'); esc.flag = false;
script.journal = {};
script.answer = (n) => (n === 'delegated-approve-plan' ? { choice: 'approve', reason: 'Matches grant 56.' } : { choice: 'approve', reason: '' });
const inputs = { intentFile: 'i.md', plan: 'p.md', reviews: [{ name: 'opus', verdict: 'pass' }] };
await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts, delegate: delegate({ inputs }) }, ctxE); });
const journaled = script.journal['notify-delegated-approve-plan'];
if (!journaled) fail('the notice step has no journaled result');
const kept = decodeReply(stepReturns['notify-delegated-approve-plan'], journaled);
same([kept.gate, kept.grant, kept.ask], ['approve-plan', '56', 'delegated-approve-plan'], 'the notice result names the gate, the grant and the card');
same(kept.inputs, inputs, 'the notice result holds the card inputs');
same(kept.ok, true, 'the notice result still says the notice went out');
""")

    def test_michael_answering_an_owner_card_escalates_a_granted_run_but_an_agent_gate_does_not(self):
        scenario("delegate-escalation", DELEGATE_SETUP + r"""
setSwitch('on'); esc.flag = false;
await probe(function* () { return yield* ao.askOwner('repair-stop-gaps-r1', { title: 'Repair stop', choices: [] }, ctxE); });
same(esc.flag, false, 'an agent gate answer does not escalate');
setSwitch('off'); esc.flag = false;
await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts }, ctxE); });
same(esc.flag, false, 'switch off: an owner answer does not escalate');
setSwitch('on');
await probe(function* () { return yield* ao.askOwner('approve-plan', { ...ownerOpts }, ctxE); });
same(esc.flag, true, 'switch on: Michael answering an owner card escalates the run');
same(aoMod.deriveDelegatedChoices([{ value: 'approve' }, { value: 'stop' }, { value: 'hold' }]).map((c) => c.value), ['approve', 'escalate'], 'choice derivation');
same(aoMod.validateDelegatedAnswer({ choice: 'approve', reason: 'ok' }, [{ value: 'approve' }, { value: 'escalate' }]), null, 'a good answer is accepted');
same(aoMod.parseGrantStatus('Grant 56 [revoked] by Michael'), 'revoked', 'status word');
""")

    def test_the_ledger_is_found_under_the_home_folder_when_the_server_sets_no_ledger_variable_and_has_none_on_its_path(self):
        scenario("ledger-bin-home-fallback", DELEGATE_SETUP + r"""
const fsx = await import('node:fs'); const osx = await import('node:os'); const px = await import('node:path');
const home = fsx.mkdtempSync(px.join(osx.tmpdir(), 'ao-home-'));
const bin = px.join(home, '.local', 'share', 'coordinator', 'pane-bin');
fsx.mkdirSync(bin, { recursive: true });
fsx.writeFileSync(px.join(bin, 'ledger'), '#!/bin/sh\nexit 0\n', { mode: 0o755 });
const keep = { ...process.env };
delete process.env.LEDGER_BIN; delete process.env.COORDINATOR_STATE_DIR; process.env.PATH = '/nonexistent'; process.env.HOME = home;
const found = aoMod.ledgerBin();
process.env.HOME = px.join(home, 'nothing-here');
const none = aoMod.ledgerBin();
const workHome = fsx.mkdtempSync(px.join(osx.tmpdir(), 'ao-work-'));
const workBin = px.join(workHome, '.local', 'share', 'coordinator-work', 'pane-bin');
fsx.mkdirSync(workBin, { recursive: true });
fsx.writeFileSync(px.join(workBin, 'ledger'), '#!/bin/sh\nexit 0\n', { mode: 0o755 });
process.env.HOME = workHome;
const work = aoMod.ledgerBin();
Object.assign(process.env, keep);
same(found, px.join(bin, 'ledger'), 'the home-folder ledger is found');
same(work, px.join(workBin, 'ledger'), 'the work Mac state folder is found too');
same(none, 'ledger', 'with no ledger anywhere the bare name is returned');
""")

    def test_a_delegated_merge_card_names_its_inputs_and_the_row_carries_the_t3_run_id(self):
        scenario("delegate-merge-card", DELEGATE_SETUP + r"""
setSwitch('on');
script.answer = (n) => (n === 'delegated-approve-merge' ? { choice: 'merge', reason: 'grant 56 covers this merge' } : { choice: 'merge', reason: '' });
const mctx = { ...ctx, run: 'https://example.test/pr/9', t3RunId: 'M1', delegation: { grant: '56', isEscalated: () => false, markEscalated: () => {} } };
await probe(function* () { return yield* ao.askOwner('approve-merge', { title: 'Merge?', links: [{ label: 'Pull Request', url: 'https://example.test/pr/9' }], choices: [{ value: 'merge' }, { value: 'hold', requireReason: true }], delegate: delegate({ inputs: { prUrl: 'https://example.test/pr/9' } }) }, mctx); });
same(asks.map((a) => a.name), ['delegated-approve-merge'], 'the delegated merge card');
same(asks[0].opts.data.inputs.prUrl, 'https://example.test/pr/9', 'the merge inputs');
same(answered()[0].t3RunId, 'M1', 'the row carries the T3 run id');
""")


if __name__ == "__main__":
    unittest.main()
