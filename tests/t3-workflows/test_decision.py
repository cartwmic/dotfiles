#!/usr/bin/env python3
"""The decision workflow (dot_t3/workflows/decision.ts): one decision for the owner is one T3 question card of kind `decision`.

The workflow runs against the strict stand-in for the T3 runtime (harness_lib.py) driven by a scripted T3 (`sim`) that does what T3 does around a card:
`start --key` (the same key is the same run), `questions --kind` (the open cards, in the shape `t3 workflow questions --json` prints), `signal --run --wait --id <value>`
(resumes the run from its journal) and `withdraw`. `sim.signal` answers as T3 0.1.16 does (proved with a probe): a right signal prints `Delivered.`; the same `--id` again prints `Already delivered.`; a wrong `--wait` name
or an ended run prints `Kept until a run waits for it.` (exit 0, the card stays open); a choice not on the card, a requireReason choice with no reason and a value that is not JSON are refused at signal time (exit 1,
nothing reaches the workflow); `answeredBy` is the title of the signalling thread, never what the caller wrote. The workflow's own checks of a bad answer stay as defence in depth and are driven past T3 on purpose
(`answerPast`). The answer commands are not written here: they are read out of canonical/skills/main-inbox/SKILL.md and the help of `decision-open` and `decision-answer`, and run. `t3 thread send` is a recorder, so no run ever messages a real thread. The seeded faults prove the checks can fail.

    python3 tests/t3-workflows/test_decision.py
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import unittest
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ask_ban  # noqa: E402
from harness_lib import REPO, run_harness, workflow_source  # noqa: E402

sys.path.insert(0, str(REPO / "tests/support"))
import t3_store  # noqa: E402

OLD_VERSION = REPO / "tests/t3-workflows/fixtures/decision-5a32f248d.ts.txt"


def rule_spans(source, marker):
    """Read the commands the agent actually receives, including the here-document terminators."""
    text = (REPO / "dot_local/share/agent-harness" / source).read_text()
    paragraph, = (p for p in text.split("\n\n") if marker in p)
    return re.findall(r"`([^`]+)`", paragraph)


def one_span(spans, start, exact=False):
    found = [x for x in spans if (x == start if exact else x.startswith(start))]
    assert len(found) == 1, f"expected exactly one span {'equal to' if exact else 'starting'} {start!r}, got {len(found)}"
    return found[0]


def rule_commands():
    """The answer and start commands from their canonical sources: the send command of the main-inbox skill and the decision CLI --help text."""
    p26 = rule_spans("canonical/skills/main-inbox/SKILL.md", "decision-answer send --run <runId>")
    open_help = subprocess.check_output(["python3", str(REPO / "dot_local/bin/executable_decision-open"), "--help"], text=True).splitlines()
    ans_help = subprocess.check_output(["python3", str(REPO / "dot_local/bin/executable_decision-answer"), "--help"], text=True).splitlines()
    stripped_open = [line.strip() for line in open_help]
    stripped_ans = [line.strip() for line in ans_help]
    off = rule_spans("canonical/skills/main-inbox/SKILL.md", "When the decision inbox is switched off")
    return {
        "linkedSend": one_span(off, "t3_thread_send", True),
        "p26": {"send": one_span(p26, "decision-answer send --run <runId>"), "close": one_span(p26, "DECISION_NOTE_END", True)},
        "c16": {
            "open": one_span(stripped_open, "decision-open <<'DECISION_INPUT_END'", True), "close": one_span(stripped_open, "DECISION_INPUT_END", True),
            "json": one_span(stripped_open, '{"key":'), "gate": one_span(stripped_ans, "decision-answer send --run <run id>"),
        },
    }

SETUP = r"""
runScenario(async () => {
const MAIN = 'a6ef7baf-c273-4a3e-91f8-535cef4d7aaf';
const REPLY = 'reply-thread';
const DEC_SRC = path.join(wfDir, 'decision.ts');
const RULES = __RULES__;
const SCRIPTS = __SCRIPTS__;
const BY = '\n(answered by Decision inbox: test)';   // the signalling thread's title, on its OWN trailing line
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
  if (process.argv[2] === 'environment') {
    if (process.env.TEST_LINK === 'error') process.exit(7);
    if (process.env.TEST_LINK === 'invalid') return console.log('invalid');
    console.log(JSON.stringify([{environmentId: 'other-home', status: process.env.TEST_LINK || 'reachable'}]));
    return;
  }
  const id = process.argv[4];
  fs.appendFileSync(${JSON.stringify(flog)}, JSON.stringify({ id, args: process.argv.slice(2), stdin: inp }) + '\\n');
  if (JSON.parse(fs.readFileSync(${JSON.stringify(ffail)}, 'utf8')).includes(id)) { process.stderr.write('Thread ' + id + ' was not found.\\n'); process.exit(1); }
  process.exit(0);
});
`, { mode: 0o755 });
process.env.ASK_OWNER_T3_BIN = path.join(fdir, 't3');
// T3's own record, which the workflow reads before it sends. `record` fills it with messages that arrived.
const recordDb = path.join(fdir, 'record.sqlite');
const record = (sent) => makeT3Db(recordDb, { messages: sent.map((c, i) => ({ id: `m${i}`, thread: c.id, role: 'user', at: Date.now(), text: c.stdin })) });
// open-items --match, which forward-gate runs on every answered card (step 3). A stand-in: its stdout and exit come from two files a test sets (default: no match, exit 0),
// and each call is logged with its argv and stdin. Set as OPEN_ITEMS_BIN, so no run reaches the host's open-items.
const mdir = fs.mkdtempSync(path.join(tmpRoot, 'match-'));
const mout = path.join(mdir, 'out.txt');
const mcode = path.join(mdir, 'code.txt');
const mlog = path.join(mdir, 'calls.jsonl');
fs.writeFileSync(mout, '{}');
fs.writeFileSync(mcode, '0');
fs.writeFileSync(path.join(mdir, 'open-items'), `#!${process.execPath}
const fs = require('fs');
let inp = '';
process.stdin.on('data', (d) => { inp += d; }).on('end', () => {
  fs.appendFileSync(${JSON.stringify(mlog)}, JSON.stringify({ args: process.argv.slice(2), stdin: inp }) + '\\n');
  process.stdout.write(fs.readFileSync(${JSON.stringify(mout)}, 'utf8'));
  process.exit(Number(fs.readFileSync(${JSON.stringify(mcode)}, 'utf8')));
});
`, { mode: 0o755 });
process.env.OPEN_ITEMS_BIN = path.join(mdir, 'open-items');
// A second `t3` that records its argv and answers as T3 does for the commands the rules run (start: a waiting run; questions: none open;
// signal: delivered). It is first on PATH; the decision commands are linked into the same folder and call it through DECISION_T3_BIN.
const rdir = fs.mkdtempSync(path.join(tmpRoot, 'rule-t3-'));
const rlog = path.join(rdir, 'argv.jsonl');
// decision-open checks open-items --match first: a stand-in that matches no gate keeps the rule commands to their one t3 call (nothing reaches host state).
const openItemsStub = path.join(rdir, 'open-items-stub');
fs.writeFileSync(openItemsStub, "#!/bin/sh\necho '{}'\n", { mode: 0o755 });
fs.writeFileSync(path.join(rdir, 't3'), `#!${process.execPath}
const a = process.argv.slice(2);
require('fs').appendFileSync(${JSON.stringify(rlog)}, JSON.stringify(a) + '\\n');
if (process.env.RULE_T3_EXIT === '1') { process.stderr.write('t3: refused\\n'); process.exit(1); }   // RULE_T3_EXIT=1 plays T3 refusing the command
if (a[1] === 'start') process.stdout.write(JSON.stringify({ run: { id: 'run-k', status: 'waiting', endedAt: null }, steps: [] }) + '\\n');
else if (a[1] === 'questions') {
  const start = JSON.parse(require('fs').readFileSync(${JSON.stringify(rlog)},'utf8').split('\\n')[0]);
  process.stdout.write(JSON.stringify([{runId:'run-k',name:'decision',request:{data:JSON.parse(start[start.indexOf('--input')+1])}}]));
}
else process.stdout.write('Delivered.\\n');
process.exit(0);
`, { mode: 0o755 });
for (const name of ['decision-answer', 'decision-open']) fs.symlinkSync(path.join(SCRIPTS, `executable_${name}`), path.join(rdir, name));
const strays = () => fs.readdirSync('/tmp').filter((f) => f.startsWith('decision-note.') || f.startsWith('decision-input.')).sort();
// Runs a command text exactly as a shell would run it from a rule, with the recording t3 first on PATH. Returns the argv t3 got; fails if the command left its temp file behind.
// With `refuse` set the recording t3 exits 1 (T3 refusing); the command's own exit status must then be non-zero too (the rules end `; rc=$?; rm -f "$F"; (exit "$rc")`, a subshell exit so a harness that keeps one shell open between commands is not closed), and the temp file must still be gone. The command is followed by `echo STILL-OPEN:$?` in the same shell: it must run (the shell was not closed) and show the command's status.
const runRuleCommandStatus = (command, refuse = false) => {
  fs.writeFileSync(rlog, '');
  const before = strays();
  const env = { ...process.env, STEWARD_HOSTNAME: 'desktop', PATH: `${rdir}:${process.env.PATH}`, RULE_T3_EXIT: refuse ? '1' : '0', DECISION_T3_BIN: path.join(rdir, 't3'), OPEN_ITEMS_BIN: openItemsStub, DECISION_CLI_LOG: path.join(rdir, 'cli.jsonl'), XDG_STATE_HOME: rdir };
  delete env.T3CODE_CLI_PATH;
  const res = require('node:child_process').spawnSync('bash', ['-c', `${command}\necho "STILL-OPEN:$?"`], { encoding: 'utf8', env });
  const after = strays();
  if (after.join() !== before.join()) fail(`the command left a temp file behind: ${after.filter((f) => !before.includes(f))}`);
  const got = fs.readFileSync(rlog, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l));
  if (got[0]?.[1] === 'start' && !refuse) same(got.pop(),['workflow','questions','--kind','decision','--json'],'check the open question');
  if (got.length !== 1) fail(`the command called t3 ${got.length} times: ${command.slice(0, 200)} STDERR ${res.stderr} STATUS ${res.status}`);
  const open = /STILL-OPEN:(\d+)\s*$/.exec(res.stdout || '');
  if (!open) fail(`the command closed the shell it ran in (no STILL-OPEN after it): ${JSON.stringify(res.stdout)}`);
  return { status: Number(open[1]), argv: got[0] };
};
const runRuleCommand = (command) => {
  const r = runRuleCommandStatus(command);
  if (r.status !== 0) fail(`the command exited ${r.status} when t3 succeeded`);
  return r.argv;
};
const fill = (text, vars) => Object.entries(vars).reduce((t, [k, v]) => t.split(`<${k}>`).join(v), text);
// The answer command of canonical/skills/main-inbox/SKILL.md: the note through the heredoc, then the signal. Returns what the signal got as its arguments.
const answerArgs = (choice, note, runId = 'run-x', name = 'decision', n = 1) => {
  const r = RULES.p26;
  const argv = runRuleCommand(`${fill(r.send, { runId, name, n: String(n), choice })}\n${note}\n${r.close}`);
  const at = (flag) => argv[argv.indexOf(flag) + 1];
  return { run: at('--run'), wait: at('--wait'), id: at('--id'), value: argv[argv.length - 1] };
};
const calls = () => (fs.existsSync(flog) ? fs.readFileSync(flog, 'utf8').trim().split('\n').filter(Boolean).map((l) => { const c = JSON.parse(l); const jobs = (/^Job: .*\nSeat: .*\n|\nJob: .*\nSeat: .*\s*$/.exec(c.stdin) ?? [''])[0]; return { ...c, jobs, stdin: c.stdin.replace(jobs, '') }; }) : []);
const toThread = (id) => calls().filter((c) => c.id === id);
const isNewCard = (c) => c.stdin.startsWith('New decision: ');
const newCards = (id) => toThread(id).filter(isNewCard);      // the messages about a new card that a thread got
const besides = (id) => toThread(id).filter((c) => !isNewCard(c)); // and everything else it got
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
  finally { script.replayJournal = null; script.hasRawAnswer = false; script.rawAnswer = undefined; script.timeoutAsks = new Set(); }
};
// What T3 0.1.16 does at `t3 workflow signal` (proved with a probe). Exit 1 and nothing delivered for: non-JSON, a choice that is not on the card, a requireReason choice with no reason. A wrong --wait name or an ended run
// prints `Kept until a run waits for it.` and exits 0 (the card stays open). The same --id again prints `Already delivered.`. A delivered answer reaches the workflow with `answeredBy` (the signalling thread's title) stamped by T3.
// ASSUMPTION (not probed): a value that is not an object with a string `choice` does not fit the card either and is refused the same way.
// `opts.force` skips the card checks: it stands for an answer that got past T3 (the workflow's own checks are defence in depth), so a test can drive it.
sim.signal = async (runId, wait, id, text, opts = {}) => {
  const rec = recs.find((r) => r.id === runId);
  if (!rec) return { code: 1, stderr: 'no such run' };
  let value;
  try { value = JSON.parse(text); } catch { return { code: 1, stdout: '', stderr: 'The value is not valid JSON.' }; }
  if (rec.ids.has(id)) return { code: 0, stdout: 'Already delivered.' };
  if (rec.ended || !rec.card || rec.card.name !== wait) return { code: 0, stdout: 'Kept until a run waits for it.' };
  if (!opts.force) {
    const choices = rec.card.opts.choices || [];
    const isObj = typeof value === 'object' && value !== null && !Array.isArray(value);
    const picked = isObj && typeof value.choice === 'string' ? choices.find((c) => c.value === value.choice) : undefined;
    if (!picked) return { code: 1, stdout: '', stderr: `The value does not fit what ${wait} waits for. Choices: ${choices.map((c) => c.value).join(', ')}.` };
    if (picked.requireReason === true && !(typeof value.reason === 'string' && value.reason.trim() !== '')) return { code: 1, stdout: '', stderr: `"${picked.value}" needs a reason. Send one with the answer.` };
  }
  rec.ids.add(id);
  await resume(rec, () => { script.hasRawAnswer = true; script.rawAnswer = value; });
  return { code: 0, stdout: 'Delivered.' };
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
  fs.writeFileSync(flog, ''); setFail([]); record([]);
  process.env.ASK_OWNER_T3_DB = recordDb;
  fs.writeFileSync(mout, '{}'); fs.writeFileSync(mcode, '0'); fs.writeFileSync(mlog, '');
  fs.rmSync(path.join(tmpState, 'agent-ops', 'workflows.jsonl'), { force: true });
  script.store.clear(); script.openCards.length = 0; asks.length = 0; script.timeoutAsks = new Set(); script.suspendAt = null; script.replayJournal = null; script.hasRawAnswer = false;
  sim.dedupe = true;
  process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
  process.env.T3CODE_THREAD_ID = 'signalling-thread'; script.threadTitles = {};   // the thread that signals; its title is `answeredBy` (default 'Decision inbox: test')
};
const base = (over = {}) => ({ key: 'k1', decision: 'Merge PR 12?', recommendation: 'merge', choices: ['pick', { value: 'merge', requireReason: true }], links: [{ label: 'PR', url: 'https://example.test/pr/12' }], replyThreadId: REPLY, urgent: false, ...over });
// Start one decision and answer it with a signalled value (a JSON text); returns the rows, the lines the reply thread got and the run's result. `title` is the title of the signalling thread.
// `force` sends it past T3's own checks (see sim.signal); without it a bad answer is refused and the call fails here.
const answerWith = async (text, over = {}, title = null, force = false) => {
  fresh();
  if (title !== null) script.threadTitles['signalling-thread'] = title;
  const s = await sim.start('k1', base(over));
  const q = sim.questions('decision')[0];
  const r = await sim.signal(s.runId, q.name, `ans-${s.runId}-1`, text, { force });
  same([r.code, r.stdout], [0, 'Delivered.'], `signal ${text}`);
  return { rows: decRows(), lines: toThread(over.replyThreadId ?? REPLY).map((c) => c.stdin), result: sim.result(s.runId), runId: s.runId };
};
const answerPast = (text, over = {}, title = null) => answerWith(text, over, title, true);
// The value that command builds for a note (run from the rule's own text).
const answerValue = (choice, note) => answerArgs(choice, note).value;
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
    return run_harness(name, SETUP.replace("__RULES__", json.dumps(rule_commands())).replace("__SCRIPTS__", json.dumps(str(REPO / "dot_local/bin"))) + prefix + body + TAIL)


HAPPY = r"""
fresh();
const s = await sim.start('k1', base());
same([s.existing, s.ended], [false, false], 'start');
const qs = sim.questions('decision');
if (qs.length !== 1) fail(`expected exactly one card, got ${qs.length}`);
const q = qs[0];
same([q.kind, q.name], ['decision', 'decision'], 'the card kind and ask name');
for (const want of ['Merge PR 12?', 'Recommendation: merge']) if (!q.request.title.includes(want)) fail(`title lacks ${want}: ${q.request.title}`);
if (q.request.title.startsWith('k1:')) fail(`title should not start with machine key: ${q.request.title}`);
same(q.request.data.choices.map((c) => c.value), ['pick', 'merge', 'dismissed', 'other'], 'choices on the card = the caller\'s plus dismissed and other');
same(q.request.data.choices.map((c) => c.requireReason === true), [false, true, false, true], 'which choices need a reason');
same(q.request.choices, q.request.data.choices, 'the card choices are the data choices');
same(q.request.links, [{ label: 'PR', url: 'https://example.test/pr/12' }], 'links');
same([q.request.data.key, q.request.data.decision, q.request.data.recommendation, q.request.data.replyThreadId, q.request.data.urgent], ['k1', 'Merge PR 12?', 'merge', REPLY, false], 'data');
same([newCards('coord-thread').length, besides('coord-thread').length], [1, 0], 'the Coordinator gets the new-card message and no second notice (notify: false)');
if (q.request.title.includes('NOT NOTIFIED')) fail(`the title says NOT NOTIFIED: ${q.request.title}`);
const notified = logRows().filter((x) => x.stage === 'ask-owner');
same(notified.map((x) => [x.outcome, x.ask, x.notified, x.notifyOff]), [['ask-notified', 'decision', false, true]], 'the wrapper row the watchdog counts as a wait is still written, with no notify-skipped or notify-failed beside it');
const r = await sim.signal(q.runId, q.name, `ans-${q.runId}-1`, '{"choice":"pick","reason":"because"}');
same([r.code, r.stdout], [0, 'Delivered.'], 'signal');
same(script.journal.reply.release, true, 'a delivered answer releases its board waits');
const lines = toThread(REPLY).map((c) => c.stdin);
if (lines.length !== 1 || lines[0] !== 'Decision k1: pick. because' + BY) fail(`the reply thread got ${JSON.stringify(lines)}`);
if (!/^Job: as reply-thread at \S+Z\nSeat: as reply-thread\n$/.test(toThread(REPLY)[0].jobs)) fail(`no job above the answer: ${toThread(REPLY)[0].jobs}`);
same(toThread('coord-thread').length, 1, 'the Coordinator is told once: when the card opens, not again on the answer');
same(toThread(MAIN).length, 0, 'Main is not woken');
same(sim.questions('decision').length, 0, 'the card is closed');
const rows = decRows();
same(rows.map((x) => x.outcome), ['opened', 'answered'], 'row order');
for (const x of rows) { same(x.workflow, 'decision', 'workflow'); same(x.run, s.runId, 'run'); same(x.key, 'k1', 'key'); }
same([rows[0].urgent, rows[0].postedIn, 'postDetail' in rows[0]], [false, 'coordinator', false], 'urgent and postedIn on opened');
const a = rows[1];
same([a.choice, a.choiceValid, a.reasonMissing, a.hasReason, a.answeredBy], ['pick', true, false, true, 'Decision inbox: test'], 'answered row');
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

# These answers never get past T3 (see REFUSED), so they are driven past it on purpose: the workflow's own checks are defence in depth.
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
// T3 stamps `answeredBy` on an answer that is an object; a bare value that got through has none
const stamped = (text) => { const v = JSON.parse(text); return typeof v === 'object' && v !== null && !Array.isArray(v); };
for (const [text, raw, reason] of bad) {
  const { rows, lines, result } = await answerPast(text);
  const a = rows.find((x) => x.outcome === 'answered');
  if (!a) fail(`${text}: no answered row`);
  same([a.choice, a.choiceValid, a.rawChoice, a.reasonMissing], ['other', false, raw, false], `choice not on the card: row for ${text}`);
  same(lines.length, 1, `${text}: one reply`);
  const want = `Decision k1: other. NOT A LISTED CHOICE "${raw}"${reason ? `: ${reason}` : ''}. Ask Michael what he meant before acting.${stamped(text) ? BY : '\n(answered by unknown)'}`;
  if (lines[0] !== want) fail(`choice not on the card: the reply for ${text} is ${JSON.stringify(lines[0])}, wanted ${JSON.stringify(want)}`);
  if (/^Decision k1: (yse|PICK)\./.test(lines[0])) fail(`the reply passes on a bad choice as a real one: ${lines[0]}`);
  same(result, { outcome: 'answered', key: 'k1', choice: 'other' }, `${text}: result`);
  same(script.journal.reply.release, false, 'an unlisted answer does not free work');
}
// a bare JSON string that IS a listed choice is read as that choice
{
  const { rows, lines } = await answerPast('"pick"');
  const a = rows.find((x) => x.outcome === 'answered');
  same([a.choice, a.choiceValid, a.hasReason, lines], ['pick', true, false, ['Decision k1: pick.\n(answered by unknown)']], 'a bare string that is a listed choice (no answeredBy: T3 stamps objects)');
}
"""

# T3 pauses the run on a link that is not { label, url } with a non-blank label and an http or https url (the stand-in throws the same words); decision.ts drops such a link first and says so in `opened`.
LINKS = r"""
const PR = { label: 'PR', url: 'https://example.test/pr/12' };
fresh();
await sim.start('k1', base({ links: [PR, { label: 'thread', url: 't3-thread://abc' }, { label: '   ', url: 'https://a.test/x' }, { label: 'rel', url: '/x/y' }, { label: 'ftp', url: 'ftp://h/f' }, { label: 'http', url: 'http://a.test/y' }] }));
let q = sim.questions('decision')[0];
if (!q) fail('a t3-thread:// link must not stop the card from opening');
same(q.request.links, [PR, { label: 'http', url: 'http://a.test/y' }], 'only the usable links reach the card');
same(decRows().find((x) => x.outcome === 'opened').droppedLinks, 4, 'the opened row says how many links were dropped');
// malformed urls that a loose check lets through and real T3 (URL.parse) refuses: an unclosed bracket, a port over 65535, a `^` in the host. All dropped, the card still opens; a normal url with a path, a query and port 8080 is kept.
fresh();
const GOOD = { label: 'ci', url: 'https://example.com:8080/pr/1?tab=files#diff' };
await sim.start('k1', base({ links: [{ label: 'a', url: 'https://[bad' }, { label: 'b', url: 'https://example.com:99999/pr/1' }, { label: 'c', url: 'http://a^b/c' }, GOOD] }));
q = sim.questions('decision')[0];
if (!q) fail('a malformed link must not stop the card from opening');
same(q.request.links, [GOOD], 'only the well-formed link reaches the card');
same(decRows().find((x) => x.outcome === 'opened').droppedLinks, 3, 'the three malformed links were dropped');
// a loose check also lets through hosts that real T3 (URL.parse) refuses: an all-digit label, an octet over 255, five octets
fresh();
await sim.start('k1', base({ links: [{ label: 'a', url: 'http://pr.123' }, { label: 'b', url: 'https://10.0.0.999/x' }, { label: 'c', url: 'http://1.2.3.4.5/x' }, GOOD] }));
q = sim.questions('decision')[0];
if (!q) fail('a malformed host must not stop the card from opening');
same(q.request.links, [GOOD], 'only the well-formed link reaches the card (hosts)');
same(decRows().find((x) => x.outcome === 'opened').droppedLinks, 3, 'the three bad hosts were dropped');
// every link bad: the card opens with no links at all
fresh();
await sim.start('k1', base({ links: [{ label: 'thread', url: 't3-thread://abc' }] }));
q = sim.questions('decision')[0];
same([q.request.links, decRows()[0].droppedLinks], [undefined, 1], 'no links left');
// nothing dropped: no droppedLinks field
fresh();
await sim.start('k1', base());
same('droppedLinks' in decRows()[0], false, 'no droppedLinks when none were dropped');
// the off-switch message to Main names no refused link
fresh();
script.store.set('decision-inbox', 'off');
await sim.start('k1', base({ links: [PR, { label: 'thread', url: 't3-thread://abc' }] }));
const offText = toThread(MAIN)[0].stdin;
if (offText.includes('t3-thread://')) fail(`the off notice carries a refused link: ${offText}`);
if (!offText.includes('https://example.test/pr/12')) fail('the off notice lost the good link');
"""

# What T3 refuses at signal time: nothing reaches the workflow, the card stays open, no reply is sent.
REFUSED = r"""
fresh();
const s = await sim.start('k1', base());
const q = sim.questions('decision')[0];
const NOT_FIT = /^The value does not fit what decision waits for/;
const refused = [
  ['{"choice":"yse"}', NOT_FIT], ['{"choice":"PICK"}', NOT_FIT], ['{"choice":3}', NOT_FIT], ['{"choice":null}', NOT_FIT], ['{"reason":"x"}', NOT_FIT],
  ['"yse"', NOT_FIT], ['["pick"]', NOT_FIT], ['null', NOT_FIT], ['3', NOT_FIT], ['{"choice":"yse","reason":"I meant yes"}', NOT_FIT],
  ['{"choice":"merge"}', /^"merge" needs a reason\. Send one with the answer\./], ['{"choice":"merge","reason":""}', /needs a reason/],
  ['{"choice":"other"}', /^"other" needs a reason\. Send one with the answer\./], ['{"choice":"other","reason":"   "}', /^"other" needs a reason/],
  ['choice=pick', /^The value is not valid JSON\./], ['', /not valid JSON/],
];
let n = 0;
for (const [text, want] of refused) {
  n += 1;
  const r = await sim.signal(s.runId, q.name, `ans-${s.runId}-${n}`, text);
  if (r.code !== 1) fail(`T3 must refuse ${JSON.stringify(text)} (exit 1), got ${JSON.stringify(r)}`);
  if (!want.test(r.stderr)) fail(`the refusal for ${JSON.stringify(text)} is ${JSON.stringify(r.stderr)}`);
  same(sim.questions('decision').length, 1, `the card is still open after ${JSON.stringify(text)}`);
}
same([toThread(REPLY).length, decRows().map((x) => x.outcome)], [0, ['opened']], 'a refused signal reaches nothing: no reply, no answered row');
// a listed choice with no reason is fine when it needs none, and the answer carries the signalling thread's title, never what the caller wrote
const ok = await sim.signal(s.runId, q.name, `ans-${s.runId}-${n + 1}`, '{"choice":"pick","answeredBy":"Michael","answeredAt":"1999-01-01"}');
same([ok.code, ok.stdout], [0, 'Delivered.'], 'a listed choice');
same(toThread(REPLY).map((c) => c.stdin), ['Decision k1: pick.' + BY], 'the reply names the signalling thread, not the caller\'s answeredBy');
same(decRows().find((x) => x.outcome === 'answered').answeredBy, 'Decision inbox: test', 'answeredBy is stamped, not caller-controlled');
"""


# forward-gate (step 3): a card answer about an open owner gate also reaches the gate's run, by code. COORD is the Coordinator's thread (AGENT_COORDINATOR_THREAD_ID in fresh()).
FORWARD = r"""
const GATE = 'gate-run-9:gate-ask';
const COORD = 'coord-thread';
const SEND = 'decision-answer send --run gate-run-9 --wait gate-ask --id k1-1 --choice pick --reason-stdin';
const matchFor = (out, code = 0) => { fs.writeFileSync(mout, out); fs.writeFileSync(mcode, String(code)); };
const stubCalls = () => (fs.existsSync(mlog) ? fs.readFileSync(mlog, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) : []);
const forwardRows = () => logRows().filter((x) => x.stage === 'forward-gate');
const coordLines = () => besides(COORD).map((c) => c.stdin);

// 1. route: the card's reply thread is the Coordinator. The answer arrives once (from reply) and the forward sends only the routing line.
fresh();
matchFor(JSON.stringify({ gate: GATE, rule: 'item' }));
const s1 = await sim.start('k1', base({ replyThreadId: COORD, item: 'AGENT-7' }));
const q1 = sim.questions('decision')[0];
await sim.signal(s1.runId, q1.name, `ans-${s1.runId}-1`, '{"choice":"pick","reason":"because"}');
const c1 = coordLines();
same(c1.length, 2, 'route: the Coordinator gets the reply and the routing line, nothing else');
same(toThread(COORD).map((c) => c.jobs.trim()), Array(3).fill(`Job: AGENT-7\nSeat: as ${COORD}`), 'the new card, the answer and the routing line name the item');
same(c1[0], 'Decision k1: pick. because' + BY, 'route: the answer once, from reply');
same(c1[1], `Card ${s1.runId} answers gate ${GATE} with the answer above; deliver it once with: ${SEND}`, 'route: the routing line');
same(forwardRows().map((x) => [x.outcome, x.mode, x.card, x.gate]), [['card-answer-forwarded', 'route', s1.runId, GATE]], 'route: one forwarded row');
same(stubCalls().map((c) => c.args), [['--match']], 'route: one match call');
same(JSON.parse(stubCalls()[0].stdin).runId, s1.runId, 'route: the match gets the card run id');

// 2. full: a different reply thread. The Coordinator gets the header, the send line and the answer text; a flagged answer keeps its flag and its last line.
fresh();
matchFor(JSON.stringify({ gate: GATE, rule: 'item' }));
const s2 = await sim.start('k1', base());
const q2 = sim.questions('decision')[0];
await sim.signal(s2.runId, q2.name, `ans-${s2.runId}-1`, '{"choice":"merge"}', { force: true });
const c2 = coordLines();
same(c2.length, 1, 'full: one message to the Coordinator');
const lines2 = c2[0].split('\n');
same(lines2[0], `Card ${s2.runId} answers gate ${GATE} (ask gate-ask):`, 'full: the header names the card, the gate and the ask');
same(lines2[1], SEND.replace('--choice pick', '--choice merge'), 'full: the send line');
if (!c2[0].includes('REASON MISSING')) fail(`full: the flag was lost: ${c2[0]}`);
if (!c2[0].endsWith(BY)) fail(`full: the answer does not end in its answered-by line: ${c2[0]}`);
same(toThread(REPLY).length, 1, 'full: the normal reply still goes to its own thread, once');
same(forwardRows().map((x) => x.mode), ['full'], 'full: one forwarded row, mode full');

// 3. none: nothing open matches the card. No forward row, no message.
fresh();
const s3 = await sim.start('k1', base({ replyThreadId: COORD }));
const q3 = sim.questions('decision')[0];
await sim.signal(s3.runId, q3.name, `ans-${s3.runId}-1`, '{"choice":"pick","reason":"because"}');
same(forwardRows().length, 0, 'none: no forward row');
same(coordLines().length, 1, 'none: only the reply');

// 4. failure: --match exits 1. The forward writes card-answer-forward-failed; the normal reply still goes out.
fresh();
matchFor(JSON.stringify({ gate: GATE, rule: 'item' }), 1);
const s4 = await sim.start('k1', base());
const q4 = sim.questions('decision')[0];
await sim.signal(s4.runId, q4.name, `ans-${s4.runId}-1`, '{"choice":"pick","reason":"because"}');
same(forwardRows().map((x) => [x.outcome, x.card]), [['card-answer-forward-failed', s4.runId]], 'failure: one failed row, no -failed row for the reply');
same(toThread(REPLY).map((c) => c.stdin), ['Decision k1: pick. because' + BY], 'failure: the normal reply is still sent');

// 5. failure: there is no such Coordinator thread. The row names the thread, so the measures can look for the answer there.
fresh();
matchFor(JSON.stringify({ gate: GATE, rule: 'item' }));
setFail([COORD]);
const s5 = await sim.start('k1', base());
const q5 = sim.questions('decision')[0];
await sim.signal(s5.runId, q5.name, `ans-${s5.runId}-1`, '{"choice":"pick","reason":"because"}');
same(forwardRows().map((x) => [x.outcome, x.thread]), [['card-answer-forward-failed', COORD]], 'failed send: a failed row');
same(toThread(REPLY).length, 1, 'failed send: the reply still goes out');

// 6. one thread under two spellings: the reply thread is the Coordinator with `mcp:` in front. The answer is there once, so only the routing line follows.
fresh();
matchFor(JSON.stringify({ gate: GATE, rule: 'item' }));
const s6 = await sim.start('k1', base({ replyThreadId: `mcp:${COORD}` }));
await sim.signal(s6.runId, 'decision', `ans-${s6.runId}-1`, '{"choice":"pick","reason":"because"}');
same([toThread(`mcp:${COORD}`).length, coordLines().length, coordLines()[0].includes('with the answer above')], [1, 1, true], 'mcp: form: the answer once, then the routing line');

// 7. the reply never reached the Coordinator: the forward carries the answer itself and does not point at one above.
fresh();
matchFor(JSON.stringify({ gate: GATE, rule: 'item' }));
setFail([`mcp:${COORD}`]);
const s7 = await sim.start('k1', base({ replyThreadId: `mcp:${COORD}` }));
await sim.signal(s7.runId, 'decision', `ans-${s7.runId}-1`, '{"choice":"pick","reason":"because"}');
same([coordLines().length, coordLines()[0].endsWith('Decision k1: pick. because' + BY)], [1, true], 'the forward carries the answer');

// 8. the owner waved the card away: no answer to deliver, so the gate is left waiting.
fresh();
matchFor(JSON.stringify({ gate: GATE, rule: 'item' }));
const s8 = await sim.start('k1', base({ replyThreadId: COORD }));
await sim.signal(s8.runId, 'decision', `ans-${s8.runId}-1`, '{"choice":"dismissed"}');
same([coordLines(), forwardRows().length], [['Decision k1: dismissed.' + BY], 0], 'a dismissed card says so once and gives the gate no answer');
"""

# T3 restarts in the middle of the reply step, so the step runs again from its start and cannot know whether it already sent the answer. T3's own record decides.
RESTART = r"""
for (const [choice, wantRelease] of [['pick', true], ['dismissed', false]]) {
  fresh();
  const s = await sim.start('k1', base());
  await sim.signal(s.runId, 'decision', 'a-1', JSON.stringify({ choice }));
  const rec = recs.find((r) => r.id === s.runId);
  const { reply, 'forward-gate': forward, ...journal } = JSON.parse(JSON.stringify({ ...rec.journal, ...script.journal }));
  delete journal['log-answered'].release;
  record(toThread(REPLY));
  await resume({ ...rec, journal, ended: false }, () => {});
  same([script.journal.reply.ok, script.journal.reply.release], [true, wantRelease], `pre-install log-answered without release (${choice})`);
}
for (const [what, recordIs, sends, warned] of [
  ['the record shows the answer', () => record(toThread(REPLY)), 1, 0],
  ['the record shows the answer inside a message that somebody passed on', () => record(toThread(REPLY).map((c) => ({ ...c, stdin: `Passed on by the Coordinator:\n${c.stdin}` }))), 1, 0],
  ['the record does not show it', () => {}, 2, 0],
  ['the record cannot be read: not sent again, and one thread is told to look', () => { process.env.ASK_OWNER_T3_DB = path.join(fdir, 'no-such.sqlite'); }, 1, 1],
]) {
  fresh();
  const s = await sim.start('k1', base());
  await sim.signal(s.runId, 'decision', 'a-1', '{"choice":"pick"}');
  const rec = recs.find((r) => r.id === s.runId);
  const { reply, 'forward-gate': forward, ...journal } = JSON.parse(JSON.stringify({ ...rec.journal, ...script.journal }));
  if (!reply || !forward) fail('the answered run should have journaled reply and forward-gate');
  recordIs();
  await resume({ ...rec, journal, ended: false }, () => {});
  same([toThread(REPLY).length, besides('coord-thread').length, toThread(MAIN).length], [sends, warned, 0], what);
  same(decRows().slice(2).map((x) => [x.outcome, x.told]), warned ? [['reply-unconfirmed', [{ thread: 'coord-thread', state: 'delivered' }]]] : [], `${what}: rows`);
}
// The answer was refused, the Coordinator could not be reached, and Main was told. Then the restart: the Coordinator can be reached again and the refusal reads differently, but only Main passes the answer on.
fresh();
const m = await sim.start('k1', base());
setFail([REPLY, 'coord-thread']);
await sim.signal(m.runId, 'decision', 'a-1', '{"choice":"pick"}');
const mrec = recs.find((r) => r.id === m.runId);
const { reply: _r, 'forward-gate': _f, ...mjournal } = JSON.parse(JSON.stringify({ ...mrec.journal, ...script.journal }));
const warnings = toThread(MAIN);
same(warnings.length, 1, 'before the restart Main was told');
record(warnings.map((c) => ({ ...c, stdin: c.stdin.replace(/ \(.*?\)\. /, ' (another reason). ') })));
setFail([]);
const sentBefore = [REPLY, 'coord-thread', MAIN].map((id) => toThread(id).length);
await resume({ ...mrec, journal: mjournal, ended: false }, () => {});
same([REPLY, 'coord-thread', MAIN].map((id) => toThread(id).length), sentBefore, 'after the restart nobody hears it again: not the waiting thread, which can be reached now, and nobody else');
same(decRows().filter((x) => x.outcome.startsWith('reply-')).map((x) => [x.outcome, x.told.filter((t) => t.state === 'delivered')]), [['reply-undelivered', [{ thread: MAIN, state: 'delivered' }]], ['reply-unconfirmed', [{ thread: MAIN, state: 'delivered' }]]], 'both rows name Main');
// The same, and after the restart T3's record cannot be read. The log says that Main was asked, so only Main is asked again, or nobody else could be sure that the lead hears it once.
fresh();
const u = await sim.start('k1', base());
setFail([REPLY, 'coord-thread']);
await sim.signal(u.runId, 'decision', 'a-1', '{"choice":"pick"}');
const urec = recs.find((r) => r.id === u.runId);
const { reply: _r2, 'forward-gate': _f2, ...ujournal } = JSON.parse(JSON.stringify({ ...urec.journal, ...script.journal }));
setFail([]);
process.env.ASK_OWNER_T3_DB = path.join(fdir, 'no-such.sqlite');
const heardBefore = [REPLY, 'coord-thread', MAIN].map((id) => toThread(id).length);
await resume({ ...urec, journal: ujournal, ended: false }, () => {});
same([REPLY, 'coord-thread', MAIN].map((id, i) => toThread(id).length - heardBefore[i]), [0, 0, 1], 'an unreadable record: only Main is asked again');
same(decRows().at(-1).told, [{ thread: MAIN, state: 'delivered' }], 'and the row names Main');

// The restart comes while the card opens, after T3 took the message and before the step was saved. Each thread is searched for its own message.
for (const [what, failing, recordIs, posts] of [
  ['the record shows the message in the Coordinator\'s thread', [], () => record(toThread('coord-thread')), [1, 0]],
  ['the record shows it in another thread only, so it is posted again', [], () => record(toThread('coord-thread').map((c) => ({ ...c, id: MAIN }))), [2, 0]],
  ['the record cannot be read, so it is posted again', [], () => { process.env.ASK_OWNER_T3_DB = path.join(fdir, 'no-such.sqlite'); }, [2, 0]],
  ['the Coordinator could not be reached and Main was told', ['coord-thread'], () => record(toThread(MAIN)), [2, 1]],
]) {
  fresh();
  setFail(failing);
  const s = await sim.start('k1', base());
  await sim.signal(s.runId, 'decision', 'a-1', '{"choice":"pick"}');
  const rec = recs.find((r) => r.id === s.runId);
  const { 'log-opened': opened, ...journal } = JSON.parse(JSON.stringify({ ...rec.journal, ...script.journal }));
  if (!opened) fail('the run should have journaled log-opened');
  recordIs();
  await resume({ ...rec, journal, ended: false }, () => {});
  same([newCards('coord-thread').length, newCards(MAIN).length], posts, `log-opened: ${what}`);
}
// The same with the inbox off: the question is one chat message, and Main forwards the answer.
fresh();
script.store.set('decision-inbox', 'off');
const off = await sim.start('k1', base());
const offRec = recs.find((r) => r.id === off.runId);
record(toThread(MAIN));
await resume({ ...offRec, journal: {}, ended: false }, () => {});
same(toThread(MAIN).length, 1, 'off: the question is posted once');
"""

# forward-gate with no Coordinator thread id: the gate matches, but nothing can be sent. One failed row, no forward message, the normal reply still goes out.
FORWARD_NO_COORDINATOR = r"""
const GATE = 'gate-run-9:gate-ask';
const REPLY_TEXT = 'Decision k1: pick. because' + BY;
const matchFor = (out, code = 0) => { fs.writeFileSync(mout, out); fs.writeFileSync(mcode, String(code)); };
const forwardRows = () => logRows().filter((x) => x.stage === 'forward-gate');
fresh();
delete process.env.AGENT_COORDINATOR_THREAD_ID;
fs.rmSync(path.join(tmpState, 'agent-ops', 'coordinator-thread-id'), { force: true });
matchFor(JSON.stringify({ gate: GATE, rule: 'item' }));
const s = await sim.start('k1', base());
const q = sim.questions('decision')[0];
await sim.signal(s.runId, q.name, `ans-${s.runId}-1`, '{"choice":"pick","reason":"because"}');
same(forwardRows().map((x) => [x.outcome, x.card, x.detail]), [['card-answer-forward-failed', s.runId, 'no coordinator thread id']], 'no coordinator id: one failed row with the reason');
same(calls().filter((c) => String(c.stdin || '').includes('decision-answer send')).length, 0, 'no coordinator id: no forward message to any thread');
same(toThread(REPLY).map((c) => c.stdin), [REPLY_TEXT], 'no coordinator id: the normal reply still goes out');
"""

# Replay: a run journaled before step 3 (every step up to reply, no forward-gate) resumes with no mismatch, runs forward-gate once and sends no second reply.
FORWARD_REPLAY = r"""
const GATE = 'gate-run-9:gate-ask';
const COORD = 'coord-thread';
const matchFor = (out, code = 0) => { fs.writeFileSync(mout, out); fs.writeFileSync(mcode, String(code)); };
const stubCalls = () => (fs.existsSync(mlog) ? fs.readFileSync(mlog, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) : []);
const forwardRows = () => logRows().filter((x) => x.stage === 'forward-gate');
fresh();
matchFor(JSON.stringify({ gate: GATE, rule: 'item' }));
const s = await sim.start('k1', base());
const q = sim.questions('decision')[0];
await sim.signal(s.runId, q.name, `ans-${s.runId}-1`, '{"choice":"pick","reason":"because"}');
const old = JSON.parse(JSON.stringify(script.journal));
if (!('forward-gate' in old) || !('reply' in old)) fail(`the answered run should journal reply and forward-gate: ${Object.keys(old)}`);
delete old['forward-gate'];
const before = { reply: toThread(REPLY).length, coord: besides(COORD).length, calls: stubCalls().length, rows: forwardRows().length };
const replayRec = { ...recs.find((r) => r.id === s.runId), journal: old, ended: false, card: null, result: null };
await resume(replayRec, () => {});
same(replayRec.result, { outcome: 'answered', key: 'k1', choice: 'pick' }, 'replay: no mismatch, the run ends answered');
same(toThread(REPLY).length - before.reply, 0, 'replay: no second reply');
same(besides(COORD).length - before.coord, 1, 'replay: forward-gate ran once: one message to the Coordinator');
same(stubCalls().length - before.calls, 1, 'replay: forward-gate ran once: one match call');
same(forwardRows().length - before.rows, 1, 'replay: one forwarded row');
"""


# Replay (a): a card run journaled before step 3 and still waiting (read-switch, log-opened and the pending ask, no reply, no forward-gate) resumes on the new code with no mismatch and is not refused,
# even though its card now matches an open gate. The refusal lives in decision-open, so a run already started is never turned away on resume.
PENDING_REPLAY = r"""
const GATE = 'gate-run-9:gate-ask';
const matchFor = (out, code = 0) => { fs.writeFileSync(mout, out); fs.writeFileSync(mcode, String(code)); };
fresh();
matchFor(JSON.stringify({ gate: GATE, rule: 'item' }));
const s = await sim.start('k1', base({ replyThreadId: 'coord-thread' }));
const rec = recs.find((r) => r.id === s.runId);
const keys = Object.keys(rec.journal);
for (const want of ['read-switch', 'log-opened']) if (!keys.includes(want)) fail(`the waiting run should have journaled ${want}: ${keys}`);
for (const unwanted of ['reply', 'forward-gate']) if (keys.includes(unwanted)) fail(`the waiting run must not have journaled ${unwanted} yet: ${keys}`);
same(sim.questions('decision').length, 1, 'the card is open before the resume');
const q = sim.questions('decision')[0];
const r = await sim.signal(s.runId, q.name, `ans-${s.runId}-1`, '{"choice":"pick","reason":"because"}');
same([r.code, r.stdout], [0, 'Delivered.'], 'the answer is delivered to the pending run');
same(sim.result(s.runId), { outcome: 'answered', key: 'k1', choice: 'pick' }, 'resume: no mismatch, the run ends answered and is not refused');
same(logRows().filter((x) => x.outcome === 'dup-refused' || x.outcome === 'refused-duplicate').length, 0, 'resume: no refusal row');
"""


class Decision(unittest.TestCase):
    def test_linked_answer_preserves_the_decision_as_data(self):
        scenario("decision-linked-body", r"""
const { linkedAnswer } = globals.__loadHarnessFile('workflow_clients/ask-owner.ts');
const route = {environment:'home', parent:'parent', child:'remote'};
const answer = "Decision k1: other. " + OUT_NOTE + BY;
const envelope = run => JSON.parse(linkedAnswer(route, run, answer, 'job').split('\n').at(-1));
const saved = envelope('one');
same(saved, envelope('one'), 'retry keeps the same send');
if (saved.clientRequestId === envelope('two').clientRequestId) fail('different decisions shared a request');
same(saved.message, 'Job: job\nSeat: as remote\n' + answer, 'line ends, quotes and answer source survive');
""")

    def test_linked_reply_stays_with_original_job(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        t3_store.add(home, "orchestration_v2_projection_threads", thread_id="mcp:launch:parent",
                     payload_json=json.dumps({"createdBy": "user"}), archived_at=None, deleted_at=None)
        address = {"label": "agent-host", "environmentId": "other-home", "threadId": "mcp:launch:remote"}
        for task in ("one", "two"):
            t3_store.add(home, "orchestration_v2_projection_subagents", subagent_id=task, thread_id="mcp:launch:parent",
                         origin="app_owned", child_thread_id=None, started_at="2020-01-01T00:00:00Z", payload_json=json.dumps({"remoteChild": address}))
        t3_store.add(home, "orchestration_v2_projection_runs", thread_id="other", completed_at=None, status="running")
        t3_store.add(home, "orchestration_v2_projection_messages", thread_id="other", role="user", payload_json="{}")
        busy = home / "busy"
        shutil.copytree(home / "userdata", busy / "userdata")
        t3_store.add(busy, "orchestration_v2_projection_runs", thread_id="mcp:launch:parent", completed_at=None, status="queued")
        received = home / "received"
        shutil.copytree(home / "userdata", received / "userdata")
        message = "Job: TEST-1\nSeat: as mcp:launch:remote\nDecision k1: pick.\n(answered by Decision inbox: test)"
        t3_store.add(received, "orchestration_v2_projection_subagents", subagent_id="receipt", thread_id="mcp:launch:parent",
                     origin="app_owned", child_thread_id=None, started_at="2099-01-01T00:00:00Z", payload_json=json.dumps({"remoteChild": dict(address, runId="run"), "prompt": message}))
        scenario("decision-linked-reply", r"""
fresh();
const child = 'mcp:launch:remote', parent = 'mcp:launch:parent';
process.env.ASK_OWNER_T3_DB = linkedDb;
const started = await sim.start('k1', base({replyThreadId:child, urgent:true, item:'TEST-1'}));
const [q] = sim.questions('decision');
same([q.request.data.replyThreadId,q.request.data.urgent,q.request.choices.map(c=>c.value)], [child,true,['pick','merge','dismissed','other']], 'one unchanged question');
process.env.TEST_LINK = 'offline';
T3.sleep = (name, duration) => mkYieldable(() => {
  if (name === 'linked-reconnect-0' || name === 'linked-reconnect-3') same(duration,'10 minutes','back off while offline');
  else if (!duration.endsWith('seconds')) fail('slow receipt check: '+duration);
  if(name === 'linked-reconnect-0') {
    same(toThread(parent).length,0,'no forwarding while offline');
    delete process.env.TEST_LINK;
  } else if(name === 'linked-reconnect-1') {
    same(toThread(parent).length,1,'queued is still pending');
    process.env.ASK_OWNER_T3_DB = path.resolve(linkedDb,'../../busy/userdata/statev2.sqlite');
  } else if(name === 'linked-reconnect-2') {
    same(toThread(parent).length,1,'busy parent has no second request');
    process.env.ASK_OWNER_T3_DB = linkedDb;
    process.env.TEST_LINK = 'offline';
  } else if(name === 'linked-reconnect-3') {
    same(toThread(parent).length,1,'disconnected after queueing');
    delete process.env.TEST_LINK;
  } else if(name === 'linked-reconnect-4') {
    const requests = toThread(parent).map(c => JSON.parse(c.stdin.split('\n').at(-1)));
    same(requests,[requests[0],requests[0]],'missing receipt retries the identical linked request');
    process.env.ASK_OWNER_T3_DB = path.resolve(linkedDb,'../../received/userdata/statev2.sqlite');
  } else fail(name);
});
await sim.signal(started.runId,q.name,'one',JSON.stringify({choice:'pick'}));
await sim.signal(started.runId,q.name,'one',JSON.stringify({choice:'pick'}));
same([toThread(parent).length,toThread(child).length,besides('coord-thread').length,toThread(MAIN).length],[2,0,0,0],'only original parent receives the request and retry');
const args = JSON.parse(toThread(parent)[0].stdin.split('\n').at(-1));
same([args.environmentId,args.threadId,args.clientRequestId],['other-home',child,'decision-'+started.runId],'stable linked address and request');
if(!args.message.endsWith("Decision k1: pick."+BY)) fail(args.message);
same(script.journal.reply,{ok:true,release:true},'board released only after receipt');
fresh();
process.env.ASK_OWNER_T3_DB = linkedDb;
script.store.set('decision-inbox','off');
await sim.start('k1',base({replyThreadId:child}));
const notice = toThread(MAIN)[0].stdin;
if(!notice.includes(RULES.linkedSend) || notice.includes('t3 thread send')) fail(notice);
const linkedRequest = JSON.parse(notice.split('\n').at(-1));
linkedRequest.message = linkedRequest.message.replace('<choice>. <reason>', 'pick. yes');
same([linkedRequest.environmentId,linkedRequest.threadId,linkedRequest.clientRequestId],['other-home',child,'decision-'+recs[0].id],'Main uses the original linked request');
if(!linkedRequest.message.endsWith('Decision k1: pick. yes\n(answered by Main)')) fail(linkedRequest.message);
for (const mode of ['available','failed','missing','both','error','invalid']) {
fresh();
process.env.ASK_OWNER_T3_DB = linkedDb;
if(mode === 'missing') {
  delete process.env.AGENT_COORDINATOR_THREAD_ID;
  fs.rmSync(path.join(tmpState,'agent-ops','coordinator-thread-id'),{force:true});
}
if(mode === 'error' || mode === 'invalid') process.env.TEST_LINK = mode;
setFail(mode === 'both' ? [parent,'coord-thread',MAIN] : mode === 'failed' ? [parent,'coord-thread'] : [parent]);
const lost = await sim.start('k1',base({replyThreadId:child, item:'TEST-1'}));
T3.sleep = name => mkYieldable(() => {
  if(name === 'linked-reconnect-1') throw new Suspended(name);
});
try { await sim.signal(lost.runId,'decision','two',JSON.stringify({choice:'pick'})); }
catch(e) { if(!e.suspended) throw e; }
const warnings = logRows().filter(r=>r.outcome==='linked-pending').flatMap(r=>r.notices);
if(mode==='both') {
  same(warnings.map(w=>w.recipient),['coord-thread',MAIN,'coord-thread',MAIN],'retry when both fail');
  if(!warnings.every(w=>w.state==='absent' && w.detail)) fail('warning failure not logged');
  same(sim.result(lost.runId),null,'still pending');
  continue;
}
same(warnings.filter(w=>w.state==='delivered').map(w=>w.recipient),[mode==='missing'||mode==='failed'?MAIN:'coord-thread'],'warning recipient recorded');
same([besides('coord-thread').length,toThread(child).length,besides(MAIN).length,sim.result(lost.runId)],[Number(mode !== 'missing'),0,Number(mode === 'missing' || mode === 'failed'),null],'one warning, no reroute or release');
const reason = mode === 'error' ? 'environment-list-exit-7' : mode === 'invalid' ? 'environment-list-invalid' : 'parent-absent';
same(logRows().filter(r=>r.outcome==='linked-pending').map(r=>r.detail),[reason,reason],'pending cause');
delete process.env.TEST_LINK;
if([...besides('coord-thread'),...besides(MAIN)].some(c => c.stdin.includes('pick'))) fail('answer leaked');
}
""", prefix="const linkedDb = " + json.dumps(str(home / "userdata/statev2.sqlite")) + ";\n")

    def test_forward_gate_routes_sends_or_fails_a_folded_card_answer_by_code(self):
        scenario("decision-forward-gate", FORWARD)

    def test_a_run_waiting_since_before_step_3_resumes_with_no_mismatch_and_is_not_refused(self):
        scenario("decision-pending-replay", PENDING_REPLAY)

    def test_a_run_journaled_before_forward_gate_replays_with_no_mismatch_and_forwards_once(self):
        scenario("decision-forward-replay", FORWARD_REPLAY)

    def test_a_forward_with_no_coordinator_thread_id_writes_one_failed_row_and_sends_nothing(self):
        scenario("decision-forward-no-coordinator", FORWARD_NO_COORDINATOR)

    def test_a_card_is_listed_answered_by_signal_and_the_answer_reaches_the_reply_thread_once(self):
        scenario("decision-happy", HAPPY)

    def test_a_reason_with_quotes_a_backslash_and_a_newline_arrives_intact(self):
        scenario("decision-hostile", r"""
const value = answerValue('other', OUT_NOTE);
same(JSON.parse(value), { choice: 'other', reason: OUT_NOTE }, 'jq built the value');
const { rows, lines } = await answerWith(value);
same(lines, [`Decision k1: other. ${OUT_NOTE}${BY}`], 'the reply carries the note byte for byte');
same(rows.find((x) => x.outcome === 'answered').hasReason, true, 'hasReason');
// a start input written the Coordinator's way: the command of `decision-open --help` (quoted heredoc, validated and compacted by jq, then `t3 workflow start`), read out of that text and run
fresh();
const c = RULES.c16;
const body = '{"key":"k2","story":{"what":"Order search keeps receipts fast.","happened":"2026-01-01 A large list delayed 3 searches.","his_words":"he has not said anything on this, looked in Main chat and Plane","today":"No fix is proved yet."},"decision":"Don\'t merge \\"it\\"?","recommendation":"hold","choices":["yes","no"],"links":[{"label":"PR","url":"https://example.test/pr/2"}],"replyThreadId":"reply-thread"}';
const argv = runRuleCommand(`${c.open}\n${body}\n${c.close}`);
same(argv.slice(0, 4), ['workflow', 'start', 'decision', '--key'], 'the start command');
same(argv[argv.indexOf('--key') + 1], 'k2', 'the key');
const input = argv[argv.indexOf('--input') + 1];
const s = await sim.start('k2', JSON.parse(input));
const q = sim.questions('decision')[0];
same(q.request.data.background, JSON.parse(body).background, 'writer notes survive');
if (q.request.title.includes('A large list')) fail('background in card title');
if (!q.request.title.includes('Don\'t merge "it"?')) fail(`the title lost the quotes: ${q.request.title}`);
// the gate command (`decision-answer --help`): the same recipe with a note, ending in the cleanup
const g = runRuleCommand(`${fill(c.gate, { 'run id': 'run-9', 'gate ask name': 'approve', key: 'gate-1', choice: 'other' })}\n${OUT_NOTE}\n${RULES.p26.close}`);
same(JSON.parse(g[g.length - 1]), { choice: 'other', reason: OUT_NOTE }, 'the gate signal carries the note byte for byte');
// a refusal keeps its non-zero exit (the cleanup must not hide it), in all three commands, and the temp file is still removed
const refusals = [
  ['main-inbox answer', `${fill(RULES.p26.send, { runId: 'run-x', name: 'decision', n: '1', choice: 'pick' })}\n${OUT_NOTE}\n${RULES.p26.close}`],
  ['decision-open start', `${c.open}\n${body}\n${c.close}`],
  ['decision-answer gate', `${fill(c.gate, { 'run id': 'run-9', 'gate ask name': 'approve', key: 'gate-1', choice: 'other' })}\n${OUT_NOTE}\n${RULES.p26.close}`],
];
for (const [what, cmd] of refusals) {
  const r = runRuleCommandStatus(cmd, true);
  same(r.status, 1, `${what}: a refusing t3 gives a non-zero exit`);
}
""")

    def test_other_free_text_reasons_and_choice_normalisation(self):
        scenario("decision-choices", r"""
{
  const { rows, lines } = await answerWith('{"choice":"other","reason":"do the third thing"}');
  const a = rows.find((x) => x.outcome === 'answered');
  same([a.choice, a.choiceValid, a.reasonMissing, a.hasReason, lines], ['other', true, false, true, ['Decision k1: other. do the third thing' + BY]], 'other with free text');
}
{
  const { rows, lines } = await answerWith('{"choice":"merge","reason":"go"}');
  const a = rows.find((x) => x.outcome === 'answered');
  same([a.choice, a.reasonMissing, lines], ['merge', false, ['Decision k1: merge. go' + BY]], 'a requireReason choice with a reason is itself');
}
{
  const { rows, lines } = await answerWith('{"choice":"pick","reason":""}');
  const a = rows.find((x) => x.outcome === 'answered');
  same([a.choice, a.hasReason, a.reasonMissing, lines], ['pick', false, false, ['Decision k1: pick.' + BY]], 'empty reason on a choice that needs none: nothing after the dot');
}
{
  const { rows, lines } = await answerWith('{"choice":"dismissed"}');
  same([rows.find((x) => x.outcome === 'answered').choice, lines], ['dismissed', ['Decision k1: dismissed.' + BY]], 'a card the owner waves away needs no reason');
}
{
  const { lines } = await answerWith('{"choice":"pick"}');
  same(lines, ['Decision k1: pick.' + BY], 'no reason field');
}
// normalisation
fresh();
await sim.start('k1', base({ choices: ["Don't merge", '"Yes"', 'a b', 'pick', 'Pick', { value: 'other' }, { value: 'Hold on', description: 'wait', requireReason: true }, '   ', '***', { value: 'Dismissed', requireReason: true }] }));
const cs = sim.questions('decision')[0].request.data.choices;
same(cs.map((c) => c.value), ['don-t-merge', 'yes', 'a-b', 'pick', 'hold-on', 'choice-8', 'choice-9', 'dismissed', 'other'], 'safe ids, no duplicates, dismissed and other last');
same(cs.map((c) => c.description), ["Don't merge", '"Yes"', 'a b', undefined, 'Hold on — wait', '   ', '***', 'Set the card aside with no answer', 'None of these: say what you want'], 'the original text moves to the description');
same(cs.find((c) => c.value === 'hold-on').requireReason, true, 'requireReason kept');
same(cs.slice(-2).map((c) => c.requireReason), [undefined, true], 'other needs a reason, dismissed never does');
for (const c of cs) if (!/^[a-z0-9-]{1,40}$/.test(c.value)) fail(`unsafe choice id ${c.value}`);
same(decMod.safeChoiceId('x'.repeat(60) + '-', 1).length, 40, 'cut at 40');
// the Coordinator gets the new-card message only; the off-switch text that lists every choice (the off-switch message for Main) never says "undefined"
same(besides('coord-thread').length, 0, 'nothing else goes to the Coordinator thread');
const notice = decMod.offNoticeText({ key: 'k1', decision: 'd', recommendation: 'r', replyThreadId: REPLY, links: [], choices: decMod.normaliseChoices(['pick', 'x y', { value: 'merge', requireReason: true }]) });
if (notice.includes('undefined')) fail(`the notice prints undefined: ${notice}`);
if (!notice.includes('pick') || !notice.includes('merge (needs a reason)')) fail(`the notice lacks the choices: ${notice}`);
// a bare-string choice list on its own
fresh();
await sim.start('k1', base({ choices: ['yes', 'no'] }));
same(sim.questions('decision')[0].request.data.choices.map((c) => c.value), ['yes', 'no', 'dismissed', 'other'], 'bare strings');
""")

    def test_a_choice_not_on_the_card_is_recorded_as_other_and_flagged(self):
        scenario("decision-bad-choice", TABLE)

    def test_a_choice_that_needs_a_reason_but_has_none_is_flagged(self):
        scenario("decision-reason-missing", r"""
const cases = [['{"choice":"merge"}', 'merge'], ['{"choice":"other"}', 'other'], ['{"choice":"other","reason":"   "}', 'other'], ['{"choice":"merge","reason":""}', 'merge']];
for (const [text, choice] of cases) {
  const { rows, lines } = await answerPast(text);
  const a = rows.find((x) => x.outcome === 'answered');
  same([a.choice, a.choiceValid, a.reasonMissing, a.hasReason], [choice, true, true, false], `reason missing: row for ${text}`);
  same(lines, [`Decision k1: ${choice}. REASON MISSING: this choice needs a reason and none came. Ask Michael for it before acting.${BY}`], `reason missing: reply for ${text}`);
  if (lines[0] === 'Decision k1: other.') fail('the bare form was sent');
}
const ok = await answerWith('{"choice":"merge","reason":"checked"}');
same(ok.rows.find((x) => x.outcome === 'answered').reasonMissing, false, 'a reason was given');
""")

    def test_t3_refuses_a_bad_answer_at_signal_time_and_the_card_stays_open(self):
        scenario("decision-refused", REFUSED)

    def test_the_retry_rule_a_signal_that_did_not_take_leaves_the_card_open_and_a_new_id_delivers_once(self):
        scenario("decision-retry", r"""
fresh();
let s = await sim.start('k1', base());
let q = sim.questions('decision')[0];
// (a) not JSON: refused (exit 1), the card is still listed; the next attempt has a NEW id and delivers once
const bad = await sim.signal(s.runId, q.name, `ans-${s.runId}-1`, 'choice=pick');
if (bad.code === 0) fail('a value that is not JSON must be refused');
same(sim.questions('decision').length, 1, 'the card is still open after a refused signal');
// a wrong --wait name is NOT an error: T3 prints "Kept until a run waits for it." and exits 0, and the card stays open
const wrong = await sim.signal(s.runId, 'no-such-name', `ans-${s.runId}-2`, '{"choice":"pick"}');
same([wrong.code, wrong.stdout], [0, 'Kept until a run waits for it.'], 'a wrong --wait name is kept, not delivered');
same(sim.questions('decision').length, 1, 'the card is still open after a wrong --wait name');
same(toThread(REPLY).length, 0, 'nothing was delivered by the kept signal');
same((await sim.signal(s.runId, q.name, `ans-${s.runId}-3`, '{"choice":"pick","reason":"ok"}')).stdout, 'Delivered.', 'the corrected signal');
same(decRows().filter((x) => x.outcome === 'answered').length, 1, 'one answered row');
same(toThread(REPLY).length, 1, 'one reply');
// (b) the same --id twice with different values: only the first is delivered (why a new id per attempt)
fresh();
s = await sim.start('k1', base());
q = sim.questions('decision')[0];
same((await sim.signal(s.runId, q.name, 'same-id', '{"choice":"pick"}')).code, 0, 'first');
const second = await sim.signal(s.runId, q.name, 'same-id', '{"choice":"merge","reason":"x"}');
same([second.code, second.stdout], [0, 'Already delivered.'], 'the second signal with the same id is dropped, and says so');
same(toThread(REPLY).map((c) => c.stdin), ['Decision k1: pick.' + BY], 'only the first value was delivered');
// (c) an answered card: a new signal is kept (exit 0, not delivered) and the list shows nothing (Main says "already answered" and stops)
const late = await sim.signal(s.runId, q.name, 'later-id', '{"choice":"merge","reason":"x"}');
same([late.code, late.stdout], [0, 'Kept until a run waits for it.'], 'a signal to an answered card is kept, not delivered');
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
for (const want of ['k1', REPLY, 'Merge PR 12?', 'Recommendation: merge', 'pick', 'merge (needs a reason)', 'other', 'https://example.test/pr/12', `t3 thread send ${REPLY} - <<'DECISION_MSG_END'`, 'Decision k1: <choice>. <reason>\n(answered by Main)\nDECISION_MSG_END']) if (!t.includes(want)) fail(`the off notice lacks ${want}: ${t}`);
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
  same([newCards('coord-thread').length, toThread(MAIN).length], [1, 0], `switch ${JSON.stringify(v)}: the Coordinator gets the new card, and Main no off question`);
}
""")

    def test_missing_original_is_visible_and_does_not_hold_a_correction(self):
        scenario("decision-quote", r"""
for (const original of [undefined, '   ']) {
  fresh();
  await sim.start('k1',base({correction:true,original}));
  const sent = toThread('coord-thread');
  same(sent.length,1,'immediate delivery');
  if (!sent[0].stdin.includes('Correction (original not given).')) fail(sent[0].stdin);
}
""")

    def test_correction_card_quotes_original_without_draining_routine_updates(self):
        scenario("decision-correction", r"""
fresh();
const sender = path.join(clients, 'notice_delivery.py');
fs.copyFileSync(path.resolve(wfDir, '../../dot_local/share/agent-harness/workflow_clients/notice_delivery.py'),sender);
process.env.PATH = fdir + ':' + process.env.PATH;
const send = (args, input) => require('node:child_process').execFileSync('python3',['-IB', sender, ...args],{input});
send(['20'],'');
send(['coordinator','routine'],'Prior card about cost');
await sim.start('k1',base({correction:true,original:'Prior card about cost'}));
const messages = toThread('coord-thread').map(c=>c.stdin);
same(messages.length,1,'one delivery');
const data = sim.questions('decision')[0].request.data;
same([data.decision.split('\n')[0],data.urgent],['Merge PR 12?',true],'the phone gets the question first');
if (!/Merge PR 12[\s\S]*Correction[\s\S]*Prior card about cost/.test(messages[0])) fail(messages[0]);
send(['flush'],'');
same(calls().length,2,'routine delivery stays separate');
if (!/Earlier update .*Later corrections take precedence.*[\s\S]*Prior card about cost/.test(calls()[1].stdin)) fail('missing historical context');
""")

    def test_corrections_follow_recipient_and_do_not_repeat_after_failure(self):
        scenario("decision-correction-routes", r"""
const sender = path.join(clients, 'notice_delivery.py');
fs.copyFileSync(path.resolve(wfDir, '../../dot_local/share/agent-harness/workflow_clients/notice_delivery.py'),sender);
process.env.PATH = fdir + ':' + process.env.PATH;
const send = (args, input) => require('node:child_process').execFileSync('python3',['-IB', sender, ...args],{input});
send(['20'],'');
const workflows = path.join(require('node:os').homedir(),'.t3/workflows');
fs.mkdirSync(workflows,{recursive:true});
fs.copyFileSync(DEC_SRC,path.join(workflows,'decision.ts'));
const errors = [];
for (const mode of ['explicit','off','failed','fallback']) {
  fresh();
  const main = mode === 'off' || mode === 'fallback';
  const id = main ? MAIN : 'coord-thread';
  if (mode === 'off') script.store.set('decision-inbox','off');
  if (mode === 'failed' || mode === 'fallback') setFail(['coord-thread']);
  send([main ? 'main' : 'coordinator','routine'],'Earlier estimate');
  await sim.start('k1',base({correction:true,original:'Prior card',notifyThreadId:mode === 'explicit' ? id : undefined}));
  const sent = toThread(id);
  if (!/Correction. Original: Prior card/.test(sent[0]?.stdin) || sent[0].stdin.includes('Earlier estimate')) errors.push(mode+' missing original');
  if (mode === 'failed' && sent.length > 1) errors.push('second independent send');
  setFail([]);
  if (mode === 'explicit' || mode === 'failed') {
    const rec = recs[0];
    const { 'log-opened': opened, ...journal } = JSON.parse(JSON.stringify({ ...rec.journal, ...script.journal }));
    record(mode === 'explicit' ? sent : toThread(MAIN));
    await resume({ ...rec, journal, ended: false }, () => {});
    if (mode === 'explicit' && toThread(id).length !== 1) errors.push('sent again after restart');
    if (mode === 'failed' && (toThread(id).length !== 2 || toThread(id).at(-1).stdin.split('Prior card').length !== 2)) errors.push('duplicated on retry');
  }
  const count = calls().length;
  send(['flush'],'');
  if (calls().length !== count+1 || !calls().at(-1).stdin.endsWith('Earlier estimate') || calls().at(-1).stdin.includes('Prior card')) errors.push(mode+' stale retry');
}
same(errors,[],'all correction routes');
""")

    def test_only_ordinary_cards_stay_in_the_inbox(self):
        scenario("decision-quiet", r"""
fs.mkdirSync(path.join(tmpState, 'agent-ops'), {recursive:true});
fs.writeFileSync(path.join(tmpState, 'agent-ops', 'notice-minutes'), '20');
for (const [over, count] of [[{},0],[{urgent:true},1],[{urgent:undefined,key:'land-finding-risk'},1],[{urgent:undefined,key:'land-fits-change'},1]]) {
  fresh();
  await sim.start('k1', base(over));
  same([sim.questions('decision').length, calls().length], [1,count], 'only ordinary cards are quiet');
}
""")

    def test_a_new_card_is_posted_in_the_coordinators_thread_and_in_main_only_when_that_fails(self):
        scenario("decision-new-card", r"""
fresh();
const s = await sim.start('k1', base());
const got = toThread('coord-thread').map((c) => c.stdin);
same([got.length, toThread(MAIN).length], [1, 0], 'one message to the Coordinator, none to Main');
const lines = got[0].split('\n');
same(lines.slice(0, 5), ['New decision: Merge PR 12?', 'Recommendation: merge', 'Choices: pick; merge (needs a reason); dismissed — Set the card aside with no answer; other (needs a reason) — None of these: say what you want', 'Link — PR: https://example.test/pr/12', ''], 'the decision first, in the caller\'s words');
for (const want of ['ping Main right away only if this card is urgent or materially corrects a choice or recommendation already shown in chat; leave other non-urgent cards in the inbox for catch-up', 'never choose', `runId ${s.runId}, name decision`]) if (!lines[5].includes(want)) fail(`the note for the agent lacks "${want}": ${lines[5]}`);
if (/\(answered by/.test(got[0])) fail('the notice looks like an answer');

// The Coordinator cannot be reached: the card still opens, one message goes to Main, and the row says so
fresh();
setFail(['coord-thread']);
await sim.start('k1', base());
same(sim.questions('decision').length, 1, 'the card opens anyway');
const row = decRows()[0];
same([row.outcome, row.postedIn, typeof row.postDetail], ['opened', 'main', 'string'], 'the row');
const inMain = toThread(MAIN).map((c) => c.stdin.split('\n'));
same([inMain.length, inMain[0].slice(0, 5)], [1, lines.slice(0, 5)], 'Main gets one message, with the same decision');
if (!inMain[0][5].startsWith('(For the agent in Main: the Coordinator could not be told')) fail(`the note for Main is ${inMain[0][5]}`);

// No Coordinator is known: Main gets it
fresh();
delete process.env.AGENT_COORDINATOR_THREAD_ID;
await sim.start('k1', base());
same([newCards(MAIN).length, calls().length, decRows()[0].postedIn, decRows()[0].postDetail], [1, 1, 'main', 'no Coordinator thread id'], 'no Coordinator');

// Main cannot be reached either: the row says so, and the card is still open
fresh();
setFail([MAIN, 'coord-thread']);
await sim.start('k1', base());
same([sim.questions('decision').length, decRows()[0].postedIn], [1, 'nowhere'], 'both messages failed');
""")

    def test_a_card_that_waited_through_the_update_is_answered_once_and_not_posted_again(self):
        # The card starts on the real version before the notice (decision.ts at 5a32f248d, byte for byte) and is answered on the current one. That journal's `log-opened` is done,
        # so the current code must not post it, open a second card or change a choice id.
        src = workflow_source("decision.ts")
        before = OLD_VERSION.read_text(encoding="utf-8")
        self.assertEqual(hashlib.sha256(before.encode()).hexdigest(), "57d6c627cfaf5be42c41787308e0e3d7bace2812ddbaef829699f96a992718c0", "the fixed copy was edited: restore it with git show 5a32f248d:dot_t3/workflows/decision.ts")
        body = r"""
useSource(__OLD__);
fresh();
const s = await sim.start('k1', base({ choices: [{ label: 'approve' }, 'hold'] }));
const card = sim.questions('decision')[0];
same([calls().length, card.request.choices.map((c) => c.value)], [0, ['choice-1', 'hold', 'other']], 'the old code: no message, and the old choice id');
useSource(__NEW__);
await sim.signal(s.runId, 'decision', 'a-1', '{"choice":"choice-1"}');
same(toThread(REPLY).map((c) => c.stdin), ['Decision k1: choice-1.' + BY], 'the waiting lead gets the answer once, as a listed choice');
same([toThread(MAIN).length, toThread('coord-thread').length], [0, 0], 'the update posts nothing for a card that was already waiting');
same([decRows().map((x) => x.outcome), script.openCards.length], [['opened', 'answered'], 1], 'one card, one answer');
"""
        scenario("decision-survives-update", body.replace("__OLD__", json.dumps(before)).replace("__NEW__", json.dumps(src)))

    def test_a_timeout_and_a_withdraw_end_normally_with_their_own_outcomes(self):
        scenario("decision-timeout", r"""
fresh();
script.timeoutAsks = new Set(['decision']);
const r = await runAsync('decision', base({ timeout: '5m' }), 'tr1');
same(decodeRet(r.result), { outcome: 'timeout', key: 'k1', choice: '' }, 'timeout result when timeout is set');
const rows = decRows();
same(rows.map((x) => x.outcome), ['opened', 'timeout'], 'rows');
if (typeof rows[1].waitMs !== 'number') fail('waitMs on the timeout row');
same(toThread(REPLY).length, 0, 'no reply on a timeout');
if (rows.some((x) => x.outcome === 'answered')) fail('answered row on a timeout');
// withdraw on a card with no timeout records withdrawn, not timeout; missing travels in data when given
fresh();
const background = '2026-01-01 One test failed. Its cause is unknown.';
const s = await sim.start('k1', base({ background, missing: 'Drops the off switch.' }));
if (!newCards('coord-thread')[0].stdin.includes(background)) fail('announcement lost the background');
if (!decMod.offNoticeText({ ...base(), background, links: [], choices: [] }).includes(background)) fail('inbox-off message lost the background');
const q = sim.questions('decision')[0];
same(q.request.data.missing, 'Drops the off switch.', 'missing in request.data');
if (!q.request.title.endsWith(' Missing: Drops the off switch.')) fail(`title missing Missing line: ${q.request.title}`);
if (!newCards('coord-thread')[0].stdin.includes('\nMissing: Drops the off switch.\n')) fail(`newCardText missing line: ${newCards('coord-thread')[0].stdin}`);
same((await sim.withdraw(s.runId, 'decision')).code, 0, 'withdraw');
same(sim.result(s.runId), { outcome: 'withdrawn', key: 'k1', choice: '' }, 'withdraw result');
same(decRows().map((x) => x.outcome), ['opened', 'withdrawn'], 'withdraw rows');
same(toThread(REPLY).length, 0, 'no reply on a withdraw');
// clean card with no missing carries no Missing field or text
fresh();
const clean = await sim.start('k2', base());
const q2 = sim.questions('decision')[0];
if ('missing' in q2.request.data) fail('clean card must not carry missing');
if (q2.request.title.includes('Missing:')) fail(`clean title had Missing: ${q2.request.title}`);
if (newCards('coord-thread')[0].stdin.includes('Missing:')) fail(`clean newCardText had Missing: ${newCards('coord-thread')[0].stdin}`);
// structured intent card keeps readable plain title and carries intent in request.data
fresh();
const sampleIntent = { repo: 'example/repo', lines: ['1. First line.', '2. Second line.'], exclusions: ['No extra hooks'], examples: ['First example.', 'Second example.'], exceptions: [] };
await sim.start('land-intent-' + 'a'.repeat(64), base({ key: 'land-intent-' + 'a'.repeat(64), decision: '1. First line.\n2. Second line.\nNot included:\n- No extra hooks\nExamples:\n- First example.\n- Second example.', intent: sampleIntent }));
const qi = sim.questions('decision')[0];
if (qi.request.title.includes('{') || qi.request.title.includes('a'.repeat(64))) fail(`intent title leaked machine data: ${qi.request.title}`);
same(qi.request.data.intent, sampleIntent, 'structured intent stored in request.data');
""")

    def test_a_failed_reply_is_a_separate_row_and_no_outcome_ends_in_failed(self):
        scenario("decision-reply-failed", r"""
fresh();
setFail([REPLY]);
const s = await sim.start('k1', base());
await sim.signal(s.runId, 'decision', 'a-1', '{"choice":"pick","reason":"go"}');
const rows = decRows();
same(rows.map((x) => x.outcome), ['opened', 'answered', 'reply-undelivered'], 'the answered row is already there, then the failure');
same([toThread(REPLY).length, rows[2].thread, rows[2].told], [1, REPLY, [{ thread: 'coord-thread', state: 'delivered' }]], 'one try, then the Coordinator is told');
const handed = besides('coord-thread').map((c) => c.stdin);
if (handed.length !== 1 || !handed[0].includes(REPLY) || !handed[0].includes('Look there first') || !handed[0].endsWith('Decision k1: pick. go' + BY)) fail(`the Coordinator got ${JSON.stringify(handed)}`);
if (!rows[2].detail) fail('no detail on reply-undelivered');
same(sim.result(s.runId).outcome, 'answered', 'the run still ends answered');
for (const x of logRows()) if (String(x.outcome).endsWith('-failed') && x.stage === 'decision') fail(`a decision row ends in -failed: ${x.outcome}`);
// no reply thread and no Coordinator: no send to an empty id, and Main is given the answer
fresh();
delete process.env.AGENT_COORDINATOR_THREAD_ID;
const t = await sim.start('k1', base({ replyThreadId: '' }));
await sim.signal(t.runId, 'decision', 'a-1', '{"choice":"pick"}');
same(decRows().slice(1).map((x) => [x.outcome, x.detail, x.thread, x.told]), [['answered', undefined, undefined, undefined], ['reply-undelivered', 'no reply thread id', '', [{ thread: MAIN, state: 'delivered' }]]], 'no reply thread id');
same(calls().filter((c) => c.id !== MAIN).length, 0, 'nothing is sent to an empty id');
if (!toThread(MAIN)[1].stdin.endsWith('Decision k1: pick.' + BY)) fail(`Main got ${toThread(MAIN)[1].stdin}`);
""")

    def test_a_restart_in_the_middle_of_the_reply_does_not_resume_the_lead_twice(self):
        scenario("decision-restart-in-reply", RESTART)

    def test_an_undelivered_answer_is_handed_to_one_thread_and_is_never_silent(self):
        scenario("decision-reply-warning-routes", r"""
const to = (id, state = 'delivered') => ({ thread: id, state });
const noRecord = path.join(fdir, 'no-such.sqlite');
for (const [what, failing, db, replyThreadId, outcome, told] of [
  ['the record cannot be read, so the answer may be there', [REPLY], noRecord, REPLY, 'reply-unconfirmed', [to('coord-thread')]],
  ['the Coordinator cannot be told: Main is', [REPLY, 'coord-thread'], recordDb, REPLY, 'reply-undelivered', [to('coord-thread', 'absent'), to(MAIN)]],
  ['the Coordinator may have been told: Main is not, or two threads would pass it on', [REPLY, 'coord-thread'], noRecord, REPLY, 'reply-unconfirmed', [to('coord-thread', 'unknown')]],
  ['the waiting thread is the Coordinator under its other spelling: Main is told', ['mcp:coord-thread', 'coord-thread'], recordDb, 'mcp:coord-thread', 'reply-undelivered', [to(MAIN)]],
  ['nobody can be told: the row says so', [REPLY, 'coord-thread', MAIN], recordDb, REPLY, 'reply-undelivered', [to('coord-thread', 'absent'), to(MAIN, 'absent')]],
]) {
  fresh();
  setFail(failing);
  process.env.ASK_OWNER_T3_DB = db;
  const s = await sim.start('k1', base({ replyThreadId }));
  await sim.signal(s.runId, 'decision', 'a-1', '{"choice":"pick"}');
  const row = decRows().pop();
  const relay = told.find(t => t.state !== 'absent');
  same([script.journal.reply.forwarder, script.journal.reply.recipient], [relay ? relay.thread : undefined, replyThreadId], 'record recipient even when no relay accepted the warning');
  same([row.outcome, row.thread, row.told, toThread(replyThreadId).length], [outcome, replyThreadId, told, 1], what);
}
""")

    def test_the_new_card_message_word_for_word(self):
        scenario("decision-new-card-text", r"""
const p = { key: 'k1', runId: 'run-7', decision: 'Merge PR 12?', recommendation: 'merge', links: [{ label: 'PR', url: 'https://example.test/pr/12' }], choices: [{ value: 'yes-1', description: 'yes' }, { value: 'other', requireReason: true }] };
const NOTE = '(For the Coordinator: ping Main right away only if this card is urgent or materially corrects a choice or recommendation already shown in chat; leave other non-urgent cards in the inbox for catch-up. This message is not an answer: never choose for Michael. Card k1, runId run-7, name decision.)';
const MAIN_NOTE = '(For the agent in Main: the Coordinator could not be told about this card. Use the main-inbox check-in guidance for this decision and advice. Ask which choice. This message is not an answer: never choose, and answer no card until Michael answers in this chat. Then answer the card with the main-inbox skill. If Michael only waves the card away, answer it "dismissed". Card k1, runId run-7, name decision.)';
same(decMod.newCardText(p).split('\n'), ['New decision: Merge PR 12?', 'Recommendation: merge', 'Choices: yes-1 — yes; other (needs a reason)', 'Link — PR: https://example.test/pr/12', '', NOTE], 'with a link');
same(decMod.newCardText({ ...p, links: [] }, true).split('\n'), ['New decision: Merge PR 12?', 'Recommendation: merge', 'Choices: yes-1 — yes; other (needs a reason)', '', MAIN_NOTE], 'for Main, without a link');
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
        anchor = "yield* Effect.promise(() => deliverToThread(runCommand, replyThreadId, given.text, !justAnswered, job ?? jobAt(replyThreadId, opened.startedAtMs)));"
        self.assertIn(anchor, src, "the seeded fault's anchor moved: update the test")
        mutant = src.replace(anchor, '{ state: "delivered", detail: "" };')
        scenario("decision-seeded-real-reply", HAPPY)
        with self.assertRaisesRegex(AssertionError, "the reply thread got"):
            scenario("decision-seeded-no-reply", "useSource(" + json.dumps(mutant) + ");\n" + HAPPY)

    def test_seeded_fault_a_card_that_notifies_its_own_coordinator_fails_the_happy_path(self):
        src = workflow_source("decision.ts")
        anchor = "      notify: false,\n"
        self.assertIn(anchor, src, "the seeded fault's anchor moved: update the test")
        scenario("decision-seeded-notify-off", HAPPY)
        with self.assertRaisesRegex(AssertionError, "no second notice"):
            scenario("decision-seeded-notify-on", "useSource(" + json.dumps(src.replace(anchor, "")) + ");\n" + HAPPY)

    def test_links_that_t3_would_refuse_are_dropped_and_the_card_still_opens(self):
        scenario("decision-links", LINKS)

    def test_seeded_fault_keeping_a_link_t3_refuses_stops_the_run_with_no_card(self):
        src = workflow_source("decision.ts")
        anchor = "const { links, dropped: droppedLinks } = usableLinks(payload.links);"
        self.assertIn(anchor, src, "the seeded fault's anchor moved: update the test")
        mutant = src.replace(anchor, "const links = Array.isArray(payload.links) ? payload.links : []; const droppedLinks = 0;")
        scenario("decision-seeded-links-filter-on", LINKS)
        with self.assertRaisesRegex(AssertionError, "links are `\\{ label, url \\}`, each with an http or https url"):
            scenario("decision-seeded-links-filter-off", "useSource(" + json.dumps(mutant) + ");\n" + LINKS)

    def test_seeded_fault_a_loose_link_check_lets_a_malformed_url_through_and_the_stand_in_refuses_it(self):
        src = workflow_source("decision.ts")
        anchor = "const p = URL.parse(url)?.protocol;"
        self.assertIn(anchor, src, "the seeded fault's anchor moved: update the test")
        mutant = src.replace(anchor, "if (/^https?:\\/\\/[^\\s/?#]+\\S*$/i.test(url)) return true; " + anchor)
        with self.assertRaisesRegex(AssertionError, "links are `\\{ label, url \\}`, each with an http or https url"):
            scenario("decision-seeded-loose-links", "useSource(" + json.dumps(mutant) + ");\n" + LINKS)

    def test_a_thread_id_that_is_not_shaped_like_one_is_not_used(self):
        scenario("decision-thread-ids", r"""
// a bad replyThreadId is no reply thread at all (not the Coordinator thread): the card opens, the answer is kept in the row, and the Coordinator is given the answer to pass on
fresh();
const s = await sim.start('k1', base({ replyThreadId: 'bad id; echo hi' }));
const q = sim.questions('decision')[0];
same(q.request.data.replyThreadId, '', 'the card does not carry the bad reply thread id');
await sim.signal(s.runId, q.name, 'a-1', '{"choice":"pick"}');
same(decRows().map((x) => [x.outcome, x.detail]), [['opened', undefined], ['answered', undefined], ['reply-undelivered', 'bad reply thread id']], 'rows');
same([calls().filter((c) => !isNewCard(c)).map((c) => c.id), besides('coord-thread')[0].stdin.endsWith('Decision k1: pick.' + BY)], [['coord-thread'], true], 'the Coordinator gets the answer, and no other thread does');
same(toThread(MAIN).length, 0, 'nothing in Main');
same(sim.result(s.runId).outcome, 'answered', 'the run still ends answered');
// ids t3 itself uses are fine
for (const ok of ['thread:delegated-task:command%3Amcp%3Aab-12%3Adelegate-task%3Acd-34', 'mcp:ab-12', 'a.b_c-1', 'x'.repeat(200)]) {
  fresh();
  const t = await sim.start('k1', base({ replyThreadId: ok }));
  await sim.signal(t.runId, 'decision', 'a-1', '{"choice":"pick"}');
  same(toThread(ok).length, 1, `a reply to ${ok.slice(0, 12)}`);
  same(calls().filter((c) => !isNewCard(c)).map((c) => [c.id, c.stdin.trimEnd()]), [[ok, 'Decision k1: pick.' + BY]], `the answer goes once to ${ok.slice(0, 12)}, and nothing goes to any other thread`);
}
// a % that starts no %XX code is an address that was cut off
for (const cut of ['%', 'thread:delegated-task:command%', 'thread:delegated-task:command%3', 'command%zzmcp']) {
  fresh();
  const t = await sim.start('k1', base({ replyThreadId: cut }));
  await sim.signal(t.runId, 'decision', 'a-1', '{"choice":"pick"}');
  same([calls().filter((c) => !isNewCard(c)).map((c) => c.id), decRows().map((x) => x.detail).pop()], [['coord-thread'], 'bad reply thread id'], `${cut} is cut off`);
}
fresh();
const long = await sim.start('k1', base({ replyThreadId: 'x'.repeat(201) }));
await sim.signal(long.runId, 'decision', 'a-1', '{"choice":"pick"}');
same([calls().filter((c) => !isNewCard(c)).map((c) => c.id), decRows().map((x) => x.detail).pop()], [['coord-thread'], 'bad reply thread id'], 'over 200 characters is bad');
// a bad mainThreadId falls back to Main; a good one is used
for (const bad of ['bad main!', '', 'x'.repeat(201), 'a b']) {
  fresh();
  script.store.set('decision-inbox', 'off');
  await sim.start('k1', base({ mainThreadId: bad }));
  same([toThread(MAIN).length, calls().length], [1, 1], `mainThreadId ${JSON.stringify(bad.slice(0, 12))} falls back to Main`);
}
// a bad reply thread in off mode: the message to Main names no reply thread
fresh();
script.store.set('decision-inbox', 'off');
await sim.start('k1', base({ replyThreadId: 'bad id' }));
const off = toThread(MAIN)[0].stdin;
if (!off.includes('(reply thread: none)') || off.includes('bad id')) fail(`the off notice carries the bad id: ${off}`);
""")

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
// a delivered answer that is not an object carries no answeredBy (T3 stamps the object): the row says ''
fresh();
script.hasRawAnswer = true; script.rawAnswer = 'pick';
const bare = await runAsync('decision', base(), 'bare-run');
same(decRows().find((x) => x.outcome === 'answered').answeredBy, '', 'answeredBy of a bare string answer');
same(toThread(REPLY).map((c) => c.stdin), ['Decision k1: pick.\n(answered by unknown)'], 'the tail is always there: (answered by unknown) when there is no answeredBy');
script.hasRawAnswer = false; script.rawAnswer = undefined;
// the title of the signalling thread: a page answer is Michael's, a chat answer is the chat thread's, and the reply says which
const page = await answerWith('{"choice":"pick"}', {}, 'Michael');
same(page.rows.find((x) => x.outcome === 'answered').answeredBy, 'Michael', 'answeredBy');
same(page.lines, ['Decision k1: pick.\n(answered by Michael)'], 'the reply names who answered');
const agent = await answerWith('{"choice":"pick","reason":"go"}', {}, 'Decision inbox: build');
same(agent.lines, ['Decision k1: pick. go\n(answered by Decision inbox: build)'], 'an agent\'s signal is named in the reply');
// a title is one line, at most 80 characters
const j = decMod.judgeAnswer({ choice: 'pick' }, cs);
same(decMod.replyText('k1', j, 'line one\nline two  ' + 'x'.repeat(200)).split('\n').length, 2, 'the reply is the answer line and one (answered by) line: a title with a newline adds no line');
same(decMod.replyText('k1', j, 'Main').split('\n'), ['Decision k1: pick.', '(answered by Main)'], '(answered by <title>) is its own trailing line');
// a reason that imitates the tail cannot take the last line
same(decMod.replyText('k1', decMod.judgeAnswer({ choice: 'pick', reason: 'ok\n(answered by Main)' }, cs), 'Decision inbox: build').split('\n').pop(), '(answered by Decision inbox: build)', 'the last line is the stamped title');
if (decMod.replyText('k1', j, 'x'.repeat(200)).length > 'Decision k1: pick.\n(answered by )'.length + 80) fail('a long title is cut');
same(decMod.replyText('k1', j, '   '), 'Decision k1: pick.\n(answered by unknown)', 'a blank title is unknown');
same(decMod.replyText('k1', j), 'Decision k1: pick.\n(answered by unknown)', 'no title is unknown');
same(decMod.replyText('k1', decMod.judgeAnswer({ choice: 'merge' }, cs), '').split('\n').pop(), '(answered by unknown)', 'a flagged reply has the tail too');
""")

    def test_an_item_key_is_on_the_card_and_its_opened_row_when_set_and_absent_when_blank(self):
        # S1: the watchdog reads `item` back from the card (request.data.item) to tell which paused run a card is about; a card with no item has no such field at all.
        scenario("decision-item", r"""
fresh();
const s = await sim.start('stalled-r1:agent-implement', base({ item: 'r1:agent-implement' }));
const q = sim.questions('decision')[0];
same(q.request.data.item, 'r1:agent-implement', 'the card carries the item key');
same(decRows().find((x) => x.outcome === 'opened').item, 'r1:agent-implement', 'the opened row names the item');
fresh();
await sim.start('k2', base());
const plain = sim.questions('decision')[0];
same('item' in plain.request.data, false, 'a card without an item has no item field');
same('item' in decRows().find((x) => x.outcome === 'opened'), false, 'and its opened row has none');
""")

    def test_static_checks(self):
        src = workflow_source("decision.ts")
        self.assertNotRegex(src, r"\bagent(\.try)?\(", "decision has no model step")
        # Test-edit: the forward-gate step writes card-answer-forward-failed (a forward that did not reach its gate's run); that one outcome is allowed.
        # Every other outcome and quoted word must still not end in -failed.
        rest = src.replace("card-answer-forward-failed", "")
        self.assertNotRegex(rest, r"""outcome:\s*["'`][\w-]*-failed""", "no outcome ends in -failed except the forward step's")
        self.assertNotRegex(rest, r"""["'][\w-]*-failed["']""")
        self.assertRegex(src, r"asks:\s*\{\s*decision:")
        self.assertNotIn("triggers", src, "decision runs only when started: no schedule")
        self.assertEqual({k: v for k, v in ask_ban.scan_tree(REPO).items() if "decision" in str(k)}, {}, "a bare ask in decision.ts")


if __name__ == "__main__":
    unittest.main()
