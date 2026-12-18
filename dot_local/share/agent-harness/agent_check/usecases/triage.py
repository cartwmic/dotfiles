"""Watchdog triage use case: a few yes/no decision-model questions turn the watchdog's candidates into a severity and a recommended action."""
from __future__ import annotations

from typing import Callable, Optional, Tuple

from agent_check.domain.models import (
    TriageResult,
    WatchdogCandidates,
    summarize_candidates,
    validate_model,
)
from agent_check.domain.routing import RoleRoute, default_routing_config
from agent_check.usecases.engine import (
    BatchUsage,
    ClassifierPort,
    LogPort,
    ask_bools,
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


def _decide_triage(critical: bool, real: bool, model_cause: bool, checks: bool) -> Tuple[str, str]:
    severity = "critical" if critical else ("warn" if real else "info")
    if severity == "info":
        action = "ack"
    elif model_cause:
        action = "upgrade-model"
    elif severity == "critical" and checks:
        action = "disable-all"
    else:
        action = "investigate"
    return severity, action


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
    invocation_id = new_id()
    limit = active_route.batch_limit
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
            invocation_id=invocation_id,
            **usage.log_kwargs(),
        )

    try:
        if limit >= 4:
            ans = ask_bools(classifier, model, active_route, ("critical", "real", "model", "checks"), text, usage)
            severity, action = _decide_triage(ans["critical"], ans["real"], ans["model"], ans["checks"])
        elif limit == 3:
            ans1 = ask_bools(classifier, model, active_route, ("critical", "real", "model"), text, usage)
            checks = (
                ask_bools(classifier, model, active_route, ("checks",), text, usage)["checks"]
                if (ans1["critical"] and not ans1["model"])
                else False
            )
            severity, action = _decide_triage(ans1["critical"], ans1["real"], ans1["model"], checks)
        elif limit == 2:
            ans1 = ask_bools(classifier, model, active_route, ("critical", "real"), text, usage)
            if ans1["critical"]:
                ans2 = ask_bools(classifier, model, active_route, ("model", "checks"), text, usage)
                model_cause, checks = ans2["model"], ans2["checks"]
            elif ans1["real"]:
                model_cause = ask_bools(classifier, model, active_route, ("model",), text, usage)["model"]
                checks = False
            else:
                model_cause, checks = False, False
            severity, action = _decide_triage(ans1["critical"], ans1["real"], model_cause, checks)
        else:
            critical = ask_bools(classifier, model, active_route, ("critical",), text, usage)["critical"]
            real = False if critical else ask_bools(classifier, model, active_route, ("real",), text, usage)["real"]
            if not critical and not real:
                model_cause, checks = False, False
            else:
                model_cause = ask_bools(classifier, model, active_route, ("model",), text, usage)["model"]
                checks = (
                    ask_bools(classifier, model, active_route, ("checks",), text, usage)["checks"]
                    if (critical and not model_cause)
                    else False
                )
            severity, action = _decide_triage(critical, real, model_cause, checks)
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
