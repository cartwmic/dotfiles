#!/usr/bin/env python3

"""Watchdog crash, triage and journal compatibility checks.
"""
from __future__ import annotations

import os
import unittest

import node_worker  # noqa: E402
from harness_lib import WATCHDOG, WATCHDOG_SETUP, WATCHDOG_END, run_harness, workflow_source  # noqa: E402


class T3WorkflowsTests(unittest.TestCase):
    # 35 s alone, one Node run of the whole watchdog scenario. CI's fast job sets FAST_LANE_SKIP_WATCHDOG=1 and skips it (dotfiles#1941); the full lane (scripts/ci-par.py, CRASH_ID) and a
    # direct run leave it unset and run it, and a PR that changes the watchdog's files runs it in its own ci.yml step.
    @unittest.skipIf(os.environ.get("FAST_LANE_SKIP_WATCHDOG") == "1", "runs in the full lane and on a PR that changes the watchdog's files, not in the fast job")
    def test_watchdog_is_crash_aware_logs_every_scan_first_and_triages_only_on_candidates(self):
        run_harness("watchdog", WATCHDOG)

    def test_clean_scan_and_replayed_standing_counts_never_send_or_ask(self):
        run_harness("watchdog-silence", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
const before = sends().length;
for (const host of ['omarchy', 'agent-host', 'agent-host']) {
  process.env.STEWARD_HOSTNAME = host;
  const {result} = await runAsync(WD, {});
  same([result.outcome, result.candidateCount, result.triage], ['healthy', 0, 'skipped'], host);
}
const clean = script.journal['scan-recent-logs'];
script.replayJournal = {'scan-recent-logs': {...clean, candidateCount: 1, planRepeatFlagged: 1}};
same((await runAsync(WD, {})).result.outcome, 'healthy', 'a replay with only standing flags');
same([asks.length, sends().length - before, calls(triageCalls).length], [0, 0, 0], 'no cards, Coordinator wakes or triage');
same(wdRows().filter(r => r.action === 'watchdog-delivery').length, 0, 'no attempted delivery');
""" + WATCHDOG_END)

    def test_hold_expiry_authorship_and_cleanup(self):
        run_harness("hold-expiry", r"""
const { holdSnapshot } = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const at = Date.parse('2026-12-19T00:00:00.123Z');
const day = 86400000;
const park = {name:'a', pane:'t3:x', status:'parked', parked_at:new Date(at).toISOString(), parked_why:'Michael mentioned in agent text'};
const initial = holdSnapshot([park], '', at, {'retired:item': '1'});
same(initial.anchors, {'ledger:a': String(at)}, 'obsolete anchors of any kind pruned');
const edited = {...park, parked_at:new Date(at+day-1).toISOString()};
same([...holdSnapshot([edited], '', at+day-1, initial.anchors).threads], ['x'], 'agent held until cap');
same([...holdSnapshot([edited], '', at+day, initial.anchors).threads], [], 'editing cannot renew the cap');
const owner = {...park, updated_at:park.parked_at, updated_by:'Michael'};
same([...holdSnapshot([owner], '', at+3*day, initial.anchors).threads], ['x'], 'owner park remains');
same([...holdSnapshot([{...owner,updated_at:new Date(at+1).toISOString()}], '', at+3*day, initial.anchors).threads], [], 'later owner edit does not claim the park');
same(holdSnapshot([{...owner,unparked_at:new Date(at+day).toISOString()}], '', at+3*day, initial.anchors).anchors, {}, 'released');
same([...holdSnapshot([], '- **Owner-held:** `mcp:x`', at+day, {'state:mcp:x':String(at)}).threads], ['mcp:x'], 'explicit owner hold outside the ledger');
console.log(JSON.stringify({ok:true}));
""")

    def test_hold_follows_the_park_event_across_pane_changes_and_releases(self):
        run_harness("hold-events", r"""
const { holdSnapshot } = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const day = 86400000;
const at = Date.parse('2026-12-19T00:00:00.123Z');
const iso = offset => new Date(at + offset).toISOString();
const park = {name:'work', pane:'t3:old', status:'parked', parked_at:iso(0), parked_why:'waiting',
  parked_by:'  ', updated_at:iso(0), updated_by:'Michael'};
const initial = holdSnapshot([park], '', at, {});
const moved = {...park, pane:'t3:new', updated_at:iso(10), updated_by:'Coordinator'};
for (const [row, prior] of [[moved,initial.anchors], [{...moved,parked_by:' Michael '},{}], [{...moved,owner_held:true},{}]]) {
  const snap = holdSnapshot([row], '', at+2*day, prior);
  same([...snap.threads], ['new'], 'the owner hold follows the new pane');
  same([...snap.heldItems], ['ledger:work'], 'still held for liveness');
}
const released = {...moved,status:'active',unparked_at:iso(day),parked_by:'michael'};
const note = '- **Parked:** `new`';
const paused = holdSnapshot([released], note, at+day+1, initial.anchors);
same([...paused.threads], ['new'], 'a new Coordinator hold starts after release');
same([...holdSnapshot([released], note, at+2*day+1, paused.anchors).threads], [], 'stale parked_by grants no indefinite hold');
const repark = {...moved,unparked_at:iso(day),parked_at:iso(day+1)};
const fresh = holdSnapshot([repark], '', at+day+1, initial.anchors);
same([...fresh.threads], ['new'], 'a re-park after a release starts a new clock');
same([...holdSnapshot([repark], '', at+2*day+1, fresh.anchors).threads], [], 'the old owner marker does not cross events');
same([...holdSnapshot([{...repark,unparked_at:repark.parked_at}], '', at+day+1, {}).threads], [], 'equal times are released');
console.log(JSON.stringify({ok:true}));
""")

    def test_red_main_and_receipt_rules(self):
        run_harness("watchdog-main", r"""
const { mainFault, missingReceipts } = watchdogMod;
same(mainFault('dotfiles: RED  tests failed'), 'dotfiles: RED  tests failed', 'red main');
for (const verdict of ['GREEN','UNTESTED']) same(mainFault('dotfiles: '+verdict), '', verdict);
same(mainFault(''), 'cannot read dotfiles main status', 'unreadable');
same(missingReceipts(['A','B','C','D'], [
  {action:'land',outcome:'merged',merge_sha:'A'},
  {action:'owner-override',outcome:'approved',merge_sha:'B'},
  {action:'land',outcome:'failed',merge_sha:'C'},
  {action:'owner-override',outcome:'refused',merge_sha:'D'},
]), ['C','D'], 'only successful receipts cover a commit');
console.log(JSON.stringify({ok:true}));
""")

    def test_red_main_only_card_and_wake_keep_the_fault_when_triage_sees_no_signals(self):
        run_harness("red-main-only", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
process.env.AGENT_COORDINATOR_THREAD_ID = 'coord-thread';
await runAsync(WD, {});
const clean = script.journal['scan-recent-logs'];
const fault = watchdogMod.mainFault('dotfiles: RED  tests failed on main');
script.replayJournal = {'scan-recent-logs': {...clean, candidateCount:1, mainAlerts:1, details:fault}};
fs.writeFileSync(verdictFile, JSON.stringify({severity:'info',summary:'no signals',recommended_action:'ack'}));
const before = sends().length;
await runAsync(WD, {});
const sent = sends().slice(before).filter(row => row.stdin.includes('"watchdog-alert"'));
same([calls(triageCalls).length,asks.length,sent.length], [1,1,1], 'one triage, card and wake');
for (const text of [asks[0].opts.title, sent[0].stdin]) {
  if (!text.includes(fault) || text.includes('no signals')) fail('red main detail lost: '+text);
}
""" + WATCHDOG_END)

    def test_hourly_merge_audit_against_a_local_remote(self):
        run_harness("watchdog-main-git", WATCHDOG_SETUP + r"""
reset();
const upstream = newRepo();
const repo = path.join(tmpRoot, 'audit-repo');
execFileSync('git', ['clone', '-q', upstream, repo]);
const git = (...args) => execFileSync('git', ['-C', upstream, ...args], {encoding:'utf8'}).trim();
process.env.STEWARD_CHEZMOI_REPO = repo;
const file = path.join(tmpState, 'coordinator/actions.jsonl');
writeJsonl(file, [null, 'legacy', [], {action:'land',sha:'old'}]);
fs.appendFileSync(file, 'malformed\n' + JSON.stringify({action:'land',outcome:'merged',merge_sha:git('rev-parse','HEAD')}) + '\n{"partial":');
const now = Date.now();
await watchdogMod.scanCandidates(now);
const audits = () => wdRows().filter(r => r.action === 'main-merge-audit');
same(audits().length, 0, 'audit defaults off');
process.env.WATCHDOG_MAIN_MERGE_AUDIT = '1';
same((await watchdogMod.scanCandidates(now)).mainAlerts, 0, 'landed');
same(audits()[0].checked, 1, 'first hour');
git('commit','-q','--allow-empty','-m','unrecorded');
same((await watchdogMod.scanCandidates(now+HOUR-1)).mainAlerts, 0, 'not due');
same(audits().length, 1, 'one audit per hour');
process.env.WATCHDOG_NOW = String(now+HOUR);
const result = await runAsync(WD, {});
same([scans().pop().mainAlerts, asks.length], [1,1], 'unmatched commit opens one card');
same(audits().pop().missing, [git('rev-parse','HEAD')], 'full commit logged');
same((await watchdogMod.scanCandidates(now+2*HOUR)).mainAlerts, 0, 'same head never repeats');
""" + WATCHDOG_END)

    def test_scan_step_returns_keep_every_new_field_optional_and_the_quiet_text_out(self):
        """A run saved before a change must still resume: every key of `scan-recent-logs` `returns` after the 13 old required ones is wrapped in Schema.optionalKey.
        Generic on purpose: a future unwrapped field fails it too. Only the ids of the quiet threads are journaled."""
        import re

        source = workflow_source("watchdog.ts")
        start = source.index('"scan-recent-logs"')
        block = source[source.index("returns: Schema.Struct({", start):]
        # the struct body: from its opening brace to the matching close, counting nested braces and parentheses
        depth, end = 0, 0
        for i, ch in enumerate(block[len("returns: Schema.Struct(") :], start=len("returns: Schema.Struct(")):
            depth += ch in "({"
            depth -= ch in ")}"
            if depth == 0:
                end = i
                break
        body = block[len("returns: Schema.Struct(") : end]
        keys = re.findall(r"^          (\w+): (.*?),?$", body, flags=re.M)
        old = ["enabled", "errorsLastHour", "workflowFailures", "crashedRuns", "notifyFailures", "traceErrors", "planeSyncFailures", "planeSyncStale", "linksExpiring", "missedWakes", "incompleteApprovals", "candidateCount", "details"]
        self.assertEqual([k for k, _ in keys[: len(old)]], old, "the 13 required keys are the fixed old ones")
        for name, value in keys[len(old) :]:
            self.assertTrue(value.startswith("Schema.optionalKey("), f"{name} must be Schema.optionalKey(...) so an older saved run still decodes")
        names = [k for k, _ in keys]
        self.assertIn("quietItems", names)
        for dead in ("quiet", "quietThreads", "quietToJudge", "quietInfo", "quietLeft"):
            self.assertNotIn(dead, names, f"{dead} is written to the scan row inside the step, not journaled")


def tearDownModule():
    node_worker.close()


if __name__ == "__main__":
    unittest.main()
