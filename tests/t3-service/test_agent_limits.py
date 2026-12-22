"""agent-limits: show and change the memory and core limits that all agent sessions share, and the move of the defaults file from 90- to 40-.

The rules (bounds, which drop-in wins, what is reported) are tested in this process. The command itself runs in a scratch HOME and XDG folders, with a stand-in
systemctl that saves and applies like `set-property` does and records every call, so the real group and the real settings are never touched.
Run: python3 tests/t3-service/test_agent_limits.py
"""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import source_tree  # noqa: E402

COMMAND = ROOT / "dot_local/bin/executable_agent-limits"
DROPIN = "app-t3code.slice.d"
DEFAULTS = ROOT / "dot_config/systemd/user" / DROPIN / "40-agent-fence.conf"
GIB = 1024 ** 3
# Saves each value in the 50- file and changes the "kernel" files, as the real set-property does (seen with systemd 262). $GROUP is a scratch folder.
SYSTEMCTL = '''#!/usr/bin/env python3
import os, sys
from pathlib import Path
args = sys.argv[2:]
with open(os.environ["CALLS"], "a") as calls:
    calls.write(" ".join(sys.argv[1:]) + "\\n")
group = Path(os.environ["GROUP"])
if args[0] == "show":
    print("/../../.." + str(group) if group.exists() else "")   # the command reads /sys/fs/cgroup + this
elif args[0] == "set-property":
    if os.environ.get("REFUSE"):
        sys.exit("Failed to set unit properties: no")
    saved = Path(os.environ["XDG_CONFIG_HOME"], "systemd/user.control", args[1] + ".d")
    saved.mkdir(parents=True, exist_ok=True)
    for item in args[2:]:
        key, value = item.split("=")
        (saved / ("50-%s.conf" % key)).write_text("# written by systemctl\\n[Slice]\\n%s=%s\\n" % (key, value))
        if group.exists() and key == "MemoryHigh":
            (group / "memory.high").write_text("max" if value == "infinity" else str(int(value[:-1]) * 1024 ** 3))
        elif group.exists():
            (group / "cpu.max").write_text("%s 100000" % (int(value[:-1]) * 1000 if value else "max"))
else:
    sys.exit("unexpected: " + args[0])
'''


def load():
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader = importlib.machinery.SourceFileLoader("agent_limits", str(COMMAND))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader("agent_limits", loader))
        loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = keep


class Rules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load()

    def test_the_later_name_wins_and_a_stronger_folder_hides_the_same_name(self):
        default, saved, old = "[Slice]\n# MemoryHigh=1G\nMemoryHigh=16G\nCPUQuota=400%\n", "[Slice]\nMemoryHigh=14G\n", "[Slice]\nMemoryHigh=12G\n"
        win = self.m.winning
        self.assertEqual(win([("user", {"40-a.conf": default})]), {"MemoryHigh": ("16G", "user/40-a.conf"), "CPUQuota": ("400%", "user/40-a.conf")})
        self.assertEqual(win([("user.control", {"50-m.conf": saved}), ("user", {"40-a.conf": default})])["MemoryHigh"], ("14G", "user.control/50-m.conf"))
        self.assertEqual(win([("user.control", {"50-m.conf": saved}), ("user", {"40-a.conf": default, "90-a.conf": old})])["MemoryHigh"], ("12G", "user/90-a.conf"))
        self.assertEqual(win([("user.control", {"50-m.conf": saved}), ("user", {"50-m.conf": old})])["MemoryHigh"], ("14G", "user.control/50-m.conf"))

    def test_values_read_the_same_from_systemd_and_from_the_kernel(self):
        m = self.m
        self.assertEqual({m.read_memory(t) for t in ("16G", "16384M", "17179869184")}, {16 * GIB})
        self.assertEqual({m.read_memory(t) for t in ("", "infinity", "max")}, {None})
        self.assertEqual((m.read_quota("400%"), m.read_quota("300.00%"), m.read_quota("")), (4, 3, None))
        self.assertEqual((m.read_cpu_max("400000 100000"), m.read_cpu_max("max 100000")), (4, None))
        self.assertEqual((m.read_memory("50%"), m.read_quota("lots")), ("50%", "lots"))   # edited by hand: shown as it is

    def test_the_bounds(self):
        ram = 33434894336   # 31.1 GiB
        for what, text, want in (("memory", "10G", "MemoryHigh=10G"), ("memory", "31g", "MemoryHigh=31G"), ("cores", "1", "CPUQuota=100%"),
                                 ("cores", "8", "CPUQuota=800%"), ("cores", "off", "CPUQuota=")):
            with self.subTest(what=what, text=text):
                self.assertEqual(self.m.setting(what, text, ram, 8), want)
        for what, text in (("memory", "9G"), ("memory", "32G"), ("memory", "16"), ("memory", "16.5G"), ("memory", "off"), ("memory", "-16G"), ("memory", ""),
                           ("cores", "0"), ("cores", "9"), ("cores", "2.5"), ("cores", "-1"), ("cores", "all"), ("cores", "")):
            with self.subTest(what=what, text=text), self.assertRaises(self.m.Refused) as refused:
                self.m.setting(what, text, ram, 8)
            self.assertNotIn("\n", str(refused.exception))

    def test_it_warns_for_each_limit_that_is_not_the_saved_one(self):
        found = {"MemoryHigh": ("16G", "c/user/x/40-a.conf"), "CPUQuota": ("300%", "c/user.control/x/50-CPUQuota.conf")}
        report, limits = self.m.report, self.m.Limits
        same = report(limits(16 * GIB, 3.0), 5 * GIB, found, found, 8)
        self.assertEqual(same[1:], ["  memory  now 16G, 5G in use; saved 16G (the default, in 40-a.conf)", "  cores   now 3 of 8; saved 3 of 8 (set on this computer)"])
        other = report(limits(14 * GIB, None), 5 * GIB, found, found, 8)[3:]
        self.assertEqual([line.split(",")[0] for line in other], ["warning: memory is 14G now", "warning: cores is no limit now"])
        self.assertEqual(report(None, None, found, found, 8)[1:], ["  memory  now not running; saved 16G (the default, in 40-a.conf)",
                                                                  "  cores   now not running; saved 3 of 8 (set on this computer)"])

    def test_it_names_a_temporary_file_that_beats_the_saved_value_at_a_reload(self):
        found = {"MemoryHigh": ("14G", "c/user.control/x/50-MemoryHigh.conf")}
        for value, warned in (("16G", True), ("14336M", False)):   # 14336M is 14G
            lines = self.m.report(self.m.Limits(14 * GIB, None), GIB, found, {"MemoryHigh": (value, "/run/x/99-own.conf")}, 8)[3:]
            with self.subTest(value=value):
                self.assertEqual([line.split(" at each")[0] for line in lines], ["warning: /run/x/99-own.conf sets memory to 16G"] if warned else [])

    def test_the_memory_guard_is_named_only_at_or_below_what_is_in_use(self):
        warn = self.m.pressure_warning
        self.assertIn("systemd-oomd", warn(12 * GIB, 13 * GIB))
        self.assertIn("systemd-oomd", warn(12 * GIB, 12 * GIB))
        self.assertEqual([warn(14 * GIB, 13 * GIB), warn(None, 13 * GIB), warn(12 * GIB, None)], [None] * 3)


class Command(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.group, self.calls, self.config, self.run_dir = root / "group", root / "calls", root / "config", root / "run"
        self.saved, self.runtime = (d / "systemd/user.control" / DROPIN for d in (self.config, self.run_dir))
        self.defaults = self.config / "systemd/user" / DROPIN / DEFAULTS.name
        for folder in (self.group, self.runtime, self.defaults.parent, root / "bin"):
            folder.mkdir(parents=True)
        self.defaults.write_text("[Slice]\nMemoryHigh=11G\nCPUWeight=10\n")
        self.kernel(memory=11, used=2)
        (root / "bin/systemctl").write_text(SYSTEMCTL)
        (root / "bin/systemctl").chmod(0o755)
        self.log = root / "state/agent-ops/agent-limits.jsonl"
        self.env = {"PATH": "%s:/usr/bin:/bin" % (root / "bin"), "HOME": str(root / "home"), "XDG_CONFIG_HOME": str(self.config), "XDG_RUNTIME_DIR": str(self.run_dir),
                    "XDG_STATE_HOME": str(root / "state"), "CALLS": str(self.calls), "GROUP": str(self.group), "T3CODE_THREAD_ID": "thread-1"}

    def kernel(self, memory, used):
        (self.group / "memory.high").write_text(str(memory * GIB))
        (self.group / "memory.current").write_text(str(used * GIB))
        (self.group / "cpu.max").write_text("max 100000")

    def run_it(self, *args, code=0, **env):
        done = subprocess.run([sys.executable, "-B", str(COMMAND), *args], env={**self.env, **env}, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def rows(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def snapshot(self):
        return {str(p): p.read_text() for d in (self.config, self.run_dir, self.group) for p in d.rglob("*") if p.is_file()}

    def test_a_change_is_live_saved_logged_and_restarts_nothing(self):
        out = self.run_it("cores", "1")
        self.assertIn("cores   now 1 of", out)
        self.assertNotIn("warning", out)
        self.assertEqual((self.group / "cpu.max").read_text(), "100000 100000")
        self.assertIn("CPUQuota=100%", (self.saved / "50-CPUQuota.conf").read_text())
        self.assertEqual({line.split()[1] for line in self.calls.read_text().splitlines()}, {"show", "set-property"})   # no reload, no restart
        self.assertNotIn("--runtime", self.calls.read_text())   # a runtime value is gone after a reboot
        row, = self.rows()
        self.assertEqual([row[k] for k in ("action", "old", "new", "thread", "outcome")],
                         ["cores", {"memory": "11G", "cores": "no limit"}, {"memory": "11G", "cores": "1"}, "t3:thread-1", "done"])

    def test_a_bad_value_is_one_line_and_changes_nothing(self):
        before = self.snapshot()
        for args in (("memory", "1G"), ("cores", "0"), ("cores",), ("speed", "4"), ("defaults", "now")):
            with self.subTest(args=args):
                self.assertEqual(self.run_it(*args, code=2).count("\n"), 1)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.calls.exists())
        self.assertEqual({row["outcome"] for row in self.rows()}, {"refused"})

    def test_when_systemd_refuses_it_says_so_and_logs_a_failure(self):
        before = self.snapshot()
        self.assertIn("no", self.run_it("cores", "1", code=1, REFUSE="1"))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.rows()[-1]["outcome"], "failed")

    def test_defaults_applies_them_and_leaves_no_file_that_would_beat_a_later_default(self):
        (self.runtime / "50-CPUWeight.conf").write_text("[Slice]\nCPUWeight=10\n")   # T3's own
        (self.runtime / "50-MemoryHigh.conf").write_text("[Slice]\nMemoryHigh=17G\n")
        self.run_it("cores", "1")
        self.kernel(memory=17, used=2)
        out = self.run_it("defaults")
        self.assertIn("memory  now 11G, 2G in use; saved 11G (the default, in 40-agent-fence.conf)", out)
        self.assertIn("cores   now no limit; saved no limit (nothing sets it)", out)
        self.assertNotIn("warning", out)
        self.assertEqual((list(self.saved.iterdir()), [p.name for p in self.runtime.iterdir()], self.defaults.exists()), ([], ["50-CPUWeight.conf"], True))

    def test_a_memory_limit_under_what_is_in_use_warns_about_the_memory_guard(self):
        self.kernel(memory=11, used=11)
        self.assertIn("systemd-oomd", self.run_it("memory", "10G"))

    def test_it_reads_the_temporary_drop_ins_too(self):
        own = self.run_dir / "systemd/user" / DROPIN / "99-own.conf"
        own.parent.mkdir(parents=True)
        own.write_text("[Slice]\nMemoryHigh=16G\n")
        self.assertIn("warning: %s sets memory to 16G" % own, self.run_it())

    def test_with_no_session_running_the_value_is_saved(self):
        shutil.rmtree(self.group)
        self.assertIn("now not running; saved 1 of", self.run_it("cores", "1"))


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is required")
class Apply(unittest.TestCase):
    def test_an_apply_swaps_the_old_defaults_file_for_the_new_one_and_leaves_saved_limits_alone(self):
        """A real apply into a scratch HOME, from a source that holds only the defaults file and .chezmoiremove."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, home = root / "src", root / "home"
            new = src / "dot_config/systemd/user" / DROPIN / DEFAULTS.name
            new.parent.mkdir(parents=True)
            shutil.copy(DEFAULTS, new)
            shutil.copy(ROOT / ".chezmoiremove", src)
            live, saved = home / ".config/systemd/user" / DROPIN, home / ".config/systemd/user.control" / DROPIN / "50-MemoryHigh.conf"
            for path in (live / "90-agent-fence.conf", live / "95-own.conf", saved):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("[Slice]\nMemoryHigh=12G\n")
            (root / "c.yaml").write_text("data:\n  profile: personal\n")
            env = source_tree.chezmoi_env(home, **{"XDG_%s_HOME" % k: str(root / k) for k in ("CONFIG", "CACHE", "STATE", "DATA")})
            done = subprocess.run(["chezmoi", "--source", str(src), "--config", str(root / "c.yaml"), "--destination", str(home), "--persistent-state",
                                   str(root / "state.boltdb"), "--no-tty", "apply"], env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
            old_goes = {"90-agent-fence.conf"} if sys.platform == "linux" else set()   # the Mac never had the file, so its apply has nothing to remove
            self.assertEqual({p.name for p in live.iterdir()}, {"40-agent-fence.conf", "90-agent-fence.conf", "95-own.conf"} - old_goes)
            self.assertTrue(saved.exists())


if __name__ == "__main__":
    unittest.main()
