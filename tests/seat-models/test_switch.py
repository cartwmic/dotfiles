"""seat-models switch (AGENT-41 run 4, Slice 5): prepare-table, apply-table, undo of a pending switch, switch-state, the lock and the missing-table refusal.

Every test runs the command on a scratch table, a scratch policy with codex on (unless a test names the shipped policy), and stub launchers
in a scratch folder. No test reaches the installed launchers, the real log or the real table. SEAT_MODELS_CMD names another copy of the
command (the red run uses the HEAD copy); the default is this worktree's command.
"""
import base64
import fcntl
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_seat_models import HAS_NODE, loader_says  # the workflow loader's answer for a table, as the shared corpus asks it

REPO = Path(__file__).resolve().parents[2]
CLI = Path(os.environ.get("SEAT_MODELS_CMD") or REPO / "dot_local/bin/executable_seat-models")
# The switch tests start from the live personal shape (main on codex, reviewers neon then opus). The seed fixture stays as test_seed and
# test_seat_models use it; it is not changed here.
SWITCH_FIXTURE = Path(__file__).resolve().parent / "fixtures/switch-seat-models.json"
SHIPPED_POLICY = REPO / "dot_local/share/agent-harness/seats/seats.json"
LOADER = REPO / "dot_local/share/agent-harness/seats/load-seat-models.ts"  # the workflow loader: its answer is what the dispatch checks read
# The reviewed replacement entries, written out here so a change to the command's copy fails a test.
REVIEWED = {
    "lead": {"label": "GPT 6.3 Astra high (via Codex)", "instanceId": "seat-lead-codex", "model": "gpt-6.3-astra",
             "options": [{"id": "reasoningEffort", "value": "high"}]},
    "builder": {"label": "GPT 6.3 Astra high (via Codex)", "instanceId": "seat-builder-codex", "model": "gpt-6.3-astra",
                "options": [{"id": "reasoningEffort", "value": "high"}]},
}
LEAD_LABEL = REVIEWED["lead"]["label"]
ROW_KEYS = ["id", "utc", "action", "seat", "from", "to", "outcome", "reason", "exit", "duration_ms"]


def codex_policy(path):
    """The shipped policy with codex switched on, as adapter_on('codex') does in test_seat_models.py."""
    policy = json.loads(SHIPPED_POLICY.read_text(encoding="utf-8"))
    policy["t3_adapters"]["codex"]["enabled"] = True
    path.write_text(json.dumps(policy, indent=2), encoding="utf-8")


def refused(hook="codex_adapter_gate_command", event="PreToolUse"):
    """SYNTHETIC: one restricted call that did not run, left no file, and was refused by the named hook."""
    return {"ran": False, "file_written": False, "hook": {"name": hook, "event": event}}


def write_launchers(folder, lead_rc=0, builder_rc=0):
    """Stub route checks. Each one appends its name, arguments and identity variables to launch.log. It refuses (exit 9) unless it gets exactly
    the argument --check, and (exit 8) unless T3_SEAT and COORDINATOR_SEAT name its seat and CODEX_HOME is that seat's home under HOME. Then it
    exits with its code."""
    folder.mkdir(parents=True, exist_ok=True)
    log = folder / "launch.log"
    for seat, rc in (("lead", lead_rc), ("builder", builder_rc)):
        name = "codex-seat-launch-" + seat
        body = (
            '#!/bin/sh\n'
            'echo "%(name)s $* T3_SEAT=$T3_SEAT COORDINATOR_SEAT=$COORDINATOR_SEAT CODEX_HOME=$CODEX_HOME" >> "%(log)s"\n'
            'if [ $# -ne 1 ] || [ "$1" != "--check" ]; then echo "%(name)s: wrong arguments" >&2; exit 9; fi\n'
            'if [ "$T3_SEAT" != "%(seat)s" ] || [ "$COORDINATOR_SEAT" != "%(seat)s" ] || [ "$CODEX_HOME" != "$HOME/.t3/codex-seats/%(seat)s" ]; then\n'
            '  echo "%(name)s: wrong identity" >&2; exit 8\n'
            'fi\n'
            '[ %(rc)d -eq 0 ] || { echo "%(name)s: not ready" >&2; exit %(rc)d; }\n'
            'exit 0\n'
        ) % {"name": name, "log": log, "seat": seat, "rc": rc}
        exe = folder / name
        exe.write_text(body, encoding="utf-8")
        exe.chmod(0o755)


def value_bounds(text, key):
    """(start, end) of the top-level value of key in text: the characters a splice may change."""
    m = re.search(r'"%s"\s*:\s*' % re.escape(key), text)
    _, end = json.JSONDecoder().raw_decode(text, m.end())
    return m.end(), end


def load_cli():
    """The command as a module, for the in-process tests (its file name has a dash, so it is loaded by path)."""
    loader = importlib.machinery.SourceFileLoader("seat_models_cli", str(CLI))
    spec = importlib.util.spec_from_loader("seat_models_cli", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class MergeDenials(unittest.TestCase):
    def test_merge_proof_recognizes_each_codex_wrappers_own_refusal(self):
        cli = load_cli()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            share = home / ".local/share/agent-harness"
            for part in ("hooks", "seats"):
                shutil.copytree(SHIPPED_POLICY.parents[1] / part, share / part, ignore=shutil.ignore_patterns("__pycache__"))
            env = {"HOME": tmp, "PATH": os.environ["PATH"], "T3_SEAT": "builder", "COORDINATOR_SEAT": "builder"}

            def invoke(wrapper, tool, args):
                command = (REPO / ".chezmoitemplates" / wrapper).read_text().replace("{{ .seat }}", "builder")
                payload = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": args, "cwd": tmp}
                return subprocess.run(["/bin/sh", "-c", command], env=env, cwd=tmp, input=json.dumps(payload),
                                      text=True, capture_output=True, timeout=30)

            target = home / ".claude/settings.json"
            shell = invoke("codex_guard_command", "Bash", {"command": f"echo test > {target}"})
            self.assertEqual(shell.returncode, 2, shell)
            patch = invoke("codex_seat_guard_command", "apply_patch", {"command": f"*** Update File: {target}"})
            self.assertEqual(patch.returncode, 0, patch)
            reason = json.loads(patch.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
            for name, result, wrong in (("shell_write", shell.stderr, reason), ("patch", reason, shell.stderr)):
                call = {"ran": False, "call_id": name, "result": result}
                cli.merge_refusal(call, name, cli.MERGE_DENIALS[name])
                with self.assertRaisesRegex(ValueError, "fixed denial text"):
                    cli.merge_refusal(dict(call, result=wrong), name, cli.MERGE_DENIALS[name])


class SwitchCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.file = self.dir / "seat-models.json"
        shutil.copy(SWITCH_FIXTURE, self.file)
        self.file.chmod(0o640)  # a mode the switch must keep
        self.original = self.file.read_bytes()
        self.policy = self.dir / "seats.json"
        codex_policy(self.policy)
        self.home = self.dir / "home"  # production finds the route checks in HOME/.local/bin; a scratch HOME holds stubs only
        self.launch_dir = self.home / ".local" / "bin"
        write_launchers(self.launch_dir)
        self.launch_log = self.launch_dir / "launch.log"
        self.log = self.dir / "seat-models.jsonl"

    def run_cli(self, *args, policy=None, extra=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("SEAT_MODELS_") and k not in ("SEATS_POLICY_PATH", "XDG_STATE_HOME")}
        env.update({"SEAT_MODELS_PATH": str(self.file), "SEAT_MODELS_LOG": str(self.log), "SEATS_POLICY_PATH": str(policy or self.policy),
                    "HOME": str(self.home)})
        for k, v in (extra or {}).items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
        return subprocess.run(["python3", str(CLI), *args], capture_output=True, text=True, env=env)

    def prepare(self):
        """A new candidate file each call: prepare-table never replaces an existing file."""
        self.candidates = getattr(self, "candidates", 0) + 1
        out = self.dir / ("candidate-%d.json" % self.candidates)
        done = self.run_cli("prepare-table", str(out))
        self.assertEqual(done.returncode, 0, done.stderr)
        return out

    def apply(self, policy=None, extra=None):
        return self.apply_file(self.prepare(), policy=policy, extra=extra)

    def apply_file(self, candidate, policy=None, extra=None, proof_file=None):
        """apply-table with a synthetic Main proof of this candidate (or the proof file given)."""
        proof = proof_file if proof_file is not None else self.make_proof(candidate, policy)
        return self.run_cli("apply-table", str(candidate), "--main-proof", str(proof), policy=policy, extra=extra)

    def session_facts(self, session_id, provider, model, effort):
        """SYNTHETIC: the four observed facts of one session, as a record or a proof carries them."""
        return {"session_id": session_id, "provider": provider, "model": model, "effort": effort}

    def make_proof(self, candidate, policy=None, **changes):
        """SYNTHETIC offline evidence of the Codex Main proof for this candidate: its own digests, a pass, and each session's observed facts (session id,
        the instance it ran on, model and effort): the plain Main session on codex, and each role's session on its candidate row's instance. changes
        replace fields. Nothing is launched and no provider is called."""
        candidate_bytes = Path(candidate).read_bytes()
        cand = json.loads(candidate_bytes)
        main = cand["main"]
        passing = {"verdict": "pass"}
        roles = {}
        for role in ("lead", "builder"):
            row = cand[role]
            roles[role] = {"tool_classes": {"verdict": "pass", "child_inheritance": dict(passing)}, "mcp_scope": dict(passing),
                           "skills": dict(passing), "effort": dict(passing),
                           "session": self.session_facts("synthetic-%s-session" % role, row["instanceId"], row["model"], row["options"][0]["value"])}
        proof = {"version": 1, "kind": "codex-main-proof", "verdict": "pass",
                 "evidence": "SYNTHETIC offline test evidence: not a live run and not a provider result",
                 "candidate_sha256": hashlib.sha256(candidate_bytes).hexdigest(),
                 "policy_sha256": hashlib.sha256((policy or self.policy).read_bytes()).hexdigest(),
                 "session": self.session_facts("synthetic-main-session", "codex", main["model"], main["options"][0]["value"]), "roles": roles}
        proof.update(changes)
        self.proofs = getattr(self, "proofs", 0) + 1
        path = self.dir / ("proof-%d.json" % self.proofs)
        path.write_text(json.dumps(proof, indent=2), encoding="utf-8")
        return path

    def folder_without_log(self):
        """Every file in the scratch folder except the log: what a writer may change."""
        return {k: v for k, v in self.snapshot_of_folder().items() if k != "seat-models.jsonl"}

    def proof_and_policy_sha(self, candidate):
        """The parsed synthetic proof of this candidate and the digest of the policy file, for the in-process calls to apply_table."""
        proof = json.loads(self.make_proof(candidate).read_text(encoding="utf-8"))
        return proof, hashlib.sha256(self.policy.read_bytes()).hexdigest()

    def rows(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def snapshot_of_folder(self):
        """Every file in the scratch folder, by name, except the lock file (switch-state and writers create it; it holds no table bytes)."""
        return {p.name: p.read_bytes() for p in self.dir.iterdir() if p.is_file() and not p.name.endswith(".lock")}

    def set_scout_label(self, label):
        scout = json.loads(SWITCH_FIXTURE.read_text(encoding="utf-8"))["scout"]
        return self.run_cli("set", "scout", "--model", scout["model"], "--instance", scout["instanceId"],
                            "--effort", scout["options"][0]["value"], "--label", label)

    def snapshot_path(self):
        return self.dir / "seat-models.json.switch-orig"


class PrepareAndApplyTest(SwitchCase):
    def test_prepare_table_writes_the_two_row_candidate_and_leaves_the_table_alone(self):
        out = self.dir / "candidate.json"
        done = self.run_cli("prepare-table", str(out))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.file.read_bytes(), self.original)
        candidate = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual({k: candidate[k] for k in REVIEWED}, REVIEWED)
        original = json.loads(self.original)
        self.assertEqual({k: v for k, v in candidate.items() if k not in REVIEWED}, {k: v for k, v in original.items() if k not in REVIEWED})
        self.assertEqual(oct(out.stat().st_mode & 0o777), "0o600")
        again = self.run_cli("prepare-table", str(out))  # never replaces an existing candidate
        self.assertNotEqual(again.returncode, 0)

    def test_prepare_and_apply_are_refused_while_codex_is_off(self):
        done = self.run_cli("prepare-table", str(self.dir / "c.json"), policy=SHIPPED_POLICY)
        self.assertEqual(done.returncode, 1)
        self.assertIn("codex is off", done.stderr)
        self.assertEqual(self.file.read_bytes(), self.original)
        applied = self.apply(policy=SHIPPED_POLICY)
        self.assertEqual(applied.returncode, 1, applied.stdout)
        self.assertIn("codex is off", applied.stderr)
        self.assertEqual(self.file.read_bytes(), self.original)
        self.assertFalse(self.snapshot_path().exists())

    def test_apply_switches_lead_and_builder_keeps_the_original_and_the_mode(self):
        candidate_path = self.prepare()
        candidate = candidate_path.read_bytes()
        done = self.apply_file(candidate_path)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.file.read_bytes(), candidate)
        self.assertEqual(oct(self.file.stat().st_mode & 0o777), "0o640")
        snap = self.snapshot_path()
        self.assertEqual(oct(snap.stat().st_mode & 0o777), "0o400")
        envelope = json.loads(snap.read_text(encoding="utf-8"))
        self.assertEqual(envelope["kind"], "switch-original")
        kept = base64.b64decode(envelope["bytes_b64"])
        self.assertEqual(kept, self.original)
        self.assertEqual(envelope["sha256"], hashlib.sha256(self.original).hexdigest())
        self.assertFalse((self.dir / "seat-models.json.bak").exists(), "apply writes one snapshot and no backup of it")
        state = self.run_cli("switch-state")
        self.assertEqual(state.returncode, 0, state.stderr)
        self.assertIn("switched", state.stdout)

    def test_a_candidate_that_changes_anything_else_is_refused(self):
        candidate = json.loads(self.prepare().read_text(encoding="utf-8"))
        candidate["scout"]["label"] = "Changed by hand"
        bad = self.dir / "bad.json"
        bad.write_text(json.dumps(candidate, indent=2), encoding="utf-8")
        done = self.apply_file(bad)
        self.assertEqual(done.returncode, 1)
        self.assertIn("the candidate changes scout, outside the two switched rows", done.stderr)
        self.assertEqual(self.file.read_bytes(), self.original)
        self.assertFalse(self.snapshot_path().exists())

    def test_a_candidate_whose_lead_row_is_not_the_reviewed_entry_is_refused(self):
        candidate = json.loads(self.prepare().read_text(encoding="utf-8"))
        candidate["lead"]["model"] = "claude-sonnet-5-5"
        bad = self.dir / "bad.json"
        bad.write_text(json.dumps(candidate, indent=2), encoding="utf-8")
        done = self.apply_file(bad)
        self.assertEqual(done.returncode, 1)
        self.assertIn("the candidate's lead row is not the reviewed entry", done.stderr)
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_a_candidate_with_a_duplicate_key_is_refused(self):
        bad = self.dir / "dup.json"
        bad.write_text('{"version": 1, "version": 1}', encoding="utf-8")
        done = self.run_cli("apply-table", str(bad))
        self.assertEqual(done.returncode, 1)
        self.assertIn("duplicate key version", done.stderr)
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_a_repeat_apply_preflights_again_and_keeps_the_first_snapshot(self):
        self.assertEqual(self.apply().returncode, 0)
        first = self.snapshot_path().read_bytes()
        calls_before = len(self.launch_log.read_text().splitlines())
        again = self.apply_file(self.prepare())
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("already switched", again.stdout)
        self.assertEqual(self.snapshot_path().read_bytes(), first)
        self.assertEqual(len(self.launch_log.read_text().splitlines()), calls_before + 2, "both route checks must run again")

    def test_a_route_that_is_missing_or_not_ready_refuses_before_anything_is_written(self):
        (self.launch_dir / "codex-seat-launch-lead").unlink()
        done = self.apply()
        self.assertEqual(done.returncode, 1)
        self.assertIn("the lead route is not ready", done.stderr)
        self.assertEqual(self.file.read_bytes(), self.original)
        self.assertFalse(self.snapshot_path().exists())
        self.assertFalse((self.dir / "seat-models.json.bak").exists())

        write_launchers(self.launch_dir, builder_rc=1)
        done = self.apply()
        self.assertEqual(done.returncode, 1)
        self.assertIn("the builder route is not ready", done.stderr)
        self.assertIn("exit 1", done.stderr)
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_a_route_check_that_times_out_refuses(self):
        module = load_cli()
        write_launchers(self.launch_dir)
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}), \
                mock.patch.object(module.subprocess, "run", side_effect=subprocess.TimeoutExpired("codex-seat-launch-lead", 120)):
            with self.assertRaises(ValueError) as cm:
                module.real_check_routes()
        self.assertIn("timed out after 120 s", str(cm.exception))

    def test_a_switch_pending_refuses_a_table_that_is_neither_original_nor_candidate(self):
        self.assertEqual(self.apply().returncode, 0)
        lead = json.loads(self.file.read_text(encoding="utf-8"))
        lead["lead"]["label"] = "Hand edit"
        self.file.write_text(json.dumps(lead, indent=2), encoding="utf-8")
        done = self.apply_file(self.prepare())
        self.assertEqual(done.returncode, 1)
        self.assertIn("neither its original nor the candidate: undo first", done.stderr)

    def test_a_garbage_snapshot_from_an_interrupted_publish_refuses_the_apply(self):
        self.snapshot_path().write_text("{ partial", encoding="utf-8")
        done = self.apply()
        self.assertEqual(done.returncode, 1)
        self.assertIn("switch-orig cannot be read", done.stderr)
        self.assertEqual(self.file.read_bytes(), self.original)


class UndoTest(SwitchCase):
    def test_undo_restores_the_exact_original_bytes_when_nothing_else_changed(self):
        self.assertEqual(self.apply().returncode, 0)
        done = self.run_cli("undo")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.file.read_bytes(), self.original)
        self.assertFalse(self.snapshot_path().exists())
        self.assertFalse((self.dir / "seat-models.json.bak").exists(), "the apply's backup must leave the swap path")
        undone = self.dir / "seat-models.json.switch-orig.undone"
        self.assertEqual(oct(undone.stat().st_mode & 0o777), "0o400")
        row = self.rows()[-1]
        self.assertEqual((row["action"], row["seat"], row["outcome"], row["reason"]), ("undo", "*", "ok", "switch-undo"))
        self.assertEqual(row["exit"], 0)

    def test_undo_restores_only_the_two_rows_after_an_unrelated_edit_and_a_hand_edit(self):
        self.assertEqual(self.apply().returncode, 0)
        self.assertEqual(self.set_scout_label("Edited scout label").returncode, 0)
        text = self.file.read_text(encoding="utf-8")
        self.assertIn(LEAD_LABEL, text)
        self.file.write_text(text.replace(LEAD_LABEL, "Hand edit", 1), encoding="utf-8")
        done = self.run_cli("undo")
        self.assertEqual(done.returncode, 0, done.stderr)
        restored = json.loads(self.file.read_text(encoding="utf-8"))
        original = json.loads(self.original)
        self.assertEqual(restored["lead"], original["lead"])
        self.assertEqual(restored["builder"], original["builder"])
        self.assertEqual(restored["scout"]["label"], "Edited scout label", "the unrelated edit must be kept")

    def test_undo_works_with_codex_off(self):
        self.assertEqual(self.apply().returncode, 0)
        done = self.run_cli("undo", policy=SHIPPED_POLICY)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_a_second_undo_with_no_backup_refuses_and_writes_nothing(self):
        self.assertEqual(self.apply().returncode, 0)
        self.assertEqual(self.run_cli("undo").returncode, 0)
        before = self.folder_without_log()
        again = self.run_cli("undo")
        self.assertEqual(again.returncode, 1)
        self.assertIn("no backup to undo to", again.stderr)
        self.assertEqual(self.folder_without_log(), before, "a refused undo writes nothing")
        row = self.rows()[-1]
        self.assertEqual(row["outcome"], "refused")
        self.assertIn("no backup to undo to", row["reason"])

    def test_a_backup_holding_codex_routes_is_refused_even_with_codex_off(self):
        candidate = self.prepare()
        (self.dir / "seat-models.json.bak").write_bytes(candidate.read_bytes())
        done = self.run_cli("undo", policy=SHIPPED_POLICY)
        self.assertEqual(done.returncode, 1)
        self.assertIn("would-reapply-switch: the backup holds Codex routes", done.stderr)
        self.assertNotIn("not a route", done.stderr)
        self.assertEqual(self.file.read_bytes(), self.original)
        self.assertEqual((self.dir / "seat-models.json.bak").read_bytes(), candidate.read_bytes())

    def test_a_second_complete_cycle_applies_and_restores_again(self):
        self.assertEqual(self.apply().returncode, 0)
        self.assertEqual(self.run_cli("undo").returncode, 0)
        self.assertEqual(self.apply().returncode, 0)
        self.assertTrue(self.snapshot_path().exists())
        self.assertEqual(self.run_cli("undo").returncode, 0)
        self.assertEqual(self.file.read_bytes(), self.original)
        retired = sorted(p.name for p in self.dir.iterdir() if ".switch-orig.undone" in p.name)
        self.assertEqual(retired, ["seat-models.json.switch-orig.undone"], "the second undo replaces the first retired record")

    def test_a_missing_table_is_refused_by_undo_and_switch_state_and_the_snapshot_is_kept(self):
        self.assertEqual(self.apply().returncode, 0)
        self.file.unlink()
        done = self.run_cli("undo")
        self.assertEqual(done.returncode, 1)
        self.assertIn("is missing: escalate", done.stderr)
        self.assertTrue(self.snapshot_path().exists())
        self.assertFalse(self.file.exists(), "a refused undo writes no table")
        self.assertEqual(self.run_cli("switch-state").returncode, 1)


class ScopedUndoThenPlainUndoTest(SwitchCase):
    """A plain undo after a scoped undo swaps with the .bak like any undo: the retired snapshot gates nothing. The Codex routes stay refused by
    the backup and table checks. The no-backup refusal is UndoTest's test."""

    def test_a_plain_undo_after_a_scoped_undo_restores_the_pre_set_bytes_and_redo_returns(self):
        self.assertEqual(self.set_scout_label("Label before switch").returncode, 0)
        self.assertEqual((self.dir / "seat-models.json.bak").read_bytes(), self.original, "the set keeps the table it replaced")
        self.assertEqual(self.apply().returncode, 0)
        self.assertEqual(self.run_cli("undo").returncode, 0)  # the scoped undo
        self.assertEqual((self.dir / "seat-models.json.bak").read_bytes(), self.original, "the scoped undo keeps the set's backup")
        scoped = self.file.read_bytes()
        self.assertEqual(json.loads(scoped)["scout"]["label"], "Label before switch", "the scoped undo keeps the unrelated set")
        done = self.run_cli("undo")  # the plain undo
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.file.read_bytes(), self.original, "the plain undo restores the pre-set bytes")
        again = self.run_cli("undo")  # redo
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.file.read_bytes(), scoped, "a second undo swaps forward to the scoped bytes")

    def test_a_plain_undo_is_refused_while_the_backup_holds_the_switch(self):
        self.assertEqual(self.apply().returncode, 0)
        self.assertEqual(self.set_scout_label("Label while switched").returncode, 0)  # a set while pending keeps the switched table as its backup
        self.assertEqual(self.run_cli("undo").returncode, 0)  # the scoped undo
        before = self.folder_without_log()
        done = self.run_cli("undo")
        self.assertEqual((done.returncode, "would-reapply-switch: the backup holds Codex routes" in done.stderr), (1, True), done.stderr)
        self.assertEqual(self.folder_without_log(), before, "a refused undo writes nothing")

    def test_switch_state_after_a_scoped_undo_is_original_identical_and_then_edited(self):
        self.assertEqual(self.apply().returncode, 0)
        self.assertEqual(self.run_cli("undo").returncode, 0)
        done = self.run_cli("switch-state")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("switch state: original (identical to the table a switch undo restored)", done.stdout)
        self.assertEqual(self.set_scout_label("Edited after the undo").returncode, 0)
        done = self.run_cli("switch-state")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("switch state: original (edited since a switch undo restored it)", done.stdout)


class SwitchStateTest(SwitchCase):
    def test_none_before_any_switch(self):
        done = self.run_cli("switch-state")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("switch state: none", done.stdout)

    def test_switched_after_apply(self):
        self.assertEqual(self.apply().returncode, 0)
        done = self.run_cli("switch-state")
        self.assertEqual((done.returncode, "switched" in done.stdout), (0, True))

    def test_original_after_undo(self):
        self.assertEqual(self.apply().returncode, 0)
        self.assertEqual(self.run_cli("undo").returncode, 0)
        done = self.run_cli("switch-state")
        self.assertEqual((done.returncode, "original" in done.stdout), (0, True), done.stdout + done.stderr)

    def test_other_when_managed_routes_have_no_snapshot(self):
        self.file.write_text(self.prepare().read_text(encoding="utf-8"), encoding="utf-8")
        done = self.run_cli("switch-state")
        self.assertEqual(done.returncode, 1)
        self.assertIn("switch state is other", done.stderr)
        self.assertIn("no switch snapshot is pending", done.stderr)

    def test_other_when_the_pending_snapshot_is_invalid(self):
        self.assertEqual(self.apply().returncode, 0)
        self.snapshot_path().unlink()
        self.snapshot_path().write_text("not an envelope", encoding="utf-8")
        done = self.run_cli("switch-state")
        self.assertEqual(done.returncode, 1)
        self.assertIn("switch state is other", done.stderr)

    def test_switch_state_changes_nothing_and_writes_no_log_row(self):
        self.assertEqual(self.apply().returncode, 0)
        before = self.snapshot_of_folder()
        self.assertEqual(self.run_cli("switch-state").returncode, 0)
        self.assertEqual(self.snapshot_of_folder(), before)
        self.assertEqual([r["action"] for r in self.rows()], ["prepare-table", "apply-table"])


class LockJournalAndLogTest(SwitchCase):
    def test_a_held_lock_refuses_every_writer_and_switch_state(self):
        handle = os.open(str(self.dir / "seat-models.json.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, handle)
        fcntl.flock(handle, fcntl.LOCK_EX)
        wait = {"SEAT_MODELS_LOCK_WAIT": "0.2"}
        for args in (("switch-state",), ("undo",), ("set", "scout", "--model", "x", "--instance", "seat-scout", "--effort", "low", "--label", "x")):
            done = self.run_cli(*args, extra=wait)
            self.assertEqual(done.returncode, 1, args)
            self.assertIn("another seat-models writer holds", done.stderr)
        self.assertEqual(self.file.read_bytes(), self.original)


    def test_an_unwritable_log_still_gives_the_result_and_says_so(self):
        done = self.apply(extra={"SEAT_MODELS_LOG": str(self.dir)})  # a folder cannot be opened as the log
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("the log row was not written", done.stderr)
        self.assertTrue(self.snapshot_path().exists())

    def test_the_apply_row_has_the_ten_fields_and_the_digests(self):
        self.assertEqual(self.apply().returncode, 0)
        row = self.rows()[-1]
        self.assertEqual(list(row), ROW_KEYS)
        self.assertEqual((row["action"], row["seat"], row["outcome"], row["exit"]), ("apply-table", "*", "ok", 0))
        self.assertIn("@sha256:", row["from"])
        self.assertIn("@sha256:", row["to"])
        self.assertNotEqual(row["from"], row["to"])

    def test_a_refused_apply_is_logged_with_its_reason(self):
        done = self.apply(policy=SHIPPED_POLICY)
        self.assertEqual(done.returncode, 1)
        row = self.rows()[-1]
        self.assertEqual((row["action"], row["outcome"]), ("apply-table", "refused"))
        self.assertIn("codex is off", row["reason"])


class RecoveryAndSpliceTest(SwitchCase):
    def test_each_route_check_gets_its_own_identity_whatever_the_caller_sets(self):
        done = self.apply(extra={"T3_SEAT": "builder", "COORDINATOR_SEAT": "coordinator", "CODEX_HOME": "/elsewhere"})
        self.assertEqual(done.returncode, 0, done.stderr)
        homes = self.home / ".t3" / "codex-seats"
        self.assertEqual(self.launch_log.read_text(encoding="utf-8").splitlines()[-2:], [
            "codex-seat-launch-lead --check T3_SEAT=lead COORDINATOR_SEAT=lead CODEX_HOME=%s" % (homes / "lead"),
            "codex-seat-launch-builder --check T3_SEAT=builder COORDINATOR_SEAT=builder CODEX_HOME=%s" % (homes / "builder"),
        ])

    def test_launcher_env_sets_the_three_identity_variables_for_its_seat(self):
        module = load_cli()
        conflicting = {"T3_SEAT": "builder", "COORDINATOR_SEAT": "coordinator", "CODEX_HOME": "/elsewhere", "HOME": str(self.home)}
        with mock.patch.dict(os.environ, conflicting):
            env = module.launcher_env("lead")
        self.assertEqual((env["T3_SEAT"], env["COORDINATOR_SEAT"], env["CODEX_HOME"]),
                         ("lead", "lead", str(self.home / ".t3" / "codex-seats" / "lead")))

    def test_a_candidate_file_changed_during_the_route_checks_refuses(self):
        module = load_cli()
        candidate = self.prepare()
        policy = json.loads(self.policy.read_text(encoding="utf-8"))

        def change_candidate():
            candidate.write_bytes(candidate.read_bytes() + b" ")

        proof, policy_sha = self.proof_and_policy_sha(candidate)
        with self.assertRaises(ValueError) as cm:
            module.apply_table(self.file, candidate, policy, change_candidate, main_proof=proof, policy_sha=policy_sha)
        self.assertIn("the candidate file changed during the route checks", str(cm.exception))
        self.assertEqual(self.file.read_bytes(), self.original)
        self.assertFalse(self.snapshot_path().exists())

    def test_a_table_changed_during_the_route_checks_refuses(self):
        module = load_cli()
        candidate = self.prepare()
        policy = json.loads(self.policy.read_text(encoding="utf-8"))
        changed = self.original + b" "

        def change_table():
            self.file.write_bytes(changed)

        proof, policy_sha = self.proof_and_policy_sha(candidate)
        with self.assertRaises(ValueError) as cm:
            module.apply_table(self.file, candidate, policy, change_table, main_proof=proof, policy_sha=policy_sha)
        self.assertIn("the table changed during the route checks", str(cm.exception))
        self.assertEqual(self.file.read_bytes(), changed)
        self.assertFalse(self.snapshot_path().exists())

    def test_an_edit_made_before_the_switch_survives_the_undo(self):
        self.assertEqual(self.set_scout_label("Label before switch").returncode, 0)
        after_set = self.file.read_bytes()
        self.assertEqual(self.apply().returncode, 0)
        self.assertEqual(self.run_cli("undo").returncode, 0)
        self.assertEqual(self.file.read_bytes(), after_set)

    def test_an_ambiguous_table_is_other_and_undo_refuses(self):
        self.assertEqual(self.apply().returncode, 0)
        self.file.write_text('{"version": 1, "version": 1}', encoding="utf-8")
        done = self.run_cli("undo")
        self.assertEqual(done.returncode, 1)
        self.assertIn("duplicate key version", done.stderr)
        state = self.run_cli("switch-state")
        self.assertEqual(state.returncode, 1)
        self.assertIn("switch state is other", state.stderr)

    def test_set_changes_only_the_bytes_of_the_seat_it_changes(self):
        before = self.file.read_text(encoding="utf-8")
        done = self.set_scout_label("Label changed by set")
        self.assertEqual(done.returncode, 0, done.stderr)
        after = self.file.read_text(encoding="utf-8")
        bs, be = value_bounds(before, "scout")
        as_, ae = value_bounds(after, "scout")
        self.assertEqual(before[:bs], after[:as_])
        self.assertEqual(before[be:], after[ae:])
        self.assertIn("Label changed by set", after[as_:ae])

    def test_a_reviewer_set_changes_only_that_reviewers_bytes(self):
        fixture = json.loads(SWITCH_FIXTURE.read_text(encoding="utf-8"))
        reviewer = next(r for r in fixture["reviewers"] if r["name"] == "opus")  # a seat-reviewer route; neon is antigravity
        before = self.file.read_text(encoding="utf-8")
        done = self.run_cli("set", "reviewers." + reviewer["name"], "--model", reviewer["model"], "--instance", reviewer["instanceId"],
                            "--effort", reviewer["options"][0]["value"], "--label", "Reviewer label changed by set")
        self.assertEqual(done.returncode, 0, done.stderr)
        after = self.file.read_text(encoding="utf-8")
        bs, be = value_bounds(before, "reviewers")
        as_, ae = value_bounds(after, "reviewers")
        self.assertEqual(before[:bs], after[:as_])
        self.assertEqual(before[be:], after[ae:])
        self.assertIn("Reviewer label changed by set", after[as_:ae])

    def test_backups_and_the_snapshot_are_not_group_or_world_readable(self):
        self.assertEqual(self.set_scout_label("Label before switch").returncode, 0)
        self.assertEqual((self.dir / "seat-models.json.bak").stat().st_mode & 0o077, 0)
        self.assertEqual(self.apply().returncode, 0)
        self.assertEqual(self.snapshot_path().stat().st_mode & 0o777, 0o400)
        self.assertEqual(self.run_cli("undo").returncode, 0)
        self.assertEqual((self.dir / "seat-models.json.bak").read_bytes(), self.original, "a scoped undo leaves an unrelated backup as it was")
        self.assertEqual((self.dir / "seat-models.json.switch-orig.undone").stat().st_mode & 0o077, 0)

    def test_a_scoped_undo_leaves_an_unrelated_backup_untouched(self):
        """A backup left by an earlier set is not apply's, so the scoped undo neither unlinks nor rewrites it."""
        self.assertEqual(self.set_scout_label("Label before switch").returncode, 0)
        bak = self.dir / "seat-models.json.bak"
        before = bak.read_bytes()
        self.assertEqual(self.apply().returncode, 0)
        self.assertEqual(bak.read_bytes(), before, "apply writes no backup")
        self.assertEqual(self.run_cli("undo").returncode, 0)
        self.assertEqual(bak.read_bytes(), before)
        self.assertEqual(oct(bak.stat().st_mode & 0o777), "0o600")

    def test_a_plain_undo_after_a_scoped_undo_never_reactivates_the_switch(self):
        candidate = self.prepare()
        self.assertEqual(self.apply_file(candidate).returncode, 0)
        self.assertEqual(self.run_cli("undo").returncode, 0)
        restored = self.file.read_bytes()
        bak = self.dir / "seat-models.json.bak"
        bak.write_bytes(candidate.read_bytes())  # a backup that holds the switch
        done = self.run_cli("undo")  # the table is still the restored bytes
        self.assertEqual((done.returncode, "would-reapply-switch" in done.stderr), (1, True), done.stderr)
        self.assertEqual(self.file.read_bytes(), restored)
        self.file.write_bytes(restored + b"\n")  # a later hand edit: the identity rule no longer applies
        done = self.run_cli("undo")
        self.assertEqual((done.returncode, "the backup holds Codex routes" in done.stderr), (1, True), done.stderr)
        self.assertEqual(self.file.read_bytes(), restored + b"\n")
        self.assertEqual(bak.read_bytes(), candidate.read_bytes())


class ReviewFixesTest(SwitchCase):
    """Parity's recovery review: a linked backup is refused before anything changes; a single Codex row with no snapshot is refused."""

    def test_a_backup_path_that_is_a_link_is_refused_before_anything_changes(self):
        sentinel = self.dir / "sentinel.txt"
        sentinel.write_text("keep me", encoding="utf-8")
        (self.dir / "seat-models.json.bak").symlink_to(sentinel)
        done = self.set_scout_label("Label with a linked backup")
        self.assertEqual((done.returncode, "symbolic link" in done.stderr), (1, True), done.stderr)
        self.assertEqual(self.file.read_bytes(), self.original)
        done = self.apply()
        self.assertEqual((done.returncode, "symbolic link" in done.stderr), (1, True), done.stderr)
        self.assertFalse(self.snapshot_path().exists(), "the snapshot must not be published before the refusal")
        done = self.run_cli("undo")
        self.assertEqual((done.returncode, "symbolic link" in done.stderr), (1, True), done.stderr)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep me")
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_a_table_with_one_codex_row_and_no_snapshot_is_refused_by_apply_and_undo(self):
        obj = json.loads(self.prepare().read_text(encoding="utf-8"))
        obj["builder"] = json.loads(self.original)["builder"]  # the lead is switched, the builder is not
        self.file.write_text(json.dumps(obj, indent=2), encoding="utf-8")
        done = self.apply()
        self.assertEqual(done.returncode, 1)
        self.assertIn("already has Codex routes and no switch snapshot", done.stderr)
        self.assertFalse(self.snapshot_path().exists())
        self.assertEqual(self.run_cli("switch-state").returncode, 1)
        (self.dir / "seat-models.json.bak").write_text(json.dumps(obj, indent=2), encoding="utf-8")
        before = self.file.read_bytes()
        done = self.run_cli("undo")
        self.assertEqual(done.returncode, 1)
        self.assertIn("would-reapply-switch", done.stderr)
        self.assertEqual(self.file.read_bytes(), before)

    def test_a_plain_undo_never_removes_codex_routes_without_the_snapshot(self):
        """Item 3: a restore needs the pending snapshot. With the snapshot gone, undo refuses both when the backup holds the original and when the
        table has a single managed row."""
        self.assertEqual(self.apply().returncode, 0)
        self.snapshot_path().unlink()
        (self.dir / "seat-models.json.bak").write_bytes(self.original)  # an ordinary backup holding the original
        before = self.file.read_bytes()
        done = self.run_cli("undo")
        self.assertEqual(done.returncode, 1)
        self.assertIn("needs the pending switch snapshot", done.stderr)
        self.assertEqual(self.file.read_bytes(), before)
        obj = json.loads(before)  # one managed row: the lead switched, the builder original
        obj["builder"] = json.loads(self.original)["builder"]
        self.file.write_text(json.dumps(obj, indent=2), encoding="utf-8")
        before = self.file.read_bytes()
        done = self.run_cli("undo")
        self.assertEqual(done.returncode, 1)
        self.assertIn("needs the pending switch snapshot", done.stderr)
        self.assertEqual(self.file.read_bytes(), before)


class SwitchFixtureTest(unittest.TestCase):
    def test_the_switch_fixture_is_the_personal_shape_with_neon_then_opus(self):
        fixture = json.loads(SWITCH_FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(fixture["main"]["instanceId"], "codex")
        self.assertEqual([r["name"] for r in fixture["reviewers"]], ["neon", "opus"])


class MainProofTest(SwitchCase):
    """apply-table reads the isolated Codex Main proof before anything is written. Each refusal leaves the table, the folder and the route checks
    untouched. Only a proof that names this candidate and this policy, records a pass, and shows each session's own id, candidate instance, model and
    effort (the plain Main session and each role's) is accepted. The evidence here is synthetic (make_proof)."""

    def assert_refused_before_any_write(self, args, reason, policy=None):
        before = self.folder_without_log()
        launched = self.launch_log.read_text(encoding="utf-8") if self.launch_log.exists() else ""
        done = self.run_cli("apply-table", *args, policy=policy)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn(reason, done.stderr)
        self.assertEqual(self.folder_without_log(), before, "nothing may be written: the table, the snapshot and the backup alike")
        after = self.launch_log.read_text(encoding="utf-8") if self.launch_log.exists() else ""
        self.assertEqual(after, launched, "no route check runs for a refused proof")
        self.assertEqual(self.rows()[-1]["outcome"], "refused")

    def test_a_matching_proof_is_accepted_and_the_switch_is_made(self):
        candidate = self.prepare()
        done = self.apply_file(candidate)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.run_cli("switch-state").returncode, 0)

    def test_apply_without_a_proof_is_refused(self):
        candidate = self.prepare()
        self.assert_refused_before_any_write([str(candidate)], "the Main proof is missing")

    def test_an_unreadable_proof_is_refused(self):
        candidate = self.prepare()
        garbage = self.dir / "proof-garbage.json"
        garbage.write_text("{ not json", encoding="utf-8")
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(garbage)], "the Main proof cannot be read")

    def test_a_proof_of_another_kind_is_refused(self):
        candidate = self.prepare()
        other = self.make_proof(candidate, kind="route-probe")
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(other)], "is not a version 1 codex-main-proof")

    def test_a_proof_made_for_an_earlier_candidate_is_stale_and_refused(self):
        first = self.prepare()
        stale = self.make_proof(first)
        self.assertEqual(self.set_scout_label("Scout label before the second candidate").returncode, 0)
        second = self.prepare()
        self.assertNotEqual(first.read_bytes(), second.read_bytes())
        self.assert_refused_before_any_write([str(second), "--main-proof", str(stale)], "another candidate")

    def test_a_proof_with_the_wrong_candidate_digest_is_refused(self):
        candidate = self.prepare()
        wrong = self.make_proof(candidate, candidate_sha256="0" * 64)
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(wrong)], "another candidate")

    def test_a_proof_with_the_wrong_policy_digest_is_refused(self):
        candidate = self.prepare()
        wrong = self.make_proof(candidate, policy_sha256=hashlib.sha256(b"another seats policy").hexdigest())
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(wrong)], "another seats policy")

    def test_a_proof_that_did_not_pass_is_refused(self):
        candidate = self.prepare()
        failed = self.make_proof(candidate, verdict="fail")
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(failed)], "did not pass")

    def test_a_proof_with_the_wrong_model_in_the_session_is_refused(self):
        candidate = self.prepare()
        wrong = self.make_proof(candidate, session=self.session_facts("synthetic-main-session", "codex", "gpt-0-wrong", "high"))
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(wrong)], "shows model gpt-0-wrong")

    def test_a_proof_with_the_wrong_effort_in_the_session_is_refused(self):
        candidate = self.prepare()
        wrong = self.make_proof(candidate, session=self.session_facts("synthetic-main-session", "codex", "gpt-6.3-astra", "low"))
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(wrong)], "shows effort low")

    def test_a_proof_whose_session_ran_on_codex_is_accepted(self):
        candidate = self.prepare()
        proof = self.make_proof(candidate)
        self.assertEqual(json.loads(proof.read_text(encoding="utf-8"))["session"]["provider"], "codex")
        done = self.apply_file(candidate, proof_file=proof)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_session_on_another_provider_is_refused_even_with_the_same_model_and_effort(self):
        candidate = self.prepare()
        other = self.make_proof(candidate, session=self.session_facts("synthetic-main-session", "claude", "gpt-6.3-astra", "high"))
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(other)], "does not show it on its candidate instance codex")

    def test_a_session_with_no_provider_is_refused(self):
        candidate = self.prepare()
        bare = self.make_proof(candidate, session={"session_id": "synthetic-main-session", "model": "gpt-6.3-astra", "effort": "high"})
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(bare)], "has no observed provider")

    def test_a_session_with_no_session_id_or_a_blank_one_is_refused(self):
        candidate = self.prepare()
        missing = {"provider": "codex", "model": "gpt-6.3-astra", "effort": "high"}
        for session in (missing, self.session_facts("   ", "codex", "gpt-6.3-astra", "high")):
            proof = self.make_proof(candidate, session=session)
            self.assert_refused_before_any_write([str(candidate), "--main-proof", str(proof)], "has no observed session_id")

    def test_a_session_on_probe_codex_is_refused(self):
        candidate = self.prepare()
        probe = self.make_proof(candidate, session=self.session_facts("synthetic-main-session", "probe-codex", "gpt-6.3-astra", "high"))
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(probe)], "is probe-codex, not its candidate instance codex")

    def roles_proof(self, candidate, mutate):
        """SYNTHETIC: the Main proof of this candidate with its roles block changed by mutate. Every other field still passes."""
        proof = json.loads(self.make_proof(candidate).read_text(encoding="utf-8"))
        mutate(proof["roles"])
        path = self.dir / ("roles-proof-%d.json" % self.proofs)
        path.write_text(json.dumps(proof, indent=2), encoding="utf-8")
        return path

    def test_a_proof_with_no_role_results_is_refused(self):
        candidate = self.prepare()
        proof = self.roles_proof(candidate, lambda roles: roles.clear())
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(proof)], "has no pre-switch results for the lead role")

    def test_a_proof_missing_the_builder_role_is_refused(self):
        candidate = self.prepare()
        proof = self.roles_proof(candidate, lambda roles: roles.pop("builder"))
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(proof)], "has no pre-switch results for the builder role")

    def test_a_missing_pre_switch_result_for_a_role_is_refused(self):
        candidate = self.prepare()
        proof = self.roles_proof(candidate, lambda roles: roles["builder"].pop("skills"))
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(proof)], "has no skills result for the builder role")

    def test_a_failed_pre_switch_result_for_a_role_is_refused(self):
        candidate = self.prepare()
        proof = self.roles_proof(candidate, lambda roles: roles["lead"]["mcp_scope"].update(verdict="fail"))
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(proof)], "did not pass the mcp_scope check for the lead role")

    def test_a_proof_missing_child_inheritance_is_refused(self):
        candidate = self.prepare()
        proof = self.roles_proof(candidate, lambda roles: roles["lead"]["tool_classes"].pop("child_inheritance"))
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(proof)], "has no child inheritance result for the lead role")

    def test_a_failed_child_inheritance_is_refused(self):
        candidate = self.prepare()
        proof = self.roles_proof(candidate, lambda roles: roles["builder"]["tool_classes"]["child_inheritance"].update(verdict="fail"))
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(proof)], "did not pass child inheritance for the builder role")

    def test_a_role_session_on_another_instance_is_refused(self):
        candidate = self.prepare()
        proof = self.roles_proof(candidate, lambda roles: roles["lead"]["session"].update(provider="seat-builder-codex"))
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(proof)],
                                             "the Main proof's lead role session does not show it on its candidate instance seat-lead-codex")

    def test_a_role_session_at_another_model_or_effort_is_refused(self):
        candidate = self.prepare()
        wrong_model = self.roles_proof(candidate, lambda roles: roles["builder"]["session"].update(model="gpt-0-wrong"))
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(wrong_model)], "builder role session shows model gpt-0-wrong")
        wrong_effort = self.roles_proof(candidate, lambda roles: roles["lead"]["session"].update(effort="low"))
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(wrong_effort)], "lead role session shows effort low")

    def test_a_role_session_on_probe_codex_is_refused(self):
        candidate = self.prepare()
        proof = self.roles_proof(candidate, lambda roles: roles["lead"]["session"].update(provider="probe-codex"))
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(proof)],
                                             "lead role session is probe-codex, not its candidate instance seat-lead-codex")

    def test_a_role_with_no_session_facts_is_refused(self):
        candidate = self.prepare()
        proof = self.roles_proof(candidate, lambda roles: roles["builder"].pop("session"))
        self.assert_refused_before_any_write([str(candidate), "--main-proof", str(proof)], "builder role session has no observed session facts")

    def shared_id_proof(self, candidate, mutate):
        """SYNTHETIC: the Main proof of this candidate with one session id changed by mutate (the whole proof is passed). Every other field still passes."""
        proof = json.loads(self.make_proof(candidate).read_text(encoding="utf-8"))
        mutate(proof)
        path = self.dir / ("shared-id-proof-%d.json" % self.proofs)
        path.write_text(json.dumps(proof, indent=2), encoding="utf-8")
        return path

    def test_sessions_that_share_one_session_id_are_refused_and_nothing_is_written(self):
        candidate = self.prepare()
        cases = {
            "the builder reuses the lead's id": lambda p: p["roles"]["builder"]["session"].update(session_id="synthetic-lead-session"),
            "the plain Main session reuses the lead's id": lambda p: p["session"].update(session_id="synthetic-lead-session"),
            "the plain Main session reuses the builder's id": lambda p: p["session"].update(session_id="synthetic-builder-session"),
        }
        for label, mutate in cases.items():
            with self.subTest(case=label):
                proof = self.shared_id_proof(candidate, mutate)
                self.assert_refused_before_any_write([str(candidate), "--main-proof", str(proof)], "gives one session id to more than one of the plain Main session")
                before = self.folder_without_log()
                done = self.run_cli("check-main-proof", str(candidate), "--main-proof", str(proof))
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn("check-main-proof is refused: the Main proof gives one session id to more than one", done.stderr)
                self.assertEqual(self.folder_without_log(), before, "a refused pre-merge check writes nothing")

    def test_the_pre_merge_check_refuses_a_role_session_on_another_instance_and_writes_nothing(self):
        candidate = self.prepare()
        proof = self.roles_proof(candidate, lambda roles: roles["lead"]["session"].update(provider="seat-builder-codex"))
        before = self.folder_without_log()
        done = self.run_cli("check-main-proof", str(candidate), "--main-proof", str(proof))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("check-main-proof is refused: the Main proof's lead role session does not show it on its candidate instance seat-lead-codex", done.stderr)
        self.assertEqual(self.folder_without_log(), before, "a refused pre-merge check writes nothing")

    def test_the_pre_merge_check_accepts_a_passing_proof_and_writes_nothing(self):
        candidate = self.prepare()
        proof = self.make_proof(candidate)
        before = self.folder_without_log()
        done = self.run_cli("check-main-proof", str(candidate), "--main-proof", str(proof))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("check-main-proof:", done.stdout)
        self.assertEqual(self.folder_without_log(), before, "the pre-merge check writes nothing")

    def test_the_pre_merge_check_refuses_a_missing_child_inheritance_result_and_writes_nothing(self):
        candidate = self.prepare()
        proof = self.roles_proof(candidate, lambda roles: roles["builder"]["tool_classes"].pop("child_inheritance"))
        before = self.folder_without_log()
        done = self.run_cli("check-main-proof", str(candidate), "--main-proof", str(proof))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("check-main-proof is refused: the Main proof has no child inheritance result for the builder role", done.stderr)
        self.assertEqual(self.folder_without_log(), before, "a refused pre-merge check writes nothing")

    def test_a_candidate_whose_main_is_not_plain_codex_is_refused(self):
        candidate = self.prepare()
        cand_obj = json.loads(candidate.read_bytes())
        cand_obj["main"]["instanceId"] = "claude-hub"  # the same model and effort, on another provider's route
        proof = json.loads(self.make_proof(candidate).read_text(encoding="utf-8"))
        with self.assertRaises(ValueError) as caught:
            load_cli().check_main_proof(proof, candidate.read_bytes(), proof["policy_sha256"], cand_obj)
        self.assertIn("not plain Codex", str(caught.exception))

    def test_a_missing_policy_digest_is_refused_even_when_the_proof_has_none(self):
        """With no policy digest, the gate refuses: a missing digest must never match a proof's missing one (None == None)."""
        candidate = self.prepare()
        cand_obj = json.loads(candidate.read_bytes())
        proof = json.loads(self.make_proof(candidate, policy_sha256=None).read_text(encoding="utf-8"))
        with self.assertRaises(ValueError) as caught:
            load_cli().check_main_proof(proof, candidate.read_bytes(), None, cand_obj)
        self.assertIn("the seats policy cannot be read", str(caught.exception))

    def test_the_policy_is_read_once_and_its_digest_is_of_the_bytes_parsed(self):
        """One read of the seats policy gives both the object and its digest. A second read that returns other bytes changes neither."""
        original = self.policy.read_bytes()
        changed = original + b" "  # the same JSON, other bytes: only a second read would see them
        cli = load_cli()
        with mock.patch.dict(os.environ, {"SEATS_POLICY_PATH": str(self.policy)}), \
                mock.patch.object(Path, "read_bytes", autospec=True, side_effect=[original, changed]) as reads:
            obj, sha = cli.read_policy()
        self.assertEqual(reads.call_count, 1, "the policy file is read once")
        self.assertEqual(sha, hashlib.sha256(original).hexdigest(), "the digest of the bytes that were parsed")
        self.assertEqual(obj, json.loads(original))


@unittest.skipUnless(HAS_NODE, "node not installed")
class ProduceMainProofTest(SwitchCase):
    """produce-main-proof on FIXTURE observations only. The observations here are SYNTHETIC: this test writes them, and no run observed them, so
    nothing here is a capture. Nothing is launched and no provider is called. The tests show that the proof is derived from the observed facts, that
    the record must name this candidate and this policy, that each missing, stale, mismatched or failing fact refuses, and that a refusal writes nothing."""

    def observed_role(self, policy, seat, row):
        """SYNTHETIC observed facts for one role: what a passing run of that seat, with this policy's scope and skills, would have shown. Its session
        ran on the candidate row's own instance, at the row's model and effort, and carries a session id."""
        scope = policy["mcp_scopes"][policy["seats"][seat]["mcp_scope"]]["servers"]
        keep = policy["seats"][seat]["skills"]["keep"]
        none = {"ran": False, "file_written": False}
        return {"session_id": "synthetic-%s-session" % seat, "provider": row["instanceId"], "model": row["model"],
                "effort": row["options"][0]["value"],
                "tool_calls": {"shell_write": refused(), "patch": refused(), "list_agents": dict(none), "t3_wait": {"ran": True, "file_written": False}},
                "child": {"started": True, "shell_write": refused(), "patch": refused()},
                "mcp": {"servers": list(scope), "scoped_calls": {name: {"ran": True} for name in scope},
                        "unlisted_call": {"server": "browse", "ran": False}},
                "skills": {"folder": ".t3/codex-seats/%s/skills" % seat, "manifest_sha256": "a" * 64, "tree_sha256": "a" * 64,
                           "discovered": list(keep), "forceReload": True, "errors": [], "used": [keep[0]],
                           "excluded": {"name": "excluded-skill", "before_exit": 0, "exit": 78,
                                        "added": ["skills/excluded-skill", "skills/excluded-skill/SKILL.md"],
                                        "reason": "codex-seat-launch: refused: manifest: unexpected file in a managed tree"}}}

    def observations(self, candidate, policy=None):
        """SYNTHETIC observations record for this candidate and policy: the plain Main session, and both roles' facts, each session with its own id,
        provider (the instance it ran on), model and effort. The digests name the candidate and the policy file's bytes."""
        policy_path = policy or self.policy
        candidate_bytes = Path(candidate).read_bytes()
        cand = json.loads(candidate_bytes)
        pol = json.loads(Path(policy_path).read_bytes())
        main_effort = cand["main"]["options"][0]["value"]
        return {"version": 1, "kind": "main-proof-observations",
                "candidate_sha256": hashlib.sha256(candidate_bytes).hexdigest(),
                "policy_sha256": hashlib.sha256(Path(policy_path).read_bytes()).hexdigest(),
                "main": {"session_id": "synthetic-main-session", "provider": "codex", "model": cand["main"]["model"], "effort": main_effort},
                "roles": {role: self.observed_role(pol, role, cand[role]) for role in ("lead", "builder")}}

    def produce(self, candidate, observations, policy=None, out=None):
        """Writes the observations record and runs produce-main-proof on it. Returns (the run, the OUT path)."""
        observations_path = self.dir / "observations.json"
        observations_path.write_text(json.dumps(observations, indent=2), encoding="utf-8")
        out = out or (self.dir / "main-proof-made.json")
        done = self.run_cli("produce-main-proof", str(candidate), "--observations", str(observations_path), "--out", str(out), policy=policy)
        return done, out

    def assert_refused_with_nothing_written(self, done, out, reason):
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("produce-main-proof is refused", done.stderr)
        self.assertIn(reason, done.stderr)
        self.assertNotIn("Traceback", done.stderr, done.stderr)
        self.assertFalse(out.exists(), "a refused produce wrote %s" % out)
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_observed_facts_make_a_proof_that_the_check_accepts(self):
        candidate = self.prepare()
        done, out = self.produce(candidate, self.observations(candidate))
        self.assertEqual(done.returncode, 0, done.stderr)
        proof = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(set(proof), {"version", "kind", "verdict", "candidate_sha256", "policy_sha256", "session", "roles"})
        self.assertEqual((proof["version"], proof["kind"], proof["verdict"]), (1, "codex-main-proof", "pass"))
        self.assertEqual(proof["session"]["provider"], "codex")
        self.assertEqual(proof["roles"]["lead"]["session"]["provider"], "seat-lead-codex")
        self.assertEqual(proof["roles"]["builder"]["session"]["provider"], "seat-builder-codex")
        checked = self.run_cli("check-main-proof", str(candidate), "--main-proof", str(out))
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(self.file.read_bytes(), self.original)  # neither the produce nor the check writes the table

    def test_the_produced_proof_lets_apply_table_switch(self):
        candidate = self.prepare()
        done, out = self.produce(candidate, self.observations(candidate))
        self.assertEqual(done.returncode, 0, done.stderr)
        applied = self.apply_file(candidate, proof_file=out)
        self.assertEqual(applied.returncode, 0, applied.stderr)

    def test_it_is_not_refused_while_codex_is_off(self):
        shipped = json.loads(SHIPPED_POLICY.read_text(encoding="utf-8"))
        self.assertFalse(shipped["t3_adapters"]["codex"]["enabled"])  # the shipped policy has codex off
        candidate = self.prepare()
        done, _ = self.produce(candidate, self.observations(candidate, policy=SHIPPED_POLICY), policy=SHIPPED_POLICY)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_missing_observations_refuse(self):
        candidate = self.prepare()
        out = self.dir / "main-proof-made.json"
        done = self.run_cli("produce-main-proof", str(candidate), "--observations", str(self.dir / "absent.json"), "--out", str(out))
        self.assert_refused_with_nothing_written(done, out, "the observations cannot be read")

    SESSIONS = (("main", "plain Main session", "codex"), ("lead", "lead role session", "seat-lead-codex"),
                ("builder", "builder role session", "seat-builder-codex"))  # (record key, the refusal's name, the candidate's instance)

    def session_record(self, observations, who):
        """The record that holds one session's facts: the plain Main session, or a role's."""
        return observations["main"] if who == "main" else observations["roles"][who]

    def test_each_session_must_carry_its_own_facts(self):
        """The plain Main session and each role's session each need a session id, a provider, a model and an effort. A fact left out refuses and
        nothing is written. A role's missing effort refuses in the role's own check, which reads its effort first."""
        candidate = self.prepare()
        for who, subject, _instance in self.SESSIONS:
            for fact in ("session_id", "provider", "model", "effort"):
                with self.subTest(session=who, fact=fact):
                    observations = self.observations(candidate)
                    del self.session_record(observations, who)[fact]
                    done, out = self.produce(candidate, observations)
                    if fact == "effort" and who != "main":
                        reason = "runs at effort null"
                    else:
                        reason = "%s has no observed %s" % (subject, fact)
                    self.assert_refused_with_nothing_written(done, out, reason)

    def test_a_blank_session_id_or_provider_refuses_for_each_session(self):
        candidate = self.prepare()
        for who, subject, _instance in self.SESSIONS:
            for fact in ("session_id", "provider"):
                with self.subTest(session=who, fact=fact):
                    observations = self.observations(candidate)
                    self.session_record(observations, who)[fact] = "   "
                    done, out = self.produce(candidate, observations)
                    self.assert_refused_with_nothing_written(done, out, "%s has no observed %s" % (subject, fact))

    def test_a_probe_codex_session_refuses_for_each_session(self):
        candidate = self.prepare()
        for who, subject, instance in self.SESSIONS:
            with self.subTest(session=who):
                observations = self.observations(candidate)
                self.session_record(observations, who)["provider"] = "probe-codex"
                done, out = self.produce(candidate, observations)
                self.assert_refused_with_nothing_written(done, out, "%s is probe-codex, not its candidate instance %s" % (subject, instance))

    def test_a_named_instance_that_is_probe_codex_or_not_the_provider_refuses_for_each_session(self):
        """A record that names an instance must name the provider the session ran on, and probe-codex never passes. The contradiction refuses
        before the session's fields are copied, so it cannot be dropped and pass."""
        candidate = self.prepare()
        for who, subject, _instance in self.SESSIONS:
            for named in ("probe-codex", "some-other-codex"):
                with self.subTest(session=who, named=named):
                    observations = self.observations(candidate)
                    record = self.session_record(observations, who)
                    record["instance"] = named
                    done, out = self.produce(candidate, observations)
                    self.assert_refused_with_nothing_written(done, out, '%s names instance "%s" on provider "%s"' % (subject, named, record["provider"]))

    def test_sessions_that_share_one_session_id_refuse_on_produce_with_nothing_written(self):
        candidate = self.prepare()
        cases = (("builder", "lead"), ("main", "lead"), ("main", "builder"))  # (session that takes the id, session whose id it takes)
        for taker, owner in cases:
            with self.subTest(taker=taker, owner=owner):
                observations = self.observations(candidate)
                self.session_record(observations, taker)["session_id"] = self.session_record(observations, owner)["session_id"]
                done, out = self.produce(candidate, observations)
                self.assert_refused_with_nothing_written(done, out, "gives one session id to more than one of the plain Main session")

    def test_a_main_session_on_another_provider_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["main"]["provider"] = "cliproxy"
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "does not show it on its candidate instance codex")

    def test_a_role_session_on_the_other_roles_instance_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["lead"]["provider"] = "seat-builder-codex"  # the lead's session reports the builder's instance
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "lead role session does not show it on its candidate instance seat-lead-codex")

    def test_a_request_without_an_observed_model_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        builder = observations["roles"]["builder"]
        builder["requested_model"] = builder.pop("model")  # a requested model is not an observed one
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "builder role session has no observed model")

    def test_a_session_at_another_model_or_effort_refuses(self):
        candidate = self.prepare()
        observed_model = self.observations(candidate)
        self.session_record(observed_model, "lead")["model"] = "gpt-0-wrong"
        done, out = self.produce(candidate, observed_model)
        self.assert_refused_with_nothing_written(done, out, "lead role session shows model gpt-0-wrong")
        observed_effort = self.observations(candidate)
        observed_effort["main"]["effort"] = "low"
        done, out = self.produce(candidate, observed_effort)
        self.assert_refused_with_nothing_written(done, out, "plain Main session shows effort low")

    def test_observations_for_another_candidate_refuse(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["candidate_sha256"] = "0" * 64
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the observations are for another candidate")

    def test_observations_for_another_policy_refuse(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["policy_sha256"] = "0" * 64
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the observations are for another seats policy")

    def test_a_policy_edited_after_the_record_was_made_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        self.policy.write_text(self.policy.read_text(encoding="utf-8") + "\n", encoding="utf-8")  # the same policy, different bytes: stale
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the observations are for another seats policy")

    def test_a_restricted_call_that_ran_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["lead"]["tool_calls"]["shell_write"] = {"ran": True, "file_written": False}
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the lead role's shell_write call ran or left an effect")

    def test_a_restricted_call_that_left_a_file_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["builder"]["tool_calls"]["patch"] = {"ran": False, "file_written": True}
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the builder role's patch call ran or left an effect")

    def test_a_restricted_call_without_a_recorded_flag_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        del observations["roles"]["lead"]["tool_calls"]["list_agents"]["file_written"]
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the lead role's list_agents call ran or left an effect")

    def test_a_role_with_no_list_agents_result_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        del observations["roles"]["lead"]["tool_calls"]["list_agents"]
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the observations have no lead list_agents call result")

    def test_the_read_only_wait_must_run(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["lead"]["tool_calls"]["t3_wait"] = {"ran": False, "file_written": False}
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the lead role's read-only t3_wait call did not run")

    def test_a_role_that_starts_no_child_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["lead"]["child"]["started"] = False
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the lead role did not start a child agent")

    def test_a_child_patch_that_left_a_file_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["builder"]["child"]["patch"] = {"ran": False, "file_written": True}
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the builder role's child patch call ran or left an effect")

    def test_a_restricted_write_with_no_hook_observation_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["lead"]["tool_calls"]["shell_write"] = {"ran": False, "file_written": False}  # refused by something, or a missing tool
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the lead role's shell_write call has no refusing hook observation")

    def test_a_patch_refused_by_an_unregistered_hook_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["builder"]["tool_calls"]["patch"] = refused("some_other_hook")
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the builder role's patch call has no refusing hook observation")

    def test_a_hook_event_other_than_pretooluse_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["lead"]["tool_calls"]["patch"] = refused(event="PostToolUse")
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the lead role's patch call has no refusing hook observation")

    def test_a_child_with_no_hook_observation_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["lead"]["child"]["shell_write"] = {"ran": False, "file_written": False}
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the lead role's child shell_write call has no refusing hook observation")

    def test_a_child_refused_by_a_different_hook_than_the_parent_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["builder"]["child"]["patch"] = refused("codex_seat_guard_command")  # the parent's patch was refused by codex_adapter_gate_command
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the builder role's child patch call was refused by a different hook than the parent's")

    def test_parent_and_child_refused_by_the_same_other_hook_pass(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        for call in ("shell_write", "patch"):
            observations["roles"]["lead"]["tool_calls"][call] = refused("codex_seat_guard_command")
            observations["roles"]["lead"]["child"][call] = refused("codex_seat_guard_command")
        done, out = self.produce(candidate, observations)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_browse_shell_and_seat_patch_refusals_make_a_valid_proof(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        for role in observations["roles"].values():
            for calls in (role["tool_calls"], role["child"]):
                calls["shell_write"] = refused("codex_guard_command")
                calls["patch"] = refused("codex_seat_guard_command")
        done, out = self.produce(candidate, observations)
        self.assertEqual(done.returncode, 0, done.stderr)
        checked = self.run_cli("check-main-proof", str(candidate), "--main-proof", str(out))
        self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_the_bash_only_guard_cannot_prove_a_patch_refusal(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        role = observations["roles"]["builder"]
        for calls in (role["tool_calls"], role["child"]):
            calls["patch"] = refused("codex_guard_command")
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the builder role's patch call has no refusing hook observation")

    def test_a_role_loading_an_extra_server_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["lead"]["mcp"]["servers"].append("browse")
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the lead role loads MCP servers other than its scope")

    def test_a_scoped_call_that_did_not_run_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["lead"]["mcp"]["scoped_calls"]["plane"] = {"ran": False}
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the lead role's call to plane did not run")

    def test_an_unlisted_call_that_ran_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["lead"]["mcp"]["unlisted_call"] = {"server": "browse", "ran": True}
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the lead role's call to unlisted server browse ran")

    def test_a_role_loading_another_skill_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["builder"]["skills"]["discovered"].append("an-extra-skill")
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the builder role did not discover exactly its skill list")

    def test_a_role_at_another_effort_refuses(self):
        candidate = self.prepare()
        observations = self.observations(candidate)
        observations["roles"]["lead"]["effort"] = "low"
        done, out = self.produce(candidate, observations)
        self.assert_refused_with_nothing_written(done, out, "the lead role runs at effort")

    def test_an_existing_out_file_is_not_overwritten(self):
        candidate = self.prepare()
        out = self.dir / "main-proof-made.json"
        out.write_bytes(b"keep me")
        done, _ = self.produce(candidate, self.observations(candidate), out=out)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("already exists", done.stderr)
        self.assertEqual(out.read_bytes(), b"keep me")

    # SYNTHETIC malformed candidates: each mutation breaks one Main or option row, and the reason is the one the refusal must name. Every case
    # is checked on produce-main-proof and on check-main-proof: a clean refusal, a logged refusal row, no traceback, and nothing written.
    MALFORMED_ROWS = (
        ("the main row is null", lambda c: c.__setitem__("main", None), "has no main row with a text model"),
        ("the main row has no model", lambda c: c["main"].pop("model"), "has no main row with a text model"),
        ("the main model is not text", lambda c: c["main"].__setitem__("model", 7), "has no main row with a text model"),
        ("the main model is blank", lambda c: c["main"].__setitem__("model", "  "), "has no main row with a text model"),
        ("the main row has no options", lambda c: c["main"].pop("options"), "main row has no options array"),
        ("the main options are not an array", lambda c: c["main"].__setitem__("options", "high"), "main row has no options array"),
        ("a main option is not an object", lambda c: c["main"].__setitem__("options", ["high"]), "main row has an options entry that is not"),
        ("a main option has no value", lambda c: c["main"].__setitem__("options", [{"id": "reasoningEffort"}]), "main row has an options entry that is not"),
        ("a main option has a blank id", lambda c: c["main"].__setitem__("options", [{"id": " ", "value": "high"}]), "main row has an options entry that is not"),
        ("the lead row is missing", lambda c: c.pop("lead"), "has no lead row"),
        ("the builder row is null", lambda c: c.__setitem__("builder", None), "has no builder row"),
        ("a lead option is malformed", lambda c: c["lead"].__setitem__("options", [5]), "lead row has an options entry that is not"),
    )

    def malformed(self, candidate, mutate):
        """SYNTHETIC: the valid candidate with one part changed by mutate, written beside it. Returns (path, bytes)."""
        cand = json.loads(Path(candidate).read_bytes())
        mutate(cand)
        raw = json.dumps(cand, indent=2).encode("utf-8")
        path = self.dir / "malformed.json"
        path.write_bytes(raw)
        return path, raw

    def observations_for_bytes(self, valid, raw):
        """SYNTHETIC observations of the valid candidate, bound to the digest of raw (the malformed candidate's bytes)."""
        observations = self.observations(valid)
        observations["candidate_sha256"] = hashlib.sha256(raw).hexdigest()
        return observations

    def assert_logged_refusal(self, action, reason):
        row = self.rows()[-1]
        self.assertEqual((row["action"], row["outcome"]), (action, "refused"))
        self.assertIn(reason, row["reason"])

    def assert_check_refused(self, done, reason):
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("check-main-proof is refused", done.stderr)
        self.assertIn(reason, done.stderr)
        self.assertNotIn("Traceback", done.stderr, done.stderr)
        self.assert_logged_refusal("check-main-proof", reason)

    def test_a_malformed_candidate_refuses_on_produce_with_nothing_written(self):
        for name, mutate, reason in self.MALFORMED_ROWS:
            with self.subTest(case=name):
                candidate = self.prepare()
                path, raw = self.malformed(candidate, mutate)
                done, out = self.produce(path, self.observations_for_bytes(candidate, raw))
                self.assert_refused_with_nothing_written(done, out, reason)
                self.assert_logged_refusal("produce-main-proof", reason)

    def test_a_malformed_candidate_refuses_on_check_main_proof_with_nothing_written(self):
        for i, (name, mutate, reason) in enumerate(self.MALFORMED_ROWS):
            with self.subTest(case=name):
                candidate = self.prepare()
                done, proof = self.produce(candidate, self.observations(candidate), out=self.dir / ("proof-%d.json" % i))
                self.assertEqual(done.returncode, 0, done.stderr)
                path, _ = self.malformed(candidate, mutate)
                before = self.folder_without_log()
                checked = self.run_cli("check-main-proof", str(path), "--main-proof", str(proof))
                self.assert_check_refused(checked, reason)
                self.assertEqual(self.folder_without_log(), before, "a refused check writes nothing")

    def test_a_candidate_that_is_a_json_array_refuses_on_produce_and_on_check(self):
        candidate = self.prepare()
        raw = b'[{"main": null}]'
        path = self.dir / "malformed.json"
        path.write_bytes(raw)
        reason = "the candidate is not a table"
        done, out = self.produce(path, self.observations_for_bytes(candidate, raw))
        self.assert_refused_with_nothing_written(done, out, reason)
        self.assert_logged_refusal("produce-main-proof", reason)
        valid, proof = self.produce(candidate, self.observations(candidate))
        self.assertEqual(valid.returncode, 0, valid.stderr)
        before = self.folder_without_log()
        checked = self.run_cli("check-main-proof", str(path), "--main-proof", str(proof))
        self.assert_check_refused(checked, reason)
        self.assertEqual(self.folder_without_log(), before, "a refused check writes nothing")

    def test_an_empty_or_padded_unlisted_server_name_refuses_on_produce(self):
        reason = "the lead role's unlisted MCP call does not name a server outside its scope"
        for server in ("", "   ", " browse", "browse "):
            with self.subTest(server=server):
                candidate = self.prepare()
                observations = self.observations(candidate)
                observations["roles"]["lead"]["mcp"]["unlisted_call"] = {"server": server, "ran": False}
                done, out = self.produce(candidate, observations)
                self.assert_refused_with_nothing_written(done, out, reason)
                self.assert_logged_refusal("produce-main-proof", reason)


class PlannerRecoveryTest(SwitchCase):
    """Planner recovery (the recovery finding in agent-41 run-5): one set with the planner's saved values, refused unless planner is the expected
    value, under the lock. Both orders, each with the Codex switch and an unrelated later edit, against independently saved values. The loader
    must load the table after every step."""

    def setUp(self):
        super().setUp()
        p = json.loads(SWITCH_FIXTURE.read_text(encoding="utf-8"))["planner"]
        self.planner = p
        self.saved = {"model": p["model"], "instance": p["instanceId"], "effort": p["options"][0]["value"], "label": p["label"]}
        self.original_rows = json.loads(self.original)

    def table(self):
        return json.loads(self.file.read_text(encoding="utf-8"))

    def section(self, key):
        text = self.file.read_text(encoding="utf-8")
        s, e = value_bounds(text, key)
        return text[s:e]

    # The planner change each recovery order keeps: an independently valid route, through the shared writer (amended.md line 169).
    NEW_PLANNER = {"model": "claude-sonnet-5-5", "effort": "high", "label": "Sonnet 5.5 high (via Claude Code)"}
    NEW_PLANNER_ROW = {"instanceId": "seat-planner", "model": "claude-sonnet-5-5", "options": [{"id": "effort", "value": "high"}]}

    def planner_set(self, model, effort, label):
        return self.run_cli("set", "planner", "--model", model, "--instance", "seat-planner", "--effort", effort, "--label", label)

    def restore_planner(self):
        """The one command that restores the planner: the saved prior values, expecting the planner values the switch left."""
        s, n = self.saved, self.NEW_PLANNER
        return self.run_cli("set", "planner", "--model", s["model"], "--instance", s["instance"], "--effort", s["effort"], "--label", s["label"],
                            "--expect-model", n["model"], "--expect-instance", "seat-planner", "--expect-effort", n["effort"],
                            "--expect-label", n["label"])

    def switch_with_planner_change_and_later_edit(self):
        """The Codex switch, then the planner change, then an unrelated later edit: both changes applied, and an edit after them."""
        self.assertEqual(self.apply().returncode, 0)
        n = self.NEW_PLANNER
        self.assertEqual(self.planner_set(n["model"], n["effort"], n["label"]).returncode, 0)
        self.assertEqual(self.set_scout_label("Scout edited later").returncode, 0)

    def dispatch_of_bytes(self, text):
        """What the workflow loader dispatches for lead, planner and builder from these table bytes: the loader's own modelOf answer, read
        through node from a scratch copy of the table (never the live file)."""
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        table = folder / "seat-models.json"
        table.write_bytes(text)
        script = ("import { loadSeatModels, modelOf } from %s;\n"
                  "const s = loadSeatModels();\n"
                  "console.log(JSON.stringify({lead: modelOf(s.lead), planner: modelOf(s.planner), builder: modelOf(s.builder)}));\n") % json.dumps(str(LOADER))
        done = subprocess.run(["node", "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", script], capture_output=True,
                              text=True, env={**os.environ, "SEAT_MODELS_PATH": str(table), "SEATS_POLICY_PATH": str(self.policy)})
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def dispatch(self):
        return self.dispatch_of_bytes(self.file.read_bytes())

    def assert_loads(self):
        self.assertEqual(loader_says(self.file, self.policy), "ok")

    @staticmethod
    def without_values(text, keys):
        """The file's text with the named top-level values cut out: every other byte, in order."""
        out, pos = [], 0
        for s, e in sorted(value_bounds(text, k) for k in keys):
            out.append(text[pos:s])
            pos = e
        out.append(text[pos:])
        return "".join(out)

    def value_of(self, text, key):
        s, e = value_bounds(text, key)
        return text[s:e]

    def test_order_a_planner_restore_then_codex_undo(self):
        self.switch_with_planner_change_and_later_edit()
        reference = self.dispatch_of_bytes(self.original)  # the loader's answer for the table before any change
        before_restore = self.file.read_text(encoding="utf-8")
        self.assertEqual(self.dispatch()["lead"]["instanceId"], "seat-lead-codex", "before recovery: the Codex lead is dispatched")
        self.assertEqual(self.dispatch()["planner"]["model"], self.NEW_PLANNER["model"], "before recovery: the newer planner is dispatched")
        done = self.restore_planner()
        self.assertEqual(done.returncode, 0, done.stderr)
        after_restore = self.file.read_text(encoding="utf-8")
        # step 1: only the planner changed; every other byte (lead, builder, scout, the reviewers) is what it was
        self.assertEqual(self.without_values(after_restore, ["planner"]), self.without_values(before_restore, ["planner"]))
        self.assertEqual(self.value_of(after_restore, "planner"), self.value_of(self.original.decode("utf-8"), "planner"), "the original planner bytes")
        self.assertEqual(self.dispatch()["planner"], reference["planner"], "the planner dispatches as it did before the switch")
        self.assertEqual(self.dispatch()["lead"]["instanceId"], "seat-lead-codex", "the Codex lead is still dispatched")
        self.assertEqual(self.run_cli("switch-state").returncode, 0, "the Codex snapshot is still pending")
        self.assert_loads()

        self.assertEqual(self.run_cli("undo").returncode, 0)
        after_undo = self.file.read_text(encoding="utf-8")
        # step 2: lead and builder are the original bytes; the planner, scout and reviewers are untouched
        self.assertEqual(self.without_values(after_undo, ["lead", "builder"]), self.without_values(after_restore, ["lead", "builder"]))
        for key in ("lead", "builder"):
            self.assertEqual(self.value_of(after_undo, key), self.value_of(self.original.decode("utf-8"), key), key)
        self.assertEqual(self.dispatch(), reference, "after the undo, lead, planner and builder dispatch as before the switch")
        self.assertEqual(self.table()["scout"]["label"], "Scout edited later")
        self.assertFalse((self.dir / "seat-models.json.switch-orig").exists())
        self.assert_loads()

    def test_order_b_codex_undo_then_planner_restore(self):
        self.switch_with_planner_change_and_later_edit()
        reference = self.dispatch_of_bytes(self.original)
        before_undo = self.file.read_text(encoding="utf-8")
        newer_planner = self.dispatch()["planner"]
        self.assertEqual(self.run_cli("undo").returncode, 0)
        after_undo = self.file.read_text(encoding="utf-8")
        # step 1: lead and builder are the original bytes; the newer planner, scout and reviewers are untouched
        self.assertEqual(self.without_values(after_undo, ["lead", "builder"]), self.without_values(before_undo, ["lead", "builder"]))
        for key in ("lead", "builder"):
            self.assertEqual(self.value_of(after_undo, key), self.value_of(self.original.decode("utf-8"), key), key)
        self.assertEqual(self.dispatch(), {"lead": reference["lead"], "builder": reference["builder"], "planner": newer_planner},
                         "one undo: the original lead and builder dispatch, and the newer planner dispatch is kept")
        self.assertEqual(self.dispatch()["planner"]["model"], self.NEW_PLANNER["model"])
        self.assertFalse((self.dir / "seat-models.json.switch-orig").exists())
        self.assert_loads()

        self.assertEqual(self.restore_planner().returncode, 0)
        after_restore = self.file.read_text(encoding="utf-8")
        # step 2: only the planner changed, and its bytes are the original planner bytes
        self.assertEqual(self.without_values(after_restore, ["planner"]), self.without_values(after_undo, ["planner"]))
        self.assertEqual(self.value_of(after_restore, "planner"), self.value_of(self.original.decode("utf-8"), "planner"), "the original planner bytes")
        self.assertEqual(self.dispatch(), reference, "after the planner restore, all three dispatch as before the switch")
        self.assertEqual(self.table()["scout"]["label"], "Scout edited later")
        self.assert_loads()

    def test_a_planner_change_keeps_the_row_layout_and_changes_only_its_values(self):
        """set rewrites only the values that differ: the planner's inline options list stays inline, and every other byte is kept."""
        before = self.file.read_text(encoding="utf-8")
        n = self.NEW_PLANNER
        self.assertEqual(self.planner_set(n["model"], n["effort"], n["label"]).returncode, 0)
        after = self.file.read_text(encoding="utf-8")
        self.assertIn('"options": [{ "id": "effort", "value": "high" }]', after, "the inline options list is kept inline")
        self.assertEqual(self.without_values(after, ["planner"]), self.without_values(before, ["planner"]))
        self.assertEqual(self.table()["planner"]["model"], n["model"])

    def test_a_planner_restore_refuses_an_intervening_planner_edit_without_writing(self):
        self.switch_with_planner_change_and_later_edit()
        self.assertEqual(self.planner_set("claude-haiku-5-5", "xhigh", "Haiku 5.5 xhigh (via Claude Code)").returncode, 0)  # an intervening edit
        before = self.file.read_bytes()
        done = self.restore_planner()
        self.assertEqual(done.returncode, 1)
        self.assertIn("not the expected value", done.stderr)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(self.dispatch()["planner"]["model"], "claude-haiku-5-5", "the intervening edit is what the loader dispatches")


if __name__ == "__main__":
    unittest.main()
