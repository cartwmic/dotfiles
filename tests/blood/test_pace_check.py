#!/usr/bin/env python3
"""blood/pace-check: end-to-end tests against the compiled Blood `pace-check` binary.

Covers all three owner examples (hold lowest rank and auto-resume in rank order with
all messages kept, owner card answer bypasses hold immediately, off switch flushes
held chats and retries failed sends), real `t3 thread send <thread> -` stdin framing,
release nonce protection, Antigravity `lastUserInput` + `invocationNum` gating,
scheduled continuation bypass, Claude one-shot `claude -p` helper bypass, corrupt/
unreadable queue recovery, refilled plan recovery, `ack-notices` retry, and Codex
`session_id` lookup under a live WAL writer.

    python3 tests/blood/test_pace_check.py -v
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from blood_toolchain import require_compiler

REPO = Path(__file__).resolve().parents[2]
PKG_DIR = REPO / "blood/pace-check"
sys.path.insert(0, str(REPO / "tests/support"))
import source_slice
import google_alerts  # noqa: E402
import t3_store  # noqa: E402


def _write_fake_bin(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class PaceCheckCli(unittest.TestCase):
    _build_dir: tempfile.TemporaryDirectory | None = None
    _binary: Path | None = None

    @classmethod
    def setUpClass(cls) -> None:
        if packaged := os.environ.get("PACE_CHECK_TEST_BINARY"):
            cls._binary = Path(packaged).resolve(strict=True)
            return
        blood_bin = require_compiler()
        cls._build_dir = tempfile.TemporaryDirectory(prefix="pace-check-blood-test-")
        out = Path(cls._build_dir.name) / "pace-check"
        db = Path(cls._build_dir.name) / "db"
        db.mkdir()
        r = subprocess.run(
            [blood_bin, "--db", str(db), "build", "--release", "-o", str(out)],
            cwd=PKG_DIR,
            capture_output=True,
            text=True,
            timeout=180,
        )
        if r.returncode != 0:
            raise RuntimeError(f"blood build failed:\n{r.stdout}\n{r.stderr}")
        cls._binary = out

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._build_dir is not None:
            cls._build_dir.cleanup()

    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="pace-check-case-")
        self.dir = Path(self.td.name)
        self.addCleanup(self.td.cleanup)
        self.state_dir = self.dir / "pace-check"
        self.allow_dir = self.dir / "allowances"
        self.allow_dir.mkdir(parents=True)
        self.t3_home = self.dir / ".t3"
        self.t3_db = self.t3_home / "userdata/statev2.sqlite"
        self.workflows_log = self.dir / "workflows.jsonl"
        self.off_file = self.dir / "pace-check.off"
        if sys.platform.startswith("linux"):
            _write_fake_bin(self.dir / "systemctl", "exit 0")
        self.sends_log = self.dir / "t3-sends.jsonl"
        self.fail_flag = self.dir / "t3-fail"
        # Validate exact real `t3 thread send <thread> -` CLI contract (reject unknown flags like --client-request-id, require stdin `-`).
        t3_script = self.dir / "fake_t3.py"
        t3_script.write_text(
            "import json, os, sys\n"
            f"fail_flag = {json.dumps(str(self.fail_flag))}\n"
            f"log_path = {json.dumps(str(self.sends_log))}\n"
            "args = sys.argv[1:]\n"
            "if args == ['usage', 'limits']:\n"
            "    first = not os.path.exists(log_path + '.sample')\n"
            "    open(log_path + '.sample', 'a').close()\n"
            "    w = dict(kind='weekly',usedPercent=42 if first else 2)\n"
            "    if os.environ.get('RESET_ONLY'):\n"
            "        w.update(usedPercent=42,resetsAt='2027-01-01T00:00:00Z' if first else '2027-01-08T00:00:00Z')\n"
            "    print(json.dumps({'accounts':[{'driver':'codex','limits':{'windows':[w]}}]}))\n"
            "    sys.exit(0)\n"
            "wait = args[-1:] == ['--wait']\n"
            "if wait: args.pop()\n"
            "if len(args) != 4 or args[0] != 'thread' or args[1] != 'send' or args[3] != '-':\n"
            "    sys.stderr.write('Unrecognized flag or bad args: ' + repr(args) + '\\n')\n"
            "    sys.exit(2)\n"
            "body = sys.stdin.read()\n"
            "if os.path.exists(fail_flag):\n"
            "    sys.stderr.write('simulated t3 delivery outage\\n')\n"
            "    sys.exit(1)\n"
            "first_delivery = not os.path.exists(log_path)\n"
            "open(log_path, 'a').write(json.dumps({'thread': args[2], 'body': body}) + '\\n')\n"
            "if body.startswith('URGENT: STOP codex'):\n"
            "    with open(os.path.join(os.environ['PACE_CHECK_STATE_DIR'], 'queue.json')) as queue:\n"
            "        state = json.load(queue)\n"
            "        assert state['stopped_plans'][0]['plan'] == 'codex'\n"
            "    if os.environ.get('CHANGE_HOLD'):\n"
            "        state['stopped_plans'][0]['reason'] = 'manual'\n"
            "        if os.environ['CHANGE_HOLD'] == 'release': state['stopped_plans'] = []\n"
            "        with open(queue.name, 'w') as out: json.dump(state, out)\n"
            "    assert wait and args[2] == 'coord-thread-1'\n"
            "    if os.environ.get('FAIL_FIRST_TURN') and first_delivery:\n"
            "        sys.exit(1)\n"
            "    if os.environ.get('COORD_STOP'):\n"
            "        import subprocess\n"
            "        if os.environ.get('BUSY_TURN'):\n"
            "            for _ in range(3):\n"
            "                snapshot = subprocess.check_output([os.environ['COORD_STOP'], 'list', '--json'])\n"
            "                assert any(h['plan'] == 'codex' for h in json.loads(snapshot)['stopped_plans'])\n"
            "                assert json.load(open(os.environ['BUSY_TURN']))['local_threads']\n"
            "                assert 'stop-unconfirmed' not in open(os.path.join(os.environ['PACE_CHECK_STATE_DIR'], 'log.jsonl')).read()\n"
            "        command = body.split('`')[1].split()\n"
            "        assert command[:3] == ['pace-check', 'stop', 'codex']\n"
            "        os.environ['PACE_CHECK_NOW'] = os.environ['PACE_CHECK_NOW'].replace(':00Z', ':05Z')\n"
            "        sys.exit(subprocess.call([os.environ['COORD_STOP'], *command[1:]]))\n",
            encoding="utf-8",
        )
        self.fake_t3 = _write_fake_bin(self.dir / "fake-t3", f'exec "{sys.executable}" "{t3_script}" "$@"')
        # Production account->plan map comes solely from workflows.jsonl allowance rows.
        self.workflows_log.write_text(
            json.dumps({
                "action": "allowances",
                "allowances": [
                    {"key": "acc-codex", "driver": "codex", "kind": "weekly", "scope": ""},
                    {"key": "acc-agy", "driver": "antigravity", "kind": "weekly", "scope": ""},
                    {"key": "acc-claude", "driver": "claudeAgent", "kind": "weekly", "scope": ""},
                ],
            }) + "\n",
            encoding="utf-8",
        )

    def _add_thread(self, tid: str, driver: str, model: str, title: str, *, seat: str = "Lead", created_at: str = "2026-12-28T01:00:00Z", settled_at: str | None = None) -> None:
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_threads",
            thread_id=tid,
            deleted_at=None,
            archived_at=None,
            created_at=created_at,
            payload_json=json.dumps({
                "title": title,
                "createdBy": "agent",
                "providerInstanceId": driver,
                "modelSelection": {"instanceId": driver, "model": model},
                "lineage": {"parentThreadId": None},
                "settledAt": settled_at,
            }),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id=f"m-{tid}-0",
            thread_id=tid,
            role="user",
            created_at=created_at,
            payload_json=json.dumps({"text": f"Seat: {seat} — {title}", "createdBy": "agent"}),
        )

    def _add_run(self, run_id: str, tid: str, driver: str, model: str, start: str, end: str | None) -> None:
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id=run_id,
            thread_id=tid,
            provider_instance_id=driver,
            requested_at=start,
            completed_at=end,
            status="completed" if end else "running",
            payload_json=json.dumps({"startedAt": start, "modelSelection": {"instanceId": driver, "model": model}}),
        )

    def _write_history(self, rows: list[dict]) -> None:
        (self.allow_dir / "history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def run_cli(self, *args, now="2026-12-28T06:00:00Z", stdin="", extra_env=None):
        env = self.cli_env(now, extra_env)
        return subprocess.run([str(self._binary), *args], input=stdin, capture_output=True, text=True, timeout=15 if args[0] == "hook" else 30, env=env)

    def cli_env(
        self,
        now: str = "2026-12-28T06:00:00Z",
        extra_env: dict[str, str] | None = None,
    ) -> dict[str, str]:
        assert self._binary is not None
        env = {
            **os.environ,
            "PATH": f"{self.dir}:{os.environ['PATH']}",
            "HOME": str(self.dir),
            "T3CODE_HOME": str(self.t3_home),
            "XDG_STATE_HOME": str(self.dir / "state"),
            "T3_ACP_MCP_NODE": "",
            "T3CODE_THREAD_ID": "",
            "PACE_CHECK_NOW": now,
            "PACE_CHECK_STATE_DIR": str(self.state_dir),
            "PACE_CHECK_OFF_FILE": str(self.off_file),
            "PACE_CHECK_T3_DB": str(self.t3_db),
            "PACE_CHECK_ALLOWANCES_DIR": str(self.allow_dir),
            "PACE_CHECK_WORKFLOWS_LOG": str(self.workflows_log),
            "PACE_CHECK_MAIN_THREAD_ID": "main-thread-1",
            "AGENT_COORDINATOR_THREAD_ID": "coord-thread-1",
            "PACE_CHECK_T3_BIN": str(self.fake_t3),
        }
        if extra_env:
            env.update(extra_env)
        return env

    def connect_host(self, environment):
        follow = self.dir / ".config/agent-harness/agent-host-follow"
        follow.parent.mkdir(parents=True)
        follow.write_text("on\n")
        remote = self.dir / "destination"
        remote_bin = remote / ".local/share/blood/bin/pace-check"
        remote_bin.parent.mkdir(parents=True)
        remote_bin.symlink_to(self._binary)
        identity = remote / ".t3/userdata/environment-id"
        identity.parent.mkdir(parents=True)
        identity.write_text(environment)
        links = [{"label": "agent-host", "environmentId": environment}, {"label": "office", "environmentId": "other"}]
        _write_fake_bin(self.dir / "t3", f"""test "$*" = 'environment list --json' && echo '{json.dumps(links)}'""")
        local = self.dir / ".local/bin/agent-host-sync"
        local.parent.mkdir(parents=True)
        local.write_text((REPO / "dot_local/bin/executable_agent-host-sync").read_text())
        local.chmod(0o755)
        hosts = self.dir / ".config/kgate/host"
        hosts.parent.mkdir()
        hosts.write_text("test-host")
        _write_fake_bin(self.dir / "ssh", """
            for command do :; done
            export HOME="$HOME/destination"
            export T3CODE_HOME="$HOME/.t3"
            unset PACE_CHECK_STATE_DIR XDG_STATE_HOME PACE_CHECK_T3_DB
            case "$command" in
                *there-choose-release*)
                    if [ "$DROP_CHOICE" = yes ]; then
                        eval "${command##* -- }" >/dev/null
                        printf 'started\\n{}\\n'
                        exit 0
                    fi ;;
            esac
            eval "exec ${command##* -- }"
        """)
        self.idle_store(remote / ".t3")
        return remote, hosts

    def idle_store(self, home):
        original = self.t3_home
        self.t3_home = home
        try:
            self._add_thread("idle", "codex", "gpt", "Idle")
            self._add_run("done", "idle", "codex", "gpt", "2026-12-28T01:00:00Z", "2026-12-28T01:01:00Z")
        finally:
            self.t3_home = original

    def test_unknown_stop_never_poisons_later_delivery(self):
        self.protected_chats()
        remote, _ = self.connect_host("test-destination")
        invalid = self.run_cli("stop", "codxe")
        self.assertEqual(invalid.returncode, 2, invalid.stderr)
        self.assertFalse((self.state_dir / "queue.json").exists())
        refused = json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])
        self.assertEqual((refused["action"], refused["outcome"]), ("stop", "unknown-plan"))
        self.run_cli("stop", "codex")
        q = json.loads((remote / ".local/state/pace-check/queue.json").read_text())
        self.assertEqual([row["plan"] for row in q["desktop_stops"]], ["codex"])

    def test_upgrade_sends_existing_holds(self):
        remote, _ = self.connect_host("test-destination")
        self.state_dir.mkdir(exist_ok=True)
        (self.state_dir / "queue.json").write_text(json.dumps(dict(held=[], stopped_plans=[
            dict(plan="codex", stopped_at="2026-12-28T01:00:00Z")])))
        self.run_cli("tick", "--json")
        q = json.loads((self.state_dir / "queue.json").read_text())
        self.assertGreater(q.get("confirmed_revision", 0), 0)
        host = json.loads((remote / ".local/state/pace-check/queue.json").read_text())
        self.assertEqual(host["desktop_stops"][0]["plan"], "codex")

    def test_mismatched_environment_refuses_before_writing_any_stop(self):
        self.protected_chats()
        remote, _ = self.connect_host("test-destination")
        (remote / ".t3/userdata/environment-id").write_text("other")
        refused = self.run_cli("stop", "codex")
        self.assertIn("hold-unconfirmed", refused.stderr)
        self.assertFalse((remote / ".local/state/pace-check/queue.json").exists())

    def test_unreachable_host_reports_partial_stop_and_retries_latest_release(self):
        self.protected_chats()
        remote, hosts = self.connect_host("test-destination")
        env = {"PATH": str(self.dir) + os.pathsep + os.environ["PATH"], "T3_ACP_MCP_NODE": ""}
        remote_env = {"PACE_CHECK_STATE_DIR": str(remote / ".local/state/pace-check"),
                      "T3CODE_THREAD_ID": "thread:subagent:test"}

        def child():
            return self.run_cli("hook", "codex", stdin='{"prompt":"work"}', extra_env=remote_env).stdout

        stopped = self.run_cli("stop", "codex", extra_env=env)
        self.assertNotIn("hold-unconfirmed", stopped.stderr)
        self.assertEqual(json.loads((self.state_dir / "queue.json").read_text())["confirmed_environment"], "test-destination")
        self.assertIn("desktop", child())
        hosts.rename(hosts.with_suffix(".offline"))
        released = self.run_cli("release-next", "codex", extra_env=env)
        self.assertNotEqual(released.returncode, 0)
        self.assertIn("agent-host", released.stderr)
        self.assertIn("desktop", child())
        self.assertIn("hold-unconfirmed", self.run_cli("stop", "claude", extra_env=env).stderr)
        hosts.with_suffix(".offline").rename(hosts)
        self.assertEqual(self.run_cli("tick", "--json", extra_env=env).returncode, 0)
        self.assertNotIn("desktop", child())
        self.assertIn("desktop", self.run_cli("hook", "claude", stdin='{"prompt":"work"}', extra_env=remote_env).stdout)

    def test_manual_hold_and_ranked_loser_can_be_released_after_plan(self):
        self.protected_chats()
        self.connect_host("test-destination")
        self.run_cli("hold", "manual")
        self.run_cli("stop", "codex")
        for name, rank in (("manual", 1), ("first", 2), ("second", 3)):
            self.run_cli("mark", name, "--rank", str(rank))
            self.assertIn("held", self.run_cli("hook", "codex", stdin='{"prompt":"order"}',
                                              extra_env={"T3CODE_THREAD_ID": name}).stdout)
        def paused():
            return {p["thread"]: p["reasons"] for p in json.loads(self.run_cli("list", "--json").stdout)["paused"]}
        self.assertEqual(paused(), {"manual": ["by hand", "plan stopped"], "first": ["plan stopped"], "second": ["plan stopped"]})
        self.assertEqual(self.run_cli("release-next", "codex").returncode, 0)
        self.assertEqual(self.run_cli("release", "manual").returncode, 0)
        for line in self.sends_log.read_text().splitlines():
            sent = json.loads(line)
            accepted = self.run_cli("hook", "codex", stdin=json.dumps({"prompt": sent["body"]}),
                                    extra_env={"T3CODE_THREAD_ID": sent["thread"]})
            self.assertEqual(accepted.stdout, "")
        self.assertEqual(paused(), {"second": ["plan stopped"]}, "the stop is gone, but this chat still needs its own release")
        (self.dir / ".config/agent-harness/agent-host-follow").write_text("off")
        self.assertEqual(self.run_cli("release-next", "codex").returncode, 0)
        self.assertEqual([json.loads(x)["thread"] for x in self.sends_log.read_text().splitlines()],
                         ["first", "manual", "second"])

    def test_remote_failed_send_retries_original_winner(self):
        self.protected_chats()
        remote, _ = self.connect_host("test-destination")
        self.run_cli("stop", "codex")
        for tid, state in (("away", remote / ".local/state/pace-check"), ("here", self.state_dir)):
            env = {"PACE_CHECK_STATE_DIR": str(state), "T3CODE_THREAD_ID": tid}
            self.run_cli("mark", tid, "--rank", "1" if tid == "away" else "2", extra_env=env)
            self.assertIn("held", self.run_cli("hook", "codex", stdin='{"prompt":"order"}', extra_env=env).stdout)
        self.fail_flag.touch()
        self.assertNotEqual(self.run_cli("release-next", "codex").returncode, 0)
        self.assertFalse(self.sends_log.exists())
        self.fail_flag.unlink()
        self.run_cli("tick", "--json")
        self.run_cli("tick", "--json")
        self.assertEqual([json.loads(x)["thread"] for x in self.sends_log.read_text().splitlines()], ["away"])
        self.assertEqual(self.run_cli("release-next", "claude").returncode, 0)

    def test_remote_queued_turn_must_drain_before_release(self):
        self.protected_chats()
        remote, _ = self.connect_host("test-destination")
        self.run_cli("stop", "codex")
        self.run_cli("hook", "codex", stdin='{"prompt":"order"}', extra_env={"T3CODE_THREAD_ID": "here"})
        home = remote / ".t3"
        runs = "orchestration_v2_projection_runs"
        t3_store.update(home, runs, "run_id", "done", status="queued", completed_at=None)
        self.assertNotEqual(self.run_cli("release-next", "codex").returncode, 0)
        self.assertFalse(self.sends_log.exists())
        queue = json.loads((remote / ".local/state/pace-check/queue.json").read_text())
        self.assertEqual(queue["desktop_stops"][0]["plan"], "codex")
        self.assertIn("hold-unconfirmed", self.run_cli("stop", "claude").stderr)
        queue = json.loads((remote / ".local/state/pace-check/queue.json").read_text())
        self.assertEqual({sp["plan"] for sp in queue["desktop_stops"]}, {"codex", "claudeAgent"})
        t3_store.update(home, runs, "run_id", "done", status="completed", completed_at="2026-12-28T06:01:00Z")
        self.run_cli("tick", "--json")
        self.assertEqual([json.loads(x)["thread"] for x in self.sends_log.read_text().splitlines()], ["here"])

    def cross_plan_family(self):
        self._add_thread("parent", "antigravity", "gemini-4-neon", "Parent")
        for tid in ("saved", "replacement"):
            self._add_thread(tid, "codex", "gpt", tid)
            t3_store.update(self.t3_home, "orchestration_v2_projection_threads", "thread_id", tid,
                            payload_json=json.dumps(dict(providerInstanceId="codex", lineage=dict(
                                parentThreadId="parent", relationshipToParent="subagent"))))

    def test_receiver_keeps_cross_plan_waiters_until_choice(self):
        self.protected_chats()
        self.cross_plan_family()
        self.off_file.touch()
        def send(tid):
            return self.run_cli("hook", "codex", stdin='{"prompt":"work"}', extra_env={"T3CODE_THREAD_ID": tid}).stdout
        self.assertEqual(self.run_cli("receive-holds", json.dumps(dict(revision=1, plans=["antigravity"]))).returncode, 0)
        self.assertIn("held", send("saved"))
        snapshot = json.dumps(dict(revision=2, choice_revision=2, plans=[]))
        self.assertEqual(self.run_cli("receive-holds", snapshot).returncode, 0)
        self.assertEqual(self.run_cli("receive-holds", snapshot).returncode, 0)
        self.assertIn("held", send("replacement"))
        self.run_cli("tick", "--json")
        self.assertFalse(self.sends_log.exists())
        choice = self.run_cli("choose-release", json.dumps(dict(plan="antigravity", revision=2, rank=1)))
        self.assertEqual(choice.returncode, 0, choice.stderr)
        self.run_cli("tick", "--json")
        self.assertFalse(self.sends_log.exists())
        self.assertNotEqual(self.run_cli("release-next", "codex").returncode, 0)
        next_request = json.dumps(dict(revision=3, choice_revision=3, plans=[]))
        self.assertEqual(self.run_cli("receive-holds", next_request).returncode, 0)
        choice = self.run_cli("choose-release", json.dumps(dict(plan="codex", revision=3, rank=2**64 - 1)))
        self.assertEqual(choice.returncode, 0, choice.stderr)
        self.assertEqual([json.loads(x)["thread"] for x in self.sends_log.read_text().splitlines()], ["saved"])

    def test_pending_release_retains_cross_plan_helpers_until_selection(self):
        self.protected_chats()
        remote, hosts = self.connect_host("test-destination")
        self.cross_plan_family()
        self.off_file.touch()
        self.run_cli("stop", "gemini")
        def send(tid, harness):
            return self.run_cli("hook", harness, stdin='{"prompt":"work"}', extra_env={"T3CODE_THREAD_ID": tid}).stdout
        self.assertIn("held", send("parent", "antigravity"))
        self.assertIn("held", send("saved", "codex"))
        hosts.rename(hosts.with_suffix(".offline"))
        self.assertNotEqual(self.run_cli("release-next", "gemini").returncode, 0)
        with self.subTest("captured"):
            self.assertIn("saved", json.loads(self.run_cli("list", "--json").stdout)["stopped_threads"])
        with self.subTest("new descendant"):
            self.assertIn("held", send("replacement", "codex"))
        self.run_cli("tick", "--json")
        with self.subTest("while disconnected"):
            self.assertFalse(self.sends_log.exists())
        hosts.with_suffix(".offline").rename(hosts)
        self.run_cli("tick", "--json")
        self.run_cli("tick", "--json")
        self.assertEqual([json.loads(line)["thread"] for line in self.sends_log.read_text().splitlines()], ["parent"])

    def test_unconfirmed_release_and_new_stop_both_visible_without_duplicate_advice(self):
        self.protected_chats()
        _, hosts = self.connect_host("test-destination")
        self.run_cli("stop", "codex")
        def message():
            return self.run_cli("hook", "codex", stdin='{"prompt":"order"}', extra_env={"T3CODE_THREAD_ID":"waiting"}).stdout
        self.assertIn("held", message())
        hosts.rename(hosts.with_suffix(".offline"))
        self.assertNotEqual(self.run_cli("release-next", "codex").returncode, 0)
        with self.subTest("pending"):
            self.assertNotIn("release-next", message())
        self.run_cli("stop", "claude")
        for status in [self.run_cli("list").stdout, json.loads(self.run_cli("list", "--json").stdout)["agent_host"]]:
            with self.subTest(status=status):
                self.assertIn("holds unconfirmed", status)
                self.assertIn("release unconfirmed", status)
        self.run_cli("stop", "codex")
        self.assertEqual(message().count("release-next codex"), 1)

    def test_same_plan_stopped_on_both_computers_needs_both_releases(self):
        self.protected_chats()
        remote, _ = self.connect_host("test-destination")
        state = remote / ".local/state/pace-check"
        host = {"HOME": str(remote), "PACE_CHECK_STATE_DIR": str(state), "T3CODE_HOME": str(remote / ".t3"),
                "PACE_CHECK_T3_DB": str(remote / ".t3/userdata/statev2.sqlite")}
        here, self.t3_home = self.t3_home, remote / ".t3"
        for tid in ("main-thread-1", "coord-thread-1"):
            self._add_thread(tid, "codex", "gpt", tid)
        self.t3_home = here
        first = "release-next codex on this computer, then pace-check release-next codex on the desktop"

        def order():
            return self.run_cli("hook", "codex", stdin='{"prompt":"order"}',
                                extra_env={**host, "T3CODE_THREAD_ID": "away"}).stdout

        for desktop_first in (False, True):
            with self.subTest(desktop_first=desktop_first):
                self.run_cli("stop", "codex", extra_env=host)
                self.assertTrue(json.loads((state / "queue.json").read_text())["stopped_plans"])
                self.run_cli("stop", "codex")
                self.assertIn(first, order())
                if desktop_first:
                    self.assertEqual(self.run_cli("release-next", "codex").returncode, 0)
                    self.assertFalse(self.sends_log.exists())
                    self.assertIn(first, order())
                own = self.run_cli("release-next", "codex", extra_env=host)
                self.assertEqual(own.returncode, 0, own.stderr)
                self.assertIn("release-next codex on the desktop", own.stdout)
                self.assertFalse(self.sends_log.exists())
                self.assertNotIn("this computer", order())
                self.assertNotEqual(self.run_cli("release-next", "codex", extra_env=host).returncode, 0)
                last = self.run_cli("release-next", "codex")
                self.assertEqual(last.returncode, 0, last.stderr)
                sent, = [json.loads(line) for line in self.sends_log.read_text().splitlines()]
                self.assertEqual(sent["thread"], "away")
                accepted = self.run_cli("hook", "codex", stdin=json.dumps({"prompt": sent["body"]}),
                                        extra_env={**host, "T3CODE_THREAD_ID": "away"})
                self.assertEqual(accepted.stdout, "")
                self.sends_log.unlink()

    def test_desktop_choice_before_the_host_release_resumes_only_one_chat(self):
        self.protected_chats()
        remote, _ = self.connect_host("test-destination")
        state = remote / ".local/state/pace-check"
        host = {"HOME": str(remote), "PACE_CHECK_STATE_DIR": str(state), "T3CODE_HOME": str(remote / ".t3"),
                "PACE_CHECK_T3_DB": str(remote / ".t3/userdata/statev2.sqlite")}
        here, self.t3_home = self.t3_home, remote / ".t3"
        for tid in ("main-thread-1", "coord-thread-1"):
            self._add_thread(tid, "codex", "gpt", tid)
        self.t3_home = here
        (remote / ".config/agent-harness").mkdir(parents=True, exist_ok=True)
        self.off_file.touch()

        def order(tid, env):
            return self.run_cli("hook", "codex", stdin='{"prompt":"order"}', extra_env={**env, "T3CODE_THREAD_ID": tid}).stdout

        self.run_cli("stop", "codex", extra_env=host)
        self.run_cli("stop", "codex")
        for tid, env, rank in (("here", {}, 2), ("away", host, 3), ("late", host, 1)):
            self.run_cli("mark", tid, "--rank", str(rank), extra_env=env)
        self.assertIn("held", order("here", {}))
        self.assertIn("held", order("away", host))
        self.assertEqual(self.run_cli("release-next", "codex").returncode, 0)
        self.assertIn("held", order("late", host))
        cleared = self.run_cli("release-next", "codex", extra_env=host)
        self.assertEqual(cleared.returncode, 0, cleared.stderr)
        self.assertIn("No chat was sent. To resume one waiting chat", cleared.stdout)
        self.run_cli("tick", "--json", extra_env=host)
        self.assertEqual([json.loads(line)["thread"] for line in self.sends_log.read_text().splitlines()], ["here"])

    def test_disconnected_release_retries_one_choice_on_tick(self):
        self.protected_chats()
        remote, hosts = self.connect_host("test-destination")
        self.run_cli("stop", "codex")
        self.off_file.touch()
        for name, state, rank in [("first", remote / ".local/state/pace-check", 1), ("second", self.state_dir, 2)]:
            env = {"PACE_CHECK_STATE_DIR": str(state), "T3CODE_THREAD_ID": name}
            self.run_cli("mark", name, "--rank", str(rank), extra_env=env)
            self.assertIn("held", self.run_cli("hook", "codex", stdin='{"prompt":"pending"}', extra_env=env).stdout)
        hosts.rename(hosts.with_suffix(".offline"))
        self.assertNotEqual(self.run_cli("release-next", "codex").returncode, 0)
        attempts = [json.loads(line) for line in (self.state_dir / "log.jsonl").read_text().splitlines()]
        request = next(r for r in attempts if r["action"] == "release-next")
        self.assertEqual((request["plan"], request["thread"], request["detail"]), ("codex", "second", "revision=2"))
        self.assertIn("hold-unconfirmed", self.run_cli("stop", "claude").stderr)
        self.run_cli("tick", "--json")
        self.assertFalse(self.sends_log.exists())
        hosts.with_suffix(".offline").rename(hosts)
        self.run_cli("tick", "--json")
        self.run_cli("tick", "--json")
        sent, = self.sends_log.read_text().splitlines()
        self.assertEqual(json.loads(sent)["thread"], "first")

    def test_release_next_selects_one_across_hosts_and_replay_cannot_send_again(self):
        self.protected_chats()
        remote, _ = self.connect_host("test-destination")
        remote_state = remote / ".local/state/pace-check"
        remote_env = {"HOME": str(remote), "PACE_CHECK_STATE_DIR": str(remote_state),
                      "T3CODE_HOME": str(remote / ".t3"), "PACE_CHECK_T3_DB": str(remote / ".t3/userdata/statev2.sqlite")}
        for plan, harness, local_rank, remote_rank, winner in [
            ("codex", "codex", 5, 1, "away"),
            ("claudeAgent", "claude", 1, 5, "here"),
            ("antigravity/Claude and GPT", "antigravity", 1, 1, "here"),
            ("antigravity", "antigravity", 3, 2, "away"),
        ]:
            self.run_cli("stop", plan)
            for where, env, rank in [("here", {}, local_rank), ("away", remote_env, remote_rank)]:
                tid = f"{where}-{plan}"
                if plan == "antigravity/Claude and GPT":
                    original_home = self.t3_home
                    self.t3_home = Path(env.get("T3CODE_HOME", original_home))
                    self._add_thread(tid, "antigravity", "claude-opus-4", tid)
                    self.t3_home = original_home
                self.assertEqual(self.run_cli("mark", tid, "--rank", str(rank), extra_env=env).returncode, 0)
                held = self.run_cli("hook", harness, stdin='{"prompt":"save this"}',
                                    extra_env={**env, "T3CODE_THREAD_ID": tid})
                self.assertIn("held", held.stdout)
            lose_reply = plan == "antigravity"
            result = self.run_cli("release-next", plan, extra_env={"DROP_CHOICE": "yes" if lose_reply else "no"})
            self.assertEqual(result.returncode, 1 if lose_reply else 0, result.stderr)
            if lose_reply:
                self.assertIn("release unconfirmed", result.stderr)
            sent, = self.sends_log.read_text().splitlines()
            self.assertEqual(json.loads(sent)["thread"], f"{winner}-{plan}")
            self.sends_log.unlink()
            if lose_reply:
                status = json.loads(self.run_cli("list", "--json").stdout)
                self.assertEqual(status["agent_host"], "release unconfirmed")
                self.assertIn("agent-host: release unconfirmed", self.run_cli("list").stdout)
                host_log = [json.loads(line) for line in (remote_state / "log.jsonl").read_text().splitlines()]
                chosen = [r for r in host_log if r["action"] == "choose-release"][-1]
                self.assertEqual(chosen["thread"], f"{winner}-{plan}")
                self.assertEqual(chosen["detail"], f"revision={status['revision']}")
                transport = self.dir / ".local/state/agent-ops/agent-host-sync.jsonl"
                failure = json.loads(transport.read_text().splitlines()[-1])
                self.assertEqual((failure["action"], failure["outcome"], failure["revision"]),
                                 ("choose-release", "unconfirmed", status["revision"]))
                self.off_file.touch()
                self.run_cli("tick", "--json")
                self.run_cli("tick", "--json", extra_env=remote_env)
                self.assertFalse(self.sends_log.exists(), "automatic tick released a second chat")
            q = json.loads((remote_state / "queue.json").read_text())
            replay = self.run_cli("choose-release", json.dumps(dict(plan=plan, revision=q["desktop_revision"],
                                  rank=local_rank)), extra_env=remote_env)
            self.assertEqual(replay.returncode, 0, replay.stderr)
            self.assertFalse(self.sends_log.exists())

    def test_installed_helper_commands_respect_hard_stops_while_pacing_is_off(self):
        binary = self.dir / ".local/share/blood/bin/pace-check"
        binary.parent.mkdir(parents=True)
        binary.symlink_to(self._binary)
        switch = self.dir / ".config/agent-harness/pace-check.off"
        switch.parent.mkdir(parents=True)
        switch.touch()
        env = dict(os.environ, HOME=str(self.dir), T3CODE_HOME=str(self.t3_home), PACE_CHECK_STATE_DIR=str(self.state_dir),
                   T3CODE_THREAD_ID="thread:subagent:example")
        self.idle_store(self.t3_home)
        stopped = self.run_cli("receive-holds", json.dumps(dict(revision=1, plans=["codex", "claudeAgent", "antigravity"])))
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        config = self.dir / "chezmoi.yaml"
        config.write_text('{"data":{"profile":"personal","hub":{"enabled":false}}}')
        commands = [(REPO / ".chezmoitemplates/codex_pace_check_command").read_text()]
        for template in ["dot_claude/modify_settings.json.tmpl", "dot_gemini/config/modify_hooks.json.tmpl"]:
            text = (REPO / template).read_text()
            script = subprocess.run(["chezmoi", "--source", str(source_slice.source_for(text)), "--config", str(config),
                                     "execute-template"],
                                    input=text, env=env, capture_output=True, text=True, check=True).stdout
            settings = json.loads(subprocess.run(["sh", "-c", script], input="{}", env=env,
                                                 capture_output=True, text=True, check=True).stdout)
            if "pace-check" in settings:
                commands.append(settings["pace-check"]["PreInvocation"][0]["command"])
            else:
                commands.extend(h["command"] for group in settings["hooks"]["UserPromptSubmit"]
                                for h in group["hooks"] if "pace-check" in h["command"])
        self.assertEqual(len(commands), 3)
        for command in commands:
            with self.subTest(command=command):
                result = subprocess.run(["sh", "-c", command], input='{"prompt":"inspect checkout"}',
                                        env=env, capture_output=True, text=True, check=True)
                self.assertIn("desktop", result.stdout)

    @unittest.skipIf(Path("/run/systemd/system").exists(), "requires a host without a system manager")
    def test_container_receiver_without_managed_scopes(self):
        self.idle_store(self.t3_home)
        tools = self.dir / "empty"
        tools.mkdir()
        result = self.run_cli("receive-holds", json.dumps(dict(revision=1, plans=["codex"])),
                              extra_env={"PATH": str(tools)})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_desktop_stop_blocks_remote_helpers_until_confirmed_release(self):
        def receive(revision, plans):
            return self.run_cli("receive-holds", json.dumps(dict(revision=revision, plans=plans)))

        def helper():
            return self.run_cli("hook", "codex", stdin='{"prompt":"check the diff"}',
                                extra_env={"T3CODE_THREAD_ID": "thread:subagent:child"})

        self.off_file.touch()
        self.idle_store(self.t3_home)
        first = receive(2, ["codex"])
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(json.loads(first.stdout), dict(revision=2, plans=["codex"]))
        self.assertEqual(receive(2, ["codex"]).returncode, 0)
        self.assertNotEqual(receive(1, []).returncode, 0)
        self.assertNotEqual(receive(2, []).returncode, 0)
        self.assertIn("desktop", helper().stdout)
        self.assertNotEqual(self.run_cli("release-next", "codex").returncode, 0)
        self.assertIn("desktop", helper().stdout)
        self.protected_chats()
        self.run_cli("stop", "claude", extra_env={"T3_ACP_MCP_NODE": ""})
        self.assertEqual(receive(3, []).returncode, 0)
        self.assertNotEqual(receive(2, ["codex"]).returncode, 0)
        self.assertNotIn("desktop", helper().stdout)
        self.assertEqual([r["plan"] for r in json.loads(self.run_cli("list", "--json").stdout)["stopped_plans"]], ["claudeAgent"])

    def test_plain_shell_gemini_holds_before_interrupt_and_preserves_queued_work(self):
        self.exercise_interrupt(False)

    def test_desktop_interrupts_nested_helper_and_checks_for_survivors(self):
        self.exercise_interrupt(True)

    def test_local_stop_interrupts_nested_helper(self):
        self.exercise_interrupt(False, nested=True)

    def exercise_interrupt(self, remote, nested=False):
        self.protected_chats()
        for tid in ("busy", "waiting", "caller", "thread:delegated-task:helper"):
            self._add_thread(tid, "antigravity", "gemini-4-neon", tid)
            self._add_run("run-" + tid, tid, "antigravity", "gemini-4-neon", "2026-12-28T05:55:00Z", None)
        t3_store.update(self.t3_home, "orchestration_v2_projection_runs", "run_id", "run-waiting", status="queued")
        if remote or nested:
            self._add_thread("middle", "codex", "gpt", "middle")
            for child, parent in (("middle", "busy"), ("thread:delegated-task:helper", "middle"), ("caller", None)):
                t3_store.update(self.t3_home, "orchestration_v2_projection_threads", "thread_id", child,
                                payload_json=json.dumps(dict(providerInstanceId="codex", lineage=dict(
                                    parentThreadId=parent, relationshipToParent="subagent" if parent else None))))
                if child != "middle":
                    t3_store.update(self.t3_home, "orchestration_v2_projection_runs", "run_id", "run-" + child,
                                    provider_instance_id="codex")
        import base64
        import hashlib
        import http.server
        import threading

        calls = []
        home = self.t3_home
        queue_file = self.state_dir / "queue.json"

        class LocalServer(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                assert self.path == "/api/auth/websocket-ticket"
                assert self.headers["Authorization"] == "Bearer test-only"
                assert self.headers["x-t3-orchestration-protocol"] == "2"
                body = b'{"ticket":"local"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                assert self.path == "/ws?orchestrationProtocol=2&wsTicket=local"
                key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
                self.send_response(101)
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1(key.encode()).digest()).decode())
                self.end_headers()
                self.close_connection = True
                for _ in range(2):
                    head = self.rfile.read(2)
                    length = head[1] & 127
                    if length == 126:
                        length = int.from_bytes(self.rfile.read(2), "big")
                    mask = self.rfile.read(4)
                    request = json.loads(bytes(v ^ mask[i % 4] for i, v in enumerate(self.rfile.read(length))))
                    assert request["tag"] == "orchestration.dispatchCommand"
                    assert set(json.loads(queue_file.read_text())["desktop_stops" if remote else "stopped_plans"][0]["threads"]) == {
                        "busy", "waiting", "thread:delegated-task:helper",
                    }
                    cmd = request["payload"]
                    calls.append(cmd)
                    if len(calls) > 2:
                        t3_store.update(home, "orchestration_v2_projection_runs", "run_id", "run-" + cmd["threadId"],
                                        status="interrupted", completed_at="2026-12-28T06:00:01Z")
                        t3_store.update(home, "orchestration_v2_projection_runs", "run_id", "run-waiting",
                                        status="completed", completed_at="2026-12-28T06:00:01Z")
                    reply = json.dumps({"_tag": "Exit", "requestId": request["id"], "exit": {"_tag": "Success"}}).encode()
                    self.wfile.write(bytes([129, len(reply)]) + reply)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), LocalServer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        (home / "userdata/server-runtime.json").write_text(json.dumps({"port": server.server_port}))
        cli = _write_fake_bin(self.dir / "session", 'test "$1" = auth && echo test-only')
        _write_fake_bin(self.dir / "sleep", "exit 1")
        env = {"T3CODE_THREAD_ID": "caller", "PACE_CHECK_T3_BIN": str(cli), "PACE_CHECK_NODE_BIN": "node"}
        if remote:
            command = ("receive-holds", json.dumps(dict(revision=1, plans=["antigravity"])))
            pending = self.run_cli(*command, extra_env=env)
            self.assertNotEqual(pending.returncode, 0)
            self.assertIn("interrupt pending:busy", pending.stderr)
            self.assertFalse(pending.stdout)
            done = self.run_cli(*command, extra_env=env)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout), json.loads(command[1]))
            self.assertEqual([c["threadId"] for c in calls], ["busy", "thread:delegated-task:helper"] * 2)
            hook = self.run_cli("hook", "codex", stdin='{"prompt":"replacement"}', extra_env={"T3CODE_THREAD_ID":"middle"})
            self.assertIn("desktop", hook.stdout)
            return
        pending = self.run_cli("stop", "gemini", extra_env={**env, "PATH": f"{self.dir}:{os.environ['PATH']}"})
        self.assertEqual(pending.returncode, 1, pending.stderr)
        self.assertIn("interrupt pending:busy", pending.stderr)
        self.assertIn("interrupt pending:waiting", pending.stderr)
        self.assertIn("threads=0", pending.stderr)
        self.assertEqual(json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])["outcome"], "chats-not-stopped")
        # Release-next must refuse while a queued T3 run on the plan has not finished draining to the hold file.
        refused_rel = self.run_cli("release-next", "gemini", extra_env=env)
        self.assertEqual(refused_rel.returncode, 1, refused_rel.stdout)
        self.assertIn("waiting", refused_rel.stderr)
        self.assertEqual(json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])["outcome"], "pending-queued")
        from time import monotonic
        before = monotonic()
        stop = self.run_cli("stop", "gemini", extra_env=env)
        print(f"Gemini stop returned in {monotonic() - before:.3f}s")
        self.assertIn("Programs outside T3 were not stopped", stop.stdout)
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertEqual(len(calls), 4)
        by_thread = {cmd["threadId"]: cmd for cmd in calls[-2:]}
        self.assertEqual((by_thread["busy"]["type"], by_thread["busy"]["runId"], by_thread["busy"]["holdQueue"]),
                         ("run.interrupt", "run-busy", False))
        self.assertEqual((by_thread["thread:delegated-task:helper"]["type"],
                          by_thread["thread:delegated-task:helper"]["runId"],
                          by_thread["thread:delegated-task:helper"]["holdQueue"]),
                         ("run.interrupt", "run-thread:delegated-task:helper", False))
        if nested:
            hook = self.run_cli("hook", "codex", stdin='{"prompt":"replacement"}', extra_env={"T3CODE_THREAD_ID":"middle"})
            self.assertIn("held", hook.stdout)
        self.assertIn("threads=2 queues=1", stop.stdout + stop.stderr)
        self.assertIn("Other computers were not touched", stop.stdout + stop.stderr)
        for tid in ("busy", "waiting"):
            self.run_cli("mark", tid, "--rank", "1", now=f"2026-12-28T06:00:0{1 if tid == 'busy' else 2}Z")
            hook = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "queued for " + tid}),
                                extra_env={"T3CODE_THREAD_ID": tid})
            self.assertEqual(json.loads(hook.stdout)["terminationBehavior"], "terminate")
        self.assertIn("busy", self.run_cli("release-next", "gemini").stdout)
        queue = json.loads((self.state_dir / "queue.json").read_text())
        self.assertEqual(queue["stopped_plans"], [])
        sent, = self.sends_log.read_text().splitlines()
        self.assertEqual(json.loads(sent)["body"].count("queued for busy"), 1)

        self.assertEqual(json.loads(self.run_cli("list", "--json").stdout)["stopped_threads"], [])
        self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0, "lastUserInput": json.loads(sent)["body"]}),
                     extra_env={"T3CODE_THREAD_ID": "busy"})
        self.assertEqual(self.run_cli("off").returncode, 0)
        self.assertIn("queued for waiting", self.sends_log.read_text().splitlines()[-1])

    def test_release_next_exempts_file_configured_protected_chats_and_blocks_title_spoof(self):
        self.protected_chats()
        # Both Main and Coordinator have queued runs on codex; release-next with BOTH env overrides cleared must use
        # decision.ts and coordinator-thread-id files and still release the held chat.
        t3_store.update(self.t3_home, "orchestration_v2_projection_runs", "run_id", "main-run", status="queued")
        self._add_run("coord-q", "coord-thread-1", "codex", "gpt", "2026-12-28T05:56:00Z", None)
        t3_store.update(self.t3_home, "orchestration_v2_projection_runs", "run_id", "coord-q", status="queued")
        wf_dir = self.dir / ".t3/workflows"
        wf_dir.mkdir(parents=True, exist_ok=True)
        (wf_dir / "decision.ts").write_text('const MAIN_THREAD_ID = "main-thread-1"\n', encoding="utf-8")
        coord_file = self.dir / "coordinator-thread-id"
        coord_file.write_text("coord-thread-1\n", encoding="utf-8")
        # Old chat titled "Coordinator" (different thread ID) must NOT bypass a plan stop or manual hold.
        self._add_thread("old-coord", "codex", "gpt", "Coordinator", seat="Lead")
        self.assertEqual(self.run_cli("mark", "old-coord", "--rank", "1").returncode, 0)
        bridge = _write_fake_bin(self.dir / "bridge", """echo '{"structuredContent":{"threads":[]}}'""")
        self.assertEqual(self.run_cli("stop", "codex", extra_env={"T3_ACP_MCP_NODE": str(bridge), "T3_ACP_MCP_ENTRYPOINT": ""}).returncode, 0)
        old_hook = self.run_cli("hook", "codex", stdin='{"prompt":"old coord work"}', extra_env={"T3CODE_THREAD_ID": "old-coord"})
        self.assertEqual(json.loads(old_hook.stdout)["decision"], "block")
        # Clear BOTH PACE_CHECK_MAIN_THREAD_ID and AGENT_COORDINATOR_THREAD_ID so both come from files.
        rel = self.run_cli("release-next", "codex", extra_env={
            "PACE_CHECK_MAIN_THREAD_ID": "", "AGENT_COORDINATOR_THREAD_ID": "",
            "CHEZMOI_SOURCE_DIR": str(self.dir / "missing-chezmoi"), "PACE_CHECK_COORD_FILE": str(coord_file),
        })
        self.assertEqual(rel.returncode, 0, rel.stderr)
        self.assertIn("old-coord", rel.stdout)

        # Moved held chat: hold A on gemini (rank 1) and B on codex (rank 2), move A to codex, then release-next gemini & off.
        self.state_dir = self.dir / "state-moved-off"
        self.sends_log.unlink(missing_ok=True)
        self._add_thread("moved-a", "antigravity", "gemini-4-neon", "Moved A")
        self._add_thread("stay-b", "codex", "gpt-6.3-astra", "Stay B")
        self.run_cli("mark", "moved-a", "--rank", "1")
        self.run_cli("mark", "stay-b", "--rank", "2")
        self.state_dir.mkdir(exist_ok=True)
        (self.state_dir / "queue.json").write_text(json.dumps({
            "held": [
                {"thread": "moved-a", "plan": "antigravity", "harness": "antigravity", "held_since": "2026-12-28T05:50:00Z",
                 "held_since_ms": 1798437000000, "pending_nonce": "", "pending_max_seq": 0, "pending_sent_ms": 0,
                 "messages": [{"seq": 1, "ts": "2026-12-28T05:50:00Z", "sender": "agent", "prompt": "from a", "source_id": ""}]},
                {"thread": "stay-b", "plan": "codex", "harness": "codex", "held_since": "2026-12-28T05:51:00Z",
                 "held_since_ms": 1798437060000, "pending_nonce": "", "pending_max_seq": 0, "pending_sent_ms": 0,
                 "messages": [{"seq": 2, "ts": "2026-12-28T05:51:00Z", "sender": "agent", "prompt": "from b", "source_id": ""}]},
            ],
            "stopped_plans": [{"plan": "antigravity", "stopped_at": "2026-12-28T05:55:00Z", "reason": "test", "threads": []}],
            "held_threads": [], "next_seq": 3,
        }), encoding="utf-8")
        # Move moved-a from antigravity to codex in T3 DB while held.
        t3_store.update(self.t3_home, "orchestration_v2_projection_threads", "thread_id", "moved-a",
                        payload_json=json.dumps({"title": "Moved A", "createdBy": "agent", "providerInstanceId": "codex",
                                                 "modelSelection": {"instanceId": "codex", "model": "gpt-6.3-astra"},
                                                 "lineage": {"parentThreadId": None}, "settledAt": None}))
        # Releasing gemini must NOT release moved-a (it is now on codex).
        rel_gem = self.run_cli("release-next", "gemini")
        self.assertEqual(rel_gem.returncode, 0, rel_gem.stderr)
        self.assertIn("no eligible chat", rel_gem.stdout)
        self.assertFalse(self.sends_log.exists())
        # Turning pacing off must release ONLY moved-a (1 chat on codex, not both moved-a and stay-b).
        off = self.run_cli("off")
        self.assertEqual(off.returncode, 0, off.stderr)
        sent_threads = [json.loads(line)["thread"] for line in self.sends_log.read_text().splitlines()]
        self.assertEqual(sent_threads, ["moved-a"])

        # Mid-send move during `off`: C (codex) and D (gemini) are both selected, then D moves to codex during C's send.
        # release_one_chat must refuse D because it moved off its selected plan, never sending two chats to codex.
        self.state_dir = self.dir / "state-mid-move"
        self.sends_log.unlink(missing_ok=True)
        self.off_file.unlink(missing_ok=True)
        self._add_thread("mid-c", "codex", "gpt-6.3-astra", "Mid C")
        self._add_thread("mid-d", "antigravity", "gemini-4-neon", "Mid D")
        self.run_cli("mark", "mid-c", "--rank", "1")
        self.run_cli("mark", "mid-d", "--rank", "2")
        self.state_dir.mkdir(exist_ok=True)
        (self.state_dir / "queue.json").write_text(json.dumps({
            "held": [
                {"thread": "mid-c", "plan": "codex", "harness": "codex", "held_since": "2026-12-28T05:50:00Z",
                 "held_since_ms": 1798437000000, "pending_nonce": "", "pending_max_seq": 0, "pending_sent_ms": 0,
                 "messages": [{"seq": 1, "ts": "2026-12-28T05:50:00Z", "sender": "agent", "prompt": "from c", "source_id": ""}]},
                {"thread": "mid-d", "plan": "antigravity", "harness": "antigravity", "held_since": "2026-12-28T05:51:00Z",
                 "held_since_ms": 1798437060000, "pending_nonce": "", "pending_max_seq": 0, "pending_sent_ms": 0,
                 "messages": [{"seq": 2, "ts": "2026-12-28T05:51:00Z", "sender": "agent", "prompt": "from d", "source_id": ""}]},
            ],
            "stopped_plans": [], "held_threads": [], "next_seq": 3,
        }), encoding="utf-8")
        mover = self.dir / "mover_t3.py"
        mover.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {json.dumps(str(REPO / 'tests/support'))})\n"
            "import t3_store\n"
            f"log_path = {json.dumps(str(self.sends_log))}\n"
            f"t3_home = Path({json.dumps(str(self.t3_home))})\n"
            "tid = sys.argv[3]\n"
            "body = sys.stdin.read()\n"
            "open(log_path, 'a').write(json.dumps({'thread': tid, 'body': body}) + '\\n')\n"
            "if tid == 'mid-c':\n"
            "    t3_store.update(t3_home, 'orchestration_v2_projection_threads', 'thread_id', 'mid-d', "
            "payload_json=json.dumps({'title':'Mid D','createdBy':'agent','providerInstanceId':'codex','modelSelection':{'instanceId':'codex','model':'gpt-6.3-astra'},'lineage':{'parentThreadId':None},'settledAt':None}))\n",
            encoding="utf-8",
        )
        mover_bin = _write_fake_bin(self.dir / "mover-t3", f'exec "{sys.executable}" "{mover}" "$@"')
        off_mid = self.run_cli("off", extra_env={"PACE_CHECK_T3_BIN": str(mover_bin)})
        self.assertEqual(off_mid.returncode, 1, off_mid.stdout)
        self.assertIn("chat moved from antigravity to codex", off_mid.stderr)
        self.assertEqual([json.loads(line)["thread"] for line in self.sends_log.read_text().splitlines()], ["mid-c"])
        self.assertIn("chat moved from antigravity to codex", (self.state_dir / "log.jsonl").read_text())

        # Post-send move before hook acceptance: E is released for antigravity, then moved to codex before hook runs.
        # The hook on codex must refuse the release, clear pending_nonce/pending_plan, update held.plan, and keep orders.
        self.state_dir = self.dir / "state-post-send-move"
        self.sends_log.unlink(missing_ok=True)
        self.off_file.unlink(missing_ok=True)
        self._add_thread("post-e", "antigravity", "gemini-4-neon", "Post E")
        self.run_cli("mark", "post-e", "--rank", "1")
        self.state_dir.mkdir(exist_ok=True)
        (self.state_dir / "queue.json").write_text(json.dumps({
            "held": [
                {"thread": "post-e", "plan": "antigravity", "harness": "antigravity", "held_since": "2026-12-28T05:50:00Z",
                 "held_since_ms": 1798437000000, "pending_nonce": "", "pending_max_seq": 0, "pending_sent_ms": 0,
                 "messages": [{"seq": 1, "ts": "2026-12-28T05:50:00Z", "sender": "agent", "prompt": "from e", "source_id": ""}]},
            ],
            "stopped_plans": [], "held_threads": [], "next_seq": 2,
        }), encoding="utf-8")
        self.assertEqual(self.run_cli("off").returncode, 0)
        sent_e = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
        q_before_hook = json.loads((self.state_dir / "queue.json").read_text())
        self.assertEqual(q_before_hook["held"][0]["pending_plan"], "antigravity")
        # Move post-e to codex AFTER off sent the release, before the hook runs.
        t3_store.update(self.t3_home, "orchestration_v2_projection_threads", "thread_id", "post-e",
                        payload_json=json.dumps({"title": "Post E", "createdBy": "agent", "providerInstanceId": "codex",
                                                 "modelSelection": {"instanceId": "codex", "model": "gpt-6.3-astra"},
                                                 "lineage": {"parentThreadId": None}, "settledAt": None}))
        hook_e = self.run_cli("hook", "codex", stdin=json.dumps({"prompt": sent_e}), extra_env={"T3CODE_THREAD_ID": "post-e"})
        self.assertEqual(json.loads(hook_e.stdout)["decision"], "block")
        self.assertIn("moved from antigravity to codex", json.loads(hook_e.stdout)["reason"])
        q_after_hook = json.loads((self.state_dir / "queue.json").read_text())
        self.assertEqual(q_after_hook["held"][0]["plan"], "codex")
        self.assertEqual(q_after_hook["held"][0]["pending_nonce"], "")
        self.assertEqual(q_after_hook["held"][0]["pending_plan"], "")
        self.assertEqual([m["prompt"] for m in q_after_hook["held"][0]["messages"]], ["from e"])

        # Corrupt T3 DB causes release-next to fail closed with db-read-failed instead of silently skipping.
        self.t3_db.write_text("not sqlite", encoding="utf-8")
        bad_db = self.run_cli("release-next", "codex")
        self.assertEqual(bad_db.returncode, 1, bad_db.stdout)
        self.assertEqual(json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])["outcome"], "db-read-failed")

    def protected_chats(self):
        # Populate the runs table even when no eligible chat is running.
        self._add_run("main-run", "main-thread-1", "codex", "gpt", "2026-12-28T05:55:00Z", None)
        self._add_thread("main-thread-1", "codex", "gpt", "Renamed main", seat="Main")
        self._add_thread("coord-thread-1", "codex", "gpt", "Renamed coordinator", seat="Coordinator")

    def test_reply_context_is_private_to_the_two_chats_and_first_invocation(self):
        route = self.dir / "routing.json"
        expected = 'Check this turn’s result before saying approved, installed, live or running. A send shows delivery only.\nGive the period, scope and exclusions for totals. Confirm the disk or account measured.\nCall a cause or saving proven only after a test or comparison.\nCheck the board for an owner and trigger before promising what happens next.'

        def start(thread, harness="codex", step=0):
            result = self.run_cli("hook", harness, stdin=json.dumps({
                "invocationNum": step, "lastUserInput": "hello", "prompt": "hello",
            }), extra_env={"T3CODE_THREAD_ID": thread, "AGENT_CHECK_ROUTING_FILE": str(route)})
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout or "{}")

        def switch(action):
            result = subprocess.run([sys.executable, "-IB", str(REPO / "dot_local/bin/executable_agent-check"), "replies", action],
                                    capture_output=True, text=True, timeout=15,
                                    env=self.cli_env(extra_env={"AGENT_CHECK_ROUTING_FILE": str(route),
                                                                "AGENT_OPS_STATE_DIR": str(self.dir / "agent-ops")}))
            self.assertEqual(result.returncode, 0, result.stderr)

        original = (REPO / "dot_config/private_agent-harness/create_system1-routing.json").read_text()
        self.assertEqual(start("main-thread-1"), {})
        route.write_text("{")
        self.assertEqual(start("coord-thread-1"), {})
        route.write_text(original)
        switch("split")
        self.assertEqual(start("main-thread-1", "antigravity", 1), {})
        self.assertEqual(start("ordinary-thread"), {})
        for thread in ("main-thread-1", "coord-thread-1"):
            for harness in ("claude", "codex"):
                self.assertEqual(start(thread, harness), {"hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit", "additionalContext": expected,
                }})
            self.assertEqual(start(thread, "antigravity"), {"terminationBehavior": "", "injectSteps": [
                {"systemMessage": {"systemMessage": expected}},
            ]})
        switch("undo")
        self.assertEqual(json.loads(route.read_text()), json.loads(original))
        self.assertEqual(start("main-thread-1"), {})
        self.assertEqual(start("coord-thread-1", "antigravity"), {})

    def test_reminder_log_matches_the_turn_without_logging_prompt_text(self):
        route = self.dir / "routing.json"
        route.write_text(json.dumps({"reply_chats": {"main": "count"}}))
        thread = "main-thread-1"
        for n in range(3):
            prompt = f"private request {n}"
            if n < 2:
                t3_store.add(self.t3_home, "orchestration_v2_projection_messages",
                             message_id=f"turn-{n}", thread_id=thread, role="user",
                             created_at=f"2026-12-28T05:0{n}:00Z", payload_json=json.dumps({"text": prompt}))
            result = self.run_cli("hook", "codex", stdin=json.dumps({"prompt": prompt}),
                                  extra_env={"T3CODE_THREAD_ID": thread, "AGENT_CHECK_ROUTING_FILE": str(route)})
            self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.state_dir / "log.jsonl").read_text()
        self.assertNotIn("private request", log)
        rows = [json.loads(line) for line in log.splitlines()]
        self.assertEqual([(r.get("thread"), r.get("message_id")) for r in rows if r["action"] == "reply-reminders"],
                         [(thread, "turn-0"), (thread, "turn-1"), (thread, None)])

    def test_stop_validates_protected_chats_before_writing(self):
        self.protected_chats()
        self._add_thread("settled", "codex", "gpt", "Coordinator", settled_at="2026-12-28T03:00:00Z")
        self._add_thread("archived", "codex", "gpt", "Main")
        self._add_thread("deleted", "codex", "gpt", "Main")
        for status in ("archived", "deleted"):
            t3_store.update(self.t3_home, "orchestration_v2_projection_threads", "thread_id", status,
                            **{status + "_at": "2026-12-28T03:00:00Z"})
        bridge = _write_fake_bin(self.dir / "bridge", 'touch "$HOME/called"; exit 1')
        for key, bad in (("PACE_CHECK_MAIN_THREAD_ID", "missing"), ("AGENT_COORDINATOR_THREAD_ID", "settled"),
                         ("AGENT_COORDINATOR_THREAD_ID", "main-thread-1"), ("PACE_CHECK_MAIN_THREAD_ID", "archived"),
                         ("PACE_CHECK_MAIN_THREAD_ID", "deleted")):
            with self.subTest(bad=bad):
                self.state_dir = self.dir / ("state-" + bad)
                stop = self.run_cli("stop", "codex", extra_env={key: bad, "T3CODE_THREAD_ID": "operator", "T3_ACP_MCP_NODE": str(bridge)})
                self.assertEqual(stop.returncode, 1)
                self.assertIn(key, stop.stderr)
                self.assertFalse((self.dir / "called").exists())
                self.assertFalse((self.state_dir / "queue.json").exists())

                row = json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])
                self.assertEqual((row["action"], row["outcome"], row["plan"], row["thread"]),
                                 ("stop", "refused", "codex", "operator"))
                self.assertIn(key, row["error"])

    def test_stop_checks_all_runs_even_after_empty_discovery(self):
        self.protected_chats()
        _write_fake_bin(self.dir / "sleep", "exit 1")
        bridge = self.dir / "snapshot.py"
        bridge.write_text("""
import json, os, pathlib, sys
first = pathlib.Path(os.environ['HOME']) / 'seen'
assert sys.argv[-2] == 't3_thread_list'
assert 'cursor' not in json.loads(sys.argv[-1])
out = {'threads': []}
if first.exists():
    out['threads'] = [{'threadId': 'late', 'providerInstanceId': 'codex', 'status': 'running'}]
elif os.environ.get('TRUNCATED'):
    out['nextCursor'] = 1
first.touch()
print(json.dumps({'structuredContent': out}))
""")
        for truncated in ("", "yes"):
            with self.subTest(truncated=truncated):
                (self.dir / "seen").unlink(missing_ok=True)
                stop = self.run_cli("stop", "codex", extra_env={"T3_ACP_MCP_NODE": sys.executable,
                                    "T3_ACP_MCP_ENTRYPOINT": str(bridge), "TRUNCATED": truncated})
                self.assertEqual(stop.returncode, 1, stop.stdout)
                self.assertIn("incomplete" if truncated else "late", stop.stderr)
                self.assertNotIn("Stopped codex", stop.stdout)

    def test_stop_reports_incomplete_wait_discovery(self):
        self.protected_chats()
        bridge = _write_fake_bin(self.dir / "bridge", """echo '{"structuredContent":{"threads":[]}}'""")
        for script, reason in (("exit 1", "systemctl"), ("echo run-and-wake-lost.scope", "run-and-wake-lost.scope")):
            with self.subTest(reason=reason):
                _write_fake_bin(self.dir / "systemctl", script)
                stop = self.run_cli("stop", "codex", extra_env={"T3_ACP_MCP_NODE": str(bridge), "T3_ACP_MCP_ENTRYPOINT": ""})
                self.assertEqual(stop.returncode, 1, stop.stdout)
                self.assertIn("cleanup incomplete", stop.stderr)
                self.assertIn("run_and_wake=incomplete", stop.stderr)
                self.assertIn(reason, stop.stderr)
                self.assertIn("unscoped", stop.stderr)
                row = json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])
                self.assertEqual(row["outcome"], "partial")
                self.assertIn(reason, row["error"])

    def test_stop_and_push_watch_without_systemctl_on_darwin_vs_linux(self):
        self.protected_chats()
        bridge = _write_fake_bin(self.dir / "bridge", """echo '{"structuredContent":{"threads":[]}}'""")
        for os_name, expect_rc, expect_outcome in (("Darwin", 0, "ok"), ("Linux", 1, "partial")):
            with self.subTest(os_name=os_name):
                self.state_dir = self.dir / ("state-nosystemctl-" + os_name)
                no_sys = self.dir / ("bin-" + os_name)
                no_sys.mkdir(exist_ok=True)
                _write_fake_bin(no_sys / "uname", f"echo {os_name}")
                _write_fake_bin(no_sys / "sleep", "exit 0")
                import shutil
                for tool in ("sh", "env"):
                    src = shutil.which(tool)
                    if src and not (no_sys / tool).exists():
                        os.symlink(src, no_sys / tool)
                # PATH contains only no_sys so `systemctl` cannot be found.
                stop = self.run_cli("stop", "codex", extra_env={
                    "T3_ACP_MCP_NODE": str(bridge), "T3_ACP_MCP_ENTRYPOINT": "",
                    "PATH": str(no_sys),
                })
                self.assertEqual(stop.returncode, expect_rc, stop.stderr)
                row = json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])
                self.assertEqual(row["outcome"], expect_outcome)
                if expect_rc == 0:
                    self.assertIn("run_and_wake=0", stop.stdout)
                    # Use fresh state for push-watch so it must prove a new Darwin stop rather than reusing the earlier log.
                    self.state_dir = self.dir / ("state-watch-" + os_name)
                    self.sends_log.unlink(missing_ok=True)
                    Path(str(self.sends_log) + ".sample").unlink(missing_ok=True)
                    watch = self.run_cli("push-watch", "codex", now="2026-12-28T06:10:00Z", extra_env={
                        "T3_ACP_MCP_NODE": str(bridge), "T3_ACP_MCP_ENTRYPOINT": "",
                        "PATH": str(no_sys), "COORD_STOP": str(self._binary),
                    })
                    self.assertEqual(watch.returncode, 0, watch.stderr)
                    self.assertEqual(len(self.sends_log.read_text().splitlines()), 1)
                    watch_rows = [json.loads(line) for line in (self.state_dir / "log.jsonl").read_text().splitlines()]
                    self.assertTrue(any(r["action"] == "stop" and r["outcome"] == "ok" for r in watch_rows))
                else:
                    self.assertIn("systemctl", stop.stderr)

    def test_stop_protects_caller(self):
        self.protected_chats()
        bridge = _write_fake_bin(self.dir / "bridge", """echo '{"structuredContent":{"threads":[{"threadId":"caller","providerInstanceId":"codex"}]}}'""")
        stop = self.run_cli("stop", "codex", extra_env={"T3CODE_THREAD_ID": "caller",
                            "T3_ACP_MCP_NODE": str(bridge), "T3_ACP_MCP_ENTRYPOINT": ""})
        self.assertEqual(json.loads((self.state_dir / "queue.json").read_text())["stopped_plans"][0]["threads"], [])
        self.assertEqual(stop.returncode, 0, stop.stderr)

    def test_queued_hook_finishes_saving_during_stop(self):
        self.protected_chats()
        tid = "queued-" + self.dir.name
        self._add_thread(tid, "codex", "gpt", tid)
        self._add_run("queued", tid, "codex", "gpt", "2026-12-28T05:55:00Z", None)
        t3_store.update(self.t3_home, "orchestration_v2_projection_runs", "run_id", "queued", status="queued")
        bridge = _write_fake_bin(self.dir / "bridge", """echo '{"structuredContent":{"threads":[]}}'""")
        _write_fake_bin(self.dir / "sleep", "exit 1")
        # While the queued run has not drained out of T3 yet, stop must not claim success.
        still_queued = self.run_cli("stop", "codex", extra_env={"T3_ACP_MCP_NODE": str(bridge), "T3_ACP_MCP_ENTRYPOINT": "",
                                                                "PATH": f"{self.dir}:{os.environ['PATH']}"})
        self.assertEqual(still_queued.returncode, 1, still_queued.stdout)
        self.assertIn(f"interrupt pending:{tid}", still_queued.stderr)
        with subprocess.Popen([str(self._binary), "hook", "codex"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, env=self.cli_env(extra_env={"T3CODE_THREAD_ID": tid})) as hook:
            hook.stdin.write('{"prompt":"queued order"}')
            hook.stdin.flush()
            output, _ = hook.communicate(timeout=15)
        t3_store.update(self.t3_home, "orchestration_v2_projection_runs", "run_id", "queued",
                        status="completed", completed_at="2026-12-28T06:00:01Z")
        stop = self.run_cli("stop", "codex", extra_env={"T3_ACP_MCP_NODE": str(bridge), "T3_ACP_MCP_ENTRYPOINT": ""})
        self.assertEqual(hook.returncode, 0)
        self.assertEqual(json.loads(output)["decision"], "block")
        held, = json.loads((self.state_dir / "queue.json").read_text())["held"]
        self.assertEqual([m["prompt"] for m in held["messages"]], ["queued order"])
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertIn("Programs outside T3 were not stopped", stop.stdout)

    def test_equal_ranks_keep_queue_order(self):
        self.protected_chats()
        bridge = _write_fake_bin(self.dir / "bridge", """echo '{"structuredContent":{"threads":[]}}'""")
        stop = self.run_cli("stop", "codex", extra_env={"T3_ACP_MCP_NODE": str(bridge), "T3_ACP_MCP_ENTRYPOINT": ""})
        self.assertEqual(stop.returncode, 0, stop.stderr)
        for index, tid in enumerate(("first", "last")):
            self._add_thread(tid, "codex", "gpt", tid)
            self.run_cli("mark", tid, "--rank", "1", now=f"2026-12-28T06:00:0{index}Z")
            self.run_cli("hook", "codex", stdin='{"prompt":"work"}', extra_env={"T3CODE_THREAD_ID": tid})
        self.assertIn("first", self.run_cli("release-next", "codex").stdout)

    def test_stopped_plan_corruption_while_off(self):
        self.protected_chats()
        bridge = _write_fake_bin(self.dir / "empty", """echo '{"structuredContent":{"threads":[]}}'""")
        self.assertEqual(self.run_cli("off").returncode, 0)
        stop = self.run_cli("stop", "codex", extra_env={"T3_ACP_MCP_NODE": str(bridge), "T3_ACP_MCP_ENTRYPOINT": ""})
        self.assertEqual(stop.returncode, 0, stop.stderr)
        queue = self.state_dir / "queue.json"
        queue.unlink()
        def hook():
            return self.run_cli("hook", "codex", stdin='{"prompt":"hi"}', extra_env={"T3CODE_THREAD_ID": "new"}).stdout
        self.assertIn("pace-check repair", hook())
        self.assertEqual(self.run_cli("repair").returncode, 0)
        self.assertEqual(self.run_cli("repair").returncode, 0)
        self.assertIn("release-next codex", hook())
        queue.write_text("{broken")
        (self.state_dir / "queue.json.backup").unlink()
        self.assertEqual(self.run_cli("repair").returncode, 1)
        self.assertEqual(queue.read_text(), "{broken")
        rows = [json.loads(line) for line in (self.state_dir / "log.jsonl").read_text().splitlines()]
        self.assertEqual([row["outcome"] for row in rows if row["action"] == "repair"], ["restored", "healthy", "refused"])
        self.assertIn("pace-check repair", hook())

    def test_stop_blocks_mid_discovery_and_refuses_instructions(self):
        self.protected_chats()
        for tid in ("one", "two"):
            self._add_thread(tid, "antigravity", "gemini-4-neon", tid)
        bridge = self.dir / "observe.py"
        bridge.write_text(
            "import json, os, subprocess, sys\n"
            "assert sys.argv[-2] == 't3_thread_list'\n"
            "marker = os.path.join(os.environ['HOME'], 'observed')\n"
            "for tid in ([] if os.path.exists(marker) else ['one', 'two']):\n"
            "    p = subprocess.check_output([os.environ['BINARY'], 'hook', 'antigravity'], env=dict(os.environ, T3CODE_THREAD_ID=tid), input=json.dumps(dict(invocationNum=0, lastUserInput='work for '+tid, transcriptPath='missing')).encode())\n"
            "    assert json.loads(p)['terminationBehavior'] == 'terminate'\n"
            "open(marker, 'a').close()\n"
            "print(json.dumps({'structuredContent': {'threads': []}}))\n"
        )
        stop = self.run_cli("stop", "gemini", extra_env={"T3_ACP_MCP_NODE": sys.executable,
                            "T3_ACP_MCP_ENTRYPOINT": str(bridge), "BINARY": str(self._binary)})
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertEqual(self.run_cli("mark", "two", "--rank", "1").returncode, 0)
        self.assertEqual(self.run_cli("hold", "one").returncode, 0)
        release = self.run_cli("release", "one", "--message", "special instruction")
        self.assertEqual(release.returncode, 1)
        self.assertIn("release-next antigravity", release.stderr)
        self.assertEqual(self.run_cli("off").returncode, 0)
        self.assertFalse(self.sends_log.exists())
        state = json.loads((self.state_dir / "queue.json").read_text())
        self.assertEqual(len(state["stopped_plans"]), 1)
        self.assertEqual({h["thread"]: [m["prompt"] for m in h["messages"]] for h in state["held"]},
                         {"one": ["work for one"], "two": ["work for two"]})

    def test_background_replays_and_refused_receipts(self):
        wrapper = "[T3 Code: the agent in T3 thread abc sent this message, not the user.]\n"
        for case in ("release-next", "off", "tick", "manual"):
            with self.subTest(case=case):
                self.state_dir = self.dir / case
                self.sends_log.unlink(missing_ok=True)
                self.off_file.unlink(missing_ok=True)
                tid = "recipient-" + case
                self._add_thread(tid, "antigravity", "gemini-4-neon", tid)
                self.assertEqual(self.run_cli("mark", tid, "--rank", "1").returncode, 0)
                queue = self.state_dir / "queue.json"
                queue.parent.mkdir(exist_ok=True)
                queue.write_text(json.dumps({"held": [], "stopped_plans": [], "held_threads": [tid]} if case == "manual" else {
                    "held": [], "stopped_plans": [{"plan": "antigravity", "stopped_at": "2026-12-28T06:00:00Z"}]}))
                transcript = self.dir / "transcript.jsonl"
                transcript.write_text(json.dumps({"type": "USER_INPUT", "content": "older turn", "step_index": 1})
                                      + "\n" + json.dumps({"type": "PLANNER_RESPONSE", "content": "older reply", "step_index": 2})
                                      + "\n" + json.dumps({"type": "USER_INPUT", "content": "already answered", "step_index": 3})
                                      + "\n" + json.dumps({"type": "PLANNER_RESPONSE", "content": "x" * (2**21 + 1),
                                                          "step_index": 4}) + "\n")
                previous = wrapper + "already answered"
                t3_store.add(self.t3_home, "orchestration_v2_projection_messages",
                             message_id="old-" + case, thread_id=tid, role="user", created_at="2026-12-28T05:00:00Z",
                             payload_json=json.dumps({"text": previous, "createdBy": "agent",
                                                      "senderThreadId": "abc", "scheduledTaskId": "old"}))

                def hook(text):
                    result = self.run_cli("hook", "antigravity", stdin=json.dumps({
                        "invocationNum": 0, "lastUserInput": text, "transcriptPath": str(transcript),
                    }), extra_env={"T3CODE_THREAD_ID": tid})
                    return json.loads(result.stdout)

                self.assertEqual(hook(previous)["terminationBehavior"], "")
                row = json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])
                self.assertEqual(row["outcome"], "blocked-reactive-wakeup")
                orders = ["new order", "[run-and-wake k:alarm] job finished", "[review · example] ended", "agent order"]
                for order in orders:
                    self.assertEqual(hook(wrapper + order)["terminationBehavior"], "terminate")
                command = ("release", tid) if case == "manual" else ("release-next", "gemini")
                first = self.run_cli(*command)
                self.assertEqual(first.returncode, 0, first.stderr)
                old = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
                queue.write_text("{")
                self.assertEqual(hook(old)["terminationBehavior"], "terminate")
                self.assertEqual(self.run_cli("repair").returncode, 0)
                t3_store.add(self.t3_home, "orchestration_v2_projection_messages",
                             message_id="blocked-" + case, thread_id=tid, role="user", created_at="2026-12-28T06:00:00Z",
                             payload_json=json.dumps({"text": old}))
                t3_store.add(self.t3_home, "orchestration_v2_projection_runs", run_id="run-" + case,
                             thread_id=tid, provider_instance_id="antigravity", requested_at="2026-12-28T06:00:00Z",
                             completed_at="2026-12-28T06:00:01Z", status="completed",
                             payload_json=json.dumps({"startedAt": "2026-12-28T06:00:00Z", "userMessageId": "blocked-" + case}))
                if case == "tick":
                    self.off_file.parent.mkdir(parents=True, exist_ok=True)
                    self.off_file.touch()
                retry = self.run_cli(*((case,) if case in ("off", "tick") else command))
                self.assertEqual(retry.returncode, 0, retry.stderr)
                body = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
                self.assertNotEqual(body, old)
                self.assertEqual(hook(old)["terminationBehavior"], "terminate")
                self.assertEqual(hook(body + "extra")["terminationBehavior"], "terminate")
                for expected in orders:
                    self.assertEqual(body.count(expected), 1)
                self.assertNotIn("already answered", body)
                self.assertEqual(hook(body), {})
                self.assertEqual(hook(body)["terminationBehavior"], "terminate")
                # A new delivery of the same body was refused. A subsequent internal wake
                # carries the previous input, but the transcript has advanced to a reply.
                transcript.write_text(json.dumps({"type": "USER_INPUT", "content": body}) + "\n"
                                      + json.dumps({"type": "PLANNER_RESPONSE", "content": "done"}) + "\n")
                self.assertEqual(hook(body), {})
                self.assertEqual(json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])["outcome"],
                                 "pass-reactive-wakeup")
                final = json.loads(queue.read_text())
                self.assertEqual(final["held_threads"], [])
                self.assertEqual(final["held"], [])

    def test_a_google_wake_after_a_received_release_starts_and_a_refused_wake_ends(self):
        """The shapes are those of a real chat on 1 January 2027: Google wraps each input it records, repeats the last one
        on a background wake, and wakes again at once while a refused notice is unread."""
        tid = "woken"
        self._add_thread(tid, "antigravity", "gemini-4-neon", tid)
        self.assertEqual(self.run_cli("mark", tid, "--rank", "1").returncode, 0)
        queue = self.state_dir / "queue.json"
        stop = {"held": [], "stopped_plans": [{"plan": "antigravity", "stopped_at": "2026-12-28T06:00:00Z"}]}
        queue.parent.mkdir(exist_ok=True)
        queue.write_text(json.dumps(stop))
        transcript = self.dir / "transcript_full.jsonl"
        wrapper = "[T3 Code: this message came through T3 Code's tools, not from the user typing in this chat.]\n\n"

        def recorded(text):
            return ("<USER_REQUEST>\n" + text + "\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n"
                    "The current local time is: 2027-01-01T07:48:31-08:00.\n</ADDITIONAL_METADATA>")

        def steps(*rows):
            transcript.write_text("".join(json.dumps({"step_index": n, "type": kind, "content": text}) + "\n"
                                          for n, (kind, text) in enumerate(rows)))

        def turn(name, text, second):
            t3_store.add(self.t3_home, "orchestration_v2_projection_messages", message_id="message-" + name, thread_id=tid,
                         role="user", created_at=f"2026-12-28T06:00:{second}Z", payload_json=json.dumps({"text": text}))
            t3_store.add(self.t3_home, "orchestration_v2_projection_runs", run_id="run-" + name, thread_id=tid,
                         provider_instance_id="antigravity", requested_at=f"2026-12-28T06:00:{second}Z", completed_at=None,
                         status="running", payload_json=json.dumps({"startedAt": f"2026-12-28T06:00:{second}Z",
                                                                    "userMessageId": "message-" + name}))

        def hook(last_input, step=0):
            result = self.run_cli("hook", "antigravity", stdin=json.dumps({
                "invocationNum": step, "lastUserInput": last_input, "transcriptPath": str(transcript)}),
                extra_env={"T3CODE_THREAD_ID": tid})
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout), logged("hook")[-1]

        def logged(action):
            rows = map(json.loads, (self.state_dir / "log.jsonl").read_text().splitlines())
            return [row["outcome"] for row in rows if row["action"] == action]

        steps(("USER_INPUT", recorded(wrapper + "order")))
        self.assertEqual(hook(wrapper + "order")[0]["terminationBehavior"], "terminate")
        self.assertEqual(self.run_cli("release-next", "gemini").returncode, 0)
        release = wrapper + json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
        turn("release", release.removeprefix(wrapper), 10)
        steps(("USER_INPUT", recorded(release)))
        self.assertEqual(hook(release), ({}, "pass-release"))

        t3_store.update(self.t3_home, "orchestration_v2_projection_runs", "run_id", "run-release",
                        status="completed", completed_at="2026-12-28T06:00:20Z")
        turn("wake", "Background task completed.", 30)
        steps(("USER_INPUT", recorded(release)), ("PLANNER_RESPONSE", "Waiting for its result."))
        self.assertEqual(hook(release), ({}, "pass-reactive-wakeup"))
        t3_store.update(self.t3_home, "orchestration_v2_projection_runs", "run_id", "run-wake",
                        status="completed", completed_at="2026-12-28T06:00:35Z")

        turn("next", "next order", 40)
        steps(("USER_INPUT", recorded(wrapper + "next order")))
        self.assertEqual(hook(wrapper + "next order"), ({}, "pass"))
        t3_store.update(self.t3_home, "orchestration_v2_projection_runs", "run_id", "run-next",
                        status="completed", completed_at="2026-12-28T06:00:41Z")

        free = queue.read_text()
        queue.write_text("{broken")
        steps(("USER_INPUT", recorded(release)), ("PLANNER_RESPONSE", "Waiting for its result."))
        self.assertEqual(hook(release)[0]["terminationBehavior"], "terminate")
        queue.write_text(free)
        for number, (name, held, resume) in enumerate((
                ("plan stop", {"stopped_plans": stop["stopped_plans"]}, ("release-next", "gemini")),
                ("hold by hand", {"held_threads": [tid]}, ("release", tid)))):
            with self.subTest(name):
                queue.write_text(json.dumps({**json.loads(free), **held}))
                # Another order comes first and is refused outright, without a model call.
                steps(("USER_INPUT", recorded(release)), ("PLANNER_RESPONSE", "Waiting."), ("USER_INPUT", recorded(wrapper + "other order")))
                self.assertEqual(hook(wrapper + "other order")[0]["terminationBehavior"], "terminate")
                steps(("USER_INPUT", recorded(release)), ("PLANNER_RESPONSE", "Waiting for its result."))
                before = len(logged("wake-answer"))
                for _ in range(2):
                    answer, outcome = hook(release)
                    self.assertEqual(outcome, "blocked-reactive-wakeup")
                    self.assertEqual(answer["terminationBehavior"], "")
                    note = answer["injectSteps"][0]["systemMessage"]["systemMessage"]
                    self.assertEqual(note, "pace-check: this chat is held. Use no tools. Reply with the one word: held.")
                self.assertEqual(len(logged("wake-answer")) - before, 2)
                # A model that uses a tool anyway is stopped before its next step.
                steps(("USER_INPUT", recorded(release)), ("SYSTEM_MESSAGE", "note: " + note), ("GENERIC", "tool result"))
                answer, outcome = hook(release, step=1)
                self.assertEqual((answer["terminationBehavior"], outcome), ("terminate", "blocked-step-after-wake-answer"))
                # A turn that was already running when the hold came is not cut by this.
                steps(("USER_INPUT", recorded(release)), ("GENERIC", "tool result"))
                self.assertEqual(hook(release, step=1)[0], {})
                # The release brings the other order and the finished work, each once, and never the old order.
                self.assertEqual(self.run_cli(*resume).returncode, 0)
                body = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
                self.assertEqual([body.count(part) for part in ("other order", "do every message that you answered only with \"held\"", release)], [1, 1, 0])
                turn(f"resume-{number}", body, 42 + number)
                steps(("USER_INPUT", recorded(wrapper + body)))
                self.assertEqual(hook(wrapper + body), ({}, "pass-release"))
                self.assertTrue(any(r["thread"] == tid and r["message_id"] == f"message-resume-{number}"
                                    for r in json.loads(queue.read_text()).get("received", [])))
                steps(("USER_INPUT", recorded(wrapper + body)), ("PLANNER_RESPONSE", "Done."))
                self.assertEqual(hook(wrapper + body), ({}, "pass-reactive-wakeup"))
                t3_store.update(self.t3_home, "orchestration_v2_projection_runs", "run_id", f"run-resume-{number}",
                                status="completed", completed_at="2026-12-28T06:00:50Z")

    def test_a_released_google_turn_can_use_a_helper_but_the_release_works_once(self):
        tid = "uses-helper"
        self._add_thread(tid, "antigravity", "gemini-4-neon", tid)
        self.assertEqual(self.run_cli("mark", tid, "--rank", "1").returncode, 0)
        queue = self.state_dir / "queue.json"
        queue.parent.mkdir(exist_ok=True)
        queue.write_text(json.dumps({"held": [], "stopped_plans": [
            {"plan": "antigravity", "stopped_at": "2026-12-28T06:00:00Z"}]}))
        lead, helper = self.dir / "lead.jsonl", self.dir / "helper.jsonl"

        def steps(transcript, *rows):
            transcript.write_text("".join(json.dumps({"type": kind, "content": text}) + "\n" for kind, text in rows))

        def start_turn(name, text, second):
            t3_store.add(self.t3_home, "orchestration_v2_projection_messages", message_id="message-" + name,
                         thread_id=tid, role="user", created_at=f"2026-12-28T06:00:{second}Z",
                         payload_json=json.dumps({"text": text}))
            t3_store.add(self.t3_home, "orchestration_v2_projection_runs", run_id="run-" + name, thread_id=tid,
                         provider_instance_id="antigravity", requested_at=f"2026-12-28T06:00:{second}Z",
                         completed_at=None, status="running",
                         payload_json=json.dumps({"startedAt": f"2026-12-28T06:00:{second}Z", "userMessageId": "message-" + name}))

        def hook(transcript, **payload):
            result = self.run_cli("hook", "antigravity", stdin=json.dumps({
                "invocationNum": 0, "transcriptPath": str(transcript), **payload}), extra_env={"T3CODE_THREAD_ID": tid})
            outcome = json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])["outcome"]
            return json.loads(result.stdout).get("terminationBehavior", "starts"), outcome

        steps(lead, ("USER_INPUT", "older order"), ("PLANNER_RESPONSE", "older reply"))
        self.assertEqual(hook(lead, lastUserInput="order")[0], "terminate")
        released = self.run_cli("release-next", "gemini")
        self.assertEqual(released.returncode, 0, released.stderr)
        body = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
        start_turn("first", body, 10)
        self.assertEqual(hook(lead, lastUserInput=body), ("starts", "pass-release"))
        # Google names no input for a helper, so its order is read from the lead's running turn: the release text.
        self.assertEqual(hook(helper), ("starts", "pass-reactive-wakeup"))
        steps(helper, ("SYSTEM_MESSAGE", None))
        self.assertEqual(hook(helper), ("starts", "pass-reactive-wakeup"))
        # The helper's end wakes the lead, whose turn still runs, with the same input.
        steps(lead, ("USER_INPUT", body), ("PLANNER_RESPONSE", "Waiting for the helper."))
        self.assertEqual(hook(lead, lastUserInput=body), ("starts", "pass-reactive-wakeup"))
        # A stop still holds both.
        before_stop = queue.read_text()
        stop = {"plan": "antigravity", "stopped_at": "2026-12-28T06:00:15Z"}
        queue.write_text(json.dumps({**json.loads(before_stop), "stopped_plans": [stop]}))
        self.assertEqual(hook(helper)[0], "", "a wake is answered with one word")
        [chat] = json.loads(queue.read_text())["held"]
        self.assertIn("finished while this chat was held", chat["messages"][-1]["prompt"])
        queue.write_text(json.dumps({**json.loads(before_stop), "stopped_plans": [stop]}))
        self.assertEqual(hook(lead, lastUserInput=body), ("", "blocked-reactive-wakeup"))
        [chat] = json.loads(queue.read_text())["held"]
        self.assertIn("finished while this chat was held", chat["messages"][-1]["prompt"])
        queue.write_text(before_stop)
        # The same release sent again is another message in another turn.
        t3_store.update(self.t3_home, "orchestration_v2_projection_runs", "run_id", "run-first",
                        status="completed", completed_at="2026-12-28T06:00:20Z")
        start_turn("second", body, 30)
        self.assertEqual(hook(lead, lastUserInput=body), ("terminate", "blocked-release"))

    def test_unreadable_release_warning_for_each_provider(self):
        for provider, driver in (("codex", "codex"), ("claude", "claudeAgent"), ("antigravity", "antigravity")):
            with self.subTest(provider=provider):
                self.state_dir = self.dir / provider
                self.sends_log.unlink(missing_ok=True)
                tid = "held-" + provider
                self._add_thread(tid, driver, "model", tid)
                self.assertEqual(self.run_cli("hold", tid).returncode, 0)

                def submit(prompt):
                    field = "lastUserInput" if provider == "antigravity" else "prompt"
                    return self.run_cli("hook", provider, stdin=json.dumps({field: prompt, "invocationNum": 0}),
                                        extra_env={"T3CODE_THREAD_ID": tid}).stdout

                submit("saved order")
                self.assertEqual(self.run_cli("release", tid).returncode, 0)
                body = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
                queue = self.state_dir / "queue.json"
                queue.write_text("{")
                blocked = submit(body)
                alert = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
                self.assertEqual(self.run_cli("repair").returncode, 0)
                orders = json.loads(queue.read_text())["held"][0]["messages"]
                self.assertEqual([m["prompt"] for m in orders], ["saved order"])
                for text in (blocked, alert):
                    self.assertNotIn("Message not saved", text)
                    self.assertIn("Do not resend", text)
                    self.assertIn("pace-check list --json", text)

    def test_backup_failure_does_not_reverse_primary_commit(self):
        self.protected_chats()
        self.assertEqual(self.run_cli("hold", "fixture").returncode, 0)
        backup = self.state_dir / "queue.json.backup"
        backup.unlink()
        backup.mkdir()
        (backup / "obstruction").touch()
        bridge = _write_fake_bin(self.dir / "empty", """echo '{"structuredContent":{"threads":[]}}'""")
        stop = self.run_cli("stop", "codex", extra_env={"T3_ACP_MCP_NODE": str(bridge), "T3_ACP_MCP_ENTRYPOINT": ""})
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertIn("queue saved", stop.stderr)
        hook = self.run_cli("hook", "codex", stdin='{"prompt":"save once"}', extra_env={"T3CODE_THREAD_ID": "one"})
        self.assertEqual(json.loads(hook.stdout)["decision"], "block")
        self.assertNotIn("not saved", hook.stdout)
        self.assertIn("queue saved", hook.stderr)
        result = self.run_cli("release-next", "codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("queue saved", result.stderr)
        sent, = self.sends_log.read_text().splitlines()
        self.assertEqual(json.loads(sent)["body"].count("save once"), 1)
        self.assertEqual(json.loads(self.run_cli("list", "--json").stdout)["stopped_plans"], [])

    def test_unreadable_hold_prevents_interrupt(self):
        self.protected_chats()
        self._add_thread("fake-busy", "codex", "gpt-6.3-astra", "Busy")
        self._add_run("fake-run", "fake-busy", "codex", "gpt-6.3-astra", "2026-12-28T05:55:00Z", "2026-12-28T06:00:00Z")
        bridge = self.dir / "busy-bridge.py"
        bridge.write_text(
            "import json, os, pathlib, sys\n"
            "state = pathlib.Path(os.environ['PACE_CHECK_STATE_DIR'])\n"
            "tool = sys.argv[-2]\n"
            "if tool == 't3_thread_list':\n"
            "    q = state / 'queue.json'\n"
            "    q.unlink()\n"
            "    q.mkdir(parents=True)\n"
            "    out = {'threads': [{'threadId': 'fake-busy', 'providerInstanceId': 'codex'}]}\n"
            "else:\n"
            "    assert tool == 't3_thread_interrupt'\n"
            "    (state / 'interrupt').write_text(json.loads(sys.argv[-1])['threadId'])\n"
            "    out = {'ok': True}\n"
            "print(json.dumps({'structuredContent': out}))\n"
        )
        stop = self.run_cli("stop", "codex", extra_env={
            "T3_ACP_MCP_NODE": sys.executable, "T3_ACP_MCP_ENTRYPOINT": str(bridge),
        })
        self.assertEqual(stop.returncode, 1)
        self.assertFalse((self.state_dir / "interrupt").exists())
        row = json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])
        self.assertEqual(row["outcome"], "read-failed")

    def test_check_linked_questions_on_hold_and_on_a_later_held_turn(self):
        self._add_thread("one", "codex", "gpt-6.3-astra", "One")
        for name in (".local/bin/agent-host-sync", ".local/share/agent-harness/workflow_clients/fleet_sources.py"):
            path = self.dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        calls = self.dir / "checks"
        _write_fake_bin(self.dir / "systemd-run", f'echo "$*" >> "{calls}"')
        self.assertEqual(self.run_cli("hold", "one").returncode, 0)
        result = self.run_cli("hook", "codex", stdin=json.dumps({"prompt": "Delegated task finished."}),
                              extra_env={"T3CODE_THREAD_ID": "one"})
        self.assertEqual(json.loads(result.stdout)["decision"], "block")
        self.assertEqual(calls.read_text().count("agent-host-sync questions"), 2)
        self.assertFalse(self.sends_log.exists())

        _write_fake_bin(self.dir / "systemd-run", "exit 1")
        self.assertEqual(self.run_cli("hold", "one").returncode, 0)
        row = json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])
        self.assertEqual(row["outcome"], "launch-failed")
        self.assertIn("systemd-run", row["error"])

    def test_empty_hold_and_release_record_the_caller(self):
        env = {"T3CODE_THREAD_ID": "operator"}
        for action in ("hold", "release"):
            result = self.run_cli(action, "empty", extra_env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
        rows = [json.loads(line) for line in (self.state_dir / "log.jsonl").read_text().splitlines()]
        self.assertEqual([(r["action"], r["thread"], r["detail"]) for r in rows],
                         [("hold", "empty", "operator"), ("release", "empty", "operator")])
        self.assertFalse(self.sends_log.exists())

    def test_launchers_enforce_holds_when_pacing_is_off(self):
        binary = self.dir / ".local/share/blood/bin/pace-check"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.symlink_to(self._binary)
        off = self.dir / ".config/agent-harness/pace-check.off"
        off.parent.mkdir(parents=True, exist_ok=True)
        off.touch()
        claude = (REPO / "dot_claude/modify_settings.json.tmpl").read_text()
        gemini = (REPO / "dot_gemini/config/modify_hooks.json.tmpl").read_text()
        commands = {
            "codex": (REPO / ".chezmoitemplates/codex_pace_check_command").read_text(),
            "claude": claude.split("PACE_CHECK_COMMAND='", 1)[1].split("'", 1)[0],
            "antigravity": json.JSONDecoder().raw_decode(gemini.split("PreInvocation: [{type: \"command\", command: ", 1)[1])[0],
        }
        for tid, command in commands.items():
            with self.subTest(tid=tid):
                self.assertEqual(self.run_cli("hold", tid).returncode, 0)
                env = dict(os.environ, HOME=str(self.dir), T3CODE_THREAD_ID=tid,
                           PACE_CHECK_STATE_DIR=str(self.state_dir), PACE_CHECK_T3_DB=str(self.t3_db),
                           PACE_CHECK_OFF_FILE=str(off))
                result = subprocess.run(["sh", "-c", command], text=True, capture_output=True, timeout=15,
                                        input=json.dumps({"prompt": "wait", "lastUserInput": "wait", "invocationNum": 0}), env=env)
                response = json.loads(result.stdout)
                if tid == "antigravity":
                    self.assertEqual(response["terminationBehavior"], "terminate")
                else:
                    self.assertEqual(response["decision"], "block")

    def test_release_after_inline_context(self):
        wrapper = "[T3 Code: this message came through T3 Code's tools, not from the user typing in this chat.]\n\n"
        self._write_history([
            {"at": "2026-12-28T04:00:00Z", "account": "acc-codex", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T05:59:00Z", "account": "acc-codex", "usedPercent": 58, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        for tid, context in [
            ("plain", ""),
            ("handoff", "Context handoff (full_thread_summary):\nFrom thread one.\n\nUser message:\n"),
            ("watch", "Note: Stop on this thread also stopped watching these pull requests. T3 Code will not wake you on their changes unless you call watch_pull_request again:\n- #1 (https://github.com/example/example/pull/1)\n\nUser message:\n"),
            ("quote", "Explain this quote:\n\nUser message:\n"),
        ]:
            with self.subTest(tid=tid):
                self._add_thread(tid, "codex", "gpt-6.3-astra", tid)
                def hook(prompt):
                    return self.run_cli("hook", "codex", stdin=json.dumps({"prompt": prompt}),
                                        extra_env={"T3CODE_THREAD_ID": tid})
                self._add_run("r-" + tid, tid, "codex", "gpt-6.3-astra", "2026-12-28T04:00:00Z", "2026-12-28T05:59:00Z")
                self.run_cli("mark", tid, "--rank", "2")
                order = f"Read the saved order for {tid}"
                self.assertEqual(json.loads(hook(order).stdout)["decision"], "block")
                self.run_cli("mark", tid, "--rank", "1", "--top")
                self.assertEqual(self.run_cli("release", tid).returncode, 0)
                body = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
                self.assertEqual(body.splitlines().count(order), 1)
                t3_store.add(self.t3_home, "orchestration_v2_projection_messages", message_id="msg-" + tid,
                             thread_id=tid, role="user", created_at="2026-12-28T06:00:01Z",
                             payload_json=json.dumps({"text": context + wrapper + body if tid == "quote" else body}))
                delivered = hook(context + wrapper + body)
                self.assertEqual(delivered.returncode, 0, delivered.stderr)
                if tid != "quote":
                    self.assertEqual(delivered.stdout, "")
                outcome = json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])["outcome"]
                pending = any(c["thread"] == tid for c in json.loads((self.state_dir / "queue.json").read_text())["held"])
                tick = self.run_cli("tick", "--json", now="2026-12-28T06:10:00Z")
                self.assertEqual(tick.returncode, 0, tick.stderr)
                if tid != "quote":
                    sends = [json.loads(line)["thread"] for line in self.sends_log.read_text().splitlines()]
                    self.assertEqual(sends.count(tid), 1)
                self.assertEqual((outcome == "pass-release", pending), (tid != "quote", tid == "quote"))

    def test_delivered_once_across_handoff_and_steered_release(self):
        wrapper = "[T3 Code: this message came through T3 Code's tools, not from the user typing in this chat.]\n\n"
        agent_wrapper = '[T3 Code: the agent in T3 thread "mcp:coord" sent this message, not the user.]\n\n'
        suffix = "\n</user_request>\n\n<t3_code_instructions>\n## T3 Code interaction mode: Default\n</t3_code_instructions>"

        # S1 + S4 + S5: Google handoff wrapper confirms release once; hold right after brings nothing back;
        # a new message with the exact same text as an old delivered message is still delivered.
        tid1 = "google-handoff-once"
        self._add_thread(tid1, "antigravity", "gemini-4-neon", tid1)
        self.assertEqual(self.run_cli("hold", tid1).returncode, 0)
        t3_store.add(self.t3_home, "orchestration_v2_projection_messages", message_id="m-s1-1",
                     thread_id=tid1, role="user", created_at="2026-12-28T06:00:01Z",
                     payload_json=json.dumps({"text": "repeat me"}))
        self.assertEqual(json.loads(self.run_cli("hook", "antigravity",
                         stdin=json.dumps({"invocationNum": 0, "lastUserInput": "repeat me"}),
                         extra_env={"T3CODE_THREAD_ID": tid1}).stdout)["terminationBehavior"], "terminate")
        self.assertEqual(self.run_cli("release", tid1).returncode, 0)
        rel1 = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
        # Quoted release inside a handoff must stay unconfirmed (tested on its own thread so tid1 stays clean).
        tid1_q = "google-handoff-quote"
        self._add_thread(tid1_q, "antigravity", "gemini-4-neon", tid1_q)
        self.assertEqual(self.run_cli("hold", tid1_q).returncode, 0)
        self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "q-msg"}),
                     extra_env={"T3CODE_THREAD_ID": tid1_q})
        self.assertEqual(self.run_cli("release", tid1_q).returncode, 0)
        rel_q = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
        quoted = f"Explain this:\n\nUser message:\n{wrapper}{rel_q}"
        t3_store.add(self.t3_home, "orchestration_v2_projection_messages", message_id="m-s1-quote",
                     thread_id=tid1_q, role="user", created_at="2026-12-28T06:00:02Z",
                     payload_json=json.dumps({"text": quoted}))
        quoted_handoff = f"<user_request>\nContext handoff (full_thread_summary):\nsum\n\nUser message:\n{wrapper}{quoted}{suffix}"
        res_q = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0, "lastUserInput": quoted_handoff}),
                             extra_env={"T3CODE_THREAD_ID": tid1_q})
        self.assertEqual(json.loads(res_q.stdout)["terminationBehavior"], "terminate")
        self.assertTrue(any(c["thread"] == tid1_q and c["pending_nonce"] for c in json.loads((self.state_dir / "queue.json").read_text())["held"]))
        # Real delivered release inside Google handoff wrapper confirms delivery and prunes queue.
        t3_store.add(self.t3_home, "orchestration_v2_projection_messages", message_id="m-s1-rel",
                     thread_id=tid1, role="user", created_at="2026-12-28T06:00:03Z",
                     payload_json=json.dumps({"text": rel1}))
        real_handoff = f"<user_request>\nContext handoff (full_thread_summary):\nsum\n\nUser message:\n{wrapper}{rel1}{suffix}"
        res_s1 = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0, "lastUserInput": real_handoff}),
                              extra_env={"T3CODE_THREAD_ID": tid1})
        self.assertEqual(res_s1.returncode, 0, res_s1.stderr)
        self.assertEqual(json.loads(res_s1.stdout), {})
        self.assertEqual(json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])["outcome"], "pass-release")
        self.assertFalse(any(c["thread"] == tid1 for c in json.loads((self.state_dir / "queue.json").read_text())["held"]))
        self.assertEqual(self.run_cli("tick", "--json", now="2026-12-28T06:10:00Z").returncode, 0)
        self.assertEqual([json.loads(l)["thread"] for l in self.sends_log.read_text().splitlines()].count(tid1), 1)
        # S4: Hold right after confirmed release -> new message -> second release carries only new message.
        self.assertEqual(self.run_cli("hold", tid1).returncode, 0)
        t3_store.add(self.t3_home, "orchestration_v2_projection_messages", message_id="m-s4",
                     thread_id=tid1, role="user", created_at="2026-12-28T06:10:05Z",
                     payload_json=json.dumps({"text": "fresh after confirm"}))
        self.assertEqual(json.loads(self.run_cli("hook", "antigravity",
                         stdin=json.dumps({"invocationNum": 0, "lastUserInput": "fresh after confirm"}),
                         extra_env={"T3CODE_THREAD_ID": tid1}).stdout)["terminationBehavior"], "terminate")
        self.assertEqual(self.run_cli("release", tid1).returncode, 0)
        rel_s4 = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
        self.assertIn("fresh after confirm", rel_s4)
        self.assertNotIn("repeat me", rel_s4)
        t3_store.add(self.t3_home, "orchestration_v2_projection_messages", message_id="m-s4-rel",
                     thread_id=tid1, role="user", created_at="2026-12-28T06:10:06Z",
                     payload_json=json.dumps({"text": rel_s4}))
        self.assertEqual(json.loads(self.run_cli("hook", "antigravity",
                         stdin=json.dumps({"invocationNum": 0, "lastUserInput": wrapper + rel_s4}),
                         extra_env={"T3CODE_THREAD_ID": tid1}).stdout), {})
        # S5: A real new message with the exact same text as the old delivered message is still delivered.
        self.assertEqual(self.run_cli("hold", tid1).returncode, 0)
        t3_store.add(self.t3_home, "orchestration_v2_projection_messages", message_id="m-s5-same-text",
                     thread_id=tid1, role="user", created_at="2026-12-28T06:10:10Z",
                     payload_json=json.dumps({"text": "repeat me"}))
        self.assertEqual(json.loads(self.run_cli("hook", "antigravity",
                         stdin=json.dumps({"invocationNum": 0, "lastUserInput": "repeat me"}),
                         extra_env={"T3CODE_THREAD_ID": tid1}).stdout)["terminationBehavior"], "terminate")
        self.assertEqual(self.run_cli("release", tid1).returncode, 0)
        rel_s5 = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
        self.assertEqual(rel_s5.splitlines().count("repeat me"), 1)
        self.assertNotIn("fresh after confirm", rel_s5)

        # S2: Holding a provider-switched turn strips Context handoff down to latest_msg.text (no old releases),
        # and keeps full prompt when latest_msg.text does not match (no guess, no silent drop).
        for harness, driver, model, make_in in [
            ("claude", "claudeAgent", "claude-opus-5-6", lambda p: {"prompt": p}),
            ("codex", "codex", "gpt-6.3-astra", lambda p: {"prompt": p}),
            ("antigravity", "antigravity", "gemini-4-neon", lambda p: {"invocationNum": 0, "lastUserInput": p}),
        ]:
            with self.subTest(s2=harness):
                tid2 = f"handoff-hold-{harness}"
                self._add_thread(tid2, driver, model, tid2)
                self.assertEqual(self.run_cli("hold", tid2).returncode, 0)
                new_order = f"Only this new order for {harness}\n\nUser message:\nquoted line"
                att = json.dumps([{"id": "att-1", "name": "shot.png", "mimeType": "image/png"}])
                t3_store.add(self.t3_home, "orchestration_v2_projection_messages", message_id=f"m-s2-{harness}",
                             thread_id=tid2, role="user", created_at="2026-12-28T06:11:00Z",
                             payload_json=json.dumps({"text": new_order, "attachments": json.loads(att)}))
                raw_handoff = (
                    "Context handoff (full_thread_summary):\n[Historical user]\n[pace-check-release:1580-1]\n"
                    "[1] From agent: old delivered message\n\nUser message:\n" + agent_wrapper + new_order
                )
                prompt_in = f"<user_request>\n{raw_handoff}{suffix}" if harness == "antigravity" else raw_handoff
                self.run_cli("hook", harness, stdin=json.dumps(make_in(prompt_in)), extra_env={"T3CODE_THREAD_ID": tid2})
                # Bare Google <user_request> without Context handoff also strips wrapper and preserves attachment.
                if harness == "antigravity":
                    bare_order = "Fresh Google session with screenshot"
                    t3_store.add(self.t3_home, "orchestration_v2_projection_messages", message_id="m-s2-bare-ag",
                                 thread_id=tid2, role="user", created_at="2026-12-28T06:11:02Z",
                                 payload_json=json.dumps({"text": bare_order, "attachments": json.loads(att)}))
                    bare_in = f"<user_request>\n{agent_wrapper}{bare_order}{suffix}"
                    self.run_cli("hook", harness, stdin=json.dumps(make_in(bare_in)), extra_env={"T3CODE_THREAD_ID": tid2})
                    self.run_cli("hook", harness, stdin=json.dumps(make_in(bare_in)), extra_env={"T3CODE_THREAD_ID": tid2})
                # Mismatching DB text must NOT drop or guess: full prompt is preserved.
                t3_store.add(self.t3_home, "orchestration_v2_projection_messages", message_id=f"m-s2-mis-{harness}",
                             thread_id=tid2, role="user", created_at="2026-12-28T06:11:05Z",
                             payload_json=json.dumps({"text": "different db text"}))
                mismatch_handoff = (
                    "Context handoff (full_thread_summary):\nkeep-on-mismatch\n\nUser message:\n" + agent_wrapper + "unmatched order"
                )
                self.run_cli("hook", harness, stdin=json.dumps(make_in(mismatch_handoff)), extra_env={"T3CODE_THREAD_ID": tid2})
                held = [c for c in json.loads((self.state_dir / "queue.json").read_text())["held"] if c["thread"] == tid2][0]
                expected_n = 3 if harness == "antigravity" else 2
                self.assertEqual(len(held["messages"]), expected_n)
                self.assertIn(new_order, held["messages"][0]["prompt"])
                self.assertIn("shot.png", held["messages"][0]["prompt"])
                self.assertNotIn("old delivered message", held["messages"][0]["prompt"])
                if harness == "antigravity":
                    self.assertIn(bare_order, held["messages"][1]["prompt"])
                    self.assertIn("shot.png", held["messages"][1]["prompt"])
                    self.assertNotIn("<t3_code_instructions>", held["messages"][1]["prompt"])
                self.assertIn("keep-on-mismatch", held["messages"][-1]["prompt"])
                if harness == "antigravity":
                    self.assertEqual(self.run_cli("release", tid2).returncode, 0)
                    rel_s2 = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
                    self.assertLess(rel_s2.index(new_order), rel_s2.index(bare_order))
                    self.assertEqual(rel_s2.count("shot.png"), 2)
                    self.assertNotIn("old delivered message", rel_s2)
                    self.assertNotIn("<t3_code_instructions>", rel_s2)
                    t3_store.add(self.t3_home, "orchestration_v2_projection_messages", message_id="m-s2-rel",
                                 thread_id=tid2, role="user", created_at="2026-12-28T06:11:10Z",
                                 payload_json=json.dumps({"text": rel_s2}))
                    self.assertEqual(json.loads(self.run_cli("hook", "antigravity",
                                     stdin=json.dumps({"invocationNum": 0, "lastUserInput": f"<user_request>\n{wrapper}{rel_s2}{suffix}"}),
                                     extra_env={"T3CODE_THREAD_ID": tid2}).stdout), {})
                    self.assertEqual(self.run_cli("tick", "--json", now="2026-12-28T06:22:00Z").returncode, 0)
                    self.assertEqual([json.loads(l)["thread"] for l in self.sends_log.read_text().splitlines()].count(tid2), 1)

        # S3: Steered release on Google invocationNum > 0 (wrapped in <user_request> while an older run is active)
        # confirms delivery, prunes pending_max_seq, carries over later messages; empty input / non-releases /
        # quotes / stopped-parent helper leave pending_nonce untouched; disobeys still terminates.
        tid3 = "google-steered-release"
        self._add_thread(tid3, "antigravity", "gemini-4-neon", tid3)
        self.assertEqual(self.run_cli("hold", tid3).returncode, 0)
        self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "msg-1992"}),
                     extra_env={"T3CODE_THREAD_ID": tid3})
        self.assertEqual(self.run_cli("release", tid3).returncode, 0)
        rel3 = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
        # Empty lastUserInput on invocationNum=1 must NOT confirm using SQLite's latest release row.
        t3_store.add(self.t3_home, "orchestration_v2_projection_messages", message_id="m-s3-rel-db",
                     thread_id=tid3, role="user", created_at="2026-12-28T06:11:50Z",
                     payload_json=json.dumps({"text": rel3}))
        self.assertEqual(json.loads(self.run_cli("hook", "antigravity",
                         stdin=json.dumps({"invocationNum": 1, "lastUserInput": ""}),
                         extra_env={"T3CODE_THREAD_ID": tid3}).stdout), {})
        self.assertTrue(any(c["thread"] == tid3 and c["pending_nonce"] for c in json.loads((self.state_dir / "queue.json").read_text())["held"]))
        # Active running turn in T3 means lookup_latest_user_message returns the running turn's prompt, not rel3.
        t3_store.add(self.t3_home, "orchestration_v2_projection_messages", message_id="m-s3-active",
                     thread_id=tid3, role="user", created_at="2026-12-28T06:11:40Z",
                     payload_json=json.dumps({"text": "active running turn order"}))
        t3_store.add(self.t3_home, "orchestration_v2_projection_runs", run_id="run-s3-active", thread_id=tid3,
                     provider_instance_id="antigravity", requested_at="2026-12-28T06:11:40Z", completed_at=None,
                     status="running", payload_json=json.dumps({"startedAt": "2026-12-28T06:11:40Z", "userMessageId": "m-s3-active"}))
        t3_store.add(self.t3_home, "orchestration_v2_projection_runs", run_id="run-s3-rel-cancelled", thread_id=tid3,
                     provider_instance_id="antigravity", requested_at="2026-12-28T06:11:50Z", completed_at="2026-12-28T06:11:51Z",
                     status="cancelled", payload_json=json.dumps({"startedAt": "2026-12-28T06:11:50Z", "userMessageId": "m-s3-rel-db"}))
        self.assertEqual(self.run_cli("tick", "--json", now="2026-12-28T06:11:55Z").returncode, 0)
        self.assertTrue(any(c["thread"] == tid3 and c["pending_nonce"] for c in json.loads((self.state_dir / "queue.json").read_text())["held"]))
        for noise in ("ordinary tool step", f"Quoted: {rel3}"):
            r_noise = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 1, "lastUserInput": noise}),
                                   extra_env={"T3CODE_THREAD_ID": tid3})
            self.assertEqual(json.loads(r_noise.stdout), {})
            self.assertTrue(any(c["thread"] == tid3 and c["pending_nonce"] for c in json.loads((self.state_dir / "queue.json").read_text())["held"]))
        q_state = json.loads((self.state_dir / "queue.json").read_text())
        for c in q_state["held"]:
            if c["thread"] == tid3:
                c["messages"].append({"seq": q_state["next_seq"], "ts": "2026-12-28T06:12:00Z", "sender": "agent", "prompt": "carry-me", "source_id": "m-extra"})
                q_state["next_seq"] += 1
        (self.state_dir / "queue.json").write_text(json.dumps(q_state))
        wrapped_rel3 = f"<user_request>\nContext handoff (full_thread_summary):\nsum\n\nUser message:\n{wrapper}{rel3}{suffix}"
        r_steer = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 1, "lastUserInput": wrapped_rel3}),
                               extra_env={"T3CODE_THREAD_ID": tid3})
        self.assertEqual(r_steer.returncode, 0, r_steer.stderr)
        self.assertIn("carry-me", r_steer.stdout)
        self.assertEqual(json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])["outcome"], "pass-release")
        self.assertFalse(any(c["thread"] == tid3 for c in json.loads((self.state_dir / "queue.json").read_text())["held"]))
        parent_id, helper_id = "codex-parent-stop", "google-helper-stop"
        self._add_thread(parent_id, "codex", "gpt-6.3-astra", parent_id)
        t3_store.add(
            self.t3_home, "orchestration_v2_projection_threads", thread_id=helper_id,
            deleted_at=None, archived_at=None, created_at="2026-12-28T01:00:00Z",
            payload_json=json.dumps({
                "title": helper_id, "createdBy": "agent", "providerInstanceId": "antigravity",
                "modelSelection": {"instanceId": "antigravity", "model": "gemini-4-neon"},
                "lineage": {"parentThreadId": parent_id, "relationshipToParent": "subagent"},
            }),
        )
        self.assertEqual(self.run_cli("hold", helper_id).returncode, 0)
        self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "helper-msg"}),
                     extra_env={"T3CODE_THREAD_ID": helper_id})
        self.assertEqual(self.run_cli("release", helper_id).returncode, 0)
        rel_h = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
        q_h = json.loads((self.state_dir / "queue.json").read_text())
        q_h["stopped_plans"] = [{"plan": "codex", "stopped_at": "2026-12-28T06:12:30Z"}]
        (self.state_dir / "queue.json").write_text(json.dumps(q_h))
        r_helper = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 1, "lastUserInput": f"<user_request>\n{wrapper}{rel_h}{suffix}"}),
                                extra_env={"T3CODE_THREAD_ID": helper_id})
        self.assertEqual(json.loads(r_helper.stdout)["terminationBehavior"], "terminate")
        self.assertTrue(any(c["thread"] == helper_id and not c["pending_nonce"] for c in json.loads((self.state_dir / "queue.json").read_text())["held"]))
        # S4 after S3: holding right after steered confirmation brings nothing from rel3 back.
        self.assertEqual(self.run_cli("hold", tid3).returncode, 0)
        self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "after-steer"}),
                     extra_env={"T3CODE_THREAD_ID": tid3})
        self.assertEqual(self.run_cli("release", tid3).returncode, 0)
        rel3_next = json.loads(self.sends_log.read_text().splitlines()[-1])["body"]
        self.assertIn("after-steer", rel3_next)
        self.assertNotIn("msg-1992", rel3_next)
        # Disobeys check on invocationNum=1 still terminates when chat is held and used a tool after wake refusal.
        self.assertEqual(self.run_cli("hold", tid3).returncode, 0)
        tr = self.dir / "disobey.jsonl"
        tr.write_text(
            json.dumps({"step_index": 0, "type": "SYSTEM_MESSAGE", "content": "note: pace-check: this chat is held. Use no tools. Reply with the one word: held."}) + "\n"
            + json.dumps({"step_index": 1, "type": "GENERIC", "content": "tool result"}) + "\n"
        )
        r_dis = self.run_cli("hook", "antigravity",
                             stdin=json.dumps({"invocationNum": 1, "lastUserInput": wrapper + rel3_next, "transcriptPath": str(tr)}),
                             extra_env={"T3CODE_THREAD_ID": tid3})
        self.assertEqual(json.loads(r_dis.stdout)["terminationBehavior"], "terminate")
        self.assertEqual(json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])["outcome"], "blocked-step-after-wake-answer")

    def test_named_hold_survives_off_and_top_until_single_release(self):
        self._add_thread("one", "codex", "gpt-6.3-astra", "One")
        self.assertEqual(self.run_cli("hold", "one").returncode, 0)
        self.assertEqual(self.run_cli("off").returncode, 0)
        for prompt in ("first order", "second order"):
            result = self.run_cli("hook", "codex", stdin=json.dumps({"prompt": prompt}),
                                  extra_env={"T3CODE_THREAD_ID": "one"})
            self.assertEqual(json.loads(result.stdout)["decision"], "block")
        self.run_cli("mark", "one", "--rank", "1", "--top")
        self.run_cli("unmark", "one")
        self.run_cli("tick", "--json")
        queue = self.state_dir / "queue.json"
        state = json.loads(queue.read_text())
        state["stopped_plans"] = [{"plan": "codex", "stopped_at": "2026-12-28T06:00:00Z", "threads": ["one"]}]
        queue.write_text(json.dumps(state))
        refused = self.run_cli("release", "one")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("release-next codex", refused.stderr)
        self.assertIn("then pace-check release one", refused.stderr)
        self.assertEqual(self.run_cli("hold", "coord-thread-1").returncode, 1)
        log = [json.loads(line) for line in (self.state_dir / "log.jsonl").read_text().splitlines()]
        self.assertEqual([(r["action"], r["thread"]) for r in log[-2:] if r["outcome"] == "refused"],
                         [("release", "one"), ("hold", "coord-thread-1")])
        self.assertTrue(any(r.get("detail") == "manual hold" for r in log))
        cleared = self.run_cli("release-next", "codex")
        self.assertEqual(cleared.returncode, 0)
        self.assertIn("no eligible chat", cleared.stdout)
        self.assertIn("no eligible chat", json.loads((self.state_dir / "log.jsonl").read_text().splitlines()[-1])["detail"])
        self.assertFalse(self.sends_log.exists())
        self.assertEqual(self.run_cli("release", "one", "--message", "final instruction").returncode, 1)
        release = self.run_cli("release", "one")
        self.assertEqual(release.returncode, 0, release.stderr)
        sent, = self.sends_log.read_text().splitlines()
        body = json.loads(sent)["body"]
        for text in ("first order", "second order"):
            self.assertEqual(body.count(text), 1)
        self.assertLess(body.index("first order"), body.index("second order"))
        self.assertEqual(json.loads(queue.read_text())["held_threads"], ["one"])
        accepted = self.run_cli("hook", "codex", stdin=json.dumps({"prompt": body}), extra_env={"T3CODE_THREAD_ID": "one"})
        self.assertEqual(accepted.stdout, "")
        self.assertEqual(json.loads(queue.read_text())["held_threads"], [])

    def test_stop_during_history_read_keeps_the_message(self) -> None:
        self._add_thread("racing", "codex", "gpt-6.3-astra", "Racing")
        self.stop_during_read("racing", "keep me", {"held": []})
        queue = json.loads((self.state_dir / "queue.json").read_text())
        self.assertEqual(queue["held"][0]["messages"][0]["prompt"], "keep me")

    def stop_during_read(self, thread, prompt, state):
        import errno
        import fcntl
        import time
        from concurrent.futures import ThreadPoolExecutor

        history = self.allow_dir / "history.jsonl"
        history.unlink(missing_ok=True)
        os.mkfifo(history)
        with ThreadPoolExecutor(max_workers=1) as pool:
            hook = pool.submit(self.run_cli, "hook", "codex", stdin=json.dumps({"prompt": prompt}),
                               extra_env={"T3CODE_THREAD_ID": thread})
            while not hook.done():
                try:
                    writer = os.open(history, os.O_WRONLY | os.O_NONBLOCK)
                    break
                except OSError as exc:
                    if exc.errno != errno.ENXIO:
                        raise
                    time.sleep(0.01)
            else:
                self.fail(f"hook exited before reading history: {hook.result()}")
            queue = self.state_dir / "queue.json"
            with os.fdopen(writer, "w"), (self.state_dir / "queue.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                queue.write_text(json.dumps(dict(state, stopped_plans=[{"plan": "codex", "stopped_at": "2026-12-28T06:00:00Z"}])))
            self.assertEqual(json.loads(hook.result().stdout)["decision"], "block")
        history.unlink()

    def test_concurrent_starts(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from time import monotonic

        count = 96
        self._add_thread("burst", "codex", "gpt-6.3-astra", "Burst")
        self._write_history([
            {"at": "2026-12-28T02:00:00Z", "account": "acc-codex", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-codex", "usedPercent": 52, "resetsAt": "2026-12-30T06:00:00Z"},
        ] * 2250)
        for index in range(11_081):
            self._add_run(f"recent-{index}", "burst", "codex", "gpt-6.3-astra",
                          "2026-12-28T04:00:00Z", "2026-12-28T04:00:01Z")
        self.assertEqual(self.run_cli("mark", "burst", "--rank", "5").returncode, 0)
        gate = Barrier(count)

        def start(index):
            gate.wait(timeout=20)
            return self.run_cli("hook", "codex", stdin=json.dumps({"prompt": f"work {index}"}),
                                extra_env={"T3CODE_THREAD_ID": "burst"})

        before = monotonic()
        with ThreadPoolExecutor(max_workers=count) as pool:
            results = list(pool.map(start, range(count)))
        rows = [json.loads(line) for line in (self.state_dir / "log.jsonl").read_text().splitlines()]
        hooks = [row for row in rows if row["action"] == "hook"]
        from collections import Counter
        print(f"starts={count} elapsed={monotonic()-before:.3f}s outcomes={Counter(row['outcome'] for row in hooks)}")
        self.assertEqual(len(hooks), count)
        self.assertTrue(all(result.returncode == 0 for result in results))
        self.assertEqual({row["outcome"] for row in hooks}, {"hold"})
        self.assertTrue(all(json.loads(result.stdout)["decision"] == "block" for result in results))
        held = json.loads((self.state_dir / "queue.json").read_text())["held"]
        self.assertCountEqual([m["prompt"] for h in held for m in h["messages"]], [f"work {i}" for i in range(count)])

    def test_over_pace_holds_in_rank_order_protects_release_nonce_and_acks_notices(self) -> None:
        self._add_thread("t-top", "codex", "gpt-6.3-astra", "Top request")
        self._add_thread("t-mid", "codex", "gpt-6.3-astra", "Mid priority job")
        self._add_thread("t-low", "codex", "gpt-6.3-astra", "Background job")
        self._add_thread("t-unranked", "codex", "gpt-6.3-astra", "Unranked lead")
        self._add_thread("t-agy", "antigravity", "gemini-4-neon", "Roomy lead")
        self._write_history([
            {"at": "2026-12-28T02:00:00Z", "account": "acc-codex", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-codex", "usedPercent": 52, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T02:00:00Z", "account": "acc-agy", "usedPercent": 10, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-agy", "usedPercent": 12, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r1", "t-top", "codex", "gpt-6.3-astra", "2026-12-28T02:00:00Z", "2026-12-28T06:00:00Z")
        self._add_run("r2", "t-mid", "codex", "gpt-6.3-astra", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self._add_run("r3", "t-low", "codex", "gpt-6.3-astra", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self._add_run("r4", "t-agy", "antigravity", "gemini-4-neon", "2026-12-28T02:00:00Z", "2026-12-28T03:00:00Z")

        self.assertEqual(self.run_cli("mark", "t-top", "--rank", "1", "--top").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-mid", "--rank", "3").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-low", "--rank", "5").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-agy", "--rank", "6").returncode, 0)

        # Lowest-ranked chat holds first; mid passes while low is unheld, then holds once low is held.
        h1 = self.run_cli("hook", "codex", stdin=json.dumps({"prompt": "step A"}), extra_env={"T3CODE_THREAD_ID": "t-low"})
        self.assertEqual(json.loads(h1.stdout)["decision"], "block")
        h2 = self.run_cli("hook", "codex", now="2026-12-28T06:05:00Z", stdin=json.dumps({"prompt": "step B"}), extra_env={"T3CODE_THREAD_ID": "t-low"})
        self.assertEqual(json.loads(h2.stdout)["decision"], "block")

        hm = self.run_cli("hook", "codex", now="2026-12-28T06:10:00Z", stdin=json.dumps({"prompt": "mid step"}), extra_env={"T3CODE_THREAD_ID": "t-mid"})
        self.assertEqual(json.loads(hm.stdout)["decision"], "block")

        # Example 2: owner card answer passes immediately even while held.
        h_card = self.run_cli("hook", "codex", now="2026-12-28T06:11:00Z", stdin=json.dumps({"prompt": "Decision answered: go\n(answered by Main)"}), extra_env={"T3CODE_THREAD_ID": "t-low"})
        self.assertEqual(h_card.stdout, "")

        # Now only top-ranked work remains active -> passes and records top-only alert.
        h_top = self.run_cli("hook", "codex", now="2026-12-28T06:12:00Z", stdin=json.dumps({"prompt": "Work on top item"}), extra_env={"T3CODE_THREAD_ID": "t-top"})
        self.assertEqual(h_top.stdout, "")

        # Tick without ack-notices: notices stay pending and repeat until acked.
        t1 = self.run_cli("tick", "--json", now="2026-12-28T06:15:00Z")
        rep1 = json.loads(t1.stdout)
        self.assertEqual(rep1["released"], [])
        self.assertEqual(len(rep1["top_only_alerts"]), 1)
        self.assertEqual(len(rep1["room_offers"]), 1)
        self.assertEqual([u["thread"] for u in rep1["unranked"]], ["t-unranked"])

        t1_retry = self.run_cli("tick", "--json", now="2026-12-28T06:20:00Z")
        self.assertEqual([u["thread"] for u in json.loads(t1_retry.stdout)["unranked"]], ["t-unranked"])

        ack = self.run_cli(
            "ack-notices",
            now="2026-12-28T06:20:01Z",
            stdin=json.dumps({
                "unranked": ["t-unranked"],
                "top_only_plans": rep1["top_only_plans"],
                "room_offer_plans": rep1["room_offer_plans"],
            }),
        )
        self.assertEqual(ack.returncode, 0, ack.stderr)

        # After room opens, highest-ranked held chat (t-mid, rank 3) resumes FIRST, then t-low (rank 5) on next tick.
        t2 = self.run_cli("tick", "--json", now="2026-12-28T08:30:00Z")
        rep2 = json.loads(t2.stdout)
        self.assertEqual(rep2["released"], ["t-mid"])
        self.assertEqual(rep2["unranked"], [])
        sends = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sends[0]["thread"], "t-mid")
        body_mid = sends[0]["body"]
        self.assertIn("[pace-check-release:", body_mid)

        # While t-mid's release run is queued in T3, t-low MUST NOT release yet.
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id="m-mid-rel",
            thread_id="t-mid",
            role="user",
            created_at="2026-12-28T08:30:05Z",
            payload_json=json.dumps({"text": body_mid}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-mid-queued",
            thread_id="t-mid",
            provider_instance_id="codex",
            requested_at="2026-12-28T08:30:06Z",
            completed_at=None,
            status="queued",
            payload_json=json.dumps({"userMessageId": "m-mid-rel"}),
        )
        t3_wait = self.run_cli("tick", "--json", now="2026-12-28T08:35:00Z")
        self.assertEqual(json.loads(t3_wait.stdout)["released"], [])
        # If the queued run is cancelled before starting (no startedAt), tick retries t-mid first in rank order.
        t3_store.update(
            self.t3_home,
            "orchestration_v2_projection_runs",
            "run_id",
            "r-mid-queued",
            completed_at="2026-12-28T08:35:35Z",
            status="cancelled",
        )
        t3_retry_mid = self.run_cli("tick", "--json", now="2026-12-28T08:35:40Z")
        self.assertEqual(json.loads(t3_retry_mid.stdout)["released"], ["t-mid"])
        sends_mid3 = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines() if json.loads(line)["thread"] == "t-mid"]
        self.assertIn("[pace-check-release:", sends_mid3[-1]["body"])
        receipt = self.run_cli("hook", "codex", stdin=json.dumps({"prompt": sends_mid3[-1]["body"]}),
                               extra_env={"T3CODE_THREAD_ID": "t-mid"})
        self.assertEqual(receipt.stdout, "")
        t4 = self.run_cli("tick", "--json", now="2026-12-28T08:40:00Z")
        rep4 = json.loads(t4.stdout)
        self.assertEqual(rep4["released"], ["t-low"])
        sends = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        low_send = [s for s in sends if s["thread"] == "t-low"][0]
        body_low = low_send["body"]
        self.assertIn("held since 2026-12-28T06:00:00Z", body_low)
        self.assertIn("Job: as t-low at 2026-12-28T06:00:00Z\nSeat: as t-low\n", body_low)
        self.assertLess(body_low.index("step A"), body_low.index("step B"))

        queue = self.state_dir / "queue.json"
        for attempt in range(2):
            pending = json.loads(queue.read_text())
            message_id = f"m-low-{attempt}"
            t3_store.add(
                self.t3_home, "orchestration_v2_projection_messages",
                message_id=message_id, thread_id="t-low", role="user",
                created_at="2026-12-28T08:40:01Z", payload_json=json.dumps({"text": body_low}),
            )
            t3_store.add(
                self.t3_home, "orchestration_v2_projection_runs",
                run_id=f"r-low-{attempt}", thread_id="t-low", provider_instance_id="codex",
                requested_at="2026-12-28T08:40:01Z", completed_at="2026-12-28T08:40:02Z",
                status="completed", payload_json=json.dumps({
                    "startedAt": "2026-12-28T08:40:01Z", "userMessageId": message_id,
                }),
            )
            if attempt == 0:
                self.stop_during_read("t-low", body_low, pending)
            else:
                pending["stopped_plans"] = [{"plan": "codex", "stopped_at": "2026-12-28T08:40:01Z"}]
                queue.write_text(json.dumps(pending))
                blocked = self.run_cli("hook", "codex", stdin=json.dumps({"prompt": body_low}),
                                       extra_env={"T3CODE_THREAD_ID": "t-low"})
                self.assertEqual(json.loads(blocked.stdout)["decision"], "block")
            retry = self.run_cli("release-next", "codex", now=f"2026-12-28T08:40:0{3 + attempt}Z")
            self.assertIn("t-low", retry.stdout, retry.stderr)
            resent = json.loads(self.sends_log.read_text().splitlines()[-1])
            self.assertEqual(resent["thread"], "t-low")
            self.assertNotEqual(resent["body"], body_low)
            body_low = resent["body"]
            for text in ("step A", "step B", "[pace-check-release:"):
                self.assertEqual(body_low.count(text), 1, body_low)
            self.assertIn("Job: as t-low at 2026-12-28T06:00:00Z\nSeat: as t-low\n", body_low)
            self.assertLess(body_low.index("step A"), body_low.index("step B"))

        # Exact released message passes and consumes its nonce token.
        h_rel = self.run_cli("hook", "codex", now="2026-12-28T08:40:05Z", stdin=json.dumps({"prompt": body_low}), extra_env={"T3CODE_THREAD_ID": "t-low"})
        self.assertEqual(h_rel.stdout, "")

    def test_claude_oneshot_helper_antigravity_last_user_input_and_scheduled_continuation(self) -> None:
        self._add_thread("t-claude", "claudeAgent", "claude-opus-5-6", "Claude lead")
        self._add_thread("t-agy", "antigravity", "gemini-4-neon", "Agy lead")
        self._write_history([
            {"at": "2026-12-28T02:00:00Z", "account": "acc-claude", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-claude", "usedPercent": 55, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T02:00:00Z", "account": "acc-agy", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-agy", "usedPercent": 55, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r1", "t-claude", "claudeAgent", "claude-opus-5-6", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self._add_run("r2", "t-agy", "antigravity", "gemini-4-neon", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self.assertEqual(self.run_cli("mark", "t-claude", "--rank", "4").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-agy", "--rank", "4").returncode, 0)

        # Normal Claude turn on over-pace plan is blocked; one-shot `claude -p` helper passes immediately.
        fake_ps = _write_fake_bin(self.dir / "fake-ps", 'echo "1 /usr/local/bin/claude -p --model claude-haiku"')
        oneshot = self.run_cli(
            "hook", "claude",
            stdin=json.dumps({"prompt": "judge this diff"}),
            extra_env={"T3CODE_THREAD_ID": "t-claude", "PACE_CHECK_PS": str(fake_ps)},
        )
        self.assertEqual(oneshot.stdout, "")

        real_claude_ps = _write_fake_bin(self.dir / "fake-ps-stream", 'echo "1 /usr/local/bin/claude --input-format stream-json"')
        held_claude = self.run_cli(
            "hook", "claude",
            stdin=json.dumps({"prompt": "continue lead work"}),
            extra_env={"T3CODE_THREAD_ID": "t-claude", "PACE_CHECK_PS": str(real_claude_ps)},
        )
        self.assertEqual(json.loads(held_claude.stdout)["decision"], "block")

        # One-shot `codex exec` helper inheriting parent Claude thread ID passes immediately without queueing on the parent.
        codex_exec_ps = _write_fake_bin(self.dir / "fake-ps-codex-exec", 'echo "1 /usr/local/bin/codex exec --ephemeral"')
        codex_helper = self.run_cli(
            "hook", "codex",
            stdin=json.dumps({"session_id": "ephemeral-1", "prompt": "judge this diff"}),
            extra_env={"T3CODE_THREAD_ID": "t-claude", "PACE_CHECK_PS": str(codex_exec_ps)},
        )
        self.assertEqual(codex_helper.stdout, "")

        # Scheduled continuation into an existing ranked lead thread passes even when a newer ordinary follow-up row exists,
        # because the active run's userMessageId identifies the scheduled alarm.
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id="scheduled-task-message:scheduled-task:abc:1:scheduled",
            thread_id="t-claude",
            role="user",
            created_at="2026-12-28T06:01:00Z",
            payload_json=json.dumps({"text": "Scheduled check", "scheduledTaskId": "scheduled-task:abc", "createdBy": "agent"}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id="m-ordinary-followup",
            thread_id="t-claude",
            role="user",
            created_at="2026-12-28T06:01:02Z",
            payload_json=json.dumps({"text": "Ordinary follow-up", "createdBy": "agent"}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-sched-active",
            thread_id="t-claude",
            provider_instance_id="claudeAgent",
            requested_at="2026-12-28T06:01:03Z",
            completed_at=None,
            status="running",
            payload_json=json.dumps({"startedAt": "2026-12-28T06:01:03Z", "userMessageId": "scheduled-task-message:scheduled-task:abc:1:scheduled"}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-ordinary-queued",
            thread_id="t-claude",
            provider_instance_id="claudeAgent",
            requested_at="2026-12-28T06:01:04Z",
            completed_at=None,
            status="queued",
            payload_json=json.dumps({"userMessageId": "m-ordinary-followup"}),
        )
        sched = self.run_cli(
            "hook", "claude",
            now="2026-12-28T06:01:05Z",
            stdin=json.dumps({"prompt": "Scheduled check"}),
            extra_env={"T3CODE_THREAD_ID": "t-claude", "PACE_CHECK_PS": str(real_claude_ps)},
        )
        self.assertEqual(sched.stdout, "")

        # Antigravity invocationNum == 1 passes; lastUserInput owner card answer passes even when SQLite lags;
        # held Antigravity output strictly uses {"errorMessage": {"userMessage": "..."}}.
        mid = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 1}), extra_env={"T3CODE_THREAD_ID": "t-agy"})
        self.assertEqual(mid.stdout, "{}")
        card_agy = self.run_cli(
            "hook", "antigravity",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "Decision: yes\n(answered by Main)"}),
            extra_env={"T3CODE_THREAD_ID": "t-agy"},
        )
        self.assertEqual(card_agy.stdout, "{}")
        # Antigravity reactive wakeup (background task / server restart) has last transcript step != USER_INPUT,
        # even when that trailing line exceeds 512 KB (e.g. a screenshot or huge tool output): must pass cleanly.
        transcript = self.dir / "agy-transcript.jsonl"
        transcript.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "Earlier prompt"}) + "\n"
            + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "x" * 600_000}) + "\n",
            encoding="utf-8",
        )
        reactive = self.run_cli(
            "hook", "antigravity",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "Earlier prompt", "transcriptPath": str(transcript)}),
            extra_env={"T3CODE_THREAD_ID": "t-agy"},
        )
        self.assertEqual(reactive.stdout, "{}")
        # Unreadable / missing transcriptPath fails open on Antigravity (never risks a loop).
        missing_tr = self.run_cli(
            "hook", "antigravity",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "Earlier prompt", "transcriptPath": str(self.dir / "missing.jsonl")}),
            extra_env={"T3CODE_THREAD_ID": "t-agy"},
        )
        self.assertEqual(missing_tr.stdout, "{}")
        # Fresh user turn appends USER_INPUT before PreInvocation: held once; retrying the same step_index is deduplicated,
        # while consecutive distinct steps with identical text ("continue", "continue") and ("stop", "continue") are all preserved.
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 2, "type": "USER_INPUT", "content": "continue"}) + "\n")
        held_agy = self.run_cli(
            "hook", "antigravity",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "continue", "transcriptPath": str(transcript)}),
            extra_env={"T3CODE_THREAD_ID": "t-agy"},
        )
        held_agy_json = json.loads(held_agy.stdout)
        self.assertEqual(held_agy_json["terminationBehavior"], "terminate")
        self.assertIsInstance(held_agy_json["injectSteps"][0]["systemMessage"], dict)
        self.assertIn("user_markdown", held_agy_json["injectSteps"][0]["systemMessage"]["metadata"])
        self.assertNotIn("errorMessage", held_agy_json["injectSteps"][0])
        self.assertTrue(held_agy_json["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])
        held_dup = self.run_cli(
            "hook", "antigravity",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "continue", "transcriptPath": str(transcript)}),
            extra_env={"T3CODE_THREAD_ID": "t-agy"},
        )
        self.assertEqual(json.loads(held_dup.stdout)["terminationBehavior"], "terminate")
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 3, "type": "USER_INPUT", "content": "continue"}) + "\n")
        self.run_cli(
            "hook", "antigravity",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "continue", "transcriptPath": str(transcript)}),
            extra_env={"T3CODE_THREAD_ID": "t-agy"},
        )
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 4, "type": "USER_INPUT", "content": "next step"}) + "\n")
        self.run_cli(
            "hook", "antigravity",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "next step", "transcriptPath": str(transcript)}),
            extra_env={"T3CODE_THREAD_ID": "t-agy"},
        )
        q_after = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        agy_held = [h for h in q_after["held"] if h["thread"] == "t-agy"]
        self.assertEqual(len(agy_held), 1)
        self.assertEqual([m["prompt"] for m in agy_held[0]["messages"]], ["continue", "continue", "next step"])

        # Held message with attachments preserves attachment name and disk path in queue.json.
        self._add_thread("t-claude-att", "claudeAgent", "claude-opus-5-6", "Claude att lead")
        self.run_cli("mark", "t-claude-att", "--rank", "30")
        att_dir = self.t3_home / "userdata" / "attachments"
        att_dir.mkdir(parents=True, exist_ok=True)
        att_file = att_dir / "att-img-1.png"
        att_file.write_bytes(b"PNG")
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id="m-att-1",
            thread_id="t-claude-att",
            role="user",
            created_at="2026-12-28T06:02:00Z",
            payload_json=json.dumps({
                "text": "See screenshot",
                "attachments": [{"type": "image", "id": "att-img-1", "name": "shot.png", "mimeType": "image/png"}],
            }),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-att-1",
            thread_id="t-claude-att",
            provider_instance_id="claudeAgent",
            requested_at="2026-12-28T06:02:00Z",
            completed_at=None,
            status="running",
            payload_json=json.dumps({"userMessageId": "m-att-1"}),
        )
        self.run_cli(
            "hook", "claude",
            now="2026-12-28T06:02:01Z",
            stdin=json.dumps({"prompt": "See screenshot"}),
            extra_env={"T3CODE_THREAD_ID": "t-claude-att", "PACE_CHECK_PS": str(real_claude_ps)},
        )
        q_att = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        claude_held = [h for h in q_att["held"] if h["thread"] == "t-claude-att"]
        self.assertEqual(len(claude_held), 1)
        self.assertIn("shot.png", claude_held[0]["messages"][-1]["prompt"])
        self.assertIn(str(att_file), claude_held[0]["messages"][-1]["prompt"])

        # Moving a held chat to a plan that has room (codex is under pace here) lets the follow-up pass
        # immediately and carries the earlier waiting message in additionalContext even if t3 send is down.
        self._write_history([
            {"at": "2026-12-28T02:00:00Z", "account": "acc-agy", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-agy", "usedPercent": 55, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T02:00:00Z", "account": "acc-codex", "usedPercent": 10, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-codex", "usedPercent": 11, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_thread("t-moved", "codex", "gpt-6.3-astra", "Moved lead")
        self.run_cli("mark", "t-moved", "--rank", "25")
        q_cur = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        q_cur["held"].append({
            "thread": "t-moved",
            "plan": "antigravity",
            "harness": "antigravity",
            "held_since": "2026-12-28T05:50:00Z",
            "held_since_ms": 1798437000000,
            "pending_nonce": "",
            "pending_max_seq": 0,
            "pending_sent_ms": 0,
            "messages": [
                {"seq": 100, "ts": "2026-12-28T05:50:00Z", "sender": "agent", "prompt": "earlier stop", "source_id": "ag-step:1"}
            ],
        })
        q_cur["next_seq"] = max(q_cur.get("next_seq", 1), 101)
        (self.state_dir / "queue.json").write_text(json.dumps(q_cur), encoding="utf-8")
        self.fail_flag.write_text("1", encoding="utf-8")
        moved_res = self.run_cli(
            "hook", "codex",
            now="2026-12-28T06:03:00Z",
            stdin=json.dumps({"prompt": "Start on Codex"}),
            extra_env={"T3CODE_THREAD_ID": "t-moved"},
        )
        self.fail_flag.unlink()
        moved_out = json.loads(moved_res.stdout)
        self.assertNotIn("decision", moved_out)
        self.assertIn("earlier stop", moved_out["hookSpecificOutput"]["additionalContext"])
        q_moved = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        self.assertEqual([h for h in q_moved["held"] if h["thread"] == "t-moved"], [])

    def test_off_reports_flush_failure_retries_on_tick_and_leaves_no_stale_tokens_on_reenable(self) -> None:
        self._add_thread("t-agy", "antigravity", "gemini-4-neon", "Agy lead")
        self._write_history([
            {"at": "2026-12-28T02:00:00Z", "account": "acc-agy", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-agy", "usedPercent": 55, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r1", "t-agy", "antigravity", "gemini-4-neon", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self.assertEqual(self.run_cli("mark", "t-agy", "--rank", "4").returncode, 0)
        h = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "work"}), extra_env={"T3CODE_THREAD_ID": "t-agy"})
        self.assertEqual(json.loads(h.stdout)["terminationBehavior"], "terminate")

        # Simulate t3 delivery outage during `pace-check off`: must exit 1 and keep chat queued.
        self.fail_flag.write_text("1", encoding="utf-8")
        off_fail = self.run_cli("off", now="2026-12-28T06:05:00Z")
        self.assertEqual(off_fail.returncode, 1)
        self.assertTrue(self.off_file.is_file())
        q_after_fail = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        self.assertEqual([c["thread"] for c in q_after_fail["held"]], ["t-agy"])

        # Once t3 recovers, watchdog `tick` retries via the same release path while off.
        # Messages remain in queue.held until the receiving hook accepts them.
        self.fail_flag.unlink()
        tick_retry = self.run_cli("tick", "--json", now="2026-12-28T06:10:00Z")
        rep = json.loads(tick_retry.stdout)
        self.assertTrue(rep["off"])
        self.assertEqual(rep["released"], ["t-agy"])
        sends_off = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(sends_off), 1)
        self.assertIn("work", sends_off[0]["body"])
        receipt = self.run_cli("hook", "antigravity", stdin=json.dumps({
            "invocationNum": 0, "lastUserInput": sends_off[0]["body"]}), extra_env={"T3CODE_THREAD_ID": "t-agy"})
        self.assertEqual(receipt.stdout, "{}")
        tick_pruned = self.run_cli("tick", "--json", now="2026-12-28T06:10:30Z")
        self.assertEqual(json.loads(tick_pruned.stdout)["held"], [])

        # Re-enable with `pace-check on`: removes off switch and holds the next over-pace turn.
        self.assertEqual(self.run_cli("on", now="2026-12-28T06:11:00Z").returncode, 0)
        h_again = self.run_cli("hook", "antigravity", now="2026-12-28T06:12:00Z", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "work again"}), extra_env={"T3CODE_THREAD_ID": "t-agy"})
        self.assertEqual(json.loads(h_again.stdout)["terminationBehavior"], "terminate")

        # Pre-launch pending item rank promotes on Turn 1 of a brand-new thread before spending allowance.
        self._add_thread("t-new-item", "antigravity", "gemini-4-neon", "New item lead")
        self.assertEqual(self.run_cli("mark", "item:JOB-99", "--rank", "7", now="2026-12-28T06:15:01Z").returncode, 0)
        h_turn1 = self.run_cli(
            "hook", "antigravity", now="2026-12-28T06:15:02Z",
            stdin=json.dumps({"invocationNum": 0, "lastUserInput": "Seat: Lead\nBoard item: JOB-99\nStart work"}),
            extra_env={"T3CODE_THREAD_ID": "t-new-item"},
        )
        self.assertEqual(json.loads(h_turn1.stdout)["terminationBehavior"], "terminate")
        ranks_after = json.loads((self.state_dir / "ranks.json").read_text(encoding="utf-8"))["entries"]
        self.assertTrue(any(e["thread"] == "t-new-item" and e["rank"] == 7 for e in ranks_after))
        self.assertFalse(any(e["thread"] == "item:JOB-99" for e in ranks_after))

    def test_unreadable_queue_holds_until_repaired_and_wal_codex_lookup_works(self) -> None:
        self._add_thread("t-wal", "codex", "gpt-6.3-astra", "WAL lead")
        self._write_history([
            {"at": "2026-12-28T02:00:00Z", "account": "acc-codex", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-codex", "usedPercent": 55, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r1", "t-wal", "codex", "gpt-6.3-astra", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self.assertEqual(self.run_cli("mark", "t-wal", "--rank", "3").returncode, 0)

        queue = self.state_dir / "queue.json"
        self.assertEqual(self.run_cli("hold", "t-wal").returncode, 0)
        self.run_cli("hook", "codex", stdin='{"prompt":"saved"}', extra_env={"T3CODE_THREAD_ID": "t-wal"})
        expected = json.loads(queue.read_text())
        queue.write_text("{broken json")
        for tid in ("t-wal", "another"):
            result = self.run_cli("hook", "codex", stdin='{"prompt":"hi"}', extra_env={"T3CODE_THREAD_ID": tid})
            self.assertEqual(json.loads(result.stdout)["decision"], "block")
            self.assertIn(str(queue), result.stdout)
            self.assertIn("pace-check repair", result.stdout)
        for tid in ("main-thread-1", "coord-thread-1"):
            self.assertEqual(self.run_cli("hook", "codex", stdin="{}", extra_env={"T3CODE_THREAD_ID": tid}).stdout, "")
        notice, = self.sends_log.read_text().splitlines()
        self.assertEqual(json.loads(notice)["thread"], "coord-thread-1")
        self.assertEqual(self.run_cli("list", "--json").returncode, 1)
        self.assertEqual(self.run_cli("release-next", "codex").returncode, 1)
        self.assertEqual(queue.read_text(), "{broken json")
        self.assertEqual(self.run_cli("repair").returncode, 0)
        self.assertEqual(json.loads(queue.read_text()), expected)
        self.assertEqual(self.run_cli("release", "t-wal").returncode, 0)

        # Live WAL writer: Codex session_id resolves thread_id and holds over-pace turn.
        with t3_store.wal_writer(
            self.t3_home,
            "orchestration_v2_projection_provider_threads",
            thread_id="t-wal",
            driver="codex",
            provider_instance_id="codex",
            updated_at="2026-12-28T05:59:00Z",
            payload_json=json.dumps({"nativeThreadRef": {"nativeId": "sess-wal-42"}}),
        ):
            res = self.run_cli("hook", "codex", stdin=json.dumps({"session_id": "sess-wal-42", "prompt": "Start turn"}), extra_env={"T3CODE_THREAD_ID": ""})
            self.assertEqual(res.returncode, 0)
            self.assertEqual(json.loads(res.stdout)["decision"], "block")

    def test_a_held_google_chat_is_known_in_t3s_shared_process(self) -> None:
        self._add_thread("shared-a", "antigravity", "gemini-4-neon", "Shared A")
        with t3_store.wal_writer(
            self.t3_home, "orchestration_v2_projection_provider_threads", thread_id="shared-a", driver="antigravity", provider_instance_id="antigravity",
            updated_at="2026-12-28T05:59:00Z", payload_json=json.dumps({"nativeThreadRef": {"nativeId": "chat-a"}}),
        ):
            self.assertEqual(self.run_cli("hold", "shared-a").returncode, 0)
            t3 = "/x/userdata/providers/antigravity/a"
            for root, profile, outcomes, says in (("chat-a", t3, ["hold-stopped"], "This chat is held"), ("nobody", t3, ["pass-unknown-chat"], "{}"), ("nobody", "", [], "{}"),
                                                  ("nobody", t3, ["stopped-unknown-chat", "hold-stopped"], "This message was not saved: to clear the stop, run pace-check release-next antigravity, then check pace-check list --json because each plan resumes its highest-ranked eligible chat. Then send it again.")):
                if "stopped-unknown-chat" in outcomes:
                    queue = json.loads((self.state_dir / "queue.json").read_text())
                    (self.state_dir / "queue.json").write_text(json.dumps({**queue, "stopped_plans": [{"plan": "antigravity", "stopped_at": "2026-12-28T05:00:00Z", "reason": "test"}]}))
                self.workflows_log.write_text("")
                log = self.state_dir / "log.jsonl"
                log.write_text("")
                res = self.run_cli("hook", "antigravity", stdin=json.dumps({"conversationId": "a-helper", "rootConversationId": root, "invocationNum": 0, "lastUserInput": "go"}),
                                   extra_env={"T3CODE_THREAD_ID": "", "GEMINI_HOME": profile})
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(json.loads(res.stdout).get("terminationBehavior") == "terminate", "hold-stopped" in outcomes, res.stdout)
                self.assertIn(says, res.stdout)
                rows = [json.loads(line) for line in log.read_text().splitlines()]
                self.assertEqual([(r["outcome"], r.get("thread")) for r in rows], [(outcome, "shared-a" if root == "chat-a" else None) for outcome in outcomes])
                self.assertEqual([{k: v for k, v in r.items() if k != "utc"} for r in map(json.loads, self.workflows_log.read_text().splitlines())],
                                 [google_alerts.STOPPED if outcome.startswith("stopped") else google_alerts.UNKNOWN for outcome in outcomes if "unknown" in outcome])
            res = self.run_cli("hook", "antigravity", stdin=json.dumps({"rootConversationId": "nobody", "invocationNum": 0, "lastUserInput": "[pace-check-release: x] go"}), extra_env={"T3CODE_THREAD_ID": "", "GEMINI_HOME": t3})
            self.assertEqual(json.loads(res.stdout).get("terminationBehavior"), "terminate", "a release queued before the full stop")
            unknown_transcript = self.dir / "unknown.jsonl"
            unknown_transcript.write_text("\n".join(json.dumps({"type": kind, "content": text}) for kind, text in (("USER_INPUT", "<USER_REQUEST>\ngo\n</USER_REQUEST>"), ("PLANNER_RESPONSE", "Waiting."))) + "\n")
            res = self.run_cli("hook", "antigravity", stdin=json.dumps({"rootConversationId": "nobody", "invocationNum": 0, "lastUserInput": "go", "transcriptPath": str(unknown_transcript)}), extra_env={"T3CODE_THREAD_ID": "", "GEMINI_HOME": t3})
            self.assertEqual(json.loads(res.stdout).get("terminationBehavior"), "terminate", "an unidentified chat must not consume a wake without saving a reminder")
            self.assertEqual(self.run_cli("release-next", "antigravity").returncode, 0)
            self.assertEqual(json.loads((self.state_dir / "queue.json").read_text())["stopped_plans"], [])

    def test_manual_reset_overrides_beacon(self) -> None:
        self._write_history([
            {"at": "2026-12-28T06:00:00Z", "account": "acc-codex", "usedPercent": 30, "resetsAt": "2026-12-30T06:00:00Z"},
        ])

        def codex():
            result = self.run_cli("list", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            return next(p for p in json.loads(result.stdout)["paces"] if p["plan"] == "codex")

        (self.allow_dir / "announced.json").write_text(json.dumps({
            "announcedAt": "2026-12-28T05:00:00.000Z", "resetsAt": "2026-12-28T10:00:00.000Z",
        }))
        self.assertAlmostEqual(codex()["hours_to_reset"], 4)
        (self.allow_dir / "expected.json").write_text(json.dumps({
            "codex": {"resetsAt": "2026-12-28T16:00:00Z", "keep": 15},
        }))
        self.assertAlmostEqual(codex()["hours_to_reset"], 10)
        # A stale manual entry from the previous week falls back to the active announced deadline.
        (self.allow_dir / "expected.json").write_text(json.dumps({
            "codex": {"resetsAt": "2026-12-20T16:00:00Z", "keep": 15},
        }))
        self.assertAlmostEqual(codex()["hours_to_reset"], 4)
        # A same-week manual entry that refilled 4 days ago (outside the 3-day pace window) falls back to announced.
        self._write_history([
            {"at": "2026-12-23T12:00:00Z", "account": "acc-codex", "usedPercent": 60, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-24T12:00:00Z", "account": "acc-codex", "usedPercent": 10, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-codex", "usedPercent": 30, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        exp_file = self.allow_dir / "expected.json"
        exp_file.write_text(json.dumps({
            "codex": {"resetsAt": "2026-12-24T10:00:00Z", "keep": 15},
        }))
        os.utime(exp_file, (1798027200, 1798027200))  # 2026-12-23T12:00:00Z
        self.assertAlmostEqual(codex()["hours_to_reset"], 4)

    def test_top_mark_waits_for_explicit_release_and_install_slot_work(self) -> None:
        # Replays the 2026-12-28 17:49-18:24 UTC faults:
        self._add_thread("t-top337", "codex", "gpt-6.3-astra", "AGENT-337 lead")
        self._write_history([
            {"at": "2026-12-28T16:00:00Z", "account": "acc-codex", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T17:48:00Z", "account": "acc-codex", "usedPercent": 58, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r-337", "t-top337", "codex", "gpt-6.3-astra", "2026-12-28T16:00:00Z", "2026-12-28T17:48:00Z")
        self.assertEqual(self.run_cli("mark", "t-top337", "--rank", "2", now="2026-12-28T17:48:00Z").returncode, 0)

        h1 = self.run_cli("hook", "codex", now="2026-12-28T17:49:00Z", stdin=json.dumps({"prompt": "queued msg 1"}), extra_env={"T3CODE_THREAD_ID": "t-top337"})
        self.assertEqual(json.loads(h1.stdout)["decision"], "block")

        m_top = self.run_cli("mark", "t-top337", "--rank", "2", "--top", now="2026-12-28T17:49:17Z")
        self.assertEqual(m_top.returncode, 0)
        self.assertFalse(self.sends_log.exists())
        release = self.run_cli("release", "t-top337", "--message", "one note", now="2026-12-28T17:49:18Z")
        self.assertEqual(release.returncode, 0, release.stderr)
        sends = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(sends), 1)
        self.assertIn("queued msg 1", sends[0]["body"])
        self.assertEqual(sends[0]["body"].count("one note"), 1)

        h2 = self.run_cli("hook", "codex", now="2026-12-28T18:07:03Z", stdin=json.dumps({"prompt": "review arrived"}), extra_env={"T3CODE_THREAD_ID": "t-top337"})
        self.assertEqual(h2.stdout, "")
        queue = self.state_dir / "queue.json"
        self.assertTrue(json.loads(queue.read_text())["held"][0]["pending_nonce"])
        delivered = self.run_cli("hook", "codex", now="2026-12-28T18:07:04Z", stdin=json.dumps({"prompt": sends[0]["body"]}), extra_env={"T3CODE_THREAD_ID": "t-top337"})
        self.assertEqual(delivered.stdout, "")
        self.assertEqual(json.loads(queue.read_text())["held"], [])
        self.assertEqual(sends[0]["body"].count("queued msg 1"), 1)

        # Subsequent messages pass straight through with empty output.
        h3 = self.run_cli("hook", "codex", now="2026-12-28T18:07:10Z", stdin=json.dumps({"prompt": "merge notice"}), extra_env={"T3CODE_THREAD_ID": "t-top337"})
        self.assertEqual(h3.stdout, "")

        # 2) Antigravity hold uses systemMessage (not errorMessage) and a queueHeld=true release in T3
        # is immediately cleared on pace-check release instead of returning "release already in flight".
        self._add_thread("t-agy608", "antigravity", "gemini-4-neon", "Agy lead 608")
        self._write_history([
            {"at": "2026-12-28T16:00:00Z", "account": "acc-agy", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T18:20:00Z", "account": "acc-agy", "usedPercent": 58, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r-agy-hist", "t-agy608", "antigravity", "gemini-4-neon", "2026-12-28T16:00:00Z", "2026-12-28T18:20:00Z")
        self.assertEqual(self.run_cli("mark", "t-agy608", "--rank", "3", now="2026-12-28T18:20:00Z").returncode, 0)
        h_agy = self.run_cli("hook", "antigravity", now="2026-12-28T18:21:00Z", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "important work"}), extra_env={"T3CODE_THREAD_ID": "t-agy608"})
        h_agy_out = json.loads(h_agy.stdout)
        self.assertEqual(h_agy_out["terminationBehavior"], "terminate")
        self.assertIn("systemMessage", h_agy_out["injectSteps"][0])
        self.assertNotIn("errorMessage", h_agy_out["injectSteps"][0])

        # First release creates a T3 run that ends up queueHeld=true (stranded behind a failed run).
        self.assertEqual(self.run_cli("release", "t-agy608", now="2026-12-28T18:21:57Z").returncode, 0)
        sends_agy = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        first_rel_body = sends_agy[-1]["body"]
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id="m-rel-609",
            thread_id="t-agy608",
            role="user",
            created_at="2026-12-28T18:21:57Z",
            payload_json=json.dumps({"text": first_rel_body}),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_runs",
            run_id="r-rel-609",
            thread_id="t-agy608",
            provider_instance_id="antigravity",
            requested_at="2026-12-28T18:21:57Z",
            completed_at=None,
            status="queued",
            payload_json=json.dumps({"userMessageId": "m-rel-609", "queueHeld": True, "explicitQueue": True}),
        )
        # Immediate retry (only 5s later, well inside 60s window) must NOT fail with "release already in flight".
        rel_retry = self.run_cli("release", "t-agy608", now="2026-12-28T18:22:02Z")
        self.assertEqual(rel_retry.returncode, 0, rel_retry.stderr)

        # 3) A lower-ranked held chat on a roomy plan waits behind a higher-ranked held chat on that plan.
        self._write_history([
            {"at": "2026-12-28T16:00:00Z", "account": "acc-codex", "usedPercent": 10, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T18:22:00Z", "account": "acc-codex", "usedPercent": 11, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_thread("t-high-wait", "codex", "gpt-6.3-astra", "High waiting lead")
        self._add_thread("t-low-wait", "codex", "gpt-6.3-astra", "Low waiting lead")
        self.assertEqual(self.run_cli("mark", "t-high-wait", "--rank", "3", now="2026-12-28T18:22:10Z").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-low-wait", "--rank", "9", now="2026-12-28T18:22:10Z").returncode, 0)
        q_rank = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        q_rank["held"].extend([
            {
                "thread": "t-high-wait", "plan": "codex", "harness": "codex",
                "held_since": "2026-12-28T18:10:00Z", "held_since_ms": 1798481400000,
                "pending_nonce": "", "pending_max_seq": 0, "pending_sent_ms": 0,
                "messages": [{"seq": 201, "ts": "2026-12-28T18:10:00Z", "sender": "agent", "prompt": "high task", "source_id": "msg:h1"}],
            },
            {
                "thread": "t-low-wait", "plan": "codex", "harness": "codex",
                "held_since": "2026-12-28T18:10:00Z", "held_since_ms": 1798481400000,
                "pending_nonce": "", "pending_max_seq": 0, "pending_sent_ms": 0,
                "messages": [{"seq": 202, "ts": "2026-12-28T18:10:00Z", "sender": "agent", "prompt": "low task", "source_id": "msg:l1"}],
            },
        ])
        q_rank["next_seq"] = max(q_rank.get("next_seq", 1), 203)
        (self.state_dir / "queue.json").write_text(json.dumps(q_rank), encoding="utf-8")
        h_low = self.run_cli(
            "hook", "codex", now="2026-12-28T18:22:15Z",
            stdin=json.dumps({"prompt": "low follow-up"}),
            extra_env={"T3CODE_THREAD_ID": "t-low-wait"},
        )
        self.assertEqual(json.loads(h_low.stdout)["decision"], "block")

    def test_refill_requires_completed_stop(self) -> None:
        _write_fake_bin(self.dir / "sleep", 'test "$1" = 120 && touch "$HOME/waited"')
        env = {"PATH": str(self.dir) + os.pathsep + os.environ["PATH"]}
        result = self.run_cli("push-watch", "codex", extra_env=env)
        self.assertNotEqual(result.returncode, 0, "accepted message alone is not a stop")
        self.assertTrue((self.dir / "waited").exists())
        self.assertIn("stop-unconfirmed", (self.state_dir / "log.jsonl").read_text())

        holds = json.loads((self.state_dir / "queue.json").read_text())["stopped_plans"]
        self.assertEqual([h["plan"] for h in holds], ["codex"])
        send, reminder = map(json.loads, self.sends_log.read_text().splitlines())
        self.assertEqual(send, reminder)
        self.assertEqual(send["thread"], "coord-thread-1")
        self.assertIn("URGENT: STOP codex", send["body"])
        self.assertIn("\nJob: as coord-thread-1 at ", send["body"])
        self.assertTrue(send["body"].endswith("\nSeat: as coord-thread-1"))
        self._add_thread("watch-lead", "codex", "gpt-6.3-astra", "Held lead")
        blocked = self.run_cli("hook", "codex", stdin=json.dumps({"prompt": "Continue"}),
                               extra_env={"T3CODE_THREAD_ID": "watch-lead"})
        self.assertEqual(json.loads(blocked.stdout)["decision"], "block")

    def test_failed_coordinator_turn_gets_one_immediate_reminder(self) -> None:
        _write_fake_bin(self.dir / "sleep", 'test "$1" = 120')
        result = self.run_cli("push-watch", "codex", extra_env={
            "PATH": str(self.dir) + os.pathsep + os.environ["PATH"], "FAIL_FIRST_TURN": "1",
        })
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.sends_log.read_text().splitlines()), 2)
        self.assertIn("stop-unconfirmed", (self.state_dir / "log.jsonl").read_text())

    def test_release_or_replacement_cancels_refill_reminder(self) -> None:
        _write_fake_bin(self.dir / "sleep", 'test "$1" = 120')
        for action in ("release", "replace"):
            with self.subTest(action=action):
                self.sends_log.unlink(missing_ok=True)
                Path(str(self.sends_log) + ".sample").unlink(missing_ok=True)
                result = self.run_cli("push-watch", "codex", extra_env={
                    "PATH": str(self.dir) + os.pathsep + os.environ["PATH"], "CHANGE_HOLD": action,
                })
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(self.sends_log.read_text().splitlines()), 1)
                last = (self.state_dir / "log.jsonl").read_text().splitlines()[-1]
                self.assertEqual(json.loads(last)["outcome"], "stop-unconfirmed")

    def test_refill_without_coordinator_still_holds(self) -> None:
        self.assertEqual(self.run_cli("push-watch", "--help").returncode, 0)
        _write_fake_bin(self.dir / "sleep", 'test "$1" = 120')
        env = {"PATH": str(self.dir) + os.pathsep + os.environ["PATH"],
               "PACE_CHECK_COORD_FILE": str(self.dir / "missing"), "AGENT_COORDINATOR_THREAD_ID": ""}
        self.assertEqual(self.run_cli("push-watch", "codex", extra_env=env).returncode, 1)
        self.assertIn("codex", (self.state_dir / "queue.json").read_text())
        self.assertIn("Missing Coordinator thread", (self.state_dir / "log.jsonl").read_text())

    def test_stop_release_next_off_cli(self) -> None:
        self.protected_chats()
        # 1) Set up Coordinator, two Codex leads (rank 1 and rank 5), and two Antigravity leads (rank 1 and rank 5).
        self._add_thread("t-coord", "antigravity", "gemini-4-neon", "Coordinator", seat="Coordinator")
        self._add_thread("t-cx-hi", "codex", "gpt-6.3-astra", "Codex high")
        self._add_thread("t-cx-lo", "codex", "gpt-6.3-astra", "Codex low")
        self._add_thread("t-ag-top", "antigravity", "gemini-4-neon", "Agy top")
        self._add_thread("t-ag-hi", "antigravity", "gemini-4-neon", "Agy high")
        self._add_thread("t-ag-lo", "antigravity", "gemini-4-neon", "Agy low")
        self._write_history([
            {"at": "2026-12-28T02:00:00Z", "account": "acc-codex", "usedPercent": 10, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-codex", "usedPercent": 11, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T02:00:00Z", "account": "acc-agy", "usedPercent": 40, "resetsAt": "2026-12-30T06:00:00Z"},
            {"at": "2026-12-28T06:00:00Z", "account": "acc-agy", "usedPercent": 55, "resetsAt": "2026-12-30T06:00:00Z"},
        ])
        self._add_run("r-ag-0", "t-ag-top", "antigravity", "gemini-4-neon", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self._add_run("r-ag-1", "t-ag-hi", "antigravity", "gemini-4-neon", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self._add_run("r-ag-2", "t-ag-lo", "antigravity", "gemini-4-neon", "2026-12-28T04:00:00Z", "2026-12-28T06:00:00Z")
        self.assertEqual(self.run_cli("mark", "t-cx-hi", "--rank", "1").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-cx-lo", "--rank", "5").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-ag-top", "--rank", "1").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-ag-hi", "--rank", "2").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-ag-lo", "--rank", "5").returncode, 0)

        # 2) `stop codex` without T3_ACP_MCP_NODE fails closed (exit 1) while STILL persisting stopped_plans
        stop_no_mcp = self.run_cli("stop", "codex", extra_env={"T3_ACP_MCP_NODE": ""})
        self.assertEqual(stop_no_mcp.returncode, 1)
        self.assertIn("chats not stopped", stop_no_mcp.stderr)
        q_stopped = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        self.assertEqual([sp["plan"] for sp in q_stopped["stopped_plans"]], ["codex"])
        self.assertIn("Programs outside T3 were not stopped", stop_no_mcp.stderr)

        # 3) Stateful fake T3_ACP_MCP_NODE covering:
        #    - complete snapshots before and after interrupts
        #    - local lead + local delegated helper (`t3_thread_interrupt` with `stop=false`, never `task_cancel`)
        #    - waiting `run-and-wake` scope stopped via `systemctl --user stop`

        mcp_state = self.dir / "mcp-state.json"
        mcp_state.write_text(json.dumps({
            "local_threads": [
                {"threadId": "t-cx-hi", "providerInstanceId": "codex", "model": "gpt-6.3-astra"},
                {"threadId": "thread:delegated-task:helper-1", "providerInstanceId": "codex", "model": "gpt-6.3-astra"},
            ],
            "refuse_thread": "",
        }), encoding="utf-8")
        mcp_log = self.dir / "mcp-calls.jsonl"
        mcp_script = self.dir / "fake_mcp.py"
        mcp_script.write_text(
            "import json, sys\n"
            f"log_path = {json.dumps(str(mcp_log))}\n"
            f"state_path = {json.dumps(str(mcp_state))}\n"
            "args = sys.argv[1:]\n"
            "idx = args.index('acp-mcp-call')\n"
            "tool = args[idx + 1]\n"
            "payload = json.loads(args[idx + 2])\n"
            "open(log_path, 'a').write(json.dumps({'tool': tool, 'payload': payload}) + '\\n')\n"
            "st = json.loads(open(state_path).read())\n"
            "assert not payload.get('environmentId')\n"
            "if tool == 't3_thread_list':\n"
            "    assert 'cursor' not in payload\n"
            "    out = {'threads': st['local_threads']}\n"
            "    print(json.dumps({'structuredContent': out}))\n"
            "elif tool == 't3_thread_interrupt':\n"
            "    tid = payload['threadId']\n"
            "    if st.get('refuse_thread') == tid:\n"
            "        if st.get('refuse_once'):\n"
            "            st['refuse_thread'] = ''\n"
            "            open(state_path, 'w').write(json.dumps(st))\n"
            "        print(json.dumps({'isError': True, 'content': [{'type': 'text', 'text': 'refused'}]}))\n"
            "    else:\n"
            "        st['local_threads'] = [t for t in st['local_threads'] if t['threadId'] != tid]\n"
            "        open(state_path, 'w').write(json.dumps(st))\n"
            "        print(json.dumps({'structuredContent': {'ok': True}}))\n"
            "else:\n"
            "    print(json.dumps({'structuredContent': {'ok': True}}))\n",
            encoding="utf-8",
        )
        fake_mcp = _write_fake_bin(self.dir / "fake-mcp", f'exec "{sys.executable}" "{mcp_script}" "$@"')
        # Fake systemctl + run-and-wake log to prove waiting run-and-wake scopes for stopped threads are stopped.
        fake_bin_dir = self.dir / "fake-bin"
        fake_bin_dir.mkdir(exist_ok=True)
        systemctl_log = self.dir / "systemctl.log"
        _write_fake_bin(
            fake_bin_dir / "systemctl",
            f'if [ "$2" = "list-units" ] && [ "$3" = "run-and-wake-*.scope" ]; then echo "run-and-wake-test1.scope loaded active running test"; exit 0; fi\n'
            'if [ "$2" = "list-units" ]; then exit 0; fi\n'
            f'echo "$@" >> "{systemctl_log}"\n'
            'exit 0',
        )
        xdg_state = self.dir / "xdg-state"
        (xdg_state / "run-and-wake").mkdir(parents=True, exist_ok=True)
        (xdg_state / "run-and-wake/log.jsonl").write_text(
            json.dumps({"event": "start", "scope": "run-and-wake-test1.scope", "thread": "t-cx-hi"}) + "\n",
            encoding="utf-8",
        )
        stop_ok = self.run_cli(
            "stop", "codex", "--reason", "test stop",
            extra_env={
                "T3_ACP_MCP_NODE": str(fake_mcp),
                "T3CODE_THREAD_ID": "operator",
                "T3_ACP_MCP_ENTRYPOINT": "",
                "XDG_STATE_HOME": str(xdg_state),
                "PATH": f"{fake_bin_dir}:{os.environ.get('PATH', '')}",
            },
        )
        self.assertEqual(stop_ok.returncode, 0, stop_ok.stderr)
        self.assertIn("Stopped codex", stop_ok.stdout)
        self.assertIn("threads=2 queues=0 run_and_wake=1", stop_ok.stdout)
        st_after = json.loads(mcp_state.read_text(encoding="utf-8"))
        self.assertEqual(st_after["local_threads"], [])
        self.assertIn("t-cx-hi", json.loads(self.run_cli("list", "--json").stdout)["stopped_threads"])
        calls = [json.loads(line) for line in mcp_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([c["tool"] for c in calls].count("t3_thread_list"), 2)
        self.assertIn("unscoped", stop_ok.stdout)
        interrupt_calls = [c for c in calls if c["tool"] == "t3_thread_interrupt"]
        self.assertTrue(interrupt_calls and all(c["payload"].get("stop") is False for c in interrupt_calls))
        self.assertFalse(any(c["tool"] in ("task_cancel", "t3_environment_links", "t3_queue") for c in calls))
        self.assertIn("run-and-wake-test1.scope", systemctl_log.read_text(encoding="utf-8"))
        self.assertIn("Programs outside T3 were not stopped", stop_ok.stdout)

        # Tool-level JSON refusal (`isError: true` with exit 0) must fail closed (exit 1) and name the refused thread.
        mcp_state.write_text(json.dumps({
            "local_threads": [{"threadId": "t-cx-refused", "providerInstanceId": "codex", "model": "gpt-6.3-astra"}],
            "refuse_thread": "t-cx-refused",
        }), encoding="utf-8")
        stop_refused = self.run_cli(
            "stop", "codex",
            extra_env={"T3_ACP_MCP_NODE": str(fake_mcp), "T3_ACP_MCP_ENTRYPOINT": ""},
        )
        self.assertEqual(stop_refused.returncode, 1)
        self.assertIn("thread:t-cx-refused", stop_refused.stderr)

        # Lead-spawned helper: interrupt (stop=false) succeeds without ever calling task_cancel.
        helper = "thread:delegated-task:lead-helper"
        mcp_log.unlink(missing_ok=True)
        mcp_state.write_text(json.dumps({
            "local_threads": [{"threadId": helper, "providerInstanceId": "codex"}],
        }))
        helper_ok = self.run_cli("stop", "codex", extra_env={
            "T3_ACP_MCP_NODE": str(fake_mcp), "T3_ACP_MCP_ENTRYPOINT": "",
        })
        self.assertEqual(helper_ok.returncode, 0, helper_ok.stderr)

        # If interrupt fails on a delegated helper, stop fails closed without calling task_cancel (which stops descendants across plans).
        mcp_state.write_text(json.dumps({
            "local_threads": [{"threadId": helper, "providerInstanceId": "codex"}],
            "refuse_thread": helper,
        }))
        helper_refused = self.run_cli("stop", "codex", extra_env={
            "T3_ACP_MCP_NODE": str(fake_mcp), "T3_ACP_MCP_ENTRYPOINT": "",
        })
        self.assertEqual(helper_refused.returncode, 1, helper_refused.stderr)
        self.assertIn(helper, helper_refused.stderr)
        helper_calls = [json.loads(line) for line in mcp_log.read_text(encoding="utf-8").splitlines()]
        self.assertFalse(any(c["tool"] == "task_cancel" for c in helper_calls))

        # 4) While codex is stopped: ordinary turns, routine Coordinator tasks, AND owner card answers are blocked;
        #    Pre-assigned item rank (`item:AGENT-999` rank 1) is promoted even when first turn arrives while stopped.
        self._add_thread("t-cx-new", "codex", "gpt-6.3-astra", "AGENT-999 lead")
        self.assertEqual(self.run_cli("mark", "item:AGENT-999", "--rank", "1").returncode, 0)
        self.assertEqual(self.run_cli("mark", "t-cx-hi", "--rank", "2").returncode, 0)
        h_cx_new = self.run_cli(
            "hook", "codex",
            stdin=json.dumps({"prompt": "Board item: AGENT-999\nStart lead work"}),
            extra_env={"T3CODE_THREAD_ID": "t-cx-new"},
        )
        self.assertEqual(json.loads(h_cx_new.stdout)["decision"], "block")
        h_cx_hi = self.run_cli(
            "hook", "codex",
            stdin=json.dumps({"prompt": "ordinary task"}),
            extra_env={"T3CODE_THREAD_ID": "t-cx-hi"},
        )
        self.assertEqual(json.loads(h_cx_hi.stdout)["decision"], "block")
        h_cx_lo = self.run_cli(
            "hook", "codex",
            stdin=json.dumps({"prompt": '[T3 Code: the agent in T3 thread "t-coord" sent this message, not the user.]\n\nBuild feature X'}),
            extra_env={"T3CODE_THREAD_ID": "t-cx-lo"},
        )
        self.assertEqual(json.loads(h_cx_lo.stdout)["decision"], "block")
        h_card_stopped = self.run_cli(
            "hook", "codex",
            stdin=json.dumps({"prompt": "Yes, go ahead\n(answered by Main)"}),
            extra_env={"T3CODE_THREAD_ID": "t-cx-hi"},
        )
        self.assertEqual(json.loads(h_card_stopped.stdout)["decision"], "block")
        # 5) While codex is stopped, `release` refuses (exit 1) and `mark --top` sends nothing.
        self.assertEqual(self.run_cli("release", "t-cx-hi").returncode, 1)
        mark_top = self.run_cli("mark", "t-cx-hi", "--rank", "2", "--top")
        self.assertEqual(mark_top.returncode, 0)
        self.assertEqual(mark_top.stderr, "")
        self.assertFalse(self.sends_log.exists())

        # 6) Hold two Antigravity chats (lowest first), then `pace-check off`:
        #    codex (stopped) stays untouched, and antigravity releases ONLY rank 2 (t-ag-hi), leaving t-ag-lo queued.
        h_ag_lo = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "ag low work"}), extra_env={"T3CODE_THREAD_ID": "t-ag-lo"})
        h_ag_hi = self.run_cli("hook", "antigravity", stdin=json.dumps({"invocationNum": 0, "lastUserInput": "ag high work"}), extra_env={"T3CODE_THREAD_ID": "t-ag-hi"})
        self.assertEqual(json.loads(h_ag_lo.stdout)["terminationBehavior"], "terminate")
        self.assertEqual(json.loads(h_ag_hi.stdout)["terminationBehavior"], "terminate")
        off_res = self.run_cli("off", now="2026-12-28T06:05:00Z")
        self.assertEqual(off_res.returncode, 0, off_res.stderr)
        sends_after_off = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([s["thread"] for s in sends_after_off], ["t-ag-hi"])
        self.assertEqual(self.run_cli("on").returncode, 0)

        # 7) `release-next codex` clears stopped_plans and releases ONLY t-cx-new (promoted rank 1), leaving t-cx-hi/t-cx-lo queued.
        rel_next = self.run_cli("release-next", "codex", now="2026-12-28T06:06:00Z")
        self.assertEqual(rel_next.returncode, 0, rel_next.stderr)
        self.assertIn("t-cx-new", rel_next.stdout)
        q_final = json.loads((self.state_dir / "queue.json").read_text(encoding="utf-8"))
        self.assertEqual(q_final["stopped_plans"], [])
        sends_final = [json.loads(line) for line in self.sends_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([s["thread"] for s in sends_final], ["t-ag-hi", "t-cx-new"])

        self.assertEqual(self.run_cli("unmark", "t-cx-hi").returncode, 0)
        self.assertEqual(json.loads(self.sends_log.read_text().splitlines()[-1])["thread"], "t-cx-hi")

        _write_fake_bin(fake_bin_dir / "sleep", 'test "$1" = 120 && touch "$HOME/waited"')
        for minute, signal in enumerate(("partial", "", "reset"), 10):
            with self.subTest(signal=signal):
                self.sends_log.unlink(missing_ok=True)
                Path(str(self.sends_log) + ".sample").unlink(missing_ok=True)
                (self.dir / "waited").unlink(missing_ok=True)
                mcp_state.write_text(json.dumps({
                    "local_threads": [{"threadId": "t-cx-hi", "providerInstanceId": "codex", "model": "gpt-6.3-astra"}],
                    "refuse_thread": "t-cx-hi" if signal == "partial" else "", "refuse_once": True,
                }))
                watch = self.run_cli("push-watch", "codex", now=f"2026-12-28T06:{minute}:00Z", extra_env={
                    "T3_ACP_MCP_NODE": str(fake_mcp), "T3_ACP_MCP_ENTRYPOINT": "",
                    "PATH": f"{fake_bin_dir}:{os.environ['PATH']}", "XDG_STATE_HOME": str(xdg_state),
                    "COORD_STOP": str(self._binary), "RESET_ONLY": signal, "BUSY_TURN": str(mcp_state) if signal else "",
                })
                self.assertEqual(watch.returncode, 0, watch.stderr)
                self.assertTrue((self.dir / "waited").exists())
                self.assertEqual(len(self.sends_log.read_text().splitlines()), 2 if signal == "partial" else 1)
                state = json.loads(mcp_state.read_text())
                self.assertEqual(state["local_threads"], [])

    def test_post_reset_hook_passes_light_use_and_holds_concurrent_burst(self) -> None:
        self._add_thread("t-bg", "codex", "gpt-6.3-astra", "Background job")
        self._write_history([
            {"at": "2026-12-31T13:19:00Z", "account": "acc-codex", "usedPercent": 85, "resetsAt": "2027-01-06T01:48:16Z"},
            {"at": "2027-01-01T01:09:00Z", "account": "acc-codex", "usedPercent": 97, "resetsAt": "2027-01-06T01:48:16Z"},
            {"at": "2027-01-01T01:19:00Z", "account": "acc-codex", "usedPercent": 0, "resetsAt": "2027-01-08T01:19:01Z"},
        ])
        self._add_run("r-pre", "t-bg", "codex", "gpt-6.3-astra", "2026-12-31T13:19:00Z", "2026-12-31T23:19:00Z")
        self._add_run("r-light", "t-bg", "codex", "gpt-6.3-astra", "2027-01-01T01:20:00Z", "2027-01-01T01:33:36Z")
        self.assertEqual(self.run_cli("mark", "t-bg", "--rank", "3").returncode, 0)

        h_light = self.run_cli("hook", "codex", now="2027-01-01T01:37:00Z",
                               stdin=json.dumps({"prompt": "light post-reset turn"}),
                               extra_env={"T3CODE_THREAD_ID": "t-bg"})
        self.assertEqual(h_light.returncode, 0, h_light.stderr)
        self.assertEqual(h_light.stdout, "")
        self.assertFalse((self.state_dir / "queue.json").exists() and json.loads((self.state_dir / "queue.json").read_text()).get("held"))

        for i in range(4):
            peer = f"t-peer-{i}"
            self._add_thread(peer, "codex", "gpt-6.3-astra", f"Peer job {i}")
            self._add_run(f"r-burst-{i}", peer, "codex", "gpt-6.3-astra", "2027-01-01T01:38:00Z", "2027-01-01T01:53:00Z")
        h_burst = self.run_cli("hook", "codex", now="2027-01-01T02:00:00Z",
                               stdin=json.dumps({"prompt": "burst post-reset turn"}),
                               extra_env={"T3CODE_THREAD_ID": "t-bg"})
        self.assertEqual(h_burst.returncode, 0, h_burst.stderr)
        self.assertEqual(json.loads(h_burst.stdout)["decision"], "block")
        held = json.loads((self.state_dir / "queue.json").read_text())["held"]
        self.assertEqual([m["prompt"] for h in held for m in h["messages"]], ["burst post-reset turn"])


if __name__ == "__main__":
    unittest.main()
