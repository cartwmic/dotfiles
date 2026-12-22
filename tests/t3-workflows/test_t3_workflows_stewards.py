#!/usr/bin/env python3
"""Black-box and runtime-contract tests for native ~/.t3/workflows/: the stewards, the prechecks, the watchdog's read of the Plane sync log, the schedule approvals, the work profile and the seat models file.

The tests are one file of three (this one, test_t3_workflows_gate_and_watchdog.py, test_t3_workflows_stewards.py), split so the three run at the same time and each takes about
a third of the time. Each runs the workflows against the strict stand-in for the T3 runtime in harness_lib.py (its PRELUDE).

    python3 tests/t3-workflows/test_t3_workflows_stewards.py
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_tree  # noqa: E402
import node_worker  # noqa: E402
from harness_lib import full_seat, scratch_policy  # noqa: E402
from harness_lib import APPROVALS, OMARCHY_T3_RECURRING, OMARCHY_STEWARDS, EXPECTED_FILES, EXPECTED_K8S_CRONJOBS, EXPECTED_SCHEDULED, EXPECTED_STEWARDS, EXPECTED_SYSTEMD_TIMERS, EXPECTED_SYSTEM_TIMERS, EXPECTED_T3_REMINDERS, EXPECTED_T3_TASKS, EXPECTED_USER_TIMERS, LINK_RENEW, MODELS, REPO, SEAT_NAMES, WATCHDOG_PLANE_LOG_ONLY, run_harness, workflow_source  # noqa: E402


STEWARDS = r"""
runScenario(async () => {
const names = registered.map((w) => w.name).filter((n) => n.startsWith('steward-') || n === 'watchdog-hourly' || n === 'link-renew-daily').sort();
const threadsFile = process.env.STEWARD_THREADS_PATH;
const saved = () => (fs.existsSync(threadsFile) ? JSON.parse(fs.readFileSync(threadsFile, 'utf8')) : {});
const scoutModel = modelOf(seatModels.scout);

// first run: a new thread on the scout model; its id is saved
const first = await runAsync('steward-x-list', {});
same(first.calls.map((c) => c.name), ['run-steward'], 'first run agent calls');
const c1 = first.calls[0].opts;
same(c1.timeout, '30 minutes', 'the x-list scan turn gets 30 minutes (the scan takes about 12)');
same(c1.model, scoutModel, 'steward runs on the scout seat model from ~/.config/agent-harness/seat-models.json');
if (c1.thread !== undefined || !c1.project || c1.title !== 'steward-x-list') fail(`first run must start a new thread: ${JSON.stringify(c1)}`);
if (!c1.brief.startsWith(`Seat: Scout — ${seatModels.scout.label}\n`)) fail(`brief does not open with the scout seat line: ${c1.brief.slice(0, 80)}`);
const id1 = saved()['steward-x-list'];
if (!id1) fail(`first run did not save the thread id: ${JSON.stringify(saved())}`);
const savedRows = (key) => logRows().filter((r) => r.outcome === 'thread-saved' && r.threadKey === key);
same(savedRows('steward-x-list').map((r) => r.threadId), [id1], 'the first run logs one thread-saved row with the saved id');

// second run: continues that thread, with thread only
const second = (await runAsync('steward-x-list', {}));
const c2 = second.calls[0].opts;
same(Object.keys(c2).sort(), ['brief', 'thread', 'timeout'], 'second run options (thread only)');
same(c2.thread, { threadId: id1 }, 'second run continues the saved thread');
same(saved()['steward-x-list'], id1, 'the saved id is unchanged when the thread is continued');
same(savedRows('steward-x-list').length, 1, 'continuing a saved thread logs no thread-saved row');

// another steward has its own thread
const effRun = await runAsync('steward-token-efficiency', {});
const idBudget = saved()['steward-token-efficiency'];
if (!idBudget || idBudget === id1) fail(`each steward needs its own thread: ${JSON.stringify(saved())}`);
same(effRun.calls[0].opts.timeout, '30 minutes', 'steward-token-efficiency gets a 30-minute turn, not the 10-minute default');
same(saved()['steward-x-list'], id1, 'a second steward leaves the first one\'s thread alone');

// the saved thread is gone: start a new one, save its id, keep going
script.deadThreads.add(id1);
const recovered = (await runAsync('steward-x-list', {}));
same(recovered.calls.map((c) => c.name), ['run-steward', 'run-steward-new-thread'], 'recovery agent calls');
if (recovered.calls[1].opts.thread !== undefined || !recovered.calls[1].opts.project) fail(`recovery must start a new thread: ${JSON.stringify(recovered.calls[1].opts)}`);
const id2 = saved()['steward-x-list'];
if (!id2 || id2 === id1) fail(`recovery did not save the new thread id: ${JSON.stringify(saved())}`);
if (!['healthy', 'flagged'].includes(recovered.result.outcome)) fail(`recovery run outcome: ${JSON.stringify(recovered.result)}`);
if (!logRows().some((r) => r.workflow === 'steward-x-list' && r.outcome === 'thread-reuse-failed')) fail('lost thread not logged');
same(savedRows('steward-x-list').map((r) => r.threadId), [id1, id2], 'recovery logs one thread-saved row with the new id');
const after = (await runAsync('steward-x-list', {}));
same(after.calls[0].opts.thread, { threadId: id2 }, 'the run after recovery continues the new thread');

// a turn failure (e.g. 10-minute timeout) on a live thread keeps the saved threadId and never spawns a second thread
script.fails = (n) => (n === 'run-steward' ? 'turn timed out after 10 minutes' : null);
const timedOut = (await runAsync('steward-x-list', {}));
script.fails = () => null;
same(timedOut.calls.map((c) => c.name), ['run-steward'], 'timeout on live thread must not start a new thread');
if (timedOut.result.outcome !== 'failed') fail(`timeout outcome must be failed: ${JSON.stringify(timedOut.result)}`);
same(saved()['steward-x-list'], id2, 'timeout on live thread must keep the saved thread id');
const liveFail = logRows().filter((r) => r.workflow === 'steward-x-list' && r.outcome === 'turn-failed');
same(liveFail.map((r) => [r.threadKey, r.threadId]), [['steward-x-list', id2]], 'the turn-failed row names the key and the thread, so a stuck key can be told from a fixed one');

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
same(healed.calls[0].opts.timeout, '10 minutes', 'a steward with no timeout of its own keeps the 10-minute default');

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
const mixed = JSON.stringify({ 'steward-x-list': 'T-keep', 'steward-retro': 7, 'steward-board-grooming': null });
fs.writeFileSync(threadsFile, mixed);
const keptRun = await runAsync('steward-x-list', {});
same(keptRun.calls[0].opts.thread, { threadId: 'T-keep' }, 'the string-valued key survives and is continued');
same(saved(), { 'steward-x-list': 'T-keep' }, 'the clean file holds only the string-valued keys');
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

// a stored reply that is not HEALTHY/NONE is flagged
script.reply = () => 'pod x is in CrashLoopBackOff';
if ((await runAsync('steward-board-grooming', {})).result.outcome !== 'flagged') fail('a real finding was not flagged');
script.reply = () => 'HEALTHY';
if ((await runAsync('steward-board-grooming', {})).result.outcome !== 'healthy') fail('HEALTHY was flagged');
// the exact token rule, through a real run: a wrapped bare token is healthy; words after it are a report, logged as a HEALTHY-prefixed flag
script.reply = () => '**HEALTHY**';
same((await runAsync('steward-board-grooming', {})).result.outcome, 'healthy', 'a wrapped HEALTHY is healthy');
script.reply = () => 'HEALTHY but the PR queue is stuck';
same((await runAsync('steward-board-grooming', {})).result.outcome, 'flagged', 'HEALTHY followed by a report is flagged');
const prefixed = logRows().filter((r) => r.workflow === 'steward-board-grooming' && r.outcome === 'flagged').pop();
same(prefixed.healthyPrefix, true, 'the flagged row says the reply began with HEALTHY (the false-flag measure)');
script.reply = () => 'pod x is down';
await runAsync('steward-board-grooming', {});
same(logRows().filter((r) => r.workflow === 'steward-board-grooming' && r.outcome === 'flagged').pop().healthyPrefix, undefined, 'a real finding carries no healthyPrefix');
script.reply = () => 'NOT HEALTHY';
same((await runAsync('steward-board-grooming', {})).result.outcome, 'flagged', 'NOT HEALTHY is flagged');
script.reply = () => 'HEALTHY';

// the steward briefs: every steward that wakes a model says it is read-only and never tells the scout to run the retired coordinator or ledger commands
const WEEKDAY = { 'steward-x-list-audit': 0, 'steward-retro-token-audit': 1, 'steward-retro-intent-replay': 1 };
const origDay = Date.prototype.getDay;
for (const st of names.filter((n) => n.startsWith('steward-') && n !== 'steward-retro-mistakes-report' && n !== 'steward-obligations')) {   // steward-obligations is pinned to omarchy and has its own scenario
  Date.prototype.getDay = () => (st in WEEKDAY ? WEEKDAY[st] : 3);
  try {
    const r = await runAsync(st, {});
    if (r.calls.length === 0) fail(`${st} did not wake the model: ${JSON.stringify(r.result)}`);
    const brief = r.calls[0].opts.brief;
    // The two Monday retro stewards publish exactly one shartifacts page (legacy retro lead parity); every other steward is read-only.
    if (st === 'steward-retro-token-audit' || st === 'steward-retro-intent-replay') {
      if (!/shartifacts/.test(brief)) fail(`${st} must post its page on shartifacts: ${brief}`);
      if (/publish nothing/i.test(brief)) fail(`${st} must not say "Publish nothing": ${brief}`);
      if (!/Edit no repo or file, open no PR/.test(brief)) fail(`${st} must still forbid repo edits and PRs: ${brief}`);
    } else if (!/read-only/i.test(brief) && !/change nothing/i.test(brief)) fail(`${st} brief must say it is read-only: ${brief}`);
    // The scout loads no X tool or browser: the brief must name the x-list tool and keep the blocking commands out of reach.
    if (st === 'steward-x-list' && !(/x-chrome ensure/.test(brief) && /main\.ts scan/.test(brief) && /\$\(date \+%F\)/.test(brief) && /never run `pass`, `phrase-block`, `phrase-decline`, `enable-blocking` or `import-session`/.test(brief) && /tail --pid/.test(brief) && /must not end/.test(brief) && /bare word NONE/.test(brief))) fail(`${st} must tell the scout to run x-chrome ensure and the read-only scan, and forbid pass and phrase-block, and wait with tail --pid, and say it must not end the turn, and reply with the bare word NONE: ${brief}`);
    if (st === 'steward-x-list-audit' && !(/x-chrome ensure/.test(brief) && /main\.ts audit-read/.test(brief) && /never run `pass`, `phrase-block`, `phrase-decline`, `enable-blocking` or `import-session`/.test(brief) && /tail --pid/.test(brief) && /must not end/.test(brief) && /bare word HEALTHY/.test(brief))) fail(`${st} must tell the scout to run x-chrome ensure and audit-read, and wait with tail --pid, and say it must not end the turn, and reply with the bare word HEALTHY: ${brief}`);
    if (st === 'steward-token-efficiency' && !(/never run `session-cost --refresh`/.test(brief) && /tail --pid/.test(brief) && /must not end/.test(brief))) fail(`${st} must forbid session-cost --refresh, wait with tail --pid, and say it must not end the turn: ${brief}`);
    if (st === 'steward-x-list-audit' && r.calls[0].opts.timeout !== '30 minutes') fail(`${st} needs a 30-minute turn for 40 profile reads: ${r.calls[0].opts.timeout}`);
    if (st === 'steward-retro-token-audit' && !/Do not run the audit-1116 scripts in ~\/\.local\/share\/steward-checks\/audit-1116\//.test(brief)) fail(`${st} must name the audit scripts it does not run: ${brief}`);
    if (st === 'steward-retro-token-audit' && /coordinator-workspace/.test(brief)) fail(`${st} must not name the coordinator workspace: ${brief}`);
    if (st === 'steward-retro-token-audit' && !/\("before"\)/.test(brief)) fail(`${st} must say what "before" is: ${brief}`);
    if (st === 'steward-token-efficiency' && !(brief.includes('`session-cost --db ~/omarchy-state/token-efficiency/usage.sqlite`') && brief.includes('~/omarchy-state/token-efficiency/log.jsonl'))) fail(`${st} must read the desktop's usage data and token log: ${brief}`);
    if (st === 'steward-retro' && !/~\/omarchy-state\/agent-ops\/\*\.jsonl/.test(brief)) fail(`${st} must read the desktop's operations logs: ${brief}`);
    if (st === 'steward-retro-intent-replay' && !(/Do not run `review-intent` yourself/.test(brief) && /fresh Opus reviewer/.test(brief) && /merged head/.test(brief))) fail(`${st} must run a fresh Opus reviewer on the merged head, against the block it is given: ${brief}`);
    // the report line: the steward's own name, stage run-steward and its seat word (never the model label)
    const rep = brief.match(/agent-report '([^']*)' 'run-steward' (\w+) "one line"/);
    if (!rep || rep[1] !== st || rep[2] !== (brief.startsWith('Seat: Lead') ? 'lead' : 'scout') || !/do not stop or ask/.test(brief)) fail(`${st} brief must carry the agent-report line with its name and seat: ${brief}`);
    if (/run (the )?`?(coordinator|ledger)\b/i.test(brief) || /`?ledger (open|decide|publish-plan|owe|workstream)\b|coordinator board/i.test(brief)) fail(`${st} brief tells the scout to run a retired command: ${brief}`);
  } finally {
    Date.prototype.getDay = origDay;
  }
}
// the Monday retro: deterministically exercise both Monday (getDay=1) and non-Monday (getDay=2)
const origGetDay = Date.prototype.getDay;
try {
  Date.prototype.getDay = () => 1;
  const monBrief = (await runAsync('steward-retro', {})).calls[0].opts.brief;
  if (!/weekly retro/i.test(monBrief)) fail(`steward-retro must include weekly retro on Mondays: ${monBrief}`);
  Date.prototype.getDay = () => 2;
  const tueBrief = (await runAsync('steward-retro', {})).calls[0].opts.brief;
  if (/weekly retro/i.test(tueBrief)) fail(`steward-retro must omit weekly retro on non-Mondays: ${tueBrief}`);
} finally {
  Date.prototype.getDay = origGetDay;
}

// no usable seat file: this steward ends with its own outcome and starts no agent; watchdog-hourly is not touched
process.env.SEAT_MODELS_PATH = '/nonexistent/models.json';
const noSeats = await runAsync('steward-token-efficiency', {});
if (noSeats.result.outcome !== 'config-failed' || noSeats.calls.length !== 0) fail(`no seat file: ${JSON.stringify(noSeats)}`);
const wd = await runAsync('watchdog-hourly', {});
if (!['healthy', 'skipped-disabled', 'info-logged'].includes(wd.result.outcome) && !String(wd.result.outcome).startsWith('alerted')) fail(`watchdog broke without a seat file: ${JSON.stringify(wd.result)}`);
process.env.SEAT_MODELS_PATH = modelsPath;

// a steward switched off in schedule-approvals.yaml starts nothing
const off = approvalsRaw => approvalsRaw.replace(/(  steward-x-list:\n[\s\S]*?enabled:\s*)true/, '$1false');
fs.writeFileSync(path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'), off(fs.readFileSync(runtimeApprovalsPath, 'utf8')));
const disabled = (await runAsync('steward-x-list', {}));
if (disabled.result.outcome !== 'skipped-disabled' || disabled.calls.length !== 0) fail(`a disabled steward ran: ${JSON.stringify(disabled)}`);

// STEWARD_HOSTNAME decides where an entry with hosts: runs. The shipped approvals pin the stewards to agent-host: another host starts nothing and says which host it was in the log.
const cfgApprovals = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
fs.copyFileSync(runtimeApprovalsPath, cfgApprovals);
process.env.STEWARD_HOSTNAME = 'omarchy';
for (const st of ['steward-x-list', 'steward-token-burn-rate', 'steward-retro', 'steward-board-grooming', 'link-renew-daily']) {
  const elsewhere = await runAsync(st, {});
  if (elsewhere.result.outcome !== 'skipped-disabled' || elsewhere.calls.length !== 0) fail(`${st} ran on a host that is not listed: ${JSON.stringify(elsewhere)}`);
}
const skipRow = logRows().filter((r) => r.workflow === 'steward-x-list' && r.outcome === 'skipped-disabled').pop();
if (!skipRow || !skipRow.detail.includes('omarchy')) fail(`the skip does not say which host it was: ${JSON.stringify(skipRow)}`);
process.env.STEWARD_HOSTNAME = 'agent-host';
const listed = await runAsync('steward-x-list', {});
if (listed.result.outcome === 'skipped-disabled' || listed.calls.length === 0) fail(`a steward did not run on its listed host: ${JSON.stringify(listed)}`);
// moving the pin moves the steward
const pinTo = (name, list) => fs.writeFileSync(cfgApprovals, fs.readFileSync(runtimeApprovalsPath, 'utf8').replace(new RegExp(`(  ${name}:\\n[\\s\\S]*?)    hosts: \\[[^\\]]*\\]\\n`), `$1    hosts: [${list}]\n`));
pinTo('steward-x-list', 'omarchy');
process.env.STEWARD_HOSTNAME = 'omarchy';
if ((await runAsync('steward-x-list', {})).result.outcome === 'skipped-disabled') fail('a steward pinned to omarchy did not run there');
process.env.STEWARD_HOSTNAME = 'agent-host';
if ((await runAsync('steward-x-list', {})).result.outcome !== 'skipped-disabled') fail('a steward pinned to omarchy ran on agent-host');
// an entry without hosts: runs on any host
fs.writeFileSync(cfgApprovals, fs.readFileSync(runtimeApprovalsPath, 'utf8').replace(/^    hosts: \[[^\]]*\]\n/gm, ''));
process.env.STEWARD_HOSTNAME = 'some-other-host';
if ((await runAsync('steward-x-list', {})).result.outcome === 'skipped-disabled') fail('an entry without hosts: was skipped');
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
const report = (rows, { check = 'prev_cost_usd: 1.5', notRead = [] } = {}) => stewardsMod.findingsMessage(rows, check, notRead, 'LEDGER');
const head = (counts, cost = '$1.50', notRead = 0) => `Findings: ${counts}. List price for everything on this machine during the previous run, an upper bound: ${cost}. Not read: ${notRead}. Every open finding: LEDGER`;
const block = (id, verdict = 'DROPPED', reason = 'new') => `\n\n${id} ${reason}, ${verdict} since 2030-01-03: target ${id}\nasked: words ${id}\nfound: found ${id}`;

same(report([row('A'), row('G', { verdict: 'PARTIAL' }), row('H')]), `${head('3 (3 new; 2 DROPPED, 1 PARTIAL)')}${block('A')}${block('G', 'PARTIAL')}${block('H')}`, 'every row, counted by verdict');
// why each one is sent, counted and on its row
const why = { A: ['changed', 'changed'], B: ['resend-3', 're-sent'], C: ['new', 'new'], D: ['resend-7', 're-sent'], E: ['redeliver', 'redelivered'], F: ['later-word', 'later-word'], G: ['', 'reason not known'], H: [undefined, 'reason not known'] };
same(report(Object.entries(why).map(([id, [reason]]) => row(id, { reason }))),
  `${head('8 (1 changed, 2 re-sent, 1 new, 1 redelivered, 1 later-word, 2 reason not known; 8 DROPPED)')}${Object.entries(why).map(([id, [, words]]) => block(id, 'DROPPED', words)).join('')}`, 'the reason of every row');
// the reasons are read by column name, and a file that is not that table gives none
for (const [text, want] of [['id\treason\tthread\nA\tnew\tt\nB\tresend-3\tt', { A: 'new', B: 'resend-3' }], ['reason\tid\nnew\tA', { A: 'new' }], ['id\treason\nA', { A: '' }], ['id\twhy\nA\tnew', {}], ['name\treason\nA\tnew', {}], ['', {}]])
  same(Object.fromEntries(stewardsMod.sendReasons(text)), want, `reasons in ${JSON.stringify(text)}`);
same(report([]), 'HEALTHY', 'nothing to send is the all-clear');
// the cost of the previous run, and the pages not read
for (const [check, cost] of [['prev_cost_usd: 40', '$40.00'], ['prev_cost_usd: 40.01', '$40.01, over $40'], ['window: [a, b)', 'not known']]) same(report([row('A')], { check }), `${head('1 (1 new; 1 DROPPED)', cost)}${block('A')}`, `cost from ${check}`);
same(stewardsMod.findingsMessage([row('A')], 'prev_cost_usd: 1.5', undefined, 'LEDGER'), `${head('1 (1 new; 1 DROPPED)', '$1.50', 'not known')}${block('A')}`, 'what was not read is not known: never 0');
same(report([row('A')], { notRead: ['one page', 'two page'] }), `${head('1 (1 new; 1 DROPPED)', '$1.50', 2)}${block('A')}\n\nNot read:\none page\ntwo page`, 'the pages not read are counted and listed');
console.log(JSON.stringify({ ok: true }));
});
"""


# steward-obligations (the daily dropped-asks audit): pinned to omarchy, a model-free check from the skill's standing.py, findings to the Coordinator thread as one message and no card.
OBLIGATIONS = r"""
runScenario(async () => {
process.env.STEWARD_HOSTNAME = 'omarchy';
const NAME = 'steward-obligations';
const HEADER = 'steward-obligations: unvouched leads, check live state before acting.';
const rowsOf = (name) => logRows().filter((r) => r.workflow === name && r.stage !== 'ask-owner');
const outcomes = () => rowsOf(NAME).map((r) => r.outcome);
const clearAll = () => { fs.rmSync(path.join(tmpState, 'agent-ops', 'workflows.jsonl'), { force: true }); fs.rmSync(t3SendLog, { force: true }); fs.rmSync(standingLog, { force: true }); fs.rmSync(settleLog, { force: true }); asks.length = 0; setSendMode('ok'); setStandingAck('ok'); setReport([]); setSettle('ok'); };
const woke = { wake: true, out: '/tmp/OUT-SENTINEL', text: 'OUT: /tmp/OUT-SENTINEL\nwindow: [a, b)\nprev_cost_usd: 1.5', counts: {} };
const savedThread = () => JSON.parse(fs.readFileSync(process.env.STEWARD_THREADS_PATH, 'utf8'))[NAME];
const ackCalls = () => standingCalls().filter((c) => c.startsWith('ack '));
script.answer = () => 'ack';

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
if (!c.brief.startsWith(`Seat: Lead — ${seatModels.lead.label}\n`)) fail(`brief must open with the lead seat line: ${c.brief.slice(0, 80)}`);
if (!c.brief.includes('OUT: /tmp/OUT-SENTINEL')) fail('the check text (it names the run folder) must reach the brief');
if (c.brief.includes('--model')) fail('the brief must not contain --model');
if (!c.brief.includes(`agent-report '${NAME}' 'run-steward' lead "one line"`)) fail(`a lead steward brief carries the report line with the lead seat word: ${c.brief}`);
if (/\bvouch\b/i.test(c.brief.replace(/Do not vouch or publish a report\./, ''))) fail('the audit goes out unvouched: no vouch step in the brief');
same([r.result.outcome, sends().length, asks.length, ackCalls().length], ['healthy', 0, 0, 0], 'a settled run with nothing to send: no message, no card, no ack');

// findings: ONE plain message to the Coordinator thread, and no card
clearAll();
setStanding(woke);
const ROW = { id: 'F20300103-1', first_seen: '2030-01-03', target: 'the nightly export job', words: 'move the export first', verdict: 'DROPPED', evidence: 'no such job', reason: 'new' };
const ONE = 'F20300103-1 new, DROPPED since 2030-01-03: the nightly export job\nasked: move the export first\nfound: no such job';
const NOISE = 'I could not read the ledger.';
setReport([ROW]);
script.reply = () => NOISE;
r = await runAsync(NAME, {});
same(r.result.outcome, 'flagged', 'a finding is flagged');
same(sends().length, 1, 'exactly one message');
same(sends()[0].args, ['thread', 'send', 'coord-thread', '-'], 'sent to the Coordinator thread');
const ledgerFile = path.join(path.dirname(settleLog), 'standing', 'open.tsv');
// the message as sent, without the mark the shared sender puts on every notice
const sentText = () => sends()[0].stdin.replace(/\n\n\[wd-coordinator-reply-[a-z0-9-]+\]$/, '');
same(sentText(), `${HEADER}\n\nFindings: 1 (1 new; 1 DROPPED). List price for everything on this machine during the previous run, an upper bound: $1.50. Not read: 0. Every open finding: ${ledgerFile}\n\n${ONE}`, 'the message is exactly the header and the settled rows, never the reply');
same(asks.length, 0, 'no card is opened');
for (const want of ['flagged', 'delivered']) if (!outcomes().includes(want)) fail(`missing ${want} row: ${JSON.stringify(outcomes())}`);
same(ackCalls(), [`ack --run-id ${rowsOf(NAME)[0].run_id}`], 'the ack runs once with the run id');

// the brief tells the steward to wait for its helpers: a progress note is not a finding
clearAll();
setStanding(woke);
script.reply = () => 'HEALTHY';
r = await runAsync(NAME, {});
for (const re of [/do not end your turn/i, /every helper has returned/, /never reply with a progress note/]) if (!re.test(r.calls[0].opts.brief)) fail(`the brief must say ${re}: ${r.calls[0].opts.brief}`);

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
// no first reply counts as an all-clear: an audit that says HEALTHY, or says nothing, and never settles is incomplete; settled, the saved rows are what counts
for (const first of ['HEALTHY', '']) {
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
// several rows: each one is in the message, with the verdicts counted, a costly previous run named and what was not read. The rows that are not due are left out. The real ack then clears exactly the rows that were sent.
clearAll();
setStanding({ ...woke, text: woke.text.replace('1.5', '72') });
setReport([ROW, { ...ROW, id: 'F20300103-2', first_seen: '2029-12-31', verdict: 'PARTIAL', target: 'the import job', reason: 'resend-3' }, ...NOT_DUE],
  { files: { 'runs/RUNID/NOT-READ.txt': 'one page: no access\n' } });
script.reply = () => 'SETTLED';
r = await runAsync(NAME, {});
same([r.result.outcome, sends().length, ackCalls().length], ['flagged', 1, 1], 'two findings, one message');
same(sentText(), `${HEADER}\n\nFindings: 2 (1 new, 1 re-sent; 1 DROPPED, 1 PARTIAL). List price for everything on this machine during the previous run, an upper bound: $72.00, over $40. Not read: 1. Every open finding: ${ledgerFile}\n\n${ONE}\n\nF20300103-2 re-sent, PARTIAL since 2029-12-31: the import job\nasked: move the export first\nfound: no such job\n\nNot read:\none page: no access`, 'exactly the rows waiting for this run');
const waiting = () => { const [, columns, ...rows] = fs.readFileSync(ledgerFile, 'utf8').trim().split('\n').map((l) => l.split('\t')); return rows.filter((l) => l[columns.indexOf('pending')]).map((l) => l[columns.indexOf('id')]); };
same(waiting(), ['OTHER', 'LONGER', 'LONGER-AT-THE-START', 'SHORTER'], 'the ack cleared the rows that were sent and no other');
// the run's list of reasons and its list of what was not read are both gone: the finding is still sent, and says that neither is known
clearAll();
setStanding(woke);
setReport([{ ...ROW, reason: '' }], { files: { 'runs/RUNID/NOT-READ.txt': null } });
r = await runAsync(NAME, {});
same([r.result.outcome, sends().length, ackCalls().length], ['flagged', 1, 1], 'a finding without a reason is sent');
if (!sentText().includes('Findings: 1 (1 reason not known; 1 DROPPED)') || !sentText().includes(' Not read: not known. ') || !sentText().endsWith(ONE.replace(' new,', ' reason not known,'))) fail(`the message says what is not known: ${sentText()}`);
// the whole path with the real script: the turn runs the real settle on the list an earlier run left, the run sends what that settle marked, and the real ack clears it
{
  clearAll();
  setStanding(woke);
  setSettle('none');
  const finding = (id, more = {}) => ({ source: 'a-thread', ref: 'L1', time: 'no time', type: 'ask', kind: 'explicit', words: `words ${id}`, target: `target ${id}`, check: 'read it', id, first_seen: '2030-01-02', resends: '0', pending: '', verdict: 'DROPPED', evidence: 'an earlier probe', ...more });
  const before = [finding('CHANGED', { verdict: 'PARTIAL' }), finding('OLD', { first_seen: '2029-12-31' }), finding('UNCONFIRMED', { pending: '1' }), finding('SENT-YESTERDAY'), finding('DONE-NOW')];
  setReport(before, { damage: [['run_id=RUNID', 'run_id=1'], ['window_end=2030-01-02', 'window_end=2030-01-01']] });
  const table = (file, columns, rows) => fs.writeFileSync(file, [columns, ...rows.map((x) => columns.map((k) => x[k]))].map((cells) => cells.join('\t') + '\n').join(''));
  script.reply = () => {
    const out = path.join(path.dirname(ledgerFile), 'runs', String(runIdOfRun()));
    fs.writeFileSync(path.join(out, 'standing-window.json'), JSON.stringify({ start: '2030-01-01T00:00:00.000Z', end: '2030-01-02T00:00:00.000Z', run_id: String(runIdOfRun()) }));
    const register = [...before, finding('O1')];
    table(path.join(out, 'OBLIGATIONS.tsv'), ['id', 'source', 'ref', 'time', 'type', 'kind', 'words', 'target', 'check'], register);
    table(path.join(out, 'VERDICTS.tsv'), ['id', 'verdict', 'probe', 'probed_at', 'evidence'], register.map(({ id }) => ({ id, verdict: id === 'DONE-NOW' ? 'DONE' : 'DROPPED', probe: 'a live read', probed_at: '2030-01-03T00:00:00Z', evidence: `found ${id}` })));
    execFileSync('python3', ['-I', '-B', path.join(realStanding, 'standing.py'), 'settle', '--out', out, '--now', '2030-01-03T00:00:00Z'], { stdio: 'pipe' });
    return 'SETTLED';
  };
  r = await runAsync(NAME, {});
  same([r.result.outcome, sends().length, ackCalls().length], ['flagged', 1, 1], 'a run settled by the real script');
  const said = (id, words, since, from = id) => `\n\n${id} ${words}, DROPPED since ${since}: target ${from}\nasked: words ${from}\nfound: found ${from}`;
  same(sentText(), `${HEADER}\n\nFindings: 4 (1 changed, 1 re-sent, 1 redelivered, 1 new; 4 DROPPED). List price for everything on this machine during the previous run, an upper bound: $1.50. Not read: 0. Every open finding: ${ledgerFile}`
    + said('CHANGED', 'changed', '2030-01-03') + said('OLD', 're-sent', '2029-12-31') + said('UNCONFIRMED', 'redelivered', '2030-01-02') + said('F20300103-1', 'new', '2030-01-03', 'O1'), 'what the real settle marked, each with its reason');
  same(waiting(), [], 'the real ack cleared what the real settle marked');
  script.reply = () => 'SETTLED';
}
// a message over the sender's 8,000 characters: the start is sent, with the total, and names a file that holds the exact whole. The rows alone are over the 8 MB at which the output of other commands is cut off
clearAll();
setStanding(woke);
const many = Array.from({ length: 60_000 }, (_, i) => ({ ...ROW, id: `F20300103-${i + 1}` }));
if (JSON.stringify(many).length <= 8 * 1024 * 1024) fail('the list must be over 8 MB');
setReport(many);
r = await runAsync(NAME, {});
same([r.result.outcome, sends().length, ackCalls().length], ['flagged', 1, 1], 'a long report is one message');
const whole = `${HEADER}\n\nFindings: 60000 (60000 new; 60000 DROPPED). List price for everything on this machine during the previous run, an upper bound: $1.50. Not read: 0. Every open finding: ${ledgerFile}\n\n${many.map((x) => ONE.replace('F20300103-1', x.id)).join('\n\n')}`;
const [, start, length, savedAs] = /^([\s\S]*)\n\[cut: (\d+) characters; full text at (.+)\]$/.exec(sentText()) ?? [];
same([sentText().split('\n')[2], Number(length)], [whole.split('\n')[2], whole.length], 'the total line is whole, and the cut line gives the full length');
if (!start || !whole.startsWith(start)) fail(`the start of the exact text is sent, then the cut line: ${sentText().slice(-300)}`);
same(fs.readFileSync(savedAs, 'utf8'), whole, 'the named file holds the exact whole text');
same(waiting(), [], 'the ack cleared every row of the long list');
// the same message when that file cannot be saved: it says so and names no file, and no finding is marked delivered
{
  clearAll();
  setStanding(woke);
  setReport(many.slice(0, 200));  // enough to be cut
  const notices = path.dirname(savedAs);
  fs.rmSync(notices, { recursive: true });
  fs.writeFileSync(notices, 'a file where the folder should be');
  try { r = await runAsync(NAME, {}); } finally { fs.rmSync(notices); }
  same([r.result.outcome, sends().length, ackCalls().length], ['flagged', 1, 0], 'the full text is lost: sent, not acked');
  if (!/\n\[cut: \d+ characters; the full text could not be saved\]$/.test(sentText())) fail(`the cut line says the text is lost: ${sentText().slice(-200)}`);
  const row = rowsOf(NAME).find((x) => x.outcome === 'ack-failed');
  if (!row || row.run_id !== runIdOfRun() || !/could not be saved/.test(row.detail)) fail(`the log says why nothing was marked: ${JSON.stringify(row)}`);
}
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
  for (const k of Object.keys(journal)) if (!['check-approval', 'run-precheck', 'load-steward-thread', 'save-steward-thread', 'settle-deadline'].includes(k)) delete journal[k];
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
{
  clearAll();
  setStanding(woke);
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
if (!outcomes().includes('deliver-failed') || outcomes().some((o) => o === 'notify-failed' || o === 'run-end-notified')) fail(`deliver-failed must not trigger a second notice: ${JSON.stringify(outcomes())}`);
// no Coordinator thread id: nothing is attempted
clearAll();
setStanding(woke);
setReport([ROW]);
delete process.env.AGENT_COORDINATOR_THREAD_ID;
r = await runAsync(NAME, {});
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
same([r.result.outcome, sends().length, ackCalls().length], ['deliver-failed', 0, 0], 'no Coordinator thread id');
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

// the option changes nothing else: a steward without `deliver` still tells the owner through askOwner (a card)
clearAll();
process.env.STEWARD_HOSTNAME = 'agent-host';
script.reply = () => 'pod x is down';
r = await runAsync('steward-board-grooming', {});
same(r.result.outcome, 'flagged', 'a steward without deliver');
if (asks.length !== 1) fail(`a steward without deliver opens its card: ${JSON.stringify(asks)}`);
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
if (r.calls[0].opts.brief.includes('Check output')) fail('no check output expected when the reading failed');
const effRows = outcomesOf('steward-token-efficiency');
if (!effRows.includes('precheck-unavailable')) fail(`unavailable reading not logged: ${JSON.stringify(effRows)}`);
if (effRows.some((o) => o.endsWith('-failed'))) fail('an unavailable optional reading must not look like a failed run to the watchdog');

// 4. steward-retro-mistakes-report: Mondays only; it runs the report and logs the page URL; it never wakes a model
clearLog();
day(2);
r = await runAsync('steward-retro-mistakes-report', {});
same([r.result.outcome, r.calls.length], ['skipped-weekday', 0], 'mistakes report on a Tuesday');
if (!outcomesOf('steward-retro-mistakes-report').includes('skipped-weekday')) fail('the weekday skip must be logged (the missed-wake rule reads it)');
day(1);
r = await runAsync('steward-retro-mistakes-report', {});
same([r.result.outcome, r.calls.length], ['precheck-quiet', 0], 'mistakes report on a Monday');
if (!rowsOf('steward-retro-mistakes-report').some((x) => x.outcome === 'precheck-quiet' && x.detail === 'https://shartifacts.example/a/mistakes-1')) fail(`the page URL must be logged: ${JSON.stringify(rowsOf('steward-retro-mistakes-report'))}`);
for (const [mode, what] of [['nourl', 'prints no page URL'], ['fail', 'exits non-zero']]) {
  setMistakes(mode);
  clearLog();
  r = await runAsync('steward-retro-mistakes-report', {});
  same([r.result.outcome, r.calls.length], ['precheck-failed', 0], `mistakes report ${what}`);
  if (!outcomesOf('steward-retro-mistakes-report').includes('precheck-failed')) fail(`mistakes report ${what}: not logged`);
}
setMistakes('url');
const realBin = process.env.STEWARD_MISTAKES_REPORT_BIN;
process.env.STEWARD_MISTAKES_REPORT_BIN = '/nonexistent/mistakes-report';
clearLog();
r = await runAsync('steward-retro-mistakes-report', {});
same(r.result.outcome, 'precheck-failed', 'mistakes-report not installed');
process.env.STEWARD_MISTAKES_REPORT_BIN = realBin;
Date.prototype.getDay = realGetDay;

// 5. weekday-gated and interval-gated stewards
for (const [name, weekday] of [['steward-x-list-audit', 0], ['steward-retro-token-audit', 1], ['steward-retro-intent-replay', 1]]) {
  clearLog();
  day((weekday + 3) % 7);
  r = await runAsync(name, {});
  same([r.result.outcome, r.calls.length], ['skipped-weekday', 0], `${name} on the wrong day`);
  day(weekday);
  r = await runAsync(name, {});
  same(r.calls.length, 1, `${name} on its day`);
  Date.prototype.getDay = realGetDay;
}
// board-gaps: every third day, counted from the last COMPLETED run
clearLog();
r = await runAsync('steward-board-gaps', {});
same(r.calls.length, 1, 'board-gaps with no earlier run');
r = await runAsync('steward-board-gaps', {});
same([r.result.outcome, r.calls.length], ['skipped-interval', 0], 'board-gaps right after a completed run');
writeRows([{ utc: ago(3 * 86_400_000), workflow: 'steward-board-gaps', action: 'scheduled-run', outcome: 'healthy' }]);
same((await runAsync('steward-board-gaps', {})).calls.length, 1, 'board-gaps 3 days after its last run (a drifting trigger must not slip to day four)');
writeRows([{ utc: ago(2 * 86_400_000), workflow: 'steward-board-gaps', action: 'scheduled-run', outcome: 'healthy' }]);
same((await runAsync('steward-board-gaps', {})).result.outcome, 'skipped-interval', 'board-gaps 2 days after its last run');
// a failed or skipped run does not reset the window
writeRows([{ utc: ago(86_400_000), workflow: 'steward-board-gaps', action: 'scheduled-run', outcome: 'turn-failed' }, { utc: ago(80_000_000), workflow: 'steward-board-gaps', action: 'scheduled-run', outcome: 'skipped-interval' }, { utc: ago(70_000_000), workflow: 'steward-board-gaps', action: 'scheduled-run', outcome: 'precheck-failed' }]);
same((await runAsync('steward-board-gaps', {})).calls.length, 1, 'board-gaps after only failed or skipped runs');
// a flagged run is a completed run
writeRows([{ utc: ago(86_400_000), workflow: 'steward-board-gaps', action: 'scheduled-run', outcome: 'flagged' }]);
same((await runAsync('steward-board-gaps', {})).result.outcome, 'skipped-interval', 'board-gaps after a flagged run');

// 6. thread families: stewards that share a family share one thread (never two turns at once, history kept); the rest have their own
clearLog();
fs.rmSync(threadsFile, { force: true });
setCheck(BURN, { wake: true, text: 'BURN-TEXT-SENTINEL', result: {} });
day(1);
await runAsync('steward-retro', {});
await runAsync('steward-retro-token-audit', {});
await runAsync('steward-retro-intent-replay', {});
Date.prototype.getDay = realGetDay;
const t = saved();
same(Object.keys(t).sort(), ['steward-retro', 'steward-retro-lead'], 'daily retro (Scout) and Monday retro (Lead) keep separate threads by seat');
day(1);
const second = await runAsync('steward-retro-token-audit', {});
Date.prototype.getDay = realGetDay;
same(Object.keys(second.calls[0].opts).sort(), ['brief', 'thread', 'timeout'], 'a family member continues the shared thread');
await runAsync('steward-x-list', {});
await runAsync('steward-x-list-audit', {}); // Sunday-gated: skipped today unless Sunday
await runAsync('steward-board-grooming', {});
await runAsync('steward-token-burn-rate', {});
await runAsync('steward-token-efficiency', {});
const keys = Object.keys(saved()).sort();
same(keys, ['steward-board-grooming', 'steward-retro', 'steward-retro-lead', 'steward-token-burn-rate', 'steward-token-efficiency', 'steward-x-list'].sort(), 'one thread per family/seat, one per standalone steward');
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


STEWARD_FLAG = r"""
runScenario(async () => {
const rowsOf = (wf) => logRows().filter((r) => r.workflow === wf && r.stage !== 'ask-owner').map((r) => r.outcome); // the wrapper's notice rows are asserted on their own
script.reply = () => 'the list is unreachable since 03:00';

// nobody answers the flag: the run logs `flagged` BEFORE it asks, waits at most 4 hours, then logs `flag-timeout` and finishes (no hang, no pause)
let seenAtAsk = null;
script.timeoutAsks.add('steward-flag');
script.beforeAsk = (n) => { seenAtAsk = rowsOf('steward-x-list'); };
const timedOut = (await runAsync('steward-x-list', {}));
same(timedOut.result.outcome, 'flag-timeout', 'an unanswered flag finishes the run');
same(asks.map((a) => a.name), ['steward-flag'], 'one flag question');
same(asks[0].opts.timeout, '4 hours', 'the flag question must time out');
same(seenAtAsk, ['thread-saved', 'flagged'], 'the thread is saved, then the flagged row is written, both before the question is asked');
same(rowsOf('steward-x-list'), ['thread-saved', 'flagged', 'flag-timeout'], 'log rows of a timed-out flag');
if (!timedOut.result.summary.includes('unreachable')) fail(`the summary keeps the finding: ${JSON.stringify(timedOut.result)}`);

// answered: the outcome stays `flagged` and the answer is logged
script.timeoutAsks.clear();
script.beforeAsk = null;
asks.length = 0;
script.answer = () => ({ choice: 'investigate', reason: 'look at it today' });
const answered = (await runAsync('steward-x-list', {}));
same(answered.result.outcome, 'flagged', 'an answered flag');
same(rowsOf('steward-x-list').slice(3), ['flagged', 'flag-answered:investigate'], 'log rows of an answered flag (the thread was saved on the first run; this run continues it and saves nothing)');

// healthy: no question at all
asks.length = 0;
script.reply = () => 'HEALTHY';
same((await runAsync('steward-x-list', {})).result.outcome, 'healthy', 'a healthy run');
same(asks.length, 0, 'a healthy run asks nothing');

// the Coordinator thread is told first: the notice for the card went out before the card, with the steward's name, once per ask
script.reply = () => 'the list is unreachable since 03:00';
script.answer = () => 'ack';
asks.length = 0;
const sentBefore = sends().length;
script.beforeAsk = () => { script.noticesAtAsk = sends().slice(sentBefore).length; };
await runAsync('steward-x-list', {});
script.beforeAsk = null;
same(script.noticesAtAsk, 1, 'one notice was already sent when the card opened');
const askNotice = sends().slice(sentBefore)[0];
if (!askNotice.stdin.includes('steward-x-list') || !askNotice.stdin.includes('"steward-flag"')) fail(`the ask notice: ${askNotice.stdin}`);
same(askNotice.args, ['thread', 'send', 'coord-thread', '-'], 'the notice goes to the Coordinator thread, message on stdin');

// a routine end sends nothing; a failed end is told once
script.reply = () => 'HEALTHY';
const quietBefore = sends().length;
await runAsync('steward-x-list', {});
same(sends().length, quietBefore, 'a healthy run notifies nobody');
script.reply = () => 'the list is unreachable since 03:00';
script.fails = (name) => (name === 'run-steward' || name === 'run-steward-new-thread' ? 'the agent turn timed out' : null);
const failBefore = sends().length;
const failed = await runAsync('steward-x-list', {});
script.fails = () => null;
same(failed.result.outcome, 'failed', 'a failed turn ends failed');
const failedNotices = sends().slice(failBefore).filter((x) => x.stdin.includes('ended: failed'));
same(failedNotices.length, 1, 'a failed steward is told to the Coordinator thread once');
// no thread id: the card still opens, marked NOT NOTIFIED, and nothing is sent
const savedThread = process.env.AGENT_COORDINATOR_THREAD_ID;
delete process.env.AGENT_COORDINATOR_THREAD_ID;
asks.length = 0;
const noThreadBefore = sends().length;
await runAsync('steward-x-list', {});
process.env.AGENT_COORDINATOR_THREAD_ID = savedThread;
same(sends().length, noThreadBefore, 'nothing is sent with no thread id');
if (!asks[0].opts.title.startsWith('NOT NOTIFIED')) fail(`the card must say it was not notified: ${asks[0].opts.title}`);
console.log(JSON.stringify({ ok: true }));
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
    same(Object.keys(run2.calls[0].opts).sort(), ['brief', 'thread', 'timeout'], 'the next run continues the thread (thread only)');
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
  // steward-x-list-audit shares the thread (and key) of steward-x-list: the row carries the key, not the workflow name. Sundays only, so the weekday is fixed here.
  async sharedKeyRowCarriesTheKey() {
    fs.rmSync(threadsFile, { force: true });
    const realGetDay = Date.prototype.getDay;
    Date.prototype.getDay = function () { return 0; };
    let run1;
    try { run1 = await runAsync('steward-x-list-audit', {}); } finally { Date.prototype.getDay = realGetDay; }
    same(run1.calls.map((c) => c.name), ['run-steward'], 'the audit ran its turn (it is not skipped on a Sunday)');
    const id = saved()['steward-x-list'];
    if (!id) fail(`the shared key got no thread: ${JSON.stringify(saved())}`);
    const rows = rowsOf('thread-saved', 'steward-x-list');
    same(rows.map((r) => [r.workflow, r.threadId]), [['steward-x-list-audit', id]], 'the row names the shared key and the audit workflow');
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
      script.reply = () => 'the list is unreachable since 03:00'; // a flag: the run goes on to the owner ask after the save
      await runAsync(K, {});
      script.reply = () => 'HEALTHY';
      failFirst(true);
      await runAsync('steward-retro', {});
      heal();
    } finally {
      fs.appendFileSync = real;
    }
    if (writes.length < 8) fail(`expected at least 8 log row writes, saw ${writes.length}: ${JSON.stringify(writes.map((w) => w.outcome))}`);
    const outside = writes.filter((w) => !w.inStep);
    same(outside, [], 'a row written outside a journaled step');
    same(writes.filter((w) => w.outcome === 'thread-saved').map((w) => w.step), ['save-steward-thread', 'save-steward-thread'], 'thread-saved is written inside save-steward-thread, once per new thread');
    same(writes.filter((w) => w.outcome === 'turn-failed').map((w) => w.step), ['log-first-turn-failed'], 'turn-failed is written inside its own step');
    same(writes.filter((w) => w.outcome === 'flagged').length, 1, 'the flagged run reached the owner ask');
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

    def test_reviewers_default_to_opus_medium_and_gemini_neon_medium(self):
        reviewers = self.models["reviewers"]
        self.assertEqual([r["name"] for r in reviewers], ["opus", "neon"])
        for r in reviewers:
            self.assert_selection(f"reviewers.{r['name']}", r)
        self.assertEqual((reviewers[0]["model"], reviewers[0]["options"]), ("claude-opus-5-5", [{"id": "effort", "value": "medium"}]))
        self.assertEqual((reviewers[1]["model"], reviewers[1]["options"]), ("gemini-4-neon", [{"id": "thought_level", "value": "medium"}]))

    def test_seats_follow_the_seat_table(self):
        m = self.models
        self.assertEqual((m["coordinator"]["instanceId"], m["coordinator"]["model"], m["coordinator"]["options"]), ("coordinator", "claude-opus-5-5", [{"id": "effort", "value": "medium"}]))
        self.assertNotIn("planner", m)
        self.assertEqual((m["lead"]["model"], m["lead"]["options"]), ("claude-sonnet-5-5", [{"id": "effort", "value": "high"}]))
        for seat in ("builder", "scout"):
            self.assertEqual((m[seat]["model"], m[seat]["options"]), ("claude-haiku-5-5", [{"id": "effort", "value": "xhigh"}]), seat)
        self.assertNotIn("builder_small", m)
        self.assertEqual(m["builder"]["instanceId"], "seat-builder")
        self.assertEqual((m["main"]["instanceId"], m["main"]["model"], m["main"]["options"]), ("antigravity", "gemini-4-neon", [{"id": "thought_level", "value": "medium"}]))
        self.assertEqual((m["computer"]["instanceId"], m["computer"]["model"], m["computer"]["options"]), ("seat-computer", "claude-sonnet-5-5", [{"id": "effort", "value": "high"}]))
        self.assertNotIn("swarm_workers", m)
        self.assertNotIn("swarm_synthesis", m)


# AGENT-41 run 3: a steward runs on the scout seat entry of the seat file, and dispatches on whatever instance that entry names.
# process.argv[6] is the instance the test expects (a <prefix>scout id of an adapter harness).
STEWARD_SCOUT_DISPATCH = r"""
runScenario(async () => {
const expected = process.argv[6];
const run = await runAsync('steward-x-list', {});
same(run.calls.map((c) => c.name), ['run-steward'], 'one agent call: the steward');
same(run.calls[0].opts.model, modelOf(seatModels.scout), 'the steward runs on the scout seat entry from the seat file');
same(run.calls[0].opts.model.instanceId, expected, 'the steward dispatches on the instance the scout entry names');
console.log(JSON.stringify({ ok: true }));
});
"""


STEWARD_CODEX_REFUSAL = r"""
runScenario(async () => {
const run = await runAsync('steward-x-list', {});
same(run.result.outcome, 'config-failed', 'a scout on a dedicated codex route refuses the seat table');
same(run.calls.length, 0, 'no steward runs when the table is refused');
console.log(JSON.stringify({ ok: true }));
});
"""


STEWARD_SCOUT_REFUSAL = r"""
runScenario(async () => {
const run = await runAsync('steward-x-list', {});
same(run.result.outcome, 'config-failed', 'a scout on a disabled route refuses the seat table');
same(run.calls.length, 0, 'no steward runs when the table is refused');
console.log(JSON.stringify({ summary: run.result.summary }));
});
"""


class T3WorkflowsTests(unittest.TestCase):
    def test_a_steward_dispatches_on_each_adapter_scout_instance_named_by_the_seat_file(self):
        """The steward dispatches on the scout entry for each enabled prefix adapter."""
        repo = Path(__file__).resolve().parents[2]
        policy = json.loads((repo / "dot_local/share/agent-harness/seats/seats.json").read_text(encoding="utf-8"))
        base = json.loads(MODELS.read_text(encoding="utf-8"))
        for harness in ("antigravity", "pi"):
            instance = policy["t3_adapters"][harness]["prefix"] + "scout"
            with self.subTest(harness=harness), tempfile.TemporaryDirectory() as td:
                models = json.loads(json.dumps(base))
                models["scout"] = full_seat(models["scout"], instance, harness)
                path = Path(td) / "seat-models.json"
                path.write_text(json.dumps(models), encoding="utf-8")
                # AGENT-41 run 4 (amended.md:104): a route is valid only on an enabled adapter, so the positive runs on a scratch policy with it on.
                run_harness("steward-scout-dispatch", STEWARD_SCOUT_DISPATCH, models=path, extra=(instance,), policy=scratch_policy(td, harness))
                # Single-fault negative: the same valid table on the shipped policy, where this adapter is disabled. The steward's reason is asserted.
                refused = run_harness("steward-scout-refusal", STEWARD_SCOUT_REFUSAL, models=path)
                self.assertIn("points to %s, which is not a route" % instance, refused["summary"])

    def test_a_steward_refuses_a_dedicated_codex_route_on_the_scout_seat(self):
        """A retired Codex instance fails before dispatch even when the old adapter flag is still on."""
        repo = Path(__file__).resolve().parents[2]
        policy = json.loads((repo / "dot_local/share/agent-harness/seats/seats.json").read_text(encoding="utf-8"))
        policy["t3_adapters"]["codex"]["enabled"] = True
        base = json.loads(MODELS.read_text(encoding="utf-8"))
        models = json.loads(json.dumps(base))
        models["scout"]["instanceId"] = "seat-builder-codex"
        with tempfile.TemporaryDirectory() as td:
            on = Path(td) / "seats-codex-on.json"
            on.write_text(json.dumps(policy), encoding="utf-8")
            path = Path(td) / "seat-models.json"
            path.write_text(json.dumps(models), encoding="utf-8")
            for label, policy_path in (("enabled", on), ("disabled", None)):
                with self.subTest(codex=label):
                    run_harness("steward-codex-refusal", STEWARD_CODEX_REFUSAL, models=path, policy=policy_path)

    def test_stewards_are_the_four_requested_each_on_a_durable_thread(self):
        data = run_harness("stewards", STEWARDS)
        self.assertEqual(data["names"], sorted((*EXPECTED_STEWARDS, *OMARCHY_STEWARDS, *LINK_RENEW, "watchdog-hourly")))
        for name, trigger in {**EXPECTED_STEWARDS, **OMARCHY_STEWARDS}.items():
            self.assertEqual(data["triggers"][name], [trigger], name)
        self.assertEqual(data["triggers"]["watchdog-hourly"], [{"kind": "every", "i": "10 minutes"}])

    def test_a_steward_saves_its_thread_when_the_thread_exists_even_if_the_first_turn_fails(self):
        # One harness run per case, so a case fails alone. The first two cases are the failed-turn-then-reuse path, the rest the edges of the new save.
        for case in ("failedFirstTurnThenReuse", "failedFirstTurnWithNoThread", "lostThreadThenNewThreadTurnFails", "saveFailsWritesNoRow", "sharedKeyRowCarriesTheKey", "everyRowIsWrittenInsideItsStep"):
            with self.subTest(case=case):
                run_harness("steward-first-turn", STEWARD_FIRST_TURN, extra=(case,))

    def test_the_obligations_steward_checks_first_delivers_to_the_coordinator_without_a_card_and_acks_once(self):
        run_harness("obligations", OBLIGATIONS)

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
        # The triage helper picks its own model (agent-check's default); the workflow names none and gives no --model.
        source = workflow_source("stewards.ts")
        self.assertNotRegex(source, r"liquid/|nace-ai|baseten|--model")

    def test_approvals_list_exactly_the_stewards_and_the_watchdog(self):
        text = APPROVALS.read_text(encoding="utf-8")
        names = re.findall(r"^  ([a-z0-9-]+):\s*$", text, re.M)
        self.assertEqual(sorted(names), sorted((*EXPECTED_SCHEDULED, *EXPECTED_SYSTEMD_TIMERS, *EXPECTED_K8S_CRONJOBS, *EXPECTED_T3_TASKS, *EXPECTED_T3_REMINDERS, *OMARCHY_T3_RECURRING)))
        # every row is on
        self.assertNotIn("    enabled: false\n", text)
        self.assertEqual(text.count("    enabled: true\n"), len(names))
        blocks = {n: re.search(r"^  %s:\n((?:    .*\n)+)" % re.escape(n), text, re.M).group(1) for n in names}
        for part in ("    hosts: [omarchy]\n", "    approved_by: michael\n", '    approved_at: "2026-12-03"\n'):
            self.assertIn(part, blocks["qmd-refresh"])
        for n, b in blocks.items():
            self.assertIn("    enabled: true\n", b, n)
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
        # four original schedules (x-list, retro, board-grooming, the watchdog) were approved on 2026-12-02 and token-efficiency a day later;
        # the other eight rows came with the Phase 4 Intent (the cutover of the shared stewards to the pod, the link renewal)
        self.assertEqual(text.count('    approved_by: michael\n    approved_at: "2026-12-02"\n'), 3)
        # the watchdog was approved hourly on 2026-12-02 and Michael changed it to every 10 minutes on 2026-12-06
        self.assertIn('    schedule: "every 10 minutes"\n    enabled: true\n    hosts: [omarchy, agent-host]\n    approved_by: michael\n    approved_at: "2026-12-06"\n', re.search(r"^  watchdog-hourly:\n((?:    .*\n)+)", text, re.M).group(1))
        self.assertEqual(text.count("Phase 4 Intent, shartifacts ca78dc4c37b773e42e416476"), len(EXPECTED_SCHEDULED) - 5 - len(OMARCHY_STEWARDS) - 1)   # minus 1: coordinator-clear came with ask 1515, not the Phase 4 Intent
        # coordinator-clear (S5): every 12 hours, omarchy only, approved by Michael on ask 1515 (2026-12-09); on when the PR is applied
        clear = re.search(r"^  coordinator-clear:\n((?:    .*\n)+)", text, re.M).group(1)
        self.assertTrue(clear.startswith('    kind: t3-workflow\n    schedule: "every 12 hours (daily 03:00, 15:00 America/Los_Angeles)"\n    enabled: true\n    hosts: [omarchy]\n    approved_by: "michael (ask 1515, reliability design)"\n    approved_at: "2026-12-09"\n'), clear)
        # the shared stewards and the link renewal run on the pod only (one host runs each steward once); the watchdog on both personal machines
        for name in (*EXPECTED_STEWARDS, *LINK_RENEW):
            entry = re.search(r"^  %s:\n((?:    .*\n)+)" % name, text, re.M).group(1)
            self.assertIn("    hosts: [agent-host]\n", entry, name)
        for name in OMARCHY_STEWARDS:   # pinned to omarchy: the T3 database and the session records are there
            entry = re.search(r"^  %s:\n((?:    .*\n)+)" % name, text, re.M).group(1)
            self.assertTrue(entry.startswith('    kind: t3-workflow\n    schedule: "daily 04:00"\n    enabled: true\n    hosts: [omarchy]\n    approved_by: michael\n    approved_at: "2026-12-08"\n'), name)
        self.assertIn("    hosts: [omarchy, agent-host]\n", re.search(r"^  watchdog-hourly:\n((?:    .*\n)+)", text, re.M).group(1))
        entry = re.search(r"^  steward-token-efficiency:\n((?:    .*\n)+)", text, re.M).group(1)
        self.assertIn('    schedule: "daily 08:00"\n    enabled: true\n    hosts: [agent-host]\n    approved_by: michael\n    approved_at: "2026-12-03"\n', entry)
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

    def test_a_steward_flag_nobody_answers_times_out_logs_it_and_finishes_the_run(self):
        run_harness("steward-flag", STEWARD_FLAG)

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


# The rules on their own, in this process: no workflow, no model.
INPUT_RULES = r"""
runScenario(async () => {
// The receipt. Each case changes one thing in a good receipt; every one of them must be named, never read as fine.
const USAGE = 'token-efficiency/usage.sqlite', LOG = 'agent-ops/workflows.jsonl', INTENTS = 'coordinator/intents';
const now = Date.now();
const DAMAGED = 'its receipt is damaged', TIMES = 'a time in its receipt is missing, out of order or in the future';
for (const [what, text, want, name = LOG] of [
  ['good', receiptText(), ''], ['good usage data', receiptText(), '', USAGE], ['35 hours', receiptText({}, {}, 35), ''],
  ['36 hours', receiptText({}, {}, 36.01), '36 hours'], ['old in both ways', receiptText({}, {}, 50), '50 hours', USAGE],
  ['no receipt', '', 'no receipt that can be read'], ['not JSON', '{', 'no receipt that can be read'],
  ...['null', '7', '[]', '{}'].map((t) => [`receipt ${t}`, t, 'the last copy did not finish']),
  ['still copying', receiptText({}, { state: 'copying', items: {}, finished: undefined }), 'the last copy did not finish'],
  ['copying, with rows', receiptText({}, { state: 'copying' }), 'the last copy did not finish'],
  ['the shape before the contract', JSON.stringify({ written: hoursAgo(1), items: { [LOG]: { copied: hoursAgo(1) } } }), 'the last copy did not finish'],
  ['this input failed', receiptText({ [LOG]: null }), 'the last copy failed for it'], ['another input failed', receiptText({ [INTENTS]: null }), ''], ['no items', receiptText({}, { items: undefined }), 'the last copy failed for it'],
  ['row is null', receiptText({}, { items: { [LOG]: null } }), DAMAGED], ['row is text', receiptText({}, { items: { [LOG]: hoursAgo(1) } }), DAMAGED],
  ['no run', receiptText({}, { run: undefined }), DAMAGED], ['run is a number', receiptText({}, { run: 7 }), DAMAGED],
  ['no files', receiptText({ [LOG]: { files: 0 } }), DAMAGED], ['files is text', receiptText({ [LOG]: { files: '1' } }), DAMAGED], ['no bytes', receiptText({ [LOG]: { bytes: undefined } }), DAMAGED],
  ['short digest', receiptText({ [LOG]: { sha256: 'aa' } }), DAMAGED], ['digest in a list', receiptText({ [LOG]: { sha256: ['a'.repeat(64)] } }), DAMAGED],
  ['no copied', receiptText({ [LOG]: { copied: undefined } }), TIMES], ['copied is a number', receiptText({ [LOG]: { copied: now - 3_600_000 } }), TIMES], ['copied in a list', receiptText({ [LOG]: { copied: [hoursAgo(1)] } }), TIMES],
  ['copied has no zone', receiptText({ [LOG]: { copied: hoursAgo(1).slice(0, -1) } }), TIMES],
  ['copied before the start', receiptText({ [LOG]: { copied: hoursAgo(2) } }), TIMES], ['copied after the end', receiptText({ [LOG]: { copied: hoursAgo(0.5) } }), TIMES],
  ['no start', receiptText({}, { started: undefined }), TIMES], ['no end', receiptText({}, { finished: undefined }), TIMES], ['the end is in the future', receiptText({}, { finished: hoursAgo(-1) }), TIMES],
  ['no newest request', receiptText({ [USAGE]: { newest_request: undefined } }), TIMES, USAGE], ['newest request is null', receiptText({ [USAGE]: { newest_request: null } }), TIMES, USAGE],
  ['newest request after the end', receiptText({ [USAGE]: { newest_request: hoursAgo(0.5) } }), TIMES, USAGE],
  ['old data in a new copy', receiptText({ [USAGE]: { newest_request: hoursAgo(40.01).replace('Z', '.123Z') } }), 'newest request: 40 hours', USAGE],
]) same(stewardsMod.receiptProblem(text, name, now), want, what);

// What is there: each way an input can be useless. One bad input does not stop the check of the others.
const VOUCH = 'agent-ops/vouch.jsonl';
const check = (...names) => { const { missing, stale } = stewardsMod.inputProblems(names, Date.now()); return [...missing, ...stale].map((x) => x.replace('~/omarchy-state/', '')); };
const put = (name, how) => { fs.rmSync(desktopFile(name), { recursive: true, force: true }); how(desktopFile(name)); };
const folder = (...files) => (f) => { fs.mkdirSync(f); for (const [name, ...how] of files) fs.writeFileSync(path.join(f, name), ...how); };
same(check(USAGE, LOG, VOUCH, INTENTS), [], 'all there');
writeReceipt({ [LOG]: null });
const failed = `inputs stale (the last copy failed for it): ${LOG}`;
const NONE = ' (no record in it can be read)';
const root = process.getuid() === 0;   // root can open anything
for (const [name, how, why] of [
  [VOUCH, () => {}, ''], [VOUCH, (f) => fs.writeFileSync(f, ''), ' (empty)'], [VOUCH, (f) => fs.mkdirSync(f), ' (EISDIR)'], ...(root ? [] : [[VOUCH, (f) => fs.writeFileSync(f, 'x', { mode: 0 }), ' (EACCES)']]),
  [USAGE, (f) => fs.writeFileSync(f, '{}\n'), ' (not a SQLite database)'],
  [INTENTS, () => {}, ''], [INTENTS, (f) => fs.writeFileSync(f, 'x'), ' (ENOTDIR)'], [INTENTS, folder(), NONE], [INTENTS, folder(['notes.txt', 'x']), NONE], [INTENTS, folder(['a.json', '']), NONE],
  [INTENTS, (f) => fs.mkdirSync(path.join(f, 'a.json'), { recursive: true }), NONE], ...(root ? [] : [[INTENTS, folder(['a.json', 'x', { mode: 0 }]), NONE]]),
]) {
  put(name, how);
  same(check(name, LOG), [`inputs missing: ${name}${why}`, failed], `${name}${why}`);
}
put(INTENTS, folder(['a.json', ''], ['b.json', '{}']));
same(check(INTENTS), [], 'one readable record is enough');

// Which PRs a replay looks at, by full name, and what it says about the rest.
const since = now - 7 * 24 * 3_600_000;
const pick = (...prs) => stewardsMod.pickReplayPrs(prs, since);
const SEATS = 'dot_local/share/agent-harness/seats/lead.md', BRIEF = 'dot_local/share/agent-harness/reviewer-brief.md', HOOK = 'dot_local/share/agent-harness/hooks/bash_rules.py.tmpl';
const week = pick(
  mergedPr('o/a', 1, 'text\nIntent: x', 3, [SEATS]), mergedPr('p/a', 1, 'Intent: y', 1), mergedPr('o/b', 2, 'the Intent: is not a line of its own', 2), mergedPr('o/c', 3, 'Intent: z', 24 * 7 + 1),
  mergedPr('o/a', 4, '', 6, ['README.md', SEATS]), mergedPr('o/a', 5, '', 5, [BRIEF]), mergedPr('o/a', 6, '', 4, [HOOK]), mergedPr('o/a', 7, '', 7, ['docs/other.md', 'tests/' + SEATS]), mergedPr('o/a', 8, '', 8, ['docs/other.md'], true), mergedPr('o/a', 9, '', 24 * 7 + 1, [HOOK]),
);
same(week.picked, ['p/a#1', 'o/a#1'], 'newest first; two owners of one repository name are two PRs; an old one is out');
same(week.unapproved, ['o/a#6', 'o/a#5', 'o/a#4', 'o/a#8 (over 100 files, not all looked at)'], 'a permission, a brief, a lead, and one whose files were not all listed; not the approved one, one that touches none, or an old one');
same(week.counts, 'Merged in the last 7 days: 8 PRs, 2 with an approved request. Picked for this replay: the newest 2 of those. Not looked at: 0 with an approved request, 6 without one.', 'the counts');
const many = pick(...Array.from({ length: 12 }, (_, i) => mergedPr('o/a', i, 'Intent: x', i + 1)), mergedPr('o/b', 1, '', 1));
same([many.picked.length, many.picked[0], many.counts.split('Not looked at: ')[1]], [10, 'o/a#0', '2 with an approved request, 1 without one.'], 'at most ten, and the rest is counted');
same(stewardsMod.replayGap([{ code: 0 }, { code: 2 }], ['o/a#6', 'o/a#5']), '1 checked, 2 could not be checked: o/a#6, o/a#5. Those touch leads, briefs or permissions and have no approved request.', 'the gap');
same([stewardsMod.replayGap([], ['o/a#6']).split('.')[0], stewardsMod.replayGap([{ code: 0 }], [])], ['0 checked, 1 could not be checked: o/a#6', ''], 'none picked; and none on the list');
for (const p of stewardsMod.AGENT_RULE_PATHS) {   // a path that moved would drop its PRs from the list in silence
  const at = path.resolve(wfDir, '../..', p);
  if (!(fs.existsSync(at) || fs.existsSync(`${at}.tmpl`))) fail(`${p} is not in the repo any more: name its new place in AGENT_RULE_PATHS`);
}
same(stewardsMod.replayProblem([{ pr: 'o/a#1', code: 0 }, { pr: 'p/a#1', code: 0 }]), '', 'each one exited 0');
same(stewardsMod.replayProblem([{ pr: 'o/a#1', code: 2 }, { pr: 'p/a#1', code: 0 }, { pr: 'o/b#1', code: 1 }]), 'Not checked: o/a#1, o/b#1 (2 of 3 PRs).', 'a pass of one PR does not clear another with the same repository name');
if (!stewardsMod.replayProblem([]).startsWith('No PR was checked: ')) fail('no picked PR is not an all-clear');
console.log(JSON.stringify({ ok: true }));
});
"""

# What a run does with them. `run` returns what the model was given, the rows, the cards and the end of the run.
RUN_STEWARD = r"""
const run = async (name, reply = 'HEALTHY') => {
  fs.rmSync(path.join(tmpState, 'agent-ops', 'workflows.jsonl'), { force: true });
  asks.length = 0;
  script.reply = () => reply;
  const r = await runAsync(name, {});
  same(r.calls.length, 1, `${name}: the model runs`);
  const rows = logRows().filter((x) => x.workflow === name && x.action === 'scheduled-run' && x.outcome !== 'thread-saved');
  if (new Set(rows.map((x) => x.run_id)).size !== 1 && name !== 'steward-x-list-audit') fail(`${name}: one run id on every row: ${JSON.stringify(rows)}`);
  return { ...r.result, brief: r.calls[0].opts.brief, rows, cards: asks.filter((a) => a.name === 'steward-flag').map((a) => a.opts.title) };
};
"""
STEWARD_INPUTS = "runScenario(async () => {\n" + RUN_STEWARD + r"""
const [USAGE, LOG] = ['token-efficiency/usage.sqlite', 'token-efficiency/log.jsonl'];
Date.prototype.getDay = () => 1;
let r = await run('steward-token-efficiency');
same([r.outcome, r.rows.map((x) => x.outcome), r.brief.includes('Found before you started')], ['healthy', ['healthy'], false], 'good inputs change nothing');
writeReceipt({ [USAGE]: { newest_request: hoursAgo(40) } });
fs.rmSync(desktopFile(LOG));
const lines = `inputs missing: ~/omarchy-state/${LOG}\ninputs stale (newest request: 40 hours): ~/omarchy-state/${USAGE}`;
r = await run('steward-token-efficiency');
same([r.outcome, r.summary, r.cards.length, r.brief.includes(lines)], ['flagged', lines, 1, true], 'the all-clear is replaced, and the model was told');
same(r.rows.slice(0, 2).map((x) => x.outcome), ['inputs-missing', 'inputs-stale'], 'both rows');
if (r.rows[2].healthyPrefix) fail('our own lines are not a false flag of the model');
same((await run('steward-token-efficiency', 'lead spend doubled')).summary, `${lines}\nlead spend doubled`, 'a finding of the model stays, below the lines');
same((await run('steward-token-efficiency', '')).summary, lines, 'an empty reply does not hide them');
script.fails = () => 'the agent turn timed out';
same((await run('steward-token-efficiency')).summary, `${lines}\nthe agent turn timed out`, 'a failed turn does not hide them');
script.fails = () => null;
writeDesktop(LOG);
writeReceipt();
r = await run('steward-token-efficiency', '');
same([r.outcome, r.summary, r.cards.length], ['healthy', '', 0], 'with good inputs an empty reply is an all-clear, as before');

// GitHub cannot be asked, or no merged PR cites a request: neither is an all-clear
writeReceipt();
standIn('gh', 'echo "HTTP 503" >&2; exit 1');
r = await run('steward-retro-intent-replay', 'NONE');
same([r.outcome, r.summary], ['flagged', 'No PR was checked: the list of merged PRs could not be read (exit 1: HTTP 503).'], 'gh failed');
writeMergedPrs(mergedPr('o/a', 6, '', 4, ['dot_codex/x']));
standIn('gh', `cat '${mergedPrsFile}'`);
r = await run('steward-retro-intent-replay', 'NONE');
same([r.outcome, r.summary.split('\n').slice(0, 2)], ['flagged', ['No PR was checked: none that was merged in the last 7 days cites an approved request.', '0 checked, 1 could not be checked: o/a#6. Those touch leads, briefs or permissions and have no approved request.']], 'nothing picked, and one PR that could not be checked');
writeMergedPrs(mergedPr('o/a', 6, '', 4, ['dot_codex/x']), mergedPr('o/a', 1, 'Intent: x', 5));
r = await run('steward-retro-intent-replay', 'NONE');
same([r.outcome, r.cards.length, r.summary.split('\n')[0], /NONE/.test(r.summary)], ['info-logged', 0, '1 checked, 1 could not be checked: o/a#6. Those touch leads, briefs or permissions and have no approved request.', false], 'a PR with no approved request is named and opens no card, and NONE does not stand');
r = await run('steward-retro-intent-replay', 'PR 1 departs');
same([r.outcome, r.cards.length, r.summary.includes('o/a#6'), r.summary.endsWith('PR 1 departs')], ['flagged', 1, true, true], 'a departure opens a card, with the list above it');

// each steward's own inputs, as its stale lines name them when the receipt has no row
writeReceipt({}, { items: {} });
const needed = {};
for (const name of registered.map((w) => w.name).filter((n) => n.startsWith('steward-') && !['steward-obligations', 'steward-retro-mistakes-report'].includes(n))) {
  Date.prototype.getDay = () => (name === 'steward-x-list-audit' ? 0 : 1);
  const stale = (await run(name)).rows.filter((x) => x.outcome === 'inputs-stale').flatMap((x) => [...x.detail.matchAll(/~\/omarchy-state\/([^;]+)/g)].map((hit) => hit[1]));
  if (stale.length) needed[name] = stale;
}
console.log(JSON.stringify({ needed }));
});
"""

# A steward whose message is written from its settled rows (`ack`), with inputs of its own as well. None has both today, so this gives the obligations steward some; everything else is the real path.
SETTLED_WITH_INPUTS = r"""
runScenario(async () => {
process.env.STEWARD_HOSTNAME = 'omarchy';
process.env.STEWARD_SETTLE_WAIT_MS = '200';
process.env.STEWARD_SETTLE_POLL_MS = '10';
const NAME = 'steward-obligations', INTENTS = 'coordinator/intents';
const spec = stewardsMod.STEWARDS.find((s) => s.name === NAME);
spec.inputs = [INTENTS];
script.answer = () => 'ack';
setStanding({ wake: true, text: 'OUT: /tmp/OUT\nprev_cost_usd: 1.5' });
const ROW = { id: 'F20300103-1', first_seen: '2030-01-03', target: 'the nightly export job', words: 'move the export first', verdict: 'DROPPED', evidence: 'no such job', reason: 'new' };
const PROBLEM = `inputs stale (the last copy failed for it): ~/omarchy-state/${INTENTS}`;
const GAP = '1 checked, 1 could not be checked: o/a#6. Those touch leads, briefs or permissions and have no approved request.';
const FACTS = 'Merged in the last 7 days: 2 PRs, 1 with an approved request. Picked for this replay: the newest 1 of those. Not looked at: 0 with an approved request, 1 without one.';
const ledger = path.join(path.dirname(settleLog), 'standing', 'open.tsv');
const waiting = () => { const [, columns, ...rows] = fs.readFileSync(ledger, 'utf8').trim().split('\n').map((l) => l.split('\t')); return rows.filter((l) => l[columns.indexOf('pending')]).length; };
const run = async (found, rows, { settle = 'ok', damage = [] } = {}) => {
  for (const f of [t3SendLog, standingLog, settleLog]) fs.rmSync(f, { force: true });
  asks.length = 0;
  setSettle(settle);
  setReport(rows, { damage });
  writeReceipt(found === 'problem' ? { [INTENTS]: null } : {});
  spec.prepare = found === 'gap' ? 'intent-replay' : undefined;
  script.reply = () => 'a progress note';
  const { result } = await runAsync(NAME, {});
  same(asks.length, 0, 'no card');
  return { ...result, sent: sends().map((m) => m.stdin.replace(/\n\n\[wd-coordinator-reply-[a-z0-9-]+\]$/, '')), acks: standingCalls().filter((c) => c.startsWith('ack ')).length };
};
writeMergedPrs(mergedPr('o/a', 6, '', 4, ['dot_codex/x']), mergedPr('o/a', 1, 'Intent: x', 5));

const plain = (await run('', [ROW])).sent[0];
const [header, report] = [plain.slice(0, plain.indexOf('\n\n')), plain.slice(plain.indexOf('\n\n') + 2)];
if (!report.startsWith('Findings: 1 (1 new; 1 DROPPED).')) fail(`the settled report: ${plain}`);
for (const [found, above] of [['problem', PROBLEM], ['gap', `${GAP}\n${FACTS}`]]) {
  // findings: the lines stand above the settled report, the model's reply is nowhere, and the rows that were sent are acked
  let r = await run(found, [ROW]);
  same([r.outcome, r.sent, r.acks, waiting()], ['flagged', [`${header}\n\n${above}\n${report}`], 1, 0], `${found}: above the settled report`);
  // nothing to send: no all-clear below the lines, and nothing is acked. A problem is sent, a gap alone is only logged.
  r = await run(found, []);
  same([r.outcome, r.summary, r.sent, r.acks], found === 'problem' ? ['flagged', above, [`${header}\n\n${above}`], 0] : ['info-logged', above, [], 0], `${found}: no all-clear`);
  // the two ends without a report: the run's summary and the one notice both have the lines
  const line = above.split('\n')[0];
  for (const [outcome, how, why] of [['incomplete', { settle: 'none' }, 'the audit did not finish'], ['report-failed', { damage: [['run_id=RUNID', 'run_id=1']] }, 'the audit settled but its findings could not be read']]) {
    r = await run(found, [ROW], how);
    same([r.outcome, r.sent.length, r.acks, waiting()], [outcome, 1, 0, 1], `${found}, ${outcome}: one notice, nothing acked`);
    for (const text of [r.summary, r.sent[0]]) if (!text.includes(line) || !text.includes(why)) fail(`${found}, ${outcome}: both the lines and why it ended: ${text}`);
  }
}
console.log(JSON.stringify({ ok: true }));
});
"""

# The two Monday stewards with the real session-cost, the real review-intent, a real usage database and a page server: from the files on disk to the end of the run. GitHub is the only stand-in.
MONDAY_JOURNEY = "runScenario(async () => {\n" + RUN_STEWARD + r"""
const [repo, usage, intents] = process.argv.slice(6);
const USAGE = 'token-efficiency/usage.sqlite';
Date.prototype.getDay = () => 1;
process.env.AGENT_HARNESS_PROFILE = 'personal';
process.env.PATH = `${path.dirname(process.execPath)}:/usr/local/bin:/usr/bin:/bin`;
standIn('session-cost', `exec sh '${repo}/dot_local/bin/executable_session-cost' "$@"`);
standIn('review-intent', `exec python3 '${repo}/dot_local/bin/executable_review-intent' "$@"`);
standIn('agent-refuse', `exec sh '${repo}/dot_local/bin/executable_agent-refuse' "$@"`);
fs.rmSync(path.join(scratchHome, '.local/share/op-shim/curl'));
const pages = [];
let status = 201;
const server = require('node:http').createServer((req, res) => { let body = ''; req.on('data', (c) => { body += c; }); req.on('end', () => { pages.push({ path: req.url, ...JSON.parse(body) }); res.writeHead(status); res.end(JSON.stringify(status === 201 ? { id: `p${pages.length}` } : { error: 'full' })); }); });
await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
process.env.SHARTIFACTS_URL = `http://127.0.0.1:${server.address().port}`;
try {
  // the weekly token audit: the source is named because this run read it, and the page has nothing the model wrote
  writeDesktop(USAGE, fs.readFileSync(usage));
  let r = await run('steward-retro-token-audit', 'the lead seat moved most');
  const [source, page, ...rest] = r.summary.split('\n');
  if (!/^These numbers come from `session-cost` on the desktop's usage data, read at \S+Z\. The newest request in it is 2 hours old\. The older audit scripts were not run\.$/.test(source)) fail(`the source line comes from the run: ${source}`);
  same([page, rest], [`Page: ${process.env.SHARTIFACTS_URL}/a/p1`, ['the lead seat moved most']], 'the page link, then the model');
  same([pages.length, pages[0].path, pages[0].kind, pages[0].content.startsWith(source), pages[0].content.includes('moved most')], [1, '/api/artifacts', 'markdown', true, false], 'one page, with the source first and no model text');
  const table = pages[0].content.split('\n');
  for (const want of [/^last 7d: .*1 requests/, /^prior 7d: .*1 requests/, /^seat .*last 7d \$\/day.*prior 7d \$\/day/, /^lead /]) if (!table.some((l) => want.test(l))) fail(`the page has both windows: ${want}\n${pages[0].content}`);
  if (!r.brief.includes(table.find((l) => l.startsWith('lead ')))) fail(`the model gets the same table: ${r.brief}`);
  if (!r.cards[0].includes(source) || !r.cards[0].includes('moved most')) fail(`the card has both: ${r.cards[0]}`);
  r = await run('steward-retro-token-audit');
  same([r.outcome, r.rows.map((x) => x.outcome), r.rows.at(-1).detail.startsWith('These numbers come from')], ['healthy', ['token-report-made', 'healthy'], true], 'an all-clear stays one, and still has its source');

  // the page cannot be published: said, and no all-clear
  status = 500;
  r = await run('steward-retro-token-audit');
  same([r.outcome, /^The page with the token report was not published \(exit 22: .*500/.test(r.summary)], ['flagged', true], `the failed page is said: ${r.summary}`);
  status = 201;

  // the database cannot be read, though its receipt is good: no source is named anywhere, no page, no all-clear
  pages.length = 0;
  writeDesktop(USAGE, 'SQLite format 3\0 and then nothing SQLite can use');
  r = await run('steward-retro-token-audit');
  same([r.outcome, r.cards.length, pages.length, r.rows.map((x) => x.outcome)], ['flagged', 1, 0, ['token-report-failed', 'flagged', 'flag-answered:approve']], 'the failed report is flagged');
  if (!/^The token report could not be made \(exit 1: .*[Dd]atabase.*\)\.$/.test(r.summary)) fail(`why it failed: ${r.summary}`);
  if ([r.summary, r.brief, ...r.cards, ...r.rows.map((x) => x.detail)].some((t) => t.includes('These numbers come from'))) fail('no source is named that was not read');

  // the replay: PR 1 cites a request that is on disk; PR 2 cites one that is not
  for (const f of fs.readdirSync(intents)) writeDesktop(`coordinator/intents/${f}`, fs.readFileSync(path.join(intents, f)));
  const copy = () => fs.readdirSync(path.join(scratchHome, 'omarchy-state'), { recursive: true }).sort();
  const asItCame = copy();
  const good = fs.readdirSync(intents)[0].replace('.json', '');
  const body = (digest) => `What it does.\n\nPlane: ABC-12\nIntent: ${digest}`;
  const list = (...digests) => {
    writeMergedPrs(...digests.map((d, i) => mergedPr('cartwmic/dotfiles', i + 1, body(d), 5 + i)), mergedPr('cartwmic/dotfiles', 9, 'no request', 1));
    digests.forEach((d, i) => fs.writeFileSync(path.join(tmpRoot, `body-${i + 1}`), body(d)));
  };
  standIn('gh', `[ "$1" = api ] && exec cat '${mergedPrsFile}'\nexec cat '${tmpRoot}'/body-"$3"`);
  list(good);
  r = await run('steward-retro-intent-replay', 'NONE');
  same([r.outcome, r.rows.map((x) => x.outcome), r.rows[1].detail.split('\n')], ['healthy', ['prs-checked', 'healthy'], ['Merged in the last 7 days: 2 PRs, 1 with an approved request. Picked for this replay: the newest 1 of those. Not looked at: 0 with an approved request, 1 without one.', 'NONE']], 'every picked PR exited 0: NONE stands, with the counts above it');
  if (!r.brief.includes('### cartwmic/dotfiles#1\n## Owner intent') || !r.brief.includes('> 1. Keep the tea warm.')) fail(`the model gets the owner's words: ${r.brief}`);
  list(good, 'b'.repeat(64));
  writeReceipt({ 'coordinator/intents': null });
  r = await run('steward-retro-intent-replay', 'NONE');
  same([r.outcome, r.summary.split('\n').slice(0, 2)], ['flagged', ['Not checked: cartwmic/dotfiles#2 (1 of 2 PRs).', 'inputs stale (the last copy failed for it): ~/omarchy-state/coordinator/intents']], 'NONE does not stand over a PR that was not checked');
  if (/NONE/.test(r.summary) || !r.cards[0].includes('cartwmic/dotfiles#2')) fail(`the card names it, and no NONE below it: ${r.cards[0]}`);
  if (!/dotfiles#2: not checked, exit 2: .*cannot be read/s.test(r.rows.find((x) => x.outcome === 'prs-unchecked').detail)) fail(`the row has the reason: ${JSON.stringify(r.rows)}`);
  same((await run('steward-retro-intent-replay', 'PR 1 departs')).summary.split('\n')[0], 'Not checked: cartwmic/dotfiles#2 (1 of 2 PRs).', 'also above a finding of the model');
  same(copy(), asItCame, 'the replays wrote nothing into the desktop copy');
  const refused = fs.readFileSync(path.join(tmpState, 'agent-harness/guard.jsonl'), 'utf8').trim().split('\n').map((l) => JSON.parse(l)).map((x) => [x.tool, x.rule]);
  same(refused, [['review-intent', 'intent-file-missing'], ['review-intent', 'intent-file-missing']], "both refusals are in this host's own guard log");
} finally {
  server.close();
}
console.log(JSON.stringify({ ok: true }));
});
"""


class StewardInputs(unittest.TestCase):
    def test_the_rules_for_a_bad_input_and_for_the_prs_of_a_replay(self):
        run_harness("steward-input-rules", INPUT_RULES)

    def test_each_steward_checks_what_its_task_reads_and_an_all_clear_cannot_hide_a_problem(self):
        needed = run_harness("steward-inputs", STEWARD_INPUTS)["needed"]
        self.assertEqual(needed, {
            "steward-token-efficiency": ["token-efficiency/usage.sqlite", "token-efficiency/log.jsonl"],
            "steward-retro": ["agent-ops/%s.jsonl" % name for name in ("workflows", "agent-check", "vouch", "decision-cli", "plane-sync")],
            "steward-retro-token-audit": ["token-efficiency/usage.sqlite"],
            "steward-retro-intent-replay": ["coordinator/intents"],
        })
        sent = runpy.run_path(str(REPO / "dot_local/bin/executable_steward-inputs-push"))["ITEMS"]
        self.assertLessEqual({name for names in needed.values() for name in names}, set(sent))

    def test_a_report_from_settled_rows_keeps_what_was_found_before_the_run(self):
        run_harness("steward-settled-with-inputs", SETTLED_WITH_INPUTS)

    def test_the_monday_reports_from_the_files_on_disk_to_the_end_of_the_run(self):
        with tempfile.TemporaryDirectory() as td:
            home, intents = Path(td) / "home", Path(td) / "intents"
            logs = home / ".claude/projects/-proj"
            logs.mkdir(parents=True)
            for name, hours in (("new", 2), ("old", 24 * 9)):   # one request of the lead in each window
                at = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                usage = dict(input_tokens=1000, output_tokens=1000, cache_read_input_tokens=0, cache_creation_input_tokens=0)
                rows = [dict(type="user", timestamp=at, message=dict(role="user", content="Seat: Lead. Do the thing.")),
                        dict(type="assistant", timestamp=at, requestId="r-" + name, message=dict(id="m-" + name, role="assistant", model="claude-opus-5-5", content=[dict(type="text", text="ok")], usage=usage))]
                (logs / (name + ".jsonl")).write_text("".join(json.dumps(dict(row, sessionId=name)) + "\n" for row in rows))
            subprocess.run([sys.executable, str(REPO / "dot_local/share/token-efficiency/collect.py")], check=True, capture_output=True, env={**os.environ, "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"})
            intent = dict(repo="cartwmic/dotfiles", source="owner request", lines=["1. Keep the tea warm."], exclusions=[], plane="Plane: ABC-12", design="design: skipped reversible", exceptions=[])
            digest = hashlib.sha256(json.dumps(intent, separators=(",", ":")).encode()).hexdigest()
            intents.mkdir()
            (intents / (digest + ".json")).write_text(json.dumps(dict(intent, sha256=digest, card="approved")))
            run_harness("steward-monday-journey", MONDAY_JOURNEY, extra=(str(REPO), str(home / ".local/state/token-efficiency/usage.sqlite"), str(intents)))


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
INVERTED = "List every issue labelled parked until the label is removed."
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

    def test_deleting_or_inverting_the_rule_fails(self):
        for label, mutated in (("deleted", self.grooming.replace(RULE, "")), ("inverted", self.grooming.replace(RULE, INVERTED))):
            with self.subTest(mutation=label):
                self.assertNotEqual(mutated, self.grooming, "the mutation must change the brief, or the test passes for the wrong reason")
                self.assertNotEqual(problems(mutated, self.gaps), [], f"a {label} rule must fail the check")


def tearDownModule():
    node_worker.close()


if __name__ == "__main__":
    unittest.main()
