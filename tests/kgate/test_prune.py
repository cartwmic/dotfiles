"""Tests for `kgate prune` (docs/kgate.md, "Prune").

The decision (`prune_plan`) is called directly. The real script also runs as a process against a fake state folder in a scratch
XDG_STATE_HOME (old, young, running, logged, journal-cited and PR-cited jobs, and things that are not job folders), with a fake `gh`
first on PATH: nothing reaches GitHub, and the folder is checked from outside before and after.
"""
import contextlib
import datetime
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_kgate as T  # noqa: E402
import inproc  # noqa: E402
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

K = T.K
# test_kgate deletes its rendered script when its own module ends, which can come before this module runs, so render a copy here. A script that KGATE_SCRIPT names
# (the CI script renders it once for every process) is never deleted by a module: use it as it is, with no chezmoi run of its own.
if T.SCRIPT_IS_SHARED:
    SCRIPT = T.SCRIPT
else:
    _SCRIPT_DIR = tempfile.mkdtemp(prefix="kgate-prune-script-")
    SCRIPT = Path(_SCRIPT_DIR) / "kgate"
    SCRIPT.write_text(T.render_script("personal"))
    SCRIPT.chmod(0o755)


def one_mib(name):
    """1 MiB that differs from folder to folder (its own name over and over), so content moved from one folder to another shows in the digest."""
    unit = (name + "\n").encode()
    return (unit * (2**20 // len(unit) + 1))[:2**20]


NOW = datetime.datetime.now(datetime.timezone.utc)
DAY = 86400

# gh stand-in: `api user/repos` prints FAKE_GH_REPOS; `pr list -R X` prints FAKE_GH_PRS[X]; FAKE_GH_FAIL makes every call fail.
FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
if os.environ.get("FAKE_GH_FAIL"):
    sys.stderr.write(os.environ["FAKE_GH_FAIL"] + "\nsecond line\n")
    sys.exit(1)
a = sys.argv[1:]
if a[:2] == ["api", "user/repos"]:
    print(os.environ.get("FAKE_GH_REPOS", ""))
elif a[:2] == ["pr", "list"]:
    print(json.dumps(json.loads(os.environ.get("FAKE_GH_PRS", "{}")).get(a[a.index("-R") + 1], [])))
else:
    sys.exit("fake gh: unexpected " + " ".join(a))
'''


def jid(days_old, pid):
    return "kgate-%d-%d" % (int(NOW.timestamp() - days_old * DAY), pid)


def iso(days_old):
    return (NOW - datetime.timedelta(days=days_old)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Plan(unittest.TestCase):
    def test_each_reason_keeps_and_the_rest_goes(self):
        old = [jid(20, n) for n in range(1, 7)]
        young = jid(1, 9)
        delete, kept, n_young = K.prune_plan(old + [young], NOW, {old[0]}, {old[1]}, {old[2]}, {old[3]})
        self.assertEqual(delete, sorted(old[4:]))
        self.assertEqual(kept, {"running": [old[0]], "logged": [old[1]], "journal": [old[2]], "pr": [old[3]]})
        self.assertEqual(n_young, 1)

    def test_the_age_line_is_three_days(self):
        just_over, just_under = jid(3.01, 1), jid(2.99, 2)
        delete, _, young = K.prune_plan([just_over, just_under], NOW, set(), set(), set(), set())
        self.assertEqual((delete, young), ([just_over], 1))


def tree_digest(root):
    """Every path under root and a checksum over each file's whole content: equal before and after means nothing changed. The names go through sha256 and the content
    through crc32, which sees every changed, added, dropped or cut byte and costs a sixth of what sha256 does over the seven 1 MiB files each test makes."""
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in sorted(os.walk(root)):
        dirnames.sort()
        for name in sorted(dirnames + filenames):
            p = os.path.join(dirpath, name)
            h.update((os.path.relpath(p, root) + "\0").encode())
            if os.path.isfile(p) and not os.path.islink(p):
                h.update(zlib.crc32(Path(p).read_bytes()).to_bytes(4, "big"))
    return h.hexdigest()


class Process(unittest.TestCase):
    """The script as a process. Each job folder holds one 1 MiB file, so a folder reads 1.0 MiB whatever the filesystem charges for the directory itself."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kgate-prune-"))
        self.xdg = self.tmp / "xdg"
        self.state = self.xdg / "kgate"
        (self.state / "active").mkdir(parents=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "gh").write_text(FAKE_GH)
        (self.bin / "gh").chmod(0o755)
        self.ids = {n: jid(20, i) for i, n in enumerate(("old", "running", "logged", "cited", "pr", "other"), 1)}
        self.ids["young"] = jid(1, 50)
        for fid in self.ids.values():
            self.job_dir(fid)
        (self.state / ("kgate-1-1.out")).write_text("a plain file named like a job folder")
        (self.state / "merged-1-1.out").mkdir()
        (self.state / "merged-1-1.out" / "verdict.txt").write_text("VERDICT: PASSED\n")
        (self.state / "split-1-1").mkdir()
        (self.state / (self.ids["old"] + ".log")).write_text("a job's log\n")
        os.symlink(self.state / "active", self.state / "kgate-2-2.out")
        (self.state / "active" / (self.ids["running"] + ".json")).write_text("{}")
        self.write_log([(self.ids["logged"], 5, "coordinator")])
        self.journal = self.xdg / "coordinator-ci" / "main-journeys.jsonl"
        self.write_journal({"cited": [self.ids["cited"]]})
        self.prs = {"o/coordinator": [{"number": 7, "body": "## Proven\nran %s on kgate\n" % self.ids["pr"]}]}
        self.repos = "o/coordinator\no/other\n"

    def tearDown(self):
        subprocess.run(["rm", "-rf", str(self.tmp)])

    def job_dir(self, fid):
        d = self.state / (fid + ".out")
        d.mkdir()
        (d / "journeys.log").write_bytes(one_mib(fid))   # real blocks, not a hole, so the folder reads 1.0 MiB

    def write_log(self, rows, nul_line=None):
        """log.jsonl with one record per row; `nul_line` (bytes, no newline) goes in as line 2, after the first row."""
        with open(self.state / "log.jsonl", "wb") as f:
            for n, (fid, days, repo) in enumerate(rows):
                f.write(json.dumps({"id": fid, "start": iso(days), "repo": repo, "exit": 0}).encode() + b"\n")
                if n == 0 and nul_line is not None:
                    f.write(nul_line + b"\n")
            f.write(json.dumps({"id": jid(30, 99), "start": iso(30), "repo": "scratch-clone", "exit": 0}).encode() + b"\n")

    def write_journal(self, runs):
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        with open(self.journal, "w") as j:
            for name, ids in runs.items():
                receipt = self.xdg / "coordinator-ci" / (name + "-cluster.log")
                receipt.write_text("".join("merged: %s/%s.out\n" % (self.state, i) for i in ids))
                j.write(json.dumps({"tip": "a" * 40, "verdict": "pass", "receipts": {"cluster": str(receipt)}}) + "\n")
            j.write(json.dumps({"tip": "b" * 40, "verdict": "flake", "issue": 1}) + "\n")  # a flake ruling names no receipts

    def environment(self, **env):
        e = dict(os.environ, XDG_STATE_HOME=str(self.xdg), PATH="%s:%s" % (self.bin, os.environ["PATH"]), FAKE_GH_REPOS=self.repos, FAKE_GH_PRS=json.dumps(self.prs))
        e.update(env)
        return e

    # One test starts the script as a process (REAL_START); the others call its main in this process, which is the same code without the second Python start.
    REAL_START = {"test_dry_run_says_what_it_would_remove_and_changes_nothing"}

    def prune(self, *args, **env):
        e = self.environment(**env)
        if self._testMethodName in self.REAL_START:
            return subprocess.run([sys.executable, str(SCRIPT), "prune", *args], capture_output=True, text=True, env=e, timeout=60)
        return inproc.run_client(SCRIPT, None, ["prune", *args], os.getcwd(), e, [], inproc.Clock(), split=True)

    def present(self):
        return {n for n, fid in self.ids.items() if (self.state / (fid + ".out")).is_dir()}

    @pruned
    def test_dry_run_says_what_it_would_remove_and_changes_nothing(self):
        before = tree_digest(self.state)
        r = self.prune()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(tree_digest(self.state), before)
        lines = r.stdout.splitlines()
        self.assertEqual([l for l in lines if l.startswith("would delete kgate-")], ["would delete %s.out  %s" % (self.ids[n], "1.0 MiB") for n in ("old", "other")])
        self.assertIn("would delete 2 folders, 2.0 MiB (disk blocks) would be freed; kept 4 older than 3 days (running (active/ entry) 1, log.jsonl record in the last 7 days 1, "
                      "cited by the main-run journal 1, cited in an open PR body 1); 1 younger left alone", r.stdout)
        self.assertIn("PRs not scanned (no GitHub repo of that name that gh lists): scratch-clone", r.stdout)

    @pruned
    def test_delete_removes_exactly_the_planned_folders(self):
        job_folders = {i + ".out" for i in self.ids.values()}
        outside = {p.name for p in self.state.iterdir()} - job_folders
        before_log = (self.state / "log.jsonl").read_bytes()
        r = self.prune("--delete")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.present(), {"running", "logged", "cited", "pr", "young"})
        self.assertEqual({p.name for p in self.state.iterdir()} - job_folders - {"prune.jsonl"}, outside)  # everything that is not a job folder is still there
        for kept in ("active", "log.jsonl", "kgate-1-1.out", "kgate-2-2.out", "merged-1-1.out", "split-1-1", self.ids["old"] + ".log"):
            self.assertTrue((self.state / kept).exists() or (self.state / kept).is_symlink(), kept)
        self.assertEqual((self.state / "log.jsonl").read_bytes(), before_log)
        self.assertTrue((self.state / "active" / (self.ids["running"] + ".json")).exists())
        rec = json.loads((self.state / "prune.jsonl").read_text())
        self.assertEqual(rec["deleted"], 2)
        self.assertTrue(2 * 2**20 <= rec["bytes"] < 2 * 2**20 + 65536, rec)

    def test_a_job_with_no_journal_present_is_not_a_refusal(self):
        self.journal.unlink()
        r = self.prune("--delete")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("journal not present", r.stdout)
        self.assertEqual(self.present(), {"running", "logged", "pr", "young"})  # nothing cites "cited" any more

    def refused(self, why, **env):
        before = tree_digest(self.state)
        for args in ((), ("--delete",)):
            with self.subTest(why, args=args):
                r = self.prune(*args, **env)
                self.assertEqual(r.returncode, 69, r.stdout + r.stderr)
                self.assertIn("refused, nothing deleted", r.stderr)
                self.assertEqual(tree_digest(self.state), before)
                self.assertEqual(self.present(), set(self.ids))
        return r

    def test_gh_failing_deletes_nothing_and_names_the_source(self):
        r = self.refused("gh fails", FAKE_GH_FAIL="HTTP 401: bad credentials")
        self.assertIn("open PR bodies: gh api user/repos --paginate failed: HTTP 401: bad credentials", r.stderr)

    def test_gh_missing_deletes_nothing(self):
        (self.bin / "gh").unlink()
        r = self.refused("no gh", PATH=str(self.bin))  # no gh and no python3 on PATH: the script is run by its interpreter path
        self.assertIn("open PR bodies", r.stderr)

    def test_an_unreadable_journal_receipt_deletes_nothing(self):
        (self.xdg / "coordinator-ci" / "cited-cluster.log").unlink()
        r = self.refused("receipt file gone")
        self.assertIn("main-journeys.jsonl line 1: receipt file", r.stderr)

    def test_a_journal_line_that_does_not_parse_deletes_nothing(self):
        with open(self.journal, "a") as f:
            f.write("{not json\n")
        r = self.refused("bad journal line")
        self.assertIn("line 3 does not parse", r.stderr)

    def test_a_missing_or_garbled_job_log_deletes_nothing(self):
        (self.state / "log.jsonl").write_text("{broken\n")
        self.assertIn("1 lines that do not parse", self.refused("garbled log").stderr)
        (self.state / "log.jsonl").unlink()
        self.assertIn("is missing", self.refused("no log").stderr)

    # The two shapes of the NUL line seen in the real log (dotfiles#774): 2,992 NUL bytes and nothing else, and 1,278 NUL bytes in front of a whole record
    # (a torn append). With the NULs taken out the first is empty and the second is the record. This one's job has no folder here and no other line names it.
    NUL_LINES = {
        "only NULs": (b"\0" * 2992, "skipped"),
        "NULs then a record": (b"\0" * 1278 + json.dumps({"id": jid(2, 777), "start": iso(2), "repo": "coordinator", "exit": 0}).encode(), "record kept"),
    }

    def nul_report(self, line, outcome, n=2):
        return "kgate prune: %s line %d holds %d NUL bytes: %s\n" % (self.state / "log.jsonl", n, line.count(b"\0"), outcome)

    def test_a_nul_line_in_the_job_log_is_named_and_the_dry_run_still_lists_the_same_folders(self):
        rows = [(self.ids["logged"], 5, "coordinator"), (self.ids["other"], 2, "coordinator")]   # "other" is logged after the NUL line
        self.write_log(rows)
        clean = self.prune()
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertEqual(clean.stderr, "")
        for shape, (line, outcome) in self.NUL_LINES.items():
            with self.subTest(shape):
                self.write_log(rows, nul_line=line)
                before = tree_digest(self.state)
                r = self.prune()
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(tree_digest(self.state), before)
                self.assertEqual([l for l in r.stdout.splitlines() if l.startswith("would delete kgate-")],
                                 [l for l in clean.stdout.splitlines() if l.startswith("would delete kgate-")])
                self.assertEqual(r.stderr, self.nul_report(line, outcome))

    @pruned
    def test_delete_with_a_nul_line_removes_the_old_folder_and_keeps_what_the_log_protects(self):
        # "logged" is recorded before the NUL line, "other" after it, both inside the 7 days: both stay. "old" is in no source: it goes.
        rows = [(self.ids["logged"], 5, "coordinator"), (self.ids["other"], 2, "coordinator")]
        for shape, (line, _) in self.NUL_LINES.items():
            with self.subTest(shape):
                for fid in self.ids.values():
                    if not (self.state / (fid + ".out")).exists():
                        self.job_dir(fid)
                self.write_log(rows, nul_line=line)
                (self.state / "prune.jsonl").unlink(missing_ok=True)
                r = self.prune("--delete")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.present(), {"running", "logged", "cited", "pr", "other", "young"})
                self.assertIn("deleted 1 folders", r.stdout)

    def nul_line_for(self, name, days):
        """The real line's shape: 1,278 NULs, then the whole record of job `name`, started `days` ago."""
        rec = {"id": self.ids[name], "start": iso(days), "end": iso(days), "repo": "coordinator", "exit": 0}
        return b"\0" * 1278 + json.dumps(rec).encode()

    @pruned
    def test_a_job_whose_only_record_is_on_a_nul_line_in_the_window_is_kept(self):
        # "old" is older than 3 days and in no other source: only the record behind the NULs protects it.
        self.write_log([(self.ids["logged"], 5, "coordinator")], nul_line=self.nul_line_for("old", 2))
        for args in ((), ("--delete",)):
            r = self.prune(*args)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn(self.ids["old"], r.stdout)
            self.assertIn("would delete 1 folders" if not args else "deleted 1 folders", r.stdout)   # only "other" goes
        self.assertEqual(self.present(), {"old", "running", "logged", "cited", "pr", "young"})

    def test_a_record_behind_nul_bytes_that_is_older_than_the_window_does_not_keep_its_job(self):
        self.write_log([(self.ids["logged"], 5, "coordinator")], nul_line=self.nul_line_for("old", 12))
        self.assertEqual(self.prune("--delete").returncode, 0)
        self.assertEqual(self.present(), {"running", "logged", "cited", "pr", "young"})

    @pruned
    def test_the_run_record_names_the_nul_lines(self):
        rows = [(self.ids["logged"], 5, "coordinator")]
        self.write_log(rows, nul_line=self.NUL_LINES["NULs then a record"][0])
        self.assertEqual(self.prune("--delete").returncode, 0)
        rec = json.loads((self.state / "prune.jsonl").read_text())
        self.assertEqual(rec["nul_lines"], [{"line": 2, "nul_bytes": 1278, "record_kept": True}])
        self.write_log(rows, nul_line=self.NUL_LINES["only NULs"][0])
        (self.state / "prune.jsonl").unlink()
        self.assertEqual(self.prune("--delete").returncode, 0)
        self.assertEqual(json.loads((self.state / "prune.jsonl").read_text())["nul_lines"], [{"line": 2, "nul_bytes": 2992, "record_kept": False}])
        # a run with no NUL line says so
        self.write_log(rows)
        (self.state / "prune.jsonl").unlink()
        self.assertEqual(self.prune("--delete").returncode, 0)
        self.assertEqual(json.loads((self.state / "prune.jsonl").read_text())["nul_lines"], [])

    def test_other_text_that_does_not_parse_still_refuses_even_beside_a_nul_line(self):
        self.write_log([(self.ids["logged"], 5, "coordinator")], nul_line=self.NUL_LINES["only NULs"][0])
        with open(self.state / "log.jsonl", "ab") as f:
            f.write(b"{broken\n")
        r = self.refused("a broken line beside a NUL line")
        self.assertIn("1 lines that do not parse", r.stderr)

    def test_text_that_does_not_parse_behind_nul_bytes_still_refuses(self):
        self.write_log([(self.ids["logged"], 5, "coordinator")], nul_line=b"\0" * 40 + b"{broken")
        r = self.refused("NULs in front of text that is not JSON")
        self.assertIn("1 lines that do not parse", r.stderr)

    # Receipts of a run made on another machine (dotfiles#774: the first journal line on the agent host names /home/user/..., made on a Mac). A receipt that
    # does not exist and whose run folder is absent, or that is outside this host's home, cites nothing and is named; every other missing or unreadable one refuses.
    FOREIGN_HOME = "/home/kgate-test-nobody/.local/state/coordinator-ci/runs"

    def foreign_line(self, run, home=None):
        base = "%s/%s" % (home or self.FOREIGN_HOME, run)
        return json.dumps({"tip": "c" * 40, "verdict": "pass", "receipts": {k: "%s/%s.log" % (base, k) for k in ("cluster", "host", "bookends")}}) + "\n"

    def prepend_to_journal(self, *lines):
        self.journal.write_text("".join(lines) + self.journal.read_text())

    def foreign_report(self, line, run, reason="run folder absent", home=None):
        base = "%s/%s" % (home or self.FOREIGN_HOME, run)
        return "kgate prune: journal %s line %d: receipt %s is from another machine (%s): cites nothing\n" % (
            self.journal, line, ", ".join("%s/%s.log" % (base, k) for k in ("cluster", "host", "bookends")), reason)

    @pruned
    def test_a_receipt_from_another_machine_cites_nothing_and_is_named(self):
        self.prepend_to_journal(self.foreign_line("r1"))
        before = tree_digest(self.state)
        r = self.prune()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, self.foreign_report(1, "r1"))
        self.assertEqual(tree_digest(self.state), before)
        # old and unnamed anywhere: listed. cited by the readable second line: kept (ids come only from receipts that were read).
        self.assertEqual([l.split()[2] for l in r.stdout.splitlines() if l.startswith("would delete kgate-")], [self.ids[n] + ".out" for n in ("old", "other")])
        self.assertIn("journal %s: 3 lines, 1 job ids" % self.journal, r.stdout)   # the foreign line still counts as a journal line

    def test_a_missing_receipt_in_a_run_folder_that_is_here_still_refuses(self):
        run = self.xdg / "coordinator-ci" / "runs" / "r1"
        run.mkdir(parents=True)   # the folder is here, so the file was lost
        self.prepend_to_journal(json.dumps({"receipts": {"cluster": str(run / "cluster.log")}}) + "\n")
        r = self.refused("receipt lost from a run folder that is here")
        self.assertIn("main-journeys.jsonl line 1: receipt file %s" % (run / "cluster.log"), r.stderr)

    def test_a_receipt_that_exists_but_cannot_be_read_still_refuses(self):
        if os.geteuid() == 0:
            self.skipTest("root reads a mode 000 file")
        receipt = self.xdg / "coordinator-ci" / "cited-cluster.log"
        receipt.chmod(0)
        r = self.refused("receipt not readable")
        self.assertIn("main-journeys.jsonl line 1: receipt file %s: [Errno 13]" % receipt, r.stderr)

    def test_a_receipt_that_is_not_a_file_name_still_refuses(self):
        self.prepend_to_journal(json.dumps({"receipts": {"cluster": None}}) + "\n")
        r = self.refused("null receipt")
        self.assertIn("line 1: receipt file None is not a file name", r.stderr)

    def test_a_receipt_under_this_hosts_home_whose_run_folder_is_absent_is_from_another_machine(self):
        home = self.tmp / "home"
        (home / ".local").mkdir(parents=True)
        mine = str(home / ".local" / "state" / "coordinator-ci" / "runs")   # no runs/ folder here
        self.prepend_to_journal(self.foreign_line("r1", home=mine))
        r = self.prune(HOME=str(home))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, self.foreign_report(1, "r1", home=mine))

    def test_a_missing_receipt_outside_this_hosts_home_is_from_another_machine_even_when_its_folder_is_here(self):
        home = self.tmp / "home"
        home.mkdir()
        elsewhere = self.tmp / "elsewhere" / "runs"
        (elsewhere / "r1").mkdir(parents=True)   # a folder at that path exists, the file does not, and the path is not this host's
        self.prepend_to_journal(self.foreign_line("r1", home=str(elsewhere)))
        r = self.prune(HOME=str(home))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, self.foreign_report(1, "r1", "not under this host's home", home=str(elsewhere)))
        # the same file under this host's home, in a run folder that is here, is a lost receipt
        mine = home / "runs"
        (mine / "r1").mkdir(parents=True)
        self.prepend_to_journal(self.foreign_line("r1", home=str(mine)))
        self.assertEqual(self.prune(HOME=str(home)).returncode, 69)

    @pruned
    def test_delete_records_the_receipts_from_another_machine_and_a_dry_run_records_nothing(self):
        self.prepend_to_journal(self.foreign_line("r1"), self.foreign_line("r2"))
        self.assertEqual(self.prune().returncode, 0)
        self.assertFalse((self.state / "prune.jsonl").exists())
        r = self.prune("--delete")
        self.assertEqual(r.returncode, 0, r.stderr)
        rec = json.loads((self.state / "prune.jsonl").read_text())
        self.assertEqual(rec["foreign_receipts"], [{"line": n, "receipt": "%s/r%d/%s.log" % (self.FOREIGN_HOME, n, k)} for n in (1, 2) for k in ("cluster", "host", "bookends")])
        self.assertEqual(self.present(), {"running", "logged", "cited", "pr", "young"})
        (self.state / "prune.jsonl").unlink()   # a run with none says so
        self.write_journal({"cited": [self.ids["cited"]]})
        self.assertEqual(self.prune("--delete").returncode, 0)
        self.assertEqual(json.loads((self.state / "prune.jsonl").read_text())["foreign_receipts"], [])

    def test_many_lines_from_another_machine_are_three_lines_and_a_summary(self):
        self.prepend_to_journal(*[self.foreign_line("r%d" % n) for n in range(1, 11)])
        r = self.prune()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "".join(self.foreign_report(n, "r%d" % n) for n in (1, 2, 3))
                         + "kgate prune: 21 more journal receipts on other machines cite nothing (first: line 4)\n")

    def test_a_running_jobs_folder_that_cannot_be_read_deletes_nothing(self):
        # active/ is there but is not a folder that can be listed: it is not the same as no active/ at all, which means nothing is running
        subprocess.run(["rm", "-rf", str(self.state / "active")], check=True)
        (self.state / "active").write_text("not a folder")
        r = self.refused("active/ unreadable")
        self.assertIn("running jobs (%s/active)" % self.state, r.stderr)

    @pruned
    def test_a_folder_that_cannot_be_removed_is_a_failure_and_the_rest_still_go(self):
        # Run in this process, with the removal failing for one folder: a read-only folder would not fail for root
        stuck = self.state / (self.ids["old"] + ".out")
        real = K.shutil.rmtree

        def rmtree(path, *a, **kw):
            if Path(path) == stuck:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *a, **kw)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.environment()), mock.patch.object(K.shutil, "rmtree", rmtree), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = K.prune_main(["--delete"])
        self.assertEqual(code, 69, out.getvalue() + err.getvalue())
        self.assertIn("kgate prune: could not remove %s.out: " % self.ids["old"], err.getvalue())
        self.assertEqual(self.present(), {"old", "running", "logged", "cited", "pr", "young"})   # "other" went, "old" stayed
        self.assertIn("deleted 1 folders", out.getvalue())
        rec = json.loads((self.state / "prune.jsonl").read_text())
        self.assertEqual((rec["deleted"], rec["planned"]), (1, 2))

    @pruned
    def test_a_run_record_that_cannot_be_written_is_one_line_and_exit_69(self):
        (self.state / "prune.jsonl").mkdir()   # opening it for append fails, whoever runs this
        r = self.prune("--delete")
        self.assertEqual(r.returncode, 69, r.stdout + r.stderr)
        self.assertEqual(self.present(), {"running", "logged", "cited", "pr", "young"})   # the folders went before the record was written
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(len(r.stderr.splitlines()), 1, r.stderr)
        self.assertIn(str(self.state / "prune.jsonl"), r.stderr)

    def test_a_bad_flag_is_a_usage_error(self):
        r = self.prune("--force")
        self.assertEqual(r.returncode, 64)
        self.assertIn("kgate prune [--delete]", r.stderr)  # the usage text names the subcommand


if __name__ == "__main__":
    unittest.main()
