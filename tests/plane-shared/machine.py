"""A scratch computer for the plane-shared tests: a throwaway home, the real chezmoi on the few source files the shared Plane copy touches, the real list writer
(apply_harness_config.sh), the real command and the real dotfiles-update. Stand-ins for what reaches outside: systemctl, the service, claude, op and mise. A helper, not a test file."""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402

HARNESS = "dot_local/share/agent-harness"
SOURCE = (".chezmoitemplates", ".chezmoiignore", ".chezmoidata.toml", "dot_local/share/plane-shared", "dot_local/bin/executable_plane-shared", "dot_local/bin/executable_plane-mcp",
          HARNESS + "/canonical/mcp", HARNESS + "/adapters", HARNESS + "/seats/seats.json", "dot_claude/fleet/mcp.json.tmpl", "dot_claude/fleet/mcp-scout.json.tmpl",
          "dot_claude/fleet/mcp-computer.json.tmpl", "dot_claude/fleet/mcp-homelab-chat.json.tmpl", "dot_local/user_scripts/executable_apply_harness_config.sh",
          "dot_local/user_scripts/executable_antigravity_bridge.py", "dot_local/bin/executable_pi-mcp-lazy", "dot_local/share/pi-mcp-lazy",
          "run_onchange_after_20_apply_harness_config.sh.tmpl", "run_after_95_plane_shared.sh")
ROLES_WITHOUT = ("mcp-scout.json", "mcp-computer.json", "mcp-homelab-chat.json")

STAND_INS = {
    "op": '#!/bin/sh\n[ "$1" = read ] && [ ! -e "$HOME/locked" ] || exit 1\nprintf "secret-for-tests"\n',
    "mise": '#!/bin/sh\nshift 2\nexec "$@"\n',
    # What the real `claude mcp add|remove` writes into ~/.claude.json (seen with Claude Code in a scratch home).
    "claude": '''#!/usr/bin/env python3
import json, os, sys
path = os.path.expanduser("~/.claude.json")
data = json.load(open(path)) if os.path.exists(path) else {}
servers, words = data.setdefault("mcpServers", {}), sys.argv[1:]
if words[:2] == ["mcp", "remove"]:
    if servers.pop(words[-1], None) is None:
        sys.exit(1)
elif "--transport" in words:
    at = words.index("--transport") + 2
    headers = dict(words[i + 1].split(": ", 1) for i, w in enumerate(words) if w == "--header")
    servers[words[at]] = {"type": "http", "url": words[at + 1], **({"headers": headers} if headers else {})}
else:
    at, dash = words.index("user") + 1, words.index("--")
    env = dict(words[i + 1].split("=", 1) for i, w in enumerate(words[:dash]) if w == "-e")
    servers[words[at]] = {"type": "stdio", "command": words[dash + 1], "args": words[dash + 2:], "env": env}
json.dump(data, open(path, "w"), indent=2)
''',
    # systemd as plane-shared uses it. A linked unit is a file in ~/units; an active one a file in ~/active. A started service is not run: the test's own server answers.
    "systemctl": '''#!/usr/bin/env python3
import os, socket, sys
from pathlib import Path
home, words = Path.home(), [w for w in sys.argv[1:] if w not in ("--user", "--value")]
units, active = home / "units", home / "active"
units.mkdir(exist_ok=True), active.mkdir(exist_ok=True)
with open(home / "systemctl.log", "a") as f:
    f.write(" ".join(words) + "\\n")
verb, rest = words[0], [Path(w).name for w in words[1:]]
if (home / "no-systemd").exists():
    sys.exit("Failed to connect to user scope bus")
if verb in ("link", "enable"):
    (units / rest[0]).write_text(Path(words[1]).read_text())
elif verb == "start":
    if (home / "port-taken").exists():
        sys.exit("Job for plane-shared.socket failed.")
    (active / rest[0]).touch()
elif verb == "disable":
    for u in rest[1:]:
        (units / u).unlink(missing_ok=True), (active / u).unlink(missing_ok=True)
elif verb == "is-active":
    print("active" if (active / rest[0]).exists() else "inactive")
elif verb == "show":
    print("loaded" if (units / rest[-1]).exists() else "not-found")
''',
}


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


class Machine:
    def __init__(self, test, stand_ins=STAND_INS, port=None):
        self.root = Path(tempfile.mkdtemp(prefix="plane-shared-")).resolve()
        test.addCleanup(shutil.rmtree, self.root, True)
        self.home, self.source, self.bin = self.root / "home", self.root / "source", self.root / "bin"
        self.home.mkdir(), self.bin.mkdir()
        for name in SOURCE:
            at = self.source / name
            at.parent.mkdir(parents=True, exist_ok=True)
            (shutil.copytree if (REPO / name).is_dir() else shutil.copy2)(REPO / name, at)
        (self.source / ".chezmoiexternal.toml").write_text("")
        self.port = port or free_port()
        self.edit_source(".chezmoitemplates/plane_shared", "127.0.0.1:17713", f"127.0.0.1:{self.port}")
        self.edit_source(".chezmoitemplates/plane_shared", '(eq .chezmoi.hostname "omarchy")', "true")   # this scratch computer stands for omarchy; test_elsewhere.py has the others
        config = self.root / "chezmoi.yaml"
        config.write_text("data:\n  profile: personal\n")
        self.args = ["--source", str(self.source), "--config", str(config), "--config-format", "yaml", "--destination", str(self.home)]
        chezmoi = f'#!/bin/sh\nexec {shutil.which("chezmoi")} {" ".join(self.args)} "$@"\n'
        for name, text in {**stand_ins, "chezmoi": chezmoi}.items():
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        self.env = {k: v for k, v in source_tree.chezmoi_env(self.home).items() if not k.startswith(("CHEZMOI", "CLAUDE", "AGENT_HARNESS", "PLANE"))}
        self.env.update(PATH=f"{self.bin}:{Path(sys.executable).parent}:/usr/local/bin:/usr/bin:/bin", OP_SERVICE_ACCOUNT_TOKEN="ops_fake-token-for-tests-only",
                        DOTFILES_UPDATE_CHEZMOI_ARGS=" ".join(self.args))
        for folder in (".claude", ".codex", ".pi/agent", ".cursor", ".gemini/config", ".local/share/agent-harness/canonical/skills"):
            (self.home / folder).mkdir(parents=True)

    def edit_source(self, name, old, new):
        text = (self.source / name).read_text()
        assert old in text, (name, old)
        (self.source / name).write_text(text.replace(old, new))

    def run(self, *command, ok=True):
        done = subprocess.run([str(c) for c in command], env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
        assert not ok or done.returncode == 0, (command, done.returncode, done.stdout, done.stderr)
        return done

    def apply(self):
        """A plain apply of everything, as chezmoi runs it: the files, then the scripts."""
        return self.run("chezmoi", "apply", "--no-tty")

    def update(self):
        """The real dotfiles-update; exit 3 means it holds a file back as edited here."""
        return self.run(sys.executable, REPO / "dot_local/bin/executable_dotfiles-update", "--no-pull", ok=False)

    def dotfiles_apply(self, *paths):
        """The real dotfiles-apply with named paths, as this computer's applies are run. The stand-in for the gate says yes to the commit made here."""
        git = ("git", "-C", self.source, "-c", "user.name=plane-shared tests", "-c", "user.email=plane-shared-tests@localhost")
        if not (self.source / ".git").exists():
            self.run("git", "init", "-q", "--bare", "-b", "main", self.root / "origin.git")
            self.run("git", "init", "-q", "-b", "main", self.source)
            self.run(*git, "remote", "add", "origin", self.root / "origin.git")
        self.run(*git, "add", "-A"), self.run(*git, "commit", "-q", "--allow-empty", "-m", "a change"), self.run(*git, "push", "-q", "-u", "origin", "main")
        commit = self.run(*git, "rev-parse", "HEAD").stdout.strip()
        gate = self.bin / "ci-main-status"
        gate.write_text(f"#!/bin/sh\necho 'dotfiles: GREEN  run 1 passed on {commit[:7]}, which contains {commit[:7]}; commit {commit}'\n"), gate.chmod(0o755)
        self.env["DOTFILES_APPLY_CHEZMOI_ARGS"] = " ".join(self.args)
        return self.run(sys.executable, REPO / "dot_local/bin/executable_dotfiles-apply", "--contains", commit, *paths)

    def command(self, word, ok=True):
        return self.run(self.home / ".local/bin/plane-shared", word, ok=ok)

    def entries(self):
        """The `plane` entry of each list, as the program that reads the list finds it."""
        def load(name):
            return json.loads((self.home / name).read_text())["mcpServers"].get("plane")
        found = {name: load(name) for name in (".local/share/agent-harness/canonical/mcp/servers.json", ".claude/fleet/mcp.json", ".claude.json", ".pi/agent/mcp.json",
                                               ".cursor/mcp.json", ".gemini/config/mcp_config.json")}
        found[".codex/config.toml"] = tomllib.loads((self.home / ".codex/config.toml").read_text())["mcp_servers"].get("plane")
        return found

    def kinds(self):
        return {"private" if "command" in e else "shared" if e.get("url", e.get("serverUrl")) == f"http://127.0.0.1:{self.port}/mcp" else "?" for e in self.entries().values()}

    def texts(self):
        """The lists' own text, without what differs between two homes. Claude's file is compared as data."""
        names = (*self.entries(), *(".claude/fleet/" + n for n in ROLES_WITHOUT))
        return {n: re.sub(r"127\.0\.0\.1:%d\b" % self.port, "ADDRESS", (self.home / n).read_text().replace(str(self.root), "ROOT")) for n in names}

    def log(self):
        path = self.home / ".local/state/agent-harness/plane-shared.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
