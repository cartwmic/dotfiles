import support
import datetime
import json
import os
import re
import shutil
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

SCRIPT = support.SCRIPTS / "standing.py"
TABLES = "orchestration_v2_projection_"
STATE = Path(support.STATE) / "auditing-obligations"
N0 = datetime.datetime(2030, 5, 1, 10, 0, 0, tzinfo=datetime.timezone.utc)
os.environ["TZ"] = "UTC"


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def stand(*args, env=None):
    merged = {**os.environ, **(env or {})}
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *map(str, args)],
        capture_output=True,
        text=True,
        env=merged,
        stdin=subprocess.DEVNULL,
    )


def tsv_rows(path):
    lines = [ln for ln in Path(path).read_text(encoding="utf-8").splitlines() if ln.strip()]
    cols = lines[0].split("\t")
    return [dict(zip(cols, ln.split("\t"))) for ln in lines[1:]]


def log_rows(action):
    return [r for r in support.log_lines() if r["script"] == "standing.py" and r["action"] == action]


def make_reg_row(rid, words, target, time_str="2030-05-01T09:10:00Z", rtype="ask", source="threads/t1.json", tag_id=""):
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
    def test_finish_line_ignores_comments_and_other_sections(self):
        text = (
            "Owner words here\n"
            "Said: t3:t1/m1\n"
            "Finished when: Deliver the export script and log timings.\n"
            "Who does it: lead\n"
            "Finished when, also: Keep the fallback intact until verified.\n"
            "Comments:\n"
            "Comment mentions adding hourly cost disclosure first.\n"
        )
        fl = sn.extract_finish_line(text)
        self.assertIn("Deliver the export script and log timings.", fl)
        self.assertIn("Keep the fallback intact until verified.", fl)
        self.assertNotIn("hourly cost disclosure", fl)
        self.assertNotIn("Who does it", fl)

    def test_owner_example_1_comment_safeguard_absent_from_finish_line_flags_incomplete(self):
        board = [{
            "key": "TASK-10",
            "title": "Decision bots for strategy game",
            "state": "In Progress",
            "group": "started",
            "text": "Finished when: Bots play full matches using fast models.",
            "comments": [{"created_at": "2030-05-01T09:30:00Z", "text": "Safeguard noted: prove bots beat plain code and show hourly cost first."}],
        }]
        reg = [make_reg_row("O1", "only use bots if they beat plain code and show hourly cost first", "strategy game decision bots safeguard")]
        plan = sn.build_narrow_plan(reg, board, [], [], {}, "2030-05-01T10:00:00.000Z")
        self.assertEqual(plan["counts"]["to_check"], 1)
        self.assertFalse(plan["to_check"][0]["no_evidence"])
        self.assertEqual(plan["to_check"][0]["primary_item"], "TASK-10")
        self.assertNotIn("beat plain code", plan["to_check"][0]["primary_finish_line"])
        bundle = sn.render_narrow_bundle(plan["to_check"], board, "/tmp/narrow", "1", "2030-05-01T10:00:00.000Z")
        self.assertNotIn("hourly cost disclosure", bundle["wishes_md"])
        self.assertIn("Finished when: Bots play full matches using fast models.", bundle["wishes_md"])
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
        self.assertIn("TASK-10", verdicts[0]["evidence"])
        self.assertEqual(cache[plan["to_check"][0]["wish_key"]]["verdict"], "INCOMPLETE")

    def test_owner_example_2_twenty_unchanged_carried_requests_reuse_cache_with_zero_model_work(self):
        board = [
            {
                "key": f"TASK-{i}",
                "title": f"Project alpha item {i}",
                "state": "In Progress",
                "group": "started",
                "text": f"Finished when: Deliverable alpha-{i} ships with verification.",
                "comments": [],
            }
            for i in range(1, 21)
        ]
        reg = [
            make_reg_row(f"F20300501-{i}", f"ship deliverable alpha-{i} with checks", f"project alpha item {i}")
            for i in range(1, 21)
        ]
        plan1 = sn.build_narrow_plan(reg, board, [], [], {}, "2030-05-01T10:00:00.000Z")
        self.assertEqual(plan1["counts"]["to_check"], 20)
        judged1 = [
            {"id": f"F20300501-{i}", "verdict": "GATED", "item": f"TASK-{i}", "evidence": f"TASK-{i} covers alpha-{i}, waiting on release."}
            for i in range(1, 21)
        ]
        _, cache1, _, problems = sn.merge_narrow_verdicts(plan1, judged1, board, {}, "1", "2030-05-01T10:00:00.000Z")
        self.assertEqual(problems, [])

        plan2 = sn.build_narrow_plan(reg, board, [], [], cache1, "2030-05-01T11:00:00.000Z")
        self.assertEqual(plan2["counts"]["cache_hits"], 20)
        self.assertEqual(plan2["counts"]["to_check"], 0)
        self.assertEqual(len(plan2["cached_verdicts"]), 20)

        board_changed = [dict(it) for it in board]
        board_changed[4]["text"] = "Finished when: Deliverable alpha-5 ships with verification and new latency budget."
        plan3 = sn.build_narrow_plan(reg, board_changed, [], [], cache1, "2030-05-01T12:00:00.000Z")
        self.assertEqual(plan3["counts"]["cache_hits"], 19)
        self.assertEqual(plan3["counts"]["to_check"], 1)
        self.assertEqual(plan3["to_check"][0]["id"], "F20300501-5")

    def test_owner_example_3_standing_rule_judged_once_and_reopened_only_when_place_changes(self):
        board = [{
            "key": "TASK-50",
            "title": "Nightly application updates",
            "state": "In Progress",
            "group": "started",
            "text": "Finished when: Nightly updates preserve history and never auto-rollback.",
            "comments": [],
        }]
        reg = [make_reg_row("O1", "ask before restoring a nightly backup if an update turns out bad", "ask before restoring nightly backup", rtype="promise")]
        plan1 = sn.build_narrow_plan(reg, board, [], [], {}, "2030-05-01T10:00:00.000Z")
        verdicts1, cache1, _, problems = sn.merge_narrow_verdicts(
            plan1,
            [{"id": "O1", "verdict": "RULE", "item": "TASK-50", "evidence": "stands as a rule at TASK-50: explicit safeguard requires owner yes before backup restore."}],
            board,
            {},
            "1",
            "2030-05-01T10:00:00.000Z",
        )
        self.assertEqual(problems, [])
        self.assertEqual(verdicts1[0]["verdict"], "DONE")
        self.assertTrue(verdicts1[0]["evidence"].startswith("stands as a rule at TASK-50:"))

        plan2 = sn.build_narrow_plan([], board, [], [], cache1, "2030-05-01T11:00:00.000Z")
        self.assertEqual(plan2["counts"]["to_check"], 0)
        self.assertEqual(plan2["counts"]["rules_reopened"], 0)

        plan2_carried = sn.build_narrow_plan(reg, board, [], [], cache1, "2030-05-01T11:00:00.000Z")
        self.assertEqual(plan2_carried["counts"]["rule_settled"], 1)
        self.assertEqual(plan2_carried["counts"]["to_check"], 0)

        board_broken = [{
            **board[0],
            "text": "Finished when: Nightly updates auto-restore backup on any crash without asking.",
        }]
        plan3 = sn.build_narrow_plan([], board_broken, [], [], cache1, "2030-05-01T12:00:00.000Z")
        self.assertEqual(plan3["counts"]["rules_reopened"], 1)
        self.assertEqual(plan3["counts"]["to_check"], 1)
        self.assertTrue(plan3["to_check"][0]["reopened_rule"])
        self.assertEqual(len(plan3["reopened_register_rows"]), 1)

    def test_owner_example_4_promise_with_no_board_item_card_or_answer_is_flagged_directly(self):
        board = [{
            "key": "TASK-99",
            "title": "Unrelated thermal sensor",
            "state": "In Progress",
            "group": "started",
            "text": "Finished when: Sensor reports garage temperature.",
            "comments": [],
        }]
        reg = [make_reg_row("O1", "I will send you a full account of the remaining unexplained spend", "account of unexplained spend", rtype="promise")]
        plan = sn.build_narrow_plan(reg, board, [], [], {}, "2030-05-01T10:00:00.000Z")
        self.assertEqual(plan["counts"]["no_evidence"], 1)
        self.assertEqual(plan["counts"]["to_check"], 1)
        self.assertTrue(plan["to_check"][0]["no_evidence"])
        bundle = sn.render_narrow_bundle(plan["to_check"], board, "/tmp/narrow", "1", "2030-05-01T10:00:00.000Z")
        self.assertIn("FLAGGED BY PLAIN CODE", bundle["wishes_md"])

    def test_tag_id_keys_cache_directly_for_shared_message_tags(self):
        k1 = sn.wish_key("do the thing", "subject A", "2030-05-01T09:00:00Z", tag_id="msg-tag-42")
        k2 = sn.wish_key("rephrased words", "subject B", "2030-05-01T09:05:00Z", tag_id="msg-tag-42")
        self.assertEqual(k1, "tag:msg-tag-42")
        self.assertEqual(k1, k2)

    def test_merge_recomputes_mark_when_model_discovers_different_board_item(self):
        board = [
            {"key": "TASK-1", "title": "General pacing", "state": "In Progress", "group": "started", "text": "Finished when: Pace jobs evenly.", "comments": []},
            {"key": "TASK-2", "title": "Reset calendar", "state": "In Progress", "group": "started", "text": "Finished when: Read reset posts automatically.", "comments": []},
        ]
        reg = [make_reg_row("O1", "pace reset reading", "general pacing")]
        plan1 = sn.build_narrow_plan(reg, board, [], [], {}, "2030-05-01T10:00:00.000Z")
        _, cache1, _, problems = sn.merge_narrow_verdicts(
            plan1,
            [{"id": "O1", "verdict": "GATED", "item": "TASK-2", "evidence": "Covered by TASK-2 Finished when."}],
            board,
            {},
            "1",
            "2030-05-01T10:00:00.000Z",
        )
        self.assertEqual(problems, [])
        plan2 = sn.build_narrow_plan(reg, board, [], [], cache1, "2030-05-01T11:00:00.000Z")
        self.assertEqual(plan2["counts"]["cache_hits"], 1)
        self.assertEqual(plan2["counts"]["to_check"], 0)


class RealCallerJourneyTest(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(STATE / "standing", ignore_errors=True)
        self.t3 = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        self.bin_dir = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        self.call_log = self.bin_dir / "plane-calls.log"
        self.board_data = self.bin_dir / "board-state.json"
        self.n = 0
        t3_store.add(self.t3, TABLES + "threads", thread_id="t-main", title="Main", archived_at=None, deleted_at=None, payload_json="{}")
        self._init_workflow_runs_table()

    def _init_workflow_runs_table(self):
        import sqlite3
        db_path = self.t3 / "userdata" / "statev2.sqlite"
        con = sqlite3.connect(str(db_path))
        con.execute("CREATE TABLE IF NOT EXISTS workflow_runs (run_id TEXT, workflow TEXT, status TEXT, started_at TEXT, input_json TEXT)")
        con.commit()
        con.close()

    def add_card(self, run_id, started_at, decision_text, status="waiting"):
        import sqlite3
        db_path = self.t3 / "userdata" / "statev2.sqlite"
        con = sqlite3.connect(str(db_path))
        con.execute(
            "INSERT INTO workflow_runs (run_id, workflow, status, started_at, input_json) VALUES (?, 'decision', ?, ?, ?)",
            (run_id, status, started_at, json.dumps({"decision": decision_text})),
        )
        con.commit()
        con.close()

    def add_msg(self, at, text, role="user", by="user", run=None):
        self.n += 1
        t3_store.add(
            self.t3,
            TABLES + "messages",
            message_id=f"m{self.n}",
            thread_id="t-main",
            run_id=run or f"r{self.n}",
            role=role,
            created_at=at,
            streaming=0,
            payload_json=json.dumps({"createdBy": by, "text": text}),
        )

    def make_fake_plane(self, items, fail_key=""):
        self.board_data.write_text(json.dumps({"items": items, "fail_key": fail_key}), encoding="utf-8")
        script = self.bin_dir / "plane-item"
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"data = json.load(open({str(self.board_data)!r}))\n"
            "prior = json.load(sys.stdin) if '--snapshot' in sys.argv else {}\n"
            f"with open({str(self.call_log)!r}, 'a') as f: f.write(' '.join(sys.argv[1:]) + ' cached=' + str(len(prior)) + '\\n')\n"
            "out = []\n"
            "for it in data['items']:\n"
            "    if it['group'] in ('completed', 'cancelled'):\n"
            "        out.append({k: v for k, v in it.items() if k not in ('text', 'comments')})\n"
            "    elif it['key'] == data.get('fail_key'):\n"
            "        out.append({**it, 'comments': [], 'comment_error': 'timeout reading item'})\n"
            "    else:\n"
            "        out.append(it)\n"
            "print(json.dumps(out))\n",
            encoding="utf-8",
        )
        os.chmod(script, os.stat(script).st_mode | stat.S_IXUSR)
        return str(script)

    def test_end_to_end_sequential_snapshot_cache_rules_and_logging(self):
        items = [
            {
                "key": "TASK-1",
                "title": "Backup rotation tool",
                "state": "In Progress",
                "group": "started",
                "updated_at": "2030-05-01T08:00:00Z",
                "text": "Finished when: Rotate nightly backups and verify checksum.",
                "comments": [{"created_at": "2030-05-01T08:30:00Z", "text": "Comment says notify owner on failure."}],
            },
            {
                "key": "TASK-2",
                "title": "Update safety rule",
                "state": "In Progress",
                "group": "started",
                "updated_at": "2030-05-01T08:00:00Z",
                "text": "Finished when: Nightly updates keep chats intact without automatic rollback.",
                "comments": [],
            },
            {
                "key": "TASK-3",
                "title": "Completed old task",
                "state": "Done",
                "group": "completed",
                "updated_at": "2030-04-20T00:00:00Z",
                "text": "Finished when: Old work.",
                "comments": [],
            },
        ]
        plane_bin = self.make_fake_plane(items)
        env = {"STANDING_PLANE_ITEM_BIN": plane_bin}

        self.add_msg("2030-05-01T09:10:00.000Z", "rotate nightly backups and notify me on failure", role="user", by="user", run="r1")
        self.add_msg("2030-05-01T09:12:00.000Z", "We will ask before restoring a nightly backup and I will check the stray billing delta.", role="assistant", by="agent", run="r1")
        self.add_card("card-1", "2030-05-01T09:15:00.000Z", "Approve backup rotation notification channel?")

        r_in = stand("inputs", "--now", "2030-05-01T10:00:00Z", "--run-id", "1001", "--t3-home", str(self.t3), env=env)
        self.assertEqual(r_in.returncode, 0, r_in.stderr)
        out1 = Path(json.loads(r_in.stdout.strip().splitlines()[-1])["out"])
        self.assertEqual(stand("carry", "--out", str(out1), env=env).returncode, 0)

        reg_rows = [
            make_reg_row("O1", "rotate nightly backups and notify me on failure", "backup rotation failure notification", "2030-05-01T09:10:00Z", "ask", str(out1 / "threads/t-main.json")),
            make_reg_row("O2", "ask before restoring a nightly backup if an update fails", "ask before restoring nightly backup", "2030-05-01T09:12:00Z", "promise", str(out1 / "threads/t-main.json")),
            make_reg_row("O3", "I will check the stray billing delta", "stray billing delta account", "2030-05-01T09:12:00Z", "promise", str(out1 / "threads/t-main.json")),
        ]
        (out1 / "OBLIGATIONS.tsv").write_text(
            "\t".join(obligations.COLUMNS) + "\n" + "".join("\t".join(r[c] for c in obligations.COLUMNS) + "\n" for r in reg_rows),
            encoding="utf-8",
        )

        prep1 = stand("prepare", "--out", str(out1), "--project", "TASK", "--t3-home", str(self.t3), env=env)
        self.assertEqual(prep1.returncode, 0, prep1.stderr)
        pinfo1 = json.loads(prep1.stdout.strip())
        self.assertEqual((pinfo1["to_check"], pinfo1["no_evidence"], pinfo1["board_items"]), (3, 1, 3))
        calls1 = self.call_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(calls1, ["list TASK --snapshot cached=0"])

        bad_merge = stand("merge-verdicts", "--out", str(out1), env=env)
        self.assertEqual(bad_merge.returncode, 1)
        self.assertIn("missing judged file", bad_merge.stderr)

        (out1 / "narrow" / "judged.jsonl").write_text(
            "\n".join([
                json.dumps({"id": "O1", "verdict": "INCOMPLETE", "item": "TASK-1", "evidence": "TASK-1 Finished when omits notifying owner on failure."}),
                json.dumps({"id": "O2", "verdict": "RULE", "item": "TASK-2", "evidence": "stands as a rule at TASK-2: nightly updates never auto-rollback."}),
                json.dumps({"id": "O3", "verdict": "DROPPED", "item": "", "evidence": "No board task, card, or reply tracks the stray billing delta."}),
            ]) + "\n",
            encoding="utf-8",
        )
        m1 = stand("merge-verdicts", "--out", str(out1), env=env)
        self.assertEqual(m1.returncode, 0, m1.stderr)
        s1 = stand("settle", "--out", str(out1), "--now", "2030-05-01T10:00:00Z", env=env)
        self.assertEqual(s1.returncode, 0, s1.stderr)
        new1 = tsv_rows(out1 / "NEW.tsv")
        self.assertEqual([(r["target"], r["verdict"]) for r in new1], [
            ("backup rotation failure notification", "PARTIAL"),
            ("stray billing delta account", "DROPPED"),
        ])
        self.assertEqual(stand("ack", "--run-id", "1001", env=env).returncode, 0)

        prep_logs = log_rows("standing-prepare")
        merge_logs = log_rows("standing-merge-verdicts")
        self.assertEqual(prep_logs[-1]["run_id"], "1001")
        self.assertEqual(prep_logs[-1]["no_evidence"], 1)
        self.assertEqual(merge_logs[-2]["outcome"], "refused")
        self.assertEqual(merge_logs[-1]["outcome"], "ok")
        self.assertEqual(merge_logs[-1]["rule"], 1)

        self.call_log.unlink()
        self.add_msg("2030-05-02T09:10:00.000Z", "check status", role="user", by="user", run="r2")
        r_in2 = stand("inputs", "--now", "2030-05-02T10:00:00Z", "--run-id", "1002", "--t3-home", str(self.t3), env=env)
        self.assertEqual(r_in2.returncode, 0, r_in2.stderr)
        out2 = Path(json.loads(r_in2.stdout.strip().splitlines()[-1])["out"])
        self.assertEqual(stand("carry", "--out", str(out2), env=env).returncode, 0)
        shutil.copy(out2 / "carry.tsv", out2 / "OBLIGATIONS.tsv")

        prep2 = stand("prepare", "--out", str(out2), "--project", "TASK", "--t3-home", str(self.t3), env=env)
        self.assertEqual(prep2.returncode, 0, prep2.stderr)
        pinfo2 = json.loads(prep2.stdout.strip())
        self.assertEqual((pinfo2["to_check"], pinfo2["cache_hits"], pinfo2["rules_reopened"]), (0, 2, 0))
        self.assertEqual(self.call_log.read_text(encoding="utf-8").splitlines(), ["list TASK --snapshot cached=2"])

        m2 = stand("merge-verdicts", "--out", str(out2), env=env)
        self.assertEqual(m2.returncode, 0, m2.stderr)
        s2 = stand("settle", "--out", str(out2), "--now", "2030-05-02T10:00:00Z", env=env)
        self.assertEqual(s2.returncode, 0, s2.stderr)

    def test_unreadable_board_item_is_logged_to_not_read_without_crashing(self):
        items = [
            {"key": "TASK-7", "title": "Flaky item", "state": "In Progress", "group": "started", "updated_at": "2030-05-01T08:00:00Z", "text": "Finished when: X.", "comments": []},
        ]
        plane_bin = self.make_fake_plane(items, fail_key="TASK-7")
        env = {"STANDING_PLANE_ITEM_BIN": plane_bin}
        self.add_msg("2030-05-01T09:10:00.000Z", "check flaky item", role="user", by="user", run="r1")
        out = Path(json.loads(stand("inputs", "--now", "2030-05-01T10:00:00Z", "--run-id", "2001", "--t3-home", str(self.t3), env=env).stdout.strip().splitlines()[-1])["out"])
        row = make_reg_row("O1", "check flaky item", "flaky item", "2030-05-01T09:10:00Z", "ask", str(out / "threads/t-main.json"))
        (out / "OBLIGATIONS.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(row[c] for c in obligations.COLUMNS) + "\n", encoding="utf-8")
        prep = stand("prepare", "--out", str(out), "--project", "TASK", "--t3-home", str(self.t3), env=env)
        self.assertEqual(prep.returncode, 0, prep.stderr)
        self.assertIn("TASK-7: timeout reading item", (out / "NOT-READ.txt").read_text(encoding="utf-8"))

    def test_work_profile_stays_untouched_without_prepare_or_merge_verdicts(self):
        choice = re.compile(r'\{\{ if eq \.profile "personal" \}\}(.*?)(?:\{\{ else \}\}(.*?))?\{\{ end \}\}', re.S)
        work_standing = choice.sub(lambda m: m.group(2) or "", (support.SKILL / "scripts" / "standing.py.tmpl").read_text(encoding="utf-8"))
        self.assertNotIn("standing_narrow", work_standing)
        self.assertNotIn("merge-verdicts", work_standing)
        self.assertNotIn("cmd_prepare", work_standing)
        work_skill = choice.sub(lambda m: m.group(2) or "", (support.SKILL / "SKILL.md.tmpl").read_text(encoding="utf-8"))
        self.assertNotIn("merge-verdicts", work_skill)
        self.assertNotIn("prepare --out OUT", work_skill)


if __name__ == "__main__":
    unittest.main()
