"""The installed Codex seat entry points, run for real (AGENT-41 run 4, Slice 1): codex-seat-launch-lead, codex-seat-launch-builder,
codex-seat-launch and codex-seat-trust.

Two layers, both run on kgate with no skips:

- InstalledLayoutTests run the entry points from a scratch copy of the installed layout and stop at the argument parse, so they touch
  no state.
- AccountEndToEndTests run both role wrappers through the real launcher and trust entry points, from a scratch installed layout. The
  pinned executable is a small C stand-in built with gcc in the scratch root. Nothing needs a user namespace or a mount.

There is no fixture boundary. The launcher derives its account home from its own installed path (codex_seat_io.install_root), so the
scratch copy lays the unmodified files out at <scratch>/.local/bin and <scratch>/.local/share/agent-harness/seats, and the entry points,
wrappers, checks and exec run byte for byte as they ship.
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

import test_codex_seat_io as sio_tests
from test_codex_seat_io import Scratch, write

sio = sio_tests.sio
core = sio_tests.core

ROOT = pathlib.Path(__file__).resolve().parents[2]
BIN = ROOT / "dot_local" / "bin"
SEATS = ROOT / "dot_local" / "share" / "agent-harness" / "seats"
ENTRIES = ("codex-seat-launch", "codex-seat-trust", "codex-seat-launch-lead", "codex-seat-launch-builder")
STAND_IN_VERSION = "codex-cli 9.9.9-test"
SEP = "--end--"

# The seat route (AGENT-41 run 4): the only argument lists the launcher execs. T3 sends exactly these to a seat's Codex binary:
# the version probe, the capability probe, and the app-server start with the -c pair T3 adds (T3 runtime bytes 129673867 and
# 124650312; seat instances have no launch args). Everything else is refused before any executable starts, including no argument
# (the interactive TUI), exec, login, and any flag that changes trust, approvals, sandbox, folder, user config, rules, features,
# the seat, provider, model, files or the listener.
REFUSED_ARGUMENTS = (
    [],  # no argument: the interactive TUI
    ["exec", "--model", "x", "-"],  # T3 one-shot operations: refused, parity ruling (no one-shot exec on managed seats)
    ["exec", "--ephemeral", "--skip-git-repo-check", "-"],
    ["login"],
    ["app-server", "--listen", "stdio://"],
    ["app-server", "--listen=stdio://"],
    ["app-server", "--stdio"],
    ["app-server", "-c", "thread_unload_delay_secs=1"],
    ["app-server", "-cthread_unload_delay_secs=0"],
    ["app-server", "-c", "thread_unload_delay_secs=0", "-c", "model=x"],
    ["app-server", "-c", "thread_unload_delay_secs=0", "--listen", "stdio://"],
    ["app-server", "--help", "--listen", "stdio://"],
    ["--version", "x"],
    ["app-server", "--check"],
    ["app-server", "-c", "thread_unload_delay_secs=0", "--check"],
    ["-o", "x"],
    ["-i", "x"],
    ["--json"],
    ["--ephemeral"],
    ["--no-daemon"],
    ["--dangerously-bypass-hook-trust"],
    ["--dangerously-bypass-approvals-and-sandbox"],
    ["--ignore-user-config"],
    ["--ignore-rules"],
    ["-c", "model=x"],
    ["-cmodel=x"],
    ["--config", "model=x"],
    ["--config=model=x"],
    ["--enable", "x"],
    ["--enable=x"],
    ["--disable", "x"],
    ["--remote", "ws://127.0.0.1:1"],
    ["--remote=ws://127.0.0.1:1"],
    ["-s", "danger-full-access"],
    ["-sdanger-full-access"],
    ["--sandbox=danger-full-access"],
    ["-a", "never"],
    ["--ask-for-approval=never"],
    ["--approve-for-me"],
    ["--add-dir", "/"],
    ["--trust"],
    ["-C", "/"],
    ["-C/"],
    ["--cd=/"],
    ["-p", "x"],
    ["-px"],
    ["--profile=x"],
    ["--seat", "builder"],
    ["--strict-config"],
    ["--cloud"],
    ["--oss"],
    ["--local-provider", "ollama"],
    ["--search"],
    ["--worktree"],
    ["--listen", "ws://127.0.0.1:9"],
    ["--listen=ws://127.0.0.1:9"],
    ["--listen"],
    ["--ws-token-file", "/x"],
    ["--startup-oauth"],
    ["--cloud-skills-snapshot", "/x"],
    ["--code-mode-host", "ws://x"],
    ["app-server", "--listen", "stdio://", "--ignore-rules"],
    ["--version", "--enable", "x"],
)
# T3's own forms on the seat route (see above). These reach the pinned executable unchanged.
ALLOWED_ARGUMENTS = (
    ["--version"],
    ["app-server", "--help"],
    ["app-server"],
    ["app-server", "-c", "thread_unload_delay_secs=0"],
)

C_SOURCE = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

/* Test stand-in for the pinned Codex binary. Every call appends its argv to ARGV_LOG, one argument per line, then "--end--",
   and its HOME to ENV_LOG, so a test sees the home the exec'd process received. argv of exactly ["app-server"] starts the fake
   app-server; ["--version"] prints the version; anything else exits 0. */
int main(int argc, char **argv) {
    FILE *f = fopen(ARGV_LOG, "a");
    if (f == NULL) return 1;
    for (int i = 0; i < argc; i++) fprintf(f, "%s\n", argv[i]);
    fprintf(f, "%s\n", "--end--");
    fclose(f);
    FILE *e = fopen(ENV_LOG, "a");
    if (e == NULL) return 1;
    const char *home = getenv("HOME");
    fprintf(e, "HOME=%s\n", home ? home : "<unset>");
    fclose(e);
    if (argc == 2 && strcmp(argv[1], "app-server") == 0) {
        execl(PYTHON_BIN, "python3", FAKE_PY, "normal", FAKE_STATE, (char *)NULL);
        return 127;
    }
    if (argc == 2 && strcmp(argv[1], "--version") == 0) {
        puts("codex-cli 9.9.9-test");
    }
    return 0;
}
"""


def installed_scratch(root):
    """A scratch copy of the installed entry points and seat modules under root/account, in the fixed layout the launcher derives
    its home from. Every file is copied unmodified: the bytes tested are the bytes that will be installed."""
    account = os.path.realpath(os.path.join(root, "account"))
    bin_dir = os.path.join(account, ".local", "bin")
    os.makedirs(bin_dir)
    for name in ENTRIES:
        dst = os.path.join(bin_dir, name)
        shutil.copyfile(BIN / ("executable_" + name), dst)
        os.chmod(dst, 0o755)
    seats = os.path.join(account, ".local", "share", "agent-harness", "seats")
    shutil.copytree(SEATS, seats, ignore=shutil.ignore_patterns("__pycache__"))
    return account


def scratch_seats(account):
    return os.path.join(account, ".local", "share", "agent-harness", "seats")


class InstalledLayoutTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="codex-seat-entry-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = installed_scratch(self.root)
        self.env = {"HOME": self.home, "PATH": "/usr/bin:/bin"}

    def run_entry(self, name, *args):
        return subprocess.run([os.path.join(self.home, ".local", "bin", name), *args], env=self.env, capture_output=True,
                              text=True, timeout=60)

    def assertOneRefusal(self, done, prefix="codex-seat-launch"):
        self.assertEqual(done.returncode, 78, done.stderr)
        self.assertEqual(done.stdout, "")
        lines = done.stderr.strip().splitlines()
        self.assertEqual(len(lines), 1, done.stderr)
        self.assertTrue(lines[0].startswith(prefix + ": refused: "), lines[0])

    def test_the_wrappers_are_thin_and_name_one_literal_seat(self):
        for seat in ("lead", "builder"):
            text = (BIN / ("executable_codex-seat-launch-" + seat)).read_text(encoding="utf-8")
            execs = [line for line in text.splitlines() if line.startswith("exec ")]
            self.assertEqual(len(execs), 1, seat)
            self.assertEqual(execs[0].count("--seat"), 1, seat)
            self.assertEqual(execs[0], 'exec /usr/bin/python3 -I -B "$(dirname "$0")/codex-seat-launch" --seat %s "$@"' % seat)

    def test_the_trust_entry_refuses_no_arguments_with_the_usage_line(self):
        done = self.run_entry("codex-seat-trust")
        self.assertOneRefusal(done, prefix="codex-seat-trust")
        self.assertIn("usage is --pin", done.stderr)

    def test_the_trust_entry_refuses_an_unknown_flag(self):
        self.assertOneRefusal(self.run_entry("codex-seat-trust", "--everything"), prefix="codex-seat-trust")

    def test_the_scratch_install_is_the_reviewed_files_byte_for_byte(self):
        """What the tests run is what is installed: every seat module and entry point is an unmodified copy of its reviewed source."""
        for name in sorted(os.listdir(SEATS)):
            if (SEATS / name).is_file() and name.endswith(".py"):
                with self.subTest(module=name):
                    self.assertEqual(sio.sha256_file(os.path.join(scratch_seats(self.home), name)), sio.sha256_file(str(SEATS / name)))
        for name in ENTRIES:
            with self.subTest(entry=name):
                installed = os.path.join(self.home, ".local", "bin", name)
                self.assertEqual(sio.sha256_file(installed), sio.sha256_file(str(BIN / ("executable_" + name))))


class AccountEndToEndTests(Scratch):
    """Both seats provisioned in a scratch installed layout, then the real wrappers run through the real launcher and trust entry
    points. No test here skips: gcc is required, and its absence is a failure."""

    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="codex-seat-account-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.assertIsNotNone(shutil.which("gcc"), "the end-to-end wrapper proof needs gcc to build its stand-in")
        self.account = installed_scratch(self.root)
        seats = os.path.join(self.account, ".local", "share", "agent-harness", "seats")
        self.p = sio.paths_for(self.account, seats)
        self.state_root = os.path.join(self.root, "fake")
        self.argv_log = os.path.join(self.root, "argv.log")
        self.env_log = os.path.join(self.root, "env.log")
        self.set_policy()
        self.provision()

    def entry(self, name):
        return os.path.join(self.account, ".local", "bin", name)

    def run_entry(self, name, args, env=None):
        """Run an installed entry point. The launcher's account home is the scratch account: it is derived from the scratch install."""
        return subprocess.run([self.entry(name), *args], env=env or {"PATH": "/usr/bin:/bin", "HOME": self.account},
                              capture_output=True, text=True, timeout=180)

    def build_stand_in(self):
        src = os.path.join(self.root, "stand_in.c")
        out = os.path.join(self.root, "codex-stand-in")
        write(src, C_SOURCE)
        flags = ['-DPYTHON_BIN="%s"' % sys.executable, '-DFAKE_PY="%s"' % sio_tests.FAKE, '-DFAKE_STATE="%s"' % self.state_root,
                 '-DARGV_LOG="%s"' % self.argv_log, '-DENV_LOG="%s"' % self.env_log]
        done = subprocess.run(["gcc", "-O0", "-Wall", "-o", out, src] + flags, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        os.chmod(out, 0o755)
        return out

    def provision(self):
        stand_in = self.build_stand_in()
        digest = sio.sha256_file(stand_in)
        self.review([(digest, STAND_IN_VERSION)])
        for seat in core.SEATS:
            self.make_seat(seat)
        done = self.run_entry("codex-seat-trust", ["--pin", "--binary", stand_in, "--all"])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.pinned = os.path.realpath(stand_in)  # the binary the trust state records: no copy is made
        self.assertTrue(os.path.isfile(self.pinned))

    def run_wrapper(self, seat, args):
        env = {"PATH": "/usr/bin:/bin", "HOME": self.account, "T3_SEAT": seat, "COORDINATOR_SEAT": seat,
               "CODEX_HOME": self.seat_home(seat)}
        return self.run_entry("codex-seat-launch-" + seat, args, env=env)

    def argv_records(self):
        if not os.path.exists(self.argv_log):
            return []
        with open(self.argv_log, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        records, current = [], []
        for line in lines:
            if line == SEP:
                records.append(current)
                current = []
            else:
                current.append(line)
        return records

    def clear_argv(self):
        if os.path.exists(self.argv_log):
            os.remove(self.argv_log)

    def hooks_list_count(self, seat):
        path = os.path.join(self.state_root, seat, "requests.jsonl")
        if not os.path.exists(path):
            return 0
        with open(path, encoding="utf-8") as fh:
            return sum(1 for line in fh if line.strip() and json.loads(line).get("method") == "hooks/list")

    def test_both_roles_pass_the_app_server_argv_to_the_pinned_executable_unchanged(self):
        for seat in core.SEATS:
            with self.subTest(seat=seat):
                self.clear_argv()
                before = self.hooks_list_count(seat)
                done = self.run_wrapper(seat, ["app-server", "-c", "thread_unload_delay_secs=0"])
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("codex-seat-launch: allowed;", done.stderr)
                records = self.argv_records()
                self.assertEqual(records[-1], [self.pinned, "app-server", "-c", "thread_unload_delay_secs=0"])
                self.assertEqual(records[:-1], [[self.pinned, "app-server"]], "only the checks' own app-server start comes before")
                self.assertGreater(self.hooks_list_count(seat), before, "the hooks check did not run for this launch")

    def test_both_roles_pass_the_version_argv_and_print_the_pinned_version(self):
        for seat in core.SEATS:
            with self.subTest(seat=seat):
                self.clear_argv()
                done = self.run_wrapper(seat, ["--version"])
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(done.stdout.strip(), STAND_IN_VERSION)
                self.assertEqual(self.argv_records()[-1], [self.pinned, "--version"])

    def test_both_roles_check_only_runs_every_check_and_execs_nothing(self):
        for seat in core.SEATS:
            with self.subTest(seat=seat):
                self.clear_argv()
                done = self.run_wrapper(seat, ["--check"])
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("codex-seat-launch: ok: %s" % seat, done.stdout)
                self.assertEqual(self.argv_records(), [[self.pinned, "app-server"]])

    def test_both_roles_refuse_an_attempted_seat_override_without_any_exec(self):
        for seat in core.SEATS:
            with self.subTest(seat=seat):
                self.clear_argv()
                done = self.run_wrapper(seat, ["--seat", "builder" if seat == "lead" else "lead"])
                self.assertEqual(done.returncode, 78, done.stderr)
                self.assertEqual(len(done.stderr.strip().splitlines()), 1, done.stderr)
                self.assertIn("launch arguments are not on the seat route", done.stderr)
                self.assertEqual(self.argv_records(), [], "a refused launch starts no pinned process")

    def test_both_roles_refuse_every_refused_argument_form_before_any_exec(self):
        for seat in core.SEATS:
            for args in REFUSED_ARGUMENTS:
                with self.subTest(seat=seat, args=args):
                    self.clear_argv()
                    done = self.run_wrapper(seat, list(args))
                    self.assertEqual(done.returncode, 78, done.stderr)
                    self.assertEqual(done.stdout, "")
                    lines = done.stderr.strip().splitlines()
                    self.assertEqual(len(lines), 1, done.stderr)
                    self.assertTrue(lines[0].startswith("codex-seat-launch: refused: identity: launch arguments are not on the seat route"),
                                    lines[0])
                    self.assertEqual(self.argv_records(), [], "a refused launch starts no pinned process, not even the checks' app-server")

    def test_both_roles_pass_the_ordinary_app_server_and_version_forms_unchanged(self):
        for seat in core.SEATS:
            for args in ALLOWED_ARGUMENTS:
                with self.subTest(seat=seat, args=args):
                    self.clear_argv()
                    done = self.run_wrapper(seat, list(args))
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertEqual(self.argv_records()[-1], [self.pinned, *args])

    def test_a_wrapper_with_no_verified_pin_refuses_and_never_runs_a_codex_on_the_path(self):
        """Fail closed, no fallback: with the trust state gone there is no verified pin, so each wrapper refuses. A `codex` placed first on
        PATH is never run. (Guard test: it passes on the shipped code, which has no fallback.)"""
        for seat in core.SEATS:
            with self.subTest(seat=seat):
                fake_bin = os.path.join(self.root, "path-bin")
                os.makedirs(fake_bin, exist_ok=True)
                marker = os.path.join(self.root, "plain-codex-ran")
                write(os.path.join(fake_bin, "codex"), "#!/bin/sh\necho ran > %s\n" % marker, 0o755)
                if os.path.exists(self.p["trust"]):
                    os.remove(self.p["trust"])
                env = {"PATH": fake_bin + ":/usr/bin:/bin", "HOME": self.account, "T3_SEAT": seat, "COORDINATOR_SEAT": seat,
                       "CODEX_HOME": self.seat_home(seat)}
                self.clear_argv()
                done = self.run_entry("codex-seat-launch-" + seat, ["app-server", "-c", "thread_unload_delay_secs=0"], env=env)
                self.assertEqual(done.returncode, 78, done.stderr)
                self.assertEqual(len(done.stderr.strip().splitlines()), 1, done.stderr)
                self.assertFalse(os.path.exists(marker), "a codex found on PATH was run")
                self.assertEqual(self.argv_records(), [], "no pinned process started")

    def exec_homes(self):
        """The HOME each stand-in process received, in call order. The launch check's own app-server start is among them."""
        if not os.path.exists(self.env_log):
            return []
        with open(self.env_log, encoding="utf-8") as fh:
            return [line.split("=", 1)[1] for line in fh.read().splitlines()]

    def test_the_exec_sees_the_checked_home_when_the_wrapper_has_another_home(self):
        """The checks run with HOME set to the checked account home, and the inherited hooks read $HOME. The final exec must give the
        pinned process that same home. A wrapper whose own HOME is elsewhere still launches, and every process it starts sees the
        checked home."""
        for seat in core.SEATS:
            with self.subTest(seat=seat):
                if os.path.exists(self.env_log):
                    os.remove(self.env_log)
                env = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent-other-home", "T3_SEAT": seat, "COORDINATOR_SEAT": seat,
                       "CODEX_HOME": self.seat_home(seat)}
                done = self.run_entry("codex-seat-launch-" + seat, ["--version"], env=env)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertTrue(self.exec_homes(), "no pinned process ran")
                self.assertEqual(set(self.exec_homes()), {self.account}, self.exec_homes())


class InstallRootTests(unittest.TestCase):
    """The account home comes from the launcher's own installed path, the fixed layout .local/share/agent-harness/seats, and from
    nothing a caller or the environment sets."""

    def test_the_home_is_the_folder_four_levels_above_the_fixed_layout(self):
        self.assertEqual(sio.install_root("/x/y/.local/share/agent-harness/seats"), "/x/y")

    def test_a_module_outside_the_fixed_layout_has_no_account_home(self):
        """This source tree is not an installed layout, so the launcher's home cannot be derived from it: default_paths refuses."""
        with self.assertRaises(sio.BadLayout):
            sio.default_paths()

    def test_a_folder_that_only_looks_like_the_layout_is_refused(self):
        for seats in ("/x/share/agent-harness/seats", "/x/.local/share/agent-harness/seats-copy", "/x/.local/agent-harness/seats"):
            with self.subTest(seats=seats):
                with self.assertRaises(sio.BadLayout):
                    sio.install_root(seats)

    def run_copy_outside_the_layout(self):
        """Run the lead wrapper from a copy outside the fixed layout, with a scratch home. Returns (completed process, scratch home)."""
        root = os.path.realpath(tempfile.mkdtemp(prefix="codex-seat-layout-"))
        self.addCleanup(shutil.rmtree, root, True)
        bin_dir = os.path.join(root, "x", "bin")
        os.makedirs(bin_dir)
        for name in ENTRIES:
            dst = os.path.join(bin_dir, name)
            shutil.copyfile(BIN / ("executable_" + name), dst)
            os.chmod(dst, 0o755)
        shutil.copytree(SEATS, os.path.join(root, "x", "share", "agent-harness", "seats"), ignore=shutil.ignore_patterns("__pycache__"))
        env = {"PATH": "/usr/bin:/bin", "HOME": root, "T3_SEAT": "lead", "COORDINATOR_SEAT": "lead",
               "CODEX_HOME": os.path.join(root, ".t3", "codex-seats", "lead")}
        done = subprocess.run([os.path.join(bin_dir, "codex-seat-launch-lead"), "--check"], env=env, capture_output=True, text=True, timeout=60)
        return done, root

    def test_a_copy_outside_the_fixed_layout_refuses_with_exit_78_and_one_line(self):
        """An installed-looking copy outside the fixed layout has no account home. It refuses with exit 78 and one stderr line."""
        done, _ = self.run_copy_outside_the_layout()
        self.assertEqual(done.returncode, 78, done.stderr)
        self.assertEqual(done.stdout, "")
        lines = done.stderr.strip().splitlines()
        self.assertEqual(len(lines), 1, done.stderr)
        self.assertIn("not installed in the fixed layout", lines[0])

    def test_a_copy_outside_the_fixed_layout_creates_no_state_in_its_home(self):
        """Checked on its own, so it fails alone if the refused copy writes any home-relative state."""
        _, root = self.run_copy_outside_the_layout()
        for rel in (".local", ".t3"):
            self.assertFalse(os.path.exists(os.path.join(root, rel)), "%s was created by a refused copy" % rel)


class ArgumentRuleTests(unittest.TestCase):
    """The pure rule the launch gate applies to every argument, before the recorded binary is touched."""

    def test_every_refused_form_is_refused(self):
        for args in REFUSED_ARGUMENTS:
            with self.subTest(args=args):
                self.assertTrue(core.argument_refused(list(args)), args)

    def test_the_ordinary_forms_are_not_refused(self):
        for args in ALLOWED_ARGUMENTS:
            with self.subTest(args=args):
                self.assertFalse(core.argument_refused(list(args)), args)

    def test_no_argument_is_refused_because_it_starts_the_interactive_tui(self):
        self.assertTrue(core.argument_refused([]))

    def test_t3_forms_plus_any_extra_token_are_refused(self):
        for args in (["--version", "x"], ["app-server", "--help", "x"], ["app-server", "-c", "thread_unload_delay_secs=0", "x"]):
            with self.subTest(args=args):
                self.assertTrue(core.argument_refused(args), args)



if __name__ == "__main__":
    unittest.main()
