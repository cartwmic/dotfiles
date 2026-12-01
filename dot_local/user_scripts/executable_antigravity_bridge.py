#!/usr/bin/env python3
"""Bridge T3's antigravity instances to the harness files in ~/.gemini (personal profile).

T3 runs `agy acp` for each antigravity instance with GEMINI_HOME set to a private profile directory,
~/.t3/userdata/providers/antigravity/<sha256 hex of the instance id>/. T3 links only AGENTS.md, GEMINI.md and the skills folders into it, and creates an empty
config/mcp_config.json and no config/hooks.json, so an instance would run without the harness's MCP servers and shell guard.

For every profile that has a config/ folder this makes mcp_config.json and hooks.json symlinks to ~/.gemini/config/<name>. A target is replaced only when
it is missing, empty (no bytes, `{}` or an mcpServers object with no servers), or already our link; anything else is left and logged as a warning. A link is
not made while its source file does not exist yet (it would dangle).

Login sharing (config shareLogin, chezmoi data antigravity.shareLogin, default true): each profile keeps its Google login in antigravity-acp/antigravity-oauth-token
(mode 600). In every profile that has no token of its own, that path becomes a symlink to the token of the profile of instance id `antigravity` (the sha256 hex of
that string). The token is never read, copied or printed: only its path is touched. With shareLogin false, links this script made to that token are removed.

One profile only (--profile DIR, or the launch shim's GEMINI_HOME): DIR is bridged alone when it is a folder directly under --root (anything else is left alone), so the shim bridges a profile T3 made after the last
apply, at the moment an instance first runs agy (see dot_local/bin/executable_agy). The login owner is still found beside it.

Every action (a link made, a link removed, a warning, a link skipped because its source file does not exist) is one JSON line in ~/.local/state/antigravity-bridge/log.jsonl: {ts, action, profile (first 12 hex
characters), path (relative to the profile), detail}. Nothing is logged for a file that is already as wanted. Exit 0 always except for a bad argument.
Run by apply_harness_config.sh (the antigravity step); safe to run by hand any time, for example after adding an instance in T3.
"""
import argparse
import datetime
import hashlib
import json
import os
import sys
from pathlib import Path

TOKEN = Path("antigravity-acp") / "antigravity-oauth-token"
LINKED = ("mcp_config.json", "hooks.json")


def instance_dir(instance_id):
    return hashlib.sha256(instance_id.encode()).hexdigest()


class Bridge:
    def __init__(self, root, gemini, config, log, only=None, via="apply"):
        self.root, self.gemini, self.log_path, self.only, self.via = root, gemini, log, only, via
        try:
            self.config = json.loads(config.read_text())
        except (OSError, ValueError):
            self.config = {}

    def log(self, action, profile, path, detail=""):
        entry = {"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "action": action,
                 "profile": profile.name[:12], "path": str(path), "detail": detail, "via": self.via}
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError:
            pass
        print("[antigravity_bridge] %s %s %s %s" % (action, entry["profile"], path, detail))

    @staticmethod
    def empty(path):
        try:
            text = path.read_text().strip()
        except (OSError, UnicodeDecodeError):
            return False
        if not text:
            return True
        try:
            data = json.loads(text)
        except ValueError:
            return False
        return data == {} or data == {"mcpServers": {}}

    def link(self, profile, rel, source, make_parent=False):
        """Make profile/rel a symlink to source when that is safe. Returns without touching a target that is not ours or empty."""
        target = profile / rel
        if target.is_symlink():
            if os.readlink(target) == str(source):
                return
            self.log("warn-kept", profile, rel, "a link to somewhere else is already there; left as it is")
            return
        if target.exists():
            if target.is_file() and self.empty(target):
                target.unlink()
                replaced = "empty file replaced"
            else:
                self.log("warn-kept", profile, rel, "a file with content is already there; left as it is")
                return
        else:
            replaced = "missing"
        if make_parent:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not target.parent.is_dir():
            return
        os.symlink(source, target)
        self.log("link", profile, rel, replaced)

    def run(self):
        if not self.root.is_dir():
            return
        if self.only is not None:
            profiles = [self.only] if self.only.is_dir() and not self.only.is_symlink() else []
        else:
            profiles = sorted(p for p in self.root.iterdir() if p.is_dir() and not p.is_symlink())
        for profile in profiles:
            if not (profile / "config").is_dir():
                continue
            for name in LINKED:
                source = self.gemini / "config" / name
                if not source.is_file():
                    self.log("skip-source-missing", profile, Path("config") / name, "%s does not exist yet; no link made" % source)
                    continue
                self.link(profile, Path("config") / name, source)
        self.share_login(profiles)

    def share_login(self, profiles):
        owner = self.root / instance_dir(self.config.get("loginSourceInstance", "antigravity"))
        source = owner / TOKEN
        wanted = self.config.get("shareLogin") is True
        for profile in profiles:
            if profile == owner:
                continue
            target = profile / TOKEN
            if not wanted:
                if target.is_symlink() and os.readlink(target) == str(source):
                    target.unlink()
                    self.log("unlink-login", profile, TOKEN, "shareLogin is off; our link removed")
                continue
            if target.is_symlink() and os.readlink(target) == str(source):
                continue
            if os.path.lexists(target):
                continue  # the profile has a login of its own
            if not source.is_file() or source.is_symlink():
                continue  # nothing to share yet: no link, and no log line on every apply
            self.link(profile, TOKEN, source, make_parent=True)


def main(argv):
    home = Path(os.environ.get("HOME") or os.path.expanduser("~"))
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=home / ".t3/userdata/providers/antigravity")
    ap.add_argument("--gemini", type=Path, default=home / ".gemini")
    ap.add_argument("--config", type=Path, default=home / ".config/antigravity-bridge/config.json")
    state = Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state")
    ap.add_argument("--log", type=Path, default=state / "antigravity-bridge/log.jsonl")
    ap.add_argument("--profile", type=Path, help="bridge only this profile folder (the launch shim passes $GEMINI_HOME)")
    ap.add_argument("--via", default=None, help="who ran this, for the log: apply (default) or shim")
    a = ap.parse_args(argv)
    if a.profile is not None:
        profile = a.profile.absolute()
        if profile.parent != a.root.absolute():
            return 0  # not one of T3's antigravity profiles (a hand-set GEMINI_HOME, ~/.gemini itself): nothing to bridge
        Bridge(profile.parent, a.gemini, a.config, a.log, only=profile, via=a.via or "shim").run()
        return 0
    Bridge(a.root, a.gemini, a.config, a.log, via=a.via or "apply").run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
