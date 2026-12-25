"""Offline, zero-mock tests for Blood toolchain setup, builds, profile gating, and CI path filtering."""
from __future__ import annotations

import hashlib
import http.server
import importlib.util
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import source_tree  # noqa: E402
from work_data import WORK_DATA  # noqa: E402

PINS = ROOT / "scripts/ci-tool-pins.txt"
BUILD_SCRIPT = ROOT / "scripts/blood-build.sh"
CHECK_SCRIPT = ROOT / "scripts/blood-check.sh"
INSTALL_SCRIPT = ROOT / "scripts/ci-install-tool.sh"
CHANGED_SCRIPT = ROOT / "scripts/blood-changed.py"

_spec = importlib.util.spec_from_file_location("blood_changed", CHANGED_SCRIPT)
BLOOD_CHANGED = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(BLOOD_CHANGED)


def host_platform() -> str:
    os_name = {"Linux": "linux", "Darwin": "darwin"}[platform.system()]
    cpu = {"x86_64": "amd64", "AMD64": "amd64", "arm64": "arm64", "aarch64": "aarch64"}[platform.machine()]
    return f"{os_name}-{cpu}"


def exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


class PinAndChangedTests(unittest.TestCase):
    def test_blood_pins_cover_all_three_personal_architectures_at_one_version(self):
        rows = [
            line.split()
            for line in PINS.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ]
        blood = {row[2]: row for row in rows if row[0] == "blood"}
        self.assertEqual(set(blood), {"linux-amd64", "linux-arm64", "darwin-arm64"})
        versions = {row[1] for row in blood.values()}
        self.assertEqual(versions, {"v0.0.22"})
        for plat, row in blood.items():
            with self.subTest(plat=plat):
                self.assertEqual(len(row), 7)
                self.assertEqual(row[3], "anomalyco/blood")
                self.assertRegex(row[5], r"^[0-9a-f]{64}$")
                self.assertEqual(row[6], "+blood")

    def test_blood_changed_skips_unrelated_changes_and_triggers_on_blood_changes(self):
        self.assertFalse(BLOOD_CHANGED.paths_touch_blood(["README.md", "dot_local/bin/executable_open-items"]))
        self.assertFalse(
            BLOOD_CHANGED.paths_touch_blood(
                ["scripts/ci-tool-pins.txt"],
                "+chezmoi v2.72.0 linux-amd64 ...\n-chezmoi v2.71.1 linux-amd64 ...\n",
            )
        )
        for path in (
            "blood/lead-next/main.blood",
            "tests/blood/smoke/smoke.blood",
            "scripts/blood-build.sh",
            "scripts/blood-check.sh",
            "scripts/blood-changed.py",
            "scripts/ci-install-tool.sh",
            "run_onchange_after_68_blood.sh.tmpl",
            "dot_config/mise/conf.d/blood-bin.toml",
        ):
            with self.subTest(path=path):
                self.assertTrue(BLOOD_CHANGED.paths_touch_blood([path]))
        self.assertTrue(
            BLOOD_CHANGED.paths_touch_blood(
                ["scripts/ci-tool-pins.txt"],
                "+blood   v0.0.23 linux-amd64 anomalyco/blood ...\n",
            )
        )


@unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
class ProfileGateTests(unittest.TestCase):
    def managed(self, profile: str, data: dict) -> set[str]:
        cm = source_tree.ScratchChezmoi(profile)
        out = cm.run(
            "managed",
            "--override-data",
            json.dumps(data),
            "--path-style=relative",
            text=True,
            check=True,
        ).stdout
        return set(out.splitlines())

    def test_only_personal_non_container_manages_blood_files_and_blood_source_is_never_deployed(self):
        for os_name in ("linux", "darwin"):
            m = self.managed("personal", {"chezmoi": {"os": os_name}})
            self.assertIn(".config/mise/conf.d/blood-bin.toml", m)
            self.assertIn("68_blood.sh", m)
            self.assertFalse(any(p == "blood" or p.startswith("blood/") for p in m))

        for label, profile, data in (
            ("work", "axon-work-computer", {**WORK_DATA, "chezmoi": {"os": "darwin"}}),
            ("termux", "termux", {"chezmoi": {"os": "linux"}}),
            ("container", "personal", {"chezmoi": {"os": "linux"}, "container": {"enabled": True}}),
        ):
            with self.subTest(label=label):
                m = self.managed(profile, data)
                self.assertNotIn(".config/mise/conf.d/blood-bin.toml", m)
                self.assertNotIn("68_blood.sh", m)
                self.assertFalse(any(p == "blood" or p.startswith("blood/") for p in m))

    def test_work_profile_shell_templates_have_no_blood_path(self):
        cm = source_tree.ScratchChezmoi("axon-work-computer")
        override = ("--override-data", json.dumps({**WORK_DATA, "chezmoi": {"os": "darwin"}}))
        for target in (".zshenv", ".zprofile", ".zshrc"):
            rendered = cm.run("cat", *override, cm.home / target, text=True, check=True).stdout
            self.assertNotIn(".local/share/blood/bin", rendered, target)

    def test_personal_68_blood_template_renders_valid_script(self):
        cm = source_tree.ScratchChezmoi("personal")
        rendered = cm.run(
            "execute-template",
            "--override-data",
            json.dumps({"profile": "personal", "chezmoi": {"os": "linux"}}),
            stdin=None,
            input=(ROOT / "run_onchange_after_68_blood.sh.tmpl").read_text(encoding="utf-8"),
            text=True,
            check=True,
        ).stdout
        self.assertIn("ci-install-tool.sh", rendered)
        self.assertIn("blood-build.sh", rendered)
        self.assertIn("blood-0.0.22-linux-x86_64.tar.gz", rendered)
        # Every blood pin line must stay commented and the rendered script must parse as valid POSIX sh.
        for line in rendered.splitlines():
            if "blood-0.0.22-" in line:
                self.assertTrue(line.startswith("# "), line)
        syn = subprocess.run(["sh", "-n"], input=rendered, text=True, capture_output=True, timeout=30)
        self.assertEqual(syn.returncode, 0, syn.stderr)


class BloodBuildAndRevertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="blood-test-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.src = self.tmp / "repo"
        (self.src / "blood/demo").mkdir(parents=True)
        (self.src / "blood/demo/package.blood").write_text('Package { name: "demo" entry: "demo.main" }\n', encoding="utf-8")
        (self.src / "blood/demo/demo.blood").write_text('pub fn main() {}\n', encoding="utf-8")
        self.fake_bin = self.tmp / "fake-bin"
        self.fake_blood = exe(
            self.fake_bin / "blood",
            """
if [ "$1" = "--version" ]; then echo "blood 0.0.22 (test)"; exit 0; fi
if [ "$1" = "--db" ]; then db="$2"; shift 2; fi
[ -n "${db:-}" ] || { echo "missing --db" >&2; exit 2; }
case "$1" in
  check) echo "ok: check"; exit 0 ;;
  test) echo "ok: test"; exit 0 ;;
  build)
    shift
    out=""
    while [ $# -gt 0 ]; do
      case "$1" in
        -o) out="$2"; shift 2 ;;
        *) shift ;;
      esac
    done
    [ -n "$out" ] || exit 2
    printf '#!/bin/sh\\necho built-demo\\n' > "$out"
    chmod 755 "$out"
    exit 0
    ;;
esac
exit 2
""",
        )
        self.fake_clang = exe(
            self.fake_bin / "clang",
            'echo "clang version 18.1.3 (test)"',
        )

    def env(self, *, cc: Path | str | None = None, path_prefix: str = "") -> dict[str, str]:
        e = {
            "HOME": str(self.home),
            "XDG_CACHE_HOME": str(self.tmp / "cache"),
            "XDG_STATE_HOME": str(self.tmp / "state"),
            "TMPDIR": str(self.tmp),
            "PATH": (f"{path_prefix}:" if path_prefix else "") + "/usr/bin:/bin",
            "BLOOD_BIN": str(self.fake_blood),
        }
        if cc is not None:
            e["BLOOD_CC"] = str(cc)
        return e

    def test_build_installs_cleanly_keeps_source_untouched_and_reverts_on_removal_without_clobbering_foreign(self):
        before = sorted(p.relative_to(self.src).as_posix() for p in self.src.rglob("*"))
        r = subprocess.run(["sh", str(BUILD_SCRIPT), str(self.src)], env=self.env(cc=self.fake_clang), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        after = sorted(p.relative_to(self.src).as_posix() for p in self.src.rglob("*"))
        self.assertEqual(before, after, "blood-build.sh must never write into the source checkout")

        installed = self.home / ".local/share/blood/bin/demo"
        self.assertTrue(installed.is_file())
        self.assertEqual(subprocess.run([str(installed)], capture_output=True, text=True, check=True).stdout, "built-demo\n")

        # JSONL log written with structured fields.
        log = self.tmp / "state/blood/install.jsonl"
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["outcome"], "ok")
        self.assertEqual(rows[-1]["built"], ["demo"])

        # Removing package from blood/ removes the installed binary on next run.
        shutil.rmtree(self.src / "blood/demo")
        r2 = subprocess.run(["sh", str(BUILD_SCRIPT), str(self.src)], env=self.env(cc=self.fake_clang), capture_output=True, text=True, timeout=60)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertFalse(installed.exists())
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["removed"], ["demo"])

        # Re-add and build, then replace binary by hand: revert must NOT delete the hand-placed file.
        (self.src / "blood/demo").mkdir(parents=True)
        (self.src / "blood/demo/package.blood").write_text('Package { name: "demo" entry: "demo.main" }\n', encoding="utf-8")
        self.assertEqual(subprocess.run(["sh", str(BUILD_SCRIPT), str(self.src)], env=self.env(cc=self.fake_clang), capture_output=True, text=True, timeout=60).returncode, 0)
        installed.write_text("#!/bin/sh\necho hand-placed\n", encoding="utf-8")
        shutil.rmtree(self.src / "blood/demo")
        r3 = subprocess.run(["sh", str(BUILD_SCRIPT), str(self.src)], env=self.env(cc=self.fake_clang), capture_output=True, text=True, timeout=60)
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertTrue(installed.exists(), "must not delete a hand-placed binary whose sha256 differs")
        self.assertIn("leaving", r3.stderr)

    def test_missing_or_old_clang_warns_and_exits_0_by_default_but_fails_with_require_clang(self):
        old_clang = exe(self.tmp / "old-clang", 'echo "clang version 15.0.7 (old)"')
        for label, cc in (("missing", self.tmp / "no-such-clang"), ("old", old_clang)):
            with self.subTest(label=label):
                r_soft = subprocess.run(["sh", str(BUILD_SCRIPT), str(self.src)], env=self.env(cc=cc), capture_output=True, text=True, timeout=60)
                self.assertEqual(r_soft.returncode, 0, r_soft.stderr)
                self.assertIn("WARN:", r_soft.stderr)
                row = json.loads((self.tmp / "state/blood/install.jsonl").read_text(encoding="utf-8").splitlines()[-1])
                self.assertEqual(row["outcome"], "skipped-no-clang")

                r_hard = subprocess.run(["sh", str(BUILD_SCRIPT), "--require-clang", str(self.src)], env=self.env(cc=cc), capture_output=True, text=True, timeout=60)
                self.assertEqual(r_hard.returncode, 1)
                self.assertIn("ERROR:", r_hard.stderr)

    def test_blood_check_script_verifies_smoke_package_and_vm_only_mode(self):
        # Scripted blood binary that prints blood-smoke ok when the smoke binary runs.
        smoke_blood = exe(
            self.tmp / "smoke-blood",
            """
if [ "$1" = "--version" ]; then echo "blood 0.0.22 (test)"; exit 0; fi
if [ "$1" = "--db" ]; then shift 2; fi
case "$1" in
  check) exit 0 ;;
  test) exit 0 ;;
  build)
    shift; out=""
    while [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift 2 ;; *) shift ;; esac; done
    printf '#!/bin/sh\\necho "blood-smoke ok"\\n' > "$out"
    chmod 755 "$out"
    exit 0 ;;
esac
exit 2
""",
        )
        env = self.env(cc=self.fake_clang)
        env["BLOOD_BIN"] = str(smoke_blood)
        r = subprocess.run(["sh", str(CHECK_SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("smoke binary verified: blood-smoke ok", r.stdout)

        # --vm-only passes even without clang.
        env_no_cc = self.env(cc=self.tmp / "no-clang")
        env_no_cc["BLOOD_BIN"] = str(smoke_blood)
        r_vm = subprocess.run(["sh", str(CHECK_SCRIPT), "--vm-only"], env=env_no_cc, capture_output=True, text=True, timeout=60)
        self.assertEqual(r_vm.returncode, 0, r_vm.stderr)


if __name__ == "__main__":
    unittest.main()
