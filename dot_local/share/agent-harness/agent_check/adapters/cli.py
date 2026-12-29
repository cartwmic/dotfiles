"""CLI entrypoint adapter for agent-check."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from agent_check.adapters.openrouter import (
    DEFAULT_DEADLINE_S,
    DEFAULT_TIMEOUT_S,
    STOP_TIMEOUT_S,
    OpenRouterDecisionAdapter,
    RetryingClassifier,
)
from agent_check.adapters.storage import (
    FileStateAdapter,
    JsonlLogAdapter,
    load_routing_config,
    prepare_serial_rollback,
    utility_evidence,
)
from agent_check.adapters.turn_evidence import LiveTurnEvidenceAdapter
from agent_check.domain.models import (
    APPROVED_MODELS,
    EMPTY_PROMISE_RULE,
    STOP_RULES,
    BENCH_KINDS,
    CheckMode,
    DEFAULT_MODEL,
    INTENT_KINDS,
    validate_model,
)
from agent_check.domain.routing import role_for_rule
from agent_check.usecases.promise_check import BOARD_CACHED, BOARD_UNVERIFIED, board_choice_hash, run_empty_promise_check
from agent_check.usecases.engine import (
    run_bench,
    run_intent_check,
    run_mode_reset,
    run_mode_set,
    run_stop_check,
    run_claim_check,
)
from agent_check.usecases.utility_sample import WINDOW_DAYS, sample_rule
from agent_check.usecases.churn import parse_churn_input, run_churn


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _ms_now() -> int:
    return int(time.monotonic() * 1000)


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _maybe_kick_main_turn_sync() -> None:
    """Start detached background unread-results sync at Main's turn end (personal only; no-op elsewhere)."""
    if os.environ.get("UNREAD_RESULTS_IN_SYNC") == "1" or os.environ.get("MAIN_TURN_END_SYNC_DISABLE") == "1":
        return
    tid = os.environ.get("T3CODE_THREAD_ID", "").strip()
    if not tid:
        return
    hook = Path(__file__).resolve().parents[2] / "workflow_clients/main_turn_end_sync.py"
    if not hook.is_file():
        return
    try:
        subprocess.Popen(
            [sys.executable, str(hook), "--thread", tid],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        pass


def _session_id() -> Optional[str]:
    for key in ("T3CODE_THREAD_ID", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
        val = os.environ.get(key)
        if val:
            return val
    return None


def _stop_off_threads_path() -> Path:
    override = os.environ.get("AGENT_CHECK_STOP_OFF_THREADS")
    if override:
        return Path(override)
    return Path.home() / ".config/agent-harness/agent-check-stop-off-threads"


def _is_stop_disabled_for_session(session: Optional[str]) -> bool:
    """Return True only when `session` appears in the local stop-off-threads file.

    Missing or unreadable files keep all Stop checks on.
    """
    target = (session or "").strip()
    if not target:
        return False
    try:
        raw = _stop_off_threads_path().read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    for line in raw.splitlines():
        entry = line.strip()
        if entry and not entry.startswith("#") and entry == target:
            return True
    return False


def _resolve_timeout(arg_timeout: Optional[float], default_ms: int) -> float:
    val = (default_ms / 1000.0) if arg_timeout is None else arg_timeout
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or float(val) <= 0.0:
        raise ValueError("--timeout must be a positive finite number")
    return float(val)


def _read_text_from_stop_stdin() -> Tuple[str, str, Optional[str], bool, Optional[str], Optional[list]]:
    if sys.stdin.isatty():
        return "", "", None, False, None, None
    raw = sys.stdin.read().strip()
    if not raw:
        return "", "", None, False, None, None
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            active = bool(obj.get("stop_hook_active"))
            stdin_session = str(obj.get("session_id") or "") or None
            text = str(obj.get("last_assistant_message") or obj.get("message") or "")
            turn_key = str(obj.get("turn_id") or "")
            if not turn_key and text:
                turn_key = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
            tpath = obj.get("transcript_path") or obj.get("transcriptPath")
            transcript_path = str(tpath) if isinstance(tpath, str) and tpath.strip() else None
            return text, turn_key, stdin_session, active, transcript_path, obj.get("completed_tools")
    except json.JSONDecodeError:
        pass
    return raw, hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12], None, False, None, None


def _load_gold_jsonl(path: Path) -> List[Tuple[str, bool]]:
    samples: List[Tuple[str, bool]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        if not isinstance(obj, dict) or not isinstance(obj.get("text"), str) or not isinstance(obj.get("expected"), bool):
            raise ValueError(f"invalid gold row at line {lineno}")
        samples.append((obj["text"], obj["expected"]))
    return samples


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agent-check",
        description="System One OpenRouter decision-model checks (stop, intent, claim-check, churn, mode, bench, utility-sample, prepare-rollback).",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    utility = sub.add_parser("utility-sample", help="Grade completed Stop retries from the past week.")
    utility.add_argument("--model", help="Approved fast judge (defaults to the Stop route).")
    utility.add_argument("--timeout", type=float, help="Seconds per judge call.")

    p_mode = sub.add_parser("mode", help="Inspect or change per-rule enforcement mode.")
    p_mode.add_argument("target", help="Rule name, 'all', or 'status'.")
    p_mode.add_argument(
        "value",
        nargs="?",
        choices=[*(m.value for m in CheckMode), "default"],
        help="New mode, or 'default' to drop the saved mode so the rule's built-in default applies again.",
    )

    confirm = sub.add_parser("confirm", help="Confirm a matching record from the latest stop feedback.")
    confirm.add_argument("request")
    confirm.add_argument("choice", help="Record number or matching open board key")

    p_stop = sub.add_parser("stop", help="Run Stop-hook checks on an assistant reply.")
    p_stop.add_argument("--message-file", type=Path, help="File holding the assistant reply text.")
    p_stop.add_argument("--transcript-path", default=None, help="Optional session transcript path for turn-evidence inspection.")
    p_stop.add_argument("--rule", action="append", help="Specific stop rule(s) to run.")
    p_stop.add_argument("--model", default=None, help=f"Approved model (default from routing; {', '.join(APPROVED_MODELS)}).")
    p_stop.add_argument("--turn-key", default="", help="Idempotency key for refuse-once scoping.")
    p_stop.add_argument("--timeout", type=float, default=None, help=f"HTTP timeout seconds for one attempt (default {STOP_TIMEOUT_S:g} from routing); one transient failure is retried.")
    p_stop.add_argument("--deadline", type=float, default=DEFAULT_DEADLINE_S, help=f"Wall-clock seconds for the whole run, key lookup included (default {DEFAULT_DEADLINE_S:g}).")

    p_intent = sub.add_parser("intent", help="Run generalized user-intent preservation check.")
    p_intent.add_argument("--messages", type=Path, required=True, help="Owner messages file.")
    p_intent.add_argument("--asks", type=Path, default=None, help="Optional ASKS / intent checklist file.")
    p_intent.add_argument("--diff-stat", type=Path, required=True, help="Delivered git diff --stat file.")
    p_intent.add_argument("--model", default=None, help="Approved OpenRouter decision model (default from routing).")
    p_intent.add_argument("--turn-key", default="intent", help="Refuse-once turn key.")
    p_intent.add_argument("--timeout", type=float, default=None, help=f"HTTP timeout seconds for each call (default {DEFAULT_TIMEOUT_S:g} from routing).")
    p_intent.add_argument("--kind", choices=INTENT_KINDS, default="delivered", help="What the third file holds: a delivered diff stat (default), a PLAN, or a spotter changed hunk.")

    p_claim = sub.add_parser("claim-check", help="Check that cited evidence actually supports a claim.")
    p_claim.add_argument("--grade", action="store_true", help="Grade an agent case with the tests key.")
    p_claim.add_argument("--claim-file", type=Path, required=True, help="File holding the claim text.")
    p_claim.add_argument("--evidence-file", type=Path, required=True, help="File holding the cited evidence.")
    p_claim.add_argument("--model", default=None, help="Approved OpenRouter decision model (default from routing).")
    p_claim.add_argument("--turn-key", default="", help="Refuse-once turn key (default: hash of claim + evidence).")
    p_claim.add_argument("--timeout", type=float, default=None, help=f"HTTP timeout seconds (default {DEFAULT_TIMEOUT_S:g} from routing).")

    pragmatism = sub.add_parser("pragmatism", help="Check intent against a cumulative diff summary on stdin. Prints clear or reassess.")
    pragmatism.add_argument("--timeout", type=float, default=None, help=f"HTTP timeout seconds (default {DEFAULT_TIMEOUT_S:g}).")

    p_churn = sub.add_parser("churn", help="Say whether a review and its rechecks make progress or go round in circles (JSON on stdin); prints JSON.")
    p_churn.add_argument("--model", default=None, help="Approved OpenRouter decision model (default from routing).")
    p_churn.add_argument("--timeout", type=float, default=None, help=f"HTTP timeout seconds (default {DEFAULT_TIMEOUT_S:g} from routing).")

    p_bench = sub.add_parser("bench", help="Evaluate a rule against a >=40y/40n gold set (>=90%% precision and >=90%% recall).")
    p_bench.add_argument("--rule", required=True, help="Rule name to benchmark.")
    p_bench.add_argument("--gold", type=Path, required=True, help="JSONL gold set file.")
    p_bench.add_argument("--model", default=None, help="Approved OpenRouter decision model (default from routing).")
    p_bench.add_argument("--promote", action="store_true", help="Promote rule to 'once' if eligible.")
    p_bench.add_argument("--timeout", type=float, default=None, help=f"HTTP timeout seconds for one attempt (default {STOP_TIMEOUT_S:g} from routing); one transient failure is retried.")
    p_bench.add_argument("--kind", choices=BENCH_KINDS, default="delivered", help="plan: bench intent-preservation with the plan question and the strict > 0.5 line (the gold rows are plan-shaped).")
    p_bench.add_argument("--deadline", type=float, default=DEFAULT_DEADLINE_S, help=f"Wall-clock seconds for each question, retries included (default {DEFAULT_DEADLINE_S:g}).")

    p_rollback = sub.add_parser(
        "prepare-rollback",
        help="Validate the current routing config and atomically write a serial (batch_limit=1) rollback copy beside it.",
    )
    p_rollback.add_argument(
        "--routing-file",
        type=Path,
        default=None,
        help="Routing config file to prepare rollback for (default: AGENT_CHECK_ROUTING_FILE or ~/.config/agent-harness/system1-routing.json).",
    )
    return p


def _sample_utility(log: Path, judge: OpenRouterDecisionAdapter, model: str) -> int:
    action_id = _new_id()
    now = datetime.now(timezone.utc)
    output = log.with_name("agent-check-utility.jsonl")
    failed = False
    try:
        pairs = utility_evidence(log, now)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("a", encoding="utf-8") as stream:
            for rule in STOP_RULES:
                started = _ms_now()
                summary = sample_rule(rule, pairs, judge, model)
                row = dict(action="utility-sample", action_id=action_id, ts=now.isoformat(),
                           window_days=WINDOW_DAYS, model=model, duration_ms=_ms_now() - started, **summary)
                line = json.dumps(row, separators=(",", ":"))
                stream.write(line + "\n")
                print(line)
                failed |= bool(row["errors"])
    except OSError as exc:
        raise RuntimeError(f"utility-sample: {exc}") from exc
    return 2 if failed else 0


def main(
    argv: Optional[List[str]] = None,
    *,
    clock: Callable[[], float] = time.monotonic,
    transport: Optional[Callable] = None,
    key_lookup: Optional[Callable[[bool], str]] = None,
) -> int:
    started = clock()  # first: the stop deadline counts the key lookup that the adapter's constructor does
    parser = build_parser()
    args = parser.parse_args(argv)
    state = FileStateAdapter()
    log = JsonlLogAdapter(by_hand=args.cmd == "stop" and bool(args.message_file or args.model))  # no hook names a file or a model
    session = _session_id()

    try:
        if args.cmd == "confirm":
            board_hash = "" if args.choice.isdecimal() else board_choice_hash(args.choice, LiveTurnEvidenceAdapter(), state)
            session = state.confirm_record(args.request, args.choice, board_hash)
            log.record_action(action_id=_new_id(), utc=_utc_now(), action="confirm", rule=EMPTY_PROMISE_RULE.name,
                              playbook_id=EMPTY_PROMISE_RULE.playbook_id, model="", mode="", outcome="selected",
                              confidence=None, duration_ms=int((clock() - started) * 1000), session=session,
                              invocation_id=args.request,
                              detail=board_hash if board_hash in (BOARD_CACHED, BOARD_UNVERIFIED) else f"record={args.choice}")
            if board_hash == BOARD_CACHED:
                print("The board is slow or unavailable. The local copy shows this item is open.")
            elif board_hash == BOARD_UNVERIFIED:
                print("The board is slow or unavailable. The local copy could not verify this item.")
            print("Choice saved. Finish your reply.")
            return 0

        if args.cmd == "mode":
            if args.target == "status":
                for name, m in state.all_modes().items():
                    print(f"{name}\t{m.value}")
                return 0
            if not args.value:
                print("agent-check: mode requires a value (off|count|once|always|default)", file=sys.stderr)
                return 2
            if args.value == "default":
                reset = run_mode_reset(
                    target=args.target,
                    state=state,
                    log=log,
                    now_utc=_utc_now,
                    new_id=_new_id,
                    session=session,
                )
                print(f"reset {', '.join(reset)} -> default")
                return 0
            updated = run_mode_set(
                target=args.target,
                mode=CheckMode(args.value),
                state=state,
                log=log,
                now_utc=_utc_now,
                new_id=_new_id,
                session=session,
            )
            print(f"updated {', '.join(updated)} -> {args.value}")
            return 0

        if args.cmd == "prepare-rollback":
            t0 = _ms_now()
            try:
                _, rollback_path = prepare_serial_rollback(args.routing_file)
            except OSError as exc:
                log.record_action(
                    action_id=_new_id(),
                    utc=_utc_now(),
                    action="prepare-rollback",
                    rule="",
                    playbook_id="",
                    model="",
                    mode="",
                    outcome="error",
                    confidence=None,
                    duration_ms=_ms_now() - t0,
                    session=session,
                    error=str(exc)[:240],
                )
                print(f"agent-check: {exc}", file=sys.stderr)
                return 2
            log.record_action(
                action_id=_new_id(),
                utc=_utc_now(),
                action="prepare-rollback",
                rule="",
                playbook_id="",
                model="",
                mode="",
                outcome="prepared",
                confidence=None,
                duration_ms=_ms_now() - t0,
                session=session,
            )
            print(str(rollback_path))
            return 0

        stop_input = None
        if args.cmd == "stop":
            completed_tools = None
            if args.message_file:
                text = args.message_file.read_text(encoding="utf-8")
                turn_key = args.turn_key or hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
                stop_hook_active = False
                transcript_path = args.transcript_path
            else:
                text, inferred_key, stdin_session, stop_hook_active, stdin_transcript, completed_tools = _read_text_from_stop_stdin()
                if stdin_session and not session:
                    session = stdin_session
                turn_key = args.turn_key or inferred_key or "empty"
                transcript_path = args.transcript_path or stdin_transcript
            invocation_id = _new_id()
            if _is_stop_disabled_for_session(session):
                log.record_action(
                    action_id=_new_id(),
                    utc=_utc_now(),
                    action="stop",
                    rule="all",
                    playbook_id="",
                    model="",
                    mode="off",
                    outcome="skipped-off",
                    confidence=None,
                    duration_ms=0,
                    session=session,
                    invocation_id=invocation_id,
                    attempts=0,
                    retries=0,
                )
                _maybe_kick_main_turn_sync()
                return 0
            stop_input = (text, turn_key, stop_hook_active, transcript_path, completed_tools, invocation_id)

        ep_only_stop = args.cmd == "stop" and bool(args.rule) and all(r == EMPTY_PROMISE_RULE.name for r in args.rule)
        experiment = (args.cmd in ("bench", "utility-sample") or getattr(args, "grade", False)
                      or getattr(args, "model", None) is not None or bool(getattr(args, "message_file", None)))
        adapter_options: dict = {"experiment": experiment}
        route = None
        if args.cmd != "pragmatism":
            role = role_for_rule(args.rule) if args.cmd == "bench" else args.cmd
            if args.cmd == "utility-sample":
                role = "stop"
            routing_cfg = load_routing_config()
            route = routing_cfg.role(role).require_active()
            if routing_cfg.has_model_limits:
                adapter_options["model_limits"] = routing_cfg.model_limits_map()
            args.model = validate_model(args.model if args.model is not None else route.model)
            args.timeout = _resolve_timeout(args.timeout, route.max_latency_ms)

        if args.cmd == "utility-sample":
            judge = OpenRouterDecisionAdapter(timeout_s=args.timeout, **adapter_options)
            return _sample_utility(log.action_log, judge, args.model)

        if args.cmd == "churn":
            try:
                rounds = parse_churn_input(json.loads(sys.stdin.read()))
            except json.JSONDecodeError:
                raise ValueError("churn: stdin is not JSON") from None  # never echo the input
            result = run_churn(
                rounds=rounds,
                model=args.model,
                session=session,
                classifier=OpenRouterDecisionAdapter(timeout_s=args.timeout, **adapter_options),
                log=log,
                now_utc=_utc_now,
                now_ms=_ms_now,
                new_id=_new_id,
                route=route,
            )
            payload = {
                "verdict": result.verdict,
                "summary": result.summary,
                "model": result.model,
                "score": result.score,
                "cost_usd": round(result.cost_usd, 8),
            }
            if result.error:
                payload["error"] = result.error
            print(json.dumps(payload))
            return 0

        if args.cmd == "pragmatism":
            classifier = OpenRouterDecisionAdapter(timeout_s=_resolve_timeout(args.timeout, int(DEFAULT_TIMEOUT_S * 1000)))
            data = json.load(sys.stdin)
            if not isinstance(data, dict) or not all(isinstance(data.get(k), str) and data[k].strip() for k in ("intent", "summary")):
                raise ValueError("pragmatism requires intent and summary")
            if data["summary"] == "(diff stat unavailable)":
                raise ValueError("missing diff stat")
            principles = (Path(__file__).resolve().parents[2] / "design-principles.md").read_text(encoding="utf-8")
            if not principles.strip():
                raise ValueError("empty design principles")
            result = classifier.classify(
                DEFAULT_MODEL,
                "Based on the evidence for this change, is the team likely overengineering instead of implementing the simplest elegant solution first?",
                f"Owner intent and constraints:\n{data['intent']}\n\nDesign principles:\n{principles}\n\nAccumulated diff summary:\n{data['summary']}",
            )
            outcome = "reassess" if result.positive else "clear"
            log.record_action(
                action_id=_new_id(), utc=_utc_now(), action=args.cmd, rule="", playbook_id="", model=result.model,
                mode="", outcome=outcome, confidence=result.confidence, duration_ms=int((clock() - started) * 1000),
                session=session, input_tokens=result.input_tokens, output_tokens=result.output_tokens, cost_usd=result.cost_usd,
                returned_model=result.returned_model,
            )
            print(outcome)
            return 0

        def retrying_classifier() -> RetryingClassifier:
            return RetryingClassifier(
                OpenRouterDecisionAdapter(timeout_s=args.timeout, transport=transport, key_lookup=key_lookup, **adapter_options),
                timeout_s=args.timeout,
                deadline_s=args.deadline,
                started_at=started if args.cmd == "stop" else None,
                retry_rate_limits=args.cmd == "stop",
                clock=clock,
            )

        if args.cmd == "stop":
            assert stop_input is not None
            text, turn_key, stop_hook_active, transcript_path, completed_tools, invocation_id = stop_input

            requested_rules = list(args.rule) if args.rule else None
            deadline_at = started + float(args.deadline)

            if requested_rules:
                for name in requested_rules:
                    if name not in STOP_RULES and name != EMPTY_PROMISE_RULE.name:
                        raise ValueError(f"unknown stop rule: {name!r}")
                system1_rules = [r for r in requested_rules if r in STOP_RULES]
                run_ep = EMPTY_PROMISE_RULE.name in requested_rules
            else:
                system1_rules = list(STOP_RULES.keys())
                run_ep = True

            if stop_hook_active:
                if system1_rules:
                    log.record_action(
                        action_id=_new_id(),
                        utc=_utc_now(),
                        action="stop",
                        rule="all",
                        playbook_id="",
                        model=args.model or "",
                        mode="",
                        outcome="pass-retry",
                        confidence=None,
                        duration_ms=0,
                        session=session,
                        invocation_id=invocation_id,
                    )
                if run_ep and (state.get_pending_promise(session or "default") is not None or ep_only_stop):
                    ep_outcome = run_empty_promise_check(
                        message_text=text,
                        session=session,
                        transcript_path=transcript_path,
                        stop_hook_active=True,
                        classifier=retrying_classifier, model=args.model, route=route,
                        evidence=LiveTurnEvidenceAdapter(session=session, turn_id=turn_key, completed_tools=completed_tools, deadline_at=deadline_at, clock=clock),
                        state=state,
                        log=log,
                        now_utc=_utc_now,
                        now_ms=_ms_now,
                        now_epoch=time.time,
                        new_id=_new_id,
                        invocation_id=invocation_id,
                    )
                    if ep_outcome.exit_code != 0:
                        print(ep_outcome.message, file=sys.stderr)
                        return ep_outcome.exit_code
                _maybe_kick_main_turn_sync()
                return 0

            if not text.strip():
                _maybe_kick_main_turn_sync()
                return 0

            outcomes = []
            if system1_rules:
                outcomes.extend(
                    run_stop_check(
                        message_text=text,
                        model=args.model,
                        rules=system1_rules,
                        session=session,
                        turn_key=turn_key,
                        classifier=retrying_classifier(),
                        state=state,
                        log=log,
                        now_utc=_utc_now,
                        now_ms=_ms_now,
                        new_id=_new_id,
                        route=route,
                        invocation_id=invocation_id,
                    )
                )
            if run_ep:
                outcomes.append(
                    run_empty_promise_check(
                        message_text=text,
                        session=session,
                        transcript_path=transcript_path,
                        stop_hook_active=False,
                        classifier=retrying_classifier, model=args.model, route=route,
                        evidence=LiveTurnEvidenceAdapter(session=session, turn_id=turn_key, completed_tools=completed_tools, deadline_at=deadline_at, clock=clock),
                        state=state,
                        log=log,
                        now_utc=_utc_now,
                        now_ms=_ms_now,
                        now_epoch=time.time,
                        new_id=_new_id,
                        invocation_id=invocation_id,
                    )
                )
            refused = [o for o in outcomes if o.exit_code != 0]
            for o in refused:
                print(o.message, file=sys.stderr)
            if not refused:
                _maybe_kick_main_turn_sync()
            return 2 if refused else 0

        if args.cmd == "intent":
            asks_text = args.asks.read_text(encoding="utf-8") if args.asks else "(none provided)"
            outcome = run_intent_check(
                owner_messages=args.messages.read_text(encoding="utf-8"),
                asks_text=asks_text,
                diff_stat=args.diff_stat.read_text(encoding="utf-8"),
                model=args.model,
                session=session,
                turn_key=args.turn_key,
                classifier=OpenRouterDecisionAdapter(timeout_s=args.timeout, **adapter_options),
                state=state,
                log=log,
                now_utc=_utc_now,
                now_ms=_ms_now,
                new_id=_new_id,
                kind=args.kind,
                route=route,
            )
            if outcome.exit_code != 0:
                print(outcome.message, file=sys.stderr)
                return outcome.exit_code
            # The cause of a failed check (error-let-through) goes to stderr; the stdout word stays the same, so the TS client reads the same outcome.
            if outcome.message:
                print(f"error: {outcome.message}", file=sys.stderr)
            # The checked 429 diagnostic (fixed-list names and codes, numbers, Retry-After): one stderr line for the workflow client. Stdout is unchanged.
            if outcome.rate_limit:
                print("rate-limit: " + json.dumps(outcome.rate_limit, sort_keys=True, separators=(",", ":")), file=sys.stderr)
            print(f"intent-preservation: {outcome.outcome}")
            return 0

        if args.cmd == "claim-check":
            try:
                claim = args.claim_file.read_text(encoding="utf-8")
                evidence = args.evidence_file.read_text(encoding="utf-8")
            except OSError as exc:
                raise ValueError(f"claim-check: cannot read input file: {exc}") from exc
            turn_key = args.turn_key or hashlib.sha256((claim + "\0" + evidence).encode("utf-8")).hexdigest()[:12]
            outcome = run_claim_check(
                claim=claim,
                evidence=evidence,
                model=args.model,
                session=session,
                turn_key=turn_key,
                classifier=OpenRouterDecisionAdapter(timeout_s=args.timeout, **adapter_options),
                state=state,
                log=log,
                now_utc=_utc_now,
                now_ms=_ms_now,
                new_id=_new_id,
                route=route,
            )
            if outcome.exit_code != 0:
                print(outcome.message, file=sys.stderr)
                return outcome.exit_code
            print(f"claim-check: {outcome.outcome}")
            return 0

        if args.cmd == "bench":
            samples = _load_gold_jsonl(args.gold)
            res = run_bench(
                rule=args.rule,
                model=args.model,
                samples=samples,
                promote=args.promote,
                classifier=retrying_classifier(),
                state=state,
                log=log,
                now_utc=_utc_now,
                now_ms=_ms_now,
                new_id=_new_id,
                session=session,
                kind=args.kind,
                route=route,
            )
            status = "ELIGIBLE" if res.eligible else "NOT_ELIGIBLE"
            print(
                f"{status} rule={res.rule} model={res.model} "
                f"pos={res.positives} neg={res.negatives} "
                f"tp={res.true_positives} fp={res.false_positives} fn={res.false_negatives} "
                f"precision={res.precision:.3f} recall={res.recall:.3f} ({res.reason})"
            )
            return 0 if res.eligible else 2
    except RuntimeError as exc:
        print(f"agent-check: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        log.record_action(
            action_id=_new_id(),
            utc=_utc_now(),
            action=args.cmd,
            rule="",
            playbook_id="",
            model=getattr(args, "model", None) or "",
            mode="",
            outcome="invalid-arg",
            confidence=None,
            duration_ms=0,
            session=session,
            error=str(exc)[:240],
        )
        print(f"agent-check: {exc}", file=sys.stderr)
        return 2
    return 0
