#!/usr/bin/env python3
"""The agent register (dot_local/share/agent-harness/agents.json) and its checker (scripts/check-agents-register.py).

The real register must pass against the real stewards.ts, schedule-approvals.yaml, seats.json and the pinned copies of the homelab and coordinator facts. Then
each planted failure (a copy of the register, the sources or the trees with one thing broken) must make the real CLI exit 1 and name the row or field.
The k8s-directory, lead-type and alert-steward checks run against pinned copies here (CI has no sibling repos); AGENTS_REGISTER_LIVE=1 runs them against
git archives of origin/main of the real repos and prints only repo names, short SHAs and counts.

    python3 tests/agents-register/test_agents_register.py
    AGENTS_REGISTER_LIVE=1 python3 tests/agents-register/test_agents_register.py
"""
from __future__ import annotations

import contextlib
import copy
import io
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts/check-agents-register.py"
REGISTER = REPO / "dot_local/share/agent-harness/agents.json"
STEWARDS_TS = REPO / "dot_t3/workflows/stewards.ts"
APPROVALS = REPO / "dot_config/private_agent-harness/schedule-approvals.yaml"
PINNED = REPO / "tests/agents-register/pinned-sources.json"

spec = importlib.util.spec_from_file_location("check_agents_register", SCRIPT)
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)

LIVE = bool(os.environ.get("AGENTS_REGISTER_LIVE"))


def load(path):
    return json.loads(Path(path).read_text())


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.reg = load(REGISTER)
        self.pinned = load(PINNED)

    def agent(self, name):
        return next(a for a in self.reg["agents"] if a["name"] == name)

    def cli(self, *, reg=None, pinned=None, ts=None, approvals=None, k8s=None, leads=None, threads=None, retired_hook=None):
        """Run the real CLI on temp copies; returns (exit code, output)."""
        argv = [sys.executable, "-I", str(SCRIPT)]
        files = {"register": (reg if reg is not None else self.reg), "pinned": (pinned if pinned is not None else self.pinned)}
        for flag, data in files.items():
            p = self.tmp / f"{flag}.json"
            p.write_text(json.dumps(data))
            argv += [f"--{flag}", str(p)]
        for flag, text, name in (("stewards-ts", ts, "stewards.ts"), ("approvals", approvals, "approvals.yaml")):
            if text is not None:
                p = self.tmp / name
                p.write_text(text)
                argv += [f"--{flag}", str(p)]
        for flag, val in (("k8s-dir", k8s), ("leads-dir", leads), ("threads-file", threads)):
            if val is not None:
                argv += [f"--{flag}", str(val)]
        if retired_hook is True:
            argv.append("--check-retired-hook")
        elif retired_hook is not None:
            argv += ["--check-retired-hook", str(retired_hook)]
        return self.run_cli(argv[3:])

    def run_cli(self, args, real=False):
        """(exit code, output). In process by default (fast); real=True spawns the script as a person or CI would. The log goes to a scratch state folder either way."""
        state = self.tmp / "state"
        if real:
            r = subprocess.run([sys.executable, "-I", str(SCRIPT), *args], capture_output=True, text=True, env={**os.environ, "XDG_STATE_HOME": str(state)})
            return r.returncode, r.stdout + r.stderr
        out, err = io.StringIO(), io.StringIO()
        old = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(state)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    code = checker.main(list(args))
                except SystemExit as stop:
                    code = stop.code
        finally:
            if old is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = old
        return code, out.getvalue() + err.getvalue()

    def log_lines(self):
        f = self.tmp / "state/check-agents-register/log.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.is_file() else []

    def fails(self, needle, **kw):
        code, out = self.cli(**kw)
        self.assertEqual(code, 1, out)
        self.assertIn(needle, out)

    def bad_input(self, **kw):
        code, out = self.cli(**kw)
        self.assertEqual(code, 2, out)


class TestClean(Case):
    def test_real_register_passes_in_pinned_mode(self):
        code, out = self.cli()
        self.assertEqual(code, 0, out)
        print("mode:", out.strip())

    def test_default_cli_with_no_arguments_passes(self):
        code, out = self.run_cli([], real=True)
        self.assertEqual(code, 0, out)
        (rec,) = self.log_lines()
        self.assertEqual((rec["outcome"], rec["exit"], rec["mode"]), ("ok", 0, "pinned"))

    APPROVALS_SAMPLE = 'version: 1\nschedules:\n  # a comment\n  one-row:\n    kind: t3-workflow\n    schedule: "daily 06:00"\n  two_row:\n    kind: systemd\n    enabled: true\nother:\n  not-a-row:\n'
    STEWARDS_SAMPLE = (
        'const STEWARDS: StewardSpec[] = [\n  {\n    name: "a-one",\n    threadKey: "a-key",\n  },\n  {\n    name: "b-two",\n    // a comment between name and threadKey\n    threadKey: "b-key",\n  },\n];\n'
    )

    def test_approvals_parser(self):
        self.assertEqual(checker.parse_approvals(self.APPROVALS_SAMPLE), {"one-row": "daily 06:00", "two_row": None})
        self.assertTrue(checker.parse_approvals(APPROVALS.read_text()))

    def test_stewards_parser_reads_a_comment_between_name_and_threadkey(self):
        self.assertEqual(checker.parse_stewards(self.STEWARDS_SAMPLE), [("a-one", "a-key"), ("b-two", "b-key")])
        self.assertTrue(checker.parse_stewards(STEWARDS_TS.read_text()))

    def test_k8s_workloads_parser(self):
        k8s = self.tmp / "k8s-parse"
        (k8s / "agent-own-pod" / "base").mkdir(parents=True)
        (k8s / "agent-own-pod" / "base" / "kustomization.yaml").write_text("resources:\n  - ./deployment.yaml\n")
        (k8s / "agent-own-pod" / "base" / "deployment.yaml").write_text("apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: agent-pod\n")
        (k8s / "alpha-steward").mkdir()
        (k8s / "alpha-steward" / "kustomization.yaml").write_text(
            "namespace: alpha-steward\nresources:\n  - ../agent-own-pod/base\npatches:\n  - target: {kind: Deployment, name: agent-pod}\n    patch: |-\n      - {op: replace, path: /metadata/name, value: alpha-steward}\n"
        )
        (k8s / "beta-steward").mkdir()
        (k8s / "beta-steward" / "statefulset.yaml").write_text("apiVersion: apps/v1\nkind: StatefulSet\nmetadata:\n  name: beta-bridge\n  namespace: beta-steward\n")
        (k8s / "steward-shim").mkdir()
        got = checker.tree_k8s_workloads(k8s, excluded_dirs={"steward-shim"})
        self.assertEqual(
            got,
            {
                "alpha-steward": {"namespace": "alpha-steward", "kind": "deployment", "name": "alpha-steward"},
                "beta-steward": {"namespace": "beta-steward", "kind": "statefulset", "name": "beta-bridge"},
            },
        )

    def test_empty_stewards_ts_is_bad_input(self):
        self.bad_input(ts="")

    def test_a_threadkey_line_removed_is_bad_input(self):
        text = STEWARDS_TS.read_text()
        key = checker.parse_stewards(text)[0][1]
        cut = re.sub(r'\n    threadKey: "' + re.escape(key) + '",', "", text, count=1)
        self.assertNotEqual(cut, text)
        self.bad_input(ts=cut)

    def test_empty_approvals_is_bad_input(self):
        self.bad_input(approvals="version: 1\nschedules:\n")

    def test_missing_register_is_bad_input(self):
        code, _ = self.run_cli(["--register", str(self.tmp / "nope.json")])
        self.assertEqual(code, 2)

    def test_unreadable_json_register_is_bad_input(self):
        bad = self.tmp / "bad-agents.json"
        bad.write_text("{not-json")
        code, out = self.run_cli(["--register", str(bad)])
        self.assertEqual(code, 2, out)
        self.assertIn("not valid JSON", out)

    def test_homelab_trigger_does_not_name_alerts_channel(self):
        sched = self.agent("homelab-steward")["triggers"][0]["schedule"]
        self.assertEqual(sched, "event: Alertmanager alerts")
        self.assertNotIn("#alerts", sched)

    def test_measure_every_steward_is_in_the_register(self):
        """Derived from the real stewards.ts, schedule-approvals.yaml and pinned trees, so adding or retiring a steward needs no edit here."""
        ts = STEWARDS_TS.read_text()
        triggers = {t["trigger"] for a in self.reg["agents"] for t in a["triggers"]}
        hosts = {a["host"] for a in self.reg["agents"]}
        for name, key in checker.parse_stewards(ts):
            self.assertIn("workflow:" + name, triggers)
            row = next(a for a in self.reg["agents"] if any(t["trigger"] == "workflow:" + name for t in a["triggers"]))
            self.assertEqual(row["brain"], "thread:" + key, name)
        excluded = {e["id"] for e in self.reg["not_agents"] if e["kind"] == "k8s-dir"}
        by_wl_ns = {a["workload"]["namespace"]: a["workload"] for a in self.reg["agents"] if "workload" in a}
        for d, wl in self.pinned["k8s_workloads"].items():
            if d in excluded:
                continue
            self.assertEqual(by_wl_ns.get(wl["namespace"]), wl, d)
        for d in self.pinned["k8s_steward_dirs"]:
            self.assertTrue("own-pod:" + d in hosts or "bridge:" + d in triggers or "shim:" + d in triggers or d in excluded, d)
        used = {t["approval_row"] for a in self.reg["agents"] for t in a["triggers"]} | {e["id"] for e in self.reg["not_agents"] if e["kind"] == "approval-row"}
        self.assertEqual(set(checker.parse_approvals(APPROVALS.read_text())) - used, set())

    def test_the_alert_steward_is_listed_only_as_homelab_steward(self):
        names = [a["name"] for a in self.reg["agents"]]
        self.assertIn("homelab-steward", names)
        self.assertFalse([n for n in names if "alert" in n])
        row = self.agent("homelab-steward")
        for pin in self.pinned["alert_steward_pins"]:
            self.assertIn(pin["label"], row[checker.PIN_ROLES[pin["role"]]])
        self.assertFalse([r for r in row["replaces"] if "arc-runners" in r or "cliproxyapi" in r], "separate things belong in related_old_names")


class TestShape(Case):
    def test_trigger_missing_schedule(self):
        del self.agent("steward-board-grooming")["triggers"][0]["schedule"]
        self.fails("agents[steward-board-grooming].triggers[workflow:steward-board-grooming].schedule: missing")

    def test_agent_missing_required_field(self):
        for f in ("host", "brain", "seat", "owner_repo", "triggers"):
            reg = copy.deepcopy(self.reg)
            del next(a for a in reg["agents"] if a["name"] == "steward-board-grooming")[f]
            self.fails(f"agents[steward-board-grooming].{f}: missing", reg=reg)

    def test_empty_triggers(self):
        self.agent("steward-board-grooming")["triggers"] = []
        self.fails("agents[steward-board-grooming].triggers: must be a non-empty list")

    def test_duplicate_name(self):
        self.reg["agents"].append(copy.deepcopy(self.agent("steward-board-grooming")))
        self.fails("agents[steward-board-grooming].name: duplicate")

    def test_duplicate_brain(self):
        self.agent("steward-board-grooming")["brain"] = "thread:steward-token-efficiency"
        self.fails("agents[steward-board-grooming].brain: duplicate of steward-token-efficiency")

    def test_bad_brain_prefix(self):
        self.agent("steward-board-grooming")["brain"] = "vm:steward-board-grooming"
        self.fails("agents[steward-board-grooming].brain: must start thread: or pod:")

    def test_host_brain_mismatch(self):
        self.agent("budget-steward")["brain"] = "pod:other-steward"
        self.fails("agents[budget-steward].host: own-pod:budget-steward needs brain pod:budget-steward")
        self.agent("budget-steward")["brain"] = "thread:budget-steward"
        self.fails("agents[budget-steward].host: own-pod:budget-steward needs brain")

    def test_unknown_seat(self):
        self.agent("steward-board-grooming")["seat"] = "seat-scout"
        self.fails("agents[steward-board-grooming].seat: 'seat-scout' is not a key of seats.json")

    def test_steward_retro_mistakes_report_uses_scout_seat(self):
        row = self.agent("steward-retro-mistakes-report")
        self.assertEqual(row["seat"], "scout")
        self.assertEqual(row["brain"], "thread:steward-retro-mistakes-report")

    def test_seat_none_needs_a_note(self):
        self.agent("steward-retro-mistakes-report")["seat"] = "none"
        del self.agent("steward-retro-mistakes-report")["note"]
        self.fails("agents[steward-retro-mistakes-report].seat: none needs a row note")

    def test_none_schedule_needs_a_trigger_note(self):
        self.agent("budget-steward")["triggers"].append({"trigger": "shim:budget-steward", "schedule": "none", "approval_row": "none"})
        self.fails("agents[budget-steward].triggers[shim:budget-steward].note: needed")

    def test_unknown_trigger_prefix(self):
        self.agent("steward-board-grooming")["triggers"][0]["trigger"] = "cron:steward-board-grooming"
        self.fails("agents[steward-board-grooming].triggers[cron:steward-board-grooming].trigger: prefix must be one of")

    def test_unknown_approval_row(self):
        self.agent("steward-board-grooming")["triggers"][0]["approval_row"] = "steward-board-grooming-x"
        self.fails("approval_row: 'steward-board-grooming-x' is not a row in schedule-approvals.yaml")

    def test_duplicate_trigger(self):
        self.agent("steward-board-grooming")["triggers"].append(copy.deepcopy(self.agent("steward-token-efficiency")["triggers"][0]))
        self.fails("duplicate of steward-token-efficiency")

    def test_schedule_differs_from_the_approval_row(self):
        self.agent("steward-board-grooming")["triggers"][0]["schedule"] = "daily 03:00"
        self.fails("agents[steward-board-grooming].triggers[workflow:steward-board-grooming].schedule: 'daily 03:00' differs")

    def test_wrong_types_are_a_problem_not_a_crash(self):
        for field, value, needle in (
            ("host", 123, "host: must be a non-blank string"),
            ("brain", ["thread:x"], "brain: must be a non-blank string"),
            ("name", 123, "name: must be a non-blank string"),
            ("seat", {"a": 1}, "seat: must be a non-blank string"),
            ("replaces", "k8s/x", "replaces: must be a list of non-blank strings"),
            ("lead_types", [1], "lead_types: must be a list of non-blank strings"),
        ):
            reg = copy.deepcopy(self.reg)
            row = next(a for a in reg["agents"] if a["name"] == "steward-board-grooming")
            row[field] = value
            code, out = self.cli(reg=reg)
            self.assertEqual(code, 1, f"{field}: {out}")
            self.assertIn(needle, out)
            self.assertNotIn("Traceback", out)

    def test_blank_required_strings(self):
        for f in ("owner_repo", "seat", "host", "brain"):
            reg = copy.deepcopy(self.reg)
            next(a for a in reg["agents"] if a["name"] == "steward-board-grooming")[f] = "  "
            self.fails(f"agents[steward-board-grooming].{f}: must be a non-blank string", reg=reg)

    def test_a_trigger_field_of_the_wrong_type(self):
        self.agent("steward-board-grooming")["triggers"][0]["schedule"] = ["daily"]
        self.fails("schedule: must be a non-blank string")
        self.agent("steward-board-grooming")["triggers"][0]["trigger"] = 5
        self.fails("trigger: must be a non-blank string")

    def test_empty_suffixes_are_rejected(self):
        self.agent("steward-board-grooming")["brain"] = "thread:"
        self.fails("agents[steward-board-grooming].brain: 'thread:' has nothing after thread:")
        self.agent("budget-steward")["host"] = "own-pod:"
        self.fails("agents[budget-steward].host: 'own-pod:' has nothing after own-pod:")
        for trig in ("workflow:", "shim:", "bridge:", "keeper:"):
            reg = copy.deepcopy(self.reg)
            next(a for a in reg["agents"] if a["name"] == "steward-board-grooming")["triggers"][0]["trigger"] = trig
            self.fails(f"trigger: nothing after {trig}", reg=reg)

    def test_a_malformed_keeper_trigger(self):
        for trig in ("keeper:no-slash", "keeper:a/b/c", "keeper:/x", "keeper:x/"):
            reg = copy.deepcopy(self.reg)
            next(a for a in reg["agents"] if a["name"] == "budget-steward")["triggers"][1]["trigger"] = trig
            self.fails("keeper triggers are keeper:<lead type>/<schedule id>", reg=reg)

    def test_a_ghost_bridge_or_shim_namespace(self):
        for prefix in ("bridge", "shim"):
            reg = copy.deepcopy(self.reg)
            next(a for a in reg["agents"] if a["name"] == "steward-board-grooming")["triggers"][0]["trigger"] = f"{prefix}:does-not-exist"
            self.fails("'does-not-exist' is not a k8s steward directory", reg=reg)

    def test_t3_thread_trigger_rejects_empty_suffix_and_needs_no_workload(self):
        row = self.agent("spotify-steward")
        self.assertEqual(row["triggers"][0]["trigger"], "t3-thread:spotify-steward")
        self.assertNotIn("workload", row)
        reg = copy.deepcopy(self.reg)
        next(a for a in reg["agents"] if a["name"] == "spotify-steward")["triggers"][0]["trigger"] = "t3-thread:"
        self.fails("trigger: nothing after t3-thread:", reg=reg)

    def test_not_agents_entries_of_the_wrong_type(self):
        self.reg["not_agents"].append({"kind": "k8s-dir", "id": ["x"], "reason": "x"})
        self.fails("needs kind")

    def test_missing_workload_on_k8s_steward(self):
        for name in ("budget-steward", "media-steward"):
            reg = copy.deepcopy(self.reg)
            del next(a for a in reg["agents"] if a["name"] == name)["workload"]
            self.fails(f"agents[{name}].workload: missing", reg=reg)

    def test_duplicate_workload_and_namespace(self):
        self.agent("homelab-steward")["workload"] = copy.deepcopy(self.agent("budget-steward")["workload"])
        self.fails("agents[homelab-steward].workload.namespace: duplicate of budget-steward")
        self.fails("agents[homelab-steward].workload: duplicate of budget-steward")

    def test_bad_workload_kind_name_and_namespace(self):
        reg = copy.deepcopy(self.reg)
        next(a for a in reg["agents"] if a["name"] == "budget-steward")["workload"]["kind"] = "daemonset"
        self.fails("agents[budget-steward].workload.kind: must be one of deployment, statefulset", reg=reg)

        reg = copy.deepcopy(self.reg)
        next(a for a in reg["agents"] if a["name"] == "budget-steward")["workload"]["name"] = "Bad_Name"
        self.fails("agents[budget-steward].workload.name: 'Bad_Name' is not a valid k8s DNS label", reg=reg)

        reg = copy.deepcopy(self.reg)
        next(a for a in reg["agents"] if a["name"] == "budget-steward")["workload"]["namespace"] = "other-ns"
        self.fails("agents[budget-steward].workload.namespace: 'other-ns' differs from host own-pod:budget-steward", reg=reg)


class TestCoverage(Case):
    def test_a_spec_removed_from_the_register(self):
        self.reg["agents"] = [a for a in self.reg["agents"] if a["name"] != "steward-retro-mistakes-report"]
        code, out = self.cli()
        self.assertEqual(code, 1, out)
        self.assertIn("stewards.ts spec steward-retro-mistakes-report: no row has trigger workflow:steward-retro-mistakes-report", out)

    def test_a_spec_trigger_on_the_wrong_row(self):
        t = self.agent("steward-board-grooming")["triggers"].pop()  # steward-board-gaps
        self.agent("steward-token-efficiency")["triggers"].append(t)
        self.fails("agents[steward-token-efficiency].brain: spec steward-board-gaps has threadKey steward-board-grooming")

    def test_a_ghost_workflow_trigger(self):
        self.agent("steward-board-grooming")["triggers"].append({"trigger": "workflow:steward-ghost", "schedule": "daily 01:00", "approval_row": "steward-board-grooming"})
        self.fails("workflow:steward-ghost is not a spec in stewards.ts")

    def test_a_pinned_k8s_workload_mismatch(self):
        self.pinned["k8s_workloads"]["budget-steward"]["name"] = "other-pod"
        self.fails("agents[budget-steward].workload: expected deployment other-pod from k8s/budget-steward, got deployment budget-steward")

    def test_an_extra_workload_on_non_k8s_row(self):
        self.agent("steward-board-grooming")["workload"] = {"namespace": "steward-board-grooming", "kind": "deployment", "name": "board"}
        self.fails("agents[steward-board-grooming].workload: namespace 'steward-board-grooming' has no matching k8s manifest workload")

    def test_an_approvals_row_left_unlisted(self):
        text = APPROVALS.read_text() + '  brand-new-agent:\n    kind: t3-workflow\n    schedule: "daily 01:00"\n    enabled: true\n'
        self.fails("schedule-approvals.yaml row brand-new-agent: no trigger names it", approvals=text)

    def test_an_excluded_approval_row_that_does_not_exist(self):
        self.reg["not_agents"].append({"kind": "approval-row", "id": "no-such-row", "reason": "x"})
        self.fails("not_agents approval-row no-such-row: not a row in schedule-approvals.yaml")

    def test_an_excluded_approval_row_that_is_a_trigger(self):
        self.reg["not_agents"].append({"kind": "approval-row", "id": "steward-board-grooming", "reason": "x"})
        self.fails("not_agents approval-row steward-board-grooming: also used")

    def test_every_not_agent_approval_row_is_checked_against_the_file(self):
        rows = checker.parse_approvals(APPROVALS.read_text())
        for e in self.reg["not_agents"]:
            if e["kind"] == "approval-row":
                self.assertIn(e["id"], rows)

    def test_a_not_agents_entry_without_a_reason(self):
        del self.reg["not_agents"][0]["reason"]
        self.fails("not_agents[0]: needs kind")

    def test_a_k8s_dir_missing(self):
        self.pinned["k8s_steward_dirs"].append("x-steward")
        self.fails("k8s/x-steward: no row has host own-pod:x-steward")

    def test_an_excluded_k8s_dir_that_does_not_exist(self):
        self.reg["not_agents"].append({"kind": "k8s-dir", "id": "gone-steward", "reason": "x"})
        self.fails("not_agents k8s-dir gone-steward: no such k8s directory")

    def test_a_pod_host_without_a_directory(self):
        self.pinned["k8s_steward_dirs"].remove("budget-steward")
        self.fails("agents: host own-pod:budget-steward has no k8s/budget-steward directory")

    def test_a_lead_type_removed_from_lead_types(self):
        self.agent("budget-steward")["lead_types"] = []
        self.fails("coordinator lead type steward: no row has it")

    def test_a_lead_type_with_no_row(self):
        self.pinned["lead_types"]["brand-new"] = []
        self.fails("coordinator lead type brand-new")

    def test_an_excluded_lead_type_that_does_not_exist(self):
        self.reg["not_agents"].append({"kind": "lead-type", "id": "gone", "reason": "x"})
        self.fails("not_agents lead-type gone: no such lead type")

    def test_a_keeper_id_not_in_the_type_file(self):
        self.agent("budget-steward")["triggers"][1]["trigger"] = "keeper:steward/nightly"
        self.fails("keeper:steward/nightly]: nightly is not a schedule of lead type steward")

    def test_a_schedule_with_no_keeper_trigger(self):
        self.agent("budget-steward")["triggers"].pop()
        self.fails("lead type steward schedule weekly has no keeper:steward/weekly trigger")

    def test_a_keeper_trigger_on_the_wrong_lead_type(self):
        self.agent("budget-steward")["triggers"].append({"trigger": "keeper:retro/daily", "schedule": "x", "approval_row": "none", "note": "x"})
        self.fails("lead type retro is not in the row's lead_types")


class TestRunLog(Case):
    """Every run leaves one JSON line that survives the terminal (design principle 14)."""

    def test_a_clean_run_logs_ok(self):
        code, out = self.cli()
        (rec,) = self.log_lines()
        self.assertEqual(code, 0, out)
        self.assertEqual((rec["outcome"], rec["exit"], rec["mode"], rec["agents"], rec["problem_count"]), ("ok", 0, "pinned", len(self.reg["agents"]), 0))
        self.assertRegex(rec["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIsInstance(rec["duration_ms"], int)

    def test_a_failing_run_logs_the_problems(self):
        self.agent("budget-steward")["triggers"].pop()
        code, out = self.cli()
        (rec,) = self.log_lines()
        self.assertEqual((code, rec["outcome"], rec["exit"]), (1, "failed", 1))
        self.assertTrue(any("keeper:steward/weekly" in x for x in rec["problems"]))
        self.assertEqual(rec["problem_count"], len(rec["problems"]))

    def test_bad_input_logs_refused_with_the_reason(self):
        code, _ = self.run_cli(["--register", str(self.tmp / "nope.json")], real=True)
        (rec,) = self.log_lines()
        self.assertEqual((code, rec["outcome"], rec["exit"]), (2, "refused", 2))
        self.assertIn("agents.json: cannot read", rec["reason"])

    def test_a_usage_error_logs_refused(self):
        code, _ = self.run_cli(["--no-such-flag"], real=True)
        (rec,) = self.log_lines()
        self.assertEqual((code, rec["outcome"], rec["reason"]), (2, "refused", "usage"))

    def test_runs_append_one_line_each(self):
        self.cli()
        self.cli()
        self.assertEqual(len(self.log_lines()), 2)

    def test_an_unwritable_log_never_changes_the_exit_code(self):
        blocker = self.tmp / "state"
        blocker.write_text("a file where the folder should be")
        # run_cli points XDG_STATE_HOME at self.tmp/"state", which is the blocker file, so the log folder cannot be made.
        # It also keeps this test's record out of the real state log.
        code, out = self.run_cli([])
        self.assertEqual(code, 0, out)
        self.assertTrue(blocker.is_file())


class TestThreadsFile(Case):
    def write(self, keys):
        p = self.tmp / "steward-threads.json"
        p.write_text(json.dumps({k: "workflow:abc" for k in keys}))
        return p

    def test_the_known_keys_pass(self):
        code, out = self.cli(threads=self.write(["steward-board-grooming", "steward-token-efficiency", "steward-retro-mistakes-report"]))
        self.assertEqual(code, 0, out)

    def test_an_orphan_key_fails(self):
        self.fails("steward-threads.json key steward-extra: no row has brain thread:steward-extra", threads=self.write(["steward-token-efficiency", "steward-extra"]))

    def test_bad_json_is_bad_input(self):
        p = self.tmp / "t.json"
        p.write_text("{nope")
        self.bad_input(threads=p)

    def test_a_missing_file_is_bad_input(self):
        self.bad_input(threads=self.tmp / "nope.json")


class TestAlertSteward(Case):
    def test_each_dropped_pin_label_fails(self):
        labels = [p["label"] for p in self.pinned["alert_steward_pins"]]
        self.assertTrue(labels)
        for label in labels:
            reg = copy.deepcopy(self.reg)
            row = next(a for a in reg["agents"] if a["name"] == "homelab-steward")
            field = checker.PIN_ROLES[next(p["role"] for p in self.pinned["alert_steward_pins"] if p["label"] == label)]
            row[field] = [r for r in row[field] if r != label]
            self.fails(f'agents[homelab-steward].{field}: missing "{label}"', reg=reg)

    def test_both_roles_are_pinned(self):
        self.assertEqual({p["role"] for p in self.pinned["alert_steward_pins"]}, {"replaces", "related"})

    def test_a_separate_thing_listed_as_replaced(self):
        row = self.agent("homelab-steward")
        label = row["related_old_names"].pop(0)
        row["replaces"].append(label)
        self.fails(f'agents[homelab-steward].related_old_names: missing "{label}"')

    def test_a_related_pin_listed_in_both_fields(self):
        row = self.agent("homelab-steward")
        row["replaces"].append(row["related_old_names"][0])
        self.fails("is a related pin; it belongs in related_old_names")

    def test_an_agent_path_listed_as_related(self):
        row = self.agent("homelab-steward")
        row["related_old_names"].append(row["replaces"][0])
        self.fails("is a replaces pin; it belongs in replaces")

    def test_a_pin_with_no_role(self):
        del self.pinned["alert_steward_pins"][0]["role"]
        self.fails("role: must be one of replaces, related")

    def test_an_alert_steward_row(self):
        for field, value in (("name", "alert-steward"), ("brain", "pod:alert-steward"), ("host", "own-pod:alert-steward")):
            reg = copy.deepcopy(self.reg)
            row = copy.deepcopy(next(a for a in reg["agents"] if a["name"] == "budget-steward"))
            row.update({"name": "x-extra", "brain": "pod:x-extra", "host": "own-pod:x-extra"})
            row[field] = value
            reg["agents"].append(row)
            self.fails("must not name alert-steward", reg=reg)

    def test_an_alert_steward_trigger(self):
        self.agent("homelab-steward")["triggers"].append({"trigger": "shim:alert-steward", "schedule": "x", "approval_row": "none", "note": "x"})
        self.fails("must not name alert-steward")

    def test_an_alert_steward_entry_moved_to_another_row(self):
        label = self.agent("homelab-steward")["replaces"].pop(0)
        self.agent("spotify-steward")["replaces"] = [label]
        self.fails("agents[spotify-steward].replaces:")

    def test_note_without_the_requirement_id(self):
        self.agent("homelab-steward")["note"] = self.agent("homelab-steward")["note"].replace("R-55", "")
        self.fails("agents[homelab-steward].note: must contain 'R-55'")

    def test_note_without_the_old_name(self):
        self.agent("homelab-steward")["note"] = "Opus is configured."
        self.fails("agents[homelab-steward].note: must contain 'alert-steward'")

    def test_pin_with_an_empty_needle(self):
        self.pinned["alert_steward_pins"][0]["needle"] = ""
        self.fails("needle")

    def test_pin_needle_without_alert(self):
        self.pinned["alert_steward_pins"][0]["needle"] = "STATE_DIR"
        self.fails("needle: must contain alert")

    def test_duplicate_pin_label(self):
        self.pinned["alert_steward_pins"][1]["label"] = self.pinned["alert_steward_pins"][0]["label"]
        self.fails("label: duplicate")


class TestLiveTrees(Case):
    """The live-mode checks against temp trees built from the pins' own needles (no git, no sibling repo)."""

    ALERT_JSON = (
        '{\n  "type": "alert-steward",\n  "brief": "leads/alert-steward.md",\n'
        '  "own_pod": {\n    "link_url": "https://alert-steward-t3.example",\n    "host_exec": ["x", "-n", "alert-steward"]\n  },\n'
        '  "schedules": [{"id": "weekly"}]\n}\n'
    )

    def trees(self):
        k8s, leads = self.tmp / "t" / "k8s", self.tmp / "t" / "leads"
        k8s.mkdir(parents=True)
        leads.mkdir(parents=True)
        base = k8s / "agent-own-pod" / "base"
        base.mkdir(parents=True)
        (base / "kustomization.yaml").write_text("resources:\n  - ./deployment.yaml\n")
        (base / "deployment.yaml").write_text("apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: agent-pod\n")
        for d in self.pinned["k8s_steward_dirs"]:
            (k8s / d).mkdir(exist_ok=True)
        (k8s / "media-steward" / "kustomization.yaml").write_text("resources:\n  - ./statefulset.yaml\n")
        (k8s / "media-steward" / "statefulset.yaml").write_text("apiVersion: apps/v1\nkind: StatefulSet\nmetadata:\n  name: media-steward-bridge\n  namespace: media-steward\n")
        for d, renamed in (("budget-steward", "budget-steward"), ("homelab-steward", "homelab-steward"), ("spotify-steward", None)):
            patch = f"patches:\n  - target: {{kind: Deployment, name: agent-pod}}\n    patch: |-\n      - {{op: replace, path: /metadata/name, value: {renamed}}}\n" if renamed else ""
            (k8s / d / "kustomization.yaml").write_text(f"namespace: {d}\nresources:\n  - ../agent-own-pod/base\n{patch}")
        for t, ids in self.pinned["lead_types"].items():
            (leads / f"{t}.json").write_text(json.dumps({"type": t, "schedules": [{"id": i} for i in ids]}))
        by_file = {}
        for p in self.pinned["alert_steward_pins"]:
            if p["repo"] == "homelab":
                by_file.setdefault(p["file"], []).append(p["needle"])
        for f, needles in by_file.items():
            path = k8s.parent / f
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(needles) + "\n")
        (leads / "alert-steward.json").write_text(self.ALERT_JSON)
        (leads / "alert-steward.md").write_text("# Alert steward\n")
        return k8s, leads

    def test_clean_trees_pass(self):
        k8s, leads = self.trees()
        code, out = self.cli(k8s=k8s, leads=leads)
        self.assertEqual(code, 0, out)
        self.assertIn("live mode", out)

    def test_unrelated_alert_steward_mentions_do_not_fail(self):
        """The measure does not go red on a harmless edit: a new file, a comment line, a README line."""
        k8s, leads = self.trees()
        (k8s / "homelab-steward" / "new.yaml").write_text("name: alert-steward\n")
        f = k8s / "homelab-steward" / "configmap.yaml"
        f.write_text(f.read_text() + "# alert-steward comment\n")
        (k8s / "agent-host").mkdir(exist_ok=True)
        (k8s / "agent-host" / "README.md").write_text("the alert-steward was folded\n")
        code, out = self.cli(k8s=k8s, leads=leads)
        self.assertEqual(code, 0, out)

    def test_a_pinned_line_deleted(self):
        k8s, leads = self.trees()
        f = k8s / "homelab-steward" / "configmap.yaml"
        f.write_text("\n".join(l for l in f.read_text().splitlines() if "T3_PROJECT_DIR" not in l) + "\n")
        self.fails('pin "k8s/homelab-steward/configmap.yaml T3_PROJECT_DIR": needle not found', k8s=k8s, leads=leads)

    def test_a_related_pin_deleted(self):
        k8s, leads = self.trees()
        (k8s / "cliproxyapi" / "make-config.sh").write_text("nothing\n")
        self.fails('pin "k8s/cliproxyapi/make-config.sh key-field": needle not found', k8s=k8s, leads=leads)

    def test_the_coordinator_lead_file_removed(self):
        k8s, leads = self.trees()
        (leads / "alert-steward.md").unlink()
        self.fails("needle not found in leads/alert-steward.md (file missing)", k8s=k8s, leads=leads)

    def test_a_k8s_dir_in_the_tree_with_no_row(self):
        k8s, leads = self.trees()
        (k8s / "x-steward").mkdir()
        (k8s / "x-steward" / "deployment.yaml").write_text("apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: x-steward\n  namespace: x-steward\n")
        self.fails("k8s/x-steward: no row has host own-pod:x-steward", k8s=k8s, leads=leads)

    def test_a_renamed_deployment_in_the_tree(self):
        k8s, leads = self.trees()
        f = k8s / "homelab-steward" / "kustomization.yaml"
        f.write_text(f.read_text().replace("value: homelab-steward", "value: homelab-renamed"))
        self.fails("agents[homelab-steward].workload: expected deployment homelab-renamed from k8s/homelab-steward, got deployment homelab-steward", k8s=k8s, leads=leads)

    def test_a_removed_statefulset_in_the_tree(self):
        k8s, leads = self.trees()
        (k8s / "media-steward" / "statefulset.yaml").unlink()
        (k8s / "media-steward" / "kustomization.yaml").write_text("resources: []\n")
        self.fails("k8s/media-steward: no Deployment or StatefulSet workload found in manifests", k8s=k8s, leads=leads)

    def test_a_changed_kind_in_the_tree(self):
        k8s, leads = self.trees()
        f = k8s / "media-steward" / "statefulset.yaml"
        f.write_text(f.read_text().replace("kind: StatefulSet", "kind: Deployment"))
        self.fails("agents[media-steward].workload: expected deployment media-steward-bridge from k8s/media-steward, got statefulset media-steward-bridge", k8s=k8s, leads=leads)

    def test_a_lead_type_in_the_tree_with_no_row(self):
        k8s, leads = self.trees()
        (leads / "new-type.json").write_text(json.dumps({"type": "new-type", "schedules": []}))
        self.fails("coordinator lead type new-type", k8s=k8s, leads=leads)


class TestRetiredHook(Case):
    def test_the_chats_hook_refuses_every_retired_command(self):
        code, out = self.cli(retired_hook=True)
        self.assertEqual(code, 0, out)
        (rec,) = self.log_lines()
        self.assertEqual((rec["outcome"], rec["exit"], rec["retired_hook_checked"]), ("ok", 0, True))

    def test_a_hook_that_allows_them_fails(self):
        hook = self.tmp / "open_hook.py"
        hook.write_text("raise SystemExit(0)\n")
        code, out = self.cli(retired_hook=hook)
        self.assertEqual(code, 1, out)
        for label, _ in checker.RETIRED_HOOK_CASES:
            self.assertIn(f"retired hook ({label}): expected exit 2 (denied), got 0", out)
        (rec,) = self.log_lines()
        self.assertEqual((rec["outcome"], rec["exit"], rec["retired_hook_checked"]), ("failed", 1, True))

    def test_missing_retired_hook_is_bad_input(self):
        self.bad_input(retired_hook=self.tmp / "nope.py")


class TestApprovalHeadingComments(unittest.TestCase):
    def test_parse_approvals_reads_commented_headings_and_stops_at_indent2(self):
        raw = "\n".join([
            "version: 1",
            "schedules: # section comment",
            "  first:",
            "  second: # trailing comment",
            "    schedule: \"daily 07:00\"",
            "  third:#no-space",
            "    schedule: \"daily 08:00\"",
        ]) + "\n"
        self.assertEqual(checker.parse_approvals(raw), {"first": None, "second": "daily 07:00"})


@unittest.skipUnless(LIVE, "set AGENTS_REGISTER_LIVE=1 to check the real homelab and coordinator repos")
class TestLiveRealTrees(Case):
    """The measure, in full: against git archives of origin/main of the real repos (never a working tree)."""

    def archive(self, repo, folder):
        dest = self.tmp / ("src-" + Path(repo).name)
        dest.mkdir()
        sha = subprocess.run(["git", "-C", repo, "rev-parse", "origin/main"], capture_output=True, text=True, check=True).stdout.strip()
        tar = subprocess.run(["git", "-C", repo, "archive", "origin/main", folder], capture_output=True, check=True).stdout
        subprocess.run(["tar", "-x", "-C", str(dest)], input=tar, check=True)
        return dest / folder, sha

    def test_real_trees(self):
        home = Path.home()
        homelab = os.environ.get("HOMELAB_REPO", str(home / "git/cartwmic-homelab-v2"))
        coord = os.environ.get("COORDINATOR_REPO", str(home / "git/coordinator"))
        k8s, h_sha = self.archive(homelab, "k8s")
        leads, c_sha = self.archive(coord, "leads")
        state = Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state") / "agent-ops/steward-threads.json"
        threads = state if state.is_file() else None
        code, out = self.cli(k8s=k8s, leads=leads, threads=threads)
        # Only names, short SHAs and counts are printed, so the output can go in a PR.
        print(f"live: {Path(homelab).name}@{h_sha[:8]}, {Path(coord).name}@{c_sha[:8]}, threads file {'checked' if threads else 'absent'}: exit {code}")
        if code:
            print(out)
        self.assertEqual(code, 0, out)
        if self.pinned["source_commits"] != {"homelab": h_sha, "coordinator": c_sha}:
            print("live: note: origin/main has moved since pinned-sources.json was pinned (not a failure; re-pin when convenient)")
        print(f"live: {len(self.pinned['alert_steward_pins'])} pins ok; {len(checker.parse_stewards(STEWARDS_TS.read_text()))} stewards.ts specs and {len(checker.parse_approvals(APPROVALS.read_text()))} approval rows covered")


if __name__ == "__main__":
    unittest.main(verbosity=2)
