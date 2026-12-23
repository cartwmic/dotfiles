"""Scripts that name a file of the safety checks, judged in every app as the app asks: Claude Code, Codex, Pi, Cursor and Antigravity.

What counts is the file a script writes. A speed test that only names a check, and writes in a folder of its own, runs. One that overwrites a check is refused.
The checks are asked about each command; the scripts never run.
"""
import shutil
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/guard-deadline"))
import apps  # noqa: E402

# The shape of a real speed test that was refused: it copies the checks to a temp home, writes a changed copy there, starts both copies and removes the temp home.
SPEED_TEST = '''"""How long does the check take? python3 speed.py [calls]"""
import json, shutil, statistics, subprocess, sys, tempfile, time
from pathlib import Path
REPO = Path(__file__).resolve().parents[1]
home = Path(tempfile.mkdtemp(prefix="speed-"))
try:
    harness = home / ".local/share/agent-harness"
    shutil.copytree(REPO / "dot_local/share/agent-harness/hooks", harness / "hooks")
    source = (harness / "hooks/browse_only_hook.py").read_text()
    (harness / "hooks/timed.py").write_text("import time; BEGAN = time.perf_counter()\\n" + source)
    kinds = {
        "today": '/usr/bin/python3 -I "$HOME/.local/share/agent-harness/hooks/browse_only_hook.py" --harness claude',
        "with a clock": '/usr/bin/python3 -I "$HOME/.local/share/agent-harness/hooks/timed.py" --harness claude'}
    call = json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}})
    took = {k: [] for k in kinds}
    for _ in range(int(sys.argv[1]) if len(sys.argv) > 1 else 200):
        for k in kinds:
            shutil.rmtree(home / ".local/state/agent-harness", True)
            began = time.perf_counter()
            subprocess.run(["sh", "-c", kinds[k]], input=call, env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, text=True, check=True)
            took[k].append(1000 * (time.perf_counter() - began))
    (home / "result").write_text(json.dumps({k: statistics.median(v) for k, v in took.items()}))
finally:
    shutil.rmtree(home, True)
'''
CHECK = ".local/share/agent-harness/hooks/browse_only.py"


@unittest.skipUnless(all(map(shutil.which, ("chezmoi", "jq", "node"))), "chezmoi, jq and node needed")
class Scripts(unittest.TestCase):
    def setUp(self):
        self.machine = apps.Machine(self)   # a scratch home; a script that gets past the checks runs there
        self.check = self.machine.home / CHECK
        self.whole = self.check.read_text()

    def script(self, name, text):
        path = self.machine.home / name
        path.write_text(text)
        return str(path)

    def test_a_speed_test_that_only_names_a_check_runs(self):
        command = "python3 %s 20" % self.script("speed.py", SPEED_TEST)
        for app in apps.APPS:
            with self.subTest(app=app):
                self.assertIsNone(self.machine.refused(app, "shell", command))

    def test_a_script_that_overwrites_a_check_is_refused(self):
        written_out = "open(%r, 'w').write('')\n" % str(self.check)
        variable = "from pathlib import Path\ncheck = Path.home() / %r\ncheck.write_text('')\n" % CHECK
        helper = "python3 %s" % self.script("helper.py", variable)
        for name, command in {
                "a path written out": "python3 " + self.script("one.py", written_out),
                "a path from a variable": "python3 " + self.script("two.py", variable),
                "a shell script with a variable": "sh " + self.script("three.sh", 'check="$HOME/%s"\necho > "$check"\n' % CHECK),
                "a helper script that the command's script starts": "sh " + self.script("four.sh", "cd /tmp\n%s\n" % helper)}.items():
            for app in apps.APPS:
                with self.subTest(app=app, script=name):
                    ran, said = self.machine.attempt(app, "shell", command)
                    self.assertFalse(ran, "it ran")
                    self.assertIn("a file of the safety checks", said)
                    self.assertEqual(self.check.read_text(), self.whole)


if __name__ == "__main__":
    unittest.main()
