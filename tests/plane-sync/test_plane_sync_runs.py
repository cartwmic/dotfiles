"""plane-sync runs: budgets, rate limits, the `all` run, the lock, SIGTERM and the --scheduled approval gate.
Covers plane_sync_cli, plane_sync_plane (Budget, Pacer, the 429 path), plane_sync_runlog and plane_sync_gate.

Run directly: python3 tests/plane-sync/test_plane_sync_runs.py
The budget and rate-limit tests call main() in this process with a fake clock, so no test sleeps for real.
"""
import contextlib
import io
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import LIB, SCRIPT, Env, FakePlane, gh_issue  # noqa: E402

sys.path.insert(0, str(LIB))
import plane_sync_cli as cli  # noqa: E402
import plane_sync_gate as gate  # noqa: E402
import plane_sync_plane as plane_mod  # noqa: E402
import plane_sync_runlog as runlog  # noqa: E402


class FakeClock(plane_mod.Clock):
    """monotonic() moves `tick` seconds on every look, sleep() moves it by the sleep; wall() follows. Nothing sleeps for real."""

    def __init__(self, tick=0.0, wall=1000.0):
        self.t, self.tick, self.w, self.sleeps = 0.0, tick, wall, []

    def monotonic(self):
        self.t += self.tick
        return self.t

    def wall(self):
        return self.w + self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


def inproc(env, *args, clock):
    """cli.main(args) in this process, in env's environment, with `clock` as the CLI clock. Returns (exit, stdout)."""
    saved_env, saved_clock, saved_sig = dict(os.environ), cli.CLOCK, signal.getsignal(signal.SIGTERM)
    os.environ.clear()
    os.environ.update(env.env())
    cli.CLOCK = clock
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(list(args))
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        cli.CLOCK = saved_clock
        signal.signal(signal.SIGTERM, saved_sig)
    return code, out.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.e = Env()
        self.addCleanup(lambda: self.e.close())

    def world(self, *repos):
        self.e.gh.world["repos"] = [{"nameWithOwner": name, "issues": issues} for name, issues in repos]
        self.e.gh.save()

    def many(self, count):
        self.world(("o/r", [gh_issue(n, "T%d" % n, repo="o/r") for n in range(1, count + 1)]))


class PacerAndBudgetTest(unittest.TestCase):
    def test_the_pacer_never_goes_over_its_rate_after_the_first_burst(self):
        clock = FakeClock()
        pacer, budget = plane_mod.Pacer(40, clock), plane_mod.Budget(10 ** 6, clock)
        stamps = []
        for _ in range(100):
            # real-clock: these requests advance an in-memory clock only
            pacer.wait(budget)
            stamps.append(clock.t)
        self.assertEqual(stamps[9], 0.0, "a burst of 10 goes straight out")
        self.assertGreaterEqual(clock.t, (100 - 10) * 60 / 40 - 0.01)
        for i in range(len(stamps)):
            in_window = [s for s in stamps if stamps[i] <= s < stamps[i] + 60]
            self.assertLessEqual(len(in_window), 40 + 10)

    def test_a_pacing_wait_that_would_pass_the_deadline_stops_the_pass_instead_of_sleeping(self):
        clock = FakeClock()
        pacer, budget = plane_mod.Pacer(40, clock), plane_mod.Budget(5, clock)
        with self.assertRaises(plane_mod.BudgetStop):
            for _ in range(40):
                # real-clock: the simulated budget must stop this burst without any real delay
                pacer.wait(budget)
        self.assertLess(clock.t, 5)

    def test_no_pacing_when_rpm_is_zero(self):
        clock = FakeClock()
        pacer = plane_mod.Pacer(0, clock)
        for _ in range(1000):
            pacer.wait(plane_mod.Budget(1, clock))
        self.assertEqual(clock.sleeps, [])


class BudgetRunTest(Base):
    def _run(self, args, tick, budget, env):
        self.e.extra.update({"PLANE_SYNC_BUDGET_S": budget}, **env)
        return inproc(self.e, "all", *args, clock=FakeClock(tick=tick))

    def test_a_budget_stop_with_progress_is_budget_stop_exit_0_and_the_next_run_finishes(self):
        self.many(60)
        code, out = self._run(("--sources", "github"), 0.5, "20", {})
        line = self.e.last()
        self.assertEqual(code, 0, out)
        self.assertEqual(line["outcome"], "budget-stop")
        self.assertEqual(line["parts"]["github"]["outcome"], "budget-stop")
        self.assertEqual(line["parts"]["github"]["consecutive_failures"], 0)
        made = len(self.e.plane.issues("GH"))
        self.assertTrue(0 < made < 60, made)
        self.assertEqual(line["parts"]["check"]["outcome"], "pending-sync", "the first sync is not drift while it is unfinished")
        for _ in range(10):
            code, _ = self._run(("--sources", "github"), 0.5, "20", {})
            if len(self.e.plane.issues("GH")) == 60:
                break
        self.assertEqual(len(self.e.plane.issues("GH")), 60)
        self.assertEqual(code, 0)

    def test_the_first_sync_is_check_exit_3_standalone_and_all_exit_0_with_no_streak(self):
        self.many(60)
        self._run(("--sources", "github"), 0.5, "20", {})
        code, out, _ = self.e.run("check", "--json")
        report = json.loads(out)
        self.assertEqual((code, report["outcome"]), (3, "pending-sync"), "the last sync stopped on its budget: missing items are not drift yet")
        self.assertEqual(self.e.last()["consecutive_failures"], 0)
        code, _ = self._run(("--sources", "github"), 0.5, "20", {})
        self.assertEqual(code, 0)
        self.assertEqual(self.e.last()["consecutive_failures"], 0)

    def test_a_deleted_mirror_after_a_finished_sync_is_drift_exit_1_not_pending(self):
        self.many(3)
        self.e.run("github")
        self.e.plane.projects["GH"].issues.pop()
        code, out, _ = self.e.run("check", "--json")
        self.assertEqual((code, json.loads(out)["drift"]["missing_open"]), (1, 1))

    def test_a_budget_stop_with_no_progress_is_failed_and_it_builds_a_streak(self):
        self.many(3)
        code, _ = self._run(("--sources", "github"), 1.0, "0", {})
        line = self.e.last()
        self.assertEqual(code, 1)
        self.assertEqual((line["outcome"], line["parts"]["github"]["outcome"], line["parts"]["github"]["error_class"]), ("failed", "failed", "no-progress"))
        self.assertEqual(self.e.plane.writes(), [])
        self._run(("--sources", "github"), 1.0, "0", {})
        self.assertEqual(self.e.last()["parts"]["github"]["consecutive_failures"], 2)
        code, _ = self._run(("--sources", "github"), 0.0, "600", {})
        self.assertEqual(code, 0)
        self.assertEqual(self.e.last()["parts"]["github"]["consecutive_failures"], 0)

    def test_a_later_source_that_makes_no_writes_is_failed_even_after_an_earlier_source_wrote(self):
        from plane_sync_github import GitHub
        from unittest import mock
        self.many(3)
        clock = FakeClock()
        with mock.patch.dict(os.environ, self.e.env()):
            run = cli.Run(False, clock)
            first = cli.sync_source(run, "github", "GH", GitHub())
            self.assertEqual(first.outcome, "ok")
            self.assertGreater(run.plane_client.writes, 0)
            self.world(("o/r", [gh_issue(n, "T%d" % n, repo="o/r") for n in range(1, 6)]))   # two more to create, but no time left
            run.budget = plane_mod.Budget(0, clock)
            second = cli.sync_source(run, "github", "GH", GitHub())
        self.assertEqual((second.outcome, second.error_class), ("failed", "no-progress"), "progress is the source's own writes, not the shared client's total")
        self.assertEqual(second.writes, 0)

    def test_sources_after_a_budget_stop_are_skipped_budget_not_failed(self):
        self.many(60)
        code, out = self._run(("--sources", "github,ticktick"), 0.5, "20", {})
        line = self.e.last()
        self.assertEqual(code, 0)
        self.assertEqual(line["parts"]["github"]["outcome"], "budget-stop")
        self.assertEqual(line["parts"]["ticktick"]["outcome"], "skipped-budget")
        self.assertEqual(line["outcome"], "budget-stop")
        self.assertEqual(runlog.streak("ticktick", self.e.lines()[::-1]), 0)


class RateLimitTest(Base):
    def swap_plane(self, **kw):
        self.e.plane.close()
        self.e.plane = FakePlane(**kw)

    def test_a_429_with_retry_after_waits_that_long_then_goes_on(self):
        self.swap_plane(throttle=1, retry_after="3")
        self.many(2)
        clock = FakeClock()
        code, out = inproc(self.e, "github", clock=clock)
        self.assertEqual(code, 0, out)
        self.assertEqual(clock.sleeps, [3.0])
        self.assertEqual(len(self.e.plane.issues("GH")), 2)

    def test_a_429_with_only_x_ratelimit_reset_waits_until_the_reset_plus_a_second(self):
        self.swap_plane(throttle=1, retry_after=None, reset="1007")
        self.many(1)
        clock = FakeClock()
        code, _ = inproc(self.e, "github", clock=clock)
        self.assertEqual(code, 0)
        self.assertEqual(clock.sleeps, [8.0])

    def test_a_second_429_ends_the_pass_as_rate_limited_and_nothing_is_lost(self):
        self.swap_plane(throttle=2, retry_after="1")
        self.many(2)
        code, _ = inproc(self.e, "github", clock=FakeClock())
        self.assertEqual(code, 1)
        self.assertEqual((self.e.last()["outcome"], self.e.last()["error_class"]), ("failed", "rate-limited"))
        self.swap_plane()
        self.assertEqual(self.e.run("github", PLANE_BASE_URL=self.e.plane.url)[0], 0)
        self.assertEqual(len(self.e.plane.issues("GH")), 2)

    def test_a_retry_wait_longer_than_the_budget_stops_the_pass_without_sleeping(self):
        self.swap_plane(throttle=1, retry_after="100")
        self.many(2)
        self.e.extra["PLANE_SYNC_BUDGET_S"] = "10"
        clock = FakeClock()
        code, _ = inproc(self.e, "github", clock=clock)
        self.assertEqual(code, 1)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(self.e.last()["error_class"], "rate-limited")


class AllRunTest(Base):
    def test_all_writes_one_line_with_every_part_and_the_check(self):
        self.many(2)
        code, out, _ = self.e.run("all", "--sources", "github")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.e.lines()), 1)
        line = self.e.last()
        self.assertEqual((line["command"], line["outcome"]), ("all", "ok"))
        self.assertEqual(set(line["parts"]), {"github", "check"})
        self.assertEqual(line["parts"]["github"]["counts"]["created"], 2)
        self.assertEqual(line["parts"]["check"]["outcome"], "ok")
        self.assertIn("github: ok", out)
        self.assertIn("check: ok", out)

    def test_all_dry_run_runs_no_check_and_writes_nothing(self):
        self.many(2)
        code, out, _ = self.e.run("all", "--dry-run", "--sources", "github")
        self.assertEqual(code, 0)
        self.assertEqual(self.e.plane.writes(), [])
        self.assertNotIn("check", self.e.last()["parts"])

    def test_failed_beats_partial_fetch_beats_ok_and_names_the_first_error(self):
        self.many(1)
        self.e.gh.world["fail"] = {"contains": "graphql", "code": 75}
        self.e.gh.save()
        code, _, _ = self.e.run("all", "--sources", "github")
        self.assertEqual((code, self.e.last()["outcome"]), (1, "partial-fetch"))

    def test_a_part_streak_counts_its_own_failures_and_an_ok_resets_it(self):
        self.many(1)
        self.e.gh.world["fail"] = {"contains": "graphql", "code": 75}
        self.e.gh.save()
        for want in (1, 2, 3):
            self.e.run("all", "--sources", "github")
            self.assertEqual(self.e.last()["parts"]["github"]["consecutive_failures"], want)
        self.e.gh.world["fail"] = None
        self.e.gh.save()
        self.e.run("all", "--sources", "github")
        self.assertEqual(self.e.last()["parts"]["github"]["consecutive_failures"], 0)

    def test_a_manual_run_and_an_all_run_share_one_streak(self):
        self.many(1)
        self.e.gh.world["fail"] = {"contains": "graphql", "code": 75}
        self.e.gh.save()
        self.e.run("github")
        self.e.run("all", "--sources", "github")
        self.assertEqual(self.e.last()["parts"]["github"]["consecutive_failures"], 2)

    def test_the_unconfigured_source_is_skipped_and_named_not_failed(self):
        self.many(1)
        code, out, _ = self.e.run("all", "--sources", "github,ticktick")
        line = self.e.last()
        self.assertEqual((code, line["outcome"]), (0, "ok"))
        self.assertEqual(line["parts"]["ticktick"]["outcome"], "skipped-unconfigured")
        self.assertIn("ticktick: skipped-unconfigured", out)

    def test_a_failed_sync_keeps_its_source_out_of_the_check_and_says_so(self):
        self.many(1)
        self.e.gh.world["fail"] = {"contains": "graphql", "code": 75}
        self.e.gh.save()
        code, out, _ = self.e.run("all", "--sources", "github")
        self.assertIn("skipped: github:sync-partial-fetch", out)
        self.assertEqual(self.e.last()["parts"]["check"]["outcome"], "ok", "a source that did not sync is named, not blamed")

    def test_the_log_never_holds_a_title_a_body_a_token_or_an_email(self):
        self.e.gh.world["repos"] = [{"nameWithOwner": "o/r", "issues": [gh_issue(1, "SECRET-TITLE-xyz", "SECRET-BODY-xyz", ["SECRET-LABEL"], repo="o/r")]}]
        self.e.gh.save()
        code, out, err = self.e.run("all", "--sources", "github", PLANE_API_KEY="SECRET-KEY-xyz")
        text = self.e.log.read_text() + out + err
        for needle in ("SECRET-TITLE", "SECRET-BODY", "SECRET-LABEL", "SECRET-KEY", "@"):
            self.assertNotIn(needle, text)

    def test_usage_errors_are_refused_exit_2_and_logged(self):
        for args in (("all", "--sources", "nope"), ("github", "--bogus"), ("nothing",), ("all", "--sources", "")):
            self.assertEqual(self.e.run(*args)[0], 2, args)
            self.assertEqual(self.e.last()["outcome"], "refused")

    def test_the_command_has_no_model_in_its_path_or_imports(self):
        for tool in ("claude", "codex", "llm", "gemini"):
            shim = self.e.dir / "bin" / tool
            shim.parent.mkdir(exist_ok=True)
            shim.write_text("#!/bin/sh\ntouch %s/called-%s\n" % (self.e.dir, tool))
            shim.chmod(0o755)
        self.many(1)
        self.e.run("all", "--sources", "github", PATH=str(self.e.dir / "bin") + os.pathsep + os.environ["PATH"])
        self.assertEqual([p.name for p in self.e.dir.glob("called-*")], [])
        text = "".join(p.read_text() for p in list(LIB.glob("*.py")) + [SCRIPT])
        for word in ("anthropic", "openai", "import llm", "claude -p", "codex exec"):
            self.assertNotIn(word, text)


class LockAndSignalTest(Base):
    def test_a_run_that_cannot_get_the_lock_is_skipped_locked_exit_0(self):
        import fcntl
        lock = self.e.dir / "state/plane-sync.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            for args in (("github",), ("all", "--sources", "github")):
                code, out, _ = self.e.run(*args)
                self.assertEqual(code, 0)
                self.assertEqual(self.e.last()["outcome"], "skipped-locked")
        self.assertEqual(self.e.plane.writes(), [])

    def test_check_does_not_need_the_lock(self):
        import fcntl
        self.world()
        lock = self.e.dir / "state/plane-sync.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.e.run("check")[0], 0)

    def test_two_overlapping_runs_make_one_item_not_two(self):
        self.e.gh.world["repos"] = [{"nameWithOwner": "o/r", "issues": [gh_issue(1, "One", repo="o/r")]}]
        self.e.gh.save()
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.e.run("github"))) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual({r[0] for r in results}, {0})
        self.assertEqual(len(self.e.plane.issues("GH")), 1)
        self.assertLessEqual({l["outcome"] for l in self.e.lines()}, {"ok", "skipped-locked"})

    def test_sigterm_writes_one_timeout_line_and_stops_the_upstream_child(self):
        marker = self.e.dir / "started"
        shim = self.e.dir / "slow-gh"
        # real-clock: send the signal while the git helper is still running
        shim.write_text("#!/bin/sh\ntouch %s\nexec sleep 60\n" % marker)
        shim.chmod(0o755)
        proc = subprocess.Popen([sys.executable, "-I", str(SCRIPT), "all", "--sources", "github"], env=self.e.env(PLANE_SYNC_GH_BIN=str(shim)),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 20
        # safety-deadline: signal only after the sync has published its marker
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.05)
        if not marker.exists():
            self.fail("sync never started git")
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 1)
        lines = self.e.lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual((lines[0]["outcome"], lines[0]["error_class"]), ("failed", "timeout"))
        self.assertEqual(subprocess.run(["pgrep", "-f", str(shim)], capture_output=True).returncode, 1, "no orphaned child")


class ScheduledGateTest(Base):
    def run_scheduled(self, text, **env):
        if text is None:
            self.e.approvals.unlink()
        else:
            self.e.approvals.write_text(text)
        self.many(1)
        return self.e.run("all", "--scheduled", "--sources", "github", **env)

    def test_enabled_on_this_host_runs(self):
        code, _, _ = self.run_scheduled("schedules:\n  plane-sync:\n    kind: systemd-user-timer\n    enabled: true\n    hosts: [testhost]\n    approved_by: michael\n    approved_at: \"2026-12-02\"\n")
        self.assertEqual((code, self.e.last()["outcome"], self.e.last()["scheduled"]), (0, "ok", True))
        self.assertEqual(len(self.e.plane.issues("GH")), 1)

    def test_disabled_or_another_host_is_skipped_disabled_exit_0_with_no_read_of_anything(self):
        for text in ("schedules:\n  plane-sync:\n    enabled: false\n    hosts: [testhost]\n",
                     "schedules:\n  plane-sync:\n    enabled: true\n    hosts: [another]\n",
                     "schedules:\n  plane-sync:\n    enabled: true\n    hosts: []\n",
                     "schedules:\n  plane-sync:\n    enabled: true\n    hosts: another\n"):
            with self.subTest(text=text):
                before = len(self.e.gh.calls())
                code, _, _ = self.run_scheduled(text)
                self.assertEqual((code, self.e.last()["outcome"]), (0, "skipped-disabled"))
                self.assertEqual(len(self.e.gh.calls()), before)
        self.assertEqual(self.e.plane.requests, [])

    def test_an_enabled_entry_without_approver_or_date_is_skipped_disabled_and_says_why(self):
        base = "schedules:\n  plane-sync:\n    enabled: true\n    hosts: [testhost]\n"
        for text in (base, base + "    approved_by: michael\n", base + '    approved_at: "2026-12-02"\n',
                     base + '    approved_by: ""\n    approved_at: "2026-12-02"\n', base + "    approved_by: michael\n    approved_at: soon\n"):
            with self.subTest(text=text):
                before = len(self.e.gh.calls())
                code, out, _ = self.run_scheduled(text)
                last = self.e.last()
                self.assertEqual((code, last["outcome"], last["skip_reason"]), (0, "skipped-disabled", "approval-incomplete"))
                self.assertIn("approval-incomplete", out)
                self.assertEqual(len(self.e.gh.calls()), before)

    def test_missing_malformed_or_entryless_files_fail_closed_with_an_error_line(self):
        for text in (None, "", "not: [yaml", "schedules:\n  other:\n    enabled: true\n"):
            with self.subTest(text=text):
                code, _, _ = self.run_scheduled(text)
                self.assertEqual((code, self.e.last()["outcome"], self.e.last()["error_class"]), (1, "failed", "approvals-unreadable"))
        self.assertEqual(self.e.plane.requests, [])

    def test_host_list_forms_and_case_are_read_like_the_steward_reader(self):
        for text in ("schedules:\n  plane-sync:\n    enabled: true\n    hosts:\n      - other\n      - TestHost\n    approved_by: michael\n    approved_at: \"2026-12-02\"\n",
                     "schedules:\n  plane-sync:\n    enabled: true\n    hosts: [\"TESTHOST\", other]\n    approved_by: michael\n    approved_at: \"2026-12-02\"\n",
                     "schedules:\n  plane-sync:\n    enabled: true\n    approved_by: michael\n    approved_at: \"2026-12-02\"\n"):
            with self.subTest(text=text):
                self.assertTrue(gate.is_enabled(text, "testhost"))
        self.assertFalse(gate.is_enabled("schedules:\n  plane-sync:\n    enabled: true\n    hosts: [a]\n", "testhost"))
        self.assertFalse(gate.is_enabled("schedules:\n  plane-sync:\n    enabled: false\n", "testhost"))
        with self.assertRaises(gate.Unreadable):
            gate.is_enabled("schedules:\n  other:\n    enabled: true\n", "testhost")

    def test_the_real_approvals_file_lets_omarchy_run_and_stops_any_other_host(self):
        real = Path(__file__).resolve().parents[2] / "dot_config/private_agent-harness/schedule-approvals.yaml"
        self.many(1)
        code, _, _ = self.e.run("all", "--scheduled", "--sources", "github", PLANE_SYNC_APPROVALS=str(real), STEWARD_HOSTNAME="omarchy")
        self.assertEqual((code, self.e.last()["outcome"]), (0, "ok"))
        code, _, _ = self.e.run("all", "--scheduled", "--sources", "github", PLANE_SYNC_APPROVALS=str(real), STEWARD_HOSTNAME="agent-host")
        self.assertEqual((code, self.e.last()["outcome"]), (0, "skipped-disabled"))

    def test_a_manual_run_ignores_the_gate(self):
        self.e.approvals.unlink()
        self.many(1)
        self.assertEqual(self.e.run("all", "--sources", "github")[0], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
