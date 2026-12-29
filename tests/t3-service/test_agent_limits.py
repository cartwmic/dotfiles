"""agent-limits: show and change the memory and core limits that all agent sessions share, the mark on T3's server and the shared Codex process, and the move of the defaults file from 90- to 40-.

The rules (what a file sets, which file wins, bounds, wording) are tested as plain tables. The command runs in scratch config, runtime and state folders with a stand-in systemctl, so the real group and the real settings are never touched. The stand-in
takes only this group's name, saves and applies like `set-property` does, and records every call. It cannot show what systemd itself does at a reload: that was
tried by hand on a private systemd. Run: python3 tests/t3-service/test_agent_limits.py
"""
import contextlib
import fcntl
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
import fcntl, os, sys
from pathlib import Path
args = sys.argv[2:]
with open(os.environ["CALLS"], "a") as calls, open(Path(os.environ["XDG_RUNTIME_DIR"], "agent-limits.lock"), "a") as lock:
    calls.write(" ".join(sys.argv[1:]) + "\\n")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        calls.write("the caller did not hold the lock\\n")
    except BlockingIOError:
        pass
group = Path(os.environ["GROUP"])
runtime = "--runtime" in args
args = [arg for arg in args if arg != "--runtime"]
if args[1] != "app-t3code.slice":
    sys.exit("wrong group: " + args[1])
if args[0] == "show" and os.environ.get("THEN_SILENT") and " set-property " in Path(os.environ["CALLS"]).read_text():
    sys.exit("Failed to get properties: no answer")
elif args[0] == "show":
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
# For the mark. $UNITS is a file with {unit: {property: value}}; it answers `show` for the units that match the names asked for, as systemd 262 does. With RELOAD_AFTER set, a
# systemd reload comes just before that call and takes the mark off every group whose settings do not set it.
MARK_SYSTEMCTL = """#!/usr/bin/env python3
import fnmatch, json, os, sys
from pathlib import Path
calls = Path(os.environ["CALLS"])
with open(calls, "a") as out:
    out.write(" ".join(sys.argv[1:]) + "\\n")
units = json.loads(Path(os.environ["UNITS"]).read_text())
if sys.argv[2] != "show":
    sys.exit("unexpected: " + sys.argv[2])
if len(calls.read_text().splitlines()) == int(os.environ.get("RELOAD_AFTER", 0)):
    for unit in units.values():
        folder = "/sys/fs/cgroup" + unit["ControlGroup"]
        if unit["ManagedOOMPreference"] == "none" and "user.oomd_avoid" in os.listxattr(folder):
            os.removexattr(folder, "user.oomd_avoid")
names = [arg for arg in sys.argv[3:] if not arg.startswith("--")]
found = {name: unit for name, unit in units.items() if any(fnmatch.fnmatchcase(name, asked) for asked in names)}
print("\\n\\n".join("\\n".join("%s=%s" % pair for pair in {"Id": name, **unit}.items()) for name, unit in found.items()))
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


M = load()


def view(live, used=2 * GIB, saved=(), run_control=(), user=(), run_user=(), others=()):
    """What the command sees: a dict {file name: text in [Slice]} for each of the four folders."""
    folders = [(where + "/x.d", {name: "[Slice]\n" + text for name, text in dict(files).items()})
               for where, files in (("c/user.control", saved), ("/run/user.control", run_control), ("c/user", user), ("/run/user", run_user))]
    return M.View(live and {"memory": live[0], "cores": live[1]}, used, folders, list(others))


class Rules(unittest.TestCase):
    """No files, no processes."""
    m = M
    PATH = "c/user/x.d/40-agent-fence.conf"
    DEFAULT = {"40-agent-fence.conf": "MemoryHigh=12G"}

    def test_what_a_file_sets(self):
        for text, want in (("[Slice]\nMemoryHigh=16G\nCPUQuota=400%\nCPUWeight=10\n", {"MemoryHigh": "16G", "CPUQuota": "400%"}), ("[Slice]\nMemoryHigh=16G\nMemoryHigh=14G\n", {"MemoryHigh": "14G"}),
                           ("[Slice]\n# MemoryHigh=1G\n ; MemoryHigh=2G\n", {}), ("[Unit]\nMemoryHigh=16G\n", {}), ("MemoryHigh=16G\n", {}), ("[Unit]\n[Slice]\n MemoryHigh = 16G \n", {"MemoryHigh": "16G"}),
                           ("[Slice]\nDescription=a \\\nMemoryHigh=16G\n", {}), ("[Slice]\nCPUQuota=\n", {"CPUQuota": ""}), ("", {})):
            with self.subTest(text=text):
                self.assertEqual(self.m.settings_in(text), want)

    def test_the_later_name_wins_and_a_stronger_folder_hides_the_same_name(self):
        default, saved, old = "[Slice]\n# MemoryHigh=1G\nMemoryHigh=16G\nCPUQuota=400%\n", "[Slice]\nMemoryHigh=14G\n", "[Slice]\nMemoryHigh=12G\n"
        win = self.m.winning
        self.assertEqual(win([("user", {"40-a.conf": default})]), {"MemoryHigh": ("16G", "user/40-a.conf"), "CPUQuota": ("400%", "user/40-a.conf")})
        self.assertEqual(win([("user.control", {"50-m.conf": saved}), ("user", {"40-a.conf": default})]), {"MemoryHigh": ("14G", "user.control/50-m.conf"), "CPUQuota": ("400%", "user/40-a.conf")})
        self.assertEqual(win([("user.control", {"50-m.conf": saved}), ("user", {"40-a.conf": default, "90-a.conf": old})])["MemoryHigh"], ("12G", "user/90-a.conf"))
        self.assertEqual(win([("user.control", {"50-m.conf": saved}), ("user", {"50-m.conf": old})])["MemoryHigh"], ("14G", "user.control/50-m.conf"))
        self.assertEqual(win([("user.control", {"50-m.conf": "[Slice]\n"}), ("user", {"50-m.conf": old})]), {})

    def test_the_ceiling_is_shown_and_a_limit_that_reaches_it_is_warned_about(self):
        for limit, ceiling, shown, warned in ((14, (16, 4), True, False), (16, (16, 4), True, True), (None, (16, 4), True, True), (14, (None, None), False, False)):
            with self.subTest(limit=limit, ceiling=ceiling):
                seen = view((limit and limit * GIB, 4.0))._replace(ceiling=tuple(g and g * GIB for g in ceiling))
                text = "\n".join(self.m.report(seen, 8))
                self.assertEqual("ceiling 16G of memory and 4G of swap" in text, shown)
                self.assertEqual("not below the ceiling of 16G" in text, warned)

    def test_values_read_the_same_from_systemd_and_from_the_kernel(self):
        m = self.m
        self.assertEqual({m.read_memory(t) for t in ("16G", "16384M", "17179869184")}, {16 * GIB})
        self.assertEqual({m.read_memory(t) for t in ("", "infinity", "max")}, {None})
        self.assertEqual((m.read_quota("400%"), m.read_quota("300.00%"), m.read_quota("")), (4, 3, None))
        self.assertEqual((m.read_cpu_max("400000 100000"), m.read_cpu_max("max 100000")), (4, None))
        self.assertEqual((m.read_memory("50%"), m.read_quota("lots")), ("50%", "lots"))   # edited by hand: shown as it is

    def test_the_bounds(self):
        ram, wanted_by = 33434894336, self.m.wanted_by   # 31.1 GiB
        for what, text, want in (("memory", "10G", ("10G", 10 * GIB)), ("memory", "31g", ("31G", 31 * GIB)), ("cores", "1", ("100%", 1)), ("cores", "8", ("800%", 8)),
                                 ("cores", "off", ("", None))):
            with self.subTest(what=what, text=text):
                self.assertEqual(wanted_by(what, text, ram, 8), want)
        for what, text in (("memory", "9G"), ("memory", "32G"), ("memory", "16"), ("memory", "16.5G"), ("memory", "off"), ("memory", "-16G"), ("memory", ""),
                           ("cores", "0"), ("cores", "9"), ("cores", "2.5"), ("cores", "-1"), ("cores", "all"), ("cores", ""), ("cores", "9" * 5000), ("memory", "9" * 5000 + "G")):
            with self.subTest(what=what, text=text), self.assertRaises(self.m.Refused) as refused:
                wanted_by(what, text, ram, 8)
            self.assertNotIn("\n", str(refused.exception))
            self.assertLess(len(str(refused.exception)), 200)

    def test_the_example_in_a_refusal_works_on_that_computer(self):
        for what, ram, cpus in (("memory", 12, 8), ("memory", 31, 8), ("cores", 31, 2), ("cores", 31, 8)):
            with self.subTest(what=what, ram=ram, cpus=cpus):
                with self.assertRaises(self.m.Refused) as refused:
                    self.m.wanted_by(what, "bad", ram * GIB, cpus)
                self.m.wanted_by(*str(refused.exception).split("agent-limits ")[1].split(), ram * GIB, cpus)
        with self.assertRaisesRegex(self.m.Refused, "cannot be set here"):
            self.m.wanted_by("memory", "10G", 8 * GIB, 8)

    def test_the_report(self):
        saved, elsewhere = {"50-CPUQuota.conf": "CPUQuota=300%"}, "warning: /e/a.conf also sets CPUQuota and may win at a reload; it is not counted here."
        memory, cores = "  memory  now 12G, 2G in use; saved 12G (the default, in 40-agent-fence.conf)", "  cores   now 3 of 8; saved 3 of 8 (set on this computer)"
        for name, seen, want in (
                ("all the same", view((12 * GIB, 3.0), saved=saved, user=self.DEFAULT), [memory, cores]),
                ("the same in other units", view((12 * GIB, 3.0), saved=saved, user={"40-agent-fence.conf": "MemoryHigh=12288M"}), [memory, cores]),
                ("not running", view(None, None, saved=saved, user=self.DEFAULT), [memory.replace("12G, 2G in use", "not running", 1), cores.replace("3 of 8", "not running", 1)]),
                ("both limits differ", view((14 * GIB, None), saved=saved, user=self.DEFAULT),
                 [memory.replace("12G", "14G", 1), cores.replace("3 of 8", "no limit", 1), "warning: memory is 14G now, but becomes 12G at the next reload or reboot (%s)." % self.PATH,
                  "warning: cores is no limit now, but becomes 3 of 8 at the next reload or reboot (c/user.control/x.d/50-CPUQuota.conf)."]),
                ("a temporary file wins", view((12 * GIB, 3.0), saved=saved, user=self.DEFAULT, run_user={"99-own.conf": "MemoryHigh=16G"}),
                 [memory, cores, "warning: at the next reload memory becomes 16G (/run/user/x.d/99-own.conf), not the saved 12G. A temporary file under /run causes this; it is gone after a reboot."]),
                ("a temporary file says the same", view((12 * GIB, 3.0), saved=saved, user=self.DEFAULT, run_user={"99-own.conf": "MemoryHigh=12288M"}), [memory, cores]),
                ("a file from elsewhere", view((12 * GIB, 3.0), saved=saved, user=self.DEFAULT, others=[("/e/a.conf", "CPUQuota")]), [memory, cores, elsewhere]),
                ("a file from elsewhere has won: no guess about a reload", view((12 * GIB, 2.0), saved=saved, user=self.DEFAULT, others=[("/e/a.conf", "CPUQuota")]),
                 [memory, cores.replace("3 of 8", "2 of 8", 1), elsewhere]),
                ("one file from elsewhere has won twice", view((14 * GIB, 2.0), saved=saved, user=self.DEFAULT, others=[("/e/a.conf", "MemoryHigh"), ("/e/a.conf", "CPUQuota")]),
                 [memory.replace("12G", "14G", 1), cores.replace("3 of 8", "2 of 8", 1), elsewhere.replace("CPUQuota", "MemoryHigh"), elsewhere])):
            with self.subTest(name):
                self.assertEqual(self.m.report(seen, 8)[1:], want)

    def test_what_is_not_kept(self):
        saved, own = {"50-MemoryHigh.conf": "MemoryHigh=11G", "50-CPUQuota.conf": "CPUQuota=100%"}, {"95-own.conf": "MemoryHigh=13G"}
        both, at_boot = {"memory": ("11G", 11 * GIB), "cores": ("100%", 1.0)}, "13G after a reboot (c/user/x.d/95-own.conf)"
        for name, seen, want in (
                ("kept", view((11 * GIB, 1.0), saved=saved), []),
                ("kept, not running", view(None, saved=saved), []),
                ("both not live", view((12 * GIB, None), saved=saved), ["memory should be 11G, but it is 12G now (the kernel's number)", "cores should be 1, but it is no limit now (the kernel's number)"]),
                ("the kernel does not say", view((11 * GIB, M.UNKNOWN), saved=saved), ["cores should be 1, but it is unknown now (the kernel's number)"]),
                ("a lasting file wins", view(None, saved=saved, user=own), ["memory should be 11G, but it is %s and 13G at the next reload (c/user/x.d/95-own.conf)" % at_boot]),
                ("a temporary file wins", view(None, saved=saved, run_user=own), ["memory should be 11G, but it is 13G at the next reload (/run/user/x.d/95-own.conf)"]),
                ("only until a reboot", view(None, saved=saved, user=own, run_control={"95-own.conf": ""}), ["memory should be 11G, but it is %s" % at_boot]),
                ("a file from elsewhere", view((11 * GIB, 1.0), saved=saved, others=[("/e/a.conf", "CPUQuota")]), ["/e/a.conf also sets CPUQuota, so it is not sure that 1 is kept"])):
            with self.subTest(name):
                self.assertEqual(self.m.not_kept(seen, both), want)
        self.assertEqual(self.m.not_kept(view((11 * GIB, 1.0), saved=saved, others=[("/e/a.conf", "CPUQuota")]), {"memory": both["memory"]}), [])   # not the limit that was changed

    def test_defaults_are_only_what_the_managed_file_brings_once_the_saved_values_are_gone(self):
        saved, no_cores = {"50-MemoryHigh.conf": "MemoryHigh=11G", "50-CPUQuota.conf": "CPUQuota=100%"}, {"memory": ("12G", 12 * GIB), "cores": ("", None)}
        for name, seen, want in (("alone", view(None, user=self.DEFAULT), no_cores), ("with saved values", view(None, saved=saved, run_control=saved, user=self.DEFAULT), no_cores),
                                 ("an earlier file that loses", view(None, user={**self.DEFAULT, "35-own.conf": "MemoryHigh=17G"}), no_cores),
                                 ("with a core limit", view(None, user={"40-agent-fence.conf": "MemoryHigh=12G\nCPUQuota=400%"}), {"memory": ("12G", 12 * GIB), "cores": ("400%", 4.0)})):
            with self.subTest(name):
                self.assertEqual(self.m.wanted_by_defaults(seen, self.PATH), want)
        for name, files, named in (
                ("no limit behind the saved value", {"user": {**self.DEFAULT, "45-local.conf": "MemoryHigh=infinity"}}, "c/user/x.d/45-local.conf"),
                ("an older value behind it", {"user": {**self.DEFAULT, "45-local.conf": "MemoryHigh=17G"}}, "c/user/x.d/45-local.conf"),
                ("a later file", {"user": {**self.DEFAULT, "95-own.conf": "MemoryHigh=13G"}}, "c/user/x.d/95-own.conf"),
                ("a core limit from another file", {"user": {**self.DEFAULT, "35-own.conf": "CPUQuota=200%"}}, "c/user/x.d/35-own.conf"),
                ("a temporary file", {"user": self.DEFAULT, "run_user": {"45-local.conf": "MemoryHigh=17G"}}, "/run/user/x.d/45-local.conf"),
                ("a lasting file that a temporary one hides", {"user": {**self.DEFAULT, "45-local.conf": "MemoryHigh=17G"}, "run_control": {"45-local.conf": ""}}, "c/user/x.d/45-local.conf"),
                ("a 50- file that is not a saved one", {"user": {**self.DEFAULT, "50-MemoryHigh.conf": "MemoryHigh=17G"}}, "c/user/x.d/50-MemoryHigh.conf"),
                ("a file from elsewhere", {"user": self.DEFAULT, "others": [("/e/a.conf", "CPUQuota")]}, "/e/a.conf"),
                ("missing", {}, "dotfiles-apply " + self.PATH), ("no memory", {"user": {"40-agent-fence.conf": "CPUWeight=10"}}, "dotfiles-apply"),
                ("no limit", {"user": {"40-agent-fence.conf": "MemoryHigh=infinity"}}, "dotfiles-apply"), ("zero", {"user": {"40-agent-fence.conf": "MemoryHigh=0"}}, "dotfiles-apply"),
                ("unreadable", {"user": {"40-agent-fence.conf": "MemoryHigh=lots"}}, "dotfiles-apply"), ("unreadable cores", {"user": {"40-agent-fence.conf": "MemoryHigh=12G\nCPUQuota=lots"}}, "dotfiles-apply")):
            with self.subTest(name), self.assertRaises(self.m.Refused) as refused:
                self.m.wanted_by_defaults(view(None, saved=saved, **files), self.PATH)
            self.assertIn(named, str(refused.exception))

    def test_the_memory_guard_is_named_only_at_or_below_what_is_in_use(self):
        for limit, used, named in ((12, 13, True), (12, 12, True), (14, 13, False), (12, None, False)):
            with self.subTest(limit=limit, used=used):
                self.assertEqual("systemd-oomd" in "".join(self.m.pressure_warning(limit * GIB, used and used * GIB)), named)


def shown(unit, group="/g", preference="none", reload="no", files=""):
    """One unit as `systemctl show` prints it."""
    return "Id=%s\nControlGroup=%s\nManagedOOMPreference=%s\nNeedDaemonReload=%s\nDropInPaths=%s" % (unit, group, preference, reload, files)


class MarkRules(unittest.TestCase):
    """No files, no processes."""
    T3, CODEX = "T3's server", "the shared Codex process"
    FILE = "/c/t3code.service.d/20-memory-mark.conf"

    def test_only_the_two_groups_are_picked_out(self):
        others = ("t3code-claude-1.scope", "t3code-acp-1.scope", "t3code-terminal-1.scope", "app-t3code.slice", "app-t3code-agents.slice", "t3code-codex-1.service", "my-t3code-codex-1.scope")
        text = "\n\n".join(map(shown, (*others, "t3code.service", "t3code-codex-1.scope")))
        self.assertEqual([(g.name, g.unit, g.path) for g in M.groups_in(text)],
                         [(self.T3, "t3code.service", "/sys/fs/cgroup/g"), (self.CODEX, "t3code-codex-1.scope", "/sys/fs/cgroup/g")])

    def test_a_group_that_does_not_run_is_kept_without_a_folder(self):
        for name, text, want in (("no Codex process", shown("t3code.service"), ["/sys/fs/cgroup/g", None]), ("an old failed one", shown("t3code.service") + "\n\n" + shown("t3code-codex-1.scope", group=""), ["/sys/fs/cgroup/g", None]),
                                 ("nothing runs", shown("t3code.service", group=""), [None, None])):
            with self.subTest(name):
                self.assertEqual([g.path for g in M.groups_in(text)], want)

    def test_what_the_settings_files_will_do(self):
        for name, text, want in (("no file", shown("t3code.service"), (None, False)), ("the file", shown("t3code.service", preference="avoid", files="/c/a.conf " + self.FILE), (self.FILE, False)),
                                 ("another way", shown("t3code.service", preference="avoid", files="/c/a.conf"), ("its systemd settings", False)),
                                 ("overruled", shown("t3code.service", files=self.FILE), (None, False)), ("not read yet", shown("t3code.service", reload="yes"), (None, True))):
            with self.subTest(name):
                group = M.groups_in(text)[0]
                self.assertEqual((group.source, group.unread), want)

    def test_the_report(self):
        def group(**values):
            return M.Group(self.T3, "t3code.service", "/g", **values)
        on, off = "  T3's server (t3code.service): on", "  T3's server (t3code.service): off"
        unread = "warning: a settings file of T3's server changed and systemd has not read it yet; the next systemd reload may change the mark."
        for name, seen, want in (
                ("on for good", group(marked=True, source=self.FILE), [on]), ("off for good", group(), [off]),
                ("on until a reload", group(marked=True), [on, "warning: no settings file sets the mark on T3's server, so the next systemd reload takes it off."]),
                ("off until a reload", group(source=self.FILE), [off, "warning: the next systemd reload or start puts the mark back on T3's server (%s). To keep it off, remove that setting first." % self.FILE]),
                ("not read yet", group(marked=True, unread=True), [on, unread]), ("not read yet, off", group(source=self.FILE, unread=True), [off, unread]),
                ("not running", M.Group(self.CODEX, "x", None), ["  the shared Codex process: not running, so there is nothing to mark"])):
            with self.subTest(name):
                self.assertEqual(M.mark_report([seen])[1:], want)

    def test_a_mark_that_is_not_as_asked_is_a_problem(self):
        t3, codex, gone = M.Group(self.T3, "a", "/g", marked=True), M.Group(self.CODEX, "b", "/g"), M.Group(self.CODEX, "c", None)
        for on, errors, want in ((True, {}, ["the mark on the shared Codex process should be on, but it is off"]), (False, {}, ["the mark on T3's server should be off, but it is on"]),
                                 (True, {"b": "no", "c": "gone"}, ["the mark on the shared Codex process should be on, but it is off: no"])):
            with self.subTest(on=on, errors=errors):
                self.assertEqual(M.not_marked_as([t3, codex, gone], on, errors), want)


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


class Scratch(unittest.TestCase):
    """The command with scratch folders and a stand-in systemctl."""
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
        shutil.copy(DEFAULTS, self.defaults)   # 12G and 4 cores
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
        (self.group / "cpu.max").write_text("400000 100000")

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

    def snapshot(self):
        return {str(p): p.read_text() for d in (self.config, self.run_dir / "systemd", self.group) for p in d.rglob("*") if p.is_file()}


class Command(Scratch):
    def writes(self):
        return [line for line in self.calls.read_text().splitlines() if " set-property " in line]

    def test_the_ceiling_comes_from_the_kernels_files(self):
        self.assertNotIn("ceiling", self.run_it())
        (self.group / "memory.max").write_text("%d\n" % (16 * GIB))
        (self.group / "memory.swap.max").write_text("%d\n" % (4 * GIB))
        self.assertIn("  ceiling 16G of memory and 4G of swap", self.run_it())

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

    def test_each_change_is_one_write_and_one_log_line(self):
        change, none = "--user set-property app-t3code.slice ", "no limit"
        for asked, write, old, new, cpu_max in (
                ("cores 1", change + "CPUQuota=100%", {"cores": "4"}, {"cores": "1"}, "100000 100000"),
                ("cores off", change + "CPUQuota=", {"cores": "1"}, {"cores": none}, "max 100000"),
                ("memory 11G", change + "MemoryHigh=11G", {"memory": "12G"}, {"memory": "11G"}, "max 100000"),
                ("defaults", "--user set-property --runtime app-t3code.slice MemoryHigh=12G CPUQuota=400%", {"memory": "11G", "cores": none}, {"memory": "12G", "cores": "4"}, "400000 100000")):
            with self.subTest(asked):
                self.calls.write_text("")
                self.log.unlink(missing_ok=True)
                self.assertNotIn("warning", self.run_it(*asked.split()))
                self.assertEqual(self.writes(), [write])
                self.assertEqual([[row[k] for k in ("action", "asked", "old", "new", "thread", "outcome")] for row in self.rows()], [[asked.split()[0], asked, old, new, "t3:thread-1", "done"]])
                self.assertEqual((self.group / "cpu.max").read_text(), cpu_max)
                self.assertEqual(list(self.runtime.glob("50-*")), [])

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

    def test_a_change_that_a_file_from_elsewhere_may_undo_is_not_done(self):
        other = self.write(self.config / "systemd/user/app-.slice.d/99-local.conf", "CPUQuota=200%")
        self.assertIn("%s also sets CPUQuota, so it is not sure that 1 is kept" % other, self.run_it("cores", "1", code=1, OUTSIDE=str(other)))
        self.run_it("memory", "11G", OUTSIDE=str(other))
        before = self.snapshot()
        self.assertIn(str(other), self.run_it("defaults", code=2, OUTSIDE=str(other)))
        self.assertEqual(self.snapshot(), before)

    def test_a_change_that_a_temporary_file_undoes_is_not_done(self):
        own = self.write(self.run_dir / "systemd/user" / DROPIN / "99-own.conf", "MemoryHigh=13G")
        self.assertIn("memory should be 11G, but it is 13G at the next reload (%s)" % own, self.run_it("memory", "11G", code=1))

    def test_a_refused_change_is_not_called_set_and_both_failures_are_told(self):
        self.kernel(memory=12, used=12)
        out = self.run_it("memory", "11G", code=1, REFUSE="1")
        self.assertIn("the agents used 12G when 11G was asked for", out)
        self.assertIn("now 12G", out)
        self.calls.unlink()
        out = self.run_it("memory", "11G", code=1, REFUSE="1", THEN_SILENT="1")
        for reason in ("Failed to set unit properties: no", "Failed to get properties: no answer"):
            self.assertIn(reason, out)
            self.assertIn(reason, self.rows()[-1]["printed"][-1])

    # Back to the defaults.

    def test_defaults_applies_them_and_leaves_no_file_that_would_beat_a_later_default(self):
        self.write(self.runtime / "50-CPUWeight.conf", "CPUWeight=10")   # T3's own
        self.write(self.runtime / "50-MemoryHigh.conf", "MemoryHigh=17G")
        self.run_it("memory", "11G")
        self.run_it("cores", "1")
        out = self.run_it("defaults")
        self.assertIn("memory  now 12G, 2G in use; saved 12G (the default, in 40-agent-fence.conf)", out)
        self.assertIn("cores   now 4 of %d; saved 4 of %d (the default, in 40-agent-fence.conf)" % (CPUS, CPUS), out)
        self.assertNotIn("warning", out)
        self.assertEqual((list(self.saved.iterdir()), [p.name for p in self.runtime.iterdir()], self.defaults.exists()), ([], ["50-CPUWeight.conf"], True))

    def test_defaults_refuses_before_it_changes_anything(self):
        self.run_it("memory", "11G")
        own = self.write(self.user / "45-local.conf", "MemoryHigh=infinity")   # what a reload would bring once the saved 11G is gone
        before = self.snapshot()
        self.assertIn(str(own), self.run_it("defaults", code=2))
        self.assertEqual(self.snapshot(), before)
        own.unlink()
        self.defaults.unlink()
        before = self.snapshot()
        self.assertIn("Put it back with: dotfiles-apply %s" % self.defaults, self.run_it("defaults", code=2))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(self.writes()), 1)   # the 11G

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
            with open(self.run_dir / "agent-limits.lock") as lock, self.assertRaises(BlockingIOError, msg="another caller could go first"):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not second:   # halfway through `defaults`: another caller sets the cores
                second.append(subprocess.Popen([sys.executable, "-B", str(COMMAND), "cores", "1"], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True))
        with before_each_delete(call_again):
            self.run_it("defaults")
        out, _ = second[0].communicate(timeout=60)
        self.assertEqual(second[0].returncode, 0, out)
        self.assertEqual((self.group / "cpu.max").read_text(), "100000 100000")
        self.assertTrue((self.saved / "50-CPUQuota.conf").exists(), "the first caller deleted the second one's change")
        self.assertNotIn("did not hold the lock", self.calls.read_text())   # not at one systemctl call, from the first read to the last check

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
        other, weight = (self.write(self.config / "systemd/user/app-.slice.d" / name, text) for name, text in (("10-all.conf", "CPUQuota=200%"), ("20-all.conf", "CPUWeight=20")))
        out = self.run_it(OUTSIDE="%s %s %s" % (self.defaults, other, weight))
        self.assertIn("saved 12G (the default, in 40-agent-fence.conf)", out)
        self.assertEqual([line for line in out.splitlines() if "warning" in line], ["warning: %s also sets CPUQuota and may win at a reload; it is not counted here." % other])

    def test_a_live_value_that_is_not_the_saved_one_is_a_warning(self):
        self.kernel(memory=11, used=2)
        self.assertIn("warning: memory is 11G now, but becomes 12G at the next reload or reboot (%s)." % self.defaults, self.run_it())

    def test_a_missing_kernel_file_is_unknown_and_not_a_stopped_group(self):
        (self.group / "cpu.max").unlink()
        out = self.run_it()
        self.assertIn("memory  now 12G", out)
        self.assertIn("cores   now unknown", out)

    # Refusals and the log.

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

    def test_a_bad_value_is_refused_before_the_lock_whatever_its_length(self):
        for args, env in ((("cores", "0"), {"XDG_RUNTIME_DIR": str(self.run_dir / "missing")}), (("cores", "9" * 5000), {}), (("memory", "9" * 5000 + "G"), {})):
            with self.subTest(args=args[1][:9]):
                self.assertEqual(self.run_it(*args, code=2, **env).count("\n"), 1)
        self.assertEqual([row["outcome"] for row in self.rows()], ["refused"] * 3)

    def test_a_log_that_cannot_be_written_is_a_warning_and_the_change_is_still_done(self):
        out = self.run_it("cores", "1", XDG_STATE_HOME=str(self.defaults))   # a file, so no folder can be made in it
        self.assertIn("could not write the log", out)
        self.assertEqual((self.group / "cpu.max").read_text(), "100000 100000")

    def test_each_run_adds_one_line_with_its_own_id_what_it_printed_and_the_three_values(self):
        self.write(self.runtime / "95-own.conf", "MemoryHigh=13G")
        printed = [self.run_it("--help"), self.run_it(), self.run_it("memory", "11G", code=1), self.run_it("memory", "1G", code=2)]
        rows = self.rows()
        self.assertEqual([row["action"] for row in rows], ["help", "show", "memory", "memory"])
        self.assertEqual(len({row["id"] for row in rows}), 4)
        self.assertEqual(["\n".join(row["printed"]) + "\n" for row in rows], printed)
        self.assertIn("warning", printed[1])
        self.assertEqual([rows[2][k]["memory"] for k in ("live", "saved", "at_reload")], ["11G", "11G", "13G"])


@unittest.skipUnless(hasattr(os, "setxattr"), "the mark is a Linux file attribute")
class Mark(Scratch):
    """`agent-limits mark` on scratch folders that stand for the groups; the attribute is a real one."""
    T3, CODEX, CLAUDE = "t3code.service", "t3code-codex-1a2b3c4d.scope", "t3code-claude-1a2b3c4d.scope"

    def setUp(self):
        super().setUp()
        root = self.group.parent
        (root / "bin/systemctl").write_text(MARK_SYSTEMCTL)
        self.units = {}
        self.env["UNITS"] = str(root / "units")
        # In a kgate container only the folder for results is on a disk, and only a disk takes user attributes there.
        groups = tempfile.TemporaryDirectory(dir=os.environ.get("KGATE_OUT"))
        self.addCleanup(groups.cleanup)
        self.groups = Path(groups.name)
        for unit in (self.T3, self.CODEX, self.CLAUDE, "app-t3code.slice"):
            self.add(unit)

    def add(self, unit, **properties):
        (self.groups / unit).mkdir(parents=True, exist_ok=True)
        self.units[unit] = {"ControlGroup": "/../../..%s" % (self.groups / unit), "ManagedOOMPreference": "none", "NeedDaemonReload": "no", "DropInPaths": "", **properties}
        Path(self.env["UNITS"]).write_text(json.dumps(self.units))

    def settings(self, unit):
        file = "/c/%s.d/20-memory-mark.conf" % unit
        self.add(unit, ManagedOOMPreference="avoid", DropInPaths=file)
        return file

    def end(self, unit):
        (self.groups / unit).rmdir()
        del self.units[unit]
        Path(self.env["UNITS"]).write_text(json.dumps(self.units))

    def marks(self):
        """{unit: {attribute: value}} for each group that has any attribute."""
        found = {p.name: {name: os.getxattr(p, name) for name in os.listxattr(p) if name.startswith("user.")} for p in self.groups.iterdir()}
        return {unit: marks for unit, marks in found.items() if marks}

    def test_on_marks_the_two_groups_and_no_other_and_off_takes_it_off(self):
        self.settings(self.T3)
        self.settings(self.CODEX)
        before = self.snapshot()
        out = self.run_it("mark", "on")
        self.assertEqual(self.marks(), {self.T3: {"user.oomd_avoid": b"1"}, self.CODEX: {"user.oomd_avoid": b"1"}})
        self.assertIn("T3's server (t3code.service): on\n", out)
        self.assertIn("the shared Codex process (%s): on\n" % self.CODEX, out)
        self.assertNotIn("warning", out)
        self.run_it("mark", "off")
        self.assertEqual(self.marks(), {})
        self.assertEqual(self.snapshot(), before)   # no limit and no settings file changed
        self.assertEqual({line.split()[1] for line in self.calls.read_text().splitlines()}, {"show"})   # no reload, no restart, no set-property

    def test_the_mark_of_another_group_is_left_as_it_is(self):
        os.setxattr(self.groups / self.CLAUDE, "user.oomd_avoid", b"1")
        self.run_it("mark", "off")
        self.assertEqual(self.marks(), {self.CLAUDE: {"user.oomd_avoid": b"1"}})

    def test_on_twice_and_off_twice_are_done(self):
        for change, want in (("on", {self.T3, self.CODEX}), ("off", set())):
            for time in ("first", "second"):
                with self.subTest(change=change, time=time):
                    self.run_it("mark", change)
                    self.assertEqual(set(self.marks()), want)

    def test_off_says_when_a_settings_file_brings_the_mark_back(self):
        file = self.settings(self.T3)
        self.run_it("mark", "on")
        out = self.run_it("mark", "off")
        self.assertEqual(self.marks(), {})
        self.assertIn("puts the mark back on T3's server (%s)" % file, out)
        self.assertNotIn("back on the shared Codex process", out)

    def test_with_no_codex_process_t3_is_still_marked_and_that_is_no_error(self):
        self.end(self.CODEX)
        out = self.run_it("mark", "on")
        self.assertEqual(set(self.marks()), {self.T3})
        self.assertIn("T3's server (t3code.service): on\n", out)
        self.assertIn("the shared Codex process: not running, so there is nothing to mark\n", out)

    def test_a_group_that_has_just_ended_is_not_running(self):
        (self.groups / self.CODEX).rmdir()   # systemd still names it
        self.assertIn("the shared Codex process: not running", self.run_it("mark", "on"))

    def test_a_mark_that_does_not_stick_is_reported_and_the_other_result_is_still_shown(self):
        self.settings(self.CODEX)
        out = self.run_it("mark", "on", code=1, RELOAD_AFTER="2")
        self.assertIn("agent-limits: the mark on T3's server should be on, but it is off\n", out)
        self.assertIn("the shared Codex process (%s): on\n" % self.CODEX, out)
        self.assertEqual(self.rows()[-1]["outcome"], "failed")

    @unittest.skipIf(os.geteuid() == 0, "root may write to any folder")
    def test_a_group_that_refuses_the_mark_is_reported_and_the_other_one_is_marked(self):
        (self.groups / self.T3).chmod(0o555)
        out = self.run_it("mark", "on", code=1)
        self.assertIn("the mark on T3's server should be on, but it is off: [Errno 13] Permission denied", out)
        self.assertEqual(set(self.marks()), {self.CODEX})

    def test_show_changes_nothing_and_each_run_is_logged(self):
        self.settings(self.T3)
        out = self.run_it("mark")
        self.assertIn("T3's server (t3code.service): off", out)
        self.assertEqual(self.marks(), {})
        self.run_it("mark", "on")
        show, on = self.rows()
        off_both = {self.T3: "off", self.CODEX: "off"}
        self.assertEqual([show[k] for k in ("action", "asked", "live", "outcome")], ["mark", "mark", off_both, "done"])
        self.assertEqual([on[k] for k in ("action", "asked", "old", "new", "live", "at_reload")],
                         ["mark", "mark on", off_both, "on", {self.T3: "on", self.CODEX: "on"}, {self.T3: "on", self.CODEX: "off"}])

    def test_the_real_command_marks_and_refuses_other_words(self):
        for args, code, marked in ((("mark", "on"), 0, {self.T3, self.CODEX}), (("mark", self.CLAUDE), 2, {self.T3, self.CODEX}), (("mark", "on", self.CLAUDE), 2, {self.T3, self.CODEX}), (("mark", "off"), 0, set())):
            with self.subTest(args=args):
                done = subprocess.run([sys.executable, "-B", str(COMMAND), *args], env=self.env, capture_output=True, text=True, timeout=60)
                self.assertEqual((done.returncode, set(self.marks())), (code, marked), done.stderr)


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
