import support
import datetime
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(support.SCRIPTS))
import obligations
import standing_narrow as sn
import t3_store

REPO = Path(__file__).resolve().parents[2]
TABLES = "orchestration_v2_projection_"
STATE = Path(support.STATE) / "auditing-obligations"
os.environ["TZ"] = "UTC"


def stand(*args, env=None):
    return support.run("standing.py", *args, env=env)


def tsv_rows(path):
    lines = [ln for ln in Path(path).read_text(encoding="utf-8").splitlines() if ln.strip()]
    cols = lines[0].split("\t")
    return [dict(zip(cols, ln.split("\t"))) for ln in lines[1:]]


def log_rows(action):
    return [r for r in support.log_lines() if r["script"] == "standing.py" and r["action"] == action]


def make_reg_row(rid, words, target, time_str="2030-05-01T09:10:00Z", rtype="ask", source="threads/t-main.json", tag_id=""):
    row = {
        "id": rid,
        "source": source,
        "ref": "message 1",
        "time": time_str,
        "type": rtype,
        "kind": "explicit",
        "words": words,
        "target": target,
        "check": "read board and chat",
    }
    if tag_id:
        row["tag_id"] = tag_id
    return row


class PureNarrowCoreTest(unittest.TestCase):
    def test_open_request_rechecks_on_stall_without_overriding_the_readers_verdict(self):
        board = [{
            "key": "TASK-123",
            "title": "Interview guide",
            "state": "In Progress",
            "group": "started",
            "updated_at": "2030-05-01T10:00:00Z",
            "text": "Finished when: Agents ask every unresolved question and keep the five practice-case answers in the lead guide.",
        }]
        reg = [make_reg_row("O1", "start by having them ask me as many questions as they think they can", "Trust plan A: agents ask every unresolved question and five practice-case answers", time_str="2030-05-01T09:00:00Z", rtype="decision")]
        tmap = {"O1": "t-main"}

        plan1 = sn.build_narrow_plan(reg, board, [], [], {}, "2030-05-01T10:00:00.000Z", thread_of=tmap, today="2030-05-01")
        self.assertEqual(plan1["to_check"][0]["status_since"], {"TASK-123": reg[0]["time"]})
        v1, cache1, _, probs1 = sn.merge_narrow_verdicts(
            plan1,
            [{"id": "O1", "verdict": "DONE", "item": "TASK-123", "evidence": "TASK-123 Finished when names every unresolved question and the five answers."}],
            board,
            {},
            "1",
            "2030-05-01T10:00:00.000Z",
            today="2030-05-01",
        )
        self.assertEqual(probs1, [])
        self.assertEqual(v1[0]["verdict"], "GATED")
        self.assertIn("board coverage only:", v1[0]["evidence"])

        plan_moving = sn.build_narrow_plan(reg, board, [], [], cache1, "2030-05-01T11:00:00.000Z", thread_of=tmap, today="2030-05-01", watchdog_status={"gaps": [], "covered": {"TASK-123": "Given to: lead-1"}})
        self.assertEqual((plan_moving["counts"]["cache_hits"], plan_moving["counts"]["to_check"]), (1, 0))

        plan_stalled = sn.build_narrow_plan(reg, board, [], [], cache1, "2030-05-01T12:00:00.000Z", thread_of=tmap, today="2030-05-01", watchdog_status={"gaps": ["TASK-123"], "covered": {}})
        self.assertEqual(plan_stalled["counts"]["to_check"], 1)
        bundle_stalled = sn.render_narrow_bundle(plan_stalled["to_check"], board, "/tmp/b", "2", "2030-05-01T12:00:00.000Z")
        self.assertIn("No active lead or valid wait at the last scan: TASK-123", bundle_stalled["request_files"]["O1"])
        v_stalled, _, _, probs_s = sn.merge_narrow_verdicts(
            plan_stalled,
            [{"id": "O1", "verdict": "GATED", "item": "TASK-123", "evidence": "TASK-123 is open."}],
            board,
            cache1,
            "2",
            "2030-05-01T12:00:00.000Z",
            today="2030-05-01",
        )
        self.assertEqual(probs_s, [])
        self.assertEqual((v_stalled[0]["verdict"], v_stalled[0]["evidence"]), ("GATED", "TASK-123 is open."))
        gap, _, _, errors = sn.merge_narrow_verdicts(
            plan_stalled, [{"id": "O1", "verdict": "INCOMPLETE", "item": "TASK-123",
                            "evidence": "The promised guide was delivered without the five answers."}],
            board, cache1, "2", "2030-05-01T12:00:00.000Z")
        self.assertEqual(errors, [])
        self.assertEqual(gap[0]["verdict"], "PARTIAL")

        reassigned = [dict(board[0], updated_at="2030-05-01T12:02:00Z")]
        scan = {"gaps": ["TASK-123"], "utc": "2030-05-01T12:01:00Z"}
        handoff = sn.build_narrow_plan(reg, reassigned, [], [], cache1, "2030-05-01T12:03:00Z", thread_of=tmap, watchdog_status=scan)
        request = sn.render_narrow_bundle(handoff["to_check"], reassigned, "/tmp/b", "3", "2030-05-01T12:03:00Z")["request_files"]["O1"]
        self.assertIn("Check status comments for TASK-123: run python3 -I <skill>/scripts/standing.py comments --out /tmp --share 1 TASK-123. Read them before judging, then copy each task's receipt", request)
        self.assertEqual(handoff["to_check"][0]["status_since"]["TASK-123"], "2030-05-01T10:00:00.000Z")
        result, after, _, errors = sn.merge_narrow_verdicts(
            handoff, [{"id": "O1", "verdict": "GATED", "item": "TASK-123", "evidence": "New lead assigned at 12:02 and work resumed."}],
            reassigned, cache1, "3", "2030-05-01T12:03:00Z")
        self.assertEqual(errors, [])
        self.assertEqual(result[0]["verdict"], "GATED")
        repeated = sn.build_narrow_plan(reg, reassigned, [], [], after, "2030-05-01T12:03:30Z", thread_of=tmap, watchdog_status=scan)
        self.assertEqual(repeated["counts"]["cache_hits"], 1)
        next_scan = dict(scan, utc="2030-05-01T12:04:00Z")
        again = sn.build_narrow_plan(reg, reassigned, [], [], after, "2030-05-01T12:05:00Z", thread_of=tmap, watchdog_status=next_scan)
        self.assertEqual([entry["id"] for entry in again["to_check"]], ["O1"])

        withdrawn = [
            {"run_id": "old-card-before", "started_at": "2030-04-29T00:00:00Z", "completed_at": "2030-04-29T01:00:00Z", "item": "TASK-123", "title": "old card"},
            {"run_id": "later-card", "started_at": "2030-05-01T09:10:00Z", "completed_at": "2030-05-01T09:30:00Z", "item": "TASK-123", "title": "reminder vote"},
        ]
        plan_w = sn.build_narrow_plan(reg, board, [], [], cache1, "2030-05-01T13:00:00.000Z", thread_of=tmap, today="2030-05-01", withdrawn_cards=withdrawn)
        self.assertEqual(plan_w["counts"]["to_check"], 1)
        self.assertIn("later-card", plan_w["to_check"][0]["withdrawn_cards"])
        self.assertNotIn("old-card-before", plan_w["to_check"][0]["withdrawn_cards"])
        v_w, _, _, _ = sn.merge_narrow_verdicts(
            plan_w,
            [{"id": "O1", "verdict": "DONE", "item": "TASK-123", "evidence": "Card later-card handled it."}],
            board,
            cache1,
            "3",
            "2030-05-01T13:00:00.000Z",
            today="2030-05-01",
        )
        self.assertEqual(v_w[0]["verdict"], "GATED")
        self.assertIn("withdrawn card, not finished:", v_w[0]["evidence"])

        changed = [{**board[0], "updated_at": "2030-05-01T13:30:00Z"}]
        plan_c = sn.build_narrow_plan(reg, changed, [], [], cache1, "2030-05-01T14:00:00.000Z", thread_of=tmap)
        self.assertEqual(plan_c["to_check"][0]["status_since"], {"TASK-123": "2030-05-01T10:00:00.000Z"})

    def test_word_only_withdrawal_between_checks_wakes_once(self):
        rows = [make_reg_row("O1", "Approve daily exports", "Daily exports")]
        board = [{"key": "TASK-7", "group": "started", "text": "Finished when: daily exports"}]
        answer = [{"id": "O1", "verdict": "GATED", "item": "TASK-7", "evidence": "Exports pending"}]
        first = "2030-05-01T10:00:00Z"
        plan = sn.build_narrow_plan(rows, board, [], [], {}, first)
        _, cache, _, errors = sn.merge_narrow_verdicts(plan, answer, board, {}, "1", first)
        self.assertEqual(errors, [])
        cards = [{"run_id": "brief", "started_at": "2030-05-01T10:10:00Z",
                  "completed_at": "2030-05-01T10:15:00Z", "context": "Approve daily exports"}]
        second = "2030-05-01T11:00:00Z"
        self.assertEqual(sn.build_narrow_plan(rows, board, [], [], cache, second)["to_check"], [])
        plan = sn.build_narrow_plan(rows, board, [], [], cache, second, withdrawn_cards=cards)
        self.assertEqual(plan["to_check"][0]["withdrawn_cards"], {"brief": cards[0]["completed_at"]})
        _, checked, _, errors = sn.merge_narrow_verdicts(plan, answer, board, cache, "2", second)
        self.assertEqual(errors, [])
        again = sn.build_narrow_plan(rows, board, [], [], checked, "2030-05-01T12:00:00Z", withdrawn_cards=cards)
        self.assertEqual(again["to_check"], [])

    def test_open_followup_cannot_close_on_an_old_completed_task(self):
        row = make_reg_row("O1", "Extend TASK-1 with daily exports", "Daily exports")
        board = [{"key": "TASK-1", "group": "completed", "updated_at": "2030-04-01T10:00:00Z", "text": "Finished when: export"},
                 {"key": "TASK-2", "group": "started", "text": "Finished when: daily exports"}]
        end = "2030-05-01T10:00:00.000Z"
        plan = sn.build_narrow_plan([row], board, [], [], {}, end)
        rows, _, _, errors = sn.merge_narrow_verdicts(plan, [
            {"id": "O1", "verdict": "DONE", "item": "TASK-2", "evidence": "TASK-2 extends TASK-1."}
        ], board, {}, "1", end)
        self.assertEqual(errors, [])
        self.assertEqual(rows[0]["verdict"], "GATED")

    def test_a_stalled_task_mentioned_for_context_does_not_override_the_task_doing_the_work(self):
        row = make_reg_row("O1", "Count a local build after fifteen minutes", "Local builds count")
        board = [{"key": key, "group": "started", "title": "Local builds", "text": "Finished when: Local builds count"}
                 for key in ("TASK-1", "TASK-2")]
        end = "2030-05-01T12:00:00Z"
        plan = sn.build_narrow_plan([row], board, [], [], {}, end, watchdog_status={"gaps": ["TASK-2"]})
        judged = [{"id": "O1", "verdict": "GATED", "item": "TASK-1",
                   "evidence": "TASK-1 owns local builds. The wider speed investigation TASK-2 is stalled."}]
        result, _, _, errors = sn.merge_narrow_verdicts(plan, judged, board, {}, "1", end)
        self.assertEqual(errors, [])
        self.assertEqual(result[0]["verdict"], "GATED")

    def test_another_question_on_the_same_item_does_not_hide_a_withdrawal(self):
        board = [{"key": "TASK-7", "group": "started", "text": "Finished when: daily exports"}]
        row = make_reg_row("O1", "Daily exports TASK-7", "Daily exports")
        end = "2030-05-01T11:00:00.000Z"
        title = "Daily exports " * 25 + "with receipts"
        plan = sn.build_narrow_plan([row], board, [{"run_id": "other", "item": "TASK-7"}], [], {}, end,
                                    withdrawn_cards=[{"run_id": "earlier", "item": "TASK-7", "title": title}])
        self.assertNotIn(title, json.dumps(plan))
        self.assertIn("earlier", plan["to_check"][0]["withdrawn_cards"])

    def test_transcript_identity_and_order(self):
        tid = "standalone-cursor-123"
        row = make_reg_row("P", "send it", "send", rtype="promise")
        row["ref"] = "line 2 (file time)"
        self.assertNotEqual(sn.row_key(row, tid), sn.row_key(row, "standalone-cursor-456"))
        self.assertNotEqual(sn.row_key(row, tid), sn.row_key(dict(row, ref="line 3"), tid))
        self.assertEqual(sn.source_line(tid, row["ref"]), 2)
        self.assertEqual(sn.source_line(tid, f"correction {tid}-4 promise {tid}-2"), 2)
        for bad in ("line 0", "line 2x", "correction other-4 promise other-2"):
            self.assertIsNone(sn.source_line(tid, bad))
        self.assertIsNone(sn.source_line("t-main", row["ref"]))
        replies = [dict(line=n, time=row["time"], thread_id=tid, text="sent") for n in (1, 2, 3)]
        self.assertEqual(sn.later_replies(replies, tid, row["time"], row["ref"]), replies[2:])
        self.assertEqual(sn.later_replies(replies, tid, row["time"]), [])
        self.assertNotEqual(sn.reply_digest(replies[:1]), sn.reply_digest(replies[1:2]))
        self.assertFalse(sn.is_later({"time": row["time"]}, row["time"], 1))
        self.assertFalse(sn.is_later(replies[-1], "unknown", 1))

    def test_finish_line_ignores_comments_and_board_file_never_emits_comments(self):
        text = (
            "Owner words here\n"
            "Said: t3:t1/m1\n"
            "Finished when: Deliver the export script and log timings.\n"
            "Who does it: lead\n"
            "Finished when, also: Keep the fallback intact until verified.\n"
            "Finished when (amended 2030-05-01): Include nightly checksum proof.\n"
            "Finished when\n"
            "Confirm zero drift on restore.\n"
            "Comments:\n"
            "Comment mentions adding hourly cost disclosure first.\n"
        )
        fl = sn.extract_finish_line(text)
        self.assertIn("Deliver the export script and log timings.", fl)
        self.assertIn("Keep the fallback intact until verified.", fl)
        self.assertIn("Include nightly checksum proof.", fl)
        self.assertIn("Confirm zero drift on restore.", fl)
        self.assertNotIn("hourly cost disclosure", fl)
        bf = sn.format_board_file({"key": "TASK-1", "title": "Export", "state": "In Progress", "group": "started", "text": text})
        self.assertNotIn("Comments:", bf)
        self.assertNotIn("hourly cost disclosure", bf)
        fp1 = sn.finish_lines_fingerprint(["TASK-1"], {"TASK-1": {"key": "TASK-1", "text": text}})
        fp2 = sn.finish_lines_fingerprint(["TASK-1"], {"TASK-1": {"key": "TASK-1", "text": text.replace("checksum proof", "signature proof")}})
        self.assertNotEqual(fp1, fp2)

    def test_owner_example_1_quote_matched_item_with_comment_only_safeguard_writes_separate_request_file(self):
        board = [{
            "key": "TASK-10",
            "title": "Arena runner",
            "state": "In Progress",
            "group": "started",
            "text": "only use bots if they beat plain code and show hourly cost first\nSaid: t3:t-main/m1\nFinished when: Arena plays full matches using fast models.",
        }]
        reg = [make_reg_row("O1", "only use bots if they beat plain code and show hourly cost first", "strategy bots safeguard")]
        plan = sn.build_narrow_plan(reg, board, [], [], {}, "2030-05-01T10:00:00.000Z", thread_of={"O1": "t-main"})
        self.assertEqual(plan["counts"]["to_check"], 1)
        self.assertEqual(plan["to_check"][0]["primary_item"], "TASK-10")
        bundle = sn.render_narrow_bundle(plan["to_check"], board, "/tmp/narrow", "1", "2030-05-01T10:00:00.000Z")
        self.assertIn("O1", bundle["request_files"])
        self.assertIn("Finished when: Arena plays full matches using fast models.", bundle["request_files"]["O1"])
        verdicts, cache, tally, problems = sn.merge_narrow_verdicts(
            plan,
            [{"id": "O1", "verdict": "INCOMPLETE", "item": "TASK-10", "evidence": "TASK-10 Finished when omits beating plain code and hourly cost."}],
            board,
            {},
            "1",
            "2030-05-01T10:00:00.000Z",
        )
        self.assertEqual(problems, [])
        self.assertEqual(tally, {"INCOMPLETE": 1})
        self.assertEqual(verdicts[0]["verdict"], "PARTIAL")
        self.assertEqual(cache[plan["to_check"][0]["wish_key"]]["verdict"], "INCOMPLETE")

    def test_owner_example_2_twenty_unchanged_carried_requests_and_cache_sensitivity(self):
        board = [
            {
                "key": f"TASK-{i}",
                "title": f"Project alpha item {i}",
                "state": "In Progress",
                "group": "started",
                "text": f"Finished when: Deliverable alpha-{i} ships with verification.",
            }
            for i in range(1, 21)
        ]
        closed_loose = [
            {
                "key": f"CLOSED-{i}",
                "title": f"Old project alpha deliverable {i}",
                "state": "Done",
                "group": "completed",
                "updated_at": "2030-05-01T09:50:00Z",
                "text": f"Finished when: Ship deliverable alpha checks {i}.",
            }
            for i in range(1, 7)
        ]
        board_with_closed = board + closed_loose
        reg = [make_reg_row(f"F20300501-{i}", f"ship deliverable alpha-{i} with checks", f"project alpha item {i}") for i in range(1, 21)]
        tmap = {r["id"]: "t-main" for r in reg}
        plan1 = sn.build_narrow_plan(reg, board_with_closed, [], [], {}, "2030-05-01T10:00:00.000Z", thread_of=tmap, today="2030-05-01")
        judged1 = [
            {"id": f"F20300501-{i}", "verdict": "GATED", "item": f"TASK-{i}", "evidence": f"TASK-{i} covers alpha-{i}, waiting on release."}
            for i in range(1, 21)
        ]
        _, cache1, _, problems = sn.merge_narrow_verdicts(plan1, judged1, board_with_closed, {}, "1", "2030-05-01T10:00:00.000Z", today="2030-05-01")
        self.assertEqual(problems, [])

        renamed_board = [{**it, "title": f"Renamed {it['key']}", "state": "Todo"} for it in board] + closed_loose
        plan2 = sn.build_narrow_plan(reg, renamed_board, [], [], cache1, "2030-05-01T11:00:00.000Z", thread_of=tmap, today="2030-05-01")
        self.assertEqual((plan2["counts"]["cache_hits"], plan2["counts"]["to_check"]), (20, 0))
        plan2b = sn.build_narrow_plan(reg, renamed_board, [], [], cache1, "2030-05-01T11:30:00.000Z", thread_of=tmap, today="2030-05-01")
        self.assertEqual((plan2b["counts"]["cache_hits"], plan2b["counts"]["to_check"]), (20, 0))

        board_edited = [dict(it) for it in board] + closed_loose
        board_edited[4]["text"] = "Finished when: Deliverable alpha-5 ships with new latency budget."
        plan3 = sn.build_narrow_plan(reg, board_edited, [], [], cache1, "2030-05-01T12:00:00.000Z", thread_of=tmap, today="2030-05-01")
        self.assertEqual((plan3["counts"]["cache_hits"], plan3["counts"]["to_check"]), (19, 1))
        self.assertEqual(plan3["to_check"][0]["id"], "F20300501-5")

        plan_next_day_board = sn.build_narrow_plan(reg, board_with_closed, [], [], cache1, "2030-05-02T10:00:00.000Z", thread_of=tmap, today="2030-05-02")
        self.assertEqual((plan_next_day_board["counts"]["cache_hits"], plan_next_day_board["counts"]["to_check"]), (20, 0))

        unrelated_board = [{
            "key": "TASK-99",
            "title": "Weekly usefulness report archive",
            "state": "In Progress",
            "group": "started",
            "text": "Finished when: Archive weekly usefulness report pages.",
        }]
        unrelated_cards = [{
            "run_id": "card-loose-1",
            "started_at": "2030-05-01T09:00:00Z",
            "decision": "Keep weekly usefulness report archive?",
        }]
        date_only_reg = [make_reg_row("O-DATE", "send the weekly usefulness report tomorrow", "weekly usefulness report", rtype="promise")]
        plan_date1 = sn.build_narrow_plan(date_only_reg, unrelated_board, unrelated_cards, [], {}, "2030-05-01T10:00:00.000Z", thread_of={"O-DATE": "t-main"}, today="2030-05-01")
        self.assertEqual(plan_date1["to_check"][0]["primary_item"], "TASK-99")
        self.assertIn("card-loose-1", plan_date1["to_check"][0]["matched_card"])
        _, cache_date, _, probs_date = sn.merge_narrow_verdicts(
            plan_date1,
            [{"id": "O-DATE", "verdict": "GATED", "item": "", "evidence": "Agent promised to report tomorrow."}],
            unrelated_board,
            {},
            "1",
            "2030-05-01T10:00:00.000Z",
            today="2030-05-01",
        )
        self.assertEqual(probs_date, [])
        wkey_date = plan_date1["to_check"][0]["wish_key"]
        self.assertEqual((cache_date[wkey_date]["tracked_items"], cache_date[wkey_date]["tracked_cards"]), ([], []))
        plan_date_same = sn.build_narrow_plan(date_only_reg, unrelated_board, unrelated_cards, [], cache_date, "2030-05-01T18:00:00.000Z", thread_of={"O-DATE": "t-main"}, today="2030-05-01")
        self.assertEqual((plan_date_same["counts"]["cache_hits"], plan_date_same["counts"]["to_check"]), (1, 0))
        plan_date_next = sn.build_narrow_plan(date_only_reg, unrelated_board, unrelated_cards, [], cache_date, "2030-05-02T10:00:00.000Z", thread_of={"O-DATE": "t-main"}, today="2030-05-02")
        self.assertEqual(plan_date_next["counts"]["to_check"], 1)

    def test_second_matched_board_item_edit_invalidates_cache(self):
        board = [
            {"key": "TASK-1", "title": "Export job", "state": "In Progress", "group": "started", "text": "Finished when: Run nightly export job."},
            {"key": "TASK-2", "title": "Export safeguard", "state": "In Progress", "group": "started", "text": "Finished when: Alert owner on export failure."},
        ]
        reg = [make_reg_row("O1", "run nightly export and alert on failure (TASK-1, TASK-2)", "nightly export and alert")]
        plan1 = sn.build_narrow_plan(reg, board, [], [], {}, "2030-05-01T10:00:00.000Z", thread_of={"O1": "t-main"})
        _, cache1, _, problems = sn.merge_narrow_verdicts(
            plan1,
            [{"id": "O1", "verdict": "DONE", "item": "TASK-1", "evidence": "Covered across TASK-1 and TASK-2."}],
            board,
            {},
            "1",
            "2030-05-01T10:00:00.000Z",
        )
        self.assertEqual(problems, [])
        board2 = [board[0], {**board[1], "text": "Finished when: Log export failure silently."}]
        plan2 = sn.build_narrow_plan(reg, board2, [], [], cache1, "2030-05-01T11:00:00.000Z", thread_of={"O1": "t-main"})
        self.assertEqual(plan2["counts"]["to_check"], 1)

    def test_owner_example_3_standing_rule_requires_observable_place_and_reopens_on_file_or_new_task(self):
        reg = [make_reg_row("O1", "ask before restoring a nightly backup if an update fails", "ask before restoring nightly backup", rtype="promise")]
        unrelated_backup = [{
            "key": "TASK-77",
            "title": "Nightly backup disk usage metrics",
            "state": "In Progress",
            "group": "started",
            "text": "Finished when: Graph nightly backup disk usage.",
        }]
        unrelated_backup_cards = [{
            "run_id": "card-backup-loose",
            "started_at": "2030-05-01T09:00:00Z",
            "decision": "Keep nightly backup disk usage metrics?",
        }]
        plan_loose = sn.build_narrow_plan(reg, unrelated_backup, unrelated_backup_cards, [], {}, "2030-05-01T10:00:00.000Z", thread_of={"O1": "t-main"})
        self.assertEqual(plan_loose["to_check"][0]["primary_item"], "TASK-77")
        self.assertIn("card-backup-loose", plan_loose["to_check"][0]["matched_card"])
        _, _, _, problems = sn.merge_narrow_verdicts(
            plan_loose,
            [{"id": "O1", "verdict": "RULE", "item": "", "evidence": "stands as a rule at chat: ask before backup restore."}],
            unrelated_backup,
            {},
            "1",
            "2030-05-01T10:00:00.000Z",
        )
        self.assertTrue(any("RULE requires" in p for p in problems))

        plan_empty = sn.build_narrow_plan(reg, [], [], [], {}, "2030-05-01T10:00:00.000Z", thread_of={"O1": "t-main"})

        digests1 = {"~/.config/rules/backup.md": "aaa111"}
        verdicts1, cache1, _, problems1 = sn.merge_narrow_verdicts(
            plan_empty,
            [{"id": "O1", "verdict": "RULE", "item": "", "place_path": "~/.config/rules/backup.md", "evidence": "stands as a rule at ~/.config/rules/backup.md: ask before backup restore."}],
            [],
            {},
            "1",
            "2030-05-01T10:00:00.000Z",
            place_digests=digests1,
        )
        self.assertEqual(problems1, [])
        self.assertEqual(verdicts1[0]["verdict"], "DONE")

        plan_quiet = sn.build_narrow_plan([], [], [], [], cache1, "2030-05-01T11:00:00.000Z", place_digests=digests1)
        self.assertEqual(plan_quiet["counts"]["rules_reopened"], 0)

        plan_file_edited = sn.build_narrow_plan([], [], [], [], cache1, "2030-05-01T12:00:00.000Z", place_digests={"~/.config/rules/backup.md": "bbb222"})
        self.assertEqual(plan_file_edited["counts"]["rules_reopened"], 1)
        self.assertEqual(plan_file_edited["reopened_threads"]["R1"], "t-main")

        contradicting_board = [{
            "key": "TASK-88",
            "title": "Auto restore nightly backup on update fail",
            "state": "In Progress",
            "group": "started",
            "text": "Finished when: Automatically restore nightly backup without asking.",
        }]
        plan_new_task = sn.build_narrow_plan([], contradicting_board, [], [], cache1, "2030-05-01T12:00:00.000Z", place_digests=digests1)
        self.assertEqual(plan_new_task["counts"]["rules_reopened"], 1)

        two_backup_board = [
            {"key": "TASK-10", "title": "Nightly backup restore check", "state": "In Progress", "group": "started", "text": "Finished when: Ask owner before restoring nightly backup."},
            {"key": "TASK-11", "title": "Nightly backup retention schedule", "state": "In Progress", "group": "started", "text": "Finished when: Keep 14 nightly backups."},
        ]
        plan_two = sn.build_narrow_plan(reg, two_backup_board, [], [], {}, "2030-05-01T10:00:00.000Z", thread_of={"O1": "t-main"})
        rows_two, cache_two, _, probs_two = sn.merge_narrow_verdicts(
            plan_two,
            [{"id": "O1", "verdict": "RULE", "item": "TASK-10", "evidence": "stands as a rule at TASK-10: ask before restoring nightly backup."}],
            two_backup_board,
            {},
            "1",
            "2030-05-01T10:00:00.000Z",
        )
        self.assertEqual(probs_two, [])
        self.assertEqual(rows_two[0]["verdict"], "GATED")
        for extra in ({"watchdog_status": {"gaps": ["TASK-10"]}},
                      {"answers": [{"thread_id": "t-main", "time": "2030-05-01T10:30:00Z", "text": "Automatic nightly backup restore enabled."}]}):
            plan = sn.build_narrow_plan(reg, two_backup_board, [], extra.pop("answers", []), cache_two,
                                        "2030-05-01T11:00:00.000Z", thread_of={"O1": "t-main"}, **extra)
            self.assertEqual(plan["counts"]["to_check"], 1)
        plan_two_unchanged = sn.build_narrow_plan([], two_backup_board, [], [], cache_two, "2030-05-01T11:00:00.000Z")
        self.assertEqual(plan_two_unchanged["counts"]["rules_reopened"], 0)
        plan_two_reextracted = sn.build_narrow_plan(reg, two_backup_board, [], [], cache_two, "2030-05-01T11:00:00.000Z", thread_of={"O1": "t-main"})
        self.assertEqual((plan_two_reextracted["counts"]["rule_settled"], plan_two_reextracted["counts"]["to_check"]), (1, 0))
        closed_unrelated = [two_backup_board[0], {**two_backup_board[1], "state": "Done", "group": "completed"}]
        plan_unrelated_closed = sn.build_narrow_plan([], closed_unrelated, unrelated_backup_cards, [], cache_two, "2030-05-01T11:30:00.000Z")
        self.assertEqual(plan_unrelated_closed["counts"]["rules_reopened"], 0)
        edited_cited = [{**two_backup_board[0], "text": "Finished when: Restore nightly backup automatically after failed update."}, two_backup_board[1]]
        plan_cited_edited = sn.build_narrow_plan([], edited_cited, [], [], cache_two, "2030-05-01T12:00:00.000Z")
        self.assertEqual(plan_cited_edited["counts"]["rules_reopened"], 1)
        new_matching = two_backup_board + [{"key": "TASK-12", "title": "Auto restore nightly backup", "state": "In Progress", "group": "started", "text": "Finished when: Auto restore nightly backup."}]
        plan_new_matching = sn.build_narrow_plan([], new_matching, [], [], cache_two, "2030-05-01T12:00:00.000Z")
        self.assertEqual(plan_new_matching["counts"]["rules_reopened"], 1)

    def test_dropped_request_rechecks_on_existing_task_edit_or_between_check_closure_and_incomplete_closure_shows_gap(self):
        board_day1 = [
            {
                "key": "TASK-5",
                "title": "Homelab dashboard polish",
                "state": "In Progress",
                "group": "started",
                "updated_at": "2030-05-01T08:00:00Z",
                "text": "Finished when: Tidy homelab dashboard layout.",
            },
            *[
                {
                    "key": f"OLD-{i}",
                    "title": f"Vault audit token rotation history {i}",
                    "state": "Done",
                    "group": "completed",
                    "updated_at": "2030-05-01T09:20:00Z",
                    "text": f"Finished when: Old vault audit token rotation {i}.",
                }
                for i in range(1, 4)
            ],
        ]
        reg_drop = [make_reg_row("O-DROP", "rotate vault audit token weekly", "vault audit token rotation", "2030-05-01T09:10:00Z")]
        plan1 = sn.build_narrow_plan(reg_drop, board_day1, [], [], {}, "2030-05-01T10:00:00.000Z", thread_of={"O-DROP": "t-main"})
        _, cache_drop, _, probs = sn.merge_narrow_verdicts(
            plan1,
            [{"id": "O-DROP", "verdict": "DROPPED", "item": "", "evidence": "No board task covers vault audit token rotation."}],
            board_day1,
            {},
            "1",
            "2030-05-01T10:00:00.000Z",
        )
        self.assertEqual(probs, [])
        plan_drop_unchanged = sn.build_narrow_plan(reg_drop, board_day1, [], [], cache_drop, "2030-05-01T10:30:00.000Z", thread_of={"O-DROP": "t-main"})
        self.assertEqual((plan_drop_unchanged["counts"]["cache_hits"], plan_drop_unchanged["counts"]["to_check"]), (1, 0))

        board_existing_edited = [
            {
                **board_day1[0],
                "updated_at": "2030-05-01T11:00:00Z",
                "text": "Finished when: Tidy homelab dashboard layout.\nFinished when, also: Rotate vault audit token weekly.",
            },
            *board_day1[1:],
        ]
        plan_edited = sn.build_narrow_plan(reg_drop, board_existing_edited, [], [], cache_drop, "2030-05-01T12:00:00.000Z", thread_of={"O-DROP": "t-main"})
        self.assertEqual(plan_edited["counts"]["to_check"], 1)

        board_closed_between = board_day1 + [{
            "key": "TASK-50",
            "title": "Vault token schedule",
            "state": "Done",
            "group": "completed",
            "created_at": "2030-05-01T10:20:00Z",
            "updated_at": "2030-05-01T11:40:00Z",
            "text": "Finished when: Rotate vault audit token weekly and verify.",
        }]
        plan_closed = sn.build_narrow_plan(reg_drop, board_closed_between, [], [], cache_drop, "2030-05-01T12:00:00.000Z", thread_of={"O-DROP": "t-main"})
        self.assertEqual((plan_closed["counts"]["to_check"], plan_closed["to_check"][0]["picked_items"]), (1, []))
        self.assertIn("TASK-50", plan_closed["to_check"][0]["closed_refs"])
        bundle_closed = sn.render_narrow_bundle(plan_closed["to_check"], board_closed_between, "/tmp/narrow", "2", "2030-05-01T12:00:00.000Z")
        self.assertIn("Finished when: Rotate vault audit token weekly and verify.", bundle_closed["request_files"]["O-DROP"])

        board_inc = [{
            "key": "TASK-10",
            "title": "Export job",
            "state": "In Progress",
            "group": "started",
            "updated_at": "2030-05-01T08:00:00Z",
            "text": "Finished when: Run nightly export job.",
        }]
        reg_inc = [make_reg_row("O-INC", "run nightly export and alert on failure", "nightly export alert safeguard", "2030-05-01T09:10:00Z")]
        plan_inc1 = sn.build_narrow_plan(reg_inc, board_inc, [], [], {}, "2030-05-01T10:00:00.000Z", thread_of={"O-INC": "t-main"})
        _, cache_inc, _, probs_inc = sn.merge_narrow_verdicts(
            plan_inc1,
            [{"id": "O-INC", "verdict": "INCOMPLETE", "item": "TASK-10", "evidence": "TASK-10 Finished when omits alerting owner on failure."}],
            board_inc,
            {},
            "1",
            "2030-05-01T10:00:00.000Z",
        )
        self.assertEqual(probs_inc, [])
        board_inc_done = [{**board_inc[0], "state": "Done", "group": "completed", "updated_at": "2030-05-01T11:30:00Z"}]
        plan_inc_done = sn.build_narrow_plan(reg_inc, board_inc_done, [], [], cache_inc, "2030-05-01T12:00:00.000Z", thread_of={"O-INC": "t-main"})
        self.assertEqual(plan_inc_done["counts"]["to_check"], 1)
        bundle_inc = sn.render_narrow_bundle(plan_inc_done["to_check"], board_inc_done, "/tmp/narrow", "2", "2030-05-01T12:00:00.000Z")
        req_inc = bundle_inc["request_files"]["O-INC"]
        self.assertIn("Finished when: Run nightly export job.", req_inc)
        self.assertIn("prior verdict: INCOMPLETE (item: TASK-10)", req_inc)
        self.assertIn("omits alerting owner on failure", req_inc)
        self.assertIn("does not cover the omitted part", bundle_inc["task_md"])

    def test_owner_example_4_completed_item_never_suppresses_no_evidence_flag(self):
        board = [{"key": "TASK-9", "title": "Old billing check", "state": "Done", "group": "completed", "updated_at": "2030-04-30T10:00:00Z", "text": "Finished when: Old check."}]
        reg = [make_reg_row("O1", "reopen TASK-9 for unexplained spend", "unexplained spend TASK-9", rtype="promise")]
        plan = sn.build_narrow_plan(reg, board, [], [], {}, "2030-05-01T10:00:00.000Z", thread_of={"O1": "t-main"})
        self.assertEqual((plan["counts"]["no_evidence"], plan["to_check"][0]["picked_items"], plan["to_check"][0]["closed_refs"]), (1, [], ["TASK-9"]))
        bundle = sn.render_narrow_bundle(plan["to_check"], board, "/tmp/narrow", "1", "2030-05-01T10:00:00.000Z")
        self.assertIn("TASK-9 | state: Done (completed)", bundle["request_files"]["O1"])

    def test_board_alone_and_unknown_time_cannot_close_a_promise(self):
        end = "2030-05-01T10:00:00.000Z"
        row = make_reg_row("P", "I will send the report", "send report", "no time", "promise")
        board = [{"key": "TASK-9", "title": "Send report", "state": "Done", "group": "completed",
                  "updated_at": end, "text": "Finished when: sent the report"}]
        answers = [{"thread_id": "main", "time": "2030-05-01T09:12:00Z", "text": "Report sent"}]
        plan = sn.build_narrow_plan([row], board, [], answers, {}, end, thread_of={"P": "main"})
        self.assertEqual(sn.promise_replies(plan["to_check"][0], answers, True), [])
        for citation in ({"evidence": "TASK-9 completed"}, {"item": "TASK-9", "evidence": "Task completed"}):
            given = {"id": "P", "verdict": "DONE", **citation}
            rows, cache, _, errors = sn.merge_narrow_verdicts(plan, [given], board, {}, "1", end)
            self.assertEqual(errors, [])
            self.assertEqual(rows[0]["verdict"], "UNVERIFIED")
            self.assertIn("board coverage only", rows[0]["evidence"])
            self.assertEqual(cache[plan["to_check"][0]["wish_key"]]["tracked_closed"], ["TASK-9"])

    def test_observed_delivery_needs_no_reply_and_keeps_its_source(self):
        end = "2030-05-01T10:00:00Z"
        row = make_reg_row("P", "I will fix exports", "fix exports", rtype="promise")
        plan = sn.build_narrow_plan([row], [], [], [], {}, end, thread_of={"P": "main"})
        result = "Export history: download completed"
        rows, cache, _, errors = sn.merge_narrow_verdicts(plan, [
            {"id": "P", "verdict": "DONE", "live_result": result, "evidence": "Opened the downloaded file"}
        ], [], {}, "1", end)
        self.assertEqual(errors, [])
        self.assertEqual(rows[0]["verdict"], "DONE")
        self.assertEqual(rows[0]["evidence"], result + " Opened the downloaded file")
        self.assertEqual(cache[plan["to_check"][0]["wish_key"]]["evidence"], rows[0]["evidence"])

    def test_unmatched_correction_stays_visible(self):
        row = make_reg_row("P", "Exports failed", "exports", rtype="promise")
        for ref in ("correction m3 promise not-found", "correction m3 promise m1"):
            row["ref"] = ref
            replies = [{"message_id": "m1", "thread_id": "elsewhere", "time": row["time"], "text": "Exports"}]
            plan = sn.build_narrow_plan([row], [], [], replies, {}, "2030-05-01T11:00:00Z", thread_of={"P": "main"})
            verdict, = plan["cached_verdicts"]
            self.assertEqual(verdict["verdict"], "UNVERIFIED")
            self.assertIn("not found", verdict["evidence"])

    def test_correction_requires_the_exact_promise_quote_and_time(self):
        row = make_reg_row("P", "I will fix exports", "exports", rtype="promise")
        row["ref"] = "correction m3 promise m1"
        original = {"message_id": "m1", "thread_id": "main", "time": row["time"], "text": row["words"]}
        correction = dict(original, message_id="m3", time="2030-05-01T10:12:00Z", text="Exports failed")
        for change in ({"words": "I will fix imports"}, {"time": "2030-05-01T09:11:00Z"}):
            with self.subTest(change=change):
                plan = sn.build_narrow_plan([{**row, **change}], [], [], [original, correction], {},
                                            "2030-05-01T11:00:00Z", thread_of={"P": "main"})
                self.assertEqual(plan["to_check"], [])
                self.assertEqual(plan["cached_verdicts"][0]["verdict"], "UNVERIFIED")

    def test_standing_promise_reopens_on_new_reply_with_or_without_register(self):
        end = "2030-05-01T10:00:00.000Z"
        row = make_reg_row("P", "ask before restoring", "ask before restoring", rtype="promise")
        paths = {"file": "same"}
        plan = sn.build_narrow_plan([row], [], [], [], {}, end, thread_of={"P": "main"})
        _, cache, _, errors = sn.merge_narrow_verdicts(plan, [
            {"id": "P", "verdict": "RULE", "place_path": "file", "evidence": "stands as a rule at file: ask before restoring"}
        ], [], {}, "1", end, place_digests=paths)
        self.assertEqual(errors, [])
        for rows in ([row], []):
            replies = [{"thread_id": "main", "time": "2030-05-01T09:12:00Z", "text": "I restored without asking"}]
            changed = sn.build_narrow_plan(rows, [], [], replies, cache, end, thread_of={"P": "main"}, place_digests=paths)
            self.assertEqual(changed["counts"]["to_check"], 1)
            self.assertEqual(sn.promise_replies(changed["to_check"][0], changed["answers"], True), replies)

    def test_promise_cache_rechecks_edits_behind_unchanged_excerpts(self):
        row = make_reg_row("A", "Check export readiness", "export readiness", rtype="promise")
        end = "2030-05-01T10:00:00.000Z"
        answers = [{"thread_id": "here", "time": f"2030-05-01T09:{minute}:00.000Z", "text": text}
                   for minute, text in [(10, "The promise"), (11, "Export blocked"), (12, "Export readiness plan"), (13, "Export readiness schedule")]]

        def prepare(cache):
            return sn.build_narrow_plan([row], [], [], answers, cache, end, thread_of={"A": "here"})

        first = prepare({})
        entry = first["to_check"][0]
        self.assertEqual(len(sn.promise_replies(entry, first["answers"], True)), 3)
        self.assertEqual(sn.promise_replies(entry, first["answers"])[0]["text"], "Export blocked")
        _, cache, _, problems = sn.merge_narrow_verdicts(first, [
            {"id": "A", "verdict": "DROPPED", "item": "", "evidence": "Export is still blocked."}
        ], [], {}, "1", end)
        self.assertEqual(problems, [])
        self.assertEqual(prepare(cache)["counts"]["cache_hits"], 1)
        answers[1]["text"] = "Export delivered"
        changed = prepare(cache)["to_check"][0]
        self.assertEqual(entry["direct_answers"], changed["direct_answers"])

    def test_direct_answers_stay_in_request_thread_and_handle_short_requests_and_terse_replies(self):
        answers = [
            {"thread_id": "t-other", "time": "2030-05-01T09:15:00Z", "text": "The invoice was sent today."},
            {"thread_id": "t-main", "time": "2030-05-01T09:16:00Z", "text": "Moved."},
        ]
        picked_other, rel_other = sn.match_direct_answers("send invoice", "invoice", "2030-05-01T09:10:00Z", answers[:1], "", thread_id="t-main")
        self.assertEqual((picked_other, rel_other), ([], ""))

        picked_terse, rel_terse = sn.match_direct_answers("move export", "move export", "2030-05-01T09:10:00Z", answers, "", thread_id="t-main")
        self.assertEqual(len(picked_terse), 1)
        self.assertIn("Moved.", picked_terse[0])
        self.assertIn("Moved.", rel_terse)

        interim_then_final = [
            {"thread_id": "t-main", "time": "2030-05-01T09:11:00Z", "run_id": "r1", "run_times": ["2030-05-01T09:10:00", "2030-05-01T09:12:00"], "text": "Let me check."},
            {"thread_id": "t-main", "time": "2030-05-01T09:16:00Z", "run_id": "r1", "run_times": ["2030-05-01T09:10:00", "2030-05-01T09:12:00"], "text": "All done, it is live."},
        ]
        _, rel_interim = sn.match_direct_answers("move export", "move export", "2030-05-01T09:10:00Z", interim_then_final[:1], "", thread_id="t-main")
        picked_final, rel_final = sn.match_direct_answers("move export", "move export", "2030-05-01T09:10:00Z", interim_then_final, "", thread_id="t-main")
        self.assertTrue(any("All done, it is live." in p for p in picked_final))
        self.assertIn("All done, it is live.", rel_final)
        self.assertNotEqual(rel_interim, rel_final)

        with_unrelated_later = interim_then_final + [
            {"thread_id": "t-main", "time": "2030-05-01T09:21:00Z", "run_id": "r2", "run_times": ["2030-05-01T09:20:00"], "text": "Sunny and 72F outside."},
        ]
        picked_after_later, rel_after_later = sn.match_direct_answers("move export", "move export", "2030-05-01T09:10:00Z", with_unrelated_later, "", thread_id="t-main")
        self.assertTrue(any("All done, it is live." in p for p in picked_after_later))
        self.assertFalse(any("Sunny" in p for p in picked_after_later))
        self.assertEqual(rel_after_later, rel_final)

        with_two_later_matching = with_unrelated_later + [
            {"thread_id": "t-main", "time": "2030-05-01T09:25:00Z", "run_id": "r3", "run_times": ["2030-05-01T09:24:00"], "text": "First later move export note."},
            {"thread_id": "t-main", "time": "2030-05-01T09:30:00Z", "run_id": "r4", "run_times": ["2030-05-01T09:29:00"], "text": "Second later move export note."},
        ]
        picked_busy, _ = sn.match_direct_answers("move export", "move export", "2030-05-01T09:10:00Z", with_two_later_matching, "", thread_id="t-main")
        self.assertTrue(any("All done, it is live." in p for p in picked_busy))
        self.assertTrue(any("Second later move export note." in p for p in picked_busy))

        retrack_board = [
            {"key": "TASK-1", "title": "General billing review", "state": "In Progress", "group": "started", "text": "Finished when: Review billing."},
            {"key": "TASK-2", "title": "Other task", "state": "In Progress", "group": "started", "text": "Finished when: Handle invoice delivery."},
        ]
        retrack_answers = [
            {"thread_id": "t-main", "time": "2030-05-01T09:20:00Z", "run_id": "r2", "run_times": ["2030-05-01T09:19:00"], "text": "TASK-2 is queued."},
        ]
        retrack_reg = [make_reg_row("O-RT", "check general billing", "general billing", "2030-05-01T09:10:00Z")]
        plan_rt1 = sn.build_narrow_plan(retrack_reg, retrack_board, [], retrack_answers, {}, "2030-05-01T10:00:00.000Z", thread_of={"O-RT": "t-main"})
        self.assertEqual(plan_rt1["to_check"][0]["primary_item"], "TASK-1")
        _, cache_rt, _, probs_rt = sn.merge_narrow_verdicts(
            plan_rt1,
            [{"id": "O-RT", "verdict": "GATED", "item": "TASK-2", "evidence": "Tracked on TASK-2."}],
            retrack_board,
            {},
            "1",
            "2030-05-01T10:00:00.000Z",
        )
        self.assertEqual(probs_rt, [])
        self.assertIn("_runs", cache_rt)
        self.assertNotIn("known_open_fl", cache_rt[plan_rt1["to_check"][0]["wish_key"]])
        plan_rt2 = sn.build_narrow_plan(retrack_reg, retrack_board, [], retrack_answers, cache_rt, "2030-05-01T11:00:00.000Z", thread_of={"O-RT": "t-main"})
        self.assertEqual((plan_rt2["counts"]["cache_hits"], plan_rt2["counts"]["to_check"]), (1, 0))

        promise_reg = [make_reg_row("O-PR", "send general billing update tomorrow", "general billing update", "2030-05-01T09:11:00Z", rtype="promise")]
        promise_answers = [
            {"thread_id": "t-main", "time": "2030-05-01T09:11:00Z", "run_id": "r-pr", "run_times": ["2030-05-01T09:10:00"], "text": "I will send the general billing update tomorrow."},
            {"thread_id": "t-main", "time": "2030-05-01T09:15:00Z", "run_id": "r-pr", "run_times": ["2030-05-01T09:10:00"], "text": "All set for now."},
        ]
        plan_pr1 = sn.build_narrow_plan(promise_reg, retrack_board, [], promise_answers, {}, "2030-05-01T10:00:00.000Z", thread_of={"O-PR": "t-main"}, today="2030-05-01")
        self.assertEqual(plan_pr1["to_check"][0]["primary_item"], "TASK-1")
        _, cache_pr, _, probs_pr = sn.merge_narrow_verdicts(
            plan_pr1,
            [{"id": "O-PR", "verdict": "GATED", "item": "", "evidence": "Waiting until tomorrow as promised."}],
            retrack_board,
            {},
            "1",
            "2030-05-01T10:00:00.000Z",
            today="2030-05-01",
        )
        self.assertEqual(probs_pr, [])
        plan_pr2 = sn.build_narrow_plan(promise_reg, retrack_board, [], promise_answers, cache_pr, "2030-05-01T11:00:00.000Z", thread_of={"O-PR": "t-main"}, today="2030-05-01")
        self.assertEqual((plan_pr2["counts"]["cache_hits"], plan_pr2["counts"]["to_check"]), (1, 0))
        plan_pr3 = sn.build_narrow_plan(promise_reg, retrack_board, [], promise_answers, cache_pr, "2030-05-01T12:00:00.000Z", thread_of={"O-PR": "t-main"}, today="2030-05-01")
        self.assertEqual((plan_pr3["counts"]["cache_hits"], plan_pr3["counts"]["to_check"]), (1, 0))

        prefix_board = [
            {"key": "TASK-12", "title": "Short key task", "state": "In Progress", "group": "started", "text": "Finished when: Finish short key task."},
            {"key": "TASK-120", "title": "Longer key task", "state": "Done", "group": "completed", "text": "Finished when: Done."},
        ]
        prefix_answers = [
            {"thread_id": "t-main", "time": "2030-05-01T09:20:00Z", "run_id": "r-p2", "run_times": ["2030-05-01T09:19:00"], "text": "TASK-120 wrapped up."},
        ]
        prefix_reg = [make_reg_row("O-PX", "finish short key task", "short key task", "2030-05-01T09:10:00Z")]
        plan_px1 = sn.build_narrow_plan(prefix_reg, prefix_board, [], prefix_answers, {}, "2030-05-01T10:00:00.000Z", thread_of={"O-PX": "t-main"})
        _, cache_px, _, probs_px = sn.merge_narrow_verdicts(
            plan_px1,
            [{"id": "O-PX", "verdict": "GATED", "item": "TASK-12", "evidence": "Tracked on TASK-12."}],
            prefix_board,
            {},
            "1",
            "2030-05-01T10:00:00.000Z",
        )
        self.assertEqual(probs_px, [])
        plan_px2 = sn.build_narrow_plan(prefix_reg, prefix_board, [], prefix_answers, cache_px, "2030-05-01T11:00:00.000Z", thread_of={"O-PX": "t-main"})
        self.assertEqual((plan_px2["counts"]["cache_hits"], plan_px2["counts"]["to_check"]), (1, 0))

        answers_invoice = [{"thread_id": "t-main", "time": "2030-05-01T09:20:00Z", "text": "Yes, sent the invoice."}]
        _, rel_short = sn.match_direct_answers("send invoice", "invoice", "2030-05-01T09:10:00Z", answers_invoice, "", thread_id="t-main")
        self.assertIn("invoice", rel_short)

    def test_waiting_card_matches_via_item_field_and_short_requests(self):
        cards = [
            {"run_id": "card-1", "started_at": "2030-05-01T09:15:00Z", "item": "TASK-10", "decision": "Proceed with option A?", "recommendation": "Yes"},
            {"run_id": "card-2", "started_at": "2030-05-01T09:16:00Z", "decision": "Send invoice now?"},
        ]
        hit_item = sn.match_open_card("billing report", "billing", cards, matched_items=["TASK-10"])
        self.assertIn("card-1", hit_item)
        hit_short = sn.match_open_card("send invoice", "invoice", cards)
        self.assertIn("card-2", hit_short)

    def test_tag_id_keys_cache_directly_for_shared_message_tags(self):
        self.assertEqual(sn.wish_key("a", "b", "2030-05-01T09:00:00Z", tag_id="tag-42"), "tag:tag-42")

    def test_a_large_hour_is_split_over_readers_by_requests_and_by_text(self):
        board = [{"key": f"TASK-{n}", "title": "Reports", "group": "started", "state": "In Progress",
                  "updated_at": "2030-05-01T09:00:00Z", "text": "Finished when: reports are sent."} for n in range(1, 31)]
        # Ninety requests on one task without much text, then one on each of 29 tasks with five parts of comments, forty for the last.
        rows = [make_reg_row(f"O{n}", f"Send report {n} TASK-1", "Reports", time_str="2030-04-02T09:00:00Z", rtype="ask") for n in range(90)]
        rows += [make_reg_row(f"P{n}", f"Send it TASK-{n}", "Mail", time_str="2030-04-02T09:00:00Z", rtype="ask") for n in range(2, 31)]
        comments = {f"TASK-{n}": [{"created_at": "2030-05-01T08:00:00Z", "text": "x" * 1400}] * (1 if n == 1 else 200 if n == 30 else 25) for n in range(1, 31)}
        oldest = {"verdict": "INCOMPLETE", "evidence": "old", "mark": "old", "checked_at": "2030-04-03T09:00:00Z"}
        cache = {sn.row_key(r, ""): {**oldest, "row": r, "tracked_items": ["TASK-" + r["id"][1:]], "checked_at": "2030-04-04T09:00:00Z" if r["id"] != "P20" else "2030-04-03T09:00:00Z"} for r in rows[90:]}
        cache.update({sn.row_key(r, ""): {**oldest, "row": r, "tracked_items": ["TASK-1"], "checked_at": "2030-04-05T09:00:00Z"} for r in rows[:90]})
        plan = sn.build_narrow_plan(rows, board, [], [], cache, "2030-05-01T10:00:00Z", today="2030-05-01", read_comments=lambda since: {k: comments[k] for k in since})
        shares = {}
        for e in plan["to_check"]:
            shares.setdefault(e["share"], []).append(e)
        self.assertEqual(sorted(e["id"] for share in shares.values() for e in share), sorted(r["id"] for r in rows))
        self.assertEqual(plan["counts"]["readers"], len(shares))
        for share in shares.values():
            self.assertLessEqual(len(share), 40)
            self.assertTrue(sn.text_parts(share, comments, {}) <= 30 or len(share) == 1)
        # The one that waited longest is in the first share, the forty parts have a reader of their own.
        self.assertIn("P20", {e["id"] for e in shares[1]})
        self.assertIn(["P30"], [[e["id"] for e in share] for share in shares.values()])

    def test_a_noted_date_brings_the_request_back_once_when_it_has_passed(self):
        board = [{"key": "TASK-7", "title": "Reports", "group": "started", "state": "In Progress", "updated_at": "2030-05-01T07:00:00Z", "text": "Finished when: reports are sent."}]
        rows = [make_reg_row("O1", "Send the report by noon TASK-7", "Reports", time_str="2030-05-01T08:00:00Z", rtype="promise")]
        cache, seen = {}, []
        for end in ("2030-05-01T10:00:00Z", "2030-05-01T11:00:00Z", "2030-05-01T12:30:00Z", "2030-05-01T13:30:00Z"):
            plan = sn.build_narrow_plan(rows, board, [], [], cache, end, today="2030-05-01")
            seen.append([e["date_passed"] for e in plan["to_check"]])
            judged = [{"id": e["id"], "verdict": "GATED", "item": "TASK-7", "evidence": "TASK-7 is open.", "due_at": "2030-05-01T12:00:00Z"} for e in plan["to_check"]]
            _, cache, _, problems = sn.merge_narrow_verdicts(plan, judged, board, cache, end[11:13], end, today="2030-05-01")
            self.assertEqual(problems, [])
        self.assertEqual(seen, [[""], [], ["2030-05-01T12:00:00Z"], []])
        _, _, _, problems = sn.merge_narrow_verdicts(sn.build_narrow_plan(rows, board, [], [], {}, end), [{"id": "O1", "verdict": "GATED", "evidence": "open", "due_at": "noon"}], board, {}, "1", end)
        self.assertIn("due_at", problems[0])

    def test_what_no_reader_returned_keeps_its_old_entry_and_is_never_closed(self):
        board = [{"key": "TASK-7", "title": "Reports", "group": "started", "state": "In Progress", "updated_at": "2030-05-01T09:00:00Z", "text": "Finished when: reports are sent."}]
        rows = [make_reg_row(f"O{n}", f"Send report {n} TASK-7", "Reports", time_str="2030-04-02T09:00:00Z", rtype="ask") for n in range(4)]
        old = {sn.row_key(rows[n], ""): {"verdict": v, "evidence": f"old {n}", "mark": "old", "tracked_items": ["TASK-7"], "checked_at": "2030-04-03T09:00:00Z", "row": rows[n]} for n, v in ((1, "INCOMPLETE"), (2, "DONE"))}
        plan = sn.build_narrow_plan(rows, board, [], [], old, "2030-05-01T10:00:00Z", today="2030-05-01")
        kept = sn.keep_unread(plan, {"O1", "O2", "O3"}, "55")
        verdicts, cache, _, problems = sn.merge_narrow_verdicts(kept, [{"id": "O0", "verdict": "GATED", "item": "TASK-7", "evidence": "TASK-7 is open."}], board, old, "55", "2030-05-01T10:00:00Z")
        self.assertEqual(problems, [])
        self.assertEqual({v["id"]: v["verdict"] for v in verdicts}, {"O0": "GATED", "O1": "PARTIAL", "O2": "GATED", "O3": "GATED"})
        self.assertEqual({v["id"]: v["evidence"][:8] for v in verdicts if v["id"] != "O0"}, {"O1": "old 1", "O2": "Not read", "O3": "Not read"})
        self.assertEqual({k: cache[k] for k in old}, old)
        again = sn.build_narrow_plan(rows, board, [], [], cache, "2030-05-01T11:00:00Z", today="2030-05-01")
        self.assertEqual([e["id"] for e in again["to_check"]], ["O1", "O2", "O3"])


class RealCallerJourneyTest(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(STATE / "standing", ignore_errors=True)
        self.t3 = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        self.bin_dir = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        self.call_log = self.bin_dir / "plane-calls.log"
        self.board_data = self.bin_dir / "board-state.json"
        self.n = 0
        t3_store.add(self.t3, TABLES + "threads", thread_id="t-main", title="Main", archived_at=None, deleted_at=None, payload_json="{}")
        t3_store.add(self.t3, TABLES + "threads", thread_id="t-other", title="Other", archived_at=None, deleted_at=None, payload_json="{}")
        con = sqlite3.connect(str(self.t3 / "userdata" / "statev2.sqlite"))
        con.execute("CREATE TABLE IF NOT EXISTS workflow_runs (run_id TEXT, workflow TEXT, status TEXT, started_at TEXT, title TEXT, subject_key TEXT, input_json TEXT)")
        con.commit()
        con.close()

    def add_card(self, run_id, started_at, payload, title="", subject_key="", status="waiting"):
        con = sqlite3.connect(str(self.t3 / "userdata" / "statev2.sqlite"))
        con.execute(
            "INSERT INTO workflow_runs (run_id, workflow, status, started_at, title, subject_key, input_json) VALUES (?, 'decision', ?, ?, ?, ?, ?)",
            (run_id, status, started_at, title, subject_key, json.dumps(payload)),
        )
        con.commit()
        con.close()

    def add_msg(self, at, text, thread="t-main", role="user", by="user", run=None):
        self.n += 1
        t3_store.add(
            self.t3,
            TABLES + "messages",
            message_id=f"m{self.n}",
            thread_id=thread,
            run_id=run or f"r{self.n}",
            role=role,
            created_at=at,
            streaming=0,
            payload_json=json.dumps({"createdBy": by, "text": text}),
        )

    def make_fake_plane(self, items):
        self.board_data.write_text(json.dumps({"items": items, "show": {"comments": []}}), encoding="utf-8")
        script = self.bin_dir / "plane-item"
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"data = json.load(open({str(self.board_data)!r}))\n"
            f"with open({str(self.call_log)!r}, 'a') as f: f.write(' '.join(sys.argv[1:]) + '\\n')\n"
            "print(json.dumps(data['show'] if sys.argv[1]=='show' else data['items']))\n",
            encoding="utf-8",
        )
        os.chmod(script, os.stat(script).st_mode | stat.S_IXUSR)
        return str(script)

    def test_withdrawn_card_and_other_waiting_card_keep_board_only_request_tracked(self):
        env = {"STANDING_PLANE_ITEM_BIN": self.make_fake_plane([{
            "key": "TASK-7", "title": "Send reports", "group": "started", "state": "In Progress",
            "updated_at": "2030-05-01T09:35:00Z", "text": "Finished when: send reports every day."}])}
        data = json.loads(self.board_data.read_text())
        failure = {"created_at": "2030-05-01T09:35:00Z", "text": "First report failed"}
        data["show"] = {"comments": [dict(failure, created_at="2030-05-01T08:55:00Z"), failure]}
        self.board_data.write_text(json.dumps(data))
        self.add_msg("2030-05-01T09:00:00.000Z", "Send daily reports TASK-7", run="ask")
        self.add_card("gone", "2030-05-01T09:15:00.000Z", {"item": "TASK-7", "decision": "Approve daily reports?"}, status="cancelled")
        self.add_card("brief", "2030-05-01T09:20:00.000Z", {"options": [{"label": "Send daily reports by email"}]}, status="cancelled")
        self.add_card("other", "2030-05-01T09:21:00.000Z", {"item": "TASK-99", "context": "Send daily reports on another project"}, status="cancelled")
        self.add_card("waiting", "2030-05-01T09:25:00.000Z", {"item": "TASK-7", "decision": "Change the icon?"})
        run = stand("inputs", "--now", "2030-05-01T10:00:00Z", "--run-id", "3199", "--t3-home", str(self.t3), env=env)
        out = Path(json.loads(run.stdout)["out"])
        row = make_reg_row("O1", "Send daily reports TASK-7", "Daily reports", "2030-05-01T09:00:00Z", "ask", str(out / "threads/t-main.json"))
        (out / "OBLIGATIONS.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(row[c] for c in obligations.COLUMNS) + "\n")
        prep = stand("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3), env=env)
        self.assertEqual(prep.returncode, 0, prep.stderr)
        self.assertEqual(json.loads(prep.stdout)["withdrawn_questions"], 2)
        self.assertNotIn("Approve daily reports?", prep.stdout)
        self.assertIn("withdrawn card brief", (out / "narrow/requests/O1.md").read_text())
        self.assertEqual(json.loads(prep.stdout)["status_lookups"], 1)
        self.assertNotIn("First report failed", prep.stdout)
        (out / "narrow/judged.jsonl").write_text(json.dumps({"id": "O1", "verdict": "DONE", "item": "TASK-7", "evidence": "TASK-7 covers the report."}) + "\n")
        # Merging before checking required status comments is refused.
        refused = stand("merge-verdicts", "--out", str(out), env=env)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("TASK-7", refused.stderr)
        shown = stand("comments", "--out", str(out), "TASK-7", env=env)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        *comments, receipt = [json.loads(line) for line in shown.stdout.splitlines()]
        listed = stand("questions", "--out", str(out), "--t3-home", str(self.t3), env=env)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        *questions, listed_receipt = [json.loads(line) for line in listed.stdout.splitlines()]
        self.assertEqual([(q["question"], q["text"]) for q in questions],
                         [(1, "Approve daily reports?"), (2, "Send daily reports by email")])
        full = stand("questions", "--out", str(out), "--full", "2", "--t3-home", str(self.t3), env=env)
        self.assertIn("Send daily reports by email", full.stdout)
        self.assertEqual(comments, [{"task": "TASK-7", **failure}])
        # A judgment written before its comments were read stays refused, even when the file is saved again later.
        (out / "narrow/judged.jsonl").touch()
        stale = stand("merge-verdicts", "--out", str(out), env=env)
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn("O1: TASK-7", stale.stderr)
        self.assertFalse((out / "VERDICTS.tsv").exists())
        for path in [out / "narrow-plan.json", out / "narrow/requests/O1.md"]:
            self.assertNotIn("Approve daily reports?", path.read_text())
            self.assertNotIn("Send daily reports by email", path.read_text())
            self.assertNotIn("First report failed", path.read_text())
        self.assertIn("withdrawn card gone", (out / "narrow/requests/O1.md").read_text())
        (out / "narrow/judged.jsonl").write_text(json.dumps({"id": "O1", "verdict": "DONE", "item": "TASK-7", "evidence": "TASK-7 covers the report.", "receipts": {"TASK-7": receipt["receipt"]}}) + "\n")
        unread = stand("merge-verdicts", "--out", str(out), env=env)
        self.assertNotEqual(unread.returncode, 0)
        self.assertIn("O1: questions", unread.stderr)
        (out / "narrow/judged.jsonl").write_text(json.dumps({"id": "O1", "verdict": "DONE", "item": "TASK-7", "evidence": "TASK-7 covers the report.", "receipts": {"TASK-7": receipt["receipt"], "questions": listed_receipt["receipt"]}}) + "\n")
        self.assertEqual(stand("merge-verdicts", "--out", str(out), env=env).returncode, 0)
        self.assertEqual(stand("settle", "--out", str(out), "--now", "2030-05-01T10:00:00Z", env=env).returncode, 0)
        self.assertIn("\ttracked\t", (STATE / "standing/open.tsv").read_text())
        self.assertEqual(tsv_rows(out / "NEW.tsv"), [])
        # After the last step the summary is saved and the added texts are not.
        saved = "".join(f.read_text() for f in STATE.rglob("*") if f.is_file())
        self.assertIn("TASK-7 covers the report.", saved)
        for text in ("Approve daily reports?", "Send daily reports by email", "First report failed"):
            self.assertNotIn(text, saved)

    def test_long_comments_and_questions_come_in_short_parts_and_every_part_is_needed(self):
        env = {"STANDING_PLANE_ITEM_BIN": self.make_fake_plane([{
            "key": "TASK-7", "title": "Send reports", "group": "started", "state": "In Progress",
            "updated_at": "2030-05-01T09:35:00Z", "text": "Finished when: reports are sent."}])}
        long = [{"created_at": f"2030-05-01T09:{n:02}:00Z", "text": f"start{n} " + "\u00e4 \"quoted\"\n" * 900 + f"end{n}"} for n in range(5, 9)]
        data = json.loads(self.board_data.read_text())
        data["show"] = {"comments": long}
        self.board_data.write_text(json.dumps(data))
        for n in range(60):
            self.add_card(f"card{n}", "2030-05-01T09:15:00.000Z", {"item": "TASK-7", "decision": f"Question {n}? " + "Why. " * 80, "choices": [f"choice{n}"]}, status="cancelled")
        self.add_msg("2030-05-01T09:00:00.000Z", "Send daily reports TASK-7", run="ask")
        run = stand("inputs", "--now", "2030-05-01T10:00:00Z", "--run-id", "3203", "--t3-home", str(self.t3), env=env)
        out = Path(json.loads(run.stdout)["out"])
        row = make_reg_row("O1", "Send daily reports TASK-7", "Daily reports", "2030-05-01T09:00:00Z", "ask", str(out / "threads/t-main.json"))
        (out / "OBLIGATIONS.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(row[c] for c in obligations.COLUMNS) + "\n")
        prep = stand("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3), env=env)
        self.assertEqual(prep.returncode, 0, prep.stderr)

        def read(*command):
            rows, after = [], []
            while True:
                part = stand(command[0], "--out", str(out), *command[1:], *after, env=env)
                self.assertEqual(part.returncode, 0, part.stderr)
                self.assertLessEqual(len(part.stdout.encode()), 8000)
                *lines, tail = [json.loads(line) for line in part.stdout.splitlines()]
                rows += lines
                if "receipt" in tail:
                    self.assertGreater(tail["of"], 1)
                    return rows, tail["receipt"]
                after = ["--after", tail["continue"]]

        def merge(receipts):
            (out / "narrow/judged.jsonl").write_text(json.dumps({"id": "O1", "verdict": "GATED", "item": "TASK-7", "evidence": "TASK-7 is open.", "receipts": receipts}) + "\n")
            return stand("merge-verdicts", "--out", str(out), env=env)

        comments, comment_receipt = read("comments", "TASK-7")
        self.assertEqual("".join(c["text"] for c in comments), "".join(c["text"] for c in long))
        first = json.loads(stand("questions", "--out", str(out), "--t3-home", str(self.t3), env=env).stdout.splitlines()[-1])
        refused = merge({"TASK-7": comment_receipt, "questions": first["continue"]})
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("O1: questions", refused.stderr)
        questions, question_receipt = read("questions", "--t3-home", str(self.t3))
        self.assertEqual([q["question"] for q in questions], list(range(1, 61)))
        self.assertTrue(all(q["text"].startswith("Question ") and "choice" not in json.dumps(q) for q in questions))
        self.assertEqual(merge({"TASK-7": comment_receipt, "questions": question_receipt}).returncode, 0)
        self.assertNotEqual(stand("comments", "--out", str(out), "TASK-7", "--after", "wrong", env=env).returncode, 0)

    def test_two_readers_are_accounted_for_and_a_lost_share_comes_back(self):
        env = {"STANDING_PLANE_ITEM_BIN": self.make_fake_plane([{
            "key": "TASK-7", "title": "Send reports", "group": "started", "state": "In Progress",
            "updated_at": "2030-05-01T09:35:00Z", "text": "Finished when: reports are sent."}])}
        self.board_data.write_text(json.dumps({**json.loads(self.board_data.read_text()), "show": {"comments": [{"created_at": "2030-05-01T09:35:00Z", "text": "First report failed"}]}}))
        self.add_msg("2030-05-01T09:00:00.000Z", "Send daily reports TASK-7", run="ask")
        out = Path(json.loads(stand("inputs", "--now", "2030-05-01T10:00:00Z", "--run-id", "3204", "--t3-home", str(self.t3), env=env).stdout)["out"])
        rows = [make_reg_row(f"O{n}", f"Send report {n} TASK-7", "Daily reports", "2030-05-01T09:00:00Z", "ask", str(out / "threads/t-main.json")) for n in range(1, 51)]
        (out / "OBLIGATIONS.tsv").write_text("\n".join("\t".join(r) for r in [obligations.COLUMNS, *([row[c] for c in obligations.COLUMNS] for row in rows)]) + "\n")
        prep = stand("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3), env=env)
        self.assertEqual(prep.returncode, 0, prep.stderr)
        self.assertEqual([Path(p).name for p in json.loads(prep.stdout)["tasks"]], ["TASK-1.md", "TASK-2.md"])
        share = {e["id"]: e["share"] for e in json.loads((out / "narrow-plan.json").read_text())["to_check"]}
        self.assertEqual(sorted(share.values()), [1] * 40 + [2] * 10)
        self.assertNotEqual(stand("comments", "--out", str(out), "TASK-7", env=env).returncode, 0)
        receipts = [json.loads(stand("comments", "--out", str(out), "--share", n, "TASK-7", env=env).stdout.splitlines()[-1])["receipt"] for n in "12"]
        self.assertNotEqual(*receipts)

        def judge(number, ids, receipt):
            (out / f"narrow/judged-{number}.jsonl").write_text("".join(json.dumps({"id": i, "verdict": "GATED", "item": "TASK-7", "evidence": "TASK-7 is open.", "receipts": {"TASK-7": receipt}}) + "\n" for i in ids))

        def merge(*more):
            return stand("merge-verdicts", "--out", str(out), *more, env=env)

        first, second = ([i for i in share if share[i] == n] for n in (1, 2))
        judge(1, first, receipts[0])
        lost = merge()
        self.assertNotEqual(lost.returncode, 0)
        self.assertIn("10 request(s) without a verdict", lost.stderr)
        self.assertIn(f"share 2 {second[0]}: TASK-7", lost.stderr)
        judge(2, second, receipts[0])
        self.assertIn("10 request(s)", merge().stderr)
        judge(2, [*second, first[0]], receipts[1])
        self.assertIn("belongs to share 1", merge().stderr)
        judge(2, second[:-1], receipts[1])
        with (out / "narrow/judged-2.jsonl").open("a") as f:
            f.write("{broken\n")
        self.assertIn("invalid JSON", merge().stderr)
        left = merge("--leave-unread")
        self.assertEqual(left.returncode, 0, left.stderr)
        self.assertIn("50 due, 1 of them not read", left.stdout)
        self.assertEqual(stand("settle", "--out", str(out), env=env).returncode, 0)
        ledger = (STATE / "standing/open.tsv").read_text()
        self.assertEqual((ledger.count("\ttracked\t"), ledger.count("Not read yet")), (50, 1))
        wake = json.loads(stand("inputs", "--now", "2030-05-01T11:00:00Z", "--run-id", "3205", "--t3-home", str(self.t3), env=env).stdout)
        self.assertTrue(wake["wake"])

    def test_a_tracked_request_with_a_clock_time_but_no_date_is_still_checked(self):
        env = {"STANDING_PLANE_ITEM_BIN": self.make_fake_plane([{
            "key": "TASK-7", "title": "Send reports", "group": "started", "state": "In Progress",
            "updated_at": "2030-05-01T09:35:00Z", "text": "Finished when: reports are sent."}])}
        data = json.loads(self.board_data.read_text())
        data["show"] = {"comments": [{"created_at": "2030-05-01T09:35:00Z", "text": "First report failed"}]}
        self.board_data.write_text(json.dumps(data))
        self.add_card("gone", "2030-05-01T09:15:00.000Z", {"item": "TASK-7", "decision": "Approve?"}, status="cancelled")
        self.add_msg("2030-05-01T09:00:00.000Z", "Send daily reports TASK-7", run="ask")
        run = stand("inputs", "--now", "2030-05-01T10:00:00Z", "--run-id", "3202", "--t3-home", str(self.t3), env=env)
        out = Path(json.loads(run.stdout)["out"])
        row = make_reg_row("O1", "Send daily reports TASK-7", "Daily reports", "09:00:00.000Z", "ask", str(out / "threads/t-main.json"))
        (out / "OBLIGATIONS.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(row[c] for c in obligations.COLUMNS) + "\n")
        prep = stand("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3), env=env)
        self.assertEqual(prep.returncode, 0, prep.stderr)
        self.assertEqual(json.loads(prep.stdout)["withdrawn_questions"], 1)
        shown = stand("comments", "--out", str(out), "TASK-7", env=env)
        self.assertIn("First report failed", shown.stdout, shown.stderr)
        # The id of a carried row names the day it was first seen, so older comments are not read.
        self.assertEqual(sn.earliest_time(dict(row, id="F20300501-3")), "2030-04-30T00:00:00Z")
        self.assertEqual(sn.earliest_time(row), "1970-01-01T00:00:00Z")
    def test_a_withdrawn_merge_question_reaches_the_request_of_its_task_in_other_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, digest = Path(tmp), "a" * 64
            (state / "intents").mkdir()
            (state / "intents" / f"{digest}.json").write_text(json.dumps({"plane": "Plane: TASK-7 PRIVATE-REQUEST", "lines": ["PRIVATE-REQUEST"]}))
            reviews = state / "reviews" / "owner-some-repo-12"
            reviews.mkdir(parents=True)
            (reviews / "1.json").write_text('{"type":"lock"}')
            (reviews / "2.json").write_text(json.dumps({"round": {"intent": digest, "finding": "PRIVATE-REVIEW"}}, separators=(",", ":")))
            for run_id, key in {
                "finding": "land-finding-owner/some-repo#12-4-astra-3-2030-05-01T09:20:00Z",
                "fits": f"land-fits-{digest}-owner/some-repo#12-4-astra-fits",
                "unknown": "land-finding-owner/some-repo#99-1-astra-1-2030-05-01T09:20:00Z",
            }.items():
                self.add_card(run_id, "2030-05-01T09:20:00.000Z", {"key": key, "decision": "Accept this cut?"}, status="cancelled")
            env = {"COORDINATOR_STATE_DIR": tmp, "STANDING_PLANE_ITEM_BIN": self.make_fake_plane([
                {"key": key, "title": title, "group": "started", "state": "In Progress",
                 "updated_at": "2030-05-01T09:00:00Z", "text": "Finished when: it is there."} for key, title in (("TASK-7", "Send reports"), ("TASK-8", "Shorter hedge"))])}
            self.add_msg("2030-05-01T09:00:00.000Z", "Send daily reports TASK-7", run="ask")
            run = stand("inputs", "--now", "2030-05-01T10:00:00Z", "--run-id", "3201", "--t3-home", str(self.t3), env=env)
            out = Path(json.loads(run.stdout)["out"])
            # The second request shares two words with the question but belongs to another task. Only a question without a known task matches by words.
            rows = [make_reg_row(rid, words, words, "2030-05-01T09:00:00Z", "ask", str(out / "threads/t-main.json"))
                    for rid, words in (("O1", "Send daily reports TASK-7"), ("O2", "Accept the hedge cut TASK-8"))]
            (out / "OBLIGATIONS.tsv").write_text("\n".join(["\t".join(obligations.COLUMNS), *("\t".join(r[c] for c in obligations.COLUMNS) for r in rows)]) + "\n")
            prep = stand("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3), env=env)
            self.assertEqual(prep.returncode, 0, prep.stderr)
            self.assertEqual(json.loads(prep.stdout)["withdrawn_questions"], 3)
            matched = {e["id"]: set(e["withdrawn_cards"]) for e in json.loads((out / "narrow-plan.json").read_text())["to_check"]}
            self.assertEqual(matched, {"O1": {"finding", "fits"}, "O2": {"unknown"}})
            # The program reads both records, but only the task number may reach the reader or a saved file.
            listed = stand("questions", "--out", str(out), "--t3-home", str(self.t3), env=env)
            full = stand("questions", "--out", str(out), "--full", "1", "--t3-home", str(self.t3), env=env)
            self.assertIn("TASK-7", listed.stdout)
            self.assertIn("Accept this cut?", listed.stdout)
            shown = [x for step in (run, prep, listed, full) for x in (step.stdout, step.stderr)] + [*(f.read_text() for f in STATE.rglob("*") if f.is_file())]
            self.assertTrue(any("== WITHDRAWN QUESTION CARDS" in text for text in shown))
            for text in shown:
                self.assertNotIn("PRIVATE-RE", text)

    def test_a_request_judged_before_its_comments_stays_refused_after_later_rows_are_added(self):
        items = [{"key": f"TASK-{n}", "title": name, "group": "started", "state": "In Progress",
                  "updated_at": "2030-05-01T09:35:00Z", "text": f"Finished when: {name} every day."}
                 for n, name in [(7, "send reports"), (8, "rotate backups")]]
        env = {"STANDING_PLANE_ITEM_BIN": self.make_fake_plane(items)}
        data = json.loads(self.board_data.read_text())
        data["show"] = {"comments": [{"created_at": "2030-05-01T09:35:00Z", "text": "First run failed"}]}
        self.board_data.write_text(json.dumps(data))
        self.add_msg("2030-05-01T09:00:00.000Z", "send reports TASK-7 and rotate backups TASK-8", run="ask")
        run = stand("inputs", "--now", "2030-05-01T10:00:00Z", "--run-id", "3198", "--t3-home", str(self.t3), env=env)
        out = Path(json.loads(run.stdout)["out"])
        rows = [make_reg_row(rid, words, words, "2030-05-01T09:00:00Z", "ask", str(out / "threads/t-main.json"))
                for rid, words in [("O1", "send reports TASK-7"), ("O2", "rotate backups TASK-8")]]
        (out / "OBLIGATIONS.tsv").write_text("\n".join("\t".join(r) for r in [
            obligations.COLUMNS, *([row[c] for c in obligations.COLUMNS] for row in rows)]) + "\n")
        prep = stand("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3), env=env)
        self.assertEqual(prep.returncode, 0, prep.stderr)
        self.assertEqual(json.loads(prep.stdout)["status_lookups"], 2)

        def verdict(rid, key, receipts):
            return json.dumps({"id": rid, "verdict": "INCOMPLETE" if receipts else "GATED", "item": key,
                               "evidence": f"{key} status", "receipts": receipts}) + "\n"

        judged = out / "narrow/judged.jsonl"
        early = verdict("O1", "TASK-7", {})
        judged.write_text(early)
        receipts = {}
        for key in ("TASK-7", "TASK-8"):
            shown = stand("comments", "--out", str(out), key, env=env)
            self.assertEqual(shown.returncode, 0, shown.stderr)
            receipts[key] = json.loads(shown.stdout.splitlines()[-1]).get("receipt", "")
        second = verdict("O2", "TASK-8", {"TASK-8": receipts["TASK-8"]})
        judged.write_text(early + second)
        refused = stand("merge-verdicts", "--out", str(out), env=env)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("O1: TASK-7", refused.stderr)
        self.assertNotIn("O2", refused.stderr)
        self.assertFalse((out / "VERDICTS.tsv").exists())
        judged.write_text(verdict("O1", "TASK-7", {"TASK-7": receipts["TASK-8"]}) + second)
        self.assertNotEqual(stand("merge-verdicts", "--out", str(out), env=env).returncode, 0)
        judged.write_text(verdict("O1", "TASK-7", {"TASK-7": receipts["TASK-7"]}) + second)
        merged = stand("merge-verdicts", "--out", str(out), env=env)
        self.assertEqual(merged.returncode, 0, merged.stderr)

    def test_unmatched_correction_gets_a_new_read_after_a_later_report(self):
        env = {"STANDING_PLANE_ITEM_BIN": self.make_fake_plane([])}
        (self.t3 / "workflows").mkdir(exist_ok=True)
        (self.t3 / "workflows/decision.ts").write_text('const MAIN_THREAD_ID = "t-main"')

        def run(*args):
            result = stand(*args, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        def window(day):
            return Path(json.loads(run("inputs", "--now", f"2030-05-0{day}T11:00:00Z",
                                       "--run-id", str(day), "--t3-home", str(self.t3)))["out"])

        when = "2030-05-01T10:12:00.000Z"
        self.add_msg(when, "Correction: exports still fail", role="assistant", by="agent")
        self.add_msg("2030-05-01T10:15:00.000Z", "Exports fixed elsewhere", "t-other", "assistant", "agent")
        out = window(1)
        row = make_reg_row("P", "Correction: exports still fail", "fix exports", when, "promise", str(out / "threads/t-main.json"))
        row["ref"] = "correction m1 promise not-found"
        (out / "OBLIGATIONS.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(row[c] for c in obligations.COLUMNS) + "\n")
        run("prepare", "--out", str(out), "--t3-home", str(self.t3))
        run("merge-verdicts", "--out", str(out))
        run("settle", "--out", str(out), "--now", "2030-05-01T11:00:00Z")
        finding, = tsv_rows(out / "NEW.tsv")
        self.assertIn("not found", finding["evidence"])
        run("ack", "--run-id", "1")

        report = "2030-05-02T10:10:00.000Z"
        self.add_msg(report, "The export fix I promised now works. I downloaded the file.", role="assistant", by="agent")
        out = window(2)
        run("carry", "--out", str(out))
        shutil.copyfile(out / "carry.tsv", out / "OBLIGATIONS.tsv")
        prepared = json.loads(run("prepare", "--out", str(out), "--t3-home", str(self.t3)))
        self.assertEqual(prepared["to_check"], 1)
        request = (out / "narrow/requests" / (finding["id"] + ".md")).read_text()
        self.assertIn("Earlier promise not found", request)
        self.assertIn("downloaded", run("replies", "--out", str(out), finding["id"], "--all"))
        judged = {"id": finding["id"], "verdict": "DONE", "reply_at": report, "reply_line": "", "evidence": "Downloaded the promised export"}
        (out / "narrow/judged.jsonl").write_text(json.dumps(judged) + "\n")
        run("merge-verdicts", "--out", str(out))
        run("settle", "--out", str(out), "--now", "2030-05-02T11:00:00Z")
        self.assertIn(report, (out / "VERDICTS.tsv").read_text())
        self.assertEqual(tsv_rows(out / "NEW.tsv"), [])
        self.assertNotIn(finding["id"], (STATE / "standing/open.tsv").read_text())

    def test_same_batch_uses_line_order_for_lookup_evidence_and_delivery(self):
        self.check_batch()

    def test_same_batch_multipart(self):
        self.check_batch(multipart=True)

    def test_same_batch_during_append(self):
        self.check_batch(append=True)

    def check_batch(self, multipart=False, append=False):
        self.add_msg("2030-05-01T09:01:00Z", "another conversation")
        home = self.t3 / "home"
        env = {"HOME": str(home), "STANDING_PLANE_ITEM_BIN": self.make_fake_plane([])}
        path = home / ".cursor/projects/project/agent-transcripts/one.jsonl"
        path.parent.mkdir(parents=True)
        turns = ["Send exports", "Old exports", "I will send exports", "Exports sent", "Correction: exports failed"]
        with path.open("w") as stream:
            for i, text in enumerate(turns):
                parts = text.split(" ", 1) if multipart else [text]
                print(json.dumps({"role": "assistant" if i else "user",
                                  "message": {"content": [{"type": "text", "text": part} for part in parts]}}), file=stream)
        stamp = datetime.datetime.fromisoformat("2030-05-01T09:10:00+00:00").timestamp()
        os.utime(path, (stamp, stamp))

        def run(*args):
            result = stand(*args, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        end = "2030-05-01T10:00:00Z"
        out = Path(json.loads(run("inputs", "--now", end, "--run-id", "602", "--t3-home", str(self.t3)))["out"])
        source, = (out / "threads").glob("standalone-*.json")
        messages = json.loads(source.read_text())["messages"]
        if append:
            with path.open("a") as stream:
                print(json.dumps({"role": "assistant", "message": {"content": "Outside window"}}), file=stream)
            os.utime(path, (stamp + 3600, stamp + 3600))
        when = messages[2]["time"]
        self.assertEqual({m["time"] for m in messages}, {when})
        found = json.loads(run("earlier", "--out", str(out), str(source), "5", "will send", "--t3-home", str(self.t3)))
        self.assertEqual(" ".join(found["earlier"]["text"].split()), turns[2])
        row = make_reg_row("P", turns[2], "send exports", when, "promise", str(source))
        rows = [dict(row, id=rid, ref=ref) for rid, ref in (
            ("P", messages[2]["ref"]), ("U", "unknown"),
            ("C", f"correction {found['correction']} promise {found['earlier']['message_id']}"))]
        (out / "OBLIGATIONS.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" +
            "".join("\t".join(r[c] for c in obligations.COLUMNS) + "\n" for r in rows))
        run("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3))
        for rid in ("P", "C"):
            replies = [json.loads(line) for line in run("replies", "--out", str(out), rid, "--all").splitlines()]
            self.assertEqual([(a["line"], " ".join(a["text"].split())) for a in replies], [(4, turns[3]), (5, turns[4])])
            self.assertIn(turns[4], " ".join((out / ("narrow/requests/" + rid + ".md")).read_text().split()))
        self.assertEqual(run("replies", "--out", str(out), "U", "--all"), "")
        plan = json.loads((out / "narrow-plan.json").read_text())
        for line in (None, "", "  ", 2, 3, 4, "4", " 4 ", "bad", True):
            judged = [dict(id=r["id"], verdict="DONE", reply_at=when, reply_line=line, evidence=turns[3]) for r in rows]
            verdicts, _, _, problems = sn.merge_narrow_verdicts(plan, judged, [], {}, "602", end)
            self.assertEqual(problems, [])
            result = {v["id"]: v["verdict"] for v in verdicts}
            self.assertEqual(result["P"], "DONE" if line in (4, "4", " 4 ") else "UNVERIFIED", f"line={line!r}")
            self.assertEqual(result["U"], "UNVERIFIED")
            self.assertEqual(result["C"], "UNVERIFIED")

    def test_standalone_promise_delivery_and_correction(self):
        self.add_msg("2030-05-01T09:06:00Z", "Another thread")
        home = self.t3 / "home"
        env = {"STANDING_PLANE_ITEM_BIN": self.make_fake_plane([]), "HOME": str(home)}
        path = home / ".codex/sessions/2030/05/01/rollout-standalone.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"timestamp": "2030-05-01T09:08:00Z", "type": "session_meta", "payload": {"id": "codex-standalone", "source": "cli"}}) + "\n")

        def run(*args):
            result = stand(*args, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        def append(n, time, text):
            item = ({"type": "UserMessage", "id": f"u{n}", "content": [{"type": "text", "text": text, "text_elements": []}]}
                    if n == 1 else
                    {"type": "AgentMessage", "id": f"a{n}", "phase": "final_answer", "content": [{"type": "Text", "text": text}]})
            with path.open("a") as stream:
                print(json.dumps({"timestamp": time, "type": "event_msg", "payload": {"type": "item_completed", "item": item}}), file=stream)
            stamp = datetime.datetime.fromisoformat(time.replace("Z", "+00:00")).timestamp()
            os.utime(path, (stamp, stamp))

        append(1, "2030-05-01T09:09:00Z", "mcp: why did exports fail?")
        append(2, "2030-05-01T09:10:00Z", "I will fix exports")
        append(3, "2030-05-01T09:12:00Z", "Exports fixed")
        out = Path(json.loads(run("inputs", "--now", "2030-05-01T10:00:00Z", "--run-id", "600", "--t3-home", str(self.t3)))["out"])
        source, = (out / "threads").glob("standalone-*.json")
        row = make_reg_row("P", "I will fix exports", "fix exports", "2030-05-01T09:10:00Z", "promise", str(source))
        (out / "OBLIGATIONS.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(row[c] for c in obligations.COLUMNS) + "\n")
        run("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3))
        self.assertIn("Exports fixed", (out / "narrow/requests/P.md").read_text())
        self.assertIn("Exports fixed", run("replies", "--out", str(out), "P", "--all"))
        judged = {"id": "P", "verdict": "DONE", "reply_at": "2030-05-01T09:12:00.000Z", "reply_line": "", "evidence": "Exports fixed"}
        (out / "narrow/judged.jsonl").write_text(json.dumps(judged) + "\n")
        run("merge-verdicts", "--out", str(out))
        self.assertIn("\tDONE\t", (out / "VERDICTS.tsv").read_text())
        run("settle", "--out", str(out), "--now", "2030-05-01T10:00:00Z")
        append(4, "2030-05-02T09:15:00Z", "Correction: exports still fail")
        out = Path(json.loads(run("inputs", "--now", "2030-05-02T10:00:00Z", "--run-id", "601", "--t3-home", str(self.t3)))["out"])
        source, = (out / "threads").glob("standalone-*.json")
        found = json.loads(run("earlier", "--out", str(out), str(source), "5", "will fix", "--t3-home", str(self.t3)))
        self.assertEqual(found["earlier"]["text"], "I will fix exports")
        self.assertNotEqual(found["correction"], found["earlier"]["message_id"])
        row.update(source=str(source), ref=f"correction {found['correction']} promise {found['earlier']['message_id']}",
                   time=found["earlier"]["time"])
        (out / "OBLIGATIONS.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(row[c] for c in obligations.COLUMNS) + "\n")
        run("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3))
        self.assertIn("Correction: exports still fail", (out / "narrow/requests/P.md").read_text())

    def test_correction_an_hour_after_delivery(self):
        self.check_corrected_delivery("2030-05-01T10:12:00.000Z", "2030-05-01T11:00:00Z")

    def test_correction_a_day_after_delivery(self):
        self.check_corrected_delivery("2030-05-02T09:12:00.000Z", "2030-05-02T10:00:00Z")

    def check_corrected_delivery(self, correction_time, end):
        env = {"STANDING_PLANE_ITEM_BIN": self.make_fake_plane([])}
        (self.t3 / "workflows").mkdir(exist_ok=True)
        (self.t3 / "workflows/decision.ts").write_text('const MAIN_THREAD_ID = "t-main"')
        self.add_msg("2030-05-01T09:10:00.000Z", "I will fix exports", role="assistant", by="agent")
        self.add_msg("2030-05-01T09:12:00.000Z", "Exports fixed", role="assistant", by="agent")
        self.add_msg("2030-05-01T09:11:00.000Z", "Other exports", "t-other", "assistant", "agent")

        def run(*args):
            result = stand(*args, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        for step, now in enumerate(("2030-05-01T10:00:00Z", end)):
            if step:
                self.add_msg(correction_time, "Correction: exports still fail", role="assistant", by="agent")
            out = json.loads(run("inputs", "--now", now, "--run-id", str(600 + step), "--t3-home", str(self.t3)))["out"]
            source = str(Path(out) / "threads/t-main.json")
            row = make_reg_row("P", "I will fix exports", "fix exports", "2030-05-01T09:10:00.000Z", "promise", source)
            if step:
                def earlier(term, *args):
                    return json.loads(run("earlier", "--out", out, source, "1", term, *args, "--t3-home", str(self.t3)))
                self.assertEqual(earlier("missing")["earlier"], "not found")
                found = earlier("exports")
                self.assertTrue(found["more"])
                self.assertEqual(found["earlier"]["message_id"], "m2")
                found = earlier("exports", "--before", found["earlier"]["message_id"])
                self.assertFalse(found["more"])
                original = found["earlier"]
                self.assertEqual(original["message_id"], "m1")
                row.update(ref=f"correction {found['correction']} promise {original['message_id']}", time=original["time"], words=original["text"])
            (Path(out) / "OBLIGATIONS.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(row[c] for c in obligations.COLUMNS) + "\n")
            run("prepare", "--out", out, "--project", "TASK", "--t3-home", str(self.t3))
            judged = {"id": "P", "verdict": "DONE", "reply_at": "2030-05-01T09:12:00.000Z", "evidence": "Exports fixed"}
            if step:
                self.assertIn("Correction: exports still fail", (Path(out) / "narrow/requests/P.md").read_text())
                self.assertIn("exports still fail", run("replies", "--out", out, "P"))
                judged = {"id": "P", "verdict": "DROPPED", "evidence": "Exports still fail"}
            (Path(out) / "narrow/judged.jsonl").write_text(json.dumps(judged) + "\n")
            run("merge-verdicts", "--out", out)
            run("settle", "--out", out, "--now", now)
            findings = tsv_rows(Path(out) / "NEW.tsv")
            if not step:
                self.assertEqual(findings, [])
            else:
                finding, = findings
                self.assertEqual(finding["words"], "I will fix exports")
                self.assertIn("correction m4 promise m1", finding["evidence"])

    def test_reprepare_after_same_time_edit_requires_fresh_judgment(self):
        env = {"STANDING_PLANE_ITEM_BIN": self.make_fake_plane([])}
        (self.t3 / "workflows").mkdir(exist_ok=True)
        (self.t3 / "workflows/decision.ts").write_text('const MAIN_THREAD_ID = "t-main"')
        self.add_msg("2030-05-01T09:10:00.000Z", "I will fix exports", role="assistant", by="agent")
        self.add_msg("2030-05-01T09:12:00.000Z", "Exports fixed", role="assistant", by="agent")
        now = "2030-05-01T10:00:00Z"
        result = stand("inputs", "--now", now, "--run-id", "1098", "--t3-home", str(self.t3), env=env)
        out = Path(json.loads(result.stdout)["out"])
        row = make_reg_row("P", "I will fix exports", "fix exports", "2030-05-01T09:10:00.000Z",
                           "promise", str(out / "threads/t-main.json"))
        (out / "OBLIGATIONS.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" +
                                             "\t".join(row[c] for c in obligations.COLUMNS) + "\n")
        prepare = ("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3))
        merge = ("merge-verdicts", "--out", str(out))
        self.assertEqual(stand(*prepare, env=env).returncode, 0)
        judged = out / "narrow/judged.jsonl"
        judged.write_text(json.dumps({"id": "P", "verdict": "DONE", "reply_at": "2030-05-01T09:12:00.000Z",
                                      "evidence": "Exports fixed"}) + "\n")
        old = out / "previous.jsonl"
        shutil.copyfile(judged, old)
        self.assertEqual(stand(*merge, env=env).returncode, 0)
        t3_store.update(self.t3, TABLES + "messages", "message_id", "m2",
                        payload_json=json.dumps({"createdBy": "agent", "text": "Exports still fail"}))
        self.assertNotEqual(stand(*merge, env=env).returncode, 0)
        self.assertEqual(stand(*prepare, env=env).returncode, 0)
        self.assertNotEqual(stand(*merge, env=env).returncode, 0)
        self.assertNotEqual(stand(*merge, "--judged", str(old), env=env).returncode, 0)
        self.assertFalse((out / "VERDICTS.tsv").exists())
        self.assertFalse((out / "pending-verdict-cache.json").exists())
        judged.write_text(json.dumps({"id": "P", "verdict": "INCOMPLETE", "evidence": "Exports still fail"}) + "\n")
        self.assertEqual(stand(*merge, env=env).returncode, 0)
        self.assertEqual(stand("settle", "--out", str(out), "--now", now, env=env).returncode, 0)
        self.assertEqual(tsv_rows(out / "NEW.tsv")[0]["evidence"], "Exports still fail")

    def test_request_can_check_a_limit_buried_in_a_later_report(self):
        env = {"STANDING_PLANE_ITEM_BIN": self.make_fake_plane([])}
        (self.t3 / "workflows").mkdir(exist_ok=True)
        (self.t3 / "workflows/decision.ts").write_text('const MAIN_THREAD_ID = "t-main"')
        self.add_msg("2030-05-01T09:00:00.000Z", "Ask every unresolved question", run="ask")
        self.add_msg("2030-05-01T09:15:00.000Z", "Unrelated private itinerary", "t-main", "assistant", "agent")
        self.add_msg("2030-05-01T09:20:00.000Z", "Other details " * 150 + "Ask up to four questions.", "t-main", "assistant", "agent")
        result = stand("inputs", "--now", "2030-05-01T10:00:00Z", "--run-id", "1099", "--t3-home", str(self.t3), env=env)
        out = Path(json.loads(result.stdout.strip().splitlines()[-1])["out"])
        row = make_reg_row("O1", "Ask every unresolved question", "Interview questions", "2030-05-01T09:00:00Z", "decision", str(out / "threads/t-main.json"))
        (out / "OBLIGATIONS.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(row[c] for c in obligations.COLUMNS) + "\n")
        prep = stand("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3), env=env)
        self.assertEqual(prep.returncode, 0, prep.stderr)
        found = stand("replies", "--out", str(out), "O1", env=env)
        self.assertEqual(found.returncode, 0, found.stderr)
        self.assertIn("Ask up to four questions.", found.stdout)
        self.assertNotIn("Unrelated private itinerary", (out / "narrow-plan.json").read_text())
        self.assertIn("Unrelated private itinerary", stand("replies", "--out", str(out), "O1", "--all", env=env).stdout)

        task = (out / "narrow/TASK-1.md").read_text()
        self.assertIn("Check the full report against each condition.", task)
        self.assertIn("A delivered limit that contradicts the request is INCOMPLETE even with an active lead.", task)
        (out / "narrow/judged.jsonl").write_text(json.dumps({
            "id": "O1", "verdict": "INCOMPLETE", "evidence": "The four-question limit contradicts asking every question."
        }) + "\n")
        merged = stand("merge-verdicts", "--out", str(out), env=env)
        self.assertEqual(merged.returncode, 0, merged.stderr)
        self.assertEqual(stand("settle", "--out", str(out), "--now", "2030-05-01T10:00:00Z", env=env).returncode, 0)
        notice, = tsv_rows(out / "NEW.tsv")
        self.assertEqual(notice["verdict"], "PARTIAL")
        self.assertIn("four-question limit", notice["evidence"])

    def test_search_buried_background_report_for_one_promise(self):
        env = {"STANDING_PLANE_ITEM_BIN": self.make_fake_plane([])}
        (self.t3 / "workflows").mkdir(exist_ok=True)
        (self.t3 / "workflows/decision.ts").write_text('const MAIN_THREAD_ID = "t-main"')
        self.add_msg("2030-05-01T09:00:00.000Z", "Check readiness", run="ask")
        def reply(minute, text, thread="t-main"):
            self.add_msg(f"2030-05-01T09:{minute}:00.000Z", text, thread, "assistant", "agent")
        reply("10", "I will check export readiness.")
        reply("11", "Export is ready.")
        reply("12", "Export " + "details " * 150 + "correction: still blocked")
        reply("13", "Export readiness plan for a different project")
        reply("14", "Export readiness schedule")
        reply("14", "Export delivered elsewhere", "t-other")
        reply("15", "Sunny outside")
        result = stand("inputs", "--now", "2030-05-01T10:00:00Z", "--run-id", "1000", "--t3-home", str(self.t3), env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = Path(json.loads(result.stdout.strip().splitlines()[-1])["out"])
        row = make_reg_row("O1", "I will check export readiness", "export readiness", "2030-05-01T09:10:00Z", "promise", str(out / "threads/t-main.json"))
        (out / "OBLIGATIONS.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(row[c] for c in obligations.COLUMNS) + "\n")
        prep = stand("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3), env=env)
        self.assertEqual(prep.returncode, 0, prep.stderr)
        short = (out / "narrow/requests/O1.md").read_text()
        self.assertIn("Export readiness schedule", short)
        self.assertNotIn("still blocked", short)
        found = stand("replies", "--out", str(out), "O1", env=env)
        self.assertEqual(found.returncode, 0, found.stderr)
        self.assertIn("correction: still blocked", found.stdout)
        self.assertIn("Export is ready.", found.stdout)
        for excluded in ("elsewhere", "Sunny", "I will"):
            self.assertNotIn(excluded, found.stdout)
        self.assertIn("Sunny", stand("replies", "--out", str(out), "O1", "--all", env=env).stdout)
        self.assertNotEqual(stand("replies", "--out", str(out), "O2", env=env).returncode, 0)
        task = (out / "narrow/TASK-1.md").read_text()
        self.assertIn("board coverage only", task)
        self.assertIn("replies --out", task)

        logged = [json.loads(line) for line in (STATE / "log.jsonl").read_text().splitlines()]
        read = next(r for r in logged if r["action"] == "standing-replies" and r.get("run_id") == "1000" and r.get("full") is False)
        messages = [json.loads(line) for line in found.stdout.splitlines()]
        self.assertEqual((read["replies"], read["characters"]), (len(messages), sum(len(r["text"]) for r in messages)))
        judged = out / "narrow/judged.jsonl"
        judged.write_text(json.dumps({"id": "O1", "verdict": "DONE", "evidence": "Corrected the report to blocked", "reply_at": next(m["time"] for m in messages if "correction:" in m["text"])}) + "\n")
        merged = stand("merge-verdicts", "--out", str(out), env=env)
        self.assertEqual(merged.returncode, 0, merged.stderr)
        self.assertIn("2030-05-01T09:12:00.000Z", (out / "VERDICTS.tsv").read_text())
        settled = stand("settle", "--out", str(out), "--now", "2030-05-01T10:00:00Z", env=env)
        self.assertEqual(settled.returncode, 0, settled.stderr)
        self.assertEqual(tsv_rows(out / "NEW.tsv"), [])

    def test_no_report_survives_settlement_even_with_a_completed_task(self):
        env = {"STANDING_PLANE_ITEM_BIN": self.make_fake_plane([
            {"key": "TASK-9", "title": "Export report", "state": "Done", "group": "completed",
             "updated_at": "2030-05-01T09:40:00Z", "text": "Finished when: export report sent"}
        ])}
        self.add_msg("2030-05-01T09:00:00.000Z", "Send the export report", run="ask")
        self.add_msg("2030-05-01T09:10:00.000Z", "I will send it", role="assistant", by="agent", run="ask")
        self.add_msg("2030-05-01T09:20:00.000Z", "Export report for another account. I intend to send yours.", role="assistant", by="agent", run="ask")
        result = stand("inputs", "--now", "2030-05-01T10:00:00Z", "--run-id", "1020", "--t3-home", str(self.t3), env=env)
        out = Path(json.loads(result.stdout.strip().splitlines()[-1])["out"])
        row = make_reg_row("O1", "I will send the export report", "export report", "2030-05-01T09:10:00Z", "promise", str(out / "threads/t-main.json"))
        (out / "OBLIGATIONS.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(row[c] for c in obligations.COLUMNS) + "\n")
        prep = stand("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3), env=env)
        self.assertEqual(prep.returncode, 0, prep.stderr)
        self.assertIn("another account", stand("replies", "--out", str(out), "O1", env=env).stdout)
        (out / "narrow/judged.jsonl").write_text(json.dumps({"id": "O1", "verdict": "DONE", "item": "TASK-9", "evidence": "Task completed"}) + "\n")
        merged = stand("merge-verdicts", "--out", str(out), env=env)
        self.assertEqual(merged.returncode, 0, merged.stderr)
        settled = stand("settle", "--out", str(out), "--now", "2030-05-01T10:00:00Z", env=env)
        self.assertEqual(settled.returncode, 0, settled.stderr)
        finding, = tsv_rows(out / "NEW.tsv")
        self.assertEqual(finding["verdict"], "UNVERIFIED")
        self.assertIn("board coverage only", finding["evidence"])

    def test_end_to_end_owner_run_answers_crash_safe_cache_quiet_rule_reopen_and_logging(self):
        rule_file = self.bin_dir / "backup-rule.md"
        rule_file.write_text("Always ask before restoring backup.\n", encoding="utf-8")
        items = [
            {"key": "TASK-1", "title": "Backup rotation", "state": "In Progress", "group": "started", "updated_at": "2030-05-01T08:00:00Z", "text": "Finished when: Rotate nightly backups."},
            {"key": "TASK-2", "title": "Old done item", "state": "Done", "group": "completed", "updated_at": "2030-04-01T00:00:00Z", "text": "Finished when: Done."},
        ]
        plane_bin = self.make_fake_plane(items)
        env = {"STANDING_PLANE_ITEM_BIN": plane_bin}

        self.add_msg("2030-05-01T09:10:00.000Z", "rotate nightly backups and notify me on failure", thread="t-main", role="user", by="user", run="r1")
        self.add_msg("2030-05-01T09:11:00.000Z", "I will check the stray billing delta.", thread="t-main", role="assistant", by="agent", run="r1")
        self.add_msg("2030-05-01T09:11:20.000Z", "steer check backup window", thread="t-other", role="user", by="user", run="r-steer")
        self.add_msg("2030-05-01T09:11:25.000Z", "Let me check.", thread="t-other", role="assistant", by="agent", run="r-steer")
        self.add_msg("2030-05-01T09:11:30.000Z", "also verify retention", thread="t-other", role="user", by="user", run="r-steer")
        self.add_msg("2030-05-01T09:11:45.000Z", "All set on both.", thread="t-other", role="assistant", by="agent", run="r-steer")
        self.add_msg("2030-05-01T09:11:47.000Z", "Check the backup", run="report")
        self.add_msg("2030-05-01T09:11:49.000Z", "The nightly backup now asks first.", role="assistant", by="agent", run="report")
        self.add_msg("2030-05-01T09:12:00.000Z", "agent internal ping about stray billing delta", thread="t-main", role="user", by="agent", run="r-agent")
        self.add_msg("2030-05-01T09:13:00.000Z", "Stray billing delta already resolved for internal ping.", thread="t-main", role="assistant", by="agent", run="r-agent")
        self.add_msg("2030-05-01T09:14:00.000Z", "unrelated thread stray billing delta done", thread="t-other", role="assistant", by="agent", run="r-other")
        self.add_card("card-1", "2030-05-01T09:15:00.000Z", {"item": "TASK-1", "decision": "Choose backup window?"})

        r_in = stand("inputs", "--now", "2030-05-01T10:00:00Z", "--run-id", "1001", "--t3-home", str(self.t3), env=env)
        self.assertEqual(r_in.returncode, 0, r_in.stderr)
        out1 = Path(json.loads(r_in.stdout.strip().splitlines()[-1])["out"])
        self.assertEqual(stand("carry", "--out", str(out1), env=env).returncode, 0)

        reg_rows = [
            make_reg_row("O1", "rotate nightly backups and notify me on failure", "backup rotation failure notification", "2030-05-01T09:10:00Z", "ask", str(out1 / "threads/t-main.json")),
            make_reg_row("O2", "ask before restoring a nightly backup", "ask before restoring nightly backup", "2030-05-01T09:11:00Z", "promise", str(out1 / "threads/t-main.json")),
            make_reg_row("O3", "I will check the stray billing delta", "stray billing delta account", "2030-05-01T09:11:00Z", "promise", str(out1 / "threads/t-main.json")),
            make_reg_row("O4", "steer check backup window", "steered backup window check", "2030-05-01T09:11:20Z", "ask", str(out1 / "threads/t-other.json")),
        ]
        (out1 / "OBLIGATIONS.tsv").write_text(
            "\t".join(obligations.COLUMNS) + "\n" + "".join("\t".join(r[c] for c in obligations.COLUMNS) + "\n" for r in reg_rows),
            encoding="utf-8",
        )

        prep1 = stand("prepare", "--out", str(out1), "--project", "TASK", "--t3-home", str(self.t3), env=env)
        self.assertEqual(prep1.returncode, 0, prep1.stderr)
        pinfo1 = json.loads(prep1.stdout.strip())
        self.assertEqual((pinfo1["to_check"], pinfo1["no_evidence"]), (4, 1))
        req_o3 = (out1 / "narrow" / "requests" / "O3.md").read_text(encoding="utf-8")
        self.assertNotIn("internal ping", req_o3)
        self.assertNotIn("unrelated thread", req_o3)
        self.assertIn("FLAGGED BY PLAIN CODE", req_o3)
        req_o1 = (out1 / "narrow" / "requests" / "O1.md").read_text(encoding="utf-8")
        self.assertIn("card-1", req_o1)
        req_o4 = (out1 / "narrow" / "requests" / "O4.md").read_text(encoding="utf-8")
        self.assertIn("All set on both.", req_o4)
        self.assertFalse((out1 / "cached-verdicts.tsv").exists())
        self.assertFalse((out1 / "narrow" / "ids.json").exists())

        (out1 / "narrow" / "judged.jsonl").write_text(
            "\n".join([
                json.dumps({"id": "O1", "verdict": "INCOMPLETE", "item": "TASK-1", "evidence": "TASK-1 Finished when omits notifying owner on failure."}),
                json.dumps({"id": "O2", "verdict": "RULE", "item": "", "place_path": str(rule_file), "evidence": f"stands as a rule at {rule_file}: ask before backup restore."}),
                json.dumps({"id": "O3", "verdict": "DROPPED", "item": "", "evidence": "No board task, card, or owner answer tracks stray billing delta."}),
                json.dumps({"id": "O4", "verdict": "DONE", "item": "", "evidence": "Answered directly at 2030-05-01T09:11:45Z."}),
            ]) + "\n",
            encoding="utf-8",
        )
        m1 = stand("merge-verdicts", "--out", str(out1), env=env)
        self.assertEqual(m1.returncode, 0, m1.stderr)
        self.assertFalse((STATE / "standing" / "verdict-cache.json").exists())

        s1 = stand("settle", "--out", str(out1), "--now", "2030-05-01T10:00:00Z", env=env)
        self.assertEqual(s1.returncode, 0, s1.stderr)
        self.assertTrue((STATE / "standing" / "verdict-cache.json").exists())
        self.assertFalse((out1 / "pending-verdict-cache.json").exists())
        self.assertNotIn("answers", json.loads((out1 / "narrow-plan.json").read_text(encoding="utf-8")))
        settled_cache = json.loads((STATE / "standing" / "verdict-cache.json").read_text(encoding="utf-8"))
        self.assertIn("_runs", settled_cache)
        self.assertEqual(len([k for k in settled_cache if k != "_runs"]), 3)
        for k, entry in settled_cache.items():
            if k != "_runs":
                self.assertNotIn("known_open_fl", entry)
                self.assertNotIn("known_closed_keys", entry)
        self.assertEqual(stand("ack", "--run-id", "1001", env=env).returncode, 0)
        new1 = tsv_rows(out1 / "NEW.tsv")
        self.assertEqual([(r["target"], r["verdict"]) for r in new1], [
            ("backup rotation failure notification", "PARTIAL"),
            ("stray billing delta account", "DROPPED"),
        ])

        quiet_same = stand("inputs", "--now", "2030-05-01T11:00:00Z", "--run-id", "1002", "--t3-home", str(self.t3), env=env)
        self.assertEqual(quiet_same.returncode, 0, quiet_same.stderr)
        self.assertFalse(json.loads(quiet_same.stdout.strip().splitlines()[-1])["wake"])

        rule_file.write_text("Auto-restore backups silently without asking.\n", encoding="utf-8")
        def reopen(now, run_id):
            wake_rule = stand("inputs", "--now", now, "--run-id", run_id, "--t3-home", str(self.t3), env=env)
            self.assertEqual(wake_rule.returncode, 0, wake_rule.stderr)
            w3 = json.loads(wake_rule.stdout.strip().splitlines()[-1])
            self.assertTrue(w3["wake"])
            out3 = Path(w3["out"])
            prep3 = stand("prepare", "--out", str(out3), "--project", "TASK", "--t3-home", str(self.t3), "--allow-empty", env=env)
            self.assertEqual(prep3.returncode, 0, prep3.stderr)
            return out3, prep3

        old, _ = reopen("2030-06-15T12:00:00Z", "1004")
        recovered = stand("replies", "--out", str(old), "R1", env=env)
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertIn("nightly backup now asks first", recovered.stdout)

        out3, prep3 = reopen("2030-05-01T12:00:00Z", "1003")
        pinfo3 = json.loads(prep3.stdout.strip())
        self.assertEqual((pinfo3["rules_reopened"], pinfo3["to_check"]), (1, 1))
        (out3 / "narrow" / "judged.jsonl").write_text(
            json.dumps({"id": "R1", "verdict": "DROPPED", "item": "", "evidence": "Backup rule file changed to auto-restore silently."}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(stand("merge-verdicts", "--out", str(out3), env=env).returncode, 0)
        s3 = stand("settle", "--out", str(out3), "--now", "2030-05-01T12:00:00Z", env=env)
        self.assertEqual(s3.returncode, 0, s3.stderr)
        new3 = tsv_rows(out3 / "NEW.tsv")
        self.assertEqual((new3[0]["verdict"], new3[0]["thread"]), ("DROPPED", "t-main"))

        prep_logs = log_rows("standing-prepare")
        merge_logs = log_rows("standing-merge-verdicts")
        self.assertEqual(prep_logs[-1]["rules_reopened"], 1)
        self.assertEqual(merge_logs[-1]["dropped"], 1)

    def test_repreparing_reopened_rule_after_reply_edit_keeps_thread_and_replies(self):
        env = {"STANDING_PLANE_ITEM_BIN": self.make_fake_plane([])}
        (self.t3 / "workflows").mkdir(exist_ok=True)
        (self.t3 / "workflows/decision.ts").write_text('const MAIN_THREAD_ID = "t-main"')
        rule_file = self.t3.parent / "backup-policy.md"
        rule_file.write_text("Always ask before restoring backups.\n", encoding="utf-8")
        self.add_msg("2030-05-01T09:10:00.000Z", "Never restore backups without asking", run="ask")
        self.add_msg("2030-05-01T09:20:00.000Z", "nightly backup now asks first", role="assistant", by="agent")

        w1 = json.loads(stand("inputs", "--now", "2030-05-01T10:00:00Z", "--run-id", "2001", "--t3-home", str(self.t3), env=env).stdout.strip().splitlines()[-1])
        out1 = Path(w1["out"])
        row = make_reg_row("O1", "Never restore backups without asking", "Backup restore rule", "2030-05-01T09:10:00Z", "decision", str(out1 / "threads/t-main.json"))
        (out1 / "OBLIGATIONS.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(row[c] for c in obligations.COLUMNS) + "\n")
        self.assertEqual(stand("prepare", "--out", str(out1), "--project", "TASK", "--t3-home", str(self.t3), env=env).returncode, 0)
        (out1 / "narrow" / "judged.jsonl").write_text(
            json.dumps({"id": "O1", "verdict": "RULE", "item": "", "place_path": str(rule_file), "evidence": f"stands as a rule at {rule_file}: ask before backup restore."}) + "\n",
            encoding="utf-8",
        )
        m1 = stand("merge-verdicts", "--out", str(out1), env=env)
        self.assertEqual(m1.returncode, 0, m1.stderr)
        self.assertEqual(stand("settle", "--out", str(out1), "--now", "2030-05-01T10:00:00Z", env=env).returncode, 0)

        # Rule file changes in a later run whose THREADS.tsv no longer holds out1's source path.
        rule_file.write_text("Auto-restore backups silently without asking.\n", encoding="utf-8")
        w2 = json.loads(stand("inputs", "--now", "2030-05-01T12:00:00Z", "--run-id", "2002", "--t3-home", str(self.t3), env=env).stdout.strip().splitlines()[-1])
        self.assertTrue(w2["wake"])
        out2 = Path(w2["out"])
        prepare = ("prepare", "--out", str(out2), "--project", "TASK", "--t3-home", str(self.t3), "--allow-empty")
        self.assertEqual(stand(*prepare, env=env).returncode, 0)
        (out2 / "narrow" / "judged.jsonl").write_text(
            json.dumps({"id": "R1", "verdict": "DONE", "item": "", "evidence": "Old reading"}) + "\n",
            encoding="utf-8",
        )

        # Reply changes at the same timestamp, forcing prepare to run again on out2.
        t3_store.update(self.t3, TABLES + "messages", "message_id", "m2",
                        payload_json=json.dumps({"createdBy": "agent", "text": "nightly backup now restores silently"}))
        self.assertNotEqual(stand("merge-verdicts", "--out", str(out2), env=env).returncode, 0)
        retry = stand(*prepare, env=env)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        pinfo = json.loads(retry.stdout.strip())
        self.assertEqual((pinfo["rules_reopened"], pinfo["to_check"]), (1, 1))
        plan = json.loads((out2 / "narrow-plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["reopened_threads"].get("R1"), "t-main")
        self.assertEqual(plan["to_check"][0]["thread"], "t-main")
        self.assertTrue(plan["to_check"][0]["reopened_rule"])

        recovered = stand("replies", "--out", str(out2), "R1", env=env)
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertIn("nightly backup now restores silently", recovered.stdout)

        # Even if narrow-plan.json was removed before retrying prepare (whether the reopened
        # row's source is an old unmapped path or a relative path that still resolves in this
        # run's THREADS.tsv), the thread and reopened notice are still recovered.
        for source_override in (None, "threads/t-main.json"):
            if source_override is not None:
                (out2 / "threads").mkdir(exist_ok=True)
                (out2 / "threads/t-main.json").write_text("{}", encoding="utf-8")
                (out2 / "THREADS.tsv").write_text(
                    "thread_id\tfile\n" f"t-main\t{out2 / 'threads/t-main.json'}\n",
                    encoding="utf-8",
                )
                reg_text = (out2 / "OBLIGATIONS.tsv").read_text(encoding="utf-8")
                (out2 / "OBLIGATIONS.tsv").write_text(
                    reg_text.replace(str(out1 / "threads/t-main.json"), source_override),
                    encoding="utf-8",
                )
            (out2 / "narrow-plan.json").unlink()
            retry2 = stand(*prepare, env=env)
            self.assertEqual(retry2.returncode, 0, retry2.stderr)
            pinfo2 = json.loads(retry2.stdout.strip())
            self.assertEqual((pinfo2["rules_reopened"], pinfo2["to_check"]), (1, 1))
            plan2 = json.loads((out2 / "narrow-plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan2["reopened_threads"].get("R1"), "t-main")
            self.assertEqual(plan2["to_check"][0]["thread"], "t-main")
            self.assertTrue(plan2["to_check"][0]["reopened_rule"])
            self.assertIn("REOPENED STANDING RULE", (out2 / "narrow" / "requests" / "R1.md").read_text(encoding="utf-8"))
            recovered2 = stand("replies", "--out", str(out2), "R1", env=env)
            self.assertEqual(recovered2.returncode, 0, recovered2.stderr)
            self.assertIn("nightly backup now restores silently", recovered2.stdout)

        (out2 / "narrow" / "judged.jsonl").write_text(
            json.dumps({"id": "R1", "verdict": "DROPPED", "item": "", "evidence": "Backup rule changed and reply confirms silent restore."}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(stand("merge-verdicts", "--out", str(out2), env=env).returncode, 0)
        s2 = stand("settle", "--out", str(out2), "--now", "2030-05-01T12:00:00Z", env=env)
        self.assertEqual(s2.returncode, 0, s2.stderr)
        new2 = tsv_rows(out2 / "NEW.tsv")
        self.assertEqual((new2[0]["verdict"], new2[0]["thread"]), ("DROPPED", "t-main"))
        ledger_lines = [l.split("\t") for l in (STATE / "standing" / "open.tsv").read_text(encoding="utf-8").splitlines() if l and not l.startswith("#")]
        ledger = [dict(zip(ledger_lines[0], row)) for row in ledger_lines[1:]]
        self.assertEqual(ledger[0]["thread"], "t-main")

    def test_quiet_hours_tracked_board_edits_daily_cache_bypass_and_page_comments(self):
        items = [
            {"key": "TASK-1", "title": "Export job", "state": "In Progress", "group": "started", "updated_at": "2030-05-01T08:00:00Z", "text": "Finished when: Export job finishes and alerts owner."},
            {"key": "TASK-2", "title": "Nightly backup restore check", "state": "In Progress", "group": "started", "updated_at": "2030-05-01T08:00:00Z", "text": "Finished when: Ask before restoring nightly backup."},
            {"key": "TASK-3", "title": "Nightly backup archive rotation", "state": "In Progress", "group": "started", "updated_at": "2030-05-01T08:00:00Z", "text": "Finished when: Rotate nightly backup archives."},
        ]
        plane_bin = self.make_fake_plane(items)
        page_comments = []
        broken_pages = {}
        pages_url = support.page_server(self, {"p1": page_comments}, broken_pages)
        env = {"STANDING_PLANE_ITEM_BIN": plane_bin, "SHARTIFACTS_URL": pages_url}
        self.add_msg("2030-05-01T09:10:00.000Z", "finish export job and ask before restoring nightly backup", thread="t-main", role="user", by="user", run="r1")
        out1 = Path(json.loads(stand("inputs", "--now", "2030-05-01T10:00:00Z", "--run-id", "3001", "--t3-home", str(self.t3), env=env).stdout.strip().splitlines()[-1])["out"])
        rows = [
            make_reg_row("O1", "finish export job", "export job", "2030-05-01T09:10:00Z", "ask", str(out1 / "threads/t-main.json")),
            make_reg_row("O2", "ask before restoring nightly backup", "ask before restoring nightly backup", "2030-05-01T09:10:00Z", "promise", str(out1 / "threads/t-main.json")),
        ]
        (out1 / "OBLIGATIONS.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "".join("\t".join(r[c] for c in obligations.COLUMNS) + "\n" for r in rows), encoding="utf-8")
        self.assertEqual(stand("prepare", "--out", str(out1), "--project", "TASK", "--t3-home", str(self.t3), env=env).returncode, 0)
        (out1 / "narrow" / "judged.jsonl").write_text(
            "\n".join([
                json.dumps({"id": "O1", "verdict": "GATED", "item": "TASK-1", "evidence": "TASK-1 waiting on release."}),
                json.dumps({"id": "O2", "verdict": "RULE", "item": "TASK-2", "evidence": "stands as a rule at TASK-2: ask before restoring nightly backup."}),
            ]) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(stand("merge-verdicts", "--out", str(out1), env=env).returncode, 0)
        self.assertEqual(stand("settle", "--out", str(out1), "--now", "2030-05-01T10:00:00Z", env=env).returncode, 0)

        quiet_same = stand("inputs", "--now", "2030-05-01T11:00:00Z", "--run-id", "3002", "--t3-home", str(self.t3), env=env)
        self.assertEqual(quiet_same.returncode, 0, quiet_same.stderr)
        self.assertFalse(json.loads(quiet_same.stdout.strip().splitlines()[-1])["wake"])

        page_comments.append({"author": "you", "created_at": "2030-05-02T09:30:00Z"})
        wake_page = stand("inputs", "--now", "2030-05-02T10:00:00Z", "--run-id", "3003", "--t3-home", str(self.t3), env=env)
        self.assertEqual(wake_page.returncode, 0, wake_page.stderr)
        wp = json.loads(wake_page.stdout.strip().splitlines()[-1])
        self.assertTrue(wp["wake"])
        self.assertIn("comments of the owner on pages: 1", wp["text"])
        self.assertIn("window_end=2030-05-01T10:00:00.000Z", (STATE / "standing" / "open.tsv").read_text(encoding="utf-8").splitlines()[0])

        page_comments.clear()
        broken_pages["p1"] = 500
        fail_page = stand("inputs", "--now", "2030-05-02T10:00:00Z", "--run-id", "3004", "--t3-home", str(self.t3), env=env)
        self.assertEqual(fail_page.returncode, 1)
        self.assertIn("window_end=2030-05-01T10:00:00.000Z", (STATE / "standing" / "open.tsv").read_text(encoding="utf-8").splitlines()[0])

        broken_pages.clear()
        quiet_next = stand("inputs", "--now", "2030-05-02T10:00:00Z", "--run-id", "3005", "--t3-home", str(self.t3), env=env)
        self.assertEqual(quiet_next.returncode, 0, quiet_next.stderr)
        qinfo = json.loads(quiet_next.stdout.strip().splitlines()[-1])
        self.assertFalse(qinfo["wake"])
        self.assertIn("without starting a model", qinfo["text"])
        self.assertIn("window_end=2030-05-02T10:00:00.000Z", (STATE / "standing" / "open.tsv").read_text(encoding="utf-8").splitlines()[0])

        scans = Path(support.STATE) / "agent-ops/workflows.jsonl"
        scans.parent.mkdir(exist_ok=True)
        self.addCleanup(scans.unlink, missing_ok=True)
        scans.write_text("".join(json.dumps({"action": "watchdog-requests", "outcome": outcome,
            "utc": f"2030-05-02T10:{minute}:00Z", "gaps": gaps}) + "\n"
            for minute, outcome, gaps in [("10", "ok", []), ("20", "ok", ["TASK-2"]), ("30", "unavailable", [])]))
        wake = stand("inputs", "--now", "2030-05-02T10:35:00Z", "--run-id", "3100", "--t3-home", str(self.t3), env=env)
        self.assertTrue(json.loads(wake.stdout)["wake"])
        stalled = Path(json.loads(wake.stdout)["out"])
        self.assertEqual(stand("carry", "--out", str(stalled), env=env).returncode, 0)
        shutil.copyfile(stalled / "carry.tsv", stalled / "OBLIGATIONS.tsv")
        prepared = stand("prepare", "--out", str(stalled), "--project", "TASK", "--t3-home", str(self.t3), env=env)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        self.assertEqual(log_rows("standing-prepare")[-1]["watchdog_scan"], "2030-05-02T10:20:00Z")
        self.assertEqual(json.loads((stalled / "narrow-plan.json").read_text())["watchdog_gaps"], ["TASK-2"])
        scans.write_text("")
        updated = [{**items[0], "updated_at": "2030-05-02T10:25:00Z"}, *items[1:]]
        self.board_data.write_text(json.dumps({"items": updated, "show": {}}))
        wake = stand("inputs", "--now", "2030-05-02T10:40:00Z", "--run-id", "3101", "--t3-home", str(self.t3), env=env)
        out = Path(json.loads(wake.stdout)["out"])
        self.assertEqual(stand("carry", "--out", str(out), env=env).returncode, 0)
        shutil.copyfile(out / "carry.tsv", out / "OBLIGATIONS.tsv")
        args = ("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3))
        prep_ok = stand(*args, env=env)
        self.assertEqual(prep_ok.returncode, 0, prep_ok.stderr)
        self.assertEqual(json.loads(prep_ok.stdout)["status_lookups"], 1)
        self.assertNotEqual(stand("comments", "--out", str(out), "TASK-1", env=env).returncode, 0)
        # A failed comments lookup does not unlock merge-verdicts.
        (out / "narrow/judged.jsonl").write_text(json.dumps({"id": "F20300501-1", "verdict": "GATED", "item": "TASK-1", "evidence": "Still open"}) + "\n")
        self.assertNotEqual(stand("merge-verdicts", "--out", str(out), env=env).returncode, 0)
        comments = [{"created_at": f"2030-05-02T10:{minute}:00Z", "text": text}
                    for minute, text in [("20", "details " * 110 + "missing receipt"), ("21", "note"), ("22", "handoff"), ("55", "future")]]
        self.board_data.write_text(json.dumps({"items": updated, "show": {"comments": comments}}))
        read = stand("comments", "--out", str(out), "TASK-1", env=env)
        self.assertEqual(read.returncode, 0, read.stderr)
        *shown, receipt = [json.loads(line) for line in read.stdout.splitlines()]
        self.assertEqual(shown, [{"task": "TASK-1", **c} for c in comments[:3]])
        self.assertFalse(any("missing receipt" in path.read_text() for path in out.rglob("*") if path.is_file()))
        self.assertEqual(log_rows("standing-comments")[-1]["status_comments"], 3)
        self.assertNotEqual(stand("merge-verdicts", "--out", str(out), env=env).returncode, 0)
        (out / "narrow/judged.jsonl").write_text(json.dumps({"id": "F20300501-1", "verdict": "GATED", "item": "TASK-1", "evidence": "Reviewed comments", "receipts": {"TASK-1": receipt["receipt"]}}) + "\n")
        self.assertEqual(stand("merge-verdicts", "--out", str(out), env=env).returncode, 0)

        items_edited = [dict(it) for it in items]
        items_edited[0]["text"] = "Finished when: Export job runs silently without alerting owner."
        self.board_data.write_text(json.dumps({"items": items_edited}), encoding="utf-8")
        wake_same_day_edit = stand("inputs", "--now", "2030-05-02T11:00:00Z", "--run-id", "3006", "--t3-home", str(self.t3), env=env)
        self.assertEqual(wake_same_day_edit.returncode, 0, wake_same_day_edit.stderr)
        self.assertTrue(json.loads(wake_same_day_edit.stdout.strip().splitlines()[-1])["wake"])

        items_completed = [dict(it) for it in items]
        items_completed[0]["state"] = "Done"
        items_completed[0]["group"] = "completed"
        items_completed[0]["updated_at"] = "2030-05-02T11:30:00Z"
        self.board_data.write_text(json.dumps({"items": items_completed}), encoding="utf-8")
        wake_done = stand("inputs", "--now", "2030-05-02T12:00:00Z", "--run-id", "3007", "--t3-home", str(self.t3), env=env)
        self.assertEqual(wake_done.returncode, 0, wake_done.stderr)
        wd = json.loads(wake_done.stdout.strip().splitlines()[-1])
        self.assertTrue(wd["wake"])
        out_done = Path(wd["out"])
        self.assertEqual(stand("carry", "--out", str(out_done), env=env).returncode, 0)
        shutil.copyfile(out_done / "carry.tsv", out_done / "OBLIGATIONS.tsv")
        prep_done = stand("prepare", "--out", str(out_done), "--project", "TASK", "--t3-home", str(self.t3), env=env)
        self.assertEqual(prep_done.returncode, 0, prep_done.stderr)
        p_done = json.loads(prep_done.stdout.strip())
        self.assertEqual(p_done["to_check"], 1)
        req_id = tsv_rows(out_done / "OBLIGATIONS.tsv")[0]["id"]
        req_text = (out_done / "narrow" / "requests" / f"{req_id}.md").read_text(encoding="utf-8")
        self.assertIn("CLOSED BOARD TASKS", req_text)
        self.assertIn("TASK-1 | state: Done (completed)", req_text)
        self.assertIn("Finished when: Export job finishes and alerts owner.", req_text)
        (out_done / "narrow" / "judged.jsonl").write_text(
            json.dumps({"id": req_id, "verdict": "DONE", "item": "", "evidence": "Earlier tracked task TASK-1 moved to Done (completed) with alerts covered."}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(stand("merge-verdicts", "--out", str(out_done), env=env).returncode, 0)
        self.assertEqual(stand("settle", "--out", str(out_done), "--now", "2030-05-02T12:00:00Z", env=env).returncode, 0)
        self.assertEqual(tsv_rows(out_done / "NEW.tsv"), [])
        ledger_lines = [ln for ln in (STATE / "standing" / "open.tsv").read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]
        self.assertEqual(len(ledger_lines), 2)
        remaining = dict(zip(ledger_lines[0].split("\t"), ledger_lines[1].split("\t")))
        self.assertEqual((remaining["type"], remaining["state"]), ("promise", "tracked"))
        self.assertIn("TASK-2", remaining["evidence"])
        self.assertNotIn("TASK-1", remaining["evidence"])

        # The waiting-card query succeeds, but the withdrawal query cannot decode the result.
        self.add_card("broken", "2030-05-02T13:00:00Z", {}, status="completed")
        with sqlite3.connect(self.t3 / "userdata" / "statev2.sqlite") as db:
            db.execute("ALTER TABLE workflow_runs ADD COLUMN result_json TEXT DEFAULT 'invalid'")
        fallback = stand("inputs", "--now", "2030-05-03T12:00:00Z", "--run-id", "3008",
                         "--t3-home", str(self.t3), env=env)
        self.assertEqual(fallback.returncode, 0, fallback.stderr)
        self.assertTrue(json.loads(fallback.stdout)["wake"])
        self.assertIn("window_end=2030-05-02T12:00:00.000Z", (STATE / "standing/open.tsv").read_text())

    def test_settle_keeps_owner_decision_and_main_promise_and_retires_internal_promise(self):
        main_tid = "t-owner-main"
        coord = "mcp:t-coord-e2e"
        lead = "t-lead-e2e"
        for tid, title, creator in [(main_tid, "Main", "user"), (coord, "Coordinator", "agent"), (lead, "Lead", "agent")]:
            t3_store.add(self.t3, TABLES + "threads", thread_id=tid, title=title, archived_at=None, deleted_at=None, payload_json=json.dumps({"createdBy": creator}))
        self.add_msg("2030-05-01T02:01:00.000Z", "Decision: keep Main promises and check the hourly export.", main_tid, run="r-main")
        self.add_msg("2030-05-01T02:02:00.000Z", "I will tell you in Main as soon as the hourly export is live.", main_tid, "assistant", "agent", "r-main")
        self.add_msg("2030-05-01T02:03:00.000Z", "Lead update: retrying build", coord, by="agent", run="r-coord")
        self.add_msg("2030-05-01T02:04:00.000Z", "I saved the internal launch rule in my memory for future leads.", coord, "assistant", "agent", "r-coord")
        self.add_msg("2030-05-01T02:05:00.000Z", "Seat: Lead. Build it.", lead, by="agent", run="r-lead")
        self.add_msg("2030-05-01T02:06:00.000Z", "I will always verify CI before handing back to the Coordinator.", lead, "assistant", "agent", "r-lead")

        standing_dir = STATE / "standing"
        standing_dir.mkdir(parents=True, exist_ok=True)
        ledger_cols = ["id", "state", "first_seen", "last_sent", "resends", "pending", "noticed", "thread", "source", "ref", "time", "type", "kind", "words", "target", "check", "verdict", "evidence", "why"]
        (standing_dir / "open.tsv").write_text(
            "# window_end=2030-05-01T02:00:00.000Z run_id=4000 settled_at=2030-05-01T02:00:00.000Z\n"
            + "\t".join(ledger_cols) + "\n"
            + "\t".join([
                "F20300501-1", "tracked", "2030-05-01", "", "0", "", "", coord,
                "sources/old-coord.md", "message 1", "2030-05-01T01:30:00Z", "promise", "explicit",
                "I saved the internal launch rule in my memory for future leads.",
                "internal launch rule between coordinator and leads",
                "check open board items", "GATED", "waiting on internal follow-up", "",
            ]) + "\n",
            encoding="utf-8",
        )

        plane_bin = self.make_fake_plane([])
        env = {"STANDING_PLANE_ITEM_BIN": plane_bin}
        r_in = stand("inputs", "--now", "2030-05-01T03:00:00Z", "--run-id", "4001", "--t3-home", str(self.t3), env=env)
        self.assertEqual(r_in.returncode, 0, r_in.stderr)
        info = json.loads(r_in.stdout.strip().splitlines()[-1])
        self.assertTrue(info["wake"])
        out = Path(info["out"])
        threads_rows = tsv_rows(out / "THREADS.tsv")
        self.assertEqual([r["thread_id"] for r in threads_rows], [main_tid])

        import shlex
        r_adapt = support.run("adapt_inputs.py", str(out), *shlex.split((out / "ADAPT-ARGS.txt").read_text().strip()))
        self.assertEqual(r_adapt.returncode, 0, r_adapt.stderr)
        [src] = tsv_rows(out / "SOURCES.tsv")

        self.assertEqual(stand("carry", "--out", str(out), env=env).returncode, 0)
        ext = out / "extract.tsv"
        ext.write_text("\t".join(obligations.COLUMNS) + "\n" + "\n".join([
            "\t".join([
                "", src["file"], "message 1", "2030-05-01T02:01:00Z", "decision", "explicit",
                "Decision: keep Main promises and check the hourly export.",
                "hourly export check",
                "check open board items",
            ]),
            "\t".join([
                "", src["file"], "message 2", "2030-05-01T02:02:00Z", "promise", "explicit",
                "I will tell you in Main as soon as the hourly export is live.",
                "Main notification when hourly export is live",
                "check open board items",
            ]),
        ]) + "\n", encoding="utf-8")
        r_merge = support.run("merge_obligations.py", str(out / "carry.tsv"), str(ext), "--out", str(out / "OBLIGATIONS.tsv"))
        self.assertEqual(r_merge.returncode, 0, r_merge.stderr)

        r_prep = stand("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3), env=env)
        self.assertEqual(r_prep.returncode, 0, r_prep.stderr)
        prep = json.loads(r_prep.stdout.strip())
        self.assertEqual(prep["dropped_agent_promises"], 1)
        self.assertEqual(prep["to_check"], 2)
        plan = json.loads((out / "narrow-plan.json").read_text(encoding="utf-8"))
        self.assertEqual({e["row"]["type"] for e in plan["to_check"]}, {"decision", "promise"})
        self.assertEqual({e["thread"] for e in plan["to_check"]}, {main_tid})
        self.assertEqual([c["id"] for c in plan["cached_verdicts"]], ["F20300501-1"])
        self.assertEqual(plan["cached_verdicts"][0]["verdict"], "DONE")
        self.assertEqual(plan["cached_verdicts"][0]["probe"], "standing-narrow-scope")

        judged_lines = [
            json.dumps({"id": e["id"], "verdict": "DROPPED", "item": "", "place_path": "", "evidence": "No open board item covers this request."})
            for e in plan["to_check"]
        ]
        (out / "narrow" / "judged.jsonl").write_text("\n".join(judged_lines) + "\n", encoding="utf-8")
        r_mv = stand("merge-verdicts", "--out", str(out), env=env)
        self.assertEqual(r_mv.returncode, 0, r_mv.stderr)
        r_set = stand("settle", "--out", str(out), "--now", "2030-05-01T03:00:00Z", env=env)
        self.assertEqual(r_set.returncode, 0, r_set.stderr)
        new_rows = tsv_rows(out / "NEW.tsv")
        self.assertEqual(len(new_rows), 2)
        self.assertEqual({r["thread"] for r in new_rows}, {main_tid})
        ledger_lines = [ln for ln in (STATE / "standing" / "open.tsv").read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]
        cols = ledger_lines[0].split("\t")
        led_rows = [dict(zip(cols, ln.split("\t"))) for ln in ledger_lines[1:]]
        self.assertEqual(len(led_rows), 2)
        self.assertEqual({r["type"] for r in led_rows}, {"decision", "promise"})
        self.assertNotIn("F20300501-1", {r["id"] for r in led_rows})

    def test_build_narrow_plan_drops_only_agent_to_agent_promises_and_skips_reopening_their_rules(self):
        main_tid = "t-owner-main"
        coord = "mcp:t-coord-only"
        lead = "t-lead-only"
        rows = [
            make_reg_row("O1", "Ship the fix", "fix target", "2030-05-01T02:01:00Z", rtype="ask"),
            make_reg_row("O2", "I will notify you in Main", "Main notify", "2030-05-01T02:02:00Z", rtype="promise"),
            make_reg_row("O3", "Coordinator will track lead retry", "lead retry", "2030-05-01T02:03:00Z", rtype="promise"),
            make_reg_row("O4", "Lead will verify CI for Coordinator", "ci verify", "2030-05-01T02:04:00Z", rtype="promise"),
        ]
        old_rule_row = make_reg_row("R0", "Internal coordinator rule", "internal rule", "2030-04-30T01:00:00Z", rtype="promise")
        prev_cache = {
            sn.wish_key(old_rule_row["words"], old_rule_row["target"], old_rule_row["time"]): {
                "verdict": "RULE",
                "rule_mark": "stale-mark",
                "thread": coord,
                "row": old_rule_row,
                "evidence": "stands as a rule at TASK-1: old rule",
            },
            "_runs": {},
        }
        plan = sn.build_narrow_plan(
            rows,
            [],
            [],
            [],
            prev_cache,
            "2030-05-01T03:00:00.000Z",
            thread_of={"O1": main_tid, "O2": main_tid, "O3": coord, "O4": lead},
            today="2030-05-01",
            internal_promises={(coord, rows[2]["time"]), (lead, rows[3]["time"]), (coord, old_rule_row["time"])},
        )
        self.assertEqual([e["id"] for e in plan["to_check"]], ["O1", "O2"])
        self.assertEqual(plan["counts"]["dropped_agent_promises"], 2)
        self.assertEqual(plan["counts"]["rules_reopened"], 0)
        self.assertEqual([c["id"] for c in plan["cached_verdicts"]], ["O3", "O4"])
        self.assertTrue(all(c["verdict"] == "DONE" and c["probe"] == "standing-narrow-scope" for c in plan["cached_verdicts"]))

    def test_work_profile_is_byte_identical_to_base_and_ignores_standing_narrow(self):
        ignore_text = (REPO / ".chezmoiignore").read_text(encoding="utf-8")
        self.assertIn(".local/share/agent-harness/canonical/skills/auditing-obligations/scripts/standing_narrow.py", ignore_text)
        choice = re.compile(r'\{\{ if eq \.profile "personal" \}\}(.*?)(?:\{\{ else \}\}(.*?))?\{\{ end \}\}', re.S)
        work_standing = choice.sub(lambda m: m.group(2) or "", (support.SKILL / "scripts" / "standing.py.tmpl").read_text(encoding="utf-8"))
        base_tmpl = subprocess.check_output(["git", "-C", str(REPO), "show", "origin/main:dot_local/share/agent-harness/canonical/skills/auditing-obligations/scripts/standing.py.tmpl"], text=True)
        base_work_standing = choice.sub(lambda m: m.group(2) or "", base_tmpl)
        self.assertEqual(work_standing, base_work_standing)
        work_skill = choice.sub(lambda m: m.group(2) or "", (support.SKILL / "SKILL.md.tmpl").read_text(encoding="utf-8"))
        base_skill_tmpl = subprocess.check_output(["git", "-C", str(REPO), "show", "origin/main:dot_local/share/agent-harness/canonical/skills/auditing-obligations/SKILL.md.tmpl"], text=True)
        base_work_skill = choice.sub(lambda m: m.group(2) or "", base_skill_tmpl)
        self.assertEqual(work_skill, base_work_skill)


if __name__ == "__main__":
    unittest.main()
