"""The coordinator's Node hook starts with Node's compile cache, so each call reads compiled code from disk instead of compiling hook.ts again.

The Claude and Cursor installs (dot_claude/modify_settings.json.tmpl, dot_cursor/modify_hooks.json.tmpl) write the hook commands. These tests render each
install with the real chezmoi against a stand-in coordinator checkout, take the command it wrote, and run that command with `sh -c`, the way the harness does.
They check what a person sees: the cache folder fills under the XDG cache location (never the temp folder), a second call prints the same output, and a cache
folder that cannot be written changes nothing (same exit code, same output, no stderr). The cache folder's own layout is Node's and is not read here.

    python3 -m unittest discover -s tests/t3-hook -p 'test_compile_cache.py' -v
"""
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
import source_slice  # noqa: E402  (a render reads a slice of the source: only the templates its text reaches)

SETTINGS = ROOT / "dot_claude/modify_settings.json.tmpl"
CURSOR = ROOT / "dot_cursor/modify_hooks.json.tmpl"
SCRATCH = Path(tempfile.mkdtemp())

CLAUDE_ENTRIES = {"schema": 1, "rulesPages": 0, "entries": [{"event": "PreToolUse", "matcher": "^Agent$", "args": [], "failClosed": False, "t3Only": False}]}
CURSOR_ENTRIES = {"schema": 1, "rulesPages": 0, "entries": [{"event": "preToolUse", "args": ["--cursor"], "failClosed": False, "target": "hook"}]}

# A hook that prints its entries for either install, and otherwise answers a call: it reads stdin, imports a second module (so the cache holds more than
# the entry file) and prints one line that depends on the input only.
HOOK = """import { readFileSync } from 'node:fs';
import { answer } from './answer.ts';
const printed = { '--print-settings-json': %s, '--print-cursor-hooks-json': %s };
const flag = process.argv.find((arg) => arg in printed);
if (flag) {
  process.stdout.write(JSON.stringify(printed[flag]));
} else {
  process.stdout.write(answer(readFileSync(0, 'utf8')));
}
""" % (json.dumps(CLAUDE_ENTRIES), json.dumps(CURSOR_ENTRIES))
ANSWER = "export function answer(input: string): string {\n  const text: string = input.trim();\n  return `hook saw ${text.length} bytes: ${text}\\n`;\n}\n"
CALL = '{"hook_event_name":"PreToolUse","tool_name":"Agent","tool_input":{"prompt":"hello"}}'
EXPECTED = "hook saw %d bytes: %s\n" % (len(CALL), CALL)


def checkout():
    repo = SCRATCH / "coordinator"
    (repo / "src/t3-hook").mkdir(parents=True)
    (repo / "src/t3-hook/hook.ts").write_text(HOOK)
    (repo / "src/t3-hook/answer.ts").write_text(ANSWER)
    return str(repo)


REPO = checkout()


def render(template, profile):
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text(json.dumps({"data": {"profile": profile, "instances": {"coordinator": {"repo": REPO}}, "hub": {"enabled": False}}}))
        r = subprocess.run(["chezmoi", "--source", str(source_slice.source_for(template.read_text())), "--config", str(cfg), "--config-format", "yaml", "execute-template"],
                           input=template.read_text(), capture_output=True, text=True, timeout=120, env=dict(os.environ, HOME=tmp))
    assert r.returncode == 0, r.stderr
    return r.stdout


def install(script_text):
    """What the modify script writes into a fresh settings file."""
    r = subprocess.run(["sh", "-c", script_text], input="{}", capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def claude_command(profile):
    hooks = install(render(SETTINGS, profile))["hooks"]["PreToolUse"]
    ours = [h["command"] for g in hooks for h in g["hooks"] if "src/t3-hook/hook.ts" in h["command"]]
    assert len(ours) == 1, ours
    return ours[0]


def cursor_command(profile):
    hooks = install(render(CURSOR, profile))["hooks"]["preToolUse"]
    ours = [h["command"] for h in hooks if "src/t3-hook/hook.ts" in h["command"]]
    assert len(ours) == 1, ours
    return ours[0]


def tearDownModule():
    shutil.rmtree(SCRATCH, ignore_errors=True)


def files_under(folder):
    return sorted(str(p.relative_to(folder)) for p in Path(folder).rglob("*") if p.is_file()) if Path(folder).is_dir() else []


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq") and shutil.which("node"), "chezmoi, jq and node needed")
class CompileCacheTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.commands = {
            "claude personal": claude_command("personal"),
            "claude work": claude_command("axon-work-computer"),
            "cursor personal": cursor_command("personal"),
            "cursor work": cursor_command("axon-work-computer"),
        }

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(dir=SCRATCH))
        self.home = self.tmp / "home"
        self.temp = self.tmp / "temp"  # the machine's temp folder: the pod's /tmp is small and evicts the pod when full
        self.home.mkdir()
        self.temp.mkdir()

    def call(self, command, **extra):
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "TMPDIR": str(self.temp)}
        env.update(extra)
        return subprocess.run(["sh", "-c", command], input=CALL, env=env, capture_output=True, text=True, timeout=60)

    def test_the_cache_fills_under_the_home_cache_folder_and_a_second_call_prints_the_same(self):
        for name, command in self.commands.items():
            with self.subTest(name):
                self.home = home = Path(tempfile.mkdtemp(dir=self.tmp))  # a fresh home per command: the cache starts empty
                first = self.call(command)
                self.assertEqual((first.returncode, first.stdout, first.stderr), (0, EXPECTED, ""))
                filled = files_under(home / ".cache")
                self.assertTrue(filled, "no compile cache was written under $HOME/.cache")
                second = self.call(command)
                self.assertEqual((second.returncode, second.stdout, second.stderr), (0, EXPECTED, ""))
                self.assertEqual(files_under(home / ".cache"), filled, "a second call changed the cache")
                self.assertEqual(files_under(self.temp), [], "the cache or anything else went to the temp folder")

    def test_xdg_cache_home_moves_the_cache_there_and_not_to_home(self):
        xdg = self.tmp / "xdg"
        for name, command in self.commands.items():
            with self.subTest(name):
                r = self.call(command, XDG_CACHE_HOME=str(xdg))
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, EXPECTED, ""))
                self.assertTrue(files_under(xdg))
                self.assertFalse((self.home / ".cache").exists())
                shutil.rmtree(xdg)

    def test_a_cache_folder_that_cannot_be_written_changes_nothing(self):
        # A regular file where the folder should go makes every write fail (ENOTDIR), whoever runs the test; a read-only folder would not stop root.
        blocker = self.tmp / "not-a-folder"
        blocker.write_text("x")
        for name, command in self.commands.items():
            with self.subTest(name):
                r = self.call(command, XDG_CACHE_HOME=str(blocker))
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, EXPECTED, ""))
                self.assertEqual(blocker.read_text(), "x")
                self.assertEqual(files_under(self.temp), [])

    def test_a_missing_home_cache_folder_is_made_and_a_home_cache_that_is_a_file_changes_nothing(self):
        command = self.commands["claude personal"]
        self.assertFalse((self.home / ".cache").exists())
        r = self.call(command)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, EXPECTED, ""))
        self.assertTrue(files_under(self.home / ".cache"))
        shutil.rmtree(self.home / ".cache")
        (self.home / ".cache").write_text("x")
        r = self.call(command)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, EXPECTED, ""))


if __name__ == "__main__":
    unittest.main()
