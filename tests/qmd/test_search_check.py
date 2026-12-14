"""qmd-search-check (docs/qmd.md, "Search check"), run against a stub `qmd`. The real index is never called.

Every run uses a scratch HOME and a PATH that holds only the stub's own folder (or nothing), and the script and the stub both run under
sys.executable, so the real ~/.local/bin/qmd can never be reached.
"""
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import inproc  # noqa: E402  (a script run in this process after its first real start: tests/support/inproc.py)
SCRIPT = REPO / "dot_local/bin/executable_qmd-search-check"
REAL_QUERIES = REPO / "tests/qmd/search-check/queries.json"

# The tests give the script a bare environment (a PATH of one folder, a scratch HOME). The folder Python writes its bytecode to is not a setting of
# the run's own: left out, every start compiles the standard library again (about 0.2 s of CPU per start in the kgate pod, which has no .pyc of its own).
BYTECODE = {k: os.environ[k] for k in ("PYTHONPYCACHEPREFIX",) if k in os.environ}

LIST_OK = ("notes (qmd://notes/)\n  Pattern:  */*.md\n\nrecaps (qmd://recaps/)\n  Pattern:  */*.md\n\n"
           "sessions (qmd://sessions/) [excluded]\nclaude-sessions (qmd://claude-sessions/) [excluded]\n"
           "codex-sessions (qmd://codex-sessions/) [excluded]\n")
NAMES = ["notes", "recaps", "sessions", "claude-sessions", "codex-sessions"]

STUB = """#!%s
import json, os, sys
here = os.path.dirname(os.path.realpath(__file__))
cfg = json.load(open(os.path.join(here, "cfg.json")))
args = sys.argv[1:]
busy = os.path.join(here, "busy")
overlap = False
try:
    os.close(os.open(busy, os.O_CREAT | os.O_EXCL))
except FileExistsError:
    overlap = True
with open(os.path.join(here, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"args": args, "xdg": os.environ.get("XDG_STATE_HOME"), "overlap": overlap}) + "\\n")
try:
    if args[:2] == ["collection", "list"]:
        if cfg["list"] == "fail":
            sys.exit(2)
        if cfg["list"] == "ok":
            sys.stdout.write(cfg["list_text"])
    elif args[0] == "search":
        terms = args[1]
        if terms in cfg.get("exit_terms", []):
            sys.exit(3)
        if "raw" in cfg:
            sys.stdout.write(cfg["raw"])
        else:
            cs = [args[i + 1] for i, a in enumerate(args) if a == "-c"]
            arm = "all" if "sessions" in cs else "default"
            print(json.dumps([{"file": x} for x in cfg["results"].get(terms, {}).get(arm, [])]))
finally:
    os.unlink(busy)
""" % sys.executable

QUESTIONS = [
    {"id": "Q01", "gold": "notes/a.md", "terms": ["alpha", "beta"]},
    {"id": "Q03", "gold": "recaps/readme.md", "terms": ["gamma"]},   # Q02 does not exist, as in the real file
    {"id": "Q04", "gold": "sessions/c.md", "terms": ["delta", "epsilon"]},  # only a search that includes the transcripts finds it
]
RESULTS = {
    "alpha beta": {"default": ["qmd://notes/a.md", "qmd://notes/x.md"], "all": ["qmd://notes/a.md"]},
    "gamma": {"default": ["qmd://recaps/README.md"], "all": ["qmd://recaps/README.md"]},  # upper case against a lower-case gold
    "delta epsilon": {"default": ["qmd://notes/z.md"], "all": ["qmd://sessions/c.md", "qmd://notes/z.md"]},
}
LINE = r"arm %s: hit@5 %d of %d, \d+\.\d\d s per search \(mean\), max \d+\.\d\d s"


def load_script():
    loader = importlib.machinery.SourceFileLoader("qmd_search_check", str(SCRIPT))
    spec = importlib.util.spec_from_loader("qmd_search_check", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class SearchCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state = self.tmp / "real-state"  # stands in for the real XDG_STATE_HOME; nothing may land in it
        self.state.mkdir()
        self.qfile = self.tmp / "queries.json"
        self.qfile.write_text(json.dumps({"preregistered": {}, "rules": {}, "queries": QUESTIONS}))

    def stub(self, folder, **cfg):
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        cfg.setdefault("list", "ok")
        cfg.setdefault("list_text", LIST_OK)
        cfg.setdefault("results", RESULTS)
        (folder / "cfg.json").write_text(json.dumps(cfg))
        (folder / "qmd").write_text(STUB)
        (folder / "qmd").chmod(0o755)
        return folder

    def calls(self, folder):
        f = Path(folder) / "calls.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def run_check(self, args=(), path_dirs=(), script=SCRIPT, real=False, **env):
        """The script on a stub qmd. In this process (tests/support/inproc.py: the first run of the script, and of the stub, is a real start) unless
        `real`: a test of two searches at once starts a process. A copy of the script is the same command: only its first run is a real start."""
        e = {"PATH": os.pathsep.join(str(d) for d in path_dirs), "HOME": str(self.home), "XDG_STATE_HOME": str(self.state), **BYTECODE}
        e.update({k: str(v) for k, v in env.items()})
        if real:
            r = subprocess.run([sys.executable, str(script)] + list(args), env=e, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        else:
            r = inproc.run(script, *args, env=e, timeout=60, isolated=False, command=str(SCRIPT))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def searches(self, folder):
        return [c for c in self.calls(folder) if c["args"][0] == "search"]

    # --- scores, arms, format -------------------------------------------------------------------------------------------------------

    def test_both_arms_score_and_print(self):
        stub = self.stub(self.tmp / "bin")
        r = self.run_check(["--queries", self.qfile], [stub])
        lines = r.stdout.splitlines()
        self.assertEqual(len(lines), 4, r.stdout)
        self.assertRegex(lines[0], "^" + LINE % ("default", 2, 3) + "$")
        self.assertEqual(lines[1], "missed: Q04")  # the item's own id, not its position
        self.assertRegex(lines[2], "^" + LINE % ("all", 3, 3) + "$")
        self.assertEqual(lines[3], "missed: none")
        self.assertEqual(r.stderr, "")

    def test_default_arm_has_no_scope_flag_and_all_arm_names_every_collection(self):
        stub = self.stub(self.tmp / "bin")
        self.run_check(["--queries", self.qfile], [stub])
        s = self.searches(stub)
        self.assertEqual(len(s), 6)
        for c in s[:3]:
            self.assertNotIn("-c", c["args"])
            self.assertEqual(c["args"][2:6], ["-n", "5", "--format", "json"])
        self.assertEqual([c["args"][1] for c in s[:3]], ["alpha beta", "gamma", "delta epsilon"])
        for c in s[3:]:
            a = c["args"]
            self.assertEqual([a[i + 1] for i, x in enumerate(a) if x == "-c"], NAMES)  # the three [excluded] ones too
        self.assertEqual([c["args"][1] for c in s[3:]], ["alpha beta", "gamma", "delta epsilon"])

    def test_one_search_at_a_time_and_one_collection_list(self):
        stub = self.stub(self.tmp / "bin")
        self.run_check(["--queries", self.qfile], [stub], real=True)  # the overlap check needs real, separate processes
        calls = self.calls(stub)
        self.assertEqual(len(self.searches(stub)), 6)
        self.assertEqual(len([c for c in calls if c["args"][:2] == ["collection", "list"]]), 1)
        self.assertFalse([c for c in calls if c["overlap"]])

    def test_no_call_reaches_the_real_state_dir(self):
        stub = self.stub(self.tmp / "bin")
        self.run_check(["--queries", self.qfile], [stub])
        calls = self.calls(stub)
        self.assertEqual(len(calls), 7)
        for c in calls:
            self.assertTrue(c["xdg"])
            self.assertNotEqual(c["xdg"], str(self.state))
        self.assertEqual([x.name for x in self.state.iterdir()], ["qmd-search-check"])  # only our own run log; no agent-ops/search.jsonl
        self.assertFalse((self.state / "agent-ops").exists())

    def test_only_the_first_five_files_count(self):
        gold = {"id": "Q09", "gold": "notes/g.md", "terms": ["seven"]}
        q = self.tmp / "q.json"
        q.write_text(json.dumps({"queries": [gold]}))
        seven = ["qmd://notes/%d.md" % i for i in range(5)] + ["qmd://notes/g.md", "qmd://notes/h.md"]
        stub = self.stub(self.tmp / "bin", results={"seven": {"default": seven, "all": seven}})
        r = self.run_check(["--queries", q], [stub])
        self.assertIn("hit@5 0 of 1", r.stdout)
        self.assertIn("missed: Q09", r.stdout)
        seven[4], seven[5] = seven[5], seven[4]  # gold now fifth
        stub = self.stub(self.tmp / "bin", results={"seven": {"default": seven, "all": seven}})
        self.assertIn("hit@5 1 of 1", self.run_check(["--queries", q], [stub]).stdout)

    # --- the run log ----------------------------------------------------------------------------------------------------------------

    def log(self):
        f = self.state / "qmd-search-check/log.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def test_a_run_appends_one_structured_record(self):
        stub = self.stub(self.tmp / "bin")
        self.run_check(["--queries", self.qfile], [stub])
        self.run_check(["--queries", self.qfile], [stub])
        recs = self.log()
        self.assertEqual(len(recs), 2)  # appended, not overwritten
        r = recs[0]
        self.assertEqual((r["action"], r["outcome"], r["error"]), ("qmd-search-check", "ok", None))
        self.assertRegex(r["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(r["queries"], str(self.qfile))
        self.assertEqual(r["qmd"], str(stub / "qmd"))
        self.assertIsInstance(r["duration_s"], float)
        self.assertEqual(set(r["arms"]), {"default", "all"})
        d, a = r["arms"]["default"], r["arms"]["all"]
        self.assertEqual((d["hits"], d["total"], d["missed"], d["search_errors"]), (2, 3, ["Q04"], 0))
        self.assertEqual((a["hits"], a["total"], a["missed"], a["search_errors"]), (3, 3, [], 0))
        for arm in (d, a):
            self.assertIsInstance(arm["mean_s"], float)
            self.assertLessEqual(arm["mean_s"], arm["max_s"])

    def test_failed_searches_are_counted_in_the_log(self):
        stub = self.stub(self.tmp / "bin", exit_terms=["gamma"])
        self.run_check(["--queries", self.qfile], [stub])
        (r,) = self.log()
        self.assertEqual(r["arms"]["default"]["search_errors"], 1)
        self.assertEqual(r["arms"]["all"]["search_errors"], 1)
        self.assertEqual(r["arms"]["default"]["missed"], ["Q03", "Q04"])
        self.assertEqual(r["outcome"], "partial")  # some searches failed: not "ok"
        for arm in ("default", "all"):
            self.assertEqual(r["arms"][arm]["failures"], [{"id": "Q03", "why": "exit 3"}])

    def test_every_search_failing_is_an_error_record(self):
        stub = self.stub(self.tmp / "bin", exit_terms=["alpha beta", "gamma", "delta epsilon"])
        self.run_check(["--queries", self.qfile], [stub])
        (r,) = self.log()
        self.assertEqual(r["outcome"], "error")
        self.assertEqual([f["id"] for f in r["arms"]["all"]["failures"]], ["Q01", "Q03", "Q04"])

    def test_a_search_that_prints_no_json_list_is_logged_with_its_reason(self):
        stub = self.stub(self.tmp / "bin", raw="not json")
        self.run_check(["--queries", self.qfile], [stub])
        (r,) = self.log()
        self.assertEqual(r["outcome"], "error")
        self.assertEqual(r["arms"]["default"]["failures"][0], {"id": "Q01", "why": "did not print a JSON list of files"})

    def test_an_empty_collection_list_names_why_arm_all_was_skipped(self):
        stub = self.stub(self.tmp / "bin", list="empty")
        self.run_check(["--queries", self.qfile], [stub])
        (r,) = self.log()
        self.assertEqual(r["outcome"], "partial")
        self.assertIn("showed no collections", r["error"])

    def test_a_skipped_arm_all_is_a_partial_record(self):
        stub = self.stub(self.tmp / "bin", list="fail")
        self.run_check(["--queries", self.qfile], [stub])
        (r,) = self.log()
        self.assertEqual(r["outcome"], "partial")
        self.assertIn("arm all skipped", r["error"])
        self.assertIn("collection list failed (exit 2)", r["error"])
        self.assertEqual(set(r["arms"]), {"default"})

    def test_early_exits_are_logged_with_the_reason(self):
        stub = self.stub(self.tmp / "bin")
        missing = self.tmp / "no/such.json"
        self.run_check(["--queries", missing], [stub])
        self.run_check(["--queries", self.qfile], [], QMD_BIN=self.tmp / "nope")
        self.run_check(["--queries", self.qfile])  # no qmd anywhere
        recs = self.log()
        self.assertEqual(len(recs), 3)
        for r in recs:
            self.assertEqual((r["outcome"], r["arms"]), ("error", {}))
            self.assertTrue(r["error"])
            self.assertIsInstance(r["duration_s"], float)
        self.assertIn(str(missing), recs[0]["error"])
        self.assertEqual(recs[0]["queries"], str(missing))
        self.assertIn("QMD_BIN", recs[1]["error"])
        self.assertIn("no qmd found", recs[2]["error"])

    def test_default_lookup_logs_the_file_it_used(self):
        root = self.tmp / "S"
        script = self.copy_script(root)
        self.write_queries(root / "tests/qmd/search-check/queries.json", "checkout")
        stub = self.stub(self.tmp / "bin")
        self.run_check([], [stub], script=script)
        (r,) = self.log()
        self.assertEqual(r["queries"], str(root.resolve() / "tests/qmd/search-check/queries.json"))

    def test_an_unwritable_log_is_a_note_and_still_exit_0(self):
        stub = self.stub(self.tmp / "bin")
        (self.state / "qmd-search-check").write_text("a file where the folder should be")
        r = self.run_check(["--queries", self.qfile], [stub])
        self.assertIn("could not write", r.stderr)
        self.assertIn("hit@5 2 of 3", r.stdout)

    def test_log_probe_sees_a_record(self):
        probe = REPO / "dot_local/share/agent-harness/bin/executable_log-probe"
        stub = self.stub(self.tmp / "bin")
        # a clean environment: no QMD_BIN, no real PATH, and log-probe's own log lands in a scratch state folder
        env = {"HOME": str(self.home), "XDG_STATE_HOME": str(self.tmp / "probe-state"), "PATH": str(stub), **BYTECODE}
        r = subprocess.run([sys.executable, str(probe), "--expect", '"action": *"qmd-search-check"', "--", sys.executable, str(SCRIPT), "--queries", str(self.qfile)],
                           env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.searches(stub)), 6)   # the stub was the qmd that ran, not a real one
        self.assertFalse((self.state / "log-probe").exists())   # nothing landed in the caller's state

    # --- which qmd ------------------------------------------------------------------------------------------------------------------

    def test_qmd_bin_beats_home_and_path(self):
        bin_ = self.stub(self.tmp / "explicit")
        home = self.stub(self.home / ".local/bin")
        path = self.stub(self.tmp / "onpath")
        self.run_check(["--queries", self.qfile], [path], QMD_BIN=bin_ / "qmd")
        self.assertEqual(len(self.searches(bin_)), 6)
        self.assertEqual(self.calls(home), [])
        self.assertEqual(self.calls(path), [])

    def test_home_local_bin_beats_path(self):
        home = self.stub(self.home / ".local/bin")
        path = self.stub(self.tmp / "onpath")
        self.run_check(["--queries", self.qfile], [path])
        self.assertEqual(len(self.searches(home)), 6)
        self.assertEqual(self.calls(path), [])

    def test_a_qmd_on_path_alone_works(self):
        path = self.stub(self.tmp / "onpath")
        self.run_check(["--queries", self.qfile], [path])
        self.assertEqual(len(self.searches(path)), 6)

    def test_qmd_bin_that_is_missing_is_one_note_and_no_fallback(self):
        home = self.stub(self.home / ".local/bin")
        path = self.stub(self.tmp / "onpath")
        r = self.run_check(["--queries", self.qfile], [path], QMD_BIN=self.tmp / "nope")
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
        self.assertIn("QMD_BIN", r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertEqual(self.calls(home), [])
        self.assertEqual(self.calls(path), [])

    def test_no_qmd_at_all_is_one_note(self):
        r = self.run_check(["--queries", self.qfile])
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
        self.assertEqual(r.stdout, "")

    # --- a qmd that misbehaves ------------------------------------------------------------------------------------------------------

    def test_a_search_that_exits_non_zero_is_a_miss_and_the_rest_still_score(self):
        stub = self.stub(self.tmp / "bin", exit_terms=["gamma"])
        r = self.run_check(["--queries", self.qfile], [stub])
        self.assertRegex(r.stdout, LINE % ("default", 1, 3))
        self.assertIn("missed: Q03 Q04", r.stdout)
        self.assertRegex(r.stdout, LINE % ("all", 2, 3))
        self.assertIn("missed: Q03", r.stdout)
        self.assertIn("Q03: search failed (exit 3)", r.stderr)

    def test_a_reply_that_is_not_a_list_of_files_is_a_miss(self):
        for raw in ("not json at all", "{}", "[1, 2]", '[{"title": "x"}]'):
            with self.subTest(raw=raw):
                shutil.rmtree(self.tmp / "bin", ignore_errors=True)
                stub = self.stub(self.tmp / "bin", raw=raw)
                r = self.run_check(["--queries", self.qfile], [stub])
                self.assertRegex(r.stdout, LINE % ("default", 0, 3))
                self.assertRegex(r.stdout, LINE % ("all", 0, 3))
                self.assertIn("did not print a JSON list of files", r.stderr)

    def test_an_empty_reply_is_a_clean_miss(self):
        stub = self.stub(self.tmp / "bin", raw="[]")
        r = self.run_check(["--queries", self.qfile], [stub])
        self.assertRegex(r.stdout, LINE % ("default", 0, 3))
        self.assertEqual(r.stderr, "")

    def test_a_collection_list_that_fails_or_is_empty_skips_arm_all(self):
        for mode in ("fail", "empty"):
            with self.subTest(mode=mode):
                shutil.rmtree(self.tmp / "bin", ignore_errors=True)
                stub = self.stub(self.tmp / "bin", list=mode)
                r = self.run_check(["--queries", self.qfile], [stub])
                self.assertRegex(r.stdout, LINE % ("default", 2, 3))
                self.assertIn("arm all: skipped (no collection list)", r.stdout)
                self.assertNotIn("hit@5 3 of 3", r.stdout)
                s = self.searches(stub)
                self.assertEqual(len(s), 3)  # nothing ran without -c flags as "all"
                self.assertTrue(all("-c" not in c["args"] for c in s))

    # --- the questions file ---------------------------------------------------------------------------------------------------------

    def test_a_missing_explicit_queries_path_is_named_and_the_default_is_not_used(self):
        root = self.tmp / "S"
        script = self.copy_script(root)
        default = root / "tests/qmd/search-check/queries.json"
        default.parent.mkdir(parents=True)
        default.write_text(self.qfile.read_text())
        stub = self.stub(self.tmp / "bin")
        missing = self.tmp / "no/such.json"
        r = self.run_check(["--queries", missing], [stub], script=script)
        self.assertIn(str(missing), r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertEqual(self.calls(stub), [])

    def test_bad_queries_files_are_one_message_and_no_search(self):
        good = QUESTIONS[0]
        bad = {
            "a bare list": json.dumps(QUESTIONS),
            "no queries key": "{}",
            "empty queries": json.dumps({"queries": []}),
            "no gold": json.dumps({"queries": [{"id": "Q1", "terms": ["a"]}]}),
            "no id": json.dumps({"queries": [{"gold": "a/b.md", "terms": ["a"]}]}),
            "empty terms": json.dumps({"queries": [dict(good, terms=[])]}),
            "terms not strings": json.dumps({"queries": [dict(good, terms=[1])]}),
            "invalid json": "{not json",
        }
        stub = self.stub(self.tmp / "bin")
        for name, text in bad.items():
            with self.subTest(name):
                q = self.tmp / "bad.json"
                q.write_text(text)
                r = self.run_check(["--queries", q], [stub])
                self.assertIn(str(q), r.stderr)
                self.assertEqual(r.stdout, "")
        self.assertEqual(self.calls(stub), [])

    def copy_script(self, root):
        dest = root / "a/b/qmd-search-check"  # parents[2] of this is `root`, as bin/ is two folders under a checkout
        dest.parent.mkdir(parents=True)
        shutil.copy(SCRIPT, dest)
        return dest

    def write_queries(self, path, term):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"queries": [{"id": "Q77", "gold": "notes/a.md", "terms": [term]}]}))

    def test_default_lookup_prefers_the_checkout_over_home(self):
        root = self.tmp / "S"
        script = self.copy_script(root)
        rel = "tests/qmd/search-check/queries.json"
        self.write_queries(root / rel, "checkout")
        self.write_queries(self.home / ".local/share/chezmoi" / rel, "homecopy")
        stub = self.stub(self.tmp / "bin")
        r = self.run_check([], [stub], script=script)
        self.assertIn("of 1", r.stdout)
        self.assertEqual({c["args"][1] for c in self.searches(stub)}, {"checkout"})

    def test_default_lookup_falls_back_to_home(self):
        root = self.tmp / "S"
        script = self.copy_script(root)
        self.write_queries(self.home / ".local/share/chezmoi/tests/qmd/search-check/queries.json", "homecopy")
        stub = self.stub(self.tmp / "bin")
        self.run_check([], [stub], script=script)
        self.assertEqual({c["args"][1] for c in self.searches(stub)}, {"homecopy"})

    def test_default_lookup_with_neither_names_both_and_runs_nothing(self):
        root = self.tmp / "S"
        script = self.copy_script(root)
        stub = self.stub(self.tmp / "bin")
        r = self.run_check([], [stub], script=script)
        self.assertIn(str(root.resolve() / "tests/qmd/search-check/queries.json"), r.stderr)
        self.assertIn(str(self.home / ".local/share/chezmoi/tests/qmd/search-check/queries.json"), r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertEqual(self.calls(stub), [])


class RealQueriesFileTest(unittest.TestCase):
    def test_the_shipped_file_has_25_valid_questions(self):
        qs = load_script().validate(json.loads(REAL_QUERIES.read_text()))
        self.assertEqual(len(qs), 25)
        self.assertEqual(len({q["id"] for q in qs}), 25)


if __name__ == "__main__":
    unittest.main()
