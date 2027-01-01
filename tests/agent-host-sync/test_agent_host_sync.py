"""agent-host-sync: the agent host follows this computer, and the comparison names what differs (docs/agent-host-sync.md).

The real commands on both sides (dotfiles-apply, dotfiles-update, agent-host-sync, chezmoi, git, flock), with separate homes for the sender, agent host and mini. Stand-ins only for what is
outside: `ssh` runs the command it was given with the other home instead of on the cluster, `systemd-run` starts a detached process, and the gate, `gh` and T3's files are canned.

    python3 -m unittest discover -s tests/agent-host-sync -v
"""
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import source_slice  # noqa: E402
import source_tree  # noqa: E402
from work_data import WORK_DATA  # noqa: E402

BIN = ROOT / "dot_local/bin"
SYNC = Path(os.environ.get("AGENT_HOST_SYNC_SCRIPT") or BIN / "executable_agent-host-sync")   # a red control runs these tests against another copy
APPLY = Path(os.environ.get("DOTFILES_APPLY_SCRIPT") or BIN / "executable_dotfiles-apply")
SECRET = "cpa_not-a-real-key"
FILES = {".config/agent-harness/mini-follow", ".local/bin/agent-host-sync", ".config/agent-harness/agent-host-follow"}
GIT = {"GIT_AUTHOR_NAME": "agent-host-sync tests", "GIT_AUTHOR_EMAIL": "agent-host-sync-tests@localhost", "GIT_COMMITTER_NAME": "agent-host-sync tests",
       "GIT_COMMITTER_EMAIL": "agent-host-sync-tests@localhost", "GIT_CONFIG_NOSYSTEM": "1"}

STUBS = {
    "ci-main-status": '#!/bin/sh\necho asked >> "$HOME/gate-asked"\nselected=$(git -C "$WORLD/remote.git" rev-parse main)\n[ -e "$HOME/at-gate" ] && sh "$HOME/at-gate"\necho "dotfiles: GREEN  run 777 passed on x, which contains x; commit $selected"\n',
    "dotfiles-apply": '#!/bin/sh\nexec python3 "%s" "$@"\n' % APPLY,
    "dotfiles-update": '#!/bin/sh\nexec python3 "%s" "$@"\n' % (BIN / "executable_dotfiles-update"),
    "gh": '#!/bin/sh\n[ -e "$HOME/no-gh" ] && exit 1\necho %s\n' % SECRET,
    "t3": '#!/bin/sh\n[ "$1 $2 $4" = "thread send -" ] || exit 2\n[ -e "$HOME/no-t3" ] && exit 1\n{ echo "to $3"; cat; echo; } >> "$WORLD/messages"\n',
    # after its own flags come the command and its arguments, as systemd-run takes them
    "systemd-run": '#!/bin/sh\n[ -e "$HOME/no-systemd" ] && exit 1\nwhile [ "${1#--}" != "$1" ]; do shift; done\necho x >> "$WORLD/starts"\nsetsid sh -c \'"$@"; echo > "$WORLD/ended"\' sh "$@" &\n',
    # MODE (a file): "down" = no answer, "broken" = the connection ends after the start, "late" = the time limit there, "wait" before one of these or alone = say `asked`, then hold until `go` (`asked`, `go` and `ended` are pipes)
    "ssh": '''#!/bin/sh
while [ "$#" -gt 2 ]; do shift; done
case "$1" in
  user@control-plane) HOME="$WORLD/there" ;;
  mac-mini) HOME="$WORLD/mini" ;;
  *) exit 255 ;;
esac
export HOME
last=$2
echo "$last" >> "$WORLD/ssh.log"
mode=$(cat "$WORLD/mode" 2>/dev/null)
case "$mode" in wait*) echo > "$WORLD/asked"; read -r _ < "$WORLD/go" ;; esac
case "${mode#wait}" in
  down) exit 255 ;;
  broken) echo started; exit 255 ;;
  late) echo started; exit 124 ;;
esac
cd "$HOME" || exit 1
eval "exec ${last##* -- }"
''',
}
# The dotfiles' script for T3's settings: the window is part of the program's entry, idleCompaction is not.
SETTINGS_SCRIPT = """#!/usr/bin/env python3
import json, sys
s = json.load(sys.stdin)
s["providerInstances"]["claudeAgent"]["config"] = {"autoCompactWindow": "%s"}
s["idleCompaction"] = "%s"
print(json.dumps(s, indent=2))
"""


def git(folder, *args, **env):
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, check=True, env={**os.environ, **GIT, **env}).stdout.strip()


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n")


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("git"), "chezmoi and git needed")
class World(unittest.TestCase):
    extra_sources = {}
    homes = ("here", "there")

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="agent-host-sync-"))
        cls.w = cls.root / "world"
        cls.w.mkdir()
        cls.env = {k: v for k, v in os.environ.items() if not k.startswith(("XDG_", "T3CODE", "CODEX", "CLAUDE", "OP_"))}
        cls.env.update(GIT, HOME=str(cls.w / "here"), WORLD=str(cls.w), PATH="%s:%s" % (cls.w / "bin", os.environ["PATH"]), AGENT_HOST_SYNC_CODEX=str(cls.w / "codex.toml"))
        (cls.w / "bin").mkdir()
        (cls.w / "codex.toml").touch()
        for name, text in STUBS.items():
            (cls.w / "bin" / name).write_text(text)
            (cls.w / "bin" / name).chmod(0o755)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(cls.w / "remote.git")], check=True)
        subprocess.run(["git", "clone", "-q", str(cls.w / "remote.git"), str(cls.w / "author")], check=True, capture_output=True)
        cls.source({**cls.extra_sources, "dot_rules": "one\n", ".chezmoiignore": '{{ dig "without" "" . }}\n', "dot_config/agent-harness/create_seat-models.json": "{}\n", "dot_t3/private_userdata/modify_private_settings.json": SETTINGS_SCRIPT % ("500000", "off"),
                    "run_onchange_after_10_mark.sh": '#!/bin/sh\necho ran >> "$HOME/script-ran"\n# one\n'})
        for name in cls.homes:
            cls.make_home(cls.w / name)
        here = cls.w / "here"
        (here / ".local/bin").mkdir(parents=True)
        (here / ".local/bin/agent-host-sync").write_text(SYNC.read_text())
        (here / ".local/bin/agent-host-sync").chmod(0o755)
        (here / ".config/kgate").mkdir(parents=True)
        (here / ".config/kgate/host").write_text("# hosts\nuser@control-plane\n")
        (here / ".config/agent-harness/agent-host-follow").write_text("on\n")
        (here / ".local/share/agent-harness").mkdir(parents=True)
        shutil.copy(ROOT / "dot_local/share/agent-harness/tell_coordinator.py", here / ".local/share/agent-harness/tell_coordinator.py")
        (here / ".local/state/agent-ops").mkdir(parents=True, exist_ok=True)
        (here / ".local/state/agent-ops/coordinator-thread-id").write_text("the-coordinator\n")
        cls.installed_here(git(here / ".local/share/chezmoi", "rev-parse", "HEAD"))
        shutil.copytree(cls.w, cls.root / "saved", symlinks=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    @classmethod
    def source(cls, files):
        """Commit these source files on main; returns the commit."""
        for name, text in files.items():
            path = cls.w / "author" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git(cls.w / "author", "add", "-A")
        git(cls.w / "author", "commit", "-qm", "change")
        git(cls.w / "author", "push", "-q", "origin", "HEAD:main")
        return git(cls.w / "author", "rev-parse", "HEAD")

    @classmethod
    def installed_here(cls, commit):
        """What dotfiles-apply writes in its log after a run that ended well."""
        log = cls.w / "here/.local/state/dotfiles-apply/log.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a") as handle:
            handle.write(json.dumps({"commit": commit, "exit": 0, "dry_run": False}) + "\n")

    @classmethod
    def make_home(cls, home):
        dump(home / ".t3/userdata/settings.json", {"providerInstances": {"claudeAgent": {"driver": "claudeAgent"}, "codex": {"driver": "codex"}},
                                                   "usageLimitSources": {"hub": {"managementKey": SECRET}}, "theme": home.name})
        dump(home / ".t3/runtime/service-state.json", {"activeVersion": "1.0", "update": {"status": "committed"}})
        for name in ("claudeAgent", "codex"):
            dump(home / ".t3/caches" / (name + ".json"), {"status": "ready", "version": "1"})
        dump(home / ".config/agent-harness/seat-models.json", {"lead": {"instanceId": "claudeAgent"}, "reviewers": [{"instanceId": "codex"}]})
        dump(home / ".claude/settings.json", {"apiKeyHelper": "echo " + SECRET})
        dump(home / ".claude.json", {"mcpServers": {"context7": {"url": "https://tools.example/mcp?key=" + SECRET, "headers": {"key": SECRET}}, "rea": {"command": "/%s/rea" % home.name}}})
        (home / ".config/agent-harness/op-service-token").write_text(SECRET)
        for name in ("agent-kit", "cartwmic-homelab-v2", "coordinator", "dotfiles", "loop-engine"):
            subprocess.run(["git", "init", "-q", str(home / "git" / name)], check=True)
            git(home / "git" / name, "remote", "add", "origin", "https://github.com/owner/%s.git" % name)
        source = home / ".local/share/chezmoi"
        subprocess.run(["git", "clone", "-q", str(cls.w / "remote.git"), str(source)], check=True, capture_output=True)
        dump(home / ".config/chezmoi/chezmoi.json", {"data": {"profile": "personal"}})
        subprocess.run(["chezmoi", "--no-tty", "apply", "--force"], check=True, capture_output=True, env={**cls.env, "HOME": str(home)}, stdin=subprocess.DEVNULL)

    def setUp(self):
        self.fresh_world()

    def fresh_world(self):
        shutil.rmtree(self.w)
        shutil.copytree(self.root / "saved", self.w, symlinks=True)
        self.here, self.there = self.w / "here", self.w / "there"
        for name in ("asked", "go", "ended"):
            os.mkfifo(self.w / name)

    def wait_for(self, name):
        subprocess.run(["cat", str(self.w / name)], check=True, capture_output=True, timeout=60)

    def run_here(self, *command, **env):
        return subprocess.run([str(word) for word in command], stdin=subprocess.DEVNULL, capture_output=True, text=True, env={**self.env, **env}, timeout=90)

    def apply(self, *args):
        return self.run_here("dotfiles-apply", *args)

    def follow(self):
        self.run_here(sys.executable, SYNC, "follow")
        return self.log()[-1]

    def compare(self, *more):
        done = self.run_here(sys.executable, SYNC, "compare", *more)
        self.assertEqual(len(done.stdout.splitlines()), 1, done.stdout + done.stderr)
        self.assertNotIn(SECRET, done.stdout + done.stderr)
        return done.returncode, json.loads(done.stdout)

    def log(self):
        path = self.here / ".local/state/agent-ops/agent-host-sync.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        self.assertNotIn(SECRET, json.dumps(rows))
        return rows

    def followed(self):
        """The log's last row, once the run that dotfiles-apply started has ended."""
        self.wait_for("ended")
        return self.log()[-1]

    def head(self, home):
        return git(home / ".local/share/chezmoi", "rev-parse", "HEAD")

    def settings(self, home, **change):
        path = home / ".t3/userdata/settings.json"
        value = {**json.loads(path.read_text()), **change}
        if change:
            dump(path, value)
        return value

    def move_here(self, minutes_ago=0):
        """This computer took the newest commit that long ago."""
        moved = self.run_here("git", "-C", self.here / ".local/share/chezmoi", "pull", "-q", "--ff-only", GIT_COMMITTER_DATE="@%d +0000" % (time.time() - 60 * minutes_ago))
        self.assertEqual(moved.returncode, 0, moved.stderr)
        applied = self.run_here("chezmoi", "--no-tty", "apply", "--force")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.installed_here(self.head(self.here))

    def start_there(self):
        """What the agent host's start does before T3 runs: it applies its checkout, T3's settings too."""
        applied = self.run_here("chezmoi", "--no-tty", "apply", "--force", HOME=str(self.there))
        self.assertEqual(applied.returncode, 0, applied.stderr)

    def kept(self):
        path = self.there / ".local/state/agent-host/dotfiles-commit"
        return path.read_text() if path.exists() else None

    def rules_there(self):
        return (self.there / ".rules").read_text()

    def ssh_calls(self):
        path = self.w / "ssh.log"
        return path.read_text().splitlines() if path.exists() else []


class Mini(World):
    homes = (*World.homes, "mini")
    switch_source = ROOT / "dot_config/private_agent-harness/create_mini-follow"
    extra_sources = {"dot_config/agent-harness/" + switch_source.name: switch_source.read_text()}

    def setUp(self):
        super().setUp()
        self.switch = self.here / ".config/agent-harness/mini-follow"
        self.mini = self.w / "mini"
        (self.here / ".config/agent-harness/agent-host-follow").write_text("off\n")

    def install(self):
        done = self.apply()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.wait_for("ended")
        return [r for r in self.log() if r["action"] == "mini"]

    def test_one_install_updates_both_destinations_independently(self):
        (self.here / ".config/agent-harness/agent-host-follow").write_text("on\n")
        change = self.source({"dot_rules": "both\n"})
        self.assertEqual(self.install()[-1].get("installed"), change, self.log())
        receipts = (self.mini / ".local/state/dotfiles-apply/log.jsonl").read_text().splitlines()
        self.assertEqual(self.install()[-1]["receipt_line"], len(receipts) + 1)
        self.assertEqual(self.rules_there(), "both\n")
        self.assertEqual(self.kept(), change + "\n")
        self.assertEqual((self.mini / ".rules").read_text(), "both\n")
        self.assertTrue((self.mini / "gate-asked").exists())
        self.assertFalse((self.mini / ".local/state/agent-host/dotfiles-commit").exists())

    def test_install_asks_its_own_gate_and_can_take_a_newer_commit(self):
        change = self.source({"dot_rules": "two\n"})
        latest = self.source({"dot_rules": "three\n"})
        self.installed_here(change)
        self.follow()
        self.assertEqual((self.mini / ".rules").read_text(), "three\n")
        self.assertTrue((self.mini / "gate-asked").exists())
        self.assertFalse((self.mini / ".local/state/agent-host/dotfiles-commit").exists())
        self.assertIn(change, self.ssh_calls()[0])
        self.assertEqual(next(r["installed"] for r in self.log() if r["action"] == "mini"), latest)

    def test_offline_then_next_install_then_manual(self):
        change = self.source({"dot_rules": "two\n"})
        (self.w / "mode").write_text("down")
        offline = self.install()[-1]
        self.assertEqual((offline["outcome"], offline["reason"]), ("failed", "connection failed"))
        self.assertIn("mini", (self.w / "messages").read_text())
        (self.w / "mode").unlink()
        self.assertEqual(self.install()[-1].get("installed"), change, self.log())
        calls = self.ssh_calls()
        (self.w / "mode").write_text("down")
        self.switch.write_text("off\n")
        self.source({"dot_rules": "three\n"})
        self.assertEqual(self.install()[-1]["outcome"], "disabled")
        self.assertEqual(self.switch.read_text(), "off\n")
        self.assertEqual(self.ssh_calls(), calls)
        self.assertEqual((self.mini / ".rules").read_text(), "two\n")

    def test_busy_mini_keeps_the_workers_lock_and_retries_next_install(self):
        lock = self.mini / ".mini-worker-lock"
        lock.mkdir(mode=0o700)
        change = self.source({"dot_rules": "two\n"})
        self.assertEqual(self.install()[-1]["outcome"], "busy")
        self.assertFalse((self.mini / "gate-asked").exists())
        self.assertIn("busy", (self.w / "messages").read_text())
        lock.rmdir()
        self.assertEqual(self.install()[-1].get("installed"), change, self.log())
        self.assertFalse(lock.exists())

    def test_same_revision_installed_again_while_offline_still_retries(self):
        change = self.source({"dot_rules": "two\n"})
        (self.w / "mode").write_text("waitdown")
        self.assertEqual(self.apply().returncode, 0)
        self.wait_for("asked")
        (self.w / "mode").unlink()
        try:
            self.install()
        finally:
            subprocess.run(["sh", "-c", 'echo > "$1"', "sh", str(self.w / "go")], check=True, timeout=60)
            self.wait_for("ended")
        self.assertEqual((self.mini / ".rules").read_text(), "two\n")
        self.assertEqual([r["commit"] for r in self.log() if r["action"] == "mini" and r.get("commit")], [change, change])

    def test_second_install_during_first_reaches_the_mini_without_a_third(self):
        self.source({"dot_rules": "two\n"})
        gate = self.mini / "at-gate"
        gate.write_text('echo > "$WORLD/asked"\nread -r _ < "$WORLD/go"\n')
        self.assertEqual(self.apply().returncode, 0)
        self.wait_for("asked")
        gate.unlink()
        try:
            latest = self.source({"dot_rules": "three\n"})
            self.install()
        finally:
            subprocess.run(["sh", "-c", 'echo > "$1"', "sh", str(self.w / "go")], check=True, timeout=60)
            self.wait_for("ended")
        self.assertFalse((self.w / "messages").exists(), self.log())
        self.assertEqual((self.mini / ".rules").read_text(), "three\n")
        self.assertIn(latest, self.ssh_calls()[-1])

    def test_a_build_cannot_enter_while_the_mini_is_installing(self):
        (self.mini / "at-gate").write_text('echo > "$WORLD/asked"\nread -r _ < "$WORLD/go"\n')
        self.assertEqual(self.apply().returncode, 0)
        self.wait_for("asked")
        try:
            lock = self.mini / ".mini-worker-lock"
            with self.assertRaises(FileExistsError):
                lock.mkdir(mode=0o700)
            self.assertEqual(lock.stat().st_mode & 0o777, 0o700)
        finally:
            subprocess.run(["sh", "-c", 'echo > "$1"', "sh", str(self.w / "go")], check=True, timeout=60)
            self.wait_for("ended")
        self.assertEqual(next(r["outcome"] for r in self.log() if r["action"] == "mini"), "applied")

    def test_edit_stops_scripts_and_is_reported(self):
        (self.mini / ".rules").write_text("my edit\n")
        self.source({"dot_rules": "two\n", "run_onchange_after_10_mark.sh": "#!/bin/sh\ntouch ran-again\n"})
        self.assertEqual(self.install()[-1]["outcome"], "held")
        self.assertEqual((self.mini / ".rules").read_text(), "my edit\n")
        self.assertFalse((self.mini / ".mini-worker-lock").exists())
        self.assertIn(".rules", (self.w / "messages").read_text())
        self.assertFalse((self.mini / "ran-again").exists())


class Following(World):
    # --- the examples the owner approved

    def test_a_new_rule_installed_here_is_there_right_after(self):
        chosen = {"defaultModelSelection": {"instanceId": "claudeAgent", "model": "m"}, "sidebarAutoSettleAfterDays": 5, "backgroundCompactionEnabled": False, "sidebarAutoSettleKeepPullRequests": False}
        self.settings(self.here, **chosen)   # sidebarAutoSettleOnMerge is not set here: T3's default
        self.settings(self.there, autoResumeLimitedThreads=True, sidebarAutoSettleAfterDays=9, sidebarAutoSettleOnMerge=False)
        change = self.source({"dot_rules": "two\n", "run_onchange_after_10_mark.sh": '#!/bin/sh\necho ran >> "$HOME/script-ran"\n# two\n'})
        done = self.apply("--contains", change, "--whole-commit")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        row = self.followed()
        self.assertEqual((row["action"], row["commit"], row["following"], row["outcome"], row["reason"], row["minutes_behind"]), ("follow", change, True, "followed", None, 0))
        self.assertIn("seconds", row)
        self.assertEqual((self.rules_there(), self.head(self.there), self.kept(), (self.there / "script-ran").read_text()), ("two\n", change, change + "\n", "ran\nran\n"))
        after = self.settings(self.there)
        self.assertEqual({key: after[key] for key in chosen}, chosen)
        self.assertNotIn("sidebarAutoSettleOnMerge", after)
        self.assertEqual((after["autoResumeLimitedThreads"], after["theme"], after["usageLimitSources"]["hub"]["managementKey"]), (True, "there", SECRET))   # no other key is touched
        self.assertEqual((self.there / ".t3/userdata/settings.json").stat().st_mode & 0o777, 0o600)
        self.assertRegex(self.ssh_calls()[0], r" -- timeout 900 python3 -I - there-apply ")   # the time limit is inside
        self.assertFalse((self.there / "gate-asked").exists())   # this computer asked; the commit decides there

    def test_a_newer_tested_version_that_is_not_installed_here_does_not_go_there_and_one_that_is_there_goes_back(self):
        self.source({"dot_rules": "two\n"})
        self.move_here()
        mine = self.head(self.here)
        self.source({"dot_rules": "three\n"})
        self.assertEqual(self.follow()["outcome"], "followed")
        self.assertEqual((self.rules_there(), self.head(self.there)), ("two\n", mine))
        git(self.here / ".local/share/chezmoi", "pull", "-q", "--ff-only")   # the checkout here moved on, and nothing was installed from it
        git(self.there / ".local/share/chezmoi", "pull", "-q", "--ff-only")   # the agent host is ahead
        self.start_there()
        self.assertEqual(self.rules_there(), "three\n")
        self.assertEqual(self.follow()["outcome"], "followed")
        self.assertEqual((self.rules_there(), self.head(self.there), self.kept()), ("two\n", mine, mine + "\n"))

    def test_the_agent_host_keeps_the_commit_for_its_starts_also_when_it_cannot_take_it_now(self):
        change = self.source({"dot_rules": "two\n"})
        self.move_here()
        dump(self.there / ".t3/runtime/service-state.json", {"update": {"status": "pending"}})
        self.assertEqual(self.follow()["outcome"], "skipped")
        self.assertEqual((self.rules_there(), self.kept()), ("one\n", change + "\n"))

    def test_a_change_that_would_end_a_chat_waits_for_the_next_start_and_the_rest_arrives(self):
        self.source({"dot_rules": "two\n", "dot_t3/private_userdata/modify_private_settings.json": SETTINGS_SCRIPT % ("300000", "on")})
        self.move_here()
        self.settings(self.here, sidebarAutoSettleAfterDays=5)
        before = self.settings(self.there)
        self.assertEqual(self.follow()["outcome"], "followed")
        self.assertEqual((self.rules_there(), self.settings(self.there)), ("two\n", {**before, "sidebarAutoSettleAfterDays": 5}))
        self.start_there()
        after = self.settings(self.there)
        self.assertEqual((after["providerInstances"]["claudeAgent"]["config"], after["idleCompaction"], after["sidebarAutoSettleAfterDays"]), ({"autoCompactWindow": "300000"}, "on", 5))

    def test_switched_off_it_is_sent_once_more_and_the_agent_host_forgets_the_commit(self):
        switch = self.here / ".config/agent-harness/agent-host-follow"
        switch.write_text("off\n")
        row = self.follow()
        self.assertEqual((row["outcome"], row["reason"], self.ssh_calls()), ("skipped", "following is switched off", []))   # it never followed
        switch.write_text("on\n")
        self.follow()
        self.assertIsNotNone(self.kept())
        change = self.source({"dot_rules": "off\n"})
        self.move_here()
        switch.write_text("off\n")
        (self.w / "mode").write_text("down")
        self.assertEqual(self.follow()["reason"], "the agent host cannot be reached")
        (self.w / "mode").unlink()
        row = self.follow()   # so it is sent with the next apply here
        self.assertEqual((row["outcome"], row["following"], self.rules_there(), self.head(self.there), self.kept()), ("followed", False, "off\n", change, None))
        calls = len(self.ssh_calls())
        self.assertEqual((self.follow()["reason"], len(self.ssh_calls())), ("following is switched off", calls))

    # --- when and how often

    def test_a_file_left_waiting_here_is_new_there(self):
        change = self.source({"dot_rules": "two\n", "dot_other": "new\n"})
        self.assertEqual(self.apply("--contains", change, "--leave-pending", "~/.rules", "~/.other").returncode, 0)
        self.assertEqual(self.followed()["outcome"], "followed")
        self.assertEqual(((self.here / ".rules").read_text(), self.rules_there()), ("one\n", "two\n"))
        self.assertEqual(self.compare()[0], 0)

    def test_the_seat_list_follows_too_and_one_that_is_missing_or_broken_here_leaves_the_one_there_alone(self):
        mine, theirs = (home / ".config/agent-harness/seat-models.json" for home in (self.here, self.there))
        mine.write_text('{"lead": {"instanceId": "claudeAgent", "model": "new"},\n "reviewers": [{"instanceId": "codex"}]}\n')   # the owner's own layout is kept
        self.assertEqual(self.compare()[1]["different"], ["setting seat-models.json"])
        self.assertEqual(self.follow()["outcome"], "followed")
        self.assertEqual((theirs.read_text(), theirs.stat().st_mode), (mine.read_text(), mine.stat().st_mode))
        self.assertEqual(self.compare()[0], 0)
        good, before = theirs.read_text(), theirs.stat().st_ino
        self.follow()
        self.assertEqual(theirs.stat().st_ino, before)   # the same list is not written again
        for broken in ("{", None):
            with self.subTest(broken):
                mine.write_text(broken) if broken else mine.unlink()
                self.assertEqual(self.follow()["outcome"], "followed")
                self.assertEqual(theirs.read_text(), good)
        mine.write_text(good)
        theirs.write_text("{")
        self.follow()
        self.assertEqual(theirs.read_text(), good)

    def test_an_apply_by_path_does_too_and_a_dry_run_or_a_refused_one_does_not(self):
        change = self.source({"dot_rules": "two\n"})
        self.assertEqual(self.apply("--dry-run").returncode, 0)
        self.assertEqual(self.apply("--contains", change, "--nonsense").returncode, 2)
        self.assertEqual(self.apply("--contains", change, "~/.rules").returncode, 0)
        self.followed()
        self.assertEqual(([row["commit"] for row in self.log()], (self.w / "starts").read_text()), ([change], "x\n"))
        self.assertEqual(self.rules_there(), "two\n")

    def test_the_apply_here_waits_for_nothing_and_the_lock_is_held_until_the_apply_there_ended(self):
        (self.w / "mode").write_text("wait")
        done = self.apply("--contains", self.source({"dot_rules": "two\n"}), "--whole-commit")   # it ends while the agent host still hangs
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.wait_for("asked")
        self.assertEqual(self.log(), [])
        with open(self.here / ".local/state/agent-ops/t3-nightly.lock", "a") as lock:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            subprocess.run(["sh", "-c", 'echo > "$1"', "sh", str(self.w / "go")], check=True, timeout=60)
            self.assertEqual(self.followed()["outcome"], "followed")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)   # free again

    def test_an_agent_host_that_cannot_be_reached_is_skipped_and_catches_up_the_next_time(self):
        (self.w / "mode").write_text("down")
        done = self.apply("--contains", self.source({"dot_rules": "two\n"}), "--whole-commit")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        row = self.followed()
        self.assertEqual((row["outcome"], row["reason"]), ("skipped", "the agent host cannot be reached"))
        self.assertEqual(self.rules_there(), "one\n")
        (self.w / "mode").unlink()
        self.apply("--contains", self.source({"dot_other": "new\n"}), "--whole-commit")
        self.assertEqual(self.followed()["outcome"], "followed")
        self.assertEqual((self.rules_there(), (self.there / ".other").read_text()), ("two\n", "new\n"))

    def test_minutes_behind_count_from_the_first_commit_the_agent_host_missed(self):
        self.source({"dot_rules": "two\n"})
        self.move_here(minutes_ago=130)
        self.source({"dot_rules": "three\n"})
        self.move_here(minutes_ago=5)
        self.assertEqual(self.follow()["minutes_behind"], 130)

    def test_nothing_is_done_while_the_lock_is_taken(self):
        self.source({"dot_rules": "two\n"})
        self.move_here()
        with open(self.here / ".local/state/agent-ops/t3-nightly.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            row = self.follow()
        self.assertEqual((row["outcome"], row["reason"], self.ssh_calls()), ("skipped", "a T3 update or another run has the lock", []))

    def test_nothing_is_done_while_t3_updates_there_or_when_that_cannot_be_read(self):
        self.source({"dot_rules": "two\n"})
        self.move_here()
        state = self.there / ".t3/runtime/service-state.json"
        for text in (json.dumps({"update": {"status": "pending"}}), "{", json.dumps({"update": {"status": "a new word"}}), None):
            with self.subTest(text):
                state.write_text(text) if text else state.unlink()
                before, row = self.settings(self.there, sidebarAutoSettleAfterDays=9), self.follow()
                self.assertEqual((row["outcome"], row["reason"], self.rules_there(), self.settings(self.there)), ("skipped", "dotfiles-apply there: t3-updates", "one\n", before))
        dump(state, {"activeVersion": "1.0"})   # no update at all
        self.assertEqual(self.follow()["outcome"], "followed")

    def test_what_t3_writes_while_the_five_settings_are_set_is_kept(self):
        code = """import importlib.machinery as m, json, types
s = types.ModuleType("s"); m.SourceFileLoader("s", %r).exec_module(s)
dumps, times = json.dumps, []
def slow(value, **more):   # T3 writes the file in the moment before ours is written
    if len(times) < %d:
        times.append(1); live = s.load(s.SETTINGS); live["theme"] += "x"; open(s.SETTINGS, "w").write(dumps(live))
    return dumps(value, **more)
s.json = types.SimpleNamespace(loads=json.loads, load=json.load, dumps=slow)
print(s.set_chosen({"sidebarAutoSettleAfterDays": 5}))"""
        for writes, said, days, theme in ((9, "T3 kept writing its settings file there", None, "therexxx"), (1, "None", 5, "therexxxx")):
            with self.subTest(writes):
                done = self.run_here(sys.executable, "-B", "-c", code % (str(SYNC), writes), HOME=str(self.there))
                after = self.settings(self.there)
                self.assertEqual((done.stdout.strip(), after.get("sidebarAutoSettleAfterDays"), after["theme"]), (said, days, theme), done.stderr)

    def test_a_script_that_fails_there_is_a_failure_and_the_settings_arrive_all_the_same(self):
        self.source({"dot_rules": "two\n", "run_onchange_after_10_mark.sh": '#!/bin/sh\n[ ! -e "$HOME/no-script" ]\n'})
        self.move_here()
        self.settings(self.here, sidebarAutoSettleAfterDays=5)
        (self.there / "no-script").touch()
        row = self.follow()
        self.assertEqual((row["outcome"], row["reason"]), ("failed", "dotfiles-apply there: failed"))
        self.assertEqual((self.rules_there(), self.settings(self.there)["sidebarAutoSettleAfterDays"]), ("two\n", 5))

    def test_a_commit_installed_here_while_a_run_is_at_work_arrives_too_however_that_run_ends(self):
        for ending, outcome in (("", "followed"), ("down", "skipped"), ("late", "failed")):
            with self.subTest(outcome):
                self.fresh_world()
                (self.w / "mode").write_text("wait" + ending)
                self.assertEqual(self.apply("--contains", self.source({"dot_rules": "two\n"}), "--whole-commit").returncode, 0)
                self.wait_for("asked")
                (self.w / "mode").unlink()
                self.assertEqual(self.apply("--contains", self.source({"dot_rules": "three\n"}), "--whole-commit").returncode, 0)
                self.assertEqual(self.followed()["reason"], "a T3 update or another run has the lock")
                subprocess.run(["sh", "-c", 'echo > "$1"', "sh", str(self.w / "go")], check=True, timeout=60)
                self.assertEqual(self.followed()["outcome"], "followed")
                self.assertEqual((self.rules_there(), [row["outcome"] for row in self.log()]), ("three\n", ["skipped", outcome, "followed"]))

    def test_a_process_that_cannot_be_started_is_one_line_and_no_failure(self):
        (self.here / "no-systemd").touch()
        done = self.apply("--contains", self.source({"dot_rules": "two\n"}), "--whole-commit")
        self.assertEqual((done.returncode, done.stdout.count("the agent host was not told about this commit")), (0, 1), done.stdout + done.stderr)
        self.assertFalse((self.w / "starts").exists())

    def test_a_file_edited_there_is_kept_and_the_run_is_a_failure(self):
        self.source({"dot_rules": "two\n"})
        self.move_here()
        (self.there / ".rules").write_text("edited by hand\n")
        row = self.follow()
        self.assertEqual((row["outcome"], row["reason"]), ("failed", "dotfiles-apply there: held"))
        self.assertEqual(self.rules_there(), "edited by hand\n")
        mine = self.head(self.there)
        self.source({"dot_rules": "three\n"})   # main moves on; what somebody types there must not take that
        dump(self.there / ".t3/userdata/settings.json", before := {**self.settings(self.there), "providerInstances": {"claudeAgent": {"driver": "claudeAgent"}}})   # a change that waits for the next start
        refused = self.run_here("dotfiles-update", "--take-source", "~/.rules", HOME=str(self.there))
        self.assertEqual((refused.returncode, self.rules_there(), self.head(self.there)), (1, "edited by hand\n", mine), refused.stdout + refused.stderr)
        self.assertIn("dotfiles-apply --kept-commit --take-source PATH", refused.stdout)
        done = self.run_here("dotfiles-apply", "--kept-commit", "--take-source", "~/.rules", HOME=str(self.there))
        self.assertEqual((done.returncode, self.rules_there(), self.head(self.there), self.settings(self.there)), (0, "two\n", mine, before), done.stdout + done.stderr)

    def test_the_time_limit_there_and_a_broken_connection_are_failures(self):
        (self.w / "mode").write_text("late")
        row = self.follow()
        self.assertEqual((row["outcome"], row["reason"]), ("failed", "it did not end within 900 seconds"))
        (self.w / "mode").write_text("broken")
        short = self.w / "short-limit"   # the lock stays taken until the limit there has passed: 2 seconds in this copy
        short.write_text(SYNC.read_text().replace("FOLLOW_LIMIT = 900", "FOLLOW_LIMIT = 2"))
        self.run_here(sys.executable, short, "follow")
        row = self.log()[-1]
        self.assertEqual((row["outcome"], row["reason"]), ("failed", "the connection broke"))
        self.assertGreaterEqual(row["seconds"], 2)


    def test_the_dotfiles_apply_from_before_this_version_starts_the_first_run(self):
        self.run_here(sys.executable, SYNC, "follow", self.head(self.here))   # it still names the commit
        self.assertEqual(self.log()[-1]["outcome"], "followed")

    def test_an_older_log_line_without_the_switch_is_no_reason_to_send_anything(self):
        (self.here / ".config/agent-harness/agent-host-follow").write_text("off\n")
        (self.here / ".local/state/agent-ops/agent-host-sync.jsonl").write_text(json.dumps({"action": "follow", "outcome": "skipped"}) + "\n")
        self.assertEqual((self.follow()["reason"], self.ssh_calls()), ("following is switched off", []))

    def test_an_agent_there_cannot_install_anything_by_itself_while_it_follows(self):
        self.follow()
        mine = self.head(self.there)
        newer = self.source({"dot_rules": "two\n"})
        for words in ((), ("--contains", newer, "--whole-commit"), ("~/.rules",)):
            done = self.run_here("dotfiles-apply", *words, HOME=str(self.there))
            self.assertEqual((done.returncode, "follows another computer" in done.stdout + done.stderr), (1, True), done.stdout + done.stderr)
        self.assertEqual((self.head(self.there), self.rules_there()), (mine, "one\n"))



class Placement(unittest.TestCase):
    def setUp(self):
        import runpy
        self.sync = runpy.run_path(str(SYNC))

    def test_desktop_ceiling_and_independent_pod_and_node_limits(self):
        gib = 2**30
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "pressure").mkdir()
            for name, value in {"memory.current": 13*gib, "memory.high": 16*gib, "memory.max": 20*gib,
                                "memory.pressure": "full avg60=0", "pressure/memory": "full avg60=0",
                                "meminfo": "MemAvailable: 2097152 kB"}.items():
                (root / name).write_text(str(value))
            def room(reserve=gib, desktop=False):
                return self.sync["memory_room"](root, reserve, desktop, proc=root)
            self.assertTrue(room(gib-1, desktop=True))
            self.assertFalse(room(desktop=True))
            self.assertTrue(room())
            (root / "meminfo").write_text("MemAvailable: 1048576 kB")
            self.assertFalse(room())
            (root / "meminfo").write_text("MemAvailable: 2097152 kB")
            (root / "memory.high").write_text(str(14*gib))
            self.assertFalse(room())
            (root / "memory.high").write_text("max")
            for source in ("pressure/memory", "memory.pressure"):
                (root / source).write_text("full avg60=5")
                self.assertFalse(room())
                (root / source).write_text("full avg60=0")

    def test_placement_requires_a_clean_matching_host_project_and_commit(self):
        import t3_store
        project = self.sync["lead_project"]
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            root = home / "git/dotfiles"
            root.mkdir(parents=True)
            git(root, "init", "-q")
            git(root, "commit", "--allow-empty", "-m", "base")
            request = dict(project="dotfiles", commit=git(root, "rev-parse", "HEAD"))
            for auto in (1, 0):
                t3_store.add(home / ".t3", "projection_projects", project_id=str(auto), workspace_root=str(root),
                             archived_at=None, deleted_at=None, auto_pull=auto)
            self.assertEqual(project(home, request), {"projectId":"0"})
            self.assertEqual(project(home, dict(request, commit="older")), {"wait":"project revision"})
            self.assertEqual(project(home, dict(request, project="other")), {"wait":"project"})
            (root / "dirty").touch()
            self.assertEqual(project(home, request), {"wait":"project revision"})

    def test_only_the_exact_reserved_call_can_be_repeated(self):
        reserve, confirm = self.sync["reserved_call"], self.sync["confirm_destination"]
        target = dict(environmentId="host", projectId="there")
        call = dict(clientRequestId="run", task="brief", target=target, mode="async")
        request = dict(expires=2)
        link = dict(parent="caller", admission=request, call=call, **target)
        start = dict(run="run", id="", link=link)
        answer = dict(destination="agent-host", **target)
        for route in (dict(wait="host memory"), dict(answer, projectId="changed"), dict(answer, environmentId="other")):
            with self.assertRaises(self.sync["NotNow"]):
                confirm(link, route, False, 1)
        for caller, args in (("wrong", call), ("caller", dict(call, task="changed")), ("caller", dict(call, target={}))):
            with self.assertRaises(self.sync["NotNow"]):
                reserve(start, caller, args)
        for local, now in ((True, 1), (False, 2)):
            with self.assertRaises(self.sync["NotNow"]):
                confirm(link, answer, local, now)
        self.assertEqual(reserve(start, "caller", call), request)
        confirm(link, answer, False, 1)
        self.assertEqual(reserve(start, "caller", call), request)
        for changed in (dict(call, clientRequestId="new"), dict(call, isolation="worktree")):
            with self.assertRaises(self.sync["NotNow"]):
                reserve(start, "caller", changed)

    def test_two_offers_before_a_reading_cannot_both_start_on_the_same_plan(self):
        check = self.sync["check_other_starts"]
        original = dict(key="codex", run="a", link=dict(sentAt=10, reading=8))
        second = dict(key="codex", run="b", link=dict(reading=10))
        check(original, [original, second])
        with self.assertRaises(self.sync["NotNow"]):
            check(second, [original, second])
        check(dict(second, key="other"), [original, second])
        second["link"]["reading"] = 11
        check(second, [original, second])

    def test_send_uses_current_pace_and_only_an_authorized_override(self):
        check = self.sync["check_budget"]
        request = dict(revision=3, top=False, expires=10)
        start = dict(key="codex", link=dict(admission=request))
        reading = dict(revision=3, confirmed_revision=3, agent_host="confirmed", stopped_plans=[],
                       off=False, paces=[dict(plan="codex", over_pace=False)])
        check(start, reading, 1)
        reading["paces"][0]["over_pace"] = True
        with self.assertRaises(self.sync["NotNow"]):
            check(start, reading, 2)
        request["top"] = True
        check(start, reading, 2)
        for change in (dict(revision=4), dict(stopped_plans=[dict(plan="codex")])):
            with self.assertRaises(self.sync["NotNow"]):
                check(start, dict(reading, **change), 2)
        with self.assertRaises(self.sync["NotNow"]):
            check(start, reading, 10)
        for change in (dict(paces=[]), dict(confirmed_revision=2), dict(agent_host="unknown"),
                       dict(paces=[dict(plan="codex", over_pace=None)])):
            with self.assertRaises(self.sync["NotNow"]):
                check(start, dict(reading, **change), 2)

    def test_unreachable_host_keeps_the_reservation_unsent(self):
        link = dict(environmentId="host", projectId="project", admission=dict(expires=10))
        with self.assertRaises(self.sync["NotNow"]):
            self.sync["confirm_destination"](link, dict(wait="host unavailable"), False, 1)
        self.assertNotIn("sentAt", link)

    def test_host_activity_returns_only_the_meter_intervals_in_history(self):
        import sqlite3
        import t3_store
        from contextlib import closing
        activity = self.sync["host_activity"]
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            for run, start, end in (("old", "1", "2"), ("cross", "2", "4"), ("live", "5", None)):
                t3_store.add(home, "orchestration_v2_projection_runs", thread_id="child", run_id=run,
                             provider_instance_id="codex", status="completed" if end else "running",
                             requested_at=start, completed_at=end, payload_json="{}")
            with closing(sqlite3.connect(home / "userdata/statev2.sqlite")) as db:
                self.assertCountEqual(activity(db, "3"), [("codex", "", "2", "4"), ("codex", "", "5", None)])

    def test_memory_limits_include_the_next_start_and_pending_reservations(self):
        fits = self.sync["fits"]
        self.assertTrue(fits("full avg10=0 avg60=4.99 avg300=0", 12, 13, 14, 0))
        self.assertFalse(fits("full avg60=5.00", 1, 13, 14, 1))
        self.assertFalse(fits("full avg60=0", 11, 13, 14, 2))
        self.assertFalse(fits("full avg60=0", 11, 14, 12, 1))
        for psi in ("", "some avg60=0", "full avg60=nan", "full avg60=-1"):
            with self.assertRaises(ValueError):
                fits(psi, 1, 13, 14, 1)

    def test_a_missing_memory_reading_cannot_give_permission_to_start(self):
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(FileNotFoundError):
            self.sync["memory_room"](Path(folder), 1, desktop=True)

    def test_stop_receipt_must_cover_this_host_and_this_revision(self):
        ready = self.sync["stop_received"]
        queue = dict(confirmed_environment="host", revision=2, confirmed_revision=2, stopped_plans=[])
        self.assertTrue(ready(queue, "host", 2))
        self.assertFalse(ready(queue, "other", 2))
        self.assertFalse(ready(queue, "host", 1))
        self.assertFalse(ready(dict(queue, confirmed_revision=1), "host", 2))
        self.assertFalse(ready(dict(queue, stopped_plans=["a"]), "host", 2))

    def test_the_selected_host_must_match_the_installed_programs_and_project(self):
        check = self.sync["checked_target"]
        here = dict(things={"commit": "base", "agent program a": True, "project dotfiles": "origin"}, versions=dict(t3="one"))
        there = dict(here, wrong=[], waits=None)
        answer = dict(environmentId="host", projectId="other", comparison=there)
        request = dict(provider="a", project="dotfiles")
        self.assertEqual(check("host", request, here, answer)["destination"], "agent-host")
        for change in (dict(versions=dict(t3="older")), dict(waits="update"), dict(wrong=["settings"]),
                       dict(things=dict(commit="different"))):
            altered = dict(answer, comparison=dict(there, **change))
            self.assertEqual(check("host", request, here, altered)["wait"], "host out of step")
        for reason in ("project revision", "host stops", "host memory"):
            self.assertEqual(check("host", request, here, dict(answer, wait=reason)), {"wait": reason})
        self.assertEqual(check("wrong", request, here, answer)["wait"], "link changed")

    def test_missing_or_unauthorized_models_cannot_take_the_job(self):
        ready = self.sync["model_ready"]
        cache = dict(enabled=True, status="ready", auth=dict(status="authenticated"), models=[dict(slug="model")])
        self.assertTrue(ready(cache, "a", "model"))
        proxy = dict(cache, auth=dict(status="unknown"))
        self.assertTrue(ready(proxy, "codex", "model"))
        self.assertFalse(ready(proxy, "a", "model"))
        self.assertFalse(ready(cache, "a", "missing"))
        self.assertFalse(ready(dict(cache, enabled=False), "a", "model"))
        self.assertFalse(ready(dict(cache, auth=dict(status="unauthenticated")), "a", "model"))


class RelayReports(World):
    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(ROOT / "tests/fleet-view"))
        import sqlite_fixture
        source = Path(".local/share/agent-harness/workflow_clients/fleet_sources.py")
        (self.here / source).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "dot_local/share/agent-harness/workflow_clients/fleet_sources.py", self.here / source)
        self.report = "one line\n" + "long report " * 100 + "\nlast line"
        self.nonce = "11111111-1111-4111-8111-111111111111"
        self.file = self.there / ".local/state/agent-ops/relay-reports" / (self.nonce + ".json")
        self.row = dict(thread="the-coordinator", environment="desktop", relay="relay", nonce=self.nonce,
                        sentAt="2026-12-30T15:02:47.181Z", text=self.report, state="unconfirmed",
                        message=self.report + "\nJob: checks\nSeat: as the-coordinator")
        dump(self.file, self.row)
        for home, name in [(self.here, "desktop"), (self.there, "pod")]:
            (home / ".t3/userdata/environment-id").write_text(name)
            sqlite_fixture.make_db(home / ".t3/userdata/statev2.sqlite").close()
        self.messages = self.w / "messages"
        (self.w / "bin/t3").write_text("""#!/usr/bin/env python3
import json,os,sqlite3,sys
from pathlib import Path
sys.path.insert(0, %r)
import sqlite_fixture
if sys.argv[1:3] == ['environment','list']:
    print('[{"label":"agent-host","environmentId":"pod"}]')
    sys.exit()
assert sys.argv[1:] == ['thread','send','the-coordinator','-']
text = sys.stdin.read()
with open(Path(os.environ['WORLD'])/'messages','a') as f:
    f.write(text+'\\n')
with sqlite3.connect(Path.home()/'.t3/userdata/statev2.sqlite') as db:
    sqlite_fixture.add_message(db,'the-coordinator','m','user','2099-01-01T00:00:00Z',text)
sys.exit(1)  # accepted, but the caller did not receive confirmation
""" % str(ROOT / 'tests/fleet-view'))

    def tick(self):
        return self.run_here(sys.executable, ROOT / "dot_local/share/agent-harness/workflow_clients/notice_delivery.py", "tick")

    def question(self, answer=False, cancelled=False, parent="parent"):
        import sqlite3
        key = "linked-" + "a"*32
        child = dict(threadId="job", environmentId="pod", runId="run", stoppedThere=cancelled)
        payload = dict(remoteChild=child, completedAt="2026-12-30T12:00:00Z" if not cancelled else "2026-12-30T13:00:00Z",
                       status="cancelled" if cancelled else "completed")
        if answer:
            payload["prompt"] = f"Answer {key} card Main: private answer"
        elif not cancelled:
            payload["result"] = f"Linked question {key} from pod job for parent. private contents"
        row = dict(thread_id=parent, origin="app_owned", status=payload["status"], payload_json=json.dumps(payload))
        with sqlite3.connect(self.here / ".t3/userdata/statev2.sqlite") as db:
            db.execute("INSERT INTO fixture_rows VALUES ('helper', ?)", (json.dumps(row),))
        return key

    def holds(self, field=None):
        pace = self.here / ".local/share/blood/bin/pace-check"
        pace.parent.mkdir(parents=True, exist_ok=True)
        data = dict(held=[], held_threads=[], stopped_threads=[], paces=[])
        if field:
            data[field] = [{"thread": "parent"}] if field == "held" else ["mcp:parent"]
        pace.write_text("#!/bin/sh\necho '" + json.dumps(data) + "'\n")
        pace.chmod(0o755)

    def test_missing_start_notice_and_manual_clear_are_bound_to_one_request(self):
        path = self.here / ".local/state/steward-checks/allowances/dispatch.json"
        request = "lead-next-1234"
        claim = dict(item="JOB-1", run=request, id="", link=dict(parent="the-coordinator", environmentId="pod"))
        dump(path, dict(starts=[claim, dict(item="unrelated", run="other", id="local")]))
        for _ in range(2):
            self.assertEqual(self.run_here(sys.executable, SYNC, "lead-notice", "the-coordinator", "JOB-1", request, "pod").returncode, 0)
        self.assertEqual(self.messages.read_text().count(request), 1)
        def clear(sender, run):
            return self.run_here(sys.executable, SYNC, "clear-lead", "JOB-1", run, T3CODE_THREAD_ID=sender,
                                 XDG_STATE_HOME=str(self.here / ".local/state"))
        self.assertNotEqual(clear("another", request).returncode, 0)
        self.assertNotEqual(clear("the-coordinator", "different").returncode, 0)
        self.assertEqual(len(json.loads(path.read_text())["starts"]), 2)
        self.assertEqual(clear("the-coordinator", request).returncode, 0)
        self.assertEqual([s["run"] for s in json.loads(path.read_text())["starts"]], ["other"])

    def test_direct_answer_requires_the_right_sender_host_job_and_request(self):
        import sqlite3
        import sqlite_fixture
        self.file.unlink()
        self.holds("held_threads")
        key = self.question()
        def reply(sender, env="desktop", job="job", request=key):
            with sqlite3.connect(self.there / ".t3/userdata/statev2.sqlite") as db:
                sqlite_fixture.add_message(db, job, sender+env+job+request, "user", "2026-12-30T12:01:00Z",
                    f"Answer {request} card Main: green", linkedSender=dict(threadId=sender, environmentId=env))
        reply("other")
        reply("parent", env="other")
        reply("parent", job="different")
        reply("parent", request="linked-" + "b"*32)
        self.assertEqual(self.tick().returncode, 0)
        self.assertTrue(self.messages.exists())
        reply("the-coordinator")
        self.assertEqual(self.tick().returncode, 0)
        self.assertEqual([r["waiting"] for r in self.log() if r["action"] == "questions" and "waiting" in r], [1, 0])

    def test_direct_answer_before_hold_prevents_a_notice(self):
        import sqlite3
        import sqlite_fixture
        self.file.unlink()
        self.holds("held_threads")
        key = self.question()
        with sqlite3.connect(self.there / ".t3/userdata/statev2.sqlite") as db:
            sqlite_fixture.add_message(db, "job", "m", "user", "2026-12-30T12:01:00Z",
                f"Answer {key} card {'a'*32}: green", linkedSender=dict(threadId="parent", environmentId="desktop"))
        self.assertEqual(self.tick().returncode, 0)
        self.assertFalse(self.messages.exists())

    def test_hold_before_question_without_a_queued_turn_or_spare_plan(self):
        self.file.unlink()
        self.holds("held_threads")
        self.assertEqual(self.tick().returncode, 0)
        self.assertFalse(self.messages.exists())
        key = self.question()
        for _ in range(2):
            self.assertEqual(self.tick().returncode, 0)
        text = self.messages.read_text()
        self.assertEqual(text.count(key), 1)
        for word in ("minutes", "parent", "job", "pod", "withdrawal"):
            self.assertIn(word, text)
        self.assertNotIn("private contents", text)
        self.holds()
        self.tick()
        self.holds("held")
        self.tick()
        self.assertEqual(self.messages.read_text().count(key), 1)

    def test_question_before_stop_and_answer_before_retry(self):
        self.file.unlink()
        self.holds()
        self.question()
        self.tick()
        self.assertFalse(self.messages.exists())
        self.holds("stopped_threads")
        t3 = self.w / "bin/t3"
        script = t3.read_text()
        t3.write_text("#!/bin/sh\nexit 1\n")
        self.tick()
        self.assertEqual(len([r for r in self.log() if r["outcome"] == "held-question"]), 1)
        self.question(answer=True, parent="the-coordinator")
        t3.write_text(script)
        self.tick()
        self.assertFalse(self.messages.exists())

    def test_receipt_survives_answer_release_and_another_hold(self):
        self.file.unlink()
        self.holds("held_threads")
        key = self.question()
        self.assertEqual(self.tick().returncode, 0)
        self.question(answer=True, parent="the-coordinator")
        self.holds()
        self.assertEqual(self.tick().returncode, 0)
        self.holds("held")
        self.assertEqual(self.tick().returncode, 0)
        self.assertEqual(self.messages.read_text().count(key), 1)
        self.assertEqual([r["waiting"] for r in self.log() if r["action"] == "questions"], [1, 0, 0])

    def test_answer_before_first_scan_needs_no_notice(self):
        self.file.unlink()
        self.question()
        self.holds("stopped_threads")
        self.question(answer=True)
        self.assertEqual(self.tick().returncode, 0)
        self.assertFalse(self.messages.exists())

    def test_failed_question_delivery_rechecks_and_recovers_once(self):
        self.file.unlink()
        self.holds("held")
        key = self.question()
        t3 = self.w / "bin/t3"
        script = t3.read_text()
        t3.write_text("#!/bin/sh\nexit 1\n")
        self.tick()
        t3.write_text(script)
        self.tick()
        self.tick()
        self.assertEqual(self.messages.read_text().count(key), 1)
        self.assertEqual([r["received"] for r in self.log() if r["outcome"] == "held-question"], [False, True])

    def test_the_desktop_recovers_the_whole_report_once_after_a_failed_relay(self):
        (self.w / "mode").write_text("down")
        self.assertEqual(self.tick().returncode, 0)
        self.assertFalse(self.messages.exists())
        self.assertTrue(self.file.exists())
        (self.w / "mode").unlink()
        (self.here / ".config/agent-harness/agent-host-follow").write_text("off\n")
        done = self.tick()
        self.assertEqual(done.returncode, 0, done.stderr + str(self.log()))
        self.assertFalse(self.file.exists())
        self.assertEqual(self.messages.read_text(), self.report + "\n\nLate report written at " + self.row["sentAt"] + "\nJob: checks\nSeat: as the-coordinator\n")
        dump(self.file, self.row)  # a lost acknowledgement leaves the same report
        self.assertEqual(self.tick().returncode, 0)
        self.assertEqual(self.messages.read_text().count(self.report), 1)
        self.assertFalse(self.file.exists())

    def test_retry_only_the_same_thread_with_the_suggested_prefix(self):
        t3 = self.w / "bin/t3"
        t3.write_text(t3.read_text().replace("assert sys.argv[1:] == ['thread','send','the-coordinator','-']", """
if sys.argv[3] == 'the-coordinator':
    print('Unknown thread. Did you mean `mcp:the-coordinator`?', file=sys.stderr)
    sys.exit(1)
assert sys.argv[3] == 'mcp:the-coordinator'
"""))
        self.assertEqual(self.tick().returncode, 0, self.log())
        self.assertFalse(self.file.exists())
        self.assertTrue(self.messages.read_text().startswith(self.report))
        dump(self.file, self.row)
        self.assertEqual(self.tick().returncode, 0)
        self.assertEqual(self.messages.read_text().count(self.report), 1)
        self.assertEqual([r["target"] for r in self.log() if r["outcome"] == "retry"],
                         ["the-coordinator", "mcp:the-coordinator"])

    def test_a_suggestion_for_another_chat_never_gets_the_report(self):
        t3 = self.w / "bin/t3"
        t3.write_text(t3.read_text().replace("assert sys.argv[1:] == ['thread','send','the-coordinator','-']", """
if sys.argv[3] == 'the-coordinator':
    print('Unknown thread. Did you mean `mcp:another`?', file=sys.stderr)
    sys.exit(1)
"""))
        self.assertEqual(self.tick().returncode, 1)
        self.assertTrue(self.file.exists())
        self.assertFalse(self.messages.exists())
        self.assertEqual([r["target"] for r in self.log() if r["outcome"] == "retry"], ["the-coordinator"])

    def test_unreadable_and_wrong_destination_do_not_block_other_reports_or_each_others_warnings(self):
        broken = self.file.with_name("0" * 36 + ".json")
        broken.write_text("{")
        dump(self.file, dict(self.row, thread="mcp:the-coordinator"))
        self.assertEqual(self.tick().returncode, 1)
        self.assertFalse(self.file.exists())
        self.assertIn(self.report, self.messages.read_text())
        self.assertIn(broken.stem, self.messages.read_text())
        dump(self.file, dict(self.row, thread="wrong"))
        self.assertEqual(self.tick().returncode, 1)
        self.assertEqual(self.tick().returncode, 1)
        self.assertEqual(self.messages.read_text().count("could not confirm"), 2)
        self.assertIn(self.nonce, self.messages.read_text())
        self.assertTrue(broken.exists() and self.file.exists())
        self.assertEqual(len([r for r in self.log() if r["outcome"] == "warning"]), 2)

    def test_an_unconfirmed_send_does_not_block_another_report(self):
        nonce = "0" * 36
        failed = self.file.with_name(nonce + ".json")
        dump(failed, dict(self.row, nonce=nonce, message="missing report", text="missing report"))
        t3 = self.w / "bin/t3"
        t3.write_text(t3.read_text().replace("text = sys.stdin.read()", "text = sys.stdin.read()\nif 'missing report' in text: sys.exit(9)"))
        self.assertEqual(self.tick().returncode, 1)
        self.assertTrue(failed.exists())
        self.assertFalse(self.file.exists())
        self.assertIn(self.report, self.messages.read_text())
        self.assertIn("exit 9", self.messages.read_text())

    def test_an_in_progress_send_is_left_alone(self):
        dump(self.file, dict(self.row, state="sending", sentAt="2099-01-01T00:00:00Z"))
        self.assertEqual(self.tick().returncode, 0)
        self.assertFalse(self.messages.exists())
        self.assertTrue(self.file.exists())

    def test_a_queued_turn_is_not_sent_again_even_when_overdue(self):
        import sqlite3
        import sqlite_fixture
        with sqlite3.connect(self.there / ".t3/userdata/statev2.sqlite") as db:
            sqlite_fixture.add_message(db, "relay", "m", "user", self.row["sentAt"], "pending\nNONCE: " + self.nonce + "\n")
        self.assertNotEqual(self.tick().returncode, 0)
        self.assertIn("could not confirm", self.messages.read_text())
        self.assertNotIn(self.report, self.messages.read_text())
        self.assertTrue(self.file.exists())

    def test_a_changed_destination_cannot_receive_the_report(self):
        dump(self.file, dict(self.row, environment="another"))
        self.assertNotEqual(self.tick().returncode, 0)
        self.assertNotIn(self.report, self.messages.read_text())
        self.assertTrue(self.file.exists())


class Comparing(World):
    def test_two_equal_computers(self):
        code, row = self.compare()
        self.assertEqual((code, row["equal"], row["different"], row["waits"]), (0, True, [], None))
        self.assertEqual(row["versions"]["there"], {"t3": "1.0", "claudeAgent": "1", "codex": "1"})
        self.assertEqual(self.log()[-1]["action"], "compare")

    def test_every_planted_difference_is_named(self):
        self.settings(self.there, sidebarAutoSettleOnMerge=True)
        dump(self.there / ".t3/caches/codex.json", {"status": "error", "version": None})
        dump(self.there / ".claude.json", {"mcpServers": {}})
        shutil.rmtree(self.there / "git/coordinator")
        (self.there / "no-gh").touch()
        (self.w / "codex.toml").unlink()
        dump(self.there / ".claude/settings.json", {})
        (self.there / ".config/agent-harness/op-service-token").unlink()
        (self.there / ".rules").write_text("by hand\n")
        (self.there / ".local/share/chezmoi/README.md").touch()
        code, row = self.compare()
        self.assertEqual((code, row["equal"]), (1, False))
        self.assertEqual(set(row["different"]) - {"not what the commit says there: ~/README.md"}, {
            "setting sidebarAutoSettleOnMerge", "agent program codex", "tool server context7", "tool server rea", "project coordinator", "login GitHub", "login model hub", "login 1Password",
            "not what the commit says there: ~/.rules", "the dotfiles checkout there has changes", "Codex there cannot answer: %s is missing" % (self.w / "codex.toml")})

    def test_a_commit_that_differs_is_named_when_the_agent_host_is_behind_and_when_it_is_ahead(self):
        self.source({"dot_rules": "two\n", "run_after_20_always.sh": "#!/bin/sh\n"})
        self.move_here()
        self.assertEqual(self.compare()[1]["different"], ["commit"])
        self.follow()
        self.assertEqual(self.compare()[0], 0)   # a script that runs on every apply is always listed there and says nothing
        self.source({"dot_rules": "three\n"})
        git(self.here / ".local/share/chezmoi", "pull", "-q", "--ff-only")   # the checkout here moved on, and nothing was installed from it
        self.assertEqual(self.compare()[0], 0)
        git(self.there / ".local/share/chezmoi", "pull", "-q", "--ff-only")
        self.start_there()
        self.assertEqual(self.compare()[1]["different"], ["commit"])

    def test_what_waits_for_the_next_start_is_told_once_per_change_and_by_hand_every_time_until_then(self):
        def waits(window):
            self.source({"dot_t3/private_userdata/modify_private_settings.json": SETTINGS_SCRIPT % (window, "off")})
            self.move_here()
            self.follow()
        named = ["waits for the next start there: ~/.t3/userdata/settings.json"]
        waits("300000")
        (self.here / "no-t3").touch()   # a message that was not sent told nobody
        for more in ((), ("--tell",)):
            self.assertEqual(self.compare(*more)[1]["different"], named)
        (self.here / "no-t3").unlink()
        self.assertEqual(self.compare("--tell")[1]["different"], named)
        self.settings(self.there, theme="another")   # T3 writes its file; the change that waits is the same
        code, row = self.compare("--tell")
        self.assertEqual((code, row["different"], bool(row["waits"])), (0, [], True))
        waits("200000")
        self.assertEqual(self.compare("--tell")[1]["different"], named)
        self.assertEqual((self.w / "messages").read_text().count("to the-coordinator"), 2)
        self.start_there()
        self.assertIsNone(self.compare()[1]["waits"])
        entry = {"claudeAgent": {"driver": "claudeAgent"}, "codex": {"driver": "codex"}}
        self.settings(self.there, providerInstances=entry)   # the same change waits a second time
        self.assertEqual(self.compare("--tell")[1]["different"], named)

    def test_a_tool_server_with_another_address_is_named(self):
        servers = json.loads((self.there / ".claude.json").read_text())
        servers["mcpServers"]["context7"]["url"] = "https://elsewhere.example/mcp"
        dump(self.there / ".claude.json", servers)
        self.assertEqual(self.compare()[1]["different"], ["tool server context7"])

    def test_versions_and_what_is_different_on_purpose_never_count(self):
        dump(self.there / ".t3/runtime/service-state.json", {"activeVersion": "2.0"})
        servers = json.loads((self.here / ".claude.json").read_text())
        servers["mcpServers"]["browse"] = {}
        dump(self.here / ".claude.json", servers)
        self.assertEqual(self.compare()[0], 0)

    def test_what_cannot_be_read_is_2(self):
        for mode, error in (("down", "the agent host cannot be reached"), ("late", "it did not end within 45 seconds")):
            (self.w / "mode").write_text(mode)
            code, row = self.compare()
            self.assertEqual((code, row["equal"], row["error"]), (2, None, error))
        (self.w / "mode").unlink()
        (self.there / ".t3/userdata/settings.json").write_text(SECRET)
        code, row = self.compare()
        self.assertEqual((code, row["error"]), (2, "the step there failed: JSONDecodeError"))

    def test_the_nightly_run_sends_one_message_when_they_differ_or_cannot_be_read_and_none_when_equal(self):
        messages = self.w / "messages"
        self.assertEqual(self.compare("--tell")[0], 0)
        self.assertFalse(messages.exists())
        self.settings(self.there, sidebarAutoSettleOnMerge=True, sidebarAutoSettleAfterDays=9)
        self.assertEqual(self.compare()[0], 1)   # by hand: no message
        self.assertFalse(messages.exists())
        code, row = self.compare("--tell")
        self.assertEqual((code, row["not_told"]), (1, None))
        said = messages.read_text()
        self.assertEqual(said.count("to the-coordinator"), 1)
        self.assertIn("these differ: setting sidebarAutoSettleAfterDays, setting sidebarAutoSettleOnMerge.", said)
        (self.w / "mode").write_text("down")
        self.assertEqual(self.compare("--tell")[0], 2)
        self.assertIn("could not compare them: the agent host cannot be reached.", messages.read_text())
        self.assertNotIn(SECRET, messages.read_text())
        (self.here / "no-t3").touch()
        code, row = self.compare("--tell")   # a message that was not sent is in the log, and the job still fails
        self.assertEqual((code, bool(row["not_told"])), (2, True))

    def test_it_has_its_own_time_limit(self):
        (self.w / "mode").write_text("wait")
        short = self.w / "short-limit"
        short.write_text(SYNC.read_text().replace("COMPARE_LIMIT = 60", "COMPARE_LIMIT = 1"))
        done = self.run_here(sys.executable, short, "compare")
        self.assertEqual((done.returncode, json.loads(done.stdout)["error"]), (2, "TimeoutError"))


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class Rendered(unittest.TestCase):
    """What the dotfiles install where: the real templates with the real chezmoi."""
    def render(self, name, data, os_name="linux", hostname="omarchy"):
        text = (ROOT / name).read_text()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            (Path(tmp) / "c.yaml").write_text(json.dumps({"data": data}))
            return subprocess.run(["chezmoi", "--source", str(source_slice.source_for(text)), "--config", str(Path(tmp) / "c.yaml"), "--config-format", "yaml", "--destination", str(home),
                                   "execute-template", "--override-data", json.dumps({"chezmoi": {"os": os_name, "hostname": hostname}})], input=text, capture_output=True, text=True,
                                  env=source_tree.chezmoi_env(home), timeout=120)

    def test_only_this_computer_has_the_command_so_no_other_one_can_start_it(self):
        mine = self.render(".chezmoiignore", {"profile": "personal"})
        self.assertEqual((mine.returncode, FILES & set(mine.stdout.splitlines())), (0, set()), mine.stderr)
        for name, args in {"a Mac": ({"profile": "personal"}, "darwin", "mac"), "another Linux computer": ({"profile": "personal"}, "linux", "other"),
                           "the agent host": ({"profile": "personal", "container": {"enabled": True}}, "linux", "omarchy"),
                           "the work profile": ({"profile": "axon-work-computer", **WORK_DATA}, "darwin", "omarchy")}.items():
            with self.subTest(name):
                self.assertLessEqual(FILES, set(self.render(".chezmoiignore", *args).stdout.splitlines()))

    def test_the_switch_file_says_on_or_off_and_a_typo_applies_nothing(self):
        name = "dot_config/private_agent-harness/agent-host-follow.tmpl"
        self.assertEqual([self.render(name, {"profile": "personal", "agentHostSync": {"follow": value}}).stdout for value in (True, False)], ["on\n", "off\n"])
        self.assertNotEqual(self.render(name, {"profile": "personal", "agentHostSync": {"follow": "yes"}}).returncode, 0)

    def test_the_nightly_job_is_loaded_again_when_the_switch_changes(self):   # chezmoi runs the loader when its text changes
        name = "run_onchange_after_97_main_audit_systemd.sh.tmpl"
        on, off = (self.render(name, {"profile": "personal", "agentHostSync": {"follow": value}}) for value in (True, False))
        self.assertEqual((on.returncode, off.returncode), (0, 0), on.stderr + off.stderr)
        self.assertNotEqual(on.stdout, off.stdout)

    def test_the_nightly_check_compares_only_while_following_is_on_and_a_failure_of_either_step_fails_it(self):
        name = "dot_config/systemd/user/main-audit.service.tmpl"
        start = {on: [line for line in self.render(name, {"profile": "personal", "agentHostSync": {"follow": on}}).stdout.splitlines() if line.startswith("ExecStart=")] for on in (True, False)}
        self.assertEqual((len(start[True]), len(start[False])), (1, 1))
        self.assertNotIn("agent-host-sync", start[False][0])
        script = start[True][0].removeprefix("ExecStart=/bin/sh -c '").removesuffix("'")
        with tempfile.TemporaryDirectory() as tmp:
            audit = Path(tmp) / ".local/share/chezmoi/scripts/main-audit.py"
            audit.parent.mkdir(parents=True)
            audit.write_text("import sys, pathlib\nif sys.argv[1] == 'repo-settings':\n"
                             "    if not pathlib.Path.home().joinpath('compared').exists(): sys.exit(124)\n"
                             "    pathlib.Path.home().joinpath('settings').touch()\n")
            compare = Path(tmp) / ".local/bin/agent-host-sync"
            compare.parent.mkdir(parents=True)
            compare.write_text('#!/bin/sh\n[ "$*" = "compare --tell" ] || exit 9\ntouch "$HOME/compared"\n')
            compare.chmod(0o755)
            self.assertEqual(subprocess.run(["/bin/sh", "-c", script], env={**os.environ, "HOME": tmp}).returncode, 0)
            self.assertTrue((Path(tmp) / "settings").exists())
        for drift, differs, expected in ((0, 0, 0), (1, 0, 1), (0, 2, 2), (1, 2, 2)):
            with self.subTest((drift, differs)), tempfile.TemporaryDirectory() as tmp:
                for path, code in ((".local/share/chezmoi/scripts/main-audit.py", "import sys\nsys.exit(%d)\n" % drift), (".local/bin/agent-host-sync", "#!/bin/sh\ntouch \"$HOME/compared\"\nexit %d\n" % differs)):
                    (Path(tmp) / path).parent.mkdir(parents=True)
                    (Path(tmp) / path).write_text(code)
                    (Path(tmp) / path).chmod(0o755)
                self.assertEqual(subprocess.run(["/bin/sh", "-c", script], env={**os.environ, "HOME": tmp}, timeout=30).returncode, expected)
                self.assertTrue((Path(tmp) / "compared").exists())


if __name__ == "__main__":
    unittest.main()
