"""agent-limits: show and change the memory and core limits that all agent sessions share, and the move of the defaults file from 90- to 40-.

The command runs in scratch config, runtime and state folders with a stand-in systemctl, so the real group and the real settings are never touched. The stand-in
takes only this group's name, saves and applies like `set-property` does, and records every call. It cannot show what systemd itself does at a reload: that was
tried by hand on a private systemd. Run: python3 tests/t3-service/test_agent_limits.py
"""
import contextlib
import importlib.machinery
import importlib.util
import io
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
CPUS = os.cpu_count()
# As the real one (seen with systemd 262): a value goes to 50-<name>.conf, in bytes or in percent with two decimals, and to the "kernel" files. $GROUP is a scratch folder.
SYSTEMCTL = """#!/usr/bin/env python3
import os, sys
from pathlib import Path
args = sys.argv[2:]
with open(os.environ["CALLS"], "a") as calls:
    calls.write(" ".join(sys.argv[1:]) + "\\n")
group = Path(os.environ["GROUP"])
runtime = "--runtime" in args
args = [arg for arg in args if arg != "--runtime"]
if args[1] != "app-t3code.slice":
    sys.exit("wrong group: " + args[1])
if args[0] == "show":
    print("ControlGroup=" + ("/../../.." + str(group) if group.exists() else ""))   # the command reads /sys/fs/cgroup + this
    print("DropInPaths=" + os.environ.get("OUTSIDE", ""))
elif args[0] == "set-property":
    if os.environ.get("REFUSE"):
        sys.exit("Failed to set unit properties: no")
    saved = Path(os.environ["XDG_RUNTIME_DIR" if runtime else "XDG_CONFIG_HOME"], "systemd/user.control", args[1] + ".d")
    saved.mkdir(parents=True, exist_ok=True)
    for item in args[2:]:
        key, value = item.split("=")
        if key == "MemoryHigh":
            text = live = str(int(value[:-1]) * 1024 ** 3)
        else:
            text, live = ("%.2f%%" % float(value[:-1]), "%d 100000" % (int(value[:-1]) * 1000)) if value else ("", "max 100000")
        (saved / ("50-%s.conf" % key)).write_text("# written by systemctl\\n[Slice]\\n%s=%s\\n" % (key, text))
        if group.exists() and not os.environ.get("LOSE"):
            (group / {"MemoryHigh": "memory.high", "CPUQuota": "cpu.max"}[key]).write_text(live)
else:
    sys.exit("unexpected: " + args[0])
"""


def load():
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader = importlib.machinery.SourceFileLoader("agent_limits", str(COMMAND))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader("agent_limits", loader))
        loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = keep


class Stopped(BaseException):
    """The process ends here."""


BEFORE_A_DELETE = []   # what to do just before this process deletes a file (Python's own audit event); empty, except in the two tests that need it
sys.addaudithook(lambda event, args: BEFORE_A_DELETE[0]() if event == "os.remove" and BEFORE_A_DELETE else None)


@contextlib.contextmanager
def before_each_delete(action):
    BEFORE_A_DELETE.append(action)
    try:
        yield
    finally:
        BEFORE_A_DELETE.clear()


class Command(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.group, self.calls, self.config, self.run_dir = root / "group", root / "calls", root / "config", root / "run"
        self.saved, self.runtime = (d / "systemd/user.control" / DROPIN for d in (self.config, self.run_dir))
        self.user = self.config / "systemd/user" / DROPIN
        self.defaults = self.user / DEFAULTS.name
        for folder in (self.group, self.saved, self.runtime, self.user, root / "bin"):
            folder.mkdir(parents=True)
        shutil.copy(DEFAULTS, self.defaults)   # 12G, no core limit
        self.kernel(memory=12, used=2)
        (root / "bin/systemctl").write_text(SYSTEMCTL)
        (root / "bin/systemctl").chmod(0o755)
        self.log = root / "state/agent-ops/agent-limits.jsonl"
        self.env = {"PATH": "%s:/usr/bin:/bin" % (root / "bin"), "HOME": str(root / "home"), "XDG_CONFIG_HOME": str(self.config), "XDG_RUNTIME_DIR": str(self.run_dir),
                    "XDG_STATE_HOME": str(root / "state"), "CALLS": str(self.calls), "GROUP": str(self.group), "T3CODE_THREAD_ID": "thread-1"}
        self.addCleanup(self.use_environment, dict(os.environ))

    def use_environment(self, values):
        os.environ.clear()
        os.environ.update(values)

    def kernel(self, memory, used):
        (self.group / "memory.high").write_text(str(memory * GIB))
        (self.group / "memory.current").write_text(str(used * GIB))
        (self.group / "cpu.max").write_text("max 100000")

    def write(self, path, *lines, section="[Slice]"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join([section, *lines, ""]))
        return path

    def run_it(self, *args, code=0, **env):
        """The command in this process: what it printed."""
        out = io.StringIO()
        self.use_environment({**self.env, **env})
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            got = self.m.main(list(args))
        self.assertEqual(got, code, out.getvalue())
        return out.getvalue()

    def rows(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def writes(self):
        return [line for line in self.calls.read_text().splitlines() if " set-property " in line]

    def snapshot(self):
        return {str(p): p.read_text() for d in (self.config, self.run_dir / "systemd", self.group) for p in d.rglob("*") if p.is_file()}

    # Changes.

    def test_a_memory_change_is_live_and_saved_with_one_write_and_restarts_nothing(self):
        out = self.run_it("memory", "11G")
        self.assertIn("memory  now 11G, 2G in use; saved 11G (set on this computer)", out)
        self.assertNotIn("warning", out)
        self.assertEqual((self.group / "memory.high").read_text(), str(11 * GIB))
        self.assertIn("MemoryHigh=%d\n" % (11 * GIB), (self.saved / "50-MemoryHigh.conf").read_text())
        self.assertEqual(self.writes(), ["--user set-property app-t3code.slice MemoryHigh=11G"])   # not --runtime: that is gone after a reboot
        self.assertEqual({line.split()[1] for line in self.calls.read_text().splitlines()}, {"show", "set-property"})   # no reload, no restart
        row, = self.rows()
        self.assertEqual([row[k] for k in ("action", "asked", "old", "new", "thread", "outcome")],
                         ["memory", "memory 11G", {"memory": "12G"}, {"memory": "11G"}, "t3:thread-1", "done"])

    def test_cores_can_be_set_and_switched_off(self):
        self.assertIn("cores   now 1 of %d; saved 1 of %d (set on this computer)" % (CPUS, CPUS), self.run_it("cores", "1"))
        self.assertEqual((self.group / "cpu.max").read_text(), "100000 100000")
        self.assertIn("cores   now no limit; saved no limit (set on this computer)", self.run_it("cores", "off"))
        self.assertEqual((self.group / "cpu.max").read_text(), "max 100000")

    def test_with_no_session_running_the_value_is_saved(self):
        shutil.rmtree(self.group)
        self.assertIn("now not running; saved 1 of %d" % CPUS, self.run_it("cores", "1"))

    def test_a_change_that_another_file_undoes_is_not_done(self):
        own = self.write(self.user / "95-own.conf", "MemoryHigh=13G")
        out = self.run_it("memory", "11G", code=1)
        self.assertIn("memory should be 11G, but it is 13G after a reboot (%s) and 13G at the next reload (%s)" % (own, own), out)
        self.assertEqual((self.rows()[-1]["outcome"], self.rows()[-1]["exit"]), ("failed", 1))

    def test_a_change_the_kernel_does_not_show_is_not_done(self):
        self.assertIn("memory should be 11G, but it is 12G now (the kernel's number)", self.run_it("memory", "11G", code=1, LOSE="1"))

    def test_when_systemd_refuses_it_says_so_and_logs_a_failure(self):
        before = self.snapshot()
        self.assertIn("Failed to set unit properties: no", self.run_it("memory", "11G", code=1, REFUSE="1"))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.rows()[-1]["outcome"], "failed")

    # Back to the defaults.

    def test_defaults_applies_them_and_leaves_no_file_that_would_beat_a_later_default(self):
        self.write(self.runtime / "50-CPUWeight.conf", "CPUWeight=10")   # T3's own
        self.write(self.runtime / "50-MemoryHigh.conf", "MemoryHigh=17G")
        self.run_it("memory", "11G")
        self.run_it("cores", "1")
        out = self.run_it("defaults")
        self.assertIn("memory  now 12G, 2G in use; saved 12G (the default, in 40-agent-fence.conf)", out)
        self.assertIn("cores   now no limit; saved no limit (no file sets it)", out)
        self.assertNotIn("warning", out)
        self.assertEqual((list(self.saved.iterdir()), [p.name for p in self.runtime.iterdir()], self.defaults.exists()), ([], ["50-CPUWeight.conf"], True))

    def test_defaults_come_only_from_the_managed_file_and_never_mean_no_limit(self):
        self.run_it("memory", "11G")
        self.write(self.user / "35-own.conf", "MemoryHigh=13G")
        for name, text in (("missing", None), ("no memory", "[Slice]\nCPUWeight=10\n"), ("another section", "[Unit]\nMemoryHigh=12G\n"), ("no limit", "[Slice]\nMemoryHigh=infinity\n"),
                           ("unreadable", "[Slice]\nMemoryHigh=lots\n")):
            with self.subTest(name):
                self.defaults.unlink() if text is None else self.defaults.write_text(text)
                before = self.snapshot()
                self.assertIn("Put it back with: dotfiles-apply %s" % self.defaults, self.run_it("defaults", code=2))
                self.assertEqual(self.snapshot(), before)

    def test_defaults_stopped_at_any_delete_never_brings_an_older_value_and_can_be_finished(self):
        sources = (self.saved, self.runtime)
        for stop_at in range(1, 5):
            with self.subTest(stop_at=stop_at):
                self.write(self.runtime / "50-MemoryHigh.conf", "MemoryHigh=17G")   # older, temporary
                self.run_it("memory", "11G")
                self.run_it("cores", "1")
                left = [stop_at]

                def stop():
                    left[0] -= 1
                    if not left[0]:
                        raise Stopped
                with before_each_delete(stop), self.assertRaises(Stopped):
                    self.run_it("defaults")
                kept = [(folder / "50-MemoryHigh.conf").read_text() for folder in sources if (folder / "50-MemoryHigh.conf").exists()]
                first = kept[0] if kept else "the default file"   # what a reload would bring
                self.assertIn(first.split("MemoryHigh=")[-1].strip(), (str(11 * GIB), str(12 * GIB), "the default file"))
                if (self.saved / "50-MemoryHigh.conf").exists():   # a lasting copy of the default would beat a later default
                    self.assertIn(str(11 * GIB), (self.saved / "50-MemoryHigh.conf").read_text())
                self.run_it("defaults")
                self.assertEqual([list(folder.glob("50-*")) for folder in sources], [[], []])

    def test_a_second_caller_waits_so_its_change_is_not_deleted(self):
        second = []

        def call_again():
            if not second:   # halfway through `defaults`: another caller sets the cores, and gets time to finish if nothing holds it
                second.append(subprocess.Popen([sys.executable, "-B", str(COMMAND), "cores", "1"], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True))
                with contextlib.suppress(subprocess.TimeoutExpired):
                    second[0].wait(timeout=2)
        with before_each_delete(call_again):
            self.run_it("defaults")
        out, _ = second[0].communicate(timeout=60)
        self.assertEqual(second[0].returncode, 0, out)
        self.assertEqual((self.group / "cpu.max").read_text(), "100000 100000")
        self.assertTrue((self.saved / "50-CPUQuota.conf").exists(), "the first caller deleted the second one's change")

    # What it shows.

    def test_a_temporary_file_that_hides_a_saved_one_names_the_file_that_wins(self):
        self.write(self.user / "95-own.conf", "MemoryHigh=13G")
        self.write(self.runtime / "95-own.conf", "CPUWeight=10")   # same name, stronger folder: a reload does not read the other one
        self.kernel(memory=13, used=2)
        out = self.run_it()
        self.assertIn("at the next reload memory becomes 12G (%s), not the saved 13G" % self.defaults, out)
        self.assertNotIn("delete", out)
        self.defaults.unlink()
        self.assertIn("at the next reload memory becomes no limit (no file sets it), not the saved 13G", self.run_it())

    def test_only_the_slice_section_counts_and_a_file_from_elsewhere_is_named(self):
        self.write(self.user / "95-own.conf", "MemoryHigh=13G", section="[Unit]")
        self.write(self.user / "96-own.conf", "# MemoryHigh=14G", "; MemoryHigh=14G")
        out = self.run_it(OUTSIDE="%s /etc/systemd/user/slice.d/10-all.conf" % self.defaults)
        self.assertIn("saved 12G (the default, in 40-agent-fence.conf)", out)
        self.assertEqual([line for line in out.splitlines() if "warning" in line],
                         ["warning: /etc/systemd/user/slice.d/10-all.conf may also change these limits; it is not counted here."])

    def test_a_live_value_that_is_not_the_saved_one_is_a_warning(self):
        self.kernel(memory=11, used=2)
        self.assertIn("warning: memory is 11G now, but becomes 12G at the next reload or reboot (%s)." % self.defaults, self.run_it())

    def test_a_missing_kernel_file_is_unknown_and_not_a_stopped_group(self):
        (self.group / "cpu.max").unlink()
        out = self.run_it()
        self.assertIn("memory  now 12G", out)
        self.assertIn("cores   now unknown", out)

    def test_the_memory_guard_is_named_only_at_or_below_what_is_in_use(self):
        for used, named in ((12, True), (11, True), (10, False)):
            with self.subTest(used=used):
                self.kernel(memory=12, used=used)
                self.assertEqual("systemd-oomd" in self.run_it("memory", "11G"), named)

    # Bounds, refusals and the log.

    def test_the_bounds(self):
        ram, wanted_by = 33434894336, self.m.wanted_by   # 31.1 GiB
        for what, text, want in (("memory", "10G", ("10G", 10 * GIB)), ("memory", "31g", ("31G", 31 * GIB)), ("cores", "1", ("100%", 1)), ("cores", "8", ("800%", 8)),
                                 ("cores", "off", ("", None))):
            with self.subTest(what=what, text=text):
                self.assertEqual(wanted_by(what, text, ram, 8), want)
        for what, text in (("memory", "9G"), ("memory", "32G"), ("memory", "16"), ("memory", "16.5G"), ("memory", "off"), ("memory", "-16G"), ("memory", ""),
                           ("cores", "0"), ("cores", "9"), ("cores", "2.5"), ("cores", "-1"), ("cores", "all"), ("cores", "")):
            with self.subTest(what=what, text=text), self.assertRaises(self.m.Refused):
                wanted_by(what, text, ram, 8)

    def test_the_example_in_a_refusal_works_on_that_computer(self):
        for what, ram, cpus in (("memory", 12, 8), ("memory", 31, 8), ("cores", 31, 2), ("cores", 31, 8)):
            with self.subTest(what=what, ram=ram, cpus=cpus):
                with self.assertRaises(self.m.Refused) as refused:
                    self.m.wanted_by(what, "bad", ram * GIB, cpus)
                self.m.wanted_by(*str(refused.exception).split("agent-limits ")[1].split(), ram * GIB, cpus)
        with self.assertRaisesRegex(self.m.Refused, "cannot be set here"):
            self.m.wanted_by("memory", "10G", 8 * GIB, 8)

    def test_a_refusal_is_one_line_changes_nothing_and_is_logged(self):
        """The real command, started as a person starts it."""
        before, asked = self.snapshot(), (("memory", "1G"), ("cores", "0"), ("cores",), ("speed", "4"), ("defaults", "now"))
        for args in asked:
            with self.subTest(args=args):
                done = subprocess.run([sys.executable, "-B", str(COMMAND), *args], env=self.env, capture_output=True, text=True, timeout=60)
                self.assertEqual((done.returncode, done.stdout, done.stderr.count("\n")), (2, "", 1), done.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.calls.exists())
        self.assertEqual([(row["asked"], row["outcome"]) for row in self.rows()], [(" ".join(args), "refused") for args in asked])

    def test_each_run_adds_one_line_with_its_own_id_what_it_printed_and_the_three_values(self):
        self.write(self.runtime / "95-own.conf", "MemoryHigh=13G")
        printed = [self.run_it("--help"), self.run_it(), self.run_it("memory", "11G", code=1), self.run_it("memory", "1G", code=2)]
        rows = self.rows()
        self.assertEqual([row["action"] for row in rows], ["help", "show", "memory", "memory"])
        self.assertEqual(len({row["id"] for row in rows}), 4)
        self.assertEqual(["\n".join(row["printed"]) + "\n" for row in rows], printed)
        self.assertIn("warning", printed[1])
        self.assertEqual([rows[2][k]["memory"] for k in ("live", "saved", "at_reload")], ["11G", "11G", "13G"])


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
            own = {live / "95-own.conf": "[Slice]\nMemoryHigh=13G\n", saved: "[Slice]\nMemoryHigh=14G\n"}   # not the default, so a value that was replaced shows
            for path, text in {live / "90-agent-fence.conf": "[Slice]\nMemoryHigh=12G\n", **own}.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            (root / "c.yaml").write_text("data:\n  profile: personal\n")
            env = source_tree.chezmoi_env(home, **{"XDG_%s_HOME" % k: str(root / k) for k in ("CONFIG", "CACHE", "STATE", "DATA")})
            done = subprocess.run(["chezmoi", "--source", str(src), "--config", str(root / "c.yaml"), "--destination", str(home), "--persistent-state",
                                   str(root / "state.boltdb"), "--no-tty", "apply"], env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
            old_goes = {"90-agent-fence.conf"} if sys.platform == "linux" else set()   # the Mac never had the file, so its apply has nothing to remove
            self.assertEqual({p.name for p in live.iterdir()}, {"40-agent-fence.conf", "90-agent-fence.conf", "95-own.conf"} - old_goes)
            self.assertEqual({path: path.read_text() for path in own}, own)
            self.assertEqual((live / DEFAULTS.name).read_bytes(), DEFAULTS.read_bytes())


if __name__ == "__main__":
    unittest.main()
