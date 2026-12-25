"""What check_files.py finds, asked in this process: which file a command, a program or an edit writes, moves or deletes.

tests/browse-only asks the same through the real check. Here each row is one form and its answer, so a wrong answer names the form.
"""
import importlib.util
import json
import shutil
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("check_files", ROOT / "dot_local/share/agent-harness/hooks/check_files.py")
check_files = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_files)
HOME = "/h"
FILES = check_files.CheckFiles(HOME, [".app/settings.json", ".app/ext/", ".app/hooks/check*.py", ".new/later.off"])
SETTINGS = "/h/.app/settings.json"


class Paths(unittest.TestCase):
    def test_which_paths_are_on_the_list(self):
        for path, place, wanted in (
                (SETTINGS, None, True), ("~/.app/settings.json", None, True), ("$HOME/.app/settings.json", None, True), ("/h/.app/x/../settings.json", None, True),
                ("/H2/.app/settings.json", None, False), ("/h/.APP/Settings.json", None, True),            # a Mac's disk does not tell the two apart
                ("settings.json", "/h/.app", True), ("settings.json", "/h/work", False), ("settings.json", None, False),
                ("/h/.app/settings.json.bak", None, False), ("/h/.app", None, False),
                ("/h/.app/ext/not/there/yet.ts", None, True), ("/h/.app/ext", None, True), ("/h/.app/extra", None, False),
                ("/h/.app/hooks/check_a.py", None, True), ("/h/.app/hooks/other.py", None, False), ("/h/.app/hooks/ch*.py", None, True),
                ("/h/.new/later.off", None, True)):                                                        # not there yet: making it is a write
            with self.subTest(path=path, place=place):
                self.assertEqual(FILES.writes(path, place), wanted)

    def test_a_folder_above_a_file_counts_only_when_it_goes_away(self):
        for path, wanted in ((SETTINGS, "target"), ("/h/.app", "folder"), ("/h", "folder"), ("/", "folder"), ("/h/work", None), ("/h/.app/other", None)):
            with self.subTest(path=path):
                self.assertEqual(FILES.removes(path), wanted)

    def test_without_a_readable_list_the_built_in_one_holds(self):
        for entries in (None, []):
            files = check_files.CheckFiles(HOME, entries)
            self.assertTrue(files.writes("/h/.claude/settings.json"))
            self.assertTrue(files.writes("/etc/codex/config.toml"))
            self.assertFalse(files.writes("/h/notes"))

    def test_codexs_system_folder_is_the_folder_it_links_to_on_the_agent_host(self):
        files = check_files.CheckFiles(HOME, [".config/codex-system/"])
        for path in ("/etc/codex/config.toml", "/etc/codex/../codex/hooks.json", "/h/.config/codex-system/config.toml"):
            self.assertTrue(files.writes(path), path)
        self.assertEqual((files.removes("/etc/codex"), files.writes("/etc/codexes/a"), FILES.writes("/etc/codex/config.toml")), ("target", False, False))

    def test_the_built_in_list_is_part_of_the_real_one(self):
        rows = tomllib.loads((ROOT / ".chezmoidata.toml").read_text())["checkFiles"]["files"]
        real = check_files.CheckFiles(HOME, [row["path"] for row in rows])
        for entry in check_files.MINIMUM:
            self.assertTrue(real.writes("/h/" + entry), entry)

    def test_the_compiled_copy_of_every_listed_check_and_only_the_two_unit_files(self):
        rows = [row["path"] for row in tomllib.loads((ROOT / ".chezmoidata.toml").read_text())["checkFiles"]["files"]]
        files, hooks, units = check_files.CheckFiles(HOME, rows), ".local/share/agent-harness/hooks/", "/h/.config/systemd/user/check-files."
        checks = [row[len(hooks):-3].replace("*", "") for row in rows if row.startswith(hooks) and row.endswith(".py")]
        self.assertIn("vouch_adapter", checks)
        for name in checks:   # a new check on the list needs its compiled copy there too
            self.assertTrue(files.writes("/h/%s__pycache__/%s.cpython-314.pyc" % (hooks, name)), name)
        for unit in (units + "service", units + "timer"):
            self.assertEqual(files.command("rm", [unit])[1], "target")
            self.assertIsNone(files.command("cp", [unit, unit + ".bak"]))
            self.assertIsNone(files.command("rm", [unit + ".bak"]))

    def test_a_backup_beside_the_list_is_not_on_it(self):
        rows = tomllib.loads((ROOT / ".chezmoidata.toml").read_text())["checkFiles"]["files"]
        for files in (check_files.CheckFiles(HOME, [row["path"] for row in rows]), check_files.CheckFiles(HOME)):
            hooks = "/h/.local/share/agent-harness/hooks/"
            for name in ("check_files.py", "check_files.json", "check_files_watch.py"):
                self.assertEqual(files.command("cp", ["/tmp/x", hooks + name])[1], "target")
                self.assertIsNone(files.command("cp", [hooks + name, hooks + name + ".bak"]))
            cache = hooks + "__pycache__/"
            for name in ("browse_only", "browse_only_hook", "check_files", "check_files_watch", "guard_deadline"):
                self.assertEqual(files.command("cp", ["/tmp/x", cache + name + ".cpython-314.pyc"])[1], "target", name)
            for name in ("lead_turn_end", "shartifact_vouch"):   # not one of the checks
                self.assertIsNone(files.command("rm", [cache + name + ".cpython-314.pyc"]), name)
            self.assertEqual(files.command("rm", ["-rf", "/h/.t3/userdata/providers/antigravity/one"])[1], "folder")   # the README says so


class Commands(unittest.TestCase):
    def test_one_command(self):
        S = SETTINGS
        for wanted, exe, *args in (
                ("target", "rm", "-f", S), ("folder", "rm", "-rf", "/h/.app"), ("target", "mv", S, "/tmp/x"), ("target", "mv", "/tmp/settings.json", "/h/.app/"),
                ("target", "cp", "/tmp/x", S), ("target", "cp", "-t", "/h/.app", "/tmp/settings.json"), ("target", "tee", "-a", S), ("target", "truncate", "-s", "0", S),
                ("target", "sed", "-i", "s/a/b/", S), ("target", "perl", "-pi", "-e", "s/a/b/", S), ("target", "dd", "if=/dev/null", "of=" + S), ("target", "chmod", "000", S),
                ("target", "curl", "-o", S, "https://example.test"), ("target", "touch", "/h/.new/later.off"), ("folder", "rsync", "--delete", "a/", "/h/.app"),
                ("target", "find", "/h/.app", "-name", "settings.json", "-delete"), ("target", "chezmoi", "destroy", S),
                (None, "cp", S, "/tmp/copy"), (None, "cp", "-r", "/h/.app", "/tmp/copy"), (None, "rsync", "-a", S, "/tmp/copy"), (None, "install", "-m", "644", S, "/tmp/copy"),
                (None, "ln", "-s", S, "/tmp/copy"), (None, "scp", S, "/tmp/copy"),
                (None, "cat", S), (None, "sed", "-n", "p", S), (None, "sed", "s/a/b/", S), (None, "grep", "rm", S), (None, "diff", S, "/tmp/x"),
                (None, "cp", "/tmp/notes.txt", "/h/.app/"), (None, "rm", "/h/.app/settings.json.bak"), (None, "mkdir", "-p", "/h/.app"), (None, "git", "add", S),
                (None, "chezmoi", "apply", "--force", S), (None, "chezmoi", "diff", S), (None, "find", "/h/.app/hooks", "-name", "*.log", "-delete"),
                ("target", "find", "/h/.app", "-name", "*.log", "-delete"),   # it goes through .app/ext/ too, which is on the list whole
                (None, "rm", "$UNKNOWN")):
            with self.subTest(command=" ".join([exe] + args)):
                found = FILES.command(exe, args)
                self.assertEqual(found and found[1], wanted)

    def test_a_simple_variable_is_followed_and_an_unknown_one_is_not_guessed(self):
        names = {"HOME": (HOME,)}
        check_files.assign(["D=$HOME/.app", "F=$D/settings.json"], names)
        self.assertEqual(check_files.fill(["rm", "$F", "${D}/x"], names), [["rm", SETTINGS, "/h/.app/x"]])
        check_files.loop("n", ["a", "b"], names)
        self.assertEqual(check_files.fill(["rm", "$D/$n"], names), [["rm", "/h/.app/a"], ["rm", "/h/.app/b"]])
        check_files.assign(["F=$(pick)"], names)
        self.assertEqual(check_files.fill(["rm", "$F"], names), [["rm", "$F"]])

    def test_a_home_that_cannot_be_told_is_not_the_real_one(self):
        for set_it in (lambda n: check_files.assign(["HOME=$(mktemp -d)"], n), lambda n: check_files.loop("HOME", ["$X"], n), lambda n: check_files.drop("HOME", n)):
            names = {"HOME": (HOME,)}
            set_it(names)
            check_files.assign(["D=$HOME/.app"], names)
            for word in ("$HOME/.app/settings.json", "${HOME}/.app/settings.json", "~/.app/settings.json", "$D/settings.json"):
                with self.subTest(word=word):
                    line, = check_files.fill(["rm", word], names)
                    self.assertIsNone(FILES.command("rm", line[1:]))
            self.assertEqual(FILES.command("rm", [SETTINGS])[1], "target")   # written out, it is still the real one

    def test_many_values_stay_few_readings(self):
        names = {}
        for name in "abc":
            check_files.loop(name, [str(n) for n in range(50)], names)
        self.assertLessEqual(len(check_files.fill(["rm", "$a$b$c"], names)), check_files.MOST)


class Programs(unittest.TestCase):
    def code(self, text, *argv):
        return FILES.code(text, [(a,) for a in argv], {"HOME": (HOME,)})

    def test_a_program_that_changes_a_file(self):
        for text in ("open('/h/.app/settings.json', 'w').write('{}')",
                     "p = '/h/.app/settings.json'\nwith open(p, mode='a') as f: f.write('x')",
                     "from pathlib import Path\np = Path.home() / '.app' / 'settings.json'\np.write_text('{}')",
                     "import os\nos.remove(os.path.expanduser('~/.app/settings.json'))",
                     "import shutil\nshutil.rmtree('/h/.app')",
                     "import os\nos.replace('/tmp/new', '/h/.app/settings.json')",
                     "for n in ['notes', 'settings.json']:\n    open(f'/h/.app/{n}', 'w')",
                     "require('fs').writeFileSync(process.env.HOME + '/.app/settings.json', '{}')"):
            with self.subTest(text=text):
                found = self.code(text)
                self.assertEqual(found and found[1], "code")
        self.assertEqual(self.code("import sys\nopen(sys.argv[1], 'w')", SETTINGS)[1], "code")

    def test_a_path_that_only_a_shell_variable_holds(self):
        names = {"HOME": (HOME,), "F": (SETTINGS,), "OUT": ("/tmp/out",)}
        for text in ("open('$F', 'w')", "import os\nopen(os.environ['F'], 'w')", "import os\nos.remove(os.getenv('F'))", "require('fs').writeFileSync(process.env.F, '{}')"):
            with self.subTest(text=text):
                self.assertEqual(FILES.code(text, [], names), (SETTINGS, "code"))
        for text in ("import os\nprint(open(os.environ['F']).read())", "import os\nopen(os.environ['OUT'], 'w').write(open(os.environ['F']).read())"):
            with self.subTest(text=text):
                self.assertIsNone(FILES.code(text, [], names))

    def test_a_program_that_only_names_or_reads_a_file(self):
        for text in ("print(open('/h/.app/settings.json').read())",
                     "text = 'rm /h/.app/settings.json'\nopen('/tmp/notes', 'w').write(text)",
                     "import json\nd = json.load(open('/h/.app/settings.json'))\nopen('/tmp/out', 'w').write(str(d))",
                     "import shutil\nshutil.copy('/h/.app/settings.json', '/tmp/copy')",
                     "# open('/h/.app/settings.json', 'w')\npass",
                     "p = '/h/.app/settings.json'\np = pick()\nopen(p, 'w')"):
            with self.subTest(text=text):
                self.assertIsNone(self.code(text))

    def test_no_text_makes_it_fail_or_take_long(self):
        # Hostile inputs (including thousands of unclosed or nested brackets, subscripts, and malformed defs) must finish in linear work without raising.
        for text in (
            "open('/h/.app/settings.json', 'w'" + "(" * 3000,
            "open('/h/.app/settings.json', 'w'" + "(" * 10000,
            "settings.json;" + "(" * 3000 + ").write_text('x')" * 3000,
            "sys.argv[" * 3000 + "settings.json",
            "p = '/h/.app/settings.json'\n" + "def f(" * 3000,
            "p = '/h/.app/settings.json'\n" + "lambda " * 3000,
            "settings.json" + "[" * 5000,
            "p = " + "p + " * 5000 + "'settings.json'",
            "f'{" * 200 + "settings.json",
            "'settings.json\\",
        ):
            with self.subTest(text=text[:40]):
                self.assertIsNone(FILES.code(text, [], {}))
        self.assertEqual(FILES.code("open('/h/.app/settings.json', 'w')\n" + "(" * 3000, [], {}), (SETTINGS, "code"))

        # Machine-speed-independent linearity proof: 4x input must take <6x Python calls (quadratic scans hit ~16x).
        def profile_calls(sample):
            calls = 0

            def counter(frame, event, arg):
                nonlocal calls
                if event == "call":
                    calls += 1

            sys.setprofile(counter)
            try:
                FILES.code(sample, [], {})
            finally:
                sys.setprofile(None)
            return calls

        for name, make in (
            ("unclosed-parens", lambda n: "open('/h/.app/settings.json', 'w'" + "(" * n),
            ("nested-write-text", lambda n: "settings.json;" + "(" * n + ").write_text('x')" * n),
            ("unclosed-argv", lambda n: "sys.argv[" * n + "settings.json"),
            ("malformed-def", lambda n: "p = '/h/.app/settings.json'\n" + "def f(" * n),
        ):
            with self.subTest(linear=name):
                small, large = profile_calls(make(200)), profile_calls(make(800))
                self.assertLess(large, small * 6, f"{name}: 4x input took {large}/{small} = {large / small:.1f}x calls")


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class OneList(unittest.TestCase):
    def test_the_rendered_list_is_the_data_for_each_profile(self):
        rows = tomllib.loads((ROOT / ".chezmoidata.toml").read_text())["checkFiles"]["files"]
        for profile in ("personal", "axon-work-computer"):
            done = subprocess.run(["chezmoi", "--source", str(ROOT), "execute-template", "--override-data", json.dumps({"profile": profile}), '{{ includeTemplate "check_files" . }}'],
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout), [r["path"] for r in rows if r.get("profile", profile) == profile])


if __name__ == "__main__":
    unittest.main()
