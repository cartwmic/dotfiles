"""The agent host pod writes the Coordinator thread id that `workflow_clients/ask-owner.ts` reads (`readThreadId`, third place: the file
`<state dir>/agent-ops/coordinator-thread-id`), so a steward ask there reaches the Coordinator thread instead of ending `NOT NOTIFIED`.

`run_onchange_after_95_agent_host_coordinator_thread_id.sh.tmpl` writes it. `.chezmoiignore` keeps that script only in container mode and only when
STEWARD_HOSTNAME is `agent-host`. The id is the data key `agentHostCoordinator.threadId` in `.chezmoidata.toml`. Two more keys, `relayThreadId` and `environmentId`, make the script
also write `coordinator-relay-thread-id` (two lines), which sends a notice through a pod-local relay thread; `relayThreadId = ""` removes that file.

Real chezmoi against this source, a throwaway HOME, config and persistent state; nothing real is read or written. The tests use a dummy id, never the real
one, except one round-trip test that reads the real relay id from the data file at run time. Run: python3 -m unittest discover -s tests/agent-host
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_tree  # noqa: E402  (the repo's source with its archive URLs pointed at local stand-ins: chezmoi downloads nothing)

SCRIPT = "95_agent_host_coordinator_thread_id.sh"
TEMPLATE = REPO / "run_onchange_after_95_agent_host_coordinator_thread_id.sh.tmpl"
DUMMY = "mcp:test-thread"
DUMMY_RELAY = "relay-test-thread"
DUMMY_ENV = "env-test-dummy"
TS_LOADER = REPO / "tests/t3-workflows/ts_loader.js"
ASK_OWNER = REPO / "dot_local/share/agent-harness/workflow_clients/ask-owner.ts"
HOST = {"address": "192.0.2.1", "user": "tester"}
PHONE = {"wgAddress": "192.0.2.2", "lanAddress": "192.0.2.3", "user": "tester"}
# The local data keys the personal profile requires (docs/profiles.md "Local data keys"); placeholder values.
PERSONAL = {"rustdesk": {"server": "192.0.2.4"},
            "sshHosts": {"kgate": HOST, "dailyPhone": PHONE, "sshPhone": PHONE, "server": HOST, "laptop": HOST}}
TERMUX = {"sshHosts": {k: HOST for k in ("server", "laptop", "macbook", "macKvm", "whonixGw", "whonixWs")}}
WORK = {"workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "op://test/gateway",
        "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "op://test/devportal"}


def real_data():
    return tomllib.loads((REPO / ".chezmoidata.toml").read_text())["agentHostCoordinator"]


def real_id():
    return real_data()["threadId"]


def real_env():
    return real_data()["environmentId"]


class Box:
    """A throwaway HOME, chezmoi config (data: profile, the dummy id, extras) and persistent state."""
    def __init__(self, test, profile="personal", container=True, data=None, thread_id=DUMMY, relay="", env=DUMMY_ENV):
        self.tmp = Path(tempfile.mkdtemp(prefix="coord-thread-"))
        test.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state = self.tmp / "chezmoi-state.boltdb"
        self.config = self.tmp / "chezmoi.yaml"
        self.write_config(profile, container, data, thread_id, relay, env)
        self.file = self.home / ".local/state/agent-ops/coordinator-thread-id"
        self.relay_file = self.home / ".local/state/agent-ops/coordinator-relay-thread-id"

    def write_config(self, profile, container, data, thread_id, relay="", env=DUMMY_ENV):
        # Both relay keys are always written, so the repo's own data never leaks into a test.
        body = {"profile": profile, "agentHostCoordinator": {"threadId": thread_id, "relayThreadId": relay, "environmentId": env}}
        if container:
            body["container"] = {"enabled": True}
        body.update(data if data is not None else (PERSONAL if profile == "personal" else {}))
        self.config.write_text(json.dumps({"data": body}))

    def env(self, steward=None, path_prefix=None):
        extra = {"STEWARD_HOSTNAME": steward} if steward else {}
        env = source_tree.chezmoi_env(self.home, **extra)
        # The state dir the script and the reader will use sits inside the throwaway home, never the machine's.
        assert "XDG_STATE_HOME" not in env and env["HOME"] == str(self.home)
        if path_prefix:   # in front of chezmoi_env's no-op dir, so a stand-in command here wins the lookup
            env["PATH"] = f"{path_prefix}{os.pathsep}{env['PATH']}"
        return env

    def run(self, *args, steward=None, stdin=None, path_prefix=None):
        return subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(self.config), "--config-format", "yaml", "--destination", str(self.home),
                               "--persistent-state", str(self.state), *[str(a) for a in args]],
                              input=stdin, capture_output=True, text=True, env=self.env(steward, path_prefix), timeout=180)

    def managed(self, steward=None):
        r = self.run("managed", steward=steward)
        assert r.returncode == 0, r.stderr
        return set(r.stdout.split())

    def apply_script(self, steward="agent-host", path_prefix=None):
        return self.run("apply", "--include=scripts", self.home / SCRIPT, steward=steward, path_prefix=path_prefix)

    def repair(self, steward="agent-host"):
        """The one-command repair docs/container-mode.md gives: render the script and run it."""
        rendered = self.run("execute-template", stdin=TEMPLATE.read_text(), steward=steward)
        assert rendered.returncode == 0, rendered.stderr
        return subprocess.run(["sh"], input=rendered.stdout, capture_output=True, text=True, env=self.env(steward), timeout=60)


class OneKey(unittest.TestCase):
    def test_a_config_value_replaces_the_repo_value_in_the_template_data(self):   # step 0: the tests' dummy id is what the template sees
        box = Box(self)
        r = box.run("execute-template", stdin="{{ .agentHostCoordinator.threadId }}")
        self.assertEqual((r.returncode, r.stdout), (0, DUMMY), r.stderr)

    def test_the_repo_data_holds_one_well_formed_id(self):
        self.assertRegex(real_id(), r"^[A-Za-z0-9._:-]{1,200}$")

    def test_the_repo_data_holds_a_well_formed_environment_id_and_no_relay_yet_or_a_well_formed_one(self):
        self.assertRegex(real_env(), r"^[A-Za-z0-9._:-]{1,200}$")
        relay = real_data()["relayThreadId"]
        self.assertTrue(relay == "" or re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", relay), relay)

    def test_the_real_environment_id_is_in_no_non_data_file(self):
        needle = real_env()
        for rel in ("tests/agent-host/test_coordinator_thread_id.py", "tests/t3-workflows/test_ask_owner.py", ASK_OWNER.relative_to(REPO).as_posix(), ".chezmoiignore",
                    "docs/container-mode.md", "docs/profiles.md", "dot_local/share/agent-harness/README.md.tmpl", TEMPLATE.name):
            self.assertNotIn(needle, (REPO / rel).read_text(), rel)

    def test_the_real_relay_id_when_set_is_in_no_non_data_file(self):
        needle = real_data()["relayThreadId"]
        if not needle:
            self.skipTest("no relay thread id is set in the repo data")
        for rel in ("tests/agent-host/test_coordinator_thread_id.py", "tests/t3-workflows/test_ask_owner.py", ASK_OWNER.relative_to(REPO).as_posix(), ".chezmoiignore",
                    "docs/container-mode.md", "docs/profiles.md", "dot_local/share/agent-harness/README.md.tmpl", TEMPLATE.name):
            self.assertNotIn(needle, (REPO / rel).read_text(), rel)

    def test_the_real_id_is_in_no_other_file_this_change_adds_or_edits(self):   # the id lives once; PR and commit text are checked by hand (public-text-check has no pattern for it)
        needle = real_id()
        for rel in ("tests/agent-host/test_coordinator_thread_id.py", "tests/support/source_tree.py", "tests/support/test_source_tree.py", ".chezmoiignore",
                    "docs/container-mode.md", "docs/profiles.md", "dot_local/share/agent-harness/README.md.tmpl", TEMPLATE.name):
            self.assertNotIn(needle, (REPO / rel).read_text(), rel)


class Gate(unittest.TestCase):
    def test_written_on_agent_host_the_script_is_managed(self):
        self.assertIn(SCRIPT, Box(self).managed(steward="agent-host"))

    def test_not_managed_where_the_gate_is_closed(self):
        cases = [("personal Linux, no container, no env", dict(container=False), None),
                 ("omarchy with a stray STEWARD_HOSTNAME=agent-host", dict(container=False), "agent-host"),
                 ("the coordinatord container (container mode, no env)", dict(), None),
                 ("container mode, another host name", dict(), "omarchy"),
                 ("axon-work-computer with the env", dict(profile="axon-work-computer", container=False, data=WORK), "agent-host"),
                 ("termux with the env", dict(profile="termux", container=False, data=TERMUX), "agent-host")]
        for label, kw, steward in cases:
            with self.subTest(label):
                self.assertNotIn(SCRIPT, Box(self, **kw).managed(steward=steward))

    def test_the_default_container_script_set_is_unchanged_by_the_new_script(self):
        scripts = {p for p in Box(self).managed() if p[:2].isdigit() and p.endswith(".sh") and "/" not in p}
        self.assertNotIn(SCRIPT, scripts)
        self.assertEqual(len(scripts), 9)


class Write(unittest.TestCase):
    def test_the_targeted_apply_writes_the_file_exactly_and_leaves_no_temp_file(self):
        box = Box(self)
        r = box.apply_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(box.file.read_text(), DUMMY + "\n")
        self.assertEqual(box.file.stat().st_mode & 0o777, 0o644)
        self.assertEqual([p.name for p in box.file.parent.iterdir()], ["coordinator-thread-id"])

    def test_a_different_file_is_replaced_a_changed_id_rewrites_and_an_unchanged_apply_does_not_rerun(self):
        box = Box(self)
        box.file.parent.mkdir(parents=True)
        box.file.write_text("mcp:something-else\n")
        self.assertEqual(box.apply_script().returncode, 0)
        self.assertEqual(box.file.read_text(), DUMMY + "\n")
        box.file.unlink()
        self.assertEqual(box.apply_script().returncode, 0)
        self.assertFalse(box.file.exists(), "run_onchange does not rerun on the same text")
        box.write_config("personal", True, None, "mcp:test-thread-two")
        self.assertEqual(box.apply_script().returncode, 0)
        self.assertEqual(box.file.read_text(), "mcp:test-thread-two\n")

    def test_the_repair_command_rewrites_a_deleted_file(self):
        box = Box(self)
        self.assertEqual(box.apply_script().returncode, 0)
        box.file.unlink()
        r = box.repair()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(box.file.read_text(), DUMMY + "\n")

    def test_a_write_failure_is_loud_and_not_recorded_as_done(self):
        box = Box(self)
        (box.home / ".local/state").mkdir(parents=True)
        (box.home / ".local/state/agent-ops").write_text("a file where the folder should be")
        r = box.apply_script()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("agent-ops", r.stderr)
        self.assertEqual(r.stderr.count("mkdir"), 1, r.stderr)
        (box.home / ".local/state/agent-ops").unlink()   # fixed: the next apply runs it, because the failed run was not recorded
        self.assertEqual(box.apply_script().returncode, 0)
        self.assertEqual(box.file.read_text(), DUMMY + "\n")

    def test_a_write_failure_names_the_path_whatever_mkdir_prints(self):   # the CI runner's mkdir says only "mkdir: Already exists"
        box = Box(self)
        fakebin = box.tmp / "fakebin"
        fakebin.mkdir()
        (fakebin / "mkdir").write_text("#!/bin/sh\necho 'mkdir: Already exists' >&2\nexit 1\n")
        (fakebin / "mkdir").chmod(0o755)
        (box.home / ".local/state").mkdir(parents=True)
        (box.home / ".local/state/agent-ops").write_text("a file where the folder should be")
        r = box.apply_script(path_prefix=fakebin)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("agent-ops", r.stderr)
        self.assertEqual(r.stderr.count("mkdir"), 1, r.stderr)
        (box.home / ".local/state/agent-ops").unlink()   # the real mkdir now: the failed run was not recorded, so this one runs
        self.assertEqual(box.apply_script().returncode, 0)
        self.assertEqual(box.file.read_text(), DUMMY + "\n")

    def test_a_bad_id_fails_at_render(self):
        for bad in ("has a space", "x" * 201, ""):
            with self.subTest(bad[:12]):
                box = Box(self, thread_id=bad)
                r = box.run("execute-template", stdin=TEMPLATE.read_text(), steward="agent-host")
                self.assertNotEqual(r.returncode, 0, r.stdout)


class OtherHostsUntouched(unittest.TestCase):
    def test_omarchy_keeps_its_own_file_and_its_state_directories(self):
        box = Box(self, container=False)
        (box.home / "git/coordinator/src/t3-hook").mkdir(parents=True)
        ops = box.file.parent
        ops.mkdir(parents=True)
        os.chmod(ops.parent, 0o700)
        os.chmod(ops, 0o700)
        box.file.write_text("mcp:omarchy-own\n")
        (ops / "workflows.jsonl").write_text('{"utc":"x"}\n')
        before = (box.file.read_bytes(), [(p.stat().st_mode, p.stat().st_mtime_ns) for p in (ops.parent, ops)])
        for steward in (None, "agent-host"):
            r = box.run("apply", "--exclude=scripts,externals", steward=steward)
            self.assertEqual(r.returncode, 0, r.stderr)
            status = box.run("status", "--exclude=externals", steward=steward)
            self.assertEqual(status.returncode, 0, status.stderr)
            self.assertNotIn(SCRIPT, status.stdout)
            self.assertFalse([p for p in box.managed(steward=steward) if p.startswith(".local/state")])
            self.assertEqual((box.file.read_bytes(), [(p.stat().st_mode, p.stat().st_mtime_ns) for p in (ops.parent, ops)]), before)


class Relay(unittest.TestCase):
    def test_a_relay_id_writes_the_two_line_file_mode_644_and_leaves_no_temp_file(self):
        box = Box(self, relay=DUMMY_RELAY)
        r = box.apply_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(box.relay_file.read_text(), f"{DUMMY_RELAY}\n{DUMMY_ENV}\n")
        self.assertEqual(box.relay_file.stat().st_mode & 0o777, 0o644)
        self.assertEqual(box.file.read_text(), DUMMY + "\n")
        self.assertEqual(sorted(p.name for p in box.file.parent.iterdir()), ["coordinator-relay-thread-id", "coordinator-thread-id"])

    def test_an_empty_relay_id_writes_no_file_and_removes_one_written_before(self):
        box = Box(self)
        self.assertEqual(box.apply_script().returncode, 0)
        self.assertFalse(box.relay_file.exists())
        self.assertEqual([p.name for p in box.file.parent.iterdir()], ["coordinator-thread-id"])
        box.write_config("personal", True, None, DUMMY, DUMMY_RELAY, DUMMY_ENV)
        self.assertEqual(box.apply_script().returncode, 0)
        self.assertTrue(box.relay_file.exists())
        box.write_config("personal", True, None, DUMMY, "", DUMMY_ENV)   # the undo: set "" and apply
        r = box.apply_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(box.relay_file.exists())
        self.assertEqual(box.file.read_text(), DUMMY + "\n")

    def test_a_changed_relay_or_environment_id_rewrites_the_file(self):
        box = Box(self, relay=DUMMY_RELAY)
        self.assertEqual(box.apply_script().returncode, 0)
        box.write_config("personal", True, None, DUMMY, "relay-two", DUMMY_ENV)
        self.assertEqual(box.apply_script().returncode, 0)
        self.assertEqual(box.relay_file.read_text(), f"relay-two\n{DUMMY_ENV}\n")
        box.write_config("personal", True, None, DUMMY, "relay-two", "env-two")
        self.assertEqual(box.apply_script().returncode, 0)
        self.assertEqual(box.relay_file.read_text(), "relay-two\nenv-two\n")

    def test_bad_relay_or_environment_data_fails_at_render_even_with_no_relay(self):
        cases = [("a relay id with a space", dict(relay="has a space")), ("a relay id too long", dict(relay="x" * 201)),
                 ("a bad environment id", dict(relay=DUMMY_RELAY, env="bad env")), ("a bad environment id and no relay", dict(env="bad env")),
                 ("an environment id with a newline", dict(env="env\nrm -rf")), ("an environment id too long", dict(env="x" * 201)),
                 ("a relay id and no environment id", dict(relay=DUMMY_RELAY, env=""))]
        for label, kw in cases:
            with self.subTest(label):
                box = Box(self, **kw)
                r = box.run("execute-template", stdin=TEMPLATE.read_text(), steward="agent-host")
                self.assertNotEqual(r.returncode, 0, r.stdout)
                self.assertNotIn("#!/bin/sh", r.stdout)

    def test_an_empty_environment_id_with_no_relay_renders(self):
        box = Box(self, env="")
        r = box.run("execute-template", stdin=TEMPLATE.read_text(), steward="agent-host")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_config_that_sets_only_the_thread_id_still_renders_and_the_relay_file_follows_the_repo_data(self):   # a config that leaves keys out still renders; `dig` keeps it working
        box = Box(self)
        box.config.write_text(json.dumps({"data": {"profile": "personal", "container": {"enabled": True}, **PERSONAL, "agentHostCoordinator": {"threadId": DUMMY}}}))
        self.assertEqual(box.apply_script().returncode, 0)
        self.assertEqual(box.file.read_text(), DUMMY + "\n")
        # The keys the config leaves out come from .chezmoidata.toml (deep merge), so the relay file follows the repo's own relay id.
        self.assertEqual(box.relay_file.exists(), real_data()["relayThreadId"] != "")

    def test_the_empty_relay_path_exits_zero_under_set_u_with_no_leftovers(self):
        box = Box(self)
        r = box.repair()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([p.name for p in box.file.parent.iterdir()], ["coordinator-thread-id"])

    def test_a_relay_write_failure_is_loud_names_the_path_and_leaves_no_temp_file(self):
        box = Box(self, relay=DUMMY_RELAY)
        fakebin = box.tmp / "fakebin"
        fakebin.mkdir()
        (fakebin / "mv").write_text('#!/bin/sh\ncase "$*" in *coordinator-relay-thread-id) echo "mv: no" >&2; exit 1;; esac\nexec /usr/bin/env -u PATH mv "$@"\n')
        (fakebin / "mv").chmod(0o755)
        r = box.apply_script(path_prefix=fakebin)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("coordinator-relay-thread-id", r.stderr)
        self.assertEqual([p.name for p in box.file.parent.iterdir() if p.name.startswith(".")], [], "both temp files are cleaned up")

    def test_a_relay_remove_failure_is_loud(self):
        box = Box(self)
        ops = box.file.parent
        (ops / "coordinator-relay-thread-id").mkdir(parents=True)
        (ops / "coordinator-relay-thread-id" / "keep").write_text("x")   # rm -f of a non-empty folder fails
        r = box.apply_script()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("remove", r.stderr)


@unittest.skipUnless(shutil.which("node"), "node runs the TypeScript reader")
class ReaderRoundTrip(unittest.TestCase):
    def test_ask_owner_reads_the_id_the_apply_wrote_as_the_file_source(self):
        box = Box(self)
        self.assertEqual(box.apply_script().returncode, 0)
        script = ("const { loadTs } = require(%s); console.log(JSON.stringify(loadTs(%s).readThreadId()));" % (json.dumps(str(TS_LOADER)), json.dumps(str(ASK_OWNER))))
        env = {"PATH": os.environ["PATH"], "HOME": str(box.home)}   # no XDG_STATE_HOME and no AGENT_COORDINATOR_THREAD_ID
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {"threadId": DUMMY, "source": "file"})

    def test_ask_owner_reads_the_relay_file_the_apply_wrote_and_none_after_the_undo(self):
        box = Box(self, relay=DUMMY_RELAY)
        self.assertEqual(box.apply_script().returncode, 0)
        script = ("const { loadTs } = require(%s); console.log(JSON.stringify(loadTs(%s).readRelay()));" % (json.dumps(str(TS_LOADER)), json.dumps(str(ASK_OWNER))))
        env = {"PATH": os.environ["PATH"], "HOME": str(box.home)}
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {"relayThreadId": DUMMY_RELAY, "environmentId": DUMMY_ENV, "coordinatorThreadId": DUMMY})
        box.write_config("personal", True, None, DUMMY, "", DUMMY_ENV)
        self.assertEqual(box.apply_script().returncode, 0)
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(json.loads(r.stdout), None)


    def test_the_real_relay_id_in_the_data_file_is_written_and_read_back(self):
        relay, env_id, coordinator = real_data()["relayThreadId"], real_env(), real_id()
        if relay == "" or not env_id or not coordinator:
            self.skipTest("no relay thread id is set in the repo data")
        box = Box(self)
        # No agentHostCoordinator key in the config, so chezmoi reads .chezmoidata.toml itself, as on the pod.
        box.config.write_text(json.dumps({"data": {"profile": "personal", "container": {"enabled": True}, **PERSONAL}}))
        self.assertEqual(box.apply_script().returncode, 0)
        self.assertEqual(box.relay_file.read_text(), f"{relay}\n{env_id}\n")
        script = ("const { loadTs } = require(%s); console.log(JSON.stringify(loadTs(%s).readRelay()));" % (json.dumps(str(TS_LOADER)), json.dumps(str(ASK_OWNER))))
        env = {"PATH": os.environ["PATH"], "HOME": str(box.home)}
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {"relayThreadId": relay, "environmentId": env_id, "coordinatorThreadId": coordinator})


if __name__ == "__main__":
    unittest.main()
