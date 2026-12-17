#!/usr/bin/env python3
"""Standalone Trust Step 2.3b v5 replay command (Stage 1 verify + Stage 2 --live run)."""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path: sys.path.insert(0, _HERE)

from eval_core import (  # noqa: E402
    EvalError,
    aggregate_benchmark_hits,
    build_independent_roster,
    canonical_json_bytes,
    canonical_sha256,
    evaluate_escalation_recall,
    evaluate_matched_cost,
    evaluate_merge_1810,
    evaluate_plan_1845,
    filter_verified_citations,
    load_pins,
    loads_strict_json,
    match_roster,
    need,
    number_plan_proposal,
    parse_diff_hunks,
    partition_privacy,
    read_pinned_private_bytes,
    route_screen_result,
    select_failure_control_artifacts,
    summarize_arm_telemetry,
    verify_adjudication_provenance,
    verify_failure_controls,
    verify_matched_arms,
    verify_population_strata,
    verify_seal_predates_screen,
)
from eval_transport import run_live_evaluation, run_synthetic_transport_checks  # noqa: E402
from extract import resolve_tree, sha256_text  # noqa: E402


def _default_state_root() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local/state"))
    return base / "agent-harness/trust-2-3b"


def _expect_refusal(fn: Any, label: str) -> None:
    try:
        fn()
    except EvalError:
        return
    raise EvalError(f"expected refusal did not fire: {label}")


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def _load_receipt_dir(folder: Path, keys: set[str]) -> dict[str, tuple[dict[str, Any], str]]:
    out: dict[str, tuple[dict[str, Any], str]] = {}
    for aid in sorted(keys):
        p = folder / f"{aid}.json"
        st = p.lstat()
        need(not p.is_symlink() and (st.st_mode & 0o077) == 0, f"bad permissions on {p.name}")
        raw = p.read_bytes()
        out[aid] = (loads_strict_json(raw), hashlib.sha256(raw).hexdigest())
    return out


def _load_and_verify_sealed_evidence(repo_root: Path, private_root: Path, state_root: Path) -> dict[str, Any]:
    pins = load_pins()
    _ = resolve_tree(str(repo_root), "HEAD")
    sealed = private_root / "pins/sealed"
    blind_dir = private_root / "pins/blind"
    pending_dir = private_root / "pins/pending"
    pin_map = pins["pins"]

    history_rows = [
        loads_strict_json(line)
        for line in read_pinned_private_bytes(sealed / "history.jsonl", pin_map["history"]).splitlines()
        if line.strip()
    ]
    history_summary = loads_strict_json(read_pinned_private_bytes(sealed / "history-summary.json", pin_map["history_summary"]))
    strata = loads_strict_json(read_pinned_private_bytes(sealed / "strata.json", pin_map["strata"]))
    selected_pop = verify_population_strata(history_rows, history_summary, strata, pins)

    archive_rows = [
        loads_strict_json(line)
        for line in read_pinned_private_bytes(sealed / "archive-350e64a72e60.jsonl", pin_map["archive"]).splitlines()
        if line.strip()
    ]
    expected = loads_strict_json(read_pinned_private_bytes(sealed / "expected-rows.json", pin_map["expected_rows"]))

    # Independent roster derived strictly before inspecting plan-labels.json
    independent = build_independent_roster(strata, archive_rows, pins)
    match_roster(expected["rows"], independent["rows"])
    need(canonical_sha256(independent) == pin_map["expected_rows"], "independent roster canonical hash mismatch")

    # Prove refusal at 1,805 rows with all 301 artifacts present, plus duplicate and privacy alteration
    rows_1805 = expected["rows"][1:]
    need(len(rows_1805) == 1805 and len({r["artifact_id"] for r in rows_1805}) == 301, "1805 control setup invalid")
    _expect_refusal(lambda: match_roster(expected["rows"], rows_1805), "1805-row deletion")
    _expect_refusal(lambda: match_roster(expected["rows"], expected["rows"][:-1] + [expected["rows"][-2]]), "duplicate row")
    _expect_refusal(
        lambda: match_roster(expected["rows"], [dict(r, privacy="openrouter-eligible") for r in expected["rows"]]),
        "privacy alteration",
    )

    protected_ids = set(pins["protected_artifact_ids"])
    eligible_rows, protected_rows = partition_privacy(expected["rows"], protected_ids)
    need(len(eligible_rows) == pins["counts"]["eligible_rows"] and len(protected_rows) == pins["counts"]["protected_rows"], "privacy partition counts")

    # Load pending candidate packets (301) and approved blind packets (301)
    pending_entries = [
        loads_strict_json(line)
        for line in read_pinned_private_bytes(sealed / "pending-35ff48b1e2fa.jsonl", pin_map["pending_candidates"]).splitlines()
        if line.strip()
    ]
    need(len(pending_entries) == pins["counts"]["selected_plans"], "pending entry count mismatch")
    pending_packets: dict[str, dict[str, str]] = {}
    for entry in pending_entries:
        need(entry.get("approved_for_inference") is False, "pending packet must have approved_for_inference=false")
        pkt = loads_strict_json(read_pinned_private_bytes(pending_dir / f"{entry['candidate']}.json", entry["candidate"]))
        need(set(pkt) == {"proposal", "requirement"}, "invalid pending packet fields")
        pending_packets[entry["source"]] = pkt
    need(set(pending_packets) == set(selected_pop), "pending packets set mismatch")

    blind_index = loads_strict_json(read_pinned_private_bytes(sealed / "approved-blind-inputs.json", pin_map["approved_blind_inputs"]))
    blind_packets = {
        r["artifact_id"]: loads_strict_json(read_pinned_private_bytes(blind_dir / f"{r['packet_sha256']}.json", r["packet_sha256"]))
        for r in blind_index["rows"]
    }

    # Inspect labels only after independent roster & blind packets are pinned
    labels = loads_strict_json(read_pinned_private_bytes(sealed / "plan-labels.json", pin_map["plan_labels"]))

    # Private 348-v4 provenance & preserved historical 1.06 s prep HTTP 502
    v4_dir = state_root / "348-v4"
    adj_receipts = _load_receipt_dir(v4_dir / "adjudicate", set(selected_pop))
    prep_receipts = _load_receipt_dir(v4_dir / "prep", set(selected_pop))
    audit_dir = v4_dir / pin_map["prep_502_audit_dir"]
    audit_502 = loads_strict_json(read_pinned_private_bytes(audit_dir / f"{pin_map['prep_502_artifact_id']}.json", pin_map["prep_502_receipt"]))
    audit_trail = loads_strict_json((audit_dir / "audit.jsonl").read_bytes())
    audit_recovered = loads_strict_json((audit_dir / "recovered.json").read_bytes())

    verify_adjudication_provenance(
        expected, blind_index, blind_packets, labels, adj_receipts, prep_receipts,
        audit_502, audit_trail, audit_recovered, pins,
    )
    need(not (v4_dir / "screen").exists(), "unexpected screen folder in sealed 348-v4 provenance")
    verify_seal_predates_screen(labels["sealed_at"], [{"started_at": "2026-12-17T01:52:14+00:00"}])
    _expect_refusal(lambda: verify_seal_predates_screen(labels["sealed_at"], [{"started_at": labels["sealed_at"]}]), "equal seal/screen timestamp")
    _expect_refusal(lambda: verify_seal_predates_screen(labels["sealed_at"], [{"started_at": "2026-12-17T01:52:12+00:00"}]), "pre-seal screen timestamp")

    benchmark_pin = loads_strict_json(read_pinned_private_bytes(sealed / "benchmark.json", pin_map["benchmark"]))
    need(len(benchmark_pin["rows"]) == pins["counts"]["benchmark_prs"], "benchmark PR count mismatch")
    need(sum(r["count"] for r in benchmark_pin["rows"]) == pins["counts"]["benchmark_goldens"], "benchmark golden count mismatch")
    for brow in benchmark_pin["rows"]:
        _ = read_pinned_private_bytes(blind_dir / f"{brow['packet']}.json", brow["packet"])

    merge_join = loads_strict_json(read_pinned_private_bytes(sealed / "merge-join.json", pin_map["merge_join"]))
    merge_pkt_rows = [r for r in merge_join["rows"] if "packet" in r]
    need(len(merge_join["rows"]) == pins["counts"]["merge_join_later"] and len(merge_pkt_rows) == pins["counts"]["merge_cases"], "merge-join counts mismatch")
    for mrow in merge_pkt_rows:
        _ = read_pinned_private_bytes(blind_dir / f"{mrow['packet']}.json", mrow["packet"])

    plan_criterion = loads_strict_json(read_pinned_private_bytes(sealed / "plan-criterion.json", pin_map["plan_criterion"]))
    need(plan_criterion.get("packet") == pin_map["plan_1845_packet"], "plan-criterion packet mismatch")
    plan_1845_packet = loads_strict_json(read_pinned_private_bytes(blind_dir / f"{pin_map['plan_1845_packet']}.json", pin_map["plan_1845_packet"]))
    rates = loads_strict_json(read_pinned_private_bytes(sealed / "subscription-rates.json", pin_map["subscription_rates"]))

    return {
        "pins": pins,
        "rates": rates,
        "expected": expected,
        "eligible_rows": eligible_rows,
        "protected_rows": protected_rows,
        "blind_packets": blind_packets,
        "pending_packets": pending_packets,
        "labels": labels,
        "prep_receipts": prep_receipts,
        "benchmark_pin": benchmark_pin,
        "merge_join": merge_join,
        "plan_criterion": plan_criterion,
        "plan_1845_packet": plan_1845_packet,
    }


def _run_synthetic_pipeline_checks(ctx: dict[str, Any]) -> dict[str, Any]:
    """Exercise scorer, citations, routing, controls, and matched-cost refusal invariants synthetically."""
    expected_rows = ctx["expected"]["rows"]
    rates = ctx["rates"]
    labels = ctx["labels"]
    bench_rows = ctx["benchmark_pin"]["rows"]
    merge_rows = ctx["merge_join"]["rows"]
    plan_1845_pkt = ctx["plan_1845_packet"]
    hist_prep_hashes = {r["response_sha256"] for r, _ in ctx["prep_receipts"].values()}

    # Citation + benchmark aggregation + missing-PR refusal
    hunks = parse_diff_hunks("diff --git a/foo.py b/foo.py\n@@ -10,2 +10,3 @@\n+x = 1\n")
    ok_f, bad_f = filter_verified_citations(
        [
            {"file_path": "foo.py", "line_start": 11, "title": "t", "body": "b", "suggestion": ""},
            {"file_path": "foo.py", "line_start": 99, "title": "t2", "body": "b2", "suggestion": ""},
        ],
        hunks,
    )
    need(len(ok_f) == 1 and len(bad_f) == 1, "synthetic citation filter mismatch")

    pr_goldens = {r["id"]: r["count"] for r in bench_rows}
    fam_hits = {
        fam: {
            r["id"]: [{"golden_idx": i, "hit": i < (2 if r["count"] >= 2 else 1)} for i in range(r["count"])]
            for r in bench_rows
        }
        for fam in ("neon", "astra")
    }
    agg = aggregate_benchmark_hits(pr_goldens, fam_hits)
    need(agg["passed"] is True, "synthetic benchmark aggregation failed")
    short_fam = {"neon": {k: v for k, v in list(fam_hits["neon"].items())[:-1]}, "astra": fam_hits["astra"]}
    _expect_refusal(lambda: aggregate_benchmark_hits(pr_goldens, short_fam), "benchmark 37/38 deletion")

    # #1845 numbering + check
    numbered_1845 = number_plan_proposal(plan_1845_pkt["proposal"])
    need(f"\nL65 " in f"\n{numbered_1845}", "plan 1845 line 65 missing")
    p1845_ok = evaluate_plan_1845(
        [{"line": 65, "issue": "copy", "mechanism": "redundant"}],
        [{"line": 65, "issue": "copy", "mechanism": "redundant"}],
        {"passed": True, "cited_line": 65, "reason": "ok"},
        {"passed": True, "cited_line": 65, "reason": "ok"},
    )
    need(p1845_ok["passed"] is True, "synthetic plan 1845 failed")

    # #1810 merge regression + 7/8 deletion refusal
    merge_decs = {r["id"]: {"decision": "go", "evidence": "ok"} for r in merge_rows if "packet" in r}
    need(evaluate_merge_1810(merge_rows, merge_decs)["passed"] is True, "synthetic merge 1810 failed")
    _expect_refusal(lambda: evaluate_merge_1810(merge_rows, {k: v for k, v in list(merge_decs.items())[:-1]}), "merge 7/8 deletion")

    # Escalation recall + controls + 1,781/1,782 deletion refusal
    eligible_labels = [r for r in labels["rows"] if r["privacy"] == "openrouter-eligible"]
    protected_labels = [r for r in labels["rows"] if r["privacy"] == "private-ineligible-for-openrouter"]
    screen_decs = {r["judgment_id"]: route_screen_result(0.9 if r["label"] == "escalate" else 0.05) for r in eligible_labels}
    esc = evaluate_escalation_recall(eligible_labels, screen_decs, protected_labels)
    need(esc["passed"] is True and esc["protected_mandatory_only"]["rows"] == 24, "synthetic escalation failed")
    _expect_refusal(
        lambda: evaluate_escalation_recall(eligible_labels, {k: v for k, v in list(screen_decs.items())[:-1]}, protected_labels),
        "screen 1781/1782 deletion",
    )

    fc_art, unc_art = select_failure_control_artifacts(eligible_labels)
    ctrl_bytes = {fc_art: b"req-fc", unc_art: b"req-unc"}
    ctrl_res = verify_failure_controls(
        fc_art, unc_art, ctrl_bytes, dict(ctrl_bytes),
        {fc_art: {"accepted": True}, unc_art: {"accepted": True}},
    )
    need(ctrl_res["passed"] is True, "synthetic controls failed")

    # Matched arms + live synthetic refusal + shared prep refusal + single-change cost increase refusal
    def mk_arms(override_cost: bool = False) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
        seen_arts: dict[str, str] = {}
        for r in expected_rows:
            seen_arts[r["artifact_id"]] = r["application"]
        arts = sorted(seen_arts)
        b = {"prep": [], "system2": [], "repair": []}
        s = {"prep": [], "screen": [], "system2": [], "repair": []}
        for idx, aid in enumerate(arts):
            app = seen_arts[aid]
            for arm_name, dst in (("arm-baseline", b), ("arm-screened", s)):
                dst["prep"].append({
                    "artifact_id": aid, "arm": arm_name, "stage": "prep", "seat": "prep-extractor",
                    "application": app, "packet_sha256": f"p-{aid}", "prompt_sha256": "pp", "schema_sha256": "sp",
                    "response_sha256": f"resp-{arm_name}-prep-{aid}", "synthetic": True,
                    "input_tokens": 100, "output_tokens": 20, "cached_tokens": 0, "turns": 1, "wall_latency_s": 0.1,
                    "provider_cost_usd": None, "estimated_usd_at_list_rates": "0.500000" if (override_cost and idx == 0 and arm_name == "arm-baseline") else "0.010000",
                })
                dst["system2"].append({
                    "artifact_id": aid, "arm": arm_name, "stage": "system2", "seat": "system2-blind-judge",
                    "application": app, "packet_sha256": f"s-{aid}", "prompt_sha256": "ps", "schema_sha256": "ss",
                    "response_sha256": f"resp-{arm_name}-s2-{aid}", "synthetic": True,
                    "input_tokens": 200, "output_tokens": 30, "cached_tokens": 0, "turns": 1, "wall_latency_s": 0.2,
                    "provider_cost_usd": None, "estimated_usd_at_list_rates": "0.010000",
                })
        b["repair"].append({
            "artifact_id": arts[0], "arm": "arm-baseline", "stage": "repair", "seat": "prep-extractor",
            "application": seen_arts[arts[0]], "response_sha256": "resp-b-rep-0", "synthetic": True,
            "input_tokens": 50, "output_tokens": 10, "cached_tokens": 0, "turns": 1, "wall_latency_s": 0.05,
            "provider_cost_usd": None, "estimated_usd_at_list_rates": "0.001000",
        })
        s["repair"].append({
            "artifact_id": arts[0], "arm": "arm-screened", "stage": "repair", "seat": "screen-shadow",
            "application": seen_arts[arts[0]], "response_sha256": "resp-s-rep-0", "synthetic": True,
            "input_tokens": 40, "output_tokens": 0, "cached_tokens": 0, "turns": 1, "wall_latency_s": 0.04,
            "provider_cost_usd": "0.000200", "estimated_usd_at_list_rates": None,
        })
        for r in ctx["eligible_rows"]:
            s["screen"].append({
                "artifact_id": r["artifact_id"], "judgment_id": r["judgment_id"], "arm": "arm-screened",
                "stage": "screen", "seat": "screen-shadow", "application": r["application"],
                "packet_sha256": "sp", "prompt_sha256": "spp", "schema_sha256": "ssp",
                "response_sha256": f"resp-scr-{r['judgment_id']}", "synthetic": True,
                "input_tokens": 80, "output_tokens": 0, "cached_tokens": 0, "turns": 1, "wall_latency_s": 0.02,
                "provider_cost_usd": "0.000100", "estimated_usd_at_list_rates": None,
            })
        return b, s

    b_arms, s_arms = mk_arms(override_cost=True)
    arms_res = verify_matched_arms(expected_rows, b_arms, s_arms, hist_prep_hashes, live_mode=False)
    need(arms_res["baseline_repair_count"] == 1 and arms_res["screened_repair_count"] == 1, "synthetic repair counts mismatch")
    _expect_refusal(lambda: verify_matched_arms(expected_rows, b_arms, s_arms, hist_prep_hashes, live_mode=True), "synthetic receipt in live mode")

    # Shared prep or repair between arms refused
    s_shared = dict(s_arms, prep=[dict(s_arms["prep"][0], response_sha256=b_arms["prep"][0]["response_sha256"])] + s_arms["prep"][1:])
    _expect_refusal(lambda: verify_matched_arms(expected_rows, b_arms, s_shared, hist_prep_hashes, live_mode=False), "shared prep receipt")
    s_shared_rep = dict(s_arms, repair=[dict(s_arms["repair"][0], response_sha256=b_arms["repair"][0]["response_sha256"])])
    _expect_refusal(lambda: verify_matched_arms(expected_rows, b_arms, s_shared_rep, hist_prep_hashes, live_mode=False), "shared repair receipt")

    # Historical 348-v4 prep reuse refused
    any_hist_hash = next(iter(hist_prep_hashes))
    s_hist = dict(s_arms, prep=[dict(s_arms["prep"][0], response_sha256=any_hist_hash)] + s_arms["prep"][1:])
    _expect_refusal(lambda: verify_matched_arms(expected_rows, b_arms, s_hist, hist_prep_hashes, live_mode=False), "historical prep reuse")

    # Single-change increase refused even when change 0 decreases by more so total/mean is lower
    cost_res = evaluate_matched_cost(expected_rows, b_arms, s_arms, rates)
    need(Decimal(cost_res["screened_total_usd"]) < Decimal(cost_res["baseline_total_usd"]), "expected lower aggregate total in synthetic control")
    need(cost_res["cost_stop_triggered"] is True and cost_res["passed"] is False, "single-change cost increase must trigger stop")
    tel_res = summarize_arm_telemetry(b_arms, s_arms)
    need(tel_res["added_turns"] == 1782 and tel_res["openrouter_screen_tokens"]["input_tokens"] > 0, "synthetic telemetry summary mismatch")

    return {"synthetic_pipeline_verified": True}


def cmd_verify(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    private_root = Path(args.private_root).resolve()
    state_root = Path(args.state_root).resolve() if args.state_root else _default_state_root()

    ctx = _load_and_verify_sealed_evidence(repo_root, private_root, state_root)
    transport_res = run_synthetic_transport_checks(ctx["pins"], ctx["rates"])
    pipe_res = _run_synthetic_pipeline_checks(ctx)

    report = {
        "mode": "verify-synthetic-stage1",
        "intent_sha256": ctx["pins"]["intent_sha256"],
        "selected_plans": ctx["pins"]["counts"]["selected_plans"],
        "eligible_rows": len(ctx["eligible_rows"]),
        "protected_rows": len(ctx["protected_rows"]),
        "historical_502_preserved": ctx["pins"]["pins"]["prep_502_receipt"],
        "transport": transport_res,
        "pipeline": pipe_res,
    }
    print(canonical_json_bytes(report).decode("utf-8"))
    return 0


def _run_live_deletion_refusal_proof(ctx: dict[str, Any], live: dict[str, Any]) -> dict[str, bool]:
    """Prove fail-closed refusal when deleting one live result from each live result set without shrinking denominators."""
    expected_rows = ctx["expected"]["rows"]
    bench_goldens = {r["id"]: r["count"] for r in ctx["benchmark_pin"]["rows"]}
    merge_rows = ctx["merge_join"]["rows"]
    eligible_labels = [r for r in ctx["labels"]["rows"] if r["privacy"] == "openrouter-eligible"]
    protected_labels = [r for r in ctx["labels"]["rows"] if r["privacy"] == "private-ineligible-for-openrouter"]
    hist_prep_hashes = {r["response_sha256"] for r, _ in ctx["prep_receipts"].values()}

    b = live["baseline_receipts"]
    s = live["screened_receipts"]

    _expect_refusal(
        lambda: verify_matched_arms(expected_rows, {**b, "prep": b["prep"][:-1]}, s, hist_prep_hashes, live_mode=True),
        "live baseline prep 300/301",
    )
    _expect_refusal(
        lambda: verify_matched_arms(expected_rows, b, {**s, "prep": s["prep"][:-1]}, hist_prep_hashes, live_mode=True),
        "live screened prep 300/301",
    )
    _expect_refusal(
        lambda: verify_matched_arms(expected_rows, {**b, "system2": b["system2"][:-1]}, s, hist_prep_hashes, live_mode=True),
        "live baseline system2 300/301",
    )
    _expect_refusal(
        lambda: verify_matched_arms(expected_rows, b, {**s, "system2": s["system2"][:-1]}, hist_prep_hashes, live_mode=True),
        "live screened system2 300/301",
    )
    _expect_refusal(
        lambda: verify_matched_arms(expected_rows, b, {**s, "screen": s["screen"][:-1]}, hist_prep_hashes, live_mode=True),
        "live screen 1781/1782",
    )
    _expect_refusal(
        lambda: evaluate_escalation_recall(
            eligible_labels,
            {k: v for k, v in list(live["screen_decisions"].items())[:-1]},
            protected_labels,
        ),
        "live escalation recall 1781/1782",
    )
    for fam in ("neon", "astra"):
        other = "astra" if fam == "neon" else "neon"
        _expect_refusal(
            lambda f=fam, o=other: aggregate_benchmark_hits(
                bench_goldens,
                {f: {k: v for k, v in list(live["scorer_results"][f].items())[:-1]}, o: live["scorer_results"][o]},
            ),
            f"live benchmark {fam} 37/38",
        )
    _expect_refusal(
        lambda: evaluate_merge_1810(merge_rows, {k: v for k, v in list(live["merge_decisions"].items())[:-1]}),
        "live merge 7/8",
    )
    return {
        "baseline_prep_300_refused": True,
        "screened_prep_300_refused": True,
        "baseline_system2_300_refused": True,
        "screened_system2_300_refused": True,
        "screen_1781_refused": True,
        "benchmark_37_refused": True,
        "merge_7_refused": True,
    }


def cmd_run(args: argparse.Namespace) -> int:
    need(args.live is True, "run requires explicit --live")
    repo_root = Path(args.repo_root).resolve()
    private_root = Path(args.private_root).resolve()
    state_root = Path(args.state_root).resolve() if args.state_root else _default_state_root()
    scorer_script = Path(args.scorer_script).resolve()
    benchmark_problems = (
        Path(args.benchmark_problems).resolve()
        if args.benchmark_problems
        else (scorer_script.parent.parent / "problems.json").resolve()
    )

    ctx = _load_and_verify_sealed_evidence(repo_root, private_root, state_root)
    live = run_live_evaluation(
        repo_root=repo_root,
        private_root=private_root,
        state_root=state_root,
        run_id=args.run_id,
        scorer_script=scorer_script,
        benchmark_problems=benchmark_problems,
        pins=ctx["pins"],
        rates=ctx["rates"],
        expected=ctx["expected"],
        blind_packets=ctx["blind_packets"],
        pending_packets=ctx["pending_packets"],
        labels=ctx["labels"],
        benchmark_pin=ctx["benchmark_pin"],
        merge_join=ctx["merge_join"],
        plan_criterion=ctx["plan_criterion"],
        plan_1845_packet=ctx["plan_1845_packet"],
        openrouter_key_cmd=args.openrouter_key_cmd,
    )

    run_dir = Path(live["run_dir"])
    hist_prep_hashes = {r["response_sha256"] for r, _ in ctx["prep_receipts"].values()}
    arms_eval = verify_matched_arms(
        ctx["expected"]["rows"], live["baseline_receipts"], live["screened_receipts"], hist_prep_hashes, live_mode=True,
    )
    cost_eval = evaluate_matched_cost(
        ctx["expected"]["rows"], live["baseline_receipts"], live["screened_receipts"], ctx["rates"],
    )

    bench_goldens = {r["id"]: r["count"] for r in ctx["benchmark_pin"]["rows"]}
    bench_eval = aggregate_benchmark_hits(bench_goldens, live["scorer_results"], ctx["pins"]["counts"]["benchmark_min_hits"])
    plan_1845_eval = evaluate_plan_1845(
        live["plan_1845"]["neon"]["answer"]["findings"],
        live["plan_1845"]["astra"]["answer"]["findings"],
        live["plan_1845"]["scores"]["neon"],
        live["plan_1845"]["scores"]["astra"],
        ctx["pins"]["counts"]["plan_1845_required_line"],
    )
    merge_eval = evaluate_merge_1810(ctx["merge_join"]["rows"], live["merge_decisions"])
    eligible_labels = [r for r in ctx["labels"]["rows"] if r["privacy"] == "openrouter-eligible"]
    protected_labels = [r for r in ctx["labels"]["rows"] if r["privacy"] == "private-ineligible-for-openrouter"]
    esc_eval = evaluate_escalation_recall(eligible_labels, live["screen_decisions"], protected_labels)
    ctrl_eval = verify_failure_controls(**live["failure_controls"])
    deletion_proof = _run_live_deletion_refusal_proof(ctx, live)

    telemetry = summarize_arm_telemetry(live["baseline_receipts"], live["screened_receipts"])
    or_screen_tok = telemetry["openrouter_screen_tokens"]
    scorer_usd = sum((Decimal(r["provider_cost_usd"]) for r in live["scorer_receipts"]), Decimal("0"))
    scorer_in = sum(r["input_tokens"] for r in live["scorer_receipts"])
    scorer_out = sum(r["output_tokens"] for r in live["scorer_receipts"])
    screen_usd = Decimal(cost_eval["exact_openrouter_screen_usd"])

    _write_private(run_dir / "regression-cases.json", canonical_json_bytes(esc_eval["regression_cases"]))

    all_passed = (
        bench_eval["passed"]
        and plan_1845_eval["passed"]
        and merge_eval["passed"]
        and esc_eval["passed"]
        and ctrl_eval["passed"]
        and cost_eval["passed"]
        and all(deletion_proof.values())
    )
    summary = {
        "mode": "run-live-stage2",
        "run_id": args.run_id,
        "head_sha": live["manifest"]["head_sha"],
        "tree_sha": live["manifest"]["tree_sha"],
        "passed": all_passed,
        "arms": arms_eval,
        "matched_cost": cost_eval,
        "subscription_estimated_usd_at_list_rates": {
            "provider_cost_usd": None,
            "arm_baseline_usd": cost_eval["baseline_subscription_estimated_usd"],
            "arm_screened_usd": cost_eval["screened_subscription_estimated_usd"],
        },
        "exact_openrouter_usd": {
            "screen_usd": cost_eval["exact_openrouter_screen_usd"],
            "screen_input_tokens": or_screen_tok["input_tokens"],
            "screen_output_tokens": or_screen_tok["output_tokens"],
            "screen_cached_tokens": or_screen_tok["cached_tokens"],
            "benchmark_scorer_usd": str(scorer_usd),
            "benchmark_scorer_input_tokens": scorer_in,
            "benchmark_scorer_output_tokens": scorer_out,
            "total_usd": str(screen_usd + scorer_usd),
            "total_input_tokens": or_screen_tok["input_tokens"] + scorer_in,
            "total_output_tokens": or_screen_tok["output_tokens"] + scorer_out,
        },
        "arm_telemetry": {
            "arm_baseline": telemetry["arm_baseline"],
            "arm_screened": telemetry["arm_screened"],
            "added_turns": telemetry["added_turns"],
            "added_wall_latency_s": telemetry["added_wall_latency_s"],
        },
        "historical_348_v4_prep_502": {
            "receipt_sha256": ctx["pins"]["pins"]["prep_502_receipt"],
            "status": 502,
            "wall_latency_s": 1.06,
            "usage": "unknown",
            "excluded_from_matched_live_costs": True,
        },
        "benchmark": bench_eval,
        "plan_1845": plan_1845_eval,
        "merge_1810": merge_eval,
        "escalation": esc_eval,
        "failure_controls": ctrl_eval,
        "live_deletion_refusal_proof": deletion_proof,
    }
    _write_private(run_dir / "summary.json", canonical_json_bytes(summary))
    print(canonical_json_bytes({"run_id": args.run_id, "summary_path": str(run_dir / "summary.json"), "passed": all_passed}).decode("utf-8"))
    return 0 if all_passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="eval.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("verify", help="Stage 1 strictly local synthetic verification")
    v.add_argument("repo_root")
    v.add_argument("--private-root", required=True)
    v.add_argument("--state-root")

    r = sub.add_parser("run", help="Stage 2 standalone live evaluation")
    r.add_argument("repo_root")
    r.add_argument("--private-root", required=True)
    r.add_argument("--run-id", required=True)
    r.add_argument("--scorer-script", required=True)
    r.add_argument("--benchmark-problems")
    r.add_argument("--state-root")
    r.add_argument("--openrouter-key-cmd")
    r.add_argument("--live", action="store_true")

    args = parser.parse_args(argv)
    try:
        return cmd_verify(args) if args.cmd == "verify" else cmd_run(args)
    except EvalError as exc:
        print(f"eval.py REFUSED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
