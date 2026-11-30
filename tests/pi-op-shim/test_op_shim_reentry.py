"""The op shim must not start itself without end (cartwmic/dotfiles#1158).

    python3 -m unittest discover -s tests/pi-op-shim -p 'test_op_shim_reentry.py' -v

Three promises, each with a stand-in, never a real op:

(a) Re-entry guard. The stand-in for the real op starts `op` from PATH again, as a version-manager shim does when it falls
    through to the next `op`. Every start appends a line to one shared counter file, and a start past MAX_STARTS exits at once, so
    a shim without the guard cannot run away here: the test goes red on a count above 1, not on a fork bomb. With the guard the
    first start is the only one: the second shim sees the marker and refuses with exit 70.
(b) A cut-off Connect attempt kills what it started. The stand-in starts a grandchild that outlives it; after the limit the
    grandchild must be gone. OP_CONNECT_TIMEOUT_SECONDS shortens the limit to one second.
(c) A mise shim is resolved to the installed binary under the caller's own HOME, before the shim changes HOME.

NEVER copy the unfixed shim against a stand-in that has no start cap.
"""
import os
import signal
import subprocess
import time
import unittest
from pathlib import Path

from connect_support import FAKE_CONNECT, FAKE_SA, SA_SHIM, SHIM, ShimCase

MAX_STARTS = 5  # a stand-in refuses to go on past this many starts, in total
REENTRY_EXIT = 70

# The stand-in real op for (a). $REENTRY_COUNT is the shared counter; $FAKE_NEXT_OP_PATH is the PATH the next start gets.
REENTRY_OP = r"""#!/bin/sh
echo start >> "$REENTRY_COUNT"
if [ "$(wc -l < "$REENTRY_COUNT")" -gt %(max)d ]; then
  echo "stand-in op: more than %(max)d starts, refusing to go on" >&2
  exit 99
fi
op "$@"
""" % {"max": MAX_STARTS}


def starts(path):
    return len(path.read_text().splitlines()) if path.exists() else 0


class ReentryBase:
    """Mixed into a ShimCase subclass; shim_source names the variant."""

    def setUp(self):
        super().setUp()
        (self.real_dir / "op").write_text(REENTRY_OP)
        self.count = self.tmp / "starts.txt"
        self.guard_log = self.tmp / "guard.jsonl"
        # The zsh name, as dot_zshenv puts it first on every zsh's PATH (the no-token path that execs the real op runs here).
        self.zsh_dir = self.home / ".local/share/op-shim"
        self.zsh_dir.mkdir(parents=True)
        (self.zsh_dir / "op").symlink_to(self.shim)

    def env(self, extra=None):
        return {"REENTRY_COUNT": str(self.count), "AGENT_HARNESS_GUARD_LOG": str(self.guard_log), **(extra or {})}

    def assert_refused_once(self, result):
        self.assertLessEqual(starts(self.count), MAX_STARTS + 1, "the stand-in ran past its cap")
        self.assertEqual(starts(self.count), 1, "the real op was started again and again: %s" % result.stderr)
        self.assertEqual(result.returncode, REENTRY_EXIT, result.stderr)
        lines = [l for l in result.stderr.splitlines() if l.strip()]
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("resolved back to the op shim", lines[0])
        logged = self.guard_log.read_text().splitlines()
        self.assertEqual(len(logged), 1, logged)
        self.assertIn('"rule": "op-shim"', logged[0])
        self.assertIn('"reason": "re-entry"', logged[0])
        self.assertFalse(self.fallback_log.exists(), "a refusal is not a Connect fallback")
        self.assert_no_secret_in_output(result)

    def test_reentry_service_account_path(self):
        self.write_service_token()
        self.assert_refused_once(self.run_shim(["whoami"], env=self.env()))

    def test_reentry_no_token_path_that_execs_the_real_op(self):
        # No service-account token and the zsh name outside an agent shell: the shim execs the real op unchanged.
        env = {**self.shim_env(self.env()), "PATH": f"{self.zsh_dir}:{self.real_dir}:/usr/bin:/bin"}
        for marker in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "T3CODE_THREAD_ID", "CODEX_THREAD_ID", "CODEX_SANDBOX"):
            env.pop(marker, None)
        result = subprocess.run(["op", "whoami"], env=env, capture_output=True, text=True, timeout=60)
        self.assert_refused_once(result)

    def test_a_call_that_does_not_re_enter_still_works_and_sets_no_marker_for_the_shim_itself(self):
        # The marker is set for the real op only: the shim's own start is clean, so a plain stand-in is run once.
        plain = self.real_dir / "op"
        plain.write_text("#!/bin/sh\necho start >> \"$REENTRY_COUNT\"\nprintf '%s' \"${OP_SHIM_ACTIVE-unset}\"\n")
        self.write_service_token()
        result = self.run_shim(["whoami"], env=self.env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(starts(self.count), 1)
        self.assertEqual(result.stdout, "1", "the real op must be started with the marker set")


class ReentryConnect(ReentryBase, ShimCase):
    shim_source = SHIM

    def connect_env(self, extra=None):
        return self.env({"OP_CONNECT_TOKEN": FAKE_CONNECT, "OP_CONNECT_HOST": "https://connect.example.test", **(extra or {})})

    def test_reentry_connect_path_with_a_service_account_does_not_retry(self):
        self.write_service_token()
        self.assert_refused_once(self.run_shim(["read", "op://v/i/f"], env=self.connect_env()))

    def test_reentry_connect_path_without_a_service_account(self):
        self.assert_refused_once(self.run_shim(["read", "op://v/i/f"], env=self.connect_env()))

    def test_reentry_op_run(self):
        self.write_service_token()
        self.assert_refused_once(self.run_shim(["run", "--", "cmd"], env=self.connect_env()))

    # (b) a cut-off Connect attempt kills everything it started.

    def hung_op_with_grandchild(self):
        self.pids = self.tmp / "grandchild.pid"
        (self.real_dir / "op").write_text(
            "#!/bin/sh\n"
            "if [ -n \"${OP_CONNECT_TOKEN-}\" ]; then\n"
            "  sleep 60 >/dev/null 2>&1 </dev/null &\n"
            "  echo $! > \"$GRANDCHILD_PID\"\n"
            "  sleep 30\n"
            "fi\n"
            "printf from-service-account\n")

    def gone(self, pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:  # a zombie is dead; its parent has not reaped it yet
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
        except OSError:
            return True

    def tearDown(self):
        self.kill_grandchild()  # before the scratch folder (and the pid file in it) goes
        super().tearDown()

    def kill_grandchild(self):
        if getattr(self, "pids", None) and self.pids.exists():
            try:
                os.kill(int(self.pids.read_text()), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass

    def test_a_cut_off_connect_attempt_leaves_no_descendant_and_still_exits_124(self):
        self.hung_op_with_grandchild()
        started = time.monotonic()
        result = self.run_shim(["read", "op://v/i/f"], env=self.connect_env({"GRANDCHILD_PID": str(self.tmp / "grandchild.pid"),
                                                                              "OP_CONNECT_TIMEOUT_SECONDS": "1"}))
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assertLess(time.monotonic() - started, 4, "OP_CONNECT_TIMEOUT_SECONDS should shorten the limit")
        grandchild = int((self.tmp / "grandchild.pid").read_text())
        deadline = time.monotonic() + 3
        while not self.gone(grandchild) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.gone(grandchild), "the grandchild of the cut-off attempt is still running")
        self.assertIn("timed out after 1 s", result.stderr)

    def test_a_hangup_to_the_shims_process_group_during_the_connect_attempt_still_ends_op(self):
        # op runs in its own process group so the limit can kill it whole, so a terminal's signal (one sent to the shim's group) no
        # longer reaches op directly: the runner must pass it on. The limit is long so the alarm cannot be what ends op.
        self.hung_op_with_grandchild()
        proc = subprocess.Popen(["op", "read", "op://v/i/f"], start_new_session=True,
                                env=self.shim_env(self.connect_env({"GRANDCHILD_PID": str(self.tmp / "grandchild.pid"),
                                                                     "OP_CONNECT_TIMEOUT_SECONDS": "30"})),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 10
        while not (self.tmp / "grandchild.pid").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue((self.tmp / "grandchild.pid").exists(), "the stand-in never started")
        time.sleep(0.2)
        started = time.monotonic()
        os.killpg(proc.pid, signal.SIGHUP)  # what closing a terminal sends; INT and TERM take the same path in the runner
        proc.communicate(timeout=10)
        self.assertLess(time.monotonic() - started, 5, "the shim waited for the limit instead of ending")
        self.assertNotEqual(proc.returncode, 0)
        grandchild = int((self.tmp / "grandchild.pid").read_text())
        deadline = time.monotonic() + 3
        while not self.gone(grandchild) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.gone(grandchild), "op's group was left running after the shim was hung up")


class ReentryServiceAccount(ReentryBase, ShimCase):
    shim_source = SA_SHIM


# (c) a mise shim as the real op.

FAKE_MISE = r"""#!/bin/sh
# Stands in for mise. Called as `mise which op` it names the installed op. Called through the shims symlink named op it behaves as
# mise does when it finds no version of op under a changed HOME: it starts the next op on PATH after its own folder, which is the
# shim. Every start is counted and capped, so it cannot run away.
if [ "$(basename "$0")" = mise ]; then
  [ "$1" = which ] && [ "$2" = op ] || exit 2
  [ -z "${FAKE_MISE_WHICH_FAILS-}" ] || { echo "mise ERROR: no op" >&2; exit 1; }
  printf '%%s\n' "$FAKE_INSTALLED_OP"
  exit 0
fi
echo start >> "$REENTRY_COUNT"
if [ "$(wc -l < "$REENTRY_COUNT")" -gt %(max)d ]; then echo "stand-in mise: more than %(max)d starts" >&2; exit 99; fi
if [ "$HOME" = "$FAKE_CALLER_HOME" ]; then exec "$FAKE_INSTALLED_OP" "$@"; fi
own=$(dirname "$0")
IFS=:
for dir in $PATH; do
  [ "$dir" = "$own" ] && continue
  [ -x "$dir/op" ] && exec "$dir/op" "$@"
done
exit 127
""" % {"max": MAX_STARTS}


class MiseShimAsRealOp(ShimCase):
    shim_source = SHIM  # the personal shim; the subclasses add the Connect call and the work-profile shim

    def setUp(self):
        super().setUp()
        self.shims = self.tmp / "mise-home/.local/share/mise/shims"
        self.shims.mkdir(parents=True)
        mise_bin = self.tmp / "mise-bin"
        mise_bin.mkdir()
        mise = mise_bin / "mise"
        mise.write_text(FAKE_MISE)
        mise.chmod(0o755)
        (self.shims / "op").symlink_to(mise)
        self.installed = self.real_dir / "op"  # the installed op: the fake from connect_support
        self.count = self.tmp / "starts.txt"
        self.write_service_token()

    def env(self, extra=None):
        return {"PATH": f"{self.bin}:{self.shims}:/usr/bin:/bin", "FAKE_INSTALLED_OP": str(self.installed),
                "FAKE_CALLER_HOME": str(self.home), "REENTRY_COUNT": str(self.count),
                "AGENT_HARNESS_GUARD_LOG": str(self.tmp / "guard.jsonl"), **(extra or {})}

    def test_the_installed_binary_is_run_not_the_shim_when_the_shim_changes_home(self):
        # With a service-account token the shim runs op under its own empty HOME. mise shims find no version there.
        result = self.run_shim(["whoami"], env=self.env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "from-service-account")
        self.assertEqual(starts(self.count), 0, "the mise shim was run instead of the installed binary")
        calls = self.calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["token"], "match")
        self.assertNotEqual(calls[0]["HOME"], str(self.home))

    def test_a_mise_shim_that_cannot_be_resolved_exits_127_with_the_not_installed_line(self):
        result = self.run_shim(["whoami"], env=self.env({"FAKE_MISE_WHICH_FAILS": "1"}))
        self.assertEqual(result.returncode, 127, result.stderr)
        self.assertIn("the 1Password CLI is not installed", result.stderr)
        self.assertEqual(starts(self.count), 0)
        self.assertEqual(self.calls(), [])


class MiseShimAsRealOpConnect(MiseShimAsRealOp):
    def test_a_connect_call_runs_the_installed_binary_too(self):
        result = self.run_shim(["read", "op://v/i/f"], env=self.env({"OP_CONNECT_TOKEN": FAKE_CONNECT}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "from-connect")
        self.assertEqual(starts(self.count), 0)


class MiseShimAsRealOpServiceAccount(MiseShimAsRealOp):
    shim_source = SA_SHIM


if __name__ == "__main__":
    unittest.main()
