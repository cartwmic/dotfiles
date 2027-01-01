"""Offline, zero-mock tests for Blood toolchain setup, builds, profile gating, work byte parity, and CI filtering."""
from __future__ import annotations

import datetime
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import source_tree  # noqa: E402
from work_data import WORK_DATA  # noqa: E402

PINS = ROOT / "scripts/ci-tool-pins.txt"
BLOOD_SCRIPT = ROOT / "scripts/blood.py"
CHANGED_SCRIPT = ROOT / "scripts/blood-changed.py"

_spec = importlib.util.spec_from_file_location("blood_changed", CHANGED_SCRIPT)
BLOOD_CHANGED = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(BLOOD_CHANGED)


def exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def tree_hashes(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


class NightlyTimerTests(unittest.TestCase):
    slots = [f"{minute // 60:02}:{minute % 60:02}" for minute in range(315, 436, 15)]

    @unittest.skipUnless(shutil.which("systemd-analyze"), "needs the systemd calendar parser")
    def test_pacific_timer_and_service_cover_the_whole_window(self):
        units = ROOT / "dot_config/systemd/user"
        service = (units / "nightly-full-check.service.tmpl").read_text()
        self.assertIn("Environment=TZ=America/Los_Angeles", service.splitlines())
        timer = (units / "nightly-full-check.timer").read_text()
        for day in ("2027-01-03", "2027-07-04"):
            starts = []
            for rule in re.findall(r"^OnCalendar=(.*)$", timer, re.M):
                output = subprocess.check_output(
                    ["systemd-analyze", "calendar", "--base-time=" + day + " 00:00", "--iterations=10", rule],
                    env=dict(os.environ, TZ="America/Los_Angeles", LC_ALL="C"), text=True)
                starts.extend(re.findall(r"(?:Next elapse|Iter(?:ation|\.) #\d+): \w+ " + day + r" (\d+:\d+:\d+)", output))
            self.assertCountEqual(starts, [slot + ":00" for slot in self.slots])
        minutes = int(re.search(r"^TimeoutStartSec=(\d+)min$", service, re.M)[1])
        self.assertGreaterEqual(minutes, 140)

    @unittest.skipUnless(sys.platform == "linux", "desktop timer uses GNU date")
    def test_nightly_disables_the_timer_and_skips_the_worker_without_an_early_catch(self):
        compiler = os.environ.get("BLOOD_BIN") or shutil.which("blood")
        if not compiler or not (os.environ.get("BLOOD_CC") or shutil.which("clang")):
            self.skipTest("needs the desktop Blood toolchain")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "nightly"
            subprocess.run([compiler, "--db", root / "db", "build", "--release", "-o", binary],
                           cwd=ROOT / "scripts/nightly-full-check", check=True, timeout=180)
            repo = root / "repo"
            def git(*args):
                subprocess.run(["git", "-C", repo, *args], check=True)
            repo.mkdir()
            git("init", "-q", "-b", "main")
            git("-c", "user.email=t@t", "-c", "user.name=test", "commit", "-qm", "base", "--allow-empty")
            git("remote", "add", "origin", "https://github.com/cartwmic/dotfiles.git")
            git("update-ref", "refs/remotes/origin/main", "HEAD")
            exe(root / "date", """case "$1" in
"+%F %H:%M") echo "$TODAY $SLOT";;
"+%H:%M") if test -f "$HOME/finished"; then echo 07:30; else echo "$SLOT"; fi;;
*) exec /usr/bin/date "$@";;
esac""")
            exe(root / "kgate", '''echo "$TODAY $SLOT" >>"$HOME/calls"
echo "$TODAY $4" >>"$HOME/deadlines"
if [ "$OUTCOME" = stop ]; then kill -TERM "$SCHEDULER"; exit 143; fi
if [ "$OUTCOME" = long ]; then touch "$HOME/finished"; exit 1; fi
if [ "$OUTCOME" = busy ]; then echo backup >&2; exit 75; fi
exit "$OUTCOME"''')
            exe(root / "plane-item", 'echo reported >>"$HOME/calls"')
            sender = root / ".local/share/agent-harness/workflow_clients/notice_delivery.py"
            sender.parent.mkdir(parents=True)
            shutil.copyfile(ROOT / "dot_local/share/agent-harness/workflow_clients/notice_delivery.py", sender)
            queue = root / ".local/state/agent-ops"
            queue.mkdir(parents=True)
            (queue / "notice-minutes").write_text("20")
            def notices():
                return [item["replace_key"] for item in json.loads((queue / "waiting-coordinator.json").read_text())]
            manager = shutil.which("systemctl")
            exe(root / "systemctl", """echo "$@" >>"$HOME/calls"
test "$*" = "--user disable --now nightly-full-check.timer" || exit 2
if test -n "$MANAGER"; then
    exec "$MANAGER" --root "$HOME" disable "$4"
fi""")
            def run(day, slot="05:30", outcome="busy", expected=0):
                env = dict(os.environ, HOME=tmp, XDG_STATE_HOME=str(queue.parent), TZ="America/Los_Angeles", PATH=tmp + ":" + os.environ["PATH"], TODAY=day,
                           SLOT=slot, OUTCOME=outcome, MANAGER=manager or "")
                result = subprocess.run([binary], cwd=repo, env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, expected, result.stderr)
                return result.stderr
            for slot in ("00:15", "02:25", "03:00", "05:00", "07:30"):
                run("2027-01-03", slot)
            self.assertFalse((root / "calls").exists())
            for day, outcome in (("2027-01-03", "0"), ("2027-01-04", "1")):
                self.assertIn("not run: backup", run(day, "05:15"))
                log = run(day, "05:30", outcome, expected=int(outcome))
                status = "pass" if outcome == "0" else "reported-failure"
                self.assertIn(f"nightly date={day} slot=05:30 outcome={status}", log)
                for slot in self.slots[2:]:
                    self.assertIn(f"not run: {day} {slot} already completed", run(day, slot, "0"))
            state = root / ".local/state/nightly-full-check"
            self.assertEqual((state / "until").read_text(), "2027-01-17")
            if manager:
                timer = "nightly-full-check.timer"
                units = root / "etc/systemd/system"
                units.mkdir(parents=True)
                shutil.copyfile(ROOT / "dot_config/systemd/user" / timer, units / timer)
                subprocess.run([manager, "--root", tmp, "enable", timer], check=True)
                enabled = units / "timers.target.wants" / timer
                self.assertTrue(enabled.is_symlink())
            (state / "confirmed").write_text("early catch: AGENT-N")
            run("2027-01-17")
            self.assertEqual((root / "calls").read_text().splitlines(),
                             ["2027-01-03 05:15", "2027-01-03 05:30",
                              "2027-01-04 05:15", "2027-01-04 05:30", "reported", "--user disable --now nightly-full-check.timer"])
            with self.subTest(check="timer disabled at expiry"):
                if not manager:
                    self.skipTest("systemctl required to verify removal of the timer startup link")
                self.assertFalse(enabled.is_symlink())
            (state / "confirmed").write_text("early catch: AGENT-123")
            run("2027-01-17")
            self.assertEqual((root / "calls").read_text().splitlines()[-1], "2027-01-17 05:30")
            for idx, code in enumerate(("124", "143")):
                day = f"2027-01-{18 + idx}"
                run(day, outcome=code, expected=1)
                self.assertEqual((root / "calls").read_text().splitlines()[-2:], [f"{day} 05:30", "reported"])
            env = dict(os.environ, HOME=tmp, XDG_STATE_HOME=str(queue.parent), TZ="America/Los_Angeles", PATH=tmp + ":" + os.environ["PATH"], TODAY="2027-01-20", SLOT="05:15", OUTCOME="stop")
            stopped = subprocess.run(["sh", "-c", 'export SCHEDULER=$$; exec "$1"', "test", binary],
                                     cwd=repo, env=env, capture_output=True, timeout=60)
            self.assertEqual(stopped.returncode, -15, stopped.stderr)
            self.assertEqual((root / "calls").read_text().splitlines()[-1], "2027-01-20 05:15")
            for slot in self.slots[:-1]:
                self.assertIn("not run: backup", run("2027-07-04", slot))
            self.assertEqual(notices(), ["nightly-2027-01-17", "nightly-2027-01-20"])
            self.assertIn("notice=accepted key=nightly-2027-07-04", run("2027-07-04", self.slots[-1]))
            run("2027-07-04", self.slots[-1])
            run("2027-07-05", self.slots[-2])
            self.assertNotIn("nightly-2027-07-05", notices())
            run("2027-07-06", self.slots[0], "0")
            self.assertEqual(notices().count("nightly-2027-07-05"), 1)
            offline = sender.rename(root / "offline")
            run("2027-07-07", self.slots[-1], expected=1)
            offline.rename(sender)
            run("2027-07-08", self.slots[0], "0")
            (state / "pending-2027-07-08").write_text("05:15")
            run("2027-07-09", self.slots[0])
            run("2027-07-09", "07:16")
            self.assertEqual(notices(), ["nightly-2027-01-17", "nightly-2027-01-20", "nightly-2027-07-04", "nightly-2027-07-05",
                                         "nightly-2027-07-07", "nightly-2027-07-09"])
            receipts = [json.loads(line) for line in (queue / "workflows.jsonl").read_text().splitlines()]
            self.assertEqual(len(receipts), len(notices()))
            for record in (root / "deadlines").read_text().splitlines():
                day, epoch = record.split()
                hour = 14 if day.startswith("2027-07-") else 15
                expected = datetime.datetime.fromisoformat(f"{day}T{hour}:30:00+00:00")
                self.assertEqual(int(epoch), int(expected.timestamp()))
            log = run("2027-01-21", "05:15", "long", expected=1)
            for slot in self.slots[1:]:
                self.assertIn(f"not run: {slot} occupied by the 05:15 check", log)
            self.assertNotIn("not run: 05:15", log)


class PinAndChangedTests(unittest.TestCase):
    def test_compiler_rejects_old_home_and_explicit_versions(self):
        from blood_toolchain import BLOOD_CLI
        pin = BLOOD_CLI.read_pin(PINS, "blood", BLOOD_CLI.host_platform())
        if not pin:
            self.skipTest("no compiler pin for this platform")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            old = exe(home / ".local/bin/blood", "echo 'blood 0.0.22 (old)'")
            clang = exe(home / "clang", "echo 'clang version 16.0.0'")
            env = dict(os.environ, HOME=tmp, PATH=str(old.parent), BLOOD_BIN="", BLOOD_CC=str(clang))

            def select():
                return subprocess.run(
                    [sys.executable, "-B", "-c", "from blood_toolchain import compiler; print(compiler())"],
                    cwd=ROOT / "tests/blood", env=env, text=True, capture_output=True, timeout=30)

            result = select()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "None")
            current = exe(home / "bin/blood", f"echo 'blood {pin[0].removeprefix('v')} (current)'")
            env["PATH"] = str(current.parent)
            self.assertEqual(select().stdout.strip(), str(current))
            env["BLOOD_BIN"] = str(old)
            result = select()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("BLOOD_BIN requires", result.stderr)

    def test_no_compiler_and_newer_source_reports_each_review_gaps_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for directory in ("scripts", "tests/blood", "tests/support"):
                (root / directory).mkdir(parents=True)
            for name in ("scripts/ci-tool-pins.txt", "scripts/blood.py", "tests/support/t3_store.py",
                         "tests/blood/blood_toolchain.py", "tests/blood/test_review_gaps.py"):
                shutil.copyfile(ROOT / name, root / name)
            shutil.copytree(ROOT / "blood", root / "blood", ignore=shutil.ignore_patterns(".blood"))
            with (root / "blood/review-gaps/main.blood").open("a") as source:
                source.write("\n// changed since release\n")
            result = subprocess.run(
                [sys.executable, "-B", ROOT / "scripts/ci-par.py", "tests/blood"],
                cwd=root, env=dict(os.environ, BLOOD_BIN="", BLOOD_CC=str(root / "no-clang"),
                                   CI_NIGHTLY_EVENTS=str(root / "events"), CI_PAR_JOBS="1"),
                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(result.stdout.count("skipped 'not run here, no compiler"), 3, result.stdout)
            self.assertIn("tests/blood: 3 ran, 3 skipped", result.stdout)

    def test_workspace_covers_every_package_checked_by_ci(self):
        root = ROOT / "blood"
        manifest = (root / "workspace.blood").read_text()
        members, _ = json.JSONDecoder().raw_decode(manifest.split("members:", 1)[1].lstrip())
        self.assertCountEqual(members, [p.parent.name for p in root.glob("*/package.blood")])

    def test_reviewed_downloads_are_the_tag_build(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        import blood_release as release
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "checkout"
            root.mkdir()
            def git(*args):
                return subprocess.check_output(["git", "-C", root, *args], text=True).strip()
            def commit():
                git("add", ".")
                git("-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm", "sample")
                return git("rev-parse", "HEAD")
            git("init", "-q")
            pins = root / "scripts/ci-tool-pins.txt"
            stamps = root / "dot_local/share/blood/expected.txt"
            for path in (pins, stamps):
                path.parent.mkdir(parents=True)
            pins.write_text("other unchanged\n")
            stamps.write_text("old demo\n")
            build = commit()
            stamp = "a" * 64
            name = f"demo-{stamp[:12]}-linux-amd64.tar.gz"
            file = Path(tmp) / name
            file.write_bytes(b"download")
            digest = hashlib.sha256(file.read_bytes()).hexdigest()
            row = f"demo blood-bins-{build[:12]} linux-amd64 cartwmic/dotfiles {name} {digest} demo\n"
            pins.write_text("other unchanged\n" + row)
            stamps.write_text(f"{stamp} demo\n{stamp} other\n")
            head = commit()
            def verify():
                return release.verify_downloads(root, build, head, {"demo": stamp, "other": stamp},
                                                [("demo", "linux-amd64", file), ("other", "linux-amd64", root / "unused")])
            self.assertEqual(verify(), [("demo", "linux-amd64", file)])
            file.write_bytes(b"changed")
            with self.assertRaises(SystemExit):
                verify()
            for path, bad in [(pins, "other changed\n" + row), (stamps, "wrong demo\n"),
                              (root / "program", "another change")]:
                good = path.read_bytes() if path.exists() else None
                path.write_text(bad)
                head = commit()
                file.write_bytes(b"download")
                with self.assertRaises(SystemExit):
                    verify()
                if good is not None:
                    path.write_bytes(good)

    def test_shipping_download_names_match_the_unmodified_installer(self):
        spec = importlib.util.spec_from_file_location("installer", BLOOD_SCRIPT)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        stamps = installer.expected_source_hashes(ROOT)
        self.assertIn("lead-next", stamps)
        for name, stamp in stamps.items():
            for platform in ("linux-amd64", "linux-arm64", "darwin-arm64"):
                with self.subTest(name=name, platform=platform):
                    row = installer.read_pin(PINS, name, platform)
                    self.assertIsNotNone(row)
                    self.assertEqual(row[2], f"{name}-{stamp[:12]}-{platform}.tar.gz")

    @staticmethod
    def release_image(machine, code):
        import struct
        image = bytearray(512)
        if machine is None:
            struct.pack_into("<8I", image, 0, 0xFEEDFACF, 0x0100000C, 0, 2, 1, 152, 0, 0)
            struct.pack_into("<II56xI", image, 32, 0x19, 152, 1)
            struct.pack_into("<16s16s8xQI12xI", image, 104, b"__text", b"__TEXT",
                             len(code), 512, 0x80000000)
        else:
            struct.pack_into("<7s9xHH20xQ10xHHH", image, 0, b"\x7fELF\x02\x01\x01",
                             3, machine, 64, 64, 3, 1)
            struct.pack_into("<IIQQQQ", image, 128, 0, 3, 0, 0, 256, 7)
            struct.pack_into("<IIQQQQ", image, 192, 1, 1, 6, 0, 512, len(code))
            image[256:263] = b"\0.text\0"
        return bytes(image) + code

    def test_release_preserves_data_and_embedded_addresses(self):
        import runpy
        release_text = runpy.run_path(str(ROOT / "scripts/blood_release.py"))["release_text"]

        noise = b"\x01x@2.ab3c\x01"
        address = b"person@domain.test"
        code = noise + b"\x01" + address + b"\x01a@b.co\x01literal\x00"
        for machine in (62, 183, None):
            with self.subTest(machine=machine):
                raw = self.release_image(machine, code) + b"\x01" + address + b"\x01"
                text = release_text(raw)
                self.assertNotIn(noise[1:-1], text)
                self.assertEqual(text.count(address), 2)
                self.assertIn(b"a@b.co", text)
                self.assertIn(b"literal", text)
                with self.assertRaises(ValueError):
                    release_text(raw[:512])
        self.assertEqual(release_text(address), address)

    def test_prepare_checks_the_committed_inputs_before_tagging(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repo = home / "checkout"
            repo.mkdir()
            (home / ".gitconfig").write_text("[user]\nname = Redtoken Bluetoken\nemail = test@example.invalid\n")
            terms = home / ".config/public-text-check/terms"
            terms.parent.mkdir(parents=True)
            terms.write_text("syntheticterm\n")
            classes = home / "classes.json"
            classes.write_text(json.dumps({"classes": [{"name": "address", "pattern": r"\w+@\w+\.test"}]}))
            exe(home / "gh", "echo false")
            (home / "public-text-check").symlink_to(ROOT / "dot_local/bin/executable_public-text-check")
            env = dict(HOME=tmp, PATH=tmp + os.pathsep + os.environ["PATH"],
                       PUBLIC_TEXT_CLASSES_FILE=str(classes), PUBLIC_TEXT_SKIP="ignored", GIT_CONFIG_NOSYSTEM="1")

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo, env=env, text=True).strip()

            git("init", "-q")
            for path in ("scripts/blood_release.py", "scripts/blood.py"):
                (repo / path).parent.mkdir(exist_ok=True)
                shutil.copy(ROOT / path, repo / path)
            import runpy
            helpers = runpy.run_path(str(BLOOD_SCRIPT))["report_helpers"](repo)
            for path in [*helpers.values(), repo / "scripts/ci-install-tool.sh",
                         repo / ".github/workflows/blood-release.yml", repo / "scripts/ci-tool-pins.txt"]:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("blood fixture\n")
            source = repo / "blood/demo/shim.c"
            source.parent.mkdir(parents=True)
            for value in ("person@domain.test", "syntheticterm", "clean"):
                source.write_text(value)
                git("add", ".")
                git("commit", "-qm", "fixture")
                source.write_text("clean working copy")
                result = subprocess.run([sys.executable, "-IB", "scripts/blood_release.py", "prepare"],
                                        cwd=repo, env=env, capture_output=True, text=True)
                log = home / ".local/state/blood/release.jsonl"
                record = json.loads(log.read_text().splitlines()[-1])
                self.assertEqual(record["commit"], git("rev-parse", "HEAD"))
                self.assertGreaterEqual(record["duration_ms"], 0)
                self.assertNotIn(value, log.read_text())
                if value == "clean":
                    self.assertEqual(record["outcome"], "ok")
                    self.assertEqual(git("cat-file", "-t", git("tag")), "commit")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(git("tag"), "blood-bins-" + git("rev-parse", "HEAD")[:12])
                else:
                    self.assertEqual(record["outcome"], "failed")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("body:", result.stderr)
                    self.assertNotIn(value, result.stderr)
                    self.assertEqual(git("tag"), "")

    def test_publication_checks_every_file_without_disclosing_local_terms(self):
        import tarfile

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".gitconfig").write_text("[user]\nname = Redtoken Bluetoken\n")
            terms = home / ".config/public-text-check/terms"
            terms.parent.mkdir(parents=True)
            terms.write_text("greentoken\nsynthetic\n")
            classes = home / "classes.json"
            classes.write_text(json.dumps({"classes": [
                {"name": "home path", "pattern": r"/home/\w+"},
                {"name": "email address or secret reference",
                 "pattern": r"\bop://[A-Za-z0-9_-]+/\S|\b[\w.+-]+@[\w-]+\.[\w.-]+\b"},
                {"name": "custom", "pattern": "marked@literal"},
            ]}))
            exe(home / "gh", "echo false")
            (home / "public-text-check").symlink_to(ROOT / "dot_local/bin/executable_public-text-check")
            env = dict(HOME=tmp, PATH=tmp + os.pathsep + os.environ["PATH"],
                       PUBLIC_TEXT_CLASSES_FILE=str(classes), PUBLIC_TEXT_SKIP="ignored")
            archive = home / "release.tar.gz"
            program = home / "program"
            for word, expected in [
                ("redtokens", 0), ("REDtoken", 1), ("bluetoken", 1), ("greentoken", 1),
                ("synthetic", 1), ("/home/" + "fixture", 1), ("op:" + "//vault/item", 1),
                ("marked@literal", 1), ("a@b.co", 1),
            ]:
                with self.subTest(word=word):
                    with tarfile.open(archive, "w:gz") as bundle:
                        program.write_bytes(b"clean")
                        bundle.add(program, arcname="first")
                        code = b"\x01" + word.encode() + b"!\x01x@2.ab3c\x01"
                        program.write_bytes(word.encode() if word == "synthetic" else self.release_image(None, code))
                        bundle.add(program, arcname="second")
                    result = subprocess.run(
                        [sys.executable, "-I", "-c",
                         "import runpy,sys,pathlib; runpy.run_path(sys.argv[1])['check_release_text']"
                         "([pathlib.Path(sys.argv[2])])", ROOT / "scripts/blood_release.py", archive],
                        env=env, text=True, capture_output=True)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    self.assertIn("second", result.stdout)
                    if expected:
                        self.assertIn("body:", result.stderr)
                        self.assertNotIn(word.lower(), (result.stderr + result.stdout).lower())
            self.assertEqual(terms.read_text(), "greentoken\nsynthetic\n")

    def test_blood_pins_cover_all_three_personal_architectures_at_one_version(self):
        rows = [
            line.split()
            for line in PINS.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ]
        blood = {row[2]: row for row in rows if row[0] == "blood"}
        self.assertEqual(set(blood), {"linux-amd64", "linux-arm64", "darwin-arm64"})
        self.assertEqual({row[1] for row in blood.values()}, {"v0.0.26"})
        for plat, row in blood.items():
            with self.subTest(plat=plat):
                self.assertEqual(len(row), 7)
                self.assertEqual(row[3], "anomalyco/blood")
                self.assertRegex(row[5], r"^[0-9a-f]{64}$")
                self.assertEqual(row[6], "+blood")

    def test_blood_changed_skips_unrelated_changes_and_catches_renames_out_of_blood_trees(self):
        self.assertFalse(BLOOD_CHANGED.paths_touch_blood(["README.md", "dot_local/bin/executable_open-items"]))
        self.assertFalse(
            BLOOD_CHANGED.paths_touch_blood(
                ["scripts/ci-tool-pins.txt"],
                "+chezmoi v2.72.0 linux-amd64 ...\n-chezmoi v2.71.1 linux-amd64 ...\n",
            )
        )
        for path in (
            "dot_local/bin/executable_shx-waiting",
            "dot_local/share/shx/core/waiting.mjs",
            "tests/shx/test_waiting.py",
            "blood/lead-next/main.blood",
            "dot_local/share/steward-checks/job-dispatch.ts",
            "dot_local/share/steward-checks/job-records.ts",
            "dot_local/share/agent-harness/hooks/t3_text_gate.py",
            "tests/blood/smoke/smoke.blood",
            "scripts/mini-worker/job.blood",
            "scripts/blood.py",
            "scripts/blood-changed.py",
            "scripts/ci-install-tool.sh",
            "run_onchange_after_68_blood.sh.tmpl",
            "dot_config/mise/conf.d/blood-bin.toml",
            "dot_local/bin/executable_blood-exec",
            "dot_local/bin/executable_design-matrix",
            "tests/designing-the-smallest-version/test_rust_edges.py",
            "dot_local/share/agent-harness/canonical/skills/deriving-readable-docs/scripts/surfaces.py",
            "dot_local/share/agent-harness/canonical/skills/designing-the-smallest-version/scripts/rust_imports.py",
            "dot_local/share/agent-harness/canonical/skills/designing-the-smallest-version/scripts/test_repo_facts.py",
            "dot_local/share/blood/expected.txt",
            ".github/workflows/blood-release.yml",
            "scripts/blood_release.py",
            "scripts/blood-release/repo-facts",
        ):
            with self.subTest(path=path):
                self.assertTrue(BLOOD_CHANGED.paths_touch_blood([path]))
        for pin_line in (
            "+blood   v0.0.23 linux-amd64 anomalyco/blood ...\n",
            "+design-matrix blood-bins-abc linux-arm64 cartwmic/dotfiles ...\n",
            "+lead-next blood-bins-abc darwin-arm64 cartwmic/dotfiles ...\n",
            "+repo-facts blood-bins-abc linux-arm64 cartwmic/dotfiles ...\n",
        ):
            self.assertTrue(BLOOD_CHANGED.paths_touch_blood(["scripts/ci-tool-pins.txt"], pin_line), pin_line)
        # Real git repo rename out of tests/blood/smoke must still report true (--no-renames).
        with tempfile.TemporaryDirectory(prefix="blood-rename-") as tmp:
            repo = Path(tmp)
            env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
            subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)
            (repo / "tests/blood/smoke").mkdir(parents=True)
            (repo / "tests/blood/smoke/package.blood").write_text('Package { name: "smoke" }\n', encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, env=env, check=True)
            base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
            (repo / "other").mkdir()
            subprocess.run(["git", "mv", "tests/blood/smoke/package.blood", "other/package.blood"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "move"], cwd=repo, env=env, check=True)
            r = subprocess.run([sys.executable, str(CHANGED_SCRIPT), "--repo", str(repo), "--base", base, "--head", "HEAD"], capture_output=True, text=True, check=True)
            self.assertEqual(r.stdout.strip(), "true")
            # Non-ASCII path under blood/ must not be missed when git quotes paths by default.
            base2 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
            (repo / "blood/café").mkdir(parents=True)
            (repo / "blood/café/main.blood").write_text("pub fn main() -> u8 { 0 }\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "non-ascii"], cwd=repo, env=env, check=True)
            r2 = subprocess.run([sys.executable, str(CHANGED_SCRIPT), "--repo", str(repo), "--base", base2, "--head", "HEAD"], capture_output=True, text=True, check=True)
            self.assertEqual(r2.stdout.strip(), "true")


@unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
class ProfileGateAndRenderTests(unittest.TestCase):
    def managed(self, profile: str, data: dict) -> set[str]:
        cm = source_tree.ScratchChezmoi(profile)
        out = cm.run("managed", "--override-data", json.dumps(data), "--path-style=relative", text=True, check=True).stdout
        return set(out.splitlines())

    def render_target(self, profile: str, data: dict, target: str) -> str:
        cm = source_tree.ScratchChezmoi(profile)
        return cm.run("cat", "--override-data", json.dumps(data), cm.home / target, text=True, check=True).stdout

    def test_work_mac_only_gets_report_and_blood_source_is_never_deployed(self):
        for os_name in ("linux", "darwin"):
            m = self.managed("personal", {"chezmoi": {"os": os_name}})
            self.assertIn(".config/mise/conf.d/blood-bin.toml", m)
            self.assertIn("68_blood.sh", m)
            self.assertFalse(any(p == "blood" or p.startswith("blood/") for p in m))

        for label, profile, data in (
            ("work", "axon-work-computer", {**WORK_DATA, "chezmoi": {"os": "darwin"}}),
            ("termux", "termux", {"chezmoi": {"os": "linux"}}),
        ):
            with self.subTest(label=label):
                m = self.managed(profile, data)
                self.assertNotIn(".config/mise/conf.d/blood-bin.toml", m)
                for name in ("design-matrix", "lead-next"):
                    self.assertNotIn(".local/bin/" + name, m)
                if label == "work":
                    for target in ("68_blood.sh", ".local/bin/blood-exec", ".local/bin/repo-facts", ".local/share/blood/expected.txt"):
                        self.assertIn(target, m, target)
                else:
                    self.assertNotIn("68_blood.sh", m)
                self.assertFalse(any(p == "blood" or p.startswith("blood/") for p in m))

        # Personal container pods enable 68_blood.sh, blood-exec, expected.txt, and wrappers,
        # while omitting desktop mise config blood-bin.toml.
        cm = self.managed("personal", {"chezmoi": {"os": "linux"}, "container": {"enabled": True}})
        self.assertNotIn(".config/mise/conf.d/blood-bin.toml", cm)
        self.assertIn("68_blood.sh", cm)
        self.assertIn(".local/bin/blood-exec", cm)
        self.assertIn(".local/share/blood/expected.txt", cm)
        self.assertFalse(any(p == "blood" or p.startswith("blood/") for p in cm))

    def test_work_hook_downloads_only_report_and_comment_selector(self):
        cm = source_tree.ScratchChezmoi("axon-work-computer")
        body = cm.run("execute-template", "--override-data", json.dumps({"chezmoi": {"os": "darwin"}}),
                      stdin=None, input=(ROOT / "run_onchange_after_68_blood.sh.tmpl").read_text(),
                      text=True, check=True).stdout
        self.assertEqual(body.count(".tar.gz"), 2)
        self.assertIn(" shx-waiting ", body)
        self.assertIn(" darwin-arm64 ", body)
        self.assertIn(" repo-facts ", body)
        self.assertNotIn("Clang", body)
        for name in ("repo-facts", "shx-waiting"):
            row = next(line.split() for line in PINS.read_text().splitlines()
                       if line.startswith(name + " ") and " darwin-arm64 " in line)
            bad = cm.root / row[3] / "releases/download" / row[1] / row[4]
            bad.parent.mkdir(parents=True, exist_ok=True)
            bad.write_bytes(b"corrupt")
        state = cm.home / "state"
        env = dict(os.environ, HOME=str(cm.home), XDG_STATE_HOME=str(state), CI_TOOL_BASE_URL=cm.root.as_uri(),
                   CI_TOOL_PINS="/missing")
        if sys.platform != "darwin" or os.uname().machine != "arm64":
            result = subprocess.run(["sh"], input=body, text=True, env=env, capture_output=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("STOP:", result.stderr)
            self.assertIn("unsupported platform", result.stderr)
            summary = json.loads((state / "blood/install.jsonl").read_text().splitlines()[-1])
            self.assertEqual(summary["packages"], {"repo-facts": "prebuilt-unsupported"})
            self.assertFalse((state / "blood/retry").exists())
            return
        subprocess.run(["sh"], input=body, text=True, env=env, check=True)
        rows = [json.loads(line) for line in (state / "blood/install.jsonl").read_text().splitlines()]
        self.assertEqual(rows[-1]["packages"], {"repo-facts": "prebuilt-failed", "shx-waiting": "prebuilt-failed"})
        self.assertTrue((state / "blood/retry").is_file())
        self.assertFalse((cm.home / ".local/share/blood/bin/.native/shx-waiting").exists())
        self.assertFalse((cm.home / ".local/share/blood/bin/.native/repo-facts").exists())
        self.assertFalse((cm.home / ".local/bin/blood").exists())

    def test_path_ordering_on_personal_and_omission_on_work_termux_and_container(self):
        # Personal shells put blood/bin on PATH and keep op-shim and gh-wrapper ahead of it.
        for target in (".zshenv", ".zprofile"):
            rendered = self.render_target("personal", {"chezmoi": {"os": "linux"}}, target)
            self.assertIn(".local/share/blood/bin", rendered, target)
            self.assertLess(rendered.index(".local/share/blood/bin"), rendered.rfind(".local/share/op-shim"), target)
            self.assertLess(rendered.index(".local/share/blood/bin"), rendered.rfind(".local/share/gh-wrapper/bin"), target)
        unit = self.render_target("personal", {"chezmoi": {"os": "linux"}}, ".config/systemd/user/t3code.service.d/10-path.conf")
        self.assertIn("/.local/share/mise/shims:", unit)
        self.assertLess(unit.index(".local/share/blood/bin"), unit.index(".local/bin"))

        # Container omits blood/bin from shell templates; work omits it from all shell files; termux does not manage zsh files.
        for label, profile, data, targets in (
            ("work", "axon-work-computer", {**WORK_DATA, "chezmoi": {"os": "darwin"}}, (".zshenv", ".zprofile", ".zshrc")),
            ("container", "personal", {"chezmoi": {"os": "linux"}, "container": {"enabled": True}}, (".zshenv", ".zprofile")),
            ("termux", "termux", {"chezmoi": {"os": "linux"}}, (".bash_profile",)),
        ):
            for target in targets:
                with self.subTest(label=label, target=target):
                    self.assertNotIn(".local/share/blood/bin", self.render_target(profile, data, target))
        termux_managed = self.managed("termux", {"chezmoi": {"os": "linux"}})
        self.assertNotIn(".zshenv", termux_managed)
        self.assertNotIn(".zprofile", termux_managed)

    def test_work_computer_has_no_blood_references_in_shell_or_mise_renders(self):
        with tempfile.TemporaryDirectory(prefix="blood-work-isolation-") as tmp:
            root_tmp = Path(tmp)
            cfg = root_tmp / "chezmoi.yaml"
            cfg.write_text("{}\n", encoding="utf-8")
            override = json.dumps({**WORK_DATA, "profile": "axon-work-computer", "chezmoi": {"os": "darwin", "homeDir": "/Users/test", "sourceDir": "/source"}})
            env = {**os.environ, "HOME": "/Users/test"}
            for rel in ("dot_zshenv.tmpl", "dot_zprofile.tmpl", "private_dot_zshrc.tmpl", "dot_config/mise/config.toml", "run_onchange_after_10_mise_bootstrap.sh.tmpl"):
                with self.subTest(file=rel):
                    raw = (ROOT / rel).read_text(encoding="utf-8")
                    rendered = raw if not rel.endswith(".tmpl") else subprocess.run(
                        ["chezmoi", "--source", str(ROOT), "--config", str(cfg), "execute-template", "--override-data", override],
                        input=raw, capture_output=True, text=True, env=env, timeout=60, check=True,
                    ).stdout
                    self.assertNotIn("blood", rendered.lower())

    def test_68_blood_template_hashes_deep_files_and_clang_version_and_parses_as_sh(self):
        with tempfile.TemporaryDirectory(prefix="blood-tmpl-") as tmp:
            t = Path(tmp)
            (t / "home").mkdir()
            src = t / "src"
            (src / "scripts").mkdir(parents=True)
            (src / "blood/demo/src/deep").mkdir(parents=True)
            shutil.copy2(PINS, src / "scripts/ci-tool-pins.txt")
            shutil.copy2(BLOOD_SCRIPT, src / "scripts/blood.py")
            shutil.copy2(ROOT / "run_onchange_after_68_blood.sh.tmpl", src / "run_onchange_after_68_blood.sh.tmpl")
            deep = src / "blood/demo/src/deep/token.blood"
            deep.write_text("pub fn v() -> u64 { 1u64 }\n", encoding="utf-8")
            (src / "blood/demo/data.txt").write_text("one\n", encoding="utf-8")
            cfg = t / "chezmoi.yaml"
            cfg.write_text("{}\n", encoding="utf-8")
            tmpl = (src / "run_onchange_after_68_blood.sh.tmpl").read_text(encoding="utf-8")

            chezmoi_bin = shutil.which("chezmoi")

            def render_with_env(path_env: str, blood_cc: str | None = None) -> str:
                env = {**os.environ, "HOME": str(t / "home"), "PATH": path_env}
                if blood_cc is not None:
                    env["BLOOD_CC"] = blood_cc
                else:
                    env.pop("BLOOD_CC", None)
                return subprocess.run(
                    [chezmoi_bin, "--source", str(src), "--config", str(cfg), "execute-template", "--override-data", '{"profile":"personal","chezmoi":{"os":"linux"}}'],
                    input=tmpl, capture_output=True, text=True, timeout=60, check=True, env=env,
                ).stdout

            empty_bin = t / "empty-bin"
            empty_bin.mkdir()
            r1 = render_with_env(str(empty_bin))
            self.assertIn("blood/demo/src/deep/token.blood", r1)
            self.assertIn("blood/demo/data.txt", r1)
            self.assertIn("# Clang: \n", r1)
            for line in r1.splitlines():
                if "blood-0.0.26-" in line:
                    self.assertTrue(line.startswith("# "), line)
            self.assertEqual(subprocess.run(["sh", "-n"], input=r1, text=True, capture_output=True, timeout=30).returncode, 0)

            # Installing clang, upgrading clang in place at the same path, or setting BLOOD_CC all change the rendered script.
            clang_bin = t / "clang-bin"
            exe(clang_bin / "clang", 'echo "clang version 14.0.0"')
            r2_old = render_with_env(str(clang_bin))
            self.assertNotEqual(r1, r2_old)
            self.assertIn("clang version 14.0.0", r2_old)

            exe(clang_bin / "clang", 'echo "clang version 18.0.0"')
            r2 = render_with_env(str(clang_bin))
            self.assertNotEqual(r2_old, r2)
            self.assertIn("clang version 18.0.0", r2)

            alt_cc = t / "alt-cc"
            exe(alt_cc, 'echo "clang version 20.0.0"')
            r_cc = render_with_env(str(clang_bin), blood_cc=str(alt_cc))
            self.assertNotEqual(r2, r_cc)
            self.assertIn("clang version 20.0.0", r_cc)

            # Editing a deeply nested file changes the rendered script too.
            deep.write_text("pub fn v() -> u64 { 2u64 }\n", encoding="utf-8")
            r3 = render_with_env(str(clang_bin))
            self.assertNotEqual(r2, r3)


class BloodBuildAndCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="blood-test-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.src = self.tmp / "repo with space"
        (self.src / "blood/my tool").mkdir(parents=True)
        (self.src / "blood/my tool/package.blood").write_text('Package {\n    name: "my_tool"\n    entry: "my_tool.main"\n}\n', encoding="utf-8")
        self.fake_bin = self.tmp / "fake-bin"
        self.fake_blood = exe(
            self.fake_bin / "blood",
            """
if [ "$1" = "--version" ]; then echo "blood 0.0.26 (test)"; exit 0; fi
if [ "$1" = "pkg" ] && [ "$2" = "fetch" ]; then exit 0; fi
if [ "$1" = "--db" ]; then db="$2"; shift 2; fi
[ -n "${db:-}" ] || { echo "missing --db" >&2; exit 2; }
case "$1" in
  check|test) exit 0 ;;
  build)
    if [ -n "${EXPECT_NO_RELR:-}" ] && [ "${BLOOD_NO_RELR:-}" != "$EXPECT_NO_RELR" ]; then exit 1; fi
    if [ -n "${EXPECT_CPU:-}" ] && [ "${BLOOD_CPU:-}" != "$EXPECT_CPU" ]; then echo "wrong target" >&2; exit 1; fi
    if [ -f fail.flag ]; then echo "forced build failure" >&2; exit 1; fi
    shift; out=""
    while [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift 2 ;; *) shift ;; esac; done
    [ -n "$out" ] || exit 2
    printf '#!/bin/sh\\necho "%s"\\n' "${FAKE_BLOOD_OUTPUT:-blood-smoke ok}" > "$out"
    chmod 755 "$out"
    exit 0 ;;
esac
exit 2
""",
        )
        self.fake_clang = exe(self.fake_bin / "clang", 'echo "clang version 18.1.3 (test)"')

    def env(self, *, cc: Path | str, blood: Path | None = None, output: str | None = None) -> dict[str, str]:
        e = {
            "HOME": str(self.home),
            "XDG_CACHE_HOME": str(self.tmp / "cache"),
            "XDG_STATE_HOME": str(self.tmp / "state"),
            "TMPDIR": str(self.tmp),
            "PATH": "/usr/bin:/bin",
            "BLOOD_BIN": str(blood or self.fake_blood),
            "BLOOD_CC": str(cc),
        }
        if output is not None:
            e["FAKE_BLOOD_OUTPUT"] = output
        return e

    def test_build_handles_spaces_keeps_source_bytes_unchanged_and_reverts_even_without_clang(self):
        before = tree_hashes(self.src)
        r = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "build", str(self.src)], env=self.env(cc=self.fake_clang), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(before, tree_hashes(self.src), "blood.py build must never modify or add files in the checkout")

        installed = self.home / ".local/share/blood/bin/my tool"
        self.assertTrue(installed.is_file())
        self.assertEqual(subprocess.run([str(installed)], capture_output=True, text=True, check=True).stdout, "blood-smoke ok\n")

        # Reverting the package removes the binary EVEN when clang is missing.
        shutil.rmtree(self.src / "blood/my tool")
        r2 = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "build", str(self.src)], env=self.env(cc=self.tmp / "no-clang"), capture_output=True, text=True, timeout=60)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertFalse(installed.exists())
        row = json.loads((self.tmp / "state/blood/install.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(row["outcome"], "prebuilt-ok")
        self.assertEqual(row["removed"], ["my tool"])

        # Hand-placed binary whose checksum differs is never deleted; inline Package { name: ..., entry: ... } is detected.
        (self.src / "blood/my tool").mkdir(parents=True)
        (self.src / "blood/my tool/package.blood").write_text('Package { name: "my_tool", entry: "my_tool.main" }\n', encoding="utf-8")
        # Library packages (no real entry:, even if entry: appears in a comment or string) are never built into binaries.
        (self.src / "blood/shared-lib").mkdir(parents=True)
        (self.src / "blood/shared-lib/package.blood").write_text('Package {\n    name: "shared_lib"\n    description: "no entry: here"\n    // entry: "not.active"\n}\n', encoding="utf-8")
        self.assertEqual(subprocess.run([sys.executable, str(BLOOD_SCRIPT), "build", str(self.src)], env=self.env(cc=self.fake_clang), capture_output=True, text=True, timeout=60).returncode, 0)
        self.assertFalse((self.home / ".local/share/blood/bin/shared-lib").exists())
        installed_meta = json.loads((self.tmp / "state/blood/installed.json").read_text(encoding="utf-8"))
        self.assertIn("my tool", installed_meta)
        self.assertNotIn("shared-lib", installed_meta)
        installed.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")
        shutil.rmtree(self.src / "blood/my tool")
        r3 = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "build", str(self.src)], env=self.env(cc=self.fake_clang), capture_output=True, text=True, timeout=60)
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertTrue(installed.exists())
        self.assertIn("leaving", r3.stderr)

    def test_missing_clang_names_unread_results_skipped_and_installed_command_runs_python(self):
        # Keep blood/unread-results present while Clang is missing; blood.py must warn naming
        # unread-results, log skipped=["unread-results"], exit 0, and leave ~/.local/bin/unread-results
        # working via blood-exec -> Python.
        (self.src / "blood/unread-results").mkdir(parents=True)
        (self.src / "blood/unread-results/package.blood").write_text(
            'Package {\n    name: "unread_results"\n    entry: "ur.main"\n}\n',
            encoding="utf-8",
        )
        r = subprocess.run(
            [sys.executable, str(BLOOD_SCRIPT), "build", str(self.src)],
            env=self.env(cc=self.tmp / "no-clang"),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("unread-results", r.stderr)
        self.assertIn("Python fallback commands stay in place", r.stderr)
        rows = [json.loads(line) for line in (self.tmp / "state/blood/install.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        ur_rows = [row for row in rows if row.get("package") == "unread-results"]
        self.assertEqual(len(ur_rows), 1)
        self.assertEqual(ur_rows[0]["outcome"], "prebuilt-stale")
        self.assertFalse((self.home / ".local/share/blood/bin/unread-results").exists())
        self.assertFalse((self.home / ".local/share/blood/bin/.native/unread-results").exists())

        local_bin = self.home / ".local/bin"
        local_bin.mkdir(parents=True, exist_ok=True)
        for src_name, dst_name in (("executable_blood-exec", "blood-exec"), ("executable_unread-results", "unread-results")):
            dst = local_bin / dst_name
            shutil.copy2(ROOT / "dot_local/bin" / src_name, dst)
            dst.chmod(0o755)
        run_env = {
            "HOME": str(self.home),
            "PATH": f"{local_bin}:{Path(sys.executable).parent}:/usr/bin:/bin",
            "TMPDIR": str(self.tmp),
            "XDG_STATE_HOME": str(self.tmp / "ur-state"),
            "UNREAD_RESULTS_PY": str(ROOT / "dot_local/share/agent-harness/workflow_clients/unread_results.py"),
        }
        r_cmd = subprocess.run(
            ["/bin/bash", "-c", "unread-results --help"],
            env=run_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(r_cmd.returncode, 0, r_cmd.stderr)
        self.assertIn("unread-results:", r_cmd.stdout)

    def test_losing_clang_after_source_update_drops_stale_wrapped_binary_keeps_lead_next_and_survives_bash_hash(self):
        # 1. Add wrapped unread-results (with dot_local/bin/executable_unread-results)
        #    and standalone Blood-only lead-next (no wrapper).
        pkg_ur = self.src / "blood/unread-results"
        pkg_ur.mkdir(parents=True)
        (pkg_ur / "package.blood").write_text(
            'Package {\n    name: "unread_results"\n    entry: "ur.main"\n}\n',
            encoding="utf-8",
        )
        (pkg_ur / "main.blood").write_text("// v1\n", encoding="utf-8")
        (self.src / "dot_local/bin").mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "dot_local/bin/executable_unread-results", self.src / "dot_local/bin/executable_unread-results")

        pkg_ln = self.src / "blood/lead-next"
        pkg_ln.mkdir(parents=True)
        (pkg_ln / "package.blood").write_text(
            'Package {\n    name: "lead_next"\n    entry: "leadnext.main"\n}\n',
            encoding="utf-8",
        )
        (pkg_ln / "main.blood").write_text("// lead-next v1\n", encoding="utf-8")

        r1 = subprocess.run(
            [sys.executable, str(BLOOD_SCRIPT), "build", str(self.src)],
            env=self.env(cc=self.fake_clang),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        # Wrapped unread-results installs into bin/.native (off PATH); standalone lead-next stays in bin (on PATH).
        ur_native = self.home / ".local/share/blood/bin/.native/unread-results"
        ur_stamp = self.home / ".local/share/blood/bin/.native/.unread-results.stamp"
        ln_bin = self.home / ".local/share/blood/bin/lead-next"
        self.assertTrue(ur_native.is_file())
        self.assertTrue(ur_stamp.is_file())
        self.assertFalse((self.home / ".local/share/blood/bin/unread-results").exists())
        self.assertTrue(ln_bin.is_file())
        v1_hash = ur_stamp.read_text(encoding="utf-8").strip()

        # Simulate legacy installed.json record (missing src_sha256) for lead-next so we prove upgrade without Clang keeps it.
        inst_file = self.tmp / "state/blood/installed.json"
        inst_data = json.loads(inst_file.read_text(encoding="utf-8"))
        inst_data["lead-next"].pop("src_sha256", None)
        inst_file.write_text(json.dumps(inst_data, indent=2) + "\n", encoding="utf-8")

        local_bin = self.home / ".local/bin"
        local_bin.mkdir(parents=True, exist_ok=True)
        for src_name, dst_name in (("executable_blood-exec", "blood-exec"), ("executable_unread-results", "unread-results")):
            dst = local_bin / dst_name
            shutil.copy2(ROOT / "dot_local/bin" / src_name, dst)
            dst.chmod(0o755)
        expected_file = self.home / ".local/share/blood/expected.txt"
        expected_file.write_text(f"{v1_hash} unread-results\n", encoding="utf-8")

        # Put ~/.local/share/blood/bin AHEAD of ~/.local/bin (zsh/T3/blood-bin.toml order) in ONE long-lived Bash shell.
        blood_first_env = {
            "HOME": str(self.home),
            "PATH": f"{ln_bin.parent}:{local_bin}:{Path(sys.executable).parent}:/usr/bin:/bin",
            "TMPDIR": str(self.tmp),
            "XDG_STATE_HOME": str(self.tmp / "ur-state"),
            "UNREAD_RESULTS_PY": str(ROOT / "dot_local/share/agent-harness/workflow_clients/unread_results.py"),
        }

        # 2. Update both package sources to v2, lose Clang, and verify in ONE open Bash process (no hash -r):
        #    first call hits Blood v1, second call (after expected.txt update before blood.py) hits Python,
        #    third call (after blood.py drops stale unread-results) STILL hits Python, and lead-next stays alive!
        import importlib.util

        spec = importlib.util.spec_from_file_location("blood_cli_mod", BLOOD_SCRIPT)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        (pkg_ur / "main.blood").write_text("// v2\n", encoding="utf-8")
        (pkg_ln / "main.blood").write_text("// lead-next v2\n", encoding="utf-8")
        v2_hash = mod.expected_source_hashes(self.src)["unread-results"]
        self.assertNotEqual(v1_hash, v2_hash)

        # Open ONE interactive-style bash process (hash enabled by default) and step through v1 -> stale -> cleaned.
        no_clang_env = self.env(cc=self.tmp / "no-clang")
        script = f"""
set -e
v1=$(unread-results)
printf "V1=%s\\n" "$v1"
printf "%s unread-results\\n" "{v2_hash}" > "{expected_file}"
v2_pre=$(unread-results --help | head -n 1)
printf "V2_PRE=%s\\n" "$v2_pre"
BLOOD_BIN="{no_clang_env['BLOOD_BIN']}" BLOOD_CC="{no_clang_env['BLOOD_CC']}" XDG_STATE_HOME="{no_clang_env['XDG_STATE_HOME']}" XDG_CACHE_HOME="{no_clang_env['XDG_CACHE_HOME']}" {sys.executable} "{BLOOD_SCRIPT}" build "{self.src}" >/dev/null 2>&1
v2_post=$(unread-results --help | head -n 1)
printf "V2_POST=%s\\n" "$v2_post"
ln_out=$(lead-next)
printf "LN=%s\\n" "$ln_out"
"""
        r_shell = subprocess.run(["/bin/bash", "-c", script], env=blood_first_env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r_shell.returncode, 0, r_shell.stderr)
        ur_hdr = "unread-results: keep unread reports, pages, files and direct-question answers until seen."
        self.assertEqual(r_shell.stdout.splitlines(), ["V1=blood-smoke ok", f"V2_PRE={ur_hdr}", f"V2_POST={ur_hdr}", "LN=blood-smoke ok"])
        self.assertFalse(ur_native.exists())
        self.assertFalse(ur_stamp.exists())
        self.assertTrue(ln_bin.is_file())

    def test_only_changed_packages_and_dependents_need_new_binaries(self):
        spec = importlib.util.spec_from_file_location("blood_cli", BLOOD_SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        tree = self.tmp / "workspace"
        for name in ("common", "components", "sqlite", "unread-results", "design-matrix", "repo-facts", "lead-next"):
            shutil.copytree(ROOT / "blood" / name, tree / "blood" / name, ignore=shutil.ignore_patterns(".blood"))
        for name in ("workspace.blood", "package.lock"):
            shutil.copyfile(ROOT / "blood" / name, tree / "blood" / name)
        before = mod.expected_source_hashes(tree)
        lock = tree / "blood/package.lock"
        original_lock = lock.read_text()
        lock.write_text(original_lock.replace("pkg/graph", "pkg/graph-v2"))
        updated = mod.expected_source_hashes(tree)
        self.assertEqual({k for k in before if before[k] != updated[k]}, {"repo-facts", "design-matrix"})
        lock.write_text(original_lock)
        for path, changed in (
            ("workspace.blood", set()),
            ("sqlite/shim.c", {"unread-results"}),
            ("common/process.blood", {"unread-results", "design-matrix", "repo-facts"}),
            ("lead-next/package.blood", {"lead-next"}),
        ):
            with self.subTest(path=path):
                file = tree / "blood" / path
                original = file.read_bytes()
                file.write_bytes(original + b"\n")
                after = mod.expected_source_hashes(tree)
                file.write_bytes(original)
                self.assertEqual({k for k in before if before[k] != after[k]}, changed)

    def test_prebuilt_delivery_ok_stale_failed_unsupported_retry_and_rollback(self):
        # End-to-end zero-mock prebuilt delivery via real scripts/ci-install-tool.sh and a local HTTP server.
        import http.server
        import importlib.util
        import threading

        spec = importlib.util.spec_from_file_location("blood_cli_mod", BLOOD_SCRIPT)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        plat = mod.host_platform()
        if not plat:
            self.skipTest("unsupported test platform")

        # Prepare source tree with wrapped design-matrix, standalone lead-next, and real ci-install-tool.sh.
        shutil.rmtree(self.src / "blood/my tool")
        (self.src / "scripts").mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "scripts/ci-install-tool.sh", self.src / "scripts/ci-install-tool.sh")
        (self.src / "dot_local/bin").mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "dot_local/bin/executable_design-matrix", self.src / "dot_local/bin/executable_design-matrix")

        for pkg_name, entry in (("design-matrix", "dmat.main"), ("lead-next", "leadnext.main")):
            p = self.src / "blood" / pkg_name
            p.mkdir(parents=True)
            (p / "package.blood").write_text(f'Package {{\n    name: "{pkg_name.replace("-", "_")}"\n    entry: "{entry}"\n}}\n', encoding="utf-8")
            (p / "main.blood").write_text(f"// {pkg_name}\n", encoding="utf-8")

        hashes = mod.expected_source_hashes(self.src)
        dm_hash, ln_hash = hashes["design-matrix"], hashes["lead-next"]
        tag = "blood-bins-test12345678"

        # Package real fake binaries into tarballs served by a local HTTP server.
        web_root = self.tmp / "web"
        rel_dir = web_root / "cartwmic/dotfiles/releases/download" / tag
        rel_dir.mkdir(parents=True)
        dm_bin_src = exe(self.tmp / "prebuilt-dm", 'if [ "${1:-}" = "--help" ]; then echo "PREBUILT-DM-HELP"; exit 0; fi; echo "PREBUILT-DM-RUN"')
        ln_bin_src = exe(self.tmp / "prebuilt-ln", 'if [ "${1:-}" = "--help" ]; then echo "PREBUILT-LN-HELP"; exit 0; fi; echo "PREBUILT-LN-RUN"')
        bad_bin_src = exe(self.tmp / "prebuilt-bad", 'exit 127')

        dm_tar = f"design-matrix-{dm_hash[:12]}-{plat}.tar.gz"
        ln_tar = f"lead-next-{ln_hash[:12]}-{plat}.tar.gz"
        mod._write_deterministic_tar_gz(rel_dir / dm_tar, "design-matrix", dm_bin_src)
        mod._write_deterministic_tar_gz(rel_dir / ln_tar, "lead-next", ln_bin_src)
        dm_sha = mod.sha256_file(rel_dir / dm_tar)
        ln_sha = mod.sha256_file(rel_dir / ln_tar)

        class QuietHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **kw):
                super().__init__(*a, directory=str(web_root), **kw)
            def log_message(self, format, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)

        pins = self.src / "scripts/ci-tool-pins.txt"
        pins.write_text(
            f"design-matrix {tag} {plat} cartwmic/dotfiles {dm_tar} {dm_sha} design-matrix\n"
            f"lead-next {tag} {plat} cartwmic/dotfiles {ln_tar} {ln_sha} lead-next\n",
            encoding="utf-8",
        )

        # Install wrappers + expected.txt into fake HOME.
        local_bin = self.home / ".local/bin"
        local_bin.mkdir(parents=True, exist_ok=True)
        for src_name, dst_name in (("executable_blood-exec", "blood-exec"), ("executable_design-matrix", "design-matrix")):
            dst = local_bin / dst_name
            shutil.copy2(ROOT / "dot_local/bin" / src_name, dst)
            dst.chmod(0o755)
        expected_file = self.home / ".local/share/blood/expected.txt"
        expected_file.parent.mkdir(parents=True, exist_ok=True)
        expected_file.write_text(f"{dm_hash} design-matrix\n{ln_hash} lead-next\n", encoding="utf-8")

        base_env = {
            **self.env(cc=self.tmp / "no-clang"),
            "BLOOD_BIN": "",  # ensure compiler is never required or downloaded
            "CI_TOOL_BASE_URL": f"http://127.0.0.1:{port}",
            "CI_TOOL_PINS": str(pins),
            "CI_TOOL_RETRY_DELAY": "0",
        }
        # 1. prebuilt-ok: apply without Clang installs both binaries without downloading blood compiler.
        r_ok = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "apply", str(self.src)], env=base_env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertFalse((self.home / ".local/bin/blood").exists(), "must not download blood compiler when Clang is missing")
        self.assertTrue((self.home / ".local/share/blood/bin/.native/design-matrix").is_file())
        self.assertTrue((self.home / ".local/share/blood/bin/lead-next").is_file())

        log_rows = [json.loads(l) for l in (self.tmp / "state/blood/install.jsonl").read_text(encoding="utf-8").splitlines()]
        summary_rows = [r for r in log_rows if r["action"] == "blood_apply"]
        pkg_rows = [r for r in log_rows if r["action"] == "blood_apply_package"]
        self.assertEqual(len(summary_rows), 1)
        self.assertEqual(summary_rows[-1]["outcome"], "prebuilt-ok")
        self.assertEqual(summary_rows[-1]["packages"], {"design-matrix": "prebuilt-ok", "lead-next": "prebuilt-ok"})
        self.assertEqual({r["apply_id"] for r in pkg_rows}, {summary_rows[-1]["id"]})

        run_env = {
            "HOME": str(self.home),
            "PATH": f"{local_bin}:{Path(sys.executable).parent}:/usr/bin:/bin",
            "TMPDIR": str(self.tmp),
            "XDG_STATE_HOME": str(self.tmp / "dm-state"),
            "DESIGN_MATRIX_SCRIPT": str(ROOT / "dot_local/share/agent-harness/canonical/skills/designing-the-smallest-version/scripts/design_matrix.py"),
        }
        r_run = subprocess.run(["/bin/bash", "-c", "design-matrix"], env=run_env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r_run.returncode, 0, r_run.stderr)
        self.assertEqual(r_run.stdout.strip(), "PREBUILT-DM-RUN")

        picker = self.home / ".local/share/blood/bin/lead-next"
        original = pins.read_text()
        source = self.src / "blood/lead-next/main.blood"
        prior = source.read_bytes()
        source.write_bytes(prior + b"\n")
        updated = mod.expected_source_hashes(self.src)["lead-next"]
        pins.write_text(original.replace(f"lead-next {tag}", "lead-next blood-bins-0123456789ab")
                        .replace(ln_hash[:12], updated[:12]))
        pending = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "apply", str(self.src)],
                                 env=dict(base_env, CI_TOOL_RETRY_DELAY="1"), capture_output=True, text=True, timeout=60)
        self.assertEqual(pending.returncode, 0, pending.stderr)
        self.assertIn("lead-next", pending.stderr)
        self.assertEqual(subprocess.check_output([picker], text=True).strip(), "PREBUILT-LN-RUN")
        source.write_bytes(prior)
        pins.write_text(original)

        record = self.tmp / "state/blood/installed.json"
        record.unlink()
        record.mkdir()
        failed = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "apply", str(self.src)],
                                env=base_env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("installed.json", failed.stderr)
        self.assertFalse((self.home / ".local/share/blood/bin/.native/.design-matrix.stamp").exists())
        record.rmdir()
        subprocess.run([sys.executable, str(BLOOD_SCRIPT), "apply", str(self.src)], env=base_env, check=True, timeout=60)

        # 2. Failed pin refresh for unchanged sources drops existing wrapped binary so Python runs (3-astra-3),
        # while already-current lead-next is reused without re-downloading (4-opus-2).
        pins.write_text(
            f"design-matrix {tag} {plat} cartwmic/dotfiles {dm_tar} {'0' * 64} design-matrix\n"
            f"lead-next {tag} {plat} cartwmic/dotfiles {ln_tar} {ln_sha} lead-next\n",
            encoding="utf-8",
        )
        r_fail = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "apply", str(self.src)], env=base_env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r_fail.returncode, 0, r_fail.stderr)
        self.assertFalse((self.home / ".local/share/blood/bin/.native/design-matrix").exists(), "failed prebuilt refresh must remove old wrapped binary")
        self.assertTrue((self.home / ".local/share/blood/bin/lead-next").is_file())
        all_rows = [json.loads(l) for l in (self.tmp / "state/blood/install.jsonl").read_text(encoding="utf-8").splitlines()]
        summary_rows = [r for r in all_rows if r["action"] == "blood_apply"]
        self.assertEqual(summary_rows[-1]["outcome"], "prebuilt-failed")
        self.assertEqual(summary_rows[-1]["packages"], {"design-matrix": "prebuilt-failed", "lead-next": "prebuilt-ok"})
        ln_pkg_rows = [r for r in all_rows if r["action"] == "blood_apply_package" and r["apply_id"] == summary_rows[-1]["id"] and r["package"] == "lead-next"]
        self.assertTrue(ln_pkg_rows[-1].get("reused"), "already-current package must be reused without re-downloading")

        r_rb = subprocess.run(["/bin/bash", "-c", "design-matrix --help"], env=run_env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r_rb.returncode, 0, r_rb.stderr)
        self.assertIn("design_matrix.py", r_rb.stdout)

        # 2b. Legacy bin/<name> (no install_dir in installed.json) is checksum-verified and removed on failed first upgrade (4-astra-1),
        # and a locally replaced bin/.native/<name> (different checksum) is preserved while its stamp is unlinked (4-astra-2).
        legacy_dm = self.home / ".local/share/blood/bin/design-matrix"
        legacy_dm.write_bytes(b"#!/bin/sh\necho LEGACY-DM\n")
        legacy_dm.chmod(0o755)
        legacy_sha = mod.sha256_file(legacy_dm)
        inst_json = self.tmp / "state/blood/installed.json"
        inst_data = json.loads(inst_json.read_text(encoding="utf-8"))
        inst_data["design-matrix"] = {"bin_sha256": legacy_sha, "src_sha256": dm_hash}
        inst_json.write_text(json.dumps(inst_data), encoding="utf-8")
        r_leg = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "apply", str(self.src)], env=base_env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r_leg.returncode, 0, r_leg.stderr)
        self.assertFalse(legacy_dm.exists(), "verified legacy bin/design-matrix must be removed on failed first upgrade")

        local_dm = self.home / ".local/share/blood/bin/.native/design-matrix"
        local_dm.write_bytes(b"#!/bin/sh\necho LOCAL-BUILD\n")
        local_dm.chmod(0o755)
        (self.home / ".local/share/blood/bin/.native/.design-matrix.stamp").write_text(f"{dm_hash}\n", encoding="utf-8")
        inst_data = json.loads(inst_json.read_text(encoding="utf-8"))
        inst_data["design-matrix"] = {"bin_sha256": "a" * 64, "install_dir": "native", "src_sha256": dm_hash}
        inst_json.write_text(json.dumps(inst_data), encoding="utf-8")
        r_loc = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "apply", str(self.src)], env=base_env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r_loc.returncode, 0, r_loc.stderr)
        self.assertTrue(local_dm.is_file(), "locally replaced executable with differing checksum must be preserved")
        self.assertFalse((self.home / ".local/share/blood/bin/.native/.design-matrix.stamp").exists(), "stamp must be removed so blood-exec falls back to Python")
        local_dm.unlink()

        # 3. prebuilt-stale alone (no checksum mismatch) logs single blood_apply prebuilt-stale.
        pins.write_text(
            f"lead-next {tag} {plat} cartwmic/dotfiles {ln_tar} {ln_sha} lead-next\n",
            encoding="utf-8",
        )
        r_stale = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "apply", str(self.src)], env=base_env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r_stale.returncode, 0, r_stale.stderr)
        summary_rows = [json.loads(l) for l in (self.tmp / "state/blood/install.jsonl").read_text(encoding="utf-8").splitlines() if json.loads(l)["action"] == "blood_apply"]
        self.assertEqual(summary_rows[-1]["outcome"], "prebuilt-stale")
        self.assertEqual(summary_rows[-1]["packages"]["design-matrix"], "prebuilt-stale")

        # 4. prebuilt-unsupported alone (--help exits non-zero, simulating old glibc/musl) refuses install.
        mod._write_deterministic_tar_gz(rel_dir / dm_tar, "design-matrix", bad_bin_src)
        bad_sha = mod.sha256_file(rel_dir / dm_tar)
        pins.write_text(
            f"design-matrix {tag} {plat} cartwmic/dotfiles {dm_tar} {bad_sha} design-matrix\n"
            f"lead-next {tag} {plat} cartwmic/dotfiles {ln_tar} {ln_sha} lead-next\n",
            encoding="utf-8",
        )
        r_unsup = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "apply", str(self.src)], env=base_env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r_unsup.returncode, 0, r_unsup.stderr)
        self.assertFalse((self.home / ".local/share/blood/bin/.native/design-matrix").exists())
        summary_rows = [json.loads(l) for l in (self.tmp / "state/blood/install.jsonl").read_text(encoding="utf-8").splitlines() if json.loads(l)["action"] == "blood_apply"]
        self.assertEqual(summary_rows[-1]["outcome"], "prebuilt-unsupported")
        self.assertEqual(summary_rows[-1]["packages"]["design-matrix"], "prebuilt-unsupported")

        # 5. Re-install clean binaries and verify one-command rollback rm -rf ~/.local/share/blood/bin switches back to Python.
        mod._write_deterministic_tar_gz(rel_dir / dm_tar, "design-matrix", dm_bin_src)
        pins.write_text(
            f"design-matrix {tag} {plat} cartwmic/dotfiles {dm_tar} {dm_sha} design-matrix\n"
            f"lead-next {tag} {plat} cartwmic/dotfiles {ln_tar} {ln_sha} lead-next\n",
            encoding="utf-8",
        )
        r_recover = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "apply", str(self.src)], env=base_env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r_recover.returncode, 0, r_recover.stderr)
        shutil.rmtree(self.home / ".local/share/blood/bin")
        r_rb2 = subprocess.run(["/bin/bash", "-c", "design-matrix --help"], env=run_env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r_rb2.returncode, 0, r_rb2.stderr)
        self.assertIn("design_matrix.py", r_rb2.stdout)

    @unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
    def test_container_hook_offline_failure_and_dotfiles_apply_retry_leave_chezmoi_clean(self):
        # End-to-end pod test through BOTH real CLI routes (no direct helper calls):
        # (A) Steward pod route: plain `chezmoi apply` -> offline fail -> online recovery -> clean `chezmoi status` -> 3rd apply no-op.
        # (B) Agent-host route: real `dotfiles-apply --kept-commit` + named `dotfiles-apply` -> offline fail (exit 0, not still-pending) ->
        #     unrelated named apply (exit 0, not other-pending) -> online recovery -> clean `chezmoi status` -> repeat no-op.
        import http.server
        import importlib.util
        import threading

        spec = importlib.util.spec_from_file_location("blood_cli_mod", BLOOD_SCRIPT)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        plat = mod.host_platform()
        if not plat:
            self.skipTest("unsupported test platform")

        # Build a minimal git-backed chezmoi source tree containing the real 68_blood.sh hook, expected.txt,
        # blood-exec, both wrappers, blood.py, ci-install-tool.sh, an unrelated managed file, and two wrapped Blood packages.
        cm_src = self.tmp / "pod-src"
        (cm_src / "scripts").mkdir(parents=True)
        (cm_src / "dot_local/bin").mkdir(parents=True)
        (cm_src / "dot_local/share/blood").mkdir(parents=True)
        shutil.copy2(ROOT / "run_onchange_after_68_blood.sh.tmpl", cm_src / "run_onchange_after_68_blood.sh.tmpl")
        shutil.copy2(ROOT / "scripts/blood.py", cm_src / "scripts/blood.py")
        shutil.copy2(ROOT / "scripts/ci-install-tool.sh", cm_src / "scripts/ci-install-tool.sh")
        for f in ("executable_blood-exec", "executable_unread-results", "executable_design-matrix"):
            shutil.copy2(ROOT / "dot_local/bin" / f, cm_src / "dot_local/bin" / f)
        (cm_src / "dot_hello").write_text("v1\n", encoding="utf-8")

        for pkg_name, entry in (("unread-results", "ur.main"), ("design-matrix", "dmat.main")):
            p = cm_src / "blood" / pkg_name
            p.mkdir(parents=True)
            (p / "package.blood").write_text(f'Package {{\n    name: "{pkg_name.replace("-", "_")}"\n    entry: "{entry}"\n}}\n', encoding="utf-8")
            (p / "main.blood").write_text(f"// {pkg_name}\n", encoding="utf-8")

        hashes = mod.expected_source_hashes(cm_src)
        tag = "blood-bins-deadbeef1234"
        web_root = self.tmp / "pod-web"
        rel_dir = web_root / "cartwmic/dotfiles/releases/download" / tag
        rel_dir.mkdir(parents=True)
        ur_src = exe(self.tmp / "pod-ur", 'if [ "${1:-}" = "--help" ]; then echo "POD-UR-HELP"; exit 0; fi; echo "POD-UR-BLOOD"')
        dmat_src = exe(self.tmp / "pod-dmat", 'if [ "${1:-}" = "--help" ]; then echo "POD-DMAT-HELP"; exit 0; fi; echo "POD-DMAT-BLOOD"')
        ur_tar = f"unread-results-{hashes['unread-results'][:12]}-{plat}.tar.gz"
        dmat_tar = f"design-matrix-{hashes['design-matrix'][:12]}-{plat}.tar.gz"
        mod._write_deterministic_tar_gz(rel_dir / ur_tar, "unread-results", ur_src)
        mod._write_deterministic_tar_gz(rel_dir / dmat_tar, "design-matrix", dmat_src)
        (cm_src / "scripts/ci-tool-pins.txt").write_text(
            f"unread-results {tag} {plat} cartwmic/dotfiles {ur_tar} {mod.sha256_file(rel_dir / ur_tar)} unread-results\n"
            f"design-matrix {tag} {plat} cartwmic/dotfiles {dmat_tar} {mod.sha256_file(rel_dir / dmat_tar)} design-matrix\n",
            encoding="utf-8",
        )

        (cm_src / "dot_local/share/blood/expected.txt").write_bytes(
            subprocess.check_output([sys.executable, "-I", cm_src / "scripts/blood.py", "stamps"])
        )

        # Initialize git repo + bare origin so dotfiles-apply --kept-commit works end-to-end.
        origin_bare = self.tmp / "origin.git"
        git_env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        }
        subprocess.run(["git", "init", "--bare", "-b", "main", str(origin_bare)], env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "init", "-b", "main", str(cm_src)], env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "-C", str(cm_src), "remote", "add", "origin", str(origin_bare)], env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "-C", str(cm_src), "add", "-A"], env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "-C", str(cm_src), "commit", "-m", "init"], env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "-C", str(cm_src), "push", "-u", "origin", "main"], env=git_env, check=True, capture_output=True)
        commit_sha = subprocess.run(["git", "-C", str(cm_src), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

        state_online = {"online": False, "hits": 0}

        class ToggleHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **kw):
                super().__init__(*a, directory=str(web_root), **kw)
            def do_GET(self):
                state_online["hits"] += 1
                if not state_online["online"]:
                    self.send_error(503, "offline")
                    return
                super().do_GET()
            def log_message(self, format, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ToggleHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)

        empty_log = self.tmp / "pod-empty.jsonl"
        empty_log.write_text("", encoding="utf-8")

        def setup_pod_home(label: str):
            ph = self.tmp / f"{label}-home"
            ph.mkdir()
            ps = self.tmp / f"{label}-state"
            cfg = self.tmp / f"{label}-chezmoi.yaml"
            cfg.write_text("data:\n  profile: personal\n  container:\n    enabled: true\n", encoding="utf-8")
            dmat_py_dir = ph / ".local/share/agent-harness/canonical/skills/designing-the-smallest-version/scripts"
            dmat_py_dir.mkdir(parents=True)
            for pyf in ("design_matrix.py", "logged.py", "runlog.py"):
                shutil.copy2(ROOT / "dot_local/share/agent-harness/canonical/skills/designing-the-smallest-version/scripts" / pyf, dmat_py_dir / pyf)
            cm_args = f"--config {cfg} --source {cm_src} --destination {ph} --persistent-state {self.tmp / f'{label}-cm.boltdb'}"
            tool_bin = self.tmp / f"{label}-tools"
            tool_bin.mkdir()
            for src_name, dst_name in (("executable_dotfiles-apply", "dotfiles-apply"), ("executable_dotfiles-update", "dotfiles-update")):
                dst = tool_bin / dst_name
                shutil.copy2(ROOT / "dot_local/bin" / src_name, dst)
                dst.chmod(0o755)
            # Symlink real chezmoi, git, python3, sh, curl, tar, sha256sum, head, mktemp, rm, mv, chmod, cut, cat into PATH.
            env = {
                **os.environ,
                "HOME": str(ph),
                "XDG_STATE_HOME": str(ps),
                "XDG_CACHE_HOME": str(self.tmp / f"{label}-cache"),
                "PATH": f"{tool_bin}:{ph / '.local/bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "BLOOD_CC": str(self.tmp / "no-clang"),
                "BLOOD_BIN": "",
                "CI_TOOL_BASE_URL": f"http://127.0.0.1:{port}",
                "CI_TOOL_RETRY_DELAY": "1",
                "DOTFILES_APPLY_CHEZMOI_ARGS": cm_args,
                "DOTFILES_UPDATE_CHEZMOI_ARGS": cm_args,
                "CHEZMOI_SOURCE_DIR": str(ROOT),
            }
            cm_cmd = ["chezmoi", "--no-tty", "--config", str(cfg), "--source", str(cm_src), "--destination", str(ph), "--persistent-state", str(self.tmp / f"{label}-cm.boltdb")]
            return ph, ps, env, cm_cmd

        def check_wrappers(ph: Path, env: dict, expect_blood: bool):
            w_env = {**env, "PATH": f"{ph / '.local/bin'}:{Path(sys.executable).parent}:/usr/bin:/bin", "XDG_STATE_HOME": str(self.tmp / f"wrap-{ph.name}"),
                     "UNREAD_RESULTS_PY": str(ROOT / "dot_local/share/agent-harness/workflow_clients/unread_results.py")}
            if expect_blood:
                self.assertEqual(subprocess.run(["/bin/bash", "-c", "unread-results"], env=w_env, capture_output=True, text=True, timeout=30).stdout.strip(), "POD-UR-BLOOD")
                self.assertEqual(subprocess.run(["/bin/bash", "-c", "design-matrix"], env=w_env, capture_output=True, text=True, timeout=30).stdout.strip(), "POD-DMAT-BLOOD")
            else:
                r_ur = subprocess.run(["/bin/bash", "-c", "unread-results --help"], env=w_env, capture_output=True, text=True, timeout=30)
                self.assertEqual(r_ur.returncode, 0, r_ur.stderr)
                self.assertIn("unread-results:", r_ur.stdout)
                r_dmat = subprocess.run(["/bin/bash", "-c", "design-matrix --help"], env=w_env, capture_output=True, text=True, timeout=30)
                self.assertEqual(r_dmat.returncode, 0, r_dmat.stderr)
                self.assertIn("design_matrix.py", r_dmat.stdout)

        # --- Route A: Steward pod plain `chezmoi apply` (offline failure + online clean apply + repeat no-op) ---
        state_online["online"] = False
        sh_home, sh_state, sh_env, sh_cm = setup_pod_home("steward")
        self.assertEqual(subprocess.run([*sh_cm, "apply"], env=sh_env, capture_output=True, text=True, timeout=60).returncode, 0)
        st_off = subprocess.run([*sh_cm, "status"], env=sh_env, capture_output=True, text=True, timeout=30)
        self.assertEqual(st_off.returncode, 0)
        self.assertEqual(st_off.stdout.strip(), "", "offline failure must leave chezmoi status empty")
        sh_rows = [json.loads(l) for l in (sh_state / "blood/install.jsonl").read_text(encoding="utf-8").splitlines() if json.loads(l)["action"] == "blood_apply"]
        self.assertEqual(len(sh_rows), 1)
        self.assertEqual(sh_rows[0]["outcome"], "prebuilt-failed")
        check_wrappers(sh_home, sh_env, expect_blood=False)

        (cm_src / "dot_hello").write_text("v2\n")
        for args in (["commit", "-am", "update hello"], ["push", "origin", "main"]):
            subprocess.run(["git", "-C", cm_src, *args], env=git_env, check=True, capture_output=True)
        commit_sha = subprocess.check_output(["git", "-C", cm_src, "rev-parse", "HEAD"], text=True).strip()
        gate = self.tmp / "steward-tools/ci-main-status"
        gate.write_text(f"#!/bin/sh\necho 'GREEN fixture passed on main, which contains HEAD; commit {commit_sha}'\n")
        gate.chmod(0o755)
        hello = sh_home / ".hello"
        self.assertEqual(hello.read_text(), "v1\n")
        before = state_online["hits"]
        named = subprocess.run(["dotfiles-apply", "--contains", commit_sha, ".hello"], env=sh_env,
                               capture_output=True, text=True, timeout=60)
        self.assertEqual(named.returncode, 0, named.stdout + named.stderr)
        self.assertEqual(hello.read_text(), "v2\n")
        self.assertEqual(state_online["hits"], before)
        self.assertTrue((sh_state / "blood/retry").exists())

        # Online apply on a fresh pod home downloads each package once, leaves status empty, and repeat apply is a no-op.
        state_online["online"] = True
        before_retry = state_online["hits"]
        subprocess.run([*sh_cm, "apply"], env=sh_env, capture_output=True, text=True, check=True, timeout=60)
        self.assertEqual(state_online["hits"] - before_retry, 2, "retry both downloads on the same pod")
        check_wrappers(sh_home, sh_env, expect_blood=True)
        on_home, on_state, on_env, on_cm = setup_pod_home("steward-online")
        hits_before_on = state_online["hits"]
        self.assertEqual(subprocess.run([*on_cm, "apply"], env=on_env, capture_output=True, text=True, timeout=60).returncode, 0)
        self.assertEqual(state_online["hits"] - hits_before_on, 2, "online apply must download each package exactly once")
        st_on = subprocess.run([*on_cm, "status"], env=on_env, capture_output=True, text=True, timeout=30)
        self.assertEqual(st_on.returncode, 0)
        self.assertEqual(st_on.stdout.strip(), "")
        on_rows = [json.loads(l) for l in (on_state / "blood/install.jsonl").read_text(encoding="utf-8").splitlines() if json.loads(l)["action"] == "blood_apply"]
        self.assertEqual(len(on_rows), 1)
        self.assertEqual(on_rows[0]["outcome"], "prebuilt-ok")
        check_wrappers(on_home, on_env, expect_blood=True)

        hits_after_on = state_online["hits"]
        self.assertEqual(subprocess.run([*on_cm, "apply"], env=on_env, capture_output=True, text=True, timeout=60).returncode, 0)
        self.assertEqual(state_online["hits"], hits_after_on, "repeat apply must not re-download")
        self.assertEqual(len([l for l in (on_state / "blood/install.jsonl").read_text(encoding="utf-8").splitlines() if json.loads(l)["action"] == "blood_apply"]), 1)

        # --- Route B: Agent-host real `dotfiles-apply --kept-commit` offline exits 0 with empty status ---
        state_online["online"] = False
        ah_home, ah_state, ah_env, ah_cm = setup_pod_home("agenthost")
        kept_file = ah_home / ".local/state/agent-host/dotfiles-commit"
        kept_file.parent.mkdir(parents=True)
        kept_file.write_text(f"{commit_sha}\n", encoding="utf-8")
        t3_state = ah_home / ".t3/runtime/service-state.json"
        t3_state.parent.mkdir(parents=True)
        t3_state.write_text('{"update": {"status": "none"}}\n', encoding="utf-8")

        r_ah1 = subprocess.run(["dotfiles-apply", "--kept-commit"], env=ah_env, capture_output=True, text=True, timeout=90)
        self.assertEqual(r_ah1.returncode, 0, r_ah1.stdout + r_ah1.stderr)
        st_ah = subprocess.run([*ah_cm, "status"], env=ah_env, capture_output=True, text=True, timeout=30)
        self.assertEqual(st_ah.returncode, 0)
        self.assertEqual(st_ah.stdout.strip(), "", "offline agent-host apply must leave chezmoi status empty")
        check_wrappers(ah_home, ah_env, expect_blood=False)
        state_online["online"] = True
        retry = subprocess.run(["dotfiles-apply", "--kept-commit"], env=ah_env, capture_output=True, text=True, timeout=90)
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        check_wrappers(ah_home, ah_env, expect_blood=True)
        self.assertEqual(subprocess.check_output([*ah_cm, "status"], env=ah_env).strip(), b"")

    def test_package_subcommand_checks_help_and_linux_elf_compat(self):
        # Verify blood.py package enforces blood-bins-<commit12>, emits deterministic tarballs + pin rows,
        # and rejects RELR or glibc > 2.34 on Linux.
        import importlib.util

        spec = importlib.util.spec_from_file_location("blood_cli_mod", BLOOD_SCRIPT)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if not mod.host_platform():
            self.skipTest("unsupported platform")

        wf_text = (ROOT / ".github/workflows/blood-release.yml").read_text(encoding="utf-8")
        self.assertIn('expected="blood-bins-$(git rev-parse --short=12 HEAD)"', wf_text)
        self.assertNotIn("contents: write", wf_text)
        self.assertNotIn("gh release", wf_text)

        ok_readelf = exe(self.tmp / "readelf-ok", 'if [ "$1" = "-dW" ]; then echo "NEEDED libc.so.6"; else echo "GLIBC_2.17 GLIBC_2.34"; fi')
        relr_readelf = exe(self.tmp / "readelf-relr", 'if [ "$1" = "-dW" ]; then echo "0x00000024 (RELR) 0x100"; else echo "GLIBC_2.34"; fi')
        new_glibc_readelf = exe(self.tmp / "readelf-238", 'if [ "$1" = "-dW" ]; then echo "NEEDED libc.so.6"; else echo "GLIBC_2.34 GLIBC_2.38"; fi')

        out_dir = self.tmp / "dist"
        pkg_env = {**self.env(cc=self.fake_clang), "BLOOD_READELF": str(ok_readelf)}
        if mod.host_platform().startswith("linux-"):
            pkg_env["EXPECT_NO_RELR"] = "1"
        pkg_env["BLOOD_CPU"] = "native"
        pkg_env["EXPECT_CPU"] = "x86-64-v2" if mod.host_platform() == "linux-amd64" else "native"
        r_bad_tag = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "package", str(self.tmp / "dist-badtag"), "blood-bins-nothex", str(self.src)], env=pkg_env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r_bad_tag.returncode, 1)
        self.assertIn("blood-bins-<commit12>", r_bad_tag.stderr)

        r_ok = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "package", str(out_dir), "blood-bins-deadbeef1234", str(self.src)], env=pkg_env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        pins_file = out_dir / f"pins-{mod.host_platform()}.txt"
        self.assertTrue(pins_file.is_file())
        self.assertIn("blood-bins-deadbeef1234", pins_file.read_text(encoding="utf-8"))

        if os.uname().sysname == "Linux":
            r_relr = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "package", str(self.tmp / "dist-relr"), "blood-bins-deadbeef1234", str(self.src)], env={**pkg_env, "BLOOD_READELF": str(relr_readelf)}, capture_output=True, text=True, timeout=60)
            self.assertEqual(r_relr.returncode, 1)
            self.assertIn("RELR", r_relr.stderr)
            r_glibc = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "package", str(self.tmp / "dist-238"), "blood-bins-deadbeef1234", str(self.src)], env={**pkg_env, "BLOOD_READELF": str(new_glibc_readelf)}, capture_output=True, text=True, timeout=60)
            self.assertEqual(r_glibc.returncode, 1)
            self.assertIn("GLIBC_2.38", r_glibc.stderr)

    def test_checkout_selector_never_becomes_a_home_command(self):
        shutil.copytree(ROOT / "blood/test-changed", self.src / "blood/test-changed")
        subprocess.run([sys.executable, BLOOD_SCRIPT, "build", self.src], env=self.env(cc=self.fake_clang), check=True)
        self.assertTrue((self.home / ".local/share/blood/bin/my tool").exists())
        self.assertFalse((self.home / ".local/share/blood/bin/test-changed").exists())

    def test_installed_stamps_match_package_inputs(self):
        # The live audit must be able to compare this file without running source commands.
        manifest = ROOT / "dot_local/share/blood/expected.txt"
        expected = subprocess.check_output([sys.executable, "-I", BLOOD_SCRIPT, "stamps"])
        self.assertEqual(manifest.read_bytes(), expected,
                         "Regenerate with python3 scripts/blood.py stamps > dot_local/share/blood/expected.txt")

    def test_failed_second_package_installs_neither_binary(self):
        # First install `my tool`, then rename it to a broken package: the failed build must keep `my tool` intact.
        self.assertEqual(subprocess.run([sys.executable, str(BLOOD_SCRIPT), "build", str(self.src)], env=self.env(cc=self.fake_clang), capture_output=True, text=True, timeout=60).returncode, 0)
        self.assertTrue((self.home / ".local/share/blood/bin/my tool").exists())
        shutil.rmtree(self.src / "blood/my tool")
        (self.src / "blood/zzz-broken").mkdir(parents=True)
        (self.src / "blood/zzz-broken/package.blood").write_text('Package {\n    name: "broken"\n    entry: "broken.main"\n}\n', encoding="utf-8")
        (self.src / "blood/zzz-broken/fail.flag").write_text("1\n", encoding="utf-8")
        r = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "build", str(self.src)], env=self.env(cc=self.fake_clang), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertTrue((self.home / ".local/share/blood/bin/my tool").exists())
        self.assertFalse((self.home / ".local/share/blood/bin/zzz-broken").exists())
        installed = json.loads((self.tmp / "state/blood/installed.json").read_text(encoding="utf-8"))
        self.assertIn("my tool", installed)

    def test_apply_logs_failed_compiler_install_and_check_logs_crashing_smoke_binary(self):
        # apply with a failing ci-install-tool.sh records outcome=failed in install.jsonl.
        (self.src / "scripts").mkdir(parents=True)
        exe(self.src / "scripts/ci-install-tool.sh", "exit 1")
        r = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "apply", str(self.src)], env=self.env(cc=self.fake_clang), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 1)
        row = json.loads((self.tmp / "state/blood/install.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(row["outcome"], "failed")

        # check passes with blood-smoke ok and logs failed when smoke binary exits non-zero.
        r_ok = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "check"], env=self.env(cc=self.fake_clang), capture_output=True, text=True, timeout=60)
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertIn("smoke binary verified: blood-smoke ok", r_ok.stdout)
        self.assertIn("checking scripts/mini-worker", r_ok.stdout)

        crash_blood = exe(
            self.tmp / "crash-blood",
            """
if [ "$1" = "--version" ]; then echo "blood 0.0.26 (test)"; exit 0; fi
if [ "$1" = "pkg" ] && [ "$2" = "fetch" ]; then exit 0; fi
if [ "$1" = "--db" ]; then shift 2; fi
case "$1" in
  check|test) exit 0 ;;
  build)
    shift; out=""
    while [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift 2 ;; *) shift ;; esac; done
    printf '#!/bin/sh\\nexit 7\\n' > "$out"
    chmod 755 "$out"
    exit 0 ;;
esac
exit 2
""",
        )
        r_bad = subprocess.run([sys.executable, str(BLOOD_SCRIPT), "check"], env=self.env(cc=self.fake_clang, blood=crash_blood), capture_output=True, text=True, timeout=60)
        self.assertEqual(r_bad.returncode, 1)
        chk = json.loads((self.tmp / "state/blood/check.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(chk["outcome"], "failed")
        self.assertIn("exit 7", chk["error"])

    @unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
    def test_onchange_template_ignores_dot_blood_cache_dir(self):
        # Creating blood/.blood/* during `blood pkg fetch` must NOT mutate 68_blood.sh's hash.
        tmpl_src = ROOT / "run_onchange_after_68_blood.sh.tmpl"
        src = self.tmp / "cm-src"
        (src / "scripts").mkdir(parents=True)
        shutil.copy2(ROOT / "scripts/ci-tool-pins.txt", src / "scripts/ci-tool-pins.txt")
        shutil.copy2(ROOT / "scripts/blood.py", src / "scripts/blood.py")
        (src / "blood/demo").mkdir(parents=True)
        (src / "blood/demo/package.blood").write_text('Package { name: "demo", entry: "demo.main" }\n', encoding="utf-8")
        cfg = self.tmp / "cm.yaml"
        cfg.write_text("data:\n  profile: personal\n", encoding="utf-8")
        tmpl_text = tmpl_src.read_text(encoding="utf-8")

        def render() -> str:
            return subprocess.run(
                ["chezmoi", "--source", str(src), "--config", str(cfg), "execute-template"],
                input=tmpl_text,
                capture_output=True,
                text=True,
                check=True,
                timeout=60,
                env={**os.environ, "BLOOD_CC": str(self.fake_clang)},
            ).stdout

        before = render()
        (src / "blood/.blood/pkgs/regex").mkdir(parents=True)
        (src / "blood/.blood/pkg-mutation.lock").write_text("1\n", encoding="utf-8")
        (src / "blood/.blood/pkgs/regex/lib.blood").write_text("namespace regex\n", encoding="utf-8")
        after_cache = render()
        self.assertEqual(before, after_cache, "blood/.blood/* cache files must not alter 68_blood.sh hash")
        self.assertNotIn("/.blood/", after_cache)

        # Editing a real package source file MUST still change the rendered script hash.
        (src / "blood/demo/package.blood").write_text('Package { name: "demo", version: "0.2.0", entry: "demo.main" }\n', encoding="utf-8")
        self.assertNotEqual(after_cache, render())


if __name__ == "__main__":
    unittest.main()
