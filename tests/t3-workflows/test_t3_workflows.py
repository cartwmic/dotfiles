#!/usr/bin/env python3

"""Workflow runtime, schedule, prompt and suite receipt contracts.
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import suite_receipt_fixture as SRF  # noqa: E402
import node_worker  # noqa: E402
from harness_lib import AGENT_CHECK_DIR, EXPECTED_FILES, EXPECTED_K8S_CRONJOBS, EXPECTED_SCHEDULED, EXPECTED_SYSTEMD_TIMERS, EXPECTED_T3_REMINDERS, EXPECTED_T3_TASKS, EXPECTED_USER_TIMERS, LIFECYCLE, OMARCHY_STEWARDS, PLANE_CLIENT, REMOVED_STEWARDS, SKILLS_DIR, WF_DIR, run_harness, workflow_source  # noqa: E402


CONTRACT = r"""
runScenario(async () => {
// 1. isScheduleEnabledInText works for every approved schedule (workflows and the plane-sync timer), including the last entry
const approvalsRaw = fs.readFileSync(approvalsPath, 'utf8');
const scheduled = JSON.parse(process.argv[6]);
// where each approved schedule runs: the stewards and the link renewal on the pod, the watchdog on both machines, the systemd timers (no systemd in the pod) on omarchy, the two CronJobs in the homelab cluster
const userTimers = JSON.parse(process.argv[8]);
const t3Tasks = JSON.parse(process.argv[9]);
const reminders = JSON.parse(process.argv[10]);
const hostsOf = (n) => (n === 'watchdog-hourly' ? ['omarchy', 'agent-host'] : n === 'coordinator-clear' ? ['omarchy'] : n === 'steward-obligations' ? ['omarchy'] : userTimers.includes(n) ? ['omarchy'] : ['seedbox-sweeper', 'syncthing-watch', 'homelab-steward-renovate'].includes(n) ? ['homelab-cluster'] : n === 'pve-pool01-replicate' ? ['pve'] : reminders.includes(n) ? ['omarchy'] : t3Tasks.includes(n) ? ['budget-steward'] : ['agent-host']);
// The owner's reset (decision 6252) keeps the obligations steward off in the shipped file until the obligations kernel is wired: the one entry that is not enabled.
const shippedOff = ['steward-obligations'];
for (const name of scheduled) {
  const host = hostsOf(name)[0];
  if (shippedOff.includes(name)) {
    if (stewardsMod.isScheduleEnabledInText(approvalsRaw, name, host)) fail(`isScheduleEnabledInText returned true for the shipped-off entry: ${name}`);
    continue;
  }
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
    same(stewardsMod.isScheduleEnabledInText(approvalsRaw, entryName, host), want.includes(host) && !shippedOff.includes(entryName), `${entryName} on ${host}`);
  }
  if (shippedOff.includes(entryName)) { same(stewardsMod.scheduleApproval(approvalsRaw, entryName, want[0]).reason, 'disabled', `${entryName} is shipped off`); continue; }
  // every shipped entry names who approved it and when: none is refused as incomplete on the host it runs on
  same(stewardsMod.scheduleApproval(approvalsRaw, entryName, want[0]), { ok: true, reason: 'ok' }, `${entryName} is fully approved`);
}

// 3. A steward body runs under the strict mock
const stewardRes = await runAsync('steward-token-efficiency', {});
if (stewardRes.result.outcome !== 'healthy' && stewardRes.result.outcome !== 'flagged') fail(`steward-token-efficiency failed under strict mock: ${JSON.stringify(stewardRes.result)}`);

const checks = globals.__loadHarnessFile("workflow_clients/github-checks.ts");
if (checks.checksAreClean([{ state: 'FAILURE' }]).ok !== false) fail('checksAreClean failed open on StatusContext FAILURE!');
if (checks.checksAreClean([{ state: 'PENDING' }]).ok !== false) fail('checksAreClean failed open on StatusContext PENDING!');
if (checks.checksAreClean([{ status: 'COMPLETED', conclusion: '' }]).ok !== false) fail('checksAreClean failed open on empty CheckRun conclusion!');
if (checks.checksAreClean([{ state: 'SUCCESS' }, { status: 'COMPLETED', conclusion: 'SUCCESS' }]).ok !== true) fail('checksAreClean rejected clean checks!');
for (const [what, rollup] of [['a rollup that is not a list', null], ['an empty rollup', []], ['only the gate\'s own status', [{ context: 'merge-gate/passed', state: 'SUCCESS' }]], ['a missing rollup', undefined]]) {
  if (checks.checksAreClean(rollup).ok !== false) fail(`checksAreClean failed open on ${what}!`);
}
if (checks.checksAreClean([{ state: 'SUCCESS' }, { context: 'merge-gate/passed', state: 'FAILURE' }, { name: 'merge-gate/passed', status: 'COMPLETED', conclusion: 'FAILURE' }]).ok !== true) fail('checksAreClean counted the gate\'s own status!');
if (checks.checksAreClean([{ name: 'fast', status: 'COMPLETED', conclusion: 'SUCCESS' }, FULL_TESTS, { name: 'ci-time-budget', status: 'COMPLETED', conclusion: 'FAILURE', detailsUrl: 'https://github.com/cartwmic/dotfiles/actions/runs/1/job/4' }], 'cartwmic/dotfiles').ok !== false) fail('checksAreClean let a failed required ci-time-budget pass on dotfiles!');
if (checks.checksAreClean([FULL_TESTS, FULL_BUDGET], 'cartwmic/dotfiles').ok !== false) fail('checksAreClean passed on the budget pair alone!');
if (checks.checksPending([{ context: 'merge-gate/passed', state: 'PENDING' }]) !== false || checks.checksPending([{ name: 'ci-time-budget', status: 'IN_PROGRESS' }], 'cartwmic/dotfiles') !== true || checks.checksPending([{ context: 'ci', state: 'PENDING' }]) !== true) fail('checksPending must ignore gate checks and wait on the required budget');
if (checks.checksAreClean([{ name: 'fast', status: 'COMPLETED', conclusion: 'SUCCESS' }, { name: 'reached-lines', status: 'COMPLETED', conclusion: 'FAILURE' }]).ok !== true) fail('checksAreClean blocked on advisory reached-lines FAILURE!');
if (checks.checksPending([{ name: 'reached-lines', status: 'IN_PROGRESS' }]) !== false) fail('checksPending waited on advisory reached-lines!');

console.log(JSON.stringify({ ok: true, workflows: registered.map((w) => w.name), triggers: Object.fromEntries(registered.map((w) => [w.name, w.opts.triggers])) }));
});
"""


class SuiteReceiptTests(unittest.TestCase):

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
        for name in EXPECTED_FILES:
            hits = re.findall(r"""["'`](?:claude|gemini|seat)-[\w.-]*""", workflow_source(name))
            self.assertEqual(hits, [], f"{name} hardcodes {hits}: take the model from ~/.config/agent-harness/seat-models.json")

    def test_workflows_satisfy_t3_runtime_contract_and_js_schedule_parser(self):
        for name in EXPECTED_FILES:
            self.assertTrue((WF_DIR / name).is_file(), f"missing workflow file: {name}")
        data = run_harness("contract", CONTRACT, extra=(json.dumps((*EXPECTED_SCHEDULED, *EXPECTED_SYSTEMD_TIMERS, *EXPECTED_K8S_CRONJOBS, *EXPECTED_T3_TASKS, *EXPECTED_T3_REMINDERS)), json.dumps(REMOVED_STEWARDS), json.dumps(EXPECTED_USER_TIMERS), json.dumps(EXPECTED_T3_TASKS), json.dumps([*EXPECTED_T3_REMINDERS, *OMARCHY_STEWARDS])))
        for name in (*EXPECTED_SCHEDULED, "vouch", "decision", "land"):
            self.assertIn(name, data["workflows"])
        for name in REMOVED_STEWARDS:
            self.assertNotIn(name, data["workflows"])

    def test_workflows_carry_no_all_caps_emphasis_word(self):
        for name in EXPECTED_FILES:
            source = workflow_source(name)
            hits = [f"{name}:{source.count("\n", 0, m.start()) + 1} {m.group(0)}" for m in re.finditer(r"\b(?:MUST|ONLY)\b", source)]
            self.assertEqual(hits, [], "an all-caps emphasis word: write it in lower case")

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

    def test_workflow_code_never_blocks_the_event_loop_on_agent_check(self):
        # T3 runs workflows on the server's single Node event loop: the client and the steps that call it use async execFile, never execFileSync.
        self.assertNotIn("execFileSync", (AGENT_CHECK_DIR / "intent-check.ts").read_text(encoding="utf-8"))
        source = workflow_source("stewards.ts")
        self.assertNotRegex(source, r"\bexecFileSync\s*\(")
        self.assertIn("Effect.promise", source)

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

    def test_plane_item_client_never_blocks_the_event_loop(self):
        client = PLANE_CLIENT.read_text(encoding="utf-8")
        self.assertNotIn("execFileSync", client)
        self.assertNotIn("execFileSync", LIFECYCLE.read_text(encoding="utf-8"))


def tearDownModule():
    node_worker.close()


if __name__ == "__main__":
    unittest.main()
