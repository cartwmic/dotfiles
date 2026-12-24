"""The documentation service's key is not in the agent programs' settings: they fetch it when they connect.

Real chezmoi renders the canonical servers and the adapters, and the real apply_harness_config.sh runs in a scratch HOME with a fake `op`
and a fake `claude` that keeps ~/.claude.json. The commands it writes are then run the way each program runs them. The key is made up.
The installed programs themselves are tried by hand with tests/op-token/proof_mcp_key.py.

    python3 tests/op-token/test_mcp_key_header.py -v
"""
import json
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/shx"))
import test_agent_access as access  # noqa: E402  (the chezmoi helper, with the local data keys the work profile needs)

HARNESS = ROOT / "dot_local/share/agent-harness"
SCRIPTS = ROOT / "dot_local/user_scripts"
WORK = "axon-work-computer"
KEY = "made-up-documentation-key"
HEADER = "CONTEXT7_API_KEY"
URL = "https://mcp.context7.com/mcp"
FAKE_OP = '''#!/bin/sh
here=${0%/bin/op}   # the scratch HOME: op_read_cached.sh runs op under another one
echo "$2" >> "$here/op-calls"
[ ! -e "$here/op-fails" ] || { echo "fake op: no network" >&2; exit 1; }
case $2 in *context7*) cat "$here/op-answer" ;; *) printf 'https://other.example.test/' ;; esac
'''
FAKE_CLAUDE = '''#!/usr/bin/env python3
import json, os, sys
path = os.path.expanduser("~/.claude.json")
data = json.load(open(path)) if os.path.exists(path) else {}
servers = data.setdefault("mcpServers", {})
args = sys.argv[2:]                      # after "mcp"
verb, rest = args[0], args[3:]           # after "-s user"
open(os.path.expanduser("~/claude-calls"), "a").write(verb + " " + " ".join(rest[:3]) + "\\n")
if verb == "remove":
    sys.exit(0 if servers.pop(rest[0], None) and not json.dump(data, open(path, "w")) else 1)
if verb == "add-json":
    servers[rest[0]] = json.loads(rest[1])
elif rest[0] == "--transport":
    headers = dict(h.split(": ", 1) for h in rest[5::2])
    servers[rest[2]] = {"type": "http", "url": rest[3], **({"headers": headers} if headers else {})}
else:
    cut = rest.index("--")
    env = dict(e.split("=", 1) for e in rest[2:cut:2])
    servers[rest[0]] = {"type": "stdio", "command": rest[cut + 1], "args": rest[cut + 2:], "env": env}
json.dump(data, open(path, "w"))
'''


def executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class McpKey(unittest.TestCase):
    def home_for(self, profile="personal"):
        """A scratch HOME as an apply leaves it before the harness step, with the rendered canonical and adapter files."""
        self.home = Path(tempfile.mkdtemp(prefix="mcp-key-")).resolve()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.share = self.home / ".local/share/agent-harness"
        (self.share / "canonical/skills").mkdir(parents=True)
        (self.share / "canonical/mcp").mkdir()
        (self.home / ".config/agent-harness").mkdir(parents=True)
        (self.home / ".config/agent-harness/op-service-token").write_text("ops_fake-token-for-tests-only")
        names = ["canonical/mcp/servers.json", *("adapters/%s/mcp-secrets.json" % h for h in ("claude", "codex", "pi"))]
        for name in names:
            path = self.share / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(access.chezmoi(profile, "execute-template", stdin=(HARNESS / (name + ".tmpl")).read_text()))
        if profile == "personal":  # its absence is what turns Antigravity off elsewhere
            shutil.copy(HARNESS / "canonical/mcp/antigravity-exclude.txt", self.share / "canonical/mcp")
        for name in ("op_read_cached.sh", "mcp_key_header.sh"):  # .chezmoiignore keeps the second off the work computer
            if (SCRIPTS / ("executable_" + name)).exists() and (profile, name) != (WORK, "mcp_key_header.sh"):
                executable(self.home / ".local/user_scripts" / name, (SCRIPTS / ("executable_" + name)).read_text())
        executable(self.home / "bin/op", FAKE_OP)
        executable(self.home / "bin/claude", FAKE_CLAUDE)
        (self.home / "op-answer").write_text(KEY)
        # What Codex hands its helper: HOME and PATH, no token.
        self.env = {"HOME": str(self.home), "PATH": "%s/bin:%s:/usr/bin:/bin" % (self.home, Path(sys.executable).parent)}
        self.cursor, self.agy = self.home / ".cursor/mcp.json", self.home / ".gemini/config/mcp_config.json"
        self.pi = self.home / ".pi/agent/mcp.json"

    def install(self, *harnesses):
        r = subprocess.run(["sh", str(SCRIPTS / "executable_apply_harness_config.sh"), *(harnesses or ["all"])], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn(KEY, r.stdout + r.stderr)
        return r.stdout

    def servers(self, path):
        return json.loads(path.read_text())["mcpServers"]

    def claude_entry(self):
        return self.servers(self.home / ".claude.json")["context7"]

    def codex_entry(self):
        return tomllib.loads((self.home / ".codex/config.toml").read_text())["mcp_servers"]["context7"]

    def commands(self):
        """The shell command each program runs for the key."""
        header = self.servers(self.pi)["context7"]["headers"][HEADER]
        self.assertEqual(header[:1], "!", "Pi's header is a command")
        return {"claude": self.claude_entry()["headersHelper"], "codex": self.codex_entry()["http_headers_helper"], "pi": header[1:]}

    def sh(self, command, **env):
        return subprocess.run(["sh", "-c", command], env={**self.env, **env}, cwd="/", capture_output=True, text=True, timeout=30)

    def holders(self):
        """Files under the scratch HOME that hold the key, without the fake op's own answer."""
        return sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*")
                      if p.is_file() and p.name != "op-answer" and KEY in p.read_text(errors="replace"))

    def plant_old_settings(self):
        """The settings as an install before this change left them: the key as text in every one."""
        old = {"type": "http", "url": URL, "headers": {HEADER: KEY}}
        for path, entry in ((self.home / ".claude.json", old), (self.pi, old), (self.cursor, old), (self.agy, {**old, "serverUrl": URL})):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"mcpServers": {"context7": entry}}))
        (self.home / ".codex").mkdir()
        (self.home / ".codex/config.toml").write_text(
            '# BEGIN CHEZMOI AGENT HARNESS MCP\n# harness-servers: context7\n[mcp_servers.context7]\nurl = "%s"\n'
            'http_headers = { "%s" = "%s" }\n# END CHEZMOI AGENT HARNESS MCP\n' % (URL, HEADER, KEY))
        for name in ("claude/mcp-resolved.json", "claude/setup-mcp.sh", "codex/mcp-resolved.json", "codex/mcp.toml", "pi/mcp-resolved.json",
                     "cursor/mcp-resolved.json", "antigravity/mcp-resolved.json"):
            path = self.share / "generated" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(KEY)

    def test_an_install_leaves_the_key_in_no_settings_or_generated_file(self):
        self.home_for()
        self.plant_old_settings()
        self.assertEqual(len(self.holders()), 12)
        self.install()
        self.assertEqual(self.holders(), [])
        for entry in (self.claude_entry(), self.codex_entry(), self.servers(self.pi)["context7"], self.servers(self.cursor)["context7"]):
            self.assertEqual(entry["url"], URL)
        self.assertEqual(self.servers(self.agy)["context7"]["serverUrl"], URL)

    def test_claude_codex_and_pi_fetch_the_key_when_they_connect(self):
        self.home_for()
        self.install()
        self.assertFalse((self.home / "op-calls").exists(), "the install itself reads no key")
        commands = self.commands()
        for program in ("claude", "codex"):
            r = self.sh(commands[program])
            self.assertEqual((r.returncode, json.loads(r.stdout)), (0, {HEADER: KEY}), program)
        r = self.sh(commands["pi"])
        self.assertEqual((r.returncode, r.stdout), (0, KEY))
        self.assertEqual(len((self.home / "op-calls").read_text().splitlines()), 1, "one read serves all three")
        self.assertEqual([p.split("/")[0] for p in self.holders()], [".cache"], "one private copy")

    def test_cursor_and_antigravity_have_the_service_without_a_header(self):
        self.home_for()
        self.install()
        self.assertEqual(self.servers(self.cursor)["context7"], {"url": URL})
        self.assertEqual(self.servers(self.agy)["context7"], {"serverUrl": URL, "disabled": False})

    def test_a_key_that_cannot_be_fetched_does_not_stop_a_program(self):
        for why in ("op fails", "no token", "no op", "no answer in time", "a key no header can carry"):
            with self.subTest(why):
                self.home_for()
                env = {}
                if why == "op fails":
                    (self.home / "op-fails").touch()
                elif why == "no token":
                    (self.home / ".config/agent-harness/op-service-token").unlink()
                elif why == "no op":
                    (self.home / "bin/op").write_text("#!/nonexistent/interpreter\n")
                elif why == "a key no header can carry":
                    (self.home / "op-answer").write_text(KEY + "\nsecond line")
                self.install()
                if why == "no answer in time":  # only now: code that reads the key at install would hang here, not fail
                    executable(self.home / "bin/op", "#!/bin/sh\nexec tail -f /dev/null\n")
                    env = {"OP_READ_TIMEOUT_SECONDS": "1"}
                commands = self.commands()
                for program in ("claude", "codex"):
                    r = self.sh(commands[program], **env)
                    self.assertEqual((r.returncode, r.stdout), (0, "{}\n"), program)
                    self.assertIn("connecting without " + HEADER, r.stderr)
                    self.assertNotIn(KEY, r.stderr)
                log = (self.home / ".local/state/agent-harness/op-read-cached.jsonl").read_text()
                left = [e for e in map(json.loads, log.splitlines()) if e["event"] == "header-left-out"]
                self.assertEqual([(e["header"], e["ref"][:15]) for e in left], [(HEADER, "op://developer/")] * 2)
                self.assertNotIn(KEY, log)

    def test_a_key_with_json_characters_arrives_whole(self):
        self.home_for()
        self.install("claude")
        (self.home / "op-answer").write_text('a"b\\c&d')
        self.assertEqual(json.loads(self.sh(self.claude_entry()["headersHelper"]).stdout), {HEADER: 'a"b\\c&d'})

    def test_claude_replaces_the_old_entry_once_and_then_leaves_it_alone(self):
        self.home_for()
        self.plant_old_settings()
        self.assertIn("context7: changed in canonical, replacing", self.install("claude"))
        self.assertIn("context7: unchanged", self.install("claude"))
        calls = [line.split()[:2] for line in (self.home / "claude-calls").read_text().splitlines()]
        self.assertEqual([verb for verb, name in calls if name == "context7"], ["remove", "add-json"])
        adapter = self.share / "adapters/claude/mcp-secrets.json"
        adapter.write_text(adapter.read_text().replace("op://developer/", "op://moved/"))
        self.assertIn("context7: changed in canonical, replacing", self.install("claude"))
        self.assertIn("op://moved/", self.claude_entry()["headersHelper"])

    def test_a_marked_key_that_is_not_a_whole_header_leaves_the_server_out(self):
        self.home_for()
        canonical = self.share / "canonical/mcp/servers.json"
        canonical.write_text(canonical.read_text().replace('"${%s}"' % HEADER, '"Bearer ${%s}"' % HEADER))
        self.assertIn("Skipping context7", self.install("pi"))
        self.assertNotIn("context7", self.servers(self.pi))
        self.assertFalse((self.home / "op-calls").exists())

    def test_the_work_computer_keeps_the_key_in_its_settings_as_before(self):
        self.home_for(WORK)
        self.install()
        old = {"type": "http", "url": URL, "headers": {HEADER: KEY}}
        self.assertEqual(self.claude_entry(), old)
        self.assertEqual(self.servers(self.pi)["context7"], old)
        self.assertEqual(self.codex_entry(), {"url": URL, "http_headers": {HEADER: KEY}})
        self.assertEqual(self.servers(self.cursor)["context7"], {"url": URL, "headers": {HEADER: KEY}})
        for path in self.share.rglob("*"):
            if path.is_file():
                for word in ("headersHelper", "headerRefs", "on-connect"):
                    self.assertNotIn(word, path.read_text(), path)


if __name__ == "__main__":
    unittest.main()
