"""The personal hourly reader's handoff, with real input windows and settlement."""
import support
import contextlib
import datetime
import json
import re
import shlex
import sqlite3
from pathlib import Path
import unittest

import test_standing as world


class CorrectionLinks(unittest.TestCase):
    def test_uncertain_can_be_empty_and_duplicate_links_count_once(self):
        select = world.standing.correction_selection
        self.assertEqual(select(["not certain"]), ("not certain", []))
        self.assertEqual(select(["linked", "a", "b", "a"]), ("linked", ["a", "b"]))
        for bad in ([], "linked", ["linked"], ["yes", "a"], ["linked", None]):
            with self.assertRaises(world.standing.Refused):
                select(bad)

    def main_world(self):
        w = world.World()
        w.thread("chat", "Personal")
        (w.t3 / "workflows").mkdir(exist_ok=True)
        (w.t3 / "workflows/decision.ts").write_text('const MAIN_THREAD_ID = "chat";\n')
        return w

    def test_only_committed_messages_retry_once(self):
        for mode in ("answered", "failed save", "invalid twice", "interrupted", "repeat"):
            with self.subTest(mode=mode):
                w = self.main_world()
                w.msg(world.iso(w.window(0)[0]), "chat", "Earlier reply", role="assistant")
                answer = {"message 2": ["linked", f"m{w.n}"], "message 3": None}
                w.chat(0, "chat")
                owner = f"m{w.n}"
                w.chat(0, "chat")
                abandoned = Path(w.inputs(0)["out"])
                initial = Path(w.inputs(0)["out"])
                path = world.STATE / "standing/corrections.jsonl"
                if mode == "failed save":
                    path.mkdir()
                picks = {"message 2": []} if mode == "invalid twice" else answer
                (initial / "corrections.json").write_text(json.dumps(picks))
                if mode in ("interrupted", "repeat"):
                    win = json.loads((initial / "standing-window.json").read_text())
                    world.standing.write_ledger(dict(window_end=win["end"], run_id=win["run_id"], settled_at=win["now"]), [])
                if mode != "interrupted":
                    w.assertion_ok(world.stand("settle", "--out", initial, "--empty"))
                if mode == "failed save":
                    path.rmdir()
                w.chat(1)
                info = w.inputs(1)
                self.assertNotIn(abandoned.name, info["text"])
                out = Path(info["out"])
                retry = f"retry-{initial.name}.json"
                self.assertEqual(retry in info["text"], mode not in ("answered", "repeat"))
                (out / retry).write_text(json.dumps(picks))
                w.assertion_ok(world.stand("settle", "--out", out, "--empty"))
                if mode == "invalid twice":
                    self.assertEqual(world.log_rows("standing-settle")[-1]["correction_dropped"], 2)
                else:
                    self.assertEqual(len(path.read_text().splitlines()), 1)
                    self.assertEqual(json.loads(world.stand("candidate", owner).stdout), {"text": "Earlier reply"})
                w.chat(2)
                self.assertNotIn("retry-", w.inputs(2)["text"])

    def test_invalid_targets_retry_on_an_ordinary_run_without_a_new_owner_turn(self):
        w = self.main_world()
        def add(minutes, role, thread="chat"):
            w.msg(world.iso(w.window(0)[0] + datetime.timedelta(minutes=minutes)), thread, "private", role=role)
            return f"m{w.n}"

        valid = add(1, "assistant")
        owner = add(2, "user")
        known = add(3, "user")
        later = add(4, "assistant")
        other = add(1, "assistant", "t-lead")
        edited = add(1, "assistant")
        table = world.TABLES + "messages"
        world.t3_store.add_column(w.t3, table, "updated_at", "created_at")
        world.t3_store.update(w.t3, table, "message_id", edited, updated_at=w.day(0))
        with contextlib.closing(world.standing.open_store(w.t3)) as db:
            for bad in (edited, other, later, owner):
                with self.subTest(bad=bad), self.assertRaises(world.standing.Refused):
                    world.standing.earlier_replies(db, dict(thread_id="chat", message_id=owner, reply_ids=[bad]))
        initial = Path(w.inputs(0)["out"])
        (initial / "corrections.json").write_text(json.dumps({"message 2": ["linked", edited], "message 3": ["not certain", valid]}))
        w.assertion_ok(world.stand("settle", "--out", initial, "--empty"))
        self.assertEqual(json.loads((initial / "standing-window.json").read_text())["corrections"], {"message 2": owner})
        tag = world.standing.candidate_ref(owner)
        self.assertIn("edited", world.log_rows("standing-settle")[-1]["correction_failures"][tag])
        self.assertFalse(world.stand("candidate", owner).stdout)
        w.chat(1)
        info = w.inputs(1)
        name = f"retry-{initial.name}.json"
        self.assertIn(name, info["text"])
        self.assertNotIn("message 3", info["text"])
        out = Path(info["out"])
        (out / name).write_text(json.dumps({"message 2": ["linked", valid], "message 3": ["linked", valid]}))
        w.assertion_ok(world.stand("settle", "--out", out, "--empty"))
        self.assertFalse(json.loads((initial / "standing-window.json").read_text())["corrections"])
        self.assertEqual(world.log_rows("standing-settle")[-1]["candidate_sources"][tag], initial.name)
        self.assertNotEqual(world.stand("candidate", known).returncode, 0)
        self.assertEqual(json.loads(world.stand("candidate", owner).stdout), {"text": "private"})
        self.assertEqual(world.log_rows("standing-candidate")[-1]["candidate"], tag)

    def test_damaged_candidate_file_cannot_hold_a_reminder(self):
        w = self.main_world()
        w.chat(0, "chat")
        path = world.STATE / "standing/corrections.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("damaged")
        out, result, sent = w.cycle(0, new=[("send the export", None)])
        w.assertion_ok(result)
        self.assertEqual([r["target"] for r in sent], ["send the export"])
        self.assertEqual(world.stand("settle", "--out", out).stdout.strip(), "already settled")
        self.assertEqual(len(world.log_rows("standing-settle")), 1)
        self.assertEqual(path.read_text(), "damaged")
        self.assertIn("correction_error", world.log_rows("standing-settle")[-1])

    def test_main_corrections_are_private_and_repeatable(self):
        w = self.main_world()
        def message(minutes, text, role="assistant", thread="chat"):
            w.msg(world.iso(w.window(0)[0] + datetime.timedelta(minutes=minutes)), thread, text, role=role)
            return f"m{w.n}"

        edited = message(-55, "Updated after the correction")
        first = message(-50, "The export finished.")
        second = message(-40, "I delivered the file.")
        message(-10, "Unrelated." * 2000)
        correction = message(1, "The export and file are both still pending.", "user")
        uncertain = message(2, "That earlier answer was wrong.", "user")
        message(3, "Thanks.", "user")
        message(4, "I have now sent it.")
        message(-2, "Elsewhere", thread="t-lead")
        table = world.TABLES + "messages"
        world.t3_store.add_column(w.t3, table, "updated_at", "created_at")
        world.t3_store.update(w.t3, table, "message_id", edited, updated_at=world.iso(w.window(0)[0] + datetime.timedelta(minutes=5)))
        info = w.inputs(0)
        out = Path(info["out"])
        handoff = out / "corrections.json"
        path = world.STATE / "standing/corrections.jsonl"

        def settle():
            return world.stand("settle", "--out", out, "--empty", env={"T3CODE_HOME": str(w.t3 / "wrong")})

        self.assertIn("corrections.json", info["text"])
        self.assertRegex(info["text"], r"(?i)correct.*earlier repl.*which")
        # Stand in only for the reader. Use the supplied source, history and refs.
        thread, store = re.search(r"Main thread (.+?) in (.+?), source folder", info["text"]).groups()
        w.assertion_ok(support.run("adapt_inputs.py", out, *shlex.split((out / "ADAPT-ARGS.txt").read_text())))
        source = next((out / "sources").glob("*.md")).read_text()
        picks = {}
        with contextlib.closing(sqlite3.connect(Path(store).as_uri() + "?mode=ro", uri=True)) as db:
            for ref, when, words in re.findall(r"## (message [0-9]+) at (\S+) \[written by: owner\]\n\n([^\n]+)", source):
                earlier = db.execute(f"""SELECT message_id, json_extract(payload_json, '$.text') FROM {table}
                    WHERE role='assistant' AND thread_id=? AND created_at<? AND updated_at<? ORDER BY created_at""",
                    (thread, when, when)).fetchall()
                if "pending" in words:
                    picks[ref] = ["linked", *(mid for mid, body in earlier
                                              if any(term in words and term in body for term in ("export", "file")))]
                elif "wrong" in words:
                    picks[ref] = ["not certain", earlier[0][0]]
                else:
                    picks[ref] = None
        handoff.write_text(json.dumps(picks))
        w.assertion_ok(settle())
        w.assertion_ok(settle())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual(rows, [
            dict(t3_home=str(w.t3), thread_id="chat", message_id=correction, status="linked", reply_ids=[first, second]),
            dict(t3_home=str(w.t3), thread_id="chat", message_id=uncertain, status="not certain", reply_ids=[first]),
        ])
        def lookup(mid):
            return world.stand("candidate", mid, env={"T3CODE_HOME": str(w.t3 / "wrong")})

        result = lookup(correction)
        w.assertion_ok(result)
        self.assertEqual(json.loads(result.stdout), {"text": "The export finished.\n\nI delivered the file."})
        self.assertNotEqual(lookup(uncertain).returncode, 0)
        self.assertEqual(lookup(uncertain).stdout, "")
        world.t3_store.update(w.t3, table, "message_id", first, updated_at=world.iso(w.window(0)[0] + datetime.timedelta(minutes=7)))
        self.assertNotEqual(lookup(correction).returncode, 0)
        self.assertEqual(lookup(correction).stdout, "")
        self.assertEqual(world.tsv_rows(out / "NEW.tsv"), [])
        settled = world.log_rows("standing-settle")[-1]
        self.assertEqual((settled["corrections"], settled["uncertain"]), (1, 1))
        self.assertNotIn("both still pending", str(support.log_lines()))


if __name__ == "__main__":
    unittest.main()
