"""The personal hourly reader's handoff, with real input windows and settlement."""
import support
import datetime
import json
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

    def test_main_corrections_are_private_and_repeatable(self):
        w = world.World()
        w.thread("chat", "Personal")
        (w.t3 / "workflows").mkdir(exist_ok=True)
        (w.t3 / "workflows/decision.ts").write_text('const MAIN_THREAD_ID = "chat";\n')

        def message(minutes, text, role="assistant", thread="chat"):
            w.msg(world.iso(w.window(0)[0] + datetime.timedelta(minutes=minutes)), thread, text, role=role)
            return f"m{w.n}"

        edited = message(-55, "Updated after the correction")
        first = message(-50, "The export finished.")
        second = message(-40, "I delivered the file.")
        message(-10, "Unrelated." * 2000)
        correction = message(1, "Both steps are still pending.", "user")
        uncertain = message(2, "That earlier answer was wrong.", "user")
        message(3, "Thanks.", "user")
        later = message(4, "I have now sent it.")
        other = message(-2, "Elsewhere", thread="t-lead")
        table = world.TABLES + "messages"
        world.t3_store.add_column(w.t3, table, "updated_at", "created_at")
        world.t3_store.update(w.t3, table, "message_id", edited, updated_at=world.iso(w.window(0)[0] + datetime.timedelta(minutes=5)))
        info = w.inputs(0)
        out = Path(info["out"])
        handoff = out / "corrections.json"
        path = world.STATE / "standing/corrections.jsonl"

        def settle():
            return world.stand("settle", "--out", out, "--empty", env={"T3CODE_HOME": str(w.t3)})

        self.assertIn("corrections.json", info["text"])
        self.assertNotEqual(settle().returncode, 0)
        picks = {"message 2": ["linked", first, second], "message 3": ["not certain", first], "message 4": None}
        for bad in (edited, later, other, correction, "made up"):
            handoff.write_text(json.dumps({**picks, "message 2": ["linked", bad]}))
            self.assertNotEqual(settle().returncode, 0)
            self.assertFalse(path.exists())
        handoff.write_text(json.dumps(picks))
        w.assertion_ok(settle())
        w.assertion_ok(settle())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual(rows, [
            dict(thread_id="chat", message_id=correction, status="linked", reply_ids=[first, second]),
            dict(thread_id="chat", message_id=uncertain, status="not certain", reply_ids=[first]),
        ])
        self.assertEqual(world.tsv_rows(out / "NEW.tsv"), [])
        settled = world.log_rows("standing-settle")[-1]
        self.assertEqual((settled["corrections"], settled["uncertain"]), (1, 1))
        self.assertNotIn("Both steps", str(support.log_lines()))
