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
ALL_PASS = copy.deepcopy(TRIAGED)
ALL_PASS.pop("triage")
for v in ALL_PASS["reviews"]:
    v.update({"verdict": "pass", "findings": [], "findingCount": 0})
ALL_PASS["reviews"][2]["text"] = "VERDICT: pass"
UNREASONED = copy.deepcopy(TRIAGED)
UNREASONED["triage"]["dispositions"][1]["reason"] = ""

PRELUDE_JS = r"""
const SHARED_PR = 'https://github.com/cartwmic/dotfiles/pull/7';
const marker = '--- private reasons (not for notices) ---';
const gate = async (rec, answer, prUrl = SHARED_PR) => {
  setGh({ pr: { headRefOid: rec.head, body: 'Plane: PROJ-41\n' } });
  clearMerges();
  asks.length = 0;
  script.answer = () => answer;
  const recFile = path.join(tmpRoot, `rec-${Math.random().toString(36).slice(2)}.json`);
  fs.writeFileSync(recFile, JSON.stringify(rec));
  return (await runAsync('merge-gate', { project: '/tmp', prUrl, changeRecord: recFile })).result;
};
const lastStatus = () => ghPosts('status').slice(-1)[0];
const lastComment = () => ghPosts('comment').slice(-1)[0];
const approve = () => asks.filter((a) => a.name === 'approve-merge');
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


if __name__ == "__main__":
    unittest.main()
