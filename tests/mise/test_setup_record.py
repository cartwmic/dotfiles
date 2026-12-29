"""The mise bootstrap leaves one line for each installation step in steps.jsonl, and a failed step's line says why.

The real script is rendered with chezmoi (both profiles) and run in a throwaway HOME with a stand-in mise first on PATH. Like the real one, the stand-in
starts each task of `mise run` with MISE_UNIX_DEFAULT_INLINE_SHELL_ARGS and MISE_TASK_NAME, stops at the first task that fails, and copies its own errors
to MISE_LOG_FILE. Run: python3 -m unittest discover -s tests/mise
"""
import json
import os
import platform
import pty
import re
import select
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "run_onchange_after_10_mise_bootstrap.sh.tmpl"
TOOLS = "sh bash env awk basename cat cut date dirname grep ls mkdir mkfifo mktemp rm sed sleep tail tee tr uname".split()
# Where the script looks for a mise that is not on PATH; a test must never start the machine's own.
MACHINE_MISE = ("/opt/homebrew/bin/mise", "/usr/local/bin/mise")
PROFILES = ("personal", "axon-work-computer")

FAKE_MISE = r"""#!/bin/sh
task() {
  export MISE_TASK_NAME="$1"
  eval "${MISE_UNIX_DEFAULT_INLINE_SHELL_ARGS:-sh -o errexit -c} \"\$2\"" || { s=$?; echo "[$1] ERROR task failed" >&2; exit $s; }
}
case "$*" in
  --version) echo "2026.12.0 linux-x64 (2026-12-01)" ;;
  install)
    [ -z "$FAKE_INSTALL_ERROR" ] || { echo "$FAKE_INSTALL_ERROR" | tee -a "${MISE_LOG_FILE:-/dev/null}" >&2; exit 3; } ;;
  "run bootstrap")
    task install-uv 'trap "echo cleaned" EXIT; echo uv ready'
    task install-rust "$FAKE_RUST"
    task bootstrap 'echo all done' ;;
  run\ *) task "$2" "echo $2" ;;
esac
"""


def spotify_steps(profile):
    """The personal Mac mini runs one more task after bootstrap."""
    host = re.search(r'\.chezmoi\.hostname "([^"]+)"', SCRIPT.read_text())
    if profile == "personal" and platform.system() == "Darwin" and host and platform.node().split(".")[0] == host[1]:
        return ["install-spotify"]
    return []


def link_tools(folder):
    """Only these tools, so that nothing else on the machine (its mise above all) can be found on PATH."""
    for name in TOOLS:
        (folder / name).symlink_to(shutil.which(name, path="/usr/bin:/bin"))


class SetupRecordTest(unittest.TestCase):
    def run_script(self, profile="personal", *, rust="echo rust ready", mise=True, **env_extra):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, bin_dir, scratch = root / "home", root / "bin", root / "scratch"
            for d in (home, bin_dir, scratch):
                d.mkdir()
            cfg = root / "chezmoi.yaml"
            cfg.write_text("data:\n  profile: %s\n" % profile)
            rendered = subprocess.run(["chezmoi", "--source", str(REPO), "--config", str(cfg), "--config-format", "yaml", "--destination", str(home),
                                       "execute-template"], input=SCRIPT.read_text(), capture_output=True, text=True, env=dict(os.environ, HOME=str(home)), check=True).stdout
            script = root / "script.sh"
            for path in MACHINE_MISE:
                self.assertIn(path, rendered)
                rendered = rendered.replace(path, str(root / "no-mise-here"))
            script.write_text(rendered)
            link_tools(bin_dir)
            if mise:
                (bin_dir / "mise").write_text(FAKE_MISE)
                (bin_dir / "mise").chmod(0o755)
            env = {"HOME": str(home), "PATH": str(bin_dir), "TMPDIR": str(scratch), "GITHUB_TOKEN": "plainvalue-of-the-token",
                   "FAKE_RUST": rust, **env_extra}
            r = subprocess.run(["sh", str(script)], capture_output=True, text=True, env=env, timeout=60)
            log = home / ".local/state/mise-bootstrap/steps.jsonl"
            self.text = log.read_text() if log.exists() else ""
            self.assertEqual(list(scratch.iterdir()), [], "a temporary log was left behind")
            return r, [json.loads(line) for line in self.text.splitlines()]

    def test_a_setup_that_works_leaves_one_line_for_each_step_and_shows_nothing_new(self):
        for profile in PROFILES:
            with self.subTest(profile=profile):
                r, records = self.run_script(profile)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual([(s["step"], s["result"]) for s in records],
                                 [(n, "ok") for n in ("setup-ubuntu-essentials", "mise install", "install-uv", "install-rust", "bootstrap", *spotify_steps(profile))])
                self.assertEqual(len({s["run"] for s in records}), 1)
                self.assertNotIn("last_lines", self.text)
                self.assertEqual(r.stdout.splitlines(), ["setup-ubuntu-essentials", "uv ready", "cleaned", "rust ready", "all done", *spotify_steps(profile)])
                self.assertEqual([l for l in r.stderr.splitlines() if " INFO: " not in l], [])

    def test_a_setup_that_stops_at_rust_names_the_step_and_the_reason(self):
        for profile in PROFILES:
            with self.subTest(profile=profile):
                r, records = self.run_script(profile, rust='echo "Installing \\"rustup\\"..."; echo "curl: (6) Could not resolve host" >&2; exit 7; echo never')
                self.assertEqual(r.returncode, 7)
                self.assertIn('Installing "rustup"...', r.stdout)
                self.assertIn("Could not resolve host", r.stderr)
                failed = [s for s in records if s["step"] == "install-rust"]
                self.assertEqual([(s["result"], s["status"]) for s in failed], [("failed", 7)])
                self.assertEqual(sorted(failed[0]["last_lines"].splitlines()), ['Installing "rustup"...', "curl: (6) Could not resolve host"])
                self.assertNotIn("bootstrap", [s["step"] for s in records])

    def test_every_real_task_goes_through_the_record(self):
        """mise starts a task that names its own shell, or begins with #!, without the record; and Rust must still be part of the bootstrap."""
        tasks = {}
        for path in (REPO / "dot_config/mise/config.toml", *(REPO / "dot_config/mise/conf.d").glob("*.toml")):
            tasks.update(tomllib.loads(path.read_text()).get("tasks", {}))
        self.assertEqual([n for n, t in tasks.items() if "shell" in t or "file" in t or str(t.get("run", "")).lstrip().startswith("#!")], [])
        reached, todo = set(), ["bootstrap"]
        while todo:
            name = todo.pop()
            if name not in reached:
                reached.add(name)
                todo += tasks.get(name, {}).get("depends", [])  # a name with * is a pattern
        self.assertIn("install-rust", reached)

    def test_a_command_that_fails_inside_a_step_still_stops_that_step(self):
        r, records = self.run_script(rust="false; echo went on")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("went on", r.stdout)
        self.assertIn(("install-rust", "failed"), [(s["step"], s["result"]) for s in records])

    def test_a_failed_tool_install_is_recorded_with_the_error_mise_gave(self):
        r, records = self.run_script(FAKE_INSTALL_ERROR="mise ERROR Failed to install gh: 403")
        self.assertEqual(r.returncode, 3)
        self.assertEqual((records[-1]["step"], records[-1]["result"], records[-1]["last_lines"]), ("mise install", "failed", "mise ERROR Failed to install gh: 403"))

    def test_only_the_last_lines_are_kept(self):
        _, records = self.run_script(rust="i=0; while [ $i -lt 50 ]; do i=$((i+1)); echo line $i; done; exit 1")
        (failed,) = [s for s in records if s["step"] == "install-rust"]
        self.assertEqual(failed["last_lines"].splitlines(), ["line %d" % i for i in range(31, 51)])

    def test_the_record_holds_no_password_token_or_key(self):
        # Built from parts so that no scanner takes this file for a leak.
        secrets = {
            "plainvalue-of-the-token": "remote said plainvalue-of-the-token is bad",
            "gh" + "p_" + "a1B2" * 9: "bad credential gh" + "p_" + "a1B2" * 9,
            "proxyuser:proxypass@10.0.0.1:3128": "curl: (5) Could not resolve proxy: proxyuser:proxypass@10.0.0.1:3128",
            "curlrc pa/ss": "curl: (5) Unsupported proxy syntax in 'someone:curlrc pa/ss@10.0.0.2:3128': Bad password",
            "hunter2hunter2": "DB_PASSWORD=hunter2hunter2",
            "two words": 'password: "two words"',
            "flagvalue99": "curl --token flagvalue99 x",
            "abc.def-ghi": "Authorization: Bearer abc.def-ghi",
            "dXNlcjpwYXNz": "authorization: Basic dXNlcjpwYXNz",
            "urlpass": "fatal: https://someone:urlpass@example.com/x failed",
            "u@rlpass": "fatal: https://someone:u@rlpass@example.com/y failed",
            "signedpart": "GET https://example.com/f.tgz?X-Sig=signedpart 403",
            "MIIEkeybody": "-----BEGIN RSA PRIVATE" + " KEY-----\nMIIEkeybody\n-----END RSA PRIVATE" + " KEY-----",
        }
        rust = "cat <<'TXT'\nreason before npm:some-tool@1.2.3\n%s\nreason after\nTXT\nexit 1" % "\n".join(secrets.values())
        r, records = self.run_script(rust=rust, https_proxy="proxyuser:proxypass@10.0.0.1:3128")
        (failed,) = [s for s in records if s["step"] == "install-rust"]
        for secret in (*secrets, "rlpass"):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, self.text)
                if secret in secrets:
                    self.assertIn(secret, r.stdout)  # the screen is unchanged
        for kept in ("npm:some-tool@1.2.3", "reason before", "reason after", "DB_PASSWORD=[redacted]", "example.com/f.tgz"):
            self.assertIn(kept, failed["last_lines"])

    def test_malformed_proxy_logins_are_redacted_while_failure_reasons_survive(self):
        secrets = {
            "ab'cd@remaining": "curl: (5) Unsupported proxy syntax in 'someone:ab'cd@remaining@127.0.0.1:3128': Bad hostname",
            "dblquote pa/ss": 'curl: (5) Unsupported proxy syntax in "someone:dblquote pa/ss@10.0.0.2:3128": Bad password',
            "npmrc-secret": "https-proxy = npmuser:npmrc-secret@10.0.0.3:3128",
            "unquoted bad pass": "npm error Invalid proxy someone:unquoted bad pass@10.0.0.4:3128",
            "p@ssfrag": "npm error Invalid proxy someone:p@ssfrag@10.0.0.4:3128",
            "flag-proxy-secret": "curl --proxy-user someone:flag-proxy-secret https://example.com",
        }
        rust = (
            "cat <<'TXT'\nerror: proxy: connection refused\n"
            "mise ERROR: proxy failed installing npm:foo@1.2.3\n%s\nTXT\nexit 1" % "\n".join(secrets.values())
        )
        r, records = self.run_script(rust=rust)
        (failed,) = [s for s in records if s["step"] == "install-rust"]
        for secret in (*secrets, "remaining", "ssfrag"):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, self.text)
                if secret in secrets:
                    self.assertIn(secret, r.stdout)
        for kept in ("error: proxy: connection refused", "mise ERROR: proxy failed installing npm:foo@1.2.3", "Bad hostname", "Bad password"):
            self.assertIn(kept, failed["last_lines"])

    def test_a_missing_mise_is_recorded(self):
        r, records = self.run_script(mise=False)
        self.assertEqual(r.returncode, 1)
        self.assertEqual([(s["step"], s["result"]) for s in records], [("find mise", "failed")])
        self.assertIn("mise not found", records[0]["last_lines"])

    def test_an_unwritable_record_or_temp_folder_does_not_stop_the_setup(self):
        for extra in ({"XDG_STATE_HOME": "/dev/null/state"}, {"TMPDIR": "/dev/null/tmp"}):
            with self.subTest(extra=extra):
                r, records = self.run_script(**extra)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(records, [])
                self.assertIn("rust ready", r.stdout)
                self.assertEqual([l for l in r.stderr.splitlines() if " INFO: " not in l], [])

    def test_large_output_on_both_streams_does_not_deadlock(self):
        rust = (
            "i=0; while [ $i -lt 1500 ]; do i=$((i+1)); "
            "printf 'stdout-%04d-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\\n' $i; "
            "printf 'stderr-%04d-yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy\\n' $i >&2; "
            "done; exit 5"
        )
        r, records = self.run_script(rust=rust)
        self.assertEqual(r.returncode, 5)
        out_lines = [l for l in r.stdout.splitlines() if l.startswith("stdout-")]
        err_lines = [l for l in r.stderr.splitlines() if l.startswith("stderr-")]
        self.assertEqual(len(out_lines), 1500)
        self.assertEqual(len(err_lines), 1500)
        self.assertTrue(out_lines[-1].startswith("stdout-1500-"))
        self.assertTrue(err_lines[-1].startswith("stderr-1500-"))
        (failed,) = [s for s in records if s["step"] == "install-rust"]
        self.assertEqual((failed["result"], failed["status"]), ("failed", 5))
        kept = failed["last_lines"].splitlines()
        self.assertEqual(len(kept), 20)
        self.assertTrue(all(l.startswith(("stdout-", "stderr-")) for l in kept))
        self.assertTrue(any(l.startswith(("stdout-1500-", "stderr-1500-")) for l in kept))

    def test_terminal_run_records_failed_step_and_keeps_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, scratch = root / "home", root / "scratch"
            home.mkdir()
            scratch.mkdir()
            env = {
                "HOME": str(home),
                "PATH": "/usr/bin:/bin",
                "TMPDIR": str(scratch),
                "MISE_TASK_NAME": "tty-step",
            }
            cmd = (
                "i=0; while [ $i -lt 500 ]; do i=$((i+1)); "
                "printf 'tty-out-%04d-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\\n' $i; "
                "printf 'tty-err-%04d-yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy\\n' $i >&2; "
                "done; echo tty-out-last; echo tty-err-last >&2; exit 4"
            )
            master, slave = pty.openpty()
            try:
                p = subprocess.Popen(
                    ["sh", str(REPO / "scripts/setup-step.sh"), "--task", cmd],
                    stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True,
                )
            finally:
                os.close(slave)
            chunks = []
            try:
                while True:
                    ready, _, _ = select.select([master], [], [], 10)
                    if not ready:
                        break
                    try:
                        data = os.read(master, 4096)
                    except OSError:
                        break
                    if not data:
                        break
                    chunks.append(data)
            finally:
                os.close(master)
            rc = p.wait(timeout=15)
            output = b"".join(chunks).decode("utf-8", errors="replace").replace("\r\n", "\n")
            self.assertEqual(rc, 4)
            self.assertEqual(len([l for l in output.splitlines() if l.startswith("tty-out-0")]), 500)
            self.assertEqual(len([l for l in output.splitlines() if l.startswith("tty-err-0")]), 500)
            self.assertIn("tty-out-last", output)
            self.assertIn("tty-err-last", output)
            log = home / ".local/state/mise-bootstrap/steps.jsonl"
            (record,) = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual((record["step"], record["result"], record["status"]), ("tty-step", "failed", 4))
            kept = record["last_lines"].splitlines()
            self.assertEqual(len(kept), 20)
            self.assertEqual(kept[-2:], ["tty-out-last", "tty-err-last"])
            self.assertEqual(list(scratch.iterdir()), [], "a temporary log was left behind")


if __name__ == "__main__":
    unittest.main()
