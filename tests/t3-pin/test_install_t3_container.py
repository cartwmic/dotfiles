"""install_t3.sh --container: which T3 version a starting container machine gets (docs/container-mode.md, "T3 version").

The real script runs in a private HOME against a stand-in for https://t3.codes/install.sh (T3_INSTALL_URL). The stand-in keeps the three habits of the real one that
matter here: it trusts a version folder that is marked complete, it replaces only a `t3` command in its own quoted form, and it writes nothing when a download fails.
real_installer.py beside this file does the same once with the real installer and a real release.
The Linux desktop (the script without --container) is covered here for its one rule and by tests/t3-service from the outside.

    python3 -m unittest discover -s tests/t3-pin -v
"""
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/user_scripts/executable_install_t3.sh"
NOTED, STABLE = "0.1.18-nightly.20261221.6587", "0.2.0"
INSTALLER = '''#!/bin/sh
set -eu
v=${T3CODE_VERSION:-%s}
echo "$v $(uname -m)" >> "$CALLS"
versions=${T3CODE_HOME:-$HOME/.t3}/runtime/versions; dir=$versions/$v; bin=$HOME/.local/bin/t3
if ! { [ -x "$dir/t3" ] && [ "$(cat "$dir/.install-complete" 2>/dev/null)" = "$v" ]; }; then
  [ -z "${NO_DOWNLOAD:-}" ] || { echo "t3 install: could not download" >&2; exit 1; }
  rm -rf "$dir"; mkdir -p "$dir"
  printf '#!/bin/sh\\necho "t3 v%%s"\\n' "${SERVES:-$v}" > "$dir/t3"; chmod 755 "$dir/t3"; echo "$v" > "$dir/.install-complete"
fi
if [ -e "$bin" ]; then
  case "$(sed -n 2p "$bin")" in "exec '$versions/"*"/t3' \\"\\$@\\"") ;; *) echo "t3 install: another t3 is already at $bin" >&2; exit 1 ;; esac
fi
mkdir -p "$HOME/.local/bin"
printf "#!/bin/sh\\nexec '%%s/t3' \\"\\$@\\"\\n" "$dir" > "$bin"; chmod 755 "$bin"
''' % STABLE


def write_exec(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class Machine(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.reset()
        write_exec(self.root / "installer.sh", INSTALLER)
        write_exec(self.root / "bin/uname", '#!/bin/sh\n[ "$*" = -m ] && [ -n "${CPU:-}" ] && echo "$CPU" || exec /usr/bin/uname "$@"\n')
        (self.root / "bin/jq").symlink_to(shutil.which("jq"))   # a mise folder holds it on some test machines

    def reset(self):
        self.home, self.calls = self.root / "home", self.root / "calls"
        shutil.rmtree(self.home, ignore_errors=True)
        self.command, self.versions = self.home / ".local/bin/t3", self.home / ".t3/runtime/versions"
        self.home.mkdir()
        self.calls.write_text("")

    def note(self, version=NOTED, text=None):
        path = self.home / ".t3/runtime/service-state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"protocol": 4, "activeVersion": version}) if text is None else text)

    def chats(self, name="statev2.sqlite"):
        path = self.home / ".t3/userdata" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("the chats")

    def folder(self, version, t3):
        write_exec(self.versions / version / "t3", t3)
        (self.versions / version / ".install-complete").write_text(version + "\n")

    def good_folder(self, version):
        self.folder(version, f'#!/bin/sh\necho "t3 v{version}"\n')

    def unquoted(self, version):
        write_exec(self.command, f'#!/bin/sh\nexec {self.versions / version / "t3"} "$@"\n')   # as the homelab's start script writes it

    def quoted(self, version):
        write_exec(self.command, f"#!/bin/sh\nexec '{self.versions / version / 't3'}' \"$@\"\n")   # as T3 and its installer write it

    def run_script(self, *args, **extra):
        env = {"PATH": f"{self.root / 'bin'}:/usr/bin:/bin", "HOME": str(self.home), "TMPDIR": str(self.root), "CALLS": str(self.calls),
               "T3_INSTALL_URL": f"file://{self.root / 'installer.sh'}", **extra}
        return subprocess.run(["/bin/sh", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=600)

    def start(self, **extra):
        return self.run_script("--container", **extra)

    def installed(self):
        return [line.split()[0] for line in self.calls.read_text().splitlines()]

    def version(self):
        return subprocess.run([str(self.command), "--version"], capture_output=True, text=True).stdout.strip()

    def assert_runs(self, done, version):
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual((self.installed(), self.version()), ([version], f"t3 v{version}"))

    def assert_stopped(self, done, *words):
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        for word in words:
            self.assertIn(word, done.stdout + done.stderr)


class Container(Machine):
    def assert_nothing_to_do(self):
        before = self.command.read_text()
        done = self.start(T3_INSTALL_URL="file:///nonexistent")
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))
        self.assertEqual((self.installed(), self.command.read_text()), ([], before))

    def test_a_complete_noted_version_that_the_command_runs_is_left_alone(self):
        for write in (self.unquoted, self.quoted):
            with self.subTest(write=write.__name__):
                self.reset()
                self.note()
                self.chats()
                self.good_folder(NOTED)
                write(NOTED)
                self.assert_nothing_to_do()

    def test_a_command_that_runs_an_older_version_is_pointed_at_the_noted_one_without_a_download(self):
        for write in (self.unquoted, self.quoted):
            with self.subTest(write=write.__name__):
                self.reset()
                self.note()
                self.chats()
                self.good_folder(NOTED)
                self.good_folder("0.1.9")
                write("0.1.9")
                self.assert_runs(self.start(NO_DOWNLOAD="1"), NOTED)

    def test_the_note_wins_over_a_command_that_still_runs_an_older_version(self):
        for state in ("missing", "without its mark", "marked for another version", "cut short"):
            for write in (self.unquoted, self.quoted):
                with self.subTest(folder=state, write=write.__name__):
                    self.reset()
                    self.note()
                    self.chats()
                    self.good_folder("0.1.9")
                    write("0.1.9")
                    if state != "missing":
                        self.good_folder(NOTED)
                    mark = self.versions / NOTED / ".install-complete"
                    if state == "without its mark":
                        mark.unlink()
                    elif state == "marked for another version":
                        mark.write_text("0.1.9\n")
                    elif state == "cut short":
                        (self.versions / NOTED / "t3").write_text("")
                    self.assert_runs(self.start(), NOTED)
                    self.assertEqual(mark.read_text(), NOTED + "\n")

    def test_without_a_note_the_command_names_the_version(self):
        for write in (self.unquoted, self.quoted):
            for state, t3 in (("good", None), *self.DAMAGE.items()):
                with self.subTest(write=write.__name__, folder=state):
                    self.reset()
                    self.chats()
                    write(NOTED)
                    if t3 is None:
                        self.good_folder(NOTED)
                        self.assert_nothing_to_do()
                        continue
                    self.folder(NOTED, t3)
                    # A download that fails must not lose the only place that names the version.
                    self.assert_stopped(self.start(NO_DOWNLOAD="1"), "could not download")
                    self.calls.write_text("")
                    self.assert_runs(self.start(), NOTED)

    def test_without_any_version_a_t3_that_answers_is_left_alone(self):
        self.chats()
        write_exec(self.command, '#!/bin/sh\necho "t3 v0.1.9"\n')
        self.assert_nothing_to_do()
        write_exec(self.command, "")   # sh runs an empty file without an error, but it is no T3
        self.assert_stopped(self.start(), "there are chats")

    def test_a_cleared_volume_gets_exactly_the_noted_version_on_both_processor_types(self):
        for cpu in ("x86_64", "aarch64"):
            with self.subTest(cpu=cpu):
                self.reset()
                self.note()
                self.chats()
                self.assert_runs(self.start(CPU=cpu), NOTED)
                self.assertEqual(self.calls.read_text(), f"{NOTED} {cpu}\n")
                self.assertEqual((self.home / ".t3/userdata/statev2.sqlite").read_text(), "the chats")

    def test_chats_without_a_version_stop_the_start_and_nothing_is_installed(self):
        for database in ("statev2.sqlite", "state.sqlite"):
            with self.subTest(database=database):
                self.reset()
                self.chats(database)
                self.assert_stopped(self.start(), "there are chats", "service-state.json", "activeVersion")
                self.assertEqual((self.installed(), self.command.exists()), ([], False))

    def test_a_note_without_an_exact_version_counts_as_no_version(self):
        texts = ["", "not json", "[]", "{}"] + [json.dumps({"activeVersion": v}) for v in (
            None, 18, ["0.1.18"], "", "latest", "0.1", "v0.1.18", "01.1.18", "0.1.18 ", "0.1.18\n0.1.19", "0.1.18-", "0.1.18/../../x", "../0.1.18", "0.1.18;id", "$(id)")]
        texts.append('{"activeVersion": "0.1.18"} and more')
        for text in texts:
            with self.subTest(text=text):
                self.reset()
                self.note(text=text)
                self.chats()
                self.assert_stopped(self.start(), "names a T3 version")
                self.assertEqual(self.installed(), [])

    def test_every_form_of_an_exact_version_is_taken(self):
        for version in ("0.1.18", NOTED, "1.20.300-preview.20261221.1"):
            with self.subTest(version=version):
                self.reset()
                self.note(version)
                self.chats()
                self.assert_runs(self.start(), version)

    def test_an_empty_machine_gets_the_newest_stable(self):
        self.assert_runs(self.start(), STABLE)

    def test_t3code_home_is_where_the_note_and_the_chats_are_read(self):
        elsewhere = self.root / "elsewhere"
        shutil.rmtree(elsewhere, ignore_errors=True)
        self.note()
        self.chats()
        shutil.move(self.home / ".t3", elsewhere)
        self.assert_runs(self.start(T3CODE_HOME=str(elsewhere)), NOTED)
        self.assertTrue((elsewhere / "runtime/versions" / NOTED / "t3").exists())

    # An unclean stop can leave `.install-complete` on a folder that was cut short. The `t3` command is then the unquoted one from the last start.
    DAMAGE = {"cut short": '#!/bin/sh\necho "t3 v', "empty": "", "crashes": "#!/bin/sh\nexit 139\n",
              "without its libraries": f'#!/bin/sh\n[ "$1" = --version ] && echo "t3 v{NOTED}"\n'}

    def test_a_damaged_folder_is_downloaded_again_and_the_unquoted_command_replaced(self):
        for what, t3 in self.DAMAGE.items():
            with self.subTest(what):
                self.reset()
                self.note()
                self.chats()
                self.folder(NOTED, t3)
                self.unquoted(NOTED)
                self.assert_runs(self.start(), NOTED)
                self.assertIn(f"exec '{self.versions / NOTED / 't3'}'", self.command.read_text())

    def test_an_unquoted_command_whose_version_is_gone_is_replaced(self):
        self.note()
        self.chats()
        self.unquoted("0.1.9")
        self.assert_runs(self.start(), NOTED)

    def test_a_good_folder_is_used_without_a_download(self):
        self.note()
        self.chats()
        self.good_folder(NOTED)
        self.assert_runs(self.start(NO_DOWNLOAD="1"), NOTED)

    def test_somebody_elses_command_is_left_alone_and_the_start_stops(self):
        for text in ("#!/bin/sh\nexit 1\n", '#!/bin/sh\nexec /opt/other/t3 "$@"\n', f'#!/bin/sh\nexec {self.versions}/../0.1.9/t3 "$@"\n'):
            with self.subTest(text=text):
                self.reset()
                self.note()
                self.chats()
                write_exec(self.command, text)
                self.assert_stopped(self.start(), "another t3 is already at")
                self.assertEqual(self.command.read_text(), text)

    def test_a_failed_download_stops_the_start_and_the_next_one_tries_the_same_version(self):
        self.note()
        self.chats()
        self.folder(NOTED, "")
        self.unquoted(NOTED)
        self.assert_stopped(self.start(T3_INSTALL_URL="file:///nonexistent"), "could not download the installer")
        self.assertEqual(self.installed(), [])
        self.assert_stopped(self.start(NO_DOWNLOAD="1"), "could not download", "T3 install failed")
        self.assertEqual(self.installed(), [NOTED])
        self.calls.write_text("")
        self.assert_runs(self.start(), NOTED)

    def test_another_version_than_the_noted_one_is_not_accepted(self):
        self.note()
        self.chats()
        self.assert_stopped(self.start(SERVES=STABLE), f"does not answer with version {NOTED}")


class Desktop(Machine):
    def test_a_t3_on_the_path_is_left_alone_even_when_it_does_not_run(self):
        self.note()
        self.chats()
        write_exec(self.command, "#!/bin/sh\nexit 1\n")
        done = self.run_script(T3_INSTALL_URL="file:///nonexistent")
        self.assertEqual((done.returncode, done.stdout, done.stderr, self.installed()), (0, "", "", []))

    def test_without_t3_it_gets_the_newest_stable_whatever_the_note_says(self):
        self.note()
        self.chats()
        self.assert_runs(self.run_script(), STABLE)


if __name__ == "__main__":
    unittest.main()
