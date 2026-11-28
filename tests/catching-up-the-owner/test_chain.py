"""The scripts in the order a caller runs them, each fed the real output of the one before, on made-up data: window, cutter, live state, ledger, page check,
publish. It ends on a printed link.

Run: python3 -m unittest discover -s tests/catching-up-the-owner -p 'test_chain.py'
"""
import support  # first: keeps the run out of the real logs
import json
import unittest

import test_ledger_window as ledger
import test_live_state as live
import test_publish as publish
import test_window as window

PAGE = """As at 2030-01-01 11:00 UTC, since his message at 2030-01-01 10:00 UTC. Checked by one fresh reader.

## Needs you
- Nothing

## You should know
- The export order was answered.

## Decided without you
- The export runs first.

## Done
- The export change is merged: https://github.com/acme/tools/pull/1

## Running now
- Nothing

## Waiting
- Nothing
"""


class ChainTest(unittest.TestCase):
    def test_each_script_takes_the_real_output_of_the_one_before_and_the_last_prints_a_link(self):
        work = support.scratch_dir()
        record = support.record(work / "record.jsonl", [
            support.turn("user", "2030-01-01T10:00:00.000Z", window.OWN_LAST),
            support.turn("assistant", "2030-01-01T10:20:00.000Z", support.said("The export change is merged: https://github.com/acme/tools/pull/1")),
            support.turn("user", "2030-01-01T10:30:00.000Z", window.OWN_REQUEST),
        ])
        out = work / "out"
        r = support.run("window.py", record, "--before", "2030-01-01T10:30:00Z", "--out", out)
        self.assertEqual(r.returncode, 0, r.stderr)
        start = json.loads((out / "WINDOW-START.json").read_text())["start"]

        r = support.run("cut_window.py", record, out / "chunks", "--from", start, "--to", "2030-01-01T11:00:00Z", scripts=support.AUDIT_SCRIPTS)
        self.assertEqual(r.returncode, 0, r.stderr)

        gh = support.fake_executable(work / "fake-gh", live.FAKE_GH)
        r = support.run("live_state.py", out / "chunks", "--out", out / "LIVE.tsv", "--gh", gh)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([l.split("\t")[:4] for l in (out / "LIVE.tsv").read_text().splitlines()[1:]], [["acme/tools", "1", "MERGED", "aaa111"]])

        fake_ledger = support.fake_executable(work / "fake-ledger", 'case "$2" in\n' + "".join(f"  {k}) echo '{json.dumps(v)}' ;;\n" for k, v in ledger.LEDGER.items()) + "  grants) echo '[]' ;;\n  *) exit 1 ;;\nesac\n")
        r = support.run("ledger_join.py", "dump", out / "ledger", "--ledger", fake_ledger, scripts=support.AUDIT_SCRIPTS)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = support.run("ledger_window.py", "--ledger-dir", out / "ledger", "--workstream", ledger.WS, "--from", start, "--to", "2030-01-01T11:00:00Z", "--out", out / "LEDGER-ROWS.tsv")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("asks answered", r.stdout)

        messages = [json.loads(l) for l in (out / "OWNER-MESSAGES.jsonl").read_text().splitlines()]
        self.assertTrue(messages)
        (out / "OUTCOMES.tsv").write_text("".join(f"{m['id']}\tThe export order was answered\n" for m in messages))
        (out / "CATCH-UP.md").write_text(PAGE)
        r = support.run("page_check.py", out / "CATCH-UP.md", "--messages", out / "OWNER-MESSAGES.jsonl", "--outcomes", out / "OUTCOMES.tsv")
        self.assertEqual(r.returncode, 0, r.stdout)

        service = publish.Service()
        try:
            r = support.run("publish.py", out / "CATCH-UP.md", "--title", "Catch-up", "--base", service.base)
        finally:
            service.close()
        self.assertEqual(r.stdout.strip(), f"{service.base}/view/page42")
        self.assertEqual(len(service.posts), 1)
        ran = {l["script"]: l for l in support.log_lines() if l.get("folder") == str(out)}
        self.assertEqual(sorted(ran), ["ledger_window.py", "live_state.py", "page_check.py", "publish.py", "window.py"])
        self.assertEqual(ran["publish.py"]["page"], "page42")


if __name__ == "__main__":
    unittest.main()
