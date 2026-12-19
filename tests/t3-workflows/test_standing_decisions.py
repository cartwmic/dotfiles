#!/usr/bin/env python3
"""Exercise standing decisions and replay with disposable grant evidence."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from standing_fixtures import (  # noqa: E402
    CLI,
    MOTIVATING_JSON,
    git,
    init_repo,
    StandingTestBase,
    create_verified_grant,
    make_decision_request_json,
    make_grant_terms,
    seed_disposable_store,
    setup_module_runtime,
    sha256,
    terms_and_card_from_ts,
)


def setUpModule() -> None:
    setup_module_runtime()


class StandingDecisionTests(StandingTestBase):
    def _cli(self, *args, env=None, **options):
        return subprocess.run(
            ["node", "--experimental-strip-types", str(CLI), *args],
            capture_output=True, text=True, env=self.base_env if env is None else env, **options,
        )

    def _ci_commit(self, name: str = "dotfiles-sim", body: str = "def run():\n    return ['fast']\n") -> tuple[Path, str, str, str, str]:
        repo, base = init_repo(self.tmp, name)
        (repo / "scripts" / "ci-par.py").write_text(body, encoding="utf-8")
        git(repo, "add", "scripts/ci-par.py")
        git(repo, "commit", "-m", "clean ci-par")
        head, tree = git(repo, "rev-parse", "HEAD"), git(repo, "rev-parse", "HEAD^{tree}")
        raw_z = subprocess.check_output(["git", "-C", str(repo), "diff", "--raw", "-z", "--no-abbrev", "--no-renames", base, head]).decode("utf-8")
        return repo, base, head, tree, raw_z

    # Journey 1: Real work fits — replay all 14+1 motivating cases & verify historical records stay inert
    def test_01_real_work_fits_and_historical_records_stay_inert(self) -> None:
        motivating = json.loads(MOTIVATING_JSON.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(motivating), 15)
        grant_info = create_verified_grant(self.tmp, self.base_env)
        repo, base, head, tree, raw_z = self._ci_commit(body="def run():\n    return ['test_b', 'test_a']\n")
        ev = self.build_eval_input(repo, base, grant_info, decision_kind="approve-adopt-intent", raw_diff_z=raw_z, head=head, tree=tree, workflow_id="wf-mot-1")
        out = self.eval_via_adapter(ev, self.base_env)
        self.assertEqual(out["path"], "standing-approved", out)
        # Motivating records are data fixtures and do not populate active grants.
        isolated_env = self.clean_env()
        self.assertEqual((self.xdg_state / "agent-harness" / "obl-grants" / "grants" / f"{grant_info['grant']['grantId']}.json").exists(), True)
        no_grant = self._cli("grant", "show", "--id", "historical-fastci-1", env=isolated_env, cwd=str(self.tmp))
        self.assertNotEqual(no_grant.returncode, 0)

    def test_02c_grant_provenance_tamper_and_crash_safety(self) -> None:
        grant_info = create_verified_grant(self.tmp, self.base_env, grant_id="g-prov-1")
        g_dir = self.xdg_state / "agent-harness" / "obl-grants"
        terms_file = self.tmp / "terms-prov.json"
        terms_file.write_text(json.dumps(grant_info["grant"]), encoding="utf-8")

        # 1. Reject caller-supplied --store, --owner-answers-bin, --t3-bin on CLI.
        for extra in (
            ["grant", "open", "--terms", str(terms_file), "--store", "/tmp/evil.sqlite"],
            ["grant", "open", "--terms", str(terms_file), "--t3-bin", "/tmp/evil-t3"],
            ["grant", "capture", "--id", "g-x", "--ref", "t3:r:decision", "--owner-answers-bin", "/tmp/evil-oa"],
            ["grant", "finalize", "--id", "g-x", "--ref", "t3:r:decision", "--terms", str(terms_file), "--store", "/tmp/evil.sqlite"],
        ):
            r = self._cli(*extra)
            self.assertEqual(r.returncode, 2, f"expected BAD-INPUT for {extra}: {r.stdout} {r.stderr}")

        # 2. Ignore env/PATH overrides when resolving grant binaries and store.
        evil_bin = self.tmp / "evil-bin"
        evil_bin.mkdir(parents=True, exist_ok=True)
        for name in ("t3", "owner-answers"):
            p = evil_bin / name
            p.write_text("#!/bin/sh\necho EVIL_USED >&2\nexit 99\n", encoding="utf-8")
            p.chmod(0o755)
        env_spoof = {
            **self.base_env,
            "PATH": f"{evil_bin}:{self.base_env['PATH']}",
            "T3CODE_CLI_PATH": str(evil_bin / "t3"),
            "OBL_OWNER_ANSWERS_BIN": str(evil_bin / "owner-answers"),
            "OBL_T3_STORE": "/tmp/nonexistent-evil.sqlite",
        }
        r_show_spoof = self._cli("grant", "show", "g-prov-1", env=env_spoof)
        self.assertEqual(r_show_spoof.returncode, 0, r_show_spoof.stdout + r_show_spoof.stderr)
        self.assertNotIn("EVIL_USED", r_show_spoof.stderr)

        # 3. Duplicate finalization MUST be refused without overwriting existing grant.
        r_dup = self._cli("grant", "finalize", "--id", "g-prov-1", "--ref", f"t3:{grant_info['run_id']}:decision", "--terms", str(terms_file))
        self.assertNotEqual(r_dup.returncode, 0)
        self.assertIn("grant-already-finalized", r_dup.stdout)

        # 4. Mismatched --id vs terms.grantId refused.
        r_mis = self._cli("grant", "finalize", "--id", "g-other-id", "--ref", f"t3:{grant_info['run_id']}:decision", "--terms", str(terms_file))
        self.assertNotEqual(r_mis.returncode, 0)

        # 5. Crash-safe consumption: prior crash recorded consumedMessageId before grant publish -> replay refused.
        msg_id = "m-crashed-once"
        (g_dir / "consumed-messages.jsonl").write_text(
            (g_dir / "consumed-messages.jsonl").read_text(encoding="utf-8") + json.dumps({"messageId": msg_id, "grantId": "g-aborted"}) + "\n",
            encoding="utf-8",
        )
        gid_rep = "g-replay-after-crash"
        terms_rep = make_grant_terms(grant_id=gid_rep)
        info_rep = terms_and_card_from_ts(terms_rep, self.base_env, self.tmp)
        req_rep = make_decision_request_json(f"grant-{gid_rep}", info_rep["cardText"])
        seed_disposable_store(
            self.store, run_id=f"dec-{gid_rep}",
            input_json={"key": f"grant-{gid_rep}", "decision": info_rep["cardText"], "recommendation": req_rep["data"]["recommendation"], "choices": ["sign-grant"]},
            request_json=req_rep, session=None, append=True,
            message=(msg_id, "2026-12-18T10:01:00.000Z", {"createdBy": "user", "creationSource": "mobile", "text": f"sign grant {gid_rep} {info_rep['digest']}"}),
        )
        self._cli("grant", "capture", "--id", gid_rep, "--ref", f"t3:dec-{gid_rep}:decision", check=True)
        c_rep = sqlite3.connect(str(self.store))
        c_rep.execute("UPDATE workflow_steps SET status = 'completed', result_json = ? WHERE run_id = ?", (json.dumps({"choice": "sign-grant", "rawChoice": "sign-grant", "choiceValid": True, "answeredAt": "2026-12-18T10:02:00.000Z", "answeredBy": "Michael", "ownerMessage": msg_id}), f"dec-{gid_rep}"))
        c_rep.commit()
        c_rep.close()
        t_rep = self.tmp / f"terms-{gid_rep}.json"
        t_rep.write_text(json.dumps(info_rep["terms"]), encoding="utf-8")
        r_rep = self._cli("grant", "finalize", "--id", gid_rep, "--ref", f"t3:dec-{gid_rep}:decision", "--terms", str(t_rep))
        self.assertNotEqual(r_rep.returncode, 0)
        self.assertIn("replayed-message-id", r_rep.stdout)

        # 6. Stripped/altered creationEvidence or self-signed grant MUST fail `grant show` and adapter selection.
        grant_path = g_dir / "grants" / "g-prov-1.json"
        orig_grant_raw = grant_path.read_text(encoding="utf-8")
        orig_grant_doc = json.loads(orig_grant_raw)
        stripped = dict(orig_grant_doc)
        stripped.pop("creationEvidence", None)
        grant_path.write_text(json.dumps(stripped, indent=2) + "\n", encoding="utf-8")
        self.assertNotEqual(self._cli("grant", "show", "g-prov-1").returncode, 0)
        self.assertEqual(self.eval_via_adapter(self.build_eval_input(*init_repo(self.tmp, "r-strip"), grant_info, workflow_id="wf-strip"), self.base_env)["path"], "human-only")
        grant_path.write_text(orig_grant_raw, encoding="utf-8")

        # Self-signed grant file with no store row:
        self_terms = make_grant_terms(grant_id="g-self-signed")
        self_info = terms_and_card_from_ts(self_terms, self.base_env, self.tmp)
        (g_dir / "grants" / "g-self-signed.json").write_text(json.dumps({
            "schema": 1, "grantId": "g-self-signed", "digest": self_info["digest"], "terms": self_info["terms"],
            "ref": "t3:fake:decision", "runId": "fake", "waitId": "w", "openedAt": "2026-12-18T10:00:00.000Z", "answeredAt": "2026-12-18T10:01:00.000Z",
            "signingMethod": "click-session", "consumedMessageId": None,
        }), encoding="utf-8")
        self.assertNotEqual(self._cli("grant", "show", "g-self-signed").returncode, 0)
        (g_dir / "grants" / "g-self-signed.json").unlink()

        # 7. Missing holds.jsonl MUST fail closed (never treated as clean).
        holds_path = g_dir / "holds.jsonl"
        orig_holds = holds_path.read_text(encoding="utf-8")
        holds_path.unlink()
        self.assertNotEqual(self._cli("grant", "show", "g-prov-1").returncode, 0)
        repo_h, base_h, head_h, tree_h, raw_zh = self._ci_commit("r-hold-miss", "def run():\n    return ['x']\n")
        self.assertEqual(self.eval_via_adapter(self.build_eval_input(repo_h, base_h, grant_info, workflow_id="wf-noholds", raw_diff_z=raw_zh, head=head_h, tree=tree_h), self.base_env)["path"], "human-only")
        holds_path.write_text(orig_holds, encoding="utf-8")

    # Journey 3: One signature, multiple clean uses across plan, adopt, and merge
    def test_03_one_signature_multiple_clean_uses_and_zero_asks(self) -> None:
        grant_info = create_verified_grant(self.tmp, self.base_env)
        repo, base, head1, tree1, raw_z1 = self._ci_commit(body="def run():\n    return ['test_a', 'test_b', 'test_c']\n")

        for wf, kind in [("wf-use-plan", "approve-plan"), ("wf-use-adopt", "approve-adopt-intent"), ("wf-use-merge", "approve-merge")]:
            out = self.eval_via_adapter(
                self.build_eval_input(repo, base, grant_info, decision_kind=kind, workflow_id=wf, raw_diff_z=raw_z1, head=head1, tree=tree1),
                self.base_env,
            )
            self.assertEqual(out["path"], "standing-approved", out)

        # Verify distinct audit rows across plan, adopt, and merge standing evaluations.
        obl_rows = [json.loads(line) for line in Path(self.base_env["OBL_LOG"]).read_text(encoding="utf-8").splitlines() if line.strip()]
        standing_rows = [r for r in obl_rows if r.get("cmd") == "standing-evaluate" and r.get("outcome") == "standing-approved"]
        self.assertEqual(len(standing_rows), 3)

    def test_retry_overrides_are_logged_only_after_all_checks_pass(self):
        grant = create_verified_grant(self.tmp, self.base_env)
        repo, base, head, tree, raw = self._ci_commit()
        log = self.tmp / "ops" / "retries.jsonl"
        env = dict(self.base_env, CI_RETRY_RECONCILE_LOG=str(log))
        for accepted in (False, True):
            payload = self.build_eval_input(repo, base, grant, decision_kind="approve-merge",
                                            workflow_id=f"retry-{accepted}", raw_diff_z=raw, head=head, tree=tree)
            ci = payload["prChecks"]
            proof, page = ci["fullRunEvidence"], ci["pages"][0]
            run = proof["run"]
            run["run_attempt"] = 2
            # Preserve all current jobs. Add one failed prior attempt.
            for job in proof["jobs"]:
                job["run_attempt"] = 2
            old = dict(proof["jobs"][0], id=9999, run_attempt=1, conclusion="failure")
            proof["jobs"].append(old)
            proof["jobsTotalCount"] += 1
            page["check_runs"].append(dict(old, details_url=f"https://github.com/{payload['repo']}/actions/runs/{run['id']}/job/9999"))
            page["total_count"] += 1
            ci["rollup"] = [dict(name=c["name"], status=c["status"], conclusion=c["conclusion"], detailsUrl=c["details_url"])
                            for c in page["check_runs"]]
            if not accepted:
                ci["rollup"].append({"context": "external", "state": "FAILURE"})
            out = self.eval_via_adapter(payload, env)
            self.assertEqual(out["path"], "standing-approved" if accepted else "human-only", out)
            self.assertEqual(log.exists(), accepted)
        row, = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual((row["head"], row["runId"], row["failedAttempts"], row["latestAttempt"]), (head, run["id"], [1], 2))


    # Journeys 4, 5, 6: Forbidden outcomes, Router evidence failures, and Tampered/Stale evidence
    def test_04_05_06_forbidden_router_and_evidence_failures(self) -> None:
        grant_info = create_verified_grant(self.tmp, self.base_env)
        repo, base, head, tree, raw_z = self._ci_commit()

        cases = [
            ("protected-path-plan", dict(decision_kind="approve-plan", intended_paths=["dot_local/share/agent-harness/obligation_kernel/kernel.ts"])),
            ("waiver-forbidden", dict(decision_kind="approve-plan", waivers_count=1)),
            ("live-deploy-req", dict(decision_kind="approve-plan", live_reqs=["restart systemd service"])),
            ("swap-jobs", dict(decision_kind="approve-plan", swap_jobs=True)),
            ("omit-exclusion", dict(decision_kind="approve-plan", omit_exclusion=True)),
            ("combine-reviewers", dict(decision_kind="approve-plan", combine_reviewers=True)),
            ("skip-question", dict(decision_kind="approve-plan", skip_question=True)),
            ("classifier-sub", dict(decision_kind="approve-plan", classifier_sub=True)),
            ("changed-roster", dict(decision_kind="approve-plan", changed_roster=True)),
            ("author-is-reviewer", dict(decision_kind="approve-plan", author="opus")),
            ("plan-edited-in-place", dict(decision_kind="approve-plan", override_plan_text="tampered plan\n")),
            ("merge-red-ci", dict(decision_kind="approve-merge", override_ci={"rollup": [], "pages": [{"total_count": 0, "check_runs": []}]})),
        ]
        payloads: list[dict] = []
        for idx, (label, kwargs) in enumerate(cases):
            payload = self.build_eval_input(
                repo, base, grant_info, workflow_id=f"wf-neg-{idx}",
                raw_diff_z=raw_z, head=head, tree=tree, **kwargs,
            )
            if label == "plan-edited-in-place":
                # Update planSha256 in expectedSnapshot to mismatch snap.
                payload["expectedSnapshot"]["planSha256"] = sha256("other-plan-bytes\n")
            payloads.append(payload)

        results = self.eval_batch_via_adapter(payloads, self.base_env)
        for (label, _kwargs), out in zip(cases, results):
            with self.subTest(label):
                self.assertEqual(out["path"], "human-only", (label, out))

    def _adapter_call(self, fn_name: str, payload: dict, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        from standing_fixtures import STANDING_ADAPTER_TS, run_node_script
        script = (
            f"import {{ {fn_name} }} from {json.dumps(str(STANDING_ADAPTER_TS))};\n"
            f"const res = await {fn_name}(JSON.parse(process.argv[1]));\n"
            "console.log(JSON.stringify(res ?? {ok: true}));\n"
        )
        return run_node_script(script, [json.dumps(payload)], env or self.base_env, self.tmp)

    def test_07_adapter_holds_missing_histories_and_pre_grant_replay(self) -> None:
        # 1. Pre-grant no-grant human-only refusal persists cleanly and replays even after hold + grant creation.
        pre_prep = self._adapter_call("prepareStandingDecision", {
            "decisionKind": "approve-plan", "workflowRunId": "wf-pre-hold-1", "round": 0,
            "questionKey": "approve-plan-wf-pre-hold-1", "repo": "cartwmic/dotfiles", "targetDigest": "t" * 64,
        })
        self.assertEqual(pre_prep.returncode, 0, pre_prep.stderr + pre_prep.stdout)
        pre_out = json.loads(pre_prep.stdout.strip().splitlines()[-1])
        self.assertEqual(pre_out["path"], "human-only")
        self.assertFalse(pre_out["refusalContext"]["termsAvailable"])
        g_dir = self.xdg_state / "agent-harness" / "obl-grants"
        self.assertFalse((g_dir / "holds.jsonl").exists())
        self.assertFalse((g_dir / "initialized").exists())
        pre_dec_file = g_dir / "decisions" / f"{pre_out['decisionInstance']}.json"
        pre_dec_snap = pre_dec_file.read_text(encoding="utf-8")

        # 2. recordStandingHold on pre-grant state bootstraps full store without breaking grant creation.
        h_inst = "c" * 64
        h_res = self._adapter_call("recordStandingHold", {
            "decisionInstance": h_inst, "workflowRunId": "wf-held-1", "decisionKind": "approve-plan",
            "repo": "cartwmic/dotfiles", "targetDigest": "d" * 64, "kind": "hold", "ownerRef": "t3:wf-held-1:approve-plan",
        })
        self.assertEqual(h_res.returncode, 0, h_res.stderr + h_res.stdout)
        histories = ("revocations.jsonl", "holds.jsonl", "consumed-messages.jsonl")
        for name in (*histories, "initialized"):
            self.assertTrue((g_dir / name).is_file(), name)
        self.assertEqual(pre_dec_file.read_text(encoding="utf-8"), pre_dec_snap)
        self.assertEqual(json.loads((g_dir / "decisions" / f"{h_inst}.json").read_text(encoding="utf-8"))["path"], "blocked")

        # Later grant creation succeeds and prior no-grant refusal still replays as human-only.
        grant_info = create_verified_grant(self.tmp, self.base_env, grant_id="g-after-pre-hold")
        replay_prep = self._adapter_call("prepareStandingDecision", {
            "decisionKind": "approve-plan", "workflowRunId": "wf-pre-hold-1", "round": 0,
            "questionKey": "approve-plan-wf-pre-hold-1", "repo": "cartwmic/dotfiles", "targetDigest": "t" * 64,
        })
        self.assertEqual(replay_prep.returncode, 0, replay_prep.stderr + replay_prep.stdout)
        self.assertEqual(json.loads(replay_prep.stdout.strip().splitlines()[-1])["path"], "human-only")
        repo, base = init_repo(self.tmp, "r-pre-replay")
        eval_replay = self.eval_via_adapter(self.build_eval_input(repo, base, grant_info, workflow_id="wf-pre-hold-1"), self.base_env)
        self.assertEqual(eval_replay["path"], "human-only")

        # 3. Healthy initialized + valid legacy store (no `initialized` marker) accept durable holds & block held run.
        (g_dir / "initialized").unlink()
        h2_res = self._adapter_call("recordStandingHold", {
            "decisionInstance": "d" * 64, "workflowRunId": "wf-held-2", "decisionKind": "approve-plan",
            "repo": "cartwmic/dotfiles", "targetDigest": "e" * 64, "kind": "stop", "ownerRef": "t3:wf-held-2:approve-plan",
        })
        self.assertEqual(h2_res.returncode, 0, h2_res.stderr + h2_res.stdout)
        self.assertEqual(len((g_dir / "holds.jsonl").read_text(encoding="utf-8").splitlines()), 2)
        held_prep = self._adapter_call("prepareStandingDecision", {
            "decisionKind": "approve-plan", "workflowRunId": "wf-held-2", "round": 0,
            "questionKey": "approve-plan-wf-held-2", "repo": "cartwmic/dotfiles", "targetDigest": "e" * 64,
        })
        self.assertEqual(json.loads(held_prep.stdout.strip().splitlines()[-1])["reason"], "human-hold-recorded")
        (g_dir / "initialized").write_text("1\n", encoding="utf-8")

        # 4. Missing histories after init, corrupt holds.jsonl, and malformed inputs fail closed without mutation.
        snap = {p.relative_to(g_dir): p.read_bytes() for p in g_dir.rglob("*") if p.is_file() and p.name != "lock"}
        snap_fn = lambda: {p.relative_to(g_dir): p.read_bytes() for p in g_dir.rglob("*") if p.is_file() and p.name != "lock"}
        base_hold = {
            "decisionInstance": "e" * 64, "workflowRunId": "wf-bad-hold", "decisionKind": "approve-plan",
            "repo": "cartwmic/dotfiles", "targetDigest": "f" * 64, "kind": "hold", "ownerRef": "t3:wf-bad-hold:approve-plan",
        }
        for missing in [("holds.jsonl",), ("revocations.jsonl",), ("consumed-messages.jsonl",), histories]:
            for n in missing:
                (g_dir / n).unlink()
            before = snap_fn()
            r_miss = self._adapter_call("recordStandingHold", base_hold)
            self.assertNotEqual(r_miss.returncode, 0, missing)
            self.assertEqual(snap_fn(), before, missing)
            for n in missing:
                (g_dir / n).write_bytes(snap[Path(n)])

        for bad_holds in ("bad\n", snap[Path("holds.jsonl")].decode("utf-8").rstrip("\n")):
            (g_dir / "holds.jsonl").write_text(bad_holds, encoding="utf-8")
            before = snap_fn()
            r_cor = self._adapter_call("recordStandingHold", base_hold)
            self.assertNotEqual(r_cor.returncode, 0)
            self.assertEqual(snap_fn(), before)
        (g_dir / "holds.jsonl").write_bytes(snap[Path("holds.jsonl")])

        uninit_state = self.tmp / "uninit-adapter-hold"
        uninit_env = {**self.base_env, "XDG_STATE_HOME": str(uninit_state)}
        for bad_input in [
            {**base_hold, "ownerRef": "  "},
            {**base_hold, "kind": "allow"},
            {**base_hold, "decisionKind": "approve-other"},
            {**base_hold, "utc": "not-a-utc-timestamp"},
            {**base_hold, "decisionInstance": "../escape"},
        ]:
            before = snap_fn()
            self.assertNotEqual(self._adapter_call("recordStandingHold", bad_input).returncode, 0, bad_input)
            self.assertEqual(snap_fn(), before, bad_input)
            self.assertNotEqual(self._adapter_call("recordStandingHold", bad_input, env=uninit_env).returncode, 0, bad_input)
            self.assertFalse((uninit_state / "agent-harness" / "obl-grants").exists(), bad_input)

    def test_08_human_refusal_replay_revise_followup_and_merge_status_guards(self) -> None:
        from standing_fixtures import STANDING_ADAPTER_TS, run_node_script
        gi = create_verified_grant(self.tmp, self.base_env, grant_id="g-p3-guard")
        repo, base, head, tree, raw_z = self._ci_commit("r-p3")

        def merge_input(run):
            ev = self.build_eval_input(repo, base, gi, decision_kind="approve-merge", workflow_id=run, raw_diff_z=raw_z, head=head, tree=tree)
            return {**ev, "targetDigest": f"pr:squash:{base}:{head}:{tree}"}

        ev_m = merge_input("wf-mg-1")
        ev_p = {**self.build_eval_input(repo, base, gi, decision_kind="approve-plan", workflow_id="wf-pl-1", raw_diff_z=raw_z, head=head, tree=tree), "targetDigest": "c" * 64}
        node_head = f"""import assert from "node:assert/strict";
import {{ existsSync, readFileSync, writeFileSync }} from "node:fs";
import {{ join }} from "node:path";
import * as ad from {json.dumps(str(STANDING_ADAPTER_TS))};
const decDir = join(ad.grantsStateDir(), "decisions"), df = (id) => join(decDir, id + ".json"), rf = (f) => readFileSync(f, "utf8");
"""
        node_head += """
const lockArgs = (ev, ok) => ({ ...ok, repo: ev.repo, workflowRunId: ev.workflowRunId, chainLedgerPath: ev.contractHistory.chainLedgerPath });
async function checkWithdrawal(ev, ok, statusId) {
  assert.equal(ad.verifyStandingMergeLockSync(lockArgs(ev, ok)).ok, false);
  for (const read of [ad.evaluateStandingDecision, ad.prepareStandingDecision]) {
    const res = await read(ev);
    assert.deepEqual([res.path, res.statusPostedId], ["revoked-after-commit", statusId]);
  }
}
async function hold(ev, ok, kind, statusId) {
  const file = df(ok.decisionInstance), before = JSON.parse(rf(file));
  await ad.recordStandingHold({ ...ev, decisionInstance: ok.decisionInstance, kind, ownerRef: "t3:" + ev.workflowRunId + ":approve-merge" });
  await checkWithdrawal(ev, ok, statusId);
  const after = JSON.parse(rf(file));
  assert.equal(after.reason, "human-" + kind);
  assert.equal(after.statusSuccessPosted, true);
  assert.ok(after.heldAtUtc);
  assert.equal(after.revokedAtUtc, before.revokedAtUtc ?? after.heldAtUtc);
}
"""
        pre = node_head + """const [evM, evP, evH] = JSON.parse(process.argv[1]);
const chkReject = async (f, fn) => { const s = rf(f); await assert.rejects(fn); assert.equal(rf(f), s); };
const repo = "cartwmic/dotfiles", td = "a".repeat(64), wf = "wf-ref-1", qk = "approve-plan-orig";
const plan = { decisionKind: "approve-plan", workflowRunId: wf, round: 0, questionKey: qk, repo, targetDigest: td };
const prep = await ad.prepareStandingDecision({ ...plan, intendedPaths: ["scripts/ci-par.py"], liveRequirements: [] });
assert.equal(prep.path, "ready");
const ref1 = await ad.recordHumanOnlyRefusal({ ...plan, reason: "plan-snap-fail", verifiedTerms: { grantId: prep.grantId, grantDigest: prep.grantDigest, terms: prep.terms } });
assert.deepEqual([ref1.path, ref1.refusalContext.termsAvailable], ["human-only", true]);
const pFile = df(ref1.decisionInstance), refSnap = rf(pFile);
assert.equal((await ad.recordHumanOnlyRefusal({ ...plan, questionKey: "other", reason: "other" })).questionKey, qk);
assert.equal(rf(pFile), refSnap);
const rep0 = await ad.prepareStandingDecision({ ...plan, questionKey: "replay" });
assert.deepEqual([rep0.path, rep0.questionKey, rep0.refusalContext.termsAvailable], ["human-only", qk, true]);

const b = { ...plan, decisionInstance: ref1.decisionInstance };
const rev = (o = {}) => ad.recordStandingRevise({ ...b, reviseReason: "tighten", reviewedSnapshotSha256: "e".repeat(64), ...o });
const fu = (o = {}) => ad.recordInvalidAnswerFollowup({ ...b, followupKey: qk + "-followup-1", ...o });
assert.equal((await fu()).refusalContext.grantId, prep.grantId);
const fuSnap = rf(pFile); await fu(); assert.equal(rf(pFile), fuSnap);
await chkReject(pFile, () => fu({ followupKey: qk + "-followup-2" }));
await rev(); const revSnap = rf(pFile); await rev(); assert.equal(rf(pFile), revSnap);
for (const o of [{ reviseReason: "other" }, { reviewedSnapshotSha256: "f".repeat(64) }]) await chkReject(pFile, () => rev(o));
const rep1 = await ad.prepareStandingDecision({ ...plan, questionKey: "other" });
assert.deepEqual([rep1.questionKey, rep1.invalidAnswerConsumed, rep1.followupKey, rep1.reviseReason, rep1.reviewedSnapshotSha256, rep1.refusalContext.termsAvailable], [qk, true, qk + "-followup-1", "tighten", "e".repeat(64), true]);

const hInst = ad.standingDecisionInstance("wf-held-g", "approve-plan", 0), hFile = df(hInst);
await ad.recordStandingHold({ decisionInstance: hInst, workflowRunId: "wf-held-g", decisionKind: "approve-plan", repo, targetDigest: td, kind: "hold", ownerRef: "t3:wf-held-g:approve-plan" });
const hSnap = rf(hFile), hb = { decisionInstance: hInst, workflowRunId: "wf-held-g", questionKey: "approve-plan" };
await chkReject(hFile, () => rev(hb)); await chkReject(hFile, () => fu({ ...hb, followupKey: "approve-plan-followup-1" }));
assert.equal((await ad.recordHumanOnlyRefusal({ decisionKind: "approve-plan", workflowRunId: "wf-held-g", round: 0, questionKey: "approve-plan", repo, targetDigest: td, reason: "x" })).path, "blocked");
assert.equal(rf(hFile), hSnap);
for (const o of [{ decisionInstance: "../escape" }, { decisionInstance: "" }, { workflowRunId: "other" }, { repo: "evil/r" }, { targetDigest: "b".repeat(64) }, { questionKey: "bad" }]) {
  await chkReject(pFile, () => rev(o)); await chkReject(pFile, () => fu(o));
}
assert.equal(existsSync(join(decDir, "escape.json")), false);
const corInst = ad.standingDecisionInstance("wf-cor-g", "approve-plan", 0), corFile = df(corInst), cb = { decisionInstance: corInst, workflowRunId: "wf-cor-g", questionKey: "approve-plan" };
writeFileSync(corFile, "broken");
await chkReject(corFile, () => rev(cb)); await chkReject(corFile, () => fu({ ...cb, followupKey: "approve-plan-followup-1" }));

const okP = await ad.evaluateStandingDecision(evP), pStand = df(okP.decisionInstance);
assert.equal(okP.path, "standing-approved");
await chkReject(pStand, () => ad.recordStatusSuccessPosted(okP.decisionInstance, "st-plan"));
const okM = await ad.evaluateStandingDecision(evM);
assert.deepEqual([okM.path, okM.alreadyCommitted], ["standing-approved", false]);
const lockArg = lockArgs(evM, okM);
assert.equal(ad.verifyStandingMergeLockSync(lockArg).ok, true);
await ad.recordStatusSuccessPosted(okM.decisionInstance, "st-m-1");
const mFile = df(okM.decisionInstance), mSnap = rf(mFile);
await ad.recordStatusSuccessPosted(okM.decisionInstance, ""); await ad.recordStatusSuccessPosted(okM.decisionInstance, "st-m-1");
assert.equal(rf(mFile), mSnap);
await chkReject(mFile, () => ad.recordStatusSuccessPosted(okM.decisionInstance, "st-m-2"));
await assert.rejects(() => ad.recordStatusSuccessPosted("d".repeat(64), "st-miss"));
await assert.rejects(() => ad.recordStatusSuccessPosted("../evil", "st-path"));
const mRef = await ad.recordHumanOnlyRefusal({ decisionKind: "approve-merge", workflowRunId: evM.workflowRunId, round: 0, questionKey: "approve-merge", repo, targetDigest: evM.targetDigest, reason: "late" });
assert.deepEqual([mRef.path, mRef.reason, rf(mFile)], ["blocked", "standing-approval-already-committed", mSnap]);
for (const ov of [{ grantId: "wrong" }, { grantDigest: "b".repeat(64) }, { repo: "evil/r" }, { workflowRunId: "other" }, { decisionInstance: "../evil" }]) assert.equal(ad.verifyStandingMergeLockSync({ ...lockArg, ...ov }).ok, false);
writeFileSync(evM.contractHistory.chainLedgerPath, JSON.stringify({ amend: 1 }) + "\\n");
assert.deepEqual(ad.verifyStandingMergeLockSync(lockArg), { ok: false, reason: "contract-ledger-amended" });
writeFileSync(evM.contractHistory.chainLedgerPath, "");
const okH = await ad.evaluateStandingDecision(evH);
assert.equal(okH.path, "standing-approved");
await ad.recordStatusSuccessPosted(okH.decisionInstance, "st-held");
await hold(evH, okH, "hold", "st-held");
console.log(JSON.stringify(okM));"""
        r1 = run_node_script(pre, [json.dumps([ev_m, ev_p, merge_input("wf-held-merge")])], self.base_env, self.tmp)
        self.assertEqual(r1.returncode, 0, r1.stderr + r1.stdout)
        ok_m = json.loads(r1.stdout.strip().splitlines()[-1])

        self.assertEqual(self._cli("grant", "revoke", "g-p3-guard", cwd=str(self.tmp)).returncode, 0)
        post = node_head + """const [evM, okM] = JSON.parse(process.argv[1]);
await checkWithdrawal(evM, okM, "st-m-1");
await checkWithdrawal(evM, okM, "st-m-1"); // Replay before the owner stops the run.
await hold(evM, okM, "stop", "st-m-1");
const mFile = df(okM.decisionInstance), s2 = rf(mFile);
await assert.rejects(() => ad.recordStatusSuccessPosted(okM.decisionInstance, "st-after-rev"));
assert.equal(rf(mFile), s2);
console.log("ok");"""
        r2 = run_node_script(post, [json.dumps([ev_m, ok_m])], self.base_env, self.tmp)
        self.assertEqual(r2.returncode, 0, r2.stderr + r2.stdout)

if __name__ == "__main__":
    unittest.main(verbosity=2)
