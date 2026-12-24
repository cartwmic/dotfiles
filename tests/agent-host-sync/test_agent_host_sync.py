"""agent-host-sync: the agent host follows this computer, and the comparison names what differs (docs/agent-host-sync.md).

The real commands on both sides (dotfiles-apply, dotfiles-update, agent-host-sync, chezmoi, git, flock), with two scratch homes: `here` and `there`. Stand-ins only for what is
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
FILES = {".local/bin/agent-host-sync", ".config/agent-harness/agent-host-follow"}
GIT = {"GIT_AUTHOR_NAME": "agent-host-sync tests", "GIT_AUTHOR_EMAIL": "agent-host-sync-tests@localhost", "GIT_COMMITTER_NAME": "agent-host-sync tests",
       "GIT_COMMITTER_EMAIL": "agent-host-sync-tests@localhost", "GIT_CONFIG_NOSYSTEM": "1"}

STUBS = {
    "ci-main-status": '#!/bin/sh\necho asked >> "$HOME/gate-asked"\n[ -e "$HOME/at-gate" ] && sh "$HOME/at-gate"\necho "dotfiles: GREEN  run 777 passed on x, which contains x; commit $(git -C "$WORLD/remote.git" rev-parse main)"\n',
    "dotfiles-apply": APPLY.read_text(),   # agent-host-sync loads it too
    "dotfiles-update": '#!/bin/sh\nexec python3 "%s" "$@"\n' % (BIN / "executable_dotfiles-update"),
    "gh": '#!/bin/sh\n[ -e "$HOME/no-gh" ] && exit 1\necho %s\n' % SECRET,
    "t3": '#!/bin/sh\n[ "$1 $2 $4" = "thread send -" ] || exit 2\n[ -e "$HOME/no-t3" ] && exit 1\n{ echo "to $3"; cat; echo; } >> "$WORLD/messages"\n',
    "codex": """#!%s
import json, os, sys
for line in sys.stdin:
    asked = json.loads(line)
    if asked.get("method") == "hooks/list":
        status = "untrusted" if os.path.exists(os.path.expanduser("~/codex-untrusted")) else "trusted"
        answer = {"data": [{"hooks": [{"sourcePath": "/x/.codex/hooks.json", "trustStatus": "trusted"}, {"sourcePath": "/x/.codex/hooks.json", "trustStatus": status}]}]}
    else:
        answer = {}
    if "id" in asked:
        print(json.dumps({"id": asked["id"], "result": answer}), flush=True)
""" % sys.executable,
    # after its own flags come the command and its arguments, as systemd-run takes them
    "systemd-run": '#!/bin/sh\n[ -e "$HOME/no-systemd" ] && exit 1\nwhile [ "${1#--}" != "$1" ]; do shift; done\necho x >> "$WORLD/starts"\nsetsid sh -c \'"$@"; echo > "$WORLD/ended"\' sh "$@" &\n',
    # MODE (a file): "down" = no answer, "broken" = the connection ends after the start, "late" = the time limit there, "wait" before one of these or alone = say `asked`, then hold until `go` (`asked`, `go` and `ended` are pipes)
    "ssh": '''#!/bin/sh
for last in "$@"; do :; done
echo "$last" >> "$WORLD/ssh.log"
mode=$(cat "$WORLD/mode" 2>/dev/null)
case "$mode" in wait*) echo > "$WORLD/asked"; read -r _ < "$WORLD/go" ;; esac
case "${mode#wait}" in
  down) exit 255 ;;
  broken) echo started; exit 255 ;;
  late) echo started; exit 124 ;;
esac
HOME="$WORLD/there"; export HOME
cd "$HOME" || exit 1
eval "exec ${last##* -- }"
''',
}
# The dotfiles' script for Codex in short: when it fails it leaves a file whose content is part of its own text, so it is due again (tests/container-mode runs the real one).
CODEX_SCRIPT = """#!/bin/sh
# %s {{ $marker := joinPath (toString .chezmoi.destDir) "last-failure" }}{{ if stat $marker }}{{ include $marker }}{{ end }}
echo x >> "$HOME/codex-tries"
if [ -e "$HOME/no-trust" ]; then date +%%N > "$HOME/last-failure"; else rm -f "$HOME/codex-untrusted"; fi
"""
# The dotfiles' script for T3's settings: the window is part of the program's entry, idleCompaction is not.
SETTINGS_SCRIPT = """#!/usr/bin/env python3
import json, os, subprocess, sys
s = json.load(sys.stdin)
hook = os.path.expanduser("~/at-render")   # a test's own step while the file is rendered; $1 is the chezmoi command
if os.path.exists(hook):
    subprocess.run(["sh", hook, open("/proc/%%d/cmdline" %% os.getppid()).read().replace("\\0", " ")])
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
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="agent-host-sync-"))
        cls.w = cls.root / "world"
        cls.w.mkdir()
        cls.env = {k: v for k, v in os.environ.items() if not k.startswith(("XDG_", "T3CODE", "CODEX", "CLAUDE", "OP_"))}
        cls.env.update(GIT, HOME=str(cls.w / "here"), WORLD=str(cls.w), PATH="%s:%s" % (cls.w / "bin", os.environ["PATH"]), AGENT_HOST_SYNC_PROC=str(cls.w / "proc"))
        (cls.w / "bin").mkdir()
        (cls.w / "proc").mkdir()
        for name, text in STUBS.items():
            (cls.w / "bin" / name).write_text(text)
            (cls.w / "bin" / name).chmod(0o755)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(cls.w / "remote.git")], check=True)
        subprocess.run(["git", "clone", "-q", str(cls.w / "remote.git"), str(cls.w / "author")], check=True, capture_output=True)
        cls.source({"dot_rules": "one\n", ".chezmoiignore": '{{ dig "without" "" . }}\n', "dot_config/agent-harness/create_seat-models.json": "{}\n", "dot_t3/private_userdata/modify_private_settings.json": SETTINGS_SCRIPT % ("500000", "off"),
                    "run_onchange_after_10_mark.sh": '#!/bin/sh\necho ran >> "$HOME/script-ran"\n# one\n',
                    "run_onchange_after_96_container_codex_hook_trust.sh.tmpl": CODEX_SCRIPT % "one"})
        for name in ("here", "there"):
            cls.make_home(cls.w / name)
        here = cls.w / "here"
        (here / ".local/bin").mkdir(parents=True)
        (here / ".local/bin/agent-host-sync").write_text(SYNC.read_text())
        (here / ".local/bin/agent-host-sync").chmod(0o755)
        (here / ".config/kgate").mkdir(parents=True)
        (here / ".config/kgate/host").write_text("# hosts\nuser@control-plane\n")
        (here / ".config/agent-harness/agent-host-follow").write_text("on\n")
        (here / ".local/share/agent-harness/hooks").mkdir(parents=True)
        shutil.copy(ROOT / "dot_local/share/agent-harness/hooks/check_files_watch.py", here / ".local/share/agent-harness/hooks/check_files_watch.py")
        (here / ".local/state/agent-ops").mkdir(parents=True, exist_ok=True)
        (here / ".local/state/agent-ops/coordinator-thread-id").write_text("the-coordinator\n")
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
    def make_home(cls, home):
        dump(home / ".t3/userdata/settings.json", {"providerInstances": {"claudeAgent": {"driver": "claudeAgent"}, "codex": {"driver": "codex"}},
                                                   "usageLimitSources": {"hub": {"managementKey": SECRET}}, "theme": home.name})
        dump(home / ".t3/runtime/service-state.json", {"activeVersion": "1.0", "update": {"status": "committed"}})
        for name in ("claudeAgent", "codex"):
            dump(home / ".t3/caches" / (name + ".json"), {"status": "ready", "version": "1"})
        dump(home / ".config/agent-harness/seat-models.json", {"lead": {"instanceId": "claudeAgent"}, "reviewers": [{"instanceId": "codex"}]})
        dump(home / ".claude/settings.json", {"apiKeyHelper": "echo " + SECRET})
        dump(home / ".claude.json", {"mcpServers": {"context7": {"token": SECRET}}})
        (home / ".claude/skills/council").mkdir(parents=True)
        (home / ".local/user_scripts").mkdir(parents=True)
        shutil.copy(ROOT / "dot_local/user_scripts/executable_codex_trust_hooks.py", home / ".local/user_scripts/codex_trust_hooks.py")
        (home / ".t3/workflows").mkdir()
        (home / ".t3/workflows/land.ts").write_text("land\n")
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
        self.run_here(sys.executable, SYNC, "follow", self.head(self.here))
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

    def chat(self, program="claude"):
        (self.w / "proc/77").mkdir()
        (self.w / "proc/77/cmdline").write_bytes(b"/opt/%s\0--flag\0" % program.encode())

    def rules_there(self):
        return (self.there / ".rules").read_text()

    def ssh_calls(self):
        path = self.w / "ssh.log"
        return path.read_text().splitlines() if path.exists() else []


class Following(World):
    def test_an_apply_here_brings_the_commit_and_the_five_settings_there(self):
        chosen = {"defaultModelSelection": {"instanceId": "claudeAgent", "model": "m"}, "sidebarAutoSettleAfterDays": 5, "backgroundCompactionEnabled": False, "sidebarAutoSettleKeepPullRequests": False}
        self.settings(self.here, **chosen)   # sidebarAutoSettleOnMerge is not set here: T3's default
        self.settings(self.there, autoResumeLimitedThreads=True, sidebarAutoSettleAfterDays=9, sidebarAutoSettleOnMerge=False)
        change = self.source({"dot_rules": "two\n", "run_onchange_after_10_mark.sh": '#!/bin/sh\necho ran >> "$HOME/script-ran"\n# two\n'})
        done = self.apply("--contains", change, "--whole-commit")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        row = self.followed()
        self.assertEqual((row["action"], row["commit"], row["outcome"], row["reason"], row["minutes_behind"], row["waiting"]), ("follow", change, "followed", None, 0, []))
        self.assertIn("seconds", row)
        self.assertEqual((self.rules_there(), self.head(self.there), (self.there / "script-ran").read_text()), ("two\n", change, "ran\nran\n"))
        after = self.settings(self.there)
        self.assertEqual({key: after[key] for key in chosen}, chosen)
        self.assertNotIn("sidebarAutoSettleOnMerge", after)
        self.assertIs(after["autoResumeLimitedThreads"], True)   # the dotfiles write this one on both
        self.assertEqual((after["theme"], after["usageLimitSources"]["hub"]["managementKey"]), ("there", SECRET))   # no other key is touched
        self.assertEqual((self.there / ".t3/userdata/settings.json").stat().st_mode & 0o777, 0o600)
        self.assertRegex(self.ssh_calls()[0], r" -- timeout 900 python3 -I - there-apply %s " % change)   # the time limit is inside

    def test_what_this_computer_left_pending_is_left_pending_there_too_files_and_scripts(self):
        change = self.source({"dot_rules": "two\n", "dot_other": "new\n", "dot_t3/private_userdata/modify_private_settings.json": SETTINGS_SCRIPT % ("300000", "on"),
                              "run_onchange_after_10_mark.sh": '#!/bin/sh\necho ran >> "$HOME/script-ran"\n# two\n', "run_after_20_always.sh": '#!/bin/sh\necho x >> "$HOME/always-ran"\n'})
        done = self.apply("--contains", change, "--leave-pending", "~/.rules", "--leave-pending", "~/.t3/userdata/settings.json", "--leave-pending", "~/10_mark.sh", "~/.other")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        row = self.followed()
        self.assertEqual((row["outcome"], row["waiting"]), ("followed", []))
        for home in (self.here, self.there):
            self.assertEqual(((home / ".rules").read_text(), (home / ".other").read_text(), (home / "script-ran").read_text()), ("one\n", "new\n", "ran\n"))
            self.assertEqual(self.settings(home)["idleCompaction"], "off")
        self.assertTrue((self.there / "always-ran").exists())   # a script that runs on every apply is not held back
        self.assertEqual(self.compare()[1]["different"], [])   # the same files are pending on both
        self.assertEqual(self.apply("--contains", change, "--whole-commit").returncode, 0)
        self.assertEqual(self.followed()["outcome"], "followed")
        self.assertEqual((self.rules_there(), self.settings(self.there)["idleCompaction"], (self.there / "script-ran").read_text()), ("two\n", "on", "ran\nran\n"))

    def test_a_held_file_does_not_stop_the_settings_file_from_being_taken(self):
        self.source({"dot_t3/private_userdata/modify_private_settings.json": SETTINGS_SCRIPT % ("300000", "on"), "dot_rules": "two\n"})
        self.move_here()
        (self.here / ".rules").write_text("one\n")   # pending here again
        self.assertEqual(self.follow()["outcome"], "followed")
        self.assertEqual((self.rules_there(), self.settings(self.there)["idleCompaction"]), ("one\n", "on"))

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
        (self.here / ".local/state/agent-ops").mkdir(parents=True, exist_ok=True)
        with open(self.here / ".local/state/agent-ops/t3-nightly.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            row = self.follow()
        self.assertEqual((row["outcome"], row["reason"], self.ssh_calls()), ("skipped", "a T3 update or another run has the lock", []))

    def test_nothing_is_done_while_t3_updates_there_or_when_that_cannot_be_read(self):
        self.source({"dot_rules": "two\n"})
        self.move_here()
        state, unreadable = self.there / ".t3/runtime/service-state.json", "the state of T3's update cannot be read"
        for text, reason in ((json.dumps({"update": {"status": "pending"}}), "T3 updates itself"), ("{", unreadable), (json.dumps({"update": {"status": "a new word"}}), unreadable), (None, unreadable)):
            with self.subTest(text):
                state.write_text(text) if text else state.unlink()
                row = self.follow()
                self.assertEqual((row["outcome"], row["reason"], self.rules_there()), ("skipped", reason, "one\n"))
        dump(state, {"activeVersion": "1.0"})   # no update at all
        self.assertEqual(self.follow()["outcome"], "followed")

    def test_a_change_that_would_end_a_running_chat_waits_and_the_next_run_takes_it(self):
        self.source({"dot_rules": "two\n", "dot_t3/private_userdata/modify_private_settings.json": SETTINGS_SCRIPT % ("300000", "on")})
        self.move_here()
        self.settings(self.here, sidebarAutoSettleAfterDays=5)
        self.chat()
        row = self.follow()
        self.assertEqual((row["outcome"], row["waiting"]), ("followed", ["~/.t3/userdata/settings.json"]))
        after = self.settings(self.there)
        self.assertEqual((after["providerInstances"]["claudeAgent"]["config"], after["idleCompaction"], after["sidebarAutoSettleAfterDays"]), ({"autoCompactWindow": "500000"}, "off", 5))
        self.assertEqual(self.rules_there(), "two\n")   # everything else went through
        shutil.rmtree(self.w / "proc/77")
        self.assertEqual(self.follow()["waiting"], [])
        self.assertEqual(self.settings(self.there)["providerInstances"]["claudeAgent"]["config"], {"autoCompactWindow": "300000"})

    def test_a_chat_or_a_t3_update_that_starts_during_the_apply_there_is_seen_before_t3s_settings_are_written(self):
        self.source({"dot_rules": "two\n", "dot_t3/private_userdata/modify_private_settings.json": SETTINGS_SCRIPT % ("300000", "on")})
        self.move_here()
        self.settings(self.here, sidebarAutoSettleAfterDays=5)
        before, state = self.settings(self.there), self.there / ".t3/runtime/service-state.json"
        for command, rules in (("diff", "one\n"), ("cat", "two\n")):   # the last step before the apply there writes, and the one before T3's settings are written
            with self.subTest(command):
                (self.there / "at-render").write_text('case "$1" in *" %s "*) echo \'{"update": {"status": "pending"}}\' > "$HOME/.t3/runtime/service-state.json" ;; esac\n' % command)
                row = self.follow()
                self.assertEqual((row["outcome"], row["reason"], self.rules_there(), self.settings(self.there)), ("skipped", "T3 updates itself", rules, before))
                dump(state, {"update": {"status": "committed"}})
        (self.there / "at-render").unlink()
        (self.there / "at-gate").write_text('mkdir "$WORLD/proc/77"\nprintf "claude\\0" > "$WORLD/proc/77/cmdline"\n')
        self.assertEqual(self.follow()["waiting"], ["~/.t3/userdata/settings.json"])
        self.assertEqual(self.settings(self.there)["providerInstances"], before["providerInstances"])
        (self.there / "at-gate").unlink()
        shutil.rmtree(self.w / "proc/77")
        (self.there / "gate-asked").unlink()
        self.assertEqual(self.follow()["waiting"], [])
        self.assertEqual((self.settings(self.there)["idleCompaction"], (self.there / "gate-asked").read_text()), ("on", "asked\n"))   # one question for both writes

    def test_t3s_settings_are_rendered_before_the_look_and_never_after_it(self):
        self.source({"dot_t3/private_userdata/modify_private_settings.json": SETTINGS_SCRIPT % ("300000", "on")})
        self.move_here()
        (self.there / "at-render").write_text('echo "$1" >> "$HOME/renders"\n')
        self.settings(self.here, sidebarAutoSettleAfterDays=5)
        self.assertEqual(self.follow()["outcome"], "followed")
        renders = (self.there / "renders").read_text().splitlines()
        self.assertIn(" cat ", renders[-1])
        self.assertFalse([line for line in renders if " apply " in line])
        after = self.settings(self.there)
        self.assertEqual((after["idleCompaction"], after["sidebarAutoSettleAfterDays"]), ("on", 5))
        status = self.run_here("chezmoi", "status", HOME=str(self.there))
        self.assertEqual((status.returncode, status.stdout), (0, ""), status.stderr)

    def test_what_t3_writes_while_its_settings_are_rendered_is_kept(self):
        self.source({"dot_t3/private_userdata/modify_private_settings.json": SETTINGS_SCRIPT % ("300000", "on")})
        self.move_here()
        write = 'case "$1" in *" cat "*) %s sed -i "s/\\"theme\\": \\"[a-z]*/&x/" "$HOME/.t3/userdata/settings.json" ;; esac\n'
        (self.there / "at-render").write_text(write % "")   # at every render: it gives up and leaves the file to the next run
        row = self.follow()
        self.assertEqual((row["outcome"], row["reason"]), ("skipped", "T3 kept writing its settings file there"))
        self.assertEqual((self.settings(self.there)["theme"], self.settings(self.there)["idleCompaction"]), ("therexxx", "off"))
        (self.there / "at-render").write_text(write % 'mkdir "$HOME/wrote" 2>/dev/null &&')   # once
        self.assertEqual(self.follow()["outcome"], "followed")
        self.assertEqual((self.settings(self.there)["theme"], self.settings(self.there)["idleCompaction"]), ("therexxxx", "on"))

    def test_a_codex_that_is_not_ready_never_fails_a_run_and_every_run_tries_again(self):
        self.assertEqual(self.follow()["codex"], "trusted")
        tried = lambda: len((self.there / "codex-tries").read_text().splitlines())
        self.assertEqual(tried(), 1)   # not due, so only the first apply of that home ran it
        for name in ("codex-untrusted", "no-trust"):
            (self.there / name).touch()
        self.source({"run_onchange_after_96_container_codex_hook_trust.sh.tmpl": CODEX_SCRIPT % "two"})
        self.move_here()
        for tries in (2, 3):
            row = self.follow()
            self.assertEqual((row["outcome"], row["codex"], tried()), ("followed", "untrusted", tries))
        self.assertEqual(self.compare()[1]["different"], ["trust of the Codex hooks"])
        (self.there / "no-trust").unlink()
        self.assertEqual((self.follow()["codex"], tried(), self.compare()[0]), ("trusted", 4, 0))
        self.assertEqual((self.follow()["codex"], tried()), ("trusted", 4))   # it went well, so it is not due again

    def test_a_path_taken_here_while_a_run_is_at_work_arrives_too_however_that_run_ends(self):
        for ending, outcome in (("", "followed"), ("down", "skipped"), ("late", "failed")):
            with self.subTest(outcome):
                self.fresh_world()
                change = self.source({"dot_rules": "two\n", "dot_other": "new\n"})
                (self.w / "mode").write_text("wait" + ending)
                self.assertEqual(self.apply("--contains", change, "--leave-pending", "~/.rules", "~/.other").returncode, 0)
                self.wait_for("asked")
                (self.w / "mode").unlink()
                self.assertEqual(self.apply("--contains", change, "~/.rules").returncode, 0)
                self.assertEqual(self.followed()["reason"], "a T3 update or another run has the lock")
                subprocess.run(["sh", "-c", 'echo > "$1"', "sh", str(self.w / "go")], check=True, timeout=60)
                self.assertEqual(self.followed()["outcome"], "followed")
                self.assertEqual((self.rules_there(), [row["outcome"] for row in self.log()]), ("two\n", ["skipped", outcome, "followed"]))

    def test_a_process_that_cannot_be_started_is_one_line_and_no_failure(self):
        (self.here / "no-systemd").touch()
        done = self.apply("--contains", self.source({"dot_rules": "two\n"}), "--whole-commit")
        self.assertEqual((done.returncode, done.stdout.count("the agent host was not told about this commit")), (0, 1), done.stdout + done.stderr)
        self.assertFalse((self.w / "starts").exists())

    def test_a_chat_of_another_program_holds_nothing_back_and_a_waiting_change_is_named_by_the_comparison(self):
        self.source({"dot_t3/private_userdata/modify_private_settings.json": SETTINGS_SCRIPT % ("300000", "on")})
        self.move_here()
        self.chat("claude")
        self.follow()
        code, row = self.compare()
        self.assertEqual(code, 1)
        self.assertIn("waits for a chat there to end: ~/.t3/userdata/settings.json", row["different"])
        self.assertNotIn("pending there, not here: ~/.t3/userdata/settings.json", row["different"])
        applied = self.run_here("chezmoi", "--no-tty", "apply", "--force", HOME=str(self.there))   # as a restart there does
        self.assertEqual((applied.returncode, self.compare()[0]), (0, 0), applied.stderr)   # the wait in the log is over
        self.source({"dot_t3/private_userdata/modify_private_settings.json": SETTINGS_SCRIPT % ("200000", "on")})
        self.move_here()
        shutil.rmtree(self.w / "proc/77")
        self.chat("codex")   # the change is to claudeAgent
        self.assertEqual(self.follow()["waiting"], [])
        self.assertEqual(self.compare()[0], 0)

    def test_a_running_chat_does_not_hold_back_a_settings_change_that_leaves_its_program_alone(self):
        self.source({"dot_t3/private_userdata/modify_private_settings.json": SETTINGS_SCRIPT % ("500000", "on")})
        self.move_here()
        self.chat()
        self.assertEqual(self.follow()["waiting"], [])
        self.assertEqual(self.settings(self.there)["idleCompaction"], "on")

    def test_the_switch_turns_it_off(self):
        (self.here / ".config/agent-harness/agent-host-follow").write_text("off\n")
        self.apply("--contains", self.source({"dot_rules": "two\n"}), "--whole-commit")
        row = self.followed()
        self.assertEqual((row["outcome"], row["reason"], self.ssh_calls()), ("skipped", "following is switched off", []))

    def test_a_commit_that_came_while_it_was_at_work_is_taken_too(self):
        first = self.source({"dot_rules": "two\n"})
        self.move_here()
        second = self.source({"dot_rules": "three\n"})
        self.move_here()
        self.run_here(sys.executable, SYNC, "follow", first)
        self.assertEqual([row["commit"] for row in self.log()], [first, second])

    def test_a_file_edited_there_is_kept_and_the_run_is_a_failure(self):
        self.source({"dot_rules": "two\n"})
        self.move_here()
        (self.there / ".rules").write_text("edited by hand\n")
        row = self.follow()
        self.assertEqual((row["outcome"], row["reason"]), ("failed", "dotfiles-apply there: held"))
        self.assertEqual(self.rules_there(), "edited by hand\n")

    def test_the_time_limit_there_and_a_broken_connection_are_failures(self):
        (self.w / "mode").write_text("late")
        row = self.follow()
        self.assertEqual((row["outcome"], row["reason"]), ("failed", "it did not end within 900 seconds"))
        (self.w / "mode").write_text("broken")
        short = self.w / "short-limit"   # the lock stays taken until the limit there has passed: 2 seconds in this copy
        short.write_text(SYNC.read_text().replace("FOLLOW_LIMIT = 900", "FOLLOW_LIMIT = 2"))
        self.run_here(sys.executable, short, "follow", self.head(self.here))
        row = self.log()[-1]
        self.assertEqual((row["outcome"], row["reason"]), ("failed", "the connection broke"))
        self.assertGreaterEqual(row["seconds"], 2)

    def test_a_program_at_work_is_seen_in_the_real_process_list(self):
        chat = subprocess.Popen(["claude", "60"], executable=shutil.which("sleep"))
        try:
            code = "import importlib.machinery as m, types; s = types.ModuleType('s'); m.SourceFileLoader('s', %r).exec_module(s); print(s.chat_runs(['claudeAgent']), s.chat_runs(['a new driver']))" % str(SYNC)
            done = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, env={k: v for k, v in self.env.items() if k != "AGENT_HOST_SYNC_PROC"}, timeout=30)
        finally:
            chat.kill()
            chat.wait()
        self.assertEqual(done.stdout.strip(), "True True", done.stderr)


class Comparing(World):
    def test_two_equal_computers(self):
        code, row = self.compare()
        self.assertEqual((code, row["equal"], row["different"], row["minutes_behind"]), (0, True, [], 0))
        self.assertEqual(row["versions"]["there"], {"t3": "1.0", "claudeAgent": "1", "codex": "1"})
        self.assertEqual(self.log()[-1]["action"], "compare")

    def test_every_planted_difference_is_named(self):
        self.settings(self.there, sidebarAutoSettleOnMerge=True, workflowsEnabled=False)
        dump(self.there / ".t3/caches/codex.json", {"status": "error", "version": None})
        dump(self.there / ".claude.json", {"mcpServers": {}})
        shutil.rmtree(self.there / ".claude/skills/council")
        (self.there / ".t3/workflows/land.ts").write_text("changed\n")
        shutil.rmtree(self.there / "git/coordinator")
        (self.there / "no-gh").touch()
        (self.there / "codex-untrusted").touch()
        dump(self.there / ".claude/settings.json", {})
        (self.there / ".config/agent-harness/op-service-token").unlink()
        (self.there / ".rules").write_text("by hand\n")
        (self.there / ".local/share/chezmoi/docs-draft").touch()
        code, row = self.compare()
        self.assertEqual((code, row["equal"]), (1, False))
        self.assertEqual(set(row["different"]) - {"pending there, not here: ~/docs-draft"}, {
            "setting sidebarAutoSettleOnMerge", "setting workflowsEnabled", "agent program codex", "trust of the Codex hooks", "tool server context7", "skill council", "workflow land.ts", "project coordinator",
            "login GitHub", "login model hub", "login 1Password", "pending there, not here: ~/.rules", "checkout there has changes"})

    def test_a_path_pending_on_one_side_only_is_named_and_one_that_the_agent_host_does_not_have_is_not(self):
        (self.here / ".rules").write_text("by hand\n")
        self.assertEqual(self.compare()[1]["different"], ["pending here, not there: ~/.rules"])
        (self.there / ".rules").write_text("by hand there\n")
        self.assertEqual(self.compare()[1]["different"], ["pending on both, but not the same: ~/.rules"])
        (self.there / ".rules").unlink()
        self.assertEqual(self.compare()[1]["different"], ["pending on both, but not the same: ~/.rules"])
        (self.there / ".rules").write_text("by hand\n")   # the same edit on both
        self.assertEqual(self.compare()[0], 0)
        (self.here / ".rules").write_text("one\n")
        self.assertEqual(self.compare()[1]["different"], ["pending there, not here: ~/.rules"])
        (self.here / ".rules").write_text("by hand\n")
        dump(self.there / ".config/chezmoi/chezmoi.json", {"data": {"profile": "personal", "without": ".rules"}})
        self.assertEqual(self.compare()[0], 0)

    def test_a_file_pending_on_both_is_named_when_it_differs_unless_programs_write_into_it(self):
        self.source({"dot_rules": "two\n"})
        self.move_here()
        self.source({"dot_rules": "three\n", "dot_t3/private_userdata/modify_private_settings.json": SETTINGS_SCRIPT % ("300000", "on")})
        for home in (self.here, self.there):
            git(home / ".local/share/chezmoi", "pull", "-q", "--ff-only")
        self.assertEqual(((self.here / ".rules").read_text(), self.rules_there()), ("two\n", "one\n"))
        self.assertNotEqual(self.settings(self.here), self.settings(self.there))
        self.assertEqual(self.compare()[1]["different"], ["pending on both, but not the same: ~/.rules"])

    def test_a_program_entry_that_differs_is_named(self):
        self.settings(self.there, providerInstances={"claudeAgent": {"driver": "claudeAgent", "config": {"autoCompactWindow": "1"}}, "codex": {"driver": "codex"}})
        self.assertIn("setting providerInstances.claudeAgent", self.compare()[1]["different"])

    def test_versions_and_what_needs_a_screen_never_count(self):
        dump(self.there / ".t3/runtime/service-state.json", {"activeVersion": "2.0"})
        (self.here / ".claude/skills/using-browse").mkdir()
        dump(self.here / ".claude.json", {"mcpServers": {"context7": {}, "browse": {}}})
        self.assertEqual(self.compare()[0], 0)

    def test_a_commit_behind_counts_only_after_an_hour_and_so_does_what_follows_from_it(self):
        for minutes, code, different in ((20, 0, []), (90, 1, ["commit", "workflow land.ts"])):
            with self.subTest(minutes):
                self.fresh_world()
                self.source({"dot_rules": "two\n"})
                self.move_here(minutes_ago=minutes)
                (self.here / ".t3/workflows/land.ts").write_text("newer\n")
                exit_code, row = self.compare()
                self.assertEqual((exit_code, row["minutes_behind"], row["different"]), (code, minutes, different))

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
        self.settings(self.there, sidebarAutoSettleOnMerge=True, workflowsEnabled=False)
        self.assertEqual(self.compare()[0], 1)   # by hand: no message
        self.assertFalse(messages.exists())
        code, row = self.compare("--tell")
        self.assertEqual((code, row["not_told"]), (1, None))
        said = messages.read_text()
        self.assertEqual(said.count("to the-coordinator"), 1)
        self.assertIn("these differ: setting sidebarAutoSettleOnMerge, setting workflowsEnabled.", said)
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
