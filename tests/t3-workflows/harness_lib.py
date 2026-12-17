"""The shared parts of the three T3 workflow test files: the strict stand-in for the T3 runtime (PRELUDE), the paths and expected names, and run_harness.

The workflows run against a stand-in that follows the rules T3's own loader enforces:
step() takes an Effect, not a function; agent() takes only the options T3 knows; an agent that continues a `thread` may not also name
`project`, `model`, `title` or `workspace`; agent.try() returns { outcome: "failed" } instead of pausing the run; step and agent names
are unique within a run. Only the agents' replies are scripted; the seat models are read from a copy of the live seat model file (tests/seat-models/fixtures) by the
repo's real loader. The scenarios that two files share (CHANGE_COMMON, WATCHDOG) are here; each other scenario is in the file that runs it.

Not a test file: it has no test_ prefix, so nothing collects it.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import node_worker

REPO = Path(__file__).resolve().parents[2]
WF_DIR = REPO / "dot_t3/workflows"
APPROVALS = REPO / "dot_config/private_agent-harness/schedule-approvals.yaml"
SEATS = REPO / "dot_local/share/agent-harness/seats"
MODELS = REPO / "tests/seat-models/fixtures/seat-models.json"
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
    "decision.ts",
    "coordinator-clear.ts",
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
# model-free weekly principles report: daily trigger, Mondays only (other days log skipped-weekday)
PRINCIPLES = {"steward-retro-principles": {"kind": "daily", "t": "07:45"}}
# stewards pinned to omarchy (the T3 database and the session records are there), not to agent-host: they have their own scenario under STEWARD_HOSTNAME=omarchy
OMARCHY_STEWARDS = {"steward-obligations": {"kind": "daily", "t": "04:00"}}
EXPECTED_SCHEDULED = (*EXPECTED_STEWARDS, *OMARCHY_STEWARDS, *LINK_RENEW, *PRINCIPLES, "watchdog-hourly", "coordinator-clear")   # coordinator-clear: S5, every 12 hours, omarchy only (ask 1515, 2026-12-09)
EXPECTED_USER_TIMERS = ("qmd-refresh", "plane-sync", "mac-backup", "mac-backup-restore-check", "agent-events", "session-cost", "main-audit")   # approved schedules that are systemd user timers on omarchy (kind systemd-user-timer), not T3 workflows (no model runs)
EXPECTED_SYSTEM_TIMERS = ("pve-pool01-replicate",)   # approved schedules that are system timers on another host (kind systemd-timer)
EXPECTED_SYSTEMD_TIMERS = (*EXPECTED_USER_TIMERS, *EXPECTED_SYSTEM_TIMERS)
EXPECTED_K8S_CRONJOBS = ("seedbox-sweeper", "syncthing-watch", "homelab-steward-renovate")   # approved schedules that are CronJobs in the homelab cluster (cartwmic-homelab-v2 k8s/seedbox-watch; no model runs)
EXPECTED_T3_TASKS = ("budget-steward-daily-pass", "budget-steward-weekly-report")   # approved scheduled tasks that run in the budget-steward pod's own T3 (kind t3-task; a model runs; not workflow files here)
EXPECTED_T3_REMINDERS = {   # one-off reminders Michael approved via Main on 2026-12-06: approvals key -> the exact task id in omarchy's own T3 (kind t3-task; the id has a colon, so it is a task_id: field, not the key)
    "t3-task-f18e801b-d996-479e-8e1a-2f562e43135e": "scheduled-task:f18e801b-d996-479e-8e1a-2f562e43135e",
    "t3-task-98d593db-9b83-48a4-b639-9b2b1d2ba989": "scheduled-task:98d593db-9b83-48a4-b639-9b2b1d2ba989",
}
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

function resolveExecutableOnPath(name, pathEnv) {
  if (typeof pathEnv !== 'string' || !pathEnv) return null;
  for (const dir of pathEnv.split(path.delimiter)) {
    if (dir === '') return null;
    const cand = path.join(dir, name);
    try {
      fs.accessSync(cand, fs.constants.X_OK);
      const st = fs.statSync(cand);
      if (!st.isFile()) continue;
      return fs.realpathSync(cand);
    } catch {}
  }
  return null;
}
const isWatchdogScenario = scenario === 'watchdog' || (typeof scenario === 'string' && scenario.startsWith('watchdog-'));
const canonicalSqlite3 = resolveExecutableOnPath('sqlite3', process.env.PATH || '');

// Isolate XDG config & state so workflow executions never touch the real ~/.local/state and always see an enabled schedule-approvals.yaml.
const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 't3-wf-contract-'));
const tmpRootReal = fs.realpathSync(tmpRoot);
const tmpCfg = path.join(tmpRoot, 'cfg');
const tmpState = path.join(tmpRoot, 'state');
fs.mkdirSync(path.join(tmpCfg, 'agent-harness'), { recursive: true });
fs.mkdirSync(tmpState, { recursive: true });
const runtimeApprovalsPath = approvalsPath;
fs.copyFileSync(runtimeApprovalsPath, path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'));
process.env.XDG_CONFIG_HOME = tmpCfg;
process.env.XDG_STATE_HOME = tmpState;
process.env.STEWARD_HOSTNAME = 'agent-host'; // the shipped approvals pin the stewards to hosts: [agent-host]; the real hostname must not decide the tests
process.env.SEAT_MODELS_PATH = modelsPath;
process.env.STEWARD_THREADS_PATH = path.join(tmpRoot, 'steward-threads.json');
// The sqlite worker and store cross-check finish before the scratch goes (see closeSqliteWorker, writeSqliteStats, oblCrossCheck). The scratch is removed in any case.
process.on('exit', () => {
  try { closeSqliteWorker(); } catch {}
  try { writeSqliteStats(); } catch {}
  try { oblCrossCheck(); } catch (e) { console.error('OBL-CROSSCHECK-FAIL check threw: ' + String((e && e.message) || e)); }
  finally { try { fs.rmSync(tmpRoot, { recursive: true, force: true }); } catch {} }
});
// Every scenario gets a scratch HOME (#1581): the planner's plan file is under os.homedir()/.claude/plans, so no run writes the real ~/.claude/plans.
const scratchHome = fs.mkdtempSync(path.join(tmpRoot, 'home-'));
fs.mkdirSync(path.join(scratchHome, '.claude', 'plans'), { recursive: true });
fs.mkdirSync(path.join(scratchHome, '.local', 'share', 'agent-harness'), { recursive: true });
fs.copyFileSync(path.resolve(wfDir, '../../dot_local/share/agent-harness/agents.json'), path.join(scratchHome, '.local', 'share', 'agent-harness', 'agents.json'));
process.env.HOME = scratchHome;
delete process.env.WATCHDOG_AGENTS_REGISTER;
// E2: merge-gate's obligations step reads the mode file under HOME and runs record.ts and `obl`. Defaults: a report-mode file, a record shim that exits 0
// and an obl shim that holds, so every gate scenario keeps today's outcome. The real path is in the gate journey (test_obligation_gate_journey.py).
fs.mkdirSync(path.join(scratchHome, '.config', 'agent-harness'), { recursive: true });
fs.writeFileSync(path.join(scratchHome, '.config', 'agent-harness', 'obligations-mode'), 'report\n');
const oblShim = path.join(tmpRoot, 'obl-shim');
fs.writeFileSync(oblShim, '#!/bin/sh\necho "VERDICT holds"\n', { mode: 0o755 });
const recordShim = path.join(tmpRoot, 'record-shim.js');
fs.writeFileSync(recordShim, '');
process.env.MERGE_GATE_OBL_BIN = oblShim;
process.env.MERGE_GATE_RECORD_TS = recordShim;
// Inherited store and Watchdog launcher overrides are cleared here; each staged home sets its own (see ensureOblStaged).
delete process.env.OBL_LOG;
delete process.env.WATCHDOG_OBL_BIN;
// The obligation mode is cleared too: a scenario that sets it (OBLIGATIONS_MODE) still does, and nothing inherits it.
delete process.env.OBLIGATIONS_MODE;
// Inherited action identity is cleared too: every store call gets its own id from the harness (see _wrappedExecFile and ensureOblStaged).
delete process.env.OBL_ACTION_ID;
delete process.env.OBL_RUN_ID;
delete process.env.OBL_STAGE;
delete process.env.OBL_ROUND;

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
// S1 open items: the paused-run list and the decision-card list come from these files (an empty list each), never from `t3`, so a scenario with no paused run writes no open-item row.
const openPausedListFile = path.join(tmpRoot, 't3-paused-list.json');
fs.writeFileSync(openPausedListFile, '[]');
process.env.WATCHDOG_T3_PAUSED_LIST_FILE = openPausedListFile;
const openQuestionsFile = path.join(tmpRoot, 't3-questions.json');
fs.writeFileSync(openQuestionsFile, '[]');
process.env.WATCHDOG_T3_QUESTIONS_FILE = openQuestionsFile;
process.env.WATCHDOG_LEDGER_BIN = '/nonexistent/ledger';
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
CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, title TEXT, updated_at TEXT NOT NULL, archived_at TEXT, deleted_at TEXT, payload_json TEXT NOT NULL DEFAULT '{}', provider_instance_id TEXT);
CREATE TABLE orchestration_v2_projection_runs (run_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, status TEXT NOT NULL, completed_at TEXT, ordinal INTEGER, requested_at TEXT);
CREATE TABLE orchestration_v2_projection_messages (message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, node_id TEXT, role TEXT NOT NULL, streaming INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL);
CREATE TABLE scheduled_tasks (task_id TEXT PRIMARY KEY, thread_id TEXT, enabled INTEGER NOT NULL);
CREATE TABLE orchestration_v2_projection_runtime_requests (runtime_request_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, status TEXT NOT NULL);
CREATE TABLE orchestration_v2_projection_subagents (subagent_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, child_thread_id TEXT, origin TEXT NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE orchestration_v2_projection_turn_items (turn_item_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, type TEXT NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL);
`;
const sqlq = (v) => (v === null || v === undefined ? 'NULL' : `'${String(v).replace(/'/g, "''")}'`);
const minsAgo = (m) => new Date(Date.now() - m * 60_000).toISOString();
// rows: threads {id, title, ago, archived, deleted}, runs {id, thread, status, done}, requests {thread, status}, subagents {id, thread, child, origin, status, ago}, items {thread, type, status, ago}
// The empty T3 database, built once per process under this scenario's tmpRoot by the real sqlite3 program. Only its pristine bytes are kept, in
// _inprocState, keyed by the sqlite3 program and the schema text. Nothing is removed here: tmpRoot's cleanup owns the file.
function emptyT3Bytes() {
  const cache = (_inprocState.t3Empty ??= {});
  const key = JSON.stringify(['sqlite3', T3_SCHEMA]);
  if (!cache[key]) {
    const made = path.join(tmpRoot, 'empty-t3-schema.sqlite');
    fs.rmSync(made, { force: true });
    execFileSync('sqlite3', ['-bail', made], { input: T3_SCHEMA });
    cache[key] = fs.readFileSync(made);
  }
  return cache[key];
}
// Each call writes the empty bytes to file.tmp, runs this call's rows in a single BEGIN...COMMIT, and the tmp file is renamed
// over the target, so a reader never sees a half-written database. Rows and timestamps are made fresh on every call.
// The first write of each worker runs that script through the real sqlite3 program. Later writes run the same script in-process
// through node:sqlite when this Node has it; without node:sqlite they launch sqlite3 again.
function runT3Script(tmp, script) {
  let DatabaseSync;
  try { ({ DatabaseSync } = require('node:sqlite')); } catch { return false; }
  const db = new DatabaseSync(tmp);
  try { db.exec(script); } finally { db.close(); }
  return true;
}
function makeT3Db(file, rows = {}) {
  const tmp = `${file}.tmp`;
  const bytes = emptyT3Bytes();
  fs.rmSync(`${tmp}-journal`, { force: true });   // a stale journal would roll back onto the fresh bytes
  fs.writeFileSync(tmp, bytes);
  const sql = ['BEGIN;'];
  const threadIds = new Set((rows.threads || []).map((t) => t.id));
  for (const t of rows.threads || []) sql.push(`INSERT INTO orchestration_v2_projection_threads (thread_id, title, updated_at, archived_at, deleted_at, payload_json, provider_instance_id) VALUES (${sqlq(t.id)}, ${sqlq(t.title || t.id)}, ${sqlq(minsAgo(t.ago ?? 1))}, ${sqlq(t.archived ? minsAgo(5) : null)}, ${sqlq(t.deleted ? minsAgo(5) : null)}, ${sqlq(JSON.stringify(t.payload || {}))}, ${sqlq(t.seat ?? null)});`);
  for (const [i, r] of (rows.runs || []).entries()) sql.push(`INSERT INTO orchestration_v2_projection_runs VALUES (${sqlq(r.id)}, ${sqlq(r.thread)}, ${sqlq(r.status || 'running')}, ${sqlq(r.done ? minsAgo(1) : null)}, ${r.ordinal ?? i}, NULL);`);
  // messages {id, thread, role, at (ms since epoch), createdBy, text, streaming, extra (payload fields)}; tasks {thread, enabled}
  for (const m of rows.messages || []) sql.push(`INSERT INTO orchestration_v2_projection_messages VALUES (${sqlq(m.id)}, ${sqlq(m.thread)}, NULL, NULL, ${sqlq(m.role || 'assistant')}, ${m.streaming ? 1 : 0}, ${sqlq(new Date(m.at).toISOString())}, ${sqlq(new Date(m.at).toISOString())}, ${sqlq(JSON.stringify({ createdBy: m.createdBy ?? 'agent', text: m.text ?? 'a message', ...(m.extra || {}) }))});`);
  for (const [i, k] of (rows.tasks || []).entries()) sql.push(`INSERT INTO scheduled_tasks VALUES ('task${i}', ${sqlq(k.thread)}, ${k.enabled === false ? 0 : 1});`);
  for (const [i, q] of (rows.requests || []).entries()) sql.push(`INSERT INTO orchestration_v2_projection_runtime_requests VALUES ('rq${i}', ${sqlq(q.thread)}, ${sqlq(q.status)});`);
  // subagents may carry childAgo: the child thread's own update time (minutes ago), written as a thread row unless one with that id is already there.
  for (const a of rows.subagents || []) {
    sql.push(`INSERT INTO orchestration_v2_projection_subagents VALUES (${sqlq(a.id)}, ${sqlq(a.thread)}, ${sqlq(a.child ?? null)}, ${sqlq(a.origin || 'app_owned')}, ${sqlq(a.status)}, ${sqlq(minsAgo(a.ago ?? 1))});`);
    if (a.childAgo !== undefined && a.child && !threadIds.has(a.child)) {
      threadIds.add(a.child);
      sql.push(`INSERT INTO orchestration_v2_projection_threads (thread_id, title, updated_at, payload_json) VALUES (${sqlq(a.child)}, ${sqlq(a.child)}, ${sqlq(minsAgo(a.childAgo))}, '{}');`);
    }
  }
  for (const [i, it] of (rows.items || []).entries()) sql.push(`INSERT INTO orchestration_v2_projection_turn_items VALUES ('ti${i}', ${sqlq(it.thread)}, ${sqlq(it.type)}, ${sqlq(it.status)}, ${sqlq(minsAgo(it.ago ?? 1))});`);
  sql.push('COMMIT;');
  const script = sql.join('\n');
  if (!(_inprocState.t3Written && runT3Script(tmp, script))) {
    execFileSync('sqlite3', ['-bail', tmp], { input: script });
    _inprocState.t3Written = true;
  }
  fs.renameSync(tmp, file);
}
// What a healthy host holds: a workflow thread open for days (never judged), a chat thread updated a minute ago, and an old idle subagent.
const healthyDbRows = () => ({
  threads: [{ id: 'workflow:old', ago: 3 * 24 * 60 }, { id: 'chat-live', ago: 1 }, { id: 'chat-done', ago: 600, payload: { settledAt: new Date().toISOString() } }],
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
  const { desired = 1, ready = 1, ageMin = 600, podReady = true, phase = 'Running', restarts = 0, lastTerminatedMinAgo = null, waiting = null, noWorkload = false, jobPod = false, matchLabels = { app: name } } = o;
  const items = [];
  if (!noWorkload) items.push({ kind, metadata: { name }, spec: { replicas: desired, selector: matchLabels === null ? {} : { matchLabels } }, status: { readyReplicas: ready } });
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
const kubectlBody = [
  `ns=""; kc=""`,
  `while [ $# -gt 0 ]; do case "$1" in -n) ns="$2"; shift;; --kubeconfig) kc="$2"; shift;; esac; shift; done`,
  `mode=$(stat -c %a "$kc" 2>/dev/null || stat -f %Lp "$kc")`,
  `echo "$ns $mode $kc $(grep -c '${KUBECONFIG_SENTINEL}' "$kc")" >> '${k8sCalls}'`,
  `[ -e '${k8sDir}'/$ns.fail ] && { echo "connection refused" >&2; exit 1; }`,
  `cat '${k8sDir}'/$ns.json`,
].join('\n');
const kubectlFake = fakeBin('kubectl', kubectlBody);   // the stand-in's exact file: _wrappedExecFile answers in-process only while it is unchanged
process.env.WATCHDOG_KUBECTL_BIN = kubectlFake;
const opBody = [
  `echo "$@" >> '${opCalls}'`,
  `case "$(cat '${opMode}')" in`,
  `  ok) echo '${KUBECONFIG_SENTINEL}';;`,
  `  fail) echo '${KUBECONFIG_SENTINEL} could not sign in' >&2; exit 1;;`,
  `  shim) echo "op is not installed" >&2; exit 127;;`,
  `esac`,
].join('\n');
const opFake = fakeBin('op', opBody);   // the stand-in's exact file: _wrappedExecFile answers ordinary reads in-process only while it is unchanged
process.env.WATCHDOG_OP_BIN = opFake;
const opFakeIntact = () => { try { return fs.readFileSync(opFake, 'utf8') === '#!/bin/sh\n' + opBody + '\n'; } catch (e) { return false; } };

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
// A skill's script, as a steward's `skill-script` precheck and its ack step run it: STEWARD_SKILLS_DIR holds a stand-in standing.py (run by the real python3 -I, as in production) that logs its
// arguments and, for `inputs`, prints what the mode file says (`exit:N` makes it fail). `ack` exits as the ack-mode file says: `ok`, or `fail`.
const skillsDir = path.join(tmpRoot, 'skills');
const standingScripts = path.join(skillsDir, 'auditing-obligations', 'scripts');
fs.mkdirSync(standingScripts, { recursive: true });
const standingLog = path.join(tmpRoot, 'standing-calls.log');
const standingMode = path.join(tmpRoot, 'standing.mode');
const standingAck = path.join(tmpRoot, 'standing-ack.mode');
// `inputs` also stands in for the model running `standing.py settle`: it appends the settle row the real script writes (action, outcome, run_id as a string) to the skill's log.
// The settle-mode file says which: `ok` (default), `refused` (an outcome `refused` row), or `none` (no row).
const standingSettle = path.join(tmpRoot, 'standing-settle.mode');
const settleLog = path.join(tmpState, 'auditing-obligations', 'log.jsonl');
fs.writeFileSync(path.join(standingScripts, 'standing.py'), `import sys
open(${JSON.stringify(standingLog)}, 'a').write(' '.join(sys.argv[1:]) + '\\n')
if sys.argv[1] == 'ack':
    sys.exit(0 if open(${JSON.stringify(standingAck)}).read() == 'ok' else 7)
mode = open(${JSON.stringify(standingMode)}).read()
if sys.argv[1] == 'inputs' and not mode.startswith('exit:'):
    import json, os
    settle = open(${JSON.stringify(standingSettle)}).read()
    if settle in ('ok', 'refused') and '--run-id' in sys.argv:
        os.makedirs(os.path.dirname(${JSON.stringify(settleLog)}), exist_ok=True)
        open(${JSON.stringify(settleLog)}, 'a').write(json.dumps({'action': 'standing-settle', 'outcome': settle, 'run_id': sys.argv[sys.argv.index('--run-id') + 1]}) + '\\n')
if mode.startswith('exit:'):
    sys.stderr.write('stand-in standing.py failed\\n')
    sys.exit(int(mode[5:]))
print('a line that is not the last')
print(mode)
`);
const setStanding = (out) => fs.writeFileSync(standingMode, typeof out === 'string' ? out : JSON.stringify(out));
const setStandingAck = (m) => fs.writeFileSync(standingAck, m);
const setSettle = (m) => fs.writeFileSync(standingSettle, m);
const standingCalls = () => (fs.existsSync(standingLog) ? fs.readFileSync(standingLog, 'utf8').trim().split('\n').filter(Boolean) : []);
setStanding({ wake: false, text: 'nothing new' });
setStandingAck('ok');
setSettle('ok');
process.env.STEWARD_SKILLS_DIR = skillsDir;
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
// `error-why` is error-let-through with its cause on stderr (`error: ERR-SENTINEL upstream 503`); `error-then-pass` is that on the first call and a pass on every later one.
const intentMode = path.join(tmpRoot, 'intent-mode');
const intentCapture = path.join(tmpRoot, 'intent-capture');
fs.mkdirSync(intentCapture);
fs.writeFileSync(intentMode, 'pass');
// `refused-then-pass` refuses the first call (as `refused` does) and passes every later one: a plan refused once and then fixed by a revise. `refused-then-error` refuses the first call and then exits 1 (the check could not run). The counter is reset whenever the mode is set.
const setIntentMode = (mode) => { fs.rmSync(path.join(intentCapture, 'n'), { force: true }); fs.writeFileSync(intentMode, mode); };
const intentCalls = () => (fs.existsSync(path.join(intentCapture, 'calls.log')) ? fs.readFileSync(path.join(intentCapture, 'calls.log'), 'utf8').trim().split('\n') : []);
const intentCaptured = (name) => fs.readFileSync(path.join(intentCapture, name), 'utf8');
// The `named` modes print what a plan refusal that named a requirement prints: the refusal line, then `refused requirement N/M (score) "<text>"`. `refused-named` does it on every call,
// `refused-named-then-pass` on the first call only (then passes), `refused-named-then-refused` on the first call and then refuses without a name.
const NAMED_LINE1 = 'agent-check [intent-preservation / playbook:cd5df9fd]: flagged (confidence=0.96, model=m) [requirement 7/18 (0.97)]; disable with agent-check mode intent-preservation off';
const NAMED_QUOTE = 'NAMED-QUOTE-SENTINEL keep the delivered path as it is';
const NAMED_LINE2 = `refused requirement 7/18 (0.97) "${NAMED_QUOTE}"`;
const PLAIN_LINE1 = 'agent-check [intent-preservation / playbook:cd5df9fd]: flagged (confidence=0.96, model=m); disable with agent-check mode intent-preservation off';
const intentBin = fakeBin('agent-check-intent', [
  `if [ "$1" = pragmatism ]; then cat > '${intentCapture}/pragmatism'; echo "\${TEST_JUDGE:-clear}"; exit; fi`,
  `echo "$@" >> '${intentCapture}/calls.log'`,
  `while [ $# -gt 0 ]; do case "$1" in --messages) cp "$2" '${intentCapture}/messages';; --diff-stat) cp "$2" '${intentCapture}/delivered';; --asks) cp "$2" '${intentCapture}/asks';; esac; shift; done`,
  `mode=$(cat '${intentMode}')`,
  `case "$mode" in`,
  `  refused) echo "agent-check [intent-preservation / playbook:cd5df9fd]: flagged (confidence=0.96, model=m); disable with agent-check mode intent-preservation off" >&2; exit 2;;`,
  `  refused-then-pass) n=$(cat '${intentCapture}/n' 2>/dev/null || echo 0); echo $((n+1)) > '${intentCapture}/n'; if [ "$n" = 0 ]; then echo "agent-check [intent-preservation / playbook:cd5df9fd]: flagged (confidence=0.96, model=m); disable with agent-check mode intent-preservation off" >&2; exit 2; fi; echo "intent-preservation: pass"; exit 0;;`,
  `  refused-then-error) n=$(cat '${intentCapture}/n' 2>/dev/null || echo 0); echo $((n+1)) > '${intentCapture}/n'; if [ "$n" = 0 ]; then echo "agent-check [intent-preservation / playbook:cd5df9fd]: flagged (confidence=0.96, model=m); disable with agent-check mode intent-preservation off" >&2; exit 2; fi; exit 1;;`,
  `  refused-named) echo '${NAMED_LINE1}' >&2; echo '${NAMED_LINE2}' >&2; exit 2;;`,
  `  refused-named-then-pass) n=$(cat '${intentCapture}/n' 2>/dev/null || echo 0); echo $((n+1)) > '${intentCapture}/n'; if [ "$n" = 0 ]; then echo '${NAMED_LINE1}' >&2; echo '${NAMED_LINE2}' >&2; exit 2; fi; echo "intent-preservation: pass"; exit 0;;`,
  `  refused-named-then-refused) n=$(cat '${intentCapture}/n' 2>/dev/null || echo 0); echo $((n+1)) > '${intentCapture}/n'; if [ "$n" = 0 ]; then echo '${NAMED_LINE1}' >&2; echo '${NAMED_LINE2}' >&2; exit 2; fi; echo '${PLAIN_LINE1}' >&2; exit 2;;`,
  `  error-why) echo "intent-preservation: error-let-through"; echo "error: ERR-SENTINEL upstream 503" >&2; exit 0;;`,
  `  error-then-pass) n=$(cat '${intentCapture}/n' 2>/dev/null || echo 0); echo $((n+1)) > '${intentCapture}/n'; if [ "$n" = 0 ]; then echo "intent-preservation: error-let-through"; echo "error: ERR-SENTINEL upstream 503" >&2; exit 0; fi; echo "intent-preservation: pass"; exit 0;;`,
  `  invalid) echo "agent-check: unapproved model" >&2; exit 2;;`,
  `  exit1) exit 1;;`,
  `  garbage) echo "hello"; exit 0;;`,
  `  *) echo "intent-preservation: $mode"; exit 0;;`,
  `esac`,
].join('\n'));
process.env.CHANGE_AGENT_CHECK_BIN = intentBin;

// `agent-check churn` as change calls it (CHANGE_CHURN_BIN). It records the stdin each call got (churn-calls.jsonl), then answers from the queue (churn-queue, one verdict per line, used up
// in order) and, when the queue is empty, from churn-default. A verdict word is progress, churn or uncertain; `error` exits 1 with an `error:` line on stderr; `softerror` exits 0 with source error (the CLI's soft failure); `garbage` prints nothing known. The default is churn so a run that
// keeps failing always ends; a scenario that wants a longer loop queues `progress` lines first.
const churnDir = path.join(tmpRoot, 'churn-bin');
fs.mkdirSync(churnDir);
const churnCalls = path.join(churnDir, 'churn-calls.jsonl');
const churnQueue = path.join(churnDir, 'churn-queue');
const churnDefault = path.join(churnDir, 'churn-default');
fs.writeFileSync(churnDefault, 'churn');
fs.writeFileSync(churnQueue, '');
const churnText = `#!${process.execPath}
const fs = require('fs');
let inp = '';
process.stdin.on('data', (d) => { inp += d; }).on('end', () => {
  fs.appendFileSync(${JSON.stringify(churnCalls)}, JSON.stringify({ args: process.argv.slice(2), input: inp }) + '\\n');
  const q = fs.readFileSync(${JSON.stringify(churnQueue)}, 'utf8').split('\\n').filter(Boolean);
  const word = q.length ? q.shift() : fs.readFileSync(${JSON.stringify(churnDefault)}, 'utf8').trim();
  fs.writeFileSync(${JSON.stringify(churnQueue)}, q.map((x) => x + '\\n').join(''));
  if (word === 'error') { console.error('error: HTTP 429 stub rate limit'); process.exit(1); }
  if (word === 'softerror') { console.log(JSON.stringify({ verdict: 'uncertain', summary: 'classifier-error: HTTP 429 stub', source: 'error' })); process.exit(0); }
  if (word === 'garbage') { console.log('hello'); process.exit(0); }
  console.log(JSON.stringify({ verdict: word, summary: 'stub ' + word, source: 'stub' }));
});
`;
const churnPath = path.join(churnDir, 'churn');
fs.writeFileSync(churnPath, churnText, { mode: 0o755 });
process.env.CHANGE_CHURN_BIN = churnPath;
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
const HEAD = process.env.HARNESS_HEAD || 'a'.repeat(40); // a real commit when the real obligation chain runs (test_obligation_gate_journey.py)
// the gate fails closed on a PR with no check at all, so a PR that should merge has one clean check
const CLEAN_CI = { name: 'ci', status: 'COMPLETED', conclusion: 'SUCCESS' };
// the same-run pair the budget repo requires (AGENT-323): one successful full-suite `tests` and `ci-time-budget` from run 1
const FULL_TESTS = { name: 'tests', status: 'COMPLETED', conclusion: 'SUCCESS', detailsUrl: 'https://github.com/cartwmic/dotfiles/actions/runs/1/job/2' };
const FULL_BUDGET = { name: 'ci-time-budget', status: 'COMPLETED', conclusion: 'SUCCESS', detailsUrl: 'https://github.com/cartwmic/dotfiles/actions/runs/1/job/3' };
function squashCommit(base, tree = 'c'.repeat(40)) {
  return { sha: 'e'.repeat(40), parents: [{ sha: base }], commit: { tree: { sha: tree } } };
}
// Both gh stand-ins serve raw Git objects. The rebase fixture has one
// change on each side so the gate compares the diffs with git patch-id.
function graphReply(st, a, route) {
  if (a.includes('-X')) return;
  const ref = /\/git\/ref\/heads\/(.+)$/.exec(route);
  if (ref) {
    const branch = ref[1];
    if ((st.pr.state === 'MERGED' || (st.posts || []).some((p) => p.kind === 'merge')) && branch === 'main') {
      return JSON.stringify(st.destinationRef);
    }
    if (st.baseRef !== undefined) {
      if (st.baseRef === null || st.baseRef === 'error') return undefined;
      if (typeof st.baseRef === 'string') return JSON.stringify({ ref: 'refs/heads/' + branch, object: { type: 'commit', sha: st.baseRef } });
      return JSON.stringify(st.baseRef);
    }
    return JSON.stringify({ ref: 'refs/heads/' + branch, object: { type: 'commit', sha: st.pr.baseRefOid } });
  }
  const commit = st.mergeCommit;
  if (!commit) return;
  if (st.mergeAttempts.at(-1)?.merge_method === 'rebase') {
    const base = st.pr.baseRefOid;
    for (const tip of [st.pr.headRefOid, commit.sha]) {
      if (route.endsWith('/compare/' + base + '...' + tip)) {
        return JSON.stringify({ merge_base_commit: { sha: base }, total_commits: 1, ahead_by: 1, commits: [{ ...commit, sha: tip }] });
      }
      if (route.endsWith('/commits/' + tip) && a.includes('Accept: application/vnd.github.diff')) {
        return 'diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1 +1 @@\n-before\n+after\n';
      }
    }
  }
  if (route.endsWith('/commits/' + commit.sha)) return JSON.stringify(commit);
}
const defaultGh = () => ({
  pr: { title: 'Test PR', body: 'Plane: WORK-12\n', isCrossRepository: true, state: 'OPEN', mergeable: 'MERGEABLE', headRefOid: HEAD, baseRefOid: 'b'.repeat(40), baseRefName: 'main', mergeCommit: { oid: 'e'.repeat(40) }, statusCheckRollup: [CLEAN_CI, FULL_TESTS, FULL_BUDGET], files: [{ path: 'src/a.ts', additions: 3, deletions: 1 }, { path: 'README.md', additions: 2, deletions: 0 }] },
  destinationRef: { ref: 'refs/heads/main', object: { type: 'commit', sha: 'e'.repeat(40) } },
  mergeCommit: squashCommit('b'.repeat(40)),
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
${graphReply.toString()}
const a = process.argv.slice(2);
fs.appendFileSync(process.env.GH_FAKE_CALLS, JSON.stringify(a) + '\\n');
const st = JSON.parse(fs.readFileSync(process.env.GH_FAKE_STATE, 'utf8'));
const save = () => fs.writeFileSync(process.env.GH_FAKE_STATE, JSON.stringify(st));
if (a[0] === 'pr' && a[1] === 'view') {
  if (st.failView) process.exit(1);
  const out = {};
  for (const k of a[a.indexOf('--json') + 1].split(',')) {
    if (k in st.pr) out[k] = st.pr[k];
    else if (k === 'changedFiles') out[k] = Array.isArray(st.pr.files) ? st.pr.files.length : 0;
  }
  // a test can queue the check lists successive reads return (rollupQueue), instead of waiting on a timer to change them
  if ('statusCheckRollup' in out && (st.rollupQueue || []).length) { out.statusCheckRollup = st.rollupQueue.shift(); save(); }
  // the head's check-runs route answers from the summary this read served (lastRollup), so the two views agree
  if ('statusCheckRollup' in out) { st.lastRollup = out.statusCheckRollup; save(); }
  console.log(JSON.stringify(out)); process.exit(0);
}
if (a[0] === 'api') {
  const post = a.includes('-X') && a[a.indexOf('-X') + 1] === 'POST';
  const route = a.find((x) => x.startsWith('repos/')) || '';
  const graph = graphReply(st, a, route);
  if (graph !== undefined) { console.log(graph); process.exit(0); }
  if (!post && /\\/commits\\/[0-9a-f]+\\/statuses/.test(route)) { console.log(JSON.stringify(st.statuses)); process.exit(0); }
  // the head's check runs (filter=all, one page): the summary's CheckRuns in the REST shape, read from lastRollup. It never touches rollupQueue and never saves.
  if (!post && /\\/commits\\/[0-9a-f]+\\/check-runs(\\?|$)/.test(route)) {
    const sha = route.match(/\\/commits\\/([0-9a-f]+)\\//)[1];
    const src = st.lastRollup ?? st.pr.statusCheckRollup;
    const runs = (Array.isArray(src) ? src : []).filter((c) => c && typeof c === 'object' && !('state' in c) && !('context' in c)).map((c) => ({ name: String(c.name ?? ''), head_sha: sha, status: String(c.status ?? '').toLowerCase(), conclusion: c.conclusion ? String(c.conclusion).toLowerCase() : null, details_url: c.detailsUrl || null }));
    console.log(JSON.stringify([{ total_count: runs.length, check_runs: runs }])); process.exit(0);
  }
  if (!post && /\\/pulls\\/\\d+\\/files(\\?|$)/.test(route)) {
    if (st.failFiles) process.exit(1);
    if (st.moveHeadOnFiles) { st.pr.headRefOid = st.moveHeadOnFiles; save(); }
    if (st.moveBaseOnFiles) { st.pr.baseRefOid = st.moveBaseOnFiles; save(); }
    if (st.prFilesRaw !== undefined) { console.log(st.prFilesRaw); process.exit(0); }
    const mapped = (Array.isArray(st.pr.files) ? st.pr.files : []).map((f) => ({ ...(f.filename !== undefined ? { filename: f.filename } : f.path !== undefined ? { filename: f.path } : {}), status: f.status ?? 'modified', ...(f.previous_filename !== undefined ? { previous_filename: f.previous_filename } : {}) }));
    const ps = st.filePageSize > 0 ? st.filePageSize : 0;
    const pages = ps ? Array.from({ length: Math.max(1, Math.ceil(mapped.length / ps)) }, (_, i) => mapped.slice(i * ps, (i + 1) * ps)) : [mapped];
    console.log(JSON.stringify(a.includes('--slurp') ? pages : mapped)); process.exit(0);
  }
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
      save(); console.log(JSON.stringify({ sha: st.mergeCommit.sha, merged: true, message: 'Pull Request successfully merged' })); process.exit(0);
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
// comment-sync: clean (exit 0), unread (lists one comment, exit 1), bad (exit 2), unreadable (exit 3), unavailable (exit 4: a transient outage), ackfail (check passes, ack exits 1); ack otherwise exits 0.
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
  `case "$mode" in unread) echo "comment-sync: 1 unread comment(s) on pr:o/r#7"; echo "  issue:5  owner  now  please read"; exit 1;; bad) exit 2;; unreadable) exit 3;; unavailable) echo "comment-sync: gh api failed: HTTP 503" >&2; exit 4;; esac`, `exit 0`,
].join('\n'));
const vouchMode = path.join(tmpRoot, 'vouch-mode');
const vouchCallsFile = path.join(tmpRoot, 'vouch-calls.log');
fs.writeFileSync(vouchMode, 'ok');
const setVouch = (mode) => fs.writeFileSync(vouchMode, mode);
const vouchCalls = () => (fs.existsSync(vouchCallsFile) ? fs.readFileSync(vouchCallsFile, 'utf8').trim().split('\n') : []);
const vouchBinFake = fakeBin('vouch', [
  `echo "$*" | sed 's/ --json//' >> '${vouchCallsFile}'`, `mode=$(cat '${vouchMode}')`, `[ "$1" = verify ] || exit 2`,
  `file=""; json=""; for a in "$@"; do file="$a"; [ "$a" = --json ] && json=1; done`,
  `if [ -n "$json" ]; then case "$mode" in ok) printf '{"file":"%s","state":"passed","level":"sign-off","failed":[],"lacking":[],"sign_off":true}\\n' "$file"; exit 0;; lowered) printf '{"file":"%s","state":"lowered","level":"read-only","failed":[],"lacking":[],"sign_off":false}\\n' "$file"; exit 0;; answer) printf '{"file":"%s","state":"passed","level":"answer","failed":[],"lacking":[],"sign_off":false}\\n' "$file"; exit 0;; esac; printf '{"file":"%s","state":"failed","level":"sign-off","failed":[],"lacking":[],"sign_off":false}\\n' "$file"; exit 1; fi`,
  `case "$mode" in ok) echo "$2: passed at level sign-off"; exit 0;; lowered) echo "$2: let out at a lowered level read-only (from sign-off) by x: y"; exit 0;; answer) echo "$2: passed at level answer"; exit 0;; esac`,
  `echo "vouch: not passed" >&2; exit 1`,
].join('\n'));
for (const v of ['CHANGE_COMMENT_SYNC_BIN', 'MERGE_GATE_COMMENT_SYNC_BIN']) process.env[v] = csBin;
for (const v of ['CHANGE_VOUCH_BIN', 'MERGE_GATE_VOUCH_BIN']) process.env[v] = vouchBinFake;
const sha256 = (t) => require('node:crypto').createHash('sha256').update(t).digest('hex');
// A change record as `change` writes it, for merge-gate scenarios: valid by default, changed by `over`.
function writeRecord(over = {}) {
  const f = path.join(tmpRoot, `record-${Math.random().toString(36).slice(2)}.json`);
  const rec = cleanGateInput({ schema: 1, name: 'rec', outcome: 'completed', head: HEAD, baseSha: 'b'.repeat(40), triageSchema: 1, reviewRound: 1, expectedReviewers: ['opus', 'neon'], reviews: [{ name: 'opus', verdict: 'pass', failed: false, invalidDeferral: false, findings: [], findingCount: 0, diffCut: false, text: 'VERDICT: PASS fine' }, { name: 'neon', verdict: 'pass', failed: false, invalidDeferral: false, findings: [], findingCount: 0, diffCut: false, text: 'VERDICT: PASS ok' }],
    checkin: { state: 'passed', head: HEAD, reason: '' }, fixRounds: 0, intentFile: '', intentSha: '', planeItem: 'WORK-12', liveRequirements: [] }, over);
  fs.writeFileSync(f, JSON.stringify(rec));
  return f;
}

// `shartifact-publish` as change calls it for the intent review (--draft) and the closeout (--sign-off). The default stand-in exits 1, so no scenario reaches the real binary or shartifacts and the review stays a local file;
// the shartifacts scenarios point CHANGE_SHARTIFACT_BIN at their own stand-ins.
process.env.CHANGE_SHARTIFACT_BIN = fakeBin('shartifact-publish-off', 'exit 1');

// `session-cost thread` as change calls it for every agent stage (CHANGE_THREAD_USAGE_BIN). The default stand-in answers a fixed usage (so no scenario reads the real ~/.t3 or the real token-efficiency log);
// `setUsage(mode)` makes it answer as Gemini (`{usage:null, reason:"provider-not-claude"}`, exit 0), fail (exit 1), print junk, or hang. Every call is written to usage-calls.log.
const usageMode = path.join(tmpRoot, 'usage-mode');
const usageCallsFile = path.join(tmpRoot, 'usage-calls.log');
fs.writeFileSync(usageMode, 'ok');
const setUsage = (mode) => fs.writeFileSync(usageMode, mode);
const usageCalls = () => (fs.existsSync(usageCallsFile) ? fs.readFileSync(usageCallsFile, 'utf8').trim().split('\n').filter(Boolean) : []);
const USAGE_FIXED = { input_tokens: 10, output_tokens: 20, cache_read_tokens: 100, cache_write_5m_tokens: 5, cache_write_1h_tokens: 7, cost_usd: 0.5, advisor_cost_usd: 0.25, cost_total_usd: 0.75 };
const usageBody = [
  `echo "$*" >> '${usageCallsFile}'`, `mode=$(cat '${usageMode}')`,
  `[ "$1" = thread ] || exit 2`,
  `case "$mode" in`,
  `ok) printf '{"schema":1,"thread":"%s","requests":3,"models":["claude-sonnet-5-5"],"input_tokens":10,"output_tokens":20,"cache_read_tokens":100,"cache_write_5m_tokens":5,"cache_write_1h_tokens":7,"cost_usd":0.5,"advisor":{"requests":1,"input_tokens":1,"output_tokens":1,"cost_usd":0.25,"model":"m","priced":"analyze.advisor_cost"},"cost_total_usd":0.75,"by_rate":[{"rate_key":"claude-sonnet-5-5","requests":3,"input":10,"output":20,"cache_read":100,"cache_write_5m":5,"cache_write_1h":7,"cost_usd":0.5}],"child_threads":0,"subagent_files":0,"skipped":[],"incomplete":false,"last_write_age_s":9.5,"rates":"analyze.py RATES, list price"}\\n' "$2"; exit 0;;`,
  `gemini) printf '{"schema":1,"thread":"%s","usage":null,"reason":"provider-not-claude","skipped":[{"thread":"%s","reason":"provider-not-claude"}]}\\n' "$2" "$2"; exit 0;;`,
  `fail) echo "boom" >&2; exit 1;;`,
  `junk) echo "not json"; exit 0;;`,
  `hang) exec sleep 30;;`,
  `esac`,
].join('\n');
const usageStandIn = fakeBin('session-cost-thread', usageBody);
process.env.CHANGE_THREAD_USAGE_BIN = usageStandIn;
process.env.CHANGE_THREAD_USAGE_TIMEOUT_MS = '1500';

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
const t3Text = `#!${process.execPath}
const fs = require('fs');
let inp = '';
process.stdin.on('data', (d) => { inp += d; }).on('end', () => {
  fs.appendFileSync(${JSON.stringify(t3SendLog)}, JSON.stringify({ args: process.argv.slice(2), stdin: inp }) + '\\n');
  process.exit(fs.readFileSync(${JSON.stringify(t3SendMode)}, 'utf8') === 'ok' ? 0 : 1);
});
`;
const t3Path = path.join(t3Dir, 't3');
fs.writeFileSync(t3Path, t3Text, { mode: 0o755 });
process.env.ASK_OWNER_T3_BIN = t3Path;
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
  // A promise result (an effect that awaits a child process) is waited on before the next effect starts, so the final value is the plain array in order, as on T3. With no promise it stays synchronous.
  all: (effects, opts) => {
    allCalls.push({ n: effects.length, concurrency: opts && opts.concurrency });
    return mkYieldable(() => {
      const out = [];
      const step = (i) => {
        for (; i < effects.length; i++) {
          const r = runEffectSync(effects[i]);
          if (r && typeof r.then === 'function') return r.then((v) => { out.push(v); return step(i + 1); });
          out.push(r);
        }
        return out;
      };
      return step(0);
    });
  },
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
const Schema = { Struct: (x) => x, Unknown: 'unknown', String: 'string', Boolean: 'boolean', Number: 'number', Literals: (x) => ({ _lits: x }), NullOr: (x) => x, optionalKey: (x) => ({ _opt: x }), Array: (x) => ({ _arr: x }), middlewareEncoding: () => (s) => s };

let inStep = false;
const registered = [];
const agentCalls = [];
const stepNames = [];
const stepReturns = {};
const asks = [];
let seenSteps = new Set();
let seenAgents = new Set();
// Scripted by each scenario: what an agent replies, whether one fails, how an ask is answered, which saved threads are gone.
// a reviewer's PASS; a dropped-asks check-in's PASS must also carry its ask rows (a PASS with no rows is not a pass)
// A plan with the four-label Summary the planner must write (plan-page-readability). No trailing newline: the plan text is read trimmed.
const validPlan = (body = '') =>
  '## Summary\n\n' +
  '- **What changes:** planned test change.\n' +
  '- **What you decide:** approve this test plan.\n' +
  '- **Recommendation:** approve.\n' +
  '- **Risks:** low.' +
  (body ? `\n\n## Details\n\n${body}` : '');
const passReply = (name) => (
  name === 'explore-and-plan' || String(name).startsWith('revise-plan-')
    ? validPlan()
    : String(name).startsWith('checkin-')
      ? 'VERDICT: PASS\nASK 1 | explicit | done | src/a.ts:1'
      : 'VERDICT: PASS'
);
// timeoutAsks: names of asks that nobody answers (the ask comes back as Option.none()); beforeAsk: a hook called with the ask's name before it is answered.
// `script.journal` holds the value each step of the current run returned, by name. A run started with `script.replayJournal` set to an earlier run's journal skips the body of every step that is in it and
// takes the journaled value, as T3 does when it resumes a run it suspended on an agent or an ask (a replay never re-runs a step body). This models that rule; it is not T3's own runtime.
const script = { journal: {}, replayJournal: null, repo: '', reply: passReply, fails: () => null, answer: () => 'approve', reason: () => 'a stated reason', deadThreads: new Set(), timeoutAsks: new Set(), beforeAsk: null, failsWithThread: () => false, store: new Map(), openCards: [], threadTitles: {}, answeredBy: () => (script.threadTitles[process.env.T3CODE_THREAD_ID] ?? 'Decision inbox: test'), hasRawAnswer: false, rawAnswer: undefined,
  // `agentOutcomes` holds what each agent of the current run returned, by name. A scenario copies it after a run and sets `agentReplay` to the copy for the next one: an agent named in it then returns that
  // recorded outcome (no worktree made, its options not compared, its row marked `replayed`), as T3 does for an agent that already finished when it replays the body. Off (null) unless a scenario sets it:
  // this encodes what real T3 showed in the probe for #1578 (a finished agent is not run again, and its changed options are not refused); it is not T3's own runtime.
  agentOutcomes: {}, agentReplay: null };
let threadSeq = 0;

const AGENT_OPTIONS = ['brief', 'returns', 'model', 'project', 'environment', 'thread', 'issue', 'timeout', 'quiet', 'title', 'workspace', 'runtimeMode', 'interactionMode'];
const NEW_THREAD_OPTIONS = ['project', 'environment', 'model', 'title', 'workspace', 'runtimeMode', 'interactionMode'];

// The stage time limits (workflow_clients/stage-limits.ts), written here a second time and literally, so a limit cannot change without this table saying so. Every `change` and `vouch` agent call is checked as
// it is made: its `timeout` is the one in this table, and its brief carries exactly one `Time limit:` line, third (after `Seat:` and `Bar:`), with the same minutes and the exact words the module builds for that stage.
// `limitSeen` holds the stage keys this run has called, so a scenario can say which stages it covers.
const EXPECTED_STAGE_LIMITS = [
  [/^explore-and-plan$/, 'explore', 15], [/^plan-check-/, 'planCheck', 10], [/^revise-plan-r\d+(?:-file)?$/, 'revise', 15], [/^prepare-run-branch$/, 'prepare', 5], [/^implement$/, 'implement', 30],
  [/^implement-slice-/, 'slice', 30], [/^checkin-c\d+-/, 'checkin', 15], [/^diff-review-/, 'diffReview', 15], [/^closeout-review-/, 'closeoutReview', 15], [/^fix-/, 'fix', 30], [/^assess-review-r\d+$/, 'assess', 15],
  [/^read-r\d+-/, 'vouchRead', 20], [/^repair-r\d+$/, 'vouchRepair', 20], [/^second-read-r\d+$/, 'vouchSecondRead', 20],
];
const limitSeen = new Set();
// A scenario says which stages it ran, so a stage whose limit no scenario checks cannot go unnoticed.
function expectLimitsSeen(keys, what) {
  const missing = keys.filter((k) => !limitSeen.has(k));
  if (missing.length) throw new Error(`${what}: no recorded call for the stage limit(s) ${missing.join(', ')}`);
}
// The logged `limit_ms` of the rows of one stage, from the stage's own limit (minutes x 60000), written here as a plain number.
const limitRows = (stage, ms, what) => {
  const rows = logRows().filter((x) => x.workflow === 'change' && x.stage === stage && !['result-keys', 'vouch-failed', 'usage', 'review-verdict'].includes(x.outcome)); // a row logged before any agent ran has no limit to carry; a usage row carries reader_ms, not limit_ms; a review-verdict row carries counts, not a limit
  if (!rows.length) throw new Error(`${what}: no ${stage} row to carry limit_ms`);
  const bad = rows.filter((x) => x.limit_ms !== ms);
  if (bad.length) throw new Error(`${what}: ${stage} rows without limit_ms ${ms}: ${JSON.stringify(bad)}`);
};
function checkStageLimit(name, opts) {
  const hit = EXPECTED_STAGE_LIMITS.find(([re]) => re.test(name));
  if (!hit) return;
  const [, key, minutes] = hit;
  limitSeen.add(key);
  if (opts.timeout !== `${minutes} minutes`) throw new Error(`agent(${name}) timeout is ${JSON.stringify(opts.timeout)}, the table says "${minutes} minutes"`);
  const lim = stageLimitsMod.stageLimit(key);
  if (lim.timeout !== opts.timeout || lim.minutes !== minutes) throw new Error(`stage-limits.ts says ${JSON.stringify(lim)} for ${key}; the table says ${minutes} minutes`);
  const lines = String(opts.brief).split('\n');
  const limitLines = lines.filter((l) => l.startsWith('Time limit:'));
  if (limitLines.length !== 1) throw new Error(`agent(${name}) brief has ${limitLines.length} "Time limit:" lines, wants exactly one`);
  if (!lines[0].startsWith('Seat:') || !lines[1].startsWith('Bar:') || lines[2] !== limitLines[0]) throw new Error(`agent(${name}) brief: the Time limit line must come third, after Seat and Bar; got ${JSON.stringify(lines.slice(0, 3))}`);
  if (limitLines[0] !== lim.line) throw new Error(`agent(${name}) time limit line is ${JSON.stringify(limitLines[0])}, stage-limits.ts builds ${JSON.stringify(lim.line)}`);
  if (!new RegExp(`^Time limit: ${minutes} minutes for this stage, with no extension\\. All ${minutes} were left when the stage started\\. No run-wide deadline shortens it\\.$`).test(limitLines[0])) throw new Error(`agent(${name}) time limit line lost its words: ${limitLines[0]}`);
}
function checkAgent(name, opts) {
  if (seenAgents.has(name)) throw new Error(`agent name used twice in one run (the journal is keyed by name): ${name}`);
  seenAgents.add(name);
  if (!opts || typeof opts !== 'object') throw new Error(`agent(${name}) needs options`);
  for (const key of Object.keys(opts)) if (!AGENT_OPTIONS.includes(key)) throw new Error(`agent(${name}) does not take \`${key}\``);
  if (!opts.thread) checkStageLimit(name, opts);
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
  if (schema && schema._opt !== undefined) { if (v === undefined) return undefined; return decodeReply(schema._opt, v, where); } // Schema.optionalKey: the key may be missing
  if (schema && schema._arr) { if (!Array.isArray(v)) fail1('expected an array'); return v.map((x, i) => decodeReply(schema._arr, x, `${where}[${i}]`)); }
  if (schema && typeof schema === 'object') {
    if (!v || typeof v !== 'object' || Array.isArray(v)) fail1(`expected an object, got ${Array.isArray(v) ? 'an array' : typeof v}`);
    const out = {};
    for (const k of Object.keys(schema)) { const d = decodeReply(schema[k], v[k], `${where}.${k}`); if (d !== undefined || !(schema[k] && schema[k]._opt !== undefined)) out[k] = d; }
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
  const findingText = allPass ? '' : rest.replace(/^[\s:.\-]+/, '');
  // An ordinary diff review's findings are an array (DiffReviewReturns): the text is one finding, and a pass has none.
  if (returns.findings && returns.findings._arr) return { verdict: allPass ? 'pass' : 'fail', findings: findingText ? [findingText] : [], notes: '', deferrals };
  return { verdict: allPass ? 'pass' : 'fail', findings: findingText, deferrals };
}

// What the run gets back: a failed turn on a thread that is gone, a scripted failure, or the scripted reply on a thread (new or continued).
function runAgent(name, opts) {
  agentCalls.push({ name, opts });
  if (script.agentReplay && Object.prototype.hasOwnProperty.call(script.agentReplay, name)) {
    agentCalls[agentCalls.length - 1].replayed = true;
    return JSON.parse(JSON.stringify(script.agentReplay[name]));
  }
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
  // The plan file change.ts names in the planner's brief (`Plan file: <path>`); '' when the brief has none (before #1581).
  const planFile = ((/^Plan file: (.+)$/m.exec(String(opts.brief || ''))) || [])[1] || '';
  let value = script.reply(name, opts, { worktreePath, planFile });
  // The planner's plan lives in the plan file (#1581). Unless a scenario writes it itself (script.manualPlanFile), the harness writes the reply there, as the planner would: a revise reply of 'VERDICT: PASS' becomes a distinct revised plan.
  if (!script.manualPlanFile && planFile && (name === 'explore-and-plan' || name.startsWith('revise-plan-')) && typeof value === 'string') {
    // A revise that answers with the default pass writes its own distinct plan (a summary and a body that names the turn), so the file changes and the revise is not `failed:unchanged`.
    const revisedPlan = name.startsWith('revise-plan-') && (value === 'VERDICT: PASS' || value === validPlan()) ? validPlan(`plan(${name})`) : value;
    fs.writeFileSync(planFile, revisedPlan, 'utf8');
  }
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
  const finished = { outcome: 'done', value, thread: { threadId: opts.thread ? opts.thread.threadId : `thr-${++threadSeq}` } };
  script.agentOutcomes[name] = JSON.parse(JSON.stringify(finished));
  return finished;
}

// T3 suspends a run on `agent` and `ask` by interrupting its fiber (`instance.suspended = true; fiber.interruptUnsafe(...)`), so a scenario sets `script.suspendAt(name)` true and the run stops there with this
// error: nothing after it runs, `Effect.ensuring` finalizers do, and `onEnd` does not (only a cancel calls it).
class Suspended extends Error {
  constructor(name) { super(`run suspended at ${name}`); this.suspended = true; }
}
const suspendsAt = (name) => typeof script.suspendAt === 'function' && script.suspendAt(name);
// While T3 runs a workflow's `onEnd` (the reserved "onEnd" step on a cancel) there is no run context: step, agent and ask are refused, as they are there.
let inOnEnd = false;
// The workflow and the run id that are executing now (the stand-in `ask` checks `kind` against the workflow's `asks` and records an open card against the run).
let curWorkflow = '';
let curRunId = '';
const noRunContext = (what) => { if (inOnEnd) throw new Error(`${what} was called inside onEnd, which has no run context`); };

const T3 = {
  workflow: (name, opts, body) => {
    if (typeof body !== 'function') throw new Error(`${name}: workflow body must be Effect.fn`);
    // the loader's own check: `asks` is { <kind>: "<non-empty label>" }
    if (opts && opts.asks !== undefined) {
      for (const [kind, label] of Object.entries(opts.asks)) if (typeof label !== 'string' || label.trim() === '') throw new Error(`${name}: asks.${kind} must be a non-empty string label`);
    }
    registered.push({ name, opts, body });
  },
  // T3's key-value store: a journaled step reads it (`yield* T3.store.entry(key, schema).get` is an Option). Outside a step it throws, as the real one does.
  store: {
    entry: (key, _schema) => ({
      get: mkYieldable(() => {
        if (!inStep) throw new Error(`T3.store.entry(${key}).get was called outside a step`);
        return script.store.has(key) ? Option.some(script.store.get(key)) : Option.none();
      }),
    }),
  },
  step: (name, _opts, eff) => {
    stepReturns[name] = _opts && _opts.returns; // the schema the code registered for this step, so a test can decode an old journal against it
    if (typeof eff === 'function') throw new Error(`step(${name}) received a function (Effect.fn) instead of an Effect (Effect.gen)`);
    if (!eff || eff._kind !== 'effect') throw new Error(`step(${name}) did not receive an Effect`);
    if (name === 'onEnd') throw new Error('"onEnd" is the name of the workflow\'s cleanup step. Name this step something else.');
    if (seenSteps.has(name)) throw new Error(`step name used twice in one run (the journal is keyed by name): ${name}`);
    seenSteps.add(name);
    return mkYieldable(() => {
      noRunContext(`step(${name})`);
      // `script.suspendStepAt` stops the run just BEFORE a step runs: it stands for a cancel that lands there (nothing in `change` suspends before plane-start; a real suspend is on agent or ask)
      if (typeof script.suspendStepAt === 'function' && script.suspendStepAt(name)) throw new Suspended(name);
      if (script.replayJournal && Object.prototype.hasOwnProperty.call(script.replayJournal, name)) return JSON.parse(JSON.stringify(script.replayJournal[name]));
      stepNames.push(name);
      inStep = true;
      const journal = (v) => { if (v !== undefined) script.journal[name] = JSON.parse(JSON.stringify(v)); return v; };
      try {
        const r = runEffectSync(eff);
        if (r && typeof r.then === 'function') return r.then(journal).finally(() => { inStep = false; });
        inStep = false;
        return journal(r);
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
  ask: (_name, _opts) => mkYieldable(() => {
    noRunContext(`ask(${_name})`);
    // T3 throws (the run pauses, no card opens) on a link that is not `{ label, url }` with a non-blank label and an http or https url; a stand-in must not see a workflow-only option either
    if (_opts && _opts.links !== undefined) {
      const okLink = (l) => { if (!l || typeof l.label !== 'string' || l.label.trim() === '' || typeof l.url !== 'string') return false; try { return ['http:', 'https:'].includes(new URL(l.url).protocol); } catch { return false; } };
      if (!Array.isArray(_opts.links) || !_opts.links.every(okLink)) throw new Error(`ask(${JSON.stringify(_name)})'s links are \`{ label, url }\`, each with an http or https url.`);
    }
    if (_opts && _opts.notify !== undefined) throw new Error(`ask(${_name}): unknown option notify (a workflow-only option: the wrapper must strip it)`);
    // the loader's own check: `kind` must be a key of the running workflow's `asks`
    const wf = curWorkflow ? registered.find((w) => w.name === curWorkflow) : null;
    if (wf && _opts && _opts.kind !== undefined && !(wf.opts.asks && Object.prototype.hasOwnProperty.call(wf.opts.asks, _opts.kind))) throw new Error(`ask(${_name}): kind ${JSON.stringify(_opts.kind)} is not a key of the workflow's asks`);
    if (suspendsAt(_name)) { script.openCards.push({ name: _name, opts: _opts, run: curRunId, askedAt: new Date().toISOString() }); throw new Suspended(_name); }
    asks.push({ name: _name, opts: _opts });
    if (script.beforeAsk) script.beforeAsk(_name);
    if (script.timeoutAsks.has(_name)) return Option.none();
    // T3 stamps who answered on the answer value: `answeredBy` is the TITLE of the signalling thread (script.threadTitles[env T3CODE_THREAD_ID], else 'Decision inbox: test') and `answeredAt` is the time.
    // Neither is caller-controlled: whatever a scripted or signalled answer says for them is dropped, as real T3 does.
    const stamp = (o) => ({ ...o, answeredBy: script.answeredBy(_name), answeredAt: new Date().toISOString() });
    // The stand-in delivers whatever a scenario scripts, including a bare string, null or array. Whether real T3 refuses those at signal time is an assumption, not probed; what was probed (T3 0.1.16) is a bad choice, a missing required reason and a non-JSON value.
    if (script.hasRawAnswer) { const raw = script.rawAnswer; return Option.some(raw && typeof raw === 'object' && !Array.isArray(raw) ? stamp(raw) : raw); }
    const a = script.answer(_name);
    return Option.some(stamp(a && typeof a === 'object' ? a : { choice: a, reason: script.reason(_name) }));
  }),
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
    for (const k of a[a.indexOf('--json') + 1].split(',')) {
      if (k in st.pr) out[k] = st.pr[k];
      else if (k === 'changedFiles') out[k] = Array.isArray(st.pr.files) ? st.pr.files.length : 0;
    }
    // same queue as the spawned stand-in above: keep the two in step
    if ('statusCheckRollup' in out && (st.rollupQueue || []).length) { out.statusCheckRollup = st.rollupQueue.shift(); save(); }
    // the head's check-runs route answers from the summary this read served (lastRollup), so the two views agree
    if ('statusCheckRollup' in out) { st.lastRollup = out.statusCheckRollup; save(); }
    return { code: 0, stdout: JSON.stringify(out) + '\n', stderr: '' };
  }
  if (a[0] === 'api') {
    const post = a.includes('-X') && a[a.indexOf('-X') + 1] === 'POST';
    const route = a.find((x) => x.startsWith('repos/')) || '';
    const graph = graphReply(st, a, route);
    if (graph !== undefined) return { code: 0, stdout: graph + '\n', stderr: '' };
    if (!post && /\/commits\/[0-9a-f]+\/statuses/.test(route)) return { code: 0, stdout: JSON.stringify(st.statuses) + '\n', stderr: '' };
    // the head's check runs (filter=all, one page): the summary's CheckRuns in the REST shape, read from lastRollup. It never touches rollupQueue and never saves.
    if (!post && /\/commits\/[0-9a-f]+\/check-runs(\?|$)/.test(route)) {
      const sha = route.match(/\/commits\/([0-9a-f]+)\//)[1];
      const src = st.lastRollup ?? st.pr.statusCheckRollup;
      const runs = (Array.isArray(src) ? src : []).filter((c) => c && typeof c === 'object' && !('state' in c) && !('context' in c)).map((c) => ({ name: String(c.name ?? ''), head_sha: sha, status: String(c.status ?? '').toLowerCase(), conclusion: c.conclusion ? String(c.conclusion).toLowerCase() : null, details_url: c.detailsUrl || null }));
      return { code: 0, stdout: JSON.stringify([{ total_count: runs.length, check_runs: runs }]) + '\n', stderr: '' };
    }
    if (!post && /\/pulls\/\d+\/files(\?|$)/.test(route)) {
      if (st.failFiles) return { code: 1, stdout: '', stderr: '' };
      if (st.moveHeadOnFiles) { st.pr.headRefOid = st.moveHeadOnFiles; save(); }
      if (st.moveBaseOnFiles) { st.pr.baseRefOid = st.moveBaseOnFiles; save(); }
      if (st.prFilesRaw !== undefined) return { code: 0, stdout: st.prFilesRaw + '\n', stderr: '' };
      const mapped = (Array.isArray(st.pr.files) ? st.pr.files : []).map((f) => ({ ...(f.filename !== undefined ? { filename: f.filename } : f.path !== undefined ? { filename: f.path } : {}), status: f.status ?? 'modified', ...(f.previous_filename !== undefined ? { previous_filename: f.previous_filename } : {}) }));
      const ps = st.filePageSize > 0 ? st.filePageSize : 0;
      const pages = ps ? Array.from({ length: Math.max(1, Math.ceil(mapped.length / ps)) }, (_, i) => mapped.slice(i * ps, (i + 1) * ps)) : [mapped];
      return { code: 0, stdout: JSON.stringify(a.includes('--slurp') ? pages : mapped) + '\n', stderr: '' };
    }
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
        return { code: 0, stdout: JSON.stringify({ sha: st.mergeCommit.sha, merged: true, message: 'Pull Request successfully merged' }) + '\n', stderr: '' };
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
// A standard call: only the options the workflows' own runners pass (timeout, encoding, maxBuffer, cwd, env), no input and no cwd, a timeout of at least a second or
// none, a maxBuffer of at least 64 KiB or none, and an env that carries a PATH. Anything else is a real launch. The in-process answers are all under 64 KiB.
const STANDARD_OPTS = ['timeout', 'encoding', 'maxBuffer', 'cwd', 'env'];
const plainCall = (o) => {
  if (!o) return true;
  if (Object.keys(o).some((k) => !STANDARD_OPTS.includes(k))) return false;
  if (o.encoding !== undefined && o.encoding !== 'utf8') return false;
  if (o.cwd !== undefined) return false;
  if (o.timeout !== undefined && !(o.timeout >= 1000)) return false;
  if (o.maxBuffer !== undefined && !(o.maxBuffer >= 65536)) return false;
  if (o.env !== undefined && (typeof o.env !== 'object' || typeof o.env.PATH !== 'string')) return false;
  return true;
};
// The kubectl stand-in's answer for the one call the stewards make: --kubeconfig F --request-timeout=20s -n NS get KIND,pods -o json. It does the
// stand-in's steps in order (permission, sentinel count and the command log line, then the fail file or the json). Any other call, or a namespace
// with no json or fail file (the stand-in would fail on cat), returns null, and the call is a real launch.
function kubectlPlan(args, opts) {
  if (!Array.isArray(args) || args.length !== 9 || args[0] !== '--kubeconfig' || args[2] !== '--request-timeout=20s' || args[3] !== '-n' || args[5] !== 'get' ||
      !/^[a-z]+,pods$/.test(args[6]) || args[7] !== '-o' || args[8] !== 'json') return null;
  const kc = args[1], ns = args[4];
  if (!/^[a-z0-9-]+$/.test(ns)) return null;
  const jsonFile = path.join(k8sDir, `${ns}.json`), failFile = path.join(k8sDir, `${ns}.fail`);
  if (!fs.existsSync(failFile) && !fs.existsSync(jsonFile)) return null;
  // An answer over maxBuffer makes the real execFile fail, so such a call goes real and logs nothing here.
  if (!fs.existsSync(failFile) && fs.statSync(jsonFile).size > (opts && opts.maxBuffer !== undefined ? opts.maxBuffer : 1048576)) return null;
  return () => {
    let mode = '';   // stat -c %a: the permission bits, as octal, or nothing when the file is missing
    try { mode = (fs.statSync(kc).mode & 0o7777).toString(8); } catch { /* missing */ }
    let count = '';   // grep -c: lines holding the sentinel, or nothing when the file cannot be read
    try { count = String(fs.readFileSync(kc, 'utf8').split('\n').filter((l) => l.includes(KUBECONFIG_SENTINEL)).length); } catch { /* unreadable */ }
    fs.appendFileSync(k8sCalls, `${ns} ${mode} ${kc} ${count}\n`);
    if (fs.existsSync(failFile)) return { code: 1, stdout: '', stderr: 'connection refused\n' };
    return { code: 0, stdout: fs.readFileSync(jsonFile, 'utf8'), stderr: '' };
  };
}
// The op stand-in's answer for an ordinary read: `read REF` with a plain REF, and the mode file exactly `ok` once trailing newlines are dropped, as the shell's $(cat) does.
// Fail, shim, a missing mode file or any other call returns null, and the call is a real launch.
function opPlan(args) {
  if (!Array.isArray(args) || args.length !== 2 || args[0] !== 'read' || typeof args[1] !== 'string' || !/^[A-Za-z0-9:\/._-]+$/.test(args[1])) return null;
  let mode = null;
  try { mode = fs.readFileSync(opMode, 'utf8').replace(/\n+$/, ''); } catch (e) { return null; }
  if (mode !== 'ok') return null;
  return () => {
    fs.appendFileSync(opCalls, args.join(' ') + '\n');
    return { code: 0, stdout: KUBECONFIG_SENTINEL + '\n', stderr: '' };
  };
}
// The session-cost stand-in (CHANGE_THREAD_USAGE_BIN) for `thread <id> --json`. Its modes hang and anything unknown stay real launches.
function usagePlan(args) {
  if (!Array.isArray(args) || args.length !== 3 || args[0] !== 'thread' || args[2] !== '--json') return null;
  const mode = fs.readFileSync(usageMode, 'utf8').trim();
  if (!['ok', 'gemini', 'fail', 'junk'].includes(mode)) return null;
  const id = args[1];
  return () => {
    fs.appendFileSync(usageCallsFile, args.join(' ') + '\n');
    if (mode === 'ok') return { code: 0, stdout: `{"schema":1,"thread":"${id}","requests":3,"models":["claude-sonnet-5-5"],"input_tokens":10,"output_tokens":20,"cache_read_tokens":100,"cache_write_5m_tokens":5,"cache_write_1h_tokens":7,"cost_usd":0.5,"advisor":{"requests":1,"input_tokens":1,"output_tokens":1,"cost_usd":0.25,"model":"m","priced":"analyze.advisor_cost"},"cost_total_usd":0.75,"by_rate":[{"rate_key":"claude-sonnet-5-5","requests":3,"input":10,"output":20,"cache_read":100,"cache_write_5m":5,"cache_write_1h":7,"cost_usd":0.5}],"child_threads":0,"subagent_files":0,"skipped":[],"incomplete":false,"last_write_age_s":9.5,"rates":"analyze.py RATES, list price"}\n`, stderr: '' };
    if (mode === 'gemini') return { code: 0, stdout: `{"schema":1,"thread":"${id}","usage":null,"reason":"provider-not-claude","skipped":[{"thread":"${id}","reason":"provider-not-claude"}]}\n`, stderr: '' };
    if (mode === 'fail') return { code: 1, stdout: '', stderr: 'boom\n' };
    return { code: 0, stdout: 'not json\n', stderr: '' };
  };
}
// The public stand-in gh (public_gh.js). The wrapper is checked by its exact text, so any other first PATH entry, or a changed wrapper, is not this stand-in.
const pubGhPath = path.resolve(path.dirname(process.argv[3]), 'public_gh.js');
const pubGh = require(pubGhPath);
function isPublicGhWrapper() {
  const first = (process.env.PATH || '').split(path.delimiter)[0];
  try { return fs.readFileSync(path.join(first, 'gh'), 'utf8') === `#!/bin/sh\nexec '${process.execPath}' '${pubGhPath}' "$@"\n`; } catch (e) { return false; }
}
// What the churn judge script prints and exits with for one queued word. The same answers the script itself gives.
function churnOut(word) {
  if (word === 'error') return { code: 1, stdout: '', stderr: 'error: HTTP 429 stub rate limit\n' };
  if (word === 'softerror') return { code: 0, stdout: JSON.stringify({ verdict: 'uncertain', summary: 'classifier-error: HTTP 429 stub', source: 'error' }) + '\n', stderr: '' };
  if (word === 'garbage') return { code: 0, stdout: 'hello\n', stderr: '' };
  return { code: 0, stdout: JSON.stringify({ verdict: word, summary: 'stub ' + word, source: 'stub' }) + '\n', stderr: '' };
}
// The shared stand-in gh's text as PRELUDE wrote it, before any scenario runs. The public wrapper's fallback answers in-process only while the file still matches it.
const ghSharedPath = path.join(ghDir, 'gh');
let ghSharedText = null;
try { ghSharedText = fs.readFileSync(ghSharedPath, 'utf8'); } catch (e) { ghSharedText = null; }
// The fallback guard for the public wrapper: the exact shared stand-in, the env it reads, a call shape with no stdin, and a PUB_GH_CFG the CLI would parse
// (answer() reads it before it falls back). Any doubt returns false, and the call is a real launch.
function pubGhFallbackOk(args, opts) {
  try {
    const env = (opts && opts.env) || process.env;
    if (!Array.isArray(args) || !args.every((x) => typeof x === 'string') || args.some((x) => x === '-' || /=@-$/.test(x))) return false;
    if (ghSharedText === null || env.PUB_GH_NEXT !== ghSharedPath || fs.readFileSync(ghSharedPath, 'utf8') !== ghSharedText) return false;
    if (env.GH_FAKE_STATE !== ghStatePath || env.GH_FAKE_CALLS !== ghCallsPath || env.PLANE_CALLS_FILE !== planeCallsFile) return false;
    if (typeof env.PUB_GH_CALLS !== 'string' || env.PUB_GH_CALLS === '' || env.PUB_GH_CALLS !== process.env.PUB_GH_CALLS) return false;
    if (typeof env.PUB_GH_CFG !== 'string' || env.PUB_GH_CFG !== process.env.PUB_GH_CFG) return false;
    JSON.parse(fs.readFileSync(env.PUB_GH_CFG, 'utf8'));
    return (env.PATH || '') === (process.env.PATH || '');
  } catch (e) { return false; }
}
// The quiet judge: the answers the quiet script gives for one input, with its two logs passed in. The script itself is this function plus a stdin wrapper (WATCHDOG_REST).
function quietJudge(cfg, inp, logCall, logRow) {
  const input = JSON.parse(inp);
  logCall({ ids: input.threads.map((t) => t.threadId), blob: inp });
  const row = (outcome, session) => logRow({ utc: new Date(cfg.now).toISOString(), action: 'quiet', rule: 'quiet-judge', outcome, session });
  if (cfg.crash) return { code: 1, stdout: '' };
  if (cfg.garbage) return { code: 0, stdout: 'not json' };
  const out = { verdicts: [], errors: [] };
  if (cfg.noKey) { row('error', null); return { code: 0, stdout: JSON.stringify(out) + '\n' }; }
  let inRow = 0;
  for (const t of input.threads) {
    if (cfg.failAll || (cfg.fail || []).includes(t.threadId)) { row('error', t.threadId); out.errors.push({ threadId: t.threadId, messageId: t.messageId, step: t.step }); if (++inRow >= 2) break; continue; }
    inRow = 0;
    const v = (cfg.verdicts || {})[t.threadId] || cfg.default || 'done';
    row(v, t.threadId); out.verdicts.push({ threadId: t.threadId, messageId: t.messageId, step: t.step, verdict: v });
  }
  return { code: 0, stdout: JSON.stringify(out) + '\n' };
}
// The quiet stand-in's paths and the exact texts it wrote (set in WATCHDOG_REST). Null until then, so no quiet call is answered in-process before that.
let _quietInproc = null;
const quietIntact = () => { try { return fs.readFileSync(_quietInproc.bin, 'utf8') === _quietInproc.wrapperText && fs.readFileSync(_quietInproc.scriptPath, 'utf8') === _quietInproc.scriptText; } catch (e) { return false; } };
// An in-process `quiet` call: stdin is buffered. On end the judge answers, unless the input is not a threads list or the clock is not usable; then the real script runs with that same input.
function quietInproc(bin, args, opts, cb, cfg) {
  let inp = '';
  let ended = false;
  let child = null;
  const finish = (c) => {
    if (ended) return;
    ended = true;
    if (c !== undefined) inp += String(c);
    setImmediate(() => {
      let input = null;
      try { input = JSON.parse(inp); } catch (e) { input = null; }
      const shaped = input !== null && typeof input === 'object' && Array.isArray(input.threads) && input.threads.every((t) => t !== null && typeof t === 'object');
      if (!shaped || !Number.isFinite(new Date(cfg.now).getTime())) {
        child = _realChildProcess.execFile(bin, args, opts, cb);
        child.stdin.on('error', () => {});
        child.stdin.end(inp);
        return;
      }
      const r = quietJudge(cfg, inp, (o) => fs.appendFileSync(_quietInproc.callsPath, JSON.stringify(o) + '\n'), (o) => fs.appendFileSync(_quietInproc.acLogPath, JSON.stringify(o) + '\n'));
      if (r.code === 0) return cb(null, r.stdout, '');
      return cb(Object.assign(new Error(`Command failed: ${bin} ${args.join(' ')}\n`), { code: r.code, killed: false }), r.stdout, '');
    });
  };
  return { stdin: { on() {}, write(c) { inp += String(c); return true; }, end(c) { finish(c); } }, on() {}, kill() { return child ? child.kill() : true; } };
}
// Startup reuse for the obligation store calls (the harness-only exception Main approved). A call of the staged launcher with exactly
// `open --json` or `store append` goes to one private helper per packed worker (tests/t3-workflows/obl_worker.mjs), which runs the same CLI
// operation through cli.ts storeCall, so only Node startup is reused. Every other call is a real launch: the first successful launch of each
// operation in this worker, init, edge, isolated, replacement, fault and ineligible calls, and any call the helper refuses before it dispatches.
// A call that fails, is cancelled or loses its reply after dispatch fails once and is never replayed, even an open after its log write.
// Each store call writes one record to this scenario's obl-reuse.jsonl when it settles; oblCrossCheck reads them before the scratch is removed.
//
// _inprocState.oblReuse keeps only the first-launch set (an operation joins it after a real launch succeeds with empty stderr) and a record
// counter. _inprocState.oblHelper is the packed worker's one helper. Neither holds a scenario value, a closure or a result.
const _oblCrypto = require('node:crypto');
const _oblReuse = (_inprocState.oblReuse ??= { seen: new Set(), seq: 0 });
_inprocState.oblHelperSeq ??= 0;
const OBL_REUSE_OPTS = new Set(['env', 'cwd', 'encoding', 'timeout', 'maxBuffer']);
const OBL_WORKER = path.join(wfDir, '../..', 'tests', 't3-workflows', 'obl_worker.mjs');
// Each record is written at settle. A record whose log is outside this scenario's scratch is counted as skipped-outside in scratch, in obl-skipped-outside.json
// beside obl-reuse.jsonl (the cross-check skips it). The file is created at zero with the first record, so a run with no skips shows an explicit zero. Nothing goes to stdout, stderr or the step summary.
function oblReuseRecord(r) {
  const dir = path.join(tmpState, 'agent-harness');
  const file = path.join(dir, 'obl-reuse.jsonl');
  fs.mkdirSync(dir, { recursive: true });
  _oblReuse.seq += 1;
  fs.appendFileSync(file, JSON.stringify(Object.assign({ worker: String(process.pid), seq: _oblReuse.seq }, r)) + '\n');
  const countFile = path.join(dir, 'obl-skipped-outside.json');
  const outside = !(typeof r.log === 'string' && r.log.startsWith(tmpRoot + path.sep));
  if (outside || !fs.existsSync(countFile)) {
    const n = fs.existsSync(countFile) ? JSON.parse(fs.readFileSync(countFile, 'utf8'))['skipped-outside'] : 0;
    fs.writeFileSync(countFile, JSON.stringify({ 'skipped-outside': n + (outside ? 1 : 0) }) + '\n');
  }
}
// The log a store call writes, resolved the way cli.ts resolves it: OBL_LOG against the call's cwd, else the state directory's obl.jsonl.
function oblResolvedLog(env, cwd) {
  if (env.OBL_LOG) return path.resolve(cwd, env.OBL_LOG);
  if (env.XDG_STATE_HOME) return path.join(path.resolve(cwd, env.XDG_STATE_HOME), 'agent-harness', 'obl.jsonl');
  return path.join(env.HOME, '.local', 'state', 'agent-harness', 'obl.jsonl');
}
function oblReuseManifest() {
  const repoDir = path.join(wfDir, '../..');
  const kernelRepo = path.join(repoDir, 'dot_local', 'share', 'agent-harness', 'obligation_kernel');
  const dig = (f) => _oblCrypto.createHash('sha256').update(fs.readFileSync(f)).digest('hex');
  const kernelHome = path.join('.local', 'share', 'agent-harness', 'obligation_kernel');
  return {
    cli: path.join(kernelRepo, 'cli.ts'),
    files: [{ home: path.join('.local', 'bin', 'obl'), mode: 0o700, sha256: dig(path.join(repoDir, 'dot_local', 'bin', 'executable_obl')) }]
      .concat(['cli.ts', 'kernel.ts', 'validate.ts'].map((f) => ({ home: path.join(kernelHome, f), sha256: dig(path.join(kernelRepo, f)) }))),
  };
}
// An idle helper keeps no event loop alive. It is referenced only while one request is in flight.
function oblPark(h) {
  for (const s of [h.child, h.child.stdin, h.child.stdout]) if (s && typeof s.unref === 'function') s.unref();
}
function oblUnpark(h) {
  for (const s of [h.child, h.child.stdin, h.child.stdout]) if (s && typeof s.ref === 'function') s.ref();
}
// One helper per packed worker. Its own listeners only pass each event to h.pending, the one call in flight. h.drop is the only way to end it.
function oblReuseStart() {
  const live = _inprocState.oblHelper;
  if (live && !live.dead) return live;
  // Started with no scratch env or cwd: each request carries its own env, home, cwd and stdin, so the helper keeps nothing from its start.
  const child = _realChildProcess.spawn(process.execPath, ['--experimental-strip-types', OBL_WORKER, JSON.stringify(oblReuseManifest())], { stdio: ['pipe', 'pipe', 'ignore'], detached: true, env: {}, cwd: path.parse(process.execPath).root });
  const h = { child, rl: null, pending: null, dead: false, drop: null };
  // The order matters: mark dead and clear pending and the packed worker's slot before killing, so a listener or a callback that runs during the kill sees no helper and no call.
  h.drop = (reason) => {
    if (h.dead) return;
    h.dead = true;
    const p = h.pending;
    h.pending = null;
    if (_inprocState.oblHelper === h) _inprocState.oblHelper = null;
    try { process.kill(-child.pid, 'SIGKILL'); } catch (e) { try { child.kill('SIGKILL'); } catch (e2) { /* already gone */ } }
    try { if (h.rl) h.rl.close(); } catch (e) { /* already closed */ }
    oblPark(h);
    if (p) p.fail(reason);
  };
  _inprocState.oblHelper = h;
  child.stdin.on('error', () => h.drop('pipe'));
  child.on('error', () => h.drop('helper-error'));
  child.on('exit', () => h.drop('helper-exited'));
  h.rl = require('node:readline').createInterface({ input: child.stdout, crlfDelay: Infinity });
  h.rl.on('line', (line) => { if (h.pending) h.pending.line(line); });
  h.rl.on('close', () => h.drop('lost'));
  oblPark(h);
  return h;
}
// The helper runs `node` from the call's PATH, so it may be used only when that `node` is the one running this harness.
function oblReuseNodeOk(pathEnv) {
  const want = fs.realpathSync(process.execPath);
  for (const d of String(pathEnv || '').split(path.delimiter)) {
    if (d === '') return false;
    const cand = path.join(d, 'node');
    let st = null;
    try { st = fs.statSync(cand); } catch (e) { st = null; }
    if (!st || !st.isFile() || (st.mode & 0o111) === 0) continue;
    return fs.realpathSync(cand) === want;
  }
  return false;
}
// The first native lock timing of this worker goes to the hosted job summary, when that summary is on: the lock path, its SHA-256 and the elapsed time.
function oblLockSummary(lock) {
  const file = process.env.GITHUB_STEP_SUMMARY;
  if (!file || _inprocState.oblLockSummary || !lock || lock.bin !== '/usr/bin/flock') return;
  _inprocState.oblLockSummary = true;
  const sha = _oblCrypto.createHash('sha256').update(fs.readFileSync(lock.bin)).digest('hex');
  fs.appendFileSync(file, `- native lock ${lock.bin}, sha256 ${sha}, elapsed ${Number(lock.ms).toFixed(3)} ms\n`);
}
// A call may use the helper only when every condition holds. Anything else is a real launch, decided before dispatch.
function oblReuseEligible(bin, args, opts) {
  if (!oblStagedHome || !oblStagedCanon || bin !== path.join(oblStagedHome, '.local', 'bin', 'obl') || !Array.isArray(args)) return false;
  const isOpen = args.length === 2 && args[0] === 'open' && args[1] === '--json';
  const isAppend = args.length === 2 && args[0] === 'store' && args[1] === 'append';
  if (!isOpen && !isAppend) return false;
  if (!opts || !opts.env || typeof opts.env !== 'object' || opts.env.HOME !== oblStagedHome) return false;
  if (!Object.keys(opts).every((k) => OBL_REUSE_OPTS.has(k))) return false;
  if (!Object.values(opts.env).every((v) => typeof v === 'string')) return false;
  if (Object.keys(opts.env).some((k) => k.startsWith('NODE_') && k !== 'NODE_VERSION')) return false;
  if (opts.encoding !== 'utf8') return false;
  if (opts.cwd !== undefined && (typeof opts.cwd !== 'string' || !path.isAbsolute(opts.cwd))) return false;
  if (opts.timeout !== undefined && !(opts.timeout === 0 || (Number.isFinite(opts.timeout) && opts.timeout > 0))) return false;
  if (opts.maxBuffer !== undefined && !(Number.isFinite(opts.maxBuffer) && opts.maxBuffer > 0)) return false;
  try { return fs.realpathSync(bin) === oblStagedCanon.bin; } catch (e) { return false; }
}
// A launch of the staged launcher that is not reused. It is recorded once, when it settles, as every store call is.
function oblRealExec(bin, args, opts, cb, issued) {
  const op = args.join(' ');
  const cwd = opts.cwd === undefined ? process.cwd() : opts.cwd;
  const log = oblResolvedLog(opts.env, cwd);
  return _realChildProcess.execFile(bin, args, opts, (err, so, se) => {
    oblReuseRecord({ action: opts.env.OBL_ACTION_ID, op, path: 'real', end: !err ? 'ok' : err.killed ? 'cancelled' : 'failed', issued, log, lock_bin: null, lock_ms: null });
    if (!err && se === '') _oblReuse.seen.add(op);
    if (typeof cb === 'function') cb(err, so, se);
  });
}
// The reused call. The stand-in child is an EventEmitter with a stdin. Its callback runs once, then 'exit' and then 'close', as on a real child.
function oblReuseExec(bin, args, opts, cb, issued) {
  const op = args.join(' ');
  const env = opts.env;
  const cwd = opts.cwd === undefined ? process.cwd() : opts.cwd;
  const actionId = env.OBL_ACTION_ID;
  const log = oblResolvedLog(env, cwd);
  const t0 = Date.now();
  const child = new (require('node:events'))();
  const killedErr = () => Object.assign(new Error(`Command failed: ${bin} ${args.join(' ')}`), { killed: true, code: null, signal: 'SIGTERM' });
  // An operation is reused only after its first real launch in this worker succeeded with empty stderr. Until then every call is real.
  const mayReuse = _oblReuse.seen.has(op);
  // `open --json` never reads stdin, so it is dispatched at once. `store append` is dispatched when its stdin ends, as a real child reads it.
  const waitsForStdin = args[0] === 'store';
  let finished = false;
  let cancelled = false;
  let ended = false;
  let mine = null;      // this call's helper request, while it is in flight
  let realChild = null; // the real launch, when the helper is not used
  let callTimer = null;
  const chunks = [];
  const settle = (err, so, se, end, lock) => {
    if (finished) return;
    finished = true;
    if (callTimer) { clearTimeout(callTimer); callTimer = null; }
    oblReuseRecord({ action: actionId, op, path: realChild ? 'real' : 'reused', end, issued, log, lock_bin: lock ? lock.bin : null, lock_ms: lock ? lock.ms : null });
    if (!err && se === '') _oblReuse.seen.add(op);
    const code = err ? (typeof err.code === 'number' ? err.code : null) : 0;
    const signal = err && err.signal ? err.signal : null;
    try { if (typeof cb === 'function') cb(err, so, se); } finally {
      child.emit('exit', code, signal);
      child.emit('close', code, signal);
    }
  };
  // The child deadline runs from the start of the call, even while stdin is open
  // or the scenario has paused the workflow timers.
  if (opts.timeout > 0) {
    callTimer = realSetTimeout(() => {
      callTimer = null;
      cancelled = true;
      if (mine && !finished) return mine.h.drop('cancelled');
      if (realChild) { realChild.kill('SIGTERM'); return settle(killedErr(), '', '', 'cancelled', null); }
      return settle(killedErr(), '', '', 'cancelled-pre', null);
    }, opts.timeout);
  }
  const realWith = (input) => {
    if (finished) return;
    const left = opts.timeout > 0 ? Math.max(1, opts.timeout - (Date.now() - t0)) : opts.timeout;
    realChild = _realChildProcess.execFile(bin, args, Object.assign({}, opts, { timeout: left }), (err, so, se) => settle(err, so, se, err ? (err.killed ? 'cancelled' : 'failed') : 'ok', null));
    // A broken stdin on this real child is reported through its exit status, as obligations.ts relies on.
    realChild.stdin.on('error', () => {});
    realChild.stdin.end(input);
  };
  const dispatch = (input) => {
    if (finished || cancelled) return;
    const req = { id: 'r' + String(++_inprocState.oblHelperSeq), bin, argv: args, stdin: input.toString('base64'), env: Object.assign({}, env), home: env.HOME, cwd };
    const line = JSON.stringify(req) + '\n';
    const busy = _inprocState.oblHelper && _inprocState.oblHelper.pending;
    if (!mayReuse || busy || Buffer.byteLength(line) > 1048576 || !oblReuseNodeOk(env.PATH)) return realWith(input);
    const h = oblReuseStart();
    const maxBuffer = opts.maxBuffer === undefined ? 1048576 : opts.maxBuffer;
    const p = { h, line: null, fail: null };
    p.line = (l) => {
      let r = null;
      try { r = JSON.parse(l); } catch (e) { r = null; }
      if (!r || r.id !== req.id) return h.drop('bad-reply');
      if (r.stage !== 'pre' && r.stage !== 'done' && r.stage !== 'post') return h.drop('bad-reply');
      h.pending = null;
      mine = null;
      oblPark(h);
      // Refused before dispatch: the helper ran nothing, so a real launch with the same stdin is allowed.
      if (r.stage === 'pre') return realWith(input);
      if (r.stage === 'post') return settle(Object.assign(new Error(`obl store call threw after it began: ${bin} ${args.join(' ')}`), { code: null, killed: false, signal: null }), '', '', 'post', null);
      oblLockSummary(r.lock);
      if (Buffer.byteLength(r.stdout) > maxBuffer) return settle(Object.assign(new Error(`stdout maxBuffer length exceeded: ${bin} ${args.join(' ')}`), { code: 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER' }), r.stdout, r.stderr, 'failed', r.lock);
      const err = r.code === 0 ? null : Object.assign(new Error(`Command failed: ${bin} ${args.join(' ')}\n${r.stderr}`), { code: r.code, killed: false, signal: null });
      return settle(err, r.stdout, r.stderr, err ? 'failed' : 'ok', r.lock);
    };
    p.fail = (reason) => {
      mine = null;
      const cancelledNow = reason === 'cancelled';
      settle(Object.assign(new Error(`obl store call ${cancelledNow ? 'cancelled' : 'lost'} after dispatch (${reason}): ${bin} ${args.join(' ')}`), cancelledNow ? { killed: true, code: null, signal: 'SIGTERM' } : { killed: true, code: null, signal: 'SIGKILL' }), '', '', cancelledNow ? 'cancelled' : 'lost', null);
    };
    h.pending = p;
    mine = p;
    oblUnpark(h);
    h.child.stdin.write(line);
  };
  child.stdin = {
    on() { return this; },
    write(c) { chunks.push(Buffer.isBuffer(c) ? c : Buffer.from(String(c), 'utf8')); return true; },
    end(c) {
      if (ended) return;
      ended = true;
      if (c !== undefined) chunks.push(Buffer.isBuffer(c) ? c : Buffer.from(String(c), 'utf8'));
      if (waitsForStdin) dispatch(Buffer.concat(chunks));
    },
  };
  child.kill = () => {
    cancelled = true;
    if (realChild) return realChild.kill();
    if (mine && !finished) { mine.h.drop('cancelled'); return true; }
    if (!finished) setImmediate(() => settle(killedErr(), '', '', 'cancelled-pre', null));
    return true;
  };
  if (!waitsForStdin) dispatch(Buffer.alloc(0));
  return child;
}
// Run once per scenario, before its scratch is removed (the exit listener at the top of this file). Every store call record must agree with the log it names.
// A breach writes OBL-CROSSCHECK-FAIL to stderr, and run_harness fails the test on that marker, so a hosted pass cannot hide a lost or duplicate action.
function oblCrossCheck() {
  const file = path.join(tmpState, 'agent-harness', 'obl-reuse.jsonl');
  if (!fs.existsSync(file)) return;
  const fail = (why) => console.error('OBL-CROSSCHECK-FAIL ' + why);
  const recs = fs.readFileSync(file, 'utf8').split('\n').filter((l) => l !== '').map((l) => JSON.parse(l));
  const counts = new Map(); // action id -> records
  for (const r of recs) {
    counts.set(r.action, (counts.get(r.action) || 0) + 1);
    if (r.end === 'post') return fail(`post action=${r.action} op=${r.op}`);
    if (counts.get(r.action) > 1) return fail(`two records for action=${r.action}`);
  }
  // The rows of each scratch log, read once each. A log outside this scenario's scratch is not read.
  const logs = new Map();
  const rowsOf = (log) => {
    if (!logs.has(log)) {
      const rows = new Map();
      if (fs.existsSync(log)) {
        for (const line of fs.readFileSync(log, 'utf8').split('\n')) {
          if (line === '') continue;
          let row = null;
          try { row = JSON.parse(line); } catch (e) { row = null; }
          if (row && typeof row.action_id === 'string') rows.set(row.action_id, (rows.get(row.action_id) || 0) + 1);
        }
      }
      logs.set(log, rows);
    }
    return logs.get(log);
  };
  // A record whose log is outside this scenario's scratch is skipped here. oblReuseRecord counts it as skipped-outside when it is written.
  const inScratch = (f) => typeof f === 'string' && f.startsWith(tmpRoot + path.sep);
  for (const r of recs) {
    if (!inScratch(r.log)) continue;
    const n = rowsOf(r.log).get(r.action) || 0;
    const ok = r.end === 'ok' ? n === 1 : r.end === 'cancelled-pre' ? n === 0 : ['failed', 'cancelled', 'lost'].includes(r.end) ? n <= 1 : false;
    if (!ok) return fail(`${r.end} action=${r.action} op=${r.op} rows=${n}`);
  }
  // A row with a harness prefix must have its record: no action is written without one.
  for (const rows of logs.values()) {
    for (const id of rows.keys()) {
      if (/^(open|init|store)-/.test(id) && !counts.has(id)) return fail(`row without a record action=${id}`);
    }
  }
  // On Linux every reused call locks with the native flock. Only a call that did not get to its lock may have none.
  if (process.platform === 'linux') {
    for (const r of recs) {
      if (r.path !== 'reused') continue;
      if (r.lock_bin !== null && r.lock_bin !== '/usr/bin/flock') return fail(`lock ${r.lock_bin} action=${r.action}`);
      if (r.lock_bin === null && r.end === 'ok') return fail(`no native lock action=${r.action}`);
    }
  }
}

// Per-scenario warm sqlite3 CLI reuse for watchdog scenarios only: keeps one real `sqlite3 -batch -noinit -bail :memory:` process
// per scenario for repeated ordinary read-only SELECT queries on private scratch databases under tmpRoot. Zero state is stored on _inprocState.
const SQLITE_HEADER = Buffer.from('SQLite format 3\0', 'utf8');
const SQLITE_OPTS = new Set(['timeout', 'encoding', 'maxBuffer', 'cwd', 'env']);
const sqliteSeen = new Set();
let sqliteWorker = null;
const sqliteStatsFile = process.env.T3_WF_SQLITE_STATS_FILE || '';
const sqliteStats = sqliteStatsFile ? {
  scenario,
  realLaunches: 0,
  warmCalls: 0,
  workerStarts: 0,
  workerPids: [],
  outcomes: {},
  skippedByReason: {},
} : null;
function recordSqliteOutcome(outcome) {
  if (!sqliteStats) return;
  sqliteStats.outcomes[outcome] = (sqliteStats.outcomes[outcome] || 0) + 1;
}
function recordSqliteSkip(reason) {
  if (!sqliteStats) return;
  sqliteStats.skippedByReason[reason] = (sqliteStats.skippedByReason[reason] || 0) + 1;
}
function sqliteOutcomeOf(err) {
  if (!err) return 'ok';
  if (err.code === 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER') return 'maxbuffer';
  if (err.killed) return 'timeout';
  return 'failed';
}
function writeSqliteStats() {
  if (!sqliteStats || !sqliteStatsFile) return;
  fs.mkdirSync(path.dirname(sqliteStatsFile), { recursive: true });
  fs.appendFileSync(sqliteStatsFile, JSON.stringify({ ...sqliteStats, familiesSeen: [...sqliteSeen] }) + '\n');
}
function isSqliteCallName(bin) {
  return typeof bin === 'string' && path.basename(bin).includes('sqlite3');
}
function sqliteDbPathEligible(dbPath) {
  if (typeof dbPath !== 'string' || !path.isAbsolute(dbPath) || !/^\/[A-Za-z0-9_./:@+-]+$/.test(dbPath)) return false;
  try {
    const realDb = fs.realpathSync(dbPath);
    if (!realDb.startsWith(tmpRootReal + path.sep)) return false;
    const st = fs.statSync(realDb);
    if (!st.isFile() || st.size < 100) return false;
    const fd = fs.openSync(realDb, 'r');
    try {
      const buf = Buffer.allocUnsafe(16);
      const n = fs.readSync(fd, buf, 0, 16, 0);
      return n === 16 && buf.equals(SQLITE_HEADER);
    } finally {
      fs.closeSync(fd);
    }
  } catch {
    return false;
  }
}
function sqliteEligibilityReason(bin, args, opts) {
  if (!isWatchdogScenario) return 'non-watchdog-scenario';
  if (!canonicalSqlite3 || typeof bin !== 'string' || path.basename(bin) !== 'sqlite3') return 'non-canonical-bin';
  if (!Array.isArray(args) || args.length !== 3 || args[0] !== '-readonly' || args[1] !== '-json' || typeof args[2] !== 'string') return 'unsupported-args';
  if (!opts || typeof opts !== 'object') return 'unsupported-opts';
  if (!Object.keys(opts).every((k) => SQLITE_OPTS.has(k))) return 'unsupported-opts';
  if (opts.encoding !== 'utf8') return 'unsupported-opts';
  if (opts.cwd !== undefined && (typeof opts.cwd !== 'string' || !path.isAbsolute(opts.cwd))) return 'unsupported-opts';
  if (opts.timeout !== undefined && !(Number.isFinite(opts.timeout) && opts.timeout >= 1000)) return 'short-timeout';
  if (opts.maxBuffer !== undefined && !(Number.isFinite(opts.maxBuffer) && opts.maxBuffer >= 65536)) return 'unsupported-opts';
  const callEnv = opts.env !== undefined ? opts.env : process.env;
  if (!callEnv || typeof callEnv !== 'object' || Array.isArray(callEnv)) return 'unsupported-env';
  if (typeof callEnv.PATH !== 'string') return 'unsupported-env';
  if (!Object.values(callEnv).every((v) => typeof v === 'string')) return 'unsupported-env';
  if (Object.keys(callEnv).some((k) => k.startsWith('SQLITE_'))) return 'sqlite-env';
  const homeDir = callEnv.HOME || os.homedir();
  try { if (!homeDir || fs.existsSync(path.join(homeDir, '.sqliterc'))) return 'sqliterc'; } catch { return 'sqliterc'; }
  let resolvedBin = null;
  if (bin === 'sqlite3') {
    resolvedBin = resolveExecutableOnPath('sqlite3', callEnv.PATH);
  } else if (bin.includes(path.sep)) {
    try {
      fs.accessSync(bin, fs.constants.X_OK);
      if (!fs.statSync(bin).isFile()) return 'non-canonical-bin';
      resolvedBin = fs.realpathSync(bin);
    } catch {
      return 'non-canonical-bin';
    }
  } else {
    return 'non-canonical-bin';
  }
  const pathSqlite3 = resolveExecutableOnPath('sqlite3', callEnv.PATH);
  if (resolvedBin !== canonicalSqlite3 || pathSqlite3 !== canonicalSqlite3) return 'non-canonical-bin';
  if (!sqliteDbPathEligible(args[2])) return 'bad-db';
  return null;
}
function sqliteQueryFamily(input) {
  if (typeof input !== 'string' || input.includes('\0')) return null;
  const m = /^\.timeout (0|[1-9]\d*)\n([\s\S]+)$/.exec(input);
  if (!m) return null;
  const timeoutCmdMs = Number(m[1]);
  if (!Number.isInteger(timeoutCmdMs) || timeoutCmdMs < 1 || timeoutCmdMs > 60000) return null;
  const sql = m[2].trim();
  if (!sql || !sql.startsWith('SELECT ')) return null;
  if (!sql.endsWith(';') || sql.indexOf(';') !== sql.length - 1) return null;
  if (sql.includes('--') || sql.includes('/*')) return null;
  if (/^\s*\./m.test(sql)) return null;
  let outside = '';
  let norm = '';
  let i = 0;
  while (i < sql.length) {
    const ch = sql[i];
    if (ch === "'") {
      i += 1;
      let closed = false;
      while (i < sql.length) {
        if (sql[i] === "'") {
          if (i + 1 < sql.length && sql[i + 1] === "'") {
            i += 2;
            continue;
          }
          i += 1;
          closed = true;
          break;
        }
        i += 1;
      }
      if (!closed) return null;
      outside += ' ';
      norm += "'?'";
    } else {
      outside += ch;
      norm += ch;
      i += 1;
    }
  }
  if (/\b(?:INSERT|UPDATE|DELETE|CREATE|DROP|ALTER|ATTACH|DETACH|PRAGMA|VACUUM|REINDEX|BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE|EXPLAIN|LOAD_EXTENSION)\b/i.test(outside)) return null;
  // Output-generating expressions can exceed maxBuffer regardless of the scratch file's size.
  // Leave them to execFile, including its partial stdout on overflow.
  if (/\b(?:printf|format|randomblob|zeroblob)\s*\(/i.test(outside)) return null;
  if (/\bREPLACE\b(?!\s*\()/i.test(outside)) return null;
  return norm
    .replace(/\s+/g, ' ')
    .replace(/\b\d+(?:\.\d+)?\b/g, '#')
    .replace(/\bIN\s*\(\s*(?:'\?'|#)(?:\s*,\s*(?:'\?'|#))*\s*\)/gi, 'IN (?)')
    .trim();
}
function normalizeWarmSqliteStderr(stderr, reqLineOffset, reqMaxLine) {
  let text = String(stderr || '');
  let substituted = false;
  if (text.includes('Error: unable to open database ')) {
    const lines = text.split('\n');
    const noticeIdx = lines.findIndex((l) => l.startsWith('Notice: using substitute in-memory database instead of '));
    if (noticeIdx !== -1) {
      substituted = true;
      text = noticeIdx > 0 ? lines.slice(0, noticeIdx).join('\n') + '\n' : '';
    }
  }
  text = text.replace(/^((?:Parse |Runtime )?[Ee]rror:? near line )(\d+)(:)/gm, (m, prefix, numStr, colon) => {
    const n = Number(numStr);
    if (reqLineOffset < n && n <= reqMaxLine) return `${prefix}${n - reqLineOffset}${colon}`;
    return m;
  });
  return { stderr: text, substituted };
}
function hasBufSentinelAtEnd(chunks, totalBytes, markerBuf) {
  const mLen = markerBuf.length;
  if (totalBytes < mLen) return false;
  const need = totalBytes > mLen ? mLen + 1 : mLen;
  const tail = Buffer.allocUnsafe(need);
  let pos = need;
  for (let i = chunks.length - 1; i >= 0 && pos > 0; i -= 1) {
    const c = chunks[i];
    const take = Math.min(c.length, pos);
    c.copy(tail, pos - take, c.length - take, c.length);
    pos -= take;
  }
  if (totalBytes > mLen && tail[0] !== 10) return false;
  const start = totalBytes > mLen ? 1 : 0;
  return tail.compare(markerBuf, 0, mLen, start, start + mLen) === 0;
}
function parkSqliteWorker(w) {
  for (const s of [w.child, w.child.stdin, w.child.stdout, w.child.stderr]) {
    if (s && typeof s.unref === 'function') s.unref();
  }
}
function unparkSqliteWorker(w) {
  for (const s of [w.child, w.child.stdin, w.child.stdout, w.child.stderr]) {
    if (s && typeof s.ref === 'function') s.ref();
  }
}
function closeSqliteWorker() {
  const w = sqliteWorker;
  sqliteWorker = null;
  if (!w || w.dead) return;
  w.dead = true;
  w.pending = null;
  try { w.child.stdin.end(); } catch {}
  try { w.child.kill('SIGKILL'); } catch {}
  parkSqliteWorker(w);
}
function startSqliteWorker(pathEnv) {
  if (sqliteWorker && !sqliteWorker.dead) return sqliteWorker;
  const child = _realChildProcess.spawn(canonicalSqlite3, ['-batch', '-noinit', '-bail', ':memory:'], {
    stdio: ['pipe', 'pipe', 'pipe'],
    env: { PATH: pathEnv },
    cwd: path.parse(process.execPath).root,
  });
  if (sqliteStats) {
    sqliteStats.workerStarts += 1;
    if (typeof child.pid === 'number') sqliteStats.workerPids.push(child.pid);
  }
  const w = { child, stdinLines: 0, pending: null, dead: false, drop: null };
  sqliteWorker = w;
  w.drop = (reason) => {
    if (w.dead) return;
    w.dead = true;
    const p = w.pending;
    w.pending = null;
    if (sqliteWorker === w) sqliteWorker = null;
    try { child.stdin.end(); } catch {}
    try { child.kill('SIGKILL'); } catch {}
    parkSqliteWorker(w);
    if (p && !p.settled) p.onDrop(reason);
  };
  child.stdout.on('data', (chunk) => {
    const p = w.pending;
    if (!p || p.settled) return;
    const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
    p.outChunks.push(buf);
    p.outBytes += buf.length;
    if (p.outBytes > p.maxBuffer + p.outMarkerBuf.length) {
      w.drop('maxbuffer-stdout');
      return;
    }
    if (!p.outDone && hasBufSentinelAtEnd(p.outChunks, p.outBytes, p.outMarkerBuf)) {
      p.outDone = true;
      p.maybeFinish();
    }
  });
  child.stderr.on('data', (chunk) => {
    const p = w.pending;
    if (!p || p.settled) return;
    const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
    p.errChunks.push(buf);
    p.errBytes += buf.length;
    if (p.errBytes > p.maxBuffer + p.errMarkerBuf.length) {
      w.drop('maxbuffer-stderr');
      return;
    }
    if (!p.errDone && hasBufSentinelAtEnd(p.errChunks, p.errBytes, p.errMarkerBuf)) {
      p.errDone = true;
      p.maybeFinish();
    }
  });
  child.stdin.on('error', () => w.drop('pipe'));
  child.on('error', () => w.drop('worker-error'));
  child.on('close', (code, signal) => {
    if (w.dead) return;
    w.dead = true;
    const p = w.pending;
    w.pending = null;
    if (sqliteWorker === w) sqliteWorker = null;
    parkSqliteWorker(w);
    if (p && !p.settled) p.onClose(code, signal);
  });
  parkSqliteWorker(w);
  return w;
}
function sqliteRealExec(bin, args, opts, cb, reason) {
  if (sqliteStats) {
    sqliteStats.realLaunches += 1;
    if (reason) recordSqliteSkip(reason);
  }
  if (typeof cb !== 'function') return _realChildProcess.execFile(bin, args, opts, cb);
  return _realChildProcess.execFile(bin, args, opts, (err, so, se) => {
    recordSqliteOutcome(sqliteOutcomeOf(err));
    cb(err, so, se);
  });
}
function sqliteReuseExec(bin, args, opts, cb) {
  const dbPath = args[2];
  const callEnv = opts.env !== undefined ? opts.env : process.env;
  const maxBuffer = opts.maxBuffer === undefined ? 1048576 : opts.maxBuffer;
  const t0 = Date.now();
  const EventEmitter = require('node:events');
  const child = new EventEmitter();
  const stdinEmitter = new EventEmitter();
  const killedErr = () => Object.assign(new Error(`Command failed: ${bin} ${args.join(' ')}\n`), { killed: true, code: null, signal: 'SIGTERM' });
  const maxBufErr = (stream) => Object.assign(new RangeError(`${stream} maxBuffer length exceeded`), { code: 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER' });
  let finished = false;
  let cancelled = false;
  let ended = false;
  let mine = null;
  let realChild = null;
  let callTimer = null;
  const chunks = [];
  const settle = (err, so, se, outcome) => {
    if (finished) return;
    finished = true;
    if (callTimer) { clearTimeout(callTimer); callTimer = null; }
    recordSqliteOutcome(outcome);
    const code = err ? (typeof err.code === 'number' ? err.code : null) : 0;
    const signal = err && err.signal ? err.signal : null;
    try { cb(err, so, se); } finally {
      child.emit('exit', code, signal);
      child.emit('close', code, signal);
    }
  };
  if (opts.timeout > 0) {
    callTimer = realSetTimeout(() => {
      callTimer = null;
      cancelled = true;
      if (mine && !finished) { mine.w.drop('timeout'); return; }
      if (realChild) { realChild.kill('SIGTERM'); return settle(killedErr(), '', '', 'timeout'); }
      return settle(killedErr(), '', '', 'timeout');
    }, opts.timeout);
  }
  const realWith = (inputBuf, reason, family) => {
    if (finished || cancelled) return;
    if (callTimer) { clearTimeout(callTimer); callTimer = null; }
    if (sqliteStats) {
      sqliteStats.realLaunches += 1;
      recordSqliteSkip(reason);
    }
    const left = opts.timeout > 0 ? Math.max(1, opts.timeout - (Date.now() - t0)) : opts.timeout;
    const nextOpts = opts.timeout > 0 ? Object.assign({}, opts, { timeout: left }) : opts;
    realChild = _realChildProcess.execFile(bin, args, nextOpts, (err, so, se) => {
      if (!err && se === '' && family !== null) sqliteSeen.add(family);
      settle(err, so, se, sqliteOutcomeOf(err));
    });
    realChild.stdin.on('error', () => {});
    realChild.stdin.end(inputBuf);
  };
  const dispatch = (inputBuf) => {
    if (finished || cancelled) return;
    const inputStr = inputBuf.toString('utf8');
    const family = sqliteQueryFamily(inputStr);
    if (!family) return realWith(inputBuf, 'uncertain-sql', null);
    if (!sqliteSeen.has(family)) return realWith(inputBuf, 'first-call-family', family);
    if (sqliteWorker && sqliteWorker.pending) return realWith(inputBuf, 'worker-busy', family);
    if (!sqliteDbPathEligible(dbPath)) return realWith(inputBuf, 'bad-db', family);
    let w;
    try {
      w = startSqliteWorker(callEnv.PATH);
    } catch {
      return realWith(inputBuf, 'spawn-error', family);
    }
    if (sqliteStats) sqliteStats.warmCalls += 1;
    const outSentinel = '__T3_SQLITE_OUT_' + _oblCrypto.randomUUID() + '__';
    const errSentinel = '__T3_SQLITE_ERR_' + _oblCrypto.randomUUID() + '__';
    const outMarkerBuf = Buffer.from(outSentinel + '\n', 'utf8');
    const errMarkerBuf = Buffer.from(errSentinel + '\n', 'utf8');
    const bodyLines = inputStr.endsWith('\n') ? inputStr : inputStr + '\n';
    const payload = `.mode json\n.open --readonly ${dbPath}\n${bodyLines}.open :memory:\n.once stderr\n.print ${errSentinel}\n.print ${outSentinel}\n`;
    const reqLineOffset = w.stdinLines + 2;
    const bodyLineCount = (bodyLines.match(/\n/g) || []).length;
    const reqMaxLine = reqLineOffset + bodyLineCount;
    w.stdinLines += (payload.match(/\n/g) || []).length;
    const p = {
      w,
      bin,
      args,
      maxBuffer,
      outMarkerBuf,
      errMarkerBuf,
      reqLineOffset,
      reqMaxLine,
      outChunks: [],
      errChunks: [],
      outBytes: 0,
      errBytes: 0,
      outDone: false,
      errDone: false,
      settled: false,
      maybeFinish: null,
      onDrop: null,
      onClose: null,
    };
    p.maybeFinish = () => {
      if (p.settled || !p.outDone || !p.errDone) return;
      const outLen = p.outBytes - p.outMarkerBuf.length;
      const errLen = p.errBytes - p.errMarkerBuf.length;
      if (outLen > p.maxBuffer) { w.drop('maxbuffer-stdout'); return; }
      if (errLen > p.maxBuffer) { w.drop('maxbuffer-stderr'); return; }
      p.settled = true;
      w.pending = null;
      mine = null;
      const outText = Buffer.concat(p.outChunks, p.outBytes).subarray(0, outLen).toString('utf8');
      const errText = Buffer.concat(p.errChunks, p.errBytes).subarray(0, errLen).toString('utf8');
      if (errText === '') {
        parkSqliteWorker(w);
        return settle(null, outText, '', 'ok');
      }
      // Fail closed on any non-empty stderr (e.g. .open fallback to substitute :memory:): kill worker, discard stdout, normalize stderr, never replay.
      w.drop('nonempty-stderr');
      const norm = normalizeWarmSqliteStderr(errText, p.reqLineOffset, p.reqMaxLine);
      return settle(Object.assign(new Error(`Command failed: ${bin} ${args.join(' ')}\n${norm.stderr}`), { code: 1, killed: false, signal: null }), '', norm.stderr, 'failed');
    };
    // A regular read can still grow after the file is replaced. Keep the output
    // execFile would return up to the limit, never the protocol markers.
    const overflow = (stream) => {
      const data = stream === 'stdout' ? p.outChunks : p.errChunks;
      const prefix = Buffer.concat(data, p.maxBuffer).toString('utf8');
      return settle(maxBufErr(stream), stream === 'stdout' ? prefix : '', stream === 'stderr' ? prefix : '', 'maxbuffer');
    };
    p.onDrop = (reason) => {
      if (p.settled) return;
      p.settled = true;
      mine = null;
      if (reason === 'maxbuffer-stdout') return overflow('stdout');
      if (reason === 'maxbuffer-stderr') return overflow('stderr');
      if (reason === 'timeout' || reason === 'cancelled') return settle(killedErr(), '', '', reason);
      return settle(Object.assign(new Error(`Command failed: ${bin} ${args.join(' ')}\n`), { code: 1, killed: false, signal: null }), '', '', 'failed');
    };
    p.onClose = (code, signal) => {
      if (p.settled) return;
      p.settled = true;
      mine = null;
      let outLen = p.outBytes;
      let errLen = p.errBytes;
      if (hasBufSentinelAtEnd(p.outChunks, p.outBytes, p.outMarkerBuf)) outLen -= p.outMarkerBuf.length;
      if (hasBufSentinelAtEnd(p.errChunks, p.errBytes, p.errMarkerBuf)) errLen -= p.errMarkerBuf.length;
      if (outLen > p.maxBuffer) return overflow('stdout');
      if (errLen > p.maxBuffer) return overflow('stderr');
      const rawOut = Buffer.concat(p.outChunks, p.outBytes).subarray(0, outLen).toString('utf8');
      const rawErr = Buffer.concat(p.errChunks, p.errBytes).subarray(0, errLen).toString('utf8');
      const norm = normalizeWarmSqliteStderr(rawErr, p.reqLineOffset, p.reqMaxLine);
      const finalOut = norm.substituted ? '' : rawOut;
      const exitCode = (typeof code === 'number' && code !== 0) ? code : 1;
      return settle(Object.assign(new Error(`Command failed: ${bin} ${args.join(' ')}\n${norm.stderr}`), { code: exitCode, killed: false, signal: signal || null }), finalOut, norm.stderr, 'failed');
    };
    w.pending = p;
    mine = p;
    unparkSqliteWorker(w);
    try {
      w.child.stdin.write(payload);
    } catch {
      w.drop('pipe');
    }
  };
  stdinEmitter.write = (c, enc, wcb) => {
    if (typeof enc === 'function') { wcb = enc; enc = undefined; }
    if (c !== undefined) chunks.push(Buffer.isBuffer(c) ? c : Buffer.from(String(c), enc || 'utf8'));
    if (typeof wcb === 'function') wcb();
    return true;
  };
  stdinEmitter.end = (c, enc, ecb) => {
    if (typeof c === 'function') { ecb = c; c = undefined; enc = undefined; }
    else if (typeof enc === 'function') { ecb = enc; enc = undefined; }
    if (ended) { if (typeof ecb === 'function') ecb(); return stdinEmitter; }
    ended = true;
    if (c !== undefined) chunks.push(Buffer.isBuffer(c) ? c : Buffer.from(String(c), enc || 'utf8'));
    if (typeof ecb === 'function') ecb();
    dispatch(Buffer.concat(chunks));
    return stdinEmitter;
  };
  child.stdin = stdinEmitter;
  child.kill = () => {
    cancelled = true;
    if (realChild) return realChild.kill();
    if (mine && !finished) { mine.w.drop('cancelled'); return true; }
    if (!finished) setImmediate(() => settle(killedErr(), '', '', 'cancelled'));
    return true;
  };
  return child;
}

// Calls of the staged launcher get an action id here. Each one is reused or launched for real, and is recorded once. Every other call is unchanged.
function _wrappedExecFile(bin, args, opts, cb) {
  if (typeof opts === 'function') { cb = opts; opts = {}; }
  const useInproc = process.env.CI_OLD_SUITE !== '1' && process.env.T3_WF_NODE_ISOLATED !== '1';
  if (oblStagedHome && bin === path.join(oblStagedHome, '.local', 'bin', 'obl') && Array.isArray(args)) {
    // Every call of the staged launcher gets an action id. An open and a direct store init always get a fresh one, even when the caller gave one.
    // A store append keeps the id it was given, and gets a fresh one only when it has none.
    const env = Object.assign({}, opts && opts.env ? opts.env : process.env);
    const keepsId = args.length === 2 && args[0] === 'store' && args[1] === 'append' && !!env.OBL_ACTION_ID;
    if (!keepsId) env.OBL_ACTION_ID = (args[0] === 'open' ? 'open' : args[1] === 'init' ? 'init' : 'store') + '-' + _oblCrypto.randomUUID();
    const callOpts = Object.assign({}, opts, { env });
    if (useInproc && typeof cb === 'function' && oblReuseEligible(bin, args, callOpts)) return oblReuseExec(bin, args, callOpts, cb, !keepsId);
    return oblRealExec(bin, args, callOpts, cb, !keepsId);
  }
  const isSqliteCall = isSqliteCallName(bin);
  if (!useInproc || typeof cb !== 'function') {
    if (isSqliteCall && sqliteStats) return sqliteRealExec(bin, args, opts, cb, !useInproc ? 'isolated' : 'no-callback');
    return _realChildProcess.execFile(bin, args, opts, cb);
  }
  if (isSqliteCall || (canonicalSqlite3 && bin === canonicalSqlite3)) {
    const sqliteSkip = sqliteEligibilityReason(bin, args, opts);
    if (sqliteSkip !== null) return sqliteRealExec(bin, args, opts, cb, sqliteSkip);
    return sqliteReuseExec(bin, args, opts, cb);
  }
  if (useInproc && typeof cb === 'function') {
    // The public stand-in gh (test_merge_gate_public_patch.py, PUB_GH_CFG set): its PATH wrapper is first on PATH, so the ghDir check below misses it. The first
    // call per worker is real. A routed call (repository, compare, compare-diff) is answered by public_gh.js in-process, logged to PUB_GH_CALLS as its CLI logs it.
    // Any other call, or a call with input or a short timeout, stays real.
    if (bin === 'gh' && process.env.PUB_GH_CFG && plainCall(opts) && isPublicGhWrapper() && pubGh.routeOf(args)) {
      if (!_inprocState.pubgh) { _inprocState.pubgh = true; return _realChildProcess.execFile(bin, args, opts, cb); }
      // A diff answer over maxBuffer makes the real execFile fail, so that call goes real before anything is logged or moved.
      if (pubGh.routeOf(args) === 'compare-diff') {
        let big = false;
        try { const c = JSON.parse(fs.readFileSync(process.env.PUB_GH_CFG, 'utf8')); big = typeof c.patch === 'string' && Buffer.byteLength(c.patch) > ((opts && opts.maxBuffer) || 1048576); } catch (e) { big = true; }
        if (big) return _realChildProcess.execFile(bin, args, opts, cb);
      }
      fs.appendFileSync(process.env.PUB_GH_CALLS, JSON.stringify(args) + '\n');
      setImmediate(() => {
        let ans;
        try { ans = pubGh.answer(args, process.env); } catch (e) { ans = { code: 1, stdout: '', stderr: String(e && e.message) + '\n' }; }
        if (ans.code === 0) return cb(null, ans.stdout, ans.stderr);
        return cb(Object.assign(new Error(`Command failed: ${bin} ${args.join(' ')}\n${ans.stderr}`), { code: ans.code, killed: false }), ans.stdout, ans.stderr);
      });
      return { stdin: { on() {}, write() { return true; }, end() {} }, kill() { return true; } };
    }
    // The public wrapper's fallback: a call public_gh.js does not route goes on to the shared stand-in gh. The first call per worker is real. After that, the same logs
    // and state changes happen in-process, in the CLI's order: PUB_GH_CALLS first, then the stand-in's own log and state (_runFakeGhInproc). Anything not exactly known is real.
    if (bin === 'gh' && process.env.PUB_GH_CFG && plainCall(opts) && isPublicGhWrapper() && pubGh.routeOf(args) === null && pubGhFallbackOk(args, opts)) {
      if (!_inprocState.pubghNext) { _inprocState.pubghNext = true; return _realChildProcess.execFile(bin, args, opts, cb); }
      fs.appendFileSync(process.env.PUB_GH_CALLS, JSON.stringify(args) + '\n');
      setImmediate(() => {
        let r;
        try { r = _runFakeGhInproc(args); } catch (e) { r = { code: 1, stdout: '', stderr: String(e && e.message) + '\n' }; }
        const code = r.code === null || r.code === undefined ? 1 : r.code;
        if (code === 0) return cb(null, r.stdout, r.stderr);
        return cb(Object.assign(new Error(`Command failed: ${bin} ${args.join(' ')}\n${r.stderr}`), { code, killed: false }), r.stdout, r.stderr);
      });
      return { stdin: { on() {}, write() { return true; }, end() {} }, kill() { return true; } };
    }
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
        if (mode === 'unavailable') return { code: 4, stdout: '', stderr: 'comment-sync: gh api failed: HTTP 503\n' };
        return { code: 0, stdout: '', stderr: '' };
      });
    }
    if (bin === vouchBinFake) {
      if (!_inprocState.vouch) { _inprocState.vouch = true; return _realChildProcess.execFile(bin, args, opts, cb); }
      return _asyncReply(cb, () => {
        fs.appendFileSync(vouchCallsFile, args.filter((a) => a !== '--json').join(' ') + '\n');
        const mode = fs.readFileSync(vouchMode, 'utf8').trim();
        if (args[0] !== 'verify') return { code: 2, stdout: '', stderr: '' };
        if (args.includes('--json')) {
          const file = args[args.length - 1];
          const answer = (state, level, signOff, code) => ({ code, stdout: JSON.stringify({ file, state, level, failed: [], lacking: [], sign_off: signOff }) + '\n', stderr: '' });
          if (mode === 'ok') return answer('passed', 'sign-off', true, 0);
          if (mode === 'lowered') return answer('lowered', 'read-only', false, 0);
          if (mode === 'answer') return answer('passed', 'answer', false, 0);
          return { ...answer('failed', 'sign-off', false, 1), stderr: 'vouch: not passed\n' };
        }
        if (mode === 'ok') return { code: 0, stdout: `${args[1]}: passed at level sign-off\n`, stderr: '' };
        if (mode === 'lowered') return { code: 0, stdout: `${args[1]}: let out at a lowered level read-only (from sign-off) by x: y\n`, stderr: '' };
        if (mode === 'answer') return { code: 0, stdout: `${args[1]}: passed at level answer\n`, stderr: '' };
        return { code: 1, stdout: '', stderr: 'vouch: not passed\n' };
      });
    }
    if (bin === intentBin && args[0] === 'pragmatism') return _realChildProcess.execFile(bin, args, opts, cb);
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
        if (mode === 'refused-then-pass') {
          const nFile = path.join(intentCapture, 'n');
          const seen = fs.existsSync(nFile) ? Number(fs.readFileSync(nFile, 'utf8')) : 0;
          fs.writeFileSync(nFile, String(seen + 1));
          if (seen === 0) return { code: 2, stdout: '', stderr: 'agent-check [intent-preservation / playbook:cd5df9fd]: flagged (confidence=0.96, model=m); disable with agent-check mode intent-preservation off\n' };
          return { code: 0, stdout: 'intent-preservation: pass\n', stderr: '' };
        }
        if (mode === 'refused-then-error') {
          const nFile = path.join(intentCapture, 'n');
          const seen = fs.existsSync(nFile) ? Number(fs.readFileSync(nFile, 'utf8')) : 0;
          fs.writeFileSync(nFile, String(seen + 1));
          if (seen === 0) return { code: 2, stdout: '', stderr: 'agent-check [intent-preservation / playbook:cd5df9fd]: flagged (confidence=0.96, model=m); disable with agent-check mode intent-preservation off\n' };
          return { code: 1, stdout: '', stderr: '' };
        }
        if (mode === 'error-why') return { code: 0, stdout: 'intent-preservation: error-let-through\n', stderr: 'error: ERR-SENTINEL upstream 503\n' };
        if (mode === 'error-then-pass') {
          const nFile = path.join(intentCapture, 'n');
          const seen = fs.existsSync(nFile) ? Number(fs.readFileSync(nFile, 'utf8')) : 0;
          fs.writeFileSync(nFile, String(seen + 1));
          if (seen === 0) return { code: 0, stdout: 'intent-preservation: error-let-through\n', stderr: 'error: ERR-SENTINEL upstream 503\n' };
          return { code: 0, stdout: 'intent-preservation: pass\n', stderr: '' };
        }
        if (mode === 'refused-named') return { code: 2, stdout: '', stderr: `${NAMED_LINE1}\n${NAMED_LINE2}\n` };
        if (mode === 'refused-named-then-pass' || mode === 'refused-named-then-refused') {
          const nFile = path.join(intentCapture, 'n');
          const seen = fs.existsSync(nFile) ? Number(fs.readFileSync(nFile, 'utf8')) : 0;
          fs.writeFileSync(nFile, String(seen + 1));
          if (seen === 0) return { code: 2, stdout: '', stderr: `${NAMED_LINE1}\n${NAMED_LINE2}\n` };
          return mode === 'refused-named-then-pass' ? { code: 0, stdout: 'intent-preservation: pass\n', stderr: '' } : { code: 2, stdout: '', stderr: `${PLAIN_LINE1}\n` };
        }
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
    if (bin === usageStandIn && plainCall(opts) && fs.readFileSync(usageStandIn, 'utf8') === '#!/bin/sh\n' + usageBody + '\n') {
      if (!_inprocState.cost) { _inprocState.cost = true; return _realChildProcess.execFile(bin, args, opts, cb); }
      const plan = usagePlan(args);
      if (plan) return _asyncReply(cb, plan);
    }
    // The t3 recorder (ASK_OWNER_T3_BIN) for `thread send <id> -`: the message comes on stdin. The first call per worker is real; the rest log and exit as the script does.
    if (bin === t3Path && plainCall(opts) && Array.isArray(args) && args.length === 4 && args[0] === 'thread' && args[1] === 'send' && args[3] === '-' &&
        fs.readFileSync(t3Path, 'utf8') === t3Text) {
      if (!_inprocState.t3) { _inprocState.t3 = true; return _realChildProcess.execFile(bin, args, opts, cb); }
      let inp = '';
      let ended = false;
      const finish = (c) => {
        if (ended) return;
        ended = true;
        if (c !== undefined) inp += String(c);
        setImmediate(() => {
          fs.appendFileSync(t3SendLog, JSON.stringify({ args, stdin: inp }) + '\n');
          if (fs.readFileSync(t3SendMode, 'utf8') === 'ok') return cb(null, '', '');
          return cb(Object.assign(new Error(`Command failed: ${bin} ${args.join(' ')}\n`), { code: 1, killed: false }), '', '');
        });
      };
      return { stdin: { on() {}, write(c) { inp += String(c); }, end(c) { finish(c); } }, kill() { return true; } };
    }
    // The churn judge (CHANGE_CHURN_BIN) for `churn`: the round JSON comes on stdin, and the queue is used up in order, as the script does.
    if (bin === churnPath && plainCall(opts) && Array.isArray(args) && args.length === 1 && args[0] === 'churn' &&
        fs.readFileSync(churnPath, 'utf8') === churnText) {
      if (!_inprocState.churn) { _inprocState.churn = true; return _realChildProcess.execFile(bin, args, opts, cb); }
      let inp = '';
      let ended = false;
      const finish = (c) => {
        if (ended) return;
        ended = true;
        if (c !== undefined) inp += String(c);
        setImmediate(() => {
          fs.appendFileSync(churnCalls, JSON.stringify({ args, input: inp }) + '\n');
          const q = fs.readFileSync(churnQueue, 'utf8').split('\n').filter(Boolean);
          const word = q.length ? q.shift() : fs.readFileSync(churnDefault, 'utf8').trim();
          fs.writeFileSync(churnQueue, q.map((x) => x + '\n').join(''));
          const out = churnOut(word);
          if (out.code === 0) return cb(null, out.stdout, out.stderr);
          return cb(Object.assign(new Error(`Command failed: ${bin} ${args.join(' ')}\n${out.stderr}`), { code: out.code, killed: false }), out.stdout, out.stderr);
        });
      };
      return { stdin: { on() {}, write(c) { inp += String(c); }, end(c) { finish(c); } }, kill() { return true; } };
    }
    // The op stand-in (WATCHDOG_OP_BIN) for an ordinary `read`: the first call per worker is real, and so is every call opPlan does not know (fail, shim, a missing mode).
    if (bin === opFake && plainCall(opts) && opFakeIntact()) {
      if (!_inprocState.op) { _inprocState.op = true; return _realChildProcess.execFile(bin, args, opts, cb); }
      const plan = opPlan(args);
      if (plan) return _asyncReply(cb, plan);
    }
    // The quiet judge (WATCHDOG_QUIET_BIN, `quiet` with the threads on stdin): the first call per worker is real, and so is any crash or garbage run.
    if (_quietInproc && bin === _quietInproc.bin && plainCall(opts) && Array.isArray(args) && args.length === 1 && args[0] === 'quiet' && quietIntact()) {
      if (!_inprocState.quiet) { _inprocState.quiet = true; return _realChildProcess.execFile(bin, args, opts, cb); }
      let cfg = null;
      try { cfg = JSON.parse(fs.readFileSync(_quietInproc.statePath, 'utf8')); } catch (e) { cfg = null; }
      if (cfg && !cfg.crash && !cfg.garbage) return quietInproc(bin, args, opts, cb, cfg);
    }
    if (bin === kubectlFake && plainCall(opts) && fs.readFileSync(kubectlFake, 'utf8') === '#!/bin/sh\n' + kubectlBody + '\n') {
      if (!_inprocState.kubectl) { _inprocState.kubectl = true; return _realChildProcess.execFile(bin, args, opts, cb); }
      const plan = kubectlPlan(args, opts);
      if (plan) return _asyncReply(cb, plan);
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
globals.__loadHarnessFile = (rel) => {
  const mod = loadTs(path.join(wfDir, '../../dot_local/share/agent-harness', rel), globals);
  if (rel !== 'workflow_clients/review-jobs.ts') return mod;
  return { ...mod, readReviewJobs: async (id, stages) => stages.some((stage) => stage.startsWith('diff-review-'))
    ? fixtureJobs(mod, id, stages) : mod.readReviewJobs(id, stages) };
};

const stewardsMod = loadTs(path.join(wfDir, 'stewards.ts'), globals);
// Every caller of the loaded stewards module (tick, test_coordinator_clear and the scan scenarios) gets the real launcher staged before its first scan.
// The scan itself is the unchanged export; only the readiness call is added in front of it.
const _stewardsScanCandidates = stewardsMod.scanCandidates;
stewardsMod.scanCandidates = function scanCandidatesStagedFirst(now) {
  if (oblLivenessOn()) ensureOblStaged();
  return _stewardsScanCandidates(now);
};
const mergeGateMod = loadTs(path.join(wfDir, 'merge-gate.ts'), globals);
const changeMod = loadTs(path.join(wfDir, 'change.ts'), globals);
loadTs(path.join(wfDir, 'vouch.ts'), globals);
loadTs(path.join(wfDir, 'decision.ts'), globals);
// coordinator-clear reads its retry and poll delays when it loads (5 minutes and 5 seconds in the workflow). Zero here, so its loops run at once in the tests.
process.env.COORDINATOR_CLEAR_RETRY_MS = '0';
process.env.COORDINATOR_CLEAR_VERIFY_POLL_MS = '0';
const coordinatorClearMod = loadTs(path.join(wfDir, 'coordinator-clear.ts'), globals);
const stageLimitsMod = loadTs(path.join(wfDir, '../../dot_local/share/agent-harness/workflow_clients/stage-limits.ts'), globals);

// One run of a registered workflow: a fresh journal (names unique within the run), the agent calls it made returned beside the result.
function run(name, payload) {
  const wf = registered.find((w) => w.name === name);
  if (!wf) throw new Error(`${name} workflow not registered`);
  seenSteps = new Set();
  seenAgents = new Set();
  const from = agentCalls.length;
  curWorkflow = name;
  try {
    const result = runEffectSync(wf.body(payload));
    return { result, calls: agentCalls.slice(from) };
  } finally { curWorkflow = ''; }
}

// The same, for a workflow that awaits a command: the result is the awaited value.
// Every run gets a T3 run id and the body receives it as its second argument (`{ id }`), as T3 does; it is returned so a scenario can hand the same id to `endOfRun`.
// The two recorded reviewers' models, as they ran on 2026-12-14. Clean runs replay them.
const recordedReadings = [{ model: 'claude-opus-5-5' }, { model: 'gemini-4-neon-medium' }];
// The stand-in controls only raw step and job inputs. The real reader still
// projects the roster and the workflow checks every job, packet and answer.
const recordedRuns = new Map();
// Translate the existing decoded calls to the server's job shape. The provider
// bindings below come from the same recorded host jobs as the fixture readings.
function saveCleanRun(workflow, runName, journal, outcomes) {
  const at = (n) => new Date(Date.UTC(2026, 11, 14, 0, 0, n)).toISOString();
  const steps = Object.entries(journal).map(([name, result]) => ({
    name, result, kind: 'step', status: 'completed', attempts: 1, startedAt: at(0), endedAt: at(1),
  }));
  const seats = JSON.parse(journal['load-seat-models'].json);
  const threads = {};
  let n = 2;
  for (const [name, response] of Object.entries(outcomes)) {
    if (!name.startsWith('diff-review-') || response.outcome !== 'done') continue;
    const seat = seats.reviewers.find((r) => name === 'diff-review-' + r.name || name.startsWith('diff-review-' + r.name + '-f'));
    const threadId = response.thread.threadId;
    const providerInstanceId = seat.instanceId;
    // Adapter dispatch scenarios deliberately route both seats through one provider.
    // Replay the recorded model for each reviewer slot without changing the dispatched instance.
    const executedModel = recordedReadings[seats.reviewers.indexOf(seat) % recordedReadings.length].model;
    const startedAt = at(n++), endedAt = at(n++);
    steps.push({ name, threadId, kind: 'agent', status: 'completed', attempts: 1, startedAt, endedAt, result: response.value });
    threads[name] = { thread: { threadId, providerInstanceId, runCount: 1 },
      recentRuns: [{ runId: workflow + '-' + threadId, status: 'completed', providerInstanceId, executedModel, startedAt, completedAt: endedAt }] };
  }
  for (const step of steps) {
    if (step.name.startsWith('check-review-deferrals')) {
      step.startedAt = at(n++); step.endedAt = at(n++);
    }
  }
  recordedRuns.set(workflow, { name: runName, steps, threads });
}

// Gate-only scenarios already supply explicit votes. Keep overrides out of the
// source journal so a changed verdict or a missing pin cannot repair itself.
function cleanGateInput(defaults, over) {
  const workflowId = 'fixture-' + recordedRuns.size;
  const { head, baseSha, reviewSource, tree, liveRequirements } = { reviewSource: { kind: 'full' }, tree: 'c'.repeat(40), liveRequirements: [], ...defaults, ...over };
  const adopted = reviewSource?.kind === 'adopt';
  const reviewers = defaults.expectedReviewers.map((name, i) => ({ name, instanceId: seatModels.reviewers[i % seatModels.reviewers.length].instanceId }));
  const journal = { 'load-seat-models': { ok: true, json: JSON.stringify({ reviewers }) },
    'write-change-record': { ok: true, path: '', detail: 'written', tree, head, baseSha, liveRequirements } };
  if (adopted) journal['check-adopt-preconditions'] = { ok: true, baseSha, pinnedHead: head };
  else {
    journal['check-worktree-preconditions'] = { ok: true, baseSha };
    journal['commit-work'] = { ok: true, head };
  }
  const outcomes = {};
  const reviews = defaults.reviews.map((v) => {
    const stage = 'diff-review-' + v.name, threadId = workflowId + '-' + v.name;
    const value = { verdict: v.verdict, findings: adopted ? v.findings.join('\\n') : v.findings, notes: v.notes || '', deferrals: [] };
    outcomes[stage] = { outcome: 'done', value, thread: { threadId } };
    return { ...v, notes: value.notes, voteSource: { stage, threadId, output_sha256: sha256(JSON.stringify(value)) } };
  });
  saveCleanRun(workflowId, defaults.name, journal, outcomes);
  return { ...defaults, workflowId, tree, reviewSource, reviews, reviewFixRounds: 0, fixRounds: 0, ...over };
}
function fixtureJobs(module, workflow, stages) {
  const writing = curWorkflow === 'change' && workflow === curRunId;
  if (writing) {
    const journal = { ...script.replayJournal, ...script.journal };
    const outcomes = { ...script.agentReplay, ...script.agentOutcomes };
    saveCleanRun(workflow, null, journal, outcomes);
  }
  const saved = recordedRuns.get(workflow);
  if (!saved) return { ok: false, reason: 'No recorded run' };
  const run = { runId: workflow, workflow: 'change', status: writing ? 'running' : 'completed',
    result: writing ? null : { name: saved.name, outcome: 'completed' } };
  const plan = module.planReviewReads(JSON.stringify({ run, steps: saved.steps }), workflow, stages);
  if (!plan.ok) return plan;
  return { ok: true, familyByModel: module.executedFamilies(), journal: plan.journal, reads: stages.map((stage) => ({ stage, threadRead: saved.threads[stage] })) };
}

let runIdSeq = 0;
// The real obl launcher and its kernel are staged into a scratch HOME before its first Watchdog read, and the store is made by the real `obl store init`.
// Nothing falls back to an installed command, home or store: the launcher runs from this scratch HOME only. A change run never stages (part one has no store caller in change).
let oblStagedHome = null;
let oblStagedCanon = null;
// The values this harness set itself. A scenario's own value differs from these and is kept, so a deliberate negative or isolated case still holds.
const oblHarnessSet = {};
function stageOblEnv(name, value) {
  const cur = process.env[name];
  if (cur === undefined || cur === '' || cur === oblHarnessSet[name]) process.env[name] = value;
  oblHarnessSet[name] = value;
}
// The Watchdog reads the store only while its liveness check is on. This is the same test stewards.ts makes (watchdogCheckOff, with its watchdogEnvFile and
// scalarOf), read at every scan: off when the process env says exactly 0, or when the last watchdog.env line for the name, read the way scalarOf reads it, says 0.
// stewards.ts does not export these, so they are copied here unchanged; stewards.ts is not edited. readOpenGates always returns an object, so this switch is the whole gate for the store read.
function oblScalarOf(rest) {
  const quoted = /^(["'])(.*?)\1\s*(?:#.*)?$/.exec(rest.trim());
  if (quoted) return quoted[2].trim();
  const bare = rest.replace(/(^|\s)#.*$/, '').trim();
  return bare === 'null' || bare === '~' ? '' : bare;
}
function oblWatchdogEnvFile() {
  const out = {};
  try {
    const file = path.join(process.env.XDG_CONFIG_HOME || path.join(os.homedir(), '.config'), 'agent-harness', 'watchdog.env');
    for (const line of fs.readFileSync(file, 'utf8').split('\n')) {
      const m = /^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$/.exec(line);
      if (m) out[m[1]] = oblScalarOf(m[2]);
    }
  } catch (e) {
    // no file: nothing is set there
  }
  return out;
}
function oblLivenessOn() {
  const name = 'STEWARD_WATCHDOG_LIVENESS';
  return !((process.env[name] ?? '').trim() === '0' || (oblWatchdogEnvFile()[name] ?? '').trim() === '0');
}
// The single readiness path. It stages the launcher (mode 0700) and its three kernel files, then runs the real `obl store init` once per home, and
// checks its output, the marker, the store and the one log row for its action id. Each step's record goes to obl-reuse.jsonl when it settles.
function ensureOblStaged() {
  const home = process.env.HOME;
  if (oblStagedHome === home) return;
  const repoDir = path.join(wfDir, '../..');
  const bin = path.join(home, '.local', 'bin');
  const kernel = path.join(home, '.local', 'share', 'agent-harness', 'obligation_kernel');
  const scratchLog = path.join(process.env.XDG_STATE_HOME, 'agent-harness', 'obl.jsonl');
  // The scratch log and the scratch launcher are the defaults. The Watchdog reads WATCHDOG_OBL_BIN, so it gets the scratch launcher, never a bare `obl`.
  stageOblEnv('OBL_LOG', scratchLog);
  stageOblEnv('WATCHDOG_OBL_BIN', path.join(bin, 'obl'));
  // A log override from a scenario must stay inside this scratch state.
  if (process.env.OBL_LOG && !path.resolve(process.env.OBL_LOG).startsWith(tmpRoot + path.sep)) throw new Error('OBL_LOG escapes the scratch state: ' + process.env.OBL_LOG);
  // The Watchdog launcher and the scratch home and state must also stay in scratch. No scenario sets them outside it (checked by grep).
  for (const [name, v] of [['WATCHDOG_OBL_BIN', process.env.WATCHDOG_OBL_BIN], ['HOME', process.env.HOME], ['XDG_STATE_HOME', process.env.XDG_STATE_HOME]]) {
    if (v && !path.resolve(v).startsWith(tmpRoot + path.sep)) throw new Error(name + ' escapes the scratch state: ' + v);
  }
  // A lookup of `obl` by name must not reach an installed command. A refusing stub goes second on PATH, so the first entry (gh's stand-in) keeps its place,
  // and every other PATH directory stays. The launcher and the Watchdog use absolute scratch paths, so the stub is only a fail-closed backstop.
  const blockDir = path.join(tmpRoot, 'obl-block-bin');
  fs.mkdirSync(blockDir, { recursive: true });
  fs.writeFileSync(path.join(blockDir, 'obl'), '#!/bin/sh\necho "EXECUTION-FAILURE blocked-name-lookup" >&2\nexit 3\n', { mode: 0o700 });
  const pathDirs = (process.env.PATH || '').split(path.delimiter).filter((d) => d !== '');
  if (!pathDirs.includes(blockDir)) pathDirs.splice(Math.min(1, pathDirs.length), 0, blockDir);
  process.env.PATH = pathDirs.join(path.delimiter);
  fs.mkdirSync(bin, { recursive: true });
  fs.mkdirSync(kernel, { recursive: true });
  fs.copyFileSync(path.join(repoDir, 'dot_local', 'bin', 'executable_obl'), path.join(bin, 'obl'));
  fs.chmodSync(path.join(bin, 'obl'), 0o700);
  for (const f of ['cli.ts', 'kernel.ts', 'validate.ts']) {
    fs.copyFileSync(path.join(repoDir, 'dot_local', 'share', 'agent-harness', 'obligation_kernel', f), path.join(kernel, f));
  }
  // The staging init always writes the scratch log; a scenario's own log override applies to its actions, not to this preparation.
  const initId = 'init-' + _oblCrypto.randomUUID();
  const initEnv = { HOME: home, PATH: process.env.PATH, XDG_STATE_HOME: process.env.XDG_STATE_HOME, OBL_LOG: scratchLog, OBL_ACTION_ID: initId };
  const rec = { action: initId, op: 'store init', path: 'real', issued: true, log: scratchLog, lock_bin: null, lock_ms: null };
  try {
    const out = execFileSync(path.join(bin, 'obl'), ['store', 'init'], { env: initEnv, cwd: home, encoding: 'utf8' });
    if (out !== 'STORE initialized\n') throw new Error('obl store init did not initialize: ' + out);
    // Readback: the store and marker exist, and the log holds exactly one initialized row for this init.
    const stateDir = path.join(process.env.XDG_STATE_HOME, 'agent-harness');
    for (const f of ['obl-items.installed', 'obl-items.jsonl']) {
      if (!fs.existsSync(path.join(stateDir, f))) throw new Error('obl store init left no ' + f);
    }
    const initRows = fs.readFileSync(scratchLog, 'utf8').split('\n').filter((l) => l !== '').map((l) => JSON.parse(l)).filter((r) => r.cmd === 'store' && r.verdict === 'initialized' && r.action_id === initId);
    if (initRows.length !== 1) throw new Error('obl store init wrote ' + initRows.length + ' initialized log rows for ' + initId);
  } catch (e) {
    oblReuseRecord(Object.assign({}, rec, { end: 'failed' }));
    throw e;
  }
  oblReuseRecord(Object.assign({}, rec, { end: 'ok' }));
  oblStagedCanon = { bin: fs.realpathSync(path.join(bin, 'obl')), kernel: fs.realpathSync(kernel) };
  oblStagedHome = home;
}


// The T3 id each run ended under, keyed by its Plane claim run id. A replay of that run's journal without an explicit id runs under the same T3 id, so its obligation journal is found.
const replayRunIds = new Map();
async function runAsync(name, payload, explicitRunId) {
  const wf = registered.find((w) => w.name === name);
  if (!wf) throw new Error(`${name} workflow not registered`);
  if (name === 'watchdog-hourly' && oblLivenessOn()) ensureOblStaged();
  script.journal = {};
  script.agentOutcomes = {};
  seenSteps = new Set();
  seenAgents = new Set();
  const from = agentCalls.length;
  if (payload && payload.projectPath) script.repo = payload.projectPath;
  const origin = script.replayJournal?.['plane-start']?.runId;
  const runId = explicitRunId ?? (origin && replayRunIds.get(origin)) ?? `t3run-${++runIdSeq}`;
  curWorkflow = name;
  curRunId = runId;
  try {
    const result = await runEffectSync(wf.body(payload, { id: runId }));
    if (name === 'change' && result.outcome === 'completed' && recordedRuns.has(runId)) {
      const saved = recordedRuns.get(runId);
      saved.name = result.name;
      const write = script.journal['write-change-record'] ?? script.replayJournal?.['write-change-record'];
      if (write && !saved.steps.some((s) => s.name === 'write-change-record')) {
        saved.steps.push({ name: 'write-change-record', kind: 'step', status: 'completed', result: write });
      }
    }
    return { result, calls: agentCalls.slice(from), runId };
  } finally {
    // keyed on the run's Plane claim run id, which is random per fresh run and kept in the journaled plane-start result, so a merged or saved copy of the journal still finds it
    const planeRun = script.journal['plane-start']?.runId;
    if (planeRun) replayRunIds.set(planeRun, runId);
    curWorkflow = ''; curRunId = '';
  }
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
// A payload carries a verifyCommand that passes on a clean tree; the one test of a missing command deletes it.
const changePayload = (repo, extra = {}) => {
  const { bar, ...rest } = extra;
  setBar(repo, bar || 'personal');
  return { name: 'n' + Math.random().toString(36).slice(2, 8), project: '/registered/path', projectPath: repo, goal: 'goal', planeItem: `WORK-${++planeItemSeq}`, verifyCommand: 'git diff --check HEAD && git show --check --format= HEAD', liveRequirements: [], ...rest };
};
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
const reset = () => { script.replayJournal = null; script.agentReplay = null; script.manualPlanFile = false; script.reply = passReply; script.answer = () => 'approve'; script.reason = () => 'a stated reason'; script.fails = () => null; asks.length = 0; fs.writeFileSync(churnCalls, ''); fs.writeFileSync(churnQueue, ''); setChurnDefault('churn'); setIntentMode('pass'); setCs('clean'); setVouch('ok'); };
const done = async (payload) => { const r = await runAsync('change', payload); dropWorktree(repo, r.result); return r; };
const artifactOf = (name) => path.join(os.tmpdir(), `t3-change-${name}-intent.md`);
"""

WATCHDOG_SETUP = r"""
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
  for (const f of [wfLog, acLog, tracePath, triageCalls, triageInput, agentCheckCalls, path.join(opsDir, 'watchdog-alerted.json'), path.join(opsDir, 'plane-sync.jsonl'), path.join(opsDir, 'open-items.json'), path.join(opsDir, 'open-items.lock')]) fs.rmSync(f, { force: true });
  fs.writeFileSync(t3EnvListFile, '[]');
  process.env.WATCHDOG_T3_ENV_LIST_FILE = t3EnvListFile;
  fs.writeFileSync(t3ListFile, '');
  process.env.WATCHDOG_T3_LIST_FILE = t3ListFile;
  process.env.WATCHDOG_T3_BIN = '/nonexistent/t3';
  fs.writeFileSync(openPausedListFile, '[]');
  fs.writeFileSync(openQuestionsFile, '[]');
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

"""

WATCHDOG_CRASH_AND_TRIAGE = r"""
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

// 2. A failed T3 run: the scan is on disk before the question is asked, triage runs once, the outcome is an alert. A paused run is an open item, not a crash (2b below).
for (const status of ['failed']) {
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

// 2b. A paused run is not a crash: nothing is counted, triaged or asked here. Its owner is told by processOpenItems (stalled-items.ts), which test_watchdog_open_items.py covers.
reset();
fs.writeFileSync(t3ListFile, 'f0e1d2c3b4a5  paused  change  change f1-3-run  agent implement\n');
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a paused run: healthy');
same([scans()[0].crashedRuns, calls(triageCalls).length, asks.length], [0, 0, 0], 'a paused run: crashedRuns 0, no triage, no question');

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
process.env.WATCHDOG_T3_BIN = fakeBin('t3-good', `[ "$1" = workflow ] && [ "$2" = list ] && [ "$3" = --json ] || exit 9\necho '${jsonList(['completed', 'change'], ['failed', 'vouch'], ['paused', 'change'], ['waiting', 'watchdog-hourly'])}'`);
const viaBin = await runAsync(WD, {});
neverHealthy('t3 list via binary', viaBin);
same(scans()[0].crashedRuns, 1, 't3 list via binary: crashedRuns (failed counts; paused and waiting do not)');
if (!scans()[0].detail.includes('vouch') || scans()[0].detail.includes('watchdog-hourly')) fail(`t3 list via binary: wrong runs named: ${scans()[0].detail}`);
// A paused run never alerts the watchdog: it stays healthy on every scan, however long it stays paused or however often it pauses (processOpenItems tells the owner; see test_watchdog_open_items.py).
reset();
const alertsNow = (what, r) => { if (!String(r.result.outcome).startsWith('alerted:') || r.result.candidateCount <= 0) fail(`${what}: expected an alert, got ${JSON.stringify(r.result)}`); };
const stuck = (...ids) => JSON.stringify(ids.map((id) => ({ runId: id + 'ffffffffffffffffffffffff', workflow: 'vouch', version: 1, title: 'x', status: 'paused' })));
fs.writeFileSync(t3ListFile, stuck('aa11bb22'));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a run paused for the first time');
for (let again = 1; again <= 3; again++) same((await runAsync(WD, {})).result.outcome, 'healthy', `the same run still paused, scan ${again + 1}`);
same(asks.length, 0, 'one paused run over four scans: questions asked');
same(scans().map((s) => s.crashedRuns), [0, 0, 0, 0], 'one paused run over four scans: crashedRuns per scan');
fs.writeFileSync(t3ListFile, stuck('aa11bb22', 'cc33dd44'));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a second run paused');
fs.writeFileSync(t3ListFile, '[]');
same((await runAsync(WD, {})).result.outcome, 'healthy', 'both runs left the list');
fs.writeFileSync(t3ListFile, stuck('aa11bb22'));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the first run paused again after it left the list');
// a run that resumes and pauses again between two scans is a new fault: T3 counts its pauses, and the count is part of what the watchdog remembers
reset();
const pausedTimes = (n) => JSON.stringify([{ runId: 'ee55ff66ffffffffffffffff', workflow: 'vouch', version: 1, title: 'x', status: 'paused', pauses: n }]);
fs.writeFileSync(t3ListFile, pausedTimes(1));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a run paused once');
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the same pause on the next scan');
fs.writeFileSync(t3ListFile, pausedTimes(2));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the run resumed and paused again (pause count 2)');
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the second pause on the next scan');
// a failed run alerts once per state: a new failure detail is a new state, and a paused run that then fails is a failed run
const withDetail = (status, detail) => JSON.stringify([{ runId: 'ee55ff66ffffffffffffffff', workflow: 'vouch', version: 1, title: 'x', status, pauses: 2, detail }]);
fs.writeFileSync(t3ListFile, withDetail('paused', 'step-a failed'));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the same pause with a different failure: paused, so healthy');
fs.writeFileSync(t3ListFile, withDetail('failed', 'step-a failed'));
alertsNow('a paused run that then failed', await runAsync(WD, {}));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the failed run on the next scan');
// A failed run alerts once per state, and each of these transitions alerts again: a second failed run alerts on its own and names only itself; a failed run
// alerts again after it has left the list and come back; and a failed run whose failure detail changes is a new state.
reset();
const failedList = (...rows) => JSON.stringify(rows.map(([id, detail]) => ({ runId: id + 'ffffffffffffffffffffffff', workflow: 'vouch', version: 1, title: 'x', status: 'failed', detail })));
fs.writeFileSync(t3ListFile, failedList(['aa11bb22', 'step-a failed']));
alertsNow('a run failed', await runAsync(WD, {}));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a failed run: the same failure on the next scan');
fs.writeFileSync(t3ListFile, failedList(['aa11bb22', 'step-a failed'], ['cc33dd44', 'step-a failed']));
alertsNow('a second failed run', await runAsync(WD, {}));
if (!scans().slice(-1)[0].detail.includes('cc33dd44') || scans().slice(-1)[0].detail.includes('aa11bb22')) fail(`the second failed alert names only the new run: ${scans().slice(-1)[0].detail}`);
fs.writeFileSync(t3ListFile, '[]');
same((await runAsync(WD, {})).result.outcome, 'healthy', 'both failed runs left the list');
fs.writeFileSync(t3ListFile, failedList(['aa11bb22', 'step-a failed']));
alertsNow('the first run failed again after it left the list', await runAsync(WD, {}));
fs.writeFileSync(t3ListFile, failedList(['aa11bb22', 'step-b failed']));
alertsNow('the same run with a different failure detail', await runAsync(WD, {}));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the new failure detail on the next scan');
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
fs.writeFileSync(t3ListFile, jsonList(['failed', 'change']));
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
  // Only the tested call hangs. Any other read (a thread show, for one) fails at once instead of waiting out a real 15 s kill.
  process.env.WATCHDOG_T3_BIN = fakeBin('t3-hang', `case "$#:$1:$2:$3" in "3:workflow:list:--json") ${sig.call}; exec python3 -I -S -c 'import signal, sys; signal.signal(signal.SIGALRM, lambda *_: sys.exit(0)); signal.alarm(30); signal.pause()';; *) echo "t3-hang: only workflow list" >&2; exit 1;; esac`);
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
fs.writeFileSync(path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'), fs.readFileSync(runtimeApprovalsPath, 'utf8').replace(/(  watchdog-hourly:\n[\s\S]*?enabled:\s*)true/, '$1false'));
writeJsonl(wfLog, [{ utc: iso(1000), workflow: 'change', outcome: 'turn-failed' }]);
const disabled = await runAsync(WD, {});
same(disabled.result.outcome, 'skipped-disabled', 'a disabled watchdog');
same([scans().length, calls(triageCalls).length, asks.length], [0, 0, 0], 'a disabled watchdog scans, triages and asks nothing');
// 10. The watchdog never blocks the event loop. T3 runs it on the same Node event loop that serves `t3 workflow list` (an HTTP call back to the server),
// so a blocking child process would deadlock: here the stand-in `t3` and the triage helper call back into this very process over HTTP before they answer.
{
  const http = require('node:http');
  fs.copyFileSync(runtimeApprovalsPath, path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml')); // section 9 switched the watchdog off
  let hits = 0;
  const server = http.createServer((req, res) => {
    hits += 1;
    res.setHeader('content-type', 'application/json');
    res.end(req.url === '/triage' ? JSON.stringify(okVerdict) : jsonList(['failed', 'vouch']));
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
  same(scans()[0].crashedRuns, 1, 'the failed run came back from the HTTP answer, not from a timeout');
  same(r.result.triage, 'ok', 'triage answered through the event loop');
  // No clock check: a blocking call would deadlock the stand-ins until their timeouts killed them, so the failed run and the 'ok' triage above
  // could not come back. Those are the condition. A 4000 ms bar failed a correct watchdog at 34486 ms in a loaded CI_OLD_SUITE=1 pod.
}

// 9. Plane sync (github, ticktick): the sync's own `consecutive_failures` counts, read straight from plane-sync.jsonl. Only a host that runs the plane-sync timer (omarchy) reads the log.
"""

WATCHDOG_PLANE_LOG = r"""
const planeLog = path.join(opsDir, 'plane-sync.jsonl');
"""

WATCHDOG_PLANE_SYNC = r"""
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
"""

WATCHDOG_REAL_PLANE_LOG = r"""
// The copy below needs the folder. The focused body writes nothing before it, so the folder is made here.
fs.mkdirSync(opsDir, { recursive: true });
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

"""

WATCHDOG_REST = r"""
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
const everyWake = ['steward-x-list', 'steward-x-list-audit', 'steward-token-efficiency', 'steward-token-burn-rate', 'steward-retro', 'steward-retro-mistakes-report', 'steward-retro-token-audit', 'steward-retro-intent-replay', 'steward-board-grooming', 'steward-board-gaps', 'link-renew-daily', 'steward-retro-principles', WD];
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
fs.writeFileSync(path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'), fs.readFileSync(runtimeApprovalsPath, 'utf8').replace(/(  steward-board-gaps:\n[\s\S]*?enabled:\s*)true/, '$1false'));
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a disabled schedule is not a miss');
fs.copyFileSync(runtimeApprovalsPath, path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'));
reset();
process.env.STEWARD_HOSTNAME = 'omarchy';
// the shipped approvals keep steward-obligations off (the owner's reset, decision 6252), and the watchdog expects no wake from a disabled row: this block runs on a copy with that one row on
fs.writeFileSync(path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'), fs.readFileSync(runtimeApprovalsPath, 'utf8').replace(/(  steward-obligations:\n[\s\S]*?enabled:\s*)false/, '$1true'));
// ...the pod's stewards are not expected on omarchy; the one steward pinned to omarchy is, and a missed wake of it alerts there and nowhere else
writeJsonl(wfLog, [{ utc: iso(1000), workflow: WD, action: 'scheduled-run', outcome: 'precheck-quiet' }, { utc: iso(1000), workflow: 'steward-obligations', action: 'scheduled-run', outcome: 'precheck-quiet' }]);
seenLongAgo([...everyWake.filter((n) => n !== WD), 'steward-obligations'], 40 * HOUR);
same((await runAsync(WD, {})).result.outcome, 'healthy', 'the pod stewards are not expected to wake on omarchy');
reset();
writeJsonl(wfLog, [{ utc: iso(1000), workflow: WD, action: 'scheduled-run', outcome: 'precheck-quiet' }]);
seenLongAgo(['steward-obligations'], 27 * HOUR);
same((await runAsync(WD, {})).result.outcome, 'alerted:ack', 'steward-obligations silent for 27 hours on omarchy');
if (!scans().pop().detail.includes('missed wake: steward-obligations')) fail('the omarchy steward miss must be named');
fs.copyFileSync(runtimeApprovalsPath, path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'));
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
const withoutApproval = (name, keys = ['approved_by', 'approved_at']) => fs.readFileSync(runtimeApprovalsPath, 'utf8').replace(new RegExp(`(  ${name}:\\n[\\s\\S]*?)${keys.map((k) => `    ${k}: [^\\n]*\\n`).join('')}`), '$1');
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
fs.copyFileSync(runtimeApprovalsPath, cfgApprovalsFile);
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
fs.copyFileSync(runtimeApprovalsPath, cfgApprovalsFile);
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
  same([r.result.outcome, scans().slice(-1)[0].crashedRuns], ['info-logged', 0], 'info + paused defect: logged, not a crash');
  same(asks.map((a) => a.name), [], 'info + paused defect: no card');
  const row = wdRows().find((x) => x.outcome === 'info-logged');
  if (!row || row.crashedRuns !== 0 || row.triageAction !== 'ack') fail(`info-logged row must show the paused run as not a crash: ${JSON.stringify(row)}`);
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
  // answered: the same paused run is no longer an expected wait, but it is still a paused run, so it is an open item and not a crash; the info stop is logged, nothing is asked
  const answered = { ...asked, utc: iso(4000), outcome: 'ask-answered', choice: 'approve' };
  const b = await infoStop('paused after the ask was answered', [...routine(), asked, answered], () => pausedList('approve-plan'));
  same([b.r.result.outcome, scans().slice(-1)[0].crashedRuns, asks.length], ['info-logged', 0, 0], 'paused after the ask was answered: not a crash, logged, no card');
  // another ask's name does not excuse it, and it is not a crash either: the paused run is an open item
  const c = await infoStop('paused on another ask', [...routine(), asked], () => pausedList('approve-merge'));
  same([c.r.result.outcome, scans().slice(-1)[0].crashedRuns, asks.length], ['info-logged', 0, 0], 'paused on a different ask than the one notified: not a crash, logged, no card');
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
fs.copyFileSync(runtimeApprovalsPath, path.join(tmpCfg, 'agent-harness', 'schedule-approvals.yaml'));
const envFile = path.join(tmpCfg, 'agent-harness', 'watchdog.env');
const fresh12 = () => {
  reset();
  fs.rmSync(envFile, { force: true });
  for (const k of ['STEWARD_WATCHDOG_THREADS', 'STEWARD_WATCHDOG_K8S', 'STEWARD_WATCHDOG_CHURN', 'STEWARD_WATCHDOG_QUIET', 'WATCHDOG_QUIET_MINUTES', 'WATCHDOG_QUIET_BIN', 'WATCHDOG_STALL_MINUTES', 'WATCHDOG_CHURN_WINDOW_HOURS', 'WATCHDOG_CHURN_NOT_PASSED', 'WATCHDOG_CHURN_MAX_ROUNDS', 'WATCHDOG_SQLITE_TIMEOUT_MS', 'WATCHDOG_AGENTS_REGISTER']) delete process.env[k];
  process.env.WATCHDOG_T3_DB = t3DbFile;
  process.env.WATCHDOG_SQLITE_BIN = 'sqlite3';
  process.env.WATCHDOG_LEDGER_BIN = '/nonexistent/ledger';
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
  if (!/^ok: 1 active non-workflow runs, oldest silent \d+ min; 0 stalled, 0 orphaned, 0 stale \(child idle\) \(limit 30 min\)$/.test(row.threads)) fail(`threads info: ${row.threads}`);
  for (const [name] of K8S_STEWARDS_UNDER_TEST) if (!row.stewards.includes(`${name}=1/1 ok`)) fail(`stewards info lacks ${name}: ${row.stewards}`);
  same([row.stalledThreads, row.orphanSubagents, row.stewardFaults, row.outcome], [0, 0, 0, 'quiet'], 'healthy scan counts');
  same([row.threadCheckFailures, row.threadCheckStreak], [0, 0], 'a healthy scan has no failed read');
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
  const stuckId = `chat-stuck-${'a1b2c3d4-'.repeat(20)}`; // a real thread id is ~130 characters: the scan line carries all of it
  rows.threads.push({ id: stuckId, title: 'Stuck thread', ago: 45 });
  rows.runs.push({ id: 'r-stuck', thread: stuckId, status: 'waiting' });
  makeT3Db(t3DbFile, rows);
  oneAlert('a stalled thread', await runAsync(WD, {}), `stalled thread ${stuckId} "Stuck thread": run waiting with no update for 4`);
  if (newestScan().detail.length <= 240) fail(`the scan detail is not longer than the old 240-character cut: ${newestScan().detail.length}`);
  const sent = JSON.parse(fs.readFileSync(triageInput, 'utf8'));
  same([sent.stalledThreads, sent.orphanSubagents, sent.stewardFaults], [1, 0, 0], 'the thread count reaches triage');
  if ('threadsInfo' in sent || 'stewardsInfo' in sent || JSON.stringify(sent).includes('homelab-steward=')) fail(`triage got the readiness bulk: ${JSON.stringify(sent)}`);
  same(Object.keys(alertedNow().threads), [`${stuckId}|r-stuck`], 'the stalled thread is remembered');
  await stillQuiet('the same stalled thread does not alert twice');
  same(newestScan().stalledThreads, 0, 'the repeat scan counts no new fault');
  if (!/1 stalled, 0 orphaned/.test(newestScan().threads)) fail(`the repeat scan still reports the stall: ${newestScan().threads}`);
  rows.runs.find((r) => r.id === 'r-stuck').done = true;
  makeT3Db(t3DbFile, rows);
  await stillQuiet('a stalled thread whose run ended');
  same(alertedNow().threads, {}, 'the cleared stall is forgotten');
  rows.runs.push({ id: 'r-stuck-2', thread: stuckId });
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

// 12c. An orphaned subagent: still "running", quiet, its parent has no open run, and its child thread has an open run (or it has no child thread). Idle debris, a parent that is still running, and a child that has no open run (stale: a reused builder thread) are not.
// Every fixture child below has an open run, so each negative control is held back by its own guard and not by the stale rule.
// Its age runs from the later of the subagent row's update and its child thread's update (a child that is still working is not an orphan).
fresh12();
{
  const rows = healthyDbRows();
  const parentId = `chat-parent-${'p9q8r7s6-'.repeat(13)}`; // real ids are ~130 characters: the scan line carries all of each
  const orphanId = `node:delegated-task:${'f0e1d2c3-'.repeat(12)}`;
  rows.threads.push({ id: parentId, ago: 90 });
  rows.runs.push({ id: 'r-parent', thread: parentId, status: 'completed', done: true });
  const openChild = (child) => rows.runs.push({ id: `r-${child}`, thread: child, status: 'running' });
  for (const child of ['gone', 'gone2', 'x', 'gone3', 'child-busy']) openChild(child);
  rows.subagents.push({ id: orphanId, thread: parentId, child: 'gone', origin: 'provider_native', status: 'running', ago: 45 });
  rows.subagents.push({ id: 'sa-recent', thread: parentId, child: 'gone2', status: 'running', ago: 5 });
  rows.subagents.push({ id: 'sa-live-parent', thread: 'chat-live', child: 'x', status: 'running', ago: 45 });
  rows.subagents.push({ id: 'sa-workflow', thread: 'workflow:done', child: 'gone3', status: 'running', ago: 45 });
  // a child thread that updated 2 minutes ago is still working: not an orphan, however old the subagent row is
  rows.subagents.push({ id: 'sa-busy-child', thread: parentId, child: 'child-busy', status: 'running', ago: 300, childAgo: 2 });
  makeT3Db(t3DbFile, rows);
  oneAlert('an orphaned subagent', await runAsync(WD, {}), `orphaned subagent ${orphanId} (provider_native) still running 4`);
  if (!newestScan().detail.includes(`parent thread ${parentId} has no open run`)) fail(`the orphan line cuts the parent thread id: ${newestScan().detail}`);
  if (newestScan().detail.length <= 240) fail(`the scan detail is not longer than the old 240-character cut: ${newestScan().detail.length}`);
  same([newestScan().orphanSubagents, newestScan().stalledThreads], [1, 0], 'only the orphan counts (the idle one, the recent one, the busy-child one, the one with a running parent and the one under a workflow thread do not)');
  if (!newestScan().threads.includes('0 stale (child idle)')) fail(`no control may fall into the stale count: ${newestScan().threads}`);
  same(Object.keys(alertedNow().orphans), [orphanId], 'the orphan is remembered');
  await stillQuiet('the same orphan does not alert twice');
  rows.subagents.find((a) => a.id === orphanId).status = 'completed';
  makeT3Db(t3DbFile, rows);
  await stillQuiet('an orphan that finished');
  same(alertedNow().orphans, {}, 'the cleared orphan is forgotten');
}
// the age comes from the child thread, and from the later of the two times
for (const [what, ago, childAgo, expectAge] of [['aged from the child thread, not the subagent row', 90, 45, '4'], ['the later of the two times wins (subagent row newer)', 45, 60, '4'], ['no child thread row: aged from the subagent row', 90, undefined, '9']]) {
  fresh12();
  const rows = healthyDbRows();
  rows.threads.push({ id: 'chat-parent', ago: 120 });
  rows.runs.push({ id: 'r-parent', thread: 'chat-parent', status: 'completed', done: true });
  rows.runs.push({ id: 'r-child-aged', thread: 'child-aged', status: 'running' });
  rows.requests = [{ thread: 'child-aged', status: 'pending' }]; // an open run on a quiet thread would also be a stall; a pending ask excludes it
  rows.subagents.push({ id: 'sa-aged', thread: 'chat-parent', child: 'child-aged', status: 'running', ago, childAgo });
  makeT3Db(t3DbFile, rows);
  oneAlert(`orphan ${what}`, await runAsync(WD, {}), `orphaned subagent sa-aged (app_owned) still running ${expectAge}`);
  const m = /still running (\d+) min/.exec(newestScan().detail);
  const want = Math.min(ago, childAgo ?? ago);
  if (!m || Math.abs(Number(m[1]) - want) > 1) fail(`orphan ${what}: expected about ${want} min, got ${m && m[1]}`);
}
// A running subagent whose child thread has no open run is stale (a lead that reuses one builder thread): no alert, shown in the scan line. One whose child has an open run still alerts.
for (const [what, childRuns, alerts] of [['a child with only completed runs', [{ status: 'completed', done: true }], false], ['a child with an open run', [{ status: 'running' }], true]]) {
  fresh12();
  const rows = healthyDbRows();
  rows.threads.push({ id: 'chat-parent', ago: 120 });
  rows.runs.push({ id: 'r-parent', thread: 'chat-parent', status: 'completed', done: true });
  childRuns.forEach((cr, i) => rows.runs.push({ id: `r-child-${i}`, thread: 'child-x', ...cr }));
  rows.subagents.push({ id: 'sa-reused', thread: 'chat-parent', child: 'child-x', status: 'running', ago: 90 });
  makeT3Db(t3DbFile, rows);
  if (alerts) oneAlert(`orphan: ${what}`, await runAsync(WD, {}), 'orphaned subagent sa-reused (app_owned) still running');
  else await stillQuiet(`stale subagent: ${what}`);
  same([newestScan().orphanSubagents, / 1 orphaned, 0 stale \(child idle\)/.test(newestScan().threads), / 0 orphaned, 1 stale \(child idle\)/.test(newestScan().threads)], [alerts ? 1 : 0, alerts, !alerts], `${what}: the orphan count and the scan line (${newestScan().threads})`);
}

// 12d. A state that cannot be read is a failed read, never a stalled thread. One failed read in a row is quiet (the scan row shows it); the second is one alert counted as a check failure; a good read clears it.
fresh12();
{
  const noDb = path.join(tmpRoot, 'no-such.sqlite');
  process.env.WATCHDOG_T3_DB = noDb;
  await stillQuiet('one failed read is quiet');
  same([newestScan().stalledThreads, newestScan().threadCheckFailures, newestScan().threadCheckStreak], [0, 0, 1], 'one failed read counts no fault');
  if (!newestScan().threads.startsWith('unavailable (1st failure, no alert yet): no database at')) fail(`the first failure is not on the row: ${newestScan().threads}`);
  same([alertedNow().threads, alertedNow().threadFailStreak], [{}, 1], 'one failed read is remembered and not alerted');
  oneAlert('the second failed read in a row', await runAsync(WD, {}), 'T3 thread check failed: no database at');
  same([newestScan().stalledThreads, newestScan().threadCheckFailures, newestScan().threadCheckStreak], [0, 1, 2], 'the second failure is a check failure, not a stalled thread');
  const sent = JSON.parse(fs.readFileSync(triageInput, 'utf8'));
  same([sent.stalledThreads, sent.threadCheckFailures, 'threadCheckStreak' in sent], [0, 1, false], 'triage gets the check failure and not the streak');
  same(Object.keys(alertedNow().threads), ['unavailable'], 'the unreadable state is remembered');
  await stillQuiet('a third failed read in a row does not alert again');
  same([newestScan().threadCheckFailures, newestScan().threadCheckStreak], [0, 3], 'the third failure counts no second alert');
  if (!newestScan().threads.startsWith('unavailable: no database at')) fail(`the repeat scan hides it: ${newestScan().threads}`);
  process.env.WATCHDOG_T3_DB = t3DbFile;
  await stillQuiet('the database came back');
  same([alertedNow().threads, alertedNow().threadFailStreak], [{}, 0], 'a good read re-arms the alert and ends the streak');
  process.env.WATCHDOG_T3_DB = noDb;
  await stillQuiet('a failure after a good read starts a new streak');
  oneAlert('the second failure after a good read alerts', await runAsync(WD, {}), 'T3 thread check failed: no database at');
  process.env.WATCHDOG_T3_DB = t3DbFile;
  process.env.WATCHDOG_SQLITE_BIN = '/nonexistent/sqlite3';
  fs.rmSync(alertedFile, { force: true });
  await stillQuiet('a missing sqlite3: one failure is quiet');
  oneAlert('a missing sqlite3: the second failure alerts', await runAsync(WD, {}), 'T3 thread check failed: no sqlite3');
  process.env.WATCHDOG_SQLITE_BIN = 'sqlite3';
  fs.writeFileSync(t3DbFile, 'this is not a database');
  fs.rmSync(alertedFile, { force: true });
  await stillQuiet('a database sqlite3 cannot read: one failure is quiet');
  oneAlert('a database sqlite3 cannot read: the second failure alerts', await runAsync(WD, {}), 'T3 thread check failed: sqlite3 exited');
  // A read that runs past the limit (the stub sleeps; `exec` so the timeout kills tail itself) is a failed read too, and its reason says so.
  makeT3Db(t3DbFile, healthyDbRows());
  process.env.WATCHDOG_SQLITE_BIN = fakeBin('slow-sqlite3', 'exec tail -f /dev/null');
  process.env.WATCHDOG_SQLITE_TIMEOUT_MS = '200';
  fs.rmSync(alertedFile, { force: true });
  await stillQuiet('a timed-out read: one failure is quiet');
  if (!newestScan().threads.includes('timed out')) fail(`the timeout is not on the row: ${newestScan().threads}`);
  oneAlert('a timed-out read: the second failure alerts', await runAsync(WD, {}), 'T3 thread check failed: sqlite3 timed out after 0.2 s');
  same(newestScan().stalledThreads, 0, 'a timeout is not a stalled thread');
  // Output past the 8 MiB buffer is a failed read with its own reason, not a timeout.
  process.env.WATCHDOG_SQLITE_BIN = fakeBin('big-sqlite3', "dd if=/dev/zero bs=1048576 count=9 2>/dev/null | tr '\\0' x");
  delete process.env.WATCHDOG_SQLITE_TIMEOUT_MS;
  fs.rmSync(alertedFile, { force: true });
  await stillQuiet('an oversized output: one failure is quiet');
  if (newestScan().threads.includes('timed out') || !newestScan().threads.includes('maxBuffer')) fail(`an oversized output is not named as one: ${newestScan().threads}`);
  oneAlert('an oversized output: the second failure alerts', await runAsync(WD, {}), 'T3 thread check failed: sqlite3 exited 1: stdout maxBuffer length exceeded');
  // An alerted file from before the streak existed reads as streak 0.
  process.env.WATCHDOG_SQLITE_BIN = 'sqlite3';
  process.env.WATCHDOG_T3_DB = noDb;
  fs.writeFileSync(alertedFile, '{}');
  await stillQuiet('an old alerted file: one failure is quiet');
  oneAlert('an old alerted file: the second failure alerts', await runAsync(WD, {}), 'T3 thread check failed: no database at');
  process.env.WATCHDOG_T3_DB = t3DbFile;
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
  await k8sFault('empty selector.matchLabels', 1, { matchLabels: {} }, 'homelab-steward: deployment homelab-steward has no selector.matchLabels');
  await k8sFault('missing selector.matchLabels', 1, { matchLabels: null }, 'homelab-steward: deployment homelab-steward has no selector.matchLabels');
  await k8sFault('misdirected selector matching zero pods', 1, { matchLabels: { app: 'wrong-pod' } }, 'homelab-steward: deployment homelab-steward selector matched 0 pods while 1/1 ready');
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

  const regBase = JSON.parse(fs.readFileSync(path.join(scratchHome, '.local', 'share', 'agent-harness', 'agents.json'), 'utf8'));
  const regFault = async (what, mutate, expectDetail) => {
    fresh12();
    const badFile = path.join(tmpRoot, 'bad-agents.json');
    if (typeof mutate === 'string') {
      if (mutate === 'missing') fs.rmSync(badFile, { force: true });
      else fs.writeFileSync(badFile, mutate);
    } else {
      const copy = JSON.parse(JSON.stringify(regBase));
      mutate(copy);
      fs.writeFileSync(badFile, JSON.stringify(copy));
    }
    process.env.WATCHDOG_AGENTS_REGISTER = badFile;
    oneAlert(what, await runAsync(WD, {}), expectDetail);
    const scanRow = newestScan();
    same([scanRow.stewardFaults, scanRow.stewards.includes('register=unreadable')], [1, true], `${what}: scan row records register fault`);
    same(Object.keys(alertedNow().stewards), ['cluster'], `${what}: remembered under cluster`);
    await stillQuiet(`${what}: deduped on second scan`);
    delete process.env.WATCHDOG_AGENTS_REGISTER;
    await stillQuiet(`${what}: recovers when register is restored`);
    same(alertedNow().stewards, {}, `${what}: cluster alert cleared`);
  };
  await regFault('missing workload on own-pod row', (r) => { delete r.agents.find((a) => a.name === 'budget-steward').workload; }, 'agents[budget-steward].workload: missing');
  await regFault('missing workload on bridge row', (r) => { delete r.agents.find((a) => a.name === 'media-steward').workload; }, 'agents[media-steward].workload: missing');
  await regFault('duplicate workload in register', (r) => { const b = r.agents.find((a) => a.name === 'budget-steward'); r.agents.push({ ...b, name: 'budget-steward-dup', brain: 'pod:budget-steward-dup', triggers: [], workload: { ...b.workload } }); }, 'duplicate namespace budget-steward');
  await regFault('bad workload kind in register', (r) => { r.agents.find((a) => a.name === 'budget-steward').workload.kind = 'daemonset'; }, 'agents[budget-steward].workload.kind: must be deployment or statefulset');
  await regFault('unreadable missing register', 'missing', 'agents.json: cannot read');
  await regFault('malformed JSON register', '{not-json', 'agents.json: invalid JSON');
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
// 12j. Quiet threads: a thread that ended its turn and has been quiet a while. Model-free collector, a judge step that asks `agent-check quiet` (a stand-in here), one notice for a handoff.
// Every multi-tick case runs from one virtual clock: tick(m) is `m` minutes after T0, passed to the scan and the judge as `now`, and the stand-in writes its agent-check rows at that time.
const T0 = Date.now();
const MIN = 60_000;
const qState = path.join(tmpRoot, 'quiet-state.json');
const qCalls = path.join(tmpRoot, 'quiet-calls.jsonl');
const qScript = path.join(tmpRoot, 'quiet-standin.js');
// The script is quietJudge (PRELUDE) plus a stdin wrapper, so the real script and the in-process answer run the same judge.
const qScriptText = [
  quietJudge.toString(),
  "const fs = require('fs');",
  `const cfg = JSON.parse(fs.readFileSync(${JSON.stringify(qState)}, 'utf8'));`,
  "let inp = '';",
  "process.stdin.on('data', (d) => { inp += d; }).on('end', () => {",
  `  const r = quietJudge(cfg, inp, (o) => fs.appendFileSync(${JSON.stringify(qCalls)}, JSON.stringify(o) + '\\n'), (o) => fs.appendFileSync(${JSON.stringify(acLog)}, JSON.stringify(o) + '\\n'));`,
  "  if (r.stdout) process.stdout.write(r.stdout);",
  "  process.exitCode = r.code;",
  "});",
].join('\n');
fs.writeFileSync(qScript, qScriptText);
const quietBin = fakeBin('quiet', `exec '${process.execPath}' '${qScript}' "$@"`);
// Registered only now, after both files are written: the in-process quiet answer is allowed only for these exact texts.
_quietInproc = { bin: quietBin, wrapperText: fs.readFileSync(quietBin, 'utf8'), scriptPath: qScript, scriptText: qScriptText, statePath: qState, callsPath: qCalls, acLogPath: acLog };
let qCfg = {};
const qWrite = () => fs.writeFileSync(qState, JSON.stringify(qCfg));
let qSeq = 0;
// specs: {id, quiet (minutes before T0 of its last message), title, payload, runStatus (open run), messages [{role, createdBy, quiet, text, id, extra}], msgId}
const qdb = (specs) => {
  const rows = healthyDbRows();
  rows.messages = []; rows.tasks = [];
  for (const sp of specs) {
    rows.threads.push({ id: sp.id, title: sp.title ?? `Title ${sp.id}`, seat: 'seat-lead', payload: sp.payload, archived: sp.archived, deleted: sp.deleted, ago: 1 });
    rows.runs.push({ id: `r-${sp.id}`, thread: sp.id, status: sp.runStatus ?? 'completed', done: !sp.runStatus });
    for (const m of sp.messages ?? [{ id: sp.msgId, quiet: sp.quiet }]) rows.messages.push({ id: m.id ?? `message:${sp.id}:${++qSeq}%3Atext%3A0`, thread: sp.id, role: m.role ?? 'assistant', createdBy: m.createdBy, text: m.text, at: T0 - (m.quiet ?? sp.quiet) * MIN, streaming: m.streaming, extra: m.extra });
    if (sp.task) rows.tasks.push({ thread: sp.id });
  }
  makeT3Db(t3DbFile, rows);
};
const qfresh = (specs = [], cfg = {}) => {
  fresh12();
  fs.rmSync(qCalls, { force: true });
  process.env.WATCHDOG_QUIET_BIN = quietBin;
  process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
  setSendMode('ok');
  qCfg = { now: T0, default: 'done', verdicts: {}, fail: [], failAll: false, ...cfg };
  qWrite();
  qdb(specs);
};
const qSent = () => sends().length;
const qCallList = () => calls(qCalls).map((l) => JSON.parse(l));
const quietRows = () => logRows().filter((r) => r.action === 'watchdog-quiet');
const acQuiet = () => (fs.existsSync(acLog) ? fs.readFileSync(acLog, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l)).filter((r) => r.action === 'quiet') : []);
const tick = async (m) => {
  qCfg.now = T0 + m * MIN; qWrite();
  const found = await stewardsMod.scanCandidates(qCfg.now);
  const j = found.quietItems.length > 0 ? await stewardsMod.judgeQuiet(qCfg.now, found.quietItems, { t3Db: t3DbFile, alertedPath: alertedFile, proof: false }) : null;
  return { found, j };
};
const savedQuiet = () => (fs.existsSync(alertedFile) ? JSON.parse(fs.readFileSync(alertedFile, 'utf8')).quiet ?? {} : {});
const savedTries = () => (fs.existsSync(alertedFile) ? JSON.parse(fs.readFileSync(alertedFile, 'utf8')).quietTries ?? {} : {});
const maxIn = (rows, spanMs) => { const ts = rows.map((r) => Date.parse(r.utc)).sort((a, b) => a - b); return Math.max(0, ...ts.map((t) => ts.filter((u) => u >= t && u <= t + spanMs).length)); };
const W62 = 62 * MIN;
const toStr = (v) => JSON.stringify(v);

// 1. Selection: one thread is selected; each exclusion selects nothing. The first case is first, so a missing collector fails here.
{
  qfresh([{ id: 'q-one', quiet: 70 }]);
  const { found } = await tick(0);
  same([found.quietThreads, found.quietToJudge, found.quietItems.map((i) => [i.threadId, i.step])], [1, 1, [['q-one', 60]]], 'quiet: a thread quiet 70 minutes is selected at the first step');
  if (!/^ok: 1 quiet, 1 new to judge \(first step 60 min\)$/.test(found.quietInfo)) fail(`quiet: info line ${found.quietInfo}`);
  same(found.stalledThreads + found.workflowFailures, 0, 'quiet: no hard fault');
}
{
  const settled = { settledAt: new Date(T0).toISOString() };
  const cases = [
    ['archived', { archived: true }], ['deleted', { deleted: true }], ['settled', { payload: settled }], ['pinned', { payload: { pinnedAt: new Date(T0).toISOString() } }],
    ['snoozed', { payload: { snoozedUntil: new Date(T0 + 600 * MIN).toISOString() } }], ['open run', { runStatus: 'running' }], ['workflow id', { id: 'workflow:abc' }],
    ['subagent', { payload: { lineage: { relationshipToParent: 'subagent' } } }], ['delegated', { payload: { delegatedFrom: { threadId: 'x' } } }], ['side chat', { payload: { lineage: { sideChat: 1 } } }],
    ['workflow step', { payload: { lineage: { workflowStep: 1 } } }], ['departed handoff', { payload: { handoff: { state: 'departed' } } }], ['too young', { quiet: 59 }],
    ['only notices', { messages: [{ quiet: 200, text: 'old real' }, { quiet: 30, extra: { notification: { kind: 'x' } } }, { quiet: 20, extra: { delegatedCompletion: { x: 1 } } }] }],
  ];
  for (const [what, over] of cases) {
    qfresh([{ id: over.id ?? 'q-x', quiet: 70, ...over }]);
    const { found } = await tick(0);
    // "only notices": the newest REAL message is 200 minutes old, so that one IS quiet; the notices must not reset the clock
    same(found.quietItems.length, what === 'only notices' ? 1 : 0, `quiet: exclusion ${what}`);
    if (what === 'only notices') same(found.quietItems[0].quietMinutes, 200, 'quiet: a notification and a delegated result do not reset the quiet clock');
  }
  qfresh([{ id: 'q-snooze', quiet: 70, payload: { snoozedUntil: new Date(T0 - 5 * MIN).toISOString() } }]);
  same((await tick(0)).found.quietItems.length, 1, 'quiet: a snooze in the past does not exclude');
  qfresh([{ id: 'q-bump', quiet: 70 }]); // updated_at is "1 minute ago": no prefilter on it hides a quiet thread
  same((await tick(0)).found.quietItems.length, 1, 'quiet: a recent updated_at does not hide a quiet thread');
  qfresh([{ id: 'q-pct', quiet: 70, msgId: 'message:mcp:q-pct:native-item:msg_01AbC%3Atext%3A0' }]);
  const t = await tick(0);
  same([t.found.quietItems[0].msgId, t.j.judged], ['message:mcp:q-pct:native-item:msg_01AbC%3Atext%3A0', 1], 'quiet: a message id with % and : is selected and judged');
  same((await tick(10)).found.quietToJudge, 0, 'quiet: and deduped');
  qfresh([{ id: 'q-five', quiet: 70 }]); process.env.WATCHDOG_QUIET_MINUTES = '5';
  same((await tick(0)).found.quietInfo.includes('first step 60 min'), true, 'quiet: WATCHDOG_QUIET_MINUTES=5 is out of range and falls back to 60');
  process.env.WATCHDOG_QUIET_MINUTES = '29';
  same((await tick(0)).found.quietInfo.includes('first step 60 min'), true, 'quiet: 29 falls back to 60');
  delete process.env.WATCHDOG_QUIET_MINUTES;
  same(toStr(stewardsMod.quietSteps(60)), '[60,120,240,720,1440]', 'quiet: default steps');
  same(toStr(stewardsMod.quietSteps(120)), '[120,240,720,1440]', 'quiet: a first step of 120 gives four steps');
  same(toStr(stewardsMod.quietSteps(2000)), '[2000]', 'quiet: above 1440 there is one step');
}
// open PRs: only a snapshot state of open counts
{
  const prs = [{ repository: 'o/open', number: 1, snapshot: { state: 'open' } }, { repository: 'o/merged', number: 2, snapshot: { state: 'merged' } }, { repository: 'o/closed', number: 3, snapshot: { state: 'closed' } }, { repository: 'o/none', number: 4 }, { repository: 'o/null', number: 5, snapshot: { state: null } }, { repository: 'o/watched', number: 6, watch: { x: 1 }, snapshot: { state: 'open' } }];
  qfresh([{ id: 'q-pr', quiet: 70, payload: { pullRequests: prs } }]);
  await tick(0);
  const blob = JSON.parse(qCallList()[0].blob).threads[0];
  same(blob.openPrs, [{ repo: 'o/open', number: 1, watched: false }, { repo: 'o/watched', number: 6, watched: true }], 'quiet: the judge gets only open PRs, and whether T3 watches them');
}

// 2. Verdicts and steps. Only a handoff sends; the key is `<message id>|<step>`; a new step re-arms; a thread is judged at most five times for one message.
for (const v of ['done', 'waiting', 'unclear']) {
  qfresh([{ id: 'q-v', quiet: 70 }], { default: v });
  const before = qSent();
  await tick(0);
  same([qSent() - before, Object.values(savedQuiet()).map((e) => e.verdict)], [0, [v]], `quiet: ${v} sends nothing and is remembered`);
  same(quietRows().filter((r) => r.outcome === 'judged').length, 1, `quiet: ${v} is logged`);
}
{
  qfresh([{ id: 'q-h', quiet: 0 }], { verdicts: { 'q-h': 'handoff' } });
  const before = qSent();
  const noticed = [];
  for (const m of [50, 60, 70, 120, 240, 241, 720, 1440, 2000]) {
    const sentBefore = qSent();
    const t = await tick(m);
    noticed.push([m, qSent() - sentBefore, t.found.quietToJudge]);
  }
  same(noticed, [[50, 0, 0], [60, 1, 1], [70, 0, 0], [120, 1, 1], [240, 1, 1], [241, 0, 0], [720, 1, 1], [1440, 1, 1], [2000, 0, 0]], 'quiet: one notice at each of the five steps and none between or after');
  same(qSent() - before, 5, 'quiet: exactly five notices for one unanswered message');
  const note = sends().slice(-1)[0];
  same([note.args.includes('coord-thread'), note.stdin.includes('"Title q-h" (q-h)'), /quiet 1440 min/.test(note.stdin)], [true, true, true], 'quiet: the notice goes to the Coordinator thread and names the thread');
  const row = quietRows().filter((r) => r.outcome === 'judged').pop();
  same([row.threads[0].verdict, row.notice], ['handoff', 'sent'], 'quiet: the row holds the verdict and the send outcome');
}
{
  qfresh([{ id: 'q-h2', quiet: 0 }], { verdicts: { 'q-h2': 'handoff' } });
  process.env.WATCHDOG_QUIET_MINUTES = '120';
  const got = [];
  for (const m of [60, 120, 240, 720, 1440]) { const b = qSent(); await tick(m); got.push(qSent() - b); }
  same(got, [0, 1, 1, 1, 1], 'quiet: WATCHDOG_QUIET_MINUTES=120 moves the first step and gives four steps');
  delete process.env.WATCHDOG_QUIET_MINUTES;
}
// A new message re-arms the thread and a reported thread that got one is a `left` row with reason new-message.
{
  qfresh([{ id: 'q-new', quiet: 70, msgId: 'm-old' }], { verdicts: { 'q-new': 'handoff' } });
  await tick(0);
  const sentBefore = qSent();
  qdb([{ id: 'q-new', messages: [{ id: 'm-old', quiet: 70 }, { id: 'm-new', quiet: 5 }] }]);
  await tick(10);
  same(quietRows().filter((r) => r.outcome === 'left').map((r) => [r.threadId, r.reason]), [['q-new', 'new-message']], 'quiet: a new message is one left row, new-message');
  same(Object.keys(savedQuiet()), [], 'quiet: the old key is gone');
  await tick(70);
  same([qSent() - sentBefore, savedQuiet()['q-new'].msgId], [1, 'm-new'], 'quiet: the new message is judged and noticed on its own key');
  await tick(80);
  same(quietRows().filter((r) => r.outcome === 'left').length, 1, 'quiet: no second left row');
}
// `left` reasons, first match wins; a dropped non-handoff is silent; a settled thread with nothing to judge is still one row, once.
for (const [what, patch, reason] of [['settled', { payload: { settledAt: new Date(T0).toISOString() } }, 'settled'], ['archived', { archived: true }, 'archived'], ['a run started', { runStatus: 'running' }, 'run-started']]) {
  qfresh([{ id: 'q-l', quiet: 70, msgId: 'm1' }], { verdicts: { 'q-l': 'handoff' } });
  await tick(0);
  qdb([{ id: 'q-l', quiet: 70, msgId: 'm1', ...patch }]);
  const t = await tick(10);
  same([t.found.quietItems.length, quietRows().filter((r) => r.outcome === 'left').map((r) => r.reason)], [0, [reason]], `quiet: left reason ${what}, with nothing to judge`);
  await tick(20);
  same([quietRows().filter((r) => r.outcome === 'left').length, Object.keys(savedQuiet())], [1, []], `quiet: ${what} is one row, once, and the key is gone`);
}
{
  qfresh([{ id: 'q-l', quiet: 70, msgId: 'm1' }], { verdicts: { 'q-l': 'handoff' } });
  await tick(0);
  qdb([{ id: 'q-l', messages: [{ id: 'm1', quiet: 70 }, { id: 'm2', quiet: 5 }], runStatus: 'running' }]);
  await tick(10);
  same(quietRows().filter((r) => r.outcome === 'left').map((r) => r.reason), ['new-message'], 'quiet: a new message plus an open run is new-message, not run-started');
  qfresh([{ id: 'q-l', quiet: 70 }]);
  await tick(0);
  qdb([{ id: 'q-l', quiet: 70, archived: true }]);
  await tick(10);
  same([quietRows().filter((r) => r.outcome === 'left').length, Object.keys(savedQuiet())], [0, []], 'quiet: a dropped done entry writes no left row');
  qfresh([{ id: 'q-l', quiet: 70, msgId: 'm1' }], { verdicts: { 'q-l': 'handoff' } });
  await tick(0);
  fs.writeFileSync(alertedFile, JSON.stringify({ ...alertedNow(), quiet: { ...alertedNow().quiet, 'bad id; DROP': { key: 'k|60', msgId: 'x', verdict: 'handoff' } } }));
  await tick(10);
  same(quietRows().filter((r) => r.outcome === 'left').map((r) => [r.threadId, r.reason]), [['bad id; DROP', 'other']], 'quiet: an id that fails validation is never queried and is reason other');
}
// A failed save of the alerted file does not lose the drop: the left row is written once, after the drop is saved.
{
  qfresh([{ id: 'q-l', quiet: 70, msgId: 'm1' }], { verdicts: { 'q-l': 'handoff' } });
  await tick(0);
  qdb([{ id: 'q-l', quiet: 70, msgId: 'm1', archived: true }]);
  qCfg.crash = true; qWrite();
  await tick(10);
  await tick(20);
  same(quietRows().filter((r) => r.outcome === 'left').length, 1, 'quiet: with a judge that crashes, a left row is still written once');
}
// No Coordinator thread id: send-error, no t3 call, and the handoff key is not saved.
{
  qfresh([{ id: 'q-nc', quiet: 70 }, { id: 'q-nd', quiet: 80 }], { verdicts: { 'q-nc': 'handoff' } });
  delete process.env.AGENT_COORDINATOR_THREAD_ID;
  const file = path.join(opsDir, 'coordinator-thread-id');
  fs.rmSync(file, { force: true });
  const before = qSent();
  await tick(0);
  same([qSent() - before, quietRows().filter((r) => r.outcome === 'send-error').length, Object.keys(savedQuiet())], [0, 1, ['q-nd']], 'quiet: no Coordinator id logs send-error, runs no t3, saves the done key but not the handoff');
  process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
  await tick(10);
  same([qSent() - before, Object.keys(savedQuiet()).sort()], [1, ['q-nc', 'q-nd']], 'quiet: the next tick retries and sends once');
}
// A send that fails: the handoff key is not saved, the done key is; the retry sends once; nothing counts as a fault.
{
  qfresh([{ id: 'q-sa', quiet: 70 }, { id: 'q-sb', quiet: 80 }], { verdicts: { 'q-sa': 'handoff' } });
  setSendMode('fail');
  const t = await tick(0);
  same([Object.keys(savedQuiet()), quietRows().some((r) => r.outcome === 'send-error')], [['q-sb'], true], 'quiet: a failed send keeps the done key and drops the handoff key');
  const sendErr = quietRows().find((r) => r.outcome === 'send-error');
  same([sendErr && sendErr.route, typeof (sendErr && sendErr.sendDetail), sendErr && sendErr.sendDetail !== ''], ['direct', 'string', true], 'quiet: a send-error row says which route failed and why (the bounded reason sendToThread gave)');
  const scan = await stewardsMod.scanCandidates(T0 + 10 * MIN);
  same([scan.workflowFailures, scan.notifyFailures, scan.agentCheckErrors, scan.crashedRuns], [0, 0, 0, 0], 'quiet: a send-error is no workflow failure and no fault');
  setSendMode('ok');
  const before = qSent();
  await tick(20);
  same(qSent() - before, 1, 'quiet: the retry sends once');
}

// 3. The cap. 25 new threads: 20 on tick 1, the other 5 on tick 2 (the first 20 are not judged again), none on tick 3.
{
  qfresh(Array.from({ length: 25 }, (_, i) => ({ id: `q-c${String(i).padStart(2, '0')}`, quiet: 61 + i })));
  const a = await tick(0), b = await tick(10), c = await tick(20);
  same([a.found.quietThreads, a.found.quietToJudge, b.found.quietToJudge, c.found.quietToJudge], [25, 20, 5, 0], 'quiet: 25 threads are judged 20, then 5, then 0');
  if (!a.found.quietInfo.includes('judging 20 of 25')) fail(`quiet: the capped info line: ${a.found.quietInfo}`);
  const ids = qCallList().map((c) => c.ids);
  same([ids[0].length, ids[1].length, new Set([...ids[0], ...ids[1]]).size], [20, 5, 25], 'quiet: no thread is judged twice');
  same(ids[0][0], 'q-c24', 'quiet: longest-quiet first');
}

// 4. Failing threads.
{
  // A lone poison thread: backoff 30, 60, 120, 240; never more than 2 error rows in any 62 minutes; never reaches the shared threshold of 5.
  qfresh([{ id: 'q-p', quiet: 70 }], { fail: ['q-p'] });
  const maxErr = [];
  for (let k = 0; k <= 80; k++) { const t = await tick(k * 10); maxErr.push(t.found.agentCheckErrors); }
  const rows = acQuiet().filter((r) => r.outcome === 'error');
  same([maxIn(rows, W62) <= 2, Math.max(...maxErr) < 5, rows.length <= 6], [true, true, true], `quiet: a lone poison thread writes at most 2 error rows in any 62 minutes (rows ${rows.map((r) => (Date.parse(r.utc) - T0) / MIN)})`);
  same(maxIn(rows.slice(3), W62) <= 1, true, `quiet: after the first few tries a failing thread writes at most 1 error row an hour (rows ${rows.map((r) => (Date.parse(r.utc) - T0) / MIN)})`);
  same(quietRows().some((r) => r.outcome === 'judged' && (r.threads || []).some((t) => t.verdict)), false, 'quiet: a poison thread never gets a verdict');
  // the same across a step boundary with a first step of 90 (the case a per-key delay broke)
  qfresh([{ id: 'q-p', quiet: 95 }], { fail: ['q-p'] }); process.env.WATCHDOG_QUIET_MINUTES = '90';
  for (let k = 0; k <= 30; k++) await tick(k * 10);
  delete process.env.WATCHDOG_QUIET_MINUTES;
  same(maxIn(acQuiet().filter((r) => r.outcome === 'error'), W62) <= 2, true, 'quiet: and across the 90 to 120 step boundary');
  // Another command's own error rows plus a poison thread stay under the shared threshold of 5 (the poison thread uses at most 2 of it)
  qfresh([{ id: 'q-p', quiet: 70 }], { fail: ['q-p'] });
  writeJsonl(acLog, [0, 1].map((i) => ({ utc: new Date(T0 + 5 * MIN + i).toISOString(), action: 'triage', outcome: 'error' })));
  let worst = 0;
  for (let k = 0; k <= 12; k++) { const t = await tick(k * 10); worst = Math.max(worst, t.found.agentCheckErrors); }
  same(worst < 5, true, `quiet: two other errors plus a poison thread stay under the threshold (${worst})`);
}
{
  // Two failing threads in one batch: tries are counted, both are parked after 3, and the error rows stay under the threshold.
  qfresh([{ id: 'q-f1', quiet: 125 }, { id: 'q-f2', quiet: 124 }], { fail: ['q-f1', 'q-f2'] }); process.env.WATCHDOG_QUIET_MINUTES = '120';
  let worst = 0;
  for (let k = 0; k <= 20; k++) { const t = await tick(k * 10); worst = Math.max(worst, t.found.agentCheckErrors); }
  delete process.env.WATCHDOG_QUIET_MINUTES;
  const rows = acQuiet().filter((r) => r.outcome === 'error');
  same([maxIn(rows, W62) <= 4, worst < 5, rows.length], [true, true, 6], `quiet: two always-failing threads write 2 attempts of 2 rows in 62 minutes, then are parked after 3 tries (${rows.length} rows)`);
  same(Object.values(savedQuiet()).map((e) => e.verdict), ['error', 'error'], 'quiet: both are parked as error and never sent');
}
{
  // Two failing threads at the head of the queue with three good ones behind: the batch stops, no try is counted, and the next tick judges the good ones.
  qfresh([{ id: 'q-f1', quiet: 200 }, { id: 'q-f2', quiet: 190 }, { id: 'q-g1', quiet: 100 }, { id: 'q-g2', quiet: 99 }, { id: 'q-g3', quiet: 98 }], { fail: ['q-f1', 'q-f2'] });
  await tick(0);
  same([Object.keys(savedTries()).sort(), Object.values(savedTries()).map((t) => t.n)], [['q-f1', 'q-f2'], [0, 0]], 'quiet: a stopped batch counts no try but sets a retry-after');
  const t = await tick(10);
  same([t.found.quietItems.map((i) => i.threadId), Object.keys(savedQuiet()).sort()], [['q-g1', 'q-g2', 'q-g3'], ['q-g1', 'q-g2', 'q-g3']], 'quiet: the next tick judges the three behind them');
}
{
  // A poison thread in a healthy batch (a fresh good thread comes due each time it is tried): a counted try each attempt, parked on the third, nothing sent for it.
  const sentStart = qSent();
  process.env.WATCHDOG_QUIET_MINUTES = '120';
  qfresh([{ id: 'q-p', quiet: 125 }, { id: 'q-g0', quiet: 125 }, { id: 'q-g1', quiet: 95 }, { id: 'q-g2', quiet: 35 }], { fail: ['q-p'], verdicts: { 'q-p': 'handoff' } });
  for (let k = 0; k <= 15; k++) await tick(k * 10);
  delete process.env.WATCHDOG_QUIET_MINUTES;
  const rows = acQuiet().filter((r) => r.outcome === 'error');
  same([rows.length, savedQuiet()['q-p'] && savedQuiet()['q-p'].verdict, maxIn(rows, W62) <= 2, qSent() - sentStart], [3, 'error', true, 0], 'quiet: a poison thread in a healthy batch is parked after 3 counted tries and nothing is sent for it');
}
{
  // An outage with 20 threads: 2 error rows a tick; no try counted and no error key; the existing alert comes on tick 4 (the scan of tick 4 sees the 6 rows of ticks 1 to 3); recovery within 30 minutes of each error.
  qfresh(Array.from({ length: 20 }, (_, i) => ({ id: `q-o${String(i).padStart(2, '0')}`, quiet: 61 + i })), { failAll: true });
  const errs = [];
  for (let k = 0; k < 3; k++) errs.push((await tick(k * 10)).found.agentCheckErrors);
  qCfg.failAll = false; qWrite();
  errs.push((await tick(30)).found.agentCheckErrors);
  same(errs, [0, 2, 4, 6], 'quiet: the error rows build up 2 a tick and reach the threshold of 5 (the existing alert) on tick 4, not before');
  same([Object.values(savedTries()).every((t) => t.n === 0), Object.values(savedQuiet()).some((e) => e.verdict === 'error')], [true, false], 'quiet: an outage counts no try and saves no error key');
  for (let k = 4; k <= 8; k++) await tick(k * 10);
  same(Object.keys(savedQuiet()).length, 20, 'quiet: after recovery every thread is judged within 30 minutes of its own error');
}
{
  // No key: one error row a tick, nothing attempted, no retry-after; the existing alert comes on tick 6.
  qfresh(Array.from({ length: 3 }, (_, i) => ({ id: `q-k${i}`, quiet: 100 + i })), { noKey: true });
  const errs = [];
  for (let k = 0; k < 6; k++) errs.push((await tick(k * 10)).found.agentCheckErrors);
  same([errs, Object.keys(savedTries()), acQuiet().length], [[0, 1, 2, 3, 4, 5], [], 6], 'quiet: no key is one row a tick, sets no retry-after, and alerts on tick 6');
}
{
  // A partial failure: the stand-in gives verdicts to two, errors on two in a row and stops: those two get a counted try (another thread got a verdict), the rest get neither.
  qfresh(Array.from({ length: 6 }, (_, i) => ({ id: `q-m${i}`, quiet: 200 - i })), { fail: ['q-m2', 'q-m3'] });
  await tick(0);
  same([Object.keys(savedQuiet()).sort(), Object.keys(savedTries()).sort(), Object.values(savedTries()).map((t) => t.n)], [['q-m0', 'q-m1'], ['q-m2', 'q-m3'], [1, 1]], 'quiet: a partial batch saves the verdicts, counts one try for each failed thread, and leaves the unattempted alone');
}

// 5. The switch, the judge's failures, triage, the alerted file and message text.
{
  qfresh([{ id: 'q-s', quiet: 70 }]);
  const before = qCallList().length;
  process.env.STEWARD_WATCHDOG_QUIET = '0';
  const t = await tick(0);
  same([t.found.quietInfo, t.found.quietItems.length, qCallList().length - before, Object.keys(savedQuiet())], ['off', 0, 0, []], 'quiet: off by the env: no query, no call');
  delete process.env.STEWARD_WATCHDOG_QUIET;
  fs.writeFileSync(envFile, 'STEWARD_WATCHDOG_QUIET=0\n');
  same((await tick(0)).found.quietInfo, 'off', 'quiet: off by the file');
  fs.rmSync(envFile);
  same((await tick(0)).found.quietToJudge, 1, 'quiet: removing it turns it back on');
  // off or a failed query changes nothing in the remembered keys
  fs.writeFileSync(alertedFile, JSON.stringify({ ...alertedNow(), quiet: { 'q-gone': { key: 'x|60', msgId: 'x', verdict: 'handoff' } } }));
  process.env.STEWARD_WATCHDOG_QUIET = '0'; await tick(5); delete process.env.STEWARD_WATCHDOG_QUIET;
  same(Object.keys(savedQuiet()).includes('q-gone'), true, 'quiet: off leaves the remembered keys');
  process.env.WATCHDOG_SQLITE_BIN = 'sqlite3-not-here';
  const f = await stewardsMod.scanCandidates(T0 + 6 * MIN);
  process.env.WATCHDOG_SQLITE_BIN = 'sqlite3';
  same([f.quietInfo.startsWith('failed'), f.quietItems.length, Object.keys(savedQuiet()).includes('q-gone')], [true, 0, true], 'quiet: a failed query is an info line and changes nothing');
}
{
  // A judge that exits 1 or prints junk: nothing saved, a judge-error row with a fixed phrase, no fault, retried; never rejects.
  for (const [what, cfg] of [['exit 1', { crash: true }], ['bad json', { garbage: true }]]) {
    qfresh([{ id: 'q-j', quiet: 70 }], cfg);
    const t = await tick(0);
    same([Object.keys(savedQuiet()), quietRows().filter((r) => r.outcome === 'judge-error').length, t.j.errors], [[], 1, 1], `quiet: a judge ${what} saves nothing and logs judge-error`);
    if (!/^the quiet judge failed/.test(quietRows().pop().detail)) fail(`quiet: judge-error detail ${quietRows().pop().detail}`);
    const scan = await stewardsMod.scanCandidates(T0 + 10 * MIN);
    same([scan.workflowFailures, scan.crashedRuns, scan.agentCheckErrors], [0, 0, 0], `quiet: a judge ${what} is no fault`);
    qCfg.crash = false; qCfg.garbage = false; qWrite();
    same((await tick(10)).j.judged, 1, `quiet: and is retried next tick (${what})`);
  }
  // every outcome a quiet row can carry is no workflow failure
  qfresh([{ id: 'q-j', quiet: 70 }]);
  writeJsonl(wfLog, ['judged', 'left', 'judge-error', 'send-error', 'query-error', 'skipped'].map((outcome) => ({ utc: new Date(T0).toISOString(), workflow: WD, action: 'watchdog-quiet', outcome })));
  same((await stewardsMod.scanCandidates(T0)).workflowFailures, 0, 'quiet: no quiet outcome name counts as a workflow failure');
}
{
  // Triage gets no quiet field; the judge step's save keeps a key the scan wrote in the same tick; message text never leaves the judge path.
  const OWNER = 'OWNER-SENTINEL-4d1e', AGENT = 'AGENT-SENTINEL-77aa';
  qfresh([{ id: 'q-t', quiet: 70, messages: [{ role: 'user', createdBy: 'user', quiet: 90, text: `${OWNER} please hold` }, { role: 'assistant', quiet: 70, text: `${AGENT} holding until the lead says go` }] }], { verdicts: { 'q-t': 'handoff' } });
  const r = await runAsync(WD, {});
  same(r.result.outcome, 'healthy', 'quiet: a quiet thread alone is a healthy tick');
  const call = qCallList()[0];
  const sent = JSON.parse(call.blob).threads[0];
  same([sent.inboundFrom, sent.lastMessageFrom, sent.agentText.includes(AGENT), sent.inboundText.includes(OWNER)], ['owner', 'agent', true, true], 'quiet: the judge is sent the owner message and the agent message');
  for (const f of [wfLog, acLog, alertedFile, t3SendLog]) if (fs.existsSync(f) && new RegExp(`${OWNER}|${AGENT}`).test(fs.readFileSync(f, 'utf8'))) fail(`quiet: message text reached ${f}`);
  if (new RegExp(`${OWNER}|${AGENT}`).test(JSON.stringify(script.journal))) fail('quiet: message text reached a step result');
  same(calls(triageCalls), [], 'quiet: no triage call');
  const row = scans().pop();
  same([row.quietThreads, row.quietToJudge, /^ok: 1 quiet, 1 new to judge/.test(row.quiet)], [1, 1, true], 'quiet: the scan row carries the three fields');
  same(Object.keys(script.journal['scan-recent-logs']).includes('quietItems'), true, 'quiet: the step result carries the ids');
  same(Object.keys(script.journal['scan-recent-logs']).filter((k) => /^quiet/.test(k)), ['quietItems'], 'quiet: and no other quiet field');
  const r2 = await runAsync(WD, {});
  same([scans().pop().quietToJudge, qCallList().length, r2.stepNames ? r2.stepNames.includes('judge-quiet-threads') : 'n/a'], [0, 1, r2.stepNames ? false : 'n/a'], 'quiet: the next tick judges nothing and makes no model call');
}
{
  // A hard fault plus a quiet thread: triage sees no quiet field. A key the scan wrote in the tick survives the judge's save.
  qfresh([{ id: 'q-t', quiet: 70 }]);
  const rows = healthyDbRows(); rows.threads.push({ id: 'chat-stuck', title: 'Stalled one', ago: 45 }); rows.runs.push({ id: 'r-stuck', thread: 'chat-stuck' });
  rows.messages = [{ id: 'm-q', thread: 'q-t', role: 'assistant', at: T0 - 70 * MIN, text: 'holding' }]; rows.threads.push({ id: 'q-t', title: 'Title q-t', ago: 1, seat: 'seat-lead' }); rows.runs.push({ id: 'r-q', thread: 'q-t', status: 'completed', done: true });
  makeT3Db(t3DbFile, rows);
  ownerFixture();
  await runAsync(WD, {});
  const input = JSON.parse(fs.readFileSync(triageInput, 'utf8'));
  same(Object.keys(input).filter((k) => /quiet/i.test(k)), [], 'quiet: triage gets no quiet field');
  same(Object.keys(alertedNow().threads), ['chat-stuck|r-stuck'], 'quiet: the stalled-thread key survives the judge step\'s save');
  same(Object.keys(alertedNow().quiet), ['q-t'], 'quiet: and the quiet key is saved beside it');
}
// The real workflow end to end, and the proof run through the existing proof path.
{
  qfresh([{ id: 'q-w', quiet: 70 }], { verdicts: { 'q-w': 'handoff' } });
  const before = qSent();
  const r = await runAsync(WD, {});
  same([r.result.outcome, qSent() - before, scans().pop().quietToJudge], ['healthy', 1, 1], 'quiet: the workflow sends one notice and stays healthy');
  const proofDb = path.join(tmpRoot, 'qproof.sqlite'), proofAlerted = path.join(tmpRoot, 'qproof-alerted.json');
  fs.rmSync(proofAlerted, { force: true });
  qfresh([{ id: 'q-pr', quiet: 70 }], { verdicts: { 'q-pr': 'handoff' } });
  fs.copyFileSync(t3DbFile, proofDb);
  const realAlerted = fs.existsSync(alertedFile) ? fs.readFileSync(alertedFile, 'utf8') : null;
  const realRows = quietRows().length;
  const sentBefore = qSent();
  const first = await runAsync(WD, { proof: { t3Db: proofDb, alertedPath: proofAlerted } });
  same([first.result.outcome, qSent() - sentBefore, quietRows().length - realRows], ['proof', 0, 0], 'quiet: a proof run sends nothing and writes no watchdog-quiet row');
  const proofRow = logRows().filter((r) => r.action === 'watchdog-scan-proof').pop();
  same([proofRow.quietThreads, proofRow.quietToJudge], [1, 1], 'quiet: the proof row carries the quiet fields');
  const pr = logRows().filter((r) => r.action === 'watchdog-quiet-proof');
  same([pr.length, pr[0].notice.length > 240, pr[0].notice.includes('q-pr')], [1, false, true], 'quiet: the notice is in a watchdog-quiet-proof row');
  same(fs.existsSync(alertedFile) ? fs.readFileSync(alertedFile, 'utf8') : null, realAlerted, 'quiet: the real alerted file is unchanged by a proof run');
  const second = await runAsync(WD, { proof: { t3Db: proofDb, alertedPath: proofAlerted } });
  same([logRows().filter((r) => r.action === 'watchdog-scan-proof').pop().quietToJudge, qCallList().length], [0, 1], 'quiet: the second proof run has 0 new to judge and makes no call');
}
// The #923 shape through the real replay-db: a thread whose PR merged after the cut-off replays as quiet, with that PR open; the scan runs on the scratch database with no missing table.
{
  const srcDb = path.join(tmpRoot, 'qreplay-src.sqlite'), replayDb = path.join(tmpRoot, 'qreplay.sqlite'), replayAlerted = path.join(tmpRoot, 'qreplay-alerted.json');
  fs.rmSync(replayAlerted, { force: true });
  const iso = (m) => new Date(T0 - m * MIN).toISOString();
  const prs = [{ repository: 'o/r', number: 923, linkedAt: iso(100), snapshot: { state: 'merged', mergedAt: iso(5), closedAt: iso(5) } }];
  qfresh([{ id: 'q-923', quiet: 400, msgId: 'message:mcp:q-923:native-item:msg_01%3Atext%3A0', payload: { pullRequests: prs, settledAt: iso(20) } }], { verdicts: { 'q-923': 'handoff' } });
  fs.copyFileSync(t3DbFile, srcDb);
  execFileSync('sqlite3', [srcDb], { input: `UPDATE orchestration_v2_projection_runs SET completed_at = '${iso(399)}' WHERE thread_id = 'q-923';` }); // the run ended a minute after the last message, well before the cut-off
  const sourceBefore = fs.readFileSync(srcDb);
  const bench = path.resolve(wfDir, '..', '..', 'scripts', 'quiet-bench.py');
  const out = execFileSync('python3', ['-I', bench, 'replay-db', 'q-923', '--before', iso(30), '--out', replayDb, '--db', srcDb], { env: { ...process.env, QUIET_BENCH_LOG: path.join(tmpRoot, 'qbench.jsonl') }, encoding: 'utf8' });
  same(out.includes('about 65 minutes old'), true, 'replay: the last message is aged to about 65 minutes');
  same(Buffer.compare(sourceBefore, fs.readFileSync(srcDb)), 0, 'replay: the source database is untouched');
  const sentBefore = qSent();
  const first = await runAsync(WD, { proof: { t3Db: replayDb, alertedPath: replayAlerted } });
  const row = logRows().filter((r) => r.action === 'watchdog-scan-proof').pop();
  same([first.result.outcome, row.quietThreads, row.quietToJudge, qSent() - sentBefore], ['proof', 1, 1, 0], 'replay: the scan on the replay database finds the one quiet thread and sends nothing');
  const call = qCallList().pop();
  same([call.ids, JSON.parse(call.blob).threads[0].openPrs], [['q-923'], [{ repo: 'o/r', number: 923, watched: false }]], 'replay: the judge is asked once, with the PR that merged after the cut-off shown open');
  const pr = logRows().filter((r) => r.action === 'watchdog-quiet-proof').pop();
  same(pr.notice.includes('q-923'), true, 'replay: the proof notice names the thread');
  await runAsync(WD, { proof: { t3Db: replayDb, alertedPath: replayAlerted } });
  same([logRows().filter((r) => r.action === 'watchdog-scan-proof').pop().quietToJudge, qCallList().length], [0, 1], 'replay: the second run has 0 new to judge and makes no call');
}
// An old journal: a `scan-recent-logs` result saved before the change decodes against the schema the code registered; the harness guard proves the decode can fail.
{
  const schema = stepReturns['scan-recent-logs'];
  if (!schema) fail('quiet: the harness did not record scan-recent-logs returns');
  const old = { enabled: true, errorsLastHour: 0, workflowFailures: 0, crashedRuns: 0, notifyFailures: 0, traceErrors: 0, planeSyncFailures: 0, planeSyncStale: 0, linksExpiring: 0, missedWakes: 0, incompleteApprovals: 0, candidateCount: 0, details: '' };
  decodeReply(schema, old, 'old journal');
  let threw = false;
  try { decodeReply(schema, { ...old, details: undefined }, 'bad'); } catch { threw = true; }
  same(threw, true, 'harness guard: decodeReply rejects a missing required key');
  decodeReply(schema, { ...old, quietItems: [{ threadId: 'a', msgId: 'b', step: 60, quietMinutes: 61 }] }, 'new');
  threw = false;
  try { decodeReply(schema, { ...old, quietItems: [{ threadId: 'a' }] }, 'bad2'); } catch { threw = true; }
  same(threw, true, 'harness guard: a present optional key is still checked');
}

// 12k. Quiet threads waiting on the owner: a thread that an open ledger row points at is left out of the notice, the judge and the remembered keys, and is judged once the row closes.
// The stand-in ledger answers `list asks --state open --json` and `list workstreams --json` from a state file; `mode` makes every call exit 1 ('exit'), print junk ('junk') or print `{}` ('object'). Each call is appended to a calls file.
const lState = path.join(tmpRoot, 'ledger-state.json');
const lCalls = path.join(tmpRoot, 'ledger-calls.log');
const lScript = path.join(tmpRoot, 'ledger-standin.js');
fs.writeFileSync(lScript, [
  "const fs = require('fs');",
  `const st = JSON.parse(fs.readFileSync(${JSON.stringify(lState)}, 'utf8'));`,
  "const args = process.argv.slice(2).join(' ');",
  `fs.appendFileSync(${JSON.stringify(lCalls)}, args + '\\n');`,
  "if (st.mode === 'exit') process.exit(1);",
  "if (st.mode === 'junk') { process.stdout.write('{not json'); process.exit(0); }",
  "if (st.mode === 'object') { process.stdout.write('{}'); process.exit(0); }",
  "process.stdout.write(JSON.stringify(args === 'list asks --state open --json' ? st.asks : args === 'list workstreams --json' ? st.workstreams : []));",
].join('\n'));
const lBin = fakeBin('ledger', `exec '${process.execPath}' '${lScript}' "$@"`);
const lSet = (cfg) => fs.writeFileSync(lState, JSON.stringify({ asks: [], workstreams: [], mode: 'ok', ...cfg }));
const lCallList = () => (fs.existsSync(lCalls) ? fs.readFileSync(lCalls, 'utf8').trim().split('\n').filter(Boolean) : []);
// Call after qfresh, which resets the ledger path to a missing one.
const ledgerFresh = (cfg) => { lSet(cfg); fs.rmSync(lCalls, { force: true }); process.env.WATCHDOG_LEDGER_BIN = lBin; };
{
  // Case 1: an open row whose worker is the thread (with the t3: prefix, or bare) skips it: not judged, not remembered, not noticed; the info line counts it. Once the rows close, both are judged.
  qfresh([{ id: 'q-ask-t3', quiet: 70 }, { id: 'q-ask-bare', quiet: 70 }]);
  ledgerFresh({ asks: [{ id: 1, worker: 't3:q-ask-t3', workstream: 'ws-a', state: 'open', question: 'Q1' }, { id: 2, worker: 'q-ask-bare', workstream: 'ws-b', state: 'open', question: 'Q2' }] });
  const judgeBefore = qCallList().length;
  const sentBefore = qSent();
  const t = await tick(0);
  same([t.found.quietThreads, t.found.quietToJudge, t.found.quietItems.length, t.found.quietInfo, qCallList().length - judgeBefore, qSent() - sentBefore, Object.keys(savedQuiet())],
    [0, 0, 0, 'ok: 0 quiet, 0 new to judge (first step 60 min), 2 waiting on owner (open ask)', 0, 0, []], 'ledger: two open rows skip two threads: none judged, none noticed, none remembered');
  lSet({ asks: [] });
  const t2 = await tick(10);
  same([t2.found.quietToJudge, t2.j.judged, Object.keys(savedQuiet()).sort(), t2.found.quietInfo], [2, 2, ['q-ask-bare', 'q-ask-t3'], 'ok: 2 quiet, 2 new to judge (first step 60 min)'], 'ledger: when the rows close, both are judged on the next tick');
}
{
  // Case 2: a thread is skipped through a ledger workstream: an open row names the workstream (by its worker or its workstream) and the workstream's conversation or pane is the thread. A workstream no open row names skips nothing.
  qfresh([{ id: 'q-ws-conv', quiet: 70 }, { id: 'q-ws-pane', quiet: 70 }, { id: 'q-ws-free', quiet: 70 }]);
  ledgerFresh({
    asks: [{ id: 3, worker: 'ws-one', workstream: '', state: 'open', question: 'Q3' }, { id: 4, worker: 'lead-x', workstream: 'ws-two', state: 'open', question: 'Q4' }],
    workstreams: [
      { name: 'ws-one', pane: '', conversation: 't3:mcp:q-ws-conv', state: 'open', status: 'waiting' },
      { name: 'ws-two', pane: 't3:q-ws-pane', conversation: '', state: 'open', status: 'waiting' },
      { name: 'ws-free', pane: '', conversation: 't3:mcp:q-ws-free', state: 'open', status: 'working' },
    ],
  });
  const t = await tick(0);
  same([t.found.quietThreads, t.found.quietToJudge, t.found.quietInfo, qCallList().map((c) => c.ids), t.j.judged, Object.keys(savedQuiet())],
    [1, 1, 'ok: 1 quiet, 1 new to judge (first step 60 min), 2 waiting on owner (open ask)', [['q-ws-free']], 1, ['q-ws-free']], 'ledger: the two threads an open row reaches through a workstream are skipped; the free one is judged');
}
{
  // Case 3: no row for the thread, or only a closed one, judges it as before; the info line is unchanged and the ledger is still asked (both commands).
  for (const [what, asks] of [['no row', []], ['a closed row', [{ id: 9, worker: 't3:q-open-none', workstream: 'ws-c', state: 'closed', question: 'Q9' }]]]) {
    qfresh([{ id: 'q-open-none', quiet: 70 }]);
    ledgerFresh({ asks, workstreams: [{ name: 'ws-c', pane: '', conversation: 't3:mcp:q-open-none', state: 'closed', status: 'done' }] });
    const t = await tick(0);
    same([t.found.quietInfo, t.j.judged, Object.keys(savedQuiet()), lCallList().sort()],
      ['ok: 1 quiet, 1 new to judge (first step 60 min)', 1, ['q-open-none'], ['list asks --state open --json', 'list workstreams --json']], `ledger: ${what} judges the thread as before`);
  }
}
{
  // Case 4: a ledger that fails, or prints something other than two JSON arrays, skips nothing (even where a row would match); the info line ends with ', ledger failed'.
  for (const mode of ['exit', 'junk', 'object']) {
    qfresh([{ id: 'q-led', quiet: 70 }]);
    ledgerFresh({ asks: [{ id: 5, worker: 't3:q-led', workstream: '', state: 'open', question: 'Q5' }], mode });
    const t = await tick(0);
    same([t.found.quietInfo, t.found.quietToJudge, t.j.judged, t.found.workflowFailures + t.found.crashedRuns],
      ['ok: 1 quiet, 1 new to judge (first step 60 min), ledger failed', 1, 1, 0], `ledger: a ledger that ${mode} skips nothing`);
  }
}
{
  // Case 5: a thread already alerted as a handoff keeps its key while an open row names it: no `left` row, no second notice. Once the row closes, the same key is still not noticed again.
  qfresh([{ id: 'q-alerted-ask', quiet: 70 }], { verdicts: { 'q-alerted-ask': 'handoff' } });
  ledgerFresh({ asks: [] });
  const sent0 = qSent();
  const t0 = await tick(0);
  same([t0.j.judged, savedQuiet()['q-alerted-ask'] && savedQuiet()['q-alerted-ask'].verdict, qSent() - sent0], [1, 'handoff', 1], 'ledger: a handoff is noticed once before the row opens');
  lSet({ asks: [{ id: 6, worker: 't3:q-alerted-ask', workstream: '', state: 'open', question: 'Q6' }] });
  const sent10 = qSent();
  const t10 = await tick(10);
  same([t10.found.quietThreads, t10.found.quietToJudge, t10.found.quietInfo, quietRows().filter((r) => r.outcome === 'left').length, savedQuiet()['q-alerted-ask'] && savedQuiet()['q-alerted-ask'].verdict, qSent() - sent10],
    [0, 0, 'ok: 0 quiet, 0 new to judge (first step 60 min), 1 waiting on owner (open ask)', 0, 'handoff', 0], 'ledger: an alerted thread that gains an open row gets no left row and no notice, and keeps its key');
  lSet({ asks: [] });
  const sent20 = qSent();
  const t20 = await tick(20);
  same([t20.found.quietToJudge, qSent() - sent20, quietRows().filter((r) => r.outcome === 'left').length, Object.keys(savedQuiet())], [0, 0, 0, ['q-alerted-ask']], 'ledger: once the row closes, the same key is not noticed again');
}
process.env.WATCHDOG_LEDGER_BIN = '/nonexistent/ledger';

// 10b. Proof on a replay of a real thread (manual: REAL_REPLAY_DB=<a scratch database from `quiet-bench.py replay-db`>). The stand-in judge answers handoff; only ids, counts, open PRs and the notice are printed.
if (process.env.REAL_REPLAY_DB) {
  const rdb = path.join(tmpRoot, 'qreal.sqlite'), ralerted = path.join(tmpRoot, 'qreal-alerted.json');
  fs.copyFileSync(process.env.REAL_REPLAY_DB, rdb); // proof paths must sit under the private temp folder
  qfresh([], { default: 'handoff' });
  fs.rmSync(ralerted, { force: true });
  const realRowsBefore = quietRows().length;
  await runAsync(WD, { proof: { t3Db: rdb, alertedPath: ralerted } });
  const r1 = logRows().filter((r) => r.action === 'watchdog-scan-proof').pop();
  const c1 = qCallList().pop();
  if (!c1) console.log('REPLAY-PROOF no judge call; scan row ' + JSON.stringify({ quiet: r1.quiet, quietThreads: r1.quietThreads, quietToJudge: r1.quietToJudge }));
  const prsSeen = !c1 ? [] : JSON.parse(c1.blob).threads.map((t) => ({ id: t.threadId, quietMinutes: t.quietMinutes, openPrs: t.openPrs, lastMessageFrom: t.lastMessageFrom, step: t.step }));
  const notice = logRows().filter((r) => r.action === 'watchdog-quiet-proof').pop();
  await runAsync(WD, { proof: { t3Db: rdb, alertedPath: ralerted } });
  const r2 = logRows().filter((r) => r.action === 'watchdog-scan-proof').pop();
  console.log('REPLAY-PROOF ' + JSON.stringify({ first: { quiet: r1.quiet, quietThreads: r1.quietThreads, quietToJudge: r1.quietToJudge }, judged: prsSeen, notice: notice && notice.notice, second: { quiet: r2.quiet, quietThreads: r2.quietThreads, quietToJudge: r2.quietToJudge }, callsAfterSecond: qCallList().length, realQuietRowsAdded: quietRows().length - realRowsBefore }));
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

// 13. Open items through the real watchdog (S1, stewards.ts, processOpenItems): a paused run is tracked and told to its lead at first sight, in the scan that finds it, and is
// not counted as a crashed run; `STEWARD_WATCHDOG_OPEN=0` in watchdog.env stops the message and keeps the item, and taking it out sends the first sight; a run that resumes and
// runs keeps its first sight, and a re-pause on the same step is told to the lead without a second first sight. `t3` is a stand-in that answers `workflow show` from a file per run.
fresh12();
{
  const wdShowDir = path.join(tmpRoot, 'wd-show');
  fs.mkdirSync(wdShowDir, { recursive: true });
  process.env.WATCHDOG_T3_LIST_FILE = '';
  process.env.WATCHDOG_T3_BIN = fakeBin('t3-open', [
    'case "$1 $2" in',
    `  "workflow show") f='${wdShowDir}'/"$3".json; if [ -f "$f" ]; then cat "$f"; else echo "Workflow run $3 was not found." >&2; exit 1; fi ;;`,
    `  "thread show") echo '{"thread":{"settled":false,"archived":false}}' ;;`,
    `  "workflow list") echo '${jsonList(['paused', 'change'])}' ;;`,
    '  *) exit 9 ;;',
    'esac',
  ].join('\n'));
  const pausedFile = path.join(tmpRoot, 'wd-paused.json');
  process.env.WATCHDOG_T3_PAUSED_LIST_FILE = pausedFile;
  const setRuns = (rows) => {
    for (const [id, status] of rows) {
      const step = { name: 'agent implement', status: status === 'paused' ? 'paused' : 'running', attempts: 3, detail: 'Missing key' };
      fs.writeFileSync(path.join(wdShowDir, `${id}.json`), JSON.stringify({ run: { id, workflow: 'change', status, endedAt: null }, steps: [{ name: 'resolve-thread', status: 'completed', result: { threadId: 'lead-wd' } }, step] }));
    }
    fs.writeFileSync(pausedFile, JSON.stringify(rows.filter((r) => r[1] === 'paused').map(([id, , pauses]) => ({ runId: id, workflow: 'change', status: 'paused', pauses, detail: '' }))));
  };
  const leadSends = () => sends().filter((x) => x.args[2] === 'lead-wd');
  const itemsNow = () => JSON.parse(fs.readFileSync(path.join(opsDir, 'open-items.json'), 'utf8')).items;

  setRuns([['wd-open-1', 'paused', 1]]);
  const first = await runAsync(WD, {});
  same([first.result.outcome, first.result.triage, first.result.candidateCount], ['healthy', 'skipped', 0], 'a paused run is not a watchdog candidate (no crashedRuns, no triage)');
  const firstSent = leadSends();
  same(firstSent.length, 1, 'the first sight goes to the lead thread in the same scan');
  if (!firstSent[0].stdin.includes('Your run is paused.') || !firstSent[0].stdin.includes('t3 workflow resume wd-open-1')) fail(`the first sight lacks its text: ${firstSent[0].stdin}`);
  same(itemsNow()['wd-open-1:agent-implement'].owner, 'lead-wd', 'the item is tracked for the lead');

  // The way back, read by the real watchdog from watchdog.env: nothing is sent for a new paused run while it is off, and the list still takes the run.
  fs.writeFileSync(envFile, 'STEWARD_WATCHDOG_OPEN=0\n');
  setRuns([['wd-open-1', 'paused', 1], ['wd-open-2', 'paused', 1]]);
  const before2 = leadSends().length;
  const off = await runAsync(WD, {});
  same([off.result.outcome, off.result.candidateCount], ['healthy', 0], 'the switch does not change the watchdog result');
  same(leadSends().length - before2, 0, 'watchdog.env STEWARD_WATCHDOG_OPEN=0 still sent a message');
  same(itemsNow()['wd-open-2:agent-implement'].toldPauseCount, 0, 'the list did not take the new run while the switch was off');
  fs.rmSync(envFile, { force: true });
  const on = await runAsync(WD, {});
  same(on.result.candidateCount, 0, 'the watchdog is healthy with the switch back on');
  const sentOn = leadSends().slice(before2);
  same(sentOn.length, 1, 'taking the switch out sends the first sight of the new run, once');
  if (!sentOn[0].stdin.includes('Run: change wd-open-2')) fail(`the first sight is not for the new run: ${sentOn[0].stdin}`);

  // A resumed run that is running keeps its clock and gets no message; when it pauses again on the same step, the lead is told it paused again, and the first sight is not repeated.
  const firstSeen = itemsNow()['wd-open-1:agent-implement'].firstSeen;
  setRuns([['wd-open-1', 'running', 1]]);
  const beforeRun = leadSends().length;
  await runAsync(WD, {});
  same(leadSends().length - beforeRun, 0, 'a resumed run that is running was sent about');
  same(itemsNow()['wd-open-1:agent-implement'].firstSeen, firstSeen, 'a resumed run that is running lost its first sight');
  setRuns([['wd-open-1', 'paused', 2]]);
  await runAsync(WD, {});
  const again = leadSends().slice(beforeRun);
  same(again.length, 1, 'a re-pause on the same step is told to the lead once');
  if (!again[0].stdin.includes('Your paused run paused again (pause 2).')) fail(`the re-pause message lacks its text: ${again[0].stdin}`);
  same(itemsNow()['wd-open-1:agent-implement'].firstSeen, firstSeen, 'a resume-and-fail reset the clock');
  fs.rmSync(envFile, { force: true });
}


// 14. The wrapper's ask rows through the real pendingAsks (stewards.ts), read from the real workflows.jsonl. A paused run that waits on an unanswered ask is a gate (S2): it is left out of
// the open items, nothing is sent about it, and no item is written. Once the ask is answered, the same run is tracked and its first sight goes to its lead. A paused run on another
// ask name is never left out, whatever the unanswered ask is.
fresh12();
{
  const askShowDir = path.join(tmpRoot, 'ask-show');
  fs.mkdirSync(askShowDir, { recursive: true });
  process.env.WATCHDOG_T3_LIST_FILE = '';
  process.env.WATCHDOG_T3_BIN = fakeBin('t3-ask', [
    'case "$1 $2" in',
    `  "workflow show") f='${askShowDir}'/"$3".json; if [ -f "$f" ]; then cat "$f"; else echo "Workflow run $3 was not found." >&2; exit 1; fi ;;`,
    `  "thread show") echo '{"thread":{"settled":false,"archived":false}}' ;;`,
    `  "workflow list") echo '[]' ;;`,
    '  *) exit 9 ;;',
    'esac',
  ].join('\n'));
  const askPausedFile = path.join(tmpRoot, 'ask-paused.json');
  process.env.WATCHDOG_T3_PAUSED_LIST_FILE = askPausedFile;
  // A paused run: its detail is the ask it waits on (T3's list detail), its lead is lead-ask.
  const setPaused = (...rows) => {
    for (const [id, ask] of rows) {
      fs.writeFileSync(path.join(askShowDir, `${id}.json`), JSON.stringify({ run: { id, workflow: 'change', status: 'paused', endedAt: null }, steps: [{ name: 'resolve-thread', status: 'completed', result: { threadId: 'lead-ask' } }, { name: 'agent implement', status: 'paused', attempts: 1, detail: 'Missing key' }] }));
    }
    fs.writeFileSync(askPausedFile, JSON.stringify(rows.map(([id, ask]) => ({ runId: id, workflow: 'change', status: 'paused', pauses: 1, detail: ask }))));
  };
  const askRow = (outcome, ask) => ({ utc: iso(1000), workflow: 'change', run: 'ask-run', stage: 'ask-owner', outcome, ask, notified: outcome === 'ask-notified' });
  const itemsAsk = () => JSON.parse(fs.readFileSync(path.join(opsDir, 'open-items.json'), 'utf8')).items;
  const leadSendsAsk = (runId) => sends().filter((x) => x.args[2] === 'lead-ask' && x.stdin.includes(`Run: change ${runId}`));

  // 1. ask-p waits on an unanswered approve-plan; ask-m is paused on approve-merge, which nobody asked
  writeJsonl(wfLog, [askRow('ask-notified', 'approve-plan')]);
  setPaused(['ask-p', 'approve-plan'], ['ask-m', 'approve-merge']);
  const s1 = await runAsync(WD, {});
  same([s1.result.outcome, scans().slice(-1)[0].crashedRuns], ['healthy', 0], 'paused runs are never crashed runs');
  same(Object.keys(itemsAsk()), ['ask-m:agent-implement'], 'the run waiting on an unanswered question is left out; the other paused run is tracked');
  same(leadSendsAsk('ask-p').length, 0, 'the run waiting on an unanswered question was sent about');
  same(leadSendsAsk('ask-m').length, 1, 'the run on another question is told at first sight, once');

  // 2. the question is answered: ask-p is no longer excused, so it is tracked and its first sight goes to the lead
  writeJsonl(wfLog, [askRow('ask-notified', 'approve-plan'), askRow('ask-answered', 'approve-plan')]);
  const s2 = await runAsync(WD, {});
  same([s2.result.outcome, scans().slice(-1)[0].crashedRuns], ['healthy', 0], 'answered: still no crashed run');
  same(Object.keys(itemsAsk()).sort(), ['ask-m:agent-implement', 'ask-p:agent-implement'], 'answered: the run is tracked');
  same(leadSendsAsk('ask-p').length, 1, 'answered: the first sight goes to the lead once');
  same(leadSendsAsk('ask-m').length, 1, 'answered: the other run is not told again');
}

"""

WATCHDOG_END = r"""
console.log(JSON.stringify({ ok: true }));
});
"""

# The watchdog scenarios are composed from the pieces above, in order: WATCHDOG is the whole scenario (the crash, triage and plane-sync checks), and
# WATCHDOG_PLANE_LOG_ONLY is the setup, the plane-sync log and the real-CLI log check, and the ending, for the test that reads only that log. Each piece is written once.
WATCHDOG = WATCHDOG_SETUP + WATCHDOG_CRASH_AND_TRIAGE + WATCHDOG_PLANE_LOG + WATCHDOG_PLANE_SYNC + WATCHDOG_REAL_PLANE_LOG + WATCHDOG_REST + WATCHDOG_END
WATCHDOG_PLANE_LOG_ONLY = WATCHDOG_SETUP + WATCHDOG_PLANE_LOG + WATCHDOG_REAL_PLANE_LOG + WATCHDOG_END


# Real seconds. A scenario takes about 3 s alone and was seen past 60 s in a whole-suite run on a 4-CPU pod (the suite ran 20 times slower there): the bound
# is for a scenario that hangs (a blocked event loop never reaches its release), not for one that is slow.
HANG_GUARD = 300


def run_scenario_node(body, argv, timeout, env):
    """Keep the full harness out of a single exec argument (128 KiB on 4 KiB Linux)."""
    source = PRELUDE + body
    if not node_worker.isolated():
        return node_worker.run_node(source, argv, timeout, env)
    with tempfile.TemporaryDirectory() as td:
        script = Path(td) / "scenario.cjs"
        script.write_text(source, encoding="utf-8")
        # Remove the script path before loading it so the scenario still sees node -e's argv.
        return node_worker.run_node("require(process.argv.splice(1, 1)[0])", [str(script), *argv], timeout, env)


def run_harness(scenario, body, models=MODELS, extra=(), policy=None, approvals=None):
    """Run one scenario. `policy` (AGENT-41 run 4): a seats.json to read instead of the shipped one, for an enabled-route proof. `approvals`: a schedule-approvals.yaml to read instead of the shipped one, for a row the shipped file keeps off."""
    with tempfile.TemporaryDirectory() as td:
        # A private TMPDIR: a scenario that counts the temp files its client left must not count another run's (a run killed on its timeout leaves its own)
        private_tmp = Path(td) / "tmp"
        private_tmp.mkdir()
        r = run_scenario_node(body, [str(WF_DIR), str(approvals or APPROVALS), str(TS_LOADER), str(models), scenario, *extra], HANG_GUARD, {"XDG_STATE_HOME": td, "SEATS_POLICY_PATH": str(policy or SEATS / "seats.json"), "TMPDIR": str(private_tmp), "GATE_MOVERS_PATH": str(REPO / "dot_local/share/agent-harness/workflow_clients/gate-movers.json")})
    if r.returncode != 0 or "OBL-CROSSCHECK-FAIL" in r.stderr:
        raise AssertionError(f"{scenario} harness failed:\nSTDOUT: {r.stdout}\nSTDERR: {r.stderr}")
    return json.loads(r.stdout.strip().splitlines()[-1])


SEATS_POLICY = SEATS / "seats.json"


def real_route(harness):
    """(model, effort option id, effort value) for a route, read from the real seat data (seats.json and the seat-models fixture), not typed in.
    Each value is checked against the policy here, so a change to the real data fails in this helper, not in a dispatch case."""
    policy = json.loads(SEATS_POLICY.read_text(encoding="utf-8"))
    adapter = policy["t3_adapters"][harness]
    option = policy["harnesses"][harness]["effort_option"]
    if harness == "antigravity":
        main = json.loads(MODELS.read_text(encoding="utf-8"))["main"]
        model, value = main["model"], main["options"][0]["value"]
        assert main["options"][0]["id"] == option, option
    elif harness == "pi":
        entry = policy["models"]["gpt-sol-high"]
        assert entry["harness"] == "pi", entry
        model, value = entry["model"], entry["effort"]
    elif harness == "codex":
        model, value = "gpt-6.1-sol", "high"
        assert model in adapter["hidden_models"], model
    else:
        raise ValueError(harness)
    assert value in adapter["effort_values"], value
    return model, option, value


def full_seat(seat, instance_id, harness):
    """A seat entry the loader accepts on `harness`: its instance, its model, and its harness's effort option set to an allowed real value."""
    model, option, value = real_route(harness)
    return {**seat, "instanceId": instance_id, "model": model, "options": [{"id": option, "value": value}]}


def scratch_policy(td, enable=None):
    """A copy of the shipped seats.json in `td` with the adapter `enable` turned on. enable=None keeps the shipped flags."""
    policy = json.loads(SEATS_POLICY.read_text(encoding="utf-8"))
    if enable is not None:
        policy["t3_adapters"][enable]["enabled"] = True
    path = Path(td) / "seats-scratch.json"
    path.write_text(json.dumps(policy), encoding="utf-8")
    return path


def workflow_source(name):
    return (WF_DIR / name).read_text(encoding="utf-8")
