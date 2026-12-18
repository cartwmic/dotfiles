"""Watchdog triage use case: a few yes/no decision-model questions turn the watchdog's candidates into a severity and a recommended action."""
from __future__ import annotations

from typing import Callable, Optional

from agent_check.domain.models import (
    TriageResult,
    WatchdogCandidates,
    summarize_candidates,
    validate_model,
)
from agent_check.domain.routing import RoleRoute, default_routing_config, score_is_positive
from agent_check.usecases.engine import (
    BatchUsage,
    ClassifierPort,
    LogPort,
    ask_question,
    scrub_secrets,
)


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
    route: Optional[RoleRoute] = None,
) -> TriageResult:
    """Fails closed: any classifier error is logged and re-raised as RuntimeError, so no verdict leaves this function."""
    validate_model(model)
    active_route = (route or default_routing_config().role("triage")).require_active()
    text = _signals_text(candidates)
    t0 = now_ms()
    utc = now_utc()
    usage = BatchUsage()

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
            **usage.log_kwargs(),
        )

    try:
        if ask_question(classifier, model, active_route, "critical", text, usage):
            severity = "critical"
        elif ask_question(classifier, model, active_route, "real", text, usage):
            severity = "warn"
        else:
            severity = "info"
        if severity == "info":
            action = "ack"
        elif ask_question(classifier, model, active_route, "model", text, usage):
            action = "upgrade-model"
        elif severity == "critical" and ask_question(classifier, model, active_route, "checks", text, usage):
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
