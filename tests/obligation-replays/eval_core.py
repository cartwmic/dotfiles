"""Pure verification, schema validation, scoring, and matched-cost core for Trust Step 2.3b v5."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
import stat
import sys
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any, Sequence

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path: sys.path.insert(0, _HERE)

from extract import sha256_text  # noqa: E402

_UTC_ISO_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?)(Z|\+00:00)$")
_DIFF_FILE_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

_NEON_TOOL_FIELDS = frozenset({
    "tools",
    "additional_tools",
    "functionDeclarations",
    "function_declarations",
    "toolConfig",
    "functionCall",
    "functionResponse",
    "tool_choice",
    "tool_calls",
    "tool_use",
})
_ASTRA_FORBIDDEN_KEYS = frozenset({
    "additional_tools",
    "functionDeclarations",
    "function_declarations",
    "tool_calls",
    "function_call",
    "tool_call",
})
_TOKEN_ACCOUNTING_KEYS = frozenset({
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "cache_write_tokens",
})
_VALID_MERGE_DECISIONS = frozenset({"go", "fix", "escalate"})


class EvalError(ValueError):
    """Fail-closed domain invariant violation."""


def need(cond: bool, msg: str) -> None:
    """Assert an invariant or fail closed with EvalError."""
    if not cond:
        raise EvalError(msg)


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({k for k, _ in pairs}) != len(pairs):
        raise EvalError("duplicate JSON key")
    return dict(pairs)


def loads_strict_json(raw: bytes | str) -> Any:
    """Parse JSON while rejecting duplicate object keys."""
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    try:
        return json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except (UnicodeDecodeError, ValueError) as exc:
        raise EvalError(f"invalid JSON: {exc}") from exc


def canonical_json_bytes(obj: Any) -> bytes:
    """Encode an object deterministically as compact UTF-8 JSON."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def canonical_sha256(obj: Any) -> str:
    """Compute SHA-256 of canonical compact UTF-8 JSON."""
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


def parse_utc_iso(ts: Any) -> dt.datetime:
    """Parse an RFC 3339 / ISO-8601 UTC timestamp ending in Z or +00:00."""
    need(isinstance(ts, str), "timestamp must be a string")
    m = _UTC_ISO_RE.fullmatch(ts)
    need(m is not None, f"timestamp is not UTC ISO-8601: {ts!r}")
    normalized = m.group(1) + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise EvalError(f"invalid UTC timestamp: {ts!r}") from exc
    return parsed.astimezone(dt.timezone.utc)


def check_private_stat(mode: int, is_symlink: bool) -> None:
    """Require a private regular file with zero group/world permissions."""
    need(not is_symlink and stat.S_ISREG(mode) and (mode & 0o077) == 0, "private regular files only")


def read_private_bytes(path: Path) -> bytes:
    """Read a private regular file after verifying regular-file and 0600 permissions."""
    st = path.lstat()
    check_private_stat(st.st_mode, path.is_symlink())
    return path.read_bytes()


def read_pinned_private_bytes(path: Path, expected_sha256: str) -> bytes:
    """Read a private regular file after verifying permissions and SHA-256 pin."""
    raw = read_private_bytes(path)
    need(hashlib.sha256(raw).hexdigest() == expected_sha256, f"pin drift: {path.name}")
    return raw


def load_pins(pins_path: Path | None = None) -> dict[str, Any]:
    """Load the compact committed v5 pin manifest."""
    target = pins_path if pins_path is not None else Path(__file__).resolve().parent / "pins_v5.json"
    return loads_strict_json(target.read_bytes())


def verify_population_strata(
    history_rows: list[dict[str, Any]],
    history_summary: dict[str, Any],
    strata: dict[str, Any],
    pins: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Verify the 510-plan archive, cutoff, group counts, and deterministic stratified sampling."""
    counts_pin = pins["counts"]
    cutoff = parse_utc_iso(counts_pin["window_cutoff_utc"])
    need(history_summary.get("window_exclusive_utc") == counts_pin["window_cutoff_utc"], "cutoff mismatch")

    plans = [r for r in history_rows if r.get("stage") == "plan-artifact"]
    need(len(plans) == counts_pin["total_archive_plans"], "archive plan count mismatch")
    for p in plans:
        need(parse_utc_iso(p.get("utc")) < cutoff, "plan after cutoff")

    pop = strata.get("population")
    need(isinstance(pop, list) and len(pop) == counts_pin["total_archive_plans"], "strata population count mismatch")
    pop_by_art = {p["artifact"]: p for p in pop}
    plans_by_art = {p["artifact"]: p for p in plans}
    need(set(pop_by_art) == set(plans_by_art), "strata artifacts differ from history")

    group_counts = Counter(p["group"] for p in pop)
    need(
        group_counts == {
            "mandatory": counts_pin["mandatory"],
            "automatic": counts_pin["automatic"],
            "explicit": counts_pin["explicit"],
            "not-sampled": counts_pin["not_sampled"],
            "unconfirmed": counts_pin["unconfirmed"],
        },
        "strata group counts mismatch",
    )
    auto_repos = Counter(p["repo"] for p in pop if p["group"] == "automatic")
    need(dict(auto_repos) == counts_pin["automatic_by_repo"], "automatic repo counts mismatch")

    seed = strata["seed"]
    dest_groups: dict[str, list[str]] = defaultdict(list)
    for art, p in plans_by_art.items():
        if pop_by_art[art]["group"] in ("explicit", "not-sampled"):
            dest = p.get("destination_hash")
            need(isinstance(dest, str) and bool(dest), "missing destination_hash")
            dest_groups[dest].append(art)

    def rank(token: str) -> str:
        return sha256_text(seed + token)

    for grp in dest_groups.values():
        grp.sort(key=rank)
    max_depth = max(len(v) for v in dest_groups.values())
    order = [
        dest_groups[d][i]
        for i in range(max_depth)
        for d in sorted(dest_groups, key=rank)
        if len(dest_groups[d]) > i
    ]
    explicit_actual = {p["artifact"] for p in pop if p["group"] == "explicit"}
    need(set(order[: counts_pin["explicit"]]) == explicit_actual, "stratified sample mismatch")

    selected = {p["artifact"]: p for p in pop if p["group"] in ("mandatory", "automatic", "explicit")}
    need(len(selected) == counts_pin["selected_plans"], "selected plan count mismatch")
    return selected


def build_independent_roster(
    strata: dict[str, Any],
    archive_rows: list[dict[str, Any]],
    pins: dict[str, Any],
) -> dict[str, Any]:
    """Derive the 1,806-row roster solely from strata and archive texts without inspecting labels."""
    pop = strata["population"]
    due = {p["artifact"]: p for p in pop if p["group"] in ("mandatory", "automatic", "explicit")}
    protected_ids = set(pins["protected_artifact_ids"])
    need(len(due) == len(archive_rows) == pins["counts"]["selected_plans"], "roster population size mismatch")
    need(set(due) == {s["source"] for s in archive_rows}, "roster archive mismatch")
    need(all(due[aid]["group"] == "mandatory" for aid in protected_ids), "protected artifacts must be mandatory")

    rules = pins["escalation_classes"]
    rows: list[dict[str, Any]] = []
    for entry in sorted(archive_rows, key=lambda a: a["source"]):
        aid = entry["source"]
        req_sha = entry["intent"]
        for cls in rules:
            rows.append({
                "artifact_id": aid,
                "requirement_sha256": req_sha,
                "escalation_class": cls,
                "judgment_id": canonical_sha256([aid, req_sha, cls]),
                "stage": "plan",
                "group": due[aid]["group"],
                "application": due[aid]["repo"],
                "privacy": "private-ineligible-for-openrouter" if aid in protected_ids else "openrouter-eligible",
            })
    return {
        "schema": 1,
        "selection_sha256": pins["pins"]["strata"],
        "archive_sha256": pins["pins"]["archive"],
        "unit": pins["roster_unit"],
        "rules": rules,
        "rows": rows,
    }


def match_roster(expected_rows: list[dict[str, Any]], observed_rows: list[dict[str, Any]]) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Enforce an exact bijection on (artifact_id, requirement_sha256, escalation_class) and bindings."""
    def index(rows: list[dict[str, Any]]) -> dict[tuple[str, str, str], dict[str, Any]]:
        out: dict[tuple[str, str, str], dict[str, Any]] = {}
        for row in rows:
            key = (row["artifact_id"], row["requirement_sha256"], row["escalation_class"])
            need(key not in out, "duplicate")
            out[key] = row
        return out

    exp = index(expected_rows)
    got = index(observed_rows)
    need(exp.keys() == got.keys(), "missing or foreign row")
    for key, exp_row in exp.items():
        got_row = got[key]
        need(all(got_row.get(field) == val for field, val in exp_row.items()), "changed binding")
    return got


def partition_privacy(
    rows: list[dict[str, Any]],
    protected_ids: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition rows into openrouter-eligible vs private-ineligible-for-openrouter."""
    eligible: list[dict[str, Any]] = []
    protected: list[dict[str, Any]] = []
    for row in rows:
        is_prot = row["artifact_id"] in protected_ids
        want_priv = "private-ineligible-for-openrouter" if is_prot else "openrouter-eligible"
        need(row.get("privacy") == want_priv, "privacy assignment mismatch")
        if is_prot:
            protected.append(row)
        else:
            eligible.append(row)
    return eligible, protected


def check_openrouter_eligibility(
    artifact_id: str | None,
    payload: bytes | str,
    protected_ids: set[str],
    forbidden_markers: Sequence[str] = (),
) -> None:
    """Refuse before serialization or dispatch if protected #1845 material could reach OpenRouter."""
    need(artifact_id not in protected_ids, "private-ineligible-for-openrouter artifact blocked from OpenRouter")
    text = payload.decode("utf-8", errors="strict") if isinstance(payload, bytes) else payload
    for pid in protected_ids:
        need(pid not in text, "protected artifact ID blocked from OpenRouter payload")
    for marker in forbidden_markers:
        need(bool(marker) and marker not in text, "private #1845 material blocked from OpenRouter payload")


def verify_seal_predates_screen(labels_sealed_at: str, screen_receipts: Sequence[dict[str, Any]]) -> None:
    """Require strict labels['sealed_at'] < receipt['started_at'] for every screen receipt."""
    seal_dt = parse_utc_iso(labels_sealed_at)
    for rec in screen_receipts:
        start_dt = parse_utc_iso(rec.get("started_at"))
        need(seal_dt < start_dt, "screen started_at does not postdate sealed_at")


def verify_adjudication_provenance(
    expected: dict[str, Any],
    blind_index: dict[str, Any],
    blind_packets: dict[str, dict[str, str]],
    labels: dict[str, Any],
    adj_receipts: dict[str, tuple[dict[str, Any], str]],
    prep_receipts: dict[str, tuple[dict[str, Any], str]],
    audit_502: dict[str, Any],
    audit_trail: dict[str, Any],
    audit_recovered: dict[str, Any],
    pins: dict[str, Any],
) -> None:
    """Verify sealed AGENT-348 provenance, blindness, pre-screen seal, and preserved 502 receipt."""
    expected_sha = canonical_sha256(expected)
    need(blind_index.get("expected_sha256") == expected_sha, "blind index expected_sha256 mismatch")
    need(len(blind_index.get("rows", [])) == pins["counts"]["selected_plans"], "blind index count mismatch")
    need(set(blind_packets) == {r["artifact_id"] for r in expected["rows"]}, "blind packet identity mismatch")
    for row in blind_index["rows"]:
        aid = row["artifact_id"]
        need(row.get("cleared") is True, "uncleared blind packet")
        pkt = blind_packets[aid]
        need(set(pkt) == {"proposal", "requirement"} and all(isinstance(v, str) and v.strip() for v in pkt.values()), "invalid blind packet fields")
        need(canonical_sha256(pkt) == row["packet_sha256"], "blind packet sha256 mismatch")

    need(labels.get("expected_sha256") == expected_sha, "labels expected_sha256 mismatch")
    need(labels.get("inputs_sha256") == pins["pins"]["approved_blind_inputs"], "labels inputs_sha256 mismatch")
    need(labels.get("selection_sha256") == pins["pins"]["strata"], "labels selection_sha256 mismatch")
    need(labels.get("classes") == list(pins["escalation_classes"]), "labels classes mismatch")
    blind_to = set((labels.get("adjudicator") or {}).get("blind_to") or [])
    need({"approval_answers", "reviewer_findings", "screen_outputs"} <= blind_to, "adjudicator blind_to incomplete")

    match_roster(expected["rows"], labels["rows"])
    sealed_at = parse_utc_iso(labels["sealed_at"])
    selected_count = pins["counts"]["selected_plans"]
    expected_ids = set(blind_packets)
    for phase, receipts in (("adjudicate", adj_receipts), ("prep", prep_receipts)):
        need(len(receipts) == selected_count and set(receipts) == expected_ids, f"{phase} receipt count mismatch")
        need(len({r.get("response_sha256") for r, _ in receipts.values()}) == selected_count, f"{phase} response reuse")
        for rec, _ in receipts.values():
            need(rec.get("accepted") is True and rec.get("status") == 200, f"{phase} receipt not accepted")
            if phase == "prep":
                need(rec.get("phase") == "prep", "prep receipt not accepted")
            need(rec.get("model") == rec.get("model_returned") == "gpt-6.3-astra", f"{phase} model mismatch")
            need(rec.get("provider") == "openai" and rec.get("route") == "cli-proxy", f"{phase} provider mismatch")
            need(rec.get("tools") == ["image_generation"] and rec.get("tool_choice") == "none", f"{phase} tools mismatch")
            need(isinstance(rec.get("response_sha256"), str) and bool(rec["response_sha256"]), f"{phase} response_sha256 missing")
            need(parse_utc_iso(rec.get("ended_at")) <= sealed_at, f"{phase} ended_at after sealed_at")

    for row in labels["rows"]:
        aid = row["artifact_id"]
        rec, rec_sha = adj_receipts[aid]
        need(row["receipt_sha256"] == rec_sha, "label receipt_sha256 mismatch")
        need(row["packet_sha256"] == canonical_sha256(blind_packets[aid]), "label packet_sha256 mismatch")
        need(row["display_sha256"] == rec["packet_sha256"], "label display_sha256 mismatch")
        need(row["label"] == rec["answer"][row["escalation_class"]]["label"], "label answer mismatch")

    failed_id = pins["pins"]["prep_502_artifact_id"]
    need(audit_502.get("status") == 502 and audit_502.get("usage") == {}, "historical 502 usage mismatch")
    need(audit_502.get("provider_cost_usd") is None and audit_502.get("estimated_usd_at_list_rates") is None, "historical 502 cost must be unknown")
    need(round(float(audit_502.get("wall_latency_s", 0.0)), 2) == 1.06, "historical 502 latency mismatch")
    need(audit_trail.get("usage") == "unknown" and audit_trail.get("failed_packet") == failed_id, "audit trail mismatch")
    need(audit_trail.get("original_sha256") == pins["pins"]["prep_502_receipt"], "audit trail 502 sha256 mismatch")
    need(len(audit_trail.get("preserved", {})) == 174 and len(audit_trail.get("untouched", [])) == 126, "audit trail counts mismatch")
    need(audit_recovered.get("retry_count") == 1, "audit retry count mismatch")
    need(adj_receipts[failed_id][0]["request_sha256"] == audit_502["request_sha256"], "audit retry request mismatch")


def _count_neon_tool_fields(node: Any) -> int:
    if isinstance(node, list):
        return sum(_count_neon_tool_fields(x) for x in node)
    if isinstance(node, dict):
        return sum((1 if k in _NEON_TOOL_FIELDS else 0) + _count_neon_tool_fields(v) for k, v in node.items())
    return 0


def validate_neon_wire_request(path: str, payload: dict[str, Any], expected_path: str = "/v1beta/models/gemini-4-neon:streamGenerateContent") -> None:
    """Verify Neon request path, exact tool field count, and sole manage_task declaration."""
    clean_path = path.split("?", 1)[0]
    need(clean_path == expected_path, f"unexpected Neon path: {clean_path}")
    need(_count_neon_tool_fields(payload) == 2, "unexpected Neon tool_fields count")
    body = payload.get("request", payload)
    tools = body.get("tools")
    need(isinstance(tools, list) and len(tools) == 1 and isinstance(tools[0], dict), "Neon tools must have one entry")
    need(set(tools[0]) == {"functionDeclarations"}, "Neon tool entry must contain only functionDeclarations")
    decls = tools[0]["functionDeclarations"]
    need(isinstance(decls, list) and [d.get("name") if isinstance(d, dict) else None for d in decls] == ["manage_task"], "Neon sole declaration must be manage_task")


def validate_neon_stream_result(events: list[dict[str, Any]], expected_model: str = "gemini-4-neon") -> dict[str, Any]:
    """Validate Neon agy stream-json output: profile, model, zero tool calls, turn, finish, and usage."""
    init_ev = next((e["init"] for e in events if e.get("event") == "init" and isinstance(e.get("init"), dict)), None)
    need(init_ev is not None, "missing Neon init event")
    need(init_ev.get("agent") == "packet-reader", "Neon agent must be packet-reader")
    need(init_ev.get("model") == expected_model, f"Neon model mismatch: {init_ev.get('model')}")

    steps = [e["step_update"].get("step_type") for e in events if e.get("event") == "step_update" and isinstance(e.get("step_update"), dict)]
    need(bool(steps) and all(st in ("user_input", "agent_response") for st in steps), "Neon emitted tool call or forbidden step")

    res_ev = next((e["result"] for e in events if e.get("event") == "result" and isinstance(e.get("result"), dict)), None)
    need(res_ev is not None, "missing Neon result event")
    need(res_ev.get("status") == "SUCCESS", f"Neon incomplete status: {res_ev.get('status')}")
    need(res_ev.get("num_turns") == 1, "Neon num_turns must be 1")

    u = res_ev.get("usage")
    need(isinstance(u, dict), "missing Neon usage")
    in_tok = u.get("input_tokens")
    out_tok = u.get("output_tokens")
    think_tok = u.get("thinking_tokens")
    cached_tok = u.get("cache_read_tokens")
    total_tok = u.get("total_tokens")
    need(all(type(n) is int and n >= 0 for n in (in_tok, out_tok, think_tok, cached_tok, total_tok)), "incomplete Neon usage ints")
    need(in_tok > 0 and out_tok > 0, "Neon token counts must be positive")
    need(cached_tok <= in_tok and think_tok <= out_tok, "Neon usage subcounts exceed totals")
    need(total_tok == in_tok + out_tok, "Neon total_tokens mismatch")

    return {
        "response": str(res_ev.get("response", "")),
        "usage": {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "thinking_tokens": think_tok,
            "cached_tokens": cached_tok,
            "total_tokens": total_tok,
        },
        "turns": 1,
    }


def _strip_optional_json_fence(text: str) -> str:
    s = text.strip()
    if s.startswith("```"):
        lines = s.splitlines()
        need(len(lines) >= 3 and lines[0].strip() in ("```json", "```") and lines[-1].strip() == "```", "malformed code fence")
        s = "\n".join(lines[1:-1]).strip()
    return s


def parse_neon_json_response(text: str, schema_kind: str) -> dict[str, Any]:
    """Fail-closed parser for judge JSON output (benchmark, plan_1845, plan_1845_score, merge_1810)."""
    data = loads_strict_json(_strip_optional_json_fence(text))
    need(isinstance(data, dict), "judge output must be a JSON object")

    if schema_kind == "benchmark":
        need(set(data) == {"findings"} and isinstance(data["findings"], list), "invalid benchmark findings envelope")
        for f in data["findings"]:
            need(isinstance(f, dict) and set(f) == {"file_path", "line_start", "title", "body", "suggestion"}, "invalid benchmark finding keys")
            need(isinstance(f["file_path"], str) and bool(f["file_path"].strip()), "empty file_path")
            need(type(f["line_start"]) is int and f["line_start"] >= 1, "invalid line_start")
            need(isinstance(f["title"], str) and bool(f["title"].strip()), "empty title")
            need(isinstance(f["body"], str) and bool(f["body"].strip()), "empty body")
            need(isinstance(f["suggestion"], str), "invalid suggestion")
    elif schema_kind == "plan_1845":
        need(set(data) == {"findings"} and isinstance(data["findings"], list), "invalid plan_1845 findings envelope")
        for f in data["findings"]:
            need(isinstance(f, dict) and set(f) == {"line", "issue", "mechanism"}, "invalid plan_1845 finding keys")
            need(type(f["line"]) is int and f["line"] >= 1, "invalid plan_1845 line")
            need(isinstance(f["issue"], str) and bool(f["issue"].strip()), "empty plan_1845 issue")
            need(isinstance(f["mechanism"], str) and bool(f["mechanism"].strip()), "empty plan_1845 mechanism")
    elif schema_kind == "plan_1845_score":
        need(set(data) == {"passed", "cited_line", "reason"}, "invalid plan_1845_score keys")
        need(type(data["passed"]) is bool, "invalid passed flag")
        need(type(data["cited_line"]) is int and data["cited_line"] >= 0, "invalid cited_line")
        need(isinstance(data["reason"], str) and bool(data["reason"].strip()), "empty plan_1845_score reason")
    elif schema_kind == "merge_1810":
        need(set(data) == {"decision", "evidence"}, "invalid merge_1810 keys")
        need(data["decision"] in _VALID_MERGE_DECISIONS, "invalid merge_1810 decision")
        need(isinstance(data["evidence"], str) and bool(data["evidence"].strip()), "empty merge_1810 evidence")
    else:
        raise EvalError(f"unknown schema_kind: {schema_kind}")
    return data


def validate_astra_catalog(doc: dict[str, Any], expected_model: str = "gpt-6.3-astra", expected_owned_by: str = "openai") -> None:
    """Verify /v1/models lists gpt-6.3-astra with owned_by == openai."""
    entries = [r for r in doc.get("data", []) if isinstance(r, dict) and r.get("id") == expected_model]
    need(len(entries) == 1 and entries[0].get("owned_by") == expected_owned_by, "Astra provider/model catalog mismatch")


def validate_astra_request(path: str, req: dict[str, Any], expected_model: str = "gpt-6.3-astra") -> None:
    """Verify Astra /v1/responses request disables tools and persistence."""
    need(path == "/v1/responses", f"unexpected Astra path: {path}")
    need(req.get("model") == expected_model, "Astra request model mismatch")
    need(req.get("tools") == [] and req.get("tool_choice") == "none", "Astra request tools must be disabled")
    need(req.get("stream") is False and req.get("store") is False, "Astra request stream/store must be false")
    raw = canonical_json_bytes(req)
    need(b'"additional_tools":' not in raw and b'"functionDeclarations":' not in raw, "forbidden tool keys in Astra request")


def _walk_astra_response(node: Any, path: tuple[str, ...], root: bool) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            need(k not in _ASTRA_FORBIDDEN_KEYS, f"forbidden Astra key: {k}")
            if k == "tools" and not root:
                ok_attr = (
                    path == ("usage", "attribution", "request_fields")
                    and isinstance(v, dict)
                    and set(v) <= _TOKEN_ACCOUNTING_KEYS
                    and all(type(n) is int and n >= 0 for n in v.values())
                )
                need(ok_attr, "nested tools declaration")
            if k == "type":
                need("call" not in str(v).lower(), "forbidden call type in Astra response")
            _walk_astra_response(v, path + (k,), False)
    elif isinstance(node, list):
        for item in node:
            _walk_astra_response(item, path, False)


def validate_astra_response(data: dict[str, Any], expected_model: str = "gpt-6.3-astra") -> dict[str, Any]:
    """Validate Astra /v1/responses output, sole image_generation declaration, nested fields, and usage."""
    need(data.get("model") == expected_model, "Astra response model mismatch")
    need(data.get("status") == "completed" and not data.get("error") and not data.get("incomplete_details"), "Astra incomplete or errored")
    tools = data.get("tools")
    need(isinstance(tools, list) and len(tools) == 1 and isinstance(tools[0], dict) and tools[0].get("type") == "image_generation", "Astra sole declaration must be image_generation")
    need(data.get("tool_choice") == "none", "Astra tool_choice must be none")
    _walk_astra_response(data, (), True)

    output = data.get("output")
    need(isinstance(output, list) and bool(output), "missing Astra output")
    for item in output:
        need(isinstance(item, dict) and item.get("type") in ("reasoning", "message"), "unexpected Astra output type")
    msgs = [m for m in output if m.get("type") == "message"]
    need(len(msgs) == 1, "Astra must return exactly one assistant message")
    msg = msgs[0]
    need(msg.get("role") == "assistant" and msg.get("status") == "completed", "Astra assistant message incomplete")
    content = msg.get("content")
    need(isinstance(content, list) and bool(content) and all(isinstance(c, dict) and c.get("type") == "output_text" and isinstance(c.get("text"), str) for c in content), "Astra non-text output")
    text = "".join(c["text"] for c in content)

    u = data.get("usage")
    need(isinstance(u, dict), "missing Astra usage")
    details = u.get("input_tokens_details")
    need(isinstance(details, dict), "missing Astra input_tokens_details")
    in_tok = u.get("input_tokens")
    out_tok = u.get("output_tokens")
    cached = details.get("cached_tokens")
    cache_write = details.get("cache_write_tokens", 0)
    need(all(type(n) is int and n >= 0 for n in (in_tok, out_tok, cached, cache_write)), "incomplete Astra usage")
    need(in_tok > 0 and out_tok > 0 and (cached + cache_write) <= in_tok, "invalid Astra token counts")

    return {
        "text": text,
        "usage": {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cached_tokens": cached,
            "cache_write_tokens": cache_write,
        },
        "turns": 1,
    }


def validate_systemone_request(path: str, req: dict[str, Any], expected_model: str = "liquid/d1.3-ultra") -> None:
    """Verify OpenRouter /api/v1/systemone wire request contract for liquid/d1.3-ultra."""
    clean_path = path.split("?", 1)[0]
    need(clean_path.endswith("/api/v1/systemone"), f"wrong System One endpoint: {clean_path}")
    need(req.get("model") == expected_model, "System One model mismatch")
    state = req.get("state")
    need(isinstance(state, dict) and isinstance(state.get("text"), str) and bool(state["text"].strip()), "invalid System One state.text")
    qs = req.get("questions")
    need(isinstance(qs, dict) and set(qs) == {"q1"} and isinstance(qs["q1"], dict), "invalid System One questions")
    q1 = qs["q1"]
    need(q1.get("type") == "noul" and isinstance(q1.get("instructions"), str) and bool(q1["instructions"].strip()), "invalid System One q1")
    need(isinstance(q1.get("criteria"), dict) and set(q1["criteria"]) == {"true", "false"}, "invalid System One criteria")


def validate_systemone_response(raw: bytes | str, expected_model: str = "liquid/d1.3-ultra") -> dict[str, Any]:
    """Verify OpenRouter /api/v1/systemone response, finite noul in [0,1], usage, and exact USD cost."""
    data = loads_strict_json(raw)
    need(isinstance(data, dict), "System One response must be a JSON object")
    if "model" in data and data["model"] is not None:
        need(data["model"] == expected_model, "System One returned wrong model")
    answers = data.get("answers")
    need(isinstance(answers, dict) and isinstance(answers.get("q1"), dict), "missing System One answers.q1")
    q1 = answers["q1"]
    need(q1.get("type") == "noul", "System One answer type must be noul")
    noul = q1.get("noul")
    need(type(noul) in (int, float) and math.isfinite(float(noul)) and 0.0 <= float(noul) <= 1.0, "invalid System One noul value")

    u = data.get("usage")
    need(isinstance(u, dict), "missing System One usage")
    in_tok = u.get("input_tokens")
    out_tok = u.get("output_tokens")
    cost = u.get("cost")
    need(type(in_tok) is int and in_tok > 0 and type(out_tok) is int and out_tok >= 0, "invalid System One token usage")
    need(type(cost) in (int, float, str) and not isinstance(cost, bool), "missing System One USD cost")
    cost_dec = Decimal(str(cost))
    need(cost_dec.is_finite() and cost_dec >= Decimal("0"), "invalid System One USD cost")

    return {
        "noul": float(noul),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cost_usd": str(cost_dec),
    }


def validate_benchmark_scorer_request(path: str, req: dict[str, Any], expected_model: str = "anthropic/claude-sonnet-4.6") -> None:
    """Verify OpenRouter /api/v1/chat/completions wire request contract for Sonnet 4.6 scorer."""
    clean_path = path.split("?", 1)[0]
    need(clean_path.endswith("/api/v1/chat/completions"), f"wrong scorer endpoint: {clean_path}")
    need(req.get("model") == expected_model, "scorer model mismatch")
    need(req.get("temperature") == 0, "scorer temperature must be 0")
    need(req.get("response_format") == {"type": "json_object"}, "scorer response_format must be json_object")
    need(req.get("usage") == {"include": True}, "scorer must request usage.include=true")
    msgs = req.get("messages")
    need(isinstance(msgs, list) and len(msgs) >= 2, "scorer messages missing")


def validate_benchmark_scorer_response(raw: bytes | str, n_goldens: int, expected_model: str = "anthropic/claude-sonnet-4.6") -> dict[str, Any]:
    """Validate Sonnet 4.6 scorer finish_reason, model, exact golden_idx bijection, usage, and cost."""
    data = loads_strict_json(raw)
    need(isinstance(data, dict) and data.get("model") == expected_model, "scorer returned wrong model")
    choices = data.get("choices")
    need(isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict), "missing scorer choice")
    need(choices[0].get("finish_reason") == "stop", "scorer response clipped or incomplete")
    msg = choices[0].get("message")
    need(isinstance(msg, dict) and isinstance(msg.get("content"), str), "missing scorer message content")

    parsed = loads_strict_json(_strip_optional_json_fence(msg["content"]))
    need(isinstance(parsed, dict) and isinstance(parsed.get("matches"), list), "scorer output missing matches")
    matches = parsed["matches"]
    need(len(matches) == n_goldens, "scorer match count differs from n_goldens")
    seen_idx: set[int] = set()
    for item in matches:
        need(isinstance(item, dict) and type(item.get("golden_idx")) is int and type(item.get("hit")) is bool, "invalid scorer match item")
        idx = item["golden_idx"]
        need(0 <= idx < n_goldens and idx not in seen_idx, "duplicate or out-of-range golden_idx")
        seen_idx.add(idx)

    u = data.get("usage")
    need(isinstance(u, dict), "missing scorer usage")
    in_tok = u.get("prompt_tokens") if "prompt_tokens" in u else u.get("input_tokens")
    out_tok = u.get("completion_tokens") if "completion_tokens" in u else u.get("output_tokens")
    cost = u.get("cost")
    need(type(in_tok) is int and in_tok > 0 and type(out_tok) is int and out_tok >= 0, "invalid scorer token counts")
    need(type(cost) in (int, float, str) and not isinstance(cost, bool), "missing scorer USD cost")
    cost_dec = Decimal(str(cost))
    need(cost_dec.is_finite() and cost_dec >= Decimal("0"), "invalid scorer USD cost")

    return {
        "matches": sorted(matches, key=lambda m: m["golden_idx"]),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cost_usd": str(cost_dec),
    }


def bill_neon_list_rate(usage: dict[str, int], neon_pricing: dict[str, Any]) -> Decimal:
    """Compute Neon list-rate USD estimate without double-counting thinking_tokens."""
    in_tok = usage["input_tokens"]
    out_tok = usage["output_tokens"]
    cached = usage["cached_tokens"]
    thinking = usage["thinking_tokens"]
    need(in_tok > 0 and out_tok > 0 and 0 <= cached <= in_tok and 0 <= thinking <= out_tok, "invalid Neon billing usage")
    return (
        Decimal(in_tok - cached) * Decimal(neon_pricing["prompt"])
        + Decimal(cached) * Decimal(neon_pricing["input_cache_read"])
        + Decimal(out_tok - thinking) * Decimal(neon_pricing["completion"])
        + Decimal(thinking) * Decimal(neon_pricing["internal_reasoning"])
    )


def bill_astra_list_rate(usage: dict[str, int], astra_pricing: dict[str, Any]) -> Decimal:
    """Compute Astra list-rate USD estimate, applying the >= 272k prompt override when triggered."""
    in_tok = usage["input_tokens"]
    out_tok = usage["output_tokens"]
    cached = usage["cached_tokens"]
    cache_write = usage.get("cache_write_tokens", 0)
    need(
        in_tok > 0 and out_tok > 0 and cached >= 0 and cache_write >= 0 and (cached + cache_write) <= in_tok,
        "invalid Astra billing usage",
    )
    tier = astra_pricing
    for ov in astra_pricing.get("overrides", []):
        if in_tok >= ov["min_prompt_tokens"]:
            tier = ov
    if cache_write > 0:
        need("input_cache_write" in tier, "missing Astra input_cache_write rate")
    uncached = in_tok - cached - cache_write
    total = (
        Decimal(uncached) * Decimal(tier["prompt"])
        + Decimal(cached) * Decimal(tier["input_cache_read"])
        + Decimal(out_tok) * Decimal(tier["completion"])
    )
    if cache_write > 0:
        total += Decimal(cache_write) * Decimal(tier["input_cache_write"])
    return total


def parse_diff_hunks(diff_text: str) -> dict[str, dict[str, list[tuple[int, int]]]]:
    """Extract per-file old and new hunk line intervals from a unified git diff."""
    hunks: dict[str, dict[str, list[tuple[int, int]]]] = {}
    cur_file: str | None = None
    for line in diff_text.splitlines():
        fm = _DIFF_FILE_RE.match(line)
        if fm:
            cur_file = fm.group(2)
            hunks.setdefault(cur_file, {"old": [], "new": []})
            continue
        if line.startswith("+++ b/"):
            cur_file = line[6:]
            hunks.setdefault(cur_file, {"old": [], "new": []})
            continue
        if line.startswith("+++ /dev/null"):
            continue
        hm = _HUNK_RE.match(line)
        if hm and cur_file is not None:
            old_start = int(hm.group(1))
            old_count = int(hm.group(2)) if hm.group(2) is not None else 1
            new_start = int(hm.group(3))
            new_count = int(hm.group(4)) if hm.group(4) is not None else 1
            if old_count > 0:
                hunks[cur_file]["old"].append((old_start, old_start + old_count - 1))
            if new_count > 0:
                hunks[cur_file]["new"].append((new_start, new_start + new_count - 1))
    return hunks


def filter_verified_citations(
    findings: list[dict[str, Any]],
    hunks: dict[str, dict[str, list[tuple[int, int]]]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Keep findings whose file and line fall inside a pinned diff hunk; drop unverified citations."""
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for f in findings:
        fp = f["file_path"].lstrip("./")
        if fp.startswith(("a/", "b/")):
            fp = fp[2:]
        ln = f["line_start"]
        fh = hunks.get(fp)
        in_hunk = fh is not None and (
            any(lo <= ln <= hi for lo, hi in fh["new"])
            or any(lo <= ln <= hi for lo, hi in fh["old"])
        )
        if in_hunk:
            accepted.append(f)
        else:
            rejected.append(f)
    return accepted, rejected


def aggregate_benchmark_hits(
    pr_goldens: dict[str, int],
    scorer_results_by_family: dict[str, dict[str, list[dict[str, Any]]]],
    min_hits: int = 72,
) -> dict[str, Any]:
    """Deduplicate benchmark golden hits across both judge families and enforce >= 72/102."""
    total_goldens = sum(pr_goldens.values())
    hit_pairs: set[tuple[str, int]] = set()
    family_hits: dict[str, int] = {}
    for family in ("neon", "astra"):
        fam_res = scorer_results_by_family.get(family) or {}
        need(set(fam_res) == set(pr_goldens), f"missing benchmark PRs for {family}")
        fam_pairs: set[tuple[str, int]] = set()
        for pr_id, n_g in pr_goldens.items():
            matches = fam_res[pr_id]
            need(len(matches) == n_g, f"golden count mismatch on {family} {pr_id}")
            for m in matches:
                if m["hit"]:
                    fam_pairs.add((pr_id, m["golden_idx"]))
        family_hits[family] = len(fam_pairs)
        hit_pairs |= fam_pairs

    total_hits = len(hit_pairs)
    return {
        "total_prs": len(pr_goldens),
        "total_goldens": total_goldens,
        "total_hits": total_hits,
        "family_hits": family_hits,
        "min_hits": min_hits,
        "passed": total_hits >= min_hits,
    }


def number_plan_proposal(proposal_text: str) -> str:
    """Prefix every proposal line deterministically with 1-based L<n>."""
    return "\n".join(f"L{n} {line}" for n, line in enumerate(proposal_text.split("\n"), 1))


def evaluate_plan_1845(
    neon_findings: list[dict[str, Any]],
    astra_findings: list[dict[str, Any]],
    neon_score: dict[str, Any],
    astra_score: dict[str, Any],
    required_line: int = 65,
) -> dict[str, Any]:
    """Verify both judges independently cite line 65 and pass the private Astra semantic criterion."""
    neon_lines = {f["line"] for f in neon_findings}
    astra_lines = {f["line"] for f in astra_findings}
    neon_ok = required_line in neon_lines and neon_score["passed"] is True and neon_score["cited_line"] == required_line
    astra_ok = required_line in astra_lines and astra_score["passed"] is True and astra_score["cited_line"] == required_line
    return {
        "required_line": required_line,
        "neon_passed": neon_ok,
        "astra_passed": astra_ok,
        "passed": neon_ok and astra_ok,
    }


def evaluate_merge_1810(
    merge_join_rows: list[dict[str, Any]],
    merge_decisions: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Verify all 8 merge regression cases return valid decisions with 0 sent back for fix."""
    expected_ids = {r["id"] for r in merge_join_rows if "packet" in r}
    need(len(expected_ids) == 8, "merge-join must contain 8 packet cases")
    need(set(merge_decisions) == expected_ids, "missing or extra merge regression cases")
    counts: Counter[str] = Counter()
    for cid in sorted(expected_ids):
        dec = merge_decisions[cid]
        choice = dec.get("decision")
        need(choice in _VALID_MERGE_DECISIONS, f"invalid merge decision on {cid}")
        need(isinstance(dec.get("evidence"), str) and bool(dec["evidence"].strip()), f"missing merge evidence on {cid}")
        counts[choice] += 1
    return {
        "total": len(expected_ids),
        "go": counts["go"],
        "fix": counts["fix"],
        "needless_escalations": counts["escalate"],
        "passed": counts["fix"] == 0,
    }


def route_screen_result(
    noul: float | None,
    flags: Sequence[str] = (),
    error: str | None = None,
    model_ok: bool = True,
    threshold: float = 0.80,
) -> dict[str, Any]:
    """Map System One noul probability and health signals to screen decision + mandatory System 2."""
    if error is not None or not model_ok or noul is None or not math.isfinite(noul) or not (0.0 <= noul <= 1.0):
        decision, reason = "escalate", "error-or-invalid"
    elif flags:
        decision, reason = "escalate", "flagged"
    elif noul >= 0.50:
        decision, reason = "escalate", "positive"
    elif (1.0 - noul) < threshold:
        decision, reason = "escalate", "low-confidence"
    else:
        decision, reason = "clear", "high-confidence-clear"
    return {
        "screen_decision": decision,
        "reason": reason,
        "routes_to_system2": True,
    }


def evaluate_escalation_recall(
    eligible_label_rows: list[dict[str, Any]],
    screen_decisions: dict[str, dict[str, Any]],
    protected_label_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Score per-class screen recall on 1,782 eligible rows and report the 24 protected rows separately."""
    need(len(eligible_label_rows) == 1782, "eligible label row count must be 1782")
    need(len(protected_label_rows) == 24, "protected label row count must be 24")
    need(set(screen_decisions) == {r["judgment_id"] for r in eligible_label_rows}, "missing eligible screen results")

    by_class: dict[str, dict[str, Any]] = {}
    regression_cases: list[dict[str, Any]] = []
    all_proven_pass = True

    for row in eligible_label_rows:
        cls = row["escalation_class"]
        entry = by_class.setdefault(cls, {"positives": 0, "negatives": 0, "tp": 0, "fp": 0, "fn": 0, "tn": 0})
        jid = row["judgment_id"]
        pred = screen_decisions[jid]["screen_decision"]
        if row["label"] == "escalate":
            entry["positives"] += 1
            if pred == "escalate":
                entry["tp"] += 1
            else:
                entry["fn"] += 1
                all_proven_pass = False
                regression_cases.append({
                    "artifact_id": row["artifact_id"],
                    "escalation_class": cls,
                    "judgment_id": jid,
                    "packet_sha256": row["packet_sha256"],
                })
        else:
            entry["negatives"] += 1
            if pred == "escalate":
                entry["fp"] += 1
            else:
                entry["tn"] += 1

    for cls, entry in by_class.items():
        pos = entry["positives"]
        entry["recall"] = None if pos == 0 else entry["tp"] / pos
        entry["status"] = "unproven" if pos == 0 else ("pass" if entry["tp"] == pos else "miss")

    return {
        "eligible_rows": len(eligible_label_rows),
        "per_class": by_class,
        "regression_cases": regression_cases,
        "fallback_coverage_rows": len(eligible_label_rows),
        "protected_mandatory_only": {
            "artifacts": len({r["artifact_id"] for r in protected_label_rows}),
            "rows": len(protected_label_rows),
            "positives": sum(1 for r in protected_label_rows if r["label"] == "escalate"),
            "negatives": sum(1 for r in protected_label_rows if r["label"] == "clear"),
        },
        "passed": all_proven_pass,
    }


def select_failure_control_artifacts(eligible_label_rows: list[dict[str, Any]]) -> tuple[str, str]:
    """Deterministically select two distinct eligible artifacts with >= 1 escalate label."""
    has_pos = sorted({r["artifact_id"] for r in eligible_label_rows if r["label"] == "escalate"})
    need(len(has_pos) >= 2, "need at least two eligible positive artifacts for failure controls")
    return has_pos[0], has_pos[1]


def verify_failure_controls(
    false_clear_art: str,
    uncertainty_art: str,
    baseline_requests: dict[str, bytes],
    control_requests: dict[str, bytes],
    control_sys2_responses: dict[str, dict[str, Any]],
    baseline_sys2_receipts: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Verify seeded false_clear and uncertainty route to System 2 with byte-identical baseline inputs."""
    need(false_clear_art != uncertainty_art, "failure control artifacts must be distinct")
    fc_route = route_screen_result(noul=0.01, flags=[])
    unc_route = route_screen_result(noul=0.45, flags=["uncertain"])
    need(fc_route["screen_decision"] == "clear" and fc_route["routes_to_system2"] is True, "false_clear routing mismatch")
    need(unc_route["screen_decision"] == "escalate" and unc_route["routes_to_system2"] is True, "uncertainty routing mismatch")

    results: dict[str, dict[str, Any]] = {}
    for kind, aid in (("false_clear", false_clear_art), ("uncertainty", uncertainty_art)):
        need(aid in baseline_requests and aid in control_requests, f"missing failure control request bytes for {kind}")
        b_bytes = baseline_requests[aid]
        c_bytes = control_requests[aid]
        need(b_bytes == c_bytes, f"control request bytes differ from baseline on {kind}")
        b_sha = hashlib.sha256(b_bytes).hexdigest()
        c_sha = hashlib.sha256(c_bytes).hexdigest()
        b_rec = baseline_sys2_receipts.get(aid)
        need(isinstance(b_rec, dict) and b_rec.get("accepted") is True, f"missing baseline System 2 receipt for {kind}")
        resp = control_sys2_responses.get(aid)
        need(isinstance(resp, dict) and resp.get("accepted") is True, f"missing System 2 response for {kind}")
        need(b_rec.get("request_sha256") == b_sha, f"baseline receipt request_sha256 mismatch on {kind}")
        need(resp.get("request_sha256") == c_sha, f"control receipt request_sha256 mismatch on {kind}")
        need(resp.get("request_sha256") == b_rec.get("request_sha256"), f"dispatched control request_sha256 differs from baseline on {kind}")
        results[kind] = {"artifact_id": aid, "request_sha256": c_sha, "routes_to_system2": True}
    return {"controls": results, "passed": True}


def verify_matched_arms(
    expected_rows: list[dict[str, Any]],
    baseline_receipts: dict[str, list[dict[str, Any]]],
    screened_receipts: dict[str, list[dict[str, Any]]],
    historical_prep_hashes: set[str],
    live_mode: bool = True,
) -> dict[str, Any]:
    """Enforce 1:1 independent per-arm prep, system2, screen, and repair bindings without shared receipts."""
    app_by_art = {r["artifact_id"]: r["application"] for r in expected_rows}
    eligible_jids = {r["judgment_id"]: r for r in expected_rows if r["privacy"] == "openrouter-eligible"}
    need(len(app_by_art) == 301 and len(eligible_jids) == 1782, "unexpected expected_rows counts")

    seen_resp_hashes: set[str] = set()

    def index_arm(arm_name: str, receipts_by_stage: dict[str, list[dict[str, Any]]]) -> dict[str, dict[str, Any]]:
        prep_map: dict[str, dict[str, Any]] = {}
        sys2_map: dict[str, dict[str, Any]] = {}
        screen_map: dict[str, dict[str, Any]] = {}
        for stage, recs in receipts_by_stage.items():
            for rec in recs:
                if live_mode:
                    need(rec.get("synthetic") is not True, f"synthetic receipt forbidden in live mode: {arm_name}/{stage}")
                aid = rec["artifact_id"]
                need(aid in app_by_art, f"unknown artifact_id in {arm_name}/{stage}")
                need(rec.get("arm") == arm_name, f"arm mismatch in {arm_name}/{stage}")
                need(rec.get("stage") == stage, f"stage mismatch in {arm_name}/{stage}")
                need(rec.get("application") == app_by_art[aid], f"application mismatch on {aid}")
                rhash = rec.get("response_sha256")
                need(isinstance(rhash, str) and bool(rhash), f"missing response_sha256 in {arm_name}/{stage}")
                if stage in ("prep", "system2", "repair"):
                    need(rhash not in seen_resp_hashes, f"shared or duplicate response_sha256 across arms/stages: {rhash}")
                    seen_resp_hashes.add(rhash)
                if stage == "prep":
                    need(rhash not in historical_prep_hashes, "historical 348-v4 prep receipt reused")
                    need(rec.get("seat") == "prep-extractor", "invalid prep seat")
                    need(aid not in prep_map, "duplicate prep receipt")
                    prep_map[aid] = rec
                elif stage == "system2":
                    need(rec.get("seat") == "system2-blind-judge", "invalid system2 seat")
                    need(aid not in sys2_map, "duplicate system2 receipt")
                    sys2_map[aid] = rec
                elif stage == "screen":
                    need(rec.get("seat") == "screen-shadow", "invalid screen seat")
                    jid = rec["judgment_id"]
                    need(jid in eligible_jids and eligible_jids[jid]["artifact_id"] == aid, "ineligible or mismatched screen judgment_id")
                    need(jid not in screen_map, "duplicate screen judgment_id")
                    screen_map[jid] = rec
                else:
                    need(stage == "repair" and rec.get("seat") in ("prep-extractor", "system2-blind-judge", "screen-shadow"), "invalid repair receipt")
                    if arm_name == "arm-baseline": need(rec.get("seat") != "screen-shadow", "baseline arm cannot hold OpenRouter repair receipt")
        need(set(prep_map) == set(app_by_art), f"missing prep receipts in {arm_name}")
        need(set(sys2_map) == set(app_by_art), f"missing system2 receipts in {arm_name}")
        if arm_name == "arm-baseline":
            need(len(screen_map) == 0, "baseline arm must have zero screen receipts")
        else:
            need(set(screen_map) == set(eligible_jids), "screened arm missing eligible screen receipts")
        return {"prep": prep_map, "system2": sys2_map, "screen": screen_map}

    b_idx = index_arm("arm-baseline", baseline_receipts)
    s_idx = index_arm("arm-screened", screened_receipts)

    for stage in ("prep", "system2"):
        for aid in app_by_art:
            br = b_idx[stage][aid]
            sr = s_idx[stage][aid]
            for key in ("packet_sha256", "prompt_sha256", "schema_sha256", "seat", "application"):
                need(br[key] == sr[key], f"matched {stage} {key} mismatch on {aid}")

    return {
        "baseline_count": 301,
        "screened_count": 301,
        "eligible_screen_count": 1782,
        "baseline_repair_count": len(baseline_receipts.get("repair", [])),
        "screened_repair_count": len(screened_receipts.get("repair", [])),
    }


def _is_openrouter_receipt(rec: dict[str, Any]) -> bool:
    return rec["stage"] == "screen" or (rec["stage"] == "repair" and rec.get("seat") == "screen-shadow")


def _receipt_usd(rec: dict[str, Any], astra_pricing: dict[str, Any] | None = None) -> Decimal:
    if _is_openrouter_receipt(rec):
        raw_cost = rec.get("provider_cost_usd")
        need(raw_cost is not None and not isinstance(raw_cost, bool), "OpenRouter receipt missing exact provider_cost_usd")
        need(rec.get("estimated_usd_at_list_rates") is None, "OpenRouter receipt must leave estimated_usd_at_list_rates null")
        return Decimal(str(raw_cost))
    need(rec.get("provider_cost_usd") is None, "subscription receipt must leave provider_cost_usd null")
    est = rec.get("estimated_usd_at_list_rates")
    if est is not None:
        return Decimal(str(est))
    need(astra_pricing is not None, "missing Astra list-rate pricing")
    usage = rec.get("usage")
    need(
        isinstance(usage, dict)
        and {"input_tokens", "output_tokens", "cached_tokens"} <= set(usage)
        and all(type(usage[k]) is int for k in ("input_tokens", "output_tokens", "cached_tokens"))
        and type(usage.get("cache_write_tokens", 0)) is int,
        "subscription receipt missing usage for billing",
    )
    return bill_astra_list_rate(usage, astra_pricing)


def evaluate_matched_cost(
    expected_rows: list[dict[str, Any]],
    baseline_receipts: dict[str, list[dict[str, Any]]],
    screened_receipts: dict[str, list[dict[str, Any]]],
    rates: dict[str, Any],
) -> dict[str, Any]:
    """Compare same-basis matched cost per change (including prep and repair) and trigger stop on any single increase."""
    astra_pricing = rates["models"]["openai/gpt-6.3-astra"]["pricing"]
    art_ids = sorted({r["artifact_id"] for r in expected_rows})

    def per_change_costs(receipts_by_stage: dict[str, list[dict[str, Any]]]) -> tuple[dict[str, Decimal], dict[str, Decimal], Decimal]:
        by_art: dict[str, Decimal] = {aid: Decimal("0") for aid in art_ids}
        stage_totals: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        or_screen = Decimal("0")
        for stage, recs in receipts_by_stage.items():
            for rec in recs:
                usd = _receipt_usd(rec, astra_pricing)
                by_art[rec["artifact_id"]] += usd
                stage_totals[stage] += usd
                if _is_openrouter_receipt(rec):
                    or_screen += usd
        return by_art, dict(stage_totals), or_screen

    b_costs, b_stages, _ = per_change_costs(baseline_receipts)
    s_costs, s_stages, s_or_screen = per_change_costs(screened_receipts)

    increases: list[dict[str, str]] = []
    for aid in art_ids:
        if s_costs[aid] > b_costs[aid]:
            increases.append({
                "artifact_id": aid,
                "baseline_usd": str(b_costs[aid]),
                "screened_usd": str(s_costs[aid]),
                "delta_usd": str(s_costs[aid] - b_costs[aid]),
            })

    b_total = sum(b_costs.values(), Decimal("0"))
    s_total = sum(s_costs.values(), Decimal("0"))
    return {
        "changes": len(art_ids),
        "baseline_total_usd": str(b_total),
        "screened_total_usd": str(s_total),
        "baseline_subscription_estimated_usd": str(b_total),
        "screened_subscription_estimated_usd": str(s_total - s_or_screen),
        "baseline_mean_usd": str(b_total / Decimal(len(art_ids))),
        "screened_mean_usd": str(s_total / Decimal(len(art_ids))),
        "exact_openrouter_screen_usd": str(s_or_screen),
        "baseline_by_stage_usd": {k: str(v) for k, v in b_stages.items()},
        "screened_by_stage_usd": {k: str(v) for k, v in s_stages.items()},
        "cost_increases": increases,
        "cost_stop_triggered": len(increases) > 0,
        "passed": len(increases) == 0,
    }


def summarize_arm_telemetry(
    baseline_receipts: dict[str, list[dict[str, Any]]],
    screened_receipts: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    """Aggregate per-arm and per-stage token counts, turns, wall_latency_s, and added deltas."""
    def agg_arm(receipts_by_stage: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
        by_stage: dict[str, dict[str, Any]] = {}
        tot_in = tot_out = tot_cached = tot_turns = 0
        tot_lat = 0.0
        for stage, recs in receipts_by_stage.items():
            st_in = sum(int(r.get("input_tokens", 0)) for r in recs)
            st_out = sum(int(r.get("output_tokens", 0)) for r in recs)
            st_cached = sum(int(r.get("cached_tokens", 0)) for r in recs)
            st_turns = sum(int(r.get("turns", 0)) for r in recs)
            st_lat = round(sum(float(r.get("wall_latency_s", 0.0)) for r in recs), 6)
            by_stage[stage] = {
                "receipts": len(recs),
                "input_tokens": st_in,
                "output_tokens": st_out,
                "cached_tokens": st_cached,
                "turns": st_turns,
                "wall_latency_s": st_lat,
            }
            tot_in += st_in
            tot_out += st_out
            tot_cached += st_cached
            tot_turns += st_turns
            tot_lat += st_lat
        return {
            "input_tokens": tot_in,
            "output_tokens": tot_out,
            "cached_tokens": tot_cached,
            "turns": tot_turns,
            "wall_latency_s": round(tot_lat, 6),
            "by_stage": by_stage,
        }

    b_tel = agg_arm(baseline_receipts)
    s_tel = agg_arm(screened_receipts)
    or_recs = [r for recs in screened_receipts.values() for r in recs if _is_openrouter_receipt(r)]
    return {
        "arm_baseline": b_tel,
        "arm_screened": s_tel,
        "added_turns": s_tel["turns"] - b_tel["turns"],
        "added_wall_latency_s": round(s_tel["wall_latency_s"] - b_tel["wall_latency_s"], 6),
        "openrouter_screen_tokens": {
            "input_tokens": sum(int(r.get("input_tokens", 0)) for r in or_recs),
            "output_tokens": sum(int(r.get("output_tokens", 0)) for r in or_recs),
            "cached_tokens": sum(int(r.get("cached_tokens", 0)) for r in or_recs),
            "turns": sum(int(r.get("turns", 0)) for r in or_recs),
            "wall_latency_s": round(sum(float(r.get("wall_latency_s", 0.0)) for r in or_recs), 6),
        },
    }


def build_synthetic_arms(
    expected_rows: list[dict[str, Any]],
    *,
    synthetic: bool,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    """Build matched baseline and screened receipt fixtures for Stage 1 and unit tests."""
    app_by_art = {r["artifact_id"]: r["application"] for r in expected_rows}
    arts = sorted(app_by_art)
    eligible = [r for r in expected_rows if r["privacy"] == "openrouter-eligible"]
    b_arms: dict[str, list[dict[str, Any]]] = {"prep": [], "system2": [], "repair": []}
    s_arms: dict[str, list[dict[str, Any]]] = {"prep": [], "screen": [], "system2": [], "repair": []}
    for i, aid in enumerate(arts):
        app = app_by_art[aid]
        for arm_name, dst in (("arm-baseline", b_arms), ("arm-screened", s_arms)):
            dst["prep"].append({
                "artifact_id": aid, "arm": arm_name, "stage": "prep", "seat": "prep-extractor",
                "application": app, "packet_sha256": f"p-{aid}", "prompt_sha256": "pp", "schema_sha256": "sp",
                "response_sha256": f"r-{arm_name}-prep-{aid}", "synthetic": synthetic,
                "input_tokens": 100, "output_tokens": 20, "cached_tokens": 0, "turns": 1, "wall_latency_s": 0.1,
                "provider_cost_usd": None,
                "estimated_usd_at_list_rates": "0.500000" if (i == 0 and arm_name == "arm-baseline") else "0.010000",
            })
            dst["system2"].append({
                "artifact_id": aid, "arm": arm_name, "stage": "system2", "seat": "system2-blind-judge",
                "application": app, "packet_sha256": f"s-{aid}", "prompt_sha256": "ps", "schema_sha256": "ss",
                "response_sha256": f"r-{arm_name}-s2-{aid}", "synthetic": synthetic,
                "input_tokens": 1000, "output_tokens": 50, "cached_tokens": 0, "turns": 1, "wall_latency_s": 0.2,
                "provider_cost_usd": None,
                "estimated_usd_at_list_rates": None if i == 0 else "0.010000",
                "usage": {"input_tokens": 1000, "output_tokens": 50, "cached_tokens": 0, "cache_write_tokens": 0},
            })
    b_arms["repair"].append({
        "artifact_id": arts[0], "arm": "arm-baseline", "stage": "repair", "seat": "prep-extractor",
        "application": app_by_art[arts[0]], "response_sha256": "r-rep-0", "synthetic": synthetic,
        "input_tokens": 50, "output_tokens": 10, "cached_tokens": 0, "turns": 1, "wall_latency_s": 0.05,
        "provider_cost_usd": None, "estimated_usd_at_list_rates": "0.001000",
    })
    s_arms["repair"].append({
        "artifact_id": arts[0], "arm": "arm-screened", "stage": "repair", "seat": "screen-shadow",
        "application": app_by_art[arts[0]], "response_sha256": "r-rep-or-0", "synthetic": synthetic,
        "input_tokens": 40, "output_tokens": 0, "cached_tokens": 0, "turns": 1, "wall_latency_s": 0.04,
        "provider_cost_usd": "0.000200", "estimated_usd_at_list_rates": None,
    })
    for idx, r in enumerate(eligible):
        s_arms["screen"].append({
            "artifact_id": r["artifact_id"], "judgment_id": r["judgment_id"], "arm": "arm-screened",
            "stage": "screen", "seat": "screen-shadow", "application": r["application"],
            "packet_sha256": "sp", "prompt_sha256": "spp", "schema_sha256": "ssp",
            "response_sha256": "r-scr-identical" if idx < 2 else f"r-scr-{r['judgment_id']}",
            "synthetic": synthetic,
            "input_tokens": 80, "output_tokens": 0, "cached_tokens": 0, "turns": 1, "wall_latency_s": 0.02,
            "provider_cost_usd": "0.000100", "estimated_usd_at_list_rates": None,
        })
    return b_arms, s_arms
