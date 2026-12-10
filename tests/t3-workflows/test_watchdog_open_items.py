#!/usr/bin/env python3
"""Open items (S1): processOpenItems in dot_local/share/agent-harness/workflow_clients/stalled-items.ts, run on a fake clock.

A paused T3 run is told to its owner at first sight and at each ladder step, its pause count is told when it rises, and at 12 h exactly one
decision card opens for Michael. The real module is loaded through tests/t3-workflows/ts_loader.js. A Node driver (written to a temp folder,
not the repo) runs every scenario once, in one process, and prints what happened: the scans, the messages sent, the decision starts, the
items file and the log rows. `t3`, the thread sends and the log are stand-ins; the log is a real file, so the recovery path reads real bytes.

    python3 tests/t3-workflows/test_watchdog_open_items.py -v
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LOADER = REPO / "tests/t3-workflows/ts_loader.js"
STALLED_ITEMS = REPO / "dot_local/share/agent-harness/workflow_clients/stalled-items.ts"

DRIVER = r"""
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const { loadTs } = require(process.env.TS_LOADER);
const lib = loadTs(process.env.STALLED_ITEMS_TS);

const H = 3600000;
const MIN = 60000;
const T0 = Date.parse('2026-12-09T12:00:00.000Z');
const COORD = 'coord-1';
let W = null;
let now = T0;

function fresh(name, coordinator = COORD) {
  const dir = path.join(process.env.SCRATCH, name);
  fs.mkdirSync(dir, { recursive: true });
  W = {
    logPath: path.join(dir, 'workflows.jsonl'),
    openItemsPath: path.join(dir, 'open-items.json'),
    pausedFile: path.join(dir, 'paused.json'),
    questionsFile: path.join(dir, 'questions.json'),
    coordinator,
    runs: {},
    threads: {},
    cards: [],
    starts: [],
    sends: [],
    failSend: new Set(),
    threadFail: new Map(),
    showFail: new Set(),
    pending: new Map(),
    startResult: null,
    questionsReply: null,
    runCmdThrows: false,
    onCmd: null,
  };
  return W;
}

// A paused run: its resolve-thread step names the owner, and its last step is the one that paused.
function pause(runId, o = {}) {
  W.runs[runId] = {
    workflow: 'change',
    status: 'paused',
    endedAt: null,
    pauses: o.pauses ?? 1,
    steps: [
      { name: 'resolve-thread', status: 'completed', result: { threadId: o.owner ?? 'lead-1' } },
      { name: o.step ?? 'agent implement', status: 'paused', attempts: 3, detail: o.error ?? 'Missing key' },
    ],
  };
}

function pausedRows() {
  return Object.entries(W.runs)
    .filter(([, r]) => r.status === 'paused')
    .map(([runId, r]) => ({ runId, workflow: r.workflow, status: 'paused', pauses: r.pauses, detail: '', title: 'change x' }));
}

function items() {
  return fs.existsSync(W.openItemsPath) ? JSON.parse(fs.readFileSync(W.openItemsPath, 'utf8')).items : {};
}

function logRows() {
  if (!fs.existsSync(W.logPath)) return [];
  return fs.readFileSync(W.logPath, 'utf8').split('\n').filter((l) => l.trim() !== '').map((l) => JSON.parse(l));
}

function openRows() {
  return logRows()
    .filter((r) => r.stage === 'open-items')
    .map((r) => ({ action: r.action, outcome: r.outcome, reason: r.reason ?? null, step: r.step ?? null, to: r.to ?? null, toRoles: r.toRoles ?? null, key: r.key ?? null, failedTo: r.failedTo ?? null, detail: r.detail ?? null, source: r.source ?? null }));
}

// The real writer stamps its own clock, a little after the scan's (appendWorkflowRow: `{ utc: new Date().toISOString(), ...row }`). Here it is 1.5 s after the scan.
function appendWorkflowRow(row) {
  fs.appendFileSync(W.logPath, JSON.stringify({ utc: new Date(now + 1500).toISOString(), ...row }) + '\n');
}

function sendToThread(threadId, message) {
  const ok = !W.failSend.has(threadId);
  W.sends.push({ to: threadId, message, ok });
  return Promise.resolve(ok ? { ok: true, detail: '' } : { ok: false, detail: 'send refused' });
}

// The `t3` stand-in: `workflow show`, `thread show` and `workflow start decision`. Paused lists and cards come from files, as in production tests.
async function runCmd(bin, args) {
  if (W.runCmdThrows) throw new Error('runCmd exploded');
  if (W.onCmd) W.onCmd(args);
  const [a, b] = args;
  if (a === 'workflow' && b === 'show') {
    const id = args[2];
    if (W.showFail.has(id)) return { code: 1, stdout: '', stderr: 'transient: connection reset' };
    const run = W.runs[id];
    if (!run) return { code: 1, stdout: '', stderr: `workflow run ${id} was not found` };
    return { code: 0, stdout: JSON.stringify({ run: { id, workflow: run.workflow, status: run.status, endedAt: run.endedAt }, steps: run.steps }), stderr: '' };
  }
  if (a === 'thread' && b === 'show') {
    const mode = W.threadFail.get(args[2]);
    if (mode === 'timeout') return { code: null, stdout: '', stderr: '', timedOut: true };
    if (mode === 'transient') return { code: 1, stdout: '', stderr: 'transient: connection reset' };
    if (mode === 'gone') return { code: 1, stdout: '', stderr: `Thread ${args[2]} is no longer available. Thread ids belong to one environment.` };
    // The title is what the card names the lead by: a stand-in title, so the card test can see it.
    const t = W.threads[args[2]] ?? {};
    return { code: 0, stdout: JSON.stringify({ thread: { threadId: args[2], title: t.title ?? 'Scratch lead', settled: t.settled === true, archived: false } }), stderr: '' };
  }
  if (a === 'workflow' && b === 'start') {
    const key = args[args.indexOf('--key') + 1];
    const payload = JSON.parse(args[args.indexOf('--input') + 1]);
    W.starts.push({ key, payload });
    if (W.startResult) return W.startResult;
    return { code: 0, stdout: JSON.stringify({ run: { status: 'waiting', endedAt: null, result: { outcome: 'opened' } } }), stderr: '' };
  }
  if (a === 'workflow' && b === 'questions') return W.questionsReply ?? { code: 0, stdout: JSON.stringify(W.cards), stderr: '' };
  return { code: 2, stdout: '', stderr: `unexpected: ${args.join(' ')}` };
}

// One scan at a fake time. The paused list and the cards are written to their files first, as the watchdog's test seams read them.
async function scan(at, o = {}) {
  now = at;
  fs.writeFileSync(W.pausedFile, o.listText ?? JSON.stringify(pausedRows()));
  fs.writeFileSync(W.questionsFile, JSON.stringify(W.cards));
  W.sends = [];
  W.starts = [];
  const result = await lib.processOpenItems(at, {
    runCmd,
    sendToThread,
    readThreadId: () => ({ threadId: W.coordinator, source: 'test' }),
    appendWorkflowRow,
    logPath: W.logPath,
    openItemsPath: W.openItemsPath,
    t3Bin: 't3',
    t3PausedListFile: W.pausedFile,
    t3QuestionsFile: o.viaCli === true ? '' : W.questionsFile,
    pendingAsks: () => new Map(W.pending),
    openDisabled: o.disabled === true,
  });
  return { result, sends: W.sends, starts: W.starts };
}

const scenarios = {};

// The lead is told at first sight, then settles before 1 h: the 1 h message goes to the Coordinator, and the card says the lead was told once before it settled.
scenarios.leadSettlesLater = async () => {
  fresh('lead-settles');
  pause('r60', { owner: 'lead-60' });
  const out = { first: await scan(T0) };
  W.threads['lead-60'] = { settled: true };
  out.oneHour = await scan(T0 + 65 * MIN);
  out.twelveHours = await scan(T0 + 12 * H + 5 * MIN);
  out.items = items();
  out.rows = openRows();
  return out;
};

scenarios.ladderTable = async () => {
  const ages = [0, 59 * MIN, H, 3 * H + 59 * MIN, 4 * H, 11 * H + 59 * MIN, 12 * H, 23 * H + 59 * MIN, 24 * H, 36 * H];
  return { steps: ages.map((a) => lib.ladderStep(a)), ranks: ['seen', '1h', '4h', '12h', 'day-1', 'day-2', 'bogus'].map((s) => lib.stepRank(s)) };
};

scenarios.lifecycle = async () => {
  fresh('lifecycle');
  pause('r1');
  const out = {};
  out.first = await scan(T0);
  out.afterFirst = items();
  out.oneHour = await scan(T0 + 65 * MIN);
  out.fourHours = await scan(T0 + 4 * H + 5 * MIN);
  out.twelveHours = await scan(T0 + 12 * H + 5 * MIN);
  W.cards = [{ runId: 'card-1', request: { data: { key: 'stalled-r1:agent-implement', item: 'r1:agent-implement' } } }];
  out.cardOpen = await scan(T0 + 12 * H + 35 * MIN);
  W.cards = [];
  out.dayOne = await scan(T0 + 24 * H + 5 * MIN);
  out.dayTwo = await scan(T0 + 36 * H + 5 * MIN);
  out.items = items();
  out.rows = openRows();
  return out;
};

scenarios.pauseRise = async () => {
  fresh('rise');
  pause('r2');
  const out = { first: await scan(T0) };
  out.same = await scan(T0 + 10 * MIN);
  W.runs.r2.pauses = 2;
  out.rose = await scan(T0 + 20 * MIN);
  out.sameAgain = await scan(T0 + 30 * MIN);
  out.items = items();
  return out;
};

scenarios.riseWithLadder = async () => {
  fresh('rise-ladder');
  pause('r3');
  await scan(T0);
  W.runs.r3.pauses = 3;
  return { oneHour: await scan(T0 + 65 * MIN), items: items() };
};

scenarios.stepChange = async () => {
  fresh('step-change');
  pause('r4');
  const out = { first: await scan(T0) };
  W.runs.r4.steps[1] = { name: 'agent review', status: 'paused', attempts: 1, detail: 'Other error' };
  out.moved = await scan(T0 + 10 * MIN);
  out.items = items();
  out.rows = openRows();
  return out;
};

scenarios.runEnded = async () => {
  fresh('ended');
  pause('r5');
  const out = { first: await scan(T0) };
  Object.assign(W.runs.r5, { status: 'completed', endedAt: '2026-12-09T12:05:00.000Z' });
  out.after = await scan(T0 + 10 * MIN);
  out.items = items();
  out.rows = openRows();
  return out;
};

scenarios.runMissing = async () => {
  fresh('missing');
  pause('r6');
  const out = { first: await scan(T0) };
  delete W.runs.r6;
  out.after = await scan(T0 + 10 * MIN);
  out.items = items();
  out.rows = openRows();
  return out;
};

scenarios.settledOwner = async () => {
  fresh('settled');
  pause('r7', { owner: 'lead-7' });
  W.threads['lead-7'] = { settled: true };
  const out = { first: await scan(T0) };
  out.oneHour = await scan(T0 + 65 * MIN);
  out.fourHours = await scan(T0 + 4 * H + 5 * MIN);
  out.twelveHours = await scan(T0 + 12 * H + 5 * MIN);
  out.items = items();
  out.rows = openRows();
  return out;
};

// The card's counts are the ladder in the items file, and the log is never read at card time: five misleading delivered rows for this key are put in the log before the card,
// and the card must not count them. The Coordinator's 4 h copy failed; it is counted anyway (the ladder says it was sent). A pause that rose is not in the ladder count.
scenarios.deliveryCounts = async () => {
  fresh('counts');
  pause('r21', { owner: 'lead-21' });
  const out = { first: await scan(T0), oneHour: await scan(T0 + 65 * MIN) };
  W.failSend.add('coord-1');
  out.fourHours = await scan(T0 + 4 * H + 5 * MIN);
  W.failSend.delete('coord-1');
  W.runs.r21.pauses = 2;
  out.rose = await scan(T0 + 4 * H + 10 * MIN);
  const misleading = [1, 2, 3, 4, 5].map(() => JSON.stringify({ utc: new Date(T0).toISOString(), workflow: 'watchdog-hourly', run: 'watchdog-hourly', stage: 'open-items', action: 'open-told', outcome: 'told', key: 'r21:agent-implement', kind: 'paused-run', delivered: true, toRoles: ['owner', 'coordinator'], to: ['x', 'y'], reason: 'ladder', step: '4h' }));
  fs.appendFileSync(W.logPath, misleading.join('\n') + '\n');
  out.twelveHours = await scan(T0 + 12 * H + 5 * MIN);
  W.cards = [{ runId: 'card-21', request: { data: { key: 'stalled-r21:agent-implement', item: 'r21:agent-implement' } } }];
  out.cardOpenLater = await scan(T0 + 13 * H);
  out.cardOpenLater2 = await scan(T0 + 14 * H);
  out.items = items();
  out.rows = openRows();
  return out;
};

// A resumed run that is still running keeps its first sight and its clock, and sends nothing. When it pauses again on the same step, the owner is told it paused again; no first sight is repeated.
scenarios.resumeRunning = async () => {
  fresh('resume-running');
  pause('r22');
  const out = { first: await scan(T0) };
  W.runs.r22.status = 'running';
  W.runs.r22.steps[1] = { name: 'agent implement', status: 'running', attempts: 4 };
  out.running = await scan(T0 + 10 * MIN);
  out.afterRunning = items();
  out.rowsRunning = openRows();
  W.runs.r22.status = 'paused';
  W.runs.r22.pauses = 2;
  W.runs.r22.steps[1] = { name: 'agent implement', status: 'paused', attempts: 4, detail: 'Missing key' };
  out.again = await scan(T0 + 20 * MIN);
  out.items = items();
  out.rows = openRows();
  return out;
};

// The owner's copy of 4 h fails and the Coordinator's lands: the step is not counted as sent, so the next scan sends 4 h again, to the owner and the Coordinator.
scenarios.partialDelivery = async () => {
  fresh('partial');
  pause('r8');
  const out = { first: await scan(T0), oneHour: await scan(T0 + 65 * MIN) };
  W.failSend.add('lead-1');
  out.fourHours = await scan(T0 + 4 * H + 5 * MIN);
  out.itemsAfterFailure = items();
  W.failSend.delete('lead-1');
  out.retry = await scan(T0 + 4 * H + 15 * MIN);
  out.items = items();
  out.rows = openRows();
  return out;
};

// A lookup that times out during a blip: the item keeps its owner, nothing is sent or carded for it, and the 1 h step waits for the next clean lookup.
scenarios.ownerLookupBlip = async () => {
  fresh('owner-blip');
  pause('r40', { owner: 'lead-40' });
  const out = { first: await scan(T0) };
  W.threadFail.set('lead-40', 'timeout');
  out.blip = await scan(T0 + 65 * MIN);
  out.afterBlip = items();
  out.blipRows = openRows();
  W.threadFail.delete('lead-40');
  out.clean = await scan(T0 + 80 * MIN);
  out.afterClean = items();
  out.rows = openRows();
  return out;
};

// A new item whose first lookup fails: it is created now (firstSeen is the scan time) with the raw resolve-thread id as its owner, and sends nothing.
// The next clean lookup sets the owner, and first sight goes out with the original firstSeen.
scenarios.ownerLookupBlipNew = async () => {
  fresh('owner-blip-new');
  pause('r41', { owner: 'lead-41' });
  W.threadFail.set('lead-41', 'transient');
  const out = { blip: await scan(T0) };
  out.afterBlip = items();
  W.threadFail.delete('lead-41');
  out.clean = await scan(T0 + 10 * MIN);
  out.afterClean = items();
  out.rows = openRows();
  return out;
};

// `t3 thread show` says the thread is gone: a clear answer, so the Coordinator is the owner (it is not an error).
scenarios.ownerGone = async () => {
  fresh('owner-gone');
  pause('r42', { owner: 'lead-42' });
  W.threadFail.set('lead-42', 'gone');
  const out = { first: await scan(T0) };
  out.items = items();
  out.rows = openRows();
  return out;
};

scenarios.emptyCoordinator = async () => {
  fresh('empty-coord', '');
  pause('r9', { owner: 'lead-9' });
  W.threads['lead-9'] = { settled: true };
  const out = { first: await scan(T0) };
  out.twelveHours = await scan(T0 + 12 * H + 5 * MIN);
  out.items = items();
  out.rows = openRows();
  return out;
};

scenarios.cardText = async () => {
  fresh('card-text');
  pause('r10', { pauses: 2 });
  await scan(T0);
  await scan(T0 + 65 * MIN);
  await scan(T0 + 4 * H + 5 * MIN);
  const card = await scan(T0 + 12 * H + 5 * MIN);
  return { starts: card.starts, sends: card.sends };
};

scenarios.handCard = async () => {
  fresh('hand-card');
  pause('r11');
  const out = { first: await scan(T0) };
  W.cards = [{ runId: 'hand-1', request: { data: { key: 'manual-card', item: 'r11:agent-implement' } } }];
  out.fiveHours = await scan(T0 + 5 * H);
  out.items = items();
  out.rows = openRows();
  return out;
};

scenarios.cardStartRejected = async () => {
  fresh('reject');
  pause('r12');
  const out = { first: await scan(T0) };
  W.startResult = { code: 0, stdout: JSON.stringify({ run: { status: 'paused' } }), stderr: '' };
  out.rejected = await scan(T0 + 12 * H + 5 * MIN);
  out.afterRejected = items();
  W.startResult = null;
  out.retried = await scan(T0 + 12 * H + 10 * MIN);
  out.items = items();
  out.rows = openRows();
  return out;
};

scenarios.firstSightRetry = async () => {
  fresh('retry');
  pause('r13');
  W.failSend.add('lead-1');
  const out = { refused: await scan(T0) };
  out.afterRefused = items();
  W.failSend.delete('lead-1');
  out.retried = await scan(T0 + 5 * MIN);
  out.items = items();
  return out;
};

scenarios.killSwitch = async () => {
  fresh('kill');
  pause('r14');
  const out = { off: await scan(T0, { disabled: true }) };
  out.itemsWhileOff = items();
  out.on = await scan(T0 + 10 * MIN);
  out.offAtTwelve = await scan(T0 + 12 * H + 5 * MIN, { disabled: true });
  out.onAtTwelve = await scan(T0 + 12 * H + 10 * MIN);
  out.items = items();
  return out;
};

scenarios.transientShow = async () => {
  fresh('transient');
  pause('r15');
  const out = { first: await scan(T0) };
  W.showFail.add('r15');
  out.during = await scan(T0 + 10 * MIN);
  out.items = items();
  out.rows = openRows();
  return out;
};

scenarios.unreadableList = async () => {
  fresh('bad-list');
  pause('r16');
  const out = { first: await scan(T0) };
  const before = fs.readFileSync(W.openItemsPath, 'utf8');
  out.bad = await scan(T0 + 10 * MIN, { listText: '[not json' });
  out.unchanged = fs.readFileSync(W.openItemsPath, 'utf8') === before;
  out.rows = openRows();
  return out;
};

scenarios.neverThrows = async () => {
  fresh('throws');
  pause('r17');
  W.runCmdThrows = true;
  try {
    const res = await scan(T0);
    return { threw: false, ok: res.result.ok, detail: res.result.detail };
  } catch (err) {
    return { threw: true, message: String(err) };
  }
};

scenarios.pendingQuestion = async () => {
  fresh('pending');
  pause('r18');
  W.pending = new Map([['change|', 1]]);
  const out = await scan(T0);
  out.items = items();
  return out;
};

// The first-sight row is at the top of a log over 16 MB, and the items file is gone: the item is rebuilt from the whole log, with no new open-seen row.
scenarios.recoverPast16MB = async () => {
  fresh('recover');
  pause('r19');
  const firstSeen = new Date(T0 - 20 * H).toISOString();
  const seen = { utc: firstSeen, workflow: 'watchdog-hourly', run: 'watchdog-hourly', stage: 'open-items', action: 'open-seen', outcome: 'seen', key: 'r19:agent-implement', kind: 'paused-run', runId: 'r19', itemWorkflow: 'change', owner: 'lead-1', ageMs: 0 };
  const filler = JSON.stringify({ utc: firstSeen, stage: 'other', pad: 'x'.repeat(1000) });
  const lines = [JSON.stringify(seen)];
  for (let i = 0; i < 17000; i += 1) lines.push(filler);
  fs.writeFileSync(W.logPath, lines.join('\n') + '\n');
  const out = { logBytes: fs.statSync(W.logPath).size };
  out.scan = await scan(T0);
  out.items = items();
  out.rows = openRows();
  return out;
};

// The items file is kept, the log is deleted after first sight: the 1 h and 4 h messages and the card text come from the file alone.
scenarios.logGone = async () => {
  fresh('log-gone');
  pause('r20', { pauses: 2 });
  const out = { first: await scan(T0) };
  fs.rmSync(W.logPath, { force: true });
  out.oneHour = await scan(T0 + 65 * MIN);
  out.fourHours = await scan(T0 + 4 * H + 5 * MIN);
  out.card = await scan(T0 + 12 * H + 5 * MIN);
  out.items = items();
  return out;
};

// First sight with a writer whose clock runs 1.5 s ahead, then the items file is lost: the rebuilt firstSeen is the scan's time, to the millisecond.
scenarios.recoverExact = async () => {
  fresh('recover-exact');
  pause('r40');
  await scan(T0);
  const before = items();
  fs.rmSync(W.openItemsPath, { force: true });
  const out = { before, scan: await scan(T0 + 10 * MIN) };
  out.items = items();
  out.rows = openRows();
  return out;
};

// A lock taken a minute ago by another scan: this scan does nothing, writes nothing and leaves the lock where it is.
scenarios.lockFresh = async () => {
  fresh('lock-fresh');
  pause('r30');
  const lockPath = path.join(path.dirname(W.openItemsPath), 'open-items.lock');
  fs.writeFileSync(lockPath, JSON.stringify({ utc: new Date(T0 - MIN).toISOString() }) + '\n');
  const out = await scan(T0);
  out.lockStillThere = fs.existsSync(lockPath);
  out.itemsFileWritten = fs.existsSync(W.openItemsPath);
  out.rows = openRows();
  return out;
};

// A scan that runs past the stale age: while it works, a second scan takes its lock over (the lock now holds the second scan's stamp). When the first scan ends it must
// leave that lock alone, since the second scan still holds it.
scenarios.lockTakenOver = async () => {
  fresh('lock-taken');
  pause('r34');
  const lockPath = path.join(path.dirname(W.openItemsPath), 'open-items.lock');
  W.onCmd = () => {
    fs.writeFileSync(lockPath, JSON.stringify({ utc: 'second-scan-stamp' }) + '\n');
    W.onCmd = null;
  };
  const out = { scan: await scan(T0) };
  out.lockStillThere = fs.existsSync(lockPath);
  out.lockText = out.lockStillThere ? fs.readFileSync(lockPath, 'utf8') : '';
  return out;
};

// A lock from a scan that died three minutes ago: it is taken over, this scan runs, and the lock is removed at the end.
scenarios.lockStale = async () => {
  fresh('lock-stale');
  pause('r31');
  const lockPath = path.join(path.dirname(W.openItemsPath), 'open-items.lock');
  fs.writeFileSync(lockPath, JSON.stringify({ utc: new Date(T0 - 3 * MIN).toISOString() }) + '\n');
  const out = await scan(T0);
  out.lockStillThere = fs.existsSync(lockPath);
  out.items = items();
  out.rows = openRows();
  return out;
};

// `t3 workflow questions` through the CLI (no file seam). A failed or timed-out call is an error row: nothing is sent, started or written, even when stdout is an empty list.
async function cardsCliFailure(name, reply) {
  fresh(name);
  pause('r50');
  const out = { first: await scan(T0, { viaCli: true }) };
  const before = fs.readFileSync(W.openItemsPath, 'utf8');
  W.questionsReply = reply;
  out.during = await scan(T0 + 10 * MIN, { viaCli: true });
  out.unchanged = fs.readFileSync(W.openItemsPath, 'utf8') === before;
  out.rows = openRows();
  return out;
}
scenarios.questionsExit = async () => cardsCliFailure('questions-exit', { code: 1, stdout: '[]', stderr: 'Error: decision store is locked\nmore' });
scenarios.questionsTimeout = async () => cardsCliFailure('questions-timeout', { code: null, stdout: '[]', stderr: '', timedOut: true });

(async () => {
  const out = {};
  for (const name of Object.keys(scenarios)) out[name] = await scenarios[name]();
  process.stdout.write(JSON.stringify(out));
})().catch((err) => {
  process.stderr.write(String((err && err.stack) || err));
  process.exit(1);
});
"""


def sends_to(scan, to):
    return [s["message"] for s in scan["sends"] if s["to"] == to]


def acts(rows, action, reason=None):
    return [r for r in rows if r["action"] == action and (reason is None or r["reason"] == reason)]


class OpenItemScenarios(unittest.TestCase):
    out = {}

    @classmethod
    def setUpClass(cls):
        if shutil.which("node") is None:
            raise unittest.SkipTest("node is not installed")
        cls.tmp = Path(tempfile.mkdtemp(prefix="open-items-"))
        driver = cls.tmp / "driver.js"
        driver.write_text(DRIVER, encoding="utf-8")
        env = dict(os.environ, TS_LOADER=str(LOADER), STALLED_ITEMS_TS=str(STALLED_ITEMS), SCRATCH=str(cls.tmp / "scratch"))
        proc = subprocess.run(["node", str(driver)], capture_output=True, text=True, timeout=240, env=env)
        if proc.returncode != 0:
            raise AssertionError(f"the open-items driver failed:\n{proc.stderr}")
        cls.out = json.loads(proc.stdout)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_ladder_steps_change_at_each_boundary(self):
        self.assertEqual(self.out["ladderTable"]["steps"], ["seen", "seen", "1h", "1h", "4h", "4h", "12h", "12h", "day-1", "day-2"])
        self.assertEqual(self.out["ladderTable"]["ranks"], [0, 1, 2, 3, 4, 5, -1])

    def test_first_sight_goes_to_the_owner_only(self):
        first = self.out["lifecycle"]["first"]
        self.assertEqual([s["to"] for s in first["sends"]], ["lead-1"])
        message = first["sends"][0]["message"]
        for text in ["Your run is paused.", "Run: change r1", "Step: agent implement", "Attempts: 3", "Error: agent implement: Missing key", "t3 workflow resume r1", "t3 workflow cancel r1"]:
            self.assertIn(text, message)
        item = self.out["lifecycle"]["afterFirst"]["r1:agent-implement"]
        self.assertEqual([item["toldPauseCount"], item["lastStep"], item["owner"], item["carded"]], [1, "seen", "lead-1", False])

    def test_one_hour_goes_to_the_owner_and_four_hours_to_both(self):
        one = self.out["lifecycle"]["oneHour"]
        self.assertEqual([s["to"] for s in one["sends"]], ["lead-1"])
        self.assertIn("Still open at 1h", one["sends"][0]["message"])
        four = self.out["lifecycle"]["fourHours"]
        self.assertEqual(sorted(s["to"] for s in four["sends"]), ["coord-1", "lead-1"])
        for s in four["sends"]:
            self.assertIn("Still open at 4h", s["message"])
        coordinator_copy = [s["message"] for s in four["sends"] if s["to"] == "coord-1"][0]
        self.assertIn('"item":"r1:agent-implement"', coordinator_copy)

    def test_twelve_hour_card_opens_once_and_day_n_follows_without_a_second_card(self):
        life = self.out["lifecycle"]
        twelve = life["twelveHours"]
        self.assertEqual(len(twelve["starts"]), 1)
        start = twelve["starts"][0]
        self.assertEqual(start["key"], "stalled-r1:agent-implement")
        self.assertEqual(start["payload"]["item"], "r1:agent-implement")
        self.assertIs(start["payload"]["urgent"], False)
        self.assertEqual([c["value"] for c in start["payload"]["choices"]], ["resume", "cancel"])
        self.assertEqual(twelve["sends"], [], "the card step sends no owner message")
        self.assertEqual(life["cardOpen"]["starts"], [], "a second card while one is open")
        self.assertEqual(life["cardOpen"]["sends"], [], "owner or Coordinator told while the card is open")
        day_one = life["dayOne"]
        self.assertEqual(day_one["starts"], [], "no second card at day 1")
        self.assertEqual(sorted(s["to"] for s in day_one["sends"]), ["coord-1", "lead-1"])
        for s in day_one["sends"]:
            self.assertIn("Still open at day-1", s["message"])
        self.assertIn("Still open at day-2", life["dayTwo"]["sends"][0]["message"])
        self.assertEqual(life["items"]["r1:agent-implement"]["carded"], True)

    def test_card_text_states_what_is_stopped_since_when_who_was_told_and_how_often(self):
        card = self.out["cardText"]
        self.assertEqual(len(card["starts"]), 1)
        decision = card["starts"][0]["payload"]["decision"]
        # What is stopped, since when, how often it paused, and who was told and how often. The lead is named by its title; no thread id is in the text.
        for text in ["Paused run change r10", "agent implement: Missing key", "Since 2026-12-09 12:00 UTC (12 h 5 min ago), it has paused 2 times.", 'Told so far: the lead thread "Scratch lead" 3 times, the Coordinator 1 time.']:
            self.assertIn(text, decision)
        for text in ["mcp:", "lead-1", "coord-1", "(thread ", "delivery count", "The counts are the ladder"]:
            self.assertNotIn(text, decision, f"the card text shows {text!r}")

    def test_a_card_for_a_run_the_coordinator_owns_counts_the_coordinator_once(self):
        settled = self.out["settledOwner"]
        self.assertEqual([s["to"] for s in settled["fourHours"]["sends"]], ["coord-1"], "the Coordinator was told twice at 4 h")
        four = settled["fourHours"]["sends"][0]["message"]
        self.assertIn('"item":"r7:agent-implement"', four, "the Coordinator's copy at 4 h lost its Item line")
        self.assertIn("Item: r7:agent-implement", four)
        self.assertIn("This run has no lead thread, so you are its owner.", four)
        told = acts(settled["rows"], "open-told", "ladder")
        self.assertEqual([(r["step"], r["to"], r["toRoles"]) for r in told], [("1h", ["coord-1"], ["coordinator"]), ("4h", ["coord-1"], ["coordinator"])], told)
        starts = settled["twelveHours"]["starts"]
        self.assertEqual(len(starts), 1)
        self.assertIn("Told so far: 3 times in all. No lead thread is open, so the Coordinator is the owner now;", starts[0]["payload"]["decision"])
        self.assertEqual(starts[0]["payload"]["replyThreadId"], "coord-1")

    def test_the_card_counts_the_ladder_and_ignores_misleading_log_rows(self):
        counts = self.out["deliveryCounts"]
        self.assertEqual({s["to"]: s["ok"] for s in counts["fourHours"]["sends"]}, {"lead-21": True, "coord-1": False})
        self.assertEqual([(s["to"], s["ok"]) for s in counts["rose"]["sends"]], [("lead-21", True)])
        self.assertIn("Your paused run paused again (pause 2).", counts["rose"]["sends"][0]["message"])
        delivery_error = [r for r in counts["rows"] if r["action"] == "open-told" and r["outcome"] == "delivery-error"]
        self.assertEqual([r["failedTo"][0]["role"] for r in delivery_error], ["coordinator"])
        start = counts["twelveHours"]["starts"][0]["payload"]["decision"]
        # The ladder: first sight, 1 h and 4 h to the owner (3), and 4 h to the Coordinator (1), whether or not that copy failed. The five misleading log rows are not read.
        self.assertIn('Told so far: the lead thread "Scratch lead" 3 times, the Coordinator 1 time.', start)
        self.assertIn("paused 2 times", start)
        self.assertNotIn("The counts are the ladder", start, "the card still carries the caveat about its counts")
        self.assertEqual(counts["twelveHours"]["starts"][0]["payload"]["item"], "r21:agent-implement")
        self.assertEqual([counts["cardOpenLater"]["starts"], counts["cardOpenLater"]["sends"]], [[], []], "a second card or a message while the card is open")
        self.assertEqual([counts["cardOpenLater2"]["starts"], counts["cardOpenLater2"]["sends"]], [[], []], "a second card or a message while the card is open")
        self.assertEqual(counts["items"]["r21:agent-implement"]["carded"], True)

    def test_a_run_that_resumes_and_still_runs_keeps_its_first_sight_and_is_not_sent_about(self):
        resumed = self.out["resumeRunning"]
        self.assertEqual([s["to"] for s in resumed["first"]["sends"]], ["lead-1"])
        firstSeen = resumed["afterRunning"]["r22:agent-implement"]["firstSeen"]
        self.assertEqual(firstSeen, "2026-12-09T12:00:00.000Z")
        self.assertEqual(resumed["running"]["sends"], [], "a running resumed run was sent about")
        self.assertEqual(resumed["running"]["starts"], [])
        self.assertEqual(acts(resumed["rowsRunning"], "open-cleared"), [], "a running resumed run was cleared")
        self.assertEqual(len(acts(resumed["rowsRunning"], "open-seen")), 1)
        again = resumed["again"]["sends"]
        self.assertEqual([s["to"] for s in again], ["lead-1"])
        self.assertIn("Your paused run paused again (pause 2).", again[0]["message"])
        self.assertEqual(resumed["items"]["r22:agent-implement"]["firstSeen"], firstSeen, "the clock was reset by a resume-and-fail")
        self.assertEqual(len(acts(resumed["rows"], "open-seen")), 1, "the first sight was repeated")

    def test_a_pause_count_that_rises_tells_the_owner_at_once(self):
        rise = self.out["pauseRise"]
        self.assertEqual(len(rise["first"]["sends"]), 1)
        self.assertEqual(rise["same"]["sends"], [])
        self.assertEqual([s["to"] for s in rise["rose"]["sends"]], ["lead-1"])
        self.assertIn("Your paused run paused again (pause 2).", rise["rose"]["sends"][0]["message"])
        self.assertEqual(rise["sameAgain"]["sends"], [])
        self.assertEqual(rise["items"]["r2:agent-implement"]["toldPauseCount"], 2)

    def test_a_rise_on_a_ladder_step_is_one_message(self):
        rise = self.out["riseWithLadder"]
        self.assertEqual(len(rise["oneHour"]["sends"]), 1)
        message = rise["oneHour"]["sends"][0]["message"]
        self.assertIn("Still open at 1h", message)
        self.assertIn("It paused again (pause 3", message)

    def test_a_run_that_moved_to_another_step_clears_the_old_key(self):
        moved = self.out["stepChange"]["moved"]
        self.assertEqual([s["to"] for s in moved["sends"]], ["lead-1"])
        self.assertIn("Step: agent review", moved["sends"][0]["message"])
        self.assertEqual(sorted(self.out["stepChange"]["items"]), ["r4:agent-review"])
        cleared = acts(self.out["stepChange"]["rows"], "open-cleared", "step-moved")
        self.assertEqual([r["key"] for r in cleared], ["r4:agent-implement"])

    def test_an_ended_run_and_a_missing_run_clear_their_items(self):
        ended = self.out["runEnded"]
        self.assertEqual(ended["after"]["sends"], [])
        self.assertEqual(ended["items"], {})
        self.assertEqual(len(acts(ended["rows"], "open-cleared", "run-ended")), 1)
        missing = self.out["runMissing"]
        self.assertEqual(missing["items"], {})
        self.assertEqual(len(acts(missing["rows"], "open-cleared", "run-missing")), 1)

    def test_a_card_says_when_the_lead_was_told_before_its_thread_settled(self):
        later = self.out["leadSettlesLater"]
        self.assertEqual([s["to"] for s in later["first"]["sends"]], ["lead-60"])
        self.assertEqual([s["to"] for s in later["oneHour"]["sends"]], ["coord-1"], "the 1 h message after the settle went to the lead")
        self.assertEqual(len(later["twelveHours"]["starts"]), 1)
        # The lead was told at first sight and the Coordinator at 1 h: two messages in all, one total for a run the Coordinator owns now.
        self.assertIn("Told so far: 2 times in all. No lead thread is open, so the Coordinator is the owner now; earlier messages may have gone to the lead thread.", later["twelveHours"]["starts"][0]["payload"]["decision"])

    def test_a_settled_owner_thread_falls_back_to_the_coordinator(self):
        settled = self.out["settledOwner"]
        self.assertEqual([s["to"] for s in settled["first"]["sends"]], ["coord-1"])
        self.assertEqual(settled["items"]["r7:agent-implement"]["owner"], "coordinator")
        self.assertEqual([s["to"] for s in settled["oneHour"]["sends"]], ["coord-1"])

    def test_a_refused_owner_copy_is_logged_and_the_coordinator_copy_still_lands(self):
        partial = self.out["partialDelivery"]
        sends = {s["to"]: s["ok"] for s in partial["fourHours"]["sends"]}
        self.assertEqual(sends, {"lead-1": False, "coord-1": True})
        failed = acts(partial["rows"], "open-told", "ladder")
        self.assertTrue(any(r["outcome"] == "delivery-error" and r["failedTo"][0]["threadId"] == "lead-1" for r in failed), failed)
        self.assertEqual(partial["itemsAfterFailure"]["r8:agent-implement"]["lastStep"], "1h", "a 4 h step the owner did not get was counted as sent")
        self.assertEqual(sorted(s["to"] for s in partial["retry"]["sends"]), ["coord-1", "lead-1"], "the owner's missed 4 h was not sent again")
        self.assertTrue(all("Still open at 4h" in s["message"] for s in partial["retry"]["sends"]))
        self.assertEqual(partial["items"]["r8:agent-implement"]["lastStep"], "4h")

    def test_an_owner_lookup_error_sends_nothing_and_keeps_the_owner(self):
        blip = self.out["ownerLookupBlip"]
        self.assertEqual(blip["blip"]["sends"], [], "a timed-out owner lookup sent a message")
        self.assertEqual(blip["blip"]["starts"], [])
        self.assertEqual(blip["afterBlip"]["r40:agent-implement"]["owner"], "lead-40", "the owner was overwritten by a lookup error")
        self.assertEqual(blip["afterBlip"]["r40:agent-implement"]["lastStep"], "seen", "the 1 h step was counted during a lookup error")
        self.assertEqual(len(acts(blip["blipRows"], "open-owner-error")), 1)
        self.assertEqual(acts(blip["blipRows"], "open-owner-error")[0]["outcome"], "skipped-transient")
        self.assertEqual(len(acts(blip["blipRows"], "open-told")), 1, "only the first sight was sent before the blip")
        self.assertEqual([s["to"] for s in blip["clean"]["sends"]], ["lead-40"], "the 1 h step did not reach the lead after the lookup recovered")
        self.assertIn("Still open at 1h", blip["clean"]["sends"][0]["message"])
        self.assertEqual(blip["afterClean"]["r40:agent-implement"]["owner"], "lead-40")

    def test_a_new_item_during_a_lookup_error_is_created_and_told_on_the_next_clean_scan(self):
        new = self.out["ownerLookupBlipNew"]
        self.assertEqual(new["blip"]["sends"], [])
        item = new["afterBlip"]["r41:agent-implement"]
        self.assertEqual([item["firstSeen"], item["owner"], item["toldPauseCount"], item["lastStep"]], ["2026-12-09T12:00:00.000Z", "lead-41", 0, "seen"])
        self.assertEqual([s["to"] for s in new["clean"]["sends"]], ["lead-41"])
        self.assertIn("Your run is paused.", new["clean"]["sends"][0]["message"])
        self.assertEqual(new["afterClean"]["r41:agent-implement"]["firstSeen"], "2026-12-09T12:00:00.000Z", "the clock restarted on the clean scan")
        self.assertEqual(len(acts(new["rows"], "open-seen")), 1)

    def test_a_gone_owner_thread_is_a_clear_answer_and_falls_back_to_the_coordinator(self):
        gone = self.out["ownerGone"]
        self.assertEqual([s["to"] for s in gone["first"]["sends"]], ["coord-1"])
        self.assertEqual(gone["items"]["r42:agent-implement"]["owner"], "coordinator")
        self.assertEqual(acts(gone["rows"], "open-owner-error"), [], "a gone thread was logged as a lookup error")

    def test_an_empty_coordinator_thread_id_is_an_explicit_failure(self):
        empty = self.out["emptyCoordinator"]
        self.assertTrue(empty["first"]["result"]["ok"], "a missing Coordinator thread id does not fail the scan")
        self.assertEqual(empty["first"]["sends"], [], "nothing is sent to an empty thread id")
        failed = [r for r in empty["rows"] if r["action"] == "open-told" and r["outcome"] == "delivery-error"]
        self.assertTrue(failed, empty["rows"])
        self.assertEqual(failed[0]["failedTo"][0]["detail"], "no Coordinator thread id")
        start = empty["twelveHours"]["starts"][0]["payload"]
        self.assertEqual(start["replyThreadId"], "")
        self.assertIn("No Coordinator thread is known, so the answer is not sent to any thread", start["recommendation"])
        self.assertNotIn("thread ,", start["decision"], "an empty thread id leaked into the card text")
        self.assertNotIn("mcp:", start["decision"], "a thread id leaked into the card text")

    def test_a_card_opened_by_hand_with_an_item_stops_the_ladder(self):
        hand = self.out["handCard"]
        self.assertEqual(hand["fiveHours"]["sends"], [])
        self.assertEqual(hand["fiveHours"]["starts"], [])
        item = hand["items"]["r11:agent-implement"]
        self.assertEqual([item["carded"], item["lastStep"]], [True, "4h"])
        carded = acts(hand["rows"], "open-carded")
        self.assertEqual([r["source"] for r in carded], ["external"])

    def test_a_rejected_card_start_is_retried_on_the_next_scan(self):
        rej = self.out["cardStartRejected"]
        self.assertEqual(len(rej["rejected"]["starts"]), 1)
        self.assertEqual(rej["rejected"]["result"]["carded"], 0)
        self.assertEqual(rej["afterRejected"]["r12:agent-implement"]["carded"], False)
        retries = [r for r in rej["rows"] if r["action"] == "open-card-error" and r["outcome"] == "retry-next-scan"]
        self.assertEqual(len(retries), 1, rej["rows"])
        self.assertEqual(len(rej["retried"]["starts"]), 1)
        self.assertEqual(rej["items"]["r12:agent-implement"]["carded"], True)

    def test_a_refused_first_sight_is_sent_again_on_the_next_scan(self):
        retry = self.out["firstSightRetry"]
        self.assertEqual([(s["to"], s["ok"]) for s in retry["refused"]["sends"]], [("lead-1", False)])
        self.assertEqual(retry["afterRefused"]["r13:agent-implement"]["toldPauseCount"], 0)
        self.assertEqual([(s["to"], s["ok"]) for s in retry["retried"]["sends"]], [("lead-1", True)])
        self.assertIn("Your run is paused.", retry["retried"]["sends"][0]["message"])
        self.assertEqual(retry["items"]["r13:agent-implement"]["toldPauseCount"], 1)

    def test_the_kill_switch_sends_and_opens_nothing_and_is_undone_by_switching_back_on(self):
        kill = self.out["killSwitch"]
        self.assertEqual([kill["off"]["sends"], kill["off"]["starts"]], [[], []])
        self.assertEqual(kill["itemsWhileOff"]["r14:agent-implement"]["toldPauseCount"], 0)
        self.assertEqual([s["to"] for s in kill["on"]["sends"]], ["lead-1"], "first sight goes once the switch is back on")
        self.assertEqual([kill["offAtTwelve"]["sends"], kill["offAtTwelve"]["starts"]], [[], []])
        self.assertEqual([s["key"] for s in kill["onAtTwelve"]["starts"]], ["stalled-r14:agent-implement"])

    def test_a_transient_show_error_keeps_the_item(self):
        transient = self.out["transientShow"]
        self.assertIn("r15:agent-implement", transient["items"])
        self.assertTrue(transient["during"]["result"]["ok"])
        self.assertEqual(acts(transient["rows"], "open-cleared"), [])
        self.assertTrue(acts(transient["rows"], "open-show-error"))

    def test_an_unreadable_paused_list_writes_nothing(self):
        bad = self.out["unreadableList"]
        self.assertFalse(bad["bad"]["result"]["ok"])
        self.assertTrue(bad["unchanged"])
        self.assertTrue(acts(bad["rows"], "open-list-error"))

    def test_a_failing_scan_never_throws(self):
        never = self.out["neverThrows"]
        self.assertFalse(never["threw"], never)
        self.assertFalse(never["ok"])

    def test_a_pending_question_run_is_left_out_and_nothing_is_written(self):
        pending = self.out["pendingQuestion"]
        self.assertEqual(pending["sends"], [])
        self.assertEqual(pending["items"], {})

    def test_the_items_file_alone_drives_the_reminders_and_the_card_once_the_log_is_gone(self):
        gone = self.out["logGone"]
        self.assertEqual([s["to"] for s in gone["first"]["sends"]], ["lead-1"])
        self.assertEqual([s["to"] for s in gone["oneHour"]["sends"]], ["lead-1"])
        self.assertIn("Still open at 1h", gone["oneHour"]["sends"][0]["message"])
        self.assertEqual(sorted(s["to"] for s in gone["fourHours"]["sends"]), ["coord-1", "lead-1"])
        self.assertIn("Still open at 4h", gone["fourHours"]["sends"][0]["message"])
        # A reminder counts what was told before it: the 4 h message follows the first sight and the 1 h message, so the owner has been told twice.
        self.assertIn("Told so far (first sight and ladder steps): the owner 2 times, the Coordinator 0 times.", gone["fourHours"]["sends"][0]["message"])
        self.assertEqual(len(gone["card"]["starts"]), 1)
        # The card's count is the ladder in the items file, the same with or without the log.
        self.assertIn('Told so far: the lead thread "Scratch lead" 3 times, the Coordinator 1 time.', gone["card"]["starts"][0]["payload"]["decision"])
        self.assertEqual(gone["items"]["r20:agent-implement"]["carded"], True)

    def test_recovery_keeps_the_exact_first_sight_time_when_the_writer_clock_differs(self):
        rec = self.out["recoverExact"]
        first = rec["before"]["r40:agent-implement"]["firstSeen"]
        self.assertEqual(first, "2026-12-09T12:00:00.000Z")
        self.assertEqual(rec["items"]["r40:agent-implement"]["firstSeen"], first, "recovery moved the first-sight time")
        self.assertEqual(rec["scan"]["sends"], [], "recovery repeated the first sight")
        self.assertEqual(len([r for r in rec["rows"] if r["action"] == "open-seen"]), 1, "recovery wrote a second open-seen row")

    def test_a_fresh_lock_skips_the_scan_and_writes_nothing(self):
        lock = self.out["lockFresh"]
        self.assertTrue(lock["result"]["ok"], "a busy scan is not a failure of the watchdog step")
        self.assertIn("skipped", lock["result"]["detail"])
        self.assertEqual(lock["sends"], [])
        self.assertEqual(lock["starts"], [])
        self.assertFalse(lock["itemsFileWritten"], "a scan that holds no lock wrote open-items.json")
        self.assertTrue(lock["lockStillThere"], "a scan removed a lock it did not take")
        self.assertEqual([r["action"] for r in lock["rows"]], ["open-lock-busy"])
        self.assertEqual(lock["rows"][0]["outcome"], "skipped-concurrent")

    def test_a_scan_that_ends_after_a_takeover_leaves_the_new_lock_alone(self):
        taken = self.out["lockTakenOver"]
        self.assertTrue(taken["lockStillThere"], "the first scan removed the lock a second scan took over")
        self.assertEqual(json.loads(taken["lockText"])["utc"], "second-scan-stamp", "the first scan changed the second scan's lock")

    def test_a_stale_lock_is_taken_over_and_released_at_the_end(self):
        stale = self.out["lockStale"]
        self.assertEqual([s["to"] for s in stale["sends"]], ["lead-1"], "a stale lock blocked the scan")
        self.assertFalse(stale["lockStillThere"], "the scan left its lock behind")
        self.assertIn("r31:agent-implement", stale["items"])

    def test_recovery_reads_the_whole_log_past_16_mb(self):
        rec = self.out["recoverPast16MB"]
        self.assertGreater(rec["logBytes"], 16 * 1024 * 1024)
        self.assertEqual(len([r for r in rec["rows"] if r["action"] == "open-seen"]), 1, "recovery wrote a second open-seen row (only the seeded one may exist)")
        self.assertEqual(len(rec["scan"]["starts"]), 1, "a card opens for the recovered item at 20 h")
        self.assertIn("Since 2026-12-08 16:00 UTC", rec["scan"]["starts"][0]["payload"]["decision"])
        self.assertEqual(rec["items"]["r19:agent-implement"]["firstSeen"], "2026-12-08T16:00:00.000Z")

    def test_a_failed_or_timed_out_questions_call_is_an_error_row_and_changes_nothing(self):
        for name, text in [("questionsExit", "exit 1: Error: decision store is locked"), ("questionsTimeout", "timed out")]:
            with self.subTest(name):
                c = self.out[name]
                self.assertTrue(c["first"]["result"]["ok"], "the first scan, with cards read fine, should send")
                self.assertFalse(c["during"]["result"]["ok"])
                self.assertEqual(c["during"]["sends"], [], "a message went out on a failed cards read")
                self.assertEqual(c["during"]["starts"], [], "a card opened on a failed cards read")
                self.assertTrue(c["unchanged"], "the items file changed on a failed cards read")
                errors = acts(c["rows"], "open-questions-error")
                self.assertEqual(len(errors), 1, c["rows"])
                self.assertEqual(errors[0]["outcome"], "skipped-transient")
                self.assertIn(text, errors[0]["detail"])


if __name__ == "__main__":
    unittest.main()
