"""The password manager step (.install-password-manager.sh) as chezmoi runs it: from the source checkout, with the system's package tools, the downloads,
unzip and the signature tools faked. Nothing is installed; the script's own work (what it asks of each tool, what it puts in ~/.local/bin, what it says and
logs) is what is checked.

    python3 -m unittest discover -s tests/op-install -v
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
SCRIPT = ROOT / ".install-password-manager.sh"
PRIMARY = "3FEF9748469ADBE15DA7CA80AC2D62742012EA22"
REAL_TOOLS = ("sh", "dirname", "mktemp", "rm", "mkdir", "install", "awk", "date", "cat", "ln", "tr", "env", "grep", "head", "cp", "cut")

UTILS = "is_wsl() { [ -n \"${FAKE_WSL:-}\" ]; }\nis_ubuntu() { [ -n \"${FAKE_UBUNTU:-}\" ]; }\n"
UNAME = '#!/bin/sh\ncase "$1" in -s) echo "$FAKE_SYSTEM";; -m) echo "$FAKE_MACHINE";; -o) echo "${FAKE_OS:-GNU/Linux}";; esac\n'
CURL = """#!/bin/sh
echo "curl $*" >> "$FAKE_CALLS"
[ -z "${FAKE_CURL_FAIL:-}" ] || { echo "curl: (22) The requested URL returned error: 404" >&2; exit 22; }
out=
while [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift;; http*) url=$1;; esac; shift; done
case "$url" in *.zip) src=zip;; *.asc) src=key;; *) src=other;; esac
if [ -n "$out" ]; then cp "$FAKE_DOWNLOADS/$src" "$out"; else cat "$FAKE_DOWNLOADS/$src"; fi
"""
UNZIP = """#!/bin/sh
echo "unzip $*" >> "$FAKE_CALLS"
dest=; names=
while [ $# -gt 0 ]; do case "$1" in -d) dest=$2; shift;; -*) ;; *) names="$names $1";; esac; shift; done
for name in $(echo $names | cut -d' ' -f2-); do [ -f "$FAKE_ZIP_CONTENTS/$name" ] || { echo "caution: filename not matched:  $name" >&2; exit 11; }; cp "$FAKE_ZIP_CONTENTS/$name" "$dest/$name"; done
"""
GPG = '#!/bin/sh\necho "gpg $*" >> "$FAKE_CALLS"\ncat\n'
GPGV = """#!/bin/sh
echo "gpgv $*" >> "$FAKE_CALLS"
case "${FAKE_GPGV:-good}" in
  good) echo "[GNUPG:] VALIDSIG 0000 2026-11-04 1795000000 0 4 0 22 10 00 %s";;
  other) echo "[GNUPG:] VALIDSIG 0000 2026-11-04 1795000000 0 4 0 22 10 00 1111111111111111111111111111111111111111";;
  *) echo "[GNUPG:] BADSIG AC2D62742012EA22 1Password"; exit 1;;
esac
""" % PRIMARY
LOGGING = '#!/bin/sh\necho "{name} $*" >> "$FAKE_CALLS"\ncat >/dev/null 2>&1 </dev/null; exit 0\n'


class InstallPasswordManager(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        source = self.home / ".local/share/chezmoi"
        source.mkdir(parents=True)
        shutil.copy(SCRIPT, source / ".install-password-manager.sh")
        (source / "utils.sh").write_text(UTILS)
        self.script = source / ".install-password-manager.sh"
        self.bin, real = self.tmp / "bin", self.tmp / "real"
        self.bin.mkdir()
        real.mkdir()
        for name in REAL_TOOLS:
            (real / name).symlink_to(shutil.which(name))
        for name, text in (("uname", UNAME), ("curl", CURL), ("unzip", UNZIP), ("gpg", GPG), ("gpgv", GPGV)):
            self.fake(name, text)
        for name in ("brew", "sudo", "dpkg"):
            self.fake(name, LOGGING.format(name=name))
        self.downloads, self.contents = self.tmp / "downloads", self.tmp / "contents"
        self.downloads.mkdir()
        self.contents.mkdir()
        for name in ("zip", "key", "other"):
            (self.downloads / name).write_text("a %s file\n" % name)
        (self.contents / "op").write_text("the op build\n")
        (self.contents / "op.sig").write_text("its signature\n")
        self.calls = self.tmp / "calls.log"
        self.env = {"HOME": str(self.home), "PATH": "%s:%s" % (self.bin, real), "FAKE_CALLS": str(self.calls), "FAKE_DOWNLOADS": str(self.downloads),
                    "FAKE_ZIP_CONTENTS": str(self.contents), "XDG_STATE_HOME": str(self.home / ".local/state"), "FAKE_SYSTEM": "Linux", "FAKE_MACHINE": "aarch64"}

    def fake(self, name, text):
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def run_script(self, **env):
        return subprocess.run(["sh", str(self.script)], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=dict(self.env, **env), timeout=60)

    def called(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def logged(self):
        path = self.home / ".local/state/install-password-manager/log.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def installed(self):
        return self.home / ".local/bin/op"

    def test_it_installs_the_publisher_build_for_the_processor_on_a_linux_without_a_package(self):
        for machine, build in (("x86_64", "amd64"), ("aarch64", "arm64")):
            with self.subTest(machine):
                r = self.run_script(FAKE_MACHINE=machine)
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
                self.assertTrue([c for c in self.called() if c.startswith("curl") and "/op_linux_%s_v" % build in c])
                self.assertEqual(self.installed().read_text(), "the op build\n")
                self.assertTrue(self.installed().stat().st_mode & stat.S_IXUSR)
                self.assertEqual([(line["outcome"], line["reason"]) for line in self.logged()][-1], ("installed", "publisher-build"))
                self.installed().unlink()

    def test_it_installs_nothing_when_the_signature_check_fails(self):
        cases = (("the check tool refuses the file", True, {"FAKE_GPGV": "bad"}, "signature"),
                 ("signed by another key", True, {"FAKE_GPGV": "other"}, "signature"),
                 ("no signature file in the download", False, {}, "download"))
        for name, signed, env, reason in cases:
            with self.subTest(name):
                (self.contents / "op.sig").write_text("its signature\n") if signed else (self.contents / "op.sig").unlink(missing_ok=True)
                r = self.run_script(**env)
                self.assertEqual((r.returncode, self.installed().exists(), self.logged()[-1]["reason"]), (1, False, reason))

    def test_it_says_one_plain_line_and_stops_when_it_cannot_install(self):
        (self.bin / "unzip").unlink()
        (self.bin / "brew").unlink()
        cases = (("a system it does not know", {"FAKE_SYSTEM": "FreeBSD"}, "unsupported-system"),
                 ("a processor with no build", {"FAKE_MACHINE": "riscv64"}, "unsupported-processor"),
                 ("a missing tool", {}, "missing-tool"),
                 ("macOS with no brew", {"FAKE_SYSTEM": "Darwin"}, "missing-tool"))
        for name, env, reason in cases:
            with self.subTest(name):
                r = self.run_script(**env)
                self.assertEqual((r.returncode, r.stdout, len(r.stderr.splitlines())), (1, "", 1), r.stderr)
                self.assertIn(env.get("FAKE_SYSTEM", "Linux"), r.stderr)
                self.assertNotIn("not found", r.stderr)
                self.assertEqual((self.installed().exists(), self.logged()[-1]["reason"]), (False, reason))
        self.fake("unzip", UNZIP)
        r = self.run_script(FAKE_CURL_FAIL="1")
        self.assertEqual((r.returncode, len(r.stderr.splitlines()), self.logged()[-1]["reason"]), (1, 1, "download"))

    def test_it_does_nothing_when_a_real_op_is_present_and_installs_when_only_the_shim_is(self):
        (self.home / ".local/bin").mkdir(parents=True)
        self.fake("op", "#!/bin/sh\n")
        for where in ("on the path", "only in ~/.local/bin"):
            with self.subTest(where):
                if where != "on the path":
                    (self.bin / "op").rename(self.home / ".local/bin/op")
                r = self.run_script()
                self.assertEqual((r.returncode, r.stdout, r.stderr, self.called(), self.logged()), (0, "", "", [], []))
        (self.home / ".local/bin/op").unlink()
        self.fake("op", "#!/bin/sh\n# op for agent shells, Pi and the owner's terminals.\n")
        with self.subTest("only the shim on the path"):
            r = self.run_script()
            self.assertEqual((r.returncode, self.installed().read_text()), (0, "the op build\n"))

    def test_the_packaged_systems_still_install_with_brew_and_apt(self):
        r = self.run_script(FAKE_SYSTEM="Darwin", FAKE_MACHINE="arm64")
        self.assertEqual((r.returncode, [c for c in self.called() if c.startswith("brew")]), (0, ["brew install 1password-cli"]))
        self.calls.unlink()
        r = self.run_script(FAKE_UBUNTU="1", FAKE_MACHINE="x86_64")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("sudo apt install 1password-cli", self.called())

    def test_wsl_and_termux_keep_their_branches(self):
        r = self.run_script(FAKE_WSL="1")
        self.assertEqual((r.returncode, len((r.stdout + r.stderr).splitlines()), self.installed().exists(), self.called()), (1, 1, False, []))
        self.fake("op.exe", "#!/bin/sh\n")
        r = self.run_script(FAKE_WSL="1")
        self.assertEqual((r.returncode, self.installed().resolve(), self.called()), (0, (self.bin / "op.exe").resolve(), []))
        self.installed().unlink()
        r = self.run_script(TERMUX_VERSION="0.118")
        self.assertEqual((r.returncode, r.stdout, r.stderr, self.installed().exists(), self.called()), (0, "", "", False, []))


if __name__ == "__main__":
    unittest.main()
