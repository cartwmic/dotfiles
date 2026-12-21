"""The kit's `workflows` and `change` wrappers: what a caller types is what the kit gets, with the catalog and settings file filled in.

The wrappers and their lib are copied from the source into a throwaway HOME and run under `env -i` with a fake node that writes its command line and
standard input to a file, so nothing here needs the kit. Testing the intent CLI also requires a real Node.
"""
import json
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
KIT = REPO / "dot_local/share/agent-kit"
FLAG = "--disable-warning=ExperimentalWarning"
FAKE_NODE = """#!/bin/sh
if [ "$1" = "-p" ]; then echo 22.19.0; exit 0; fi
{ for a in "$@"; do echo "$a"; done; echo "stdin: $(cat)"; } > "$FAKE_NODE_LOG"
echo '{"reply":"from provider"}'
echo "provider diagnostic" >&2
"""


class Rig:
    def __init__(self, test):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        base = self.home / ".local/share/agent-kit"
        (base / "bin").mkdir(parents=True)
        (base / "libexec").mkdir()
        shutil.copy(KIT / "libexec/kit.sh", base / "libexec/kit.sh")
        for name in ("workflows", "change"):
            shutil.copy(KIT / "bin" / ("executable_" + name), base / "bin" / name)
            (base / "bin" / name).chmod(0o755)
        self.dist = base / "node_modules/@cartwmic/agent-kit/dist/workflows"
        (self.dist / "change").mkdir(parents=True)
        (self.dist / "cli.js").write_text("// fake\n")
        (self.dist / "change/main.js").write_text("// fake\n")
        self.node = self.root / "node"
        self.node.write_text(FAKE_NODE)
        self.node.chmod(self.node.stat().st_mode | stat.S_IXUSR)
        self.log = self.root / "node.log"
        self.base = base

    def intent_env(self):
        local = self.home / ".local/bin"
        local.mkdir(parents=True)
        shutil.copy(REPO / "dot_local/bin/executable_change", local / "change")
        (local / "change").chmod(0o755)
        log = self.home / ".local/share/agent-harness/change/actionlog.ts"
        log.parent.mkdir(parents=True)
        for module in ("actionlog.ts", "intent.ts", "override.ts"):
            shutil.copy(REPO / "dot_local/share/agent-harness/change" / module, log.parent)
        return {"XDG_STATE_HOME": str(self.root / "state"), "HOME": str(self.home), "AGENT_KIT_NODE": str(self.node), "FAKE_NODE_LOG": str(self.log),
                "PATH": os.pathsep.join([str(local), str(self.base / "bin"), os.environ["PATH"]])}

    def run(self, name, *args, stdin=""):
        env = {"HOME": str(self.home), "AGENT_KIT_NODE": str(self.node), "FAKE_NODE_LOG": str(self.log), "PATH": "/usr/bin:/bin"}
        done = subprocess.run([str(self.base / "bin" / name), *args], input=stdin, capture_output=True, text=True, env=env, timeout=60)
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return done, lines


class Wrappers(unittest.TestCase):
    def test_workflows_gives_the_kit_what_the_caller_typed_with_the_catalog_and_settings_filled_in(self):
        rig = Rig(self)
        db = str(rig.home / ".local/share/workflows/catalog.db")
        cfg = str(rig.home / ".config/workflows/workflows.toml")
        program = str(rig.dist / "cli.js")
        cases = [
            ("neither given", ["show", "R1"], ["--database", db, "--config", cfg, "show", "R1"]),
            ("database given", ["--database", "/x/a.db", "list"], ["--config", cfg, "--database", "/x/a.db", "list"]),
            ("database given with =", ["list", "--database=/x/a.db"], ["--config", cfg, "list", "--database=/x/a.db"]),
            ("config given", ["--config", "/x/c.toml", "list"], ["--database", db, "--config", "/x/c.toml", "list"]),
            ("config given with =", ["list", "--config=/x/c.toml"], ["--database", db, "list", "--config=/x/c.toml"]),
            ("both given", ["--database", "/x/a.db", "--config", "/x/c.toml", "list"], ["--database", "/x/a.db", "--config", "/x/c.toml", "list"]),
            ("a flag name after --", ["list", "--", "--database"], ["--database", db, "--config", cfg, "list", "--", "--database"]),
        ]
        for label, args, expected in cases:
            with self.subTest(label):
                done, lines = rig.run("workflows", *args)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(lines[:-1], [FLAG, program, *expected])

    def test_workflows_makes_the_default_catalog_folder_and_leaves_a_given_one_alone(self):
        rig = Rig(self)
        rig.run("workflows", "--database", str(rig.root / "elsewhere/a.db"), "list")
        self.assertFalse((rig.home / ".local/share/workflows").exists())
        rig.run("workflows", "list")
        self.assertTrue((rig.home / ".local/share/workflows").is_dir())

    def test_change_runs_the_kits_change_program_with_its_arguments_and_standard_input(self):
        rig = Rig(self)
        done, lines = rig.run("change", "verify", "--runner", "kgate", stdin="{}")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stderr, "provider diagnostic\n")
        self.assertEqual(lines, [FLAG, str(rig.dist / "change/main.js"), "verify", "--runner", "kgate", "stdin: {}"])

    @unittest.skipUnless(shutil.which("node"), "the intent CLI requires Node")
    def test_kit_change_forwards_intent_commands_to_local_change(self):
        rig = Rig(self)
        env = rig.intent_env()
        local = rig.home / ".local/bin"
        # Kit first, with real Node but no gh or t3: land must stop before any external action.
        (local / "node").symlink_to(shutil.which("node"))
        env["PATH"] = os.pathsep.join([str(rig.base / "bin"), str(local)])
        log = rig.root / "state/coordinator/actions.jsonl"
        intent = rig.root / "two words.json"

        def run(command, arg, status):
            result = subprocess.run(["change", command, arg], cwd=rig.root, env=env, capture_output=True,
                                    text=True, timeout=60, stdin=subprocess.DEVNULL)
            self.assertEqual(result.returncode, status, result.stderr)
            row = json.loads(log.read_text().splitlines()[-1])
            self.assertEqual(row["action"], "change-" + command)
            self.assertFalse(rig.log.exists())
            return row, result.stdout

        first, _ = run("intent", intent, 0)
        self.assertTrue(first["template"])
        self.assertTrue(intent.is_file())
        run("brief", intent, 1)  # The empty template has no approved intent.
        run("verify-intent", intent, 1)
        _, replay = run("replay", first["change_id"], 0)
        self.assertEqual(json.loads(replay), first)
        run("land", "1", 1)

    @unittest.skipUnless(shutil.which("node"), "the intent CLI requires Node")
    def test_command_routes_in_one_node_process(self):
        module = REPO / "dot_local/bin/executable_change"
        subprocess.run(["node", "-e", """
const assert = require("node:assert/strict");
const { providerCommand } = require(process.argv[1]);
assert.equal(providerCommand(), "protocol");
for (const command of ["setup", "verify", "intent-packet", "review-packet", "review-check", "outcome-map"])
  assert.equal(providerCommand(command), command);
for (const command of ["intent", "brief", "verify-intent", "replay", "land", "protocol", "", "unknown"])
  assert.equal(providerCommand(command), undefined);
""", str(module)], check=True, timeout=60)

    @unittest.skipUnless(shutil.which("node"), "the intent CLI requires Node")
    def test_forward_distinguishes_launch_failure_signal_and_exit_one(self):
        rig = Rig(self)
        env = rig.intent_env()
        log = rig.root / "state/coordinator/actions.jsonl"
        for script, status, reason in (("exit 1", 1, {}), ("kill -TERM $$", -signal.SIGTERM, {"signal": "SIGTERM"}),
                                       (None, 1, {"error_code": "ENOENT"})):
            with self.subTest(reason=reason):
                if script is None:
                    (rig.base / "bin/change").unlink()
                else:
                    rig.node.write_text(FAKE_NODE + script + "\n")
                done = subprocess.run(["change", "verify", "private-arg"], input="private-input", capture_output=True,
                                      text=True, env=env, timeout=60)
                self.assertEqual(done.returncode, status, done.stderr)
                if script is not None:
                    self.assertEqual(done.stderr, "provider diagnostic\n")
                line = log.read_text().splitlines()[-1]
                self.assertNotIn("private-", line)
                row = json.loads(line)
                self.assertEqual((row["action"], row["outcome"], row["exit"]), ("forward", "error", 1))
                self.assertEqual({k: row[k] for k in ("signal", "error_code") if k in row}, reason)
        self.assertEqual(len(log.read_text().splitlines()), 3)

    @unittest.skipUnless(shutil.which("node"), "the intent CLI requires Node")
    def test_forward_logs_one_result_per_request_without_arguments_or_stdin(self):
        rig = Rig(self)
        env = rig.intent_env()
        log = rig.root / "state/coordinator/actions.jsonl"
        for index, (args, command, status, outcome) in enumerate((
            ([], "protocol", 0, "ok"), (["verify", "private-arg"], "verify", 7, "error"),
        ), 1):
            rig.node.write_text(FAKE_NODE + f"exit {status}\n")
            done = subprocess.run(["change", *args], input="private-input", capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(done.returncode, status, done.stderr)
            self.assertEqual(done.stdout, '{"reply":"from provider"}\n')
            self.assertEqual(done.stderr, "provider diagnostic\n")
            self.assertEqual(rig.log.read_text().splitlines(), [FLAG, str(rig.dist / "change/main.js"), *args, "stdin: private-input"])
            rows = log.read_text().splitlines()
            self.assertEqual(len(rows), index)
            self.assertNotIn("private-", rows[-1])
            row = json.loads(rows[-1])
            self.assertEqual((row["action"], row["command"], row["exit"], row["outcome"]), ("forward", command, status, outcome))
            self.assertGreaterEqual(row["duration_ms"], 0)

    def test_a_wrapper_linked_under_another_path_finds_the_kit(self):
        rig = Rig(self)
        link = rig.root / "elsewhere" / "change"
        link.parent.mkdir()
        link.symlink_to(rig.base / "bin" / "change")
        env = {"HOME": str(rig.home), "AGENT_KIT_NODE": str(rig.node), "FAKE_NODE_LOG": str(rig.log), "PATH": "/usr/bin:/bin"}
        done = subprocess.run([str(link), "verify"], capture_output=True, text=True, env=env, timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(rig.log.read_text().splitlines()[:3], [FLAG, str(rig.dist / "change/main.js"), "verify"])

    def test_a_missing_kit_install_is_exit_3_naming_the_missing_file(self):
        rig = Rig(self)
        (rig.dist / "change/main.js").unlink()
        done, _ = rig.run("change")
        self.assertEqual(done.returncode, 3)
        self.assertIn("change/main.js", done.stderr)


    def test_a_refusal_leaves_one_json_line_in_the_wrapper_log(self):
        import json
        rig = Rig(self)
        (rig.dist / "cli.js").unlink()
        (rig.dist / "change/main.js").unlink()
        for name in ("workflows", "change"):
            rig.run(name, "list")
        lines = (rig.home / ".local/state/agent-kit/wrapper.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        records = [json.loads(l) for l in lines]
        self.assertEqual([r["wrapper"] for r in records], ["workflows", "change"])
        for r in records:
            self.assertEqual(r["outcome"], "refused")
            self.assertRegex(r["utc"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIn("cli.js", records[0]["reason"])
        self.assertIn("change/main.js", records[1]["reason"])

    def test_an_old_node_is_refused_and_logged(self):
        import json
        rig = Rig(self)
        rig.node.write_text("#!/bin/sh\necho 20.1.0\n")
        done, _ = rig.run("workflows", "list")
        self.assertEqual(done.returncode, 3)
        self.assertIn("too old", json.loads((rig.home / ".local/state/agent-kit/wrapper.jsonl").read_text().splitlines()[0])["reason"])

    def test_a_log_that_cannot_be_written_never_changes_the_exit(self):
        rig = Rig(self)
        (rig.dist / "cli.js").unlink()
        blocker = rig.root / "blocker"
        blocker.write_text("a file, not a folder")
        env = {"HOME": str(rig.home), "AGENT_KIT_NODE": str(rig.node), "FAKE_NODE_LOG": str(rig.log), "PATH": "/usr/bin:/bin", "XDG_STATE_HOME": str(blocker)}
        done = subprocess.run([str(rig.base / "bin" / "workflows"), "list"], capture_output=True, text=True, env=env, timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(done.returncode, 3)
        self.assertIn("cli.js", done.stderr)


if __name__ == "__main__":
    unittest.main()
