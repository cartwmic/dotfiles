"""Quiet-thread judge use case: a thread ended its turn and has been quiet a while. Up to three yes/no questions say whether it is done, waiting, waiting on another agent (a handoff) or unclear.
The collector (SQL in the watchdog) decided which threads to ask about; this decides nothing about selection. Zero I/O imports."""
from __future__ import annotations

from typing import Callable, List, Optional, Tuple

from agent_check.domain.models import (
    CheckMode,
    QUIET_CUT_HEAD,
    QUIET_CUT_TAIL,
    QUIET_MAX_ERRORS_IN_A_ROW,
    QUIET_Q_DONE,
    QUIET_Q_HANDOFF,
    QUIET_Q_WAIT,
    QuietError,
    QuietThread,
    QuietVerdict,
    validate_model,
)
from agent_check.usecases.engine import ClassifierPort, LogPort, scrub_secrets

QUIET_RULE = "quiet-judge"
_FROM_WORDS = {"owner": "the human owner (Michael)", "other-agent": "another agent", "agent": "the thread's own agent", "unknown": "an unknown sender"}


def _cut(text: str) -> str:
    """The first 400 and the last 1,100 characters: a wait is usually stated at the end."""
    if len(text) <= QUIET_CUT_HEAD + QUIET_CUT_TAIL:
        return text
    return text[:QUIET_CUT_HEAD] + "\n[...]\n" + text[-QUIET_CUT_TAIL:]


def _model_text(t: QuietThread) -> str:
    """The text the questions are asked about. Every piece is scrubbed of secrets first and cut after, so a secret that straddles the cut cannot leak half of itself."""
    scrub = scrub_secrets
    prs = ", ".join(f"{p.repo}#{p.number} ({'watched' if p.watched else 'not watched'})" for p in t.open_prs) or "none"
    parts = [
        "THREAD FACTS (from the T3 database)",
        f"title: {scrub(t.title)}",
        f"seat: {scrub(t.seat)}",
        f"quiet: {t.quiet_minutes} minutes since the last message",
        f"last run: {scrub(t.last_run)}",
        f"open pull requests: {scrub(prs)}",
        f"pending question to the owner: {'yes' if t.pending_ask else 'no'}",
        f"scheduled task will wake it: {'yes' if t.scheduled_task else 'no'}",
        f"the last message in the thread was written by: {_FROM_WORDS[t.last_message_from]}",
        "",
        "LAST MESSAGE WRITTEN BY THE THREAD'S AGENT:",
        _cut(scrub(t.agent_text)) if t.agent_text else "(none)",
    ]
    if t.inbound_from != "none":
        parts += ["", f"LAST MESSAGE SENT TO THE THREAD (by {_FROM_WORDS[t.inbound_from]}):", _cut(scrub(t.inbound_text)) if t.inbound_text else "(none)"]
    return "\n".join(parts)


def run_quiet(
    *,
    threads: Tuple[QuietThread, ...],
    model: str,
    session: Optional[str],
    get_classifier: Callable[[], ClassifierPort],
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    new_id: Callable[[], str],
) -> Tuple[List[QuietVerdict], List[QuietError]]:
    """Verdicts for the threads whose ladder finished, and `errors` for the threads whose own call failed. A thread never attempted (the batch stopped, or there was no key) is in neither list.
    Never raises for a model or key failure: that is an `error` log row. Only a bad model name raises (ValueError). One log row per attempted thread, however many questions ran; no key is one row per run."""
    validate_model(model)
    verdicts: List[QuietVerdict] = []
    errors: List[QuietError] = []
    if not threads:
        return verdicts, errors

    def record(outcome: str, sess: Optional[str], t0: int, tin: int, tout: int, cost: float, error: Optional[str] = None) -> None:
        log.record_action(
            action_id=new_id(),
            utc=now_utc(),
            action="quiet",
            rule=QUIET_RULE,
            playbook_id="",
            model=model,
            mode=CheckMode.ALWAYS.value,
            outcome=outcome,
            confidence=None,
            duration_ms=now_ms() - t0,
            session=sess,
            error=error,
            input_tokens=tin,
            output_tokens=tout,
            cost_usd=round(cost, 8),
        )

    try:
        classifier = get_classifier()
    except Exception as exc:  # no key: one error row for the run, no thread attempted and none named
        record("error", session, now_ms(), 0, 0, 0.0, scrub_secrets(str(exc))[:240])
        return verdicts, errors

    in_a_row = 0
    for t in threads:
        t0 = now_ms()
        tin = tout = 0
        cost = 0.0
        text = _model_text(t)

        def ask(question: str) -> bool:
            nonlocal tin, tout, cost
            v = classifier.classify(model, question, text)
            tin += v.input_tokens
            tout += v.output_tokens
            cost += v.cost_usd
            return v.positive

        try:
            if ask(QUIET_Q_DONE):
                verdict = "done"
            elif not ask(QUIET_Q_WAIT):
                verdict = "unclear"
            else:
                verdict = "handoff" if ask(QUIET_Q_HANDOFF) else "waiting"
        except Exception as exc:
            record("error", t.thread_id, t0, tin, tout, cost, scrub_secrets(str(exc))[:240])
            errors.append(QuietError(t.thread_id, t.message_id, t.step))
            in_a_row += 1
            if in_a_row >= QUIET_MAX_ERRORS_IN_A_ROW:
                break
            continue
        in_a_row = 0
        record(verdict, t.thread_id, t0, tin, tout, cost)
        verdicts.append(QuietVerdict(t.thread_id, t.message_id, t.step, verdict))
    return verdicts, errors
