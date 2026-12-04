"""Black-box tests for dot_local/user_scripts/executable_op_read_cached.sh: the 1Password token guard.

The real script runs as a real process with a fake `op` first on PATH. The fake logs its arguments and answers only when the
token in its environment is the expected one. Checked from outside: exit status, stdout, stderr, and whether op ran at all.
Run: python3 -m unittest discover -s tests/op-token -v
"""
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/user_scripts/executable_op_read_cached.sh"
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
    while True:
        try:
            with open("/proc/%d/stat" % pid) as f:
                if f.read().rsplit(")", 1)[1].split()[0] == "Z":
                    return True
        except FileNotFoundError:
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)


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

    def run_script(self, *args, token_env=None, token_file=None):
        """token_env: the OP_SERVICE_ACCOUNT_TOKEN value to set (None: unset). token_file: the token file's text, if any."""
        if token_file is not None:
            (self.home / ".config/agent-harness").mkdir(parents=True, exist_ok=True)
            (self.home / ".config/agent-harness/op-service-token").write_text(token_file)
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "OP_READ_CACHE_DIR": str(self.tmp / "cache"),
               "XDG_STATE_HOME": str(self.tmp / "state"), "FAKE_CALLS": str(self.calls), "EXPECT_TOKEN": TOKEN}
        if token_env is not None:
            env["OP_SERVICE_ACCOUNT_TOKEN"] = token_env
        return subprocess.run(["sh", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)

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
        (self.bin / name).write_text('#!/bin/sh\necho "%s $*" >> "$FAKE_CALLS"\nexec sleep 30\n' % name)  # exec: one process, like the real op binary
        (self.bin / name).chmod(0o755)

    def op_calls(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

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
        for name in ("op", "shasum", "sha256sum"):
            self.slow_tool(name)  # each hangs 30 s: a hit that touched one would blow the bound below
        start = time.monotonic()
        done = self.run_script(REF, token_env="", token_file="unreadable-on-purpose")
        took = time.monotonic() - start
        self.assertEqual((done.returncode, done.stdout), (0, "secret-value"), done.stderr)
        self.assertEqual(self.op_calls(), [], "a hit ran none of op, shasum or sha256sum")
        self.assertLess(took, 2.0, "a hit must stay far under pi's 10 s limit")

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
        start = time.monotonic()
        done = self.run_script(REF, token_env=TOKEN)
        took = time.monotonic() - start
        self.assertEqual((done.returncode, done.stdout), (0, "secret-value"), done.stderr)
        self.assertLess(took, 9.5, "the default op bound must leave pi time to get the stale value")
        self.assertEqual(len([l for l in self.records() if "op-failed-stale-served" in l]), 1, self.records())
        record = json.loads([l for l in self.records() if "op-failed-stale-served" in l][0])
        self.assertEqual((record["reason"], record["op_exit"]), ("timeout", 137), record)
        self.assertLessEqual(record["op_seconds"], 7, record)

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
        done = subprocess.run(["sh", str(SCRIPT), REF], env={"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "OP_READ_CACHE_DIR": str(self.tmp / "cache"),
                              "XDG_STATE_HOME": str(self.tmp / "state"), "FAKE_CALLS": str(self.calls), "OP_SERVICE_ACCOUNT_TOKEN": TOKEN, "OP_READ_TIMEOUT_SECONDS": "1"},
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 75, done.stderr)
        record = json.loads([l for l in self.records() if '"event":"op-failed"' in l][0])
        self.assertEqual((record["reason"], record["op_exit"], record["class"]), ("timeout", 137, "unavailable"), record)

    def test_a_timeout_is_a_timeout_whatever_op_printed_first(self):
        """The watchdog's kill (137) is judged before stderr: an op that printed a missing-field line and then hung is still unavailable."""
        (self.bin / "op").write_text("#!/bin/sh\necho \"item 'a/b' does not have a field 'c'\" >&2\nexec sleep 30\n")
        (self.bin / "op").chmod(0o755)
        done = subprocess.run(["sh", str(SCRIPT), REF], env={"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "OP_READ_CACHE_DIR": str(self.tmp / "cache"),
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
        done = subprocess.run(["sh", str(SCRIPT), REF], env=env, capture_output=True, text=True, timeout=30)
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

    def test_with_nothing_cached_a_slow_read_gets_the_long_bound(self):
        (self.bin / "op").write_text('#!/bin/sh\nsleep 7\nprintf slow-value\n')  # past 5 s, inside 20 s
        done = self.run_script(REF, token_env=TOKEN)
        self.assertEqual((done.returncode, done.stdout), (0, "slow-value"), done.stderr)
        self.assertEqual(self.cache_entry().read_text(), "slow-value")

    def test_a_caller_kill_during_a_no_cache_read_is_recorded_and_stops_op(self):
        """pi's execSync sends SIGTERM at 10 s, inside the 20 s no-cache bound: the read must still be logged."""
        (self.bin / "op").write_text('#!/bin/sh\necho "$$" > "$FAKE_CALLS.pid"\nexec sleep 30\n')
        (self.bin / "op").chmod(0o755)
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "OP_READ_CACHE_DIR": str(self.tmp / "cache"),
               "XDG_STATE_HOME": str(self.tmp / "state"), "FAKE_CALLS": str(self.calls), "OP_SERVICE_ACCOUNT_TOKEN": TOKEN}
        proc = subprocess.Popen(["sh", str(SCRIPT), REF], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        pid_file = Path(str(self.calls) + ".pid")
        deadline = time.monotonic() + 10
        while not (pid_file.exists() and pid_file.read_text().strip()) and time.monotonic() < deadline:   # the redirect makes it empty first
            time.sleep(0.05)
        self.assertTrue(pid_file.exists(), "op started")
        proc.terminate()  # SIGTERM, as execSync's timeout sends
        start = time.monotonic()
        out, _ = proc.communicate(timeout=10)
        self.assertLess(time.monotonic() - start, 3, "the script exits promptly on the caller's SIGTERM")
        self.assertEqual((proc.returncode, out), (143, b""))
        record = json.loads([l for l in self.records() if '"event":"op-failed"' in l][0])
        self.assertEqual(record["reason"], "caller-killed", record)
        op_pid = int(pid_file.read_text())
        self.assertTrue(stopped(op_pid), "op was stopped too")
        self.assertEqual([p for p in (self.tmp / "cache").rglob("*") if p.is_file()], [], "no temp output left behind")

    def stalled_find(self, seconds):
        """`find` first on PATH that stalls (as a paged-out process does), then runs the real find; it marks when it started."""
        (self.bin / "find").write_text('#!/bin/sh\n: > "$FAKE_CALLS.find"\nsleep %s\nexec /usr/bin/find "$@"\n' % seconds)
        (self.bin / "find").chmod(0o755)

    @unittest.skipUnless(subprocess.run(["sh", "-c", 'echo "${SECONDS:-none}"'], capture_output=True, text=True).stdout.strip() != "none",
                         "this sh has no $SECONDS (dash): slow hits are not timed there, by design")
    def test_a_hit_that_takes_seconds_is_recorded_as_slow(self):
        self.assertEqual(self.run_script(REF, token_env=TOKEN).returncode, 0)  # a miss: caches the value
        self.stalled_find(3.2)
        done = self.run_script(REF, token_env="")
        self.assertEqual((done.returncode, done.stdout), (0, "secret-value"), done.stderr)
        deadline = time.monotonic() + 5      # the record is written in the background, after the value is returned
        while not [l for l in self.records() if '"event":"slow-hit"' in l] and time.monotonic() < deadline:
            time.sleep(0.05)
        record = json.loads([l for l in self.records() if '"event":"slow-hit"' in l][0])
        self.assertGreaterEqual(record["seconds"], 3, record)

    def test_a_caller_kill_during_a_hit_is_recorded_with_its_phase(self):
        """pi's execSync sends SIGTERM at 10 s: a hit stalled by the machine must still leave a record naming where it was."""
        self.assertEqual(self.run_script(REF, token_env=TOKEN).returncode, 0)
        self.stalled_find(2)
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "OP_READ_CACHE_DIR": str(self.tmp / "cache"),
               "XDG_STATE_HOME": str(self.tmp / "state"), "FAKE_CALLS": str(self.calls)}
        proc = subprocess.Popen(["sh", str(SCRIPT), REF], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        marker = Path(str(self.calls) + ".find")
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        proc.terminate()
        out, _ = proc.communicate(timeout=15)
        self.assertEqual((proc.returncode, out), (143, b""))
        record = json.loads([l for l in self.records() if '"event":"caller-killed"' in l][0])
        self.assertEqual(record["phase"], "hit", record)
        self.assertEqual(record["ref"], REF, record)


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
        (bindir / "op").write_text('#!/bin/sh\necho "$$" > "$FAKE_CALLS.pid"\nexec sleep 30\n')
        (bindir / "op").chmod(0o755)
        copy = tmp / "op_read_cached.sh"
        copy.write_text(src.replace(anchor, anchor + GATE))
        env = {"PATH": "%s:/usr/bin:/bin" % bindir, "HOME": str(tmp / "home"), "OP_READ_CACHE_DIR": str(tmp / "cache"),
               "XDG_STATE_HOME": str(tmp / "state"), "FAKE_CALLS": str(calls), "OP_SERVICE_ACCOUNT_TOKEN": TOKEN,
               "KILL_GAP_IN": str(gate_in), "KILL_GAP_GO": str(gate_go)}
        proc = subprocess.Popen(["sh", str(copy), REF], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: proc.poll() is None and (proc.kill(), proc.communicate()))
        pid_file = Path(str(calls) + ".pid")
        deadline = time.monotonic() + 20
        while not (gate_in.exists() and pid_file.exists() and pid_file.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(gate_in.exists() and pid_file.read_text().strip(), "the copy reached the gap and op started")
        op_pid = int(pid_file.read_text())
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(op_pid)], capture_output=True))
        proc.terminate()
        start = time.monotonic()
        gate_go.touch()
        try:
            out, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            self.fail("the caller's pipe was still open 10 s after SIGTERM: something the script started holds it")
        self.assertLess(time.monotonic() - start, 3, "the script and everything it started let go of the caller's pipe at once")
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


if __name__ == "__main__":
    unittest.main()
