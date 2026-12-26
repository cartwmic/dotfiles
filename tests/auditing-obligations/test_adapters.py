"""adapt_inputs.py and the four adapters: any mix of inputs becomes readable source files and an index, a bad input is named, and a new adapter kind is one module.

Run: python3 tests/auditing-obligations/test_adapters.py
Fixtures (`fixtures/inputs/`): gh_issue_real.json is what `gh issue view --json` printed for a real issue; shartifact_export.json holds the shape `get_artifact` returned (its
comment threads are made up: the page read had none); plane_item.json is made up from the Plane tool's documented fields.
"""
import support  # first: keeps the run out of the real log
import json
import sys
import unittest
from pathlib import Path

import obligfix as fx

FIX = Path(__file__).resolve().parent / "fixtures" / "inputs"
sys.path.insert(0, str(support.SCRIPTS))
import adapters  # noqa: E402


def sources_text(out):
    return {p.name: p.read_text() for p in sorted((Path(out) / "sources").glob("*.md"))}


def index(out):
    rows = [l.split("\t") for l in (Path(out) / "SOURCES.tsv").read_text().splitlines()]
    return [dict(zip(rows[0], r)) for r in rows[1:]]


class AdapterTest(unittest.TestCase):
    def test_an_intent_file_is_split_into_blocks_that_keep_their_headings_and_fenced_code_whole(self):
        doc = adapters.ADAPTERS["intent"].read(FIX / "intent.md")
        refs = [(u.ref, u.text.splitlines()[0]) for u in doc.units]
        self.assertEqual(refs[0], ("intent.md:L6", "(under: Intent > Goal)"))  # a heading alone is context, not a unit; line numbers are the file's
        self.assertIn(("intent.md:L18", "(under: Intent > Out of scope)"), refs)
        self.assertTrue(any("code block kept whole" in u.text and "# not a heading" in u.text for u in doc.units))
        self.assertNotIn("vouched-file", "".join(u.text for u in doc.units))

    def test_a_shartifacts_export_gives_the_latest_revision_and_each_thread_with_its_replies_and_state(self):
        doc = adapters.ADAPTERS["shartifact"].read(FIX / "shartifact_export.json")
        text = "\n".join(f"{u.ref}|{u.author}|{u.text}" for u in doc.units)
        self.assertIn("artifact:abc123:v2:L", text)
        self.assertNotIn("Superseded text", text)            # revision 1 is not the page
        self.assertNotIn("vouched-file", text)
        self.assertIn("Keep the dashboard colours muted.", text)
        self.assertIn('On the page text: "The export runs before the report job."', text)
        self.assertIn("Thread status: open (page check: current)", text)
        self.assertIn("comment:t1:reply:1|agent|Reply by agent in the thread of comment:t1: Will do.", text)
        self.assertIn("Thread status: resolved", text)
        self.assertIn("comment:t1|owner|", text)

    def test_a_request_made_again_in_a_reply_has_its_own_reference_and_time(self):
        p, ask = fx.folder() / "again.json", "What is the latest count?"
        p.write_text(json.dumps({"threads": [{"id": "t1", "author": "owner", "body": ask, "created_at": "2030-01-01T08:00:00Z", "replies": [
            {"id": "r1", "author": "agent", "body": "12", "created_at": "2030-01-01T09:00:00Z"}, {"id": "r2", "author": "owner", "body": ask, "created_at": "2030-01-03T08:00:00Z"}]}]}))
        units = adapters.ADAPTERS["shartifact"].read(p).units
        self.assertEqual([(u.ref, u.time, u.author) for u in units if ask in u.text], [("comment:t1", "2030-01-01T08:00:00Z", "owner"), ("comment:t1:reply:r2", "2030-01-03T08:00:00Z", "owner")])

    def test_a_shartifacts_file_with_only_comments_or_only_the_page_is_read_and_one_with_neither_is_refused(self):
        data = json.loads((FIX / "shartifact_export.json").read_text())
        for name, body, expect in (("comments", data["comments"], "comment:t1"), ("page", data["artifact"], "artifact:abc123")):
            p = fx.folder() / f"{name}.json"
            p.write_text(json.dumps(body))
            self.assertIn(expect, " ".join(u.ref for u in adapters.ADAPTERS["shartifact"].read(p).units), name)
        p = fx.folder() / "none.json"
        p.write_text(json.dumps({"threads": []}))
        with self.assertRaises(ValueError):
            adapters.ADAPTERS["shartifact"].read(p)

    def test_a_real_github_issue_and_one_with_comments_read_with_title_state_body_and_each_comment_by_its_author(self):
        real = adapters.ADAPTERS["workitem"].read(FIX / "gh_issue_real.json")
        self.assertEqual(len(real.units), 1)
        self.assertEqual((real.units[0].author, real.units[0].ref), ("cartwmic", "github:https://github.com/cartwmic/dotfiles/issues/1371"))
        self.assertIn("State: OPEN", real.units[0].text)
        self.assertIn("graduate from count to once", real.units[0].text)
        withc = adapters.ADAPTERS["workitem"].read(FIX / "gh_issue_comments.json")
        self.assertEqual([(u.author, u.text.splitlines()[-1]) for u in withc.units][1], ("sam", "I will check the job order on Friday."))
        self.assertEqual(withc.units[1].ref, "github:https://github.com/acme/tools/issues/7#comment-1")

    def test_a_plane_work_item_is_read_from_html_with_its_state_and_comments(self):
        doc = adapters.ADAPTERS["workitem"].read(FIX / "plane_item.json")
        self.assertEqual(doc.units[0].ref, "plane:HOME-42")
        self.assertIn("State: In Progress", doc.units[0].text)
        self.assertIn("Rotate the certificate before it expires.\nTell Kelsey when done.", doc.units[0].text)
        self.assertEqual((doc.units[1].author, doc.units[1].text), ("Alex", "Starting on this today & tomorrow."))

    def test_a_list_of_items_is_read_and_a_json_file_that_is_no_work_item_names_the_file(self):
        p = fx.folder() / "list.json"
        p.write_text(json.dumps([json.loads((FIX / "gh_issue_comments.json").read_text()), json.loads((FIX / "plane_item.json").read_text())]))
        self.assertEqual(len(adapters.ADAPTERS["workitem"].read(p).units), 4)
        p.write_text(json.dumps({"hello": 1}))
        with self.assertRaises(ValueError) as e:
            adapters.ADAPTERS["workitem"].read(p)
        self.assertIn(str(p), str(e.exception))


class AdaptInputsTest(unittest.TestCase):
    def cut(self):
        out = fx.folder() / "cut"
        r = support.run("cut_window.py", support.session_record(fx.folder() / "rec.jsonl"), out, "--from", "2030-01-01T10:00:00Z", "--to", "2030-01-01T12:00:00Z")
        self.assertEqual(r.returncode, 0, r.stderr)
        return out

    def test_any_mix_of_the_four_kinds_is_written_as_source_files_and_every_input_is_in_the_index(self):
        cut, out = self.cut(), fx.folder() / "out"
        r = support.run("adapt_inputs.py", out, "--intent", FIX / "intent.md", "--shartifact", FIX / "shartifact_export.json", "--workitem", FIX / "gh_issue_real.json",
                        "--workitem", FIX / "plane_item.json", "--transcript", cut)
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = index(out)
        self.assertEqual([x["kind"] for x in rows[:5]], ["intent", "shartifact", "workitem", "workitem", "transcript"])
        files = sources_text(out)
        self.assertEqual(sorted("sources/" + n for n in files), sorted(x["file"] for x in rows))
        self.assertIn("## intent.md:L6 at no time [written by: document]", files["001-intent-intent.md-001.md"])
        transcript = [t for n, t in files.items() if "-transcript-" in n]
        self.assertTrue(any("[written by:" in t and "## line" in t for t in transcript))  # a chunk passes through as the cutter wrote it
        self.assertEqual(sum(int(x["units"]) for x in rows if x["kind"] == "workitem"), 3)  # the real issue (1) + the Plane item and its comment (2)
        self.assertEqual(support.log_lines()[-1]["action"], "adapt-inputs")

    def test_a_large_input_is_split_into_files_of_about_45000_characters_and_every_unit_is_kept(self):
        big = fx.folder() / "big.md"
        big.write_text("".join(f"Obligation paragraph number {i}. " + "word " * 300 + "\n\n" for i in range(80)))
        out = fx.folder() / "out"
        self.assertEqual(support.run("adapt_inputs.py", out, "--intent", big).returncode, 0)
        files = sources_text(out)
        self.assertGreater(len(files), 1)
        self.assertTrue(all(len(t) < 47000 for t in files.values()))
        self.assertEqual("".join(files.values()).count("## big.md:L"), 80)

    def test_an_input_that_cannot_be_read_is_named_and_nothing_is_written(self):
        out, bad = fx.folder() / "out", fx.folder() / "bad.json"
        bad.write_text("{not json")
        r = support.run("adapt_inputs.py", out, "--intent", FIX / "intent.md", "--workitem", bad, "--transcript", fx.folder() / "no-such-cut")
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"workitem {bad}", r.stderr)
        self.assertIn("transcript", r.stderr)
        self.assertFalse(out.exists())
        self.assertEqual(support.log_lines()[-1]["outcome"], "failed")

    def test_no_input_and_an_unknown_kind_file_are_refused_with_exit_2(self):
        self.assertEqual(support.run("adapt_inputs.py", fx.folder() / "o").returncode, 2)
        r = support.run("adapt_inputs.py", fx.folder() / "o", "--kind-file", "podcast=x.mp3")
        self.assertEqual(r.returncode, 2)
        self.assertIn("one of intent, shartifact, workitem, transcript", r.stderr)

    def test_kind_file_reads_any_registered_kind_and_a_new_adapter_is_one_module_in_the_registry(self):
        out = fx.folder() / "out"
        self.assertEqual(support.run("adapt_inputs.py", out, "--kind-file", f"intent={FIX / 'intent.md'}").returncode, 0)
        self.assertEqual(index(out)[0]["kind"], "intent")
        for kind, mod in adapters.ADAPTERS.items():
            self.assertEqual((mod.KIND, bool(mod.DESCRIBE), callable(mod.read)), (kind, True, True))

    def test_a_second_run_replaces_the_first_runs_source_files(self):
        out = fx.folder() / "out"
        support.run("adapt_inputs.py", out, "--intent", FIX / "intent.md", "--workitem", FIX / "plane_item.json")
        support.run("adapt_inputs.py", out, "--intent", FIX / "intent.md")
        self.assertEqual(len(sources_text(out)), 1)


if __name__ == "__main__":
    unittest.main()
