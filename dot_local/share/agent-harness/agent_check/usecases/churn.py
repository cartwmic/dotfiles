"""Churn use case: is a review and its rechecks making progress, or going round in circles? Code compares the findings and their number; two yes/no questions decide the rest. It only flags."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from agent_check.domain.routing import RoleRoute
from agent_check.usecases.engine import (
    BatchUsage,
    ClassifierPort,
    LogPort,
    ask_bools,
    scrub_secrets,
)

QUESTIONS = ("repeat", "oscillate")
# This many rounds in a row without a new lowest number of findings is going in circles.
MAX_STALLED = 2
# The model sees the last rounds, each cut to a size. The code checks see everything.
MAX_ROUNDS = 6
MAX_FINDINGS = 40
MAX_FINDING_CHARS = 400
MAX_DIFF_CHARS = 6000


@dataclass(frozen=True)
class ChurnRound:
    findings: Tuple[str, ...]
    diff: str  # the change since the round before
    diff_stat: str


@dataclass(frozen=True)
class ChurnResult:
    verdict: str  # "progress" | "churn" | "uncertain"
    summary: str


def parse_churn_input(obj: object) -> Tuple[ChurnRound, ...]:
    """`{"rounds": [{"findings": [...], "diff": "...", "diffStat": "..."}, ...]}`, oldest first. The last round is the current one."""
    raw = obj.get("rounds") if isinstance(obj, dict) else None
    if not isinstance(raw, list) or len(raw) < 2:
        raise ValueError("churn: need a list of at least 2 rounds")
    rounds: List[ChurnRound] = []
    for i, r in enumerate(raw):
        findings = r.get("findings") if isinstance(r, dict) else None
        if not isinstance(findings, list) or not all(isinstance(x, str) for x in [*findings, r.get("diff"), r.get("diffStat")]):
            raise ValueError(f"churn: rounds[{i}] needs a findings list and the strings diff and diffStat")
        rounds.append(ChurnRound(tuple(sorted(" ".join(f.split()) for f in findings if f.strip())), r["diff"].strip(), r["diffStat"]))
    return tuple(rounds)


def _by_code(rounds: Tuple[ChurnRound, ...]) -> Optional[ChurnResult]:
    *earlier, current = rounds
    if not current.findings:
        return ChurnResult("progress", "nothing new was found")
    if any(r.findings == current.findings for r in earlier):
        return ChurnResult("churn", "the findings are the same as in an earlier round")
    counts = [len(r.findings) for r in rounds]
    stalled = len(counts) - 1 - counts.index(min(counts))
    if not stalled:
        return ChurnResult("progress", "fewer findings than in any round before")
    if stalled >= MAX_STALLED:
        return ChurnResult("churn", f"{stalled} rounds in a row without fewer findings ({', '.join(map(str, counts))})")
    return None


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + " [cut]"


def _model_text(rounds: Tuple[ChurnRound, ...]) -> str:
    parts: List[str] = []
    for i, r in enumerate(rounds[-MAX_ROUNDS:], start=max(1, len(rounds) - MAX_ROUNDS + 1)):
        parts.append(f"{'CURRENT' if i == len(rounds) else 'EARLIER'} ROUND {i}\nFINDINGS:")
        parts += [f"- {_cut(f, MAX_FINDING_CHARS)}" for f in r.findings[:MAX_FINDINGS]] or ["(none)"]
        if len(r.findings) > MAX_FINDINGS:
            parts.append(f"(and {len(r.findings) - MAX_FINDINGS} more)")
        parts.append(f"DIFF STAT:\n{r.diff_stat}\nDIFF:\n{_cut(r.diff, MAX_DIFF_CHARS)}\n")
    return scrub_secrets("\n".join(parts))


def _decide(repeat: bool, oscillate: bool) -> ChurnResult:
    if oscillate:
        return ChurnResult("churn", "this round undoes a change from an earlier round")
    if repeat:
        return ChurnResult("churn", "the findings repeat")
    return ChurnResult("uncertain", "not fewer findings, and no sign of repeats or undoing")


def run_churn(
    *,
    rounds: Tuple[ChurnRound, ...],
    model: str,
    session: Optional[str],
    get_classifier: Callable[[], ClassifierPort],
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    new_id: Callable[[], str],
    route: RoleRoute,
) -> ChurnResult:
    """A model failure is "uncertain", never raised. `get_classifier` is called only when code cannot decide, so that needs no key."""
    t0, utc = now_ms(), now_utc()
    usage = BatchUsage()
    result, error = _by_code(rounds), None
    if result is None:
        try:
            classifier, text, limit = get_classifier(), _model_text(rounds), route.batch_limit
            answers = {}
            for i in range(0, len(QUESTIONS), limit):
                answers.update(ask_bools(classifier, model, route, QUESTIONS[i : i + limit], text, usage))
            result = _decide(**answers)
        except Exception as exc:
            error = scrub_secrets(str(exc))[:240]
            result = ChurnResult("uncertain", f"the check could not run: {error}")
    log.record_action(
        action_id=new_id(),
        utc=utc,
        action="churn",
        rule="churn-judge",
        playbook_id="",
        model=model,
        mode="",
        outcome="error" if error else result.verdict,
        confidence=None,
        duration_ms=now_ms() - t0,
        session=session,
        error=error,
        invocation_id=new_id(),
        **usage.log_kwargs(),
    )
    return result
