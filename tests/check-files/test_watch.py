"""The ten-minute look at the files of the safety checks (hooks/check_files_watch.py) and the script that starts its timer.

The rules are asked in this process. The journeys start the real script with real chezmoi on a scratch home. `t3` and `systemctl` are stand-ins that write down what
they were asked, so no message leaves the test and no timer is touched.
"""
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOKS = "dot_local/share/agent-harness/hooks"
README = (ROOT / "dot_local/share/agent-harness/README.md.tmpl").read_text()
DOOR = ".local/share/agent-harness/hooks/door.json"
sys.path.insert(0, str(ROOT / "tests/support"))
import work_data  # noqa: E402

spec = importlib.util.spec_from_file_location("check_files_watch", ROOT / HOOKS / "check_files_watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)


class Rules(unittest.TestCase):
    def looks(self, *found):
        """What each look in a row tells about, and what it reports as good again. Every message is taken as sent."""
        saved, said = {}, []
        for one in found:
            saved, tell, good = watch.judge(saved, one)
            for key in tell:
                saved[key]["told"] = True
            said.append((tell, good))
        return said

    def test_one_message_after_two_looks_and_no_second_one_until_the_file_was_good(self):
        self.assertEqual(self.looks(["a"], ["a"], ["a"], [], ["a"], ["a"]),
                         [([], []), (["a"], []), ([], []), ([], ["a"]), ([], []), (["a"], [])])

    def test_a_loss_that_is_repaired_before_the_second_look_is_not_told(self):
        self.assertEqual(self.looks(["a"], [], ["a"], []), [([], [])] * 4)

    def test_a_second_file_gets_a_message_of_its_own(self):
        self.assertEqual(self.looks(["a"], ["a", "b"], ["a", "b"]), [([], []), (["a"], []), (["b"], [])])

    def test_could_not_check_is_told_after_two_and_is_never_good(self):
        self.assertEqual(self.looks(None, None, None, [], None), [([], []), (["?"], []), ([], []), ([], ["?"]), ([], [])])

    def test_a_look_that_failed_between_two_does_not_forget_the_loss(self):
        self.assertEqual(self.looks(["a"], None, ["a"]), [([], []), ([], []), (["a"], [])])

    def test_only_the_first_column_says_that_a_file_was_changed(self):
        self.assertEqual(watch.lost("MM /h/.claude/settings.json\nDA /h/x y\n M /h/pending\n A /h/new\n", "/h"), [".claude/settings.json", "x y"])
        self.assertEqual(watch.lost("", "/h"), [])
        with self.assertRaises(watch.CouldNotCheck):
            watch.lost("chezmoi: something else\n", "/h")

    def test_the_message_names_the_files_and_the_command(self):
        self.assertTrue(watch.message(["b", "a"], "host", "").endswith("with: chezmoi apply --force --parent-dirs ~/a ~/b"))
        self.assertIn("could not check them, twice in a row: no answer", watch.message(["?"], "host", "no answer"))
        for other, command in (("a", "chezmoi apply --force --parent-dirs ~/a"), ("?", "python3 %s --show" % (ROOT / HOOKS / "check_files_watch.py"))):
            both = watch.message([other, watch.OFF], "host", "").split("\n\n")
            self.assertEqual([part.split("with: ")[1] for part in both], ["rm ~/" + watch.OFF, command])


T3 = """#!/bin/sh
echo "$3" >> "$HOME/t3.ids"
if [ -n "${T3_FAILS:-}" ]; then echo "t3: not running" >&2; exit 1; fi
if [ "$3" = short ]; then echo 'No thread short. Did you mean `mcp:launch:full`?' >&2; exit 1; fi
cat >> "$HOME/t3.messages"; echo >> "$HOME/t3.messages"
"""
SYSTEMCTL = """#!/bin/sh
echo "$*" >> "$HOME/systemctl.calls"
[ -z "${SYSTEMCTL_FAILS:-}" ]
"""
LIST = [".claude/settings.json", ".codex/hooks.json", ".codex/config.toml", ".local/share/agent-harness/hooks/check_files*", DOOR, ".pi/ext/", ".claude/settings.local.json"]


class Scratch(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="check-files-")).resolve()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.env = {"HOME": str(self.home), "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "AGENT_COORDINATOR_THREAD_ID": "short", "LANG": "C.UTF-8"}
        self.tool("t3", T3)
        self.tool("systemctl", SYSTEMCTL)

    def tool(self, name, text):
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def text(self, name):
        path = self.home / name
        return path.read_text() if path.exists() else ""


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class Journey(Scratch):
    def setUp(self):
        super().setUp()
        self.src = self.home / ".local/share/chezmoi"
        files = {"dot_claude/modify_settings.json": "#!/bin/sh\nsed 's/\"deny\": \\[\\]/\"deny\": [\"ours\"]/'\n", "dot_codex/hooks.json": "{}\n", "dot_codex/config.toml": "[hooks.state]\n", "dot_pi/ext/index.ts": "one\n",
                 HOOKS + "/door.json": "{}\n", "dot_other": "one\n", HOOKS + "/check_files.json": json.dumps(LIST)}
        for name in ("check_files.py", "check_files_watch.py"):
            files[HOOKS + "/" + name] = (ROOT / HOOKS / name).read_text()
        for name, text in files.items():
            (self.src / name).parent.mkdir(parents=True, exist_ok=True)
            (self.src / name).write_text(text)
        self.settings = self.home / ".claude/settings.json"
        self.settings.parent.mkdir()
        self.settings.write_text('{"model": "a", "deny": []}\n')
        self.shell("chezmoi --no-tty apply --force")
        self.assertIn("ours", self.settings.read_text())
        self.door = self.home / DOOR

    def shell(self, command):
        r = subprocess.run(["sh", "-c", command], env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def look(self, *args, **env):
        r = subprocess.run([sys.executable, "-I", str(self.home / watch.ME), *args], env=dict(self.env, **env), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def rows(self):
        return [(r["outcome"], r.get("files")) for r in map(json.loads, self.text(".local/state/agent-ops/workflows.jsonl").splitlines())]

    def test_a_check_file_that_goes_away_is_told_once_and_the_command_brings_it_back(self):
        self.assertEqual(self.look(), "check-files: good")
        self.door.unlink()
        self.assertIn("changed since chezmoi wrote them: " + DOOR, self.look())
        self.assertEqual(self.text("t3.messages"), "")
        self.look()
        self.look()
        messages = self.text("t3.messages").splitlines()
        self.assertEqual(len(messages), 1)
        self.assertEqual(self.text("t3.ids").split(), ["short", "mcp:launch:full"])   # the full id that T3 named
        command = messages[0].split("in a plain terminal with: ")[1]
        self.assertEqual(command, "chezmoi apply --force --parent-dirs ~/" + DOOR)
        self.shell(command)
        self.assertTrue(self.door.exists())
        self.assertEqual(self.look(), "check-files: good")
        self.assertEqual(self.rows(), [("check-files-told", [DOOR]), ("check-files-good", [DOOR])])

    def repair(self):
        """Paste the command of the one message."""
        message, = self.text("t3.messages").splitlines()
        self.shell(message.split("in a plain terminal with: ")[1])
        return message

    def test_the_command_brings_a_whole_folder_back(self):
        shutil.rmtree(self.home / ".pi")
        self.look()
        self.look()
        self.repair()
        self.assertEqual((self.home / ".pi/ext/index.ts").read_text(), "one\n")
        self.assertEqual(self.look(), "check-files: good")

    def test_the_command_for_a_codex_file_also_gives_the_hooks_their_trust_back(self):
        """An apply of a file runs no script, and Codex skips a hook that is not trusted. Here the real script 90 runs, and the programs it asks write down each hook."""
        shutil.copytree(ROOT / ".chezmoitemplates", self.src / ".chezmoitemplates")
        shutil.copy(ROOT / ".chezmoidata.toml", self.src)
        shutil.copy(ROOT / "run_after_90_codex_hook_trust.sh.tmpl", self.src)
        config = self.home / ".config/chezmoi/chezmoi.yaml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"data": dict(work_data.data_for("personal"), profile="personal")}))
        for name in ("codex_trust_hooks.py", "codex_trust_stop_hook.py"):
            path = self.home / ".local/user_scripts" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("import os, sys\nopen(os.path.expanduser('~/trusted'), 'a').write(sys.argv[0].rsplit('/', 1)[1] + ' ' + str(len(sys.argv)) + '\\n')\n")
        (self.home / ".codex/config.toml").unlink()
        self.look()
        self.look()
        self.assertEqual(self.text("trusted"), "")
        self.repair()
        self.assertTrue((self.home / ".codex/config.toml").exists())
        self.assertEqual([line.split()[0] for line in self.text("trusted").splitlines()], ["codex_trust_hooks.py"] + ["codex_trust_stop_hook.py"] * 4)

    def service(self):
        """What check-files.service starts, as systemd would start it."""
        r = subprocess.run(["chezmoi", "--source", str(self.src), "execute-template"], input=(ROOT / "dot_config/systemd/user/check-files.service.tmpl").read_text(), env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        line, = re.findall(r"^ExecStart=(.*)$", r.stdout, re.M)
        r = subprocess.run(shlex.split(line.replace("%h", str(self.home))), cwd=self.home, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_a_loss_of_the_look_itself_is_told_once_with_the_command(self):
        hooks = self.home / ".local/share/agent-harness/hooks"
        every = [".local/share/agent-harness/hooks/" + n for n in ("check_files.json", "check_files.py", "check_files_watch.py", "door.json")]
        for name, gone in {"the whole folder": every, "the script": [every[2]], "the file matcher": [every[1]]}.items():
            with self.subTest(gone=name):
                (self.home / "t3.messages").unlink(missing_ok=True)
                self.assertEqual(self.service(), "check-files: good")
                shutil.rmtree(hooks) if gone == every else (self.home / gone[0]).unlink()
                for _ in range(4):
                    self.assertEqual(self.service(), "check-files: changed since chezmoi wrote them: " + ", ".join(gone))
                self.assertTrue(self.repair().endswith("chezmoi apply --force --parent-dirs " + " ".join("~/" + g for g in gone)))
                self.assertEqual(self.service(), "check-files: good")
        self.assertEqual(list(self.src.rglob("__pycache__")), [])

    def test_the_switch_of_the_caller_check_is_told_once_and_its_other_files_are_not(self):
        off = self.home / watch.OFF
        for path in (off, self.home / ".local/state/agent-ops/coordinator-relay-thread-id", self.home / ".local/state/agent-harness/callers/x.json"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        self.assertEqual(self.look(), "check-files: switched off by ~/" + watch.OFF)
        self.assertEqual(self.text("t3.messages"), "")
        self.look()
        self.assertEqual(len(self.text("t3.messages").splitlines()), 1)
        self.look()
        self.assertTrue(self.repair().endswith("switch it on again in a plain terminal with: rm ~/" + watch.OFF))
        self.assertFalse(off.exists())
        self.assertEqual(self.look(), "check-files: good")
        self.assertEqual(self.rows(), [("check-files-told", [watch.OFF]), ("check-files-good", [watch.OFF])])
        off.touch()
        self.door.unlink()
        self.assertEqual(self.look("--show"), "check-files: changed since chezmoi wrote them: %s; switched off by ~/%s" % (DOOR, watch.OFF))

    def test_the_switch_is_told_at_the_second_look_also_when_chezmoi_fails(self):
        off = self.home / watch.OFF
        off.parent.mkdir(parents=True, exist_ok=True)
        off.touch()
        self.door.unlink()
        self.look()
        self.tool("chezmoi", "#!/bin/sh\necho busy >&2\nexit 1\n")
        self.assertEqual(self.look(), "check-files: could not check: chezmoi --no-tty: exit 1: busy; switched off by ~/" + watch.OFF)
        self.assertIn("switch it on again", self.repair())
        (self.home / "t3.messages").unlink()
        self.look()
        self.assertIn("could not check them, twice in a row", self.text("t3.messages"))
        (self.bin / "chezmoi").unlink()
        self.look()   # the second look that could see the lost file: its count stayed
        self.assertEqual(self.rows(), [("check-files-told", [watch.OFF]), ("check-files-told", []), ("check-files-good", [watch.OFF]), ("check-files-told", [DOOR]), ("check-files-good", [])])

    def test_an_empty_look_and_a_shortened_list_are_told(self):
        hooks = ".local/share/agent-harness/hooks/"
        for name, text in (("check_files_watch.py", ""), ("check_files.json", '[".claude/settings.json"]')):
            with self.subTest(name=name):
                (self.home / "t3.messages").unlink(missing_ok=True)
                (self.home / (hooks + name)).write_text(text)
                for _ in range(2):
                    self.assertEqual(self.service(), "check-files: changed since chezmoi wrote them: " + hooks + name)
                self.repair()
                self.assertEqual(self.service(), "check-files: good")

    def test_a_look_by_hand_without_the_file_matcher_names_it(self):
        (self.home / ".local/share/agent-harness/hooks/check_files.py").unlink()
        self.assertEqual(self.look("--show"), "check-files: changed since chezmoi wrote them: .local/share/agent-harness/hooks/check_files.py")

    def test_what_is_a_loss_and_what_is_not(self):
        self.settings.write_text(self.settings.read_text().replace('"a"', '"b"'))   # a person changes the model; our entry is still there
        (self.home / ".other").write_text("mine\n")                                   # not on the list
        (self.home / ".claude/settings.local.json").write_text("{}")                  # on the list, not managed
        (self.src / "dot_codex/hooks.json").write_text('{"new": 1}\n')                 # an update that is not applied yet
        self.assertEqual(self.look("--show"), "check-files: good")
        self.settings.write_text('{"model": "b", "deny": []}\n')
        (self.home / ".pi/ext/index.ts").write_text("two\n")                          # in a folder on the list
        self.assertEqual(self.look("--show"), "check-files: changed since chezmoi wrote them: .claude/settings.json, .pi/ext/index.ts")
        self.assertEqual((self.text("t3.ids"), self.text(".local/state/agent-harness/check-files.json")), ("", ""))   # --show sends and saves nothing

    def test_chezmoi_that_fails_is_could_not_check(self):
        self.tool("chezmoi", '#!/bin/sh\necho "chezmoi: timeout obtaining persistent state lock, is another instance of chezmoi running?" >&2\nexit 1\n')
        for _ in range(3):
            self.assertIn("could not check: chezmoi --no-tty: exit 1: chezmoi: timeout obtaining persistent state lock", self.look())
        self.assertEqual(len(self.text("t3.messages").splitlines()), 1)
        self.assertIn("could not check them, twice in a row", self.text("t3.messages"))
        (self.bin / "chezmoi").unlink()
        self.look()
        self.assertEqual(self.rows(), [("check-files-told", []), ("check-files-good", [])])

    def test_chezmoi_that_hangs_is_could_not_check(self):
        self.tool("slow", "#!/bin/sh\nexec sleep 30\n")
        with self.assertRaisesRegex(watch.CouldNotCheck, "did not answer in 1 s"):
            watch.run(str(self.bin / "slow"), seconds=1)
        self.assertGreaterEqual(watch.CHEZMOI_S, 120)

    def test_a_message_that_is_not_sent_leaves_a_failed_row_and_is_tried_again(self):
        self.door.unlink()
        self.look()
        self.look(T3_FAILS="1")
        self.look()
        self.look()
        self.assertEqual([o for o, _ in self.rows()], ["check-files-send-failed", "check-files-told"])   # the watchdog reports a row that ends in -failed
        self.assertEqual(len(self.text("t3.messages").splitlines()), 1)

    def test_after_a_revert_it_stops_its_own_timer(self):
        for name in ("check_files.py", "check_files_watch.py", "check_files.json"):
            (self.src / HOOKS / name).unlink()
        self.assertIn("no longer manages this look", self.look())
        self.assertEqual(self.text("systemctl.calls").strip(), "--user disable --now check-files.timer")
        self.assertEqual(self.rows(), [("check-files-retired", None)])


UNIT = """#!/bin/sh
# systemctl with one timer, whose state is a file.
echo "$*" >> "$HOME/systemctl.calls"
case $2 in
  show-environment) ;;
  is-enabled|is-active) [ -f "$HOME/timer.on" ] ;;
  show) echo no ;;
  restart) touch "$HOME/timer.on" ;;
  enable) case $* in *--now*) touch "$HOME/timer.on" ;; esac ;;
  disable) rm -f "$HOME/timer.on" ;;
esac
"""


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class Loader(Scratch):
    """run_after_98_check_files_systemd.sh: the timer is what the approval row says."""

    def setUp(self):
        super().setUp()
        self.tool("systemctl", UNIT)
        self.on = self.home / "timer.on"

    def rendered(self, profile="personal", **row):
        rows = (ROOT / "dot_config/private_agent-harness/schedule-approvals.yaml").read_text()
        head, mine = rows.split("  check-files:\n")
        for old, new in row.items():
            self.assertIn(old + ":", mine)
            mine = mine.replace(*new, 1)
        src = Path(tempfile.mkdtemp(dir=self.home))
        (src / "dot_config/private_agent-harness").mkdir(parents=True)
        (src / "dot_config/private_agent-harness/schedule-approvals.yaml").write_text(head + "  check-files:\n" + mine)
        config = src / "chezmoi.json"
        config.write_text(json.dumps({"data": {"profile": profile}}))
        r = subprocess.run(["chezmoi", "--source", str(src), "--config", str(config), "execute-template"], input=(ROOT / "run_after_98_check_files_systemd.sh.tmpl").read_text(),
                           env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def start(self, script):
        (self.home / "systemctl.calls").unlink(missing_ok=True)
        r = subprocess.run(["sh"], input=script, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return self.text("systemctl.calls")

    @unittest.skipUnless(sys.platform == "linux", "the script is empty off Linux")
    def test_an_apply_starts_the_timer_and_starts_it_again_after_the_way_back(self):
        script = self.rendered(hosts=("[omarchy]", "[%s]" % os.uname().nodename.split(".")[0]))
        self.assertIn("restart check-files.timer", self.start(script))
        self.assertTrue(self.on.exists())
        self.assertNotIn("restart", self.start(script))   # it runs already
        self.on.unlink()                                    # the way back stopped it, and an update brought the change back
        self.start(script)
        self.assertTrue(self.on.exists())

    @unittest.skipUnless(sys.platform == "linux", "the script is empty off Linux")
    def test_a_row_that_is_off_or_names_another_host_stops_the_timer(self):
        here = ("[omarchy]", "[%s]" % os.uname().nodename.split(".")[0])
        for row in ({"hosts": here, "enabled": ("enabled: true", "enabled: false")}, {"hosts": ("[omarchy]", "[another-host]")}):
            with self.subTest(row):
                self.on.touch()
                script = self.rendered(**row)
                self.assertIn("disable --now check-files.timer", self.start(script))
                self.assertFalse(self.on.exists())
                self.assertNotIn("disable", self.start(script))

    def test_the_readme_command_starts_the_timer_after_a_plain_apply_of_a_path(self):
        command, = re.findall(r"the timer is still off.*?start it with `([^`]+)`", README, re.S)
        self.assertEqual(self.start(command).splitlines(), ["--user daemon-reload", "--user enable --now check-files.timer"])
        self.assertTrue(self.on.exists())

    def test_it_is_empty_on_the_other_profiles(self):
        for profile in ("axon-work-computer", "termux"):
            self.assertEqual(self.rendered(profile).strip(), "", profile)


if __name__ == "__main__":
    unittest.main()
