#!/usr/bin/env python3
"""coordinator-clear (S5): the workflow's checks, its skips and its logging, run on the T3 stand-in in harness_lib.py.

Every scenario uses a fake Coordinator thread (`mcp:test-coordinator`), never the real one. The `t3` the workflow reads is a stand-in
this file writes: it serves a scripted `thread show`, shaped like a real capture (`role: "system"` for a workflow's prompt). The
agents the workflow starts (the update turn and the helper) are the stand-in's scripted replies, and each one changes the scripted
thread the way T3 would.

    python3 tests/t3-workflows/test_coordinator_clear.py
"""
from __future__ import annotations

import json
import re
import sys
import unittest

from harness_lib import REPO, run_harness

WORKFLOW = REPO / "dot_t3/workflows/coordinator-clear.ts"

# The pure helpers: the busy rule, the prompt and note checks, the scratch bypass, the skip count, the brief and the flag reader.
HELPERS_JS = r"""
runScenario(async () => {
  const { spawn } = require('node:child_process');
  const C = coordinatorClearMod;
  const CO = 'mcp:test-coordinator';
  const M = '[coordinator-clear:t3run-9]';
  const snapOf = (over = {}, messages = []) => ({ thread: { threadId: CO, status: 'completed', activeRunId: null, latestRunId: 'run-2', runCount: 2, pendingRequestCount: 0, blockedOnThreadWait: false, pendingBackgroundTasks: [], providerInstanceId: 'coordinator', model: 'claude-opus-5-5', ...over }, messages });
  const stateOf = (over = {}, messages = []) => C.parseThreadState(JSON.stringify(snapOf(over, messages))).state;

  // busy: each working status, then each of the other four reasons
  for (const st of ['queued', 'preparing', 'starting', 'running', 'waiting']) same(C.isThreadBusy(stateOf({ status: st })), true, `status ${st} is busy`);
  for (const st of ['completed', 'idle']) same(C.isThreadBusy(stateOf({ status: st })), false, `status ${st} is idle`);
  same(C.isThreadBusy(stateOf({ activeRunId: 'run-3' })), true, 'an active run is busy');
  same(C.isThreadBusy(stateOf({ pendingRequestCount: 1 })), true, 'a pending request is busy');
  same(C.isThreadBusy(stateOf({ blockedOnThreadWait: true })), true, 'a wait on another thread is busy');
  same(C.isThreadBusy(stateOf({ pendingBackgroundTasks: [{ id: 'bg-1' }] })), true, 'a background task still out is busy');
  same(C.isThreadBusy(stateOf()), false, 'a settled thread is idle');

  // parsing `t3 thread show`
  same(C.parseThreadState(JSON.stringify(snapOf({ pendingBackgroundTasks: [{ id: 'bg-1' }, { id: 'bg-2' }] }))).state.pendingBackgroundTasks, 2, 'background tasks are counted');
  same(C.parseThreadState('not json').ok, false, 'output that is not JSON is not a state');
  same(C.parseThreadState(JSON.stringify({ messages: [] })).ok, false, 'output with no thread is not a state');

  // the prompt: the last non-assistant message, and whether a turn came after the note
  const withPrompt = stateOf({}, [{ role: 'system', runId: 'run-1', text: `${M} update` }, { role: 'assistant', runId: 'run-1', text: 'STATE updated' }]);
  same(C.lastPrompt(withPrompt).role, 'system', 'an assistant reply after the prompt is not the last prompt');
  same(C.noTurnAfterNote(withPrompt, M), true, 'the update prompt is the last prompt: no turn after the note');
  const afterNote = stateOf({}, [{ role: 'system', runId: 'run-1', text: `${M} update` }, { role: 'assistant', runId: 'run-1', text: 'ok' }, { role: 'user', runId: 'run-2', text: 'Michael: hi' }]);
  same(C.noTurnAfterNote(afterNote, M), false, 'a user turn after the note is a turn after the note');
  same(C.noTurnAfterNote(stateOf({}, []), M), false, 'no prompt at all is not a clear');

  // the fresh turn: found on a run after the update turn, and only as a prompt
  const fresh = `${M} Fresh start after the scheduled context clear.`;
  const landed = stateOf({ runCount: 3 }, [{ role: 'system', runId: 'run-1', text: `${M} update` }, { role: 'user', runId: 'run-3', text: fresh }]);
  same(C.freshRunId(landed, fresh, 2), 'run-3', 'the fresh message is found on its run');
  same(C.freshRunId(landed, fresh, 3), undefined, 'a run count that has not gone up is not the fresh turn');
  same(C.freshRunId(stateOf({ runCount: 3 }, [{ role: 'assistant', runId: 'run-3', text: fresh }]), fresh, 2), undefined, 'the assistant echoing it does not count');
  same(C.freshRunId(stateOf({ runCount: 3 }, [{ role: 'user', runId: '', text: fresh }]), fresh, 2), undefined, 'a matching message with no run id has not landed');

  // the note: missing, stale, empty, too long, ok (its mtime set by the test)
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'coord-helpers-'));
  const f = path.join(dir, 'STATE.md');
  const NOW = Date.now();
  const put = (text, ms) => { fs.writeFileSync(f, text); const t = new Date(ms); fs.utimesSync(f, t, t); };
  same(C.checkStateFile(f, 0).reason, 'missing', 'no note is missing');
  put('# old\n', NOW - 5000);
  same(C.checkStateFile(f, NOW).reason, 'stale', 'a note not newer than before the update is stale');
  put('', NOW + 5000);
  same(C.checkStateFile(f, NOW).reason, 'empty', 'an empty note is empty');
  put('## Thread ids\n' + '- a line\n'.repeat(60), NOW + 5000);
  same(C.checkStateFile(f, NOW).reason, 'too-long', 'a note of 61 lines is too long');
  put('## Thread ids\n' + '- a line\n'.repeat(59), NOW + 5000);
  same([C.checkStateFile(f, NOW).ok, C.checkStateFile(f, NOW).lines], [true, 60], 'a note of exactly 60 lines passes');
  // open work: only four parts may stand in the note, and the reason names the others and the board
  const partsOf = (...parts) => ['# Coordinator State (rewritten)', ...parts.flatMap((part) => [`## ${part}`, '- a line'])].join('\n') + '\n';
  put(partsOf('Standing instructions (the owner, in chat)', 'Unsent FYIs (since 06:16Z)', 'Held threads', 'Thread ids'), NOW + 5000);
  same(C.checkStateFile(f, NOW).ok, true, 'a note with only the four parts passes');
  for (const part of ['Conversations in flight', 'In flight', 'Later', 'Held threads and work in flight']) {
    put(partsOf('Standing instructions', part), NOW + 5000);
    const got = C.checkStateFile(f, NOW);
    same([got.reason, got.detail], ['open-work', `## ${part}: Open work does not belong in the note. Put it on the board with plane-item, in the owner's words.`], `a note with the part "${part}" is refused`);
  }
  // outside those parts only the title and blank lines may stand, whatever the loose text looks like
  const top = '# Coordinator State\n\n';
  const parts = '## Standing instructions\n- **Rule:** text\n  more of it\n1. He said:\n* so it goes\n\n## Held threads\nNone.\n';
  put(top + parts, NOW + 5000);
  same(C.checkStateFile(f, NOW).ok, true, 'list items in an allowed part are not judged');
  for (const [note, named] of [
    [top + 'Conversations in flight: change 3 waits\n' + parts, 'Conversations in flight: change 3 waits'],
    [top + 'Last daily look: 2026-12-24T17:00Z\n' + parts, 'Last daily look: 2026-12-24T17:00Z'],
    [top + '**In flight:** change 3\n' + parts, '**In flight:** change 3'],
    [top + 'Conversations in flight\n- change 3\n' + parts, 'Conversations in flight, - change 3'],
    ['# Conversations in flight\n- change 3 waits\n' + parts, '- change 3 waits'],
    [top + '# In flight\n' + parts, '# In flight'],
    [top + parts + '# In flight\n- change 3\n', '# In flight'],
    [top + parts + '### In flight\n- change 3\n', '### In flight'],
    [top + parts + '**Conversations in flight:**\n- change 3\n', '**Conversations in flight:**'],
    [top + parts + 'In flight: change 3\n', 'In flight: change 3'],
    [top, 'none of the four parts'],
    ['- change 3\n', '- change 3'],
    [top + 'a\nb\nc\nd\n' + parts, 'a, b, c'],
    [top + 'x'.repeat(200) + '\n' + parts, 'x'.repeat(60)],
  ]) {
    put(note, NOW + 5000);
    const got = C.checkStateFile(f, NOW);
    same([got.reason, got.detail], ['open-work', `${named}: Open work does not belong in the note. Put it on the board with plane-item, in the owner's words.`], `refused: ${named}`);
  }
  same([C.countLines(''), C.countLines('a\nb\n'), C.countLines('a\nb')], [0, 2, 2], 'lines are counted with or without the last newline');

  // the scratch bypass: a scratch thread and note only, real paths compared, fails closed on an unknown real thread
  const real = path.join(dir, 'real');
  fs.mkdirSync(real);
  const realState = path.join(real, 'STATE.md');
  const link = path.join(dir, 'link');
  fs.symlinkSync(real, link);
  const scratch = { allowScratchWhenDisabled: true, threadId: 'mcp:scratch-1', statePath: path.join(dir, 'scratch', 'STATE.md') };
  same(C.isScratchBypassAllowed(scratch, 'mcp:real-1', realState), true, 'a scratch thread and note may run while the switch is off');
  same(C.isScratchBypassAllowed({ ...scratch, allowScratchWhenDisabled: false }, 'mcp:real-1', realState), false, 'without the flag there is no bypass');
  same(C.isScratchBypassAllowed(scratch, '', realState), false, 'an unknown real thread fails closed');
  same(C.isScratchBypassAllowed({ ...scratch, threadId: 'mcp:real-1' }, 'mcp:real-1', realState), false, 'naming the real thread is no bypass');
  same(C.isScratchBypassAllowed({ ...scratch, threadId: 'real-1' }, 'mcp:real-1', realState), false, 'the mcp: prefix does not hide the real thread');
  same(C.isScratchBypassAllowed({ ...scratch, statePath: path.join(link, 'STATE.md') }, 'mcp:real-1', realState), false, 'the real note reached through a symlink is the real note');
  same(C.canonicalPath(path.join(link, 'STATE.md')), C.canonicalPath(realState), 'a symlinked path resolves to the real one');
  same(C.isScratchBypassAllowed({ ...scratch, statePath: '' }, 'mcp:real-1', realState), false, 'no note path is no bypass');
  same(C.isScratchBypassAllowed(undefined, 'mcp:real-1', realState), false, 'no payload is no bypass');

  // the skip count: consecutive skips, a clear breaks the run, a dry run and the alert and other rows do not count
  const row = (outcome, extra = {}) => ({ workflow: 'coordinator-clear', outcome, threadId: CO, ...extra });
  same(C.countConsecutiveSkips([row('coordinator-clear-skipped', { reason: 'busy' }), row('coordinator-clear-skipped', { reason: 'stale' })], CO), 2, 'two skips in a row count two');
  same(C.countConsecutiveSkips([row('coordinator-clear-skipped', { reason: 'busy' }), row('coordinator-cleared'), row('coordinator-clear-skipped', { reason: 'stale' })], CO), 1, 'a clear breaks the run');
  same(C.countConsecutiveSkips([row('coordinator-clear-skipped', { reason: 'busy' }), row('coordinator-clear-skipped', { reason: 'dry-run' })], CO), 1, 'a dry run is not a skip');
  same(C.countConsecutiveSkips([row('coordinator-clear-skipped', { reason: 'busy' }), row('coordinator-clear-stalled-failed'), row('skipped-disabled')], CO), 1, 'the alert and other rows are passed over');
  same(C.countConsecutiveSkips([row('coordinator-clear-skipped', { reason: 'busy' }), row('coordinator-clear-skipped', { reason: 'busy', threadId: 'mcp:other' })], CO), 1, 'a skip on another thread is not counted');
  same(C.lastClearedRunCount([row('coordinator-cleared', { runCount: 7 }), row('coordinator-clear-skipped', { reason: 'busy' })], CO), 7, 'the last clear sets the turn count');
  same(C.lastClearedRunCount([], CO), undefined, 'no clear yet: no turn count');

  // the briefs: the update names the marker and the cap; the helper names every busy reason, the fresh flag and its request id
  const ub = C.buildUpdateBrief('/x/STATE.md', 't3run-9');
  same(/conversations in flight/i.test(ub), false, 'the update brief asks for no open work');
  same(/daily look/i.test(ub), false, 'nor for the time of a daily look');
  for (const part of [M, 'plane-item', "in the owner's words", 'at most 60 lines', 'STATE updated', 'under `## Unsent FYIs`']) same(ub.includes(part), true, `the update brief says: ${part}`);
  same(C.buildFreshContextMessage('/x/STATE.md', 't3run-9').includes('seats/coordinator.md'), true, 'the fresh message sends the Coordinator to its playbook');
  const sb = C.buildSendBrief('Haiku 5.5 xhigh (via Claude Code)', CO, 't3run-9', M, fresh);
  if (sb.split('\n')[1] !== 'Job: checks') throw new Error('no job line');
  for (const word of ['queued', 'preparing', 'starting', 'running', 'waiting', 'activeRunId is not null', 'pendingRequestCount is above 0', 'blockedOnThreadWait is true', 'pendingBackgroundTasks is not empty', 'freshContext true', 'clientRequestId "coordinator-clear-t3run-9"']) same(sb.includes(word), true, `the helper's pre-send check names: ${word}`);

  // the flag reader: read-only, and a run id that is not a plain id is refused before any query
  const db = path.join(dir, 'runs.sqlite');
  execFileSync('sqlite3', [db, "CREATE TABLE orchestration_v2_projection_runs (run_id TEXT PRIMARY KEY, payload_json TEXT); INSERT INTO orchestration_v2_projection_runs VALUES ('run-3', '{\"freshContext\":true}'); INSERT INTO orchestration_v2_projection_runs VALUES ('run-4', '{}');"]);
  process.env.COORDINATOR_CLEAR_DB = db;
  same(await C.freshFlag('run-3'), '1', 'a fresh-context run reads 1');
  same(await C.freshFlag('run-4'), '', 'a run without the flag reads empty');
  same(await C.freshFlag('run-9'), '', 'an unknown run reads empty');
  same(await C.freshFlag("run'x"), 'unreadable', 'a run id with a quote is refused');
  // a write lock held by another process: the read waits out the busy timeout (3 s), then says "unreadable". No timer here: the lock is held
  // until the test's own SQL prints, and released by the test after the read has returned.
  const lock = spawn('sqlite3', [db]);
  let lockOut = '';
  const locked = new Promise((r) => lock.stdout.on('data', (d) => { lockOut += d; if (lockOut.includes('locked')) r(); }));
  const closed = new Promise((r) => lock.on('close', r));
  lock.stdin.write("BEGIN EXCLUSIVE;\nSELECT 'locked';\n");
  await locked;
  same(lockOut.includes('locked'), true, 'the test holds a write lock on the database');
  same(await C.freshFlag('run-3'), 'unreadable', 'a read against a write lock that does not clear says so, after the busy timeout');
  lock.stdin.end('COMMIT;\n');
  await closed;
  process.env.COORDINATOR_CLEAR_DB = path.join(dir, 'missing.sqlite');
  same(await C.freshFlag('run-3'), 'unreadable', 'a database that cannot be read says so');
  console.log(JSON.stringify({ ok: true }));
});
"""

# The workflow, run through the stand-in. Each case is one run of the workflow against a fresh scripted thread and note.
CASES_JS = r"""
runScenario(async () => {
  const CO = 'mcp:test-coordinator';
  const WF = 'coordinator-clear';
  const scenRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'coord-clear-run-'));
  const fakeSource = "const fs = require('node:fs'); const path = require('node:path');\n" +
    "const dir = process.env.COORD_FAKE_DIR; const f = path.join(dir, 'script.json');\n" +
    "const s = JSON.parse(fs.readFileSync(f, 'utf8')); const i = Math.min(s.i, s.states.length - 1);\n" +
    "s.i += 1; fs.writeFileSync(f, JSON.stringify(s)); process.stdout.write(JSON.stringify(s.states[i]));\n";
  const savedReply = script.reply;
  const savedFails = script.fails;
  const savedBin = process.env.ASK_OWNER_T3_BIN;

  async function runCase(c) {
    const dir = fs.mkdtempSync(path.join(scenRoot, 'case-'));
    const statePath = path.join(dir, 'STATE.md');
    if (c.oldNote !== undefined) {
      fs.writeFileSync(statePath, c.oldNote);
      const old = new Date(Date.now() - 3600_000);
      fs.utimesSync(statePath, old, old);
    }
    const savedPath = `${statePath}.unsent`;
    if (c.saved !== undefined) fs.writeFileSync(savedPath, c.saved);
    for (const name of c.folders ?? []) fs.mkdirSync(path.join(dir, name));   // no file can be read or written under this name, for root too
    const turnWrites = () => {
      if (c.note !== undefined) fs.writeFileSync(statePath, c.note);
      if (c.breaks) fs.mkdirSync(path.join(dir, c.breaks));
    };
    fs.writeFileSync(path.join(dir, 't3.js'), fakeSource);
    const bin = path.join(dir, 't3');
    fs.writeFileSync(bin, `#!/bin/sh\nCOORD_FAKE_DIR='${dir}' exec '${process.execPath}' '${path.join(dir, 't3.js')}'\n`, { mode: 0o755 });
    const db = path.join(dir, 'runs.sqlite');
    const runRows = Object.entries(c.flags ?? {}).map(([id, on]) => `INSERT INTO orchestration_v2_projection_runs VALUES ('${id}', '${on ? '{"freshContext":true}' : '{}'}');`).join(' ');
    execFileSync('sqlite3', [db, `CREATE TABLE orchestration_v2_projection_runs (run_id TEXT PRIMARY KEY, payload_json TEXT); ${runRows}`]);

    process.env.ASK_OWNER_T3_BIN = bin;
    process.env.COORDINATOR_CLEAR_DB = db;
    process.env.STEWARD_HOSTNAME = c.host ?? 'omarchy';
    if (c.switchOff) process.env.STEWARD_COORDINATOR_CLEAR = '0';
    else delete process.env.STEWARD_COORDINATOR_CLEAR;
    process.env.AGENT_COORDINATOR_THREAD_ID = c.real ?? CO;
    process.env.SEAT_MODELS_PATH = c.models ?? modelsPath;

    // the scripted thread: what `t3 thread show` returns, read by the workflow in turn
    let runs = 1;
    let msgs = [{ role: 'user', runId: 'run-1', text: 'Michael: an earlier chat' }, { role: 'assistant', runId: 'run-1', text: 'Done.' }];
    const snap = (over = {}) => ({ thread: { threadId: CO, status: 'completed', activeRunId: null, latestRunId: `run-${runs}`, runCount: runs, pendingRequestCount: 0, blockedOnThreadWait: false, pendingBackgroundTasks: [], providerInstanceId: 'coordinator', model: 'claude-opus-5-5', ...over }, messages: msgs.slice(-20) });
    const busy = () => snap({ status: 'running', activeRunId: 'run-busy', ...(c.busyOver ?? {}) });
    const setStates = (states) => fs.writeFileSync(path.join(dir, 'script.json'), JSON.stringify({ states, i: 0 }));
    // reads: `allBusy` is four busy reads (the idle check's whole budget); otherwise `busyReads` busy reads, then idle
    if (c.allBusy) setStates([busy(), busy(), busy(), busy()]);
    else setStates([...Array(c.busyReads ?? 0).fill(busy()), snap()]);

    script.fails = (n) => {
      if (n === 'update-state' && c.updateFails) {
        turnWrites();
        return 'the update turn failed on purpose';
      }
      return n === 'send-fresh-context' && c.sendFails ? 'the helper turn failed on purpose' : null;
    };
    const updateTurn = (marker) => {
      runs += 1;
      msgs.push({ role: 'system', runId: `run-${runs}`, text: `${marker} Scheduled context clear: write your hand-over note now, before the clear.` });
      msgs.push({ role: 'assistant', runId: `run-${runs}`, text: 'STATE updated' });
      turnWrites();
      if (c.userAfterUpdate) { runs += 1; msgs.push({ role: 'user', runId: `run-${runs}`, text: 'Michael: hello' }); }
      setStates([snap()]);
      return 'STATE updated';
    };
    script.reply = (n, opts) => {
      if (n === 'update-state') return updateTurn(opts.brief.match(/\[coordinator-clear:[^\]]+\]/)[0]);
      if (n === 'send-fresh-context') {
        if (c.helper === 'skipped') return { status: 'skipped', detail: 'new turn or busy during helper startup' };
        if (c.helper === 'sent-not-landed') return { status: 'sent', detail: 'sent' };
        const fresh = /.*Fresh start after the scheduled context clear.*\nJob: checks\nSeat: Coordinator/.exec(opts.brief)[0];
        runs += 1;
        msgs.push({ role: 'user', runId: `run-${runs}`, text: fresh });
        setStates([snap()]);
        return { status: 'sent', detail: 'sent' };
      }
      throw new Error(`unexpected agent ${n}`);
    };

    const before = logRows().length;
    const payload = c.noThread ? { statePath } : { threadId: CO, statePath };
    Object.assign(payload, c.payload ?? {});
    script.replayJournal = c.replay ?? null;
    // The rewrite ended before the code was replaced: its turn is over and T3 hands back the recorded result.
    if (c.updateDone) script.agentReplay = { 'update-state': { outcome: 'done', value: updateTurn('[coordinator-clear:before]'), thread: { threadId: CO } } };
    const r = await runAsync(WF, payload);
    script.replayJournal = script.agentReplay = null;
    const rows = logRows().slice(before).filter((x) => x.workflow === WF);
    const reads = JSON.parse(fs.readFileSync(path.join(dir, 'script.json'), 'utf8')).i;
    const text = (f) => (fs.existsSync(f) && fs.statSync(f).isFile() ? fs.readFileSync(f, 'utf8') : null);
    const notices = rows.filter((x) => x.action === 'notice-check').map((x) => [x.outcome, x.kept, x.restored, x.unsettled]);
    return { outcome: r.result.outcome, calls: r.calls, rows: rows.filter((x) => x.action !== 'notice-check'), notices, note: text(statePath), saved: text(savedPath), reads, runId: r.runId, journal: script.journal };
  }

  const LINES = (n) => '## Thread ids\n' + '- a line\n'.repeat(n - 1);
  const NOTE = '# Coordinator State\n## Standing instructions\n- Michael: standing rule\n- None.\n';
  const names = (r) => r.calls.map((x) => x.name);
  const outcomes = (r) => r.rows.map((x) => x.outcome);
  // why a run stopped: the reason on its first skip row, else the outcome of its first row (a failure, a config failure, a disabled run, a clear)
  const reasonOf = (r) => { const skip = r.rows.find((x) => x.outcome === 'coordinator-clear-skipped'); return skip ? skip.reason : (r.rows[0] ? r.rows[0].outcome : ''); };
  let cases = 0;

  // 1. the clear: every check passes, the update turn and one fresh send, one row with its numbers
  const ok = await runCase({ note: NOTE, flags: { 'run-3': true } }); cases += 1;
  same(ok.outcome, 'coordinator-cleared', 'a clear: the outcome');
  same(names(ok), ['update-state', 'send-fresh-context'], 'a clear: an update turn, then one fresh send');
  same(ok.calls[0].opts.thread.threadId, CO, 'a clear: the update turn continues the Coordinator thread');
  // Observed on the live Coordinator thread (mcp:73124055): 1,508 completed turns read from statev2.sqlite on 9 Dec 2026,
  // p50 16 s, p90 53 s, p99 153 s, max 766 s, none over 900 s (the numbers coordinator-clear.ts quotes). Those turns are all kinds, not only clears,
  // and no clear has run yet, so 15 minutes is the observed maximum plus margin, not a measured clear.
  same(ok.calls[0].opts.timeout, '15 minutes', 'a clear: the update turn has 15 minutes');
  same(ok.calls[1].opts.project.endsWith('.t3/scratch'), true, 'a clear: the helper runs in the scratch project');
  same(ok.calls[1].opts.model, { instanceId: seatModels.builder.instanceId, model: seatModels.builder.model, options: seatModels.builder.options }, 'a clear: the helper runs on the builder seat with its options (effort xhigh)');
  same(outcomes(ok), ['coordinator-cleared'], 'a clear: one row');
  const row = ok.rows[0];
  same([row.lines, row.runCount, row.run, row.freshRunId, row.turnsSinceLastClear], [4, 3, ok.runId, 'run-3', null], 'a clear: the row carries lines, run count, run, fresh run and turns since the last clear (none yet)');
  same(typeof row.duration_ms, 'number', 'a clear: the row carries duration_ms');

  // 2. the note checks: each skip names its reason, and no fresh send follows
  const stale = await runCase({ oldNote: '# old\n' }); cases += 1;
  same([stale.outcome, reasonOf(stale)], ['coordinator-clear-skipped', 'stale'], 'a note not rewritten is stale');
  same(names(stale), ['update-state'], 'a stale note: no fresh send');
  const stall = await runCase({ oldNote: '# old\n' }); cases += 1;
  same(outcomes(stall), ['coordinator-clear-skipped', 'coordinator-clear-stalled-failed'], 'a second skip in a row raises the stall alert');
  same(stall.rows[1].consecutiveSkips, 2, 'the stall alert says how many skips in a row');
  const missing = await runCase({}); cases += 1;
  same(reasonOf(missing), 'missing', 'no note at all is missing');
  const empty = await runCase({ note: '' }); cases += 1;
  same(reasonOf(empty), 'empty', 'an empty note is empty');
  const long = await runCase({ note: LINES(61) }); cases += 1;
  same([reasonOf(long), long.rows[0].lines], ['too-long', 61], 'a note of 61 lines is too long');
  same(names(long), ['update-state'], 'a note too long: no fresh send');
  const open = await runCase({ note: NOTE + '## In flight\n- a promise\n' }); cases += 1;
  same([open.outcome, names(open), open.rows[0].reason], ['coordinator-clear-skipped', ['update-state'], 'open-work'], 'a note with open work: no fresh send');
  const alert = open.rows.find((x) => x.outcome === 'coordinator-clear-stalled-failed');
  same([open.rows[0].detail, alert.reason].map((text) => /In flight: Open work .* board/.test(text)), [true, true], 'the skip and the alert the Coordinator gets say what to move, and where');

  // 3. busy: the idle check reads 4 times, every reason counts, then the update turn is never started
  const allBusy = await runCase({ allBusy: true }); cases += 1;
  same([allBusy.outcome, allBusy.reads, names(allBusy)], ['coordinator-clear-skipped', 4, []], 'a thread busy on all four checks is skipped with no turn started');
  same(reasonOf(allBusy), 'busy', 'the skip says busy');
  const blocked = await runCase({ allBusy: true, busyOver: { status: 'completed', activeRunId: null, blockedOnThreadWait: true } }); cases += 1;
  same([blocked.outcome, reasonOf(blocked)], ['coordinator-clear-skipped', 'busy'], 'a thread waiting on another thread is busy');
  const background = await runCase({ allBusy: true, busyOver: { status: 'completed', activeRunId: null, pendingBackgroundTasks: [{ id: 'bg-1' }] } }); cases += 1;
  same([background.outcome, reasonOf(background)], ['coordinator-clear-skipped', 'busy'], 'a thread with a background task out is busy');
  const queued = await runCase({ allBusy: true, busyOver: { status: 'queued', activeRunId: null } }); cases += 1;
  same([queued.outcome, reasonOf(queued)], ['coordinator-clear-skipped', 'busy'], 'a queued thread is busy');
  const retry = await runCase({ busyReads: 2, note: NOTE, flags: { 'run-3': true } }); cases += 1;
  same(retry.outcome, 'coordinator-cleared', 'a thread that goes idle on a later check is cleared');

  // 4. a turn after the note, a failed update, a helper that skips, a helper that says sent but nothing landed, a helper that fails
  const after = await runCase({ note: NOTE, userAfterUpdate: true }); cases += 1;
  same([after.outcome, reasonOf(after)], ['coordinator-clear-skipped', 'turn-after-note'], 'a turn after the note skips the clear');
  same(names(after), ['update-state'], 'a turn after the note: no fresh send');
  const upd = await runCase({ updateFails: true }); cases += 1;
  same([upd.outcome, reasonOf(upd)], ['coordinator-clear-skipped', 'update-turn-failed'], 'a failed update turn skips the clear');
  const skipped = await runCase({ note: NOTE, helper: 'skipped', flags: { 'run-3': true } }); cases += 1;
  same([skipped.outcome, reasonOf(skipped)], ['coordinator-clear-skipped', 'turn-after-note'], 'a helper that finds a new turn skips the clear');
  const notLanded = await runCase({ note: NOTE, helper: 'sent-not-landed' }); cases += 1;
  same(notLanded.outcome, 'coordinator-clear-failed', 'a helper that says sent with nothing landed is a failure');
  same(notLanded.rows[0].detail.includes('did not land'), true, 'the failure says the fresh turn did not land');
  const helperFailed = await runCase({ note: NOTE, sendFails: true }); cases += 1;
  same(helperFailed.outcome, 'coordinator-clear-failed', 'a helper that fails is a failure');

  // 5. the flag: a landed turn T3 did not record as fresh is a failure, and the row says why
  const unflagged = await runCase({ note: NOTE, flags: {} }); cases += 1;
  same(unflagged.outcome, 'coordinator-clear-failed', 'a fresh turn T3 did not record as fresh is a failure');
  same(unflagged.rows[0].detail.includes('freshContext flag: none'), true, 'the row names the missing flag');

  // 6. dry run: the update and every check run, the fresh send does not
  const dry = await runCase({ note: NOTE, payload: { dryRun: true }, flags: { 'run-3': true } }); cases += 1;
  same([dry.outcome, reasonOf(dry), names(dry)], ['coordinator-clear-skipped', 'dry-run', ['update-state']], 'a dry run stops before the fresh send');

  // 7. config and target: a bad seat file starts no turn; no thread starts no turn
  const badModels = await runCase({ note: NOTE, models: '/nonexistent/models.json' }); cases += 1;
  same([badModels.outcome, names(badModels), outcomes(badModels)], ['config-failed', [], ['config-failed']], 'an unreadable seat file fails before any turn');
  const noThread = await runCase({ noThread: true, real: '' }); cases += 1;
  same([noThread.outcome, names(noThread), reasonOf(noThread)], ['coordinator-clear-skipped', [], 'no-coordinator-thread'], 'no Coordinator thread: skipped, no turn');

  // 8. the switch and the scratch bypass: off means off, except a scratch thread and note that are not the real ones
  const off = await runCase({ switchOff: true, note: NOTE }); cases += 1;
  same([off.outcome, names(off)], ['skipped-disabled', []], 'the switch off: nothing runs');
  same([off.rows[0].run, typeof off.rows[0].duration_ms, off.rows[0].detail.includes('STEWARD_COORDINATOR_CLEAR=0')], [off.runId, 'number', true], 'the switch-off row carries the run, the duration and the switch');
  const scratch = await runCase({ switchOff: true, note: NOTE, flags: { 'run-3': true }, payload: { allowScratchWhenDisabled: true, threadId: 'mcp:scratch-thread' } }); cases += 1;
  same([scratch.outcome, names(scratch)], ['coordinator-cleared', ['update-state', 'send-fresh-context']], 'the switch off: a scratch thread and note still run');
  const realBypass = await runCase({ switchOff: true, note: NOTE, payload: { allowScratchWhenDisabled: true, threadId: CO } }); cases += 1;
  same([realBypass.outcome, names(realBypass)], ['skipped-disabled', []], 'the switch off: the real Coordinator is never a bypass');
  const unknownReal = await runCase({ switchOff: true, note: NOTE, real: '', payload: { allowScratchWhenDisabled: true, threadId: 'mcp:scratch-thread' } }); cases += 1;
  same([unknownReal.outcome, names(unknownReal)], ['skipped-disabled', []], 'the switch off and no known real thread: the bypass fails closed');
  const otherHost = await runCase({ host: 'agent-host', note: NOTE }); cases += 1;
  same([otherHost.outcome, names(otherHost)], ['skipped-disabled', []], 'a host the approval does not list runs nothing');

  // 9. the notices for the owner: each leaves the note only when its words stand in a message Main posted. The heading carries words, as the Coordinator really adds.
  const oldNote = '## Unsent FYIs (for the owner)\n- A small update.\n- Another update.\n';
  const lostOne = '## Unsent FYIs (since 06:16Z)\n- Another update.\n- A new one.\n## Thread ids\n- None.\n';
  const putBack = lostOne.replace('- A new one.\n', '- A new one.\n- A small update.\n');
  const both = '\n## Unsent FYIs\n- A small update.\n- Another update.\n';   // STATE.md.unsent
  const flags = { 'run-3': true };
  const C = coordinatorClearMod;
  const two = ['A small update.', 'Another update.'];
  const [first, second] = two;
  const noteDir = fs.mkdtempSync(path.join(scenRoot, 'shown-'));
  const noteFile = path.join(noteDir, 'STATE.md');
  // The reader, on a database T3 made: `made-background-done` holds two answers of its agent and two messages to it, `made-running` one message to it.
  const readSince = (thread, at) => C.postedSince(thread, Date.parse(at));
  process.env.COORDINATOR_CLEAR_DB = t3MadeDb();
  for (const [thread, at, expected, name] of [
    ['made-background-done', '2026-12-22T17:16:00.000Z', ['ok', 'ok'], 'only what the agent posted counts, not what it was sent'],
    ['made-background-done', '2026-12-22T17:16:11.704Z', ['ok'], 'a message posted at the very time that counts'],
    ['made-background-done', '2026-12-22T17:16:11.705Z', [], 'a message posted before the time that counts'],
    ['made-running', '2026-12-22T17:16:00.000Z', [], 'what other threads posted does not count'],
  ]) same(await readSince(thread, at), expected, name);
  process.env.COORDINATOR_CLEAR_DB = path.join(noteDir, 'missing.sqlite');
  same(await readSince('made-background-done', '2026-12-22T17:16:00.000Z'), [], 'when T3 cannot be read, nothing counts as posted');

  const saveWith = (posted, { note = oldNote, saved } = {}) => {
    fs.rmSync(`${noteFile}.unsent`, { force: true });
    if (saved) fs.writeFileSync(`${noteFile}.unsent`, saved);
    fs.writeFileSync(noteFile, note);
    const result = C.saveNotices(noteFile, posted);
    return [result.status, result.keep, result.shown, fs.existsSync(`${noteFile}.unsent`)];
  };
  const ALL = ['all-shown', [], two, false], NONE = ['none-shown', two, [], true], SECOND = ['some-shown', [first], [second], true];
  const list = `**2 notes from the Coordinator**  \n- ${first}  \n- ${second}\n`;
  const without = '## Unsent FYIs\n- Another update.\n';   // the note lost the first notice, which an earlier run had saved
  same(C.saveNotices(noteFile, [list]), { status: 'none', keep: [], shown: [] }, 'no note yet');
  for (const [name, posted, expected, over] of [
    ['both in one message', [list], ALL],
    ['each in a message of its own', [`- ${first}`, `And: ${second} Good.`], ALL],
    ['other spaces and line breaks', ['A small\n  update. Another\tupdate.'], ALL],
    ['one left out', [`- ${second}`], SECOND],
    ['one in other words', [`- A small, new update.\n- ${second}`], SECOND],
    ['one cut short', [`- A small\n- ${second}`], SECOND],
    ['one broken over two messages', ['A small', 'update.', second], SECOND],
    ['printed for Main, but not posted', ['You have two notes.'], NONE],
    ['no message at all', [], NONE],
    ['one added after the showing', [list], ['some-shown', ['Added later.'], two, true], { note: oldNote + '- Added later.\n' }],
    ['a saved one that was not posted', [second], SECOND, { saved: both, note: without }],
    ['a saved one that was posted, and its file goes', [list], ALL, { saved: both, note: without }],
  ]) same(saveWith(posted, over), expected, name);

  const said = (keep, shown) => C.buildUpdateBrief(noteFile, 't3run-9', keep, shown).split('\n').filter((line) => /^- |^Main /.test(line)).map((line) => line.slice(0, 18));
  same(said([], two), ['Main has shown the', '- A small update.', '- Another update.'], 'the Coordinator is told what the owner was shown');
  same(said(two, []), ['Main is not known ', '- A small update.', '- Another update.'], 'and what it must copy');
  same(said([two[0]], [two[1]]), ['Main is not known ', '- A small update.', 'Main has shown the', '- Another update.'], 'and both when one was shown');
  same(said([], []), [], 'and nothing when there are no notices');

  const got = await runCase({ oldNote, note: lostOne, flags });
  same([got.outcome, got.notices, got.note, got.saved], ['coordinator-cleared', [['none-shown', 2, 1, 0]], putBack, null], 'the lost notice is put back');
  same(got.calls[0].opts.brief.includes('- A small update.\n- Another update.'), true, 'the prompt lists the notices');
  // A clear that stopped after Main showed the first notice: the note is as it was, and the saved copy holds the second. The next clear puts that one back and not the first.
  saveWith([first]);
  const cut = fs.readFileSync(`${noteFile}.unsent`, 'utf8');
  same([fs.readFileSync(noteFile, 'utf8'), cut], [oldNote, '\n## Unsent FYIs\n- Another update.\n'], 'a clear that stopped after a showing');
  const afterStop = await runCase({ oldNote: NOTE, saved: cut, note: NOTE, flags });
  same([afterStop.outcome, afterStop.note, afterStop.saved], ['coordinator-cleared', NOTE + cut.trimStart(), null], 'the next clear puts back only the notice that was not shown');

  const noNotices = await runCase({ oldNote: '## Unsent FYIs\n- None.\n', note: NOTE, flags });
  same([noNotices.outcome, noNotices.notices, noNotices.note, noNotices.saved], ['coordinator-cleared', [['none', 0, 0, 0]], NOTE, null], 'no notices, nothing to keep');
  const fits = await runCase({ oldNote, note: LINES(60), flags });
  same([fits.outcome, fits.notices], ['coordinator-cleared', [['none-shown', 2, 2, 0]]], 'the notices put back do not count toward the 60 lines');

  // A clear that stops leaves the note to the Coordinator, which still has its context. The saved copy stays until a note holds every notice.
  for (const [reason, over, unsettled] of [
    ['stale', {}, 0],
    ['empty', { note: '' }, 2],
    ['too-long', { note: LINES(61) }, 2],
    ['turn-after-note', { note: lostOne, userAfterUpdate: true }, 1],
    ['turn-after-note', { note: oldNote, userAfterUpdate: true }, 0],
    ['dry-run', { note: lostOne, payload: { dryRun: true } }, 1],
    ['update-turn-failed', { note: lostOne, updateFails: true }, 2],
    ['update-turn-failed', { updateFails: true }, 2],   // the note still holds both, but the turn may write it later
  ]) {
    const got = await runCase({ oldNote, flags, ...over });
    same([got.outcome, reasonOf(got), names(got), got.note], ['coordinator-clear-skipped', reason, ['update-state'], over.note ?? oldNote], `${reason}: the note is as the turn left it`);
    same([got.notices, got.saved], [[['none-shown', 2, 0, unsettled]], unsettled ? both : null], `${reason}: the saved copy`);
  }
  // The next run keeps the saved notices, whatever the note says now.
  const next = await runCase({ oldNote: '## Unsent FYIs\n- None.\n', saved: both, note: NOTE, flags });
  same([next.outcome, next.notices, next.note, next.saved], ['coordinator-cleared', [['none-shown', 2, 2, 0]], NOTE + both.trimStart(), null], 'the next run puts back what an earlier run could not');
  same(next.calls[0].opts.brief.includes('- A small update.\n- Another update.'), true, 'the prompt lists the saved notices');
  const firstNote = await runCase({ saved: both, note: NOTE, flags });
  same([firstNote.outcome, firstNote.notices], ['coordinator-cleared', [['none-shown', 2, 2, 0]]], 'the saved notices outlive the note itself');

  // A clear that was already running when this code arrived goes on with it: it has none of the new steps in its journal.
  const { journal } = await runCase({ note: NOTE, flags });
  const upTo = (...steps) => Object.fromEntries(steps.map((name) => [name, journal[name]]));
  const duringUpdate = await runCase({ oldNote, note: lostOne, flags, replay: upTo('check-approval', 'load-model', 'wait-for-idle') });
  same([duringUpdate.outcome, duringUpdate.notices, duringUpdate.note], ['coordinator-cleared', [['none-shown', 2, 1, 0]], putBack], 'a clear caught before its update turn protects the notices');
  const duringSend = await runCase({ oldNote, note: oldNote, flags, updateDone: true, replay: upTo('check-approval', 'load-model', 'wait-for-idle', 'check-state-file') });
  same(duringSend.calls.map((x) => [x.name, x.replayed === true]), [['update-state', true], ['send-fresh-context', false]], 'the finished rewrite does not run again');
  same([duringSend.outcome, duringSend.notices, duringSend.note, duringSend.saved], ['coordinator-cleared', [], oldNote, both], 'a clear caught before its send finishes; the copy it saved waits for the next clear');

  // A file that cannot be read or written stops the clear; nothing is lost.
  for (const [name, over, saved, turns] of [
    ['the note cannot be read', { oldNote: undefined, folders: ['STATE.md'] }, null, []],
    ['the notices cannot be saved', { folders: ['STATE.md.unsent.new'] }, null, []],
    ['the saved copy cannot be read', { folders: ['STATE.md.unsent'] }, null, []],
    ['the lost notice cannot be put back', { breaks: 'STATE.md.new' }, both, ['update-state']],
  ]) {
    const got = await runCase({ oldNote, note: lostOne, flags, ...over });
    same([got.outcome, reasonOf(got), names(got), got.saved], ['coordinator-clear-skipped', turns.length ? 'notices-not-put-back' : 'notices-not-saved', turns, saved], name);
    same(typeof got.rows[0].detail, 'string', `${name}: the row says why`);
    if (!turns.length && over.oldNote !== undefined) same(got.note, oldNote, `${name}: the note is unchanged`);
  }

  script.reply = savedReply;
  script.fails = savedFails;
  process.env.ASK_OWNER_T3_BIN = savedBin;
  console.log(JSON.stringify({ ok: true, cases }));
});
"""


# The watchdog's missed-wake rule (watchdog-scan.ts scanMissedWakes): a clear row is on time for 18 hours (1.5 periods of 12 hours), is missed after that, and is not checked on another host.
MISSED_WAKE_JS = r"""
runScenario(async () => {
  const H = 3600_000;
  const now = Date.now();
  const logPath = path.join(process.env.XDG_STATE_HOME, 'agent-ops', 'workflows.jsonl');
  const alertedPath = path.join(process.env.XDG_STATE_HOME, 'agent-ops', 'watchdog-alerted.json');
  fs.mkdirSync(path.dirname(logPath), { recursive: true });
  const missedFor = async (host, hoursAgo) => {
    process.env.STEWARD_HOSTNAME = host;
    fs.rmSync(logPath, { force: true });
    fs.rmSync(alertedPath, { force: true });
    fs.writeFileSync(logPath, JSON.stringify({ utc: new Date(now - hoursAgo * H).toISOString(), workflow: 'coordinator-clear', action: 'scheduled-run', outcome: 'coordinator-cleared', run: 'run-1', duration_ms: 1 }) + '\n');
    const found = await watchdogMod.scanCandidates(now);
    return found.details.filter((d) => d.startsWith('missed wake: coordinator-clear'));
  };
  same((await missedFor('omarchy', 17)).length, 0, 'a clear 17 hours ago is on time');
  same((await missedFor('omarchy', 19)).length, 1, 'a clear 19 hours ago is a missed wake');
  same((await missedFor('agent-host', 19)).length, 0, 'on agent-host the clear is not checked');
  process.env.STEWARD_HOSTNAME = 'agent-host';
  console.log(JSON.stringify({ ok: true }));
});
"""


class CoordinatorClearTests(unittest.TestCase):
    def test_unsent_notices_are_read_as_written(self):
        result = run_harness("clear-notices", r"""
const {parseUnsentFyis} = coordinatorClearMod;
for (const [name, note, want] of [
  ['one line for each bullet', '- outside\n## Unsent FYIs (since 06:16Z)\n- A   small\n  update.\n* Another update.\n## More\n- outside', ['A small update.', 'Another update.']],
  ['no notices', '## Unsent FYIs\n- None.\n2. None\nn/a\n', []],
  ['a notice counts whatever its bullet', '## Unsent FYIs\nA line with no bullet.\n1. One.\n2) Two.\n', ['A line with no bullet.', 'One.', 'Two.']],
  ['a line with no bullet is its own notice unless it is indented', '## Unsent FYIs\nFirst.\nSecond\n  notice.\n\nThird.\n- Fourth.\nFifth.\n', ['First.', 'Second notice.', 'Third.', 'Fourth.', 'Fifth.']],
  ['an indented first line', '## Unsent FYIs\n  First.\n- Second.\n', ['First.', 'Second.']],
]) same(parseUnsentFyis(note), want, name);
console.log(JSON.stringify({ok:true}));
""")
        self.assertTrue(result["ok"])

    def test_a_notice_is_lost_unless_the_note_holds_it_word_for_word(self):
        result = run_harness("clear-lost", r"""
const {lostNotices} = coordinatorClearMod;
const keep = ['A small update.', 'Another update.'];
for (const [name, note, want] of [
  ['both are there, in any order', '## Unsent FYIs (later)\n- Another update.\n- A  small\n  update.\n', []],
  ['one is gone', '## Unsent FYIs\n- Another update.\n', ['A small update.']],
  ['one is reworded', '## Unsent FYIs\n- A small update!\n- Another update.\n', ['A small update.']],
  ['one moved to another section', '## Unsent FYIs\n- Another update.\n## Done\n- A small update.\n', ['A small update.']],
  ['an empty note', '', keep],
]) same(lostNotices(note, keep), want, name);
same(lostNotices('', []), [], 'nothing to keep');
console.log(JSON.stringify({ok:true}));
""")
        self.assertTrue(result["ok"])

    def test_added_notices_go_at_the_end_of_the_section_in_use_and_replace_its_none_line(self):
        result = run_harness("clear-restore", r"""
const {addNotices, parseUnsentFyis} = coordinatorClearMod;
for (const [name, note, want] of [
  ['a section with words after its heading', '# S\n## Unsent FYIs (for later)\n- B.\n\n## More\n- None.\n', '# S\n## Unsent FYIs (for later)\n- B.\n- A.\n## More\n- None.\n'],
  ['no section', '# S\n- None.\n', '# S\n- None.\n## Unsent FYIs\n- A.\n'],
  ['a bulleted None', '## Unsent FYIs\n- None.\n## More\nNone.\n', '## Unsent FYIs\n- A.\n## More\nNone.\n'],
  ['a numbered None', '## Unsent FYIs\n1. None.\n', '## Unsent FYIs\n- A.\n'],
  ['a plain None', '## Unsent FYIs\nNone\n', '## Unsent FYIs\n- A.\n'],
  ['an indented first line', '## Unsent FYIs\n  B.\n', '## Unsent FYIs\n  B.\n- A.\n'],
  ['a notice that ends in None', '## Unsent FYIs\n- Faults left:\n  None.\n', '## Unsent FYIs\n- Faults left:\n  None.\n- A.\n'],
]) {
  same(addNotices(note, ['A.']), want, name);
  same(parseUnsentFyis(want), [...parseUnsentFyis(note), 'A.'], name + ': the next clear reads each notice as it was');
}
console.log(JSON.stringify({ok:true}));
""")
        self.assertTrue(result["ok"])

    def test_the_checks_that_decide_a_clear(self):
        data = run_harness("coordinator-clear-helpers", HELPERS_JS)
        self.assertTrue(data["ok"])

    def test_a_clear_runs_only_after_every_check_passes_and_every_skip_says_why(self):
        data = run_harness("coordinator-clear-run", CASES_JS)
        self.assertTrue(data["ok"])
        self.assertEqual(data["cases"], 26)

    def test_the_numbers_the_brief_fixes_are_in_the_workflow(self):
        src = WORKFLOW.read_text(encoding="utf-8")
        for needle in [
            'const UPDATE_TIMEOUT = "15 minutes";',
            "const MAX_IDLE_CHECKS = 4;",
            'envMs("COORDINATOR_CLEAR_RETRY_MS", 5 * 60_000)',
            "const MAX_STATE_LINES = 60;",
            'const BUSY_STATUSES = ["queued", "preparing", "starting", "running", "waiting"];',
            'triggers: [daily("03:00"), daily("15:00")],',
        ]:
            self.assertIn(needle, src)
        self.assertNotIn("findGapMessages", src)
        self.assertNotIn("coordinator-cleared-with-gap", src)

    def test_the_watchdog_uses_the_approved_clear_period(self):
        data = run_harness("clear-period", """
const { wakePeriods } = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
console.log(JSON.stringify(wakePeriods(fs.readFileSync(approvalsPath, 'utf8')).get('coordinator-clear')));
""")
        self.assertEqual(data["everyMs"], 12 * 3_600_000)

    def test_the_watchdog_flags_a_clear_that_stops_waking(self):
        data = run_harness("coordinator-clear-missed-wake", MISSED_WAKE_JS)
        self.assertTrue(data["ok"])

    def test_the_fake_prompt_shape_matches_a_real_capture(self):
        # tests/t3-workflows/fixtures/thread-show-workflow.json is a trimmed `t3 thread show --messages 20 --json` on a workflow-continued thread (read-only)
        capture = json.loads((REPO / "tests/t3-workflows/fixtures/thread-show-workflow.json").read_text(encoding="utf-8"))
        roles = [m["role"] for m in capture["messages"]]
        self.assertIn("system", roles, "a workflow prompt is captured as role system, not user")


if __name__ == "__main__":
    unittest.main()
