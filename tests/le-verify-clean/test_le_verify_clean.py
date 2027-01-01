"""Black-box tests for dot_local/bin/executable_le-verify-clean.

The real script runs as a real process in a real bwrap. Only `change` is scripted: a fake first on PATH that makes a failed-journey folder
in /tmp the way the real journeys do (journey.ts hard-codes mkdtempSync("/tmp", "le-journey-<name>-")), records what it was given, and can
wait, sleep or exit with a chosen status. Everything is checked from outside: the real /tmp, the run folder, the output file and the exit code.

The class this guards: the old per-run helper deleted /tmp/le-journey-* folders by matching their repo copy's head or base, so it deleted
another run's folders (2026-11-17). test_old_helper_deletes_another_runs_folder runs that helper (old-verify-clean-env.sh, verbatim) against
the same decoy and shows it deleting it; test_other_runs_folder_survives shows le-verify-clean leaves it.
bwrap-dependent tests skip where bwrap cannot start (a host without user namespaces), except on GitHub Actions, where they fail.
Run: python3 -m unittest discover -s tests/le-verify-clean
"""
import glob
import os
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

HERE = Path(__file__).resolve().parent
SCRIPT = Path(os.environ.get("LE_VERIFY_CLEAN") or HERE.parents[1] / "dot_local/bin/executable_le-verify-clean")
OLD_HELPER = HERE / "old-verify-clean-env.sh"

# The scripted change. FAKE_RUN is the run folder (verify's cwd); FAKE_NAME makes its journey folder name unique to the test.
FAKE_LEAN_CHANGE = r'''#!/bin/sh
d=$(mktemp -d "/tmp/le-journey-$FAKE_NAME-XXXXXX")
mkdir "$d/state"
echo "journey log" > "$d/server.log"
echo "nested log" > "$d/state/board.log"
echo "not a log" > "$d/notes.txt"
echo "$d" > "$FAKE_RUN/journey-dir"
echo $$ > "$FAKE_RUN/pid"
pwd > "$FAKE_RUN/cwd"
env | grep -E '^(T3|CLAUDE)' > "$FAKE_RUN/leaked-env"
cat > "$FAKE_RUN/stdin"
: > "$FAKE_RUN/started"
if [ -n "${FAKE_WAIT_FOR:-}" ]; then
  # real-clock: the verifier waits for the test process to create the release file
  while [ ! -e "$FAKE_RUN/$FAKE_WAIT_FOR" ]; do sleep 0.05; done
fi
echo '{"verify":"ran"}'
if [ -n "${FAKE_SLEEP:-}" ]; then
  # real-clock: TERM cleanup must overlap group shutdown to expose premature killing
  trap 'sleep 0.3; : > "$FAKE_RUN/got-term"; exit 0' TERM  # a handler that takes a moment, as verify's cleanup does
  # real-clock: keep the shell responsive to TERM until the real process group is stopped
  while :; do sleep 0.05; done
fi
exit "${FAKE_EXIT:-0}"
'''


def bwrap_works():
    try:
        return subprocess.run(["bwrap", "--dev-bind", "/", "/", "true"], capture_output=True, timeout=30).returncode == 0
    # real-clock: a stuck namespace probe means this host cannot run the integration test
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


# On GitHub Actions a bwrap that cannot start is a failure, not a skip: the guard tests must run there.
needs_bwrap = unittest.skipUnless(bwrap_works() or os.environ.get("GITHUB_ACTIONS"), "bwrap cannot start here")


FIXED = {"GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}


def git(*args, cwd):
    env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null", **FIXED)
    out = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
                         cwd=cwd, check=True, capture_output=True, text=True, env=env)
    return out.stdout.strip()


def make_repo(path, commits=("base",)):
    """A git repo whose commits have fixed dates and identity, so the same list gives the same ids in any repo. Returns the first commit's id."""
    path.mkdir(parents=True)
    git("init", "-q", cwd=path)
    for message in commits:
        git("commit", "-q", "--allow-empty", "-m", message, cwd=path)
    return git("rev-list", "--max-parents=0", "HEAD", cwd=path)


def wait_for(path, timeout=30):
    deadline = time.time() + timeout
    # safety-deadline: fail if the verify process never publishes its marker
    while not path.exists():
        if time.time() > deadline:
            raise AssertionError("%s never appeared" % path)
        time.sleep(0.02)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class Base(unittest.TestCase):
    def setUp(self):
        # Not under /tmp: the helper binds its private root over /tmp, which would hide the fake change and the run folder from verify.
        self.tmp = Path(tempfile.mkdtemp(prefix="le-verify-clean-test-", dir="/var/tmp"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.name = "t" + secrets.token_hex(4)  # this test's journey folders are /tmp/le-journey-<name>-*
        self.addCleanup(self.rm_shared)
        self.run_dir = self.tmp / "run"
        self.run_dir.mkdir()
        (self.run_dir / "show-full.json").write_text('{"show":"full"}')
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        fake = self.bin / "change"
        fake.write_text(FAKE_LEAN_CHANGE)
        fake.chmod(0o755)
        old = self.bin / "lean-change"   # the old per-run helper (old-verify-clean-env.sh, the 2026-11-17 mistake it demonstrates) runs the Rust program's name
        old.write_text(FAKE_LEAN_CHANGE)
        old.chmod(0o755)
        self.env = dict(os.environ, PATH="%s:%s" % (self.bin, os.environ["PATH"]), FAKE_RUN=str(self.run_dir), FAKE_NAME=self.name)

    def shared_journey_dirs(self):
        return glob.glob("/tmp/le-journey-%s-*" % self.name)

    def rm_shared(self):
        for p in self.shared_journey_dirs():
            shutil.rmtree(p, True)

    def helper(self, *args, env=None):
        return subprocess.run(["sh", str(SCRIPT), *args], capture_output=True, text=True, env=dict(self.env, **(env or {})), timeout=120)

    def run_while_another_run_makes_a_folder(self, cmd, base):
        """Start `cmd`, and once verify is running make another run's journey folder in the real /tmp, whose repo copy is at commit `base`
        (the old helper matched on that), then let verify finish. Returns (decoy folder, exit code, stderr)."""
        proc = subprocess.Popen(cmd, env=dict(self.env, FAKE_WAIT_FOR="go"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        wait_for(self.run_dir / "started")
        decoy = Path(tempfile.mkdtemp(prefix="le-journey-decoy-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, decoy, True)
        self.assertEqual(make_repo(decoy / "playbook-repo"), base)
        (self.run_dir / "go").touch()
        _, err = proc.communicate(timeout=60)
        return decoy, proc.returncode, err

    def make_run_repo(self):
        """The run's repo (two commits, head after base); profile.json carries the base. Returns the base."""
        base = make_repo(self.run_dir / "repo", commits=("base", "head"))
        (self.run_dir / "profile.json").write_text('{"base": "%s"}' % base)
        return base


@needs_bwrap
class LeVerifyCleanTest(Base):
    def test_other_runs_folder_survives_and_own_scratch_never_reaches_shared_tmp(self):
        base = self.make_run_repo()
        decoy, code, err = self.run_while_another_run_makes_a_folder(["sh", str(SCRIPT), str(self.run_dir), "verify.json"], base)
        self.assertEqual(code, 0, err)
        self.assertTrue((decoy / "playbook-repo").is_dir(), "another run's folder in the shared /tmp was deleted")
        self.assertEqual(self.shared_journey_dirs(), [], "verify's own journey folder reached the shared /tmp")

    def test_verify_runs_in_the_run_folder_with_show_full_and_no_agent_env(self):
        r = self.helper(str(self.run_dir), "verify.json",
                        env={"T3_THREAD_ID": "x", "T3CODE_HOME": "y", "CLAUDECODE": "1", "CLAUDE_CODE_FOO": "2"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.run_dir / "verify.json").read_text().strip(), '{"verify":"ran"}')
        self.assertEqual((self.run_dir / "stdin").read_text(), '{"show":"full"}')
        self.assertEqual((self.run_dir / "cwd").read_text().strip(), str(self.run_dir.resolve()))
        self.assertEqual((self.run_dir / "leaked-env").read_text(), "", "T3*/CLAUDE* variables leaked into verify")

    def test_private_root_is_printed_and_gone_and_failed_journey_logs_are_kept(self):
        r = self.helper(str(self.run_dir), "verify.json")
        self.assertEqual(r.returncode, 0, r.stderr)
        printed = [line for line in r.stderr.splitlines() if "private /tmp is" in line]
        self.assertEqual(len(printed), 1, r.stderr)
        root = Path(printed[0].split("private /tmp is ")[1])
        self.assertEqual(root.parent, self.run_dir.resolve() / "vtmp")
        self.assertFalse(root.exists(), "the private /tmp was not removed")
        journey = Path((self.run_dir / "journey-dir").read_text().strip()).name  # le-journey-<name>-XXXXXX, inside the private root
        kept = self.run_dir / "logs" / ("kept-" + journey)
        self.assertEqual((kept / "server.log").read_text(), "journey log\n")
        self.assertEqual((kept / "state/board.log").read_text(), "nested log\n")
        self.assertFalse((kept / "notes.txt").exists(), "only *.log files are evidence")

    def test_exit_status_passes_through_and_scratch_is_still_cleaned(self):
        r = self.helper(str(self.run_dir), "verify.json", env={"FAKE_EXIT": "7"})
        self.assertEqual(r.returncode, 7, r.stderr)
        self.assertEqual(list((self.run_dir / "vtmp").iterdir()), [])
        self.assertEqual((self.run_dir / "verify.json").read_text().strip(), '{"verify":"ran"}')

    def test_term_reaches_verify_itself_and_scratch_is_removed(self):
        proc = subprocess.Popen(["sh", str(SCRIPT), str(self.run_dir), "verify.json"], env=dict(self.env, FAKE_SLEEP="1"),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        wait_for(self.run_dir / "started")
        pid = int((self.run_dir / "pid").read_text())
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 143)
        self.assertTrue((self.run_dir / "got-term").exists(), "verify was killed, not sent TERM (bwrap does not pass TERM on)")
        deadline = time.time() + 10
        # safety-deadline: fail if verify survives TERM
        while alive(pid) and time.time() < deadline:
            time.sleep(0.05)
        if alive(pid):
            self.fail("verify kept running after TERM")
        self.assertEqual(list((self.run_dir / "vtmp").iterdir()), [])


    def test_group_term_reaches_the_helper_and_verify_finishes_its_handler(self):
        # timeout and tree kills send TERM to the whole process group. bwrap must not be in it, or it dies and SIGKILLs verify mid-handler.
        proc = subprocess.Popen(["sh", str(SCRIPT), str(self.run_dir), "verify.json"], env=dict(self.env, FAKE_SLEEP="1"),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        wait_for(self.run_dir / "started")
        os.killpg(proc.pid, signal.SIGTERM)
        proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 143)
        self.assertTrue((self.run_dir / "got-term").exists(), "verify was killed before its TERM handler finished")
        self.assertEqual(list((self.run_dir / "vtmp").iterdir()), [])

    @unittest.skipIf(os.geteuid() == 0, "root writes to a read-only folder")
    def test_failed_log_copy_keeps_verifys_status_and_the_root(self):
        (self.run_dir / "logs").mkdir()
        (self.run_dir / "logs").chmod(0o555)
        self.addCleanup((self.run_dir / "logs").chmod, 0o755)
        r = self.helper(str(self.run_dir), "verify.json", env={"FAKE_EXIT": "7"})
        self.assertEqual(r.returncode, 7, r.stderr)  # verify's status, not the copy's
        roots = list((self.run_dir / "vtmp").iterdir())
        self.assertEqual(len(roots), 1, "the root with the uncopied logs must stay")
        self.assertEqual(len(list(roots[0].glob("le-journey-*/server.log"))), 1)
        self.assertIn("WARNING", r.stderr)
        self.assertIn(str(roots[0]), r.stderr)
        self.assertNotIn("removed " + str(roots[0]), r.stderr)


class RefusalAndPastMistakeTest(Base):
    def test_stop_before_registering_the_verifier(self):
        os.mkfifo(self.run_dir / "ready")
        wrapper = self.bin / "bwrap"
        wrapper.write_text("""#!/bin/sh
mkdir "$5/le-journey-stop"
python3 -c '
import os, signal, sys
def stop(*_):
    with open(os.path.join(sys.argv[1], "stop.log"), "w") as out:
        out.write("received")
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
signal.alarm(4)
open("ready", "w").write("ready" + chr(10))
signal.pause()
' "$5/le-journey-stop" &
wait
""")
        wrapper.chmod(0o755)
        runner = self.tmp / "verify"
        source, count = re.subn(r"(?m)^(?=[ \t]*\w+=\$!)", "read -r ready < ready\nkill -TERM $$\n", SCRIPT.read_text())
        self.assertEqual(count, 1)
        runner.write_text(source)
        done = subprocess.run(["sh", str(runner), str(self.run_dir), "verify.json"], env=self.env,
                              capture_output=True, text=True, timeout=20)
        self.assertEqual(done.returncode, 143, done.stderr)
        self.assertEqual((self.run_dir / "logs/kept-le-journey-stop/stop.log").read_text(), "received")
        self.assertEqual(list((self.run_dir / "vtmp").iterdir()), [])


    def test_missing_bwrap_is_refused_and_verify_never_runs(self):
        # PATH holds the fake change and the tools the script uses, and no bwrap.
        nobwrap = self.tmp / "nobwrap"
        nobwrap.mkdir()
        for tool in ("env", "grep", "tr", "mktemp", "chmod", "mkdir", "cp", "find", "rm", "rmdir"):
            (nobwrap / tool).symlink_to(shutil.which(tool))
        shutil.copy(self.bin / "change", nobwrap / "change")
        r = subprocess.run([shutil.which("sh"), str(SCRIPT), str(self.run_dir), "verify.json"], capture_output=True, text=True,
                           env=dict(self.env, PATH=str(nobwrap)), timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("bwrap", r.stderr)
        self.assertFalse((self.run_dir / "started").exists(), "verify ran without bwrap")
        self.assertFalse((self.run_dir / "verify.json").exists())
        self.assertFalse((self.run_dir / "vtmp").exists())
        self.assertEqual(self.shared_journey_dirs(), [])

    def test_run_folder_under_tmp_is_refused(self):
        under_tmp = Path(tempfile.mkdtemp(prefix="le-verify-clean-under-tmp-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, under_tmp, True)
        shutil.copy(self.run_dir / "show-full.json", under_tmp)
        r = self.helper(str(under_tmp), "verify.json")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("under /tmp", r.stderr)
        self.assertFalse((self.run_dir / "started").exists())

    def test_lean_change_under_tmp_is_refused(self):
        in_tmp = Path(tempfile.mkdtemp(prefix="le-verify-clean-bin-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, in_tmp, True)
        shutil.copy(self.bin / "change", in_tmp / "change")
        r = self.helper(str(self.run_dir), "verify.json", env={"PATH": "%s:%s" % (in_tmp, os.environ["PATH"])})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("change is under /tmp", r.stderr)
        self.assertFalse((self.run_dir / "started").exists())

    def test_old_helper_deletes_another_runs_folder(self):
        # The recorded mistake (2026-11-17): two runs share a base, a folder of the other run appears in the shared /tmp during this run's
        # verify, and the old helper removes it because its repo copy is at this run's base. The same scenario as the le-verify-clean test above.
        base = self.make_run_repo()
        text = OLD_HELPER.read_text()
        self.assertEqual(sum(line.startswith("W=/home/user/") for line in text.splitlines()), 1)
        old = self.run_dir / "old-helper.sh"
        old.write_text("".join("W=%s\n" % self.run_dir if line.startswith("W=/home/user/") else line + "\n" for line in text.splitlines()))
        decoy, code, err = self.run_while_another_run_makes_a_folder(["bash", str(old), "verify.json"], base)
        self.assertEqual(code, 0, err)
        self.assertFalse(decoy.exists(), "the old helper no longer deletes another run's folder, so the guard test above proves nothing")
        self.assertIn(str(decoy), err)


if __name__ == "__main__":
    unittest.main()
