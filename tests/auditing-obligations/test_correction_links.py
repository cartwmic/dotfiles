"""The personal hourly reader's handoff, with real input windows and settlement."""
import support
import datetime
import json
import os
import shlex
import subprocess
import sys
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

    def listed(self, info):
        return json.loads(world.stand(*shlex.split(info["text"].split("Use standing.py ")[1])).stdout)

    def capture(self, info, *pairs):
        command = info["text"].split("Use standing.py ")[1].removesuffix(" --list")
        return subprocess.run([sys.executable, "-I", str(world.SCRIPT), *shlex.split(command)],
                              input="".join(json.dumps(pair) + "\n" for pair in pairs), text=True,
                              env={**os.environ, "T3CODE_HOME": "/wrong"}, capture_output=True)

    def test_daily_counts_owner_messages_once_and_separates_uncertain_and_unread(self):
        w = self.main_world()
        w.msg(world.iso(w.window(0)[0]), "chat", "Earlier reply", role="assistant")
        first = f"m{w.n}"
        w.msg(world.iso(w.window(0)[0]), "chat", "Second reply", role="assistant")
        second = f"m{w.n}"
        w.msg("2030-01-02T23:59:59.999Z", "chat")
        w.msg("2030-01-03T00:00:00.000Z", "chat")
        for _ in range(3):
            w.chat(1, "chat")
        info = w.inputs(1)
        a, b, c, d, _ = self.listed(info)
        w.assertion_ok(self.capture(info, (a, ["linked", first, second]), (b, ["linked", second]),
                                    (c, ["not certain"]), (d, None)))
        command = info["text"].split("Use standing.py ")[1].replace("--list", "--daily")
        daily = json.loads(world.stand(*shlex.split(command)).stdout)
        self.assertEqual(daily, {
            "2030-01-02": dict(messages=1, linked=1, uncertain=0, dismissed=0, unread=0),
            "2030-01-03": dict(messages=4, linked=1, uncertain=1, dismissed=1, unread=1),
        })

    def test_abandoned_replaced_twice_and_storage_outages(self):
        for failures in range(3):
            with self.subTest(failures=failures):
                w = self.main_world()
                w.msg(world.iso(w.window(0)[0]), "chat", "Earlier reply", role="assistant")
                reply = f"m{w.n}"
                w.chat(0, "chat")
                owner = f"m{w.n}"
                w.chat(0, "chat")
                dismissed = f"m{w.n}"
                pairs = [(owner, ["linked", reply]), (dismissed, None)]
                root = world.standing.record_path(owner).parent
                root.parent.mkdir(parents=True, exist_ok=True)
                abandoned = w.inputs(0)
                self.assertFalse((Path(abandoned["out"]) / "sources").exists())
                for hour in range(failures + 1):
                    w.chat(hour)
                    info = w.inputs(hour)
                    self.assertEqual(self.listed(info), [owner, dismissed])
                    if hour < failures:
                        root.write_text("blocked")
                        self.assertNotEqual(self.capture(info, *pairs).returncode, 0)
                        root.unlink()
                    else:
                        w.assertion_ok(self.capture(info, *pairs))
                        w.assertion_ok(self.capture(info, (owner, None), (dismissed, ["linked", reply])))
                    for _ in range(2):
                        w.assertion_ok(world.stand("settle", "--out", info["out"], "--empty"))
                self.assertEqual(len(list(root.iterdir())), 2)
                self.assertEqual(json.loads(world.stand("candidate", owner).stdout), {"text": "Earlier reply"})
                self.assertFalse(world.stand("candidate", dismissed).stdout)
                w.chat(4)
                self.assertEqual(self.listed(w.inputs(4)), [])

    def test_missing_answer_and_damaged_storage_do_not_hold_or_duplicate_a_reminder(self):
        for damaged in (False, True):
            with self.subTest(damaged=damaged):
                w = self.main_world()
                w.chat(0, "chat")
                mid = f"m{w.n}"
                if damaged:
                    root = world.standing.record_path(mid).parent
                    root.parent.mkdir(parents=True, exist_ok=True)
                    root.write_text("blocked")
                    self.assertNotEqual(self.capture(w.inputs(0), (mid, None)).returncode, 0)
                before = len(world.log_rows("standing-settle"))
                out, result, sent = w.cycle(0, new=[("send the export", None)])
                w.assertion_ok(result)
                self.assertEqual([r["target"] for r in sent], ["send the export"])
                self.assertEqual(world.stand("settle", "--out", out).stdout.strip(), "already settled")
                self.assertEqual(len(world.log_rows("standing-settle")), before + 1)
                w.chat(7)
                self.assertEqual(self.listed(w.inputs(7)), [mid])

    def test_quiet_hours_do_not_retry_but_next_audit_has_all_unanswered(self):
        w = self.main_world()
        w.msg("2026-12-27T22:53:59.998Z", "chat", "old", role="assistant")
        reply = f"m{w.n}"
        w.msg("2026-12-27T22:53:59.999Z", "chat")
        w.msg("2026-12-27T22:54:00.000Z", "chat")
        boundary = f"m{w.n}"
        w.chat(0, "chat")
        mid = f"m{w.n}"
        info = w.inputs(0)
        self.assertNotEqual(self.capture(info, (mid, ["linked", mid])).returncode, 0)
        w.assertion_ok(world.stand("settle", "--out", info["out"], "--empty"))
        for day in (1/24, 1, 4):
            self.assertFalse(w.inputs(day)["wake"])
        w.chat(8)
        info = w.inputs(8)
        self.assertEqual(self.listed(info), [boundary, mid])
        w.assertion_ok(self.capture(info, (boundary, ["linked", reply]), (mid, None)))
        self.assertEqual(self.listed(info), [])
        command = shlex.split(info["text"].split("Use standing.py ")[1])[:-1]
        self.assertNotEqual(world.stand(*command, "--reopen", boundary).returncode, 0)
        w.assertion_ok(world.stand(*command, "--reopen", mid))
        self.assertEqual(self.listed(info), [mid])
        w.assertion_ok(self.capture(info, (mid, ["not certain"])))
        self.assertEqual(json.loads(world.standing.record_path(mid).read_text())["status"], "not certain")

    def test_one_invalid_answer_does_not_block_its_neighbours(self):
        w = self.main_world()
        start = w.window(0)[0]
        def add(minutes, role="assistant", thread="chat"):
            w.msg(world.iso(start + datetime.timedelta(minutes=minutes)), thread, "private", role=role)
            return f"m{w.n}"

        valid, other, edited = add(1), add(2, thread="t-lead"), add(3)
        first, owner, last, later = add(4, "user"), add(5, "user"), add(6, "user"), add(7)
        table = world.TABLES + "messages"
        world.t3_store.add_column(w.t3, table, "updated_at", "created_at")
        world.t3_store.update(w.t3, table, "message_id", edited, updated_at=w.day(0))
        info = w.inputs(0)
        for bad in (edited, other, later, owner):
            with self.subTest(bad=bad):
                result = self.capture(info, (first, None), (owner, ["linked", bad]), (last, ["not certain"]))
                self.assertNotEqual(result.returncode, 0)
                stats = world.log_rows("standing-capture")[-1]
                self.assertEqual(stats["outcomes"][world.standing.record_path(owner).stem[:16]], "rejected")
                self.assertEqual(stats["rejected"], 1)
                self.assertEqual(stats["errors"], [dict(line=2, message=world.standing.record_path(owner).stem[:16],
                                                        reason="earlier reply missing or edited after correction")])
                self.assertEqual(self.listed(info), [owner])
        result = self.capture(info, "private malformed answer", (owner, ["linked", later]), (owner, ["linked"]))
        self.assertNotEqual(result.returncode, 0)
        trace = world.log_rows("standing-capture")[-1]
        self.assertEqual(trace["rejected"], 3)
        self.assertEqual(len(trace["errors"]), 3)
        self.assertNotIn("private malformed answer", str(trace))
        w.assertion_ok(self.capture(info, (owner, ["linked", valid])))
        self.assertEqual(self.listed(info), [])

    def test_clarify_and_replace_links_without_losing_a_candidate(self):
        w = self.main_world()
        for text in ("First", "Second"):
            w.msg(world.iso(w.window(0)[0]), "chat", text, role="assistant")
        second = f"m{w.n}"
        first = f"m{w.n - 1}"
        w.chat(0, "chat")
        owner = f"m{w.n}"
        info = w.inputs(0)
        path = world.standing.record_path(owner)
        w.assertion_ok(self.capture(info, (owner, ["not certain", first])))
        command = shlex.split(info["text"].split("Use standing.py ")[1])[:-1]
        def revise(target):
            return world.stand(*command, "--correct", owner, target)
        for old, target in (("not certain", first), ("linked", second)):
            before = path.read_bytes()
            self.assertEqual(json.loads(before)["status"], old)
            self.assertNotEqual(revise(owner).returncode, 0)
            self.assertEqual(path.read_bytes(), before)
            w.assertion_ok(revise(target))
            self.assertEqual(json.loads(path.read_text())["reply_ids"], [target])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        w.assertion_ok(self.capture(info, (owner, None)))
        self.assertEqual(json.loads(world.stand("candidate", owner).stdout), {"text": "Second"})
        self.assertEqual(len(list(path.parent.iterdir())), 1)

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
        dismissed = message(3, "Thanks.", "user")
        message(4, "I have now sent it.")
        message(-2, "Elsewhere", thread="t-lead")
        table = world.TABLES + "messages"
        world.t3_store.add_column(w.t3, table, "updated_at", "created_at")
        world.t3_store.update(w.t3, table, "message_id", edited, updated_at=world.iso(w.window(0)[0] + datetime.timedelta(minutes=5)))
        info = w.inputs(0)
        out = Path(info["out"])
        path = world.standing.record_path(correction)
        self.assertRegex(info["text"], r"(?i)correct.*earlier repl.*which")
        self.assertEqual(self.listed(info), [correction, uncertain, dismissed])
        w.assertion_ok(world.stand("settle", "--out", out, "--empty"))
        picks = {correction: ["linked", first, second], uncertain: ["not certain", first], dismissed: None}
        w.assertion_ok(self.capture(info, *picks.items()))
        trace = world.log_rows("standing-capture")[-1]["outcomes"]
        for ref, pick in picks.items():
            row = json.loads(world.standing.record_path(ref).read_text())
            expected = pick or ["dismissed"]
            self.assertEqual([row["status"], *row["reply_ids"]], expected)
            self.assertEqual(trace[world.standing.record_path(ref).stem[:16]], expected[0])
        self.assertEqual(self.listed(info), [])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(path.read_text()), dict(t3_home=str(w.t3), thread_id="chat",
                         message_id=correction, status="linked", reply_ids=[first, second]))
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
        self.assertNotIn("both still pending", str(support.log_lines()))


if __name__ == "__main__":
    unittest.main()
