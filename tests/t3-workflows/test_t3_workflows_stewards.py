#!/usr/bin/env python3
"""Black-box and runtime-contract tests for native ~/.t3/workflows/: the stewards, the prechecks, the watchdog's read of the Plane sync log, the schedule approvals, the work profile and the seat models file.

The tests are one file of three (this one, test_t3_workflows_gate_and_watchdog.py, test_t3_workflows_stewards.py), split so the three run at the same time and each takes about
a third of the time. Each runs the workflows against the strict stand-in for the T3 runtime in harness_lib.py (its PRELUDE).

    python3 tests/t3-workflows/test_t3_workflows_stewards.py
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_tree  # noqa: E402
import node_worker  # noqa: E402
from harness_lib import EXPECTED_APPROVALS, full_seat  # noqa: E402
from harness_lib import APPROVALS, OMARCHY_T3_RECURRING, OMARCHY_STEWARDS, EXPECTED_FILES, EXPECTED_K8S_CRONJOBS, EXPECTED_SCHEDULED, EXPECTED_STEWARDS, EXPECTED_SYSTEMD_TIMERS, EXPECTED_SYSTEM_TIMERS, EXPECTED_T3_REMINDERS, EXPECTED_T3_TASKS, EXPECTED_USER_TIMERS, LINK_RENEW, MODELS, REPO, SEAT_NAMES, WATCHDOG_END, WATCHDOG_PLANE_LOG_ONLY, WATCHDOG_SETUP, run_harness, workflow_source  # noqa: E402


STEWARDS = r"""
runScenario(async () => {
const names = registered.map((w) => w.name).filter((n) => n.startsWith('steward-') || n === 'watchdog-hourly' || n === 'link-renew-daily').sort();
const threadsFile = process.env.STEWARD_THREADS_PATH;
const saved = () => (fs.existsSync(threadsFile) ? JSON.parse(fs.readFileSync(threadsFile, 'utf8')) : {});
const scoutModel = modelOf(seatModels.scout);

// first run: a new thread on the scout model; its id is saved
const first = await runAsync('steward-board-grooming', {});
same(first.calls.map((c) => c.name), ['run-steward'], 'first run agent calls');
const c1 = first.calls[0].opts;
same(c1.model, scoutModel, 'steward runs on the scout seat model from ~/.config/agent-harness/seat-models.json');
if (c1.thread !== undefined || !c1.project || c1.title !== 'steward-board-grooming') fail(`first run must start a new thread: ${JSON.stringify(c1)}`);
if (!c1.brief.startsWith(`Seat: Scout — ${seatModels.scout.label}\nJob: checks\n`)) fail(`brief does not open with the scout seat line: ${c1.brief.slice(0, 80)}`);
const id1 = saved()['steward-board-grooming'];
if (!id1) fail(`first run did not save the thread id: ${JSON.stringify(saved())}`);
const savedRows = (key) => logRows().filter((r) => r.outcome === 'thread-saved' && r.threadKey === key);
same(savedRows('steward-board-grooming').map((r) => r.threadId), [id1], 'the first run logs one thread-saved row with the saved id');

// second run: continues that thread, with thread only
const second = (await runAsync('steward-board-grooming', {}));
const c2 = second.calls[0].opts;
same(Object.keys(c2).sort(), ['brief', 'quiet', 'returns', 'thread', 'timeout'], 'second run options (nothing that shapes a new thread)');
same(c2.thread, { threadId: id1 }, 'second run continues the saved thread');
same(saved()['steward-board-grooming'], id1, 'the saved id is unchanged when the thread is continued');
same(savedRows('steward-board-grooming').length, 1, 'continuing a saved thread logs no thread-saved row');
const configureArgs = (id, m) => ['thread', 'configure', id, '--provider', m.instanceId, '--model', m.model, ...m.options.flatMap((o) => ['--option', `${o.id}=${o.value}`])];
same(configures(), [configureArgs(id1, scoutModel)], 'a new thread is started on the scout model; only a continued one is given it');

// the owner points the scout setting at another model: the saved thread is given that model before its turn, and keeps its id
const otherModels = path.join(path.dirname(threadsFile), 'other-scout-models.json');
const otherData = JSON.parse(fs.readFileSync(modelsPath, 'utf8'));
otherData.scout = { label: 'Another scout', instanceId: 'antigravity', model: 'gemini-4-hydrogen', options: [{ id: 'thought_level', value: 'medium' }] };
fs.writeFileSync(otherModels, JSON.stringify(otherData));
process.env.SEAT_MODELS_PATH = otherModels;
const switched = await runAsync('steward-board-grooming', {});
if (switched.calls.length !== 1) fail(`the run on another scout model: ${JSON.stringify(switched.result)}`);
same(configures().at(-1), configureArgs(id1, modelOf(otherData.scout)), 'a changed scout setting reaches the saved thread');
same(switched.calls[0].opts.thread, { threadId: id1 }, 'the thread that got the new model is the one that runs');
process.env.SEAT_MODELS_PATH = modelsPath;

// the model cannot be set: the read still runs, and the log says the model may be old
setSendMode('fail');
const unset = await runAsync('steward-board-grooming', {});
setSendMode('ok');
same(unset.calls.map((c) => c.name), ['run-steward'], 'a failed model switch does not stop the read');
same(logRows().filter((r) => r.outcome === 'thread-model-not-set').map((r) => [r.workflow, r.threadId]), [['steward-board-grooming', id1]], 'a failed model switch is logged once, with the thread');

// another steward has its own thread
const effRun = await runAsync('steward-token-efficiency', {});
const idBudget = saved()['steward-token-efficiency'];
if (!idBudget || idBudget === id1) fail(`each steward needs its own thread: ${JSON.stringify(saved())}`);
same(effRun.calls[0].opts.timeout, '30 minutes', 'steward-token-efficiency gets a 30-minute turn, not the default');
same(saved()['steward-board-grooming'], id1, 'a second steward leaves the first one\'s thread alone');

// the saved thread is gone: start a new one, save its id, keep going
script.deadThreads.add(id1);
const recovered = (await runAsync('steward-board-grooming', {}));
same(recovered.calls.map((c) => c.name), ['run-steward', 'run-steward-new-thread'], 'recovery agent calls');
if (recovered.calls[1].opts.thread !== undefined || !recovered.calls[1].opts.project) fail(`recovery must start a new thread: ${JSON.stringify(recovered.calls[1].opts)}`);
const id2 = saved()['steward-board-grooming'];
if (!id2 || id2 === id1) fail(`recovery did not save the new thread id: ${JSON.stringify(saved())}`);
if (!['healthy', 'flagged'].includes(recovered.result.outcome)) fail(`recovery run outcome: ${JSON.stringify(recovered.result)}`);
if (!logRows().some((r) => r.workflow === 'steward-board-grooming' && r.outcome === 'thread-reuse-failed')) fail('lost thread not logged');
same(savedRows('steward-board-grooming').map((r) => r.threadId), [id1, id2], 'recovery logs one thread-saved row with the new id');
const after = (await runAsync('steward-board-grooming', {}));
same(after.calls[0].opts.thread, { threadId: id2 }, 'the run after recovery continues the new thread');

// a turn failure (e.g. a timeout) on a live thread keeps the saved threadId and never spawns a second thread
script.fails = (n) => (n === 'run-steward' ? 'turn timed out after 10 minutes' : null);
const timedOut = (await runAsync('steward-board-grooming', {}));
script.fails = () => null;
same(timedOut.calls.map((c) => c.name), ['run-steward'], 'timeout on live thread must not start a new thread');
if (timedOut.result.outcome !== 'failed') fail(`timeout outcome must be failed: ${JSON.stringify(timedOut.result)}`);
same(saved()['steward-board-grooming'], id2, 'timeout on live thread must keep the saved thread id');
const liveFail = logRows().filter((r) => r.workflow === 'steward-board-grooming' && r.outcome === 'turn-failed');
same(liveFail.map((r) => [r.threadKey, r.threadId]), [['steward-board-grooming', id2]], 'the turn-failed row names the key and the thread, so a stuck key can be told from a fixed one');

// non-array options in the seat model file are rejected by loadSeatModels()
const badModels = path.join(path.dirname(threadsFile), 'bad-options-models.json');
const badData = JSON.parse(fs.readFileSync(modelsPath, 'utf8'));
badData.scout.options = { effort: 'xhigh' };
fs.writeFileSync(badModels, JSON.stringify(badData));
process.env.SEAT_MODELS_PATH = badModels;
const badOpts = await runAsync('steward-token-efficiency', {});
if (badOpts.result.outcome !== 'config-failed' || badOpts.calls.length !== 0) fail(`object options must be rejected: ${JSON.stringify(badOpts)}`);
process.env.SEAT_MODELS_PATH = modelsPath;

// the file is written whole: no temp file is left beside it, and it parses
const leftovers = fs.readdirSync(path.dirname(threadsFile)).filter((f) => f.includes('steward-threads.json') && f !== 'steward-threads.json');
same(leftovers, [], 'temp files left beside steward-threads.json');

// a damaged thread file is the same as none: a new thread, no crash
fs.writeFileSync(threadsFile, '{not json');
const healed = (await runAsync('steward-board-grooming', {}));
if (healed.calls[0].opts.thread !== undefined || !saved()['steward-board-grooming']) fail('a damaged steward-threads.json must lead to a new thread and a rewritten file');
same(healed.calls[0].opts.timeout, '19 minutes', 'a steward with no timeout of its own keeps the default');

// a damaged thread file is set aside, not dropped: one copy named by the hash of its bytes, the new thread saved to a clean file
const threadsDir = path.dirname(threadsFile);
const asideFiles = () => fs.readdirSync(threadsDir).filter((f) => f.startsWith('steward-threads.json.corrupt-')).sort();
const clearAside = () => { for (const f of asideFiles()) fs.rmSync(path.join(threadsDir, f)); fs.rmSync(threadsFile, { force: true }); };
const corruptRows = () => logRows().filter((r) => r.workflow === 'stewards' && r.outcome === 'threads-file-corrupt');
const asideName = (bytes) => `steward-threads.json.corrupt-${sha256(bytes).slice(0, 12)}`;
same(asideFiles(), [asideName('{not json')], 'the damaged file was set aside under the hash of its bytes');
same(fs.readFileSync(path.join(threadsDir, asideName('{not json')), 'utf8'), '{not json', 'the set-aside copy holds the original bytes');
if (corruptRows().length < 1) fail('a damaged steward-threads.json was not logged');
for (const [label, bytes] of [['invalid JSON', '{oops'], ['an array', '["a"]'], ['a number', '42'], ['a string', '"x"'], ['null', 'null']]) {
  clearAside();
  fs.writeFileSync(threadsFile, bytes);
  const rowsBefore = corruptRows().length;
  const r = await runAsync('steward-board-grooming', {});
  if (r.calls[0].opts.thread !== undefined) fail(`${label}: a damaged threads file must start a new thread: ${JSON.stringify(r.calls[0].opts)}`);
  same(asideFiles(), [asideName(bytes)], `${label}: one copy, named by the hash`);
  same(fs.readFileSync(path.join(threadsDir, asideName(bytes)), 'utf8'), bytes, `${label}: the copy holds the original bytes`);
  same(Object.keys(saved()), ['steward-board-grooming'], `${label}: the new thread is saved to a clean file`);
  same(corruptRows().length - rowsBefore, 1, `${label}: logged once`);
  // the next run finds a clean file and sets nothing aside
  await runAsync('steward-board-grooming', {});
  same([asideFiles().length, corruptRows().length - rowsBefore], [1, 1], `${label}: a second run quarantines nothing`);
}
// the same bytes twice give one file, not two (a replay, or damage that comes back)
clearAside();
fs.writeFileSync(threadsFile, '[1]');
await runAsync('steward-board-grooming', {});
fs.writeFileSync(threadsFile, '[1]');
await runAsync('steward-board-grooming', {});
same(asideFiles(), [asideName('[1]')], 'the same damaged bytes twice make one set-aside file');
// some keys good, some not: the good ones are kept and written back clean, the original is kept whole
clearAside();
const mixed = JSON.stringify({ 'steward-board-grooming': 'T-keep', 'steward-retro': 7, 'steward-token-efficiency': null });
fs.writeFileSync(threadsFile, mixed);
const keptRun = await runAsync('steward-board-grooming', {});
same(keptRun.calls[0].opts.thread, { threadId: 'T-keep' }, 'the string-valued key survives and is continued');
same(saved(), { 'steward-board-grooming': 'T-keep' }, 'the clean file holds only the string-valued keys');
same(asideFiles(), [asideName(mixed)], 'one copy of the mixed file');
same(fs.readFileSync(path.join(threadsDir, asideName(mixed)), 'utf8'), mixed, 'the copy of the mixed file is whole');
// a folder that cannot be written (EROFS) ends the save, not the run, and never writes over the damaged bytes
clearAside();
fs.writeFileSync(threadsFile, '{oops');
const realRename = fs.renameSync;
fs.renameSync = () => { const e = new Error('EROFS: read-only file system, rename'); e.code = 'EROFS'; throw e; };
let roRun;
try {
  roRun = await runAsync('steward-board-grooming', {});
} finally {
  fs.renameSync = realRename;
}
if (!['healthy', 'flagged'].includes(roRun.result.outcome)) fail(`a read-only folder must not stop the run: ${JSON.stringify(roRun.result)}`);
same(fs.readFileSync(threadsFile, 'utf8'), '{oops', 'a failed set-aside leaves the damaged bytes where they are (never written over)');
same(asideFiles(), [], 'nothing was set aside when the rename failed');
const roRows = corruptRows().slice(-2);
if (roRows.length < 2 || !roRows.every((r) => /could not set the file aside/.test(r.detail) && /EROFS/.test(r.detail))) fail(`the failed step was not logged by both the load and the save: ${JSON.stringify(roRows)}`);
// a thread file that cannot be written at all (its folder is a file): the save is logged and skipped, the run still ends
clearAside();
const notADir = path.join(tmpRoot, 'not-a-dir');
fs.writeFileSync(notADir, 'x');
process.env.STEWARD_THREADS_PATH = path.join(notADir, 'steward-threads.json');
const rowsBeforeWrite = corruptRows().length;
const savedRowsBeforeWrite = logRows().filter((r) => r.outcome === 'thread-saved').length;
const noWrite = await runAsync('steward-board-grooming', {});
process.env.STEWARD_THREADS_PATH = threadsFile;
if (!['healthy', 'flagged'].includes(noWrite.result.outcome)) fail(`an unwritable thread file must not stop the run: ${JSON.stringify(noWrite.result)}`);
if (!corruptRows().slice(rowsBeforeWrite).some((r) => /could not write the thread file/.test(r.detail))) fail('the failed write was not logged');
same(logRows().filter((r) => r.outcome === 'thread-saved').length, savedRowsBeforeWrite, 'a save that failed writes no thread-saved row');
clearAside();

script.reply = () => 'HEALTHY';

// the steward briefs: every steward that wakes a model says it is read-only and never tells the scout to run the retired coordinator or ledger commands
const WEEKDAY = { 'steward-retro-intent-replay': 1 };
const reads = [];
const stewardCall = (r) => r.calls.find((c) => c.name.startsWith('run-steward'));   // not a look-back job's helper on a linked computer
const origDay = Date.prototype.getDay;
for (const st of names.filter((n) => n.startsWith('steward-') && n !== 'steward-retro-mistakes-report' && n !== 'steward-obligations')) {   // steward-obligations is pinned to omarchy and has its own scenario
  Date.prototype.getDay = () => (st in WEEKDAY ? WEEKDAY[st] : 3);
  try {
    const r = await runHome(st);
    if (r.calls.length === 0) fail(`${st} did not wake the model: ${JSON.stringify(r.result)}`);
    const { opts } = stewardCall(r);
    const brief = opts.brief;
    reads.push({ st, opts, thread: script.agentOutcomes['run-steward'].thread.threadId, at: registered.find((w) => w.name === st).opts.triggers[0].t });
    const secondLine = 'what it needs from the Coordinator';
    if (!brief.includes(`line 1 of your reply says in one plain sentence what you found, and line 2 ${secondLine}`)) fail(`${st} must be told how a finding starts: ${brief}`);
    // The Monday intent replay publishes exactly one shartifacts page (legacy retro lead parity); every other steward is read-only.
    if (st === 'steward-retro-intent-replay') {
      if (!/shartifacts/.test(brief)) fail(`${st} must post its page on shartifacts: ${brief}`);
      if (/publish nothing/i.test(brief)) fail(`${st} must not say "Publish nothing": ${brief}`);
      if (!/Edit no repo or file, open no PR/.test(brief)) fail(`${st} must still forbid repo edits and PRs: ${brief}`);
    } else if (!/read-only/i.test(brief) && !/change nothing/i.test(brief)) fail(`${st} brief must say it is read-only: ${brief}`);
    // Scout has no role file: a scout brief carries its standing rules itself, and a lead brief does not.
    for (const rule of [/read your earlier turns first and report only what changed/, /Give the source of every number/]) if (brief.startsWith('Seat: Scout') !== rule.test(brief)) fail(`${st}: the daily-read rule ${rule} belongs in scout briefs only: ${brief}`);
    // The two limit warnings report the burn-rate reading and nothing about cost; the daily one must say so when there is no reading.
    if (st.startsWith('steward-token-') && /spend|cost|cache|per seat|workstream/i.test(brief.replace(/^Seat: .*$/gm, '').split('Check output:')[0])) fail(`${st} must not ask for cost, spend, cache ratios or workstreams: ${brief}`);
    if (st === 'steward-token-efficiency' && !(/reading is missing/.test(brief) && /a `finding`, never `healthy`/.test(brief))) fail(`${st} must say plainly that the reading is missing, never HEALTHY: ${brief}`);
    if (st === 'steward-retro-intent-replay' && !(/do not run `review-intent` yourself/.test(brief) && /fresh Opus reviewer/.test(brief) && /merged head/.test(brief))) fail(`${st} must run a fresh Opus reviewer on the merged head, against the block it is given: ${brief}`);
    // the report line: the steward's own name, stage run-steward and its seat word (never the model label)
    const rep = brief.match(/agent-report '([^']*)' 'run-steward' (\w+) "one line"/);
    if (!rep || rep[1] !== st || rep[2] !== (brief.startsWith('Seat: Lead') ? 'lead' : 'scout') || !/do not stop or ask/.test(brief)) fail(`${st} brief must carry the agent-report line with its name and seat: ${brief}`);
    if (/run (the )?`?(coordinator|ledger)\b/i.test(brief) || /`?ledger (open|decide|publish-plan|owe|workstream)\b|coordinator board/i.test(brief)) fail(`${st} brief tells the scout to run a retired command: ${brief}`);
  } finally {
    Date.prototype.getDay = origDay;
  }
}
// T3 waits for a result that a later turn submits only when it is asked for one (`returns`) and told how long to wait (`quiet`), and never past the time limit.
if (reads.length < 5) fail(`too few stewards were read: ${reads.map((r) => r.st)}`);
for (const { st, opts } of reads) checkResultOptions(st, opts);
// The same on a thread that has earlier turns, where the brief also says to report only what changed. The log goes first, or the every-third-day read would be skipped.
for (const { st } of reads) {
  fs.rmSync(path.join(tmpState, 'agent-ops', 'workflows.jsonl'), { force: true });
  Date.prototype.getDay = () => (st in WEEKDAY ? WEEKDAY[st] : 3);
  try {
    const { opts } = stewardCall(await runHome(st));
    if (!opts.thread) fail(`${st}: the second read must continue its thread`);
    checkResultOptions(`${st}, continued`, opts);
  } finally {
    Date.prototype.getDay = origDay;
  }
}
// Two stewards on one thread: the earlier one's limit ends before the later one starts, or a result could go to the wrong run.
const minutesOf = (t) => Number(t.slice(0, 2)) * 60 + Number(t.slice(3));
const pairs = reads.flatMap((a) => reads.filter((b) => a.at && b.at && a.thread === b.thread && a.at < b.at).map((b) => [a, b]));
if (!pairs.some(([a, b]) => a.st === 'steward-board-grooming' && b.st === 'steward-board-gaps')) fail(`the board stewards share a thread: ${JSON.stringify(pairs.map(([a, b]) => [a.st, b.st]))}`);
for (const [a, b] of pairs) if (minutesOf(a.at) + spanMs(a.opts.timeout) / 60_000 >= minutesOf(b.at)) fail(`${a.st} (${a.at}, ${a.opts.timeout}) may still run when ${b.st} starts on the same thread at ${b.at}`);
// steward-retro-mistakes-report carries the folded daily + Monday retro synthesis text (stewards.ts)
{
  const src = fs.readFileSync(path.join(repoRoot, 'dot_t3/workflows/stewards.ts'), 'utf8');
  if (!/weekly retro/i.test(src) || !/closeout/.test(src)) fail('steward-retro-mistakes-report must include the folded daily/Monday retro synthesis');
}

// no usable seat file: this steward ends with its own outcome and starts no agent; watchdog-hourly is not touched
process.env.SEAT_MODELS_PATH = '/nonexistent/models.json';
const noSeats = await runAsync('steward-token-efficiency', {});
if (noSeats.result.outcome !== 'config-failed' || noSeats.calls.length !== 0) fail(`no seat file: ${JSON.stringify(noSeats)}`);
const wd = await runAsync('watchdog-hourly', {});
if (!['healthy', 'skipped-disabled', 'info-logged', 'told'].includes(wd.result.outcome)) fail(`watchdog broke without a seat file: ${JSON.stringify(wd.result)}`);
process.env.SEAT_MODELS_PATH = modelsPath;

// a steward switched off in schedule-approvals.yaml starts nothing
const off = approvalsRaw => approvalsRaw.replace(/(  steward-board-grooming:\n[\s\S]*?enabled:\s*)true/, '$1false');
fs.writeFileSync(path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'), off(fs.readFileSync(runtimeApprovalsPath, 'utf8')));
const disabled = (await runAsync('steward-board-grooming', {}));
if (disabled.result.outcome !== 'skipped-disabled' || disabled.calls.length !== 0) fail(`a disabled steward ran: ${JSON.stringify(disabled)}`);

// as shipped, the two old Claude checks start nothing on their own host (test_t3_workflows.py checks that every other row is still on)
fs.copyFileSync(approvalsPath, path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'));
for (const st of ['steward-token-efficiency', 'steward-token-burn-rate', 'steward-board-gaps']) {
  const shipped = await runAsync(st, {});
  if (shipped.result.outcome !== 'skipped-disabled' || shipped.calls.length !== 0) fail(`${st} must ship switched off: ${JSON.stringify(shipped)}`);
}

// STEWARD_HOSTNAME decides where an entry with hosts: runs. The shipped approvals pin the stewards to agent-host: another host starts nothing and says which host it was in the log.
const cfgApprovals = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
fs.copyFileSync(runtimeApprovalsPath, cfgApprovals);
process.env.STEWARD_HOSTNAME = 'omarchy';
for (const st of ['steward-token-burn-rate', 'steward-board-gaps', 'steward-board-grooming', 'link-renew-daily']) {
  const elsewhere = await runAsync(st, {});
  if (elsewhere.result.outcome !== 'skipped-disabled' || elsewhere.calls.length !== 0) fail(`${st} ran on a host that is not listed: ${JSON.stringify(elsewhere)}`);
}
const skipRow = logRows().filter((r) => r.workflow === 'steward-board-grooming' && r.outcome === 'skipped-disabled').pop();
if (!skipRow || !skipRow.detail.includes('omarchy')) fail(`the skip does not say which host it was: ${JSON.stringify(skipRow)}`);
process.env.STEWARD_HOSTNAME = 'agent-host';
const listed = await runAsync('steward-board-grooming', {});
if (listed.result.outcome === 'skipped-disabled' || listed.calls.length === 0) fail(`a steward did not run on its listed host: ${JSON.stringify(listed)}`);
// moving the pin moves the steward
const pinTo = (name, list) => fs.writeFileSync(cfgApprovals, fs.readFileSync(runtimeApprovalsPath, 'utf8').replace(new RegExp(`(  ${name}:\\n[\\s\\S]*?)    hosts: \\[[^\\]]*\\]\\n`), `$1    hosts: [${list}]\n`));
pinTo('steward-board-grooming', 'omarchy');
process.env.STEWARD_HOSTNAME = 'omarchy';
if ((await runAsync('steward-board-grooming', {})).result.outcome === 'skipped-disabled') fail('a steward pinned to omarchy did not run there');
process.env.STEWARD_HOSTNAME = 'agent-host';
if ((await runAsync('steward-board-grooming', {})).result.outcome !== 'skipped-disabled') fail('a steward pinned to omarchy ran on agent-host');
// an entry without hosts: runs on any host
fs.writeFileSync(cfgApprovals, fs.readFileSync(runtimeApprovalsPath, 'utf8').replace(/^    hosts: \[[^\]]*\]\n/gm, ''));
process.env.STEWARD_HOSTNAME = 'some-other-host';
if ((await runAsync('steward-board-grooming', {})).result.outcome === 'skipped-disabled') fail('an entry without hosts: was skipped');
// the watchdog runs on both personal machines, and not on a third
fs.copyFileSync(runtimeApprovalsPath, cfgApprovals);
for (const host of ['omarchy', 'agent-host']) {
  process.env.STEWARD_HOSTNAME = host;
  if ((await runAsync('watchdog-hourly', {})).result.outcome === 'skipped-disabled') fail(`the watchdog was skipped on ${host}`);
}
process.env.STEWARD_HOSTNAME = 'laptop';
same((await runAsync('watchdog-hourly', {})).result.outcome, 'skipped-disabled', 'the watchdog on a host that is not listed');
process.env.STEWARD_HOSTNAME = 'agent-host';
fs.copyFileSync(runtimeApprovalsPath, cfgApprovals);

console.log(JSON.stringify({ ok: true, names, triggers: Object.fromEntries(registered.filter((w) => names.includes(w.name)).map((w) => [w.name, w.opts.triggers])) }));
});
"""


# The wording of the daily audit's message, on rows alone: no run, no files, no steward.
REPORT = r"""
runScenario(async () => {
const row = (id, more = {}) => ({ id, first_seen: '2030-01-03', words: `words ${id}`, target: `target ${id}`, verdict: 'DROPPED', evidence: `found ${id}`, reason: 'new', ...more });
const report = (rows, { notRead = [] } = {}) => stewardsMod.findingsMessage(rows, notRead, 'LEDGER');
const NEEDS = 'It needs you to check each one against the live state, and to act on what is still open.';
const found = (n) => (n === 1 ? '1 thing the owner asked for or was promised seems to be still open.' : `${n} things the owner asked for or was promised seem to be still open.`);
const head = (counts, notRead = 0) => `${found(parseInt(counts, 10))}\n${NEEDS}\nFindings: ${counts}. Not read: ${notRead}. Every open finding: LEDGER`;
const block = (id, verdict = 'DROPPED', reason = 'new') => `\n\n${id} ${reason}, ${verdict}, found 2030-01-03: target ${id}\nasked: words ${id}\nfound: found ${id}`;

same(report([row('A'), row('G', { verdict: 'PARTIAL' }), row('H')]), `${head('3 (3 new; 2 DROPPED, 1 PARTIAL)')}${block('A')}${block('G', 'PARTIAL')}${block('H')}`, 'every row, counted by verdict');
// why each one is sent, counted and on its row
const why = { A: ['changed', 'changed'], C: ['new', 'new'], E: ['redeliver', 'redelivered'], F: ['later-word', 'later-word'], G: ['', 'reason not known'], H: [undefined, 'reason not known'] };
same(report(Object.entries(why).map(([id, [reason]]) => row(id, { reason }))),
  `${head('6 (1 changed, 1 new, 1 redelivered, 1 later-word, 2 reason not known; 6 DROPPED)')}${Object.entries(why).map(([id, [, words]]) => block(id, 'DROPPED', words)).join('')}`, 'the reason of every row');
// told on an earlier day: one line each, below the new ones; alone, the message says at once that it holds nothing new
const old = (id) => row(id, { reason: 'standing', first_seen: '2030-01-01' });
const lines = (...ids) => `\n\nStill open, told before:\n${ids.map((id) => `${id} since 2030-01-01, DROPPED: target ${id}`).join('\n')}`;
same(report([old('A'), row('B'), old('C')]), `${head('3 (2 standing, 1 new; 3 DROPPED)')}${block('B')}${lines('A', 'C')}`, 'new ones first and whole, the others in one line');
same(report([old('A')]), `${head('1 (1 standing; 1 DROPPED)').replace('still open.', 'still open, all told before.')}${lines('A')}`, 'nothing new');
// the reasons are read by column name, and a file that is not that table gives none
for (const [text, want] of [['id\treason\tthread\nA\tnew\tt\nB\tstanding\tt', { A: 'new', B: 'standing' }], ['reason\tid\nnew\tA', { A: 'new' }], ['id\treason\nA', { A: '' }], ['id\twhy\nA\tnew', {}], ['name\treason\nA\tnew', {}], ['', {}]])
  same(Object.fromEntries(stewardsMod.sendReasons(text)), want, `reasons in ${JSON.stringify(text)}`);
same(report([]), 'HEALTHY', 'nothing to send is the all-clear');
// the pages not read
same(stewardsMod.findingsMessage([row('A')], undefined, 'LEDGER'), `${head('1 (1 new; 1 DROPPED)', 'not known')}${block('A')}`, 'what was not read is not known: never 0');
same(report([row('A')], { notRead: ['one page', 'two page'] }), `${head('1 (1 new; 1 DROPPED)', 2)}${block('A')}\n\nNot read:\none page\ntwo page`, 'the pages not read are counted and listed');
console.log(JSON.stringify({ ok: true }));
});
"""


# The audit's turn ends without a submitted result (the limit is reached, or it submits nothing). `process.argv[6]`: `settled`, this run's list was settled before that; `not-settled`, it was not. Each on a saved thread and on a new one.
OBLIGATIONS_NO_RESULT = r"""
runScenario(async () => {
process.env.STEWARD_HOSTNAME = 'omarchy';
const NAME = 'steward-obligations', settled = process.argv[6] === 'settled';
process.env.STEWARD_SETTLE_WAIT_MS = '200';   // a run that waits for the list, which it must not, ends soon
const ROW = { id: 'F20300103-1', first_seen: '2030-01-03', target: 'the nightly export job', words: 'move the export first', verdict: 'DROPPED', evidence: 'no such job', reason: 'new' };
const rows = () => logRows().filter((r) => r.workflow === NAME && r.stage !== 'ask-owner' && !['thread-saved', 'model-chosen', 'run-cost'].includes(r.outcome)).map((r) => r.outcome);
const ackCalls = () => standingCalls().filter((c) => c.startsWith('ack ')).length;
script.failsWithThread = () => true;
for (const thread of ['new', 'saved']) for (const why of ["the agent's turn was stopped: it was not done after 2h", 'the agent did not return a result: its turn ended with none accepted']) for (const found of [[ROW], []]) {
  const what = `${thread} thread, ${found.length} findings, ${why}`;
  for (const f of [path.join(tmpState, 'agent-ops', 'workflows.jsonl'), t3SendLog, standingLog, settleLog, ...(thread === 'new' ? [process.env.STEWARD_THREADS_PATH] : [])]) fs.rmSync(f, { force: true });
  setStanding({ wake: true, out: '/tmp/OUT-SENTINEL', text: 'OUT: /tmp/OUT-SENTINEL', counts: {} });
  setReport(found);
  setSettle(settled ? 'ok' : 'none');
  if (!settled) {   // the settled list of another run does not count
    fs.mkdirSync(path.dirname(settleLog), { recursive: true });
    fs.writeFileSync(settleLog, JSON.stringify({ action: 'standing-settle', outcome: 'ok', run_id: '1' }) + '\n');
  }
  script.fails = () => why;
  const run = await runAsync(NAME, {});
  same([run.calls.map((c) => c.name), Boolean(run.calls[0].opts.thread)], [['run-steward'], false], `${what}: one turn, in a new thread`);
  // why the turn gave no result is logged each time, also when the run is reported from its list
  const failed = logRows().filter((r) => r.workflow === NAME && r.outcome === 'turn-failed').map((r) => [r.detail, r.run_id, r.threadId]);
  same(failed, [[why, Number(standingCalls()[0].split(' ').pop()), JSON.parse(fs.readFileSync(process.env.STEWARD_THREADS_PATH, 'utf8'))[NAME]]], `${what}: one turn-failed row, with the reason, the run and the thread`);
  same(logRows().filter((r) => r.outcome === 'run-cost').length, 1, `${what}: the cost is logged, also when the run fails`);
  const got = [run.result.outcome, rows(), sends().length, ackCalls(), asks.length];
  if (!settled) {
    same(got, ['failed', ['turn-failed'], 1, 0, 0], `${what}: it fails, and nothing is acked`);
    if (!sends()[0].stdin.includes(why) || sends()[0].stdin.includes(ROW.target)) fail(`${what}: the notice says why, and holds no finding: ${sends()[0].stdin}`);
    if ('settle-deadline' in script.journal) fail(`${what}: the run waited for the list`);
  } else if (found.length) {
    same(got, ['flagged', ['turn-failed', 'flagged', 'delivered'], 1, 1, 0], `${what}: the settled list is sent and acked`);
    if (!sends()[0].stdin.includes(ROW.target)) fail(`${what}: the message holds the finding: ${sends()[0].stdin}`);
  } else same(got, ['healthy', ['turn-failed', 'healthy'], 0, 0, 0], `${what}: a settled list with nothing to send`);
}
console.log(JSON.stringify({ ok: true }));
});
"""


# steward-obligations (the dropped-asks audit, every hour): pinned to omarchy, a model-free check from the skill's standing.py, findings to the Coordinator thread as one message and no card.
OBLIGATIONS = r"""
runScenario(async () => {
process.env.STEWARD_HOSTNAME = 'omarchy';
const NAME = 'steward-obligations';
const HEADER = 'steward-obligations: unvouched leads, check live state before acting.';
// the message starts as every finding does: what was found, what it needs; then the header and the counts
const opening = (found) => `${found} to be still open.\nIt needs you to check each one against the live state, and to act on what is still open.\n${HEADER}\n`;
const many = (n) => opening(`${n} things the owner asked for or was promised seem`);
const rowsOf = (name) => logRows().filter((r) => r.workflow === name && r.stage !== 'ask-owner');
const outcomes = () => rowsOf(NAME).map((r) => r.outcome);
const clearAll = () => { fs.rmSync(path.join(tmpState, 'agent-ops', 'workflows.jsonl'), { force: true }); fs.rmSync(t3SendLog, { force: true }); fs.rmSync(standingLog, { force: true }); fs.rmSync(settleLog, { force: true }); asks.length = 0; setSendMode('ok'); setStandingAck('ok'); setReport([]); setSettle('ok'); };
const woke = { wake: true, out: '/tmp/OUT-SENTINEL', text: 'OUT: /tmp/OUT-SENTINEL\nwindow: [a, b)', counts: {} };
const savedThread = () => JSON.parse(fs.readFileSync(process.env.STEWARD_THREADS_PATH, 'utf8'))[NAME];
const ackCalls = () => standingCalls().filter((c) => c.startsWith('ack '));
script.answer = () => 'ack';

for (const damaged of [false, true]) {
  clearAll();
  const home = path.join(tmpRoot, 'chat-store-' + damaged);
  const previous = process.env.T3CODE_HOME;
  process.env.T3CODE_HOME = home;
  process.env.STEWARD_SKILLS_DIR = path.dirname(path.dirname(realStanding));
  const standing = (...args) => execFileSync('python3', ['-I', '-B', path.join(realStanding, 'standing.py'), ...args], { encoding: 'utf8' });
  fs.mkdirSync(path.join(home, 'workflows'), { recursive: true });
  fs.writeFileSync(path.join(home, 'workflows', 'decision.ts'), 'const MAIN_THREAD_ID = "chat";');
  fs.rmSync(path.join(tmpState, "auditing-obligations", "standing"), { recursive: true, force: true });
  execFileSync('python3', ['-I', '-B', '-c', `
from pathlib import Path
import sys, json, datetime
sys.path.insert(0, sys.argv[1])
from t3_store import add
home = Path(sys.argv[2])
add(home, 'orchestration_v2_projection_threads', thread_id='chat', title='Personal', archived_at=None, deleted_at=None, payload_json='{}')
for mid, role, minutes, text in [('answer','assistant',3,'The file was sent.'), ('owner','user',2,'No, it is still pending.')]:
    when = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes)
    add(home, 'orchestration_v2_projection_messages', message_id=mid, thread_id='chat', run_id=mid, role=role,
        created_at=when.strftime('%Y-%m-%dT%H:%M:%S.000Z'), streaming=0, payload_json=json.dumps(dict(createdBy=role,text=text)))
`, path.resolve(wfDir, '../../tests/support'), home]);
  script.reply = (_, opts) => {
    const out = opts.brief.match(/^OUT: (.+)$/m)[1];
    standing('settle', '--out', out, '--empty');
    if (damaged) fs.writeFileSync(path.join(out, '../../open.tsv'), 'damaged ledger');
    same(JSON.parse(standing('capture', '--list')), ['owner'], 'the reader gets the correction');
    return '["owner",["linked","answer"]]';
  };
  const audit = await runAsync(NAME, {});
  same([audit.result.outcome, audit.calls.length, sends().length], damaged ? ['report-failed', 1, 1] : ['healthy', 1, 0], 'one reader and only a report failure notifies');
  const saves = fs.readFileSync(settleLog, 'utf8').trim().split('\n').map(JSON.parse).filter(row => row.action === 'standing-capture' && row.run_id);
  same(saves.map(row => row.linked), [1], 'one save even when the settled report cannot be read');
  same(JSON.parse(standing('candidate', 'owner')), { text: 'The file was sent.' }, 'workflow saved the earlier reply');
  same(JSON.parse(standing('capture', '--list')), [], 'answered once');
  same(fs.readdirSync(path.join(tmpState, 'auditing-obligations', 'standing', 'corrections')).length, 1, 'one candidate');
  if (previous === undefined) delete process.env.T3CODE_HOME; else process.env.T3CODE_HOME = previous;
  process.env.STEWARD_SKILLS_DIR = skillsDir;
}
// a quiet day: the check says no, so no model starts, nothing is sent, and the row carries the run id the check was given
clearAll();
setStanding({ wake: false, text: 'nothing new' });
let r = await runAsync(NAME, {});
same([r.result.outcome, r.calls.length, sends().length, asks.length], ['precheck-quiet', 0, 0, 0], 'a quiet check starts no model and sends nothing');
const inputsCall = standingCalls()[0];
if (!/^inputs --run-id \d+$/.test(inputsCall)) fail(`the check is run as "standing.py inputs --run-id <id>": ${JSON.stringify(standingCalls())}`);
const runId = Number(inputsCall.split(' ').pop());
if (!rowsOf(NAME).length || !rowsOf(NAME).every((x) => x.run_id === runId)) fail(`every row carries the check's run id ${runId}: ${JSON.stringify(rowsOf(NAME))}`);
if (!outcomes().includes('precheck-quiet')) fail('a quiet check must be logged');

// a wake with nothing to report: one lead-seat turn, 2 hours, the check text in the brief, and nothing sent
clearAll();
setStanding(woke);
script.reply = () => 'SETTLED';
r = await runAsync(NAME, {});
same(r.calls.map((c) => c.name), ['run-steward'], 'one audit turn, and no second turn: no model writes the report');
const c = r.calls[0].opts;
same([c.timeout, c.model], ['120 minutes', modelOf(seatModels.lead)], 'two hours on the lead seat model');
checkResultOptions(NAME, c);
if (!c.brief.startsWith(`Seat: Lead — ${seatModels.lead.label}\nJob: checks\n`)) fail(`brief must open with the lead seat line: ${c.brief.slice(0, 80)}`);
if (!c.brief.includes('OUT: /tmp/OUT-SENTINEL')) fail('the check text (it names the run folder) must reach the brief');
if (/line 1 of your reply/.test(c.brief)) fail('its reply is not the report, so it is not told how a finding starts');
if (c.brief.includes('--model')) fail('the brief must not contain --model');
if (!c.brief.includes(`agent-report '${NAME}' 'run-steward' lead "one line"`)) fail(`a lead steward brief carries the report line with the lead seat word: ${c.brief}`);
if (/\bvouch\b/i.test(c.brief.replace(/Do not vouch or publish a report\./, ''))) fail('the audit goes out unvouched: no vouch step in the brief');
same([r.result.outcome, sends().length, asks.length, ackCalls().length], ['healthy', 0, 0, 0], 'a settled run with nothing to send: no message, no card, no ack');

// findings: ONE plain message to the Coordinator thread, and no card
clearAll();
setStanding(woke);
const ROW = { id: 'F20300103-1', first_seen: '2030-01-03', target: 'the nightly export job', words: 'move the export first', verdict: 'DROPPED', evidence: 'no such job', reason: 'new' };
const ONE = 'F20300103-1 new, DROPPED, found 2030-01-03: the nightly export job\nasked: move the export first\nfound: no such job';
const NOISE = 'I could not read the ledger.';
setReport([ROW]);
script.reply = () => NOISE;
r = await runAsync(NAME, {});
same(r.result.outcome, 'flagged', 'a finding is flagged');
same(sends().length, 1, 'exactly one message');
same(sends()[0].args, ['thread', 'send', 'coord-thread', '-'], 'sent to the Coordinator thread');
same(sends()[0].full.endsWith('\nJob: checks\nSeat: as coord-thread'), true, 'its turn is about a check');
const ledgerFile = path.join(path.dirname(settleLog), 'standing', 'open.tsv');
// the message as sent, without the mark the shared sender puts on every notice
const sentText = () => sends()[0].stdin.replace(/\n\n\[wd-coordinator-reply-[a-z0-9-]+\]$/, '');
same(sentText(), `${opening('1 thing the owner asked for or was promised seems')}Findings: 1 (1 new; 1 DROPPED). Not read: 0. Every open finding: ${ledgerFile}\n\n${ONE}`, 'the message is exactly the header and the settled rows, never the reply');
same(asks.length, 0, 'no card is opened');
same(rowsOf(NAME).filter((x) => ['flagged', 'delivered'].includes(x.outcome)).map((x) => [x.outcome, x.run]), [['flagged', r.runId], ['delivered', r.runId]], 'the finding and its message have the run in common');
same(ackCalls(), [`ack --run-id ${rowsOf(NAME)[0].run_id}`], 'the ack runs once with the run id');

clearAll();
setStanding({ wake: true, text: 'OUT: /tmp/OUT-SENTINEL\nwindow: [2030-05-01T02:00:00.000Z, 2030-05-01T03:00:00.000Z)\nmessages of the owner: 0, answers to them: 1, in 1 threads; findings due for their line of the day: 0; sent but not acknowledged: 0' });
const LATE_REPLY = { id: 'F20300501-1', first_seen: '2030-05-01', target: 'send the finished export', words: 'I will send the finished export.', verdict: 'DROPPED', evidence: 'no open task or card covers the promised delivery', reason: 'new' };
setReport([LATE_REPLY]);
script.reply = () => 'SETTLED';
r = await runAsync(NAME, {});
same(r.result.outcome, 'flagged', 'a late answer finding is flagged');
same(sends().length, 1, 'exactly one message on late answer finding');
same(sends()[0].args, ['thread', 'send', 'coord-thread', '-'], 'late answer finding goes only to the Coordinator thread');
if (!sends()[0].stdin.includes('steward-obligations: unvouched leads') || !sends()[0].stdin.includes('send the finished export')) fail(`late answer finding text missing header or target: ${sends()[0].stdin}`);
same(asks.length, 0, 'late answer finding opens no owner card');
same(ackCalls(), [`ack --run-id ${rowsOf(NAME)[0].run_id}`], 'late answer finding acks once');

// the brief tells the steward to wait for its helpers: a progress note is not a finding; to prepare one sequential board copy and judge each uncached request alone with no decision model or shard probe helpers; and to join no rows itself
clearAll();
const correctionTasks = ['Does each message correct an earlier reply? Which replies?',
                         'Use standing.py capture --t3-home /tmp/history --now 2030-01-02T00:00:00.000Z --list'];
setStanding({ ...woke, text: [woke.text, ...correctionTasks].join('\n') });
script.reply = () => 'HEALTHY';
r = await runAsync(NAME, {});
const extraction = r.calls[0].opts.brief.split('3. Run adapt_inputs.py')[1].split('4. Run')[0];
if (!/you or your helper.*standing\.py earlier --out OUT SOURCE NUMBER TERM.*same conversation/i.test(extraction)
    || r.calls[0].opts.brief.includes('Step 6 alone uses earlier Main history')) fail('recover a corrected promise during extraction before settlement');
if (!/5\. Run [^\n]*?standing\.py settle[\s\S]*?6\. Only after settle succeeds[\s\S]*?Main corrections/.test(r.calls[0].opts.brief)) fail('handle corrections only after settlement');
if (!r.calls[0].opts.brief.includes('settle --out OUT --empty` and go directly to step 6')) fail('empty registers must still reach correction capture');
for (const task of correctionTasks) if (!r.calls[0].opts.brief.includes(task)) fail('reader lost task: ' + task);
for (const re of [/the owner's messages in any thread, completed replies to the owner, and follow-ups delivered in Main, including answers to earlier requests/, /do not end your turn/i, /every helper has returned/, /never reply with a progress note/, /standing\.py prepare --out OUT/, /standing\.py merge-verdicts --out OUT/, /no shard probe helpers/, /no decision model/, /no item-by-item Plane loops/, /shared message tags/, /standing\.py capture/, /Join, drop or reword no row yourself/]) if (!re.test(r.calls[0].opts.brief)) fail(`the brief must say ${re}: ${r.calls[0].opts.brief}`);

// no settle row for this run in time: a progress note is not sent, not acked, and the run ends `incomplete`; the Coordinator is told once
process.env.STEWARD_SETTLE_WAIT_MS = '200';
process.env.STEWARD_SETTLE_POLL_MS = '10';
const PROGRESS = 'Extraction is running: 10 of 41 batches are out';
const incompleteChecks = (what) => {
  same([r.result.outcome, sends().length, ackCalls().length, asks.length], ['incomplete', 1, 0, 0], `${what}: one notice, no ack, no card`);
  if (!/did not finish/.test(sends()[0].stdin) || sends()[0].stdin.includes(PROGRESS)) fail(`${what}: the notice says the audit did not finish and never carries the progress note: ${sends()[0].stdin}`);
  if (!outcomes().includes('incomplete') || outcomes().includes('delivered')) fail(`${what}: expected an incomplete row and no delivered row: ${JSON.stringify(outcomes())}`);
  const row = rowsOf(NAME).find((x) => x.outcome === 'incomplete');
  if (!row || row.run_id !== runIdOfRun()) fail(`${what}: the incomplete row carries the run id: ${JSON.stringify(row)}`);
};
const runIdOfRun = () => Number(standingCalls()[0].split(' ').pop());
clearAll();
setStanding(woke);
setSettle('none');
script.reply = () => PROGRESS;
r = await runAsync(NAME, {});
incompleteChecks('no settle row');
// a refused settle row, and an ok row for a different run, do not count either
clearAll();
setStanding(woke);
setSettle('refused');
r = await runAsync(NAME, {});
incompleteChecks('a refused settle row');
clearAll();
setStanding(woke);
setSettle('none');
fs.mkdirSync(path.dirname(settleLog), { recursive: true });
fs.writeFileSync(settleLog, JSON.stringify({ action: 'standing-settle', outcome: 'ok', run_id: '1' }) + '\n' + 'not json\n');
r = await runAsync(NAME, {});
incompleteChecks('an ok settle row for a different run');
// the helpers outlive the first turn: the run waits for the settle row, then sends the settled rows, never the progress note
const lateSettle = () => {
  // after the run's first look (it follows the reply with no event-loop turn between), before its first poll
  setImmediate(() => {
    fs.mkdirSync(path.dirname(settleLog), { recursive: true });
    fs.writeFileSync(settleLog, JSON.stringify({ action: 'standing-settle', outcome: 'ok', run_id: String(runIdOfRun()) }) + '\n');
  });
  return PROGRESS;
};
for (const [rows, want] of [[[ROW], ['flagged', 1, 1]], [[], ['healthy', 0, 0]]]) {
  clearAll();
  setStanding(woke);
  setSettle('none');
  setReport(rows);
  script.reply = lateSettle;
  r = await runAsync(NAME, {});
  same([r.result.outcome, sends().length, ackCalls().length], want, `a late settle, ${rows.length} rows`);
  if (rows.length && (!sends()[0].stdin.includes(ONE) || sends()[0].stdin.includes(PROGRESS))) fail(`the report is sent, not the progress note: ${sends()[0].stdin}`);
}
// what the audit submits decides nothing: HEALTHY, nothing or could-not-finish, an audit that never settles is incomplete; settled, the saved rows are what counts
for (const first of ['HEALTHY', '', { status: 'could-not-finish', text: PROGRESS }]) {
  clearAll();
  setStanding(woke);
  setSettle('none');
  script.reply = () => first;
  r = await runAsync(NAME, {});
  incompleteChecks(`no settle row after ${JSON.stringify(first)}`);
  clearAll();
  setStanding(woke);
  setReport([ROW]);
  r = await runAsync(NAME, {});
  same([r.result.outcome, sends().length, ackCalls().length], ['flagged', 1, 1], `settled after ${JSON.stringify(first)}: the report is sent`);
}
// a ledger with rows, none of them waiting for this run: the all-clear. Closed since the settle, already delivered, or waiting for another run, even one whose id is a longer or shorter form of this one.
const NOT_DUE = [{ ...ROW, id: 'CLOSED', state: 'declined', pending: '' }, { ...ROW, id: 'DELIVERED', pending: '' }, { ...ROW, id: 'OTHER', pending: '1797076814149' }, { ...ROW, id: 'LONGER', pending: 'RUNID7' }, { ...ROW, id: 'LONGER-AT-THE-START', pending: '7RUNID' }, { ...ROW, id: 'SHORTER', pending: '1' }];
clearAll();
setStanding(woke);
setReport(NOT_DUE);
script.reply = () => 'SETTLED';
r = await runAsync(NAME, {});
same([r.result.outcome, sends().length, ackCalls().length], ['healthy', 0, 0], 'no row waits for this run: nothing is sent');
clearAll();
setStanding(woke);
setReport(NOT_DUE, { files: { 'runs/RUNID/NOT-READ.txt': '1 unread standalone record\n' } });
r = await runAsync(NAME, {});
same([r.result.outcome, sends().length, sentText().includes("1 unread standalone record")], ["flagged", 1, true], "unread survives an otherwise empty settlement");
// several rows: each one is in the message, with the verdicts counted, and what was not read. The rows that are not due are left out. The real ack then clears exactly the rows that were sent.
clearAll();
setStanding(woke);
setReport([ROW, { ...ROW, id: 'F20300103-2', first_seen: '2029-12-31', verdict: 'PARTIAL', target: 'the import job', reason: 'standing' }, ...NOT_DUE],
  { files: { 'runs/RUNID/NOT-READ.txt': 'one page: no access\n' } });
script.reply = () => 'SETTLED';
r = await runAsync(NAME, {});
same([r.result.outcome, sends().length, ackCalls().length], ['flagged', 1, 1], 'two findings, one message');
same(sentText(), `${many(2)}Findings: 2 (1 new, 1 standing; 1 DROPPED, 1 PARTIAL). Not read: 1. Every open finding: ${ledgerFile}\n\n${ONE}\n\nStill open, told before:\nF20300103-2 since 2029-12-31, PARTIAL: the import job\n\nNot read:\none page: no access`, 'exactly the rows waiting for this run');
const waiting = () => { const [, columns, ...rows] = fs.readFileSync(ledgerFile, 'utf8').trim().split('\n').map((l) => l.split('\t')); return rows.filter((l) => l[columns.indexOf('pending')]).map((l) => l[columns.indexOf('id')]); };
same(waiting(), ['OTHER', 'LONGER', 'LONGER-AT-THE-START', 'SHORTER'], 'the ack cleared the rows that were sent and no other');
// the run's list of reasons and its list of what was not read are both gone: the finding is still sent, and says that neither is known
clearAll();
setStanding(woke);
setReport([{ ...ROW, reason: '' }], { files: { 'runs/RUNID/NOT-READ.txt': null } });
r = await runAsync(NAME, {});
same([r.result.outcome, sends().length, ackCalls().length], ['flagged', 1, 1], 'a finding without a reason is sent');
if (!sentText().includes('Findings: 1 (1 reason not known; 1 DROPPED)') || !sentText().includes(' Not read: not known. ') || !sentText().endsWith(ONE.replace(' new,', ' reason not known,'))) fail(`the message says what is not known: ${sentText()}`);
{
  clearAll();
  setStanding({ ...woke, text: [woke.text, ...correctionTasks].join('\n') });
  setReport([ROW]);
  setSettle('none');
  script.together = true;
  script.reply = async () => {
    lateSettle();
    for await (const event of fs.promises.watch(standingLog, { signal: AbortSignal.timeout(5000) })) {
      if (ackCalls().length) break;
    }
    same([sends().length, ackCalls().length], [1, 1], 'reminder sent and acknowledged while correction reader is busy');
    return 'SETTLED';
  };
  try { r = await runAsync(NAME, {}); } finally { script.together = false; }
  same([r.result.outcome, sends().length, ackCalls().length], ['flagged', 1, 1], 'reader completion does not resend');
  script.reply = () => 'SETTLED';
}
// the whole path with the real script: the turn runs the real settle on the list an earlier run left, the run sends what that settle marked, and the real ack clears it
{
  clearAll();
  setStanding({ ...woke, text: [woke.text, ...correctionTasks].join('\n') });
  setSettle('none');
  const finding = (id, more = {}) => ({ source: 'a-thread', ref: 'L1', time: 'no time', type: 'ask', kind: 'explicit', words: `words ${id}`, target: `target ${id}`, check: 'read it', id, first_seen: '2030-01-02', resends: '0', pending: '', verdict: 'DROPPED', evidence: 'an earlier probe', ...more });
  const before = [finding('CHANGED', { state: 'tracked', verdict: 'GATED' }), finding('OLD', { first_seen: '2029-12-31', last_sent: '2030-01-01' }), finding('UNCONFIRMED', { pending: '1', last_sent: '2030-01-02' }), finding('SENT-TODAY', { last_sent: '2030-01-03' }), finding('DONE-NOW', { last_sent: '2030-01-02' })];
  setReport(before, { damage: [['run_id=RUNID', 'run_id=1'], ['window_end=2030-01-02', 'window_end=2030-01-01']] });
  const table = (file, columns, rows) => fs.writeFileSync(file, [columns, ...rows.map((x) => columns.map((k) => x[k]))].map((cells) => cells.join('\t') + '\n').join(''));
  script.reply = () => {
    const out = path.join(path.dirname(ledgerFile), 'runs', String(runIdOfRun()));
    fs.writeFileSync(path.join(out, 'standing-window.json'), JSON.stringify({ start: '2030-01-01T00:00:00.000Z', end: '2030-01-02T00:00:00.000Z', run_id: String(runIdOfRun()), now: '2030-01-03T00:00:00Z' }));
    const register = [...before.filter((x) => x.id !== 'SENT-TODAY'), finding('O1')];   // told today: not judged again before tomorrow
    table(path.join(out, 'OBLIGATIONS.tsv'), ['id', 'source', 'ref', 'time', 'type', 'kind', 'words', 'target', 'check'], register);
    table(path.join(out, 'VERDICTS.tsv'), ['id', 'verdict', 'probe', 'probed_at', 'evidence'], register.map(({ id }) => ({ id, verdict: id === 'DONE-NOW' ? 'DONE' : 'DROPPED', probe: 'a live read', probed_at: '2030-01-03T00:00:00Z', evidence: `found ${id}` })));
    execFileSync('python3', ['-I', '-B', path.join(realStanding, 'standing.py'), 'settle', '--out', out, '--now', '2030-01-03T00:00:00Z'], { stdio: 'pipe', env: { ...process.env, TZ: 'UTC' } });
    return '["m1",null]';
  };
  const previous = process.env.T3CODE_HOME;
  process.env.T3CODE_HOME = path.join(tmpRoot, 'missing-store');
  r = await runAsync(NAME, {});
  if (previous === undefined) delete process.env.T3CODE_HOME; else process.env.T3CODE_HOME = previous;
  same(standingCalls().map(cmd => cmd.split(' ')[0]), ['inputs', 'ack', 'capture'], 'reminders acknowledged before saving');
  if (!outcomes().includes('capture-incomplete')) fail('missing correction store must be logged');
  const capture = fs.readFileSync(settleLog, 'utf8').trim().split('\n').map(JSON.parse).find(row => row.action === 'standing-capture');
  same([capture.run_id, capture.reason.includes('no T3 store')], [String(runIdOfRun()), true], 'failure linked to the audit');
  same([r.result.outcome, sends().length, ackCalls().length], ['flagged', 1, 1], 'a run settled by the real script');
  const said = (id, words, since, from = id) => `\n\n${id} ${words}, DROPPED, found ${since}: target ${from}\nasked: words ${from}\nfound: found ${from}`;
  same(sentText(), `${many(4)}Findings: 4 (1 changed, 1 standing, 1 redelivered, 1 new; 4 DROPPED). Not read: 0. Every open finding: ${ledgerFile}`
    + said('CHANGED', 'changed', '2030-01-02') + said('UNCONFIRMED', 'redelivered', '2030-01-02') + said('F20300103-1', 'new', '2030-01-03', 'O1') + '\n\nStill open, told before:\nOLD since 2029-12-31, DROPPED: target OLD', 'what the real settle marked, each with its reason');
  same(waiting(), [], 'the real ack cleared what the real settle marked');  // -3: the reports above gave -1 and -2 on the same day
  script.reply = () => 'SETTLED';
}
// a very long report is sent whole. The rows alone are over the 8 MB at which the output of other commands is cut off
clearAll();
setStanding(woke);
const list = Array.from({ length: 60_000 }, (_, i) => ({ ...ROW, id: `F20300103-${i + 1}` }));
if (JSON.stringify(list).length <= 8 * 1024 * 1024) fail('the list must be over 8 MB');
setReport(list);
r = await runAsync(NAME, {});
same([r.result.outcome, sends().length, ackCalls().length], ['flagged', 1, 1], 'a long report is one message');
const whole = `${many(60000)}Findings: 60000 (60000 new; 60000 DROPPED). Not read: 0. Every open finding: ${ledgerFile}\n\n${list.map((x) => ONE.replace('F20300103-1', x.id)).join('\n\n')}`;
if (sentText() !== whole) fail(`the message is not the exact whole text: ${sentText().length} of ${whole.length} characters, ending ${sentText().slice(-200)}`);
same(waiting(), [], 'the ack cleared every row of the long list');
// settled, but the ledger cannot be trusted (another run settled it, or standing.py's reader refuses it; that reader has its own test of what it refuses): one notice with the reason, no ack, and a failure row with the run id and the thread
for (const [damage, why] of [
  [[['run_id=RUNID', 'run_id=1']], /was not last settled by run \d+/],
  [[['run_id=RUNID', 'run_id=RUNID7']], /was not last settled by run \d+/],
  [[['\tlast_sent\t', '\tlast_senX\t']], /open\.tsv is not a ledger/],
]) {
  clearAll();
  setStanding(woke);
  setReport([ROW], { damage });
  r = await runAsync(NAME, {});
  same([r.result.outcome, sends().length, ackCalls().length], ['report-failed', 1, 0], `rows that cannot be trusted (${why})`);
  if (sends()[0].stdin.includes(ROW.target)) fail(`no finding is sent: ${sends()[0].stdin}`);
  if (!why.test(sends()[0].stdin)) fail(`the notice gives the reason ${why}: ${sends()[0].stdin}`);
  const row = rowsOf(NAME).find((x) => x.outcome === 'report-failed');
  if (!row || row.run_id !== runIdOfRun() || row.threadId !== savedThread() || !why.test(row.detail)) fail(`the row says which run, which thread and why: ${JSON.stringify(row)}`);
}

// the check is journaled: a replay after the settle row is gone still sends once; a replay after a row appears still returns incomplete
{
  clearAll();
  setStanding(woke);
  setReport([ROW]);
  r = await runAsync(NAME, {});
  const journal = JSON.parse(JSON.stringify(script.journal));
  const recorded = JSON.parse(JSON.stringify(script.agentOutcomes));
  same([sends().length, ackCalls().length], [1, 1], 'settled first pass');
  fs.rmSync(settleLog, { force: true });
  delete journal['deliver-coordinator']; delete journal['ack-coordinator'];
  script.replayJournal = journal;
  script.agentReplay = recorded;
  try { r = await runAsync(NAME, {}); } finally { script.replayJournal = null; script.agentReplay = null; }
  same([r.result.outcome, sends().length, ackCalls().length], ['flagged', 2, 2], 'a replay with the settle row gone still sends (the answer was journaled)');
  if (outcomes().includes('incomplete')) fail('the replay must not log incomplete');
}
{
  clearAll();
  setStanding(woke);
  setSettle('none');
  script.reply = () => PROGRESS;
  r = await runAsync(NAME, {});
  incompleteChecks('first pass');
  const journal = JSON.parse(JSON.stringify(script.journal));
  const recorded = JSON.parse(JSON.stringify(script.agentOutcomes));
  fs.mkdirSync(path.dirname(settleLog), { recursive: true });
  fs.writeFileSync(settleLog, JSON.stringify({ action: 'standing-settle', outcome: 'ok', run_id: String(runIdOfRun()) }) + '\n');
  script.replayJournal = journal;
  script.agentReplay = recorded;
  try { r = await runAsync(NAME, {}); } finally { script.replayJournal = null; script.agentReplay = null; }
  same([r.result.outcome, sends().length, ackCalls().length], ['incomplete', 1, 0], 'a replay after a settle row appears still returns incomplete, and tells the Coordinator no second time');
  same(outcomes().filter((o) => o === 'incomplete').length, 1, 'one incomplete row only');
  script.reply = () => 'SETTLED';
}

// a restart during the wait: the progress note is still not the report when the settle row came meanwhile, and the deadline is not started again
for (const settledMeanwhile of [true, false]) {
  clearAll();
  setStanding(woke);
  setSettle('none');
  setReport([ROW]);
  script.reply = () => PROGRESS;
  r = await runAsync(NAME, {});
  const journal = JSON.parse(JSON.stringify(script.journal));
  const recorded = { 'run-steward': JSON.parse(JSON.stringify(script.agentOutcomes['run-steward'])) };
  const until = journal['settle-deadline'].until;
  const runId = runIdOfRun();
  for (const k of Object.keys(journal)) if (!['check-approval', 'check-earlier-run', 'run-precheck', 'load-steward-thread', 'set-thread-model', 'save-steward-thread', 'settle-deadline'].includes(k)) delete journal[k];
  clearAll();
  setSettle('none');
  const settleNow = () => {
    fs.mkdirSync(path.dirname(settleLog), { recursive: true });
    fs.writeFileSync(settleLog, JSON.stringify({ action: 'standing-settle', outcome: 'ok', run_id: String(runId) }) + '\n');
  };
  // Not settled meanwhile: the row comes just after the first look (the replayed steps before it take no event-loop turn). The journaled deadline is over, so the run has ended by then; a wait started again would find it.
  if (settledMeanwhile) settleNow();
  else setImmediate(settleNow);
  process.env.STEWARD_SETTLE_WAIT_MS = '3600000';
  script.replayJournal = journal;
  script.agentReplay = recorded;
  try { r = await runAsync(NAME, {}); } finally { script.replayJournal = null; script.agentReplay = null; process.env.STEWARD_SETTLE_WAIT_MS = '200'; }
  if (Date.now() < until) fail('the first pass must have waited until its deadline');
  same([r.result.outcome, sends().length, ackCalls().length], settledMeanwhile ? ['flagged', 1, 1] : ['incomplete', 1, 0], `restart, settled meanwhile: ${settledMeanwhile}`);
  if (sends()[0].stdin.includes(PROGRESS) || sends()[0].stdin.includes(ONE) !== settledMeanwhile) fail(`after a restart only the report is sent: ${sends()[0].stdin}`);
}
script.reply = () => 'SETTLED';

// a crash between the send and the ack: the replay skips the journaled send and runs only the ack
for (const input of [woke, { ...woke, text: [woke.text, ...correctionTasks].join('\n') }]) {
  clearAll();
  setStanding(input);
  setReport([ROW]);
  r = await runAsync(NAME, {});
  const journal = JSON.parse(JSON.stringify(script.journal));
  const outcomesRecorded = JSON.parse(JSON.stringify(script.agentOutcomes));
  same([sends().length, ackCalls().length], [1, 1], 'first pass');
  delete journal['ack-coordinator'];
  script.replayJournal = journal;
  script.agentReplay = outcomesRecorded;
  try { await runAsync(NAME, {}); } finally { script.replayJournal = null; script.agentReplay = null; }
  same([sends().length, ackCalls().length], [1, 2], 'a replay after a crash between send and ack never sends twice; it acks again');
}

// a failed send: logged, returned directly (no second notice to the thread that just failed), no ack, no card
clearAll();
setStanding(woke);
setReport([ROW]);
setSendMode('fail');
r = await runAsync(NAME, {});
same(r.result.outcome, 'deliver-failed', 'a failed send');
same([sends().length, ackCalls().length, asks.length], [1, 0, 0], 'one attempt, no ack, no card');
const lost = () => rowsOf(NAME).filter((x) => ['flagged', 'deliver-failed'].includes(x.outcome)).map((x) => [x.outcome, x.run]);
same(lost(), [['flagged', r.runId], ['deliver-failed', r.runId]], 'the finding and its lost message have the run in common');
if (!outcomes().includes('deliver-failed') || outcomes().some((o) => o === 'notify-failed' || o === 'run-end-notified')) fail(`deliver-failed must not trigger a second notice: ${JSON.stringify(outcomes())}`);
// no Coordinator thread id: nothing is attempted
clearAll();
setStanding(woke);
setReport([ROW]);
delete process.env.AGENT_COORDINATOR_THREAD_ID;
r = await runAsync(NAME, {});
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
same([r.result.outcome, sends().length, ackCalls().length], ['deliver-failed', 0, 0], 'no Coordinator thread id');
same(lost(), [['flagged', r.runId], ['deliver-failed', r.runId]], 'the same with no thread id');
// a failed ack is logged and does not fail the run
clearAll();
setStanding(woke);
setReport([ROW]);
setStandingAck('fail');
r = await runAsync(NAME, {});
same(r.result.outcome, 'flagged', 'a failed ack does not fail the run');
if (!outcomes().includes('ack-failed')) fail(`a failed ack must be logged: ${JSON.stringify(outcomes())}`);

// the check cannot run, or woke with no text: a failure the watchdog sees, and no model
for (const [what, mode] of [['exits non-zero', 'exit:3'], ['prints no JSON', 'not json'], ['wakes with no text', JSON.stringify({ wake: true })]]) {
  clearAll();
  setStanding(mode);
  r = await runAsync(NAME, {});
  same([r.result.outcome, r.calls.length], ['precheck-failed', 0], `standing.py ${what}`);
}
clearAll();
process.env.STEWARD_SKILLS_DIR = '/nonexistent/skills';
r = await runAsync(NAME, {});
process.env.STEWARD_SKILLS_DIR = skillsDir;
same([r.result.outcome, r.calls.length], ['precheck-failed', 0], 'no skills folder');
if (!rowsOf(NAME).some((x) => x.outcome === 'precheck-failed' && x.detail.includes('not found'))) fail('the failed precheck must say what was missing');

// pinned to omarchy: another host starts nothing and does not even run the check
clearAll();
setStanding(woke);
process.env.STEWARD_HOSTNAME = 'agent-host';
r = await runAsync(NAME, {});
same([r.result.outcome, r.calls.length, standingCalls().length], ['skipped-disabled', 0, 0], 'agent-host');
process.env.STEWARD_HOSTNAME = 'omarchy';

// the option changes nothing else: a finding of a steward without `deliver` is the message of its run's end
clearAll();
process.env.STEWARD_HOSTNAME = 'agent-host';
script.reply = () => 'pod x is down';
r = await runAsync('steward-board-grooming', {});
same(r.result.outcome, 'flagged', 'a steward without deliver');
same([asks.length, sends().length, rowsOf('steward-board-grooming').some((x) => x.outcome === 'delivered')], [0, 1, false], 'one message, no card');
console.log(JSON.stringify({ ok: true }));
});
"""


PRECHECKS = r"""
runScenario(async () => {
script.reply = () => 'HEALTHY';
const threadsFile = process.env.STEWARD_THREADS_PATH;
const saved = () => (fs.existsSync(threadsFile) ? JSON.parse(fs.readFileSync(threadsFile, 'utf8')) : {});
const rowsOf = (name) => logRows().filter((r) => r.workflow === name && r.stage !== 'ask-owner'); // the wrapper's notice rows (stage ask-owner) are asserted on their own
const outcomesOf = (name) => rowsOf(name).map((r) => r.outcome);
const BURN = 'burn-check.ts';
const day = (d) => { Date.prototype.getDay = () => d; };
const realGetDay = Date.prototype.getDay;
const clearLog = () => fs.rmSync(path.join(tmpState, 'agent-ops', 'workflows.jsonl'), { force: true });
const writeRows = (rows) => { fs.mkdirSync(path.join(tmpState, 'agent-ops'), { recursive: true }); fs.writeFileSync(path.join(tmpState, 'agent-ops', 'workflows.jsonl'), rows.map((r) => JSON.stringify(r)).join('\n') + '\n'); };
const ago = (ms) => new Date(Date.now() - ms).toISOString();

// 1. steward-token-burn-rate: the burn-check script decides; a "no" costs no model call
let r = await runAsync('steward-token-burn-rate', {});
same(r.calls.map((c) => c.name), ['run-steward'], 'burn-rate wake: one scout turn');
if (!r.calls[0].opts.brief.includes('BURN-TEXT-SENTINEL')) fail(`the check output must reach the brief: ${r.calls[0].opts.brief}`);
if (!r.calls[0].opts.brief.startsWith('Seat: Scout')) fail('burn-rate brief must open with the scout seat line');
same(r.calls[0].opts.model, modelOf(seatModels.scout), 'burn-rate runs on the scout model');
if (!checkCalls().some((c) => c.startsWith(`${BURN}  cwd=`) || c.startsWith(`${BURN} cwd=`))) fail(`burn-check was not run with no extra args: ${JSON.stringify(checkCalls())}`);
if (!checkCalls().every((c) => c.includes(`cwd=${fs.realpathSync(checksDir)}`) || c.includes(`cwd=${checksDir}`))) fail(`the check must run in the steward-checks folder: ${JSON.stringify(checkCalls())}`);
let input = checkInput(BURN);
same([input.v, input.schedule, input.run.reason, input.earlier, input.lead.type], [1, 'burn-rate', 'scheduled', [], 'steward'], 'burn-rate check input');
if (!Number.isInteger(input.run.id) || !input.run.occurrence) fail(`check input run: ${JSON.stringify(input.run)}`);
// the check's PATH finds `op` where the mise shims, the op shim and the command wrappers put it, ahead of the daemon's own PATH
{
  const checkPathDirs = fs.readFileSync(`${checkIn(BURN)}.path`, 'utf8').split(':');
  const home = os.homedir();
  for (const dir of ['.local/bin', '.local/share/mise/command-wrappers/bin', '.local/share/op-shim', '.local/share/mise/shims']) {
    if (!checkPathDirs.includes(path.join(home, dir))) fail(`the check PATH must include ~/${dir}: ${checkPathDirs.join(':')}`);
  }
}
// the run id the check was given is the `run_id` of the steward's log rows for that run, so a steward-checks.jsonl row can be matched to them
const burnRows = rowsOf('steward-token-burn-rate');
if (!burnRows.length || !burnRows.every((x) => x.run_id === input.run.id)) fail(`the burn-rate rows must carry run_id ${input.run.id}: ${JSON.stringify(burnRows)}`);
same(saved()['steward-token-burn-rate'] !== undefined, true, 'burn-rate has its own thread key');
same(saved()['steward-token-efficiency'], undefined, 'burn-rate does not share the daily token steward thread');

// quiet: logged, no model, no thread touched
setCheck(BURN, { wake: false, text: '', result: {} });
r = await runAsync('steward-token-burn-rate', {});
same([r.result.outcome, r.calls.length], ['precheck-quiet', 0], 'burn-rate quiet');
if (!outcomesOf('steward-token-burn-rate').includes('precheck-quiet')) fail('a quiet check must be logged');

// the check cannot run: a failure that the watchdog sees (its outcome ends in -failed), never a silent skip
const failures = {
  'exits non-zero': 'exit:3',
  'prints no JSON': 'not json at all',
  'reports an error': JSON.stringify({ wake: false, error: 'limits hub unreachable' }),
  'prints no wake flag': JSON.stringify({ text: 'x' }),
};
for (const [what, mode] of Object.entries(failures)) {
  clearLog();
  setCheck(BURN, mode);
  r = await runAsync('steward-token-burn-rate', {});
  same([r.result.outcome, r.calls.length], ['precheck-failed', 0], `burn-rate check ${what}`);
  if (!outcomesOf('steward-token-burn-rate').includes('precheck-failed')) fail(`burn-rate check ${what}: not logged as precheck-failed`);
}
// a missing script folder is a failure too
clearLog();
const realDir = process.env.STEWARD_CHECKS_DIR;
process.env.STEWARD_CHECKS_DIR = '/nonexistent/steward-checks';
r = await runAsync('steward-token-burn-rate', {});
same([r.result.outcome, r.calls.length], ['precheck-failed', 0], 'no steward-checks folder');
if (!rowsOf('steward-token-burn-rate').some((x) => x.outcome === 'precheck-failed' && x.detail.includes('not found'))) fail('the failed precheck must say what was missing');
process.env.STEWARD_CHECKS_DIR = realDir;
// and a precheck that fails never runs the model even when it printed a wake
setCheck(BURN, 'exit:1');
same((await runAsync('steward-token-burn-rate', {})).calls.length, 0, 'failed check starts no agent');

// 2. steward-token-efficiency: the burn-daily reading is added when it can be had, and the steward still runs without it (optional)
setCheck(BURN, { wake: true, text: 'DAILY-READING', result: { k: 1 } });
r = await runAsync('steward-token-efficiency', {});
if (!r.calls[0].opts.brief.includes('DAILY-READING')) fail('burn-daily reading missing from the daily steward brief');
if (!checkCalls().some((c) => c.startsWith(`${BURN} --always`))) fail(`burn-daily must run the check with --always: ${JSON.stringify(checkCalls())}`);
same(checkInput(BURN).schedule, 'burn-daily', 'burn-daily schedule name');
clearLog();
setCheck(BURN, 'exit:2');
r = await runAsync('steward-token-efficiency', {});
same(r.calls.length, 1, 'the daily steward still runs when its optional reading is unavailable');
if (r.calls[0].opts.brief.includes('Check output:\n')) fail('no check output expected when the reading failed');
if (!/If there is no `Check output:` section[^.]*say plainly that the burn-rate reading is missing/.test(r.calls[0].opts.brief)) fail(`the brief must say what to answer without a reading: ${r.calls[0].opts.brief}`);
const effRows = outcomesOf('steward-token-efficiency');
if (!effRows.includes('precheck-unavailable')) fail(`unavailable reading not logged: ${JSON.stringify(effRows)}`);
if (effRows.some((o) => o.endsWith('-failed'))) fail('an unavailable optional reading must not look like a failed run to the watchdog');

// 4. steward-retro-mistakes-report: every day; it runs the report, logs the page URL, and wakes the model every day (its helpers on linked computers: test_lookback_jobs.py)
const here = (run) => run.calls.filter((c) => !c.opts.environment).length;
const utilityLogFile = path.join(tmpState, 'agent-ops', 'agent-check-utility.jsonl');
fs.mkdirSync(path.dirname(utilityLogFile), { recursive: true });
const utilityCalls = path.join(tmpState, 'utility-calls.log');
const fakeAgentCheck = path.join(tmpState, 'fake-agent-check');
fs.writeFileSync(fakeAgentCheck, `#!/bin/sh\necho "$*" >> ${JSON.stringify(utilityCalls)}\necho '{"action":"utility-sample","rule":"unverified-assertion","sampled":1,"errors":0,"outcome":"ok","action_id":"'$$'","ts":"'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"}' >> ${JSON.stringify(utilityLogFile)}\n`, { mode: 0o755 });
const prevAgentCheckBin = process.env.STEWARD_AGENT_CHECK_BIN;
process.env.STEWARD_AGENT_CHECK_BIN = fakeAgentCheck;
clearLog();
// Tuesday with a fresh utility sample (<7d): utility-sample is skipped, daily retro still wakes
fs.writeFileSync(utilityLogFile, JSON.stringify({ action: 'utility-sample', rule: 'unverified-assertion', action_id: 'prior', sampled: 1, errors: 0, outcome: 'ok', ts: new Date().toISOString() }) + '\n');
day(2);
r = await runHome('steward-retro-mistakes-report');
same([r.result.outcome, here(r)], ['healthy', 1], 'daily retro wakes on a Tuesday even with no page news');
same(fs.existsSync(utilityCalls), false, 'utility-sample skipped on Tuesday when last sample is fresh');
// Tuesday with a stale utility sample (>7d): utility-sample runs and daily retro wakes
fs.writeFileSync(utilityLogFile, JSON.stringify({ action: 'utility-sample', rule: 'unverified-assertion', action_id: 'old', sampled: 1, errors: 0, outcome: 'ok', ts: new Date(Date.now() - 8 * 86400_000).toISOString() }) + '\n');
r = await runHome('steward-retro-mistakes-report');
same([r.result.outcome, here(r)], ['healthy', 1], 'daily retro wakes on a Tuesday with stale sample');
same(fs.readFileSync(utilityCalls, 'utf8').trim().split('\n'), ['utility-sample'], 'utility-sample runs on Tuesday when last sample >7d old');
// Monday with a fresh utility sample: utility-sample still runs AND Monday weekly retro wakes the model
fs.rmSync(utilityCalls, { force: true });
day(1);
r = await runHome('steward-retro-mistakes-report');
same([r.result.outcome, here(r)], ['healthy', 1], 'Monday wakes the weekly retro model');
same(fs.readFileSync(utilityCalls, 'utf8').trim().split('\n'), ['utility-sample'], 'utility-sample runs on Monday');
const mondayBrief = r.calls.find((c) => !c.opts.environment).opts.brief;
if (!mondayBrief.includes('Page of repeated failures: https://shartifacts.example/a/mistakes-1') || !/weekly retro/i.test(mondayBrief)) fail(`Monday brief must carry page URL and weekly retro task: ${mondayBrief}`);
process.env.STEWARD_AGENT_CHECK_BIN = fakeBin("empty-sampler", "exit 0");
fs.writeFileSync(utilityLogFile, JSON.stringify({ action: "utility-sample", ts: new Date().toISOString() }) + "\n");
day(2);
r = await runHome('steward-retro-mistakes-report');
if (!r.result.summary.includes("incomplete")) fail("a timestamp alone and a zero exit cannot prove sampling");
day(1);
// Missing agent-check executable when due reports a clear note instead of silent success
process.env.STEWARD_AGENT_CHECK_BIN = '/nonexistent/agent-check';
r = await runHome('steward-retro-mistakes-report');
same([r.result.outcome, here(r)], ['flagged', 1], 'missing agent-check binary is reported when utility-sample is due');
if (!r.result.summary.includes('Weekly stop-hook utility sample skipped: agent-check is not installed')) fail(`missing agent-check note expected: ${r.result.summary}`);
process.env.STEWARD_AGENT_CHECK_BIN = prevAgentCheckBin;
if (!rowsOf('steward-retro-mistakes-report').some((x) => x.outcome === 'precheck-wake' && x.detail === 'https://shartifacts.example/a/mistakes-1')) fail(`the page URL must be logged on wake day: ${JSON.stringify(rowsOf('steward-retro-mistakes-report'))}`);
for (const [mode, what] of [['nourl', 'prints no page URL'], ['fail', 'exits non-zero']]) {
  setMistakes(mode);
  clearLog();
  r = await runHome('steward-retro-mistakes-report');
  same([r.result.outcome, here(r)], ['healthy', 1], `mistakes report ${what}: still wakes daily retro`);
  if (!r.calls.find((c) => !c.opts.environment).opts.brief.includes('Page of repeated failures failed:')) fail(`mistakes report ${what}: failure note missing from brief`);
  if (!outcomesOf('steward-retro-mistakes-report').includes('precheck-failed')) fail(`mistakes report ${what}: not logged`);
}
setMistakes('url');
const realBin = process.env.STEWARD_MISTAKES_REPORT_BIN;
process.env.STEWARD_MISTAKES_REPORT_BIN = '/nonexistent/mistakes-report';
clearLog();
r = await runHome('steward-retro-mistakes-report');
same([r.result.outcome, here(r)], ['healthy', 1], 'mistakes-report not installed still wakes daily retro');
if (!outcomesOf('steward-retro-mistakes-report').includes('precheck-failed')) fail('mistakes-report not installed: precheck-failed not logged');
process.env.STEWARD_MISTAKES_REPORT_BIN = realBin;
Date.prototype.getDay = realGetDay;

// 5. weekday-gated and interval-gated stewards
for (const [name, weekday] of [['steward-retro-intent-replay', 1]]) {
  clearLog();
  day((weekday + 3) % 7);
  r = await runHome(name);
  same([r.result.outcome, r.calls.length], ['skipped-weekday', 0], `${name} on the wrong day`);
  day(weekday);
  r = await runHome(name);
  same(r.calls.length, 1, `${name} on its day`);
  Date.prototype.getDay = realGetDay;
}
// board-gaps: every third day, counted from the last COMPLETED run, and its brief names both omarchy review stores plus the `not read` rule
clearLog();
r = await runAsync('steward-board-gaps', {});
same(r.calls.length, 1, 'board-gaps with no earlier run');
const bgBrief = r.calls[0].opts.brief || '';
for (const need of [
  'GitHub',
  '22 December 2026',
  'omarchy',
  "workflow = 'review'",
  'statev2.sqlite',
  'input_json',
  'result_json',
  'reviewed',
  'agent-traces/emitted/review/',
  'findings.jsonl',
  'report.json',
  'not read',
  'do not report PRs covered by that source as unreviewed',
]) {
  if (!bgBrief.includes(need)) fail(`board-gaps brief missing ${need}: ${bgBrief}`);
}
if (bgBrief.includes('t3 workflow list')) fail(`board-gaps brief should not mention t3 workflow list: ${bgBrief}`);
r = await runAsync('steward-board-gaps', {});
same([r.result.outcome, r.calls.length], ['skipped-interval', 0], 'board-gaps right after a completed run');
writeRows([{ utc: ago(3 * 86_400_000), workflow: 'steward-board-gaps', action: 'scheduled-run', outcome: 'healthy' }]);
same((await runAsync('steward-board-gaps', {})).calls.length, 1, 'board-gaps 3 days after its last run (a drifting trigger must not slip to day four)');
writeRows([{ utc: ago(2 * 86_400_000), workflow: 'steward-board-gaps', action: 'scheduled-run', outcome: 'healthy' }]);
same((await runAsync('steward-board-gaps', {})).result.outcome, 'skipped-interval', 'board-gaps 2 days after its last run');
// a failed or skipped run does not reset the window
writeRows([{ utc: ago(86_400_000), workflow: 'steward-board-gaps', action: 'scheduled-run', outcome: 'turn-failed' }, { utc: ago(80_000_000), workflow: 'steward-board-gaps', action: 'scheduled-run', outcome: 'skipped-interval' }, { utc: ago(70_000_000), workflow: 'steward-board-gaps', action: 'scheduled-run', outcome: 'precheck-failed' }]);
same((await runAsync('steward-board-gaps', {})).calls.length, 1, 'board-gaps after only failed or skipped runs');
// a flagged run is a completed run, and so is one from when a finding was a question
for (const outcome of ['flagged', 'flag-timeout', 'flag-answered:investigate']) {
  writeRows([{ utc: ago(86_400_000), workflow: 'steward-board-gaps', action: 'scheduled-run', outcome }]);
  same((await runAsync('steward-board-gaps', {})).result.outcome, 'skipped-interval', `board-gaps after ${outcome}`);
}

// 6. thread families: stewards that share a family share one thread (never two turns at once, history kept); the rest have their own
clearLog();
fs.rmSync(threadsFile, { force: true });
setCheck(BURN, { wake: true, text: 'BURN-TEXT-SENTINEL', result: {} });
day(1);
await runHome('steward-retro-intent-replay');
Date.prototype.getDay = realGetDay;
const t = saved();
same(Object.keys(t).sort(), ['steward-retro-lead'], 'Monday retro (Lead) keeps its own thread');
day(1);
const second = await runHome('steward-retro-intent-replay');
Date.prototype.getDay = realGetDay;
same(Object.keys(second.calls[0].opts).sort(), ['brief', 'quiet', 'returns', 'thread', 'timeout'], 'a family member continues the shared thread');
await runAsync('steward-board-grooming', {});
await runAsync('steward-board-gaps', {}); // shares the thread of steward-board-grooming
await runAsync('steward-token-burn-rate', {});
await runAsync('steward-token-efficiency', {});
const keys = Object.keys(saved()).sort();
same(keys, ['steward-board-grooming', 'steward-retro-lead', 'steward-token-burn-rate', 'steward-token-efficiency'].sort(), 'one thread per family/seat, one per standalone steward');
const ids = Object.values(saved());
same(new Set(ids).size, ids.length, 'no two families share a thread');

// 7. link-renew-daily: no model, one log row per link, failures the watchdog sees
const LR = 'link-renew-daily';
clearLog();
setLinks({ results: [{ link: 'link:env-a@omarchy', outcome: 'not-due', days_left: 20 }] });
r = await runAsync(LR, {});
same([r.result.outcome, r.calls.length], ['link-not-due', 0], 'no link due');
same(outcomesOf(LR), ['link-not-due'], 'not-due is logged once');
clearLog();
setLinks({ results: [{ link: 'link:env-a@omarchy', outcome: 'renewed', expires_at: '2027-01-03T00:00:00Z' }, { link: 'link:env-b@pod', outcome: 'not-due' }] });
r = await runAsync(LR, {});
same([r.result.outcome, r.calls.length], ['link-renewed', 0], 'one link renewed');
same(outcomesOf(LR), ['link-renewed:link:env-a@omarchy'], 'the renewal names the link and its new expiry');
if (!rowsOf(LR)[0].detail.includes('2027-01-03')) fail(`the renewal row must carry the new expiry: ${JSON.stringify(rowsOf(LR))}`);
clearLog();
setLinks({ results: [{ link: 'link:env-a@omarchy', outcome: 'failed', reason: 't3 pair exited 1: no route' }, { link: 'link:env-b@pod', outcome: 'renewed', expires_at: '2027-01-03T00:00:00Z' }] });
r = await runAsync(LR, {});
same(r.result.outcome, 'link-renew-failed', 'one link failed: the run is a failure even though another renewed');
if (!rowsOf(LR).some((x) => x.outcome === 'link-renew-failed' && x.detail.includes('link:env-a@omarchy') && x.detail.includes('no route'))) fail(`failed link row: ${JSON.stringify(rowsOf(LR))}`);
if (!rowsOf(LR).some((x) => x.outcome === 'link-renewed:link:env-b@pod')) fail('the link that renewed is still logged');
// config missing (exit 1, no JSON), garbage output, no binary: each one failure row, never a quiet success
for (const [what, mode] of [['no config', 'exit:1'], ['garbage', 'not json']]) {
  clearLog();
  setLinks(mode);
  r = await runAsync(LR, {});
  same(r.result.outcome, 'link-renew-failed', `link renewal ${what}`);
  same(outcomesOf(LR), ['link-renew-failed'], `link renewal ${what}: one failure row`);
}
clearLog();
const realLink = process.env.STEWARD_LINK_RENEW_BIN;
process.env.STEWARD_LINK_RENEW_BIN = '/nonexistent/t3-link-renew';
r = await runAsync(LR, {});
same(r.result.outcome, 'link-renew-failed', 'link renewal not installed');
if (!rowsOf(LR)[0].detail.includes('not found')) fail(`not-installed detail: ${rowsOf(LR)[0].detail}`);
process.env.STEWARD_LINK_RENEW_BIN = realLink;
// a non-zero exit with a clean-looking result list (an unreadable config after some links) is still a failure
clearLog();
setLinks(JSON.stringify({ results: [] }) + '');
fs.writeFileSync(linkMode, JSON.stringify({ results: [{ link: 'x', outcome: 'failed', reason: 'boom' }] }));
same((await runAsync(LR, {})).result.outcome, 'link-renew-failed', 'a failed row is a failure');
// the watchdog's own failure rule reads these outcomes as failures
for (const o of ['link-renew-failed', 'precheck-failed']) if (!o.endsWith('-failed')) fail(`${o} must match the watchdog's failure rule`);
console.log(JSON.stringify({ ok: true }));
});
"""


STEWARD_FINDING = WATCHDOG_SETUP + r"""
const K = 'steward-board-grooming';
const findingRows = () => logRows().filter((r) => r.workflow === K && r.stage !== 'ask-owner' && r.outcome !== 'thread-saved');
const noticeRows = () => logRows().filter((r) => r.workflow === K && r.stage === 'ask-owner').map((r) => [r.outcome, r.runOutcome, r.run]);
const clear = () => { reset(); fs.rmSync(t3SendLog, { force: true }); setSendMode('ok'); };
const run = async (reply) => { clear(); script.reply = () => reply; return runAsync(K, {}); };
const FOUND = 'Twelve pull requests have been open for more than a week.';
const NEED = 'Pick an owner for each, or close it.';
// `n` characters that start with FOUND and NEED and end with the last sentence; no two lines are the same
const LAST = 'This is the last sentence.';
const long = (n) => { let body = ''; for (let i = 0; body.length < n; i += 1) body += `Line ${i}: a pull request.\n`; const top = `${FOUND}\n${NEED}\n`; return top + body.slice(0, n - top.length - LAST.length) + LAST; };

// a finding is told whole, once, with no question: what was found, what it needs, which run it is from, then the rest
const text = long(3000);
let r = await run(text);
same([r.result.outcome, asks.length, sends().length], ['flagged', 0, 1], 'one message and no question');
same(sends()[0].args, ['thread', 'send', 'coord-thread', '-'], 'to the Coordinator thread, on stdin');
const rest = text.slice(`${FOUND}\n${NEED}\n`.length);
same(sends()[0].stdin, `${FOUND}\n${NEED}\n[${K} · ${r.runId}]\n${rest}`, 'the message');
same([text.length, sends()[0].stdin.endsWith(LAST)], [3000, true], 'the last sentence is there');
same(findingRows().map((x) => [x.outcome, x.detail, x.run]), [['flagged', text, r.runId]], 'the log row holds it whole, and names the run');
same(noticeRows(), [['run-end-notified', 'flagged', r.runId]], 'and the same run has the row of the sent message');

// a very long one is whole too
r = await run(long(20_000));
same([sends().length, sends()[0].stdin.replace(`[${K} · ${r.runId}]\n`, '') === long(20_000), sends()[0].stdin.endsWith(LAST)], [1, true, true], '20,000 characters are one whole message');
same(findingRows()[0].detail === long(20_000), true, 'and one whole log row');

// a reply of any other shape is sent as it is
r = await run('the list is unreachable since 03:00');
same(sends().map((x) => x.stdin), [`the list is unreachable since 03:00\n[${K} · ${r.runId}]`], 'one line');
r = await run(`# Findings\n\n${FOUND}\n\n- first\n\n- last`);
same(sends().map((x) => x.stdin), [`# Findings\n${FOUND}\n[${K} · ${r.runId}]\n\n- first\n\n- last`], 'headings and blank lines');

// nothing found: nobody gets a message
r = await run('HEALTHY');
same([r.result.outcome, asks.length, sends().length, noticeRows()], ['healthy', 0, 0, []], 'a healthy run');

// a message that cannot be sent, and one with nobody to send it to: the finding is still in the log, and the watchdog reports it as lost
for (const [what, before, after] of [
  ['the send fails', () => setSendMode('fail'), () => setSendMode('ok')],
  ['no Coordinator thread', () => { delete process.env.AGENT_COORDINATOR_THREAD_ID; }, () => { process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread'; }],
]) {
  clear();
  script.reply = () => text;
  before();
  r = await runAsync(K, {});
  after();
  same([r.result.outcome, findingRows().filter((x) => x.outcome === 'flagged').map((x) => x.detail)], ['flagged', [text]], `${what}: the finding is in the log`);
  same(noticeRows(), [['notify-failed', 'flagged', r.runId]], `${what}: the lost row`);
  await runAsync(WD, {});
  same(scans().pop().notifyFailures, 1, `${what}: counted by the watchdog`);
}

// a restart: after the finding was logged and before it is sent, it is sent once; after it was sent, not again. Neither writes a second `flagged` row.
clear();
script.reply = () => text;
script.suspendStepAt = (name) => name === 'notify-run-end';
const stopped = await runUntilSuspended(K, {});
script.suspendStepAt = null;
same([stopped.suspended, findingRows().length, sends().length], [true, 1, 0], 'stopped before the send');
for (const what of ['before the send', 'after the send']) {
  script.replayJournal = { ...script.replayJournal, ...script.journal };
  r = await runAsync(K, {}, stopped.runId);
  same([r.result.outcome, findingRows().length, sends().length, noticeRows().length], ['flagged', 1, 1, 1], `a restart ${what}`);
}
script.replayJournal = null;

// a failed turn is told once, as before
clear();
script.fails = (name) => (name === 'run-steward' || name === 'run-steward-new-thread' ? 'the agent turn timed out' : null);
r = await runAsync(K, {});
script.fails = () => null;
same([r.result.outcome, sends().length], ['failed', 1], 'a failed turn');
if (!sends()[0].stdin.startsWith(`[${K} · ${r.runId}] ended: failed.`)) fail(`its message: ${sends()[0].stdin}`);
same(new Set(logRows().filter((x) => x.workflow === K).map((x) => x.run)).size, 1, 'every row of the run has its id');
// and with nobody to tell, it is a lost message too
clear();
script.fails = (name) => (name.startsWith('run-steward') ? 'the agent turn timed out' : null);
delete process.env.AGENT_COORDINATOR_THREAD_ID;
r = await runAsync(K, {});
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
script.fails = () => null;
same([r.result.outcome, sends().length, noticeRows()], ['failed', 0, [['notify-failed', 'failed', r.runId]]], 'a failed turn with no Coordinator thread');
""" + WATCHDOG_END

# A turn that ends while its script still runs, and what the run makes of the later turn. The times and the note are those of the steward-board-grooming run of 2026-12-23, whose note was asked about as if it
# were the report. `process.argv[6]` is the case; each runs on a new thread and on a continued one.
STEWARD_LATE_RESULT = r"""
runScenario(async () => {
const NOTE = 'Waiting for `plane_links.py` to finish checking completed Plane items against GitHub links.', REPORT = 'Two merged PRs have no review on record.';
const BETTER = 'HEALTHY\n\nFrom the 16:00Z Dec 23 check output, `example-account` is no longer projected to run out before its reset:\n- **Changed since Dec 22:** the pace went down.';
const at = (t) => Date.parse(`2026-12-23T${t}Z`);
const note = { startedAt: at('15:00:00'), endedAt: at('15:02:54'), said: NOTE };
const later = (submitted, extra = {}) => ({ startedAt: at('15:05:16'), endedAt: at('15:05:34'), said: 'Done.', submitted, ...extra });
const cases = {
  'later-all-clear': { turns: [note, later({ status: 'healthy', text: 'Nothing is open.' })], outcome: 'healthy', row: ['healthy', 'Nothing is open.'] },
  'later-finding': { turns: [note, later({ status: 'finding', text: REPORT })], outcome: 'flagged', row: ['flagged', REPORT] },
  'longest-gap': { turns: [note, later({ status: 'finding', text: REPORT }, { startedAt: note.endedAt + 644_000, endedAt: note.endedAt + 660_000 })], outcome: 'flagged', row: ['flagged', REPORT] },
  'status-not-words': { turns: [{ ...note, submitted: { status: 'finding', text: 'HEALTHY but the queue is stuck' } }], outcome: 'flagged', row: ['flagged', 'HEALTHY but the queue is stuck'] },
  'finding-without-words': { turns: [{ ...note, submitted: { status: 'finding', text: 'None.' } }], outcome: 'flagged', row: ['flagged', 'The steward says that it found something, and not what.\nIt needs you to find out why, '] },
  // steward-token-efficiency, 2026-12-23 16:00Z: an all-clear that says what got better was asked about, for the words after HEALTHY (the account's name is made up)
  'good-news': { name: 'steward-token-efficiency', turns: [{ ...note, said: BETTER, submitted: { status: 'healthy', text: BETTER } }], outcome: 'healthy', row: ['healthy', BETTER] },
  'nothing-submitted': { turns: [note], outcome: 'failed', row: ['turn-failed', 'the agent did not return a result: its turn ended with none accepted'] },
  'past-the-limit': { turns: [note, later({ status: 'finding', text: REPORT }, { endedAt: at('15:30:00') })], outcome: 'failed', row: ['turn-failed', "the agent's turn was stopped: it was not done after 19 minutes"] },
  'could-not-finish': { turns: [note, later({ status: 'could-not-finish', text: 'Plane did not answer.' })], outcome: 'incomplete', row: ['incomplete', 'Plane did not answer.'] },
};
const want = cases[process.argv[6]];
const NAME = want.name ?? 'steward-board-gaps';   // the every-third-day read shows whether a run counts as completed
const COMPLETED = ['healthy', 'flagged'];
const rows = () => logRows().filter((r) => r.workflow === NAME && r.action === 'scheduled-run' && !['thread-saved', 'precheck-unavailable'].includes(r.outcome));
script.turns = () => want.turns;
for (const thread of ['new', 'continued']) {
  fs.rmSync(path.join(tmpState, 'agent-ops', 'workflows.jsonl'), { force: true });
  asks.length = 0;
  const sentBefore = sends().length;
  const run = await runAsync(NAME, {});
  const messages = sends().slice(sentBefore).map((m) => m.stdin);
  same([asks.length, messages.length], [0, want.outcome === 'healthy' ? 0 : 1], `${thread}: no question, and one message unless all is clear`);
  if (want.outcome === 'flagged' && !messages[0].startsWith(want.row[1])) fail(`${thread}: the message starts with the finding: ${messages[0]}`);
  same(Boolean(run.calls[0].opts.thread), thread === 'continued', `${thread}: the thread`);
  same(run.result.outcome, want.outcome, `${thread}: the outcome`);
  same(rows().map((r) => r.outcome), [want.row[0]], `${thread}: one row for the read`);
  if (!rows()[0].detail.startsWith(want.row[1])) fail(`${thread}: the row holds ${JSON.stringify(rows()[0].detail)}, not ${JSON.stringify(want.row[1])}`);
  if (JSON.stringify([logRows(), run.result, messages]).includes('Waiting for')) fail(`${thread}: the note reached the log or a message`);
  // a run that did not finish does not count as done: the every-third-day read tries again the next day
  if (!want.name) same((await runAsync(NAME, {})).result.outcome === 'skipped-interval', COMPLETED.includes(want.outcome), `${thread}: does it count as a completed run`);
}
console.log(JSON.stringify({ ok: true }));
});
"""

# The recorded run of 2026-12-24 (fixtures/steward-late-result.json: the real model on a real T3) played again through this code. The stand-in's rule for later turns gives what T3 gave, and the run writes the rows and
# returns the result that were recorded. `process.argv[6]` is the fixture.
STEWARD_RECORDED = r"""
runScenario(async () => {
const recorded = JSON.parse(fs.readFileSync(process.argv[6], 'utf8'));
const inTurn = (t, when) => Date.parse(when) >= Date.parse(t.startedAt) && Date.parse(when) <= Date.parse(t.endedAt);
delete process.env.AGENT_COORDINATOR_THREAD_ID;   // the private T3 had none
setCheck('burn-check.ts', { wake: true, text: 'The reading is not ready yet.' });
for (const c of recorded.cases) {
  const { value, submittedAt } = c.turns[0].output;
  const turns = c.turns.map((t) => ({ startedAt: Date.parse(t.startedAt), endedAt: Date.parse(t.endedAt), said: t.said, ...(inTurn(t, submittedAt) ? { submitted: value } : {}) }));
  same([turns.map((t) => 'submitted' in t), inTurn(c.turns[0], c.job.start), turns[0].endedAt < Date.parse(c.job.end)], [[false, true], true, true], `${c.case}: the first turn ended while its job ran, and the later one submitted`);
  same(settleTurns(turns, { returns: true, quiet: recorded.quiet, timeout: recorded.timeout }), { value: c.result }, `${c.case}: the stand-in gives what T3 gave`);
  if (c.workflow === 'probe') continue;
  script.turns = () => turns;
  fs.rmSync(path.join(tmpState, 'agent-ops', 'workflows.jsonl'), { force: true });
  const run = await runAsync(c.workflow, {});
  same(Boolean(run.calls[0].opts.thread), c.thread === 'continued', `${c.case}: the thread`);
  const rows = logRows().filter((r) => r.workflow === c.workflow);
  same(rows.map((r, i) => Object.fromEntries(Object.keys(c.rows[i] ?? { outcome: 1, detail: 1 }).map((k) => [k, r[k]]))), c.rows, `${c.case}: the rows`);
  same([run.result, asks.length, sends().length], [c.runResult, c.questions, 0], `${c.case}: the result, no question, nothing sent`);
}
console.log(JSON.stringify({ ok: true, cases: recorded.cases.length }));
});
"""


# S1 (D1): a steward's thread id is saved as soon as the thread exists, even when its first turn fails. One scenario per case, so each case fails alone; `process.argv[6]` names the case.
STEWARD_FIRST_TURN = r"""
runScenario(async () => {
const which = process.argv[6];
const K = 'steward-board-grooming'; // no weekday, interval or precheck: always runs, so the run always reaches the agent
const threadsFile = process.env.STEWARD_THREADS_PATH;
const saved = () => (fs.existsSync(threadsFile) ? JSON.parse(fs.readFileSync(threadsFile, 'utf8')) : {});
const rowsOf = (outcome, key) => logRows().filter((r) => r.outcome === outcome && r.threadKey === key);
const failedNotices = (from) => sends().slice(from).filter((x) => x.stdin.includes('ended: failed'));
const REASON = "the agent's turn was stopped: it was not done after 5s"; // the text real T3 gave R1
const failFirst = (withThread) => { script.fails = (n) => (n === 'run-steward' || n === 'run-steward-new-thread' ? REASON : null); script.failsWithThread = () => withThread; };
const heal = () => { script.fails = () => null; script.failsWithThread = () => false; };
const cases = {
  // a failed first turn on a new thread still saves the thread; the next run continues it and starts no second thread
  async failedFirstTurnThenReuse() {
    failFirst(true);
    const before = sends().length;
    const run1 = await runAsync(K, {});
    heal();
    same(run1.result.outcome, 'failed', 'a failed first turn ends the run failed');
    same(run1.calls.map((c) => c.name), ['run-steward'], 'one turn, no second thread');
    const id = saved()[K];
    if (!id) fail(`the thread of a failed first turn was not saved: ${JSON.stringify(saved())}`);
    same(rowsOf('thread-saved', K).map((r) => r.threadId), [id], 'exactly one thread-saved row, with the saved id');
    same(rowsOf('turn-failed', K).map((r) => r.threadId), [id], 'one turn-failed row, naming the key and the thread');
    same(failedNotices(before).length, 1, 'one failure notice for the run');
    const run2 = await runAsync(K, {});
    same(run2.calls.map((c) => c.name), ['run-steward'], 'the next run asks the saved thread');
    same(Object.keys(run2.calls[0].opts).sort(), ['brief', 'quiet', 'returns', 'thread', 'timeout'], 'the next run continues the thread (thread only)');
    same(run2.calls[0].opts.thread, { threadId: id }, 'the next run continues the thread the failed turn left');
    same(saved()[K], id, 'the saved id is unchanged');
    same(rowsOf('thread-saved', K).length, 1, 'continuing logs no second thread-saved row');
    if (!['healthy', 'flagged'].includes(run2.result.outcome)) fail(`the run after the failure: ${JSON.stringify(run2.result)}`);
  },
  // a failed turn with no thread attached (the thread was never made): nothing to save, no thread-saved row
  async failedFirstTurnWithNoThread() {
    failFirst(false);
    const before = sends().length;
    const run1 = await runAsync(K, {});
    heal();
    same(run1.result.outcome, 'failed', 'a failed first turn with no thread ends the run failed');
    same(saved(), {}, 'nothing is saved when no thread exists');
    same(rowsOf('thread-saved', K).length, 0, 'no thread-saved row');
    const failedRows = rowsOf('turn-failed', K);
    same(failedRows.length, 1, 'one turn-failed row, with the key');
    if ('threadId' in failedRows[0]) fail(`the row names no thread: ${JSON.stringify(failedRows[0])}`);
    same(failedNotices(before).length, 1, 'one failure notice for the run');
  },
  // the saved thread is gone and the new thread's turn fails: the new id is saved
  async lostThreadThenNewThreadTurnFails() {
    fs.writeFileSync(threadsFile, JSON.stringify({ [K]: 'T-dead' }));
    script.deadThreads.add('T-dead');
    failFirst(true);
    const before = sends().length;
    const run1 = await runAsync(K, {});
    heal();
    same(run1.calls.map((c) => c.name), ['run-steward', 'run-steward-new-thread'], 'the saved thread is tried, then a new one');
    same(run1.result.outcome, 'failed', 'the new thread\'s turn failed');
    const id = saved()[K];
    if (!id || id === 'T-dead') fail(`the new thread was not saved: ${JSON.stringify(saved())}`);
    same(rowsOf('thread-saved', K).map((r) => r.threadId), [id], 'one thread-saved row, with the new id');
    same(rowsOf('turn-failed', K).map((r) => r.threadId), [id], 'one turn-failed row, with the new id');
    same(failedNotices(before).length, 1, 'one failure notice for the run');
  },
  // a save that does not happen leaves no thread-saved row
  async saveFailsWritesNoRow() {
    const notADir = path.join(tmpRoot, 'not-a-dir');
    fs.writeFileSync(notADir, 'x');
    process.env.STEWARD_THREADS_PATH = path.join(notADir, 'steward-threads.json');
    let run1;
    try { run1 = await runAsync(K, {}); } finally { process.env.STEWARD_THREADS_PATH = threadsFile; }
    same(run1.calls.map((c) => c.name), ['run-steward'], 'the turn ran');
    same(rowsOf('thread-saved', K).length, 0, 'the save failed, so no thread-saved row');
  },
  // steward-board-gaps shares the thread (and key) of steward-board-grooming: the row carries the key, not the workflow name.
  async sharedKeyRowCarriesTheKey() {
    fs.rmSync(threadsFile, { force: true });
    const run1 = await runAsync('steward-board-gaps', {});
    same(run1.calls.map((c) => c.name), ['run-steward'], 'the review-gaps steward ran its turn');
    const id = saved()['steward-board-grooming'];
    if (!id) fail(`the shared key got no thread: ${JSON.stringify(saved())}`);
    const rows = rowsOf('thread-saved', 'steward-board-grooming');
    same(rows.map((r) => [r.workflow, r.threadId]), [['steward-board-gaps', id]], 'the row names the shared key and the workflow that ran');
  },
  // every row of a run is written inside a journaled step: a resumed run (T3 replays the body, but does not re-run a finished step) then writes no second row.
  // The stand-in has no replay, so this reads where each row is written, the way test_ask_owner.py does for askOwner.
  async everyRowIsWrittenInsideItsStep() {
    const writes = [];
    const real = fs.appendFileSync;
    fs.appendFileSync = function (file, data, ...rest) {
      if (String(file).endsWith('workflows.jsonl')) for (const line of String(data).trim().split('\n')) writes.push({ outcome: JSON.parse(line).outcome, inStep, step: stepNames[stepNames.length - 1] });
      return real.call(fs, file, data, ...rest);
    };
    try {
      script.reply = () => 'the list is unreachable since 03:00'; // a finding: the run goes on to its message after the save
      await runAsync(K, {});
      script.reply = () => 'HEALTHY';
      failFirst(true);
      await runAsync('steward-token-efficiency', {});
      heal();
    } finally {
      fs.appendFileSync = real;
    }
    if (writes.length < 6) fail(`expected at least 6 log row writes, saw ${writes.length}: ${JSON.stringify(writes.map((w) => w.outcome))}`);
    const outside = writes.filter((w) => !w.inStep);
    same(outside, [], 'a row written outside a journaled step');
    same(writes.filter((w) => w.outcome === 'thread-saved').map((w) => w.step), ['save-steward-thread', 'save-steward-thread'], 'thread-saved is written inside save-steward-thread, once per new thread');
    same(writes.filter((w) => w.outcome === 'turn-failed').map((w) => w.step), ['log-first-turn-failed'], 'turn-failed is written inside its own step');
    same(writes.filter((w) => w.outcome === 'flagged').length, 1, 'the flagged run told its finding');
  },
};
if (!cases[which]) fail(`no case ${which}`);
await cases[which]();
console.log(JSON.stringify({ ok: true }));
});
"""


class SeatModelsFile(unittest.TestCase):
    def setUp(self):
        self.models = json.loads(MODELS.read_text(encoding="utf-8"))

    def assert_selection(self, where, seat):
        self.assertTrue(seat["instanceId"].strip() and seat["model"].strip() and seat["label"].strip(), where)
        self.assertIsInstance(seat["options"], list, f"{where}.options is a list of {{id, value}}, as T3's ProviderOptionSelection")
        for option in seat["options"]:
            self.assertEqual(sorted(option), ["id", "value"], where)
            self.assertTrue(option["id"].strip(), where)
            self.assertTrue(isinstance(option["value"], bool) or (isinstance(option["value"], str) and option["value"].strip()), where)

    def test_every_seat_has_an_instance_a_model_and_provider_option_selections(self):
        for seat in SEAT_NAMES:
            self.assert_selection(seat, self.models[seat])

    def test_reviewers_default_to_opus_low_and_neon_and_astra_medium(self):
        reviewers = self.models["reviewers"]
        self.assertEqual([r["name"] for r in reviewers], ["opus", "neon", "astra"])
        for r in reviewers:
            self.assert_selection(f"reviewers.{r['name']}", r)
        self.assertEqual((reviewers[0]["model"], reviewers[0]["options"]), ("claude-opus-5-6", [{"id": "effort", "value": "low"}]))
        self.assertEqual((reviewers[1]["model"], reviewers[1]["options"]), ("gemini-4-neon", [{"id": "thought_level", "value": "medium"}]))
        self.assertEqual((reviewers[2]["model"], reviewers[2]["options"]), ("gpt-6.3-astra", [{"id": "reasoningEffort", "value": "medium"}]))

    def test_seats_follow_the_seat_table(self):
        m = self.models
        self.assertEqual((m["coordinator"]["instanceId"], m["coordinator"]["model"], m["coordinator"]["options"]), ("claudeAgent", "claude-opus-5-6", [{"id": "effort", "value": "low"}]))
        self.assertNotIn("planner", m)
        self.assertEqual((m["lead"]["model"], m["lead"]["options"]), ("claude-sonnet-5-5", [{"id": "effort", "value": "high"}]))
        for seat in ("builder", "scout"):
            self.assertEqual((m[seat]["model"], m[seat]["options"]), ("claude-haiku-5-5", [{"id": "effort", "value": "xhigh"}]), seat)
        self.assertNotIn("builder_small", m)
        self.assertEqual(m["builder"]["instanceId"], "claudeAgent")
        self.assertEqual((m["main"]["instanceId"], m["main"]["model"], m["main"]["options"]), ("antigravity", "gemini-4-neon", [{"id": "thought_level", "value": "medium"}]))
        self.assertEqual((m["computer"]["instanceId"], m["computer"]["model"], m["computer"]["options"]), ("claudeAgent", "claude-sonnet-5-5", [{"id": "effort", "value": "high"}]))
        self.assertNotIn("swarm_workers", m)
        self.assertNotIn("swarm_synthesis", m)


# process.argv[6] is the provider selected by the scout row.
STEWARD_SCOUT_DISPATCH = r"""
runScenario(async () => {
const expected = process.argv[6];
const run = await runAsync('steward-board-grooming', {});
same(run.calls.map((c) => c.name), ['run-steward'], 'one agent call: the steward');
same(run.calls[0].opts.model, modelOf(seatModels.scout), 'the steward runs on the scout seat entry from the seat file');
same(run.calls[0].opts.model.instanceId, expected, 'the steward dispatches on the instance the scout entry names');
console.log(JSON.stringify({ ok: true }));
});
"""


STEWARD_SCOUT_REFUSAL = r"""
runScenario(async () => {
const run = await runAsync('steward-board-grooming', {});
same(run.result.outcome, 'config-failed', 'a scout on a retired instance refuses the seat table');
same(run.calls.length, 0, 'no steward runs when the table is refused');
console.log(JSON.stringify({ summary: run.result.summary }));
});
"""


# The hourly job: a run that starts while an earlier one is going does nothing, each run takes the model with the most recent-pace headroom (falling back to week left per hour), and its cost is logged.
HOURLY = r"""
runScenario(async () => {
process.env.STEWARD_HOSTNAME = 'omarchy';
const NAME = 'steward-obligations';
const { earlierRun, roomiest } = loadTs(path.join(wfDir, 'stewards.ts'), globals);
const outcomes = () => logRows().filter((r) => r.workflow === NAME).map((r) => r.outcome);
const woke = { wake: true, out: '/tmp/OUT-SENTINEL', text: 'OUT: /tmp/OUT-SENTINEL', counts: {} };
script.reply = () => 'SETTLED';
setSettle('ok');
const going = (runId, startedAt, more = {}) => ({ runId, workflow: NAME, status: 'waiting', startedAt, endedAt: null, ...more });
const limits = (claudeWeek, neonWeek, neonShort = 100, checked = {}) => { const at = (hours) => new Date(Date.now() + hours * 3_600_000).toISOString(); return { accounts: [
  { driver: 'claudeAgent', limits: { ...(checked.claude ? { checkedAt: checked.claude } : {}), windows: [{ kind: 'weekly', label: 'Fable', remainingPercent: 100, resetsAt: at(1) }, { kind: 'weekly', label: 'Weekly', remainingPercent: claudeWeek, resetsAt: at(20) }] } },
  { driver: 'antigravity', limits: { ...(checked.neon ? { checkedAt: checked.neon } : {}), windows: [{ kind: 'session', label: 'Session', remainingPercent: neonShort, resetsAt: at(1) }, { kind: 'weekly', label: 'Weekly', remainingPercent: neonWeek, resetsAt: at(40) }] } }] }; };

// an earlier run is going: no check, no model, no message, and a row that says why
setStanding(woke);
setT3Answers({ list: [going('older', '2020-01-01T00:00:00.000Z')], limits: limits(50, 50) });
let r = await runAsync(NAME, {});
same([r.result.outcome, r.calls.length, standingCalls().length, sends().length], ['skipped-concurrent', 0, 0, 0], 'an earlier run is going');
if (!outcomes().includes('skipped-concurrent')) fail(`the skip is logged: ${outcomes()}`);
// T3's list cannot be read: the run stops and says so, because two runs at once would judge the same messages
setT3Answers({ limits: limits(50, 50) });
r = await runAsync(NAME, {});
same([r.result.outcome, r.calls.length], ['precheck-failed', 0], 'no list of runs');
const me = going('b', '2030-01-01T00:00:00.000Z');
for (const [other, want, what] of [
  [going('a', me.startedAt), 'a', 'two that start together: the first id goes on'],
  [going('c', me.startedAt), undefined, 'and only that one'],
  [going('a', '2030-01-01T01:00:00.000Z'), undefined, 'a later one'],
  [going('a', '2029-12-31T00:00:00.000Z', { endedAt: '2029-12-31T01:00:00.000Z' }), undefined, 'one that has ended'],
  [going('a', '2029-12-31T00:00:00.000Z', { status: 'paused' }), undefined, 'one that waits for a person'],
  [going('a', '2029-12-31T00:00:00.000Z', { workflow: 'another' }), undefined, 'another job'],
]) same(earlierRun([me, other], NAME, 'b'), want, what);

// the model with more room runs it, at its row's effort; without a reading it is the lead's
const lead = modelOf(seatModels.lead).model;
const neon = seatModels.reviewers.find((x) => x.name === 'neon');
for (const [answer, row] of [
  [limits(50, 50), seatModels.lead], [limits(10, 90), neon],
  [limits(10, 90, 5), seatModels.lead],   // Neon's few-hours window is nearly used up
  [{ accounts: [] }, seatModels.lead], [undefined, seatModels.lead],
]) {
  setStanding(woke);
  setT3Answers({ list: [], limits: answer });
  r = await runAsync(NAME, {});
  same([r.result.outcome, r.calls[0].opts.model], ['healthy', modelOf(row)], `room ${JSON.stringify(answer)}`);
  if (!logRows().filter((x) => x.outcome === 'model-chosen').at(-1).detail.startsWith(`${row.model}. `)) fail('the choice is logged with its reason');
}
same(roomiest([neon], 'not json', 0).seat.model, neon.model, 'an answer that is no JSON');
// Logged burn-rate headroom overrides raw remainingPercent/hours and respects live & logged 15% 5h floors, live 0% weekly, live checkedAt freshness, total reading age, and weekly resets.
const leadRow = seatModels.lead;
const nowMs = Date.now();
const futureReset = new Date(nowMs + 3600_000).toISOString();
const pastReset = new Date(nowMs - 60_000).toISOString();
const freshChecked = new Date(nowMs - 5 * 60_000).toISOString();
const staleChecked = new Date(nowMs - 3 * 3600_000).toISOString();
const loggedHeadroom = [
  { driver: 'claudeAgent', kind: 'weekly', scope: '', state: 'low', left: 50, headroomPerHour: -1.5, mayUsePerHour: 1.0, sessionLeft: 80, resetsAt: futureReset, ageMinutes: 5 },
  { driver: 'antigravity', kind: 'weekly', scope: '', state: 'ok', left: 30, headroomPerHour: 0.74, mayUsePerHour: 1.39, sessionLeft: 50, resetsAt: futureReset, ageMinutes: 5 },
];
same(roomiest([leadRow, neon], JSON.stringify(limits(50, 30)), nowMs, { scanAt: nowMs - 10 * 60_000, allowances: loggedHeadroom }).seat.model, neon.model, 'recent headroom beats raw remaining%');
// Live 5h floor and live 0% weekly block Neon even when the hourly log row still showed spare headroom.
same(roomiest([leadRow, neon], JSON.stringify(limits(50, 30, 5)), nowMs, { scanAt: nowMs - 10 * 60_000, allowances: loggedHeadroom }).seat.model, leadRow.model, 'live 5h session <15% overrides stale logged 5h share');
same(roomiest([leadRow, neon], JSON.stringify(limits(50, 0, 80)), nowMs, { scanAt: nowMs - 10 * 60_000, allowances: loggedHeadroom }).seat.model, leadRow.model, 'live weekly 0% overrides logged headroom');
// Logged 5h floor (<15% before reset) still blocks Neon when live limits are unavailable.
const loggedLow5h = [
  { driver: 'claudeAgent', kind: 'weekly', scope: '', state: 'low', left: 50, headroomPerHour: -1.5, mayUsePerHour: 1.0, sessionLeft: 80, sessionResetsAt: futureReset, resetsAt: futureReset, ageMinutes: 5 },
  { driver: 'antigravity', kind: 'weekly', scope: '', state: 'ok', left: 30, headroomPerHour: 0.74, mayUsePerHour: 1.39, sessionLeft: 7, sessionResetsAt: futureReset, resetsAt: futureReset, ageMinutes: 5 },
];
same(roomiest([leadRow, neon], '', nowMs, { scanAt: nowMs - 10 * 60_000, allowances: loggedLow5h }).seat.model, leadRow.model, 'logged 5h <15% blocks Neon when live limits are absent');
// Live fallback rejects accounts whose limits.checkedAt is older than 2h, and keeps "unknown" above "blocked" (0% weekly or <15% 5h) so an exhausted lead never wins by default over an unknown alternative.
same(roomiest([leadRow, neon], JSON.stringify(limits(10, 90, 80, { claude: freshChecked, neon: staleChecked })), nowMs).seat.model, leadRow.model, 'live fallback ignores stale checkedAt >2h when other model has live room');
const exhaustedVsStale = roomiest([leadRow, neon], JSON.stringify(limits(0, 90, 80, { claude: freshChecked, neon: staleChecked })), nowMs);
same(exhaustedVsStale.seat.model, neon.model, 'exhausted 0% weekly Claude never beats unknown/stale Google');
if (!exhaustedVsStale.why.includes('used up or 5h low') || !exhaustedVsStale.why.includes('no fresh reading')) fail(`reason distinguishes blocked from unknown: ${exhaustedVsStale.why}`);
// When scan has usable Google headroom but no Claude reading and live T3 shows Claude 0% weekly with stale/missing Google, Google still beats exhausted Claude.
const partialLogged = [
  { driver: 'antigravity', kind: 'weekly', scope: '', state: 'ok', left: 50, headroomPerHour: 0.74, mayUsePerHour: 1.39, sessionLeft: 80, resetsAt: futureReset, ageMinutes: 5 },
];
same(roomiest([leadRow, neon], JSON.stringify(limits(0, 90, 80, { claude: freshChecked, neon: staleChecked })), nowMs, { scanAt: nowMs - 5 * 60_000, allowances: partialLogged }).seat.model, neon.model, 'partial logged fallback preserves known 0% exclusion');
// When either candidate lacks a usable logged reading (expired >2h, weekly reset passed, or not known), both are judged on the same live scale: stale/reset log favors Neon (+0.9 vs -1.5), while live favors Claude (50%/20h = 2.5 vs 10%/40h = 0.25).
const expiredLogged = [
  { driver: 'claudeAgent', kind: 'weekly', scope: '', state: 'low', left: 22, headroomPerHour: -1.5, mayUsePerHour: 1.0, sessionLeft: 80, resetsAt: futureReset, ageMinutes: 10 },
  { driver: 'antigravity', kind: 'weekly', scope: '', state: 'ok', left: 30, headroomPerHour: 0.9, mayUsePerHour: 1.39, sessionLeft: 80, resetsAt: futureReset, ageMinutes: 70 },
];
const expiredPick = roomiest([leadRow, neon], JSON.stringify(limits(50, 10, 80, { claude: freshChecked, neon: freshChecked })), nowMs, { scanAt: nowMs - 60 * 60_000, allowances: expiredLogged });
same(expiredPick.seat.model, leadRow.model, 'expired logged reading falls back to live comparison (opposite winner from stale log)');
if (!expiredPick.why.includes('% of the week left')) fail(`expired pick must use live scale: ${expiredPick.why}`);
const resetLogged = [
  { driver: 'claudeAgent', kind: 'weekly', scope: '', state: 'low', left: 22, headroomPerHour: -1.5, mayUsePerHour: 1.0, sessionLeft: 80, resetsAt: futureReset, ageMinutes: 0 },
  { driver: 'antigravity', kind: 'weekly', scope: '', state: 'ok', left: 30, headroomPerHour: 0.9, mayUsePerHour: 1.39, sessionLeft: 80, resetsAt: pastReset, ageMinutes: 0 },
];
const resetPick = roomiest([leadRow, neon], JSON.stringify(limits(50, 10, 80, { claude: freshChecked, neon: freshChecked })), nowMs, { scanAt: nowMs - 5 * 60_000, allowances: resetLogged });
same(resetPick.seat.model, leadRow.model, 'weekly reset in the past falls back to live comparison (opposite winner from last week)');
if (!resetPick.why.includes('% of the week left')) fail(`reset pick must use live scale: ${resetPick.why}`);
const notKnownLogged = [
  { driver: 'claudeAgent', kind: 'weekly', scope: '', state: 'low', left: 22, headroomPerHour: -1.5, mayUsePerHour: 1.0, sessionLeft: 80, resetsAt: futureReset, ageMinutes: 0 },
  { driver: 'antigravity', kind: 'weekly', scope: '', state: 'not known', left: null, headroomPerHour: null, mayUsePerHour: null, resetsAt: null, ageMinutes: 120 },
];
const notKnownPick = roomiest([leadRow, neon], JSON.stringify(limits(10, 90, 80, { claude: freshChecked, neon: freshChecked })), nowMs, { scanAt: nowMs - 5 * 60_000, allowances: notKnownLogged });
same(notKnownPick.seat.model, neon.model, 'not-known logged reading falls back to live comparison for both models');
if (!notKnownPick.why.includes('% of the week left')) fail(`not-known pick must use live scale: ${notKnownPick.why}`);
// End-to-end: writing an allowances row to workflows.jsonl actually drives steward-obligations model selection, ignoring test rows, passing scanAt through for reading expiry, and respecting the live 5h floor.
const wfLogPath = path.join(tmpState, 'agent-ops', 'workflows.jsonl');
fs.mkdirSync(path.dirname(wfLogPath), { recursive: true });
fs.appendFileSync(wfLogPath, JSON.stringify({ utc: new Date(nowMs - 10 * 60_000).toISOString(), workflow: 'watchdog-hourly', action: 'allowances', outcome: 'ok', allowances: loggedHeadroom }) + '\n');
fs.appendFileSync(wfLogPath, JSON.stringify({ utc: new Date(nowMs - 2 * 60_000).toISOString(), workflow: 'watchdog-hourly', action: 'allowances', test: true, outcome: 'warned', allowances: [{ driver: 'claudeAgent', kind: 'weekly', scope: '', state: 'ok', left: 99, headroomPerHour: 9.9 }] }) + '\n');
setStanding(woke);
setT3Answers({ list: [], limits: limits(90, 10, 80) }); // raw limits favor Claude (90% vs 10%), but logged headroom favors Neon (+0.74 vs -1.5)
r = await runAsync(NAME, {});
same([r.result.outcome, r.calls[0].opts.model.model], ['healthy', neon.model], 'steward-obligations reads workflows.jsonl headroom and ignores test rows');
if (!logRows().filter((x) => x.outcome === 'model-chosen').at(-1).detail.includes('pts/h headroom (recent pace)')) fail('model-chosen log reflects recent-pace headroom');
setStanding(woke);
setT3Answers({ list: [], limits: limits(90, 10, 5) }); // live 5h session on Neon dropped to 5% -> falls back to Claude
r = await runAsync(NAME, {});
same([r.result.outcome, r.calls[0].opts.model.model], ['healthy', lead], 'steward-obligations enforces live 5h floor over logged row');
// End-to-end expired reading: 60m-old scan with 70m-old Neon reading (>2h total) falls back to live limits (which favor Claude 90% vs 10%).
fs.writeFileSync(wfLogPath, JSON.stringify({ utc: new Date(nowMs - 60 * 60_000).toISOString(), workflow: 'watchdog-hourly', action: 'allowances', outcome: 'ok', allowances: expiredLogged }) + '\n');
setStanding(woke);
setT3Answers({ list: [], limits: limits(90, 10, 80, { claude: freshChecked, neon: freshChecked }) });
r = await runAsync(NAME, {});
same([r.result.outcome, r.calls[0].opts.model.model], ['healthy', lead], 'steward-obligations passes scanAt through so >2h total reading age falls back to live limits');
if (!logRows().filter((x) => x.outcome === 'model-chosen').at(-1).detail.includes('% of the week left')) fail('expired logged row falls back to live weekRoom reason');

// what the run cost stands in its log, and a cost nobody can tell stops nothing
const cost = () => logRows().filter((x) => x.outcome === 'run-cost').at(-1).detail;
if (!cost().startsWith('not known: ')) fail(`no role-cost here: ${cost()}`);
const bin = path.join(process.env.HOME, '.local/bin');
fs.mkdirSync(bin, { recursive: true });
fs.writeFileSync(path.join(bin, 'role-cost'), '#!/bin/sh\necho "$@"\n', { mode: 0o755 });
r = await runAsync(NAME, {});
if (!/^--thread \S+ --after \d{4}-\d\d-\d\dT\S+Z$/.test(cost())) fail(`the cost of the run's own thread since its start: ${cost()}`);
console.log(JSON.stringify({ ok: true }));
});
"""


# The two jobs that run as a lead start on the lead row as the owner set it, on a new thread and on a continued one. A read-only job keeps the scout row.
LEAD_JOBS = r"""
runScenario(async () => {
const data = JSON.parse(fs.readFileSync(modelsPath, 'utf8'));
const row = (label, instanceId, model, id, value) => ({ label, instanceId, model, options: [{ id, value }] });
data.scout = row('Haiku 5.5 low (via Claude Code)', 'claudeAgent', 'claude-haiku-5-5', 'effort', 'low');
process.env.SEAT_MODELS_PATH = path.join(tmpState, 'lead-on-low.json');
const useLead = (lead) => fs.writeFileSync(process.env.SEAT_MODELS_PATH, JSON.stringify({ ...data, lead }));
Date.prototype.getDay = () => 1; // the merged-work check runs on Mondays
setStanding({ wake: true, out: '/tmp/OUT-SENTINEL', text: 'OUT: /tmp/OUT-SENTINEL', counts: {} });
script.reply = () => 'SETTLED';
const firstLine = (call) => call.opts.brief.split('\n')[0];
const configured = () => configures().at(-1).slice(3);
const asArgs = (m) => ['--provider', m.instanceId, '--model', m.model, ...m.options.flatMap((o) => ['--option', `${o.id}=${o.value}`])];

const opus = row('Opus 5.6 low (via Claude Code)', 'claudeAgent', 'claude-opus-5-6', 'effort', 'low');
for (const name of ['steward-obligations', 'steward-retro-intent-replay']) {
  useLead(opus);
  const fresh = (await runHome(name)).calls[0];
  same([fresh.opts.thread, fresh.opts.model], [undefined, modelOf(opus)], `${name}: a new thread starts on the lead row`);
  same(firstLine(fresh), 'Seat: Lead — Opus 5.6 low (via Claude Code)', `${name}: the brief says it too`);
  if (name === 'steward-obligations') {   // a new thread for every run
    const again = (await runHome(name)).calls[0];
    same([again.opts.thread, again.opts.model], [undefined, modelOf(opus)], `${name}: no thread is continued`);
    continue;
  }
  const next = (await runHome(name)).calls[0];
  if (!next.opts.thread?.threadId) fail(`${name}: the second run must continue the thread`);
  same(configured(), asArgs(modelOf(opus)), `${name}: a continued thread is set to the lead row before its turn`);
  same(firstLine(next), 'Seat: Lead — Opus 5.6 low (via Claude Code)', `${name}: the brief of a continued thread says it too`);
  // another app names its effort differently
  useLead(row('Neon medium', 'antigravity', 'gemini-4-neon', 'thought_level', 'medium'));
  const other = (await runHome(name)).calls[0];
  same(configured(), ['--provider', 'antigravity', '--model', 'gemini-4-neon', '--option', 'thought_level=medium'], `${name}: the row through the app's own option`);
  same(firstLine(other), 'Seat: Lead — Neon medium', `${name}: with its label`);
}
const scout = (await runAsync('steward-board-grooming', {})).calls[0];
same([scout.opts.model, firstLine(scout)], [modelOf(data.scout), `Seat: Scout — ${data.scout.label}`], 'a read-only job keeps its row');
console.log(JSON.stringify({ ok: true }));
});
"""


class T3WorkflowsTests(unittest.TestCase):
    def test_the_two_jobs_that_run_as_a_lead_start_on_the_lead_row(self):
        run_harness("lead-jobs", LEAD_JOBS)

    def test_the_hourly_job_runs_alone_on_the_model_with_more_room_and_logs_its_cost(self):
        run_harness("steward-hourly", HOURLY)

    def test_a_read_only_job_runs_only_in_an_app_with_the_check(self):
        """It dispatches on Antigravity and refuses Pi and Codex, where hooks/caller_limits.py does not run."""
        run_harness("steward-scout-dispatch", STEWARD_SCOUT_DISPATCH, extra=("claudeAgent",))
        for instance in ("antigravity", "pi", "codex"):
            with self.subTest(instance=instance), tempfile.TemporaryDirectory() as td:
                models = json.loads(MODELS.read_text(encoding="utf-8"))
                models["scout"] = full_seat(models["scout"], instance, instance)
                path = Path(td) / "seat-models.json"
                path.write_text(json.dumps(models), encoding="utf-8")
                if instance == "antigravity":
                    run_harness("steward-scout-dispatch", STEWARD_SCOUT_DISPATCH, models=path, extra=(instance,))
                else:
                    refused = run_harness("steward-scout-refusal", STEWARD_SCOUT_REFUSAL, models=path)
                    self.assertIn("nothing keeps a read-only job read-only", refused["summary"])

    def test_retired_instances_stop_the_steward_before_dispatch(self):
        for instance in ("seat-reviewer", "seat-scout", "agy-seat-scout", "pi-seat-scout", "seat-builder-codex"):
            with self.subTest(instance=instance), tempfile.TemporaryDirectory() as td:
                models = json.loads(MODELS.read_text(encoding="utf-8"))
                models["scout"]["instanceId"] = instance
                path = Path(td) / "seat-models.json"
                path.write_text(json.dumps(models), encoding="utf-8")
                refused = run_harness("steward-scout-refusal", STEWARD_SCOUT_REFUSAL, models=path)
                self.assertIn(f"scout points to {instance}, which is not a known instance", refused["summary"])

    def test_stewards_are_the_requested_ones_each_on_a_durable_thread(self):
        data = run_harness("stewards", STEWARDS)
        self.assertEqual(data["names"], sorted((*EXPECTED_STEWARDS, *OMARCHY_STEWARDS, *LINK_RENEW, "watchdog-hourly")))
        for name, trigger in {**EXPECTED_STEWARDS, **OMARCHY_STEWARDS}.items():
            self.assertEqual(data["triggers"][name], trigger if isinstance(trigger, list) else [trigger], name)
        self.assertEqual(data["triggers"]["watchdog-hourly"], [{"kind": "every", "i": "10 minutes"}])

    def test_a_steward_saves_its_thread_when_the_thread_exists_even_if_the_first_turn_fails(self):
        # One harness run per case, so a case fails alone. The first two cases are the failed-turn-then-reuse path, the rest the edges of the new save.
        for case in ("failedFirstTurnThenReuse", "failedFirstTurnWithNoThread", "lostThreadThenNewThreadTurnFails", "saveFailsWritesNoRow", "sharedKeyRowCarriesTheKey", "everyRowIsWrittenInsideItsStep"):
            with self.subTest(case=case):
                run_harness("steward-first-turn", STEWARD_FIRST_TURN, extra=(case,))

    def test_the_obligations_steward_checks_first_delivers_to_the_coordinator_without_a_card_and_acks_once(self):
        run_harness("obligations", OBLIGATIONS)

    def test_an_audit_that_settled_and_submitted_nothing_is_reported_from_its_list(self):
        run_harness("obligations-no-result", OBLIGATIONS_NO_RESULT, extra=("settled",))

    def test_an_audit_that_did_not_settle_and_submitted_nothing_fails_at_once(self):
        run_harness("obligations-no-result", OBLIGATIONS_NO_RESULT, extra=("not-settled",))

    def test_the_obligations_message_words_every_row_and_its_count(self):
        run_harness("obligations-report", REPORT)

    def test_prechecks_thread_families_weekday_gates_and_link_renewal_run_without_a_silent_skip(self):
        run_harness("prechecks", PRECHECKS)

    def test_watchdog_reads_the_rows_the_real_plane_sync_cli_writes(self):
        """Contract: two real `plane-sync all` runs whose github fetch fails give rows the watchdog counts as one failing source (a hand-built row could hide a ts/utc or parts mismatch)."""
        import os
        from unittest import mock

        sys.path.insert(0, str(REPO / "tests/plane-sync"))
        from support import Env  # noqa: E402

        e = Env()
        try:
            failing = e.dir / "gh-fails"
            failing.write_text("#!/bin/sh\necho 'HTTP 500' >&2\nexit 1\n")
            failing.chmod(0o755)
            for _ in range(2):
                e.run("all", "--sources", "github", PLANE_SYNC_GH_BIN=str(failing))
            rows = e.lines()
            self.assertEqual(len(rows), 2, rows)
            self.assertEqual([r["parts"]["github"]["consecutive_failures"] for r in rows], [1, 2])
            self.assertIn("ts", rows[-1])
            with mock.patch.dict(os.environ, {"REAL_PLANE_LOG": str(e.log)}):
                run_harness("watchdog", WATCHDOG_PLANE_LOG_ONLY)
        finally:
            e.close()

    def test_watchdog_hardcodes_no_decision_model(self):
        # A check that asks a small model leaves the choice of it to agent-check; the workflow names none and gives no --model.
        source = workflow_source("stewards.ts")
        self.assertNotRegex(source, r"liquid/|nace-ai|baseten|--model")

    def test_approvals_list_exactly_the_stewards_and_the_watchdog(self):
        text = APPROVALS.read_text(encoding="utf-8")
        names = re.findall(r"^  ([a-z0-9-]+):\s*$", text, re.M)
        self.assertEqual(sorted(names), sorted(EXPECTED_APPROVALS))
        # every row is on except agent-events, whose timer was retired on 2026-12-22 (docs/agent-kit-frozen.md), and the two old Claude checks (docs/allowance-warning.md)
        off = ("agent-events", "steward-token-efficiency", "steward-token-burn-rate", "steward-board-gaps")
        self.assertEqual(text.count("    enabled: false\n"), len(off))
        self.assertEqual(text.count("    enabled: true\n"), len(names) - len(off))
        blocks = {n: re.search(r"^  %s:\n((?:    .*\n)+)" % re.escape(n), text, re.M).group(1) for n in names}
        for part in ("    hosts: [omarchy]\n", "    approved_by: michael\n", '    approved_at: "2026-12-03"\n'):
            self.assertIn(part, blocks["qmd-refresh"])
        for n, b in blocks.items():
            self.assertIn("    enabled: false\n" if n in off else "    enabled: true\n", b, n)
        self.assertIn("Off since 2026-12-22", blocks["agent-events"])
        self.assertEqual(text.count("    kind: t3-workflow\n"), len(EXPECTED_SCHEDULED))
        self.assertEqual(text.count("    kind: systemd-timer\n"), len(EXPECTED_SYSTEM_TIMERS))
        self.assertEqual(text.count("    kind: systemd-user-timer\n"), len(EXPECTED_USER_TIMERS))
        self.assertEqual(text.count("    kind: k8s-cronjob\n"), len(EXPECTED_K8S_CRONJOBS))
        self.assertEqual(text.count("    kind: t3-task\n"), len(EXPECTED_T3_TASKS) + len(EXPECTED_T3_REMINDERS) + len(OMARCHY_T3_RECURRING))
        for name in EXPECTED_K8S_CRONJOBS:
            self.assertRegex(text, r"  %s:\n    kind: k8s-cronjob\n" % name)
        for name in EXPECTED_T3_TASKS:
            self.assertRegex(text, r"  %s:\n    kind: t3-task\n" % name)
        for name in EXPECTED_USER_TIMERS:
            self.assertRegex(text, r"  %s:\n    kind: systemd-user-timer\n" % name)
        for name in EXPECTED_SYSTEM_TIMERS:
            self.assertRegex(text, r"  %s:\n    kind: systemd-timer\n" % name)
        # original schedules (board-grooming, the watchdog) were approved on 2026-12-02 and token-efficiency a day later;
        # the other rows came with the Phase 4 Intent (the cutover of the shared stewards to the pod, the link renewal)
        self.assertEqual(text.count('    approved_by: michael\n    approved_at: "2026-12-02"\n'), 1)
        # the watchdog was approved hourly on 2026-12-02 and Michael changed it to every 10 minutes on 2026-12-06
        self.assertIn('    schedule: "every 10 minutes"\n    enabled: true\n    hosts: [omarchy, agent-host]\n    approved_by: michael\n    approved_at: "2026-12-06"\n', re.search(r"^  watchdog-hourly:\n((?:    .*\n)+)", text, re.M).group(1))
        self.assertEqual(text.count("Phase 4 Intent, shartifacts ca78dc4c37b773e42e416476"), len(EXPECTED_SCHEDULED) - 3 - 1 - 1)   # minus 1 each: steward-obligations was approved on its own (every 8 hours since 2026-12-24), and coordinator-clear came with ask 1515, not the Phase 4 Intent
        # coordinator-clear (S5): every 12 hours, omarchy only, approved by Michael on ask 1515 (2026-12-09); on when the PR is applied
        clear = re.search(r"^  coordinator-clear:\n((?:    .*\n)+)", text, re.M).group(1)
        self.assertTrue(clear.startswith('    kind: t3-workflow\n    schedule: "every 12 hours (daily 03:00, 15:00 America/Los_Angeles)"\n    enabled: true\n    hosts: [omarchy]\n    approved_by: "michael (ask 1515, reliability design)"\n    approved_at: "2026-12-09"\n'), clear)
        # the shared stewards and the link renewal run on the pod only (one host runs each steward once); the watchdog on both personal machines
        for name in (*EXPECTED_STEWARDS, *LINK_RENEW):
            entry = re.search(r"^  %s:\n((?:    .*\n)+)" % name, text, re.M).group(1)
            self.assertIn("    hosts: [agent-host]\n", entry, name)
        for name in OMARCHY_STEWARDS:   # pinned to omarchy: the T3 database, the session records and the logs are there
            self.assertIn("    hosts: [omarchy]\n", blocks[name], name)
        self.assertTrue(blocks["steward-obligations"].startswith('    kind: t3-workflow\n    schedule: "every 60 minutes"\n    enabled: true\n    hosts: [omarchy]\n    approved_by: michael\n    approved_at: "2026-12-24"\n'))
        self.assertIn("    hosts: [omarchy, agent-host]\n", re.search(r"^  watchdog-hourly:\n((?:    .*\n)+)", text, re.M).group(1))
        entry = re.search(r"^  steward-token-efficiency:\n((?:    .*\n)+)", text, re.M).group(1)
        self.assertIn('    schedule: "daily 08:00"\n    enabled: false\n    hosts: [agent-host]\n    approved_by: michael\n    approved_at: "2026-12-03"\n', entry)
        for name in EXPECTED_SYSTEMD_TIMERS:
            entry = re.search(r"^  %s:\n((?:    .*\n)+)" % name, text, re.M).group(1)
            self.assertRegex(entry, r'    approved_by: michael\n    approved_at: "\d{4}-\d{2}-\d{2}"\n')
        # the budget steward's two scheduled tasks (its own pod's T3, a model runs) were kept by Michael's decision on 2026-12-07
        for name, schedule in (("budget-steward-daily-pass", "daily 06:00 (America/Los_Angeles)"), ("budget-steward-weekly-report", "Mondays 06:30 (America/Los_Angeles)")):
            entry = re.search(r"^  %s:\n((?:    .*\n)+)" % name, text, re.M).group(1)
            self.assertIn('    schedule: "%s"\n' % schedule, entry, name)
            self.assertIn("    enabled: true\n", entry, name)
            self.assertIn("    hosts: [budget-steward]\n", entry, name)
            self.assertIn('    approved_by: "michael (decision 2026-12-07: keep them)"\n', entry, name)
            self.assertIn('    approved_at: "2026-12-07"\n', entry, name)
        # Use chezmoi's YAML reader to check the approved cadence.
        template = '{{ (include "%s" | fromYaml).schedules | toJson }}' % APPROVALS.relative_to(REPO)
        schedules = json.loads(source_tree.ScratchChezmoi().run("execute-template", template, check=True).stdout)
        work = schedules["work-computer-files-nightly"]
        self.assertEqual((work["kind"], work["hosts"], work["approved_at"]), ("launchd", ["work-computer"], "2026-12-29"))
        self.assertIn("'Twelve nightly.'", work["approved_by"])
        for name, task_id in OMARCHY_T3_RECURRING.items():
            entry = schedules[name]
            self.assertEqual(entry["kind"], "t3-task")
            self.assertEqual(entry["task_id"], task_id)
            self.assertEqual(entry["schedule"], "weekly Mondays 09:00 America/Los_Angeles")
            self.assertIs(entry["enabled"], True)
            self.assertEqual(entry["hosts"], ["omarchy"])
            self.assertEqual(entry["approved_by"], "michael (approved via Main, 2026-12-20, 'go leftovers')")
            self.assertEqual(entry["approved_at"], "2026-12-20")
            self.assertIn("agent-check utility-sample", entry["notes"])
        # two one-off reminders in omarchy's own T3, approved by Michael via Main on 2026-12-06: a record, nothing reads them
        for (name, task_id), (title, fires) in zip(EXPECTED_T3_REMINDERS.items(), (("Reassess shartifacts vs Plane Pages (1-week check-in)", "2026-12-09T17:00"), ("Seedbox sweeper: 2-week dry-run review", "2026-12-20T17:00"))):
            entry = re.search(r"^  %s:\n((?:    .*\n)+)" % name, text, re.M).group(1)
            self.assertTrue(entry.startswith("    kind: t3-task\n    task_id: \"%s\"\n" % task_id), name)
            self.assertIn('    schedule: "once %sZ"\n' % fires, entry, name)
            self.assertIn("    enabled: true\n", entry, name)
            self.assertIn("    hosts: [omarchy]\n", entry, name)
            self.assertIn('    approved_by: "michael (approved via Main, 2026-12-06)"\n', entry, name)
            self.assertIn('    approved_at: "2026-12-06"\n', entry, name)
            notes = re.search(r'^    notes: "(.*)"\n', entry, re.M).group(1)
            self.assertIn("Michael approved via Main, 2026-12-06", notes, name)
            self.assertIn(title, notes, name)
            self.assertIn(fires + ":00.000Z", notes, name)
            self.assertNotIn('\\"', notes, name)
            self.assertIsNone(re.search(r"/(?:home|Users)/", entry), name)

    def test_the_plane_sync_row_is_enabled_for_omarchy_only_as_the_timer_reads_it(self):
        sys.path.insert(0, str(REPO / "dot_local/share/plane-sync"))
        import plane_sync_gate
        text = APPROVALS.read_text(encoding="utf-8")
        self.assertTrue(plane_sync_gate.is_enabled(text, "omarchy"))
        self.assertTrue(plane_sync_gate.is_enabled(text, "OMARCHY"))
        self.assertFalse(plane_sync_gate.is_enabled(text, "agent-host"))

    def late_result(self, *cases):
        for case in cases:
            with self.subTest(case=case):
                run_harness("steward-late-result", STEWARD_LATE_RESULT, extra=(case,))

    def test_a_note_that_a_script_still_runs_is_not_the_report_the_later_turn_is(self):
        self.late_result("later-all-clear", "later-finding", "longest-gap")

    def test_the_recorded_run_of_the_real_model_gives_the_later_turns_result_again(self):
        fixture = REPO / "tests/t3-workflows/fixtures/steward-late-result.json"
        self.assertEqual(run_harness("steward-recorded", STEWARD_RECORDED, extra=(str(fixture),))["cases"], 4)

    def test_the_status_decides_and_a_finding_is_one_message(self):
        self.late_result("status-not-words", "finding-without-words")

    def test_an_all_clear_that_says_what_got_better_tells_nobody(self):
        self.late_result("good-news")

    def test_a_read_with_no_result_by_the_limit_is_a_failed_turn_and_no_finding(self):
        self.late_result("nothing-submitted", "past-the-limit")

    def test_a_read_that_could_not_finish_is_incomplete_and_no_finding(self):
        self.late_result("could-not-finish")


    def test_a_finding_is_one_whole_message_with_no_question_and_a_lost_one_is_reported(self):
        run_harness("steward-finding", STEWARD_FINDING)

    def test_work_profile_excludes_workflows_seat_models_and_schedule_approvals(self):
        if not shutil.which("chezmoi"):
            self.skipTest("chezmoi not installed")
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "chezmoi.yaml"
            cfg.write_text("{}\n", encoding="utf-8")
            home = Path(td) / "home"
            home.mkdir()

            # The network-free copy of the source: chezmoi downloads every .chezmoiexternal archive when it reads the real one (see source_tree.py).
            def managed(profile):
                return subprocess.run(
                    ["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--destination", str(home),
                     "--override-data", json.dumps({"profile": profile}), "managed"],
                    capture_output=True, text=True, check=True, env=source_tree.chezmoi_env(home), timeout=120,
                ).stdout.splitlines()

            work = managed("axon-work-computer")
            leaked = [p for p in work if ".t3/workflows" in p or "schedule-approvals.yaml" in p or "agent-harness/seats" in p]
            self.assertEqual(leaked, [], f"leaked to work profile: {leaked}")

            personal = managed("personal")
            for name in EXPECTED_FILES:
                self.assertIn(f".t3/workflows/{name}", personal)
            self.assertIn(".config/agent-harness/schedule-approvals.yaml", personal)
            self.assertIn(".local/share/agent-harness/seats/load-seat-models.ts", personal)
            self.assertNotIn(".local/share/agent-harness/seats/seat_policy.py", personal)
            self.assertIn(".config/agent-harness/seat-models.json", personal)
            self.assertIn(".local/bin/seat-models", personal)

            # termux gets no workflows (tests/t3-hub checks the rest of .t3 there and leaves the workflows to this test)
            self.assertEqual([p for p in managed("termux") if p == ".t3/workflows" or p.startswith(".t3/workflows/")], [])


# The parked rule in the steward-board-grooming brief. One harness run builds both board briefs through runAsync, the real path, and prints them as the last line.
BOARD_BRIEFS = r"""
runScenario(async () => {
process.env.STEWARD_HOSTNAME = 'agent-host';
script.reply = () => 'HEALTHY';
const grooming = (await runAsync('steward-board-grooming', {})).calls[0].opts.brief;
const gaps = (await runAsync('steward-board-gaps', {})).calls[0].opts.brief;
console.log(JSON.stringify({ grooming, gaps }));
});
"""
RULE = "Before you list a GitHub issue, or a Plane item that mirrors one, read the issue's GitHub label names; if it is labelled parked, do not list it until the label is removed."
OLD = "Daily board hygiene on GitHub and Plane: stale PRs and issues, items with no owner or no next step, and drift between a PR and its issue."


def problems(grooming, gaps):
    found = []
    if RULE not in grooming:
        found.append("the grooming brief lacks the parked rule")
    if OLD not in grooming:
        found.append("the grooming brief lost the stale, no-owner, no-next-step and drift sentence")
    for name, brief in (("grooming", grooming), ("gaps", gaps)):
        if re.search(r"#\d+", brief):
            found.append(f"the {name} brief names an issue number")
    if "parked" in gaps:
        found.append("the gaps brief mentions parked")
    return found


class BoardGroomingParkedRule(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        data = run_harness("board-grooming-parked-rule", BOARD_BRIEFS)
        cls.grooming = data["grooming"]
        cls.gaps = data["gaps"]

    def test_real_brief_carries_the_rule(self):
        self.assertEqual(problems(self.grooming, self.gaps), [])

    def test_both_briefs_leave_out_only_the_open_items_of_archived_repositories(self):
        for name, brief in (("grooming", self.grooming), ("gaps", self.gaps)):
            sentences = re.split(r"(?<=\.) ", brief)

            def one_sentence_says(why, *parts):
                with self.subTest(brief=name, rule=why):
                    self.assertTrue([s for s in sentences if all(part in s for part in parts)], f"no sentence of the brief has all of {parts}")

            one_sentence_says("open items and their Plane copies are left out and not counted", "archived repository", "open issues", "open pull requests", "open Plane items that mirror them",
                              "do not list them, count them or ask about them")
            one_sentence_says("merged work stays in", "Merged pull requests", "still count", "from every repository, archived or not")
            # gh lists 30 repositories when no limit is given
            one_sentence_says("GitHub is asked on every run", "on every run", "`gh repo list OWNER --limit 1000 --json nameWithOwner,isArchived`")
            one_sentence_says("the filter is for open items only", "`--archived=false` only", "open items")
            one_sentence_says("kept scripts follow", "scripts you kept", "the same")


def tearDownModule():
    node_worker.close()


if __name__ == "__main__":
    unittest.main()
