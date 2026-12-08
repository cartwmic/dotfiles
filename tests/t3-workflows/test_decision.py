#!/usr/bin/env python3
"""The decision workflow (dot_t3/workflows/decision.ts): one decision for the owner is one T3 question card of kind `decision`.

The workflow runs against the strict stand-in for the T3 runtime (harness_lib.py) driven by a scripted T3 (`sim`) that does what T3 does around a card:
`start --key` (the same key is the same run), `questions --kind` (the open cards, in the shape `t3 workflow questions --json` prints), `signal --run --wait --id <value>`
(resumes the run from its journal; the same `--id` is the same signal; a value that is not JSON, a wrong `--wait` name or a run with no open card is refused and the card stays open)
and `withdraw`. `t3 thread send` is a recorder, so no run ever messages a real thread. The seeded faults prove the checks can fail.

    python3 tests/t3-workflows/test_decision.py
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ask_ban  # noqa: E402
from harness_lib import REPO, run_harness, workflow_source  # noqa: E402

SETUP = r"""
runScenario(async () => {
const MAIN = 'a6ef7baf-c273-4a3e-91f8-535cef4d7aaf';
const REPLY = 'reply-thread';
const DEC_SRC = path.join(wfDir, 'decision.ts');
const OUT_NOTE = "it's a \"quote\" and a back\\slash\nsecond line";

// A `t3` stand-in: logs every `thread send` and fails for the thread ids in fail.json.
const fdir = fs.mkdtempSync(path.join(tmpRoot, 'fake-t3-'));
const flog = path.join(fdir, 'calls.jsonl');
const ffail = path.join(fdir, 'fail.json');
fs.writeFileSync(ffail, '[]');
fs.writeFileSync(path.join(fdir, 't3'), `#!${process.execPath}
const fs = require('fs');
let inp = '';
process.stdin.on('data', (d) => { inp += d; }).on('end', () => {
  const id = process.argv[4];
  fs.appendFileSync(${JSON.stringify(flog)}, JSON.stringify({ id, args: process.argv.slice(2), stdin: inp }) + '\\n');
  if (JSON.parse(fs.readFileSync(${JSON.stringify(ffail)}, 'utf8')).includes(id)) { process.stderr.write('Thread ' + id + ' was not found.\\n'); process.exit(1); }
  process.exit(0);
});
`, { mode: 0o755 });
process.env.ASK_OWNER_T3_BIN = path.join(fdir, 't3');
const calls = () => (fs.existsSync(flog) ? fs.readFileSync(flog, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) : []);
const toThread = (id) => calls().filter((c) => c.id === id);
const setFail = (ids) => fs.writeFileSync(ffail, JSON.stringify(ids));
const decRows = () => logRows().filter((r) => r.stage === 'decision');

// The scripted T3.
const recs = [];
const byKey = new Map();
let seq = 0;
const sim = { dedupe: true };
const decodeRet = (res) => decodeReply(registered.find((w) => w.name === 'decision').opts.returns, res, 'result');
const finish = (rec, result) => { rec.ended = true; rec.result = decodeRet(result); rec.card = null; };
sim.start = async (key, payload) => {
  if (sim.dedupe && byKey.has(key)) { const r = byKey.get(key); return { runId: r.id, existing: true, ended: r.ended }; }
  const rec = { id: `dec-run-${++seq}`, key, payload, journal: {}, ended: false, result: null, card: null, ids: new Set() };
  recs.push(rec);
  byKey.set(key, rec);
  script.replayJournal = null;
  script.hasRawAnswer = false;
  script.suspendAt = (n) => n === 'decision';
  try {
    finish(rec, (await runAsync('decision', payload, rec.id)).result);
  } catch (e) {
    if (!e || e.suspended !== true) throw e;
    rec.journal = JSON.parse(JSON.stringify(script.journal));
    rec.card = script.openCards.filter((c) => c.run === rec.id).pop() || null;
  } finally { script.suspendAt = null; }
  return { runId: rec.id, existing: false, ended: rec.ended };
};
sim.questions = (kind) => JSON.parse(JSON.stringify(recs.filter((r) => !r.ended && r.card && r.card.opts.kind === kind).map((r) => ({
  runId: r.id, name: r.card.name, kind: r.card.opts.kind, askedAt: r.card.askedAt, thread: 'dec-thread',
  request: { title: r.card.opts.title, choices: r.card.opts.choices, links: r.card.opts.links, data: r.card.opts.data },
}))));
const resume = async (rec, setup) => {
  script.replayJournal = rec.journal;
  script.suspendAt = null;
  setup();
  try { finish(rec, (await runAsync('decision', rec.payload, rec.id)).result); }
  finally { script.replayJournal = null; script.hasRawAnswer = false; script.rawAnswer = undefined; script.answeredBy = () => 'test-thread'; script.timeoutAsks = new Set(); }
};
sim.signal = async (runId, wait, id, text, by = 'Main') => {
  const rec = recs.find((r) => r.id === runId);
  if (!rec) return { code: 1, stderr: 'no such run' };
  if (rec.ids.has(id)) return { code: 0, dropped: true };
  let value;
  try { value = JSON.parse(text); } catch { return { code: 1, stderr: 'the value is not valid JSON' }; }
  if (rec.ended || !rec.card) return { code: 1, stderr: 'no open question on this run' };
  if (rec.card.name !== wait) return { code: 1, stderr: `no open question named ${wait}` };
  rec.ids.add(id);
  await resume(rec, () => { script.hasRawAnswer = true; script.rawAnswer = value; script.answeredBy = () => by; });
  return { code: 0 };
};
sim.withdraw = async (runId, wait) => {
  const rec = recs.find((r) => r.id === runId);
  if (!rec || rec.ended || !rec.card || rec.card.name !== wait) return { code: 1 };
  await resume(rec, () => { script.timeoutAsks = new Set(['decision']); });
  return { code: 0 };
};
sim.result = (runId) => recs.find((r) => r.id === runId).result;
const fresh = () => {
  recs.length = 0; byKey.clear();
  fs.writeFileSync(flog, ''); setFail([]);
  fs.rmSync(path.join(tmpState, 'agent-ops', 'workflows.jsonl'), { force: true });
  script.store.clear(); script.openCards.length = 0; asks.length = 0; script.timeoutAsks = new Set(); script.suspendAt = null; script.replayJournal = null; script.hasRawAnswer = false;
  sim.dedupe = true;
  process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
};
const base = (over = {}) => ({ key: 'k1', decision: 'Merge PR 12?', recommendation: 'merge', choices: ['pick', { value: 'merge', requireReason: true }], links: [{ label: 'PR', url: 'https://example.test/pr/12' }], replyThreadId: REPLY, urgent: false, ...over });
// Start one decision and answer it with a signalled value (a JSON text); returns the rows, the lines the reply thread got and the run's result.
const answerWith = async (text, over = {}, by = 'Main') => {
  fresh();
  const s = await sim.start('k1', base(over));
  const q = sim.questions('decision')[0];
  const r = await sim.signal(s.runId, q.name, `ans-${s.runId}-1`, text, by);
  same(r.code, 0, `signal ${text}`);
  return { rows: decRows(), lines: toThread(over.replyThreadId ?? REPLY).map((c) => c.stdin), result: sim.result(s.runId), runId: s.runId };
};
// The value the way Main builds it (docs: P-26): the note through a quoted heredoc, then `jq`.
const jqValue = (choice, note) => execFileSync('bash', ['-c', `F=$(mktemp /tmp/decision-note.XXXXXX); cat > "$F" <<'DECISION_NOTE_END'\n${note}\nDECISION_NOTE_END\njq -nc --arg c '${choice}' --rawfile r "$F" '{choice:$c,reason:($r|rtrimstr("\\n"))}'; rm -f "$F"`], { encoding: 'utf8' }).trim();
// decision.ts again from a different text (a seeded fault): the real file stays unregistered.
const useSource = (text) => {
  for (let i = registered.length - 1; i >= 0; i -= 1) if (registered[i].name === 'decision') registered.splice(i, 1);
  const f = path.join(tmpRoot, `decision-mut-${Math.random().toString(36).slice(2)}.ts`);
  fs.writeFileSync(f, text);
  return loadTs(f, globals);
};
const decMod = loadTs(DEC_SRC, globals);
"""

TAIL = r"""
console.log(JSON.stringify({ ok: true }));
});
"""


def scenario(name, body, prefix=""):
    return run_harness(name, SETUP + prefix + body + TAIL)


HAPPY = r"""
fresh();
const s = await sim.start('k1', base());
same([s.existing, s.ended], [false, false], 'start');
const qs = sim.questions('decision');
if (qs.length !== 1) fail(`expected exactly one card, got ${qs.length}`);
const q = qs[0];
same([q.kind, q.name], ['decision', 'decision'], 'the card kind and ask name');
for (const want of ['k1', 'Merge PR 12?', 'Recommendation: merge']) if (!q.request.title.includes(want)) fail(`title lacks ${want}: ${q.request.title}`);
same(q.request.data.choices.map((c) => c.value), ['pick', 'merge', 'other'], 'choices on the card = the caller\'s plus other');
same(q.request.data.choices.map((c) => c.requireReason === true), [false, true, true], 'which choices need a reason');
same(q.request.choices, q.request.data.choices, 'the card choices are the data choices');
same(q.request.links, [{ label: 'PR', url: 'https://example.test/pr/12' }], 'links');
same([q.request.data.key, q.request.data.decision, q.request.data.recommendation, q.request.data.replyThreadId, q.request.data.urgent], ['k1', 'Merge PR 12?', 'merge', REPLY, false], 'data');
same(toThread('coord-thread').length, 1, 'one notice to the Coordinator thread');
const r = await sim.signal(q.runId, q.name, `ans-${q.runId}-1`, '{"choice":"pick","reason":"because"}');
same(r.code, 0, 'signal');
const lines = toThread(REPLY).map((c) => c.stdin);
if (lines.length !== 1 || lines[0] !== 'Decision k1: pick. because') fail(`the reply thread got ${JSON.stringify(lines)}`);
same(toThread('coord-thread').length, 1, 'the resume replayed the journal: no second notice');
same(sim.questions('decision').length, 0, 'the card is closed');
const rows = decRows();
same(rows.map((x) => x.outcome), ['opened', 'answered'], 'row order');
for (const x of rows) { same(x.workflow, 'decision', 'workflow'); same(x.run, s.runId, 'run'); same(x.key, 'k1', 'key'); }
same(rows[0].urgent, false, 'urgent on opened');
const a = rows[1];
same([a.choice, a.choiceValid, a.reasonMissing, a.hasReason, a.answeredBy], ['pick', true, false, true, 'Main'], 'answered row');
if (typeof a.waitMs !== 'number' || a.waitMs < 0) fail('waitMs');
same(sim.result(s.runId), { outcome: 'answered', key: 'k1', choice: 'pick' }, 'result');
"""

DOUBLE = r"""
fresh();
sim.dedupe = %s;
const a = await sim.start('k1', base());
const b = await sim.start('k1', base());
if (sim.questions('decision').length !== 1) fail(`expected exactly one card for one key, got ${sim.questions('decision').length}`);
same(decRows().filter((x) => x.outcome === 'opened').length, 1, 'one opened row');
same([b.existing, b.runId], [true, a.runId], 'the second start is the same run');
"""

TABLE = r"""
const bad = [
  ['{"choice":"yse"}', 'yse', ''],
  ['{"choice":"PICK"}', 'PICK', ''],
  ['{"choice":3}', '3', ''],
  ['{"choice":null}', 'null', ''],
  ['{"reason":"x"}', '', 'x'],
  ['"yse"', 'yse', ''],
  ['["pick"]', '["pick"]', ''],
  ['null', 'null', ''],
  ['3', '3', ''],
  [JSON.stringify({ choice: 'x'.repeat(200), reason: 'why' }), 'x'.repeat(80), 'why'],
  ['{"choice":"yse","reason":"I meant yes"}', 'yse', 'I meant yes'],
];
for (const [text, raw, reason] of bad) {
  const { rows, lines, result } = await answerWith(text);
  const a = rows.find((x) => x.outcome === 'answered');
  if (!a) fail(`${text}: no answered row`);
  same([a.choice, a.choiceValid, a.rawChoice, a.reasonMissing], ['other', false, raw, false], `choice not on the card: row for ${text}`);
  same(lines.length, 1, `${text}: one reply`);
  const want = `Decision k1: other. NOT A LISTED CHOICE "${raw}"${reason ? `: ${reason}` : ''}. Ask Michael what he meant before acting.`;
  if (lines[0] !== want) fail(`choice not on the card: the reply for ${text} is ${JSON.stringify(lines[0])}, wanted ${JSON.stringify(want)}`);
  if (/^Decision k1: (yse|PICK)\./.test(lines[0])) fail(`the reply passes on a bad choice as a real one: ${lines[0]}`);
  same(result, { outcome: 'answered', key: 'k1', choice: 'other' }, `${text}: result`);
}
// a bare JSON string that IS a listed choice is read as that choice
{
  const { rows, lines } = await answerWith('"pick"');
  const a = rows.find((x) => x.outcome === 'answered');
  same([a.choice, a.choiceValid, a.hasReason, lines], ['pick', true, false, ['Decision k1: pick.']], 'a bare string that is a listed choice');
}
"""


class Decision(unittest.TestCase):
    def test_a_card_is_listed_answered_by_signal_and_the_answer_reaches_the_reply_thread_once(self):
        scenario("decision-happy", HAPPY)

    def test_a_reason_with_quotes_a_backslash_and_a_newline_arrives_intact(self):
        scenario("decision-hostile", r"""
const value = jqValue('other', OUT_NOTE);
same(JSON.parse(value), { choice: 'other', reason: OUT_NOTE }, 'jq built the value');
const { rows, lines } = await answerWith(value);
same(lines, [`Decision k1: other. ${OUT_NOTE}`], 'the reply carries the note byte for byte');
same(rows.find((x) => x.outcome === 'answered').hasReason, true, 'hasReason');
// a start input written the Coordinator's way: a quoted heredoc, validated and compacted by jq
fresh();
const input = execFileSync('bash', ['-c', `F=$(mktemp /tmp/decision-input.XXXXXX); cat > "$F" <<'DECISION_INPUT_END'\n{"key":"k2","decision":"Don't merge \\"it\\"?","recommendation":"hold","choices":["yes","no"],"replyThreadId":"reply-thread"}\nDECISION_INPUT_END\njq -e . "$F" >/dev/null && jq -c . "$F"; rm -f "$F"`], { encoding: 'utf8' }).trim();
const s = await sim.start('k2', JSON.parse(input));
const q = sim.questions('decision')[0];
if (!q.request.title.includes('Don\'t merge "it"?')) fail(`the title lost the quotes: ${q.request.title}`);
""")

    def test_other_free_text_reasons_and_choice_normalisation(self):
        scenario("decision-choices", r"""
{
  const { rows, lines } = await answerWith('{"choice":"other","reason":"do the third thing"}');
  const a = rows.find((x) => x.outcome === 'answered');
  same([a.choice, a.choiceValid, a.reasonMissing, a.hasReason, lines], ['other', true, false, true, ['Decision k1: other. do the third thing']], 'other with free text');
}
{
  const { rows, lines } = await answerWith('{"choice":"merge","reason":"go"}');
  const a = rows.find((x) => x.outcome === 'answered');
  same([a.choice, a.reasonMissing, lines], ['merge', false, ['Decision k1: merge. go']], 'a requireReason choice with a reason is itself');
}
{
  const { rows, lines } = await answerWith('{"choice":"pick","reason":""}');
  const a = rows.find((x) => x.outcome === 'answered');
  same([a.choice, a.hasReason, a.reasonMissing, lines], ['pick', false, false, ['Decision k1: pick.']], 'empty reason on a choice that needs none: nothing after the dot');
}
{
  const { lines } = await answerWith('{"choice":"pick"}');
  same(lines, ['Decision k1: pick.'], 'no reason field');
}
// normalisation
fresh();
await sim.start('k1', base({ choices: ["Don't merge", '"Yes"', 'a b', 'pick', 'Pick', { value: 'other' }, { value: 'Hold on', description: 'wait', requireReason: true }, '   ', '***'] }));
const cs = sim.questions('decision')[0].request.data.choices;
same(cs.map((c) => c.value), ['don-t-merge', 'yes', 'a-b', 'pick', 'hold-on', 'choice-8', 'choice-9', 'other'], 'safe ids, no duplicates, other last');
same(cs.map((c) => c.description), ["Don't merge", '"Yes"', 'a b', undefined, 'Hold on — wait', '   ', '***', 'None of these: say what you want'], 'the original text moves to the description');
same(cs.find((c) => c.value === 'hold-on').requireReason, true, 'requireReason kept');
same(cs.find((c) => c.value === 'other').requireReason, true, 'other needs a reason');
for (const c of cs) if (!/^[a-z0-9-]{1,40}$/.test(c.value)) fail(`unsafe choice id ${c.value}`);
same(decMod.safeChoiceId('x'.repeat(60) + '-', 1).length, 40, 'cut at 40');
// the Coordinator notice lists every choice, never "undefined"
const notice = toThread('coord-thread')[0].stdin;
if (notice.includes('undefined')) fail(`the notice prints undefined: ${notice}`);
if (!notice.includes('pick')) fail(`the notice lacks the choices: ${notice}`);
// a bare-string choice list on its own
fresh();
await sim.start('k1', base({ choices: ['yes', 'no'] }));
same(sim.questions('decision')[0].request.data.choices.map((c) => c.value), ['yes', 'no', 'other'], 'bare strings');
""")

    def test_a_choice_not_on_the_card_is_recorded_as_other_and_flagged(self):
        scenario("decision-bad-choice", TABLE)

    def test_a_choice_that_needs_a_reason_but_has_none_is_flagged(self):
        scenario("decision-reason-missing", r"""
const cases = [['{"choice":"merge"}', 'merge'], ['{"choice":"other"}', 'other'], ['{"choice":"other","reason":"   "}', 'other'], ['{"choice":"merge","reason":""}', 'merge']];
for (const [text, choice] of cases) {
  const { rows, lines } = await answerWith(text);
  const a = rows.find((x) => x.outcome === 'answered');
  same([a.choice, a.choiceValid, a.reasonMissing, a.hasReason], [choice, true, true, false], `reason missing: row for ${text}`);
  same(lines, [`Decision k1: ${choice}. REASON MISSING: this choice needs a reason and none came. Ask Michael for it before acting.`], `reason missing: reply for ${text}`);
  if (lines[0] === 'Decision k1: other.') fail('the bare form was sent');
}
const ok = await answerWith('{"choice":"merge","reason":"checked"}');
same(ok.rows.find((x) => x.outcome === 'answered').reasonMissing, false, 'a reason was given');
""")

    def test_the_retry_rule_a_rejected_signal_leaves_the_card_open_and_a_new_id_delivers_once(self):
        scenario("decision-retry", r"""
fresh();
let s = await sim.start('k1', base());
let q = sim.questions('decision')[0];
// (a) not JSON: refused, the card is still listed; the next attempt has a NEW id and delivers once
const bad = await sim.signal(s.runId, q.name, `ans-${s.runId}-1`, 'choice=pick');
if (bad.code === 0) fail('a value that is not JSON must be refused');
same(sim.questions('decision').length, 1, 'the card is still open after a refused signal');
const wrong = await sim.signal(s.runId, 'no-such-name', `ans-${s.runId}-2`, '{"choice":"pick"}');
if (wrong.code === 0) fail('a wrong --wait name must be refused');
same(sim.questions('decision').length, 1, 'the card is still open after a wrong --wait name');
same((await sim.signal(s.runId, q.name, `ans-${s.runId}-3`, '{"choice":"pick","reason":"ok"}')).code, 0, 'the corrected signal');
same(decRows().filter((x) => x.outcome === 'answered').length, 1, 'one answered row');
same(toThread(REPLY).length, 1, 'one reply');
// (b) the same --id twice with different values: only the first is delivered (why a new id per attempt)
fresh();
s = await sim.start('k1', base());
q = sim.questions('decision')[0];
same((await sim.signal(s.runId, q.name, 'same-id', '{"choice":"pick"}')).code, 0, 'first');
const second = await sim.signal(s.runId, q.name, 'same-id', '{"choice":"merge","reason":"x"}');
same(second.dropped, true, 'the second signal with the same id is dropped');
same(toThread(REPLY).map((c) => c.stdin), ['Decision k1: pick.'], 'only the first value was delivered');
// (c) an answered card: a new signal is refused and the list shows nothing (Main says "already answered" and stops)
const late = await sim.signal(s.runId, q.name, 'later-id', '{"choice":"merge","reason":"x"}');
if (late.code === 0) fail('a signal to an answered card must be refused');
same(sim.questions('decision').length, 0, 'no card listed');
same(toThread(REPLY).length, 1, 'no extra reply');
""")

    def test_off_mode_sends_the_question_to_main_and_opens_no_card(self):
        scenario("decision-off", r"""
fresh();
script.store.set('decision-inbox', 'off');
const s = await sim.start('k1', base());
same([s.ended, sim.questions('decision').length, asks.length, script.openCards.length], [true, 0, 0, 0], 'no card');
const toMain = toThread(MAIN);
same(toMain.length, 1, 'one message to Main');
const t = toMain[0].stdin;
for (const want of ['k1', REPLY, 'Merge PR 12?', 'Recommendation: merge', 'pick', 'merge (needs a reason)', 'other', 'https://example.test/pr/12', `t3 thread send ${REPLY} - <<'DECISION_MSG_END'`, 'Decision k1: <choice>. <reason>', 'DECISION_MSG_END']) if (!t.includes(want)) fail(`the off notice lacks ${want}: ${t}`);
same(toThread(REPLY).length, 0, 'nothing to the reply thread');
const rows = decRows();
same(rows.map((x) => x.outcome), ['off'], 'rows');
same(rows[0].delivered, true, 'delivered');
same(sim.result(s.runId), { outcome: 'off', key: 'k1', choice: '' }, 'result');

// Main cannot be reached: logged, never thrown, and the reply thread hears it
fresh();
script.store.set('decision-inbox', 'off');
setFail([MAIN]);
const f = await sim.start('k1', base());
same(decRows().map((x) => [x.outcome, x.delivered]), [['off', false]], 'a failed send to Main is logged');
same(sim.result(f.runId).outcome, 'off-undelivered', 'outcome');
const told = toThread(REPLY);
same(told.length, 1, 'one line to the reply thread');
if (!told[0].stdin.includes('could not reach Main')) fail(told[0].stdin);

// mainThreadId overrides
fresh();
script.store.set('decision-inbox', 'off');
await sim.start('k1', base({ mainThreadId: 'other-main' }));
same([toThread('other-main').length, toThread(MAIN).length], [1, 0], 'mainThreadId');

// no reply thread at all and Main unreachable: no send to an empty thread id
fresh();
delete process.env.AGENT_COORDINATOR_THREAD_ID;
script.store.set('decision-inbox', 'off');
setFail([MAIN]);
await sim.start('k1', base({ replyThreadId: '' }));
if (!calls().every((c) => c.id === MAIN)) fail(`a send went to ${JSON.stringify(calls().map((c) => c.id))}`);
same(sim.result(recs[0].id).outcome, 'off-undelivered', 'outcome without a reply thread');

// switch unset or not "off": a normal card
for (const v of [undefined, 'on', 'OFF', 1]) {
  fresh();
  if (v !== undefined) script.store.set('decision-inbox', v);
  await sim.start('k1', base());
  same(sim.questions('decision').length, 1, `switch ${JSON.stringify(v)}: a card`);
  same(toThread(MAIN).length, 0, `switch ${JSON.stringify(v)}: nothing to Main`);
}
""")

    def test_a_timeout_and_a_withdraw_end_normally_with_a_timeout_row(self):
        scenario("decision-timeout", r"""
fresh();
script.timeoutAsks = new Set(['decision']);
const r = await runAsync('decision', base(), 'tr1');
same(decodeRet(r.result), { outcome: 'timeout', key: 'k1', choice: '' }, 'timeout result');
const rows = decRows();
same(rows.map((x) => x.outcome), ['opened', 'timeout'], 'rows');
if (typeof rows[1].waitMs !== 'number') fail('waitMs on the timeout row');
same(toThread(REPLY).length, 0, 'no reply on a timeout');
if (rows.some((x) => x.outcome === 'answered')) fail('answered row on a timeout');
// withdraw
fresh();
const s = await sim.start('k1', base());
same((await sim.withdraw(s.runId, 'decision')).code, 0, 'withdraw');
same(sim.result(s.runId), { outcome: 'timeout', key: 'k1', choice: '' }, 'withdraw result');
same(decRows().map((x) => x.outcome), ['opened', 'timeout'], 'withdraw rows');
same(toThread(REPLY).length, 0, 'no reply on a withdraw');
""")

    def test_a_failed_reply_is_a_separate_row_and_no_outcome_ends_in_failed(self):
        scenario("decision-reply-failed", r"""
fresh();
setFail([REPLY]);
const s = await sim.start('k1', base());
await sim.signal(s.runId, 'decision', 'a-1', '{"choice":"pick","reason":"go"}');
const rows = decRows();
same(rows.map((x) => x.outcome), ['opened', 'answered', 'reply-undelivered'], 'the answered row is already there, then the failure');
if (!rows[2].detail) fail('no detail on reply-undelivered');
same(sim.result(s.runId).outcome, 'answered', 'the run still ends answered');
for (const x of logRows()) if (String(x.outcome).endsWith('-failed') && x.stage === 'decision') fail(`a decision row ends in -failed: ${x.outcome}`);
// no reply thread: a row, no send to an empty id
fresh();
delete process.env.AGENT_COORDINATOR_THREAD_ID;
const t = await sim.start('k1', base({ replyThreadId: '' }));
await sim.signal(t.runId, 'decision', 'a-1', '{"choice":"pick"}');
same(decRows().map((x) => [x.outcome, x.detail]), [['opened', undefined], ['answered', undefined], ['reply-undelivered', 'no reply thread id']], 'no reply thread id');
same(calls().length, 0, 'nothing sent anywhere');
""")

    def test_the_same_key_is_the_same_run_also_after_it_ended(self):
        scenario("decision-double-start", DOUBLE % "true" + r"""
// an ended run: the same key returns it and opens no new card
const q = sim.questions('decision')[0];
await sim.signal(a.runId, q.name, 'x-1', '{"choice":"pick"}');
const again = await sim.start('k1', base());
same([again.existing, again.ended, again.runId], [true, true, a.runId], 'an ended key');
same([sim.questions('decision').length, script.openCards.length], [0, 1], 'no new card');
""")

    def test_seeded_fault_skipping_the_reply_step_fails_the_happy_path(self):
        src = workflow_source("decision.ts")
        anchor = "const res = yield* Effect.promise(() => sendToThread(runCommand, replyThreadId, given.text));"
        self.assertIn(anchor, src, "the seeded fault's anchor moved: update the test")
        mutant = src.replace(anchor, 'const res = { ok: true, detail: "" };')
        scenario("decision-seeded-real-reply", HAPPY)
        with self.assertRaisesRegex(AssertionError, "the reply thread got"):
            scenario("decision-seeded-no-reply", "useSource(" + json.dumps(mutant) + ");\n" + HAPPY)

    def test_seeded_fault_a_double_start_with_the_same_key_opens_two_cards(self):
        scenario("decision-seeded-dedupe-on", DOUBLE % "true")
        with self.assertRaisesRegex(AssertionError, "exactly one card"):
            scenario("decision-seeded-dedupe-off", DOUBLE % "false")

    def test_seeded_fault_a_check_that_accepts_any_choice_fails_the_bad_choice_table(self):
        src = workflow_source("decision.ts")
        anchor = 'const choiceValid = typeof given === "string" && choices.some((c) => c.value === given);'
        self.assertIn(anchor, src, "the seeded fault's anchor moved: update the test")
        mutant = src.replace(anchor, 'const choiceValid = typeof given === "string";')
        with self.assertRaisesRegex(AssertionError, "choice not on the card"):
            scenario("decision-seeded-any-choice", "useSource(" + json.dumps(mutant) + ");\n" + TABLE)

    def test_judge_answer_handles_every_kind_of_signalled_value(self):
        scenario("decision-judge", r"""
const cs = decMod.normaliseChoices(['pick', { value: 'merge', requireReason: true }]);
for (const v of [null, undefined, 3, true, [], {}, { choice: ['pick'] }, { choice: {} }, '', 'pick ']) {
  const j = decMod.judgeAnswer(v, cs);
  same([j.choice, j.choiceValid], ['other', false], `judgeAnswer(${JSON.stringify(v)})`);
}
same(decMod.judgeAnswer({ choice: 'pick', reason: 7 }, cs).hasReason, false, 'a non-string reason is no reason');
same(decMod.judgeAnswer('merge', cs).reasonMissing, true, 'a bare string that needs a reason');
// answeredBy missing on a non-object answer: the row says ''
const { rows } = await answerWith('"pick"');
same(rows.find((x) => x.outcome === 'answered').answeredBy, '', 'answeredBy of a bare string answer');
// an answer from the page carries the page user's name
const page = await answerWith('{"choice":"pick"}', {}, 'Michael');
same(page.rows.find((x) => x.outcome === 'answered').answeredBy, 'Michael', 'answeredBy');
""")

    def test_static_checks(self):
        src = workflow_source("decision.ts")
        self.assertNotRegex(src, r"\bagent(\.try)?\(", "decision has no model step")
        self.assertNotRegex(src, r"""outcome:\s*["'`][\w-]*-failed""", "no outcome ends in -failed")
        self.assertNotRegex(src, r"""["'][\w-]*-failed["']""")
        self.assertRegex(src, r"asks:\s*\{\s*decision:")
        self.assertNotIn("triggers", src, "decision runs only when started: no schedule")
        self.assertEqual({k: v for k, v in ask_ban.scan_tree(REPO).items() if "decision" in str(k)}, {}, "a bare ask in decision.ts")


if __name__ == "__main__":
    unittest.main()
