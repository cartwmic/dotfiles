"""Black-box tests for dot_local/user_scripts/executable_op_read_cached.sh: the 1Password token guard.

The real script runs as a real process with a fake `op` first on PATH. The fake logs its arguments and answers only when the
token in its environment is the expected one. Checked from outside: exit status, stdout, stderr, and whether op ran at all.
Run: python3 -m unittest discover -s tests/op-token -v
"""
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# The shell the script runs under; the default is the machine's `sh`. OP_READ_CACHED_SH names another (dash, or bash linked as `sh`).
SH = os.environ.get("OP_READ_CACHED_SH", "sh")
SCRIPT = ROOT / "dot_local/user_scripts/executable_op_read_cached.sh"
# The script times itself from /proc/uptime (Linux, any shell) or, without a /proc, from bash's $SECONDS (macOS /bin/sh). CLOCK: this host has one.
SH_HAS_SECONDS = subprocess.run([SH, "-c", 'echo "${SECONDS:-none}"'], capture_output=True, text=True).stdout.strip() != "none"
CLOCK = Path("/proc/uptime").exists() or SH_HAS_SECONDS
REF = "op://developer/item/password"
TOKEN = "ops_fake-token-for-tests-only"  # a stand-in service-account token; never a real one
NO_TOKEN = "1Password service account token not set; refusing to use the desktop app (playbook 78819cbd)"
FAKE_OP = '''#!/bin/sh
echo "$*" >> "$FAKE_CALLS"
[ "${OP_SERVICE_ACCOUNT_TOKEN-}" = "$EXPECT_TOKEN" ] || { echo "fake op: not the service account token" >&2; exit 1; }
printf 'secret-value'
'''


def stopped(pid, within=5):
    """True once `pid` has exited, or is a zombie waiting for a parent that does not reap (PID 1 in some containers); False if it
    still runs `within` seconds later. A poll with a deadline, not a fixed sleep, so a busy machine cannot fail it."""
    deadline = time.monotonic() + within
    # safety-deadline: A surviving process fails its caller’s cleanup assertion.
    while True:
        try:
            with open("/proc/%d/stat" % pid) as f:
                if f.read().rsplit(")", 1)[1].split()[0] == "Z":
                    return True
        except FileNotFoundError:
            return True
        if time.monotonic() > deadline:
            break
        time.sleep(0.02)
    return False


class OpReadCached(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="op-token-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin, self.home = self.tmp / "bin", self.tmp / "home"
        self.bin.mkdir()
        self.home.mkdir()
        self.calls = self.tmp / "op-calls"
        (self.bin / "op").write_text(FAKE_OP)
        (self.bin / "op").chmod(0o755)

    def run_script(self, *args, token_env=None, token_file=None, extra_env=None, script=None):
        """token_env: the OP_SERVICE_ACCOUNT_TOKEN value to set (None: unset). token_file: the token file's text, if any."""
        if token_file is not None:
            (self.home / ".config/agent-harness").mkdir(parents=True, exist_ok=True)
            (self.home / ".config/agent-harness/op-service-token").write_text(token_file)
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "OP_READ_CACHE_DIR": str(self.tmp / "cache"),
               "XDG_STATE_HOME": str(self.tmp / "state"), "FAKE_CALLS": str(self.calls), "EXPECT_TOKEN": TOKEN}
        if token_env is not None:
            env["OP_SERVICE_ACCOUNT_TOKEN"] = token_env
        env.update(extra_env or {})
        return subprocess.run([SH, str(script or SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)

    def cache_entry(self):
        """The one cached value file, wherever the layout puts it."""
        files = [p for p in (self.tmp / "cache").rglob("*") if p.is_file()]
        self.assertEqual(len(files), 1, files)
        return files[0]

    def make_age(self, path, seconds):
        old = os.stat(path).st_mtime - seconds
        os.utime(path, (old, old))

    def slow_tool(self, name):
        """A stand-in for `name` first on PATH that logs its call and hangs: a hit must never reach it."""
        # real-clock: a hung stand-in the script under test must kill; its finite life ends a leak if it does not.
        (self.bin / name).write_text('#!/bin/sh\necho "%s $*" >> "$FAKE_CALLS"\nexec sleep 30\n' % name)  # exec: one process, like the real op binary
        (self.bin / name).chmod(0o755)

    def op_calls(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def end_session(self, proc):
        """Whatever a script left running in its session (op, a watchdog), so a failed test leaves nothing behind."""
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def test_no_token_refuses_with_the_exact_message_and_op_never_runs(self):
        done = self.run_script(REF)
        self.assertEqual(done.returncode, 69, done.stderr)
        self.assertEqual(done.stdout, "")
        self.assertIn(NO_TOKEN, done.stderr)
        self.assertEqual(self.op_calls(), [], "op was never run, so it could not fall back to the desktop app")

    def test_no_token_refuses_an_empty_environment_variable_too(self):
        done = self.run_script(REF, token_env="")
        self.assertEqual(done.returncode, 69, done.stderr)
        self.assertEqual(self.op_calls(), [])

    def test_the_token_in_the_environment_is_used(self):
        done = self.run_script(REF, token_env=TOKEN)
        self.assertEqual((done.returncode, done.stdout), (0, "secret-value"), done.stderr)
        self.assertEqual(self.op_calls(), ["read %s --no-newline" % REF])

    def test_the_token_from_the_file_is_used_when_the_environment_has_none(self):
        done = self.run_script(REF, token_env="", token_file=TOKEN + "\n")
        self.assertEqual((done.returncode, done.stdout), (0, "secret-value"), done.stderr)
        self.assertEqual(self.op_calls(), ["read %s --no-newline" % REF])
        self.assertNotIn(TOKEN, done.stdout + done.stderr)

    def test_no_token_serves_a_stale_cached_value_and_still_never_calls_op(self):
        self.assertEqual(self.run_script(REF, token_env=TOKEN).returncode, 0)  # a miss: caches the value
        cache = self.cache_entry()
        old = os.stat(cache).st_mtime - 3 * 24 * 3600  # three days old: past the 12 h TTL, so a miss
        os.utime(cache, (old, old))
        self.calls.unlink()
        done = self.run_script(REF, token_env="")
        self.assertEqual((done.returncode, done.stdout), (0, "secret-value"), done.stderr)
        self.assertIn(NO_TOKEN, done.stderr)
        self.assertEqual(self.op_calls(), [], "op was not run")

    def records(self):
        path = self.tmp / "state/agent-harness/op-read-cached.jsonl"
        return path.read_text().splitlines() if path.exists() else []

    def test_a_refusal_is_recorded_with_the_reference_and_no_value(self):
        done = self.run_script(REF)
        self.assertEqual(done.returncode, 69)
        lines = self.records()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn('"event":"refused"', lines[0])
        self.assertIn('"ref":"%s"' % REF, lines[0])
        self.assertNotIn("secret-value", lines[0])

    def test_a_stale_serve_is_recorded_as_stale_served(self):
        self.assertEqual(self.run_script(REF, token_env=TOKEN).returncode, 0)
        cache = self.cache_entry()
        old = os.stat(cache).st_mtime - 3 * 24 * 3600
        os.utime(cache, (old, old))
        self.assertEqual(self.run_script(REF, token_env="").returncode, 0)
        self.assertEqual(len([l for l in self.records() if "stale-served" in l]), 1, self.records())
        self.assertNotIn("secret-value", "\n".join(self.records()))

    def test_a_fresh_cache_hit_needs_no_op_and_no_token(self):
        self.assertEqual(self.run_script(REF, token_env=TOKEN).returncode, 0)  # a miss: reads and caches the value
        done = self.run_script(REF, token_env="")
        self.assertEqual((done.returncode, done.stdout), (0, "secret-value"), done.stderr)
        self.assertEqual(len(self.op_calls()), 1, "the hit did not call op again")

    def test_a_fresh_hit_reads_the_file_without_op_hashing_or_the_token(self):
        self.assertEqual(self.run_script(REF, token_env=TOKEN).returncode, 0)  # a miss: caches the value
        self.calls.unlink()
        for name in ("op", "shasum", "sha256sum", "ps"):
            self.slow_tool(name)  # each hangs 30 s: a hit that touched one would blow the bound below
        done = self.run_script(REF, token_env="", token_file="unreadable-on-purpose")
        self.assertEqual((done.returncode, done.stdout), (0, "secret-value"), done.stderr)
        # Each stand-in logs its call before it hangs, so a hit that touched one is seen here, whatever the machine's speed.
        self.assertEqual(self.op_calls(), [], "a hit ran none of op, shasum, sha256sum or ps")

    def test_the_cache_path_is_built_from_the_reference(self):
        self.assertEqual(self.run_script(REF, token_env=TOKEN).returncode, 0)
        self.assertEqual(self.cache_entry(), self.tmp / "cache/ref/developer/item/password.v")
        self.assertEqual(oct(os.stat(self.tmp / "cache/ref").st_mode & 0o777), "0o700")

    def test_unsafe_reference_paths_are_refused(self):
        for bad in ("op://", "op:///abs/item/field", "op://vault/../../etc/passwd", "op://vault//field", "op://vault/item/",
                    "op://vault/./item/field", "op://vault/item/.", "op://vault/item\nfield"):
            done = self.run_script(bad, token_env=TOKEN)
            self.assertEqual(done.returncode, 2, (bad, done.stderr))
            self.assertEqual(self.op_calls(), [], bad)

    def test_an_entry_in_the_older_hashed_layout_is_used_and_keeps_its_age(self):
        cache = self.tmp / "cache"
        cache.mkdir(mode=0o700)
        legacy = cache / hashlib.sha256(REF.encode()).hexdigest()
        legacy.write_text("legacy-value")
        self.make_age(legacy, 3600)
        done = self.run_script(REF, token_env=TOKEN)
        self.assertEqual((done.returncode, done.stdout), (0, "legacy-value"), done.stderr)
        self.assertEqual(self.op_calls(), [], "a fresh legacy entry needs no op")
        moved = cache / "ref/developer/item/password.v"
        self.assertEqual(moved.read_text(), "legacy-value")
        self.assertAlmostEqual(os.stat(moved).st_mtime, os.stat(legacy).st_mtime, delta=2)

    def test_a_hung_op_on_a_miss_serves_the_stale_value_inside_pis_10s_limit(self):
        self.assertEqual(self.run_script(REF, token_env=TOKEN).returncode, 0)
        self.make_age(self.cache_entry(), 3 * 24 * 3600)  # past the TTL: a miss
        self.calls.unlink()
        self.slow_tool("op")
        # The promise is the script's own bound on op (its watchdog's sleep), not this test's wall time. A stand-in `sleep` logs its
        # argument, lets the watchdog's sleep return at once, and sleeps for real only for op's own 30 s hang: the watchdog fires
        # as soon as it is armed, op is killed, and the bound it was armed with is what is checked.
        sleeps = self.tmp / "sleeps"
        # real-clock: Only the hung command stays alive, so the watchdog must actually kill it.
        (self.bin / "sleep").write_text('#!/bin/sh\necho "$1" >> "$FAKE_SLEEPS"\n[ "$1" = 30 ] && exec /bin/sleep 30\nexit 0\n')
        (self.bin / "sleep").chmod(0o755)
        done = self.run_script(REF, token_env=TOKEN, extra_env={"FAKE_SLEEPS": str(sleeps)})
        self.assertEqual((done.returncode, done.stdout), (0, "secret-value"), done.stderr)
        bounds = [int(n) for n in sleeps.read_text().split() if n != "30"]
        self.assertEqual(len(bounds), 1, "one watchdog armed: %s" % sleeps.read_text())
        self.assertLessEqual(bounds[0], 5, "the default op bound is half of pi's 10 s, so the stale value still reaches pi in time")
        self.assertEqual(len([l for l in self.records() if "op-failed-stale-served" in l]), 1, self.records())
        record = json.loads([l for l in self.records() if "op-failed-stale-served" in l][0])
        self.assertEqual((record["reason"], record["op_exit"]), ("timeout", 137), record)

    def test_a_quick_read_leaves_no_timer_behind(self):
        # the watchdog's `sleep` must end with the read: killing only the watchdog's subshell left its sleep running for the whole bound
        # (a CI run found 8 of them still alive at its end). An odd bound names this run's sleep among the machine's processes.
        r = self.run_script(REF, token_env=TOKEN, extra_env={"OP_READ_TIMEOUT_SECONDS": "4177"})
        self.assertEqual((r.returncode, r.stdout), (0, "secret-value"), r.stderr)
        left = []
        for d in os.listdir("/proc"):
            try:
                with open("/proc/%s/cmdline" % d, "rb") as f:
                    if f.read() == b"sleep\x004177\x00":
                        left.append(int(d))
            except (OSError, ValueError):
                continue
        alive = []
        for pid in left:
            try:
                os.kill(pid, 9)
                alive.append(pid)
            except ProcessLookupError:
                pass
        self.assertEqual(alive, [], "the watchdog's sleep outlived the read")

    def test_a_failed_read_with_no_cache_is_recorded(self):
        (self.bin / "op").write_text("#!/bin/sh\nexit 1\n")
        done = self.run_script(REF, token_env=TOKEN)
        self.assertEqual(done.returncode, 75, "op failed and said nothing: unavailable, try again later")
        self.assertEqual(len([l for l in self.records() if '"event":"op-failed"' in l]), 1, self.records())
        record = json.loads([l for l in self.records() if '"event":"op-failed"' in l][0])
        self.assertEqual((record["reason"], record["op_exit"], record["class"]), ("error", 1, "unavailable"), record)

    def fake_op_says(self, text, rc=1):
        """A fake `op` that prints `text` on stderr (one printf per line given) and exits rc, as the real op does for every failure (it exits 1 for all)."""
        lines = "".join("printf '%%s\\n' '%s' >&2\n" % l.replace("'", "'\\''") for l in text.split("\n"))
        (self.bin / "op").write_text("#!/bin/sh\necho \"$*\" >> \"$FAKE_CALLS\"\n" + lines + "exit %d\n" % rc)
        (self.bin / "op").chmod(0o755)

    def failed_class(self):
        return json.loads([l for l in self.records() if '"event":"op-failed"' in l][-1])["class"]

    # What the real op printed on 2026-12-04 for each failure (op exits 1 for all of them).
    MISSING_FIELD = "[ERROR] 2026/12/04 14:01:20 could not read secret 'op://developer/item/nope': item 'developer/item' does not have a field 'nope'"
    MISSING_ITEM = "[ERROR] 2026/12/04 14:01:21 could not read secret 'op://developer/Nope/x': could not get item developer/Nope: \"Nope\" isn't an item in the \"developer\" vault. Specify the item with its UUID, name, or domain."
    MISSING_VAULT = "[ERROR] 2026/12/04 14:01:22 could not read secret 'op://nope/x/y': could not get item nope/x: \"nope\" isn't a vault in this account. Specify the vault with its ID or name."
    BAD_TOKEN = "[ERROR] 2026/12/04 14:01:22 could not read secret 'op://developer/item/password': error initializing client: Validation: (failed to session.DecodeSACredentials), Server: (failed to DecodeSACredentials), illegal base64 data at input byte 12"
    REJECTED = "[ERROR] 2026/12/04 14:01:22 could not read secret 'op://developer/item/password': error initializing client: (401) Unauthorized"
    OUTAGE = "[ERROR] 2026/12/04 14:01:22 could not read secret 'op://developer/item/password': error initializing client: Get \"https://my.1password.com\": dial tcp: lookup my.1password.com: no such host"
    CONNECT_NOTE = "op: 1Password Connect (https://op-connect.example) failed, exit 1: [ERROR] 2026/12/04 14:01:23 could not read secret 'op://developer/item/password': could not find field or file password on item item in vault developer; retrying on the service account"

    def test_a_missing_item_field_or_vault_is_66(self):
        for text in (self.MISSING_FIELD, self.MISSING_ITEM, self.MISSING_VAULT):
            self.fake_op_says(text)
            done = self.run_script(REF, token_env=TOKEN)
            self.assertEqual((done.returncode, done.stdout), (66, ""), (text, done.stderr))
            self.assertEqual(self.failed_class(), "missing")

    def test_a_refused_credential_is_77(self):
        for text in (self.BAD_TOKEN, self.REJECTED):
            self.fake_op_says(text)
            done = self.run_script(REF, token_env=TOKEN)
            self.assertEqual((done.returncode, done.stdout), (77, ""), (text, done.stderr))
            self.assertEqual(self.failed_class(), "auth")

    def test_an_outage_or_any_other_op_error_is_75(self):
        for text in (self.OUTAGE, "something op has never said before", ""):
            self.fake_op_says(text)
            done = self.run_script(REF, token_env=TOKEN)
            self.assertEqual((done.returncode, done.stdout), (75, ""), (text, done.stderr))
            self.assertEqual(self.failed_class(), "unavailable")

    def test_a_bare_not_found_is_an_outage_not_a_missing_item(self):
        """DNS "host not found", a proxy's "404 page not found" and a shell's "op: not found" (exit 127) say nothing about the item: unavailable, so a caller fails closed."""
        for text, rc in (("Get https://my.1password.com: host not found", 1), ("<html>404 page not found</html>", 1), ("sh: 1: /opt/real-op: not found", 127), ("permission denied", 126)):
            self.fake_op_says(text, rc)
            done = self.run_script(REF, token_env=TOKEN)
            self.assertEqual((done.returncode, done.stdout), (75, ""), (text, rc, done.stderr))
            self.assertEqual(self.failed_class(), "unavailable", (text, rc))

    def test_exit_127_is_unavailable_even_when_op_printed_a_missing_field_line(self):
        self.fake_op_says(self.MISSING_FIELD, 127)
        self.assertEqual(self.run_script(REF, token_env=TOKEN).returncode, 75)

    def test_a_hung_op_with_nothing_cached_is_75_and_still_logged_as_a_timeout(self):
        self.slow_tool("op")
        done = subprocess.run([SH, str(SCRIPT), REF], env={"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "OP_READ_CACHE_DIR": str(self.tmp / "cache"),
                              "XDG_STATE_HOME": str(self.tmp / "state"), "FAKE_CALLS": str(self.calls), "OP_SERVICE_ACCOUNT_TOKEN": TOKEN, "OP_READ_TIMEOUT_SECONDS": "1"},
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 75, done.stderr)
        record = json.loads([l for l in self.records() if '"event":"op-failed"' in l][0])
        self.assertEqual((record["reason"], record["op_exit"], record["class"]), ("timeout", 137, "unavailable"), record)

    def test_a_timeout_is_a_timeout_whatever_op_printed_first(self):
        """The watchdog's kill (137) is judged before stderr: an op that printed a missing-field line and then hung is still unavailable."""
        # real-clock: a hung stand-in the script under test must kill; its finite life ends a leak if it does not.
        (self.bin / "op").write_text("#!/bin/sh\necho \"item 'a/b' does not have a field 'c'\" >&2\nexec sleep 30\n")
        (self.bin / "op").chmod(0o755)
        done = subprocess.run([SH, str(SCRIPT), REF], env={"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "OP_READ_CACHE_DIR": str(self.tmp / "cache"),
                              "XDG_STATE_HOME": str(self.tmp / "state"), "OP_SERVICE_ACCOUNT_TOKEN": TOKEN, "OP_READ_TIMEOUT_SECONDS": "1"},
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 75, done.stderr)
        self.assertEqual(self.failed_class(), "unavailable")

    def test_the_connect_fallback_note_is_ignored_for_the_class(self):
        """On personal the op shim tries Connect first and prints a note that can say "could not find field" before it retries on the service account: only the real op's own answer counts."""
        self.fake_op_says(self.CONNECT_NOTE + "\n" + self.OUTAGE)
        done = self.run_script(REF, token_env=TOKEN)
        self.assertEqual(done.returncode, 75, "Connect said missing, the real op had an outage: unavailable, not missing")
        self.assertEqual(self.failed_class(), "unavailable")
        self.fake_op_says(self.CONNECT_NOTE + "\n" + self.MISSING_FIELD)
        self.assertEqual(self.run_script(REF, token_env=TOKEN).returncode, 66)
        self.fake_op_says(self.CONNECT_NOTE + "\n" + self.BAD_TOKEN)
        self.assertEqual(self.run_script(REF, token_env=TOKEN).returncode, 77)

    def test_op_missing_from_path_is_75(self):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "OP_READ_CACHE_DIR": str(self.tmp / "cache"), "XDG_STATE_HOME": str(self.tmp / "state"),
               "OP_SERVICE_ACCOUNT_TOKEN": TOKEN}
        if shutil.which("op", path="/usr/bin:/bin"):
            self.skipTest("a real op is in /usr/bin")
        done = subprocess.run([SH, str(SCRIPT), REF], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 75, done.stderr)
        self.assertIn("1Password CLI (op) not found on PATH", done.stderr)

    def test_an_empty_answer_with_exit_0_is_not_cached_and_keeps_its_own_code(self):
        (self.bin / "op").write_text("#!/bin/sh\nexit 0\n")
        (self.bin / "op").chmod(0o755)
        done = self.run_script(REF, token_env=TOKEN)
        self.assertEqual((done.returncode, done.stdout), (1, ""), done.stderr)
        self.assertEqual(self.failed_class(), "empty")
        self.assertEqual([p for p in (self.tmp / "cache").rglob("*") if p.is_file()], [])

    def test_a_stale_value_still_wins_over_every_failure_class_and_the_class_is_logged(self):
        self.assertEqual(self.run_script(REF, token_env=TOKEN).returncode, 0)
        self.make_age(self.cache_entry(), 3 * 24 * 3600)
        for text, expect in ((self.MISSING_FIELD, "missing"), (self.BAD_TOKEN, "auth"), (self.OUTAGE, "unavailable")):
            self.fake_op_says(text)
            done = self.run_script(REF, token_env=TOKEN)
            self.assertEqual((done.returncode, done.stdout), (0, "secret-value"), (text, done.stderr))
            record = json.loads([l for l in self.records() if "op-failed-stale-served" in l][-1])
            self.assertEqual(record["class"], expect, record)
            self.make_age(self.cache_entry(), 3 * 24 * 3600)

    def test_no_stderr_text_or_value_reaches_the_log_and_no_temp_file_stays(self):
        self.fake_op_says(self.MISSING_FIELD)
        self.run_script(REF, token_env=TOKEN)
        self.assertNotIn("does not have a field", "\n".join(self.records()))
        self.assertEqual([p for p in (self.tmp / "cache").rglob("*") if p.is_file()], [], "the stderr and output temp files are removed")

    def test_a_field_and_a_section_of_the_same_name_do_not_collide(self):
        (self.bin / "op").write_text('#!/bin/sh\necho "$*" >> "$FAKE_CALLS"\nprintf "value-of-%s" "$2"\n')
        three, four = "op://vault/item/s", "op://vault/item/s/f"
        for ref in (three, four, three, four):  # misses, then hits, in both orders
            done = self.run_script(ref, token_env=TOKEN)
            self.assertEqual((done.returncode, done.stdout), (0, "value-of-" + ref), done.stderr)
        self.assertEqual(len(self.op_calls()), 2, "the second pass was two hits")

    def test_with_nothing_cached_the_watchdog_allows_twenty_seconds(self):
        os.mkfifo(str(self.calls) + ".bound")
        # real-clock: the stand-in hands the watchdog's bound to op through the pipe, then runs the watchdog's own timer, which op outlives only by finishing first.
        (self.bin / "sleep").write_text('#!/bin/sh\necho "$1" > "$FAKE_CALLS.bound"\nexec /bin/sleep "$1"\n')
        (self.bin / "sleep").chmod(0o755)
        (self.bin / "op").write_text('#!/bin/sh\nread -r bound < "$FAKE_CALLS.bound"\n[ "$bound" = 20 ] || exit 1\nprintf slow-value\n')
        done = self.run_script(REF, token_env=TOKEN)
        self.assertEqual((done.returncode, done.stdout), (0, "slow-value"), done.stderr)
        self.assertEqual(self.cache_entry().read_text(), "slow-value")

    def test_a_caller_kill_during_a_no_cache_read_is_recorded_and_stops_op(self):
        """pi's execSync sends SIGTERM at 10 s, inside the 20 s no-cache bound: the read must still be logged."""
        # op and the script's own bound both outlast the 60 s guards below, so a script that waits for either is seen as a hang.
        # real-clock: a hung stand-in the script under test must kill; its finite life ends a leak if it does not.
        (self.bin / "op").write_text('#!/bin/sh\necho "$$" > "$FAKE_CALLS.pid"\nexec sleep 300\n')
        (self.bin / "op").chmod(0o755)
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "OP_READ_CACHE_DIR": str(self.tmp / "cache"),
               "XDG_STATE_HOME": str(self.tmp / "state"), "FAKE_CALLS": str(self.calls), "OP_SERVICE_ACCOUNT_TOKEN": TOKEN,
               "OP_READ_TIMEOUT_SECONDS": "300"}
        proc = subprocess.Popen([SH, str(SCRIPT), REF], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), self.end_session(proc)))
        pid_file = Path(str(self.calls) + ".pid")
        deadline = time.monotonic() + 60
        # safety-deadline: Signal only after the command publishes its PID.
        while not (pid_file.exists() and pid_file.read_text().strip()) and time.monotonic() < deadline:   # the redirect makes it empty first
            time.sleep(0.05)
        if not pid_file.exists() or not pid_file.read_text().strip():
            self.fail("op never published its PID")
        proc.terminate()  # SIGTERM, as execSync's timeout sends
        out, _ = proc.communicate(timeout=60)   # exits on the SIGTERM at once; a script that waits for op or its bound is still here after 60 s
        self.assertEqual((proc.returncode, out), (143, b""))
        record = json.loads([l for l in self.records() if '"event":"op-failed"' in l][0])
        self.assertEqual(record["reason"], "caller-killed", record)
        op_pid = int(pid_file.read_text())
        self.assertTrue(stopped(op_pid), "op was stopped too")
        self.assertEqual([p for p in (self.tmp / "cache").rglob("*") if p.is_file()], [], "no temp output left behind")

    def stalled_find(self, seconds):
        """`find` first on PATH that stalls (as a paged-out process does), then runs the real find; it marks when it started."""
        # real-clock: a stand-in that stalls like a paged-out process; the stall is what the test measures.
        (self.bin / "find").write_text('#!/bin/sh\n: > "$FAKE_CALLS.find"\nsleep %s\nexec /usr/bin/find "$@"\n' % seconds)
        (self.bin / "find").chmod(0o755)

    @unittest.skipUnless(CLOCK, "this sh has neither /proc/uptime nor $SECONDS: slow hits are not timed there, by design")
    def test_a_hit_that_takes_seconds_is_recorded_as_slow(self):
        self.assertEqual(self.run_script(REF, token_env=TOKEN).returncode, 0)  # a miss: caches the value
        # real-clock: Exercise the shell’s own elapsed counter across the slow-hit threshold.
        self.stalled_find(3.2)
        done = self.run_script(REF, token_env="")
        self.assertEqual((done.returncode, done.stdout), (0, "secret-value"), done.stderr)
        record = self.await_record("slow-hit")
        self.assertGreaterEqual(record["seconds"], 3, record)

    def test_a_caller_kill_during_a_hit_is_recorded_with_its_phase(self):
        """pi's execSync sends SIGTERM at 10 s: a hit stalled by the machine must still leave a record naming where it was."""
        self.assertEqual(self.run_script(REF, token_env=TOKEN).returncode, 0)
        code, out, record = self.kill_a_stalled_hit(SCRIPT)
        self.assertEqual((code, out), (143, b""))
        self.assertEqual(record["phase"], "hit", record)
        self.assertEqual(record["ref"], REF, record)
        if CLOCK:
            self.assertIsInstance(record["seconds"], int, record)
            self.assertGreaterEqual(record["seconds"], 0, record)
        else:
            self.assertIsNone(record["seconds"], record)

    def script_copy(self, hide_proc, hide_seconds):
        """A copy of the script in which the named clock cannot be found: /proc/uptime points at a missing file, and the shell's $SECONDS is a
        name nothing sets. Each edit must change the copy, so a rename in the script cannot turn these tests into runs of the real thing."""
        src = SCRIPT.read_text()
        if hide_proc:
            self.assertIn("/proc/uptime", src)
            src = src.replace("/proc/uptime", "/nonexistent/uptime")
        if hide_seconds:
            hidden = re.sub(r"(?<![A-Z_])SECONDS\b", "NO_CLOCK_FOR_TEST", src)
            self.assertNotEqual(hidden, src, "the script reads $SECONDS")
            src = hidden
        copy = self.tmp / "op_read_cached.sh"
        copy.write_text(src)
        return copy

    def await_marker(self, marker):
        # safety-deadline: a stalled `find` stand-in must have started; only a failure waits this long
        deadline = time.monotonic() + 30
        while not marker.exists():
            if time.monotonic() > deadline:
                self.fail("the stalled find never started: %s" % marker)
            time.sleep(0.05)

    def await_record(self, event):
        # safety-deadline: the record is written in the background after the value is returned; only a failure waits this long
        deadline = time.monotonic() + 30
        while True:
            found = [json.loads(l) for l in self.records() if '"event":"%s"' % event in l]
            if found:
                return found[0]
            if time.monotonic() > deadline:
                self.fail("no %s record was written" % event)
            time.sleep(0.05)

    def kill_a_stalled_hit(self, script):
        """SIGTERM a hit of `script` that a stalled `find` holds; returns (exit code, stdout, the caller-killed record)."""
        (self.bin / "find").write_text('#!/bin/sh\n: > "$FAKE_CALLS.find"\nread -r release\nexec /usr/bin/find "$@"\n')
        (self.bin / "find").chmod(0o755)
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "OP_READ_CACHE_DIR": str(self.tmp / "cache"),
               "XDG_STATE_HOME": str(self.tmp / "state"), "FAKE_CALLS": str(self.calls)}
        marker = Path(str(self.calls) + ".find")
        marker.unlink(missing_ok=True)  # an earlier stalled hit in the same test left its mark: this wait is for the kill's own
        proc = subprocess.Popen([SH, str(script), REF], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.await_marker(marker)
        proc.terminate()
        out, _ = proc.communicate(input=b"go\n", timeout=15)
        return proc.returncode, out, self.await_record("caller-killed")

    def test_with_neither_clock_a_hit_and_a_kill_still_work_under_set_eu(self):
        """No /proc/uptime and no $SECONDS, in any shell: the script runs under `set -eu`, so an empty or unset clock reaching arithmetic or a bare
        expansion would abort it. A hit and a kill must all behave; the kill's time is null."""
        copy = self.script_copy(hide_proc=True, hide_seconds=True)
        self.assertEqual(self.run_script(REF, token_env=TOKEN, script=copy).returncode, 0)  # a miss: caches the value
        done = self.run_script(REF, token_env="", script=copy)
        self.assertEqual((done.returncode, done.stdout), (0, "secret-value"), done.stderr)
        code, out, record = self.kill_a_stalled_hit(copy)
        self.assertEqual((code, out), (143, b""))
        self.assertEqual(record["phase"], "hit", record)
        self.assertIsNone(record["seconds"], record)

    @unittest.skipUnless(SH_HAS_SECONDS, "needs a sh with $SECONDS (bash): the macOS /bin/sh, run here as bash invoked as sh")
    def test_without_proc_uptime_the_clock_falls_back_to_seconds(self):
        """macOS has no /proc, and its sh is bash: hide /proc/uptime and the time comes from $SECONDS, for a kill and for a slow hit."""
        copy = self.script_copy(hide_proc=True, hide_seconds=False)
        self.assertEqual(self.run_script(REF, token_env=TOKEN, script=copy).returncode, 0)  # a miss: caches the value
        code, out, record = self.kill_a_stalled_hit(copy)
        self.assertEqual((code, out), (143, b""))
        self.assertIsInstance(record["seconds"], int, record)
        self.assertGreaterEqual(record["seconds"], 0, record)
        # real-clock: Exercise the shell’s own elapsed counter across the slow-hit threshold.
        self.stalled_find(3.2)
        done = self.run_script(REF, token_env="", script=copy)
        self.assertEqual((done.returncode, done.stdout), (0, "secret-value"), done.stderr)
        self.assertGreaterEqual(self.await_record("slow-hit")["seconds"], 3)


# The gaps between a `&` and the `x_pid=$!` after it, and before `wait`, where a caller's SIGTERM can land. Each test runs a copy of the
# script with a gate in one gap: the copy marks that it is in the gap, then spins on builtins (no command the shell would wait out) until
# the test has sent SIGTERM, so the signal lands there every run instead of once in a while under load.
GATE = ': > "$KILL_GAP_IN"; while [ ! -e "$KILL_GAP_GO" ]; do :; done\n\t'
GAPS = {
    "after_op_starts": '\t"$@" &\n\t',
    "before_the_watchdog_starts": '\tcmd_pid=$!\n\t',
    "after_the_watchdog_starts": '2>/dev/null ) >/dev/null 2>&1 &\n\t',
    "before_wait": '\twatchdog_pid=$!\n\t',
}


class CallerKillInEveryGap(unittest.TestCase):
    """pi's SIGTERM in any gap of the bounded read: the script exits 143 at once, records the kill, stops op, and leaves nothing
    holding the caller's pipe (dotfiles: a SIGTERM between the watchdog's `&` and `watchdog_pid=$!` left the watchdog subshell
    holding stdout for the 20 s bound, and one between op's `&` and `cmd_pid=$!` left op running)."""

    def run_gap(self, anchor):
        src = SCRIPT.read_text()
        self.assertEqual(src.count(anchor), 1, "the gap's anchor must match the script once; update GAPS when the script changes")
        tmp = Path(tempfile.mkdtemp(prefix="op-gap-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        bindir, calls, gate_in, gate_go = tmp / "bin", tmp / "op-calls", tmp / "in-gap", tmp / "go"
        bindir.mkdir()
        # real-clock: a hung stand-in the script under test must kill; its finite life ends a leak if it does not.
        (bindir / "op").write_text('#!/bin/sh\necho "$$" > "$FAKE_CALLS.pid"\nexec sleep 300\n')   # op and the script's bound outlast the 60 s guards below
        (bindir / "op").chmod(0o755)
        copy = tmp / "op_read_cached.sh"
        copy.write_text(src.replace(anchor, anchor + GATE))
        env = {"PATH": "%s:/usr/bin:/bin" % bindir, "HOME": str(tmp / "home"), "OP_READ_CACHE_DIR": str(tmp / "cache"),
               "XDG_STATE_HOME": str(tmp / "state"), "FAKE_CALLS": str(calls), "OP_SERVICE_ACCOUNT_TOKEN": TOKEN,
               "KILL_GAP_IN": str(gate_in), "KILL_GAP_GO": str(gate_go), "OP_READ_TIMEOUT_SECONDS": "300"}
        proc = subprocess.Popen([SH, str(copy), REF], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def end():
            try:
                os.killpg(proc.pid, signal.SIGKILL)   # the script and anything it left holding the pipe
            except ProcessLookupError:
                pass
            proc.communicate()
        self.addCleanup(end)
        pid_file = Path(str(calls) + ".pid")
        deadline = time.monotonic() + 60
        # safety-deadline: The signal must land inside the selected startup gap.
        while not (gate_in.exists() and pid_file.exists() and pid_file.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(gate_in.exists() and pid_file.read_text().strip(), "the copy reached the gap and op started")
        op_pid = int(pid_file.read_text())
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(op_pid)], capture_output=True))
        proc.terminate()
        gate_go.touch()
        try:
            out, _ = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            self.fail("the caller's pipe was still open 60 s after SIGTERM: something the script started holds it (for its 300 s bound)")
        self.assertEqual((proc.returncode, out), (143, b""))
        log = tmp / "state" / "agent-harness" / "op-read-cached.jsonl"
        self.assertIn('"reason":"caller-killed"', log.read_text())
        self.assertTrue(stopped(op_pid), "op was stopped too")
        self.assertEqual([p for p in (tmp / "cache").rglob("*") if p.is_file()], [], "no temp output left behind")

    def test_after_op_starts(self):
        self.run_gap(GAPS["after_op_starts"])

    def test_before_the_watchdog_starts(self):
        self.run_gap(GAPS["before_the_watchdog_starts"])

    def test_after_the_watchdog_starts(self):
        self.run_gap(GAPS["after_the_watchdog_starts"])

    def test_before_wait(self):
        self.run_gap(GAPS["before_wait"])


# The state a just-forked shell is in for a while on a busy machine: forked, its code not run yet, so it still carries the parent's
# signal handlers. dash drops a SIGTERM that lands then (it clears the inherited traps after the signal was noted, and there is no
# trap left to run it), so a watchdog subshell stopped with SIGTERM could live on. fork_stall.c holds the watchdog's fork child in that
# state until the test releases it, so the signal lands there every run instead of once in a while under load.
@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("cc"), "stalls dash's fork with an LD_PRELOAD library: Linux and a C compiler")
class WatchdogChildNotYetRunning(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.libdir = Path(tempfile.mkdtemp(prefix="op-fork-stall-")).resolve()
        cls.lib = cls.libdir / "fork_stall.so"
        built = subprocess.run(["cc", "-shared", "-fPIC", "-o", str(cls.lib), str(Path(__file__).with_name("fork_stall.c")), "-ldl"],
                               capture_output=True, text=True)
        assert built.returncode == 0, built.stderr

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.libdir, True)

    def start(self, op_text):
        """Run a copy of the script that arms the stall just before the watchdog's fork. Returns the Popen and the stalled child's pid."""
        src = SCRIPT.read_text()
        anchor = GAPS["before_the_watchdog_starts"]
        self.assertEqual(src.count(anchor), 1, "the anchor must match the script once; update GAPS when the script changes")
        self.tmp = tmp = Path(tempfile.mkdtemp(prefix="op-stall-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        bindir = tmp / "bin"
        bindir.mkdir()
        (bindir / "op").write_text(op_text)
        (bindir / "op").chmod(0o755)
        copy = tmp / "op_read_cached.sh"
        copy.write_text(src.replace(anchor, anchor + 'echo $$ > "$FORK_STALL_ARM"\n\t'))
        self.go = tmp / "go"
        env = {"PATH": "%s:/usr/bin:/bin" % bindir, "HOME": str(tmp / "home"), "OP_READ_CACHE_DIR": str(tmp / "cache"),
               "XDG_STATE_HOME": str(tmp / "state"), "FAKE_CALLS": str(tmp / "op-calls"), "OP_SERVICE_ACCOUNT_TOKEN": TOKEN,
               "OP_READ_TIMEOUT_SECONDS": "300", "LD_PRELOAD": str(self.lib), "FORK_STALL_ARM": str(tmp / "arm"), "FORK_STALL_IN": str(tmp / "in"),
               "FORK_STALL_GO": str(self.go)}
        # its own session: the cleanup can end whatever the script left, however the test ended
        proc = subprocess.Popen([SH, str(copy), REF], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        self.addCleanup(self.end, proc)
        stalled = tmp / "in"
        def held():
            return stalled.exists() and stalled.read_text().endswith("\n")
        # Waits on two events, not on a time: the stall library has written the held child's pid, or the script has exited without
        # ever reaching the fork (then it can never arm, so fail at once with what it printed). However slow the machine, the first
        # one happens; the CI job's own timeout is the guard against a hang.
        while not held():
            if proc.poll() is not None and not held():
                out, err = self.end(proc)
                self.fail("the script exited (status %s) before the watchdog's fork child was held by the stall library; stdout %r, stderr %r"
                          % (proc.returncode, out, err))
            time.sleep(0.01)
        return proc, int(stalled.read_text())

    def end(self, proc):
        self.go.touch()
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return proc.communicate()

    def describe(self, proc, pid):
        """What `pid` is and which of its files are the caller's pipes: evidence for a failure message."""
        mine = {os.readlink("/proc/self/fd/%d" % f.fileno()) for f in (proc.stdout, proc.stderr)}
        try:
            with open("/proc/%d/stat" % pid) as f:
                state = f.read().rsplit(")", 1)[1].split()[0]
            held = sorted(fd for fd in os.listdir("/proc/%d/fd" % pid) if os.readlink("/proc/%d/fd/%s" % (pid, fd)) in mine)
        except (FileNotFoundError, ProcessLookupError):
            return "pid %d is gone" % pid
        return "pid %d is alive (state %s) and holds the caller's pipes on fds %s" % (pid, state, held)

    def children_of(self, pid):
        kids = []
        for d in os.listdir("/proc"):
            try:
                with open("/proc/%s/stat" % d) as f:
                    if int(f.read().rsplit(")", 1)[1].split()[1]) == pid:
                        kids.append(int(d))
            except (OSError, ValueError, IndexError):
                continue
        return kids

    def test_a_caller_kill_leaves_nothing_holding_the_pipe_while_the_watchdog_child_has_not_run(self):
        # real-clock: a hung stand-in the script under test must kill; its finite life ends a leak if it does not.
        proc, child = self.start('#!/bin/sh\necho "$$" > "$FAKE_CALLS.pid"\nexec sleep 300\n')   # outlasts the 60 s guards below
        pid_file = Path(str(self.tmp / "op-calls") + ".pid")
        deadline = time.monotonic() + 60
        # safety-deadline: Wait for the command to start before terminating its caller.
        while not (pid_file.exists() and pid_file.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.01)
        op_pid = int(pid_file.read_text())
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(op_pid)], capture_output=True))
        proc.terminate()
        self.assertIsNotNone(proc.wait(timeout=60), "the script itself exits on the caller's SIGTERM")
        self.go.touch()   # only now does the watchdog's child run: a SIGTERM sent to it earlier was never seen by it
        try:
            out, _ = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            self.fail("the caller's pipe was still open 60 s after the script exited: %s" % self.describe(proc, child))
        self.assertEqual((proc.returncode, out), (143, b""))
        self.assertTrue(stopped(child), "the watchdog was stopped, not left to run out its bound and kill a stale pid")
        self.assertTrue(stopped(op_pid), "op was stopped too")
        self.assertIn('"reason":"caller-killed"', (self.tmp / "state" / "agent-harness" / "op-read-cached.jsonl").read_text())

    def test_a_caller_kill_after_the_watchdog_child_is_running_leaves_nothing_holding_the_pipe(self):
        """The control: the same kill with the watchdog child already running its sleep."""
        # real-clock: a hung stand-in the script under test must kill; its finite life ends a leak if it does not.
        proc, child = self.start('#!/bin/sh\nexec sleep 300\n')   # outlasts the 60 s guards below
        self.go.touch()
        deadline = time.monotonic() + 60
        # safety-deadline: The control requires a running watchdog child.
        while not self.children_of(child) and time.monotonic() < deadline:   # its sleep exists: it has run
            time.sleep(0.01)
        self.assertTrue(self.children_of(child), "the watchdog child started its sleep")
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            self.fail("the caller's pipe was still open 60 s after SIGTERM: %s" % self.describe(proc, child))
        self.assertEqual((proc.returncode, out), (143, b""))
        self.assertTrue(stopped(child), "the watchdog was stopped")

    def test_a_finished_read_does_not_wait_for_a_watchdog_child_that_has_not_run(self):
        """op is done at once; the script must not wait out the watchdog's bound for a child it cannot signal yet."""
        proc, child = self.start('#!/bin/sh\nprintf secret-value\n')
        try:
            out, _ = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            self.fail("the script was still waiting for its watchdog 60 s after op finished: %s" % self.describe(proc, child))
        self.assertEqual((proc.returncode, out), (0, b"secret-value"))
        self.assertTrue(stopped(child), "the watchdog was stopped")


if __name__ == "__main__":
    unittest.main()
