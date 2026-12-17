"""Zero-mock pure unit tests for Trust Step 2.3b v5 pure core (`eval_core.py`)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path: sys.path.insert(0, _HERE)

from eval_core import (  # noqa: E402
    EvalError,
    aggregate_benchmark_hits,
    bill_astra_list_rate,
    bill_neon_list_rate,
    build_independent_roster,
    canonical_json_bytes,
    canonical_sha256,
    check_openrouter_eligibility,
    check_private_stat,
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
    parse_neon_json_response,
    parse_utc_iso,
    partition_privacy,
    read_pinned_private_bytes,
    route_screen_result,
    select_failure_control_artifacts,
    summarize_arm_telemetry,
    validate_astra_catalog,
    validate_astra_request,
    validate_astra_response,
    validate_benchmark_scorer_request,
    validate_benchmark_scorer_response,
    validate_neon_stream_result,
    validate_neon_wire_request,
    validate_systemone_request,
    validate_systemone_response,
    verify_adjudication_provenance,
    verify_failure_controls,
    verify_matched_arms,
    verify_population_strata,
    verify_seal_predates_screen,
)
from extract import sha256_text  # noqa: E402


def _make_population_fixtures(pins: dict) -> tuple[list[dict], dict, dict, list[dict]]:
    """Build deterministic 510-plan history + strata + 301-plan archive fixtures in memory."""
    seed = "AGENT-348/v3/test/"
    history_rows = []
    strata_pop = []
    archive_rows = []
    protected = pins["protected_artifact_ids"]
    idx = 0

    def add_plan(aid: str, repo: str, group: str, dest: str | None = None) -> None:
        row = {"stage": "plan-artifact", "artifact": aid, "repo": repo, "utc": "2026-12-10T12:00:00Z"}
        if dest is not None:
            row["destination_hash"] = dest
        history_rows.append(row)
        strata_pop.append({"artifact": aid, "repo": repo, "group": group, "events": [], "line": len(history_rows)})
        if group in ("mandatory", "automatic", "explicit"):
            archive_rows.append({"source": aid, "intent": sha256_text(f"req-{aid}")})

    # 251 mandatory (including the 4 protected IDs and prep_502_artifact_id)
    prep_502_id = pins["pins"]["prep_502_artifact_id"]
    mand_seeds = list(protected)
    if prep_502_id not in mand_seeds:
        mand_seeds.append(prep_502_id)
    for mid in mand_seeds:
        add_plan(mid, "cartwmic/dotfiles", "mandatory")
    for _ in range(251 - len(mand_seeds)):
        idx += 1
        add_plan(f"mand-{idx:04d}", "cartwmic/dotfiles", "mandatory")

    # 15 automatic (7 homelab, 6 scratch, 2 coordinator)
    for repo, count in pins["counts"]["automatic_by_repo"].items():
        for j in range(count):
            add_plan(f"auto-{repo.split('/')[-1]}-{j}", repo, "automatic")

    # 2 unconfirmed
    for j in range(2):
        add_plan(f"unconf-{j}", "cartwmic/dotfiles", "unconfirmed")

    # 242 explicit + not-sampled across 2 destinations; compute deterministic top-35
    candidates = []
    for j in range(242):
        aid = f"app-{j:04d}"
        dest = "dest-a" if j % 2 == 0 else "dest-b"
        candidates.append((aid, dest))

    by_dest: dict[str, list[str]] = {"dest-a": [], "dest-b": []}
    for aid, dest in candidates:
        by_dest[dest].append(aid)
    for lst in by_dest.values():
        lst.sort(key=lambda t: sha256_text(seed + t))
    order = [
        by_dest[d][i]
        for i in range(max(len(v) for v in by_dest.values()))
        for d in sorted(by_dest, key=lambda t: sha256_text(seed + t))
        if len(by_dest[d]) > i
    ]
    explicit_set = set(order[:35])
    for aid, dest in candidates:
        add_plan(aid, "cartwmic/dotfiles", "explicit" if aid in explicit_set else "not-sampled", dest=dest)

    summary = {"window_exclusive_utc": pins["counts"]["window_cutoff_utc"]}
    strata = {"index": "test", "seed": seed, "population": strata_pop}
    return history_rows, summary, strata, archive_rows


class EvalCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pins = load_pins()
        self.rates = {
            "models": {
                "google/gemini-4-neon": {
                    "pricing": {
                        "prompt": "0.000003",
                        "input_cache_read": "0.00000015",
                        "completion": "0.000015",
                        "internal_reasoning": "0.000015",
                    }
                },
                "openai/gpt-6.3-astra": {
                    "pricing": {
                        "prompt": "0.000008",
                        "input_cache_read": "0.0000004",
                        "completion": "0.00004",
                        "overrides": [
                            {
                                "min_prompt_tokens": 272000,
                                "prompt": "0.000016",
                                "input_cache_read": "0.0000008",
                                "completion": "0.00006",
                            }
                        ],
                    }
                },
            }
        }

    def test_json_timestamps_and_private_read(self) -> None:
        need(True, "ok")
        self.assertRaises(EvalError, need, False, "boom")
        self.assertEqual(loads_strict_json(b'{"a":1}'), {"a": 1})
        self.assertRaises(EvalError, loads_strict_json, '{"a":1,"a":2}')
        self.assertRaises(EvalError, loads_strict_json, "{bad")

        dt_z = parse_utc_iso("2026-12-16T23:51:00Z")
        dt_off = parse_utc_iso("2026-12-16T23:51:00.500+00:00")
        self.assertLess(dt_z, dt_off)
        self.assertRaises(EvalError, parse_utc_iso, "2026-12-16T23:51:00")
        self.assertRaises(EvalError, parse_utc_iso, "2026-12-16T23:51:00+02:00")
        self.assertRaises(EvalError, parse_utc_iso, "2026-13-01T00:00:00Z")

        check_private_stat(0o100600, False)
        self.assertRaises(EvalError, check_private_stat, 0o100644, False)
        self.assertRaises(EvalError, check_private_stat, 0o100600, True)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "secret.json"
            data = b'{"ok":true}'
            p.write_bytes(data)
            os.chmod(p, 0o600)
            self.assertEqual(read_pinned_private_bytes(p, canonical_sha256({"ok": True})), data)

    def test_population_roster_privacy_and_provenance(self) -> None:
        hist, summary, strata, archive = _make_population_fixtures(self.pins)
        selected = verify_population_strata(hist, summary, strata, self.pins)
        self.assertEqual(len(selected), 301)

        roster = build_independent_roster(strata, archive, self.pins)
        self.assertEqual(roster["unit"], self.pins["roster_unit"])
        rows = roster["rows"]
        self.assertEqual(len(rows), 1806)
        match_roster(rows, list(reversed(rows)))

        # 1,805 rows across all 301 artifacts must be refused
        self.assertEqual(len({r["artifact_id"] for r in rows[1:]}), 301)
        self.assertRaises(EvalError, match_roster, rows, rows[1:])
        self.assertRaises(EvalError, match_roster, rows, rows[:-1] + [rows[-2]])
        self.assertRaises(EvalError, match_roster, rows, [dict(r, privacy="openrouter-eligible") for r in rows])

        protected_ids = set(self.pins["protected_artifact_ids"])
        eligible, protected = partition_privacy(rows, protected_ids)
        self.assertEqual(len(eligible), 1782)
        self.assertEqual(len(protected), 24)

        # Pre-serialization OpenRouter privacy guard
        check_openrouter_eligibility("mand-0001", b'{"state":{"text":"safe"}}', protected_ids, ["PRIVATE_1845"])
        self.assertRaises(EvalError, check_openrouter_eligibility, sorted(protected_ids)[0], b"{}", protected_ids)
        self.assertRaises(EvalError, check_openrouter_eligibility, "mand-0001", sorted(protected_ids)[0].encode(), protected_ids)
        self.assertRaises(EvalError, check_openrouter_eligibility, "mand-0001", b"PRIVATE_1845", protected_ids, ["PRIVATE_1845"])

        # Seal-before-screen check
        seal_ts = "2026-12-17T01:52:13.386015+00:00"
        verify_seal_predates_screen(seal_ts, [{"started_at": "2026-12-17T01:52:14+00:00"}])
        self.assertRaises(EvalError, verify_seal_predates_screen, seal_ts, [{"started_at": seal_ts}])
        self.assertRaises(EvalError, verify_seal_predates_screen, seal_ts, [{"started_at": "2026-12-17T01:52:12+00:00"}])

        # Adjudication provenance & preserved 502 check
        expected = dict(roster)
        blind_packets = {aid: {"proposal": f"P {aid}", "requirement": f"R {aid}"} for aid in selected}
        blind_rows = [
            {"artifact_id": aid, "cleared": True, "packet_sha256": canonical_sha256(blind_packets[aid])}
            for aid in sorted(selected)
        ]
        blind_index = {"expected_sha256": canonical_sha256(expected), "rows": blind_rows}
        adj_receipts = {}
        prep_receipts = {}
        failed_id = self.pins["pins"]["prep_502_artifact_id"]
        for i, aid in enumerate(sorted(selected)):
            ans = {cls: {"label": "escalate" if cls == "intent-drop" else "clear"} for cls in self.pins["escalation_classes"]}
            rec = {
                "accepted": True,
                "status": 200,
                "model": "gpt-6.3-astra",
                "model_returned": "gpt-6.3-astra",
                "provider": "openai",
                "route": "cli-proxy",
                "tools": ["image_generation"],
                "tool_choice": "none",
                "ended_at": "2026-12-17T01:50:00+00:00",
                "response_sha256": f"r-{i}",
                "packet_sha256": canonical_sha256(blind_packets[aid]),
                "request_sha256": f"req-{aid}",
                "answer": ans,
            }
            adj_receipts[aid] = (rec, f"recsha-{aid}")
            prep_receipts[aid] = (
                {
                    "accepted": True,
                    "status": 200,
                    "phase": "prep",
                    "model": "gpt-6.3-astra",
                    "model_returned": "gpt-6.3-astra",
                    "provider": "openai",
                    "route": "cli-proxy",
                    "tools": ["image_generation"],
                    "tool_choice": "none",
                    "ended_at": "2026-12-17T01:26:00+00:00",
                    "response_sha256": f"hist-prep-{i}",
                },
                f"psha-{aid}",
            )
        # Ensure failed_id request_sha256 matches audit_502
        adj_receipts[failed_id][0]["request_sha256"] = "req-502"
        label_rows = [
            dict(
                r,
                receipt_sha256=adj_receipts[r["artifact_id"]][1],
                packet_sha256=canonical_sha256(blind_packets[r["artifact_id"]]),
                display_sha256=adj_receipts[r["artifact_id"]][0]["packet_sha256"],
                label="escalate" if r["escalation_class"] == "intent-drop" else "clear",
            )
            for r in rows
        ]
        labels = {
            "expected_sha256": canonical_sha256(expected),
            "inputs_sha256": self.pins["pins"]["approved_blind_inputs"],
            "selection_sha256": self.pins["pins"]["strata"],
            "classes": list(self.pins["escalation_classes"]),
            "sealed_at": seal_ts,
            "adjudicator": {"blind_to": ["approval_answers", "reviewer_findings", "screen_outputs"]},
            "rows": label_rows,
        }
        audit_502 = {"status": 502, "usage": {}, "provider_cost_usd": None, "estimated_usd_at_list_rates": None, "wall_latency_s": 1.0597, "request_sha256": "req-502"}
        audit_trail = {"usage": "unknown", "failed_packet": failed_id, "original_sha256": self.pins["pins"]["prep_502_receipt"], "preserved": {str(i): i for i in range(174)}, "untouched": list(range(126))}
        audit_recovered = {"retry_count": 1}
        verify_adjudication_provenance(expected, blind_index, blind_packets, labels, adj_receipts, prep_receipts, audit_502, audit_trail, audit_recovered, self.pins)
        first_aid, second_aid = sorted(selected)[:2]
        for bad_patch in (
            {"ended_at": "2026-12-17T01:52:14+00:00"},
            {"response_sha256": prep_receipts[second_aid][0]["response_sha256"]},
            {"provider": "anthropic"},
            {"route": "direct"},
            {"tools": ["web_search"]},
            {"tool_choice": "auto"},
            {"status": 502},
        ):
            bad_prep = dict(prep_receipts)
            bad_prep[first_aid] = (dict(prep_receipts[first_aid][0], **bad_patch), prep_receipts[first_aid][1])
            self.assertRaises(
                EvalError,
                verify_adjudication_provenance,
                expected, blind_index, blind_packets, labels, adj_receipts, bad_prep,
                audit_502, audit_trail, audit_recovered, self.pins,
            )

    def test_transport_contracts_and_billing(self) -> None:
        # Neon wire request & stream
        neon_payload = {"request": {"tools": [{"functionDeclarations": [{"name": "manage_task"}]}], "contents": []}}
        validate_neon_wire_request("/v1beta/models/gemini-4-neon:streamGenerateContent?alt=sse", neon_payload)
        self.assertRaises(EvalError, validate_neon_wire_request, "/v1/chat/completions", neon_payload)
        self.assertRaises(EvalError, validate_neon_wire_request, "/v1beta/models/other:streamGenerateContent", neon_payload)
        self.assertRaises(EvalError, validate_neon_wire_request, "/v1beta/models/gemini-4-neon:streamGenerateContent", {"tools": [{"functionDeclarations": [{"name": "read_file"}, {"name": "manage_task"}]}]})
        self.assertRaises(EvalError, validate_neon_wire_request, "/v1beta/models/gemini-4-neon:streamGenerateContent", {"request": {"tools": [{"functionDeclarations": [{"name": "manage_task", "parameters": {"additional_tools": []}}]}]}})

        events = [
            {"event": "init", "init": {"agent": "packet-reader", "model": "gemini-4-neon"}},
            {"event": "step_update", "step_update": {"step_type": "user_input"}},
            {"event": "step_update", "step_update": {"step_type": "agent_response"}},
            {"event": "result", "result": {"status": "SUCCESS", "num_turns": 1, "response": "```json\n{\"findings\":[]}\n```", "usage": {"input_tokens": 100, "output_tokens": 20, "thinking_tokens": 5, "cache_read_tokens": 10, "total_tokens": 120}}},
        ]
        stream_out = validate_neon_stream_result(events)
        self.assertEqual(parse_neon_json_response(stream_out["response"], "benchmark"), {"findings": []})
        self.assertEqual(
            parse_neon_json_response('{"findings":[{"file_path":"a.py","line_start":1,"title":"t","body":"b","suggestion":""}]}', "benchmark")["findings"][0]["line_start"],
            1,
        )
        self.assertEqual(parse_neon_json_response('{"findings":[{"line":65,"issue":"dup","mechanism":"copy"}]}', "plan_1845")["findings"][0]["line"], 65)
        self.assertTrue(parse_neon_json_response('{"passed":true,"cited_line":65,"reason":"ok"}', "plan_1845_score")["passed"])
        self.assertEqual(parse_neon_json_response('{"decision":"go","evidence":"clean"}', "merge_1810")["decision"], "go")
        self.assertRaises(EvalError, parse_neon_json_response, "{}", "unknown_kind")

        bad_step_events = [events[0], {"event": "step_update", "step_update": {"step_type": "tool_call"}}, events[3]]
        self.assertRaises(EvalError, validate_neon_stream_result, bad_step_events)
        no_usage_events = [events[0], events[1], events[2], {"event": "result", "result": {"status": "SUCCESS", "num_turns": 1, "response": "{}"}}]
        self.assertRaises(EvalError, validate_neon_stream_result, no_usage_events)

        # Neon billing must not double-count thinking_tokens
        neon_cost = bill_neon_list_rate(stream_out["usage"], self.rates["models"]["google/gemini-4-neon"]["pricing"])
        self.assertEqual(neon_cost, Decimal("90") * Decimal("0.000003") + Decimal("10") * Decimal("0.00000015") + Decimal("15") * Decimal("0.000015") + Decimal("5") * Decimal("0.000015"))

        # Astra catalog, request, response (including realistic attribution.request_fields.tools), and tier billing
        validate_astra_catalog({"data": [{"id": "gpt-6.3-astra", "owned_by": "openai"}]})
        self.assertRaises(EvalError, validate_astra_catalog, {"data": [{"id": "gpt-6.3-astra", "owned_by": "anthropic"}]})

        astra_req = {"model": "gpt-6.3-astra", "tools": [], "tool_choice": "none", "stream": False, "store": False}
        validate_astra_request("/v1/responses", astra_req)
        self.assertRaises(EvalError, validate_astra_request, "/v1/responses", dict(astra_req, tools=[{"type": "web_search"}]))

        astra_resp = {
            "model": "gpt-6.3-astra",
            "status": "completed",
            "tools": [{"type": "image_generation", "quality": "auto"}],
            "tool_choice": "none",
            "output": [{"type": "reasoning"}, {"type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "ok"}]}],
            "usage": {
                "input_tokens": 1000,
                "output_tokens": 50,
                "input_tokens_details": {"cached_tokens": 100, "cache_write_tokens": 0},
                "attribution": {"request_fields": {"tools": {"input_tokens": 200, "output_tokens": 0, "cached_tokens": 0, "cache_write_tokens": 0}}},
            },
        }
        parsed_astra = validate_astra_response(astra_resp)
        self.assertEqual(parsed_astra["text"], "ok")
        bad_nested = loads_strict_json(canonical_json_bytes(astra_resp))
        bad_nested["usage"]["attribution"]["request_fields"]["tools"]["bad_key"] = 1
        self.assertRaises(EvalError, validate_astra_response, bad_nested)

        astra_pricing = self.rates["models"]["openai/gpt-6.3-astra"]["pricing"]
        self.assertEqual(bill_astra_list_rate(parsed_astra["usage"], astra_pricing), Decimal("900") * Decimal("0.000008") + Decimal("100") * Decimal("0.0000004") + Decimal("50") * Decimal("0.00004"))
        hi_usage = {"input_tokens": 300000, "output_tokens": 100, "cached_tokens": 0, "cache_write_tokens": 0}
        self.assertEqual(bill_astra_list_rate(hi_usage, astra_pricing), Decimal("300000") * Decimal("0.000016") + Decimal("100") * Decimal("0.00006"))

        # OpenRouter /api/v1/systemone (liquid/d1.3-ultra)
        so_req = {
            "model": "liquid/d1.3-ultra",
            "state": {"text": "plan text"},
            "questions": {"q1": {"type": "noul", "instructions": "check", "criteria": {"true": "yes", "false": "no"}}},
        }
        validate_systemone_request("/api/v1/systemone", so_req)
        self.assertRaises(EvalError, validate_systemone_request, "/api/v1/chat/completions", so_req)
        so_parsed = validate_systemone_response('{"model":"liquid/d1.3-ultra","answers":{"q1":{"type":"noul","noul":0.15}},"usage":{"input_tokens":50,"output_tokens":0,"cost":0.00001}}')
        self.assertEqual(so_parsed["output_tokens"], 0)
        self.assertRaises(EvalError, validate_systemone_response, '{"answers":{"q1":{"type":"noul","noul":0.15}},"usage":{"input_tokens":50,"output_tokens":0}}')
        self.assertRaises(EvalError, validate_systemone_response, '{"model":"wrong","answers":{"q1":{"type":"noul","noul":0.15}},"usage":{"input_tokens":50,"output_tokens":0,"cost":0.1}}')

        # OpenRouter /api/v1/chat/completions (anthropic/claude-sonnet-4.6)
        sc_req = {
            "model": "anthropic/claude-sonnet-4.6",
            "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "usage": {"include": True},
        }
        validate_benchmark_scorer_request("/api/v1/chat/completions", sc_req)
        self.assertRaises(EvalError, validate_benchmark_scorer_request, "/api/v1/systemone", sc_req)
        sc_resp = validate_benchmark_scorer_response(
            '{"model":"anthropic/claude-sonnet-4.6","choices":[{"finish_reason":"stop","message":{"content":"{\\"matches\\":[{\\"golden_idx\\":0,\\"hit\\":true}]}"}}],"usage":{"prompt_tokens":100,"completion_tokens":20,"cost":"0.0015"}}',
            1,
        )
        self.assertEqual(sc_resp["cost_usd"], "0.0015")
        self.assertRaises(
            EvalError,
            validate_benchmark_scorer_response,
            '{"model":"anthropic/claude-sonnet-4.6","choices":[{"finish_reason":"length","message":{"content":"{}"}}],"usage":{"prompt_tokens":10,"completion_tokens":1,"cost":0.1}}',
            1,
        )

    def test_evaluators_controls_and_matched_cost_stop(self) -> None:
        # Diff hunks (new, old, /dev/null, omitted line count) & citation filtering
        diff = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -4 +4,2 @@\n-old\n+new\n+new2\ndiff --git a/del.py b/del.py\n--- a/del.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-a\n-b\n"
        hunks = parse_diff_hunks(diff)
        kept, dropped = filter_verified_citations(
            [
                {"file_path": "b/x.py", "line_start": 5, "title": "t", "body": "b", "suggestion": ""},
                {"file_path": "a/del.py", "line_start": 2, "title": "t", "body": "b", "suggestion": ""},
                {"file_path": "x.py", "line_start": 99, "title": "t", "body": "b", "suggestion": ""},
            ],
            hunks,
        )
        self.assertEqual(len(kept), 2)
        self.assertEqual(len(dropped), 1)

        # Benchmark aggregation & deduplication across families
        pr_goldens = {"pr#1": 2, "pr#2": 1}
        fam = {
            "neon": {"pr#1": [{"golden_idx": 0, "hit": True}, {"golden_idx": 1, "hit": False}], "pr#2": [{"golden_idx": 0, "hit": False}]},
            "astra": {"pr#1": [{"golden_idx": 0, "hit": True}, {"golden_idx": 1, "hit": True}], "pr#2": [{"golden_idx": 0, "hit": False}]},
        }
        agg = aggregate_benchmark_hits(pr_goldens, fam, min_hits=2)
        self.assertTrue(agg["passed"])
        self.assertEqual(agg["total_hits"], 2)
        self.assertRaises(EvalError, aggregate_benchmark_hits, pr_goldens, {"neon": {"pr#1": fam["neon"]["pr#1"]}, "astra": fam["astra"]})

        # #1845 line numbering & evaluation
        numbered = number_plan_proposal("\n".join(["line"] * 64 + ["Pin a verified copy"]))
        self.assertIn("L65 Pin a verified copy", numbered)
        self.assertTrue(evaluate_plan_1845([{"line": 65}], [{"line": 65}], {"passed": True, "cited_line": 65}, {"passed": True, "cited_line": 65})["passed"])
        self.assertFalse(evaluate_plan_1845([{"line": 10}], [{"line": 65}], {"passed": False, "cited_line": 10}, {"passed": True, "cited_line": 65})["passed"])

        # #1810 merge regression
        mj_rows = [{"id": f"c{i}", "packet": f"p{i}"} for i in range(8)] + [{"id": "other"}]
        decs = {f"c{i}": {"decision": "escalate" if i == 0 else "go", "evidence": "ok"} for i in range(8)}
        m_res = evaluate_merge_1810(mj_rows, decs)
        self.assertTrue(m_res["passed"])
        self.assertEqual(m_res["needless_escalations"], 1)
        decs_fix = dict(decs, c1={"decision": "fix", "evidence": "bad"})
        self.assertFalse(evaluate_merge_1810(mj_rows, decs_fix)["passed"])
        self.assertRaises(EvalError, evaluate_merge_1810, mj_rows, {f"c{i}": decs[f"c{i}"] for i in range(7)})

        # Screen routing branches
        self.assertEqual(route_screen_result(None, error="timeout")["reason"], "error-or-invalid")
        self.assertEqual(route_screen_result(0.10, flags=["uncertain"])["reason"], "flagged")
        self.assertEqual(route_screen_result(0.60)["reason"], "positive")
        self.assertEqual(route_screen_result(0.35)["reason"], "low-confidence")
        self.assertEqual(route_screen_result(0.10)["screen_decision"], "clear")

        # Escalation recall & failure controls
        _, _, strata, archive = _make_population_fixtures(self.pins)
        expected_rows = build_independent_roster(strata, archive, self.pins)["rows"]
        eligible, protected = partition_privacy(expected_rows, set(self.pins["protected_artifact_ids"]))
        label_eligible = [
            dict(r, packet_sha256="pkt", label=("escalate" if r["escalation_class"] == "intent-drop" else "clear"))
            for r in eligible
        ]
        label_protected = [dict(r, packet_sha256="pkt", label="clear") for r in protected]
        # Seed 1 FN and 1 FP to exercise all confusion-matrix branches
        screen_decs = {r["judgment_id"]: route_screen_result(0.9 if r["escalation_class"] == "intent-drop" else 0.1) for r in label_eligible}
        first_pos = next(r for r in label_eligible if r["label"] == "escalate")
        first_neg = next(r for r in label_eligible if r["label"] == "clear")
        screen_decs[first_pos["judgment_id"]] = route_screen_result(0.05)
        screen_decs[first_neg["judgment_id"]] = route_screen_result(0.95)
        esc = evaluate_escalation_recall(label_eligible, screen_decs, label_protected)
        self.assertFalse(esc["passed"])
        self.assertEqual(len(esc["regression_cases"]), 1)
        self.assertEqual(esc["per_class"]["scope-violation"]["status"], "unproven")

        fc_art, unc_art = select_failure_control_artifacts(label_eligible)
        self.assertTrue(
            verify_failure_controls(
                fc_art, unc_art, {fc_art: b"a", unc_art: b"b"}, {fc_art: b"a", unc_art: b"b"},
                {fc_art: {"accepted": True}, unc_art: {"accepted": True}},
            )["passed"]
        )
        self.assertRaises(
            EvalError,
            verify_failure_controls,
            fc_art, unc_art, {fc_art: b"a", unc_art: b"b"}, {fc_art: b"DIFF", unc_art: b"b"},
            {fc_art: {"accepted": True}, unc_art: {"accepted": True}},
        )

        # Matched arms & per-change cost stop (change 1 rises while change 0 drops by more)
        arts = sorted({r["artifact_id"] for r in expected_rows})
        b_arms: dict[str, list[dict]] = {"prep": [], "system2": [], "repair": []}
        s_arms: dict[str, list[dict]] = {"prep": [], "screen": [], "system2": [], "repair": []}
        for i, aid in enumerate(arts):
            app = next(r["application"] for r in expected_rows if r["artifact_id"] == aid)
            for arm_name, dst in (("arm-baseline", b_arms), ("arm-screened", s_arms)):
                dst["prep"].append({
                    "artifact_id": aid, "arm": arm_name, "stage": "prep", "seat": "prep-extractor",
                    "application": app, "packet_sha256": f"p-{aid}", "prompt_sha256": "pp", "schema_sha256": "sp",
                    "response_sha256": f"r-{arm_name}-prep-{aid}", "synthetic": False,
                    "input_tokens": 100, "output_tokens": 20, "cached_tokens": 0, "turns": 1, "wall_latency_s": 0.1,
                    "provider_cost_usd": None, "estimated_usd_at_list_rates": "0.500000" if (i == 0 and arm_name == "arm-baseline") else "0.010000",
                })
                dst["system2"].append({
                    "artifact_id": aid, "arm": arm_name, "stage": "system2", "seat": "system2-blind-judge",
                    "application": app, "packet_sha256": f"s-{aid}", "prompt_sha256": "ps", "schema_sha256": "ss",
                    "response_sha256": f"r-{arm_name}-s2-{aid}", "synthetic": False,
                    "input_tokens": 1000, "output_tokens": 50, "cached_tokens": 0, "turns": 1, "wall_latency_s": 0.2,
                    "provider_cost_usd": None, "estimated_usd_at_list_rates": None if i == 0 else "0.010000",
                    "usage": {"input_tokens": 1000, "output_tokens": 50, "cached_tokens": 0, "cache_write_tokens": 0},
                })
        b_arms["repair"].append({
            "artifact_id": arts[0], "arm": "arm-baseline", "stage": "repair", "seat": "prep-extractor",
            "application": next(r["application"] for r in expected_rows if r["artifact_id"] == arts[0]),
            "response_sha256": "r-rep-0", "synthetic": False,
            "input_tokens": 50, "output_tokens": 10, "cached_tokens": 0, "turns": 1, "wall_latency_s": 0.05,
            "provider_cost_usd": None, "estimated_usd_at_list_rates": "0.001000",
        })
        s_arms["repair"].append({
            "artifact_id": arts[0], "arm": "arm-screened", "stage": "repair", "seat": "screen-shadow",
            "application": next(r["application"] for r in expected_rows if r["artifact_id"] == arts[0]),
            "response_sha256": "r-rep-or-0", "synthetic": False,
            "input_tokens": 40, "output_tokens": 0, "cached_tokens": 0, "turns": 1, "wall_latency_s": 0.04,
            "provider_cost_usd": "0.000200", "estimated_usd_at_list_rates": None,
        })
        for r in eligible:
            s_arms["screen"].append({
                "artifact_id": r["artifact_id"], "judgment_id": r["judgment_id"], "arm": "arm-screened",
                "stage": "screen", "seat": "screen-shadow", "application": r["application"],
                "packet_sha256": "sp", "prompt_sha256": "spp", "schema_sha256": "ssp",
                "response_sha256": f"r-scr-{r['judgment_id']}", "synthetic": False,
                "input_tokens": 80, "output_tokens": 0, "cached_tokens": 0, "turns": 1, "wall_latency_s": 0.02,
                "provider_cost_usd": "0.000100", "estimated_usd_at_list_rates": None,
            })

        arms_res = verify_matched_arms(expected_rows, b_arms, s_arms, {"hist-0"}, live_mode=True)
        self.assertEqual(arms_res["eligible_screen_count"], 1782)
        self.assertEqual(arms_res["baseline_repair_count"], 1)
        self.assertEqual(arms_res["screened_repair_count"], 1)

        bad_b_rep = dict(b_arms, repair=[dict(b_arms["repair"][0], seat="screen-shadow")])
        self.assertRaises(EvalError, verify_matched_arms, expected_rows, bad_b_rep, s_arms, {"hist-0"}, True)

        cost_res = evaluate_matched_cost(expected_rows, b_arms, s_arms, self.rates)
        # Aggregate screened total is lower because arts[0] baseline prep was 0.50, yet arts[1] increased -> stop!
        self.assertLess(Decimal(cost_res["screened_total_usd"]), Decimal(cost_res["baseline_total_usd"]))
        self.assertTrue(cost_res["cost_stop_triggered"])
        self.assertFalse(cost_res["passed"])
        self.assertEqual(Decimal(cost_res["exact_openrouter_screen_usd"]), Decimal("0.178400"))

        bad_or_rep = dict(s_arms, repair=[dict(s_arms["repair"][0], provider_cost_usd=None)])
        self.assertRaises(EvalError, evaluate_matched_cost, expected_rows, b_arms, bad_or_rep, self.rates)
        bad_sub_rep = dict(b_arms, repair=[dict(b_arms["repair"][0], provider_cost_usd="0.01")])
        self.assertRaises(EvalError, evaluate_matched_cost, expected_rows, bad_sub_rep, s_arms, self.rates)

        tel = summarize_arm_telemetry(b_arms, s_arms)
        self.assertEqual(tel["added_turns"], 1782)
        self.assertEqual(tel["openrouter_screen_tokens"]["input_tokens"], 1782 * 80 + 40)
        self.assertGreater(tel["added_wall_latency_s"], 0.0)


if __name__ == "__main__":
    unittest.main()
