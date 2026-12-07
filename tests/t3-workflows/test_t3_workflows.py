#!/usr/bin/env python3
"""Black-box and runtime-contract tests for native ~/.t3/workflows/ (M3, M4, M6, F1.2, F1.3).

The workflows run against a strict stand-in for the T3 runtime (the PRELUDE below). It follows the rules T3's own loader enforces:
step() takes an Effect, not a function; agent() takes only the options T3 knows; an agent that continues a `thread` may not also name
`project`, `model`, `title` or `workspace`; agent.try() returns { outcome: "failed" } instead of pausing the run; step and agent names
are unique within a run. Only the agents' replies are scripted; the seat models are read from the repo's real seats/models.json by the
repo's real loader.

    python3 tests/t3-workflows/test_t3_workflows.py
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
from old_suite import pruned  # noqa: E402
import source_tree  # noqa: E402
import node_worker  # noqa: E402
import suite_receipt_fixture as SRF  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
WF_DIR = REPO / "dot_t3/workflows"
APPROVALS = REPO / "dot_config/private_agent-harness/schedule-approvals.yaml"
SEATS = REPO / "dot_local/share/agent-harness/seats"
MODELS = SEATS / "models.json"
TS_LOADER = Path(__file__).resolve().parent / "ts_loader.js"
AGENT_CHECK_DIR = REPO / "dot_local/share/agent-harness/agent_check"
PLANE_CLIENT = REPO / "dot_local/share/agent-harness/workflow_clients/plane-item.ts"
LIFECYCLE = REPO / "dot_local/share/agent-harness/workflow_clients/plane-lifecycle.ts"
SKILLS_DIR = REPO / "dot_local/share/agent-harness/canonical/skills"

EXPECTED_FILES = (
    "merge-gate.ts",
    "stewards.ts",
    "change.ts",
    "vouch.ts",
)

# name -> the trigger it registers (daily(time, options) as the stand-in prints it)
EXPECTED_STEWARDS = {
    "steward-x-list": {"kind": "daily", "t": "06:00"},
    "steward-x-list-audit": {"kind": "daily", "t": "12:00"},
    "steward-token-efficiency": {"kind": "daily", "t": "08:00"},
    "steward-token-burn-rate": {"kind": "every", "i": "30 minutes"},
    "steward-retro": {"kind": "daily", "t": "17:30"},
    "steward-retro-mistakes-report": {"kind": "daily", "t": "07:30"},
    "steward-retro-token-audit": {"kind": "daily", "t": "07:00"},
    "steward-retro-intent-replay": {"kind": "daily", "t": "08:00"},
    "steward-board-grooming": {"kind": "daily", "t": "07:00"},
    "steward-board-gaps": {"kind": "daily", "t": "07:20"},
}
LINK_RENEW = {"link-renew-daily": {"kind": "daily", "t": "05:15"}}
EXPECTED_SCHEDULED = (*EXPECTED_STEWARDS, *LINK_RENEW, "watchdog-hourly")
EXPECTED_USER_TIMERS = ("qmd-refresh", "plane-sync", "mac-backup", "mac-backup-restore-check", "agent-events", "session-cost")   # approved schedules that are systemd user timers on omarchy (kind systemd-user-timer), not T3 workflows (no model runs)
EXPECTED_SYSTEM_TIMERS = ("pve-pool01-replicate",)   # approved schedules that are system timers on another host (kind systemd-timer)
EXPECTED_SYSTEMD_TIMERS = (*EXPECTED_USER_TIMERS, *EXPECTED_SYSTEM_TIMERS)
EXPECTED_K8S_CRONJOBS = ("seedbox-sweeper", "syncthing-watch", "homelab-steward-renovate")   # approved schedules that are CronJobs in the homelab cluster (cartwmic-homelab-v2 k8s/seedbox-watch; no model runs)
REMOVED_STEWARDS = ("steward-email", "steward-backups", "steward-security", "steward-dotfiles-hygiene", "steward-alert", "steward-budget", "steward-homelab")
SEAT_NAMES = ("coordinator", "lead", "planner", "builder", "builder_small", "scout")

PRELUDE = r"""
const os = require('node:os');
const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { loadTs, inprocState: _inprocState } = require(process.argv[3]);

const wfDir = process.argv[1];
const approvalsPath = process.argv[2];
const modelsPath = process.argv[4];
const scenario = process.argv[5];

// Isolate XDG config & state so workflow executions never touch the real ~/.local/state and always see an enabled schedule-approvals.yaml.
const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 't3-wf-contract-'));
const tmpCfg = path.join(tmpRoot, 'cfg');
const tmpState = path.join(tmpRoot, 'state');
fs.mkdirSync(path.join(tmpCfg, 'agent-harness'), { recursive: true });
fs.mkdirSync(tmpState, { recursive: true });
fs.copyFileSync(approvalsPath, path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'));
process.env.XDG_CONFIG_HOME = tmpCfg;
process.env.XDG_STATE_HOME = tmpState;
process.env.STEWARD_HOSTNAME = 'agent-host'; // the shipped approvals pin the stewards to hosts: [agent-host]; the real hostname must not decide the tests
process.env.SEAT_MODELS_PATH = modelsPath;
process.env.STEWARD_THREADS_PATH = path.join(tmpRoot, 'steward-threads.json');
process.on('exit', () => { try { fs.rmSync(tmpRoot, { recursive: true, force: true }); } catch {} });

// watchdog-hourly reads the T3 server, its trace and agent-check, and calls the triage helper. Every scenario gets stand-ins for all of them,
// so no run touches the real `t3`, the real trace or OpenRouter. A scenario changes a stand-in by setting the env var again.
const binDir = path.join(tmpRoot, 'bin');
fs.mkdirSync(binDir, { recursive: true });
const triageCalls = path.join(tmpRoot, 'triage-calls.log');
const triageInput = path.join(tmpRoot, 'triage-input.json');
const agentCheckCalls = path.join(tmpRoot, 'agent-check-calls.log');
const verdictFile = path.join(tmpRoot, 'verdict.json');
const t3ListFile = path.join(tmpRoot, 't3-list.txt');
const tracePath = path.join(tmpRoot, 'server.trace.ndjson');
function fakeBin(name, body) {
  const f = path.join(binDir, name + '-' + Math.random().toString(36).slice(2, 8));
  fs.writeFileSync(f, '#!/bin/sh\n' + body + '\n', { mode: 0o755 });
  return f;
}
// A command that has to be waited for: it writes `up`, then waits until the test says `release()`, then runs `after`. A later call finds it released and does not
// wait. `running()` resolves once the first call is up.
function heldCommand(name, after) {
  const up = path.join(tmpRoot, name + '-up');   // a fifo: the open of each end waits for the other, so `running()` ends when the command has started
  const released = path.join(tmpRoot, name + '-released');
  execFileSync('mkfifo', [up]);
  return {
    bin: fakeBin(name, `[ -e '${released}' ] || echo up > '${up}'\nuntil [ -e '${released}' ]; do sleep 0.05; done\n${after}`),
    running: () => fs.promises.readFile(up),
    release: () => fs.writeFileSync(released, 'go\n'),
  };
}
const loopTurns = async (n) => { for (let i = 0; i < n; i += 1) await new Promise((resolve) => setImmediate(resolve)); };
const okVerdict = { severity: 'warn', summary: 'TRIAGE-SUMMARY-SENTINEL', recommended_action: 'investigate' };
fs.writeFileSync(verdictFile, JSON.stringify(okVerdict));
const triageOk = () => fakeBin('triage', `echo "$@" >> '${triageCalls}'\ncat > '${triageInput}'\ncat '${verdictFile}'`);
fs.writeFileSync(t3ListFile, '');
process.env.WATCHDOG_T3_LIST_FILE = t3ListFile;
process.env.WATCHDOG_T3_BIN = '/nonexistent/t3';
process.env.WATCHDOG_TRACE_PATH = tracePath;
process.env.WATCHDOG_TRIAGE_BIN = triageOk();
process.env.WATCHDOG_AGENT_CHECK_BIN = fakeBin('agent-check', `echo "$@" >> '${agentCheckCalls}'`);
// `t3 environment list --json` as the watchdog reads it (a file; no link is near its expiry unless a scenario writes one).
const t3EnvListFile = path.join(tmpRoot, 't3-env-list.json');
fs.writeFileSync(t3EnvListFile, '[]');
process.env.WATCHDOG_T3_ENV_LIST_FILE = t3EnvListFile;
process.env.PLANE_SYNC_LOG = path.join(tmpState, 'agent-ops', 'plane-sync.jsonl');

// The watchdog's thread and steward checks read T3's own sqlite database (through the real sqlite3 program), and the Kubernetes stewards (through kubectl and op).
// Every scenario gets a healthy scratch database and healthy stand-ins for kubectl and op; the scenarios of section 12 change them. No run touches ~/.t3, 1Password or a cluster.
const T3_SCHEMA = `
CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, title TEXT, updated_at TEXT NOT NULL, archived_at TEXT, deleted_at TEXT);
CREATE TABLE orchestration_v2_projection_runs (run_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, status TEXT NOT NULL, completed_at TEXT);
CREATE TABLE orchestration_v2_projection_runtime_requests (runtime_request_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, status TEXT NOT NULL);
CREATE TABLE orchestration_v2_projection_subagents (subagent_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, child_thread_id TEXT, origin TEXT NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE orchestration_v2_projection_turn_items (turn_item_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, type TEXT NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL);
`;
const sqlq = (v) => (v === null || v === undefined ? 'NULL' : `'${String(v).replace(/'/g, "''")}'`);
const minsAgo = (m) => new Date(Date.now() - m * 60_000).toISOString();
// rows: threads {id, title, ago, archived, deleted}, runs {id, thread, status, done}, requests {thread, status}, subagents {id, thread, child, origin, status, ago}, items {thread, type, status, ago}
function makeT3Db(file, rows = {}) {
  fs.rmSync(file, { force: true });
  const sql = [T3_SCHEMA];
  for (const t of rows.threads || []) sql.push(`INSERT INTO orchestration_v2_projection_threads VALUES (${sqlq(t.id)}, ${sqlq(t.title || t.id)}, ${sqlq(minsAgo(t.ago ?? 1))}, ${sqlq(t.archived ? minsAgo(5) : null)}, ${sqlq(t.deleted ? minsAgo(5) : null)});`);
  for (const r of rows.runs || []) sql.push(`INSERT INTO orchestration_v2_projection_runs VALUES (${sqlq(r.id)}, ${sqlq(r.thread)}, ${sqlq(r.status || 'running')}, ${sqlq(r.done ? minsAgo(1) : null)});`);
  for (const [i, q] of (rows.requests || []).entries()) sql.push(`INSERT INTO orchestration_v2_projection_runtime_requests VALUES ('rq${i}', ${sqlq(q.thread)}, ${sqlq(q.status)});`);
  for (const a of rows.subagents || []) sql.push(`INSERT INTO orchestration_v2_projection_subagents VALUES (${sqlq(a.id)}, ${sqlq(a.thread)}, ${sqlq(a.child ?? null)}, ${sqlq(a.origin || 'app_owned')}, ${sqlq(a.status)}, ${sqlq(minsAgo(a.ago ?? 1))});`);
  for (const [i, it] of (rows.items || []).entries()) sql.push(`INSERT INTO orchestration_v2_projection_turn_items VALUES ('ti${i}', ${sqlq(it.thread)}, ${sqlq(it.type)}, ${sqlq(it.status)}, ${sqlq(minsAgo(it.ago ?? 1))});`);
  execFileSync('sqlite3', [file], { input: sql.join('\n') });
}
// What a healthy host holds: a workflow thread open for days (never judged), a chat thread updated a minute ago, and an old idle subagent.
const healthyDbRows = () => ({
  threads: [{ id: 'workflow:old', ago: 3 * 24 * 60 }, { id: 'chat-live', ago: 1 }, { id: 'chat-done', ago: 600 }],
  runs: [{ id: 'r-wf', thread: 'workflow:old' }, { id: 'r-live', thread: 'chat-live' }, { id: 'r-done', thread: 'chat-done', status: 'completed', done: true }],
  subagents: [{ id: 'sa-idle', thread: 'chat-done', child: 'chat-done-child', origin: 'provider_native', status: 'idle', ago: 5000 }],
});
const t3DbFile = path.join(tmpRoot, 'statev2.sqlite');
// A host without the sqlite3 program fails the watchdog scenarios that read the database (the thread check then reports `unavailable`), not every scenario of this file.
try { makeT3Db(t3DbFile, healthyDbRows()); } catch (e) { console.error(`no scratch T3 database: ${e.message}`); }
process.env.WATCHDOG_T3_DB = t3DbFile;

const K8S_STEWARDS_UNDER_TEST = [['media-steward', 'StatefulSet', 'media-steward-bridge'], ['homelab-steward', 'Deployment', 'homelab-steward'], ['budget-steward', 'Deployment', 'budget-steward'], ['spotify-steward', 'Deployment', 'agent-pod']];
const k8sDir = path.join(tmpRoot, 'k8s');
fs.mkdirSync(k8sDir, { recursive: true });
const k8sCalls = path.join(tmpRoot, 'kubectl-calls.log');
const opCalls = path.join(tmpRoot, 'op-calls.log');
const opMode = path.join(tmpRoot, 'op-mode');
const KUBECONFIG_SENTINEL = 'KUBECONFIG-SECRET-SENTINEL-9f3a';
// `kubectl --kubeconfig F -n NS get KIND,pods -o json`: answers from k8s/NS.json, fails when k8s/NS.fail exists, and records the namespace, the kubeconfig's file mode and whether it holds the secret.
function k8sDoc(kind, name, o = {}) {
  const { desired = 1, ready = 1, ageMin = 600, podReady = true, phase = 'Running', restarts = 0, lastTerminatedMinAgo = null, waiting = null, noWorkload = false, jobPod = false } = o;
  const items = [];
  if (!noWorkload) items.push({ kind, metadata: { name }, spec: { replicas: desired, selector: { matchLabels: { app: name } } }, status: { readyReplicas: ready } });
  items.push({
    kind: 'Pod', metadata: { name: `${name}-0`, labels: { app: name }, creationTimestamp: minsAgo(ageMin) },
    status: { phase, conditions: [{ type: 'Ready', status: podReady ? 'True' : 'False' }], containerStatuses: [{ name: 'main', ready: podReady, restartCount: restarts, state: waiting ? { waiting: { reason: waiting } } : { running: {} }, lastState: lastTerminatedMinAgo === null ? {} : { terminated: { finishedAt: minsAgo(lastTerminatedMinAgo) } } }] },
  });
  if (jobPod) items.push({ kind: 'Pod', metadata: { name: `${name}-backup-1`, labels: { 'job-name': 'backup' }, creationTimestamp: minsAgo(900) }, status: { phase: 'Succeeded', conditions: [{ type: 'Ready', status: 'False' }], containerStatuses: [{ name: 'b', ready: false, restartCount: 0 }] } });
  return { items };
}
const setK8s = (i, o = {}) => { const [ns, kind, name] = K8S_STEWARDS_UNDER_TEST[i]; fs.rmSync(path.join(k8sDir, `${ns}.fail`), { force: true }); fs.writeFileSync(path.join(k8sDir, `${ns}.json`), JSON.stringify(k8sDoc(kind, name, { jobPod: ns === 'budget-steward', ...o }))); };
const healthyK8s = () => { K8S_STEWARDS_UNDER_TEST.forEach((_, i) => setK8s(i)); fs.writeFileSync(opMode, 'ok'); };
const failK8s = (i) => fs.writeFileSync(path.join(k8sDir, `${K8S_STEWARDS_UNDER_TEST[i][0]}.fail`), '1');
healthyK8s();
process.env.WATCHDOG_KUBECTL_BIN = fakeBin('kubectl', [
  `ns=""; kc=""`,
  `while [ $# -gt 0 ]; do case "$1" in -n) ns="$2"; shift;; --kubeconfig) kc="$2"; shift;; esac; shift; done`,
  `mode=$(stat -c %a "$kc" 2>/dev/null || stat -f %Lp "$kc")`,
  `echo "$ns $mode $kc $(grep -c '${KUBECONFIG_SENTINEL}' "$kc")" >> '${k8sCalls}'`,
  `[ -e '${k8sDir}'/$ns.fail ] && { echo "connection refused" >&2; exit 1; }`,
  `cat '${k8sDir}'/$ns.json`,
].join('\n'));
process.env.WATCHDOG_OP_BIN = fakeBin('op', [
  `echo "$@" >> '${opCalls}'`,
  `case "$(cat '${opMode}')" in`,
  `  ok) echo '${KUBECONFIG_SENTINEL}';;`,
  `  fail) echo '${KUBECONFIG_SENTINEL} could not sign in' >&2; exit 1;;`,
  `  shim) echo "op is not installed" >&2; exit 127;;`,
  `esac`,
].join('\n'));

// The stewards' model-free prechecks. Nothing here reaches the real steward-checks folder, the limits hub or the mistakes report: STEWARD_CHECKS_DIR holds a stand-in script
// (run by the real node with --experimental-strip-types, as in production) that log their arguments and stdin and print what the mode file says; `exit:N` makes one fail.
const checksDir = path.join(tmpRoot, 'steward-checks');
fs.mkdirSync(checksDir, { recursive: true });
const checkLog = path.join(tmpRoot, 'check-calls.log');
const checkIn = (script) => path.join(tmpRoot, `${script}.stdin`);
const checkMode = (script) => path.join(tmpRoot, `${script}.mode`);
for (const script of ['burn-check.ts']) {
  fs.writeFileSync(path.join(checksDir, script), `const fs = require('node:fs');
let inp = '';
process.stdin.on('data', (d) => { inp += d; }).on('end', () => {
  fs.writeFileSync(${JSON.stringify(checkIn(script))}, inp);
  fs.writeFileSync(${JSON.stringify(checkIn(script) + '.path')}, process.env.PATH);
  fs.appendFileSync(${JSON.stringify(checkLog)}, ${JSON.stringify(script)} + ' ' + process.argv.slice(2).join(' ') + ' cwd=' + process.cwd() + '\\n');
  const mode = fs.readFileSync(${JSON.stringify(checkMode(script))}, 'utf8');
  if (mode.startsWith('exit:')) { process.stderr.write('stand-in check failed\\n'); process.exit(Number(mode.slice(5))); }
  process.stdout.write(mode + '\\n');
});
`);
}
const setCheck = (script, out) => fs.writeFileSync(checkMode(script), typeof out === 'string' ? out : JSON.stringify(out));
const checkCalls = () => (fs.existsSync(checkLog) ? fs.readFileSync(checkLog, 'utf8').trim().split('\n').filter(Boolean) : []);
const checkInput = (script) => JSON.parse(fs.readFileSync(checkIn(script), 'utf8'));
setCheck('burn-check.ts', { wake: true, text: 'BURN-TEXT-SENTINEL', result: { key: 'burn-gap:2026-12-09T00:00:00.000Z' } });
process.env.STEWARD_CHECKS_DIR = checksDir;
process.env.STEWARD_NODE_BIN = process.execPath;
const mistakesMode = path.join(tmpRoot, 'mistakes.mode');
fs.writeFileSync(mistakesMode, 'url');
process.env.STEWARD_MISTAKES_REPORT_BIN = fakeBin('mistakes-report', `m=$(cat '${mistakesMode}')\ncase "$m" in url) echo "building"; echo "https://shartifacts.example/a/mistakes-1";; nourl) echo "done";; fail) echo "report broke" >&2; exit 1;; esac`);
const setMistakes = (m) => fs.writeFileSync(mistakesMode, m);
// `t3-link-renew --json` as link-renew-daily runs it: the mode file holds its stdout (or \`exit:N\`: no output, that exit code).
const linkMode = path.join(tmpRoot, 'link-mode');
fs.writeFileSync(linkMode, JSON.stringify({ results: [{ link: 'link:env-a@omarchy', outcome: 'not-due' }] }));
process.env.STEWARD_LINK_RENEW_BIN = fakeBin('t3-link-renew', `m=$(cat '${linkMode}')\ncase "$m" in exit:*) echo "config not found" >&2; exit "\${m#exit:}";; *) echo "$m"; case "$m" in *failed*) exit 1;; esac;; esac`);
const setLinks = (v) => fs.writeFileSync(linkMode, typeof v === 'string' ? v : JSON.stringify(v));

// `agent-check intent` as change and merge-gate call it. The stand-in records its arguments and the files it was given (the client deletes them afterwards),
// then answers as the real CLI does for the mode in intent-mode: `pass`, `counted`, `let-through`, `skipped-off` and `error-let-through` print
// `intent-preservation: <mode>` and exit 0; `refused` exits 2 with the refusal text; `invalid` exits 2 with an argument error; `exit1` exits 1; `garbage` prints nothing known.
const intentMode = path.join(tmpRoot, 'intent-mode');
const intentCapture = path.join(tmpRoot, 'intent-capture');
fs.mkdirSync(intentCapture);
fs.writeFileSync(intentMode, 'pass');
const setIntentMode = (mode) => fs.writeFileSync(intentMode, mode);
const intentCalls = () => (fs.existsSync(path.join(intentCapture, 'calls.log')) ? fs.readFileSync(path.join(intentCapture, 'calls.log'), 'utf8').trim().split('\n') : []);
const intentCaptured = (name) => fs.readFileSync(path.join(intentCapture, name), 'utf8');
const intentBin = fakeBin('agent-check-intent', [
  `echo "$@" >> '${intentCapture}/calls.log'`,
  `while [ $# -gt 0 ]; do case "$1" in --messages) cp "$2" '${intentCapture}/messages';; --diff-stat) cp "$2" '${intentCapture}/delivered';; --asks) cp "$2" '${intentCapture}/asks';; esac; shift; done`,
  `mode=$(cat '${intentMode}')`,
  `case "$mode" in`,
  `  refused) echo "agent-check [intent-preservation / playbook:cd5df9fd]: flagged (confidence=0.96, model=m); disable with \`agent-check mode intent-preservation off\`" >&2; exit 2;;`,
  `  invalid) echo "agent-check: unapproved model" >&2; exit 2;;`,
  `  exit1) exit 1;;`,
  `  garbage) echo "hello"; exit 0;;`,
  `  *) echo "intent-preservation: $mode"; exit 0;;`,
  `esac`,
].join('\n'));
process.env.CHANGE_AGENT_CHECK_BIN = intentBin;

// `agent-check churn` as change calls it (CHANGE_CHURN_BIN). It records the stdin each call got (churn-calls.jsonl), then answers from the queue (churn-queue, one verdict per line, used up
// in order) and, when the queue is empty, from churn-default. A verdict word is progress, churn or uncertain; `error` exits 1; `garbage` prints nothing known. The default is churn so a run that
// keeps failing always ends; a scenario that wants a longer loop queues `progress` lines first.
const churnDir = path.join(tmpRoot, 'churn-bin');
fs.mkdirSync(churnDir);
const churnCalls = path.join(churnDir, 'churn-calls.jsonl');
const churnQueue = path.join(churnDir, 'churn-queue');
const churnDefault = path.join(churnDir, 'churn-default');
fs.writeFileSync(churnDefault, 'churn');
fs.writeFileSync(churnQueue, '');
fs.writeFileSync(path.join(churnDir, 'churn'), `#!${process.execPath}
const fs = require('fs');
let inp = '';
process.stdin.on('data', (d) => { inp += d; }).on('end', () => {
  fs.appendFileSync(${JSON.stringify(churnCalls)}, JSON.stringify({ args: process.argv.slice(2), input: inp }) + '\\n');
  const q = fs.readFileSync(${JSON.stringify(churnQueue)}, 'utf8').split('\\n').filter(Boolean);
  const word = q.length ? q.shift() : fs.readFileSync(${JSON.stringify(churnDefault)}, 'utf8').trim();
  fs.writeFileSync(${JSON.stringify(churnQueue)}, q.map((x) => x + '\\n').join(''));
  if (word === 'error') process.exit(1);
  if (word === 'garbage') { console.log('hello'); process.exit(0); }
  console.log(JSON.stringify({ verdict: word, summary: 'stub ' + word, source: 'stub' }));
});
`, { mode: 0o755 });
process.env.CHANGE_CHURN_BIN = path.join(churnDir, 'churn');
const queueChurn = (...words) => fs.writeFileSync(churnQueue, words.map((w) => w + '\n').join(''));
const setChurnDefault = (w) => fs.writeFileSync(churnDefault, w);
const churnInputs = () => (fs.existsSync(churnCalls) ? fs.readFileSync(churnCalls, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)).map((c) => ({ ...c, input: JSON.parse(c.input) })) : []);
process.env.MERGE_GATE_AGENT_CHECK_BIN = intentBin;

// `plane-item` as change and merge-gate call it (`show`, `comment`, `transition`). Every scenario gets this stand-in for both variables, so no run can reach the real binary or Plane.
// One node script over a JSON state (plane-state.json: the items by key, each with its state, group and comments; `missing` lists keys Plane does not have). An unknown key is a Todo item with no comments.
// The mode file says how it answers: `ok`, `fail` (only `transition` exits 1), `down` (every call exits 1). `failComment` / `failShow` in the state fail those calls alone.
// plane-calls.log keeps one line per `transition` (its first four arguments joined with `|`); plane-all.jsonl records every call with the text of a comment.
const planeMode = path.join(tmpRoot, 'plane-mode');
const planeCallsFile = path.join(tmpRoot, 'plane-calls.log');
const planeAllFile = path.join(tmpRoot, 'plane-all.jsonl');
const planeStatePath = path.join(tmpRoot, 'plane-state.json');
fs.writeFileSync(planeMode, 'ok');
fs.writeFileSync(planeStatePath, JSON.stringify({ items: {}, missing: [], clock: 0, failComment: false, failShow: false }));
const setPlaneMode = (mode) => fs.writeFileSync(planeMode, mode);
const planeState = () => JSON.parse(fs.readFileSync(planeStatePath, 'utf8'));
const setPlaneState = (patch) => fs.writeFileSync(planeStatePath, JSON.stringify({ ...planeState(), ...patch }));
const setPlaneItem = (key, item) => { const st = planeState(); st.items[key] = { state: 'Todo', group: 'unstarted', comments: [], ...item }; fs.writeFileSync(planeStatePath, JSON.stringify(st)); };
const planeItemOf = (key) => planeState().items[key] || { state: 'Todo', group: 'unstarted', comments: [] };
const planeCalls = () => (fs.existsSync(planeCallsFile) ? fs.readFileSync(planeCallsFile, 'utf8').trim().split('\n').filter(Boolean) : []);
const planeAll = () => (fs.existsSync(planeAllFile) ? fs.readFileSync(planeAllFile, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) : []);
const planeTexts = (key) => planeItemOf(key).comments.map((c) => c.text);
const planeBin = path.join(binDir, 'plane-item-fake');
fs.writeFileSync(planeBin, `#!${process.execPath}
const fs = require('fs');
const a = process.argv.slice(2);
const [cmd, key] = a;
const mode = fs.readFileSync(${JSON.stringify(planeMode)}, 'utf8').trim();
const st = JSON.parse(fs.readFileSync(${JSON.stringify(planeStatePath)}, 'utf8'));
const save = () => fs.writeFileSync(${JSON.stringify(planeStatePath)}, JSON.stringify(st));
let text = '';
if (cmd === 'comment') { const i = a.indexOf('--text'); text = a[i + 1] === '-' ? fs.readFileSync(0, 'utf8') : a[i + 1]; }
fs.appendFileSync(${JSON.stringify(planeAllFile)}, JSON.stringify({ cmd, key, args: a, text }) + '\\n');
if (cmd === 'transition') fs.appendFileSync(${JSON.stringify(planeCallsFile)}, a.slice(0, 4).join('|') + '\\n');
if (mode === 'down') process.exit(1);
if (st.missing.includes(key)) process.exit(cmd === 'show' ? 3 : 1);
const item = st.items[key] || (st.items[key] = { state: 'Todo', group: 'unstarted', comments: [] });
const GROUPS = { 'Todo': 'unstarted', 'In Progress': 'started', 'Done': 'completed', 'Cancelled': 'cancelled' };
if (cmd === 'show') {
  if (st.failShow) process.exit(1);
  console.log(JSON.stringify({ key, state: item.state, group: item.group, comments: a.includes('--no-comments') ? [] : item.comments }));
  process.exit(0);
}
if (cmd === 'comment') {
  if (st.failComment) process.exit(1);
  st.clock += 1;
  item.comments.push({ id: 'c' + st.clock, created_at: new Date(Date.UTC(2026, 11, 6, 10, 0, st.clock)).toISOString(), text });
  save(); process.exit(0);
}
if (cmd === 'transition') {
  if (mode === 'fail') process.exit(1);
  const state = a[a.indexOf('--state') + 1];
  item.state = state; item.group = GROUPS[state] || 'unstarted';
  save(); process.exit(0);
}
process.exit(2);
`, { mode: 0o755 });
process.env.CHANGE_PLANE_ITEM_BIN = planeBin;
process.env.MERGE_GATE_PLANE_ITEM_BIN = planeBin;

// A stand-in `gh` for every scenario (it comes first on PATH, so no run reaches GitHub). One node script, driven by a JSON state file the scenario edits with setGh:
// `pr view --json a,b` answers those fields of state.pr; `api repos/../commits/<sha>/statuses` lists state.statuses; a POST to statuses/<sha> or issues/N/comments records the post
// (state.posts) and answers {"id": n}; failPost, failComment and failView make those calls exit 1. Every call's arguments are appended to gh-calls.jsonl.
const ghDir = path.join(tmpRoot, 'gh-bin');
fs.mkdirSync(ghDir);
const ghStatePath = path.join(tmpRoot, 'gh-state.json');
const ghCallsPath = path.join(tmpRoot, 'gh-calls.jsonl');
const HEAD = 'a'.repeat(40);
// the gate fails closed on a PR with no check at all, so a PR that should merge has one clean check
const CLEAN_CI = { name: 'ci', status: 'COMPLETED', conclusion: 'SUCCESS' };
const defaultGh = () => ({
  pr: { title: 'Test PR', body: 'Plane: WORK-12\n', state: 'OPEN', mergeable: 'MERGEABLE', headRefOid: HEAD, statusCheckRollup: [CLEAN_CI], files: [{ path: 'src/a.ts', additions: 3, deletions: 1 }, { path: 'README.md', additions: 2, deletions: 0 }] },
  statuses: [], posts: [], nextId: 100, failPost: false, failComment: false, failView: false, mergeReplies: [], mergeAttempts: [],
});
const ghState = () => JSON.parse(fs.readFileSync(ghStatePath, 'utf8'));
// ids keep counting across a reset, as GitHub's do
const resetGh = () => { const next = fs.existsSync(ghStatePath) ? ghState().nextId : 100; fs.writeFileSync(ghStatePath, JSON.stringify({ ...defaultGh(), nextId: next })); fs.writeFileSync(ghCallsPath, ''); };
const setGh = (patch) => { const st = ghState(); for (const [k, v] of Object.entries(patch)) st[k] = (k === 'pr' && v && typeof v === 'object') ? { ...st.pr, ...v } : v; fs.writeFileSync(ghStatePath, JSON.stringify(st)); };
const ghPosts = (kind) => ghState().posts.filter((x) => x.kind === kind);
// What the stand-in gh merged: one entry per `gh api PUT .../pulls/N/merge` that GitHub would have accepted (the retries that were refused are in `mergeAttempts`)
const mergeList = () => ghPosts('merge').map(() => 'merge');
const clearMerges = () => { const st = ghState(); st.posts = st.posts.filter((x) => x.kind !== 'merge'); st.mergeAttempts = []; fs.writeFileSync(ghStatePath, JSON.stringify(st)); };
fs.writeFileSync(path.join(ghDir, 'gh'), `#!${process.execPath}
const fs = require('fs');
const a = process.argv.slice(2);
fs.appendFileSync(process.env.GH_FAKE_CALLS, JSON.stringify(a) + '\\n');
const st = JSON.parse(fs.readFileSync(process.env.GH_FAKE_STATE, 'utf8'));
const save = () => fs.writeFileSync(process.env.GH_FAKE_STATE, JSON.stringify(st));
if (a[0] === 'pr' && a[1] === 'view') {
  if (st.failView) process.exit(1);
  const out = {};
  for (const k of a[a.indexOf('--json') + 1].split(',')) if (k in st.pr) out[k] = st.pr[k];
  console.log(JSON.stringify(out)); process.exit(0);
}
if (a[0] === 'api') {
  const post = a.includes('-X') && a[a.indexOf('-X') + 1] === 'POST';
  const route = a.find((x) => x.startsWith('repos/')) || '';
  if (!post && /\\/commits\\/[0-9a-f]+\\/statuses/.test(route)) { console.log(JSON.stringify(st.statuses)); process.exit(0); }
  const fields = {};
  a.forEach((x, i) => { if ((x === '-f' || x === '-F') && a[i + 1]) { const [k, ...v] = a[i + 1].split('='); fields[k] = v.join('='); } });
  if (post && /\\/statuses\\/[0-9a-f]+$/.test(route)) {
    if (st.failPost) process.exit(1);
    const id = st.nextId++;
    const rec = { kind: 'status', id, sha: route.split('/').pop(), state: fields.state, context: fields.context, description: fields.description, target_url: fields.target_url };
    st.posts.push(rec); st.statuses.unshift({ id, context: rec.context, state: rec.state, creator: { login: 'gate' } });
    if (st.moveAfterPost && rec.state === 'success') st.pr.headRefOid = 'd'.repeat(40);
    if (st.mergedAfterPost && rec.state === 'success') st.pr.state = 'MERGED';
    save();
    console.log(JSON.stringify({ id })); process.exit(0);
  }
  if (a.includes('-X') && a[a.indexOf('-X') + 1] === 'PUT' && /\\/pulls\\/\\d+\\/merge$/.test(route)) {
    let reply = (st.mergeReplies || []).shift() || 'ok';
    if (reply === 'ok' && fields.sha && fields.sha !== st.pr.headRefOid) reply = 'head';
    st.mergeAttempts.push({ reply, sha: fields.sha, merge_method: fields.merge_method });
    const refuse = { base: [405, 'Base branch was modified. Review and try the merge again.'], head: [409, 'Head branch was modified. Review and try the merge again.'], refuse: [405, 'Pull Request is not mergeable'] }[reply];
    if (reply === 'ok') {
      const planeFile = process.env.PLANE_CALLS_FILE;
      st.posts.push({ kind: 'merge', route, sha: fields.sha, merge_method: fields.merge_method, planeCalls: planeFile && fs.existsSync(planeFile) ? fs.readFileSync(planeFile, 'utf8').trim().split('\\n').filter(Boolean).length : 0 });
      save(); console.log(JSON.stringify({ sha: 'm'.repeat(40), merged: true, message: 'Pull Request successfully merged' })); process.exit(0);
    }
    save();
    if (reply === 'false200') { console.log(JSON.stringify({ merged: false, message: 'not merged' })); process.exit(0); }
    if (reply === 'error-merged') { st.pr.state = 'MERGED'; st.posts.push({ kind: 'merge', route, sha: fields.sha, merge_method: fields.merge_method, planeCalls: 0 }); save(); console.error('gh: connection reset'); process.exit(1); }
    console.log(JSON.stringify({ message: refuse[1], status: String(refuse[0]) })); console.error('gh: ' + refuse[1] + ' (HTTP ' + refuse[0] + ')'); process.exit(1);
  }
  if (post && /\\/issues\\/\\d+\\/comments$/.test(route)) {
    if (st.failComment) process.exit(1);
    const id = st.nextId++;
    st.posts.push({ kind: 'comment', id, route, body: fs.readFileSync(fields.body.slice(1), 'utf8') }); save();
    console.log(JSON.stringify({ id })); process.exit(0);
  }
}
process.exit(1);
`, { mode: 0o755 });
process.env.PATH = `${ghDir}:${process.env.PATH}`;
process.env.GH_FAKE_STATE = ghStatePath;
process.env.GH_FAKE_CALLS = ghCallsPath;
process.env.PLANE_CALLS_FILE = planeCallsFile;
resetGh();
// merge-gate polls checks itself: tight intervals, no settle wait, a short ceiling
process.env.MERGE_GATE_POLL_MS = '5';
process.env.MERGE_GATE_SETTLE_MS = '0';
process.env.MERGE_GATE_WAIT_MS = '300';
process.env.MERGE_GATE_MERGE_RETRY_MS = '0';

// `comment-sync` and `vouch` stand-ins for change and merge-gate. Each records its arguments (one call per line); the mode file says how it answers.
// comment-sync: clean (exit 0), unread (lists one comment, exit 1), bad (exit 2), unreadable (exit 3), ackfail (check passes, ack exits 1); ack otherwise exits 0.
// vouch verify: ok (`<file>: passed at level sign-off`), lowered (exit 0 but `let out at a lowered level`), answer (passed at a lighter level), fail (exit 1).
const csMode = path.join(tmpRoot, 'cs-mode');
const csCallsFile = path.join(tmpRoot, 'cs-calls.log');
const csWatchDirsFile = path.join(tmpRoot, 'cs-watch-dirs.log');
const csWatchDirs = () => (fs.existsSync(csWatchDirsFile) ? fs.readFileSync(csWatchDirsFile, 'utf8').split('\n').filter(Boolean) : []);
fs.writeFileSync(csMode, 'clean');
const setCs = (mode) => fs.writeFileSync(csMode, mode);
const csCalls = () => (fs.existsSync(csCallsFile) ? fs.readFileSync(csCallsFile, 'utf8').split('\n').filter(Boolean) : []);
const csBin = fakeBin('comment-sync', [
  `echo "$*" >> '${csCallsFile}'`, `[ "$1" = watch ] && pwd -P >> '${csWatchDirsFile}'`, `mode=$(cat '${csMode}')`,
  `if [ "$1" = ack ]; then [ "$mode" = ackfail ] && exit 1; exit 0; fi`,
  `case "$mode" in unread) echo "comment-sync: 1 unread comment(s) on pr:o/r#7"; echo "  issue:5  owner  now  please read"; exit 1;; bad) exit 2;; unreadable) exit 3;; esac`, `exit 0`,
].join('\n'));
const vouchMode = path.join(tmpRoot, 'vouch-mode');
const vouchCallsFile = path.join(tmpRoot, 'vouch-calls.log');
fs.writeFileSync(vouchMode, 'ok');
const setVouch = (mode) => fs.writeFileSync(vouchMode, mode);
const vouchCalls = () => (fs.existsSync(vouchCallsFile) ? fs.readFileSync(vouchCallsFile, 'utf8').trim().split('\n') : []);
const vouchBinFake = fakeBin('vouch', [
  `echo "$*" >> '${vouchCallsFile}'`, `mode=$(cat '${vouchMode}')`, `[ "$1" = verify ] || exit 2`,
  `case "$mode" in ok) echo "$2: passed at level sign-off"; exit 0;; lowered) echo "$2: let out at a lowered level read-only (from sign-off) by x: y"; exit 0;; answer) echo "$2: passed at level answer"; exit 0;; esac`,
  `echo "vouch: not passed" >&2; exit 1`,
].join('\n'));
for (const v of ['CHANGE_COMMENT_SYNC_BIN', 'MERGE_GATE_COMMENT_SYNC_BIN']) process.env[v] = csBin;
for (const v of ['CHANGE_VOUCH_BIN', 'MERGE_GATE_VOUCH_BIN']) process.env[v] = vouchBinFake;
const sha256 = (t) => require('node:crypto').createHash('sha256').update(t).digest('hex');
// A change record as `change` writes it, for merge-gate scenarios: valid by default, changed by `over`.
function writeRecord(over = {}) {
  const f = path.join(tmpRoot, `record-${Math.random().toString(36).slice(2)}.json`);
  const rec = { schema: 1, name: 'rec', outcome: 'completed', head: HEAD, baseSha: 'b'.repeat(40), reviews: [{ name: 'opus', verdict: 'pass', text: 'VERDICT: PASS fine' }, { name: 'neon', verdict: 'pass', text: 'VERDICT: PASS ok' }],
    checkin: { state: 'passed', head: HEAD, reason: '' }, fixRounds: 0, intentFile: '', intentSha: '', planeItem: 'WORK-12', ...over };
  fs.writeFileSync(f, JSON.stringify(rec));
  return f;
}

// `shartifact-publish` as change calls it for the intent review (--draft) and the closeout (--sign-off). The default stand-in exits 1, so no scenario reaches the real binary or shartifacts and the review stays a local file;
// the shartifacts scenarios point CHANGE_SHARTIFACT_BIN at their own stand-ins.
process.env.CHANGE_SHARTIFACT_BIN = fakeBin('shartifact-publish-off', 'exit 1');

// The bar table the workflows read: the repo's real seats/bars.json (BARS_PATH), as SEAT_MODELS_PATH points at the real seat file.
const repoRoot = path.resolve(path.dirname(process.argv[3]), '../..');
process.env.BARS_PATH = path.join(repoRoot, 'dot_local/share/agent-harness/seats/bars.json');

// `t3 thread send <id> -` as askOwner and the run-end notices call it. Every scenario gets this recorder (ASK_OWNER_T3_BIN), so no run ever messages a real thread. It appends
// { args, stdin } to t3-sends.jsonl and answers as t3-send-mode says: `ok` exits 0, `fail` exits 1. The Coordinator thread id comes from AGENT_COORDINATOR_THREAD_ID.
const t3SendLog = path.join(tmpRoot, 't3-sends.jsonl');
const t3SendMode = path.join(tmpRoot, 't3-send-mode');
fs.writeFileSync(t3SendMode, 'ok');
const setSendMode = (mode) => fs.writeFileSync(t3SendMode, mode);
const t3Dir = path.join(tmpRoot, 't3-bin');
fs.mkdirSync(t3Dir);
fs.writeFileSync(path.join(t3Dir, 't3'), `#!${process.execPath}
const fs = require('fs');
let inp = '';
process.stdin.on('data', (d) => { inp += d; }).on('end', () => {
  fs.appendFileSync(${JSON.stringify(t3SendLog)}, JSON.stringify({ args: process.argv.slice(2), stdin: inp }) + '\\n');
  process.exit(fs.readFileSync(${JSON.stringify(t3SendMode)}, 'utf8') === 'ok' ? 0 : 1);
});
`, { mode: 0o755 });
process.env.ASK_OWNER_T3_BIN = path.join(t3Dir, 't3');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
const sends = () => (fs.existsSync(t3SendLog) ? fs.readFileSync(t3SendLog, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)) : []);

const Option = {
  some: (value) => ({ _tag: 'Some', value }),
  none: () => ({ _tag: 'None' }),
  isSome: (o) => o && o._tag === 'Some',
  isNone: (o) => !o || o._tag === 'None',
};

function mkYieldable(thunk) {
  return { _kind: 'yieldable', [Symbol.iterator]: function* () { return yield thunk; } };
}

// Drives an Effect generator. It stays synchronous for every existing scenario; the moment a yielded value is a promise (Effect.promise / tryPromise),
// it returns a promise that carries on from there, so a workflow that awaits a child process runs the way it does on T3's event loop.
function drive(it, first) {
  let next = first();
  while (!next.done) {
    const yielded = next.value;
    const value = typeof yielded === 'function' ? yielded() : yielded;
    if (value && typeof value.then === 'function') return value.then((v) => drive(it, () => it.next(v)));
    next = it.next(value);
  }
  return next.value;
}
function runEffectSync(eff) {
  if (!eff || eff._kind !== 'effect') throw new Error(`Expected Effect object, got ${typeof eff}`);
  const it = eff.genFn(...eff.args);
  return drive(it, () => it.next());
}

const Effect = {
  fn: (genFn) => (...args) => ({ _kind: 'effect', genFn, args }),
  // a real Effect can be yielded from another generator (`yield* finish(...)`); so can this one
  // a promise-returning thunk is a yielded step the driver awaits; a rejection is a defect, as in the real Effect.promise
  promise: (thunk) => mkYieldable(() => thunk()),
  tryPromise: (opts) => mkYieldable(() => Promise.resolve().then(() => (typeof opts === 'function' ? opts() : opts.try())).catch((e) => { throw typeof opts === 'function' || !opts.catch ? e : opts.catch(e); })),
  gen: (genFn) => { const eff = { _kind: 'effect', genFn, args: [], [Symbol.iterator]: function* () { return yield () => runEffectSync(eff); } }; return eff; },
  // Effect.all: the stand-in runs the effects one after another, in order, and records how it was asked (a scenario reads allCalls to see the concurrency a workflow requested).
  all: (effects, opts) => { allCalls.push({ n: effects.length, concurrency: opts && opts.concurrency }); return mkYieldable(() => effects.map((e) => runEffectSync(e))); },
  // Effect.ensuring: runs finalizer whether self succeeds, throws synchronously, or rejects asynchronously. A suspend (below) is an interrupt of the fiber, so it runs the finalizer too, as T3's runtime does:
  // a workflow that cleans up in `ensuring` therefore cleans up on every suspend, and the scenarios that suspend a run catch it.
  ensuring: (self, finalizer) => mkYieldable(() => {
    let out;
    try {
      out = runEffectSync(self);
    } catch (err) {
      const fin = runEffectSync(finalizer);
      if (fin && typeof fin.then === 'function') return fin.then(() => { throw err; });
      throw err;
    }
    if (out && typeof out.then === 'function') {
      return out.then(
        (v) => Promise.resolve(runEffectSync(finalizer)).then(() => v),
        (err) => Promise.resolve(runEffectSync(finalizer)).then(() => { throw err; }),
      );
    }
    const fin = runEffectSync(finalizer);
    if (fin && typeof fin.then === 'function') return fin.then(() => out);
    return out;
  }),
};
const allCalls = [];
// Literals and Array keep what they were given, so `returns` can really reject a reply (decodeReply below); Struct is its plain field map.
const Schema = { Struct: (x) => x, String: 'string', Boolean: 'boolean', Number: 'number', Literals: (x) => ({ _lits: x }), optionalKey: (x) => x, Array: (x) => ({ _arr: x }), middlewareEncoding: () => (s) => s };

let inStep = false;
const registered = [];
const agentCalls = [];
const stepNames = [];
const asks = [];
let seenSteps = new Set();
let seenAgents = new Set();
// Scripted by each scenario: what an agent replies, whether one fails, how an ask is answered, which saved threads are gone.
// a reviewer's PASS; a dropped-asks check-in's PASS must also carry its ask rows (a PASS with no rows is not a pass)
const passReply = (name) => (String(name).startsWith('checkin-') ? 'VERDICT: PASS\nASK 1 | explicit | done | src/a.ts:1' : 'VERDICT: PASS');
// timeoutAsks: names of asks that nobody answers (the ask comes back as Option.none()); beforeAsk: a hook called with the ask's name before it is answered.
const script = { repo: '', reply: passReply, fails: () => null, answer: () => 'approve', reason: () => 'a stated reason', deadThreads: new Set(), timeoutAsks: new Set(), beforeAsk: null, failsWithThread: () => false };
let threadSeq = 0;

const AGENT_OPTIONS = ['brief', 'returns', 'model', 'project', 'environment', 'thread', 'issue', 'timeout', 'quiet', 'title', 'workspace', 'runtimeMode', 'interactionMode'];
const NEW_THREAD_OPTIONS = ['project', 'environment', 'model', 'title', 'workspace', 'runtimeMode', 'interactionMode'];

function checkAgent(name, opts) {
  if (seenAgents.has(name)) throw new Error(`agent name used twice in one run (the journal is keyed by name): ${name}`);
  seenAgents.add(name);
  if (!opts || typeof opts !== 'object') throw new Error(`agent(${name}) needs options`);
  for (const key of Object.keys(opts)) if (!AGENT_OPTIONS.includes(key)) throw new Error(`agent(${name}) does not take \`${key}\``);
  if (opts.thread !== undefined) {
    if (!opts.thread || typeof opts.thread.threadId !== 'string' || !opts.thread.threadId) throw new Error(`agent(${name}) thread must be { threadId }, got ${JSON.stringify(opts.thread)}`);
    const shaping = NEW_THREAD_OPTIONS.filter((k) => opts[k] !== undefined);
    if (shaping.length) throw new Error(`agent("${name}") continues \`thread\`, which keeps how it started. Drop ${shaping.join(', ')}.`);
    return;
  }
  if (!opts.model || typeof opts.model !== 'object' || !opts.model.instanceId || !opts.model.model) {
    throw new Error(`agent(${name}) model must be { instanceId, model }, got ${JSON.stringify(opts.model)}`);
  }
  if (opts.model.options !== undefined) {
    if (!Array.isArray(opts.model.options)) throw new Error(`agent(${name}) model.options must be an array of { id, value }, got ${JSON.stringify(opts.model.options)}`);
    for (const entry of opts.model.options) {
      const validId = entry && typeof entry === 'object' && typeof entry.id === 'string' && entry.id.trim().length > 0;
      const validVal = validId && (typeof entry.value === 'boolean' || (typeof entry.value === 'string' && entry.value.trim().length > 0));
      if (!validVal) throw new Error(`agent(${name}) model.options entry must be { id: non-empty string, value: non-empty string|boolean }, got ${JSON.stringify(entry)}`);
    }
  }
  if (opts.workspace !== undefined) {
    // T3's exact union: { type: 'root' } | { type: 'existing_worktree', worktreePath, branch? } | { type: 'worktree', baseRef, branch?, startFromOrigin? }
    const ws = opts.workspace;
    const bad = (m) => { throw new Error(`agent(${name}) workspace ${m}, got ${JSON.stringify(ws)}`); };
    const only = (keys) => { for (const k of Object.keys(ws)) if (!keys.includes(k)) bad(`does not take \`${k}\` for type ${ws.type}`); };
    const text = (v) => typeof v === 'string' && v.trim().length > 0;
    if (!ws || typeof ws !== 'object') bad('must be an object');
    else if (ws.type === 'root') only(['type']);
    else if (ws.type === 'existing_worktree') { only(['type', 'worktreePath', 'branch']); if (!text(ws.worktreePath)) bad('needs a worktreePath'); if (ws.branch !== undefined && !text(ws.branch)) bad('branch must be text'); }
    else if (ws.type === 'worktree') { only(['type', 'baseRef', 'branch', 'startFromOrigin']); if (!text(ws.baseRef)) bad('needs a baseRef'); if (ws.branch !== undefined && !text(ws.branch)) bad('branch must be text'); if (ws.startFromOrigin !== undefined && typeof ws.startFromOrigin !== 'boolean') bad('startFromOrigin must be a boolean'); }
    else bad("must be { type: 'root' | 'existing_worktree' | 'worktree', ... }");
  }
  if (opts.interactionMode !== undefined && !['default', 'plan'].includes(opts.interactionMode)) throw new Error(`agent(${name}) interactionMode must be default or plan, got ${JSON.stringify(opts.interactionMode)}`);
}

// `returns` is real: T3 decodes the agent's reply against the schema and, on a misfit, asks the agent again twice; after that agent() pauses the run and agent.try() gives `failed`.
// decodeReply checks a value against the stand-in Schema (a type name, `_lits`, `_arr` or a field map) and throws what does not fit.
function decodeReply(schema, v, where) {
  const fail1 = (m) => { throw new Error(`${where}: ${m}`); };
  if (schema === 'string') { if (typeof v !== 'string') fail1(`expected a string, got ${typeof v}`); return v; }
  if (schema === 'boolean') { if (typeof v !== 'boolean') fail1('expected a boolean'); return v; }
  if (schema === 'number') { if (typeof v !== 'number') fail1('expected a number'); return v; }
  if (schema && schema._lits) { if (!schema._lits.includes(v)) fail1(`expected one of ${JSON.stringify(schema._lits)}, got ${JSON.stringify(v)}`); return v; }
  if (schema && schema._arr) { if (!Array.isArray(v)) fail1('expected an array'); return v.map((x, i) => decodeReply(schema._arr, x, `${where}[${i}]`)); }
  if (schema && typeof schema === 'object') {
    if (!v || typeof v !== 'object' || Array.isArray(v)) fail1(`expected an object, got ${Array.isArray(v) ? 'an array' : typeof v}`);
    const out = {};
    for (const k of Object.keys(schema)) out[k] = decodeReply(schema[k], v[k], `${where}.${k}`);
    return out;
  }
  return v;
}
// A scripted TEXT reply is read the way a model would fill the form: its labelled VERDICT word, its `DEFER (KEY): text` lines, and (for a check-in) its `ask | kind | status | evidence` rows.
// A text with no labelled verdict fills nothing, so it stays text and the decode rejects it: that is the misfit path. A scenario may also script the object itself.
function textToStruct(returns, text) {
  if (typeof text !== 'string') return text;
  const flat = text.replace(/```[\s\S]*?```/g, ' ').replace(/[*_#>`]/g, ' ');
  const found = [...flat.matchAll(/\bverdict\b\s*[:\-\u2013\u2014]?\s*(pass|needs\s+revision|fail|gaps)\b/gi)].map((m) => m[1].toLowerCase().replace(/\s+/g, ' '));
  if (!found.length || !returns || typeof returns !== 'object' || !('verdict' in returns)) return text;
  const allPass = found.every((w) => w === 'pass');
  const rest = text.split('\n').filter((l) => !/^\s*DEFER \(/.test(l)).join('\n').replace(/\bverdict\b\s*[:\-\u2013\u2014]?\s*(pass|needs\s+revision|fail|gaps)\b/gi, '').trim();
  if ('rows' in returns) {
    const rows = [];
    for (const line of text.split('\n')) {
      const parts = line.split('|').map((c) => c.trim());
      if (parts.length < 3) continue;
      const st = parts[2].replace(/[*_`]/g, '').toLowerCase().replace(/\s+/g, ' ').replace('half wired', 'half-wired');
      if (!['done', 'dropped', 'half-wired', 'deviated'].includes(st)) continue;
      rows.push({ requirement: parts[0], kind: parts[1] === 'implicit' ? 'implicit' : 'explicit', status: st, evidence: parts[3] || '' });
    }
    return { verdict: allPass ? 'pass' : 'gaps', rows };
  }
  const deferrals = [...text.matchAll(/^\s*DEFER \(([^)]*)\):\s*(.*)$/gm)].map((m) => ({ key: m[1], text: m[2] }));
  return { verdict: allPass ? 'pass' : 'fail', findings: allPass ? '' : rest.replace(/^[\s:.\-]+/, ''), deferrals };
}

// What the run gets back: a failed turn on a thread that is gone, a scripted failure, or the scripted reply on a thread (new or continued).
function runAgent(name, opts) {
  agentCalls.push({ name, opts });
  const gone = opts.thread && script.deadThreads.has(opts.thread.threadId);
  const why = gone ? `thread ${opts.thread.threadId} was not found` : script.fails(name, opts);
  // A turn that fails on a NEW thread still has a thread when `script.failsWithThread(name, opts)` is true: T3 made the thread, then the turn failed (a timeout is such a turn; R1 on real T3 returned `thread: { threadId }` with the reason text below).
  const newThreadMade = !gone && !opts.thread && script.failsWithThread(name, opts);
  if (why) return { outcome: 'failed', reason: why, ...(!gone && opts.thread ? { thread: { threadId: opts.thread.threadId } } : {}), ...(newThreadMade ? { thread: { threadId: `thr-${++threadSeq}` } } : {}) };
  // A `worktree` workspace is made for real, in the scenario's repo, the way T3 makes one (a new branch from baseRef); an `existing_worktree` is the folder it names. The reply hook gets the folder as ctx.worktreePath.
  let worktreePath = '';
  const ws = opts.workspace;
  if (ws && ws.type === 'worktree') {
    if (!script.repo) return { outcome: 'failed', reason: 'mock: no repo for a worktree workspace' };
    worktreePath = path.join(os.tmpdir(), `t3-mock-wt-${String(ws.branch || 'detached').replace(/[^A-Za-z0-9]+/g, '-')}-${++threadSeq}-${Date.now()}`);
    try {
      execFileSync('git', ['-C', script.repo, 'worktree', 'add', ...(ws.branch ? ['-b', ws.branch] : ['--detach']), worktreePath, ws.baseRef], { stdio: 'pipe' });
    } catch (err) {
      return { outcome: 'failed', reason: `worktree creation failed: ${String((err.stderr || err.message) || err).trim().slice(0, 160)}` };
    }
  } else if (ws && ws.type === 'existing_worktree') {
    worktreePath = ws.worktreePath;
  }
  agentCalls[agentCalls.length - 1].worktreePath = worktreePath;
  let value = script.reply(name, opts, { worktreePath });
  // A scenario may make T3 lose a worktree it just made (script.loseWorktree(name) true): the branch stays, the folder and its `git worktree list` entry go.
  if (ws && ws.type === 'worktree' && script.loseWorktree && script.loseWorktree(name)) execFileSync('git', ['-C', script.repo, 'worktree', 'remove', '--force', worktreePath], { stdio: 'pipe' });
  if (opts.returns !== undefined) {
    try {
      value = decodeReply(opts.returns, textToStruct(opts.returns, value), 'reply');
    } catch (err) {
      agentCalls[agentCalls.length - 1].misfit = true;
      return { outcome: 'failed', reason: `the reply did not match \`returns\` after 2 re-asks: ${err.message}` };
    }
  }
  return { outcome: 'done', value, thread: { threadId: opts.thread ? opts.thread.threadId : `thr-${++threadSeq}` } };
}

// T3 suspends a run on `agent` and `ask` by interrupting its fiber (`instance.suspended = true; fiber.interruptUnsafe(...)`), so a scenario sets `script.suspendAt(name)` true and the run stops there with this
// error: nothing after it runs, `Effect.ensuring` finalizers do, and `onEnd` does not (only a cancel calls it).
class Suspended extends Error {
  constructor(name) { super(`run suspended at ${name}`); this.suspended = true; }
}
const suspendsAt = (name) => typeof script.suspendAt === 'function' && script.suspendAt(name);
// While T3 runs a workflow's `onEnd` (the reserved "onEnd" step on a cancel) there is no run context: step, agent and ask are refused, as they are there.
let inOnEnd = false;
const noRunContext = (what) => { if (inOnEnd) throw new Error(`${what} was called inside onEnd, which has no run context`); };

const T3 = {
  workflow: (name, opts, body) => {
    if (typeof body !== 'function') throw new Error(`${name}: workflow body must be Effect.fn`);
    registered.push({ name, opts, body });
  },
  step: (name, _opts, eff) => {
    if (typeof eff === 'function') throw new Error(`step(${name}) received a function (Effect.fn) instead of an Effect (Effect.gen)`);
    if (!eff || eff._kind !== 'effect') throw new Error(`step(${name}) did not receive an Effect`);
    if (name === 'onEnd') throw new Error('"onEnd" is the name of the workflow\'s cleanup step. Name this step something else.');
    if (seenSteps.has(name)) throw new Error(`step name used twice in one run (the journal is keyed by name): ${name}`);
    seenSteps.add(name);
    return mkYieldable(() => {
      noRunContext(`step(${name})`);
      // `script.suspendStepAt` stops the run just BEFORE a step runs: it stands for a cancel that lands there (nothing in `change` suspends before plane-start; a real suspend is on agent or ask)
      if (typeof script.suspendStepAt === 'function' && script.suspendStepAt(name)) throw new Suspended(name);
      stepNames.push(name);
      inStep = true;
      try {
        const r = runEffectSync(eff);
        if (r && typeof r.then === 'function') return r.finally(() => { inStep = false; });
        inStep = false;
        return r;
      } catch (e) { inStep = false; throw e; }
    });
  },
  // agent() pauses the run when the agent fails; agent.try() hands the failure back and the run goes on.
  agent: Object.assign(
    (name, opts) => {
      checkAgent(name, opts);
      return mkYieldable(() => {
        noRunContext(`agent(${name})`);
        if (suspendsAt(name)) throw new Suspended(name);
        const r = runAgent(name, opts);
        if (r.outcome === 'failed') throw new Error(`run paused: agent ${name} failed: ${r.reason}`);
        return { value: r.value, thread: r.thread };
      });
    },
    { try: (name, opts) => { checkAgent(name, opts); return mkYieldable(() => { noRunContext(`agent.try(${name})`); if (suspendsAt(name)) throw new Suspended(name); return runAgent(name, opts); }); } },
  ),
  ask: (_name, _opts) => mkYieldable(() => { noRunContext(`ask(${_name})`); if (suspendsAt(_name)) throw new Suspended(_name); asks.push({ name: _name, opts: _opts }); if (script.beforeAsk) script.beforeAsk(_name); if (script.timeoutAsks.has(_name)) return Option.none(); const a = script.answer(_name); return Option.some(a && typeof a === 'object' ? a : { choice: a, reason: script.reason(_name) }); }),
  daily: (t, o) => (o === undefined ? { kind: 'daily', t } : { kind: 'daily', t, o }),
  every: (i) => ({ kind: 'every', i }),
  pullRequests: {
    wait: () => mkYieldable(() => Option.some({ checks: 'passed' })),
    read: () => mkYieldable(() => {
      if (!inStep) throw new Error('pullRequests.read called outside step()');
      return { title: 'Test PR' };
    }),
    // merge-gate merges with one head-pinned `gh api PUT` (the stand-in gh records it); a workflow that goes back to pullRequests.act fails here
    act: () => mkYieldable(() => { throw new Error('pullRequests.act is not how merge-gate merges: use gh api PUT .../pulls/N/merge'); }),
  },
};
// The workflows' own timers (the watchdog's 5 s and 30 s command timeouts) belong to the test, not to the clock. In `held` mode setTimeout only records the
// timer, and it fires when `fireTimer` says so; in the default mode it is the real one.
const timers = { held: false, all: [] };
const realSetTimeout = globalThis.setTimeout;   // handed on as it is when the timers are not held: the workflow's own timer, not a wait of the test
const heldSetTimeout = (fn, ms) => {
  if (!timers.held) return realSetTimeout(fn, ms);
  const t = { fn, ms, cleared: false, fired: false };
  timers.all.push(t);
  return t;
};
const heldClearTimeout = (t) => { if (t && typeof t === 'object' && 'cleared' in t) t.cleared = true; else clearTimeout(t); };
const armedTimers = (ms) => timers.all.filter((t) => t.ms === ms && !t.cleared && !t.fired);
const fireTimer = (ms) => {
  const [t] = armedTimers(ms);
  if (!t) fail(`no armed ${ms} ms timer to fire; armed: ${JSON.stringify(timers.all.filter((x) => !x.cleared && !x.fired).map((x) => x.ms))}`);
  t.fired = true;
  t.fn();
};
const _realChildProcess = require('node:child_process');
function _runFakeGhInproc(a) {
  fs.appendFileSync(ghCallsPath, JSON.stringify(a) + '\n');
  const st = JSON.parse(fs.readFileSync(ghStatePath, 'utf8'));
  const save = () => fs.writeFileSync(ghStatePath, JSON.stringify(st));
  if (a[0] === 'pr' && a[1] === 'view') {
    if (st.failView) return { code: 1, stdout: '', stderr: '' };
    const out = {};
    for (const k of a[a.indexOf('--json') + 1].split(',')) if (k in st.pr) out[k] = st.pr[k];
    return { code: 0, stdout: JSON.stringify(out) + '\n', stderr: '' };
  }
  if (a[0] === 'api') {
    const post = a.includes('-X') && a[a.indexOf('-X') + 1] === 'POST';
    const route = a.find((x) => x.startsWith('repos/')) || '';
    if (!post && /\/commits\/[0-9a-f]+\/statuses/.test(route)) return { code: 0, stdout: JSON.stringify(st.statuses) + '\n', stderr: '' };
    const fields = {};
    a.forEach((x, i) => { if ((x === '-f' || x === '-F') && a[i + 1]) { const [k, ...v] = a[i + 1].split('='); fields[k] = v.join('='); } });
    if (post && /\/statuses\/[0-9a-f]+$/.test(route)) {
      if (st.failPost) return { code: 1, stdout: '', stderr: '' };
      const id = st.nextId++;
      const rec = { kind: 'status', id, sha: route.split('/').pop(), state: fields.state, context: fields.context, description: fields.description, target_url: fields.target_url };
      st.posts.push(rec); st.statuses.unshift({ id, context: rec.context, state: rec.state, creator: { login: 'gate' } });
      if (st.moveAfterPost && rec.state === 'success') st.pr.headRefOid = 'd'.repeat(40);
    if (st.mergedAfterPost && rec.state === 'success') st.pr.state = 'MERGED';
      save();
      return { code: 0, stdout: JSON.stringify({ id }) + '\n', stderr: '' };
    }
    if (a.includes('-X') && a[a.indexOf('-X') + 1] === 'PUT' && /\/pulls\/\d+\/merge$/.test(route)) {
      let reply = (st.mergeReplies || []).shift() || 'ok';
      if (reply === 'ok' && fields.sha && fields.sha !== st.pr.headRefOid) reply = 'head';
      st.mergeAttempts.push({ reply, sha: fields.sha, merge_method: fields.merge_method });
      const refuse = { base: [405, 'Base branch was modified. Review and try the merge again.'], head: [409, 'Head branch was modified. Review and try the merge again.'], refuse: [405, 'Pull Request is not mergeable'] }[reply];
      if (reply === 'ok') {
        st.posts.push({ kind: 'merge', route, sha: fields.sha, merge_method: fields.merge_method, planeCalls: fs.existsSync(planeCallsFile) ? fs.readFileSync(planeCallsFile, 'utf8').trim().split('\n').filter(Boolean).length : 0 });
        save();
        return { code: 0, stdout: JSON.stringify({ sha: 'm'.repeat(40), merged: true, message: 'Pull Request successfully merged' }) + '\n', stderr: '' };
      }
      save();
      if (reply === 'false200') return { code: 0, stdout: JSON.stringify({ merged: false, message: 'not merged' }) + '\n', stderr: '' };
      if (reply === 'error-merged') { st.pr.state = 'MERGED'; st.posts.push({ kind: 'merge', route, sha: fields.sha, merge_method: fields.merge_method, planeCalls: 0 }); save(); return { code: 1, stdout: '', stderr: 'gh: connection reset\n' }; }
      return { code: 1, stdout: JSON.stringify({ message: refuse[1], status: String(refuse[0]) }) + '\n', stderr: 'gh: ' + refuse[1] + ' (HTTP ' + refuse[0] + ')\n' };
    }
    if (post && /\/issues\/\d+\/comments$/.test(route)) {
      if (st.failComment) return { code: 1, stdout: '', stderr: '' };
      const id = st.nextId++;
      st.posts.push({ kind: 'comment', id, route, body: fs.readFileSync(fields.body.slice(1), 'utf8') }); save();
      return { code: 0, stdout: JSON.stringify({ id }) + '\n', stderr: '' };
    }
  }
  return { code: 1, stdout: '', stderr: '' };
}
function _asyncReply(cb, fn) {
  setImmediate(() => {
    const r = fn();
    const err = r.code === 0 ? null : Object.assign(new Error(`Command failed (exit ${r.code})`), { code: r.code });
    cb(err, r.stdout, r.stderr);
  });
  return { stdin: { on() {}, end() {} }, kill() { return true; } };
}
function _wrappedExecFile(bin, args, opts, cb) {
  if (typeof opts === 'function') { cb = opts; opts = {}; }
  const useInproc = process.env.CI_OLD_SUITE !== '1' && process.env.T3_WF_NODE_ISOLATED !== '1';
  if (useInproc && typeof cb === 'function') {
    if (bin === 'gh' && (process.env.PATH || '').split(path.delimiter)[0] === ghDir) {
      if (!_inprocState.gh) { _inprocState.gh = true; return _realChildProcess.execFile(bin, args, opts, cb); }
      return _asyncReply(cb, () => _runFakeGhInproc(args));
    }
    if (bin === csBin) {
      if (!_inprocState.cs) { _inprocState.cs = true; return _realChildProcess.execFile(bin, args, opts, cb); }
      return _asyncReply(cb, () => {
        fs.appendFileSync(csCallsFile, args.join(' ') + '\n');
        if (args[0] === 'watch') fs.appendFileSync(csWatchDirsFile, fs.realpathSync(opts && opts.cwd ? opts.cwd : process.cwd()) + '\n');
        const mode = fs.readFileSync(csMode, 'utf8').trim();
        if (args[0] === 'ack') return { code: mode === 'ackfail' ? 1 : 0, stdout: '', stderr: '' };
        if (mode === 'unread') return { code: 1, stdout: 'comment-sync: 1 unread comment(s) on pr:o/r#7\n  issue:5  owner  now  please read\n', stderr: '' };
        if (mode === 'bad') return { code: 2, stdout: '', stderr: '' };
        if (mode === 'unreadable') return { code: 3, stdout: '', stderr: '' };
        return { code: 0, stdout: '', stderr: '' };
      });
    }
    if (bin === vouchBinFake) {
      if (!_inprocState.vouch) { _inprocState.vouch = true; return _realChildProcess.execFile(bin, args, opts, cb); }
      return _asyncReply(cb, () => {
        fs.appendFileSync(vouchCallsFile, args.join(' ') + '\n');
        const mode = fs.readFileSync(vouchMode, 'utf8').trim();
        if (args[0] !== 'verify') return { code: 2, stdout: '', stderr: '' };
        if (mode === 'ok') return { code: 0, stdout: `${args[1]}: passed at level sign-off\n`, stderr: '' };
        if (mode === 'lowered') return { code: 0, stdout: `${args[1]}: let out at a lowered level read-only (from sign-off) by x: y\n`, stderr: '' };
        if (mode === 'answer') return { code: 0, stdout: `${args[1]}: passed at level answer\n`, stderr: '' };
        return { code: 1, stdout: '', stderr: 'vouch: not passed\n' };
      });
    }
    if (bin === intentBin) {
      if (!_inprocState.intent) { _inprocState.intent = true; return _realChildProcess.execFile(bin, args, opts, cb); }
      return _asyncReply(cb, () => {
        fs.appendFileSync(path.join(intentCapture, 'calls.log'), args.join(' ') + '\n');
        for (let i = 0; i < args.length; i++) {
          if (args[i] === '--messages' && args[i + 1]) fs.copyFileSync(args[i + 1], path.join(intentCapture, 'messages'));
          if (args[i] === '--diff-stat' && args[i + 1]) fs.copyFileSync(args[i + 1], path.join(intentCapture, 'delivered'));
          if (args[i] === '--asks' && args[i + 1]) fs.copyFileSync(args[i + 1], path.join(intentCapture, 'asks'));
        }
        const mode = fs.readFileSync(intentMode, 'utf8').trim();
        if (mode === 'refused') return { code: 2, stdout: '', stderr: 'agent-check [intent-preservation / playbook:cd5df9fd]: flagged (confidence=0.96, model=m); disable with `agent-check mode intent-preservation off`\n' };
        if (mode === 'invalid') return { code: 2, stdout: '', stderr: 'agent-check: unapproved model\n' };
        if (mode === 'exit1') return { code: 1, stdout: '', stderr: '' };
        if (mode === 'garbage') return { code: 0, stdout: 'hello\n', stderr: '' };
        return { code: 0, stdout: `intent-preservation: ${mode}\n`, stderr: '' };
      });
    }
    if (bin === planeBin) {
      if (!_inprocState.plane) { _inprocState.plane = true; return _realChildProcess.execFile(bin, args, opts, cb); }
      const runPlaneInproc = (stdinText) => {
        const a = Array.isArray(args) ? args : [];
        const [cmd, key] = a;
        const mode = fs.readFileSync(planeMode, 'utf8').trim();
        const st = JSON.parse(fs.readFileSync(planeStatePath, 'utf8'));
        const save = () => fs.writeFileSync(planeStatePath, JSON.stringify(st));
        let text = '';
        if (cmd === 'comment') {
          const i = a.indexOf('--text');
          text = i !== -1 && a[i + 1] === '-' ? stdinText : (i !== -1 ? a[i + 1] : '');
        }
        fs.appendFileSync(planeAllFile, JSON.stringify({ cmd, key, args: a, text }) + '\n');
        if (cmd === 'transition') fs.appendFileSync(planeCallsFile, a.slice(0, 4).join('|') + '\n');
        if (mode === 'down') return { code: 1, stdout: '', stderr: '' };
        if (st.missing.includes(key)) return { code: cmd === 'show' ? 3 : 1, stdout: '', stderr: '' };
        const item = st.items[key] || (st.items[key] = { state: 'Todo', group: 'unstarted', comments: [] });
        const GROUPS = { 'Todo': 'unstarted', 'In Progress': 'started', 'Done': 'completed', 'Cancelled': 'cancelled' };
        if (cmd === 'show') {
          if (st.failShow) return { code: 1, stdout: '', stderr: '' };
          return { code: 0, stdout: JSON.stringify({ key, state: item.state, group: item.group, comments: a.includes('--no-comments') ? [] : item.comments }) + '\n', stderr: '' };
        }
        if (cmd === 'comment') {
          if (st.failComment) return { code: 1, stdout: '', stderr: '' };
          st.clock += 1;
          item.comments.push({ id: 'c' + st.clock, created_at: new Date(Date.UTC(2026, 11, 6, 10, 0, st.clock)).toISOString(), text });
          save();
          return { code: 0, stdout: '', stderr: '' };
        }
        if (cmd === 'transition') {
          if (mode === 'fail') return { code: 1, stdout: '', stderr: '' };
          const state = a[a.indexOf('--state') + 1];
          item.state = state;
          item.group = GROUPS[state] || 'unstarted';
          save();
          return { code: 0, stdout: '', stderr: '' };
        }
        return { code: 2, stdout: '', stderr: '' };
      };
      const needsStdin = Array.isArray(args) && args[0] === 'comment' && args[args.indexOf('--text') + 1] === '-';
      if (needsStdin) {
        let inp = '';
        let ended = false;
        const finish = () => {
          if (ended) return;
          ended = true;
          setImmediate(() => {
            const res = runPlaneInproc(inp);
            if (res.code) cb(Object.assign(new Error(`exit ${res.code}`), { code: res.code }), res.stdout, res.stderr);
            else cb(null, res.stdout, res.stderr);
          });
        };
        return { stdin: { on() {}, write(c) { inp += String(c); }, end(c) { if (c !== undefined) inp += String(c); finish(); } }, kill() { return true; } };
      }
      return _asyncReply(cb, () => runPlaneInproc(''));
    }
    if (bin === process.execPath && Array.isArray(args) && args[0] === '--experimental-strip-types') {
      const scriptIdx = args.findIndex((a) => typeof a === 'string' && path.dirname(a) === checksDir);
      if (scriptIdx !== -1) {
        const script = path.basename(args[scriptIdx]);
        if (script === 'burn-check.ts') {
          if (!_inprocState.precheck) { _inprocState.precheck = true; return _realChildProcess.execFile(bin, args, opts, cb); }
          let inp = '';
          let ended = false;
          const finish = () => {
            if (ended) return;
            ended = true;
            setImmediate(() => {
              fs.writeFileSync(checkIn(script), inp);
              fs.writeFileSync(checkIn(script) + '.path', String((opts && opts.env ? opts.env : process.env).PATH));   // what the real child would have as PATH
              fs.appendFileSync(checkLog, script + ' ' + args.slice(scriptIdx + 1).join(' ') + ' cwd=' + (opts && opts.cwd ? opts.cwd : process.cwd()) + '\n');
              const mode = fs.readFileSync(checkMode(script), 'utf8');
              if (mode.startsWith('exit:')) {
                const code = Number(mode.slice(5));
                cb(Object.assign(new Error(`exit ${code}`), { code }), '', 'stand-in check failed\n');
              } else {
                cb(null, mode + '\n', '');
              }
            });
          };
          return { stdin: { on() {}, write(c) { inp += String(c); }, end(c) { if (c !== undefined) inp += String(c); finish(); } }, kill() { return true; } };
        }
      }
    }
  }
  return _realChildProcess.execFile(bin, args, opts, cb);
}
const _wrappedCp = { ..._realChildProcess, execFile: _wrappedExecFile };
const _wrappedRequire = (id) => (id === 'node:child_process' || id === 'child_process' ? _wrappedCp : require(id));
const globals = { T3, Effect, Schema, Option, setTimeout: heldSetTimeout, clearTimeout: heldClearTimeout, require: _wrappedRequire };

const stewardsMod = loadTs(path.join(wfDir, 'stewards.ts'), globals);
const mergeGateMod = loadTs(path.join(wfDir, 'merge-gate.ts'), globals);
loadTs(path.join(wfDir, 'change.ts'), globals);
loadTs(path.join(wfDir, 'vouch.ts'), globals);

// One run of a registered workflow: a fresh journal (names unique within the run), the agent calls it made returned beside the result.
function run(name, payload) {
  const wf = registered.find((w) => w.name === name);
  if (!wf) throw new Error(`${name} workflow not registered`);
  seenSteps = new Set();
  seenAgents = new Set();
  const from = agentCalls.length;
  const result = runEffectSync(wf.body(payload));
  return { result, calls: agentCalls.slice(from) };
}

// The same, for a workflow that awaits a command: the result is the awaited value.
// Every run gets a T3 run id and the body receives it as its second argument (`{ id }`), as T3 does; it is returned so a scenario can hand the same id to `endOfRun`.
let runIdSeq = 0;
async function runAsync(name, payload, runId = `t3run-${++runIdSeq}`) {
  const wf = registered.find((w) => w.name === name);
  if (!wf) throw new Error(`${name} workflow not registered`);
  seenSteps = new Set();
  seenAgents = new Set();
  const from = agentCalls.length;
  if (payload && payload.projectPath) script.repo = payload.projectPath;
  const result = await runEffectSync(wf.body(payload, { id: runId }));
  return { result, calls: agentCalls.slice(from), runId };
}
// A run of a workflow that suspends where `script.suspendAt` says: the run stops there (no result, no finalizer-free cleanup), the way T3 leaves a run waiting on an agent or an ask.
async function runUntilSuspended(name, payload) {
  const out = { suspended: false, runId: `t3run-${++runIdSeq}` };
  try {
    out.result = (await runAsync(name, payload, out.runId)).result;
  } catch (e) {
    if (!e || e.suspended !== true) throw e;
    out.suspended = true;
  }
  return out;
}
// What T3 does when a run is cancelled: it calls the workflow's `onEnd(payload, { id, outcome: "cancelled" })` once. Another outcome is what T3 passes when a run ends on its own.
// `runId` is the id the run was started with (`runAsync` and `runUntilSuspended` return it); none is an id T3 knows from some other run.
async function endOfRun(name, payload, outcome = 'cancelled', runId = 'unknown-' + Math.random().toString(36).slice(2, 8)) {
  const wf = registered.find((w) => w.name === name);
  if (!wf || typeof wf.opts.onEnd !== 'function') throw new Error(`${name} workflow registered no onEnd`);
  inOnEnd = true;
  try {
    return await runEffectSync(wf.opts.onEnd(payload, { id: runId, outcome, reason: outcome === 'cancelled' ? 'cancelled by the owner' : undefined }));
  } finally {
    inOnEnd = false;
  }
}
// the promise goes on `globalThis` so node_worker.js, which runs this script in a process that has more to do, can wait for the scenario to end
const runScenario = (body) => { globalThis.__scenarioDone = body().catch((e) => { console.error(e && e.stack || e); process.exit(1); }); };

function fail(msg) { throw new Error(msg); }
function same(actual, expected, what) {
  if (JSON.stringify(actual) !== JSON.stringify(expected)) fail(`${what}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
}

const seatModels = JSON.parse(fs.readFileSync(modelsPath, 'utf8'));
const modelOf = (s) => ({ instanceId: s.instanceId, model: s.model, options: s.options });

function newRepo() {
  const repo = fs.mkdtempSync(path.join(tmpRoot, 'repo-'));
  execFileSync('git', ['-C', repo, 'init', '-b', 'main'], { stdio: 'ignore' });
  execFileSync('git', ['-C', repo, 'config', 'user.email', 't@example.com'], { stdio: 'ignore' });
  execFileSync('git', ['-C', repo, 'config', 'user.name', 'Test'], { stdio: 'ignore' });
  fs.writeFileSync(path.join(repo, 'README.md'), 'hi\n', 'utf8');
  execFileSync('git', ['-C', repo, 'add', 'README.md'], { stdio: 'ignore' });
  execFileSync('git', ['-C', repo, 'commit', '-m', 'init'], { stdio: 'ignore' });
  setBar(repo, 'personal');
  return repo;
}
// The repo's bar comes from its origin remote and seats/bars.json, never from the payload: a scenario sets a repo's bar by changing the remote (the dotfiles repo is shared, any other cartwmic repo is personal).
const BAR_REMOTES = { personal: 'https://github.com/cartwmic/scratch.git', shared: 'https://github.com/cartwmic/dotfiles.git' };
function setBar(repo, bar) {
  const has = (() => { try { execFileSync('git', ['-C', repo, 'remote', 'get-url', 'origin'], { stdio: 'ignore' }); return true; } catch { return false; } })();
  execFileSync('git', ['-C', repo, 'remote', has ? 'set-url' : 'add', 'origin', BAR_REMOTES[bar]], { stdio: 'ignore' });
}
const dropWorktree = (repo, res) => { if (res.worktreePath) execFileSync('git', ['-C', repo, 'worktree', 'remove', '--force', res.worktreePath], { stdio: 'ignore' }); };
const logRows = () => {
  const f = path.join(tmpState, 'agent-ops', 'workflows.jsonl');
  return fs.existsSync(f) ? fs.readFileSync(f, 'utf8').trim().split('\n').map((l) => JSON.parse(l)) : [];
};
// A seat file for one scenario: the repo's real file, changed.
function seatFile(edit) {
  const copy = JSON.parse(JSON.stringify(seatModels));
  edit(copy);
  const f = path.join(tmpRoot, `models-${Math.random().toString(36).slice(2)}.json`);
  fs.writeFileSync(f, JSON.stringify(copy));
  return f;
}
// `extra.bar` is the scenario's way to say which bar the repo has: it sets the remote and is NOT sent (the workflows take no bar from a caller).
// Every payload gets its own Plane item (the stand-in answers any key with an open Todo item), so a run that pauses at a failed agent and never ends cannot hold the next run's item.
// A scenario that names `planeItem` (even `undefined` or blank) gets exactly that.
let planeItemSeq = 100;
const changePayload = (repo, extra = {}) => {
  const { bar, ...rest } = extra;
  setBar(repo, bar || 'personal');
  return { name: 'n' + Math.random().toString(36).slice(2, 8), project: '/registered/path', projectPath: repo, goal: 'goal', planeItem: `WORK-${++planeItemSeq}`, ...rest };
};
"""

CONTRACT = r"""
runScenario(async () => {
// 1. isScheduleEnabledInText works for every approved schedule (workflows and the plane-sync timer), including the last entry
const approvalsRaw = fs.readFileSync(approvalsPath, 'utf8');
const scheduled = JSON.parse(process.argv[6]);
// where each approved schedule runs: the stewards and the link renewal on the pod, the watchdog on both machines, the systemd timers (no systemd in the pod) on omarchy, the two CronJobs in the homelab cluster
const userTimers = JSON.parse(process.argv[8]);
const hostsOf = (n) => (n === 'watchdog-hourly' ? ['omarchy', 'agent-host'] : userTimers.includes(n) ? ['omarchy'] : ['seedbox-sweeper', 'syncthing-watch', 'homelab-steward-renovate'].includes(n) ? ['homelab-cluster'] : n === 'pve-pool01-replicate' ? ['pve'] : ['agent-host']);
for (const name of scheduled) {
  const host = hostsOf(name)[0];
  if (!stewardsMod.isScheduleEnabledInText(approvalsRaw, name, host)) fail(`isScheduleEnabledInText returned false for enabled entry: ${name}`);
  const disabled = approvalsRaw.replace(new RegExp(`(  ${name}:\\n[\\s\\S]*?enabled:\\s*)true`), '$1false');
  if (stewardsMod.isScheduleEnabledInText(disabled, name, host)) fail(`isScheduleEnabledInText returned true for disabled entry: ${name}`);
}
for (const name of JSON.parse(process.argv[7])) {
  if (stewardsMod.isScheduleEnabledInText(approvalsRaw, name)) fail(`removed steward still approved: ${name}`);
}

// `hosts:` on an entry: it runs only on a listed host (case ignored); without `hosts:` it runs anywhere; a damaged list is never "everywhere"
const APPROVED = ['approved_by: michael', 'approved_at: "2026-12-02"']; // an entry runs only when it also says who approved it and when
const entry = (lines) => `version: 1\nschedules:\n  other:\n    enabled: true\n    hosts: [elsewhere]\n${APPROVED.map((l) => `    ${l}`).join('\n')}\n  mine:\n${[...lines, ...APPROVED].map((l) => `    ${l}`).join('\n')}\n  after:\n    enabled: true\n${APPROVED.map((l) => `    ${l}`).join('\n')}\n`;
const on = (lines, host) => stewardsMod.isScheduleEnabledInText(entry(lines), 'mine', host);
same(on(['enabled: true'], 'any-host'), true, 'no hosts: runs on any host');
same(on(['enabled: true'], undefined), true, 'no hosts: needs no hostname');
same(on(['enabled: true', 'hosts: [agent-host, omarchy]'], 'omarchy'), true, 'an inline list names this host');
same(on(['enabled: true', 'hosts: [agent-host, omarchy]'], 'agent-host'), true, 'an inline list names this host (first)');
same(on(['enabled: true', 'hosts: [agent-host, omarchy]'], 'Omarchy'), true, 'the match ignores case');
same(on(['enabled: true', 'hosts: [agent-host, omarchy]'], 'laptop'), false, 'a host not on the list');
same(on(['enabled: true', 'hosts: [agent-host, omarchy]'], 'omarchy2'), false, 'a prefix of a listed name is not a match');
same(on(['hosts: [omarchy]', 'enabled: true'], 'omarchy'), true, 'hosts: before enabled:');
same(on(['hosts: [omarchy]', 'enabled: true'], 'laptop'), false, 'hosts: before enabled: still refuses another host');
same(on(['enabled: true', 'hosts: ["agent-host", \'omarchy\']  # where it runs'], 'omarchy'), true, 'quotes and a comment');
same(on(['enabled: true', 'hosts:', '  - agent-host', '  - omarchy', 'notes: x'], 'omarchy'), true, 'a block list names this host');
same(on(['enabled: true', 'hosts:', '  - agent-host', '  - omarchy', 'notes: x'], 'laptop'), false, 'a block list without this host');
same(on(['enabled: false', 'hosts: [omarchy]'], 'omarchy'), false, 'enabled: false wins over a listed host');
same(on(['enabled: true', 'hosts: [omarchy]'], undefined), false, 'hosts: with no hostname matches nothing');
for (const bad of ['hosts: []', 'hosts:', 'hosts: omarchy', 'hosts: {omarchy: 1}', 'hosts: [ , ]']) {
  same(on(['enabled: true', bad], 'omarchy'), false, `a damaged list (${bad}) never means everywhere`);
}
same(stewardsMod.isScheduleEnabledInText(entry(['enabled: true']), 'other', 'omarchy'), false, 'the neighbour entry list is its own');
same(stewardsMod.isScheduleEnabledInText(entry(['enabled: true']), 'after', 'omarchy'), true, 'the entry after one with hosts: is unaffected');

// One table of approval cases (tests/support/schedule_approval_cases.json), run by every reader of the file: this one, plane_sync_gate and qmd_refresh_check each run every row.
const caseTable = JSON.parse(fs.readFileSync(path.resolve(path.dirname(approvalsPath), '../../tests/support/schedule_approval_cases.json'), 'utf8')).cases;
if (caseTable.length < 30) fail(`the approval case table shrank to ${caseTable.length} rows`);
for (const c of caseTable) {
  const text = c.yaml.join('\n') + '\n';
  same(stewardsMod.scheduleApproval(text, c.name, c.host), { ok: c.ok, reason: c.reason }, `approval case ${c.id}`);
  same(stewardsMod.isScheduleEnabledInText(text, c.name, c.host), c.ok, `isScheduleEnabledInText case ${c.id}`);
}
// the reasons come in a fixed order: not-found, disabled, host-mismatch, approval-incomplete
same(stewardsMod.scheduleApproval(entry(['enabled: true', 'hosts: [omarchy]']), 'mine', undefined).reason, 'host-mismatch', 'hosts: with no hostname is a host mismatch, not an incomplete approval');
// the HEALTHY reply rule: the bare token, in any case, with at most one wrapper and one closing . or !; extra words are a report
for (const reply of ['HEALTHY', 'healthy', 'HEALTHY.', 'HEALTHY!', 'NONE', 'none', '**HEALTHY**', '`HEALTHY`', '__NONE__', '*healthy*', '**HEALTHY.**', '`HEALTHY`.', '  HEALTHY\n', '']) {
  same(stewardsMod.isHealthyReply(reply), true, `a healthy reply: ${JSON.stringify(reply)}`);
}
for (const reply of ['HEALTHY but X', 'HEALTHY\nbut X', 'HEALTHY \u2014 nothing to report', 'NOT HEALTHY', 'UNHEALTHY', 'HEALTHY-ish', 'HEALTHY..', '**HEALTHY', 'HEALTHYX', 'NONE of the above', 'pod x is down']) {
  same(stewardsMod.isHealthyReply(reply), false, `a flagged reply: ${JSON.stringify(reply)}`);
}
same(['HEALTHY but X', 'HEALTHY-ish', 'NONE of the above', '**HEALTHY**'].map(stewardsMod.startsWithAllClear), [true, true, true, true], 'replies that begin with the all-clear word');
same(['NOT HEALTHY', 'UNHEALTHY', 'pod x is down'].map(stewardsMod.startsWithAllClear), [false, false, false], 'replies that do not');
// the repo's own approvals file pins every entry: no entry leaves out `hosts:`; each steward and the link renewal runs on the pod only (never on both machines); the systemd timers stay on omarchy; the watchdog is on both
const shippedNames = [...approvalsRaw.matchAll(/^  ([A-Za-z0-9_-]+):\s*$/gm)].map((m) => m[1]);
const shippedHosts = approvalsRaw.match(/^    hosts: \[[^\]]+\]\s*$/gm) || [];
if (shippedNames.length < 1 || shippedHosts.length !== shippedNames.length) fail(`every shipped schedule needs a hosts: list: ${shippedHosts.length} of ${shippedNames.length}`);
for (const entryName of shippedNames) {
  const want = hostsOf(entryName);
  for (const host of ['omarchy', 'agent-host']) {
    same(stewardsMod.isScheduleEnabledInText(approvalsRaw, entryName, host), want.includes(host), `${entryName} on ${host}`);
  }
  // every shipped entry names who approved it and when: none is refused as incomplete on the host it runs on
  same(stewardsMod.scheduleApproval(approvalsRaw, entryName, want[0]), { ok: true, reason: 'ok' }, `${entryName} is fully approved`);
}

// 3. A steward body runs under the strict mock
const stewardRes = await runAsync('steward-token-efficiency', {});
if (stewardRes.result.outcome !== 'healthy' && stewardRes.result.outcome !== 'flagged') fail(`steward-token-efficiency failed under strict mock: ${JSON.stringify(stewardRes.result)}`);

// 4. change: a full shared-bar run, models from seats/models.json, Owner Intent verbatim, isolated worktree
const tmpRepo = newRepo();
const sentinelIntent = 'OWNER-INTENT-VERBATIM-SENTINEL-F1-0';
const customBranch = 'feat/f1-test-branch';
setBar(tmpRepo, 'shared'); // the bar comes from the repo's origin remote, not the payload
const changeRun = await runAsync('change', { name: 'f1-test', project: '/registered/mac/path', projectPath: tmpRepo, goal: 'test goal', branch: customBranch, ownerIntent: sentinelIntent, planeItem: 'WORK-90' });
const changeRes = changeRun.result;
if (changeRes.outcome !== 'completed') fail(`change workflow failed under strict mock: ${JSON.stringify(changeRes)}`);
if (!changeRes.worktreePath || path.resolve(changeRes.worktreePath) === path.resolve(tmpRepo) || !fs.existsSync(changeRes.worktreePath)) fail(`change workflow did not get an isolated worktree from T3: ${JSON.stringify(changeRes)}`);
if (changeRes.branch !== customBranch) fail(`change workflow ignored custom branch: got ${changeRes.branch}`);
dropWorktree(tmpRepo, changeRes);
if (!stepNames.includes('check-plan')) fail('change with an ownerIntent did not run the journaled check-plan step');
if (stepNames.indexOf('check-plan') < stepNames.indexOf('log-explore') || stepNames.indexOf('check-plan') > stepNames.indexOf('mark-plan-check-start')) fail('check-plan must run after explore-and-plan and before the reviewers');
same(intentCaptured('messages'), sentinelIntent, 'agent-check intent was given the owner intent verbatim');
same(intentCaptured('delivered'), 'VERDICT: PASS', 'agent-check intent was given the proposed plan');
same(intentCaptured('asks'), 'test goal', 'agent-check intent was given the goal as the asks');
if (intentCalls().length !== 1 || !/--turn-key change:f1-test\b/.test(intentCalls()[0]) || /--model/.test(intentCalls()[0])) fail(`unexpected agent-check intent call: ${JSON.stringify(intentCalls())}`);
if (!logRows().find((r) => r.workflow === 'change' && r.run === 'f1-test' && r.stage === 'check-plan' && r.outcome === 'passed' && typeof r.duration_ms === 'number')) fail('change did not log the check-plan outcome');
same(changeRun.calls.map((c) => c.name), ['explore-and-plan', 'plan-check-opus', 'plan-check-neon', 'implement', 'checkin-c1-opus', 'checkin-c1-neon', 'diff-review-opus', 'diff-review-neon'], 'change agent order: the dropped-asks check-in sits between implement and the diff review');
for (const c of changeRun.calls) {
  if (!String(c.opts.brief || '').includes(sentinelIntent)) fail(`change stage ${c.name} did not receive ownerIntent verbatim`);
}
const by = (n) => changeRun.calls.find((c) => c.name === n);
same(by('explore-and-plan').opts.model, modelOf(seatModels.planner), 'planner model');
same(by('implement').opts.model, modelOf(seatModels.builder), 'builder model');
seatModels.reviewers.forEach((r) => {
  same(by(`plan-check-${r.name}`).opts.model, modelOf(r), `${r.name} intent-check model`);
  same(by(`diff-review-${r.name}`).opts.model, modelOf(r), `${r.name} diff-review model`);
  if (!by(`diff-review-${r.name}`).opts.brief.includes(`Seat: Reviewer — ${r.label}`)) fail(`${r.name} brief does not name its seat from the config`);
});
const implCall = by('implement');
same(implCall.opts.workspace, { type: 'worktree', baseRef: 'HEAD', branch: customBranch }, 'the first builder call asks T3 for a worktree on the run branch (this repo has no origin/main, so HEAD; no startFromOrigin: nothing is fetched)');
same(implCall.worktreePath, changeRes.worktreePath, 'the worktree the run reports is the one T3 made for the builder');
for (const mark of ['mark-explore-start', 'mark-plan-check-start', 'mark-approval-start', 'mark-implement-start', 'mark-review-start']) {
  if (!stepNames.includes(mark)) fail(`missing journaled start-timestamp step: ${mark}`);
}
for (const st of ['explore-and-plan', 'plan-check', 'plan-approval', 'prepare-worktree', 'worktree-resolve', 'implement', 'checkin', 'verify', 'diff-review']) {
  if (!logRows().find((r) => r.workflow === 'change' && r.run === 'f1-test' && r.stage === st && typeof r.duration_ms === 'number')) fail(`change workflow did not log duration_ms for stage ${st}`);
}

// 5. Fail closed: an existing branch must NOT invoke implement or edit main
const callsBefore = intentCalls().length;
const existing = await runAsync('change', { name: 'f1-fail-closed', project: '/registered/mac/path', projectPath: tmpRepo, goal: 'must fail closed on existing branch', branch: customBranch, planeItem: 'WORK-91' });
if (existing.result.outcome !== 'worktree-failed') fail(`expected worktree-failed on existing branch, got ${JSON.stringify(existing.result)}`);
if (stepNames.filter((n) => n === 'check-plan').length !== 1 || intentCalls().length !== callsBefore) fail('a change with no ownerIntent ran agent-check intent');
if (existing.calls.find((c) => c.name === 'implement')) fail('change workflow invoked implement after prepare-worktree failed (fail-open onto main)!');

// 6. merge-gate never merges on a timeout or failing checks (it polls the PR's checks itself: pending past the ceiling is a timeout, a failing check blocks)
const GATE_URL = 'https://github.com/cartwmic/scratch/pull/1'; // a personal repo: merge-gate takes the bar from the PR's repo and seats/bars.json
setGh({ pr: { statusCheckRollup: [{ status: 'IN_PROGRESS', name: 'ci' }] } });
if ((await runAsync('merge-gate', { project: '/tmp', prUrl: GATE_URL, changeRecord: writeRecord() })).result.merged !== false) fail('merge-gate merged while a check was still pending past the ceiling!');
setGh({ pr: { statusCheckRollup: [{ status: 'COMPLETED', conclusion: 'FAILURE', name: 'ci' }] } });
if ((await runAsync('merge-gate', { project: '/tmp', prUrl: GATE_URL, changeRecord: writeRecord() })).result.merged !== false) fail('merge-gate merged when a check was failing!');
resetGh();
if (mergeGateMod.checksAreClean([{ state: 'FAILURE' }]).ok !== false) fail('checksAreClean failed open on StatusContext FAILURE!');
if (mergeGateMod.checksAreClean([{ state: 'PENDING' }]).ok !== false) fail('checksAreClean failed open on StatusContext PENDING!');
if (mergeGateMod.checksAreClean([{ status: 'COMPLETED', conclusion: '' }]).ok !== false) fail('checksAreClean failed open on empty CheckRun conclusion!');
if (mergeGateMod.checksAreClean([{ state: 'SUCCESS' }, { status: 'COMPLETED', conclusion: 'SUCCESS' }]).ok !== true) fail('checksAreClean rejected clean checks!');
for (const [what, rollup] of [['a rollup that is not a list', null], ['an empty rollup', []], ['only the gate\'s own status', [{ context: 'merge-gate/passed', state: 'SUCCESS' }]], ['a missing rollup', undefined]]) {
  if (mergeGateMod.checksAreClean(rollup).ok !== false) fail(`checksAreClean failed open on ${what}!`);
}
if (mergeGateMod.checksAreClean([{ state: 'SUCCESS' }, { context: 'merge-gate/passed', state: 'FAILURE' }, { name: 'merge-gate/passed', status: 'COMPLETED', conclusion: 'FAILURE' }]).ok !== true) fail('checksAreClean counted the gate\'s own status!');
if (mergeGateMod.checksAreClean([{ name: 'fast', status: 'COMPLETED', conclusion: 'SUCCESS' }, { name: 'ci-time-budget', status: 'COMPLETED', conclusion: 'FAILURE' }]).ok !== true) fail('checksAreClean blocked on advisory ci-time-budget FAILURE!');
if (mergeGateMod.checksAreClean([{ name: 'ci-time-budget', status: 'COMPLETED', conclusion: 'SUCCESS' }]).ok !== false) fail('checksAreClean failed open when only advisory ci-time-budget was present!');
if (mergeGateMod.checksPending([{ context: 'merge-gate/passed', state: 'PENDING' }]) !== false || mergeGateMod.checksPending([{ name: 'ci-time-budget', status: 'IN_PROGRESS' }]) !== false || mergeGateMod.checksPending([{ context: 'ci', state: 'PENDING' }]) !== true) fail('checksPending must ignore only gate and advisory checks');

console.log(JSON.stringify({ ok: true, workflows: registered.map((w) => w.name), triggers: Object.fromEntries(registered.map((w) => [w.name, w.opts.triggers])) }));
});
"""

REVIEWERS = r"""
runScenario(async () => {
const repo = newRepo();
const called = (calls, prefix) => calls.filter((c) => c.name.startsWith(prefix)).map((c) => c.name);

// the seat file with exactly one reviewer: one intent check and one diff review, nothing else
process.env.SEAT_MODELS_PATH = seatFile((m) => { m.reviewers = [m.reviewers[1]]; });
let one = await runAsync('change', changePayload(repo));
dropWorktree(repo, one.result);
same(called(one.calls, 'plan-check'), ['plan-check-neon'], 'intent checks with one reviewer');
same(called(one.calls, 'diff-review'), ['diff-review-neon'], 'diff reviews with one reviewer');
if (one.result.outcome !== 'completed') fail(`one reviewer, PASS: ${JSON.stringify(one.result)}`);
same(one.calls.find((c) => c.name === 'diff-review-neon').opts.model, modelOf(seatModels.reviewers[1]), 'the one reviewer runs on its configured model');

// the repo's own file: both reviewers, and the change passes only if every one of them passes
process.env.SEAT_MODELS_PATH = modelsPath;
const both = await runAsync('change', changePayload(repo));
dropWorktree(repo, both.result);
same(called(both.calls, 'plan-check'), ['plan-check-opus', 'plan-check-neon'], 'intent checks with two reviewers');
same(called(both.calls, 'diff-review'), ['diff-review-opus', 'diff-review-neon'], 'diff reviews with two reviewers');
if (both.result.outcome !== 'completed') fail(`two reviewers, both PASS: ${JSON.stringify(both.result)}`);
script.reply = (name) => (name.startsWith('diff-review-neon') ? 'VERDICT: FAIL\nnope' : passReply(name));
const split = await runAsync('change', changePayload(repo));
dropWorktree(repo, split.result);
if (split.result.outcome !== 'review-failed') fail(`one of two reviewers FAIL must be review-failed, got ${JSON.stringify(split.result)}`);
script.reply = passReply;

// fail closed: no seat file, an unreadable one, a bad option, and no reviewers each end the run before any agent starts, with the workflow's own outcome
const broken = {
  'missing file': '/nonexistent/models.json',
  'empty reviewers': seatFile((m) => { m.reviewers = []; }),
  'reviewers not a list': seatFile((m) => { m.reviewers = 'opus'; }),
  'options not an array': seatFile((m) => { m.planner.options = { effort: 'high' }; }),
  'option without a value': seatFile((m) => { m.builder.options = [{ id: 'effort' }]; }),
  'duplicate reviewer name': seatFile((m) => { m.reviewers[1].name = m.reviewers[0].name; }),
  'a seat is missing': seatFile((m) => { delete m.scout; }),
};
for (const [what, file] of Object.entries(broken)) {
  process.env.SEAT_MODELS_PATH = file;
  const r = await runAsync('change', changePayload(repo));
  if (r.result.outcome !== 'config-failed') fail(`${what}: expected config-failed, got ${JSON.stringify(r.result)}`);
  if (r.calls.length !== 0) fail(`${what}: an agent started although the seat file is unusable: ${JSON.stringify(r.calls.map((c) => c.name))}`);
}
process.env.SEAT_MODELS_PATH = modelsPath;
console.log(JSON.stringify({ ok: true }));
});
"""

NOTIFY = r"""
runScenario(async () => {
const repo = newRepo();
const NOTE = 'thread-for-the-coordinator';
// A run-end notice is one `t3 thread send <thread> -` whose stdin starts "[change · <run>] ended: <outcome>."
const endNotices = (name) => sends().filter((s) => s.stdin.startsWith(`[change · ${name}] ended:`));
function expectNotice(what, runOut, outcome, thread = NOTE) {
  if (!String(runOut.result.outcome).startsWith(outcome)) fail(`${what}: expected outcome ${outcome}, got ${JSON.stringify(runOut.result)}`);
  const n = endNotices(runOut.result.name);
  if (n.length !== 1) fail(`${what}: expected one run-end notice, got ${n.length}`);
  same(n[0].args, ['thread', 'send', thread, '-'], `${what}: the notice goes to the thread, message on stdin`);
  if (!n[0].stdin.includes(`ended: ${runOut.result.outcome}.`)) fail(`${what}: notice does not say the outcome: ${n[0].stdin}`);
}

// each way the run can end sends one notice to the thread it was given
const completed = await runAsync('change', changePayload(repo, { notifyThreadId: NOTE }));
dropWorktree(repo, completed.result);
expectNotice('completed', completed, 'completed');
if (!completed.result.worktreePath || !endNotices(completed.result.name)[0].stdin.includes(`Worktree: ${completed.result.worktreePath}`)) fail('the completed notice does not name the worktree');

script.reply = (name) => (name.startsWith('diff-review') ? 'VERDICT: FAIL' : 'VERDICT: PASS');
// a failing review is a churn stop now: the first round fixes, the second judge call (no progress) asks the owner, who aborts
script.answer = (name) => (name.startsWith('repair-stop') ? 'abort' : 'approve');
const reviewFailed = await runAsync('change', changePayload(repo, { notifyThreadId: NOTE }));
dropWorktree(repo, reviewFailed.result);
expectNotice('review-failed', reviewFailed, 'review-failed');
script.reply = passReply;
script.answer = () => 'approve';

execFileSync('git', ['-C', repo, 'branch', 'taken'], { stdio: 'ignore' });
expectNotice('worktree-failed', await runAsync('change', changePayload(repo, { notifyThreadId: NOTE, branch: 'taken' })), 'worktree-failed');

const verifyFailed = await runAsync('change', changePayload(repo, { notifyThreadId: NOTE, verifyCommand: 'exit 3' }));
dropWorktree(repo, verifyFailed.result);
expectNotice('verify-failed', verifyFailed, 'verify-failed');

script.answer = () => 'revise';
expectNotice('rejected', await runAsync('change', changePayload(repo, { notifyThreadId: NOTE, bar: 'shared' })), 'rejected');
script.answer = () => 'approve';

process.env.SEAT_MODELS_PATH = '/nonexistent/models.json';
expectNotice('config-failed', await runAsync('change', changePayload(repo, { notifyThreadId: NOTE })), 'config-failed');
process.env.SEAT_MODELS_PATH = modelsPath;

// no notifyThreadId in the payload: the environment's Coordinator thread is used
const fromEnv = await runAsync('change', changePayload(repo));
dropWorktree(repo, fromEnv.result);
expectNotice('env thread', fromEnv, 'completed', 'coord-thread');

// no thread id anywhere: the run stops before any agent starts and says so
const savedEnv = process.env.AGENT_COORDINATOR_THREAD_ID;
delete process.env.AGENT_COORDINATOR_THREAD_ID;
const noThread = await runAsync('change', changePayload(repo, { name: 'no-thread' }));
process.env.AGENT_COORDINATOR_THREAD_ID = savedEnv;
same(noThread.result.outcome, 'notify-thread-failed', 'a run with no Coordinator thread id stops');
if (noThread.calls.length !== 0) fail(`an agent started although there was no Coordinator thread: ${JSON.stringify(noThread.calls.map((c) => c.name))}`);
if (!logRows().some((r) => r.run === 'no-thread' && r.stage === 'end' && r.outcome === 'notify-thread-failed')) fail('notify-thread-failed is not logged as the end row');
if (endNotices('no-thread').length !== 0) fail('a notice was sent with no thread');

// a notice that cannot be delivered never changes what the run reports, and the failure is logged
setSendMode('fail');
const lost = await runAsync('change', changePayload(repo, { name: 'notice-lost', notifyThreadId: NOTE }));
dropWorktree(repo, lost.result);
setSendMode('ok');
if (lost.result.outcome !== 'completed') fail(`a failed notice masked the real outcome: ${JSON.stringify(lost.result)}`);
const lostRow = logRows().find((r) => r.run === 'notice-lost' && r.stage === 'ask-owner' && r.outcome === 'notify-failed');
if (!lostRow) fail('a failed notice is not logged as notify-failed');
if (!String(lostRow.detail).includes('t3 exit 1')) fail(`a failed notice row says why: ${JSON.stringify(lostRow)}`);
const sent = logRows().find((r) => r.run === completed.result.name && r.stage === 'ask-owner' && r.outcome === 'run-end-notified');
if (!sent || sent.runOutcome !== 'completed') fail(`a delivered notice is not logged as run-end-notified: ${JSON.stringify(sent)}`);
console.log(JSON.stringify({ ok: true }));
});
"""

SLICES = r"""
runScenario(async () => {
const repo = newRepo();
const gitIn = (dir, ...args) => execFileSync('git', ['-C', dir, ...args], { encoding: 'utf8' });
const names = (calls, prefix) => calls.filter((c) => c.name.startsWith(prefix)).map((c) => c.name);
const slicePair = [{ name: 'API', goal: 'build the api' }, { name: 'UI', goal: 'build the ui' }];
// What a slice builder does: write a file in the worktree the agent was given (and commit it, unless told to leave it).
function builds(files, { commit = true } = {}) {
  script.reply = (name, opts, ctx) => {
    if (name.startsWith('implement-slice-')) {
      const dir = ctx.worktreePath;
      const key = name.slice('implement-slice-'.length);
      for (const [file, text] of Object.entries(files[key] || {})) fs.writeFileSync(path.join(dir, file), text);
      if (commit) { gitIn(dir, 'add', '-A'); gitIn(dir, 'commit', '-m', `slice ${key}`); }
      return `built ${key}`;
    }
    return passReply(name);
  };
}
const sliceWorktrees = (calls) => calls.filter((c) => c.name.startsWith('implement-slice-')).map((c) => c.worktreePath);

// no slices, and one slice: the single builder in the run's worktree, as before
for (const slices of [undefined, [], [slicePair[0]]]) {
  script.reply = passReply;
  const before = allCalls.length;
  const r = await runAsync('change', changePayload(repo, slices === undefined ? {} : { slices }));
  dropWorktree(repo, r.result);
  same(names(r.calls, 'implement'), ['implement'], `slices ${JSON.stringify(slices)}: one builder`);
  if (r.result.outcome !== 'completed') fail(`slices ${JSON.stringify(slices)}: ${JSON.stringify(r.result)}`);
  same(r.calls.find((c) => c.name === 'implement').worktreePath, r.result.worktreePath, 'the single builder works in the run worktree');
  if (names(r.calls, 'prepare-run-branch').length) fail(`slices ${JSON.stringify(slices)}: the run branch comes from the one builder, no prepare call`);
}

// two slices that touch different files: built in their own worktrees, in parallel, merged into the run's branch before verify and review
builds({ '1-api': { 'api.txt': 'api\n' }, '2-ui': { 'ui.txt': 'ui\n' } });
const allBefore = allCalls.length;
const ok = await runAsync('change', changePayload(repo, { slices: slicePair, verifyCommand: 'test -f api.txt && test -f ui.txt' }));
same(names(ok.calls, 'implement'), ['implement-slice-1-api', 'implement-slice-2-ui'], 'one builder per slice, no whole-change builder');
if (ok.result.outcome !== 'completed') fail(`two clean slices: ${JSON.stringify(ok.result)}`);
const dirs = sliceWorktrees(ok.calls);
if (new Set(dirs).size !== 2 || dirs.includes(ok.result.worktreePath)) fail(`each slice needs its own worktree apart from the run's: ${JSON.stringify(dirs)}`);
for (const d of dirs) if (!fs.existsSync(d)) fail(`slice worktree ${d} is T3's to clean, not the workflow's: it must still be there`);
// the run branch exists before any slice starts: a builder call that changes nothing makes it, and each slice branches from it in a worktree T3 makes
same(names(ok.calls, 'prepare-run-branch'), ['prepare-run-branch'], 'one run-branch call');
for (const c of ok.calls.filter((x) => x.name.startsWith('implement-slice-'))) {
  for (const want of ['Slow suites.', `SUITE_RECEIPT_RUN=${ok.result.name} run-and-wake -- suite-receipt run --suite`, 'suite-receipt status', 'run-and-wake --wait <JOB_ID>']) if (!c.opts.brief.includes(want)) fail(`${c.name} brief lacks "${want}"`);
}
const prep = ok.calls.find((c) => c.name === 'prepare-run-branch');
same([prep.opts.workspace.type, prep.opts.workspace.baseRef, prep.opts.workspace.branch, prep.opts.workspace.startFromOrigin], ['worktree', 'HEAD', ok.result.branch, undefined], 'the run branch worktree');
same(prep.opts.model, modelOf(seatModels.builder_small), 'the run branch is made by the cheap builder');
for (const c of ok.calls.filter((x) => x.name.startsWith('implement-slice-'))) {
  same([c.opts.workspace.type, c.opts.workspace.baseRef], ['worktree', ok.result.branch], `${c.name} branches from the run branch`);
  if (!c.opts.workspace.branch.startsWith(`${ok.result.branch}-slice-`)) fail(`${c.name} slice branch: ${c.opts.workspace.branch}`);
}
same(ok.calls.map((c) => c.name).indexOf('prepare-run-branch') < ok.calls.map((c) => c.name).indexOf('implement-slice-1-api'), true, 'the run branch is made before the first slice');
same(allCalls.slice(allBefore).map((c) => c.concurrency), ['unbounded', 'unbounded', 'unbounded'], 'intent reviewers, slice builders and diff reviewers each run together');
same(allCalls.slice(allBefore).map((c) => c.n), [2, 2, 2], 'two of each');
for (const f of ['api.txt', 'ui.txt']) if (!fs.existsSync(path.join(ok.result.worktreePath, f))) fail(`${f} did not reach the run's worktree`);
if (gitIn(ok.result.worktreePath, 'log', '--merges', '--oneline').trim().split('\n').length !== 2) fail('each slice should come in by a --no-ff merge commit');
const kept = gitIn(repo, 'branch', '--list', '*-slice-*').trim().split('\n').filter(Boolean);
if (kept.length !== 2) fail(`slice branches are never deleted by the workflow, found: ${JSON.stringify(kept)}`);
const names2 = logRows().filter((r) => r.run === ok.result.name).map((r) => `${r.stage}:${r.outcome}`);
for (const want of ['worktree-resolve:resolved', 'merge-slices:merged', 'verify:passed']) if (!names2.includes(want)) fail(`log lacks ${want}: ${names2.join(', ')}`);
dropWorktree(repo, ok.result);

// the way back: parallel false builds and reviews one after another and gets the same result
builds({ '1-api': { 'api2.txt': 'api\n' }, '2-ui': { 'ui2.txt': 'ui\n' } });
const seqBefore = allCalls.length;
const seq = await runAsync('change', changePayload(repo, { slices: slicePair, parallel: false }));
dropWorktree(repo, seq.result);
if (seq.result.outcome !== 'completed') fail(`parallel false: ${JSON.stringify(seq.result)}`);
if (allCalls.length !== seqBefore) fail('parallel: false must not call Effect.all');

// builder left its work uncommitted: the merge step commits it rather than dropping it
builds({ '1-api': { 'api3.txt': 'api\n' }, '2-ui': { 'ui3.txt': 'ui\n' } }, { commit: false });
const dirty = await runAsync('change', changePayload(repo, { slices: slicePair }));
if (dirty.result.outcome !== 'completed') fail(`uncommitted slice work: ${JSON.stringify(dirty.result)}`);
for (const f of ['api3.txt', 'ui3.txt']) if (!fs.existsSync(path.join(dirty.result.worktreePath, f))) fail(`${f} was dropped`);
dropWorktree(repo, dirty.result);

// two slices that edit the same file differently: fail closed, no verify, no review, no slice worktree left, merge aborted, slice branches kept
builds({ '1-api': { 'README.md': 'api version\n' }, '2-ui': { 'README.md': 'ui version\n' } });
const bad = await runAsync('change', changePayload(repo, { slices: slicePair, notifyThreadId: 'thread-x' }));
if (bad.result.outcome !== 'slice-merge-conflict') fail(`conflicting slices: ${JSON.stringify(bad.result)}`);
if (names(bad.calls, 'diff-review').length !== 0) fail('a conflicting merge must not reach review');
for (const d of sliceWorktrees(bad.calls)) if (!fs.existsSync(d)) fail(`slice worktree ${d} must be left to T3 after a conflict, with its work`);
if (gitIn(bad.result.worktreePath, 'status', '--porcelain').trim()) fail('the run worktree is left mid-merge');
if (!gitIn(repo, 'branch', '--list', '*-slice-*').includes('slice-')) fail('slice branches should be kept after a conflict so no work is lost');
if (!bad.result.summary.includes('slice branches kept')) fail(`summary should name the kept branches: ${bad.result.summary}`);
if (sends().filter((x) => x.stdin.startsWith(`[change · ${bad.result.name}] ended: slice-merge-conflict`)).length !== 1) fail('a conflict still sends the one notice');
const conflictRows = logRows().filter((r) => r.run === bad.result.name).map((r) => `${r.stage}:${r.outcome}`);
for (const want of ['merge-slices:slice-merge-conflict', 'end:slice-merge-conflict']) if (!conflictRows.includes(want)) fail(`log lacks ${want}: ${conflictRows.join(', ')}`);
if (conflictRows.some((r) => r.startsWith('verify:'))) fail('verify ran after a conflict');
if (!bad.result.summary.includes('CONFLICT (content)') || !bad.result.summary.includes('README.md')) fail(`summary should name the conflicting file: ${bad.result.summary}`);
dropWorktree(repo, bad.result);

// three slices, the first two conflict and the third leaves a new file uncommitted: the third's work is committed on its kept branch, not lost with its worktree
const slicesOf3 = [...slicePair, { name: 'Docs', goal: 'write the docs' }];
script.reply = (name, opts, ctx) => {
  if (name.startsWith('implement-slice-')) {
    const dir = ctx.worktreePath;
    const key = name.slice('implement-slice-'.length);
    const mine = { '1-api': ['README.md', 'api version\n'], '2-ui': ['README.md', 'ui version\n'], '3-docs': ['DOCS.md', 'docs\n'] }[key];
    fs.writeFileSync(path.join(dir, mine[0]), mine[1]);
    if (key !== '3-docs') { gitIn(dir, 'add', '-A'); gitIn(dir, 'commit', '-m', `slice ${key}`); }
    return `built ${key}`;
  }
  return passReply(name);
};
const bad3 = await runAsync('change', changePayload(repo, { slices: slicesOf3 }));
if (bad3.result.outcome !== 'slice-merge-conflict') fail(`three slices, two conflicting: ${JSON.stringify(bad3.result)}`);
const docsBranch = gitIn(repo, 'branch', '--list', '*-3-docs').trim().replace(/^[*+]?\s*/, '');
if (!docsBranch) fail('the third slice branch should be kept');
if (!gitIn(repo, 'ls-tree', '-r', '--name-only', docsBranch).split('\n').includes('DOCS.md')) fail('slice 3 DOCS.md was lost: it must be committed on its kept branch');
if (gitIn(repo, 'status', '--porcelain', '--untracked-files=no').trim().includes('DOCS.md')) fail('DOCS.md should not be pending anywhere');
dropWorktree(repo, bad3.result);

// T3 loses a worktree: no entry in `git worktree list` for the branch. The run ends worktree-failed (one builder) or slice-worktree-failed (slices); nothing is verified or reviewed
script.loseWorktree = (name) => name === 'implement';
let lost = await runAsync('change', changePayload(repo, {}));
same(lost.result.outcome, 'worktree-failed', 'a run worktree T3 does not list');
if (lost.calls.some((c) => /^(checkin|diff-review|verify)/.test(c.name))) fail('a run with no worktree was reviewed');
if (!logRows().some((x) => x.run === lost.result.name && x.stage === 'worktree-resolve' && x.outcome === 'missing')) fail('a missing worktree is not logged worktree-resolve:missing');
script.loseWorktree = (name) => name === 'implement-slice-2-ui';
builds({ '1-api': { 'api9.txt': 'api\n' }, '2-ui': { 'ui9.txt': 'ui\n' } });
lost = await runAsync('change', changePayload(repo, { slices: slicePair }));
same(lost.result.outcome, 'slice-worktree-failed', 'a slice worktree T3 does not list');
if (lost.calls.some((c) => /^(checkin|diff-review|verify)/.test(c.name))) fail('a run with a lost slice worktree was reviewed');
if (!logRows().some((x) => x.run === lost.result.name && x.stage === 'end' && x.outcome === 'slice-worktree-failed')) fail('no slice-worktree-failed end row');
script.loseWorktree = null;
console.log(JSON.stringify({ ok: true }));
});
"""

INTENT = r"""
runScenario(async () => {
const repo = newRepo();
const INTENT = 'OWNER-INTENT-SENTINEL-F1-4';
const checkRows = (name) => logRows().filter((r) => r.workflow === 'change' && r.run === name && r.stage === 'check-plan');

// change: every way `agent-check intent` can answer maps to one of passed, warn, blocked, error, and the outcome is logged. It now blocks:
// a refusal (blocked, or a repeat refusal `let-through`) ends the run as plan-blocked before any reviewer or builder starts; `counted` (a flagged drop in shadow mode) gets one auto-revise and,
// when it is flagged again, goes to the owner (an unanswered or declined question ends the run as plan-failed). Only `error` (could not run, unreadable answer) is let through, logged and noted for the builder.
const expected = {
  pass: ['passed', 'completed'], 'skipped-off': ['passed', 'completed'],
  counted: ['warn', 'plan-failed'], 'let-through': ['warn', 'plan-blocked'], refused: ['blocked', 'plan-blocked'],
  'error-let-through': ['error', 'completed'], invalid: ['error', 'completed'], exit1: ['error', 'completed'], garbage: ['error', 'completed'],
};
for (const [mode, [outcome, ends]] of Object.entries(expected)) {
  setIntentMode(mode);
  const payload = changePayload(repo, { ownerIntent: INTENT });
  asks.length = 0;
  const r = await runAsync('change', payload);
  dropWorktree(repo, r.result);
  same(r.result.outcome, ends, `${mode}: how the run ends`);
  const rows = checkRows(payload.name);
  same(rows.map((x) => x.outcome), [outcome], `${mode}: logged outcome`);
  const built = r.calls.find((c) => c.name === 'implement');
  if (ends === 'completed') {
    const noted = built.opts.brief.includes('agent-check intent:');
    if (noted !== (outcome === 'error')) fail(`${mode} (${outcome}): builder note present=${noted}`);
  } else if (built) fail(`${mode}: the builder started although the run ended as ${ends}`);
  if (ends === 'plan-blocked' && r.calls.some((c) => c.name.startsWith('plan-check-'))) fail(`${mode}: reviewers ran after a refusal`);
  if (mode === 'counted') {
    same(r.calls.map((c) => c.name), ['explore-and-plan', 'plan-check-opus', 'plan-check-neon', 'revise-plan-r1', 'plan-check-opus-r1', 'plan-check-neon-r1'], 'counted: one auto-revise, then the same checks again');
    same(asks.map((a) => a.name), ['plan-blockers'], 'counted: flagged twice, so the owner is asked');
    if (logRows().filter((x) => x.run === payload.name && x.stage === 'check-plan-r1').length !== 1) fail('the second look is logged');
  }
}
// no ownerIntent, or only blanks: the check is not run and no step is journaled for it
const before = intentCalls().length;
for (const ownerIntent of [undefined, '   \n']) {
  const payload = changePayload(repo, ownerIntent === undefined ? {} : { ownerIntent });
  const r = await runAsync('change', payload);
  dropWorktree(repo, r.result);
  same(checkRows(payload.name), [], 'no check row without an owner intent');
}
same(intentCalls().length, before, 'agent-check intent was not called without an owner intent');

// the client: a command that hangs is an error after its timeout, and while it runs the event loop keeps turning
const client = loadTs(path.join(process.argv[6], 'intent-check.ts'), globals);
const slow = fakeBin('slow-intent', 'exec sleep infinity');   // only the client's own timeout ends it
const hung = await client.runAgentCheckIntent({ bin: slow, ownerIntent: 'x', delivered: 'y', turnKey: 'k', timeoutMs: 300 });
same(hung, { outcome: 'error', detail: 'could not run (missing binary or timeout)' }, 'a hung agent-check');
// The command says it is running, then waits to be let go: the event loop must turn while it does. A client that blocked the loop would never get
// to the release below, and the harness's hang guard fails the test.
const held = heldCommand('wait-intent', 'echo "intent-preservation: pass"');
const pendingCheck = client.runAgentCheckIntent({ bin: held.bin, ownerIntent: 'x', delivered: 'y', turnKey: 'k' });
await held.running();
await loopTurns(20);   // twenty turns of the event loop with the command still waiting
held.release();
const waited = await pendingCheck;
same(waited.outcome, 'passed', 'a slow agent-check that passes');
const leftovers = fs.readdirSync(os.tmpdir()).filter((n) => n.startsWith('agent-check-intent-'));
same(leftovers.length, 0, 'the client removes its temp files');

// merge-gate: the stand-in gh gives the PR's files and the verify read; the stand-in records merges. Every run carries the change record the gate now requires.
const intentFile = path.join(tmpRoot, 'owner-intent.txt');
fs.writeFileSync(intentFile, INTENT);
const PR = 'https://github.com/cartwmic/scratch/pull/7';
const SPR = 'https://github.com/cartwmic/dotfiles/pull/7'; // a shared repo
const gateRows = () => logRows().filter((r) => r.workflow === 'merge-gate' && r.prUrl === PR && r.action === 'check-plan');
const recordFor = (extra) => writeRecord(extra.intentFile && fs.existsSync(extra.intentFile) ? { intentFile: extra.intentFile, intentSha: sha256(fs.readFileSync(extra.intentFile, 'utf8')) } : extra.intentFile ? { intentFile: extra.intentFile, intentSha: 'f'.repeat(64) } : {});
const gate = async (extra, mode = 'pass') => {
  setIntentMode(mode);
  clearMerges();
  asks.length = 0;
  const { bar, ...rest } = extra; // a scenario's way to say which repo: the bar comes from the PR's repo, never from the payload
  return (await runAsync('merge-gate', { project: '/tmp', prUrl: bar === 'shared' ? SPR : PR, changeRecord: recordFor(rest), ...rest })).result;
};

// no intentFile: no check, the merge goes ahead. An intentFile that is named and does not exist now blocks: it used to be skipped.
let callsAt = intentCalls().length;
same(await gate({}), { merged: true, outcome: 'merged', prUrl: PR }, 'merge without an intentFile');
const missing = await gate({ intentFile: path.join(tmpRoot, 'no-such-file') });
same([missing.merged, missing.outcome], [false, 'blocked: change-record'], 'a named intent file that does not exist blocks');
same(intentCalls().length, callsAt, 'agent-check intent was not called without an existing intentFile');

// pass, warn and error let the merge go ahead and are logged; blocked stops it before anything is merged
const ran = [];
for (const [mode, outcome] of Object.entries({ pass: 'passed', counted: 'warn', 'error-let-through': 'error' })) {
  const before = gateRows().length;
  same(await gate({ intentFile }, mode), { merged: true, outcome: 'merged', prUrl: PR }, `merge-gate with ${mode}`);
  same(gateRows().slice(before).map((r) => r.outcome), [outcome], `merge-gate logged ${mode}`);
  same(mergeList(), ['merge'], `${mode}: merged once`);
  ran.push(outcome);
}
same(intentCaptured('messages'), INTENT, 'merge-gate gave agent-check the intent file text');
same(intentCaptured('delivered'), 'src/a.ts | +3 -1\nREADME.md | +2 -0', 'merge-gate gave agent-check the PR files');
if (!intentCalls().pop().includes(`--turn-key merge-gate:${PR}`)) fail('merge-gate turn key is not scoped to the PR');
const blockedBefore = gateRows().length;
same(await gate({ intentFile }, 'refused'), { merged: false, outcome: 'plan-blocked', prUrl: PR }, 'a refusal stops the merge');
same(mergeList(), [], 'a refused PR was never merged');
same(gateRows().slice(blockedBefore).map((r) => r.outcome), ['blocked'], 'the refusal is logged');
// on a shared repo the check comes before the question to the owner, so a blocked PR is never offered for approval
same(await gate({ intentFile, bar: 'shared' }, 'refused'), { merged: false, outcome: 'plan-blocked', prUrl: SPR }, 'a refusal on a shared repo');
same(asks.length, 0, 'the owner was not asked to approve a PR that agent-check refused');
script.answer = () => 'merge';
same(await gate({ intentFile, bar: 'shared' }, 'pass'), { merged: true, outcome: 'merged', prUrl: SPR }, 'a pass on a shared repo goes on to the owner');
same(asks.map((a) => a.name), ['approve-merge'], 'the owner was asked after the check passed');
// a PR whose files cannot be read is an error (logged), not a block
setGh({ pr: { files: [] } });
const emptyBefore = gateRows().length;
same(await gate({ intentFile }), { merged: true, outcome: 'merged', prUrl: PR }, 'an unreadable diff does not block');
same(gateRows().slice(emptyBefore).map((r) => [r.outcome, r.detail]), [['error', 'diff stat unavailable']], 'an unreadable diff is logged as an error');
console.log(JSON.stringify({ ok: true }));
});
"""

GATE_COMMON = r"""
const PRX = 'https://github.com/cartwmic/scratch/pull/7';
const PRXS = 'https://github.com/cartwmic/dotfiles/pull/7';
const gate = async (extra = {}, rec = {}, rest = {}) => { clearMerges(); asks.length = 0; const { bar, ...ex } = extra; return (await runAsync('merge-gate', { project: '/tmp', prUrl: bar === 'shared' ? PRXS : PRX, changeRecord: writeRecord(rec), ...ex, ...rest })).result; };
const statusPosts = () => ghPosts('status');
const lastStatus = () => statusPosts().slice(-1)[0];
const blockedWith = async (what, outcome, extra = {}, rec = {}) => {
  const before = statusPosts().length;
  const out = await gate(extra, rec);
  same([out.merged, out.outcome], [false, outcome], what);
  same(mergeList(), [], `${what}: nothing merged`);
  const posted = statusPosts().slice(before);
  same(posted.map((x) => [x.context, x.state]), [['merge-gate/passed', 'failure']], `${what}: one failure status on the one context`);
  if (posted[0].description.length > 140 || /[\n\r]/.test(posted[0].description)) fail(`${what}: status description breaks GitHub's limits: ${JSON.stringify(posted[0].description)}`);
  same(posted[0].sha, HEAD, `${what}: the status went to the PR head`);
};
"""

GATE_RECORD = r"""
runScenario(async () => {
""" + GATE_COMMON + r"""
// the pure rules, one at a time
const v = (over, head = HEAD) => mergeGateMod.validateChangeRecord({ outcome: 'completed', head: HEAD, reviews: [{ name: 'opus', verdict: 'pass' }], checkin: { state: 'passed', head: HEAD }, ...over }, head);
same(v({}).ok, true, 'a good record');
same(v({ outcome: 'review-failed' }).ok, false, 'outcome not completed');
same(v({ head: 'abc' }).ok, false, 'head not 40-hex');
same(v({}, 'c'.repeat(40)).ok, false, 'head is not the PR head');
same(v({ reviews: [] }).ok, false, 'no reviews');
same(v({ reviews: [{ name: 'opus', verdict: 'pass' }, { name: 'neon', verdict: 'fail' }] }).ok, false, 'one reviewer failed');
same(v({ checkin: undefined }).ok, false, 'no check-in');
same(v({ checkin: { state: 'pending', head: HEAD } }).ok, false, 'check-in neither passed nor signed off');
same(v({ checkin: { state: 'passed', head: 'e'.repeat(40) } }).ok, false, 'check-in covered another head');
same(v({ checkin: { state: 'signed-off', head: HEAD, reason: '  ' } }).ok, false, 'sign-off with no reason');
same(v({ checkin: { state: 'signed-off', head: HEAD, reason: 'owner read it' } }).ok, true, 'sign-off with a reason');
same(v({ checkin: { state: 'not-applicable', head: '' } }).ok, true, 'a run with no owner intent');
same(v({ intentOverride: { reason: '' } }).ok, false, 'override with no reason');
same(v({ closeoutOverride: { reason: ' ' } }).ok, false, 'closeout override with no reason');

// no record at all: blocked on both bars, with a failure status on the PR head
{
  const out = await runAsync('merge-gate', { project: '/tmp', prUrl: PRX });
  same([out.result.merged, out.result.outcome], [false, 'blocked: change-record'], 'no changeRecord');
  same(statusPosts().map((x) => [x.context, x.state, x.sha]), [['merge-gate/passed', 'failure', HEAD]], 'no changeRecord: one failure status');
  const sh = await runAsync('merge-gate', { project: '/tmp', prUrl: PRXS });
  same([sh.result.merged, sh.result.outcome], [false, 'blocked: change-record'], 'no changeRecord on the shared bar');
  same(asks.length, 0, 'the owner is not asked to merge a PR with no record');
}
const base = `/does/not/exist-${Math.random()}.json`;
same((await gate({ changeRecord: base })).outcome, 'blocked: change-record', 'an unreadable record');
fs.writeFileSync(path.join(tmpRoot, 'junk.json'), '{not json');
same((await gate({ changeRecord: path.join(tmpRoot, 'junk.json') })).outcome, 'blocked: change-record', 'a record that is not JSON');
for (const [what, rec] of Object.entries({
  'a record of a failed run': { outcome: 'review-failed' },
  'a record for another head': { head: 'c'.repeat(40), checkin: { state: 'passed', head: 'c'.repeat(40) } },
  'an unreviewed record': { reviews: [] },
  'a record with a failing reviewer': { reviews: [{ name: 'opus', verdict: 'pass', text: '' }, { name: 'neon', verdict: 'fail', text: '' }] },
  'a signed-off check-in with no reason': { checkin: { state: 'signed-off', head: HEAD, reason: '' } },
  'a check-in for another head': { checkin: { state: 'passed', head: 'e'.repeat(40) } },
})) await blockedWith(what, 'blocked: change-record', {}, rec);

// the intent file: named and vouched, or the merge is blocked
const intentFile = path.join(tmpRoot, 'intent.md');
fs.writeFileSync(intentFile, 'the owner intent\n');
const withIntent = { intentFile, intentSha: sha256('the owner intent\n') };
await blockedWith('an intent file named but the record holds no digest', 'blocked: change-record', { intentFile }, {});
await blockedWith('an intent file that changed since the run', 'blocked: change-record', { intentFile }, { intentFile, intentSha: sha256('older text') });
await blockedWith('an intent file that is missing', 'blocked: change-record', { intentFile: path.join(tmpRoot, 'gone.md') }, { intentFile: path.join(tmpRoot, 'gone.md'), intentSha: 'f'.repeat(64) });
for (const mode of ['fail', 'lowered', 'answer']) {
  setVouch(mode);
  await blockedWith(`vouch ${mode}`, 'blocked: change-record', { intentFile }, withIntent);
}
setVouch('ok');
// the record names the file even when the caller does not: it is still checked
await blockedWith('a record with a digest but a caller with no file, and the file changed', 'blocked: change-record', {}, { intentFile, intentSha: sha256('other') });
same((await gate({ intentFile }, withIntent)).outcome, 'merged', 'a vouched, unchanged intent file passes');
same(vouchCalls().pop(), `verify ${intentFile}`, 'merge-gate asked vouch to verify the file');

// owner comments: unread blocks, a failed read blocks, a missing binary blocks
setCs('unread');
await blockedWith('unread owner comments', 'blocked: comments-unread');
for (const [mode, key] of [['bad', 'comment-sync-failed'], ['unreadable', 'comment-sync-failed']]) {
  setCs(mode);
  await blockedWith(`comment-sync ${mode}`, `blocked: ${key}`);
}
setCs('clean');
process.env.MERGE_GATE_COMMENT_SYNC_BIN = '/nonexistent/comment-sync';
await blockedWith('a missing comment-sync', 'blocked: comment-sync-failed');
process.env.MERGE_GATE_COMMENT_SYNC_BIN = csBin;
// a closeout `change` published on shartifacts: an unread owner comment on it blocks the merge even when the PR has none; unreadable blocks; clean merges
const closeoutBin = (answer) => fakeBin(`cs-closeout-${answer}`, `echo "$*" >> '${csCallsFile}'\ncase "$*" in "check --shartifact closeout77") ${answer};; esac\nexit 0`);
process.env.MERGE_GATE_COMMENT_SYNC_BIN = closeoutBin('echo "comment-sync: 1 unread comment(s) on shartifact:closeout77"; exit 1');
await blockedWith('an unread owner comment on the closeout shartifact', 'blocked: comments-unread', {}, { closeoutShartifactId: 'closeout77' });
process.env.MERGE_GATE_COMMENT_SYNC_BIN = closeoutBin('exit 3');
await blockedWith('an unreadable closeout shartifact', 'blocked: comment-sync-failed', {}, { closeoutShartifactId: 'closeout77' });
process.env.MERGE_GATE_COMMENT_SYNC_BIN = closeoutBin('exit 1');
same((await gate({}, {})).outcome, 'merged', 'a record with no closeout id does not check one');
process.env.MERGE_GATE_COMMENT_SYNC_BIN = csBin;
fs.writeFileSync(csCallsFile, '');
same((await gate({}, { closeoutShartifactId: 'closeout77' })).outcome, 'merged', 'a clean closeout shartifact merges');
if (!csCalls().includes('check --shartifact closeout77')) fail(`the closeout was not checked: ${JSON.stringify(csCalls())}`);
if (!csCalls().some((c) => c === 'check --pr cartwmic/scratch#7')) fail(`comment-sync check was not run on the PR: ${JSON.stringify(csCalls())}`);
console.log(JSON.stringify({ ok: true }));
});
"""

GATE_BAR = r"""
runScenario(async () => {
""" + GATE_COMMON + r"""
const endNotices = (url, outcome) => sends().filter((x) => x.stdin.startsWith(`[merge-gate · ${url}] ended: ${outcome}`));
const rowsOf = (url, outcome) => logRows().filter((r) => r.workflow === 'merge-gate' && r.prUrl === url && r.action === 'resolve-bar' && r.outcome === outcome);
const posts = () => ghState().posts.length;

// a personal repo: the bar is read from the PR's repo and logged, the gate merges, and the Coordinator thread is told how the run ended
same(await gate(), { merged: true, outcome: 'merged', prUrl: PRX }, 'a personal PR merges');
if (!rowsOf(PRX, 'bar-resolved').some((r) => r.repo === 'cartwmic/scratch' && r.bar === 'personal')) fail('the resolved bar is not logged');
same(endNotices(PRX, 'merged').length, 1, 'one run-end notice');
same(endNotices(PRX, 'merged')[0].args, ['thread', 'send', 'coord-thread', '-'], 'it goes to the Coordinator thread, message on stdin');
same(asks.length, 0, 'a personal PR asks nobody');

// a shared repo with a payload that says personal: the payload is ignored, the owner is asked, and the difference is logged
script.answer = () => 'hold';
same((await gate({}, {}, { bar: 'personal', prUrl: PRXS })).outcome, 'held:hold', 'the payload cannot lower the bar');
same(asks.map((a) => a.name), ['approve-merge'], 'a shared PR asks the owner');
if (!rowsOf(PRXS, 'bar-payload-differs').length) fail('a payload bar that differs from the data is not logged');
same(endNotices(PRXS, 'held:hold').length, 1, 'a hold is told to the Coordinator thread');
// the notice comes before the card: the ask-notified row precedes the ask-answered row, and the thread was sent the question
const askRows = logRows().filter((r) => r.workflow === 'merge-gate' && r.run === PRXS && r.stage === 'ask-owner').map((r) => r.outcome);
same(askRows.filter((o) => o === 'ask-notified' || o === 'ask-answered'), ['ask-notified', 'ask-answered'], 'notice, then answer');
if (!sends().some((x) => x.stdin.includes('ask "approve-merge"') && x.stdin.includes(PRXS))) fail('the ask was not told to the Coordinator thread with the PR link');
script.answer = () => 'approve';

// a payload that says shared on a personal repo cannot raise the bar either
asks.length = 0;
same((await gate({}, {}, { bar: 'shared' })).outcome, 'merged', 'a personal repo is not made shared by the payload');
same(asks.length, 0, 'no owner question');

// an unknown repo, a url that is not a github pull request, a bad bars file: nothing is posted to GitHub, nothing merges, and the end is told
const stop = async (what, outcome, url, prep = () => {}, undo = () => {}, extra = {}) => {
  resetGh(); clearMerges(); asks.length = 0;
  prep();
  const out = (await runAsync('merge-gate', { project: '/tmp', prUrl: url, changeRecord: writeRecord(), ...extra })).result;
  undo();
  same(out, { merged: false, outcome, prUrl: url }, what);
  same(posts(), 0, `${what}: nothing was written to GitHub (no status, no comment)`);
  same(mergeList(), [], `${what}: nothing merged`);
  same(endNotices(url, outcome).length >= 1, true, `${what}: the end was told to the Coordinator thread`);
};
await stop('an unknown repo', 'bar-unknown', 'https://github.com/someone-else/thing/pull/3');
await stop('not a pull request url', 'bar-unknown', 'https://example.com/o/r/pull/3');
const goodBars = process.env.BARS_PATH;
await stop('a missing bars file', 'config-failed', PRX, () => { process.env.BARS_PATH = '/nonexistent/bars.json'; }, () => { process.env.BARS_PATH = goodBars; });
// a local project path must be the PR's repo
const local = newRepo();
same((await gate({}, {}, { projectPath: local })).outcome, 'merged', 'a project path that is the PR repo');
setBar(local, 'shared'); // origin is now cartwmic/dotfiles, not the PR's cartwmic/scratch
await stop('a project path of another repo', 'bar-unknown', PRX, () => {}, () => {}, { projectPath: local });

// no Coordinator thread id: the run ends `notify-thread-failed` before anything is posted to GitHub or asked, and the watchdog counts that outcome as a failure
const savedEnv = process.env.AGENT_COORDINATOR_THREAD_ID;
delete process.env.AGENT_COORDINATOR_THREAD_ID;
resetGh(); script.answer = () => 'merge'; clearMerges(); asks.length = 0;
const before = sends().length;
const noThread = (await runAsync('merge-gate', { project: '/tmp', prUrl: PRXS, changeRecord: writeRecord() })).result;
process.env.AGENT_COORDINATOR_THREAD_ID = savedEnv;
same(noThread, { merged: false, outcome: 'notify-thread-failed', prUrl: PRXS }, 'no thread id ends the run');
same([posts(), mergeList().length, asks.length, sends().length - before], [0, 0, 0, 0], 'nothing posted, merged, asked or sent');
if (!logRows().some((r) => r.workflow === 'merge-gate' && r.prUrl === PRXS && r.outcome === 'notify-thread-failed')) fail('notify-thread-failed is not logged');

// a notice that cannot be delivered never changes the outcome, and the failure is logged
resetGh(); setSendMode('fail');
same((await gate()).outcome, 'merged', 'a failed notice leaves the outcome alone');
setSendMode('ok');
if (!logRows().some((r) => r.workflow === 'merge-gate' && r.stage === 'ask-owner' && r.outcome === 'notify-failed' && r.runOutcome === 'merged')) fail('a failed run-end notice is not logged as notify-failed');
console.log(JSON.stringify({ ok: true }));
});
"""

GATE_STATUS = r"""
runScenario(async () => {
""" + GATE_COMMON + r"""
// a pass posts exactly one status, merge-gate/passed = success, on the head the record covers, then merges; the dual-reviewer summary is a PR comment
same(await gate(), { merged: true, outcome: 'merged', prUrl: PRX }, 'a good record merges');
same(statusPosts().map((x) => [x.context, x.state, x.sha]), [['merge-gate/passed', 'success', HEAD]], 'one success status');
if (statusPosts()[0].description.length > 140) fail('the description is over 140 characters');
const comments = ghPosts('comment');
same(comments.length, 1, 'one summary comment');
for (const want of ['opus: PASS', 'neon: PASS', HEAD, 'check-in']) if (!comments[0].body.toLowerCase().includes(want.toLowerCase())) fail(`the summary lacks ${want}: ${comments[0].body}`);
same(comments[0].route, 'repos/cartwmic/scratch/issues/7/comments', 'the comment went to the PR');
same(mergeList(), ['merge'], 'merged once');
// the gate acked its own comment, so the next comment-sync check does not call it unread
if (!csCalls().includes(`ack --pr cartwmic/scratch#7 --ids issue:${comments[0].id}`)) fail(`the gate's own comment was not acked: ${JSON.stringify(csCalls())}`);
const order = (fs.readFileSync(ghCallsPath, 'utf8').trim().split('\n')).map((l) => JSON.parse(l)).filter((a) => a[0] === 'api' && a.includes('POST')).map((a) => (a.find((x) => x.startsWith('repos/')).includes('/comments') ? 'comment' : 'status'));
same(order, ['comment', 'status'], 'the summary comment comes before the pass status');

// the same SHA again after a failure: the failure status sits in the rollup and is ignored. And when the gate's ack of its own comment failed once, the next run acks it before it checks,
// so the gate's own comment is never what blocks it
resetGh(); fs.writeFileSync(csCallsFile, '');
setCs('ackfail');
const failed = await gate({}, { reviews: [] });
same(failed.merged, false, 'first run blocked');
same((await gate()).outcome, 'merged', 'a run whose own ack failed still merges (the failure is logged)');
const firstComment = ghPosts('comment')[0].id;
setCs('clean'); fs.writeFileSync(csCallsFile, '');
setGh({ pr: { statusCheckRollup: [{ context: 'merge-gate/passed', state: 'FAILURE' }, { name: 'ci', status: 'COMPLETED', conclusion: 'SUCCESS' }] } });
same(await gate(), { merged: true, outcome: 'merged', prUrl: PRX }, 'the rerun on the same SHA passes: no deadlock');
same(statusPosts().map((x) => [x.context, x.state]), [['merge-gate/passed', 'failure'], ['merge-gate/passed', 'success'], ['merge-gate/passed', 'success']], 'only the one context');
const calls = csCalls();
const ackAt = calls.findIndex((c) => c.startsWith('ack --pr cartwmic/scratch#7 --ids ') && c.split('--ids ')[1].split(',').includes(`issue:${firstComment}`));
if (ackAt < 0 || ackAt > calls.indexOf('check --pr cartwmic/scratch#7')) fail(`an earlier gate comment must be acked before the check: ${JSON.stringify(calls)}`);
// a real failing check still blocks, and the gate's own failure is not what blocks
resetGh();
setGh({ pr: { statusCheckRollup: [{ context: 'merge-gate/passed', state: 'FAILURE' }, { name: 'ci', status: 'COMPLETED', conclusion: 'FAILURE' }] } });
same((await gate()).outcome, 'blocked: 1 failing/pending check(s)', 'a real failing check blocks');
resetGh();

// a status or comment that cannot be posted fails closed
setGh({ failPost: true });
same((await gate()).outcome, 'blocked: status-not-posted', 'a status that cannot be posted blocks');
same(mergeList(), [], 'and nothing is merged');
resetGh(); setGh({ failComment: true });
same((await gate()).outcome, 'blocked: review-comment-failed', 'a summary comment that cannot be posted blocks');
resetGh();
// a head that moved between the pass and the merge blocks
setGh({ moveAfterPost: true });
const moved = await gate();
same([moved.merged, moved.outcome], [false, 'blocked: head-moved'], 'a push after the pass blocks the merge');
same(mergeList(), [], 'the moved head was not merged');
resetGh();
// a PR that is no longer open gets no status; an unreadable PR gets none either, and neither merges
setGh({ pr: { state: 'CLOSED' } });
const closed = await gate();
same([closed.merged, closed.outcome], [false, 'blocked: state=CLOSED'], 'a closed PR');
same(statusPosts().length, 0, 'no status on a closed PR');
resetGh(); setGh({ failView: true });
same((await gate()).merged, false, 'an unreadable PR blocks');
same(statusPosts().length, 0, 'no status when the head cannot be read');
resetGh();
// the shared bar still asks the owner after the checks, and a hold posts nothing and merges nothing
script.answer = () => 'hold';
same((await gate({ bar: 'shared' })).outcome, 'held:hold', 'a hold');
same(statusPosts().length, 0, 'a hold posts no status');
script.answer = () => 'merge';
same((await gate({ bar: 'shared' })).outcome, 'merged', 'the owner merges');
same(asks.map((a) => a.name), ['approve-merge'], 'the owner was asked once');
resetGh();

// the merge is one `gh api PUT .../pulls/N/merge` pinned to the head the record covers, never pullRequests.act
resetGh();
same(await gate(), { merged: true, outcome: 'merged', prUrl: PRX }, 'a clean PR merges through gh api PUT');
same(ghPosts('merge').map((x) => [x.route, x.sha, x.merge_method]), [['repos/cartwmic/scratch/pulls/7/merge', HEAD, 'squash']], 'the merge URL is built from the PR URL and pinned to the record head');
same(ghState().mergeAttempts.length, 1, 'one call when GitHub accepts it');
resetGh();
same((await gate({}, {}, { mergeMethod: 'rebase' })).outcome, 'merged', 'a rebase merge');
same(ghPosts('merge').map((x) => x.merge_method), ['rebase'], 'the merge method is passed through');
// "Base branch was modified" (another PR landed first) is retried, then the merge goes through
resetGh(); setGh({ mergeReplies: ['base', 'base'] });
same((await gate()).outcome, 'merged', 'a base that moved twice still merges');
same(ghState().mergeAttempts.map((x) => x.reply), ['base', 'base', 'ok'], 'it tried three times');
same(mergeList(), ['merge'], 'and merged once');
// a base that keeps moving ends as a block after the attempt limit, with a failure status and nothing merged
resetGh(); setGh({ mergeReplies: ['base', 'base', 'base', 'base', 'base'] });
const baseless = await gate();
same([baseless.merged, baseless.outcome], [false, 'blocked: merge-race-exhausted'], 'a base that never settles blocks with its own outcome');
same(ghState().mergeAttempts.length, 3, 'three attempts, then it stops');
same(logRows().filter((r) => r.workflow === 'merge-gate' && r.action === 'merge-retry').slice(-2).map((r) => [r.attempt, r.of]), [[1, 3], [2, 3]], 'each retry of the exhausted run is logged');
same(statusPosts().slice(-1).map((x) => [x.state, x.description.startsWith('merge-race-exhausted')]), [['failure', true]], 'the failure status names the cause');
// a replay: the PR is already MERGED on the record's head, so nothing is sent again
resetGh(); setGh({ mergedAfterPost: true });
same((await gate()).outcome, 'merged', 'a replay of merge-pr finds the PR merged on the reviewed head');
same([ghState().mergeAttempts.length, mergeList()], [0, []], 'and sends no PUT');
// the call errors but the PR was merged: read again on the right head, that is a success and nothing more is sent
resetGh(); setGh({ mergeReplies: ['error-merged'] });
same((await gate()).outcome, 'merged', 'an error followed by MERGED on the reviewed head counts as merged');
same(ghState().mergeAttempts.length, 1, 'no second PUT');
// the head moved under the pin: GitHub's own message ends the run at once, no retry
resetGh(); setGh({ mergeReplies: ['head'] });
const headless = await gate();
same([headless.merged, headless.outcome], [false, 'blocked: head-moved'], 'GitHub refused the pinned head');
same(ghState().mergeAttempts.length, 1, 'a moved head is not retried');
// any other refusal is a block and is not retried
resetGh(); setGh({ mergeReplies: ['refuse'] });
same((await gate()).outcome, 'blocked: merge-failed', 'a PR GitHub will not merge');
same(ghState().mergeAttempts.length, 1, 'an unmergeable PR is not retried');
// HTTP 200 with merged:false is not a merge, and HTTP 200 with merged:true is
resetGh(); setGh({ mergeReplies: ['false200'] });
same((await gate()).outcome, 'blocked: merge-failed', 'a 200 that says merged:false is not trusted');
same(mergeList(), [], 'and nothing was merged');
// the classifier on its own: GitHub's text, stdout and stderr both read, a merged:true 200 trusted whatever the stderr says
const okBody = JSON.stringify({ merged: true, message: 'Pull Request successfully merged' });
same(mergeGateMod.classifyMerge({ code: 0, stdout: okBody, stderr: 'warning: Base branch was modified earlier' }).kind, 'merged', 'a 200 with merged:true wins over words on stderr');
same(mergeGateMod.classifyMerge({ code: 1, stdout: '', stderr: 'gh: Base branch was modified. Review and try the merge again. (HTTP 405)' }).kind, 'base-moved', 'the message on stderr');
same(mergeGateMod.classifyMerge({ code: 1, stdout: JSON.stringify({ message: 'Base branch was modified. Review and try the merge again.' }), stderr: '' }).kind, 'base-moved', 'the message in the body on stdout');
same(mergeGateMod.classifyMerge({ code: 1, stdout: '', stderr: 'gh: Head branch was modified. Review and try the merge again. (HTTP 409)' }).kind, 'head-moved', 'a moved head');
same(mergeGateMod.classifyMerge({ code: 1, stdout: '', stderr: 'gh: Pull Request is not mergeable (HTTP 405)' }).kind, 'failed', 'any other refusal');
same(mergeGateMod.classifyMerge({ code: null, stdout: '', stderr: '' }).kind, 'failed', 'a call that could not run');
same(mergeGateMod.classifyMerge({ code: 0, stdout: 'not json', stderr: '' }).kind, 'failed', 'a 200 that is not a merge answer');
resetGh();

// forged statuses: a merge-gate/* status on the head that the gate did not post is logged as foreign; the gate's own are not
setGh({ statuses: [{ id: 999, context: 'merge-gate/passed', state: 'success', creator: { login: 'someone' } }, { id: 998, context: 'ci/other', state: 'success', creator: { login: 'x' } }] });
await gate();
await gate();
const rows = logRows().filter((r) => r.workflow === 'merge-gate');
same(rows.filter((r) => r.action === 'foreign-status').map((r) => [r.id, r.context, r.creator]), [[999, 'merge-gate/passed', 'someone'], [999, 'merge-gate/passed', 'someone']], 'only the forged status is foreign, on each run');
const ids = rows.filter((r) => r.action === 'status-posted').map((r) => r.id);
if (ids.length < 2 || new Set(ids).size !== ids.length) fail(`every status the gate posts is logged with its id: ${JSON.stringify(ids)}`);
console.log(JSON.stringify({ ok: true }));
});
"""

GATE_WAIT = r"""
runScenario(async () => {
""" + GATE_COMMON + r"""
// the gate waits for the PR's other checks itself: pending checks are waited for, then the merge goes ahead
setGh({ pr: { statusCheckRollup: [{ status: 'IN_PROGRESS', name: 'ci' }] } });
process.env.MERGE_GATE_WAIT_MS = '5000';
setTimeout(() => setGh({ pr: { statusCheckRollup: [{ status: 'COMPLETED', conclusion: 'SUCCESS', name: 'ci' }] } }), 150);
const t0 = Date.now();
same((await gate()).outcome, 'merged', 'merged once the pending check finished');
if (Date.now() - t0 < 100) fail('the gate did not wait for the pending check');
// an empty list is not "no checks" right after a push: it counts as pending for the settle window; still empty after it, the gate fails closed and merges nothing
resetGh();
setGh({ pr: { statusCheckRollup: [] } });
process.env.MERGE_GATE_SETTLE_MS = '300';
const t1 = Date.now();
same((await gate()).outcome, 'blocked: no-checks', 'an empty check list blocks after the settle window');
if (Date.now() - t1 < 250) fail(`an empty check list was judged at once (${Date.now() - t1}ms): CI may not have registered yet`);
same(mergeList(), [], 'a PR with no checks is never merged');
same(ghPosts('status').slice(-1).map((x) => [x.state, x.description.startsWith('no-checks')]), [['failure', true]], 'the block posts a failure status that names no-checks');
// only the gate's own status on the head is the same as no check at all
resetGh();
setGh({ pr: { statusCheckRollup: [{ context: 'merge-gate/passed', state: 'SUCCESS' }] } });
same((await gate()).outcome, 'blocked: no-checks', 'the gate\'s own status is not a check');
// a rollup gh did not give as a list is a failed read, not a pass
resetGh();
setGh({ pr: { statusCheckRollup: null } });
same((await gate()).outcome, 'blocked: check list unreadable 3 times', 'an unreadable check list blocks');
same(mergeList(), [], 'an unreadable check list is never merged');
// checks that show up during the settle window are judged: here one fails
resetGh();
setGh({ pr: { statusCheckRollup: [] } });
setTimeout(() => setGh({ pr: { statusCheckRollup: [{ status: 'COMPLETED', conclusion: 'FAILURE', name: 'ci' }] } }), 100);
same((await gate()).outcome, 'blocked: 1 failing/pending check(s)', 'a check that appeared in the settle window and failed');
process.env.MERGE_GATE_SETTLE_MS = '0';
// the gate's own status never counts as pending, so a first run, where branch protection waits on merge-gate/passed, is not stuck
resetGh();
setGh({ pr: { statusCheckRollup: [{ context: 'merge-gate/passed', state: 'PENDING' }, { name: 'ci', status: 'COMPLETED', conclusion: 'SUCCESS' }] } });
same((await gate()).outcome, 'merged', 'the gate ignores its own pending status');
// a check that never finishes times out with no status and no merge
resetGh();
process.env.MERGE_GATE_WAIT_MS = '120';
setGh({ pr: { statusCheckRollup: [{ status: 'IN_PROGRESS', name: 'ci' }] } });
const timed = await gate();
same([timed.merged, timed.outcome], [false, 'blocked: checks timed out'], 'a check that never finishes');
same(statusPosts().length, 0, 'a timeout posts no status');
// gh that keeps failing is an error, not a hang
resetGh(); setGh({ failView: true });
process.env.MERGE_GATE_WAIT_MS = '60000';  // the 120 ms window of the case above would end before the third failure on a slow machine, and read as a timeout
same((await gate()).outcome, 'blocked: gh pr view failed 3 times', 'gh down');
console.log(JSON.stringify({ ok: true }));
});
"""

CHANGE_COMMON = r"""
const repo = newRepo();
const gitIn = (dir, ...args) => execFileSync('git', ['-C', dir, ...args], { encoding: 'utf8' });
const names = (calls) => calls.map((c) => c.name);
// Scripted replies by agent name: an exact name, or a prefix ending in `*`; a function gets (name, opts, ctx); ctx.worktreePath is the folder the agent works in. Anything else answers as a passing reviewer.
function scripted(map) {
  script.reply = (name, opts, ctx) => {
    for (const [k, v] of Object.entries(map)) {
      if (name === k || (k.endsWith('*') && name.startsWith(k.slice(0, -1)))) return typeof v === 'function' ? v(name, opts, ctx) : v;
    }
    return passReply(name);
  };
}
// What a builder does in the worktree it was given: write a file, and commit it unless told to leave it.
const writes = (file, text = 'x\n', commit = true) => (name, opts, ctx) => {
  const dir = ctx.worktreePath;
  fs.writeFileSync(path.join(dir, file), text);
  if (commit) { gitIn(dir, 'add', '-A'); gitIn(dir, 'commit', '-m', `write ${file}`); }
  return `built ${file}`;
};
const recordOf = (res) => JSON.parse(fs.readFileSync(res.summary.match(/Change record: (\S+)/)[1], 'utf8'));
const recordFileFor = (name) => path.join(tmpState, 'agent-ops', 'change-records', `${name}.json`);
const endRows = (name) => logRows().filter((r) => r.workflow === 'change' && r.run === name && r.stage === 'end').map((r) => r.outcome);
const reset = () => { script.reply = passReply; script.answer = () => 'approve'; script.reason = () => 'a stated reason'; script.fails = () => null; asks.length = 0; fs.writeFileSync(churnCalls, ''); fs.writeFileSync(churnQueue, ''); setChurnDefault('churn'); setIntentMode('pass'); setCs('clean'); setVouch('ok'); };
const done = async (payload) => { const r = await runAsync('change', payload); dropWorktree(repo, r.result); return r; };
const artifactOf = (name) => path.join(os.tmpdir(), `t3-change-${name}-intent.md`);
"""

CHANGE_GATE = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const INTENT_TEXT = 'OWNER-INTENT-GATE-SENTINEL';
const long = 'F'.repeat(2500);
const opusFixture = 'I used the review-plans skill. **Verdict: needs revision.** The plan is careful and close, but two problems remain.';
const neonFixture = `Requested model gemini-4-neon; the provider reported running gemini-4-neon-high.\n\nTests pass overall. ${long}\n**VERDICT: NEEDS REVISION** the plan misses X`;

// a reviewer that fails the plan: one auto-revise by the planner, the same checks again on the revised plan, then the run goes on
reset();
scripted({ 'explore-and-plan': 'PLAN-V1', 'revise-plan-r1': 'PLAN-V2-REVISED', 'plan-check-opus': opusFixture, 'plan-check-neon': neonFixture });
let p = changePayload(repo, { ownerIntent: INTENT_TEXT });
let r = await done(p);
same(r.result.outcome, 'completed', 'a revised plan that then passes');
same(names(r.calls), ['explore-and-plan', 'plan-check-opus', 'plan-check-neon', 'revise-plan-r1', 'plan-check-opus-r1', 'plan-check-neon-r1', 'implement', 'checkin-c1-opus', 'checkin-c1-neon', 'diff-review-opus', 'diff-review-neon'], 'agent order with one revise');
same(r.calls.find((c) => c.name === 'revise-plan-r1').opts.model, modelOf(seatModels.planner), 'the planner revises');
const brief = r.calls.find((c) => c.name === 'implement').opts.brief;
if (!brief.includes('PLAN-V2-REVISED') || brief.includes('PLAN-V1')) fail('the builder must get the revised plan');
if (!r.calls.find((c) => c.name === 'revise-plan-r1').opts.brief.includes(INTENT_TEXT)) fail('the revise brief lacks the Owner Intent');
same(asks.length, 0, 'no question when the revise fixes it');
const art = fs.readFileSync(artifactOf(p.name), 'utf8');
for (const want of ['PLAN-V2-REVISED', 'FAIL', 'the plan misses X', 'F'.repeat(2400), 'round 1', INTENT_TEXT === '' ? '' : sha256(INTENT_TEXT).slice(0, 12)]) if (!art.includes(want)) fail(`the artifact lacks ${want.slice(0, 40)}`);
if (!logRows().some((x) => x.run === p.name && x.stage === 'plan-gate' && x.outcome === 'passed-after-revise')) fail('the gate outcome is not logged');

// still failing after the revise: the owner is asked, naming the artifact; stop ends the run before a worktree exists
reset();
scripted({ 'plan-check-neon*': 'VERDICT: FAIL\nstill wrong' });
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same([r.result.outcome, r.result.worktreePath], ['plan-failed', ''], 'a plan that still fails and the owner stops it');
same(asks.map((a) => a.name), ['plan-blockers'], 'asked once');
if (!asks[0].opts.title.includes(artifactOf(p.name)) || !asks[0].opts.title.includes('neon')) fail(`the blocker question must name the artifact and the reviewer: ${asks[0].opts.title}`);
same(asks[0].opts.choices.map((c) => [c.value, Boolean(c.requireReason)]), [['override', true], ['stop', false]], 'override needs a reason');
if (r.calls.some((c) => c.name === 'implement')) fail('the builder started after plan-failed');
if (!endRows(p.name).includes('plan-failed')) fail('no end row for plan-failed');
// the owner overrides with a reason: the run goes on and the record carries it
script.answer = (n) => (n === 'plan-blockers' ? { choice: 'override', reason: 'owner accepts the open point' } : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await runAsync('change', p);
same(r.result.outcome, 'completed', 'an override with a reason');
same(recordOf(r.result).intentOverride, { reason: 'owner accepts the open point' }, 'the record carries the override');
if (!fs.readFileSync(artifactOf(p.name), 'utf8').includes('Owner override')) fail('the artifact does not show the override');
if (!r.calls.find((c) => c.name === 'implement').opts.brief.includes('owner overrode the intent gate')) fail('the builder is not told of the override');
if (!logRows().some((x) => x.run === p.name && x.stage === 'plan-gate' && x.outcome === 'override')) fail('the override is not logged');
dropWorktree(repo, r.result);
// an override with no reason, or no answer, is not an override
for (const answer of [{ choice: 'override', reason: '  ' }, 'override']) {
  script.answer = (n) => (n === 'plan-blockers' ? answer : 'approve');
  script.reason = () => '';
  same((await done(changePayload(repo, { ownerIntent: INTENT_TEXT }))).result.outcome, 'plan-failed', `override with no reason: ${JSON.stringify(answer)}`);
}

// the plan loop has no cap of one: while the judge sees progress the planner keeps revising; the first churn (or a judge that cannot tell) asks the owner, naming why the loop stopped
reset();
scripted({ 'plan-check-neon*': 'VERDICT: FAIL\nstill wrong', 'revise-plan-*': (n) => `PLAN-${n}` });
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
queueChurn('progress', 'progress');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'plan-failed', 'a plan that never passes ends when the judge sees churn');
same(names(r.calls).filter((n) => n.startsWith('revise-plan')), ['revise-plan-r1', 'revise-plan-r2', 'revise-plan-r3'], 'three revises while the judge sees progress');
same(names(r.calls).filter((n) => n.startsWith('plan-check-neon')), ['plan-check-neon', 'plan-check-neon-r1', 'plan-check-neon-r2', 'plan-check-neon-r3'], 'the reviewers look again after each revise');
same(churnInputs().map((c) => [c.input.kind, c.input.rounds.map((x) => x.round)]), [['plan', [0, 1]], ['plan', [0, 1, 2]], ['plan', [0, 1, 2, 3]]], 'the judge gets every plan round, the first review being round 0');
if (!churnInputs()[0].input.rounds[1].diff.includes('PLAN-revise-plan-r1')) fail('the judge was not shown what the revise changed');
if (!churnInputs()[0].input.rounds[0].findings.some((f) => f.includes('neon: still wrong'))) fail('the judge was not shown the findings');
same(asks.map((a) => a.name), ['plan-blockers'], 'one question, when the loop stops');
if (!asks[0].opts.title.includes('the repair loop stopped: churn: stub churn')) fail(`the question must say why the loop stopped: ${asks[0].opts.title}`);
same(logRows().filter((x) => x.run === p.name && x.stage === 'repair-round').map((x) => [x.kind, x.round, x.outcome]), [['plan', 1, 'progress'], ['plan', 2, 'progress'], ['plan', 3, 'churn']], 'every plan verdict is logged');
// a judge that cannot run is a stop, not a free pass
reset();
scripted({ 'plan-check-neon*': 'VERDICT: FAIL\nstill wrong' });
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
queueChurn('error');
r = await done(changePayload(repo, { ownerIntent: INTENT_TEXT }));
same(r.result.outcome, 'plan-failed', 'a judge that cannot run stops the plan loop');
same(names(r.calls).filter((n) => n.startsWith('revise-plan')), ['revise-plan-r1'], 'no second revise');
if (!asks[0].opts.title.includes('uncertain')) fail(`the question must say the judge could not tell: ${asks[0].opts.title}`);
// the budget stops a plan loop the judge keeps calling progress
{
  const savedBudget = process.env.CHANGE_REPAIR_BUDGET_MS;
  process.env.CHANGE_REPAIR_BUDGET_MS = '1';
  reset();
  scripted({ 'plan-check-neon*': 'VERDICT: FAIL\nstill wrong' });
  script.answer = (n) => (n.startsWith('repair-budget') ? 'abort' : n === 'plan-blockers' ? 'stop' : 'approve');
  queueChurn('progress');
  r = await done(changePayload(repo, { ownerIntent: INTENT_TEXT }));
  if (savedBudget === undefined) delete process.env.CHANGE_REPAIR_BUDGET_MS; else process.env.CHANGE_REPAIR_BUDGET_MS = savedBudget;
  same(asks.map((a) => a.name), ['repair-budget-plan-r2', 'plan-blockers'], 'the budget question, then the blockers');
  same(names(r.calls).filter((n) => n.startsWith('revise-plan')), ['revise-plan-r1'], 'no revise past the budget');
}

// a reply with no verdict at all is a blocker, and so is a verdict word that is not after the label
reset();
scripted({ 'plan-check-opus*': 'looks great to me, ship it', 'plan-check-neon*': 'The tests pass and checks pass. VERDICT: NEEDS REVISION' });
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'plan-failed', 'no verdict, and a buried verdict');
if (!asks[0].opts.title.includes('opus: reviewer failed') || !asks[0].opts.title.includes('neon: did not pass')) fail(`blockers named wrongly: ${asks[0].opts.title}`);

// a run with no owner intent is still gated by its reviewers (no agent-check step, no check-in)
reset();
scripted({ 'plan-check-neon*': 'VERDICT: FAIL' });
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
p = changePayload(repo, {});
r = await done(p);
same(r.result.outcome, 'plan-failed', 'reviewers gate a run with no owner intent');
if (stepNames.includes('check-plan') && logRows().some((x) => x.run === p.name && x.stage === 'check-plan')) fail('agent-check ran without an owner intent');

// agent-check itself: a refusal ends the run at once; an error is let through, logged, and told to the builder
reset();
setIntentMode('refused');
r = await done(changePayload(repo, { ownerIntent: INTENT_TEXT }));
same([r.result.outcome, names(r.calls)], ['plan-blocked', ['explore-and-plan']], 'a refusal needs no reviewer');
setIntentMode('error-let-through');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'completed', 'agent-check error is let through');
if (!r.calls.find((c) => c.name === 'implement').opts.brief.includes('could not run')) fail('the builder is not told agent-check could not run');
// each attempt gets its own turn key, so a rerun under the same name never reuses a refuse-once pass
const keys = intentCalls().filter((l) => l.includes('--turn-key change:')).map((l) => l.match(/--turn-key (\S+)/)[1]);
if (new Set(keys).size !== keys.length) fail(`turn keys repeat: ${JSON.stringify(keys)}`);

// the shared bar: the approve-plan prompt carries the absolute path of the readable plan and the verdicts, and the file holds the plan
reset();
scripted({ 'explore-and-plan': 'PLAN-SHARED-SENTINEL' });
p = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared' });
r = await done(p);
same(r.result.outcome, 'completed', 'shared bar');
same(asks.map((a) => a.name), ['approve-plan'], 'one question');
const title = asks[0].opts.title;
if (!path.isAbsolute(artifactOf(p.name)) || !title.includes(artifactOf(p.name))) fail(`the approval does not name the artifact path: ${title}`);
for (const want of ['opus PASS', 'neon PASS', 'blockers: 0']) if (!title.includes(want)) fail(`the approval prompt lacks "${want}": ${title}`);
if (!fs.readFileSync(artifactOf(p.name), 'utf8').includes('PLAN-SHARED-SENTINEL')) fail('the artifact lacks the plan');
console.log(JSON.stringify({ ok: true }));
});
"""

CHANGE_LOCKS = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const intentFile = path.join(tmpRoot, 'owner.md');
const TEXT = 'VOUCHED-INTENT-TEXT\n';
fs.writeFileSync(intentFile, TEXT);
const base = (extra = {}) => changePayload(repo, { ownerIntentFile: intentFile, ...extra });
const noAgents = (r, what) => { if (r.calls.length !== 0) fail(`${what}: an agent started: ${names(r.calls)}`); };

// vouched: the file's text is the owner intent every agent sees, checked three times (start, after approval, before the record), and the record names the file and its digest
reset();
let before = vouchCalls().length;
let p = base();
let r = await done(p);
same(r.result.outcome, 'completed', 'a vouched intent file');
for (const c of r.calls) if (!c.opts.brief.includes('VOUCHED-INTENT-TEXT')) fail(`${c.name} did not get the file's text as the owner intent`);
for (const c of r.calls.filter((x) => /^(plan-check-|checkin-|diff-review-)/.test(x.name))) if (!c.opts.brief.includes(`Owner Intent (immutable, vouched at sign-off, sha256 ${sha256(TEXT)})`)) fail(`${c.name} does not carry the vouched label and digest`);
same(vouchCalls().slice(before), [`verify ${intentFile}`, `verify ${intentFile}`, `verify ${intentFile}`], 'vouch verify ran at the start, after approval and before the record');
let rec = recordOf(r.result);
same([rec.intentFile, rec.intentSha], [intentFile, sha256(TEXT)], 'the record holds the file and its digest');
same(mergeGateMod.validateChangeRecord(rec, rec.head).ok, true, 'merge-gate accepts the record change wrote');
// the same text in the payload is fine; different text is plan-mismatch
reset();
same((await done(base({ ownerIntent: TEXT.trim() }))).result.outcome, 'completed', 'ownerIntent equal to the file');
r = await done(base({ ownerIntent: 'something else' }));
same(r.result.outcome, 'plan-mismatch', 'ownerIntent that differs from the file');
noAgents(r, 'plan-mismatch');

// fail closed: a missing file, not vouched, vouched only at a lower level
for (const [what, apply, expect] of [
  ['a missing file', () => {}, 'vouch-failed'], ['vouch verify fails', () => setVouch('fail'), 'vouch-failed'],
  ['a lowered pass', () => setVouch('lowered'), 'vouch-failed'], ['a pass at a lighter level', () => setVouch('answer'), 'vouch-failed'],
]) {
  reset(); apply();
  p = what === 'a missing file' ? changePayload(repo, { ownerIntentFile: path.join(tmpRoot, 'nope.md') }) : base();
  r = await done(p);
  same(r.result.outcome, expect, what);
  noAgents(r, what);
  if (!endRows(p.name).includes('vouch-failed')) fail(`${what}: no end row`);
}
// edited while the owner's approval is open (shared bar): caught before the build
reset();
script.answer = (n) => { if (n === 'approve-plan') fs.writeFileSync(intentFile, 'EDITED WHILE APPROVING\n'); return 'approve'; };
r = await done(base({ bar: 'shared' }));
same(r.result.outcome, 'vouch-failed', 'an intent file edited during approval');
if (r.calls.some((c) => c.name === 'implement')) fail('the builder started on an edited intent file');
fs.writeFileSync(intentFile, TEXT);
// no longer vouched after the approval
reset();
script.answer = (n) => { if (n === 'approve-plan') setVouch('fail'); return 'approve'; };
r = await done(base({ bar: 'shared' }));
same([r.result.outcome, r.calls.some((c) => c.name === 'implement')], ['vouch-failed', false], 'vouch withdrawn during approval');
// edited during the build: no record is written
reset();
scripted({ implement: () => { fs.writeFileSync(intentFile, 'EDITED WHILE BUILDING\n'); return 'built'; } });
p = base();
r = await done(p);
same(r.result.outcome, 'vouch-failed', 'an intent file edited during the build');
if (fs.existsSync(recordFileFor(p.name))) fail('a change record was written for an edited intent file');
fs.writeFileSync(intentFile, TEXT);

// comment-sync: unread owner comments stop the run before it starts; a failed read, bad arguments or a missing binary also stop it
reset(); fs.writeFileSync(csCallsFile, '');
setCs('unread');
r = await done(changePayload(repo, { commentSync: { pr: 'o/r#5' } }));
same(r.result.outcome, 'comments-unread', 'unread owner comments');
noAgents(r, 'comments-unread');
if (!r.result.summary.includes('unread comment')) fail(`the summary does not list the comments: ${r.result.summary}`);
same(csCalls(), ['check --pr o/r#5'], 'comment-sync check was run on the PR');
for (const mode of ['bad', 'unreadable']) { setCs(mode); r = await done(changePayload(repo, { commentSync: { shartifact: 'abc123' } })); same(r.result.outcome, 'comment-sync-failed', `comment-sync ${mode}`); noAgents(r, mode); }
setCs('clean');
process.env.CHANGE_COMMENT_SYNC_BIN = '/nonexistent/comment-sync';
r = await done(changePayload(repo, { commentSync: { pr: 'o/r#5' } }));
same(r.result.outcome, 'comment-sync-failed', 'a missing comment-sync binary');
process.env.CHANGE_COMMENT_SYNC_BIN = csBin;
// clean: every target is checked at the start and again before the record
fs.writeFileSync(csCallsFile, '');
r = await done(changePayload(repo, { commentSync: { pr: 'o/r#5', shartifact: 'abc123' } }));
same(r.result.outcome, 'completed', 'no unread comments');
const one = ['check --pr o/r#5', 'check --shartifact abc123'];
same(csCalls(), [...one, ...one], 'every target checked at the start and before the record');
// a comment that arrives during the run stops it before the record is written
reset();
scripted({ implement: () => { setCs('unread'); return 'built'; } });
p = changePayload(repo, { commentSync: { pr: 'o/r#5' } });
r = await done(p);
same(r.result.outcome, 'comments-unread', 'a comment that arrived during the run');
if (fs.existsSync(recordFileFor(p.name))) fail('a record was written with unread comments');
// no targets, no calls
reset(); fs.writeFileSync(csCallsFile, '');
await done(changePayload(repo, {}));
same(csCalls(), [], 'comment-sync is not called without a target');
// a payload that still names a Plane Page fails closed: nothing runs, no agent starts
reset(); fs.writeFileSync(csCallsFile, '');
p = changePayload(repo, { commentSync: { pr: 'o/r#5', planePage: 'proj:page1' } });
r = await done(p);
same(r.result.outcome, 'bad-payload', 'a retired planePage target');
noAgents(r, 'bad-payload');
same(csCalls(), [], 'comment-sync is not called for a payload that is refused');
if (!r.result.summary.includes('retired')) fail(`the summary says why: ${r.result.summary}`);
if (!endRows(p.name).includes('bad-payload')) fail('the refusal is not logged');
console.log(JSON.stringify({ ok: true }));
});
"""

CHANGE_LOOP = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const INTENT_TEXT = 'LOOP-OWNER-INTENT-SENTINEL';
const GAPS = 'VERDICT: GAPS\nASK 1 | explicit | dropped | a.ts:1';
const baseHead = gitIn(repo, 'rev-parse', 'HEAD').trim();

// a clean run: the check-in sits between implement and the diff review, is done by the reviewers on fresh threads, and the record ties it all to the head
reset();
scripted({ implement: writes('a.txt', 'a\n', false) });
let p = changePayload(repo, { ownerIntent: INTENT_TEXT, verifyCommand: 'echo PROOF-SENTINEL' });
let r = await done(p);
same(r.result.outcome, 'completed', 'a clean run');
same(names(r.calls), ['explore-and-plan', 'plan-check-opus', 'plan-check-neon', 'implement', 'checkin-c1-opus', 'checkin-c1-neon', 'diff-review-opus', 'diff-review-neon'], 'agent order');
for (const rv of seatModels.reviewers) {
  const c = r.calls.find((x) => x.name === `checkin-c1-${rv.name}`);
  same(c.opts.model, modelOf(rv), `${rv.name} check-in runs on its reviewer model`);
  if (c.opts.thread || c.opts.brief.includes('Seat: Builder')) fail('the check-in must be a fresh reader, not the builder');
  for (const want of [INTENT_TEXT, 'PROOF-SENTINEL', 'a.txt', 'Audit like this', 'every explicit ask', 'every implicit ask', 'structured result', 'verdict` (pass or gaps)']) if (!c.opts.brief.includes(want)) fail(`the ${rv.name} check-in brief lacks "${want}"`);
  if (/[$\/]auditing-obligations/.test(c.opts.brief) || /(^|\s)[$]\w/.test(c.opts.brief)) fail(`the ${rv.name} check-in brief carries a skill trigger`);
}
let rec = recordOf(r.result);
same(rec.head, gitIn(r.result.worktreePath ? path.dirname(r.result.worktreePath) === '' ? repo : repo : repo, 'rev-parse', r.result.branch).trim(), 'the record head is the run branch head');
same(rec.baseSha, baseHead, 'the record holds the base commit');
if (rec.head === baseHead) fail('the builder\'s uncommitted work was not committed');
same([rec.checkin.state, rec.checkin.head, rec.fixRounds], ['passed', rec.head, 0], 'check-in state');
same(rec.reviews.map((x) => [x.name, x.verdict]), [['opus', 'pass'], ['neon', 'pass']], 'reviews in the record');
same(mergeGateMod.validateChangeRecord(rec, rec.head).ok, true, 'merge-gate accepts the record');
if (!logRows().some((x) => x.run === p.name && x.stage === 'checkin' && x.outcome === 'passed')) fail('the check-in is not logged');

// a check-in that says PASS with no rows has checked nothing: it is a gap, the builder is sent to fix, and the next check-in (with rows) passes
reset();
scripted({ implement: writes('a.txt'), 'checkin-c1-opus': 'VERDICT: PASS', 'fix-gaps-f1': writes('z.txt') });
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'completed', 'a rowless check-in pass is repaired, then passes');
if (!names(r.calls).includes('fix-gaps-f1')) fail('a check-in PASS with no rows was taken as a pass');

// gaps then a fix, then a failed review and a second fix: the P0 case. Names never collide (the journal rejects a repeat) and the check-in runs again on every new head.
// The first round of a loop fixes without asking anyone and without the churn judge.
reset();
scripted({
  implement: writes('a.txt'), 'checkin-c1-*': GAPS, 'fix-gaps-f1': writes('b.txt'),
  'diff-review-neon-f1': 'VERDICT: FAIL\nneeds more', 'fix-review-f2': writes('c.txt'),
});
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'completed', 'a check-in fix, then a review fix');
same(names(r.calls), [
  'explore-and-plan', 'plan-check-opus', 'plan-check-neon', 'implement',
  'checkin-c1-opus', 'checkin-c1-neon', 'fix-gaps-f1',
  'checkin-c2-opus', 'checkin-c2-neon', 'diff-review-opus-f1', 'diff-review-neon-f1', 'fix-review-f2',
  'checkin-c3-opus', 'checkin-c3-neon', 'diff-review-opus-f2', 'diff-review-neon-f2',
], 'agent order with two fix rounds');
same(asks.map((a) => a.name), [], 'no question: the first gaps round and the first review round fix at once');
same(churnInputs().length, 0, 'the churn judge is not called on the first round of a loop');
rec = recordOf(r.result);
same([rec.fixRounds, rec.checkin.state, rec.checkin.head === rec.head], [2, 'passed', true], 'the record after two fix rounds');
for (const c of r.calls.filter((x) => x.name.startsWith('fix-'))) {
  same(c.opts.model, modelOf(seatModels.builder), `${c.name} is a builder`);
  same([c.opts.workspace.type, c.opts.workspace.worktreePath], ['existing_worktree', r.result.worktreePath], `${c.name} works in the run's worktree`);
}
if (!r.calls.find((c) => c.name === 'fix-gaps-f1').opts.brief.includes('dropped | a.ts:1')) fail('the fix brief lacks the gap rows');

// AGENT-38: every builder brief (implement, slice, fix-gaps, fix-review) carries the slow-suites paragraph, built from the run's own name and pinned base
const slowSuitesWants = (runName) => ['Slow suites.', 'Finish and commit all edits first', 'Run `date` at the start of your turn', 'scripts/test-changed --list', 'exits 2', 'first column, used verbatim',
  'Never run a whole-repo script such as scripts/ci-linux.sh', 'suite-receipt status', `SUITE_RECEIPT_RUN=${runName} run-and-wake -- suite-receipt run --suite <suite> -- kgate -- <suite-cmd>`,
  'at most 6 at a time', 'run-and-wake --wait <JOB_ID>', 't3_background_wait', 'A bare `run-and-wake --wait` exits 2', 'About 25 minutes', 'start no new suite',
  'arrives after your step has ended, reply in one line and change nothing', '...HEAD'];
for (const n of ['implement', 'fix-gaps-f1', 'fix-review-f2']) {
  const b = r.calls.find((c) => c.name === n).opts.brief;
  for (const want of slowSuitesWants(p.name)) if (!b.includes(want)) fail(`the ${n} brief lacks "${want}"`);
  if (b.includes('origin/main')) fail(`the ${n} brief names origin/main: the base is the run's pinned commit`);
  if (!new RegExp('git diff --name-only [0-9a-f]{40}\\.\\.\\.HEAD').test(b)) fail(`the ${n} brief does not diff against the pinned base commit`);
}

// the old cap of two fix rounds is gone: while the judge says progress the review loop goes on; the first non-progress verdict asks the owner, and an abort ends it
const fixWrites = (name, opts, ctx) => writes(`${name}.txt`)(name, opts, ctx);
reset();
scripted({ implement: writes('a.txt'), 'diff-review-neon*': 'VERDICT: FAIL\nstill wrong', 'fix-review-*': fixWrites });
script.answer = (n) => (n.startsWith('repair-stop') ? 'abort' : 'approve');
queueChurn('progress', 'progress');
p = changePayload(repo, {});
r = await done(p);
same(r.result.outcome, 'review-failed', 'a review that keeps failing ends when the judge sees churn and the owner stops it');
same(names(r.calls).filter((n) => n.startsWith('fix-')), ['fix-review-f1', 'fix-review-f2', 'fix-review-f3'], 'three fix rounds: no cap of two');
same(names(r.calls).filter((n) => n.startsWith('diff-review-neon')), ['diff-review-neon', 'diff-review-neon-f1', 'diff-review-neon-f2', 'diff-review-neon-f3'], 'a review per round');
same(asks.map((a) => a.name), ['repair-stop-review-r4'], 'one question, at the first round the judge calls churn');
same(asks[0].opts.choices.map((c) => c.value), ['continue', 'abort'], 'the review stop offers continue or abort');
same(churnInputs().map((c) => [c.input.kind, c.input.rounds.length]), [['review', 2], ['review', 3], ['review', 4]], 'the judge sees every review round so far, from the second round on');
if (!churnInputs()[2].input.rounds[3].diff.includes('fix-review-f3.txt')) fail('the judge was not shown what the last fix changed');
if (!churnInputs()[0].input.rounds[0].findings.some((f) => f.includes('neon: still wrong'))) fail('the judge was not shown the findings');
if (fs.existsSync(recordFileFor(p.name))) fail('a record was written for a failed review');
if (!endRows(p.name).includes('review-failed')) fail('no end row');
same(logRows().filter((x) => x.run === p.name && x.stage === 'repair-round').map((x) => [x.kind, x.round, x.outcome]), [['review', 2, 'progress'], ['review', 3, 'progress'], ['review', 4, 'churn']], 'every judge verdict is logged');
if (!logRows().some((x) => x.run === p.name && x.stage === 'repair-stop' && x.kind === 'review' && x.choice === 'abort')) fail('the stop and the owner\'s choice are not logged');
// continue: one more fix round, then the judge looks again; no answer ends it
reset();
scripted({ implement: writes('a.txt'), 'diff-review-neon*': 'VERDICT: FAIL', 'fix-review-*': fixWrites });
script.answer = (n) => (n === 'repair-stop-review-r2' ? 'continue' : n.startsWith('repair-stop') ? 'timeout' : 'approve');
r = await done(changePayload(repo, {}));
same(r.result.outcome, 'review-failed', 'continue, then churn again, then no answer');
same(names(r.calls).filter((n) => n.startsWith('fix-')), ['fix-review-f1', 'fix-review-f2'], 'continue buys exactly one more fix');
same(asks.map((a) => a.name), ['repair-stop-review-r2', 'repair-stop-review-r3'], 'the judge is asked again after the extra round');
// the owner's thinking time is not repair time: the budget clock is marked again when they say continue
if (!stepNames.includes('mark-repair-start-review-stop-r2')) fail('the repair clock did not restart after the owner chose continue');
// a judge that cannot run, or says it cannot tell, is a stop and never a silent continue
for (const verdict of ['uncertain', 'error', 'garbage']) {
  reset();
  scripted({ implement: writes('a.txt'), 'diff-review-neon*': 'VERDICT: FAIL', 'fix-review-*': fixWrites });
  script.answer = (n) => (n.startsWith('repair-stop') ? 'abort' : 'approve');
  queueChurn(verdict);
  r = await done(changePayload(repo, {}));
  same(r.result.outcome, 'review-failed', `judge ${verdict}`);
  same(asks.map((a) => a.name), ['repair-stop-review-r2'], `judge ${verdict} asks the owner`);
  same(names(r.calls).filter((n) => n.startsWith('fix-')), ['fix-review-f1'], `judge ${verdict} does not go on`);
}
// the time budget is the backstop for a judge that never says churn: past it the owner is asked, and an abort stops the loop
{
  const savedBudget = process.env.CHANGE_REPAIR_BUDGET_MS;
  process.env.CHANGE_REPAIR_BUDGET_MS = '1';
  reset();
  scripted({ implement: writes('a.txt'), 'diff-review-neon*': 'VERDICT: FAIL', 'fix-review-*': fixWrites });
  script.answer = (n) => (n.startsWith('repair-budget') ? 'abort' : 'approve');
  queueChurn('progress');
  r = await done(changePayload(repo, {}));
  if (savedBudget === undefined) delete process.env.CHANGE_REPAIR_BUDGET_MS; else process.env.CHANGE_REPAIR_BUDGET_MS = savedBudget;
  same(r.result.outcome, 'review-failed', 'a loop past its budget stops when the owner says so');
  same(asks.map((a) => a.name), ['repair-budget-review-f1'], 'the budget question');
  same(names(r.calls).filter((n) => n.startsWith('fix-')), ['fix-review-f1'], 'no fix after the budget stop');
}
// a gaps loop and a review loop keep their own rounds: the review judge never sees gaps rounds, and the first failing review is round 1 even after a gaps fix
reset();
scripted({ implement: writes('a.txt'), 'checkin-c1-*': GAPS, 'fix-gaps-*': fixWrites, 'diff-review-neon*': 'VERDICT: FAIL', 'fix-review-*': fixWrites });
script.answer = (n) => (n.startsWith('repair-stop') ? 'abort' : 'approve');
r = await done(changePayload(repo, { ownerIntent: INTENT_TEXT }));
same(r.result.outcome, 'review-failed', 'a check-in fix, then reviews that keep failing');
same(names(r.calls).filter((n) => n.startsWith('fix-')), ['fix-gaps-f1', 'fix-review-f2'], 'the review loop starts at its own round 1');
same(churnInputs().map((c) => [c.input.kind, c.input.rounds.length]), [['review', 2]], 'the review judge holds review rounds only');
same(asks.map((a) => a.name), ['repair-stop-review-r2'], 'one review stop');

// a gaps loop that keeps finding gaps: round 1 fixes, round 2 goes to the judge, and a stop offers continue, sign-off (with a reason) or abort
reset();
scripted({ implement: writes('a.txt'), 'checkin-*': GAPS, 'fix-gaps-*': fixWrites });
script.answer = (n) => (n.startsWith('repair-stop-gaps') ? { choice: 'sign-off', reason: 'owner accepts the gaps' } : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'completed', 'signed off at the stop');
same(asks.map((a) => a.name), ['repair-stop-gaps-r2'], 'the gap question, at the second gaps round');
same(asks[0].opts.choices.map((c) => c.value), ['continue', 'sign-off', 'abort'], 'a gaps stop offers continue, sign-off and abort');
same(asks[0].opts.choices[1].requireReason, true, 'a sign-off needs a reason');
same(churnInputs().map((c) => c.input.kind), ['gaps'], 'the gaps judge ran once');
same(names(r.calls).filter((n) => n.startsWith('fix-')), ['fix-gaps-f1'], 'one gaps fix before the stop');

// a sign-off holds for its head only: a later fix changes the head and the check-in runs again, with its own sign-off
reset();
scripted({ implement: writes('a.txt'), 'checkin-*': GAPS, 'fix-*': fixWrites, 'diff-review-neon-f1': 'VERDICT: FAIL' });
script.answer = (n) => (n.startsWith('repair-stop-gaps') ? { choice: 'sign-off', reason: `owner read it (${n})` } : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'completed', 'signed off twice');
same(asks.map((a) => a.name), ['repair-stop-gaps-r2', 'repair-stop-gaps-r3'], 'the new head needed its own check-in and sign-off');
rec = recordOf(r.result);
same([rec.checkin.state, rec.checkin.reason, rec.checkin.head === rec.head, rec.fixRounds], ['signed-off', 'owner read it (repair-stop-gaps-r3)', true, 2], 'the record holds the sign-off for the final head');
same(mergeGateMod.validateChangeRecord(rec, rec.head).ok, true, 'merge-gate accepts a signed-off record');
// an unchanged head is not checked twice
reset();
scripted({ implement: writes('a.txt'), 'diff-review-neon': 'VERDICT: FAIL', 'fix-review-f1': 'tried, changed nothing' });
r = await done(changePayload(repo, { ownerIntent: INTENT_TEXT }));
same(names(r.calls).filter((n) => n.startsWith('checkin-')), ['checkin-c1-opus', 'checkin-c1-neon'], 'a fix that changed nothing leaves the passed head alone');

// abort, an empty reason and an unanswered question end the run, keep the worktree, write no record
for (const [what, answer] of [['abort', 'abort'], ['an empty reason', { choice: 'sign-off', reason: ' ' }], ['no answer', 'timeout']]) {
  reset();
  scripted({ implement: writes('a.txt'), 'checkin-*': GAPS, 'fix-gaps-*': fixWrites });
  script.answer = (n) => (n.startsWith('repair-stop-gaps') ? answer : 'approve');
  p = changePayload(repo, { ownerIntent: INTENT_TEXT, notifyThreadId: 'thr-n' });
  r = await runAsync('change', p);
  same(r.result.outcome, 'checkin-failed', what);
  if (!fs.existsSync(r.result.worktreePath)) fail(`${what}: the worktree was not kept`);
  dropWorktree(repo, r.result);
  if (r.calls.some((c) => c.name.startsWith('diff-review'))) fail(`${what}: the review ran after a failed check-in`);
  if (fs.existsSync(recordFileFor(p.name))) fail(`${what}: a record was written`);
  same(sends().filter((x) => x.stdin.startsWith(`[change · ${p.name}] ended: checkin-failed`)).length, 1, `${what}: the notice went out`);
  if (!endRows(p.name).includes('checkin-failed')) fail(`${what}: no end row`);
}

// no owner intent: no check-in, and the record says so
reset();
p = changePayload(repo, {});
r = await done(p);
same(names(r.calls).filter((n) => n.startsWith('checkin-')), [], 'no check-in without an owner intent');
rec = recordOf(r.result);
same(rec.checkin.state, 'not-applicable', 'the record says the check-in did not apply');
same(mergeGateMod.validateChangeRecord(rec, rec.head).ok, true, 'merge-gate accepts it');
// a verify command that fails still ends the run as before
reset();
r = await done(changePayload(repo, { ownerIntent: INTENT_TEXT, verifyCommand: 'exit 3' }));
same(r.result.outcome, 'verify-failed', 'verify still gates');
console.log(JSON.stringify({ ok: true }));
});
"""

CHANGE_BAR = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const INTENT_TEXT = 'BAR-OWNER-INTENT-SENTINEL';
const barBriefs = (calls) => calls.map((c) => String(c.opts.brief || ''));
const barOf = (calls) => [...new Set(barBriefs(calls).flatMap((b) => (b.match(/^Bar: .*$/gm) || [])))];

// a shared repo: the briefs say so, and the owner approves the intent, although the caller's payload claims personal
reset();
let p = { ...changePayload(repo, { bar: 'shared', ownerIntent: INTENT_TEXT }), bar: 'personal' };
let r = await done(p);
same(r.result.outcome, 'completed', 'a payload with a bar still decodes');
same(barOf(r.calls), ['Bar: cartwmic/dotfiles = shared'], 'the briefs carry the repo slug and the bar from the data');
// read-only where it can be: scouts and every reviewer are plan-mode; builders and fixers are not
const modeOf = (c) => c.opts.interactionMode || 'none';
for (const c of r.calls) {
  const readOnly = /^(explore-and-plan|revise-plan-|plan-check-|checkin-|diff-review-|closeout-review-)/.test(c.name);
  const writes = /^(implement|prepare-run-branch|fix-)/.test(c.name);
  if (readOnly && modeOf(c) !== 'plan') fail(`${c.name} must be plan-mode, got ${modeOf(c)}`);
  if (writes && modeOf(c) !== 'none') fail(`${c.name} must not be plan-mode, got ${modeOf(c)}`);
}
if (!r.calls.some((c) => c.name.startsWith('diff-review-') && modeOf(c) === 'plan')) fail('no plan-mode diff review was seen');
// the four review artifacts each open with the bar, the principles file and the one Owner Intent
for (const prefix of ['plan-check-', 'checkin-', 'diff-review-']) {
  const seen = r.calls.filter((c) => c.name.startsWith(prefix));
  if (!seen.length) fail(`no ${prefix} call`);
  for (const c of seen) for (const want of ['design-principles.md', 'Bar: cartwmic/dotfiles = shared', `Owner Intent (owner-supplied, not vouched)\n${INTENT_TEXT}`]) if (!String(c.opts.brief).includes(want)) fail(`${c.name} brief lacks ${want}`);
}
same(asks.map((a) => a.name), ['approve-plan'], 'a shared repo needs the owner to approve the intent');
if (!logRows().some((x) => x.run === p.name && x.stage === 'resolve-bar' && x.outcome === 'bar-resolved' && x.repo === 'cartwmic/dotfiles' && x.bar === 'shared')) fail('the resolved bar is not logged');
if (!logRows().some((x) => x.run === p.name && x.stage === 'resolve-bar' && x.outcome === 'bar-payload-differs')) fail('a payload bar that differs from the data is not logged');
// a personal repo whose payload claims shared: no approval ask
reset();
p = { ...changePayload(repo, { bar: 'personal', ownerIntent: INTENT_TEXT }), bar: 'shared' };
r = await done(p);
same(r.result.outcome, 'completed', 'a personal repo');
same(barOf(r.calls), ['Bar: cartwmic/scratch = personal'], 'the payload cannot raise the bar');
same(asks.map((a) => a.name), [], 'a personal repo needs no approval');

// an unknown repo, a repo with no origin, a bad bars file: the run ends before any agent starts, and says so to the Coordinator thread
const stop = async (what, outcome, prep, undo = () => {}) => {
  reset();
  const q = changePayload(repo, { ownerIntent: INTENT_TEXT });
  prep();
  const before = sends().length;
  const out = await runAsync('change', q);
  undo();
  same(out.result.outcome, outcome, what);
  same(out.calls.length, 0, `${what}: no agent started`);
  if (out.result.worktreePath) fail(`${what}: a worktree was made`);
  if (!endRows(q.name).includes(outcome)) fail(`${what}: no end row`);
  const mine = sends().slice(before).filter((x) => x.stdin.startsWith(`[change · ${q.name}] ended: ${outcome}`));
  same(mine.length, 1, `${what}: the end notice went out`);
  return out;
};
const unknown = await stop('an unknown repo', 'bar-unknown', () => execFileSync('git', ['-C', repo, 'remote', 'set-url', 'origin', 'https://github.com/someone-else/thing.git'], { stdio: 'ignore' }));
if (!unknown.result.summary.includes('someone-else/thing')) fail(`the summary names the repo: ${unknown.result.summary}`);
await stop('a repo with no origin', 'bar-unknown', () => execFileSync('git', ['-C', repo, 'remote', 'remove', 'origin'], { stdio: 'ignore' }), () => setBar(repo, 'personal'));
const goodBars = process.env.BARS_PATH;
await stop('a missing bars file', 'config-failed', () => { process.env.BARS_PATH = '/nonexistent/bars.json'; }, () => { process.env.BARS_PATH = goodBars; });
const badFile = path.join(tmpRoot, 'bars-bad.json');
fs.writeFileSync(badFile, JSON.stringify({ version: 1, rows: 'nope' }));
await stop('a malformed bars file', 'config-failed', () => { process.env.BARS_PATH = badFile; }, () => { process.env.BARS_PATH = goodBars; });
console.log(JSON.stringify({ ok: true }));
});
"""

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
same(c1.timeout, '10 minutes', 'the default turn timeout is unchanged');
same(c1.model, scoutModel, 'steward runs on the scout seat model from seats/models.json');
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

// non-array options in models.json are rejected by loadSeatModels()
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
for (const st of names.filter((n) => n.startsWith('steward-') && n !== 'steward-retro-mistakes-report')) {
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
    if (st === 'steward-retro-token-audit' && !/audit-1116/.test(brief)) fail(`${st} must rerun the audit-1116 scripts: ${brief}`);
    if (st === 'steward-retro-token-audit' && (!/~\/\.local\/share\/steward-checks\/audit-1116\//.test(brief) || /coordinator-workspace/.test(brief))) fail(`${st} must run the audit scripts from steward-checks, not the coordinator workspace: ${brief}`);
    if (st === 'steward-retro-token-audit' && !/before/.test(brief)) fail(`${st} must say what "before" is: ${brief}`);
    if (st === 'steward-retro-intent-replay' && !(/review-intent/.test(brief) && /fresh Opus reviewer/.test(brief) && /merged head/.test(brief))) fail(`${st} must run review-intent and a fresh Opus reviewer on the merged head: ${brief}`);
    if (/run (the )?`?(coordinator|ledger)\b/i.test(brief) && !/run no `coordinator` or `ledger` command/.test(brief)) fail(`${st} brief tells the scout to run a retired command: ${brief}`);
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
if (!['healthy', 'skipped-disabled'].includes(wd.result.outcome) && !String(wd.result.outcome).startsWith('alerted')) fail(`watchdog broke without a seat file: ${JSON.stringify(wd.result)}`);
process.env.SEAT_MODELS_PATH = modelsPath;

// a steward switched off in schedule-approvals.yaml starts nothing
const off = approvalsRaw => approvalsRaw.replace(/(  steward-x-list:\n[\s\S]*?enabled:\s*)true/, '$1false');
fs.writeFileSync(path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'), off(fs.readFileSync(approvalsPath, 'utf8')));
const disabled = (await runAsync('steward-x-list', {}));
if (disabled.result.outcome !== 'skipped-disabled' || disabled.calls.length !== 0) fail(`a disabled steward ran: ${JSON.stringify(disabled)}`);

// STEWARD_HOSTNAME decides where an entry with hosts: runs. The shipped approvals pin the stewards to agent-host: another host starts nothing and says which host it was in the log.
const cfgApprovals = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
fs.copyFileSync(approvalsPath, cfgApprovals);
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
const pinTo = (name, list) => fs.writeFileSync(cfgApprovals, fs.readFileSync(approvalsPath, 'utf8').replace(new RegExp(`(  ${name}:\\n[\\s\\S]*?)    hosts: \\[[^\\]]*\\]\\n`), `$1    hosts: [${list}]\n`));
pinTo('steward-x-list', 'omarchy');
process.env.STEWARD_HOSTNAME = 'omarchy';
if ((await runAsync('steward-x-list', {})).result.outcome === 'skipped-disabled') fail('a steward pinned to omarchy did not run there');
process.env.STEWARD_HOSTNAME = 'agent-host';
if ((await runAsync('steward-x-list', {})).result.outcome !== 'skipped-disabled') fail('a steward pinned to omarchy ran on agent-host');
// an entry without hosts: runs on any host
fs.writeFileSync(cfgApprovals, fs.readFileSync(approvalsPath, 'utf8').replace(/^    hosts: \[[^\]]*\]\n/gm, ''));
process.env.STEWARD_HOSTNAME = 'some-other-host';
if ((await runAsync('steward-x-list', {})).result.outcome === 'skipped-disabled') fail('an entry without hosts: was skipped');
// the watchdog runs on both personal machines, and not on a third
fs.copyFileSync(approvalsPath, cfgApprovals);
for (const host of ['omarchy', 'agent-host']) {
  process.env.STEWARD_HOSTNAME = host;
  if ((await runAsync('watchdog-hourly', {})).result.outcome === 'skipped-disabled') fail(`the watchdog was skipped on ${host}`);
}
process.env.STEWARD_HOSTNAME = 'laptop';
same((await runAsync('watchdog-hourly', {})).result.outcome, 'skipped-disabled', 'the watchdog on a host that is not listed');
process.env.STEWARD_HOSTNAME = 'agent-host';
fs.copyFileSync(approvalsPath, cfgApprovals);

console.log(JSON.stringify({ ok: true, names, triggers: Object.fromEntries(registered.filter((w) => names.includes(w.name)).map((w) => [w.name, w.opts.triggers])) }));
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

WATCHDOG = r"""
runScenario(async () => {
const WD = 'watchdog-hourly';
// Every command timer of the watchdog is the test's from here on: a stand-in that starts slowly on a loaded machine cannot be killed by a clock.
timers.held = true;
// A stand-in tells the test it is running by calling this server; the test waits on that call, never on the clock.
async function standInSignal() {
  const http = require('node:http');
  let signalled;
  const started = new Promise((resolve) => { signalled = resolve; });
  const server = http.createServer((req, res) => { res.end('ok'); signalled(); });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  // The 60 s bound is only for a deadlocked watchdog (a blocked event loop never answers): then the stand-in exits non-zero and the test fails. A healthy run
  // answers at once and never reaches it, however slow the machine is to start the stand-in.
  const call = `'${process.execPath}' -e "require('http').get('http://127.0.0.1:${server.address().port}/', { timeout: 60000 }, (r) => r.resume().on('end', () => process.exit(0))).on('timeout', function () { this.destroy(); }).on('error', () => process.exit(5))" || exit 5`;
  // Resolves when the stand-in has called back; fails if the watchdog's run ended without that call.
  const running = async (pending) => {
    const first = await Promise.race([started.then(() => 'running'), pending.then(() => 'ended')]);
    if (first !== 'running') fail('the watchdog finished before the stand-in could call back: it blocked the event loop');
  };
  return { running, call, close: () => server.close() };
}
const opsDir = path.join(tmpState, 'agent-ops');
const wfLog = path.join(opsDir, 'workflows.jsonl');
const acLog = path.join(opsDir, 'agent-check.jsonl');
const iso = (msAgo) => new Date(Date.now() - msAgo).toISOString();
const HOUR = 3_600_000;
const writeJsonl = (file, rows) => { fs.mkdirSync(path.dirname(file), { recursive: true }); fs.writeFileSync(file, rows.map((r) => JSON.stringify(r)).join('\n') + '\n'); };
const nano = (msAgo) => String(BigInt(Date.now() - msAgo) * 1000000n);
const calls = (file) => (fs.existsSync(file) ? fs.readFileSync(file, 'utf8').trim().split('\n').filter(Boolean) : []);
const wdRows = () => logRows().filter((r) => r.workflow === WD && r.stage !== 'ask-owner'); // the wrapper's notice rows (stage ask-owner) are asserted on their own
const scans = () => wdRows().filter((r) => r.action === 'watchdog-scan');
// T3's own trace format: one `effect-span` JSON object per line, with nanosecond times and an `exit` of Success, Failure (cause is a stack-trace string) or Interrupted.
const span = (exit, msAgo, extra = {}) => JSON.stringify({ type: 'effect-span', name: 'Some.span', traceId: 't', spanId: 's', sampled: true, kind: 'internal', startTimeUnixNano: nano(msAgo + 5), endTimeUnixNano: nano(msAgo), durationMs: 5, attributes: {}, events: [], links: [], exit, ...extra }) + '\n';
const okExit = { _tag: 'Success' };
const routineFailure = { _tag: 'Failure', cause: 'ProjectFaviconResolutionError: Failed to resolve project favicon during normalize-workspace\n    at file:///x/t3:1:1' };
const defectFailure = { _tag: 'Failure', cause: 'TypeError: Cannot read properties of undefined (reading \'x\')\n    at Object.<anonymous> (file:///x/t3:2:2)' };
const dieObject = { _tag: 'Failure', cause: { _tag: 'Die', defect: 'boom' } };

function reset() {
  for (const f of [wfLog, acLog, tracePath, triageCalls, triageInput, agentCheckCalls, path.join(opsDir, 'watchdog-alerted.json'), path.join(opsDir, 'plane-sync.jsonl')]) fs.rmSync(f, { force: true });
  fs.writeFileSync(t3EnvListFile, '[]');
  process.env.WATCHDOG_T3_ENV_LIST_FILE = t3EnvListFile;
  fs.writeFileSync(t3ListFile, '');
  process.env.WATCHDOG_T3_LIST_FILE = t3ListFile;
  process.env.WATCHDOG_T3_BIN = '/nonexistent/t3';
  process.env.WATCHDOG_TRIAGE_BIN = triageOk();
  fs.writeFileSync(verdictFile, JSON.stringify(okVerdict));
  timers.all.length = 0;
  asks.length = 0;
  script.answer = () => 'ack';
}
// The invariant: with a candidate the watchdog never says "healthy", in what it returns or in what it logs.
function neverHealthy(what, r) {
  if (r.result.outcome === 'healthy' || !String(r.result.outcome).startsWith('alerted:')) fail(`${what}: expected an alert, got ${JSON.stringify(r.result)}`);
  if (wdRows().some((row) => row.outcome === 'healthy')) fail(`${what}: logged healthy: ${JSON.stringify(wdRows())}`);
  if (r.result.candidateCount <= 0) fail(`${what}: candidateCount ${r.result.candidateCount}`);
  if (r.calls.length !== 0) fail(`${what}: the watchdog started an agent: ${JSON.stringify(r.calls.map((c) => c.name))}`);
}

// 1. A quiet hour: the scan is logged, no model is called, no question is asked, and the outcome is healthy.
reset();
writeJsonl(acLog, [1, 2, 3, 4].map(() => ({ utc: iso(60_000), action: 'stop', outcome: 'error-let-through' })));
writeJsonl(wfLog, [
  { utc: iso(2 * HOUR), workflow: 'change', outcome: 'turn-failed' },
  { utc: iso(3 * HOUR), workflow: 'change', outcome: 'refused-bar' },
]);
fs.writeFileSync(tracePath, span(defectFailure, 2 * HOUR) + span(okExit, 1000) + span(routineFailure, 1000));
fs.writeFileSync(t3ListFile, ['a1  completed  change  change x', 'b2  running  watchdog-hourly  watchdog-hourly t', 'c3  waiting  steward-budget  steward-budget y', 'd4  cancelled  steward-email  steward-email z'].join('\n') + '\n');
// (the error rows above are 4 recent agent-check errors: below the threshold of 5, and failures and trace errors older than the window)
const quiet = await runAsync(WD, {});
same(quiet.result, { outcome: 'healthy', errorsLastHour: 4, candidateCount: 0, triage: 'skipped' }, 'quiet hour result');
same(calls(triageCalls), [], 'quiet hour model calls');
same(asks.map((a) => a.name), [], 'quiet hour questions');
same(quiet.calls.length, 0, 'quiet hour agent calls');
const quietScan = scans();
same(quietScan.length, 1, 'quiet hour scan rows');
for (const [k, v] of Object.entries({ outcome: 'quiet', agentCheckErrors: 4, workflowFailures: 0, crashedRuns: 0, traceErrors: 0, candidateCount: 0, churn: 'ok', churnTargets: 0, churnAlerts: 0 })) same(quietScan[0][k], v, `quiet scan row ${k}`);
if (!wdRows().some((r) => r.action === 'scheduled-run' && r.outcome === 'healthy')) fail('quiet hour did not log healthy');
// its own rows (the scan and the healthy line) never count as failures on the next run
same((await runAsync(WD, {})).result.outcome, 'healthy', 'second quiet hour');

// 2. A paused or failed T3 run: the scan is on disk before the question is asked, triage runs once, the outcome is an alert.
for (const status of ['paused', 'failed']) {
  reset();
  fs.writeFileSync(t3ListFile, `a1b2c3d4e5f6  completed  change  change fine\nf0e1d2c3b4a5  ${status}  change  change f1-3-run  agent implement\n`);
  let seenAtAsk;
  script.answer = () => { seenAtAsk = scans().map((r) => ({ outcome: r.outcome, crashedRuns: r.crashedRuns, candidateCount: r.candidateCount })); return 'ack'; };
  const r = await runAsync(WD, {});
  neverHealthy(`${status} run`, r);
  same(r.result.outcome, 'alerted:ack', `${status} outcome`);
  same(seenAtAsk, [{ outcome: 'candidates', crashedRuns: 1, candidateCount: 1 }], `${status}: scan rows on disk when the question was asked`);
  same(calls(triageCalls), ['triage'], `${status}: triage calls`);
  const sent = JSON.parse(fs.readFileSync(triageInput, 'utf8'));
  same([sent.agentCheckErrors, sent.workflowFailures, sent.crashedRuns, sent.traceErrors], [0, 0, 1, 0], `${status}: counts sent to triage`);
  if (!sent.details.some((d) => d.includes('f0e1d2c3') && d.includes(status))) fail(`${status}: triage got no detail naming the run: ${JSON.stringify(sent.details)}`);
  same(asks.map((a) => a.name), ['watchdog-alert'], `${status}: questions`);
  if (!asks[0].opts.title.includes('TRIAGE-SUMMARY-SENTINEL') || !asks[0].opts.title.includes('warn')) fail(`${status}: the question does not carry the triage verdict: ${asks[0].opts.title}`);
  same(asks[0].opts.choices.map((c) => c.value), ['ack', 'investigate', 'disable-all'], `${status}: choices`);
  same(asks[0].opts.choices.find((c) => c.value === 'investigate').requireReason, true, `${status}: investigate needs a reason`);
  same(r.result.triage, 'ok', `${status}: triage result`);
  const done = wdRows().find((row) => row.outcome === 'alerted:ack');
  if (!done || done.triageOk !== true || done.candidateCount !== 1) fail(`${status}: alert row: ${JSON.stringify(done)}`);
}

// 3. `t3 workflow list` itself failing is a crash: fail closed, never healthy.
for (const [what, bin] of Object.entries({ 'exits non-zero': fakeBin('t3-bad', 'echo boom >&2; exit 3'), 'is missing': '/nonexistent/t3' })) {
  reset();
  process.env.WATCHDOG_T3_LIST_FILE = '';
  process.env.WATCHDOG_T3_BIN = bin;
  const r = await runAsync(WD, {});
  neverHealthy(`t3 list ${what}`, r);
  same(scans()[0].crashedRuns, 1, `t3 list ${what}: crashedRuns`);
  same(calls(triageCalls), ['triage'], `t3 list ${what}: triage calls`);
}
// ...and the real command path works when it succeeds: the real arguments reach the binary, and a paused run in its output is found
reset();
process.env.WATCHDOG_T3_LIST_FILE = '';
const jsonList = (...runs) => JSON.stringify(runs.map(([status, workflow], n) => ({ runId: `aa11bb22cc3${n}ffffffffffffffffff`, workflow, version: 1, title: 'x', status })));
process.env.WATCHDOG_T3_BIN = fakeBin('t3-good', `[ "$1" = workflow ] && [ "$2" = list ] && [ "$3" = --json ] || exit 9\necho '${jsonList(['completed', 'change'], ['paused', 'vouch'], ['waiting', 'watchdog-hourly'])}'`);
const viaBin = await runAsync(WD, {});
neverHealthy('t3 list via binary', viaBin);
same(scans()[0].crashedRuns, 1, 't3 list via binary: crashedRuns (paused counts, waiting does not)');
if (!scans()[0].detail.includes('vouch') || scans()[0].detail.includes('watchdog-hourly')) fail(`t3 list via binary: wrong runs named: ${scans()[0].detail}`);
// Every ten minutes, one fault is one alert. A run that stays paused is alerted on once, not on every scan; it alerts again after it leaves the list, and a second paused run alerts on its own.
reset();
const stuck = (...ids) => JSON.stringify(ids.map((id) => ({ runId: id + 'ffffffffffffffffffffffff', workflow: 'vouch', version: 1, title: 'x', status: 'paused' })));
fs.writeFileSync(t3ListFile, stuck('aa11bb22'));
neverHealthy('a run paused for the first time', await runAsync(WD, {}));
const alertsNow = (what, r) => { if (!String(r.result.outcome).startsWith('alerted:') || r.result.candidateCount <= 0) fail(`${what}: expected an alert, got ${JSON.stringify(r.result)}`); };
for (let again = 1; again <= 3; again++) same((await runAsync(WD, {})).result.outcome, 'healthy', `the same run still paused, scan ${again + 1}`);
same(asks.length, 1, 'one paused run over four scans: questions asked');
same(scans().map((s) => s.crashedRuns), [1, 0, 0, 0], 'one paused run over four scans: crashedRuns per scan');
fs.writeFileSync(t3ListFile, stuck('aa11bb22', 'cc33dd44'));
alertsNow('a second run paused', await runAsync(WD, {}));
if (!scans().slice(-1)[0].detail.includes('cc33dd44') || scans().slice(-1)[0].detail.includes('aa11bb22')) fail(`the second alert names only the new run: ${scans().slice(-1)[0].detail}`);
fs.writeFileSync(t3ListFile, '[]');
same((await runAsync(WD, {})).result.outcome, 'healthy', 'both runs left the list');
fs.writeFileSync(t3ListFile, stuck('aa11bb22'));
alertsNow('the first run paused again after it left the list', await runAsync(WD, {}));
// a run that resumes and pauses again between two scans is a new fault: T3 counts its pauses, and the count is part of what the watchdog remembers
reset();
const pausedTimes = (n) => JSON.stringify([{ runId: 'ee55ff66ffffffffffffffff', workflow: 'vouch', version: 1, title: 'x', status: 'paused', pauses: n }]);
fs.writeFileSync(t3ListFile, pausedTimes(1));
neverHealthy('a run paused once', await runAsync(WD, {}));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the same pause on the next scan');
fs.writeFileSync(t3ListFile, pausedTimes(2));
alertsNow('the run resumed and paused again (pause count 2)', await runAsync(WD, {}));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the second pause on the next scan');
// ...and so is a new failure detail, or a paused run that goes on to fail
const withDetail = (status, detail) => JSON.stringify([{ runId: 'ee55ff66ffffffffffffffff', workflow: 'vouch', version: 1, title: 'x', status, pauses: 2, detail }]);
fs.writeFileSync(t3ListFile, withDetail('paused', 'step-a failed'));
alertsNow('the same pause with a different failure', await runAsync(WD, {}));
fs.writeFileSync(t3ListFile, withDetail('failed', 'step-a failed'));
alertsNow('a paused run that then failed', await runAsync(WD, {}));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the failed run on the next scan');
// the memory is bounded: an id that leaves the list, and a log row older than the window, are forgotten
fs.writeFileSync(t3ListFile, '[]');
await runAsync(WD, {});
same(Object.keys(JSON.parse(fs.readFileSync(path.join(opsDir, 'watchdog-alerted.json'), 'utf8')).runs ?? {}), [], 'alerted.runs forgets runs that left the list');
// a counted log row is forgotten once it is older than the window, and a trace crash seen by two overlapping scans is one alert
reset();
fs.writeFileSync(path.join(opsDir, 'watchdog-alerted.json'), JSON.stringify({ rows: { 'failure|old-row': String(Date.now() - HOUR), 'failure|new-row': String(Date.now() - 60_000) } }));
await runAsync(WD, {});
same(Object.keys(JSON.parse(fs.readFileSync(path.join(opsDir, 'watchdog-alerted.json'), 'utf8')).rows ?? {}).sort(), ['failure|new-row'], 'alerted.rows forgets a row older than the window');
reset();
fs.writeFileSync(tracePath, span(defectFailure, 5 * 60_000));
neverHealthy('a trace crash inside the window', await runAsync(WD, {}));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the same trace crash on the next scan');
// an episode flag left from an earlier spike is cleared when the agent-check log is gone
reset();
fs.writeFileSync(path.join(opsDir, 'watchdog-alerted.json'), JSON.stringify({ agentCheck: 'active' }));
await runAsync(WD, {});
same(JSON.parse(fs.readFileSync(path.join(opsDir, 'watchdog-alerted.json'), 'utf8')).agentCheck, '', 'the agent-check episode flag with no log');
// a log row is counted once even when two scans both see it (the window overlaps the last scan by two minutes), and a row older than the window is not counted
reset();
writeJsonl(wfLog, [{ utc: iso(11 * 60_000), workflow: 'change', outcome: 'turn-failed' }, { utc: iso(30 * 60_000), workflow: 'change', outcome: 'turn-failed' }]);
neverHealthy('a failure row inside the window', await runAsync(WD, {}));
same(scans()[0].workflowFailures, 1, 'only the row inside the window counts');
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the same failure row on the next scan');
// a JSON list file works like the binary; so does the plain text one
reset();
fs.writeFileSync(t3ListFile, jsonList(['paused', 'change']));
neverHealthy('t3 list JSON file', await runAsync(WD, {}));
// invalid output from the real command fails closed
for (const [what, body] of Object.entries({ 'prints text that is not JSON': 'echo "[not json"', 'prints a JSON object': 'echo \'{"runs":[]}\'', 'prints nothing and exits non-zero': 'exit 4' })) {
  reset();
  process.env.WATCHDOG_T3_LIST_FILE = '';
  process.env.WATCHDOG_T3_BIN = fakeBin('t3-weird', body);
  neverHealthy(`t3 list ${what}`, await runAsync(WD, {}));
  same(scans()[0].crashedRuns, 1, `t3 list ${what}: crashedRuns`);
}
// a command that hangs past the timeout is killed and fails closed. The test says when the 5 s timer fires, once the stand-in is running.
{
  reset();
  const sig = await standInSignal();
  process.env.WATCHDOG_T3_LIST_FILE = '';
  process.env.WATCHDOG_T3_BIN = fakeBin('t3-hang', `${sig.call}\nexec sleep 30`);
  const pending = runAsync(WD, {});
  await sig.running(pending);
  same(timers.all.map((t) => t.ms), [5000], 'the watchdog gives `t3 workflow list` 5 s');
  fireTimer(5000);
  const hung = await pending; // settles only when the killed stand-in has gone
  sig.close();
  neverHealthy('t3 list timeout', hung);
  same(scans()[0].crashedRuns, 1, 't3 list timeout: crashedRuns');
  if (!scans()[0].detail.includes('timed out after 5000 ms')) fail(`t3 list timeout: not named as a timeout: ${scans()[0].detail}`);
}
// the triage helper that hangs past its 30 s timeout is killed too: the alert goes out without a verdict
{
  reset();
  const sig = await standInSignal();
  process.env.WATCHDOG_TRIAGE_BIN = fakeBin('triage-hang', `${sig.call}\nexec sleep 30`);
  writeJsonl(wfLog, [{ utc: iso(1000), workflow: 'change', outcome: 'worktree-failed' }]);
  const pending = runAsync(WD, {});
  await sig.running(pending);
  same(timers.all.map((t) => t.ms), [30000], 'the watchdog gives the triage helper 30 s');
  fireTimer(30000);
  const r = await pending;
  sig.close();
  neverHealthy('triage timeout', r);
  same(r.result.triage, 'failed', 'triage timeout: triage result');
  const done = wdRows().find((row) => row.outcome === 'alerted:ack');
  if (!done || done.triageOk !== false || !done.triageError.includes('timed out after 30000 ms')) fail(`triage timeout: alert row: ${JSON.stringify(done)}`);
}
// the real clock kills a hung command too (not a test of the watchdog's 5 s: a short timeout, and only a hang can pass it)
{
  const { runCommand } = stewardsMod;
  const hungForReal = fakeBin('hang-real', 'exec sleep infinity');
  let message = '';
  timers.held = false;
  await runCommand(hungForReal, [], { timeout: 200 }).catch((e) => { message = e.message; });
  timers.held = true;
  if (!message.includes('timed out after 200 ms')) fail(`runCommand on the real clock did not kill a hung command: ${message}`);
}
reset();
process.env.WATCHDOG_T3_LIST_FILE = '';
process.env.WATCHDOG_T3_BIN = fakeBin('t3-clean2', `[ "$1" = workflow ] && [ "$2" = list ] && [ "$3" = --json ] || exit 9\necho '${jsonList(['completed', 'vouch'], ['waiting', 'steward-budget'])}'`);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a clean t3 list through the binary is healthy');

// 4. Failures the workflows logged themselves, inside the window, each trigger triage and an alert.
for (const outcome of ['turn-failed', 'worktree-failed', 'config-failed', 'verify-failed', 'notify-failed', 'review-failed', 'threads-file-corrupt', 'refused-open-door', 'publish-failed: timeout', 'add-failed', 'repair-failed']) {
  reset();
  writeJsonl(wfLog, [{ utc: iso(10 * 60_000), workflow: 'steward-alert', outcome }]);
  const r = await runAsync(WD, {});
  neverHealthy(outcome, r);
  same([scans()[0].workflowFailures, scans()[0].candidateCount], [1, 1], `${outcome}: scan counts`);
  same(calls(triageCalls), ['triage'], `${outcome}: triage calls`);
}
// 4b. The same failure is one alert, not one per retry: the key is workflow + stage + outcome + detail (no time, no run). It is re-armed only after 2 hours with no sighting.
{
  const failedAlerted = path.join(opsDir, 'watchdog-alerted.json');
  const notice = (ago, extra = {}) => ({ utc: iso(ago), workflow: 'vouch', run: 'r1', stage: 'ask-owner', outcome: 'notify-failed', detail: 't3 exit 1: Thread abc was not found', ...extra });
  const KEY = 'failure|vouch|ask-owner|notify-failed|t3 exit 1: Thread abc was not found';
  // 1. the same failure written at two different times: the first tick alerts, the retry does not
  reset();
  writeJsonl(wfLog, [notice(10 * 60_000)]);
  neverHealthy('a failure seen for the first time', await runAsync(WD, {}));
  writeJsonl(wfLog, [notice(60_000)]);
  same((await runAsync(WD, {})).result.outcome, 'healthy', 'the same failure retried at a later time is not alerted again');
  writeJsonl(wfLog, [notice(30_000, { run: 'r2' })]);
  same((await runAsync(WD, {})).result.outcome, 'healthy', 'the same failure on another run is not alerted again');
  // 2. a different detail, outcome or stage is a different failure
  for (const [what, extra] of Object.entries({ detail: { detail: 't3 exit 1: another thread' }, outcome: { outcome: 'turn-failed' }, stage: { stage: 'end' }, workflow: { workflow: 'change' } })) {
    writeJsonl(wfLog, [notice(20_000, extra)]);
    alertsNow(`a failure with a different ${what}`, await runAsync(WD, {}));
  }
  // 3. a key last seen 2 h 1 min ago is re-armed; at 1 h 59 min it is not, and the sighting refreshes it
  reset();
  fs.writeFileSync(failedAlerted, JSON.stringify({ failures: { [KEY]: String(Date.now() - 121 * 60_000) } }));
  writeJsonl(wfLog, [notice(60_000)]);
  neverHealthy('a failure absent for 2 h 1 min', await runAsync(WD, {}));
  reset();
  fs.writeFileSync(failedAlerted, JSON.stringify({ failures: { [KEY]: String(Date.now() - 119 * 60_000) } }));
  const seen = Date.now() - 60_000;
  writeJsonl(wfLog, [notice(60_000)]);
  same((await runAsync(WD, {})).result.outcome, 'healthy', 'a failure last seen 1 h 59 min ago stays quiet');
  if (!(Number(JSON.parse(fs.readFileSync(failedAlerted, 'utf8')).failures[KEY]) >= seen - 1000)) fail('a sighting does not refresh the key');
  // 4. a key not seen for 3 hours, or with a value that is not a time, is dropped even when there is no log at all
  reset();
  fs.writeFileSync(failedAlerted, JSON.stringify({ failures: { 'failure|old': String(Date.now() - 3 * HOUR), 'failure|junk': 'abc' } }));
  await runAsync(WD, {});
  same(JSON.parse(fs.readFileSync(failedAlerted, 'utf8')).failures, {}, 'old and junk failure keys are pruned with no log');
  // 5. the notice count follows the same suppression
  reset();
  writeJsonl(wfLog, [notice(10 * 60_000)]);
  await runAsync(WD, {});
  const counts = [[scans()[0].workflowFailures, scans()[0].notifyFailures]];
  writeJsonl(wfLog, [notice(60_000)]); // (rewritten: the first scan row is gone with the old log)
  await runAsync(WD, {});
  counts.push([scans()[0].workflowFailures, scans()[0].notifyFailures]);
  same(counts, [[1, 1], [0, 0]], 'a retried notify failure is counted once, in both counts');
}
// ...and a row that is not a failure (a success that merely mentions failure) is not one
reset();
writeJsonl(wfLog, [{ utc: iso(1000), workflow: 'vouch', outcome: 'added', detail: 'add-failed earlier' }, { utc: iso(1000), workflow: 'workstream-catchup', outcome: 'published' }, { utc: iso(1000), workflow: 'x', outcome: 'failed-over' }]);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'rows that only mention failure');

// 5. Five recent agent-check errors (both error outcomes) are candidates
reset();
writeJsonl(acLog, [...Array(3)].map(() => ({ utc: iso(1000), outcome: 'error' })).concat([...Array(2)].map(() => ({ utc: iso(1000), outcome: 'error-let-through' }))));
const spike = await runAsync(WD, {});
neverHealthy('agent-check error spike', spike);
same(spike.result.errorsLastHour, 5, 'agent-check errors counted');
// ...but one spike is one alert: the next scans, while it lasts, do not ask again. It also counts rows from the last hour, not the last 12 minutes, so a slow trickle of errors still adds up to 5.
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the same agent-check spike on the next scan');
same(asks.length, 1, 'one agent-check spike over two scans: questions asked');
// the episode ends when the count falls under 5; a new spike alerts again
writeJsonl(acLog, [{ utc: iso(1000), outcome: 'error' }]);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the spike is over');
writeJsonl(acLog, [...Array(5)].map(() => ({ utc: iso(1000), outcome: 'error' })));
alertsNow('a new agent-check spike', await runAsync(WD, {}));
// errors 40 minutes old (outside the 12-minute window, inside the hour) still make a spike
reset();
writeJsonl(acLog, [...Array(5)].map((_, i) => ({ utc: iso(40 * 60_000 + i), outcome: 'error' })));
neverHealthy('five agent-check errors spread over the last hour', await runAsync(WD, {}));

// 6. The server trace: only a defect that ended a span with a Failure, inside the window, counts. T3 rotates the trace every 10-13 minutes,
// so the rotated files (.1, .2, ...) written inside the window are read too.
for (const [what, text] of Object.entries({
  'a defect in a Failure span': span(defectFailure, 1000),
  'a Die cause object': span(dieObject, 1000),
  'an unhandled promise rejection': span({ _tag: 'Failure', cause: 'UnhandledPromiseRejection: x' }, 1000),
  'an uncaught exception': span({ _tag: 'Failure', cause: 'uncaughtException: x' }, 1000),
})) {
  reset();
  fs.writeFileSync(tracePath, span(okExit, 500) + text);
  const r = await runAsync(WD, {});
  neverHealthy(`trace ${what}`, r);
  same([scans()[0].traceErrors, scans()[0].candidateCount], [1, 1], `trace ${what}: scan counts`);
}
// a Success span that mentions uncaughtException or an error level in its attributes is not a crash
reset();
fs.writeFileSync(tracePath, span(okExit, 1000, { attributes: { note: 'uncaughtException handler installed', level: 'error', raw: '{"level":"error"} UnhandledPromiseRejection' } }) + span({ _tag: 'Interrupted', cause: 'InterruptError: All fibers interrupted without error' }, 1000));
const traceNoise = await runAsync(WD, {});
same(traceNoise.result.outcome, 'healthy', 'Success and Interrupted spans that mention a crash are not crashes');
same(scans()[0].traceErrors, 0, 'Success span with crash words: traceErrors');
// a routine Failure (a missing workspace, favicon, git, a signed-out forge) is not a crash
reset();
fs.writeFileSync(tracePath, span(routineFailure, 1000) + span({ _tag: 'Failure', cause: 'GitCommandError: Git command failed in GitManager.worktreeOfBranch' }, 1000) + span({ _tag: 'Failure', cause: 'WorkspaceRootNotExistsError: Workspace root does not exist: /x' }, 1000));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'routine Failure spans are not crashes');
// a defect in a rotated file inside the window fires; one in a rotated file older than the window does not
reset();
fs.writeFileSync(tracePath, span(okExit, 500));
fs.writeFileSync(tracePath + '.1', span(okExit, 20 * 60_000) + span(defectFailure, 8 * 60_000));
fs.writeFileSync(tracePath + '.2', span(okExit, 40 * 60_000));
const rotated = await runAsync(WD, {});
neverHealthy('trace defect in a rotated file', rotated);
same([scans()[0].traceErrors, scans()[0].candidateCount], [1, 1], 'rotated trace defect: scan counts');
reset();
fs.writeFileSync(tracePath, span(okExit, 500));
fs.writeFileSync(tracePath + '.1', span(defectFailure, 3 * HOUR));
const oldMtime = new Date(Date.now() - 3 * HOUR);
fs.utimesSync(tracePath + '.1', oldMtime, oldMtime);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a defect in a rotated file older than the window');
// a span with an empty or non-object shape never throws and is not a crash
reset();
fs.writeFileSync(tracePath, 'null\n"text"\n42\n[1]\n' + JSON.stringify({ type: 'effect-span', endTimeUnixNano: '', exit: defectFailure }) + '\n');
same((await runAsync(WD, {})).result.outcome, 'healthy', 'malformed trace rows');
for (const f of [tracePath + '.1', tracePath + '.2']) fs.rmSync(f, { force: true });

// 7. Triage that fails (non-zero exit, no JSON, unusable verdict) fails closed: still an alert from the deterministic summary, never healthy.
for (const [what, body] of Object.entries({
  'exits 1': `echo "$@" >> '${triageCalls}'\ncat > /dev/null\necho nope >&2\nexit 1`,
  'prints invalid JSON': `echo "$@" >> '${triageCalls}'\ncat > /dev/null\necho '{not json'`,
  'prints an unknown severity': `echo "$@" >> '${triageCalls}'\ncat > /dev/null\necho '{"severity":"fine","summary":"all good","recommended_action":"ack"}'`,
  'prints an unknown action': `echo "$@" >> '${triageCalls}'\ncat > /dev/null\necho '{"severity":"info","summary":"s","recommended_action":"reboot"}'`,
  'prints an empty summary': `echo "$@" >> '${triageCalls}'\ncat > /dev/null\necho '{"severity":"info","summary":" ","recommended_action":"ack"}'`,
  'is missing': null,
})) {
  reset();
  process.env.WATCHDOG_TRIAGE_BIN = body === null ? '/nonexistent/triage' : fakeBin('triage-bad', body);
  writeJsonl(wfLog, [{ utc: iso(1000), workflow: 'change', outcome: 'worktree-failed' }]);
  const r = await runAsync(WD, {});
  neverHealthy(`triage ${what}`, r);
  same(r.result.triage, 'failed', `triage ${what}: triage result`);
  if (!asks[0].opts.title.includes('1 workflow failures in the latest watchdog scan') || !asks[0].opts.title.includes('triage unavailable')) fail(`triage ${what}: the question lost the deterministic summary: ${asks[0].opts.title}`);
  const done = wdRows().find((row) => row.outcome === 'alerted:ack');
  if (!done || done.triageOk !== false || !done.triageError) fail(`triage ${what}: alert row: ${JSON.stringify(done)}`);
}
// the fallback summary does not claim a window it did not use: agent-check errors are counted over an hour, the other signals over the latest scan
reset();
process.env.WATCHDOG_TRIAGE_BIN = '/nonexistent/triage';
writeJsonl(acLog, [...Array(5)].map((_, i) => ({ utc: iso(40 * 60_000 + i), outcome: 'error' })));
await runAsync(WD, {});
if (!asks[0].opts.title.includes('5 agent-check errors in the last hour') || /last 12 minutes/.test(asks[0].opts.title)) fail(`the fallback summary misstates the agent-check window: ${asks[0].opts.title}`);

// 8. disable-all runs `agent-check mode all off`; if that fails the alert is still logged and says so
reset();
script.answer = () => 'disable-all';
writeJsonl(wfLog, [{ utc: iso(1000), workflow: 'change', outcome: 'turn-failed' }]);
const off = await runAsync(WD, {});
same(off.result.outcome, 'alerted:disable-all', 'disable-all outcome');
same(calls(agentCheckCalls), ['mode all off'], 'disable-all runs agent-check mode all off');
same(wdRows().find((row) => row.outcome === 'alerted:disable-all').disableOk, true, 'disable-all row');
reset();
script.answer = () => 'disable-all';
process.env.WATCHDOG_AGENT_CHECK_BIN = '/nonexistent/agent-check';
writeJsonl(wfLog, [{ utc: iso(1000), workflow: 'change', outcome: 'turn-failed' }]);
const offFail = await runAsync(WD, {});
same(offFail.result.outcome, 'alerted:disable-all', 'a failed disable-all still ends as an alert');
const offRow = wdRows().find((row) => row.outcome === 'alerted:disable-all');
if (offRow.disableOk !== false || !offRow.detail.includes('disable-all failed')) fail(`failed disable-all not logged: ${JSON.stringify(offRow)}`);
process.env.WATCHDOG_AGENT_CHECK_BIN = fakeBin('agent-check', `echo "$@" >> '${agentCheckCalls}'`);

// 9. Switched off in schedule-approvals.yaml: no scan, no model call
reset();
fs.writeFileSync(path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'), fs.readFileSync(approvalsPath, 'utf8').replace(/(  watchdog-hourly:\n[\s\S]*?enabled:\s*)true/, '$1false'));
writeJsonl(wfLog, [{ utc: iso(1000), workflow: 'change', outcome: 'turn-failed' }]);
const disabled = await runAsync(WD, {});
same(disabled.result.outcome, 'skipped-disabled', 'a disabled watchdog');
same([scans().length, calls(triageCalls).length, asks.length], [0, 0, 0], 'a disabled watchdog scans, triages and asks nothing');
// 10. The watchdog never blocks the event loop. T3 runs it on the same Node event loop that serves `t3 workflow list` (an HTTP call back to the server),
// so a blocking child process would deadlock: here the stand-in `t3` and the triage helper call back into this very process over HTTP before they answer.
{
  const http = require('node:http');
  fs.copyFileSync(approvalsPath, path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml')); // section 9 switched the watchdog off
  let hits = 0;
  const server = http.createServer((req, res) => {
    hits += 1;
    res.setHeader('content-type', 'application/json');
    res.end(req.url === '/triage' ? JSON.stringify(okVerdict) : jsonList(['paused', 'vouch']));
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const port = server.address().port;
  const callBack = (url) => `'${process.execPath}' -e "require('http').get('http://127.0.0.1:${port}${url}', { timeout: 60000 }, (r) => { let d = ''; r.on('data', (c) => d += c); r.on('end', () => process.stdout.write(d)); }).on('timeout', function () { this.destroy(); }).on('error', () => process.exit(5))"`;
  reset();
  // Both commands are slow to start as far as the watchdog can tell: the test holds its 5 s and 30 s timers and never fires them here, so how long a
  // stand-in takes to reach the server cannot decide the result. The run ends when both answered.
  process.env.WATCHDOG_T3_LIST_FILE = '';
  process.env.WATCHDOG_T3_BIN = fakeBin('t3-callback', `[ "$1" = workflow ] && [ "$2" = list ] && [ "$3" = --json ] || exit 9\ncat /dev/null\nexec ${callBack('/mcp')}`);
  process.env.WATCHDOG_TRIAGE_BIN = fakeBin('triage-callback', `cat > /dev/null\nexec ${callBack('/triage')}`);
  const r = await runAsync(WD, {});
  same(timers.all.map((t) => t.ms).sort((x, y) => x - y), [5000, 30000], 'the watchdog gives `t3 workflow list` 5 s and the triage helper 30 s');
  same(timers.all.filter((t) => !t.cleared && !t.fired).length, 0, 'a command that answered leaves no timer armed');
  server.close();
  same(hits, 2, 'the stand-in t3 and triage helper both reached the server while the watchdog waited on them');
  neverHealthy('t3 list that calls back into the event loop', r);
  same(scans()[0].crashedRuns, 1, 'the paused run came back from the HTTP answer, not from a timeout');
  same(r.result.triage, 'ok', 'triage answered through the event loop');
  // No clock check: a blocking call would deadlock the stand-ins until their timeouts killed them, so the paused run and the 'ok' triage above
  // could not come back. Those are the condition. A 4000 ms bar failed a correct watchdog at 34486 ms in a loaded CI_OLD_SUITE=1 pod.
}

// 9. Plane sync (github, ticktick): the sync's own `consecutive_failures` counts, read straight from plane-sync.jsonl. Only a host that runs the plane-sync timer (omarchy) reads the log.
const planeLog = path.join(opsDir, 'plane-sync.jsonl');
const part = (outcome, n, extra = {}) => ({ outcome, error_class: n ? 'http-500' : null, consecutive_failures: n, ...extra });
const planeAll = (msAgo, github, ticktick, extra = {}) => ({ ts: iso(msAgo), command: 'all', dry_run: false, probe: false, parts: { github, ticktick }, ...extra });
const wdAlerts = () => scans().filter((s) => s.outcome === 'candidates');
process.env.STEWARD_HOSTNAME = 'omarchy';
// two failures in a row on one source: an alert naming it; the other source is fine
reset();
writeJsonl(planeLog, [planeAll(40 * 60_000, part('ok', 0), part('ok', 0)), planeAll(10 * 60_000, part('failed', 2), part('ok', 0))]);
const pf = await runAsync(WD, {});
neverHealthy('plane-sync github failed twice', pf);
same([scans()[0].planeSyncFailures, scans()[0].planeSyncStale, scans()[0].candidateCount], [1, 0, 1], 'plane-sync github scan counts');
if (!scans()[0].detail.includes('plane-sync github failed 2 times') || scans()[0].detail.includes('ticktick')) fail(`plane-sync detail: ${scans()[0].detail}`);
same(JSON.parse(fs.readFileSync(triageInput, 'utf8')).planeSyncFailures, 1, 'plane-sync count reaches triage');
// the same streak on the next hour does not alert again; a third failure in the streak does not either
writeJsonl(planeLog, [planeAll(70 * 60_000, part('failed', 2), part('ok', 0)), planeAll(10 * 60_000, part('failed', 3), part('ok', 0))]);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a streak already alerted on stays quiet');
// recovery clears it, and the next streak alerts again
writeJsonl(planeLog, [planeAll(10 * 60_000, part('ok', 0), part('ok', 0))]);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'plane-sync recovered');
writeJsonl(planeLog, [planeAll(5 * 60_000, part('ok', 0), part('failed', 2))]);
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'plane-sync ticktick failed twice after recovery');
// ONE failure is not an alert (the owner's line is two in a row)
reset();
writeJsonl(planeLog, [planeAll(10 * 60_000, part('failed', 1), part('failed', 1))]);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'one plane-sync failure is not an alert');
// a manual single-source row counts as that source's newest attempt; dry runs, probes and skipped rows are not attempts
reset();
writeJsonl(planeLog, [
  { ts: iso(30 * 60_000), command: 'github', dry_run: false, probe: false, outcome: 'failed', error_class: 'http-500', consecutive_failures: 2 },
  planeAll(20 * 60_000, part('skipped-no-token', 0), part('ok', 0), { dry_run: true }),
  planeAll(10 * 60_000, part('skipped-disabled', 0), part('ok', 0)),
]);
neverHealthy('a manual github row at 2 failures with only non-attempts after it', await runAsync(WD, {}));
// a log with only dry runs and probes shows nothing
reset();
writeJsonl(planeLog, [planeAll(10 * 60_000, part('failed', 5), part('failed', 5), { dry_run: true }), planeAll(5 * 60_000, part('failed', 5), part('failed', 5), { probe: true })]);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'dry runs and probes never count');
// both sources failing is two candidates
reset();
writeJsonl(planeLog, [planeAll(10 * 60_000, part('failed', 4), part('failed', 2))]);
neverHealthy('both sources failing', await runAsync(WD, {}));
same(scans()[0].planeSyncFailures, 2, 'both sources counted');
// a log that stopped being written (newest row older than 6 hours) is one alert per outage
reset();
writeJsonl(planeLog, [planeAll(7 * HOUR, part('ok', 0), part('ok', 0))]);
neverHealthy('stale plane-sync log', await runAsync(WD, {}));
same([scans()[0].planeSyncStale, scans()[0].planeSyncFailures], [1, 0], 'stale scan counts');
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the same stale log does not alert twice');
writeJsonl(planeLog, [planeAll(1000, part('ok', 0), part('ok', 0))]);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a fresh log clears the stale state');
// a damaged line in the log is skipped; a log that cannot be read at all is the watchdog's own crash, never healthy
reset();
fs.writeFileSync(planeLog, '{not json\n' + JSON.stringify(planeAll(10 * 60_000, part('failed', 2), part('ok', 0))) + '\n{"half');
neverHealthy('plane-sync log with damaged lines', await runAsync(WD, {}));
if (process.getuid && process.getuid() !== 0) {
  reset();
  fs.writeFileSync(planeLog, JSON.stringify(planeAll(10 * 60_000, part('ok', 0), part('ok', 0))) + '\n');
  fs.chmodSync(planeLog, 0o000);
  neverHealthy('unreadable plane-sync log', await runAsync(WD, {}));
  same(scans()[0].crashedRuns, 1, 'unreadable plane-sync log counts as a crash');
  fs.chmodSync(planeLog, 0o600);
  fs.rmSync(planeLog, { force: true });
}
// the pod (agent-host) does not run the plane-sync timer: its row leaves the pod out, so a log there is not read
reset();
process.env.STEWARD_HOSTNAME = 'agent-host';
writeJsonl(planeLog, [planeAll(10 * 60_000, part('failed', 9), part('failed', 9))]);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'agent-host does not read the plane-sync log');
// a very long log is read from its tail: the newest rows decide
reset();
process.env.STEWARD_HOSTNAME = 'omarchy';
writeJsonl(planeLog, [planeAll(3 * HOUR, part('failed', 9), part('failed', 9)), ...[...Array(8000)].map((_, n) => planeAll(2 * HOUR - n, part('ok', 0), part('ok', 0)))]);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'old failures far back in a big log do not count');
fs.rmSync(planeLog, { force: true });
// contract: a log written by the real plane-sync CLI (REAL_PLANE_LOG, made by the test) is read the way the sync wrote it (`ts`, `command`, `parts.<source>`)
if (process.env.REAL_PLANE_LOG) {
  reset();
  process.env.STEWARD_HOSTNAME = 'omarchy';
  fs.copyFileSync(process.env.REAL_PLANE_LOG, planeLog);
  const real = await runAsync(WD, {});
  neverHealthy('plane-sync log written by the real CLI', real);
  same([scans()[0].planeSyncFailures, scans()[0].planeSyncStale], [1, 0], 'real plane-sync rows: github counted once, ticktick not');
  if (!scans()[0].detail.includes('plane-sync github failed 2 times') || scans()[0].detail.includes('ticktick')) fail(`real plane-sync detail: ${scans()[0].detail}`);
  fs.rmSync(planeLog, { force: true });
}

// 10. T3 links: any `t3 environment list` link within 5 days of expiry alerts, whatever any link config says (there is none here).
const envList = (...rows) => fs.writeFileSync(t3EnvListFile, JSON.stringify(rows.map(([environmentId, msAhead, label]) => ({ environmentId, label: label ?? environmentId, expiresAt: new Date(Date.now() + msAhead).toISOString() }))));
const DAY = 24 * HOUR;
process.env.STEWARD_HOSTNAME = 'agent-host';
reset();
envList(['env-far', 20 * DAY, 'far link'], ['env-near', 4 * DAY, 'omarchy link']);
const le = await runAsync(WD, {});
neverHealthy('link 4 days from expiry', le);
same([scans()[0].linksExpiring, scans()[0].candidateCount], [1, 1], 'link expiry scan counts');
if (!scans()[0].detail.includes('omarchy link') || !scans()[0].detail.includes('env-near') || scans()[0].detail.includes('far link')) fail(`link expiry detail: ${scans()[0].detail}`);
same(JSON.parse(fs.readFileSync(triageInput, 'utf8')).linksExpiring, 1, 'link count reaches triage');
// the same expiry does not alert again; a renewal (a later expiresAt) clears it and the next approach alerts again
envList(['env-near', 4 * DAY - 1000, 'omarchy link']);
envList(['env-near', 4 * DAY, 'omarchy link']);
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'a changed expiresAt below the threshold alerts again');
const sameExpiry = JSON.parse(fs.readFileSync(t3EnvListFile, 'utf8'));
fs.writeFileSync(t3EnvListFile, JSON.stringify(sameExpiry));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the same expiry alerts once');
envList(['env-near', 29 * DAY, 'omarchy link']);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a renewed link is quiet');
envList(['env-near', 3 * DAY, 'omarchy link']);
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'the renewed link approaching expiry again');
// exactly 5 days is not yet; an expired link is
reset();
envList(['env-edge', 5 * DAY + 60_000]);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a link a little over 5 days out is quiet');
reset();
envList(['env-gone', -2 * DAY]);
neverHealthy('an already expired link', await runAsync(WD, {}));
// rows without an expiry or an id are ignored; a list that is not JSON is the watchdog's own crash
reset();
fs.writeFileSync(t3EnvListFile, JSON.stringify([{ environmentId: 'a' }, { expiresAt: new Date().toISOString() }, null, 'x', { environmentId: 'b', expiresAt: 'not a date' }]));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'link rows without a usable expiry');
for (const bad of ['{"not":"a list"}', 'garbage']) {
  reset();
  fs.writeFileSync(t3EnvListFile, bad);
  neverHealthy(`t3 environment list prints ${bad}`, await runAsync(WD, {}));
  same(scans()[0].crashedRuns, 1, `t3 environment list ${bad}: crashedRuns`);
}
// with no list file the real command is run (the stand-in answers like `t3 environment list --json`)
reset();
process.env.WATCHDOG_T3_ENV_LIST_FILE = '';
process.env.WATCHDOG_T3_BIN = fakeBin('t3-env', `[ "$1" = environment ] && [ "$2" = list ] && [ "$3" = --json ] && { echo '${JSON.stringify([{ environmentId: 'env-cli', label: 'cli link', expiresAt: new Date(Date.now() + 2 * DAY).toISOString() }])}'; exit 0; }\n[ "$1" = workflow ] && echo '[]' && exit 0\nexit 9`);
process.env.WATCHDOG_T3_LIST_FILE = '';
neverHealthy('link found through the t3 command', await runAsync(WD, {}));
if (!scans()[0].detail.includes('cli link')) fail(`link via command: ${scans()[0].detail}`);
process.env.WATCHDOG_T3_BIN = '/nonexistent/t3';
neverHealthy('t3 command missing', await runAsync(WD, {}));
process.env.WATCHDOG_T3_ENV_LIST_FILE = t3EnvListFile;
fs.writeFileSync(t3EnvListFile, '[]');

// 11. Missed wakes: an approved workflow on this host with no row for longer than its period plus slack. The watchdog's own rows (and the missed one's absence) are the evidence.
const alertedFile = path.join(opsDir, 'watchdog-alerted.json');
const seenLongAgo = (names, msAgo) => fs.writeFileSync(alertedFile, JSON.stringify({ plane: {}, planeStale: '', wake: {}, link: {}, seen: Object.fromEntries(names.map((n) => [n, iso(msAgo)])) }));
const everyWake = ['steward-x-list', 'steward-x-list-audit', 'steward-token-efficiency', 'steward-token-burn-rate', 'steward-retro', 'steward-retro-mistakes-report', 'steward-retro-token-audit', 'steward-retro-intent-replay', 'steward-board-grooming', 'steward-board-gaps', 'link-renew-daily', WD];
const onTime = (msAgo = 1000) => everyWake.map((workflow) => ({ utc: iso(msAgo), workflow, action: 'scheduled-run', outcome: 'precheck-quiet' }));
process.env.STEWARD_HOSTNAME = 'agent-host';
// every approved schedule logged recently: quiet
reset();
writeJsonl(wfLog, onTime());
same((await runAsync(WD, {})).result.outcome, 'healthy', 'every schedule on time');
// a workflow with no row at all gets grace from the first scan that saw it (nothing is invented on a fresh host)
reset();
writeJsonl(wfLog, onTime().filter((r) => r.workflow !== 'steward-retro'));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a workflow never seen gets grace on the first scan');
// ...but not forever: seen 27 hours ago and still no row is a miss
seenLongAgo(['steward-retro'], 27 * HOUR);
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'a workflow with no row since it was first seen');
const lastScan = scans().pop();
same([lastScan.missedWakes, lastScan.candidateCount], [1, 1], 'never-logged miss scan counts');
if (!lastScan.detail.includes('steward-retro')) fail(`missed wake detail: ${lastScan.detail}`);
same(JSON.parse(fs.readFileSync(triageInput, 'utf8')).missedWakes, 1, 'missed wake count reaches triage');
// a miss alerts once; its row turning up clears it
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the same miss does not alert twice');
// a daily workflow whose last row is 27 hours old: missed (limit is 26 hours); 25 hours old: on time
reset();
writeJsonl(wfLog, onTime().map((r) => (r.workflow === 'steward-x-list' ? { ...r, utc: iso(27 * HOUR) } : r)));
neverHealthy('a daily steward silent for 27 hours', await runAsync(WD, {}));
if (!scans()[0].detail.includes('missed wake: steward-x-list')) fail(`daily miss detail: ${scans()[0].detail}`);
reset();
writeJsonl(wfLog, onTime().map((r) => (r.workflow === 'steward-x-list' ? { ...r, utc: iso(25 * HOUR) } : r)));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a daily steward 25 hours since its last row is on time');
// an every-30-minutes steward: 40 minutes is fine, 50 is a miss (limit 45)
reset();
writeJsonl(wfLog, onTime().map((r) => (r.workflow === 'steward-token-burn-rate' ? { ...r, utc: iso(40 * 60_000) } : r)));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a 30-minute steward 40 minutes since its last row');
reset();
writeJsonl(wfLog, onTime().map((r) => (r.workflow === 'steward-token-burn-rate' ? { ...r, utc: iso(50 * 60_000) } : r)));
neverHealthy('a 30-minute steward silent for 50 minutes', await runAsync(WD, {}));
// a weekday-gated steward that skipped today still counts as having woken (its skip row is a row)
reset();
writeJsonl(wfLog, onTime().map((r) => (r.workflow === 'steward-retro-token-audit' ? { ...r, outcome: 'skipped-weekday' } : r)));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a weekday skip row is a wake');
// a schedule that is disabled, or approved only for another host, is not expected to wake here
reset();
writeJsonl(wfLog, onTime().filter((r) => r.workflow !== 'steward-board-gaps'));
seenLongAgo(['steward-board-gaps'], 40 * HOUR);
fs.writeFileSync(path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'), fs.readFileSync(approvalsPath, 'utf8').replace(/(  steward-board-gaps:\n[\s\S]*?enabled:\s*)true/, '$1false'));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a disabled schedule is not a miss');
fs.copyFileSync(approvalsPath, path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'));
reset();
process.env.STEWARD_HOSTNAME = 'omarchy';
writeJsonl(wfLog, [{ utc: iso(1000), workflow: WD, action: 'scheduled-run', outcome: 'precheck-quiet' }]);
seenLongAgo(everyWake.filter((n) => n !== WD), 40 * HOUR);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the stewards are not expected to wake on omarchy');
process.env.STEWARD_HOSTNAME = 'agent-host';
// a damaged state file is the same as none: no crash, the worst case is one repeated alert
reset();
fs.writeFileSync(alertedFile, '{not json');
writeJsonl(wfLog, onTime());
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a damaged watchdog-alerted.json');
// the state file is written whole (no temp file left)
const stateLeft = fs.readdirSync(opsDir).filter((f) => f.startsWith('watchdog-alerted.json') && f !== 'watchdog-alerted.json');
same(stateLeft, [], 'temp files left beside watchdog-alerted.json');
fs.rmSync(alertedFile, { force: true });

// 11b. An entry that is enabled on this host but names no approver or date is refused by every reader. The watchdog says so once, naming the entry; completing it clears the alert.
const cfgApprovalsFile = path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml');
const withoutApproval = (name, keys = ['approved_by', 'approved_at']) => fs.readFileSync(approvalsPath, 'utf8').replace(new RegExp(`(  ${name}:\\n[\\s\\S]*?)${keys.map((k) => `    ${k}: [^\\n]*\\n`).join('')}`), '$1');
const alertsAgain = (what, r) => { if (!String(r.result.outcome).startsWith('alerted:') || r.result.candidateCount !== 1) fail(`${what}: expected one alert, got ${JSON.stringify(r.result)}`); };
const approvalAlerts = () => JSON.parse(fs.readFileSync(alertedFile, 'utf8')).approval;
process.env.STEWARD_HOSTNAME = 'agent-host';
reset();
writeJsonl(wfLog, onTime().filter((r) => r.workflow !== 'steward-retro'));
fs.writeFileSync(cfgApprovalsFile, withoutApproval('steward-retro', ['approved_by']));
neverHealthy('an enabled entry with no approver', await runAsync(WD, {}));
const incompleteScan = scans().pop();
same([incompleteScan.incompleteApprovals, incompleteScan.missedWakes, incompleteScan.candidateCount], [1, 0, 1], 'incomplete approval scan counts');
if (!/approval incomplete: steward-retro is enabled on agent-host but has no approved_by or approved_at/.test(incompleteScan.detail)) fail(`the alert must name the entry: ${incompleteScan.detail}`);
same(JSON.parse(fs.readFileSync(triageInput, 'utf8')).incompleteApprovals, 1, 'the count reaches triage');
same(approvalAlerts(), { 'steward-retro': 'incomplete' }, 'the alert is remembered');
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the same incomplete entry does not alert twice');
same(approvalAlerts(), { 'steward-retro': 'incomplete' }, 'a still-incomplete entry stays remembered');
// a second entry broken as well alerts on its own, once
fs.writeFileSync(cfgApprovalsFile, withoutApproval('steward-retro', ['approved_by']).replace(/(  steward-x-list:\n[\s\S]*?)    approved_at: [^\n]*\n/, '$1    approved_at: soon\n'));
alertsAgain('a second incomplete entry', await runAsync(WD, {}));
if (!scans().pop().detail.includes('steward-x-list') || scans().pop().detail.includes('steward-retro')) fail(`only the new entry alerts: ${scans().pop().detail}`);
// the entry is completed: nothing is remembered; breaking it again alerts again
fs.copyFileSync(approvalsPath, cfgApprovalsFile);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a completed entry is quiet');
same(approvalAlerts(), {}, 'a completed entry is forgotten');
fs.writeFileSync(cfgApprovalsFile, withoutApproval('steward-retro', ['approved_at']));
alertsAgain('broken again', await runAsync(WD, {}));
// a switched-off entry or one for another host is not "incomplete": it is simply not here
reset();
writeJsonl(wfLog, onTime().filter((r) => r.workflow !== 'steward-retro'));
fs.writeFileSync(cfgApprovalsFile, withoutApproval('steward-retro').replace(/(  steward-retro:\n[\s\S]*?enabled:\s*)true/, '$1false'));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a disabled entry with no approver is not an alert');
reset();
process.env.STEWARD_HOSTNAME = 'omarchy';
writeJsonl(wfLog, [{ utc: iso(1000), workflow: WD, action: 'scheduled-run', outcome: 'precheck-quiet' }]);
fs.writeFileSync(cfgApprovalsFile, withoutApproval('steward-retro'));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'an entry pinned to another host is not an alert here');
process.env.STEWARD_HOSTNAME = 'agent-host';
// the incomplete entry itself starts nothing and says why (not as a plain off switch)
reset();
fs.writeFileSync(cfgApprovalsFile, withoutApproval('steward-retro', ['approved_by']));
const skipped = await runAsync('steward-retro', {});
same([skipped.result.outcome, skipped.calls.length], ['skipped-disabled', 0], 'an incomplete steward starts nothing');
same(logRows().filter((r) => r.workflow === 'steward-retro' && r.outcome === 'skipped-disabled').pop().detail, 'approval incomplete: missing approved_by/approved_at', 'the skip row says the approval is incomplete');
fs.writeFileSync(cfgApprovalsFile, withoutApproval('steward-retro', ['approved_by']).replace(/(  steward-retro:\n[\s\S]*?enabled:\s*)true/, '$1false'));
await runAsync('steward-retro', {});
if (!/^not enabled for host/.test(logRows().filter((r) => r.workflow === 'steward-retro' && r.outcome === 'skipped-disabled').pop().detail)) fail('a disabled steward keeps the plain "not enabled" skip row');
// the watchdog's own approval incomplete: it runs no scan, says why in its skip row, and alerts once, naming itself (nothing else watches it)
reset();
fs.rmSync(alertedFile, { force: true });
fs.writeFileSync(cfgApprovalsFile, withoutApproval(WD));
alertsAgain('a watchdog with an incomplete approval', await runAsync(WD, {}));
same(logRows().filter((r) => r.workflow === WD && r.outcome === 'skipped-disabled').pop().detail, 'approval incomplete: missing approved_by/approved_at', 'the watchdog skip row says why');
const ownTriage = JSON.parse(fs.readFileSync(triageInput, 'utf8'));
same(ownTriage.incompleteApprovals, 1, 'the watchdog alert count reaches triage');
if (!/approval incomplete: watchdog-hourly is enabled on agent-host but has no approved_by or approved_at/.test(JSON.stringify(ownTriage))) fail(`the watchdog's own alert must name it: ${JSON.stringify(ownTriage)}`);
same(approvalAlerts(), { 'watchdog-hourly': 'incomplete' }, 'the watchdog alert is remembered');
same((await runAsync(WD, {})).result.outcome, 'skipped-disabled', 'the same incomplete watchdog entry does not alert twice');
fs.copyFileSync(approvalsPath, cfgApprovalsFile);
reset();
fs.rmSync(alertedFile, { force: true });

// 12. An `[info]` stop that suggests `ack` is logged, not asked. Never quiet: a failed triage, an info verdict that suggests more than an ack, a notice that could not be delivered, and a run with no thread to tell.
// Paused or failed runs do not make it loud: old paused runs keep `crashedRuns` above zero every hour, so gating on it opened an `[info, suggests ack]` card each hour (audit residual O46/O58).
// A routine `*-failed` run end is not one of them: it is most of what an info stop is made of.
// An info verdict suggests `ack` unless a test says otherwise; the other severities keep the default `investigate`.
const setSeverity = (sev, action = sev === 'info' ? 'ack' : 'investigate') => fs.writeFileSync(verdictFile, JSON.stringify({ ...okVerdict, severity: sev, recommended_action: action }));
const routine = () => [
  { utc: iso(1000), workflow: 'change', run: 'r1', stage: 'end', outcome: 'review-failed' },
  { utc: iso(2000), workflow: 'change', run: 'r2', stage: 'end', outcome: 'worktree-failed' },
  { utc: iso(3000), workflow: 'change', run: 'r3', stage: 'end', outcome: 'refused-bar' },
];
const pausedList = (detail, status = 'paused') => fs.writeFileSync(t3ListFile, JSON.stringify([{ runId: 'abcd1234ef567890', workflow: 'change', status, detail, title: 'change x' }]));
const infoStop = async (what, rows, prep = () => {}) => {
  reset(); setSeverity('info'); writeJsonl(wfLog, rows); prep();
  const r = await runAsync(WD, {});
  return { r, what };
};
// (a) only routine failures: logged as info-logged, no card, no agent, one triage call, and the row says what was seen
{
  const sentBefore = sends().length;
  const { r } = await infoStop('routine failures', routine());
  same([r.result.outcome, r.result.candidateCount > 0, r.result.triage], ['info-logged', true, 'ok'], 'info + routine failures: result');
  same(asks.map((a) => a.name), [], 'info + routine failures: no card');
  same(calls(triageCalls), ['triage'], 'info + routine failures: triage ran once');
  const row = wdRows().find((x) => x.outcome === 'info-logged');
  if (!row || row.workflowFailures !== 3 || row.crashedRuns !== 0 || row.triageSeverity !== 'info' || !String(row.detail).includes('TRIAGE-SUMMARY-SENTINEL')) fail(`info-logged row: ${JSON.stringify(row)}`);
  if (wdRows().some((x) => x.outcome === 'healthy' || String(x.outcome).startsWith('alerted:'))) fail('an info stop logged healthy or alerted');
  if ('notifyFailures' in JSON.parse(fs.readFileSync(triageInput, 'utf8'))) fail('notifyFailures must not reach the triage helper (it takes the counts it knows)');
  if (sends().slice(sentBefore).length) fail('an info stop notified the Coordinator thread');
  // the next hour does not count the info-logged row (or any wrapper row) as a failure
  same(scans().slice(-1)[0].workflowFailures, 3, 'the scan counted only the three routine rows');
}
// (b) a failed triage still asks; a severity that is not exactly "info" still asks
{
  const { r } = await infoStop('failed triage', routine(), () => { process.env.WATCHDOG_TRIAGE_BIN = fakeBin('triage-down', `echo "$@" >> '${triageCalls}'\ncat > /dev/null\necho nope >&2\nexit 1`); });
  neverHealthy('failed triage', r);
  same(asks.map((a) => a.name), ['watchdog-alert'], 'failed triage still asks');
  for (const sev of ['warn', 'critical']) {
    reset(); setSeverity(sev); writeJsonl(wfLog, routine());
    neverHealthy(`severity ${sev}`, await runAsync(WD, {}));
  }
}
// (c) a paused or failed run no longer forces a card when the triage said info and suggested ack: the stop is logged with crashedRuns on the row, nothing is asked
{
  const { r } = await infoStop('crashed run', routine(), () => pausedList('Missing key\n  at ["value"]["x"]'));
  same([r.result.outcome, scans().slice(-1)[0].crashedRuns], ['info-logged', 1], 'info + paused defect: logged, crashedRuns still counted');
  same(asks.map((a) => a.name), [], 'info + paused defect: no card');
  const row = wdRows().find((x) => x.outcome === 'info-logged');
  if (!row || row.crashedRuns !== 1 || row.triageAction !== 'ack') fail(`info-logged row must keep crashedRuns for observability: ${JSON.stringify(row)}`);
  const f = await infoStop('failed run', routine(), () => pausedList('', 'failed'));
  same([f.r.result.outcome, scans().slice(-1)[0].crashedRuns, asks.length], ['info-logged', 1, 0], 'info + a failed run: logged, no card');
  // an info verdict that suggests more than an ack still asks, crashed runs or not
  reset(); setSeverity('info', 'investigate'); writeJsonl(wfLog, routine()); pausedList('Missing key');
  neverHealthy('info + investigate', await runAsync(WD, {}));
  same(asks.map((a) => a.name), ['watchdog-alert'], 'info + investigate still asks');
  // a worse severity with a paused run still asks
  reset(); setSeverity('warn'); writeJsonl(wfLog, routine()); pausedList('Missing key');
  neverHealthy('warn + a paused run', await runAsync(WD, {}));
}
// (d) a run paused on an ask the wrapper notified and nobody has answered is an expected wait: it is not a crash (crashedRuns 0), and the info stop is logged
{
  const asked = { utc: iso(5000), workflow: 'change', run: 'r9', stage: 'ask-owner', outcome: 'ask-notified', ask: 'approve-plan', notified: true };
  const { r } = await infoStop('paused on an ask', [...routine(), asked], () => pausedList('approve-plan'));
  same([r.result.outcome, scans().slice(-1)[0].crashedRuns], ['info-logged', 0], 'info + a run paused on an unanswered ask: logged, not alerted');
  same(asks.map((a) => a.name), [], 'info + a run paused on an unanswered ask: no card');
  // answered: the same paused run is no expected wait any more, so it is counted as a crash; the info stop is still only logged (the count stays on the row for the owner to read)
  const answered = { ...asked, utc: iso(4000), outcome: 'ask-answered', choice: 'approve' };
  const b = await infoStop('paused after the ask was answered', [...routine(), asked, answered], () => pausedList('approve-plan'));
  same([b.r.result.outcome, scans().slice(-1)[0].crashedRuns, asks.length], ['info-logged', 1, 0], 'paused after the ask was answered: counted as a crash, logged, no card');
  // another ask's name does not excuse it
  const c = await infoStop('paused on another ask', [...routine(), asked], () => pausedList('approve-merge'));
  same([c.r.result.outcome, scans().slice(-1)[0].crashedRuns, asks.length], ['info-logged', 1, 0], 'paused on a different ask than the one notified: counted as a crash, logged, no card');
  // a run `waiting` on an ask was never counted
  const w = await infoStop('waiting', routine(), () => pausedList('approve-plan', 'waiting'));
  same([w.r.result.outcome, scans().slice(-1)[0].crashedRuns], ['info-logged', 0], 'a waiting run is not a crash');
}
// (e) a notice that could not be delivered, or a run with no thread, is never silenced; the watchdog's own notice rows are left out of the scan
{
  const lost = { utc: iso(2000), workflow: 'change', run: 'r7', stage: 'ask-owner', outcome: 'notify-failed', detail: 't3 exit 1' };
  const a = await infoStop('notify-failed', [...routine(), lost]);
  neverHealthy('info + a notice that could not be delivered', a.r);
  same(scans().slice(-1)[0].notifyFailures, 1, 'notifyFailures counts the lost notice');
  const noThread = { utc: iso(2000), workflow: 'change', run: 'r8', stage: 'end', outcome: 'notify-thread-failed' };
  neverHealthy('info + notify-thread-failed', (await infoStop('no thread', [...routine(), noThread])).r);
  // the old `notify` stage (an agent turn that timed out) is not a broken notifier
  const old = await infoStop('old notify stage', [...routine(), { utc: iso(2000), workflow: 'change', run: 'r6', stage: 'notify', outcome: 'notify-failed' }]);
  same([old.r.result.outcome, scans().slice(-1)[0].notifyFailures], ['info-logged', 0], 'the old notify stage is not counted as a broken notifier');
  // a lost notice of the watchdog's own card must not become the next hour's alert: an hour of only those is quiet
  const own = { utc: iso(2000), workflow: WD, run: WD, stage: 'ask-owner', outcome: 'notify-failed', detail: 't3 exit 1' };
  reset(); setSeverity('info'); writeJsonl(wfLog, [own, { ...own, outcome: 'notify-skipped', utc: iso(1500) }]);
  const q = await runAsync(WD, {});
  same([q.result.outcome, scans().slice(-1)[0].workflowFailures, scans().slice(-1)[0].notifyFailures], ['healthy', 0, 0], 'the watchdog own notice rows do not feed the next scan');
}
// (f) a warn alert is told to the Coordinator thread before the card: the notice carries the card's title
{
  reset(); setSeverity('warn'); writeJsonl(wfLog, routine());
  const before = sends().length;
  neverHealthy('warn alert', await runAsync(WD, {}));
  const sent = sends().slice(before).filter((x) => x.stdin.includes('"watchdog-alert"'));
  same(sent.length, 1, 'the alert was told to the Coordinator thread once');
  if (!sent[0].stdin.includes('TRIAGE-SUMMARY-SENTINEL')) fail(`the notice lacks the card's title: ${sent[0].stdin}`);
}

// 12. T3's own state and the Kubernetes stewards. Every row below is a scan of the real watchdog against a scratch sqlite database (read by the real sqlite3 program) and a stand-in kubectl and op.
process.env.STEWARD_HOSTNAME = 'agent-host';
fs.copyFileSync(approvalsPath, path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'));
const envFile = path.join(tmpCfg, 'agent-harness', 'watchdog.env');
const fresh12 = () => {
  reset();
  fs.rmSync(envFile, { force: true });
  for (const k of ['STEWARD_WATCHDOG_THREADS', 'STEWARD_WATCHDOG_K8S', 'STEWARD_WATCHDOG_CHURN', 'WATCHDOG_STALL_MINUTES', 'WATCHDOG_CHURN_WINDOW_HOURS', 'WATCHDOG_CHURN_NOT_PASSED', 'WATCHDOG_CHURN_MAX_ROUNDS']) delete process.env[k];
  process.env.WATCHDOG_T3_DB = t3DbFile;
  process.env.WATCHDOG_SQLITE_BIN = 'sqlite3';
  makeT3Db(t3DbFile, healthyDbRows());
  healthyK8s();
  fs.rmSync(k8sCalls, { force: true });
  fs.rmSync(opCalls, { force: true });
};
const alertedNow = () => JSON.parse(fs.readFileSync(alertedFile, 'utf8'));
const newestScan = () => scans().pop();
// Like neverHealthy, but a scenario here scans many times, so an earlier healthy row is not this scan's.
const alerted12 = (what, r) => {
  if (!String(r.result.outcome).startsWith('alerted:') || r.result.candidateCount <= 0) fail(`${what}: expected an alert, got ${JSON.stringify(r.result)}`);
  if (r.calls.length !== 0) fail(`${what}: the watchdog started an agent: ${JSON.stringify(r.calls.map((c) => c.name))}`);
};
const oneAlert = (what, r, expectDetail) => {
  alerted12(what, r);
  same(r.result.candidateCount, 1, `${what}: one fault is one alert`);
  if (expectDetail && !newestScan().detail.includes(expectDetail)) fail(`${what}: the scan detail lacks ${JSON.stringify(expectDetail)}: ${newestScan().detail}`);
};
const stillQuiet = async (what) => { const r = await runAsync(WD, {}); same([r.result.outcome, r.result.triage, r.result.candidateCount], ['healthy', 'skipped', 0], what); };

// 12a. A healthy host: no model call, no question, and the scan row names both checks and all four stewards.
fresh12();
{
  const r = await runAsync(WD, {});
  same([r.result.outcome, r.result.triage, r.result.candidateCount], ['healthy', 'skipped', 0], 'a healthy tick with both new checks on');
  same(calls(triageCalls), [], 'a healthy tick makes no model call');
  same(asks.map((a) => a.name), [], 'a healthy tick asks nothing');
  const row = newestScan();
  if (!/^ok: 1 active non-workflow runs, oldest silent \d+ min; 0 stalled, 0 orphaned \(limit 30 min\)$/.test(row.threads)) fail(`threads info: ${row.threads}`);
  for (const [name] of K8S_STEWARDS_UNDER_TEST) if (!row.stewards.includes(`${name}=1/1 ok`)) fail(`stewards info lacks ${name}: ${row.stewards}`);
  same([row.stalledThreads, row.orphanSubagents, row.stewardFaults, row.outcome], [0, 0, 0, 'quiet'], 'healthy scan counts');
  const kube = calls(k8sCalls);
  same(kube.map((l) => l.split(' ')[0]).sort(), ['budget-steward', 'homelab-steward', 'media-steward', 'spotify-steward'], 'kubectl was asked about the four namespaces');
  for (const l of kube) { const [, mode, file, secret] = l.split(' '); same([mode, secret], ['600', '1'], `the kubeconfig is 0600 and holds the secret while kubectl reads it (${l})`); if (fs.existsSync(file) || fs.existsSync(path.dirname(file))) fail(`the kubeconfig was left behind: ${file}`); }
  same(calls(opCalls), ['read op://developer/homelab-bot/kubeconfig', 'read op://developer/homelab-bot/kubeconfig'].slice(0, 1), 'op was asked for the view-only kubeconfig once');
  for (const f of [wfLog, alertedFile]) if (fs.existsSync(f) && fs.readFileSync(f, 'utf8').includes(KUBECONFIG_SENTINEL)) fail(`the kubeconfig reached ${f}`);
}

// 12b. A stalled thread: alerted once, remembered, cleared when its run ends, alerted again on the next stall. The triage input carries the count and not the readiness lines.
fresh12();
{
  const rows = healthyDbRows();
  rows.threads.push({ id: 'chat-stuck', title: 'Stuck thread', ago: 45 });
  rows.runs.push({ id: 'r-stuck', thread: 'chat-stuck', status: 'waiting' });
  makeT3Db(t3DbFile, rows);
  oneAlert('a stalled thread', await runAsync(WD, {}), 'stalled thread chat-stuck "Stuck thread": run waiting with no update for 4');
  const sent = JSON.parse(fs.readFileSync(triageInput, 'utf8'));
  same([sent.stalledThreads, sent.orphanSubagents, sent.stewardFaults], [1, 0, 0], 'the thread count reaches triage');
  if ('threadsInfo' in sent || 'stewardsInfo' in sent || JSON.stringify(sent).includes('homelab-steward=')) fail(`triage got the readiness bulk: ${JSON.stringify(sent)}`);
  same(Object.keys(alertedNow().threads), ['chat-stuck|r-stuck'], 'the stalled thread is remembered');
  await stillQuiet('the same stalled thread does not alert twice');
  same(newestScan().stalledThreads, 0, 'the repeat scan counts no new fault');
  if (!/1 stalled, 0 orphaned/.test(newestScan().threads)) fail(`the repeat scan still reports the stall: ${newestScan().threads}`);
  rows.runs.find((r) => r.id === 'r-stuck').done = true;
  makeT3Db(t3DbFile, rows);
  await stillQuiet('a stalled thread whose run ended');
  same(alertedNow().threads, {}, 'the cleared stall is forgotten');
  rows.runs.push({ id: 'r-stuck-2', thread: 'chat-stuck' });
  makeT3Db(t3DbFile, rows);
  oneAlert('the thread stalls again', await runAsync(WD, {}));
}
// what explains a wait is not a stall; what does not is
{
  const stuck = (extra = {}) => { const rows = healthyDbRows(); rows.threads.push({ id: 'chat-stuck', ago: 45 }); rows.runs.push({ id: 'r-stuck', thread: 'chat-stuck' }); for (const [k, v] of Object.entries(extra)) rows[k] = [...(rows[k] || []), ...v]; return rows; };
  const verdict = async (what, rows, flagged) => {
    fresh12();
    makeT3Db(t3DbFile, rows);
    if (flagged) oneAlert(what, await runAsync(WD, {})); else await stillQuiet(what);
  };
  await verdict('a quiet thread inside the limit', (() => { const r = stuck(); r.threads.find((t) => t.id === 'chat-stuck').ago = 10; return r; })(), false);
  await verdict('a thread with an open ask', stuck({ requests: [{ thread: 'chat-stuck', status: 'pending' }] }), false);
  await verdict('a thread whose ask was answered', stuck({ requests: [{ thread: 'chat-stuck', status: 'resolved' }] }), true);
  await verdict('a thread waiting on a live child', stuck({ threads: [{ id: 'child-live', ago: 1 }], runs: [{ id: 'r-child', thread: 'child-live' }], subagents: [{ id: 'sa-1', thread: 'chat-stuck', child: 'child-live', status: 'running', ago: 40 }] }), false);
  await verdict('a thread whose running child run is over', stuck({ threads: [{ id: 'child-dead', ago: 60 }], runs: [{ id: 'r-child', thread: 'child-dead', status: 'completed', done: true }], subagents: [{ id: 'sa-1', thread: 'chat-stuck', child: 'child-dead', status: 'running', ago: 40 }] }), true);
  await verdict('a running subagent with no child thread, touched a minute ago', stuck({ subagents: [{ id: 'sa-1', thread: 'chat-stuck', child: null, status: 'running', ago: 1 }] }), false);
  await verdict('a running subagent with no child thread, silent for 40 minutes', stuck({ subagents: [{ id: 'sa-1', thread: 'chat-stuck', child: null, status: 'running', ago: 40 }] }), true);
  await verdict('a thread blocked on an open link request (a live thread wait)', stuck({ items: [{ thread: 'chat-stuck', type: 'link_request', status: 'waiting', ago: 40 }] }), false);
  await verdict('a thread whose link request was answered', stuck({ items: [{ thread: 'chat-stuck', type: 'link_request', status: 'completed', ago: 40 }] }), true);
  await verdict('a thread with a tool call T3 touched a minute ago', stuck({ items: [{ thread: 'chat-stuck', type: 'dynamic_tool', status: 'running', ago: 1 }] }), false);
  await verdict('a thread with a command T3 touched a minute ago', stuck({ items: [{ thread: 'chat-stuck', type: 'command_execution', status: 'running', ago: 1 }] }), false);
  await verdict('a thread whose tool call has been silent for 40 minutes', stuck({ items: [{ thread: 'chat-stuck', type: 'dynamic_tool', status: 'running', ago: 40 }] }), true);
  await verdict('a thread whose recent tool call is done', stuck({ items: [{ thread: 'chat-stuck', type: 'dynamic_tool', status: 'completed', ago: 1 }] }), true);
  await verdict('an archived thread', (() => { const r = stuck(); r.threads.find((t) => t.id === 'chat-stuck').archived = true; return r; })(), false);
  await verdict('a deleted thread', (() => { const r = stuck(); r.threads.find((t) => t.id === 'chat-stuck').deleted = true; return r; })(), false);
  await verdict('a workflow thread silent for days is never judged', (() => { const r = healthyDbRows(); r.threads.find((t) => t.id === 'workflow:old').ago = 5 * 24 * 60; return r; })(), false);
  await verdict('a thread whose run is queued', (() => { const r = stuck(); r.runs.find((x) => x.id === 'r-stuck').status = 'queued'; return r; })(), true);
  await verdict('a thread whose run is final', (() => { const r = stuck(); r.runs.find((x) => x.id === 'r-stuck').status = 'failed'; r.runs.find((x) => x.id === 'r-stuck').done = true; return r; })(), false);
  // the limit is changed by the env, or by the file, and a thread 10 minutes quiet then counts
  fresh12();
  const tenMinutes = stuck(); tenMinutes.threads.find((t) => t.id === 'chat-stuck').ago = 10; makeT3Db(t3DbFile, tenMinutes);
  process.env.WATCHDOG_STALL_MINUTES = '5';
  oneAlert('the limit lowered by the env', await runAsync(WD, {}));
  fresh12(); makeT3Db(t3DbFile, tenMinutes);
  fs.writeFileSync(envFile, '# the limit\nWATCHDOG_STALL_MINUTES=5\n');
  oneAlert('the limit lowered by watchdog.env', await runAsync(WD, {}));
  if (!/limit 5 min/.test(newestScan().threads)) fail(`the row does not show the limit: ${newestScan().threads}`);
}

// 12c. An orphaned subagent: still "running", quiet, and its parent has no open run. Idle debris and a parent that is still running are not.
fresh12();
{
  const rows = healthyDbRows();
  rows.threads.push({ id: 'chat-parent', ago: 90 });
  rows.runs.push({ id: 'r-parent', thread: 'chat-parent', status: 'completed', done: true });
  rows.subagents.push({ id: 'sa-orphan', thread: 'chat-parent', child: 'gone', origin: 'provider_native', status: 'running', ago: 45 });
  rows.subagents.push({ id: 'sa-recent', thread: 'chat-parent', child: 'gone2', status: 'running', ago: 5 });
  rows.subagents.push({ id: 'sa-live-parent', thread: 'chat-live', child: 'x', status: 'running', ago: 45 });
  rows.subagents.push({ id: 'sa-workflow', thread: 'workflow:done', child: 'gone3', status: 'running', ago: 45 });
  makeT3Db(t3DbFile, rows);
  oneAlert('an orphaned subagent', await runAsync(WD, {}), 'orphaned subagent sa-orphan (provider_native) still running 4');
  same([newestScan().orphanSubagents, newestScan().stalledThreads], [1, 0], 'only the orphan counts (the idle one, the recent one, the one with a running parent and the one under a workflow thread do not)');
  same(Object.keys(alertedNow().orphans), ['sa-orphan'], 'the orphan is remembered');
  await stillQuiet('the same orphan does not alert twice');
  rows.subagents.find((a) => a.id === 'sa-orphan').status = 'completed';
  makeT3Db(t3DbFile, rows);
  await stillQuiet('an orphan that finished');
  same(alertedNow().orphans, {}, 'the cleared orphan is forgotten');
}

// 12d. State that cannot be read is one alert, not a quiet skip, and it clears after a good read.
fresh12();
{
  process.env.WATCHDOG_T3_DB = path.join(tmpRoot, 'no-such.sqlite');
  oneAlert('a missing database', await runAsync(WD, {}), 'T3 thread check cannot read its state: no database at');
  same(Object.keys(alertedNow().threads), ['unavailable'], 'the unreadable state is remembered');
  await stillQuiet('the same missing database does not alert twice');
  if (!newestScan().threads.startsWith('unavailable')) fail(`the repeat scan hides it: ${newestScan().threads}`);
  process.env.WATCHDOG_T3_DB = t3DbFile;
  await stillQuiet('the database came back');
  same(alertedNow().threads, {}, 'a good read re-arms the unavailable alert');
  process.env.WATCHDOG_T3_DB = path.join(tmpRoot, 'no-such.sqlite');
  oneAlert('the database goes away again', await runAsync(WD, {}));
  process.env.WATCHDOG_T3_DB = t3DbFile;
  process.env.WATCHDOG_SQLITE_BIN = '/nonexistent/sqlite3';
  fs.rmSync(alertedFile, { force: true });
  oneAlert('a missing sqlite3', await runAsync(WD, {}), 'no sqlite3');
  process.env.WATCHDOG_SQLITE_BIN = 'sqlite3';
  fs.writeFileSync(t3DbFile, 'this is not a database');
  fs.rmSync(alertedFile, { force: true });
  oneAlert('a database sqlite3 cannot read', await runAsync(WD, {}), 'sqlite3 exited');
}

// 12e. The way back: STEWARD_WATCHDOG_THREADS=0 and STEWARD_WATCHDOG_K8S=0, from the process env or from watchdog.env, read at every scan.
fresh12();
{
  const rows = healthyDbRows();
  rows.threads.push({ id: 'chat-stuck', ago: 45 }); rows.runs.push({ id: 'r-stuck', thread: 'chat-stuck' });
  makeT3Db(t3DbFile, rows);
  setK8s(1, { ready: 0, desired: 1 });
  process.env.STEWARD_WATCHDOG_THREADS = '0';
  process.env.STEWARD_WATCHDOG_K8S = '0';
  await stillQuiet('both checks off by the env');
  same([newestScan().threads, newestScan().stewards], ['off', 'off'], 'the row says both are off');
  same(calls(opCalls), [], 'a check that is off does not call op');
  delete process.env.STEWARD_WATCHDOG_THREADS; delete process.env.STEWARD_WATCHDOG_K8S;
  fs.writeFileSync(envFile, 'STEWARD_WATCHDOG_THREADS=0\nexport STEWARD_WATCHDOG_K8S="0"  # off for now\n');
  await stillQuiet('both checks off by the file');
  same([newestScan().threads, newestScan().stewards], ['off', 'off'], 'the row says the file switched both off');
  fs.writeFileSync(envFile, 'STEWARD_WATCHDOG_THREADS=0\n');
  const onlyK8s = await runAsync(WD, {});
  oneAlert('only the thread check off by the file: the steward check runs', onlyK8s, 'homelab-steward');
  same(newestScan().threads, 'off', 'the thread check stays off');
  fs.writeFileSync(envFile, 'STEWARD_WATCHDOG_K8S=1\nSTEWARD_WATCHDOG_THREADS=yes\n');
  oneAlert('a value other than 0 leaves the checks on', await runAsync(WD, {}), 'stalled thread chat-stuck');
  fs.rmSync(envFile, { force: true });
  // either source at 0 is enough: the env says 0 while the file says 1
  fs.writeFileSync(envFile, 'STEWARD_WATCHDOG_THREADS=1\n');
  process.env.STEWARD_WATCHDOG_THREADS = '0';
  await stillQuiet('the env at 0 wins over a file at 1');
  same(newestScan().threads, 'off', 'the env at 0 switched the thread check off');
}

// 12f. The four stewards: each fault is one alert, remembered, and cleared (so it can alert again) when it goes.
const k8sFault = async (what, i, opts, expectDetail, n = 1) => {
  fresh12();
  setK8s(i, opts);
  alerted12(what, await runAsync(WD, {}));
  if (!newestScan().detail.includes(expectDetail)) fail(`${what}: the scan detail lacks ${JSON.stringify(expectDetail)}: ${newestScan().detail}`);
  same(newestScan().stewardFaults, n, `${what}: steward faults`);
  const keys = Object.keys(alertedNow().stewards);
  same(keys.length, n, `${what}: keys remembered ${JSON.stringify(keys)}`);
  await stillQuiet(`${what}: the same fault does not alert twice`);
};
{
  await k8sFault('media-steward with no ready replica', 0, { ready: 0 }, 'media-steward: 0 of 1 replicas ready');
  await k8sFault('homelab-steward below its replicas', 1, { desired: 2, ready: 1 }, 'homelab-steward: 1 of 2 replicas ready');
  await k8sFault('budget-steward with a pod that is not ready', 2, { podReady: false, ready: 1 }, 'budget-steward: budget-steward-0 is Running, not Ready');
  await k8sFault('spotify-steward with a pending pod', 3, { phase: 'Pending', podReady: false, ready: 0 }, 'spotify-steward: agent-pod-0 is Pending', 2);
  await k8sFault('a restart storm', 1, { restarts: 4, lastTerminatedMinAgo: 6 }, 'homelab-steward: restart storm');
  await k8sFault('a crash loop', 2, { restarts: 1, waiting: 'CrashLoopBackOff' }, 'budget-steward: restart storm');
  await k8sFault('a workload that is gone', 3, { noWorkload: true }, 'spotify-steward: deployment agent-pod is not in namespace spotify-steward');
  fresh12();
  // old restarts are not a storm; a pod that has been up for a minute is a rollout, not a fault
  setK8s(0, { restarts: 9, lastTerminatedMinAgo: 3 * 60 });
  setK8s(1, { ready: 0, podReady: false, ageMin: 1 });
  setK8s(2, { restarts: 2, lastTerminatedMinAgo: 2 });
  await stillQuiet('old restarts, a rollout in progress and two restarts are all healthy');
  if (!newestScan().stewards.includes('homelab-steward=0/1 rolling-out')) fail(`the rollout is not shown: ${newestScan().stewards}`);
  // a fault clears and alerts again; a fault in two stewards is two alerts
  fresh12();
  setK8s(0, { ready: 0, podReady: false }); setK8s(3, { desired: 2, ready: 1 });
  alerted12('two stewards fault', await runAsync(WD, {}));
  same(newestScan().stewardFaults, 3, 'media-steward zero-ready and its pod, and spotify-steward short: three faults');
  healthyK8s();
  await stillQuiet('the stewards recover');
  same(alertedNow().stewards, {}, 'recovered stewards are forgotten');
  setK8s(0, { ready: 0, podReady: false });
  alerted12('a recovered steward faults again', await runAsync(WD, {}));
}

// 12g. A cluster that cannot be read is one alert; a host without kubectl or op is skipped quietly; nothing of the kubeconfig is logged.
fresh12();
{
  failK8s(2);
  oneAlert('kubectl cannot reach one namespace', await runAsync(WD, {}), 'cannot read the Kubernetes stewards: kubectl failed for budget-steward');
  if (!newestScan().stewards.includes('budget-steward=unknown') || !newestScan().stewards.includes('media-steward=1/1 ok')) fail(`readiness of all four is not in the row: ${newestScan().stewards}`);
  same(Object.keys(alertedNow().stewards), ['cluster'], 'the unreadable cluster is remembered');
  await stillQuiet('the same unreadable cluster does not alert twice');
  setK8s(2);
  await stillQuiet('the cluster came back');
  same(alertedNow().stewards, {}, 'a good read clears the cluster alert');
  fs.writeFileSync(opMode, 'fail');
  oneAlert('op cannot fetch the kubeconfig', await runAsync(WD, {}), 'op read exited 1');
  if (!newestScan().stewards.includes('homelab-steward=unknown')) fail(`all four are not in the row: ${newestScan().stewards}`);
  for (const f of [wfLog, alertedFile, triageInput]) if (fs.existsSync(f) && fs.readFileSync(f, 'utf8').includes(KUBECONFIG_SENTINEL)) fail(`op's output reached ${f}`);
  fs.writeFileSync(opMode, 'ok');
  await stillQuiet('op works again');
  // absent: quiet
  fs.writeFileSync(opMode, 'shim');
  fs.rmSync(alertedFile, { force: true });
  await stillQuiet('the op shim that exits 127');
  same(newestScan().stewards, 'skipped: no op on this host', 'the shim is a quiet skip');
  fs.writeFileSync(opMode, 'ok');
  const goodOp = process.env.WATCHDOG_OP_BIN;
  process.env.WATCHDOG_OP_BIN = '/nonexistent/op';
  await stillQuiet('no op');
  same(newestScan().stewards, 'skipped: no op on this host', 'no op is a quiet skip');
  process.env.WATCHDOG_OP_BIN = goodOp;
  const goodKubectl = process.env.WATCHDOG_KUBECTL_BIN;
  process.env.WATCHDOG_KUBECTL_BIN = '/nonexistent/kubectl';
  await stillQuiet('no kubectl');
  same(newestScan().stewards, 'skipped: no kubectl on this host', 'no kubectl is a quiet skip');
  process.env.WATCHDOG_KUBECTL_BIN = goodKubectl;
  same(calls(opCalls).length >= 2, true, 'op was called in the healthy scans');
}

// 12h. A manual proof run: the thread check only, against a scratch database and its own dedupe file under the temp folder; the real alerted file and triage stay untouched.
fresh12();
{
  const proofDb = path.join(tmpRoot, 'proof.sqlite');
  const proofAlerted = path.join(tmpRoot, 'proof-alerted.json');
  fs.rmSync(proofAlerted, { force: true });
  const rows = healthyDbRows();
  rows.threads.push({ id: 'chat-stuck', title: 'Proof stall', ago: 45 }); rows.runs.push({ id: 'r-stuck', thread: 'chat-stuck' });
  rows.threads.push({ id: 'chat-parent', ago: 90 }); rows.runs.push({ id: 'r-parent', thread: 'chat-parent', status: 'completed', done: true });
  rows.subagents.push({ id: 'sa-orphan', thread: 'chat-parent', status: 'running', ago: 45 });
  makeT3Db(proofDb, rows);
  const before = fs.existsSync(alertedFile);
  const first = await runAsync(WD, { proof: { t3Db: proofDb, alertedPath: proofAlerted } });
  same([first.result.outcome, first.result.candidateCount, first.result.triage], ['proof', 2, 'skipped'], 'a proof run finds the stall and the orphan');
  same(calls(triageCalls), [], 'a proof run never calls triage');
  same(asks.map((a) => a.name), [], 'a proof run asks nothing');
  same(fs.existsSync(alertedFile), before, 'a proof run leaves the real alerted file alone');
  same(Object.keys(JSON.parse(fs.readFileSync(proofAlerted, 'utf8')).threads), ['chat-stuck|r-stuck'], 'the proof dedupe file holds the stall');
  const proofRow = logRows().filter((r) => r.action === 'watchdog-scan-proof').pop();
  same([proofRow.stalledThreads, proofRow.orphanSubagents], [1, 1], 'the proof row counts both');
  const second = await runAsync(WD, { proof: { t3Db: proofDb, alertedPath: proofAlerted } });
  same([second.result.outcome, second.result.candidateCount], ['proof', 0], 'the proof dedupe: the same faults do not count twice');
  const refused = await runAsync(WD, { proof: { t3Db: proofDb, alertedPath: '/var/tmp-not-here/proof.json' } });
  same(refused.result.candidateCount, 0, 'a proof path outside the temp folder is refused');
  if (!logRows().filter((r) => r.action === 'watchdog-scan-proof').pop().threads.startsWith('refused')) fail('the refusal is not in the row');
  same(fs.existsSync('/var/tmp-not-here'), false, 'nothing was written outside the temp folder');
}

// 12i. Churn: the same vouch target keeps ending without converging. Model-free, read from workflows.jsonl only. Test 1 is first, so a missing check fails here.
// A timeline is a string of tokens, one row each, oldest first, `step` ms apart, the first `startAgo` ms ago: s start, r not-passed round, p passing round, M max-rounds end, P passed end.
const vouchRow = (run, ago, stage, outcome, extra = {}) => ({ utc: iso(ago), workflow: 'vouch', run, stage, outcome, ...extra });
const startRow = (run, file, ago) => vouchRow(run, ago, 'start', 'recorded', { file });
const roundRow = (run, ago, outcome) => vouchRow(run, ago, 'round', outcome);
const endRow = (run, file, ago, outcome, passed) => vouchRow(run, ago, 'end', outcome, { passed, file });
const timeline = (run, file, tokens, startAgo, step = 10 * 60_000) => [...tokens].map((t, i) => {
  const ago = startAgo - i * step;
  if (t === 's') return startRow(run, file, ago);
  if (t === 'r') return roundRow(run, ago, 'not-passed');
  if (t === 'p') return roundRow(run, ago, 'pass');
  if (t === 'M') return endRow(run, file, ago, 'max-rounds', false);
  if (t === 'P') return endRow(run, file, ago, 'passed', true);
  throw new Error(`bad token ${t}`);
});
const churnLog = (...parts) => writeJsonl(wfLog, parts.flat().sort((a, b) => Date.parse(a.utc) - Date.parse(b.utc)));
const T1 = 's' + 'rrrrrrMs' + 'rrrrrrMs' + 'rrrrrMs'; // 3 max-rounds ends, each followed by a start, 17 not-passed rounds
const churnKeys = () => Object.keys(alertedNow().churn ?? {}).sort();
const ownerFixture = (shift = 0) => churnLog(
  timeline('t1', 'f1.md', T1, 5 * HOUR + shift),
  timeline('t2', 'f2.md', 'srrMs', 2 * HOUR + shift, 5 * 60_000), // 1 max-rounds end, a later start, 2 rounds
  timeline('t3', 'f3.md', 'srrrrrr', 2 * HOUR + shift), // 6 not-passed rounds, no max-rounds
  timeline('t4', 'f4.md', 'srrrrrM', 2 * HOUR + shift), // 1 max-rounds end, no later start, 5 rounds
  timeline('t5', 'f5.md', 'srrrrr', 2 * HOUR + shift), // 5 rounds only
  timeline('t6', 'f6.md', 'srrrrrrMsP', 3 * HOUR + shift), // 6 rounds and a max-rounds end then a start, but it ended passed
  timeline('t7', 'f7.md', T1, 12 * HOUR + shift), // t1's rows, every one older than 6 hours
);
fresh12();
{
  ownerFixture();
  const r = await runAsync(WD, {});
  alerted12('the owner churn fixture', r);
  same([newestScan().churnAlerts, newestScan().churnTargets, r.result.candidateCount], [3, 3, 3], 'churn: three targets churn (alerts, standing, candidates)');
  same(churnKeys(), ['vouch|t1|f1.md', 'vouch|t2|f2.md', 'vouch|t3|f3.md'], 'churn: exactly t1, t2 and t3 are remembered');
  same(calls(triageCalls), ['triage'], 'churn: triage is called once');
  const details = JSON.parse(fs.readFileSync(triageInput, 'utf8')).details.filter((d) => d.startsWith('churn:'));
  same(details.length, 3, 'churn: one detail per target');
  const of = (run) => details.find((d) => d.includes(` ${run} (`)) ?? fail(`churn: no detail for ${run}: ${JSON.stringify(details)}`);
  for (const [run, file, m, f, n] of [['t1', 'f1.md', 3, 3, 17], ['t2', 'f2.md', 1, 1, 2], ['t3', 'f3.md', 0, 0, 6]]) {
    const d = of(run);
    if (!d.includes(`vouch ${run} (${file}): ${m} max-rounds ends (${f} followed by a relaunch), ${n} not-passed rounds, churning for `) || !/churning for \d+\.\d h$/.test(d)) fail(`churn: the detail for ${run} is wrong: ${d}`);
  }
  for (const run of ['t4', 't5', 't6', 't7']) if (details.some((d) => d.includes(` ${run} (`))) fail(`churn: ${run} must not alert: ${JSON.stringify(details)}`);
}

// 2. The triage input carries the new count and not the standing count or the info line.
{
  const sent = JSON.parse(fs.readFileSync(triageInput, 'utf8'));
  same(sent.churnAlerts, 3, 'churn: the new count reaches triage');
  if ('churnTargets' in sent || 'churnInfo' in sent) fail(`churn: triage got the scan-row fields: ${JSON.stringify(Object.keys(sent))}`);
  if (!newestScan().churn.startsWith('3 churning (3 new): ')) fail(`churn: the scan row info: ${newestScan().churn}`);
}
// 3. A second tick adds no alert; a passed end clears one target; new churn rows alert it again, once.
{
  await stillQuiet('churn: the same targets on the next tick');
  same([newestScan().churnAlerts, newestScan().churnTargets], [0, 3], 'churn: standing, not new');
  same(calls(triageCalls), ['triage'], 'churn: the second tick made no model call');
  fs.appendFileSync(wfLog, JSON.stringify(endRow('t1', 'f1.md', 60_000, 'passed', true)) + '\n');
  await stillQuiet('churn: t1 converged');
  same([newestScan().churnTargets, churnKeys()], [2, ['vouch|t2|f2.md', 'vouch|t3|f3.md']], 'churn: a passed end clears t1');
  fs.appendFileSync(wfLog, [...Array(6)].map((_, i) => JSON.stringify(roundRow('t1', 50_000 - i * 1000, 'not-passed'))).join('\n') + '\n');
  const again = await runAsync(WD, {});
  same([again.result.candidateCount, newestScan().churnAlerts, newestScan().churnTargets, churnKeys().includes('vouch|t1|f1.md')], [1, 1, 3, true], 'churn: t1 churns again after its passed end, one alert');
  await stillQuiet('churn: and only once');
}
// 4. The rows age out of the window: the key clears and the row says ok.
{
  ownerFixture(7 * HOUR);
  await stillQuiet('churn: every row older than the window');
  same([newestScan().churn, newestScan().churnTargets, alertedNow().churn], ['ok', 0, {}], 'churn: aged-out rows clear the keys');
}
// 5. A target that is mid-run under both limits is healthy: no alert and no model call.
fresh12();
{
  churnLog(timeline('t4', 'f4.md', 'srrrrrM', 2 * HOUR), timeline('t5', 'f5.md', 'srrrrr', 2 * HOUR));
  await stillQuiet('churn: t4 and t5 alone');
  same([newestScan().churn, newestScan().churnTargets], ['ok', 0], 'churn: t4 and t5 are not churn');
  same(calls(triageCalls), [], 'churn: no model call');
}
// 6. Robustness.
fresh12();
{
  // a. a damaged line, a row with no usable time, and a non-object are skipped
  fs.mkdirSync(opsDir, { recursive: true });
  fs.writeFileSync(wfLog, ['{not json', JSON.stringify({ workflow: 'vouch', run: 't3', stage: 'round', outcome: 'not-passed', utc: 'yesterday' }), 'null', ...timeline('t3', 'f3.md', 'srrrrrr', 2 * HOUR).map((r) => JSON.stringify(r)), '{"cut'].join('\n') + '\n');
  // (the scan is called directly: the test's own log reader cannot parse a damaged log)
  const damaged = await stewardsMod.scanCandidates(Date.now());
  same([damaged.churnAlerts, damaged.crashedRuns], [1, 0], 'churn: a log with damaged lines');
  if (!damaged.details.some((d) => d.startsWith('churn: vouch t3 (f3.md): 0 max-rounds ends (0 followed by a relaunch), 6 not-passed rounds'))) fail(`churn: the damaged-log detail: ${JSON.stringify(damaged.details)}`);
  same(churnKeys(), ['vouch|t3|f3.md'], 'churn: the damaged lines are skipped');
  // b. a missing log is no fault, and it clears what was remembered
  fresh12();
  fs.writeFileSync(alertedFile, JSON.stringify({ churn: { 'vouch|gone|x.md': 'old' } }));
  await stillQuiet('churn: a missing log');
  same([newestScan().churn, newestScan().crashedRuns, newestScan().churnTargets, alertedNow().churn], ['ok', 0, 0, {}], 'churn: a missing log is not a fault and clears the keys');
  // c. an unreadable log (a directory): one crash detail, the check reads `unavailable`, nothing remembered is forgotten. The scan is called directly, because the workflow's own log write would fail on a directory.
  fresh12();
  fs.writeFileSync(alertedFile, JSON.stringify({ churn: { 'vouch|kept|x.md': 'old' } }));
  fs.rmSync(wfLog, { force: true });
  fs.mkdirSync(wfLog);
  const unreadable = await stewardsMod.scanCandidates(Date.now());
  same(unreadable.churnInfo, 'unavailable', 'churn: an unreadable log');
  same(unreadable.details.filter((d) => d.startsWith('cannot read workflows.jsonl')).length, 1, 'churn: one crash detail for the unreadable log');
  same(Object.keys(alertedNow().churn), ['vouch|kept|x.md'], 'churn: a failed read forgets nothing');
  // d. with the check off, the same directory reads `off`
  process.env.STEWARD_WATCHDOG_CHURN = '0';
  same((await stewardsMod.scanCandidates(Date.now())).churnInfo, 'off', 'churn: off wins over an unreadable log');
  delete process.env.STEWARD_WATCHDOG_CHURN;
  fs.rmSync(wfLog, { recursive: true, force: true });
}
// 7. Churn is never swallowed by the info guard: with an info verdict that suggests ack, the card is still asked.
fresh12();
{
  setSeverity('info');
  ownerFixture();
  const r = await runAsync(WD, {});
  if (r.result.outcome === 'info-logged' || !String(r.result.outcome).startsWith('alerted:')) fail(`churn: an info verdict swallowed the churn alert: ${JSON.stringify(r.result)}`);
  same(asks.map((a) => a.name), ['watchdog-alert'], 'churn: the card is asked');
}
// 8. The way back and the limits, read at every tick from the env and from watchdog.env.
fresh12();
{
  ownerFixture();
  alerted12('churn: before the switch', await runAsync(WD, {}));
  process.env.STEWARD_WATCHDOG_CHURN = '0';
  await stillQuiet('churn: off by the env');
  same([newestScan().churn, churnKeys().length], ['off', 3], 'churn: off by the env leaves the remembered keys');
  delete process.env.STEWARD_WATCHDOG_CHURN;
  fs.writeFileSync(envFile, '# off for now\nSTEWARD_WATCHDOG_CHURN=0\n');
  await stillQuiet('churn: off by the file');
  same([newestScan().churn, churnKeys().length], ['off', 3], 'churn: off by the file leaves the remembered keys');
  fs.writeFileSync(envFile, 'STEWARD_WATCHDOG_CHURN=1\n');
  await stillQuiet('churn: a value other than 0 leaves it on');
  if (!newestScan().churn.startsWith('3 churning (0 new)')) fail(`churn: a value other than 0 turned it off: ${newestScan().churn}`);
}
{
  const limit = async (what, rows, setting, expectChurn) => {
    fresh12();
    rows();
    for (const [k, v, how] of setting) { if (how === 'file') fs.appendFileSync(envFile, `${k}=${v}\n`); else process.env[k] = v; }
    if (expectChurn) oneAlert(what, await runAsync(WD, {})); else { await stillQuiet(what); same(newestScan().churn, 'ok', `${what}: row`); }
  };
  const three = () => churnLog(timeline('t8', 'f8.md', 'srrr', HOUR));
  await limit('churn: 3 rounds under the default limit', three, [], false);
  await limit('churn: the round limit lowered by the env', three, [['WATCHDOG_CHURN_NOT_PASSED', '3', 'env']], true);
  await limit('churn: the round limit lowered by the file', three, [['WATCHDOG_CHURN_NOT_PASSED', '3', 'file']], true);
  const relaunch = () => churnLog(timeline('t2', 'f2.md', 'srrMs', 2 * HOUR, 5 * 60_000));
  await limit('churn: one relaunch under the default limit', relaunch, [], true);
  await limit('churn: the relaunch limit raised to 2', relaunch, [['WATCHDOG_CHURN_MAX_ROUNDS', '2', 'env']], false);
  const old = () => churnLog(timeline('t3', 'f3.md', 'srrrrrr', 3 * HOUR));
  await limit('churn: rows inside the default 6 hours', old, [], true);
  await limit('churn: the window cut to 1 hour', old, [['WATCHDOG_CHURN_WINDOW_HOURS', '1', 'env']], false);
  const five = () => churnLog(timeline('t5', 'f5.md', 'srrrrr', 2 * HOUR));
  for (const bad of ['abc', '0', '', '-3', '2.5']) await limit(`churn: a bad round limit (${JSON.stringify(bad)}) falls back to the default`, five, [['WATCHDOG_CHURN_NOT_PASSED', bad, 'env']], false);
  await limit('churn: a bad round limit in the file falls back to the default', five, [['WATCHDOG_CHURN_NOT_PASSED', 'abc', 'file']], false);
}
// 10. Proof on the real log (manual: REAL_WORKFLOWS_LOG=<the real workflows.jsonl>). The real file is only read; its rows up to 06:10Z on 2026-12-07 are shifted so that moment is now.
if (process.env.REAL_WORKFLOWS_LOG) {
  fresh12();
  const stop = Date.parse('2026-12-07T06:10:00Z');
  const shift = Date.now() - stop;
  const kept = [];
  for (const line of fs.readFileSync(process.env.REAL_WORKFLOWS_LOG, 'utf8').split('\n')) {
    let row;
    try { row = JSON.parse(line); } catch { continue; }
    const at = Date.parse(String(row?.utc ?? ''));
    if (at <= stop) kept.push({ ...row, utc: new Date(at + shift).toISOString() });
  }
  writeJsonl(wfLog, kept);
  await runAsync(WD, {});
  same(churnKeys(), ['vouch|ci-speed-findings|ci-speed-findings.html', 'vouch|dotfiles-gardening-prs|pr-triage.md', 'vouch|dotfiles-gardening-report|report.md', 'vouch|paused-inventory-triage|triage.html', 'vouch|steward-architecture-design|DESIGN.md', 'vouch|steward-architecture-requirements|REQUIREMENTS.md'], 'real log: the six targets that churn at 06:10Z');
}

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

SHARTIFACTS = r"""
runScenario(async () => {
""" + CHANGE_COMMON + r"""
const callsFile = path.join(tmpRoot, 'shartifact-calls.log');
const calls = () => (fs.existsSync(callsFile) ? fs.readFileSync(callsFile, 'utf8').trim().split('\n').filter(Boolean) : []);
const URL_OK = 'https://shartifacts.example.com/view/abc123';
const pubBin = (name, body) => fakeBin(name, `echo "$*" >> '${callsFile}'\n${body}`);
const okBin = () => pubBin('sp-ok', `echo abc123\necho "${URL_OK}"`);
const artRow = (name) => logRows().find((x) => x.run === name && x.stage === 'plan-artifact');
const rowOf = (name, stage) => logRows().find((x) => x.run === name && x.stage === stage);
const INTENT_TEXT = 'SHARTIFACTS-INTENT-SENTINEL';
const sharedRun = async (extra = {}) => { reset(); fs.rmSync(callsFile, { force: true }); fs.writeFileSync(csCallsFile, ''); fs.writeFileSync(csWatchDirsFile, ''); const p = changePayload(repo, { ownerIntent: INTENT_TEXT, bar: 'shared', ...extra }); const r = await done(p); return { p, r }; };

// success: the review is published as a DRAFT, watched, linked in both prompts, checked in comment-sync-final, and its id is in the log row and the change record
process.env.CHANGE_SHARTIFACT_BIN = okBin();
let { p, r } = await sharedRun();
same(r.result.outcome, 'completed', 'a run with a published intent review');
same(calls(), [`--title Intent review: ${p.name} --draft ${artifactOf(p.name)}`], 'shartifact-publish arguments: a draft, never --sign-off');
same(csCalls(), ['watch --shartifact abc123', 'check --shartifact abc123'], 'the review is watched and checked before the record (no start check: it did not exist yet)');
same(csWatchDirs(), [fs.realpathSync(repo)], 'the watch is registered from the repo, not from the daemon\'s own folder (comment-sync keys it by the working folder)');
if (!fs.readFileSync(artifactOf(p.name), 'utf8').includes('# Intent review')) fail('the local artifact is still written');
let row = artRow(p.name);
if (row.url !== URL_OK || row.publish !== 'published' || row.shartifact !== 'abc123' || row.watch !== 'watching' || row.path !== artifactOf(p.name) || typeof row.duration_ms !== 'number') fail(`the log row: ${JSON.stringify(row)}`);
same(asks.map((a) => a.name), ['approve-plan'], 'the approval question');
if (!asks[0].opts.title.includes(URL_OK) || !asks[0].opts.title.includes(artifactOf(p.name))) fail(`the approval names the artifact and the local copy: ${asks[0].opts.title}`);
same(asks[0].opts.links, [{ label: 'Intent review', url: URL_OK }], 'the approval links the artifact');
same([recordOf(r.result).intentShartifactId, recordOf(r.result).closeoutShartifactId], ['abc123', ''], 'the change record holds the intent id and no closeout id');
// an unread comment on the published review stops the run before the record
reset(); fs.writeFileSync(csCallsFile, '');
scripted({ implement: () => { setCs('unread'); return 'built'; } });
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'comments-unread', 'an owner comment on the published review');
if (fs.existsSync(recordFileFor(p.name))) fail('a record was written with an unread comment on the review');
// a caller commentSync.shartifact and the published id are both checked, the caller's first and never overwritten
({ p, r } = await sharedRun({ commentSync: { shartifact: 'caller9' } }));
same(r.result.outcome, 'completed', 'caller target plus published review');
same(csCalls(), ['check --shartifact caller9', 'watch --shartifact abc123', 'check --shartifact caller9', 'check --shartifact abc123'], 'both ids are checked');
// the blocker question carries the link too
reset(); fs.rmSync(callsFile, { force: true });
scripted({ 'plan-check-neon*': 'VERDICT: FAIL\nstill wrong' });
script.answer = (n) => (n === 'plan-blockers' ? 'stop' : 'approve');
p = changePayload(repo, { ownerIntent: INTENT_TEXT });
r = await done(p);
same(r.result.outcome, 'plan-failed', 'a blocked plan');
if (!asks[0].opts.title.includes(URL_OK)) fail(`the blocker question names the artifact: ${asks[0].opts.title}`);
same(asks[0].opts.links, [{ label: 'Intent review', url: URL_OK }], 'the blocker question links the artifact');

// every failure falls back to the local file path, never fails the run, and is logged `publish: failed:<reason>` (the owner's failed-publish measure counts these)
const fallbacks = {
  'a missing binary': ['/nonexistent/shartifact-publish', 'no-binary'],
  'a non-zero exit': [pubBin('sp-exit3', 'echo boom >&2\nexit 3'), 'exit-3'],
  'an empty answer': [pubBin('sp-empty', 'exit 0'), 'no-id'],
  'an id with a bad character': [pubBin('sp-badid', 'echo "bad id!"\necho "https://x/view/1"'), 'no-id'],
  'a line that is not a URL': [pubBin('sp-text', 'echo abc123\necho "saved, see the app"'), 'bad-url'],
  'a URL that is not http or https': [pubBin('sp-file', 'echo abc123\necho "file:///etc/passwd"'), 'bad-url'],
};
for (const [what, [bin, status]] of Object.entries(fallbacks)) {
  process.env.CHANGE_SHARTIFACT_BIN = bin;
  ({ p, r } = await sharedRun());
  same(r.result.outcome, 'completed', `${what} never fails the run`);
  row = artRow(p.name);
  if (row.outcome !== 'written' || row.publish !== `failed:${status}` || 'url' in row || 'shartifact' in row || row.path !== artifactOf(p.name)) fail(`${what}: log row ${JSON.stringify(row)}`);
  if (!asks[0].opts.title.includes(artifactOf(p.name)) || asks[0].opts.title.includes('http') || 'links' in asks[0].opts) fail(`${what}: the approval falls back to the local path: ${JSON.stringify(asks[0].opts)}`);
  same(csCalls(), [], `${what}: nothing to watch or check`);
}

// a binary that hangs is killed at CHANGE_SHARTIFACT_TIMEOUT_MS
process.env.CHANGE_SHARTIFACT_BIN = pubBin('sp-hang', 'exec sleep 20');
process.env.CHANGE_SHARTIFACT_TIMEOUT_MS = '300';
const t0 = Date.now();
({ p, r } = await sharedRun());
const took = Date.now() - t0;
delete process.env.CHANGE_SHARTIFACT_TIMEOUT_MS;
same(r.result.outcome, 'completed', 'a hung shartifact-publish never fails the run');
if (took > 10000) fail(`the publish was not cut at the timeout: ${took} ms`);
row = artRow(p.name);
if (row.publish !== 'failed:timeout-or-start-failed' || 'url' in row || row.duration_ms < 250) fail(`timeout: log row ${JSON.stringify(row)}`);

// --- Lock 3: closeoutFile ---
const closeout = path.join(tmpRoot, 'closeout.md');
fs.writeFileSync(closeout, '# Closeout\nall done\n');
const closeRun = async (extra = {}, payloadExtra = {}) => { reset(); fs.rmSync(callsFile, { force: true }); fs.writeFileSync(csCallsFile, ''); fs.writeFileSync(csWatchDirsFile, ''); fs.writeFileSync(vouchCallsFile, ''); const p = changePayload(repo, { ownerIntent: INTENT_TEXT, closeoutFile: closeout, ...payloadExtra }); const r = await done(p); return { p, r }; };
const pubSignOff = () => pubBin('sp-so', `case "$*" in *--sign-off*) echo closeout77\necho "https://shartifacts.example.com/view/closeout77";; *) echo review88\necho "https://shartifacts.example.com/view/review88";; esac`);
// a vouched closeout publishes with --sign-off, is watched, checked in comment-sync-final with the intent review, and recorded
process.env.CHANGE_SHARTIFACT_BIN = pubSignOff();
({ p, r } = await closeRun());
same(r.result.outcome, 'completed', 'a vouched closeout');
same(calls(), [`--title Intent review: ${p.name} --draft ${artifactOf(p.name)}`, `--title Closeout: ${p.name} --sign-off ${closeout}`], 'the review is a draft and the closeout a sign-off');
same(csCalls(), ['watch --shartifact review88', 'watch --shartifact closeout77', 'watch --shartifact closeout77', 'check --shartifact review88', 'check --shartifact closeout77'], 'both published ids are watched (the closeout from the repo and from the run\'s worktree) and checked in comment-sync-final');
if (!csWatchDirs().every((d) => d.length > 0 && d !== fs.realpathSync(process.cwd())) || csWatchDirs()[0] !== fs.realpathSync(repo)) fail(`watches are registered from the repo/worktree, never the daemon folder: ${csWatchDirs()}`);
if (!vouchCalls().includes(`verify ${closeout}`)) fail(`the closeout is verified by vouch: ${vouchCalls()}`);
let rec = recordOf(r.result);
same([rec.closeoutFile, rec.closeoutShartifactId, rec.intentShartifactId], [closeout, 'closeout77', 'review88'], 'the change record');
row = rowOf(p.name, 'closeout-publish');
if (row.outcome !== 'published' || row.shartifact !== 'closeout77') fail(`closeout-publish row: ${JSON.stringify(row)}`);
// the order: the vouch recheck of the intent comes first, then the closeout publish, then the final comment gate
const stages = logRows().filter((x) => x.run === p.name).map((x) => x.stage);
if (!(stages.indexOf('closeout-publish') > stages.indexOf('plan-artifact') && stages.indexOf('closeout-publish') < stages.indexOf('change-record'))) fail(`stage order: ${stages}`);
// a closeout that does not pass vouch at sign-off ends the run `vouch-failed`, publishes nothing, writes no record
for (const mode of ['fail', 'lowered', 'answer']) {
  const onlyCloseout = mode;
  process.env.CHANGE_VOUCH_BIN = fakeBin(`vouch-${mode}`, `echo "$*" >> '${vouchCallsFile}'\ncase "$2" in ${closeout}) case "${onlyCloseout}" in fail) echo "vouch: not passed" >&2; exit 1;; lowered) echo "$2: let out at a lowered level read-only (from sign-off) by x: y"; exit 0;; answer) echo "$2: passed at level answer"; exit 0;; esac;; *) echo "$2: passed at level sign-off"; exit 0;; esac`);
  ({ p, r } = await closeRun());
  same(r.result.outcome, 'vouch-failed', `a closeout whose vouch is ${mode}`);
  if (calls().some((c) => c.includes('--sign-off'))) fail(`${mode}: an unvouched closeout reached the publisher`);
  if (fs.existsSync(recordFileFor(p.name))) fail(`${mode}: a record was written`);
  same(rowOf(p.name, 'closeout-review').outcome, 'vouch-failed', `${mode}: logged`);
  same(r.calls.filter((c) => c.name.startsWith('closeout-review')).length, 0, `${mode}: an unvouched closeout is refused before any reviewer is spent`);
}
process.env.CHANGE_VOUCH_BIN = vouchBinFake;
// a failed closeout publish ends the run, with no draft fallback and no record
process.env.CHANGE_SHARTIFACT_BIN = pubBin('sp-so-fail', `case "$*" in *--sign-off*) echo refused >&2; exit 2;; *) echo review88\necho "https://shartifacts.example.com/view/review88";; esac`);
({ p, r } = await closeRun());
same(r.result.outcome, 'shartifact-publish-failed', 'a closeout publish that fails');
if (calls().some((c) => c.includes('--draft') && c.includes('Closeout'))) fail('a failed sign-off publish fell back to a draft');
if (fs.existsSync(recordFileFor(p.name))) fail('a record was written after a failed closeout publish');
same(rowOf(p.name, 'closeout-publish').outcome, 'failed:exit-2', 'logged with the reason');
// a missing publisher binary is the same failure
process.env.CHANGE_SHARTIFACT_BIN = '/nonexistent/shartifact-publish';
({ p, r } = await closeRun());
same(r.result.outcome, 'shartifact-publish-failed', 'a closeout with no publisher binary');
// an unread owner comment on the closeout stops the run before the record
process.env.CHANGE_SHARTIFACT_BIN = pubSignOff();
reset();
fs.rmSync(callsFile, { force: true }); fs.writeFileSync(csCallsFile, '');
process.env.CHANGE_COMMENT_SYNC_BIN = fakeBin('cs-closeout-unread', `echo "$*" >> '${csCallsFile}'\ncase "$*" in "check --shartifact closeout77") echo "comment-sync: 1 unread"; exit 1;; esac\nexit 0`);
p = changePayload(repo, { ownerIntent: INTENT_TEXT, closeoutFile: closeout });
r = await done(p);
process.env.CHANGE_COMMENT_SYNC_BIN = csBin;
same(r.result.outcome, 'comments-unread', 'an owner comment on the closeout');
if (fs.existsSync(recordFileFor(p.name))) fail('a record was written with an unread comment on the closeout');
// `~/` is expanded before vouch sees the path
reset(); fs.writeFileSync(vouchCallsFile, '');
const homeRel = path.join(os.homedir(), `.t3-closeout-test-${process.pid}.md`);
fs.writeFileSync(homeRel, '# Closeout\n');
try {
  p = changePayload(repo, { ownerIntent: INTENT_TEXT, closeoutFile: `~/${path.basename(homeRel)}` });
  r = await done(p);
  same(r.result.outcome, 'completed', 'a ~/ closeout path');
  if (!vouchCalls().includes(`verify ${homeRel}`)) fail(`vouch saw an unexpanded path: ${vouchCalls()}`);
} finally { fs.rmSync(homeRel, { force: true }); }
// a relative closeout path is resolved against the repo, not the daemon's folder
reset(); fs.writeFileSync(vouchCallsFile, '');
fs.writeFileSync(path.join(repo, 'rel-closeout.md'), '# Closeout\n');
p = changePayload(repo, { ownerIntent: INTENT_TEXT, closeoutFile: 'rel-closeout.md' });
r = await done(p);
same(r.result.outcome, 'completed', 'a relative closeout path');
if (!vouchCalls().includes(`verify ${path.join(repo, 'rel-closeout.md')}`)) fail(`vouch saw a path not resolved against the repo: ${vouchCalls()}`);
// the closeout review: every reviewer reads the vouched closeout against the principles, the Owner Intent and the Bar; a fail goes to the owner and never to a builder
process.env.CHANGE_SHARTIFACT_BIN = pubSignOff();
const closeoutReviewRun = async (answer, neonReply) => {
  reset(); fs.rmSync(callsFile, { force: true }); fs.writeFileSync(csCallsFile, '');
  script.reply = (name) => (name === 'closeout-review-neon' ? neonReply : passReply(name));
  script.answer = (n) => (n === 'closeout-review-failed' ? answer : 'approve');
  const q = changePayload(repo, { ownerIntent: INTENT_TEXT, closeoutFile: closeout });
  return { q, res: await done(q) };
};
let cro = await closeoutReviewRun('continue', 'VERDICT: PASS');
same(cro.res.result.outcome, 'completed', 'a closeout both reviewers pass');
same(cro.res.calls.filter((c) => c.name.startsWith('closeout-review')).map((c) => [c.name, c.opts.interactionMode]), [['closeout-review-opus', 'plan'], ['closeout-review-neon', 'plan']], 'every reviewer reads the closeout, read-only');
for (const c of cro.res.calls.filter((x) => x.name.startsWith('closeout-review'))) for (const want of ['design-principles.md', INTENT_TEXT, 'Bar: cartwmic/scratch = personal', '# Closeout']) if (!c.opts.brief.includes(want)) fail(`${c.name} brief lacks ${want}`);
same(asks.map((a) => a.name), [], 'no question when the closeout passes');
if (!logRows().some((x) => x.run === cro.q.name && x.stage === 'closeout-review' && x.outcome === 'passed' && typeof x.duration_ms === 'number')) fail('the closeout-review stage logs its duration_ms');
// a reviewer that fails it: the owner is asked, and an abort ends the run before anything is published; no builder is ever called for a closeout
cro = await closeoutReviewRun('abort', 'VERDICT: FAIL\nthe closeout says more than the diff did');
same(cro.res.result.outcome, 'closeout-failed', 'a failed closeout review and the owner aborts');
same(asks.map((a) => a.name), ['closeout-review-failed'], 'the owner is asked once');
if (cro.res.calls.some((c) => /^(fix-|implement)/.test(c.name) && c.name !== 'implement')) fail('a closeout failure started a builder');
if (calls().some((c) => c.includes('--sign-off'))) fail('a closeout that failed review was published');
if (fs.existsSync(recordFileFor(cro.q.name))) fail('a record was written after an aborted closeout review');
// a reviewer with no usable reply is a failed review too
cro = await closeoutReviewRun('abort', 'looks fine to me');
same(cro.res.result.outcome, 'closeout-failed', 'a closeout reviewer that gives no structured reply');
if (!logRows().some((x) => x.run === cro.q.name && x.stage === 'reviewer-failed' && x.agent === 'closeout-review-neon')) fail('a reviewer that failed to reply is logged reviewer-failed');
// the owner continues with a reason: published, the reason is in the log and the record
cro = await closeoutReviewRun('continue', 'VERDICT: FAIL\nminor wording');
same(cro.res.result.outcome, 'completed', 'the owner continues past a failed closeout review');
if (!calls().some((c) => c.includes('--sign-off'))) fail('the closeout was not published after the owner continued');
const ovRow = logRows().find((x) => x.run === cro.q.name && x.stage === 'closeout-review' && x.outcome === 'override');
if (!ovRow || ovRow.reason !== 'a stated reason') fail(`the override row: ${JSON.stringify(ovRow)}`);
same(recordOf(cro.res.result).closeoutOverride.reason, 'a stated reason', 'the change record holds the closeout override');
console.log(JSON.stringify({ ok: true }));
});
"""

PLANE = r"""
runScenario(async () => {
const repo = newRepo();
const ITEM = 'WORK-12';
const IN_PROGRESS = 'transition|WORK-12|--state|In Progress';
const planeRows = (name, stage) => logRows().filter((r) => r.workflow === 'change' && r.run === name && r.stage === stage);

// change: `planeItem` is required. Unset or blank, the run ends plane-failed at the start: no agent, no worktree, no Plane call, and the guard row says `missing`
for (const extra of [{ planeItem: undefined }, { planeItem: '  ' }]) {
  const p = changePayload(repo, extra);
  const r = await runAsync('change', p);
  same(r.result.outcome, 'plane-failed', 'a run with no planeItem');
  same([r.result.worktreePath, r.calls.length, planeCalls(), planeAll()], ['', 0, [], []], 'nothing started: no worktree, no agent, no plane-item call');
  same(planeRows(p.name, 'plane-guard').map((x) => x.outcome), ['missing'], 'the guard row');
}

// change: with a planeItem the item moves to In Progress once, before the builder starts, and the run goes on to complete; the item stays In Progress for merge-gate
let planeCallsWhenBuilding = null;
script.reply = (name) => { if (name === 'implement') planeCallsWhenBuilding = planeCalls().slice(); return passReply(name); };
const p1 = changePayload(repo, { planeItem: ITEM });
const r1 = await runAsync('change', p1);
dropWorktree(repo, r1.result);
same(r1.result.outcome, 'completed', 'a run with a planeItem');
same(planeCalls(), [IN_PROGRESS], 'plane-item moved the item once with the exact arguments');
same(planeCallsWhenBuilding, [IN_PROGRESS], 'the item moved before the builder started');
same(planeRows(p1.name, 'plane-guard').map((x) => x.outcome), ['ok'], 'the claim is logged');
same(planeItemOf(ITEM).state, 'In Progress', 'a completed run leaves the item In Progress');
const texts = planeTexts(ITEM);
if (!/event=started/.test(texts[0]) || !/event=ended outcome=completed/.test(texts[texts.length - 1])) fail(`the run is not bracketed by its markers: ${JSON.stringify(texts)}`);
if (!texts.some((t) => t.includes('building on branch'))) fail(`no build-started comment: ${JSON.stringify(texts)}`);

// change: with slices, still one move, before any slice builder starts
const ITEM2 = 'WORK-13';
let seenAtSlice = null;
script.reply = (name) => { if (name.startsWith('implement-slice-') && seenAtSlice === null) seenAtSlice = planeCalls().length; return passReply(name); };
const p2 = changePayload(repo, { planeItem: ITEM2, slices: [{ name: 'a', goal: 'ga' }, { name: 'b', goal: 'gb' }] });
const r2 = await runAsync('change', p2);
dropWorktree(repo, r2.result);
same(planeCalls().length, 2, 'a sliced run moves its item once');
same(seenAtSlice, 2, 'the item moved before the first slice builder');
script.reply = passReply;

// change: Plane that will not move the item, or cannot be read, fails closed at the start: plane-failed before any agent starts, nothing to roll back, the run's marker ended
for (const [what, apply, undo, detail] of [
  ['a plane-item that cannot move the item', () => setPlaneMode('fail'), () => setPlaneMode('ok'), 'unreachable'],
  ['a plane-item that is down', () => setPlaneMode('down'), () => setPlaneMode('ok'), 'unreachable'],
  ['a missing plane-item', () => { process.env.CHANGE_PLANE_ITEM_BIN = '/nonexistent/plane-item'; }, () => { process.env.CHANGE_PLANE_ITEM_BIN = planeBin; }, 'unreachable'],
]) {
  const item = 'WORK-2' + Math.floor(Math.random() * 1e6);
  apply();
  const p = changePayload(repo, { planeItem: item });
  const r = await runAsync('change', p);
  undo();
  same(r.result.outcome, 'plane-failed', `${what} stops the run`);
  same([r.result.worktreePath, r.calls.length], ['', 0], `${what}: no worktree, no agent`);
  if (!r.result.summary.includes(item) || !r.result.summary.includes(detail)) fail(`${what}: the summary does not name the item and the reason: ${r.result.summary}`);
  same(planeRows(p.name, 'plane-guard').map((x) => x.outcome), [detail], `${what} is logged`);
  const later = planeItemOf(item);
  if (later.state !== 'Todo') fail(`${what}: the item was left ${later.state}`);
  if (later.comments.length && !/event=ended/.test(later.comments[later.comments.length - 1].text)) fail(`${what}: a started marker was left open: ${JSON.stringify(later.comments)}`);
  if (!logRows().some((x) => x.run === p.name && x.stage === 'end' && x.outcome === 'plane-failed')) fail(`${what}: no end row`);
}

// change: plane-item runs without blocking the event loop
const held = heldCommand('slow-plane', '');   // up, then waits to be let go: the event loop must turn meanwhile (a blocked one never reaches the release: the hang guard fails the test)
process.env.CHANGE_PLANE_ITEM_BIN = held.bin;
const p3 = changePayload(repo, {});
const pending3 = runAsync('change', p3);
await held.running();
await loopTurns(20);
held.release();
const r3 = await pending3;
process.env.CHANGE_PLANE_ITEM_BIN = planeBin;
same(r3.result.outcome, 'plane-failed', 'a plane-item that answers nothing');

// change: a run that suspends on an agent or an ask is NOT ended. T3 suspends by interrupting the fiber, which runs `Effect.ensuring` finalizers, so cleanup there fires on every suspend (it once put
// an item back to Todo 247 ms after plane-guard, when explore-and-plan suspended). The cleanup is `onEnd`, which T3 calls only for a real cancel.
{
  // the state file is keyed by T3's run id (change-runs/<run id>.json)
  const claimFile = (runId) => path.join(tmpState, 'agent-ops', 'change-runs', `${runId}.json`);
  const stateOf = (runId) => (fs.existsSync(claimFile(runId)) ? JSON.parse(fs.readFileSync(claimFile(runId), 'utf8')) : null);
  const endNotices = (name, from) => sends().slice(from).filter((n) => n.stdin.includes(`[change · ${name}] ended:`));
  const planeRowsOf = (name) => logRows().filter((x) => x.run === name && x.workflow === 'change' && ['plane-run-end', 'plane-rollback', 'plane-end'].includes(x.stage));
  const suspendedAt = async (what, extra, { step = false } = {}) => {
    const p = changePayload(repo, extra);
    const sentBefore = sends().length;
    const stepsBefore = stepNames.length;
    if (step) script.suspendStepAt = (n) => n === what; else script.suspendAt = (n) => n === what;
    let out;
    try {
      out = await runUntilSuspended('change', p);
    } finally {
      script.suspendAt = null;
      script.suspendStepAt = null;
    }
    same(out.suspended, true, `the run suspends at ${what}`);
    return { p, sentBefore, stepsBefore, runId: out.runId };
  };
  // (a) suspended on an agent: the item stays In Progress, nothing says the run ended, the claim is still on file for onEnd
  const sa = await suspendedAt('explore-and-plan', { name: 'pl-suspend-agent', planeItem: 'WORK-94' });
  same(planeItemOf('WORK-94').state, 'In Progress', 'a run suspended on an agent keeps its item In Progress');
  same(stepNames.slice(sa.stepsBefore).filter((n) => n === 'plane-close' || n === 'notify-run-end'), [], 'a suspend closes no claim and notifies no end');
  same(endNotices(sa.p.name, sa.sentBefore).length, 0, 'a suspend tells the Coordinator nothing about an end');
  if (planeTexts('WORK-94').some((t) => /event=ended/.test(t))) fail(`a suspended run posted its ended marker: ${JSON.stringify(planeTexts('WORK-94'))}`);
  same(planeRowsOf(sa.p.name), [], 'a suspend writes no plane-run-end or rollback row');
  if (stateOf(sa.runId)?.claim?.key !== 'WORK-94') fail(`the run state file for onEnd does not hold the claim after plane-start: ${JSON.stringify(stateOf(sa.runId))}`);
  // a run that fails `held` on the same name must not touch the live run's state file (its own file is another id's, and it removes that one at its end)
  const held2 = await runAsync('change', { ...sa.p, name: sa.p.name });
  same(held2.result.outcome, 'plane-failed', 'a second run on the same held item fails held');
  if (stateOf(sa.runId)?.claim?.key !== 'WORK-94') fail(`a second start that failed held changed the live run's state file: ${JSON.stringify(stateOf(sa.runId))}`);
  if (stateOf(held2.runId) !== null) fail('a run that ended on its own left its state file behind');

  // (b) true cancellation: onEnd is called once, outside any run context, and does the whole cleanup
  const sentBeforeEnd = sends().length;
  await endOfRun('change', sa.p, 'cancelled', sa.runId);
  same(planeItemOf('WORK-94').state, 'Todo', 'a cancelled run rolls its Plane item back to Todo');
  if (!planeTexts('WORK-94').some((t) => /event=ended outcome=cancelled/.test(t))) fail(`a cancelled run did not post its ended marker: ${JSON.stringify(planeTexts('WORK-94'))}`);
  same(planeRowsOf(sa.p.name).map((x) => [x.stage, x.outcome]), [['plane-run-end', 'cancelled'], ['plane-rollback', 'moved']], 'a cancel writes plane-run-end and the rollback row');
  const cancelNotices = endNotices(sa.p.name, sentBeforeEnd);
  same(cancelNotices.length, 1, 'a cancelled run tells the Coordinator thread exactly once');
  same(cancelNotices[0].args, ['thread', 'send', 'coord-thread', '-'], 'the cancel notice goes to the Coordinator thread');
  if (!cancelNotices[0].stdin.includes('ended: cancelled.')) fail(`the cancel notice does not say cancelled: ${cancelNotices[0].stdin}`);
  if (stateOf(sa.runId) !== null) fail('the state file is still there after the cancel closed the claim');
  if (stepNames.slice(sa.stepsBefore).includes('onEnd')) fail('onEnd must not run a journaled step of its own');
  // a second onEnd finds no claim: Plane is not touched again (the notice is T3's to send once: it runs onEnd once)
  const callsBefore2 = planeCalls().length;
  const allBefore2 = planeAll().length;
  const rowsBefore2 = logRows().length;
  const sentBefore2 = sends().length;
  await endOfRun('change', sa.p, 'cancelled', sa.runId);
  same([planeCalls().length, planeAll().length, logRows().length, sends().length], [callsBefore2, allBefore2, rowsBefore2, sentBefore2], 'a repeat onEnd finds no state file: no Plane call, no log row, no notice');

  // (c) the ends T3 reports on its own (completed, stopped, skipped) are not cancels: onEnd does nothing
  const sc = await suspendedAt('explore-and-plan', { name: 'pl-suspend-noop', planeItem: 'WORK-95' });
  const sentBeforeNoop = sends().length;
  for (const outcome of ['completed', 'stopped', 'skipped']) await endOfRun('change', sc.p, outcome, sc.runId);
  same([planeItemOf('WORK-95').state, endNotices(sc.p.name, sentBeforeNoop).length], ['In Progress', 0], 'onEnd only acts on a cancel');
  if (stateOf(sc.runId)?.claim?.key !== 'WORK-95') fail('a non-cancel end touched the run state file');
  await endOfRun('change', sc.p, 'cancelled', sc.runId);

  // (d) suspended on an ask (the shared bar asks the owner to approve the intent): the same, nothing ended
  const sd = await suspendedAt('approve-plan', { name: 'pl-suspend-ask', planeItem: 'WORK-96', bar: 'shared', ownerIntent: 'Owner Intent: do the thing.' });
  same(planeItemOf('WORK-96').state, 'In Progress', 'a run suspended on an ask keeps its item In Progress');
  same(stepNames.slice(sd.stepsBefore).filter((n) => n === 'plane-close' || n === 'notify-run-end'), [], 'a suspend on an ask closes no claim and notifies no end');
  same(endNotices(sd.p.name, sd.sentBefore).length, 0, 'a suspend on an ask tells the Coordinator nothing about an end');
  await endOfRun('change', sd.p, 'cancelled', sd.runId);
  same([planeItemOf('WORK-96').state, endNotices(sd.p.name, sd.sentBefore).length], ['Todo', 1], 'a cancel while suspended on an ask rolls back and notifies once');

  // (e) a run that ends on its own closes its claim itself (plane-close) and removes the claim file, so a later onEnd has nothing to close
  const pe = changePayload(repo, { name: 'pl-ends', planeItem: 'WORK-97' });
  script.reply = (name) => (name === 'explore-and-plan' ? 'VERDICT: FAIL\nno' : passReply(name));
  const re = await runAsync('change', pe);
  script.reply = passReply;
  dropWorktree(repo, re.result);
  if (stateOf(re.runId) !== null) fail(`the state file outlived finish (${re.result.outcome})`);
  // an onEnd for it finds no state file: nothing at all happens
  const quiet = { calls: planeAll().length, rows: logRows().length, sent: sends().length };
  await endOfRun('change', pe, 'cancelled', re.runId);
  same({ calls: planeAll().length, rows: logRows().length, sent: sends().length }, quiet, 'an onEnd after the run finished is a silent no-op');

  // (f) an end id T3 knows from some other run (the 22 historical cancelled runs T3's sweep calls onEnd for): no state file, so 0 notices, 0 Plane calls, 0 log rows
  const unknownBefore = { calls: planeAll().length, writes: planeCalls().length, rows: logRows().length, sent: sends().length };
  await endOfRun('change', changePayload(repo, { name: 'pl-historical', planeItem: 'WORK-94', notifyThreadId: 'thread-hist' }));
  same({ calls: planeAll().length, writes: planeCalls().length, rows: logRows().length, sent: sends().length }, unknownBefore, 'an onEnd for an unknown run id is a silent no-op');

  // (g) a second run with the same name and item, cancelled before plane-start, leaves the live run's claim alone
  const live = await suspendedAt('explore-and-plan', { name: 'pl-same-name', planeItem: 'WORK-98' });
  const second = await suspendedAt('plane-start', { name: 'pl-same-name', planeItem: 'WORK-98' }, { step: true });
  same(stateOf(second.runId), { claim: null }, 'a run stopped before plane-start has a state file with no claim');
  const beforeG = { texts: planeTexts('WORK-98'), calls: planeCalls().length };
  await endOfRun('change', second.p, 'cancelled', second.runId);
  same({ texts: planeTexts('WORK-98'), calls: planeCalls().length }, beforeG, 'cancelling the second run touched nothing on the item');
  same(planeItemOf('WORK-98').state, 'In Progress', 'the live run keeps its item In Progress');
  if (stateOf(live.runId)?.claim?.key !== 'WORK-98') fail(`the live run's state file was changed: ${JSON.stringify(stateOf(live.runId))}`);
  if (stateOf(second.runId) !== null) fail('the cancelled second run left its state file');
  same(endNotices('pl-same-name', second.sentBefore).length, 1, 'the second run, cancelled, tells the Coordinator once');
  // the live run is still cancellable and rolls back
  await endOfRun('change', live.p, 'cancelled', live.runId);
  same(planeItemOf('WORK-98').state, 'Todo', 'the live run, cancelled later, rolls its item back');

  // (h) run A holds the item, run B reclaims it (planeReclaim, same name), then A is cancelled: A must not roll the item back or post `ended` for B
  const ra = await suspendedAt('explore-and-plan', { name: 'pl-reclaim', planeItem: 'WORK-99' });
  const rb = await suspendedAt('explore-and-plan', { name: 'pl-reclaim', planeItem: 'WORK-99', planeReclaim: true });
  same(planeItemOf('WORK-99').state, 'In Progress', 'run B holds the reclaimed item In Progress');
  const bClaim = stateOf(rb.runId);
  if (!bClaim?.claim || bClaim.claim.key !== 'WORK-99') fail(`run B has no claim on file: ${JSON.stringify(bClaim)}`);
  const aClaimRunId = stateOf(ra.runId).claim.runId;
  const beforeH = { texts: planeTexts('WORK-99'), moves: planeCalls().filter((c) => c.startsWith('transition|WORK-99')).length, sent: sends().length };
  await endOfRun('change', ra.p, 'cancelled', ra.runId);
  same(planeItemOf('WORK-99').state, 'In Progress', 'cancelling the reclaimed run A leaves the item In Progress');
  same(planeTexts('WORK-99'), beforeH.texts, 'cancelling the reclaimed run A posts nothing on the item (no rollback comment, no ended marker)');
  same(planeCalls().filter((c) => c.startsWith('transition|WORK-99')).length, beforeH.moves, 'cancelling the reclaimed run A moves nothing');
  same(planeRowsOf(ra.p.name).filter((x) => x.run_id === aClaimRunId).map((x) => [x.stage, x.outcome]), [['plane-run-end', 'cancelled'], ['plane-rollback', 'skipped']], 'run A logs that its rollback was skipped');
  same(endNotices(ra.p.name, beforeH.sent).length, 1, 'run A still tells the Coordinator it was cancelled, once');
  if (stateOf(ra.runId) !== null) fail('run A left its state file');
  same(stateOf(rb.runId), bClaim, "run B's state file is intact");
  // B is still a working run: cancelled, it rolls back
  await endOfRun('change', rb.p, 'cancelled', rb.runId);
  same(planeItemOf('WORK-99').state, 'Todo', 'run B, cancelled later, rolls the item back');
  if (!planeTexts('WORK-99').some((t) => new RegExp(`id=${stateOf(rb.runId)?.claim?.runId ?? bClaim.claim.runId} event=ended outcome=cancelled`).test(t))) fail(`run B did not post its own ended marker: ${JSON.stringify(planeTexts('WORK-99'))}`);
}

// merge-gate: the stand-in gh reads the PR as open and mergeable; the stand-in records merges and how many plane calls had happened when each ran
const PR = 'https://github.com/cartwmic/scratch/pull/9';
const SPR = 'https://github.com/cartwmic/dotfiles/pull/9';
const doneRows = () => logRows().filter((r) => r.workflow === 'merge-gate' && r.prUrl === PR && r.action === 'plane-done');
const gate = async (extra) => { clearMerges(); asks.length = 0; const { bar, ...ex } = extra || {}; return (await runAsync('merge-gate', { project: '/tmp', prUrl: bar === 'shared' ? SPR : PR, changeRecord: writeRecord(), ...ex })).result; };
const DONE = 'transition|WORK-12|--state|Done';

// no planeItem in the payload: the change record's key finishes the merge
let n = planeCalls().length;
same(await gate({}), { merged: true, outcome: 'merged', prUrl: PR }, 'merge with the record\'s planeItem');
same(planeCalls().slice(n), [DONE], 'the record\'s key moved to Done');

// planeItem: merged, then the item moves to Done, once, with the exact arguments
n = planeCalls().length;
same(await gate({ planeItem: ITEM }), { merged: true, outcome: 'merged', prUrl: PR }, 'merge with a planeItem');
same(planeCalls().slice(n), [DONE], 'the item moved to Done');
same(ghPosts('merge').map((x) => ['merge', x.planeCalls]), [['merge', n]], 'the merge ran first: no plane call had happened when it did');
same(doneRows().slice(1).map((r) => r.outcome), ['moved'], 'the move is logged');

// Plane down after the merge: it is retried once, then the merge result says so (merged-plane-failed): never silent, never un-merged
for (const [what, apply, undo, calls] of [
  ['a failing plane-item', () => setPlaneMode('fail'), () => setPlaneMode('ok'), 2],
  ['a missing plane-item', () => { process.env.MERGE_GATE_PLANE_ITEM_BIN = '/nonexistent/plane-item'; }, () => { process.env.MERGE_GATE_PLANE_ITEM_BIN = planeBin; }, 0],
]) {
  apply();
  const rowsBefore = doneRows().length;
  const callsBefore = planeCalls().length;
  const out = await gate({ planeItem: ITEM });
  undo();
  same(out, { merged: true, outcome: 'merged-plane-failed', prUrl: PR }, `${what} is reported, not hidden`);
  same(mergeList().length, 1, `${what}: the merge still happened once`);
  same(doneRows().slice(rowsBefore).map((r) => r.outcome), ['retrying', 'failed'], `${what} is retried once and logged`);
  same(planeCalls().length - callsBefore, calls, `${what}: calls made`);
}
// the first attempt fails and the retry works: merged, with both attempts logged
setPlaneMode('fail');
let flips = 0;
const flaky = fakeBin('flaky-plane', `echo "$1|$2|$3|$4" >> '${planeCallsFile}'\nif [ -f '${tmpRoot}/flaky-once' ]; then exit 0; fi\ntouch '${tmpRoot}/flaky-once'\nexit 1`);
process.env.MERGE_GATE_PLANE_ITEM_BIN = flaky;
const rowsB = doneRows().length;
same(await gate({ planeItem: ITEM }), { merged: true, outcome: 'merged', prUrl: PR }, 'a retry that works');
same(doneRows().slice(rowsB).map((r) => r.outcome), ['retrying', 'moved'], 'both attempts logged');
process.env.MERGE_GATE_PLANE_ITEM_BIN = planeBin;
setPlaneMode('ok');

// nothing merged, nothing moved: checks failing, a PR that is not mergeable, the owner holding it
n = planeCalls().length;
setGh({ pr: { statusCheckRollup: [{ status: 'COMPLETED', conclusion: 'FAILURE', name: 'ci' }] } });
same((await gate({ planeItem: ITEM })).merged, false, 'failing checks');
setGh({ pr: { statusCheckRollup: [CLEAN_CI] } });
script.answer = () => 'hold';
same((await gate({ planeItem: ITEM, bar: 'shared' })).outcome, 'held:hold', 'the owner held the merge');
same(mergeList(), [], 'nothing was merged');
same(planeCalls().length, n, 'plane-item was not called when nothing merged');
console.log(JSON.stringify({ ok: true }));
});
"""


# Real seconds. A scenario takes about 3 s alone and was seen past 60 s in a whole-suite run on a 4-CPU pod (the suite ran 20 times slower there): the bound
# is for a scenario that hangs (a blocked event loop never reaches its release), not for one that is slow.
HANG_GUARD = 300


def run_harness(scenario, body, models=MODELS, extra=()):
    with tempfile.TemporaryDirectory() as td:
        # A private TMPDIR: a scenario that counts the temp files its client left must not count another run's (a run killed on its timeout leaves its own)
        private_tmp = Path(td) / "tmp"
        private_tmp.mkdir()
        r = node_worker.run_node(PRELUDE + body, [str(WF_DIR), str(APPROVALS), str(TS_LOADER), str(models), scenario, *extra], HANG_GUARD, {"XDG_STATE_HOME": td, "TMPDIR": str(private_tmp)})
    if r.returncode != 0:
        raise AssertionError(f"{scenario} harness failed:\nSTDOUT: {r.stdout}\nSTDERR: {r.stderr}")
    return json.loads(r.stdout.strip().splitlines()[-1])


def workflow_source(name):
    return (WF_DIR / name).read_text(encoding="utf-8")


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

    def test_reviewers_default_to_opus_medium_and_gemini_neon_high(self):
        reviewers = self.models["reviewers"]
        self.assertEqual([r["name"] for r in reviewers], ["opus", "neon"])
        for r in reviewers:
            self.assert_selection(f"reviewers.{r['name']}", r)
        self.assertEqual((reviewers[0]["model"], reviewers[0]["options"]), ("claude-opus-5-5", [{"id": "effort", "value": "medium"}]))
        self.assertEqual((reviewers[1]["model"], reviewers[1]["options"]), ("gemini-4-neon", [{"id": "thought_level", "value": "high"}]))

    def test_seats_follow_the_seat_table(self):
        m = self.models
        self.assertEqual((m["coordinator"]["model"], m["coordinator"]["options"]), ("claude-opus-5-5", [{"id": "effort", "value": "medium"}]))
        for seat in ("lead", "planner", "builder"):
            self.assertEqual((m[seat]["model"], m[seat]["options"]), ("claude-sonnet-5-5", [{"id": "effort", "value": "high"}]), seat)
        for seat in ("builder_small", "scout"):
            self.assertEqual((m[seat]["model"], m[seat]["options"]), ("claude-haiku-5-5", [{"id": "effort", "value": "xhigh"}]), seat)


class SuiteReceiptTests(unittest.TestCase):
    """AGENT-38: the builder brief tells a builder to run its suites through `suite-receipt` (the brief's text is checked in the change-loop and slices
    scenarios above). These cases run the real helper in a scratch repo, so what the brief promises, a retry that skips what already passed, is shown to hold.
    The full contract (lock, signals, key, parsing, log) is tests/suite-receipt."""

    def setUp(self):
        self.f = SRF.Fixture()
        self.addCleanup(self.f.close)

    def test_a_pass_is_written_down(self):
        self.assertEqual(self.f.run().returncode, 0)
        self.assertEqual(len(self.f.receipts()), 1)
        self.assertEqual(self.f.log()[-1]["outcome"], "pass")

    def test_the_retry_of_an_identical_tree_skips_the_suite(self):
        self.f.run(T3CODE_THREAD_ID="builder-turn-1")
        retry = self.f.run(T3CODE_THREAD_ID="builder-turn-2")
        self.assertIn("HIT", retry.stdout)
        self.assertEqual(self.f.calls(), 1)

    def test_any_change_to_the_tree_voids_the_receipt(self):
        for change in (lambda r: (r / "a.txt").write_text("edited\n"), lambda r: (r / "new.txt").write_text("n\n"), lambda r: (r / "b.txt").unlink()):
            self.f.run()
            before = self.f.calls()
            change(self.f.repo)
            self.assertNotIn("HIT", self.f.run().stdout)
            self.assertEqual(self.f.calls(), before + 1)
            SRF.git(self.f.repo, "checkout", "-q", "--", ".")
            SRF.git(self.f.repo, "clean", "-fdq")

    def test_a_failure_is_never_cached(self):
        fail = ("sh", "-c", "exit 1")
        self.assertEqual(self.f.run(command=fail).returncode, 1)
        self.assertEqual(self.f.run(command=fail).returncode, 1)
        self.assertEqual((self.f.calls(), self.f.receipts()), (2, []))


class T3WorkflowsTests(unittest.TestCase):
    def test_no_workflow_writes_a_model_or_instance_id(self):
        for name in ("change.ts", "merge-gate.ts", "stewards.ts", "vouch.ts"):
            hits = re.findall(r"""["'`](?:claude|gemini|seat)-[\w.-]*""", workflow_source(name))
            self.assertEqual(hits, [], f"{name} hardcodes {hits}: take the model from seats/models.json")

    def test_workflows_satisfy_t3_runtime_contract_and_js_schedule_parser(self):
        for name in EXPECTED_FILES:
            self.assertTrue((WF_DIR / name).is_file(), f"missing workflow file: {name}")
        data = run_harness("contract", CONTRACT, extra=(json.dumps((*EXPECTED_SCHEDULED, *EXPECTED_SYSTEMD_TIMERS, *EXPECTED_K8S_CRONJOBS)), json.dumps(REMOVED_STEWARDS), json.dumps(EXPECTED_USER_TIMERS)))
        for name in (*EXPECTED_SCHEDULED, "merge-gate", "change", "vouch"):
            self.assertIn(name, data["workflows"])
        for name in REMOVED_STEWARDS:
            self.assertNotIn(name, data["workflows"])

    def test_change_runs_every_configured_reviewer_and_fails_closed_without_a_usable_seat_file(self):
        run_harness("reviewers", REVIEWERS)

    def test_change_builds_slices_in_their_own_worktrees_merges_them_and_fails_closed_on_a_conflict(self):
        run_harness("slices", SLICES)

    def test_change_reads_the_owner_intent_once_and_leaves_worktrees_to_t3(self):
        source = workflow_source("change.ts")
        # the Owner Intent is one const, assigned once, and never written again
        self.assertEqual(len(re.findall(r"\bownerIntentText(: string)?\s*=[^=>]", source)), 1)
        self.assertNotRegex(source, r"\bownerIntentText\s*(\+=|\.concat)")
        self.assertRegex(source, r"const ownerIntentText: string = lock \? lock\.text\.trim\(\) : inlineIntent")
        # no prose verdict parser, and no worktree made or removed by this file
        self.assertNotIn("parseVerdict", source)
        self.assertNotIn("parseCheckin", source)
        code = "\n".join(line for line in source.splitlines() if not line.strip().startswith("//"))
        self.assertNotRegex(code, r"worktree[\"', ]+(add|remove|prune)\b")
        # a reply is read through a schema
        self.assertIn("returns: ReviewReturns", source)
        self.assertIn("returns: CheckinReturns", source)
        self.assertRegex(source, r"workspace: \{ type: \"worktree\"")
        # a requirement row is `requirement`, never the banned bare word
        self.assertRegex(source, r"requirement: Schema\.String")

    def test_change_has_no_model_id_and_runs_reviewers_together_with_a_way_back(self):
        source = workflow_source("change.ts")
        self.assertIn('Effect.all(effects, { concurrency: "unbounded" })', source)
        self.assertIn("payload.parallel !== false", source)
        self.assertRegex(source, r"parallel: Schema\.optionalKey\(Schema\.Boolean\)")
        self.assertRegex(source, r"slices: Schema\.optionalKey\(Schema\.Array\(Schema\.Struct\(\{ name: Schema\.String, goal: Schema\.String \}\)\)\)")

    def test_agent_check_intent_is_wired_into_change_and_merge_gate_without_blocking_the_event_loop(self):
        run_harness("intent", INTENT, extra=(str(AGENT_CHECK_DIR),))

    def test_merge_gate_blocks_without_a_good_change_record_vouched_intent_and_read_comments(self):
        run_harness("gate-record", GATE_RECORD)

    def test_merge_gate_takes_its_bar_from_the_prs_repo_and_tells_the_coordinator_thread_first(self):
        run_harness("gate-bar", GATE_BAR)

    def test_merge_gate_posts_one_status_context_and_a_summary_comment_and_never_deadlocks_a_rerun(self):
        run_harness("gate-status", GATE_STATUS)

    def test_merge_gate_waits_for_the_other_checks_itself_and_ignores_its_own_status(self):
        run_harness("gate-wait", GATE_WAIT)

    def test_merge_gate_never_blocks_the_event_loop_and_states_its_trust_boundary(self):
        source = workflow_source("merge-gate.ts")
        self.assertNotIn("execFileSync", source)
        self.assertNotIn("pullRequests.wait(", source)
        # the merge is one head-pinned `gh api PUT` whose answer is read by its text; the T3 `act` call cannot be told to retry "Base branch was modified"
        self.assertNotIn("pullRequests.act", source)
        self.assertIn('"PUT"', source)
        self.assertIn("`sha=${head}`", source)
        header = source[: source.index("import * as fs")]
        self.assertIn("status_write_rule", header)
        self.assertIn("TRUST BOUNDARY", header)
        self.assertIn("foreign-status", header)
        # one status context only: a second context (merge-gate/failed) could never be cleared once posted
        self.assertNotIn("merge-gate/failed", source)

    def test_change_intent_gate_revises_while_the_churn_judge_sees_progress_asks_the_owner_and_writes_a_readable_artifact(self):
        run_harness("change-gate", CHANGE_GATE)

    def test_change_takes_its_bar_from_the_repo_and_the_bars_file_and_ends_before_any_agent_when_it_cannot(self):
        run_harness("change-bar", CHANGE_BAR)

    def test_change_fails_closed_on_vouch_and_unread_owner_comments(self):
        run_harness("change-locks", CHANGE_LOCKS)

    def test_change_checks_in_on_dropped_asks_and_repairs_while_the_churn_judge_sees_progress_with_unique_names(self):
        run_harness("change-loop", CHANGE_LOOP)

    def test_a_steward_flag_nobody_answers_times_out_logs_it_and_finishes_the_run(self):
        run_harness("steward-flag", STEWARD_FLAG)

    def test_change_publishes_the_intent_review_and_the_vouched_closeout_on_shartifacts(self):
        run_harness("shartifacts", SHARTIFACTS)

    def test_workflow_prompts_carry_no_skill_trigger(self):
        # Claude Code's skillOverrides block `$skill` and `/skill` triggers, so a prompt that names one stalls or is refused: prompts spell the method out instead.
        skills = sorted(p.name for p in SKILLS_DIR.iterdir() if p.is_dir())
        self.assertIn("auditing-obligations", skills)
        commands = ("help", "clear", "compact", "model", "review", "init", "loop", "run", "simplify", "code-review", "security-review", "config", "memory", "agents")
        trigger = re.compile(r"(?<![\w./:${-])[$/](?:%s)(?![\w-])" % "|".join(re.escape(n) for n in (*skills, *commands)))
        # the scan can fail: it flags a trigger, and not the path of a skill's script
        self.assertTrue(trigger.search("Use the $auditing-obligations method."))
        self.assertTrue(trigger.search("run /simplify now"))
        self.assertIsNone(trigger.search(".local/share/agent-harness/canonical/skills/auditing-obligations/scripts/check_verdict.py"))
        files = sorted(WF_DIR.glob("*.ts"))
        self.assertEqual(sorted(f.name for f in files), sorted(EXPECTED_FILES))
        for f in files:
            for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                self.assertIsNone(trigger.search(line), f"{f.name}:{n} carries a skill trigger: {line.strip()[:120]}")

    def test_plane_item_moves_the_work_item_before_the_build_and_after_the_merge_and_never_stops_a_run(self):
        run_harness("plane", PLANE)

    def test_plane_item_client_never_blocks_the_event_loop(self):
        client = PLANE_CLIENT.read_text(encoding="utf-8")
        self.assertNotIn("execFileSync", client)
        self.assertNotIn("execFileSync", LIFECYCLE.read_text(encoding="utf-8"))
        # (file, where the step's code starts, where it ends): plane-start is a top-level step of the body (4 spaces), merge-gate's Done move is the `moveToDone` helper (6)
        for name, start, end in (("change.ts", r'step\(\s*"plane-start"', "\n    );"), ("change.ts", r'step\(\s*"plane-close"', "\n        );"), ("merge-gate.ts", r"const moveToDone", "\n      );")):
            source = workflow_source(name)
            step = source[re.search(start, source).start():]
            step = step[: step.index(end)]
            self.assertIn("Effect.promise", step, f"{name}: {start} must await the command through Effect.promise")
            self.assertNotIn("execFileSync", step, f"{name}: {start} must not block the event loop")

    def test_workflow_code_never_blocks_the_event_loop_on_agent_check(self):
        # T3 runs workflows on the server's single Node event loop: the client and the steps that call it use async execFile, never execFileSync.
        self.assertNotIn("execFileSync", (AGENT_CHECK_DIR / "intent-check.ts").read_text(encoding="utf-8"))
        for name in ("change.ts", "merge-gate.ts"):
            source = workflow_source(name)
            step = source[source.index('"check-plan"'):]
            step = step[: step.index("\n      );")]
            self.assertIn("Effect.promise", step, f"{name}: check-plan must await the command through Effect.promise")
            self.assertNotIn("execFileSync", step, f"{name}: check-plan must not block the event loop")

    @pruned
    def test_change_tells_the_notify_thread_how_every_run_ended_and_a_lost_notice_never_changes_the_outcome(self):
        run_harness("notify", NOTIFY)

    def test_stewards_are_the_four_requested_each_on_a_durable_thread(self):
        data = run_harness("stewards", STEWARDS)
        self.assertEqual(data["names"], sorted((*EXPECTED_STEWARDS, *LINK_RENEW, "watchdog-hourly")))
        for name, trigger in EXPECTED_STEWARDS.items():
            self.assertEqual(data["triggers"][name], [trigger], name)
        self.assertEqual(data["triggers"]["watchdog-hourly"], [{"kind": "every", "i": "10 minutes"}])

    def test_a_steward_saves_its_thread_when_the_thread_exists_even_if_the_first_turn_fails(self):
        # One harness run per case, so a case fails alone. The first two cases are the failed-turn-then-reuse path, the rest the edges of the new save.
        for case in ("failedFirstTurnThenReuse", "failedFirstTurnWithNoThread", "lostThreadThenNewThreadTurnFails", "saveFailsWritesNoRow", "sharedKeyRowCarriesTheKey", "everyRowIsWrittenInsideItsStep"):
            with self.subTest(case=case):
                run_harness("steward-first-turn", STEWARD_FIRST_TURN, extra=(case,))

    def test_prechecks_thread_families_weekday_gates_and_link_renewal_run_without_a_silent_skip(self):
        run_harness("prechecks", PRECHECKS)

    def test_watchdog_is_crash_aware_logs_every_scan_first_and_triages_only_on_candidates(self):
        run_harness("watchdog", WATCHDOG)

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
                run_harness("watchdog", WATCHDOG)
        finally:
            e.close()

    def test_watchdog_hardcodes_no_decision_model(self):
        # The triage helper picks its own model (agent-check's default); the workflow names none and gives no --model.
        source = workflow_source("stewards.ts")
        self.assertNotRegex(source, r"liquid/|nace-ai|baseten|--model")

    def test_approvals_list_exactly_the_stewards_and_the_watchdog_all_enabled(self):
        text = APPROVALS.read_text(encoding="utf-8")
        names = re.findall(r"^  ([a-z0-9-]+):\s*$", text, re.M)
        self.assertEqual(sorted(names), sorted((*EXPECTED_SCHEDULED, *EXPECTED_SYSTEMD_TIMERS, *EXPECTED_K8S_CRONJOBS)))
        self.assertEqual(text.count("    enabled: true\n"), len(names))
        self.assertIsNone(re.search(r"^\s+enabled: false", text, re.M))
        self.assertEqual(text.count("    kind: t3-workflow\n"), len(EXPECTED_SCHEDULED))
        self.assertEqual(text.count("    kind: systemd-timer\n"), len(EXPECTED_SYSTEM_TIMERS))
        self.assertEqual(text.count("    kind: systemd-user-timer\n"), len(EXPECTED_USER_TIMERS))
        self.assertEqual(text.count("    kind: k8s-cronjob\n"), len(EXPECTED_K8S_CRONJOBS))
        for name in EXPECTED_K8S_CRONJOBS:
            self.assertRegex(text, r"  %s:\n    kind: k8s-cronjob\n" % name)
        for name in EXPECTED_USER_TIMERS:
            self.assertRegex(text, r"  %s:\n    kind: systemd-user-timer\n" % name)
        for name in EXPECTED_SYSTEM_TIMERS:
            self.assertRegex(text, r"  %s:\n    kind: systemd-timer\n" % name)
        # four original schedules (x-list, retro, board-grooming, the watchdog) were approved on 2026-12-02 and token-efficiency a day later;
        # the other eight rows came with the Phase 4 Intent (the cutover of the shared stewards to the pod, the link renewal)
        self.assertEqual(text.count('    approved_by: michael\n    approved_at: "2026-12-02"\n'), 3)
        # the watchdog was approved hourly on 2026-12-02 and Michael changed it to every 10 minutes on 2026-12-06
        self.assertIn('    schedule: "every 10 minutes"\n    enabled: true\n    hosts: [omarchy, agent-host]\n    approved_by: michael\n    approved_at: "2026-12-06"\n', re.search(r"^  watchdog-hourly:\n((?:    .*\n)+)", text, re.M).group(1))
        self.assertEqual(text.count("Phase 4 Intent, shartifacts ca78dc4c37b773e42e416476"), len(EXPECTED_SCHEDULED) - 5)
        # the shared stewards and the link renewal run on the pod only (one host runs each steward once); the watchdog on both personal machines
        for name in (*EXPECTED_STEWARDS, *LINK_RENEW):
            entry = re.search(r"^  %s:\n((?:    .*\n)+)" % name, text, re.M).group(1)
            self.assertIn("    hosts: [agent-host]\n", entry, name)
        self.assertIn("    hosts: [omarchy, agent-host]\n", re.search(r"^  watchdog-hourly:\n((?:    .*\n)+)", text, re.M).group(1))
        entry = re.search(r"^  steward-token-efficiency:\n((?:    .*\n)+)", text, re.M).group(1)
        self.assertIn('    schedule: "daily 08:00"\n    enabled: true\n    hosts: [agent-host]\n    approved_by: michael\n    approved_at: "2026-12-03"\n', entry)
        for name in EXPECTED_SYSTEMD_TIMERS:
            entry = re.search(r"^  %s:\n((?:    .*\n)+)" % name, text, re.M).group(1)
            self.assertRegex(entry, r'    approved_by: michael\n    approved_at: "\d{4}-\d{2}-\d{2}"\n')

    def test_the_plane_sync_row_is_enabled_for_omarchy_only_as_the_timer_reads_it(self):
        sys.path.insert(0, str(REPO / "dot_local/share/plane-sync"))
        import plane_sync_gate
        text = APPROVALS.read_text(encoding="utf-8")
        self.assertTrue(plane_sync_gate.is_enabled(text, "omarchy"))
        self.assertTrue(plane_sync_gate.is_enabled(text, "OMARCHY"))
        self.assertFalse(plane_sync_gate.is_enabled(text, "agent-host"))

    def test_intent_refusal_edge_cases(self):
        script = r"""
runScenario(async () => {
const { isIntentRefusal } = await import('file://' + path.resolve(wfDir, '../..', 'dot_local/share/agent-harness/agent_check/intent-check.ts'));
const assertEq = (a, b, msg) => { if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error(`${msg}: got ${JSON.stringify(a)}, want ${JSON.stringify(b)}`); };

// isIntentRefusal catches both blocked and once-mode let-through
assertEq(isIntentRefusal({ outcome: 'blocked', detail: 'dropped' }), true, 'blocked is refusal');
assertEq(isIntentRefusal({ outcome: 'warn', detail: 'let-through' }), true, 'once-mode let-through is refusal');
assertEq(isIntentRefusal({ outcome: 'warn', detail: 'other' }), false, 'non-let-through warn is not refusal');
assertEq(isIntentRefusal({ outcome: 'passed', detail: '' }), false, 'passed is not refusal');
console.log(JSON.stringify({ ok: true }));
});
"""
        run_harness("parse-edge-cases", script)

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
            for name in ("models.json", "load-seat-models.ts"):
                self.assertIn(f".local/share/agent-harness/seats/{name}", personal)

            # termux gets no workflows (tests/t3-hub checks the rest of .t3 there and leaves the workflows to this test)
            self.assertEqual([p for p in managed("termux") if p == ".t3/workflows" or p.startswith(".t3/workflows/")], [])


def tearDownModule():
    node_worker.close()


if __name__ == "__main__":
    unittest.main()
