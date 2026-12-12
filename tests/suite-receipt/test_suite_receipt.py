#!/usr/bin/env python3
"""suite-receipt (dot_local/bin/executable_suite-receipt): the helper that remembers a passing kgate suite per tree.

Every case runs the real helper in a scratch git repo, with the real kgate script (rendered by chezmoi) loaded for the tree hash and a fake `kgate` runner
on PATH (tests/support/suite_receipt_fixture.py). Waits are on files and pipes, never on the clock. The first `run` or `helper` call starts the helper for real;
the later ones call it in this process (tests/support/inproc.py). A case that needs a second process (a lock held by another run, a signal) uses `start`.

    python3 tests/suite-receipt/test_suite_receipt.py
"""
import atexit
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import gitcopy  # noqa: E402
import inproc  # noqa: E402
import suite_receipt_fixture as F  # noqa: E402

PASS_ONCE = ("sh", "-c", 'test -e "$FAKE_DIR/pass" || { : > "$FAKE_DIR/pass"; exit 1; }')   # fails the first time it runs, passes after


def load_helper():
    sys.dont_write_bytecode = True
    loader = importlib.machinery.SourceFileLoader("suite_receipt_under_test", str(F.HELPER))
    spec = importlib.util.spec_from_loader("suite_receipt_under_test", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def wait_for(path):
    while not path.exists():   # waits on the thing it needs: the fake kgate writes the file
        pass


_TEMPLATE = []


def template_repo():
    """The scratch repo every case starts from, made once (git init, add, commit) and copied for each case."""
    if not _TEMPLATE:
        root = Path(tempfile.mkdtemp(prefix="sr-template-"))
        atexit.register(shutil.rmtree, root, True)
        repo = root / "repo"
        repo.mkdir()
        F.git(repo, "init", "-q", "-b", "main")
        # Git's own background maintenance (auto gc) can write objects/maintenance.lock mid-test and change the object listing (as the shared fixture's make_repo says).
        F.git(repo, "config", "gc.auto", "0")
        F.git(repo, "config", "maintenance.auto", "false")
        (repo / ".gitignore").write_text("ignored.txt\n")
        (repo / "a.txt").write_text("a\n")
        (repo / "b.txt").write_text("b\n")
        F.git(repo, "add", "-A")
        F.git(repo, "commit", "-qm", "init")
        _TEMPLATE.append(repo)
    return _TEMPLATE[0]


class Fixture(F.Fixture):
    """The shared fixture with a copy of the template repo (hard-linked objects), and `run` and `helper` answered in this process after the first real start."""

    def make_repo(self):
        gitcopy.copytree(template_repo(), self.repo, dirs_exist_ok=True)

    def call(self, args, cwd, env):
        """The helper with `args`: the first call a started process, the later ones in this process with the handlers it installs undone after."""
        handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        try:
            return inproc.run(F.HELPER, *args, env=env, cwd=str(cwd or self.repo), timeout=120)
        finally:
            for s, h in handlers.items():
                signal.signal(s, h)

    def run(self, suite="tests/x", command=("true",), cwd=None, flags=(), extra=(), **env):
        return self.call(self.cmd_args(suite, command, flags, extra=extra), cwd, self.env(**env))

    def helper(self, *args, cwd=None, **env):
        return self.call(args, cwd, self.env(**env))


class Base(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.close)

    def edit(self, name="a.txt", text="changed\n"):
        (self.f.repo / name).write_text(text)


class Persistence(Base):
    def test_a_pass_writes_one_receipt_and_a_log_row(self):
        done = self.f.run(T3CODE_THREAD_ID="th1", RUN_AND_WAKE_JOB="job1", SUITE_RECEIPT_RUN="run1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(self.f.receipts()), 1)
        rec = json.loads(self.f.receipts()[0].read_text())
        self.assertEqual((rec["suite"], rec["rel_cwd"], rec["argv"]), ("tests/x", ".", ["kgate", "--", "true"]))
        row = self.f.log()[-1]
        self.assertEqual((row["sub"], row["outcome"], row["exit"], row["suite"], row["thread"], row["job"], row["run"], row["lock_wait_expired"]),
                         ("run", "pass", 0, "tests/x", "th1", "job1", "run1", False))
        self.assertEqual(row["tree"], rec["tree"])

    def test_the_flag_names_the_run_and_wins_over_the_environment(self):
        self.f.run(extra=("--run", "from-flag"), SUITE_RECEIPT_RUN="from-env")
        self.assertEqual(self.f.log()[-1]["run"], "from-flag")

    def test_exit_code_of_kgate_is_the_exit_code(self):
        self.assertEqual(self.f.run(command=("sh", "-c", "exit 7")).returncode, 7)


class Hit(Base):
    def test_an_identical_tree_is_a_hit_and_kgate_is_not_run_again(self):
        self.f.run(T3CODE_THREAD_ID="th1")
        done = self.f.run(T3CODE_THREAD_ID="th2")
        self.assertEqual(done.returncode, 0)
        self.assertIn("HIT tests/x", done.stdout)
        self.assertEqual(self.f.calls(), 1)
        self.assertEqual([r["outcome"] for r in self.f.log()], ["pass", "hit"])

    def test_a_commit_of_the_same_files_keeps_the_hit(self):
        self.edit()
        self.f.run()
        F.git(self.f.repo, "commit", "-qam", "same files, now committed")
        self.assertIn("HIT", self.f.run().stdout)
        self.assertEqual(self.f.calls(), 1)

    def test_the_suite_label_is_not_in_the_key(self):
        self.f.run(suite="tests/x")
        self.assertIn("HIT", self.f.run(suite="x").stdout)
        self.assertEqual(self.f.calls(), 1)

    def test_an_edit_to_an_ignored_file_stays_a_hit(self):
        self.f.run()
        (self.f.repo / "ignored.txt").write_text("noise\n")
        self.assertIn("HIT", self.f.run().stdout)

    def test_a_git_worktree_works(self):
        wt = self.f.root / "wt"
        F.git(self.f.repo, "worktree", "add", "-q", "-b", "other", str(wt))
        self.assertTrue((wt / ".git").is_file())
        self.f.run(cwd=wt)
        self.assertIn("HIT", self.f.run(cwd=wt).stdout)
        self.assertEqual(self.f.calls(), 1)

    def test_the_real_index_and_object_store_are_untouched(self):
        self.edit()
        (self.f.repo / "new.txt").write_text("new\n")
        index = (self.f.repo / ".git/index").read_bytes()
        objects = sorted(p.name for p in (self.f.repo / ".git/objects").rglob("*"))
        self.f.run()
        self.f.run()
        self.assertEqual((self.f.repo / ".git/index").read_bytes(), index)
        self.assertEqual(sorted(p.name for p in (self.f.repo / ".git/objects").rglob("*")), objects)

    def test_the_fixture_repo_turns_git_background_maintenance_off(self):
        """Git's auto gc / maintenance can write objects/maintenance.lock between the two object listings above; the fixture switches both off."""
        self.assertEqual(F.git(self.f.repo, "config", "--get", "gc.auto").strip(), "0")
        self.assertEqual(F.git(self.f.repo, "config", "--get", "maintenance.auto").strip(), "false")


class Invalidation(Base):
    def assertMisses(self, change):
        self.f.run()
        change()
        done = self.f.run()
        self.assertNotIn("HIT", done.stdout)
        self.assertEqual(self.f.calls(), 2)

    def test_a_tracked_edit_misses(self):
        self.assertMisses(lambda: self.edit())

    def test_a_new_untracked_file_misses(self):
        self.assertMisses(lambda: self.edit("new.txt", "n\n"))

    def test_a_deletion_misses(self):
        self.assertMisses(lambda: (self.f.repo / "b.txt").unlink())

    def test_an_executable_bit_misses(self):
        self.assertMisses(lambda: os.chmod(self.f.repo / "a.txt", 0o755))

    def test_an_edit_during_the_run_writes_no_receipt(self):
        done = self.f.run(command=("sh", "-c", "echo more >> a.txt"))
        self.assertEqual(done.returncode, 0)
        self.assertEqual(self.f.receipts(), [])
        self.assertTrue(self.f.log()[-1]["tree_changed"])
        self.assertEqual(self.f.log()[-1]["outcome"], "pass")


class FailureIsNotCached(Base):
    def test_exit_1_69_and_75_run_again(self):
        for code in (1, 69, 75):
            cmd = ("sh", "-c", "exit %d" % code)
            self.assertEqual(self.f.run(command=cmd).returncode, code)
            self.assertEqual(self.f.run(command=cmd).returncode, code)
            self.assertEqual(self.f.receipts(), [])
        self.assertEqual(self.f.calls(), 6)
        self.assertEqual({r["outcome"] for r in self.f.log()}, {"fail"})
        self.assertEqual([r["exit"] for r in self.f.log()], [1, 1, 69, 69, 75, 75])


class KeySensitivity(Base):
    def assertSeparate(self, first, second):
        self.f.run(**first)
        done = self.f.run(**second)
        self.assertNotIn("HIT", done.stdout)
        self.assertEqual(self.f.calls(), 2)

    def test_a_different_command(self):
        self.assertSeparate({"command": ("true",)}, {"command": ("sh", "-c", "true")})

    def test_a_different_kgate_flag(self):
        self.assertSeparate({}, {"flags": ("--cpu", "2")})

    def test_a_different_folder(self):
        (self.f.repo / "sub").mkdir()
        (self.f.repo / "sub" / "f").write_text("f\n")
        F.git(self.f.repo, "add", "-A")
        self.f.run()
        self.f.run(cwd=self.f.repo / "sub")
        self.assertEqual(self.f.calls(), 2)
        self.assertEqual({r["rel_cwd"] for r in self.f.log()}, {".", "sub"})

    def test_a_symlinked_folder_is_the_same_folder(self):
        link = self.f.root / "link"
        link.symlink_to(self.f.repo)
        self.f.run()
        self.assertIn("HIT", self.f.run(cwd=link).stdout)

    def test_a_different_kgate_script(self):
        copy = self.f.root / "kgate-copy"
        copy.write_text(F.kgate_script().read_text() + "\n# a newer kgate\n")
        self.f.run()
        self.assertNotIn("HIT", self.f.run(SUITE_RECEIPT_KGATE_MODULE=str(copy)).stdout)

    def test_a_kgate_environment_variable_misses_but_a_scheduling_one_does_not(self):
        self.f.run()
        self.assertNotIn("HIT", self.f.run(KGATE_NO_SECRET_CACHE="1").stdout)
        for name in ("KGATE_PRIORITY_CLASS", "KGATE_SCHED_WAIT", "KGATE_SSH", "KGATE_SSH_KEY"):
            self.assertIn("HIT", self.f.run(**{name: "x"}).stdout, name)

    def test_a_profile_file_outside_the_tree_is_in_the_key(self):
        profile = self.f.root / "profile.toml"
        profile.write_text('image = "a"\n')
        flags = ("--profile", str(profile))
        self.f.run(flags=flags)
        self.assertIn("HIT", self.f.run(flags=flags).stdout)
        profile.write_text('image = "b"\n')
        self.assertNotIn("HIT", self.f.run(flags=flags).stdout)
        self.assertEqual(self.f.calls(), 2)

    def test_an_ignored_default_kgate_toml_is_in_the_key(self):
        (self.f.repo / ".gitignore").write_text("ignored.txt\nkgate.toml\n")
        F.git(self.f.repo, "add", "-A")
        profile = self.f.repo / "kgate.toml"
        profile.write_text('image = "a"\n')
        self.f.run()
        self.assertIn("HIT", self.f.run().stdout)
        profile.write_text('image = "b"\n')
        self.assertNotIn("HIT", self.f.run().stdout)
        self.assertEqual(self.f.calls(), 2)
        recs = [json.loads(p.read_text()) for p in self.f.receipts()]
        self.assertEqual(len({r["key"] for r in recs}), 2)
        self.assertEqual(len({r["tree"] for r in recs}), 1)


class HashAgreement(Base):
    def test_the_helper_hashes_the_tree_the_way_kgate_does(self):
        self.edit("new.txt", "n\n")
        self.f.run()
        kg = load_helper().load_kgate(str(F.kgate_script()))
        wt, _common, files = kg.worktree(str(self.f.repo), [])
        self.assertEqual(self.f.log()[-1]["tree"], kg.tree_hash(wt, files))

    def test_on_a_clean_checkout_it_is_gits_own_tree(self):
        self.f.run()
        self.assertEqual(self.f.log()[-1]["tree"], F.git(self.f.repo, "rev-parse", "HEAD^{tree}").strip())

    def test_kgate_still_hashes_the_way_the_helper_assumes(self):
        src = F.kgate_script().read_text()
        self.assertIn("wt, common, files = worktree(os.getcwd(), skipped)", src)
        self.assertIn('tree = self.rec["tree"] = tree_hash(wt, files)', src)

    def test_the_helper_knows_every_kgate_flag(self):
        src = F.kgate_script().read_text()
        start = src.index("def parse_args(argv):")
        body = src[start:src.index("\ndef ", start + 1)]
        theirs = set(re.findall(r'p\.add_argument\("(--[a-z-]+)"', body))
        mine = {a.option_strings[0] for a in load_helper().kgate_parser()._actions if a.option_strings and a.option_strings[0] != "-h"}
        self.assertEqual(mine, theirs)


class InFlightLock(Base):
    def test_a_second_run_waits_and_takes_the_first_ones_receipt(self):
        first = self.f.start(FAKE_HOLD="1")
        wait_for(self.f.fake / "started")
        second = self.f.start(T3CODE_THREAD_ID="th2")
        self.assertIn("waiting", second.stdout.readline())
        (self.f.fake / "release").touch()
        self.assertEqual(first.wait(), 0)
        out, _err = second.communicate()
        self.assertEqual(second.returncode, 0)
        self.assertIn("HIT", out)
        self.assertEqual(self.f.calls(), 1)
        self.assertEqual(sorted(r["outcome"] for r in self.f.log()), ["hit-after-wait", "pass"])

    def test_if_the_first_run_fails_the_second_runs(self):
        first = self.f.start(command=PASS_ONCE, FAKE_HOLD="1")
        wait_for(self.f.fake / "started")
        second = self.f.start(command=PASS_ONCE)
        self.assertIn("waiting", second.stdout.readline())
        (self.f.fake / "release").touch()
        self.assertEqual(first.wait(), 1)
        self.assertEqual(second.wait(), 0)
        self.assertEqual(self.f.calls(), 2)
        self.assertEqual(sorted(r["outcome"] for r in self.f.log()), ["fail", "pass"])
        self.assertEqual(len(self.f.receipts()), 1)

    def test_the_wait_has_a_cap_after_which_it_runs_anyway(self):
        first = self.f.start(FAKE_HOLD="1")
        wait_for(self.f.fake / "started")
        second = self.f.start(SUITE_RECEIPT_LOCK_WAIT="0.2", SUITE_RECEIPT_LOCK_POLL="0.05", FAKE_HOLD="1")
        self.assertIn("ran out", second.stderr.readline())   # the cap has passed and the second run has started its own kgate
        (self.f.fake / "release").touch()
        self.assertEqual(first.wait(), 0)
        self.assertEqual(second.wait(), 0)
        rows = {r["lock_wait_expired"]: r for r in self.f.log() if "lock_wait_expired" in r}
        self.assertIn(True, rows)
        self.assertEqual(rows[True]["outcome"], "pass")
        self.assertEqual(self.f.calls(), 2)

    def test_eight_runs_at_once_run_kgate_once_and_leave_one_valid_receipt(self):
        procs = [self.f.start(SUITE_RECEIPT_LOCK_POLL="0.05") for _ in range(8)]
        for p in procs:
            p.communicate()
            self.assertEqual(p.returncode, 0)
        self.assertEqual(self.f.calls(), 1)
        receipts = self.f.receipts()
        self.assertEqual(len(receipts), 1)
        self.assertEqual(json.loads(receipts[0].read_text())["suite"], "tests/x")
        self.assertEqual([p.name for p in receipts[0].parent.iterdir() if p.name.startswith(".tmp-")], [])


class Signals(Base):
    def test_sigterm_reaches_kgate_the_exit_is_143_and_nothing_is_remembered(self):
        proc = self.f.start(FAKE_HOLD="1", T3CODE_THREAD_ID="th9", RUN_AND_WAKE_JOB="job9")
        wait_for(self.f.fake / "started")
        proc.send_signal(signal.SIGTERM)
        proc.communicate()
        self.assertEqual(proc.returncode, 143)
        self.assertTrue((self.f.fake / "term").exists())
        self.assertEqual(self.f.receipts(), [])
        row = self.f.log()[-1]
        self.assertEqual((row["outcome"], row["exit"], row["thread"], row["job"]), ("interrupted", 143, "th9", "job9"))

    def test_sighup_is_forwarded_as_sigterm_and_exits_129(self):
        proc = self.f.start(FAKE_HOLD="1")
        wait_for(self.f.fake / "started")
        proc.send_signal(signal.SIGHUP)
        proc.communicate()
        self.assertEqual(proc.returncode, 129)
        self.assertTrue((self.f.fake / "term").exists())

    def test_the_environment_reaches_kgate(self):
        self.f.run(command=("sh", "-c", 'echo "$T3CODE_THREAD_ID $RUN_AND_WAKE_JOB $KGATE_X" > "$FAKE_DIR/env"'), T3CODE_THREAD_ID="th1", RUN_AND_WAKE_JOB="j1", KGATE_X="x")
        self.assertEqual((self.f.fake / "env").read_text().strip(), "th1 j1 x")

    def test_a_signal_ends_the_lock_wait_and_starts_nothing(self):
        first = self.f.start(FAKE_HOLD="1")
        wait_for(self.f.fake / "started")
        second = self.f.start()
        self.assertIn("waiting", second.stdout.readline())
        second.send_signal(signal.SIGINT)
        second.communicate()
        self.assertEqual(second.returncode, 130)
        self.assertEqual(self.f.calls(), 1)
        (self.f.fake / "release").touch()
        self.assertEqual(first.wait(), 0)
        self.assertEqual(sorted(r["outcome"] for r in self.f.log()), ["interrupted", "pass"])


class StrictParsing(Base):
    def assertRefused(self, *args, cwd=None, **env):
        done = self.f.helper(*args, cwd=cwd, **env)
        self.assertEqual(done.returncode, 64, (args, done.stderr))
        self.assertEqual(self.f.calls(), 0)
        row = self.f.log()[-1]
        self.assertEqual((row["outcome"], row["exit"]), ("refused", 64))
        self.assertTrue(row["reason"])

    def test_what_is_not_a_kgate_job_is_refused_and_logged(self):
        for args in (["run", "--suite", "x", "--", "ls"], ["run", "--suite", "x", "--", "kgate", "cancel", "1"],
                     ["run", "--suite", "x", "--", "kgate", "report", "--", "x"],
                     ["run", "--suite", "x", "--", "kgate", "--"], ["run", "--suite", "x", "--", "kgate", "--bogus", "--", "true"],
                     ["run", "--suite", "x", "--", "kgate", "--pod", "j", "--", "true"], ["run", "--suite", "x", "--", "kgate", "-h", "--", "true"],
                     ["run", "--suite", "x", "kgate", "--", "true"], ["run", "--suite", "", "--", "kgate", "--", "true"],
                     ["run", "--", "kgate", "--", "true"], ["run", "--suite", "a b", "--", "kgate", "--", "true"],
                     ["run", "--suite", "a;b", "--", "kgate", "--", "true"], ["run", "--suite", "x", "--", "/bin/kgate", "--", "true"],
                     ["run", "--bogus", "--suite", "x", "--", "kgate", "--", "true"]):
            with self.subTest(args=args):
                self.assertRefused(*args)

    def test_not_in_a_git_repo(self):
        self.assertRefused("run", "--suite", "x", "--", "kgate", "--", "true", cwd=self.f.home)

    def test_a_bad_lock_wait(self):
        self.assertRefused("run", "--suite", "x", "--", "kgate", "--", "true", SUITE_RECEIPT_LOCK_WAIT="soon")

    def test_unknown_subcommand_and_no_arguments(self):
        self.assertRefused("frobnicate")
        self.assertRefused()
        self.assertRefused("status", "extra")
        self.assertRefused("report", "--bogus")

    def test_help_is_logged(self):
        done = self.f.helper("--help")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(self.f.log()[-1]["sub"], "help")


class FailsOpen(Base):
    def test_an_unloadable_kgate_runs_uncached(self):
        for _ in range(2):
            done = self.f.run(SUITE_RECEIPT_KGATE_MODULE=str(self.f.root / "missing"))
            self.assertEqual(done.returncode, 0)
        self.assertEqual(self.f.calls(), 2)
        self.assertEqual(self.f.receipts(), [])
        row = self.f.log()[-1]
        self.assertEqual((row["outcome"], row["nocache"]), ("pass", True))
        self.assertTrue(row["reason"])

    def test_a_kgate_that_is_not_python_runs_uncached(self):
        bad = self.f.root / "bad"
        bad.write_text("#!/bin/sh\necho hi\n")
        self.assertEqual(self.f.run(SUITE_RECEIPT_KGATE_MODULE=str(bad)).returncode, 0)
        self.assertTrue(self.f.log()[-1]["nocache"])

    def test_a_nested_repo_runs_uncached_and_a_failing_job_keeps_its_code(self):
        nested = self.f.repo / "nested"
        nested.mkdir()
        F.git(nested, "init", "-q")
        (nested / "f").write_text("f\n")
        F.git(nested, "add", "-A")
        F.git(nested, "commit", "-qm", "n")
        done = self.f.run(command=("sh", "-c", "exit 3"))
        self.assertEqual(done.returncode, 3)
        self.assertEqual(self.f.log()[-1]["outcome"], "fail")

    def test_the_way_back(self):
        for _ in range(2):
            self.assertEqual(self.f.run(SUITE_RECEIPT_DISABLE="1").returncode, 0)
        self.assertEqual(self.f.calls(), 2)
        self.assertEqual(self.f.receipts(), [])
        self.assertTrue(self.f.log()[-1]["disabled"])

    def test_a_corrupt_receipt_is_a_miss_and_is_replaced(self):
        self.f.run()
        self.f.receipts()[0].write_text("{not json")
        done = self.f.run()
        self.assertNotIn("HIT", done.stdout)
        self.assertEqual(json.loads(self.f.receipts()[0].read_text())["suite"], "tests/x")


class Pruning(Base):
    def old(self, path, days=4):
        past = os.stat(path).st_mtime - days * 86400
        os.utime(path, (past, past))

    def test_only_old_receipts_go(self):
        self.f.run(command=("true",))
        self.f.run(command=("sh", "-c", "true"))
        keep, gone = self.f.receipts()
        self.old(gone)
        self.f.run(command=("sh", "-c", "true # again"))
        names = [p.name for p in self.f.receipts()]
        self.assertIn(keep.name, names)
        self.assertNotIn(gone.name, names)

    def test_a_held_lock_file_is_never_removed_an_idle_old_one_is(self):
        self.f.run()
        locks = self.f.state / "agent-ops/suite-receipts/locks"
        held = locks / "held.lock"
        idle = locks / "idle.lock"
        for p in (held, idle):
            p.write_text("")
            self.old(p)
        fd = os.open(held, os.O_RDWR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.f.run(command=("sh", "-c", "true"))
        self.assertTrue(held.exists())
        self.assertFalse(idle.exists())


class StatusAndReport(Base):
    def test_status_lists_what_passed_for_this_tree_and_logs_the_count(self):
        self.f.run(suite="tests/one")
        self.f.run(suite="tests/two", command=("sh", "-c", "true"))
        done = self.f.helper("status", T3CODE_THREAD_ID="th2", SUITE_RECEIPT_RUN="r1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("PASSED tests/one", done.stdout)
        self.assertIn("PASSED tests/two", done.stdout)
        row = self.f.log()[-1]
        self.assertEqual((row["sub"], row["outcome"], row["passed"], row["thread"], row["run"]), ("status", "ok", 2, "th2", "r1"))
        self.edit()
        done = self.f.helper("status")
        self.assertIn("nothing has passed", done.stdout)
        self.assertEqual(self.f.log()[-1]["passed"], 0)
        self.assertEqual(self.f.calls(), 2)

    def test_report_counts_a_retry_that_got_a_hit(self):
        self.f.run(T3CODE_THREAD_ID="t1", SUITE_RECEIPT_RUN="r1")
        self.f.run(T3CODE_THREAD_ID="t2", SUITE_RECEIPT_RUN="r1")
        done = self.f.helper("report", "--json")
        out = json.loads(done.stdout)
        self.assertEqual((out["retried_trees"], out["retried_trees_with_a_hit"], out["hit_share"]), (1, 1, 1.0))
        self.assertEqual(out["runs_by_outcome"], {"pass": 1, "hit": 1})
        self.assertEqual(self.f.log()[-1]["sub"], "report")

    def test_a_status_that_found_passes_counts_for_the_retry(self):
        self.f.run(T3CODE_THREAD_ID="t1", SUITE_RECEIPT_RUN="r1")
        self.f.helper("status", T3CODE_THREAD_ID="t2", SUITE_RECEIPT_RUN="r1")
        self.assertEqual(json.loads(self.f.helper("report", "--json").stdout)["retried_trees_with_a_hit"], 1)

    def test_a_retry_that_got_no_hit_and_a_run_with_one_thread(self):
        self.f.run(T3CODE_THREAD_ID="t1", SUITE_RECEIPT_RUN="r1", command=("sh", "-c", "exit 1"))
        self.f.run(T3CODE_THREAD_ID="t2", SUITE_RECEIPT_RUN="r1", command=("sh", "-c", "exit 1"))
        self.f.run(T3CODE_THREAD_ID="t3", SUITE_RECEIPT_RUN="r2")
        out = json.loads(self.f.helper("report", "--json").stdout)
        self.assertEqual((out["retried_trees"], out["retried_trees_with_a_hit"], out["hit_share"]), (1, 0, 0.0))

    def test_report_in_words_with_no_log(self):
        done = self.f.helper("report")
        self.assertIn("retries: none seen yet", done.stdout)


if __name__ == "__main__":
    unittest.main()
