"""Watchdog triage use case: a few yes/no decision-model questions turn the watchdog's candidates into a severity and a recommended action."""
from __future__ import annotations

from typing import Callable, Optional

from agent_check.domain.models import (
    TRIAGE_Q_CHECKS,
    TRIAGE_Q_CRITICAL,
    TRIAGE_Q_MODEL,
    TRIAGE_Q_REAL,
    TriageResult,
    WatchdogCandidates,
    summarize_candidates,
    validate_model,
)
from agent_check.usecases.engine import ClassifierPort, LogPort, scrub_secrets


def _signals_text(c: WatchdogCandidates) -> str:
    lines = [
        "WATCHDOG SIGNALS (latest scan, run every 10 minutes; agent-check errors are counted over the last hour):",
        f"agent-check errors: {c.agent_check_errors}",
        f"workflow failures: {c.workflow_failures}",
        f"paused or crashed runs: {c.crashed_runs}",
        f"server trace errors: {c.trace_errors}",
        f"plane-sync sources failing twice in a row: {c.plane_sync_failures}",
        f"stale plane-sync logs: {c.plane_sync_stale}",
        f"T3 links within 5 days of expiry: {c.links_expiring}",
        f"missed scheduled wakes: {c.missed_wakes}",
        f"stalled T3 threads: {c.stalled_threads}",
        f"T3 thread check failures (the check could not read T3's state; not a stalled thread): {c.thread_check_failures}",
        f"orphaned subagents: {c.orphan_subagents}",
        f"Kubernetes steward faults: {c.steward_faults}",
        f"churning workflow targets: {c.churn_alerts}",
    ]
    if c.details:
        lines += ["", "DETAILS:", *(f"- {d}" for d in c.details)]
    return scrub_secrets("\n".join(lines))


def run_watchdog_triage(
    *,
    candidates: WatchdogCandidates,
    model: str,
    session: Optional[str],
    classifier: ClassifierPort,
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    new_id: Callable[[], str],
) -> TriageResult:
    """Fails closed: any classifier error is logged and re-raised as RuntimeError, so no verdict leaves this function."""
    validate_model(model)
    text = _signals_text(candidates)
    t0 = now_ms()
    utc = now_utc()
    tokens_in = tokens_out = 0
    cost = 0.0

    def ask(question: str) -> bool:
        nonlocal tokens_in, tokens_out, cost
        verdict = classifier.classify(model, question, text)
        tokens_in += verdict.input_tokens
        tokens_out += verdict.output_tokens
        cost += verdict.cost_usd
        return verdict.positive

    def record(outcome: str, error: Optional[str] = None) -> None:
        log.record_action(
            action_id=new_id(),
            utc=utc,
            action="triage",
            rule="watchdog-triage",
            playbook_id="",
            model=model,
            mode="",
            outcome=outcome,
            confidence=None,
            duration_ms=now_ms() - t0,
            session=session,
            error=error,
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            cost_usd=round(cost, 8),
        )

    try:
        if ask(TRIAGE_Q_CRITICAL):
            severity = "critical"
        elif ask(TRIAGE_Q_REAL):
            severity = "warn"
        else:
            severity = "info"
        if severity == "info":
            action = "ack"
        elif ask(TRIAGE_Q_MODEL):
            action = "upgrade-model"
        elif severity == "critical" and ask(TRIAGE_Q_CHECKS):
            action = "disable-all"
        else:
            action = "investigate"
    except Exception as exc:
        err = scrub_secrets(str(exc))[:240]
        record("error", err)
        raise RuntimeError(f"triage: {err}") from exc

    record(severity)
    return TriageResult(
        severity=severity,
        summary=f"{summarize_candidates(candidates)} (triage: {severity})",
        recommended_action=action,
    )
