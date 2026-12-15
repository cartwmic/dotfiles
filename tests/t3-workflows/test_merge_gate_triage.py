#!/usr/bin/env python3
"""merge-gate on a triaged change record (finding triage, D4/D5): the owner's card carries every reason, the public surfaces carry counts only,
and the gate refuses a record whose declines lack a reason. An all-pass record keeps its old title, comment and status text.

Uses the same stand-in T3 runtime as test_t3_workflows.py (run_harness) and the fixture both reader tests share.

    python3 -B tests/t3-workflows/test_merge_gate_triage.py -v
"""
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_t3_workflows import run_harness  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "finding-triage-record.json"
TRIAGED = json.loads(FIXTURE.read_text(encoding="utf-8"))
TRIAGED["checkin"] = {"state": "passed", "head": TRIAGED["head"]}
TRIAGED["planeItem"] = "PROJ-41"
TRIAGED.update(workflowId="recorded-triage", tree="c" * 40, baseSha="b" * 40, reviewFixRounds=0, fixRounds=1)
TRIAGED["triage"]["proposal"] = "fix-review-f1"
ALL_PASS = copy.deepcopy(TRIAGED)
ALL_PASS.pop("triage")
for v in ALL_PASS["reviews"]:
    v.update({"verdict": "pass", "findings": [], "findingCount": 0})
ALL_PASS["reviews"][2]["text"] = "VERDICT: pass"
UNREASONED = copy.deepcopy(TRIAGED)
UNREASONED["triage"]["dispositions"][1]["reason"] = ""
MIXED = copy.deepcopy(TRIAGED)
MIXED["triage"]["dispositions"][1].update({
    "outcome": "follow-up", "test": "in-intent", "section": "",
    "scope": "The retry helper predates this change; the race is in code this change does not touch.",
    "reason": "A slow-disk race is real in the shared retry helper, so it goes to a follow-up rather than this change.",
    "check": "",
})
LONG_TAIL = "LONG_TAIL_MARK"
LONG = copy.deepcopy(TRIAGED)
LONG["triage"]["dispositions"][0]["reason"] = "x" * 1600 + " " + LONG_TAIL

PRELUDE_JS = r"""
const SHARED_PR = 'https://github.com/cartwmic/dotfiles/pull/7';
const marker = '--- private reasons (not for notices) ---';
const gate = async (rec, answer, prUrl = SHARED_PR, existingFile = undefined) => {
  if (rec.workflowId === 'recorded-triage' && !rec.triage) rec = cleanGateInput(rec, {});
  // Only the existing gamma fixture needs a stand-in journal. Writer scenarios
  // read the original writer record and journal in the same harness.
  if (rec.workflowId === 'recorded-triage' && rec.triage && !recordedRuns.has(rec.workflowId)) {
    const { triagePacket } = globals.__loadHarnessFile('workflow_clients/review-acceptance.ts');
    const packet = JSON.parse(triagePacket(rec));
    const reviewers = rec.expectedReviewers.map((name, i) => ({ name, instanceId: seatModels.reviewers[i % seatModels.reviewers.length].instanceId }));
    const journal = {
      'load-seat-models': { ok: true, json: JSON.stringify({ builder: seatModels.builder, reviewers }) },
      'check-worktree-preconditions': { ok: true, baseSha: rec.baseSha },
      'commit-work': { ok: true, head: rec.head },
      'pin-triage-r1': JSON.stringify(packet),
    };
    const outcomes = { 'fix-review-f1': { thread: { threadId: 'fixture-proposer' }, value: { dispositions: packet.dispositions } } };
    for (const [i, reviewer] of reviewers.slice(0, 2).entries()) {
      outcomes['confirm-r1-' + reviewer.name] = { thread: { threadId: 'fixture-reader-' + i }, value: recordedDecision(packet, i) };
    }
    saveTriageRun(rec.workflowId, journal, outcomes);
  }
  setGh({ pr: { headRefOid: rec.head, baseRefOid: rec.baseSha, body: 'Plane: PROJ-41\n' } });
  clearMerges();
  asks.length = 0;
  script.answer = () => answer;
  let recFile = existingFile;
  if (recFile === undefined) {
    recFile = path.join(tmpRoot, `rec-${Math.random().toString(36).slice(2)}.json`);
    fs.writeFileSync(recFile, JSON.stringify(rec));
  }
  return (await runAsync('merge-gate', { project: '/tmp', prUrl, changeRecord: recFile })).result;
};
const lastStatus = () => ghPosts('status').slice(-1)[0];
const lastComment = () => ghPosts('comment').slice(-1)[0];
const approve = () => asks.filter((a) => a.name === 'approve-merge');
const noticesFor = (name, from) => sends().slice(from).filter((x) => x.stdin.includes(`ask "${name}"`)).map((x) => x.stdin);
"""


def scenario(name, body, rec, extra_js=""):
    head = "const REC = " + json.dumps(rec) + ";\n"
    return run_harness(name, "runScenario(async () => {\n" + PRELUDE_JS + head + extra_js + body + "\nconsole.log(JSON.stringify({ ok: true }));\n});\n")


class TriagedSharedRecord(unittest.TestCase):
    def test_the_owner_card_holds_every_reason_and_the_public_surfaces_hold_counts_only(self):
        scenario("triage-merge", r"""
const out = await gate(REC, { choice: 'merge' });
same([out.merged, out.outcome], [true, 'merged'], 'a triaged shared record with valid declines merges after the owner says merge');
same(mergeList(), ['merge'], 'merged once');
const cards = approve();
same(cards.length, 1, 'the owner is asked once, on approve-merge');
const title = cards[0].opts.title;
const at = title.indexOf(marker);
if (at < 0) fail(`the card title has no private-reasons marker: ${title}`);
const header = title.slice(0, at);
const reasons = title.slice(at);
if (!header.startsWith('Merge shared PR (squash): ')) fail(`the card header changed: ${header}`);
if (!header.includes('2 passed, 1 failed with 2 findings (2 declined, 0 follow-up)')) fail(`the card header lacks the counts: ${header}`);
if (header.includes('lint job') || header.includes('SSD')) fail(`a reason leaked into the header: ${header}`);
for (const w of ['lint job in ci.yml already fails', 'local SSD storage', 'gamma: Add a check', 'declined (useful)', 'declined (real)']) if (!reasons.includes(w)) fail(`the card lacks ${w}: ${reasons}`);
const comment = lastComment();
if (!comment.body.includes('2 passed, 1 failed with 2 findings (2 declined, 0 follow-up)')) fail(`the summary has no counts: ${comment.body}`);
for (const w of ['lint job', 'SSD', 'lockfile', 'retry could race']) if (comment.body.includes(w)) fail(`the public summary leaks ${w}`);
const st = lastStatus();
same([st.state, st.context], ['success', 'merge-gate/passed'], 'the gate status is success');
if (st.description.length > 140) fail(`the status is over 140 characters: ${st.description.length}`);
if (!st.description.includes('2 passed, 1 failed')) fail(`the status lacks the counts: ${st.description}`);
if (/reviewers passed|lint job|SSD/.test(st.description)) fail(`the status says all passed or leaks a reason: ${st.description}`);
""", TRIAGED)

    def test_hold_stops_the_merge_and_an_undeclined_reason_refuses_before_any_card(self):
        scenario("triage-hold", r"""
const held = await gate(REC, { choice: 'hold', reason: 'not yet' });
same([held.merged, held.outcome], [false, 'held:hold'], 'Hold stops the merge');
same(mergeList(), [], 'nothing merged on Hold');
const refused = await gate(UNREASONED, { choice: 'merge' });
same(refused.merged, false, 'a declined finding with no reason is refused');
if (!String(refused.outcome).startsWith('blocked: change-record')) fail(`the refusal is not a change-record block: ${refused.outcome}`);
const why = (logRows().filter((r) => r.workflow === 'merge-gate' && r.outcome === 'blocked').pop() || {}).detail || '';
if (!why.includes('declined needs a reason')) fail(`the refusal does not say why: ${why}`);
same(approve().length, 0, 'the refused record never reaches the owner card');
same(mergeList(), [], 'nothing merged on refusal');
""", TRIAGED, "const UNREASONED = " + json.dumps(UNREASONED) + ";\n")


class AllPassRecordKeepsItsText(unittest.TestCase):
    def test_an_all_pass_record_keeps_the_old_title_comment_and_status(self):
        scenario("triage-allpass", r"""
const out = await gate(REC, { choice: 'merge' });
same([out.merged, out.outcome], [true, 'merged'], 'an all-pass shared record merges after merge');
const title = approve()[0].opts.title;
same(title.includes(marker), false, 'an all-pass title carries no private reasons');
same(title.startsWith('Merge shared PR (squash): '), true, 'the all-pass title keeps its old header');
same(title.endsWith('?'), true, 'the all-pass title ends with the question mark');
same(lastStatus().description, 'change record ok; reviewers passed; check-in passed', 'the all-pass status text is unchanged from 56dfa7f8d');
const body = lastComment().body;
if (!body.includes('### gamma: PASS') || body.includes('finding(s) answered') || !body.includes('VERDICT: pass')) fail(`the all-pass comment changed: ${body}`);
""", ALL_PASS)


class MixedDeclineAndFollowUp(unittest.TestCase):
    def test_the_counts_name_both_outcomes_and_the_card_keeps_both_reasons(self):
        scenario("triage-mixed", r"""
const before = sends().length;
const out = await gate(REC, { choice: 'merge' });
same([out.merged, out.outcome], [true, 'merged'], 'a declined finding and a follow-up merge after the owner says merge');
const cards = approve();
same(cards.length, 1, 'the owner is asked once, on approve-merge');
const title = cards[0].opts.title;
const at = title.indexOf(marker);
if (at < 0) fail(`the card title has no private-reasons marker: ${title}`);
const header = title.slice(0, at);
const reasons = title.slice(at);
if (!header.startsWith('Merge shared PR (squash): ')) fail(`the card header changed: ${header}`);
if (!header.includes('2 passed, 1 failed with 2 findings (1 declined, 1 follow-up)')) fail(`the card header lacks the mixed counts: ${header}`);
for (const w of ['declined (useful)', 'lint job in ci.yml already fails', 'follow-up (in-intent', 'predates this change', 'slow-disk race is real']) if (!reasons.includes(w)) fail(`the card lacks ${w}: ${reasons}`);
const comment = lastComment();
if (!comment.body.includes('2 passed, 1 failed with 2 findings (1 declined, 1 follow-up)')) fail(`the summary has no mixed counts: ${comment.body}`);
for (const w of ['lint job', 'SSD', 'predates', 'slow-disk']) if (comment.body.includes(w)) fail(`the public summary leaks ${w}`);
const st = lastStatus();
if (st.description.length > 140) fail(`the status is over 140 characters: ${st.description.length}`);
if (!st.description.includes('(1 declined, 1 follow-up)')) fail(`the status lacks the mixed counts: ${st.description}`);
const notices = noticesFor('approve-merge', before);
same(notices.length, 1, 'the Coordinator gets one approve-merge notice');
if (!notices[0].includes('2 passed, 1 failed with 2 findings (1 declined, 1 follow-up)')) fail(`the notice lacks the counts: ${notices[0]}`);
for (const w of [marker.trim(), 'lint job', 'SSD', 'predates', 'slow-disk']) if (notices[0].includes(w)) fail(`the Coordinator notice leaks ${w}: ${notices[0]}`);
""", MIXED)


class LongReasonAndCoordinatorNotice(unittest.TestCase):
    def test_a_reason_over_1500_characters_is_uncut_on_the_card_and_absent_from_every_public_surface(self):
        scenario("triage-long", r"""
const before = sends().length;
const out = await gate(REC, { choice: 'merge' });
same([out.merged, out.outcome], [true, 'merged'], 'a record with a long reason merges after merge');
const title = approve()[0].opts.title;
const reasons = title.slice(title.indexOf(marker));
if (!reasons.includes('x'.repeat(1600) + ' ' + LONG_TAIL)) fail(`the card cut the long reason: ${reasons.length} characters`);
const st = lastStatus();
if (st.description.length > 140) fail(`the status is over 140 characters: ${st.description.length}`);
if (lastComment().body.includes(LONG_TAIL) || lastStatus().description.includes(LONG_TAIL)) fail('a reason reached a public surface');
const notices = noticesFor('approve-merge', before);
same(notices.length, 1, 'the Coordinator gets one approve-merge notice');
if (notices[0].includes(LONG_TAIL) || notices[0].includes('xxxxxxxxxx')) fail(`the Coordinator notice holds the reason: ${notices[0].length} characters`);
""", LONG, "const LONG_TAIL = " + json.dumps(LONG_TAIL) + ";\n")


class AllPassTitleIsExact(unittest.TestCase):
    def test_an_all_pass_title_and_notice_are_the_base_text_exactly(self):
        scenario("triage-allpass-title", r"""
const before = sends().length;
const out = await gate(REC, { choice: 'merge' });
same([out.merged, out.outcome], [true, 'merged'], 'an all-pass record merges after merge');
const title = approve()[0].opts.title;
same(title, 'Merge shared PR (squash): Test PR?', 'the all-pass card title is the base title, byte for byte');
const notices = noticesFor('approve-merge', before);
same(notices.length, 1, 'the Coordinator gets one approve-merge notice');
if (!notices[0].includes('Merge shared PR (squash): Test PR?')) fail(`the all-pass notice lost the base title: ${notices[0]}`);
""", ALL_PASS)


if __name__ == "__main__":
    unittest.main()
