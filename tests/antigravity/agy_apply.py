"""Shared by the Antigravity tests: real chezmoi renders the canonical files for the personal profile, and the real
dot_local/user_scripts/executable_apply_harness_config.sh `antigravity` step runs under sh in a scratch HOME with a fake `op`.
The fake op answers every `op read` with a dummy value that names the reference, so no real secret is read."""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/shx"))
import test_agent_access as access  # noqa: E402  (the chezmoi helper)

APPLY = ROOT / "dot_local/user_scripts/executable_apply_harness_config.sh"
BRIDGE = ROOT / "dot_local/user_scripts/executable_antigravity_bridge.py"
HARNESS = ROOT / "dot_local/share/agent-harness"
CANONICAL = HARNESS / "canonical/mcp/servers.json.tmpl"
EXCLUDE = HARNESS / "canonical/mcp/antigravity-exclude.txt"
CLAUDE_ADAPTER = HARNESS / "adapters/claude/mcp-secrets.json.tmpl"
SKILLS = HARNESS / "canonical/skills"
GUARD = HARNESS / "hooks/executable_antigravity_guard.py"
HOOKS_TMPL = ROOT / "dot_gemini/config/modify_hooks.json.tmpl"
GEMINI_TMPL = ROOT / "dot_gemini/GEMINI.md.tmpl"
FAKE_OP = '''#!/bin/sh
echo "$*" >> "$FAKE_CALLS"
[ "$1" = read ] || exit 1
printf 'https://secret.example.test/%s' "$(printf %s "$2" | tr -c 'A-Za-z0-9' '-')"
'''


def exclusions(path=EXCLUDE):
    names = set()
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            names.add(line)
    return names


def canonical_skills():
    return sorted(d.name for d in SKILLS.iterdir() if (d / "SKILL.md").is_file())


class Apply:
    """A scratch HOME and canonical/adapter roots rendered for the personal profile (or any profile, to see the gate)."""

    def __init__(self, test, profile="personal", token=True, exclude=True, script=APPLY):
        self.script = script
        self.profile = profile
        self.tmp = Path(tempfile.mkdtemp(prefix="agy-apply-")).resolve()
        test.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        (self.home / ".gemini/config").mkdir(parents=True)
        mcp = self.tmp / "canonical/mcp"
        mcp.mkdir(parents=True)
        (mcp / "servers.json").write_text(access.chezmoi(profile, "execute-template", stdin=CANONICAL.read_text()))
        if exclude is True:  # what chezmoi deploys on the personal profile and withholds from every other
            (mcp / "antigravity-exclude.txt").write_text(EXCLUDE.read_text())
        elif exclude:
            (mcp / "antigravity-exclude.txt").write_text(exclude)
        (self.tmp / "canonical/skills").mkdir()
        for d in SKILLS.iterdir():  # one link per skill: the apply script's find does not enter a symlinked skills folder
            (self.tmp / "canonical/skills" / d.name).symlink_to(d)
        adapter = self.tmp / "adapters/claude"
        adapter.mkdir(parents=True)
        (adapter / "mcp-secrets.json").write_text(access.chezmoi(profile, "execute-template", stdin=CLAUDE_ADAPTER.read_text()))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "op").write_text(FAKE_OP)
        (self.bin / "op").chmod(0o755)
        self.calls = self.tmp / "op-calls"
        self.env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "FAKE_CALLS": str(self.calls),
                    "AGENT_HARNESS_CANONICAL_ROOT": str(self.tmp / "canonical"), "AGENT_HARNESS_ADAPTERS_ROOT": str(self.tmp / "adapters"),
                    "AGENT_HARNESS_GENERATED_ROOT": str(self.tmp / "generated"),
                    "AGENT_HARNESS_EXTERNAL_ROOT": str(self.tmp / "no-external-skills"),
                    "PI_MCP_LAZY_LIST": str(self.tmp / "no-lazy-list")}
        if token:
            self.env["OP_SERVICE_ACCOUNT_TOKEN"] = "ops_fake-token-for-tests-only"
        self.mcp = self.home / ".gemini/config/mcp_config.json"
        self.skills = self.home / ".gemini/config/skills"

    def add_server_with_a_secret(self):
        """The personal profile has no server whose key we fetch, so a made-up one stands in."""
        for path, key, entry in ((self.tmp / "canonical/mcp/servers.json", "mcpServers", {"with-key": {"type": "http", "url": "https://mcp.example.test/mcp", "headers": {"X-Key": "${EXAMPLE_KEY}"}}}),
                                 (self.tmp / "adapters/claude/mcp-secrets.json", "substitutions", {"EXAMPLE_KEY": {"op": "op://example/item/credential"}})):
            data = json.loads(path.read_text())
            data[key].update(entry)
            path.write_text(json.dumps(data))
        return self

    def run(self, harness="antigravity"):
        r = subprocess.run(["sh", str(self.script), harness], env=self.env, capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stderr
        return r

    def servers(self):
        return json.loads(self.mcp.read_text())["mcpServers"] if self.mcp.exists() else {}
