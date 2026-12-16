#!/usr/bin/env python3
"""Real-caller journey tests for two-shard workflow suite verification in suite-proof.ts.

Drives runSuiteProof and checkSuiteProof through node + tests/t3-workflows/ts_loader.js against real
installed-layout tools (proof_receipt.py, proof_run.py, executable_suite-receipt), a clean scratch git
checkout, per-case XDG_STATE_HOME, and a scripted external kgate backend. No mocks or port stand-ins.

    python3 -m unittest tests/suite-receipt/test_suite_proof_journey.py
"""
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import suite_receipt_fixture as F  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
TS = REPO / "dot_local/share/agent-harness/workflow_clients/suite-proof.ts"
LOADER = REPO / "tests/t3-workflows/ts_loader.js"
KERNEL = REPO / "dot_local/share/agent-harness/obligation_kernel"

EXCLUDED_LIVE = "test_vouch_workflow.VouchConverges.test_live_a_non_converging_stop_sends_a_real_notice_to_the_coordinator_thread"
PUBLIC_FIXTURE_IDS = [
    "test_vouch_workflow.VouchConverges.test_the_recorded_ci_speed_and_pr_triage_reports_through_the_workflow",
    "test_vouch_workflow.VouchRecordedRepair.test_a_the_recorded_pr_triage_precision_and_facts_reports_apply_three_send_facts_two_and_skip_the_conflict_loser",
    "test_vouch_workflow.VouchRecordedRepair.test_a_the_recorded_pr_triage_precision_report_is_applied_by_code_on_line_59_and_no_repairer_starts",
    "test_vouch_workflow.VouchRecordedRepair.test_b_the_recorded_pr_triage_recall_report_reaches_the_repairer_with_its_words_and_code_applies_nothing",
    "test_vouch_workflow.VouchRecordedRepair.test_c_the_recorded_requirements_round_puts_back_an_edit_on_an_uncited_line",
    "test_vouch_workflow.VouchRecordedRepair.test_the_recorded_requirements_round_applies_nine_by_code_sends_seven_and_lists_five_recall_items_with_no_anchor",
]
ORDINARY_IDS = [
    "test_alpha.SuiteA.test_one",
    "test_alpha.SuiteA.test_two",
    "test_beta.SuiteB.test_three",
]

NODE_DRIVER = r"""
const { loadTs } = require(process.argv[1]);
const m = loadTs(process.argv[2]);
const req = JSON.parse(process.argv[3]);
(async () => {
  if (req.op === "run") {
    const out = await m.runSuiteProof(req.input);
    process.stdout.write(JSON.stringify(out));
  } else if (req.op === "check") {
    const ok = await m.checkSuiteProof(req.input, req.ref);
    process.stdout.write(JSON.stringify({ ok }));
  } else {
    throw new Error("unknown op: " + req.op);
  }
})().catch((err) => {
  process.stderr.write(String(err && err.stack ? err.stack : err) + "\n");
  process.exit(1);
});
"""

CI_PAR_SCRIPT = r"""import json
import sys
from pathlib import Path

shard = sys.argv[2]
cfg = json.loads(Path("../scenario.json").read_text(encoding="utf-8"))[shard]
if "raw" in cfg:
    sys.stdout.write(cfg["raw"])
else:
    payload = {
        "shard": cfg.get("shard", shard),
        "discovered": cfg["discovered"],
        "assigned": cfg["assigned"],
        "executed": cfg["executed"],
        "excluded": cfg["excluded"],
        "public": cfg["public"],
    }
    sys.stdout.write("CI-SHARD " + json.dumps(payload, separators=(",", ":")) + "\n")
    sys.stdout.write(cfg.get("ran_line", "Ran %d tests in 0.001s" % len(cfg["executed"])) + "\n")
    sys.stdout.write(cfg.get("verdict_line", "OK (skipped=0)") + "\n")
sys.exit(cfg.get("exit", 0))
"""

SCRIPTED_KGATE_TEMPLATE = r"""#!/usr/bin/env python3
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

REAL_KGATE = __REAL_KGATE__
PYTHON_BIN = __PYTHON_BIN__


def _load_real():
    sys.dont_write_bytecode = True
    loader = importlib.machinery.SourceFileLoader("kgate_real_module", REAL_KGATE)
    spec = importlib.util.spec_from_loader("kgate_real_module", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


_REAL = _load_real()
worktree = _REAL.worktree
tree_hash = _REAL.tree_hash
repo_name = _REAL.repo_name
state_dir = _REAL.state_dir


def main():
    cut = sys.argv.index("--", 1)
    command = sys.argv[cut + 1:]
    wt, _common, files = worktree(os.getcwd(), [])
    tree = tree_hash(wt, files)
    head = subprocess.check_output(["git", "-C", wt, "rev-parse", "HEAD"], text=True).strip()
    job = f"kgate-{time.time_ns()}-{os.getpid()}"
    print(f"kgate: pod {job} on node-1", flush=True)

    run_cmd = [PYTHON_BIN, *command[1:]]
    used_unshare = False
    proc_stdout = b""
    rc = 1
    try:
        unshare_cmd = ["unshare", "-r", "-u", "sh", "-c", 'hostname "$1" && shift && exec "$@"', "_", job, *run_cmd]
        done = subprocess.run(unshare_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if b"OBL-RECEIPT " in done.stdout:
            used_unshare = True
            proc_stdout = done.stdout
            rc = done.returncode
    except OSError:
        pass

    if not used_unshare:
        done = subprocess.run(run_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        proc_stdout = done.stdout
        rc = done.returncode
        tag = b"OBL-RECEIPT "
        lines = proc_stdout.splitlines(keepends=True)
        for idx in range(len(lines) - 1, -1, -1):
            if lines[idx].startswith(tag):
                rec = json.loads(lines[idx][len(tag):].decode("utf-8"))
                rec["hostname"] = job
                lines[idx] = tag + (json.dumps(rec, sort_keys=True) + "\n").encode("utf-8")
                break
        proc_stdout = b"".join(lines)

    state = Path(state_dir())
    state.mkdir(parents=True, exist_ok=True)
    tag = f"kgate[{job}]: ".encode("utf-8")
    body = proc_stdout if proc_stdout.endswith(b"\n") else proc_stdout + b"\n"
    log_bytes = (
        tag + f"hash ok {tree}\n".encode("utf-8")
        + b"\n" + tag + b"running " + json.dumps(command).encode("utf-8") + b"\n"
        + body
        + b"\n" + tag + b"peak 1024\n"
        + tag + f"end {rc}\n".encode("utf-8")
    )
    (state / f"{job}.log").write_bytes(log_bytes)

    row = {
        "id": job,
        "ran": True,
        "cleanup": True,
        "exit": rc,
        "tree": tree,
        "head": head,
        "cwd": os.getcwd(),
        "cmd": shlex.join(command),
        "node": "node-1",
        "output": f"{job}.log",
    }
    line = (json.dumps(row) + "\n").encode("utf-8")
    fd = os.open(state / "log.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, line)
    finally:
        os.close(fd)
    return rc


if __name__ == "__main__":
    sys.exit(main())
"""


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def shard_cfg(shard, discovered, assigned, *, executed=None, excluded=None, public=None, ran_line=None, verdict_line=None, exit_code=0):
    discovered = sorted(discovered)
    assigned = sorted(assigned)
    if excluded is None:
        excluded = [EXCLUDED_LIVE] if EXCLUDED_LIVE in assigned else []
    if executed is None:
        excluded_set = set(excluded)
        executed = [[tid, "ok"] for tid in assigned if tid not in excluded_set]
    if public is None:
        ran_ids = {pair[0] for pair in executed}
        public = sorted(tid for tid in PUBLIC_FIXTURE_IDS if tid in ran_ids)
    cfg = {
        "shard": shard,
        "discovered": discovered,
        "assigned": assigned,
        "executed": executed,
        "excluded": excluded,
        "public": public,
        "exit": exit_code,
    }
    if ran_line is not None:
        cfg["ran_line"] = ran_line
    if verdict_line is not None:
        cfg["verdict_line"] = verdict_line
    return cfg


def valid_scenario():
    discovered = sorted([*PUBLIC_FIXTURE_IDS, EXCLUDED_LIVE, *ORDINARY_IDS])
    assigned_1 = [*PUBLIC_FIXTURE_IDS[:3], *ORDINARY_IDS[:2]]
    assigned_2 = [*PUBLIC_FIXTURE_IDS[3:], EXCLUDED_LIVE, ORDINARY_IDS[2]]
    return {
        "1/2": shard_cfg("1/2", discovered, assigned_1),
        "2/2": shard_cfg("2/2", discovered, assigned_2),
    }


def read_jsonl(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class SuiteProofJourney(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_root = Path(tempfile.mkdtemp(prefix="sp-journey-")).resolve()
        cls.home = cls.tmp_root / "home"
        local_bin = cls.home / ".local" / "bin"
        local_kernel = cls.home / ".local" / "share" / "agent-harness" / "obligation_kernel"
        local_bin.mkdir(parents=True)
        local_kernel.mkdir(parents=True)

        shutil.copy2(F.HELPER, local_bin / "suite-receipt")
        (local_bin / "suite-receipt").chmod(0o755)
        shutil.copy2(KERNEL / "proof_receipt.py", local_kernel / "proof_receipt.py")
        shutil.copy2(KERNEL / "proof_run.py", local_kernel / "proof_run.py")

        kgate_text = (
            SCRIPTED_KGATE_TEMPLATE
            .replace("__REAL_KGATE__", json.dumps(str(F.kgate_script())))
            .replace("__PYTHON_BIN__", json.dumps(sys.executable))
        )
        (local_bin / "kgate").write_text(kgate_text, encoding="utf-8")
        (local_bin / "kgate").chmod(0o755)

        cls.tool_bin = cls.tmp_root / "tool-bin"
        cls.tool_bin.mkdir()
        (cls.tool_bin / "python3").symlink_to(sys.executable)

        cls.template_work = cls.tmp_root / "template-work"
        cls.template_work.mkdir()
        F.git(cls.template_work, "init", "-q", "-b", "main")
        F.git(cls.template_work, "config", "gc.auto", "0")
        F.git(cls.template_work, "config", "maintenance.auto", "false")
        (cls.template_work / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        F.git(cls.template_work, "add", "-A")
        F.git(cls.template_work, "commit", "-qm", "base")
        cls.base_sha = F.git(cls.template_work, "rev-parse", "HEAD").strip()

        (cls.template_work / "scripts").mkdir()
        (cls.template_work / "scripts" / "ci-par.py").write_text(CI_PAR_SCRIPT, encoding="utf-8")
        ci_suite = cls.template_work / "scripts" / "ci-suite"
        ci_suite.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$(dirname \"$0\")/ci-par.py\" \"$@\"\n", encoding="utf-8")
        ci_suite.chmod(0o755)
        (cls.template_work / "tests" / "t3-workflows").mkdir(parents=True)
        (cls.template_work / "tests" / "t3-workflows" / "sample.py").write_text("# watched sample\n", encoding="utf-8")
        F.git(cls.template_work, "add", "-A")
        F.git(cls.template_work, "commit", "-qm", "head")
        cls.head_sha = F.git(cls.template_work, "rev-parse", "HEAD").strip()
        cls.tree_sha = F.git(cls.template_work, "rev-parse", "HEAD^{tree}").strip()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp_root, ignore_errors=True)

    def make_case(self, scenario):
        case_dir = Path(tempfile.mkdtemp(dir=self.tmp_root, prefix="case-")).resolve()
        self.addCleanup(shutil.rmtree, case_dir, True)
        work = case_dir / "work"
        state = case_dir / "state"
        shutil.copytree(self.template_work, work, symlinks=True)
        state.mkdir()
        (case_dir / "scenario.json").write_text(json.dumps(scenario), encoding="utf-8")
        return work, state

    def proof_input(self, work, *, base=None, run_id="run-1", stage="verify"):
        return {
            "workDir": str(work),
            "head": self.head_sha,
            "base": base or self.base_sha,
            "timeoutMs": 30_000,
            "runId": run_id,
            "stage": stage,
        }

    def call_node(self, state, payload):
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("KGATE_", "SUITE_RECEIPT_", "T3CODE_", "RUN_AND_WAKE_"))
        }
        env["HOME"] = str(self.home)
        env["XDG_STATE_HOME"] = str(state)
        env["PATH"] = "%s:%s" % (self.tool_bin, env.get("PATH", ""))
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        done = subprocess.run(
            ["node", "-e", NODE_DRIVER, str(LOADER), str(TS), json.dumps(payload)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def run_suite_proof(self, state, proof_input):
        return self.call_node(state, {"op": "run", "input": proof_input})

    def check_suite_proof(self, state, proof_input, ref):
        return self.call_node(state, {"op": "check", "input": proof_input, "ref": ref})["ok"]

    def test_valid_changed_discovery_and_assignment_passes_fresh_reused_and_check(self):
        work, state = self.make_case(valid_scenario())
        proof_in = self.proof_input(work)

        res1 = self.run_suite_proof(state, proof_in)
        self.assertEqual(res1["code"], 0, res1["detail"])
        self.assertFalse(res1["timedOut"])
        sp1 = res1["suiteProof"]
        self.assertEqual(sp1["outcome"], "pass")
        self.assertFalse(sp1["reused"])
        self.assertEqual(sp1["skipped"], 0)
        self.assertEqual(sp1["gitTree"], self.tree_sha)
        self.assertIn("zero skips", res1["tail"])
        self.assertIn(f"pair {sp1['key']}", res1["tail"])

        pair_file = state / "agent-ops" / "suite-pairs" / f"{sp1['key']}.json"
        self.assertTrue(pair_file.is_file())
        self.assertEqual(sha256_bytes(pair_file.read_bytes()), sp1["key"])

        kgate_rows = read_jsonl(state / "kgate" / "log.jsonl")
        self.assertEqual(len(kgate_rows), 2)
        receipt_rows = read_jsonl(state / "agent-ops" / "suite-receipts.jsonl")
        self.assertEqual(len(receipt_rows), 2)
        for row in receipt_rows:
            self.assertEqual((row["lane"], row["sub"], row["outcome"], row["exit"], row["suite"], row["tree"]),
                             ("obl-proof", "run", "pass", 0, "tests/t3-workflows", self.tree_sha))

        self.assertTrue(self.check_suite_proof(state, proof_in, sp1))
        self.assertEqual(len(read_jsonl(state / "kgate" / "log.jsonl")), 2)

        res2 = self.run_suite_proof(state, self.proof_input(work, run_id="run-2"))
        self.assertEqual(res2["code"], 0, res2["detail"])
        sp2 = res2["suiteProof"]
        self.assertEqual(sp2["outcome"], "hit")
        self.assertTrue(sp2["reused"])
        self.assertEqual(sp2["skipped"], 0)
        self.assertEqual(sp2["gitTree"], self.tree_sha)
        self.assertEqual(len(read_jsonl(state / "kgate" / "log.jsonl")), 2)

        receipt_rows_after = read_jsonl(state / "agent-ops" / "suite-receipts.jsonl")
        self.assertEqual(len(receipt_rows_after), 4)
        self.assertEqual([r["outcome"] for r in receipt_rows_after[2:]], ["hit", "hit"])
        self.assertTrue(self.check_suite_proof(state, self.proof_input(work, run_id="run-2"), sp2))

    def test_disagreeing_discovery_is_refused(self):
        scenario = valid_scenario()
        scenario["2/2"]["discovered"] = sorted([*scenario["2/2"]["discovered"], "test_extra.SuiteZ.test_extra"])
        work, state = self.make_case(scenario)

        res = self.run_suite_proof(state, self.proof_input(work))
        self.assertEqual(res["code"], -1)
        self.assertNotIn("suiteProof", res)
        self.assertIn("discovery-differs", res["detail"])

    def test_empty_assigned_shard_is_refused(self):
        discovered = sorted([*PUBLIC_FIXTURE_IDS, EXCLUDED_LIVE, *ORDINARY_IDS])
        scenario = {
            "1/2": shard_cfg("1/2", discovered, discovered),
            "2/2": shard_cfg("2/2", discovered, [], executed=[], excluded=[], public=[], ran_line="Ran 1 tests in 0.001s"),
        }
        work, state = self.make_case(scenario)

        res = self.run_suite_proof(state, self.proof_input(work))
        self.assertEqual(res["code"], -1)
        self.assertNotIn("suiteProof", res)
        self.assertIn("assigned-empty", res["detail"])

    def test_empty_executed_shard_when_only_excluded_live_is_assigned_is_refused(self):
        discovered = sorted([*PUBLIC_FIXTURE_IDS, EXCLUDED_LIVE, *ORDINARY_IDS])
        scenario = {
            "1/2": shard_cfg("1/2", discovered, [*PUBLIC_FIXTURE_IDS, *ORDINARY_IDS]),
            "2/2": shard_cfg("2/2", discovered, [EXCLUDED_LIVE], ran_line="Ran 1 tests in 0.001s"),
        }
        work, state = self.make_case(scenario)

        res = self.run_suite_proof(state, self.proof_input(work))
        self.assertEqual(res["code"], -1)
        self.assertNotIn("suiteProof", res)
        self.assertIn("executed-empty", res["detail"])

    def test_overlapping_assignments_are_refused(self):
        discovered = sorted([*PUBLIC_FIXTURE_IDS, EXCLUDED_LIVE, *ORDINARY_IDS])
        scenario = {
            "1/2": shard_cfg("1/2", discovered, [*PUBLIC_FIXTURE_IDS[:3], *ORDINARY_IDS[:2]]),
            "2/2": shard_cfg("2/2", discovered, [*PUBLIC_FIXTURE_IDS[3:], EXCLUDED_LIVE, ORDINARY_IDS[0], ORDINARY_IDS[2]]),
        }
        work, state = self.make_case(scenario)

        res = self.run_suite_proof(state, self.proof_input(work))
        self.assertEqual(res["code"], -1)
        self.assertNotIn("suiteProof", res)
        self.assertIn("assignments-overlap", res["detail"])

    def test_missing_coverage_is_refused(self):
        discovered = sorted([*PUBLIC_FIXTURE_IDS, EXCLUDED_LIVE, *ORDINARY_IDS])
        scenario = {
            "1/2": shard_cfg("1/2", discovered, [*PUBLIC_FIXTURE_IDS[:3], ORDINARY_IDS[1]]),
            "2/2": shard_cfg("2/2", discovered, [*PUBLIC_FIXTURE_IDS[3:], EXCLUDED_LIVE, ORDINARY_IDS[2]]),
        }
        work, state = self.make_case(scenario)

        res = self.run_suite_proof(state, self.proof_input(work))
        self.assertEqual(res["code"], -1)
        self.assertNotIn("suiteProof", res)
        self.assertIn("assignments-do-not-cover-discovery", res["detail"])

    def test_wrong_exclusion_is_refused(self):
        with self.subTest("excluding an ordinary test"):
            discovered = sorted([*PUBLIC_FIXTURE_IDS, EXCLUDED_LIVE, *ORDINARY_IDS])
            assigned_1 = [*PUBLIC_FIXTURE_IDS[:3], *ORDINARY_IDS[:2]]
            assigned_2 = [*PUBLIC_FIXTURE_IDS[3:], EXCLUDED_LIVE, ORDINARY_IDS[2]]
            scenario = {
                "1/2": shard_cfg("1/2", discovered, assigned_1, excluded=[ORDINARY_IDS[0]]),
                "2/2": shard_cfg("2/2", discovered, assigned_2),
            }
            work, state = self.make_case(scenario)
            res = self.run_suite_proof(state, self.proof_input(work))
            self.assertEqual(res["code"], -1)
            self.assertIn("exclusion-mismatch", res["detail"])

        with self.subTest("omitting EXCLUDED_LIVE across both legs"):
            discovered_no_live = sorted([*PUBLIC_FIXTURE_IDS, *ORDINARY_IDS])
            scenario = {
                "1/2": shard_cfg("1/2", discovered_no_live, [*PUBLIC_FIXTURE_IDS[:3], *ORDINARY_IDS[:2]]),
                "2/2": shard_cfg("2/2", discovered_no_live, [*PUBLIC_FIXTURE_IDS[3:], ORDINARY_IDS[2]]),
            }
            work, state = self.make_case(scenario)
            res = self.run_suite_proof(state, self.proof_input(work))
            self.assertEqual(res["code"], -1)
            self.assertIn("live-exclusion-not-exactly-once", res["detail"])

    def test_missing_public_fixture_is_refused(self):
        discovered = sorted([*PUBLIC_FIXTURE_IDS[:-1], EXCLUDED_LIVE, *ORDINARY_IDS])
        scenario = {
            "1/2": shard_cfg("1/2", discovered, [*PUBLIC_FIXTURE_IDS[:3], *ORDINARY_IDS[:2]]),
            "2/2": shard_cfg("2/2", discovered, [*PUBLIC_FIXTURE_IDS[3:-1], EXCLUDED_LIVE, ORDINARY_IDS[2]]),
        }
        work, state = self.make_case(scenario)

        res = self.run_suite_proof(state, self.proof_input(work))
        self.assertEqual(res["code"], -1)
        self.assertNotIn("suiteProof", res)
        self.assertIn("public-fixtures-not-six-once", res["detail"])

    def test_skips_are_refused(self):
        scenario = valid_scenario()
        scenario["2/2"]["verdict_line"] = "OK (skipped=1)"
        work, state = self.make_case(scenario)

        res = self.run_suite_proof(state, self.proof_input(work))
        self.assertEqual(res["code"], -1)
        self.assertNotIn("suiteProof", res)
        self.assertIn("skips-1", res["detail"])
        self.assertIn("host-recount-skips-1", res["detail"])

        fail_rows = [r for r in read_jsonl(state / "agent-ops" / "suite-receipts.jsonl") if r.get("outcome") == "fail"]
        self.assertEqual(len(fail_rows), 1)
        self.assertIn("skips-1", fail_rows[0]["reasons"])
        self.assertIn("host-recount-skips-1", fail_rows[0]["reasons"])

    def test_false_run_count_is_refused(self):
        scenario = valid_scenario()
        scenario["2/2"]["ran_line"] = "Ran 99 tests in 0.001s"
        work, state = self.make_case(scenario)

        res = self.run_suite_proof(state, self.proof_input(work))
        self.assertEqual(res["code"], -1)
        self.assertNotIn("suiteProof", res)
        self.assertIn("ran-count-mismatch", res["detail"])

    def test_changed_receipt_bindings_are_refused_by_check_suite_proof(self):
        work, state = self.make_case(valid_scenario())
        proof_in = self.proof_input(work)
        res = self.run_suite_proof(state, proof_in)
        self.assertEqual(res["code"], 0, res["detail"])
        sp = res["suiteProof"]
        self.assertTrue(self.check_suite_proof(state, proof_in, sp))

        pair_path = state / "agent-ops" / "suite-pairs" / f"{sp['key']}.json"
        pair = json.loads(pair_path.read_text(encoding="utf-8"))
        leg0 = pair["legs"][0]

        # Different base commit in input.
        self.assertFalse(self.check_suite_proof(state, self.proof_input(work, base=self.head_sha), sp))

        # Tampered persisted receipt binding.
        receipt_path = state / "agent-ops" / "suite-receipts" / f"{leg0['key']}.json"
        orig_receipt = receipt_path.read_bytes()
        tampered_receipt = json.loads(orig_receipt.decode("utf-8"))
        tampered_receipt["obl"]["inputs"]["binding"] = "f" * 64
        receipt_path.write_text(json.dumps(tampered_receipt), encoding="utf-8")
        self.assertFalse(self.check_suite_proof(state, proof_in, sp))
        receipt_path.write_bytes(orig_receipt)
        self.assertTrue(self.check_suite_proof(state, proof_in, sp))

        # Tampered persisted binding file.
        binding_path = state / "agent-ops" / "suite-bindings" / f"{leg0['bindingSha256']}.json"
        orig_binding = binding_path.read_bytes()
        tampered_binding = json.loads(orig_binding.decode("utf-8"))
        tampered_binding["producer"] = "tampered"
        binding_path.write_text(json.dumps(tampered_binding), encoding="utf-8")
        self.assertFalse(self.check_suite_proof(state, proof_in, sp))
        binding_path.write_bytes(orig_binding)
        self.assertTrue(self.check_suite_proof(state, proof_in, sp))

        # Tampered persisted pair record.
        orig_pair = pair_path.read_bytes()
        tampered_pair = json.loads(orig_pair.decode("utf-8"))
        tampered_pair["stage"] = "tampered"
        pair_path.write_text(json.dumps(tampered_pair), encoding="utf-8")
        self.assertFalse(self.check_suite_proof(state, proof_in, sp))
        pair_path.write_bytes(orig_pair)
        self.assertTrue(self.check_suite_proof(state, proof_in, sp))


if __name__ == "__main__":
    unittest.main()
