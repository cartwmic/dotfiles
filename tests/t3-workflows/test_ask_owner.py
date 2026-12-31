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
process.env.STEWARD_HOSTNAME = 'omarchy';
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
// 'approve-x' has no row in the mover table, so it counts as an owner gate: the notice is one line.
if (sent.stdin.trim().includes('\n')) fail(`an owner gate's notice is not one line: ${sent.stdin}`);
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
  for (const want of ['probe', 'r1', 'approve-plan']) if (!one.includes(want)) fail(`mover ${mover}: the notice lacks ${want}: ${one}`);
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
same([last.outcome, last.ask, last.choice, typeof last.waitMs], ['ask-timeout', 'steward-flag', undefined, 'number'], 'logged as a timeout, not as an answer');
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
// a notice cuts its summary; a `message` goes out as it is
resetAll();
const long = 'x'.repeat(601);
await probe(function* () { yield* ao.notifyRunEnd(ctx, { outcome: 'completed', summary: long }); });
if (!sends()[0].stdin.endsWith(`Summary: ${'x'.repeat(600)}`)) fail(`the summary keeps its 600 characters: ${sends()[0].stdin}`);
resetAll();
await probe(function* () { yield* ao.notifyRunEnd(ctx, { outcome: 'completed', summary: 's', message: long }); });
same(sends().map((m) => m.stdin), [long], 'the message');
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

    def test_a_message_says_which_job_its_turn_works_on_in_every_chat(self):
        scenario("ask-job-lines", r"""
resetAll();
process.env.AGENT_COORDINATOR_THREAD_ID = 'mcp:the-coordinator';
await withT3({}, async (calls) => {
  const send = async (...args) => { await aoMod.sendToThread(runCommand, ...args); return calls().at(-1).stdin; };
  if (!/^hello\nJob: as lead-1 at \d{4}-\d\d-\d\dT[\d:.]+Z\nSeat: as lead-1$/.test(await send('lead-1', 'hello'))) fail(calls().at(-1).stdin);
  same(await send('lead-1', 'hello', 'AGENT-7, AGENT-8'), 'hello\nJob: AGENT-7, AGENT-8\nSeat: as lead-1', 'the job the sender knows');
  same(await send('lead-1', 'Decision k1: yes.\n(answered by Main)', 'AGENT-7'), 'Job: AGENT-7\nSeat: as lead-1\nDecision k1: yes.\n(answered by Main)', 'who answered stays the last line');
  same(await send('mcp:the-coordinator', 'hello', 'AGENT-7'), 'hello\nJob: AGENT-7\nSeat: as mcp:the-coordinator', 'the Coordinator too');
});
delete process.env.AGENT_COORDINATOR_THREAD_ID;
""")

    def test_a_bare_id_that_t3_rejects_with_a_suggestion_is_retried_once_and_the_row_shows_it(self):
        scenario("ask-retry-ok", r"""
resetAll();
await withT3({ [BARE]: notFound(BARE, FULL) }, async (calls) => {
  const res = await aoMod.sendToThread(runCommand, BARE, 'hello');
  same(res, { ok: true, detail: '', route: 'direct', threadIdUsed: FULL, retriedFrom: BARE }, 'result');
  same(calls().map((c) => [c.id, c.stdin]), [BARE, FULL].map((id) => [id, calls()[0].stdin]), 'the id as given first, then the suggestion, same message');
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
same(aoMod.readThreadId('thread:delegated-task:command%3Amcp%3Aab-12').source, 'payload', 'the chat of a delegated task has % in its id');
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

    def test_denied_relay_keeps_the_whole_message_and_logs_the_actual_refusal(self):
        scenario("relay-denied", r"""
resetAll();
setRelay(GOOD_RELAY);
process.env.STEWARD_HOSTNAME = 'agent-host';
const body = 'line one\n' + 'long report '.repeat(100) + 'last line';
let nonce;
const denied = async (bin, args, opts) => {
  if (args.includes('--wait')) {
    nonce = /^NONCE: (.*)$/m.exec(opts.input)[1];
    return {code: 0, stdout: '{"output":null}', stderr: ''};
  }
  if (!opts.input.includes(nonce) || !opts.input.includes('orchestration_v2_projection_messages')) fail('read only the failed turn');
  return {code: 0, stdout: JSON.stringify([{status:'failed',error:'pre-tool hook denied t3_thread_send: record-unreadable'}]), stderr:''};
};
const folder = path.join(stateOps(), 'relay-reports');
await aoMod.sendToThread(denied, 'coord-thread', 'a question');
if (fs.existsSync(folder)) fail('saved a question');
const success = async (bin,args,opts) => ({code:0,stderr:'',stdout:JSON.stringify({output:{status:'relayed',nonce:/^NONCE: (.*)$/m.exec(opts.input)[1]}})});
await aoMod.sendRunEndNotice(success,'steward-board-grooming',{threadId:'coord-thread',run:'one'},{outcome:'flagged',message:body});
same(fs.readdirSync(folder),[],'no second check of successful delivery');
const result = await aoMod.sendRunEndNotice(denied,'steward-board-grooming',{threadId:'coord-thread',run:'two'},{outcome:'flagged',message:body});
same([result.ok,result.detail],[false,'relay reply: pre-tool hook denied t3_thread_send: record-unreadable'],'actual error');
const files = fs.readdirSync(folder);
same(files.length,1,'one report');
const saved = JSON.parse(fs.readFileSync(path.join(folder, files[0]), 'utf8'));
same([saved.text,saved.thread,saved.environment,saved.nonce],[body,'coord-thread',ENV,nonce],'bound full report');
""")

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
  if (!lines[2].startsWith('INSTRUCTION: ') || !lines[2].includes('t3_thread_send') || !lines[2].includes('threadId=coord-thread') || !lines[2].includes(`environmentId=${ENV}`) || !lines[2].includes('clientRequestId="now-relay-')) fail(`instruction: ${lines[2]}`);
  // Two sends of the same body get the same deterministic clientRequestId so T3 deduplicates retries.
  const r2 = await aoMod.sendToThread(runCommand, 'coord-thread', body);
  same(r2.ok, true, 'second relay ok');
  const c2 = calls().at(-1).stdin.split('\n');
  const id1 = /clientRequestId="([^"]+)"/.exec(lines[2])?.[1];
  const id2 = /clientRequestId="([^"]+)"/.exec(c2[2])?.[1];
  same(id1, id2, 'identical body gets identical clientRequestId');
  same(lines.slice(3, 6), ['Job: checks', 'Seat: as relay-thread', '----- BODY -----'], 'its own job and seat, then the delimiter');
  same(lines.slice(6).join('\n').replace(/\nJob: as coord-thread at \S+\nSeat: as coord-thread$/, ''), body, 'the body is byte for byte, even when it holds the delimiter');
  const parsed = JSON.parse(fs.readFileSync(schema, 'utf8'));
  same([parsed.type, parsed.required, parsed.additionalProperties], ['object', ['status', 'error', 'nonce'], false], 'schema file');
}, relayedReply);
""")

    def test_a_relayed_message_with_no_confirmation_is_sent_once_and_reported_as_unknown(self):
        # The Coordinator is on another machine, so T3's record here cannot show whether it arrived. It is not read.
        scenario("relay-unknown", r"""
resetAll();
setRelay(GOOD_RELAY);
process.env.ASK_OWNER_T3_DB = t3DbFile;
for (const [reply, state] of [[{ code: 0, stdout: '' }, { state: 'unknown', detail: 'relay reply empty' }], [relayedReply, { state: 'delivered', detail: '' }]]) {
  await withT3({}, async (calls) => {
    const ran = [];
    const run = (bin, args, opts) => { ran.push(path.basename(bin)); return runCommand(bin, args, opts); };
    same(await aoMod.deliverToThread(run, 'mcp:coord-thread', 'hello'), state, 'state');
    same([ran.length, ran.includes('sqlite3'), calls().length], [1, false, 1], state.state + ': one send, and the record here is not read');
  }, reply);
}
""")

    def test_a_message_that_must_not_arrive_twice_is_sent_at_most_once(self):
        scenario("deliver-once", r"""
resetAll();
for (const [record, noAnswer, state] of [['here', false, 'delivered'], ['here', true, 'delivered'], ['missing', false, 'absent'], ['missing', true, 'unknown'], ['unreadable', false, 'unknown'], ['unreadable', true, 'unknown']]) same(aoMod.failedSendState(record, noAnswer), state, `${record}, noAnswer ${noAnswer}`);
for (const [before, mayBeSent, sendOk, after, state, sends] of [
  ['here', false, true, null, 'delivered', 0],
  ['here', true, true, null, 'delivered', 0],
  ['missing', false, true, null, 'delivered', 1],
  ['missing', true, true, null, 'delivered', 1],
  ['unreadable', false, true, null, 'delivered', 1],
  ['unreadable', true, true, null, 'unknown', 0],
  ['missing', false, false, 'here', 'delivered', 1],
  ['missing', false, false, 'missing', 'absent', 1],
  ['missing', false, false, 'unreadable', 'unknown', 1],
  ['missing', false, 'no answer', 'missing', 'unknown', 1], // cut off: T3 may still be working on it
  ['missing', false, 'no answer', 'here', 'delivered', 1],
  ['missing', false, 'stopped', 'missing', 'unknown', 1], // the same, as the real t3 reports it
]) {
  const looks = [before, after];
  let sent = 0;
  const run = async (bin) => {
    if (bin !== 'sqlite3') { sent += 1; return { code: {'no answer': null, stopped: 130, true: 0, false: 1}[sendOk], stdout: '', stderr: 'socket hang up' }; }
    const look = looks.shift();
    return look === 'unreadable' ? { code: 1, stdout: '', stderr: 'locked' } : { code: 0, stdout: `${look}\n`, stderr: '' };
  };
  const got = await aoMod.deliverToThread(run, 'lead', 'hello', mayBeSent);
  same([got.state, sent], [state, sends], JSON.stringify([before, mayBeSent, sendOk, after]));
}
// T3's record itself, read by the real sqlite3: the same thread under both spellings, a quote and a Windows line end, and only a message someone sent to the thread
process.env.ASK_OWNER_T3_DB = path.join(tmpRoot, 'deliver.sqlite');
const text = "it's\r\nso";
for (const [message, state] of [[{ thread: 'mcp:lead', role: 'user', text }, 'delivered'], [{ thread: 'lead', role: 'user', text: `${text}\nand more` }, 'delivered'], [{ thread: 'lead', role: 'user', text: `Passed on:\n${text}` }, 'delivered'], [{ thread: 'lead', role: 'assistant', text }, 'absent'], [{ thread: 'other', role: 'user', text }, 'absent']]) {
  makeT3Db(process.env.ASK_OWNER_T3_DB, { messages: [{ id: 'm1', at: Date.now(), ...message }] });
  await withT3({ lead: 'socket hang up' }, async (calls) => {
    same([(await aoMod.deliverToThread(runCommand, 'lead', text)).state, calls().length], [state, state === 'delivered' ? 0 : 1], JSON.stringify(message));
  });
}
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
  'no output key': [{ code: 0, stdout: JSON.stringify({ status: 'relayed' }) }, 'relay returned no structured reply or matching refusal'],
  'output is null': [{ code: 0, stdout: JSON.stringify({ output: null }) }, 'relay returned no structured reply or matching refusal'],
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
  same(res.detail, 'relay reply: ' + 'e'.repeat(240), 'the error is cut to 240 characters');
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

    def test_what_a_relay_reply_and_a_missing_receipt_mean(self):
        """Pure: no file and no command."""
        scenario("relay-rules", r"""
const { relayReplyProblem: problem, lostNotice } = aoMod;
same(problem({ status: 'relayed', error: 'ignored' }), '', 'relayed');
same(problem({ status: 'failed', error: 'Thread not found\nsecond line' }), 'relay reply: Thread not found', 'the first line of the error');
same(problem({ status: 'failed', error: 'e'.repeat(500) }), 'relay reply: ' + 'e'.repeat(240), 'the error is cut to 240 characters');
same([problem({ status: 'failed', error: '' }), problem({})], ['relay reply: status failed', 'relay reply: status undefined'], 'no error text');
const queued = { nonce: 'n1', sentAt: '2026-12-22T15:01:30.000Z', relayThreadId: 'relay' };
same(lostNotice({ detail: 'late', queued }), ['relay-queued-timeout', { detail: 'late', ...queued }], 'the wait ran out');
same(lostNotice({ detail: 'broken' }), ['notify-failed', { detail: 'broken' }], 'a real failure');
const early = { nonce: 'n1', waitMs: 180000, earlyRead: 'answered' };
same(lostNotice({ detail: 'broken', early }), ['notify-failed', { detail: 'broken', ...early }], 'a failure the early read found');
same([{}, { reply: { status: 'failed' } }, { readError: 'locked' }].map(aoMod.earlyReadResult), ['none', 'answered', 'failed: locked'], 'what the early read gave');
""")

    def test_a_relay_wait_that_runs_out_is_queued_and_not_failed(self):
        """The relay never answers. The real runner kills the stand-in when the time is up (one second here, for the 180)."""
        scenario("relay-queued", r"""
const bin = path.join(tmpRoot, 't3-waits');
const quick = (b, args, opts) => runCommand(b, args, { ...opts, timeout: 1000 });
const saved = process.env.ASK_OWNER_T3_BIN;
const detail = 'no relay reply within 180 s; the notice may still arrive';
const nonceSent = () => /^NONCE: (.*)$/m.exec(fs.readFileSync(bin + '.in', 'utf8'))[1];
const pick = (r) => [r.outcome, r.detail, r.nonce, r.relayThreadId, r.route];
// t3 catches the kill and exits 130; a t3 killed before it is ready just dies.
for (const [what, trap] of [['exits 130', "trap 'exit 130' TERM"], ['dies', '']]) {
  // real-clock: test the runner timeout with and without a shell TERM handler
  fs.writeFileSync(bin, `#!/bin/sh\n${trap}\ncat > '${bin}.in'\nwhile :; do sleep 0.1; done\n`, { mode: 0o755 });
  process.env.ASK_OWNER_T3_BIN = bin;
  const before = Date.now();
  resetAll();
  setRelay(GOOD_RELAY);
  const ended = await aoMod.sendRunEndNotice(quick, 'probe', ctx, { outcome: 'completed' });
  same([ended.ok, ended.detail], [false, detail], `${what}: result`);
  let rows = wrapperRows();
  same(rows.map(pick), [['relay-queued-timeout', detail, nonceSent(), RELAY, 'relay']], `${what}: run end`);
  same(rows[0].runOutcome, 'completed', `${what}: run outcome`);
  const sentAt = Date.parse(rows[0].sentAt);
  if (!(sentAt >= before && sentAt <= Date.now())) fail(`${what}: sentAt ${rows[0].sentAt}`);
  resetAll();
  setRelay(GOOD_RELAY);
  const asker = aoMod.makeAskOwner(T3, { Effect, Schema, runCommand: quick }, { workflow: 'probe' });
  await probe(function* () { return yield* asker.askOwner('approve-x', { title: 'Approve X?', choices: [] }, ctx); });
  rows = wrapperRows();
  same(rows.map((r) => r.outcome), ['relay-queued-timeout', 'ask-notified', 'ask-answered'], `${what}: ask rows`);
  same([...pick(rows[0]), rows[0].ask], ['relay-queued-timeout', detail, nonceSent(), RELAY, 'relay', 'approve-x'], `${what}: ask row`);
  same(rows[1].notified, false, `${what}: not known to have arrived`);
  same(asks[0].opts.title.startsWith(`NOT NOTIFIED: ${detail}`), true, `${what}: card ${asks[0].opts.title}`);
}
// exit 130 with time to spare is an error of the relay, not a wait that ran out
fs.writeFileSync(bin, "#!/bin/sh\ncat > /dev/null\nexit 130\n", { mode: 0o755 });
resetAll();
setRelay(GOOD_RELAY);
await aoMod.sendRunEndNotice(runCommand, 'probe', ctx, { outcome: 'completed' });
process.env.ASK_OWNER_T3_BIN = saved;
same(wrapperRows().map((r) => [r.outcome, r.detail, r.nonce]), [['notify-failed', 'relay t3 exit 130: (no output)', undefined]], 'exit 130 in time');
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
            flow = root / "dot_t3/workflows/decision.ts"
            flow.write_text(flow.read_text(encoding="utf-8").replace("askOwner(", "ask(", 1), encoding="utf-8")
            found = ask_ban.scan_tree(root)
            self.assertEqual(list(found), ["dot_t3/workflows/decision.ts"])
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
        self.assertIn("dot_t3/workflows/decision.ts", r["scanned"])
        self.assertIn("dot_local/share/agent-harness/workflow_clients/plane-item.ts", r["scanned"])

    def test_the_suffix_of_a_gate_name_is_read_from_the_nearest_const(self):
        src = 'const sfx = flag ? "-f1" : "";\nconst sfx = flag ? "" : "-o1";\naskOwner(`plan-blockers${sfx}`)'
        self.assertEqual(ask_ban.expand_name("plan-blockers${sfx}", src, 3), ["plan-blockers", "plan-blockers-o1"])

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


if __name__ == "__main__":
    unittest.main()
