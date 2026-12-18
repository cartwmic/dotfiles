"""Churn judge use case: is a plan, gap or review loop making progress? Hash and no-op checks decide first with no model; three yes/no questions decide the rest."""
from __future__ import annotations

import hashlib
from typing import Callable, List, Optional, Tuple

from agent_check.domain.models import (
    CHURN_JUDGE,
    CHURN_MAX_DIFF_CHARS,
    CHURN_MAX_FINDING_CHARS,
    CHURN_MAX_FINDINGS,
    CHURN_MAX_ROUNDS,
    ChurnInput,
    ChurnResult,
    ChurnRound,
    CheckMode,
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


def _norm(text: str) -> str:
    return " ".join(text.split())


def _findings(r: ChurnRound) -> List[str]:
    return sorted(n for n in (_norm(f) for f in r.findings) if n)


def _hash(findings: List[str]) -> str:
    return hashlib.sha256("\n".join(findings).encode("utf-8")).hexdigest()


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + " [cut]"


def _model_text(data: ChurnInput) -> str:
    """The capped, scrubbed text the questions are asked about: the last rounds, the current one marked."""
    rounds = data.rounds[-CHURN_MAX_ROUNDS:]
    parts = [f"KIND: {data.kind}"]
    for i, r in enumerate(rounds):
        current = i == len(rounds) - 1
        parts.append(f"\n{'CURRENT ROUND' if current else 'EARLIER ROUND'} {r.round}")
        parts.append("FINDINGS:")
        found = _findings(r)
        parts += [f"- {_cut(f, CHURN_MAX_FINDING_CHARS)}" for f in found[:CHURN_MAX_FINDINGS]] or ["(none)"]
        if len(found) > CHURN_MAX_FINDINGS:
            parts.append(f"(and {len(found) - CHURN_MAX_FINDINGS} more)")
        parts.append(f"DIFF STAT:\n{r.diff_stat}")  # kept whole
        parts.append(f"DIFF:\n{_cut(r.diff.strip(), CHURN_MAX_DIFF_CHARS)}")
    return scrub_secrets("\n".join(parts))


def _step0(data: ChurnInput) -> Optional[ChurnResult]:
    """No model: the same findings as an earlier round, or no change at all while findings remain, is churn."""
    *earlier, current = data.rounds
    found = _findings(current)
    if not found:  # nothing left to repeat: not churn
        return None
    h = _hash(found)
    for r in earlier:
        if _hash(_findings(r)) == h:
            return ChurnResult("churn", f"round {current.round} has the same findings as round {r.round}", "hash")
    if not _norm(current.diff):
        return ChurnResult("churn", f"round {current.round} changed nothing and findings remain", "no-op")
    return None


def _decide(repeat: bool, oscillate: bool, fewer: bool) -> Tuple[str, str]:
    if oscillate:
        return "churn", "this round undoes a change from an earlier round"
    if repeat:
        if fewer:
            return "progress", "the findings repeat but fewer remain"
        return "churn", "the findings repeat and nothing is resolved"
    if fewer:
        return "progress", "fewer problems remain"
    return "uncertain", "no sign of repeats, undoing or fewer problems"


def run_churn(
    *,
    data: Optional[ChurnInput],  # None only when mode is off
    model: str,
    mode: CheckMode,
    session: Optional[str],
    get_classifier: Callable[[], ClassifierPort],
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    new_id: Callable[[], str],
    route: Optional[RoleRoute] = None,
) -> ChurnResult:
    """Never raises for a model failure: that is verdict "uncertain", source "error". Only a bad model/route raises (ValueError).
    `get_classifier` is called only when the model is needed, so the hash and no-op checks and `off` work with no key."""
    t0 = now_ms()
    utc = now_utc()
    invocation_id = new_id()
    usage = BatchUsage()

    def record(outcome: str, error: Optional[str] = None, *, with_usage: bool = False) -> None:
        extra = usage.log_kwargs() if with_usage else {"attempts": 0, "retries": 0}
        log.record_action(
            action_id=new_id(),
            utc=utc,
            action="churn",
            rule=CHURN_JUDGE,
            playbook_id="",
            model=model,
            mode=mode.value,
            outcome=outcome,
            confidence=None,
            duration_ms=now_ms() - t0,
            session=session,
            error=error,
            invocation_id=invocation_id,
            **extra,
        )

    if mode == CheckMode.OFF:
        record("skipped-off")
        return ChurnResult("uncertain", "skipped-off", "off")
    validate_model(model)
    active_route = (route or default_routing_config().role("churn")).require_active()
    decided = _step0(data)
    if decided:
        record(decided.verdict)
        return decided

    text = _model_text(data)
    limit = active_route.batch_limit
    try:
        classifier = get_classifier()
        if limit >= 3:
            ans = ask_bools(classifier, model, active_route, ("repeat", "oscillate", "fewer"), text, usage)
            repeat, oscillate, fewer = ans["repeat"], ans["oscillate"], ans["fewer"]
        elif limit == 2:
            ans1 = ask_bools(classifier, model, active_route, ("repeat", "oscillate"), text, usage)
            repeat, oscillate = ans1["repeat"], ans1["oscillate"]
            fewer = False if oscillate else ask_bools(classifier, model, active_route, ("fewer",), text, usage)["fewer"]
        else:
            repeat = ask_bools(classifier, model, active_route, ("repeat",), text, usage)["repeat"]
            oscillate = ask_bools(classifier, model, active_route, ("oscillate",), text, usage)["oscillate"]
            fewer = False if oscillate else ask_bools(classifier, model, active_route, ("fewer",), text, usage)["fewer"]
    except Exception as exc:
        err = scrub_secrets(str(exc))[:240]
        record("error", err, with_usage=True)
        return ChurnResult("uncertain", f"classifier-error: {err}", "error")

    verdict, why = _decide(repeat, oscillate, fewer)
    record(verdict, with_usage=True)
    return ChurnResult(verdict, why, "model")
