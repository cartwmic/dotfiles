from __future__ import annotations

from typing import Callable, List, Optional, Protocol, Sequence

from agent_check.domain.promise_check import (
    EMPTY_PROMISE_RULE,
    JudgeVerdict,
    LookupResult,
    MAX_PROMPT_REPLY_CHARS,
    NamedReference,
    OpenReference,
    PendingPromise,
    TurnCreation,
    chunk_backings,
    creation_keys,
    diff_new_creations,
    empty_promise_refusal,
    extract_named_references,
    mentions_card,
)
from agent_check.domain.models import CheckMode
from agent_check.usecases.engine import CheckOutcome, LogPort, StatePort, scrub_secrets


class PromiseJudgePort(Protocol):
    model: str

    def is_standing_promise(self, reply_text: str) -> JudgeVerdict:
        ...

    def backing_matches(
        self,
        reply_text: str,
        backings: Sequence[str],
        follow_up_reply: str = "",
        promise: str = "",
    ) -> JudgeVerdict:
        ...


class TurnEvidencePort(Protocol):
    def read_turn_creations(self, transcript_path: Optional[str]) -> Sequence[TurnCreation]:
        ...

    def lookup_open_references(self, refs: Sequence[NamedReference]) -> LookupResult:
        ...

    def list_waiting_cards(self) -> Sequence[OpenReference]:
        ...


class PendingPromiseStatePort(StatePort, Protocol):
    def get_pending_promise(self, session: str) -> Optional[PendingPromise]:
        ...

    def set_pending_promise(self, pending: PendingPromise) -> None:
        ...

    def clear_pending_promise(self, session: str) -> None:
        ...


def _format_backings(
    creations: Sequence[TurnCreation],
    open_refs: Sequence[OpenReference],
    waiting_cards: Sequence[OpenReference] = (),
) -> List[str]:
    out: List[str] = []
    seen = set()
    priority = [c for c in reversed(creations) if c.kind != "code-edit"]
    edits = [c for c in reversed(creations) if c.kind == "code-edit"]
    for c in (*priority, *edits):
        line = scrub_secrets(f"New {c.kind} in this turn: {c.description}")
        if line not in seen:
            seen.add(line)
            out.append(line)
    for r in (*open_refs, *waiting_cards):
        line = scrub_secrets(f"Open {r.kind} {r.ref}: {r.title}")
        if line not in seen:
            seen.add(line)
            out.append(line)
    return out


def _refusal_message(kind: str, model: str) -> str:
    spec = EMPTY_PROMISE_RULE
    return f"agent-check [{spec.name} / playbook:{spec.playbook_id}]: {empty_promise_refusal(kind)} (model={model})"


def run_empty_promise_check(
    *,
    message_text: str,
    session: Optional[str],
    transcript_path: Optional[str],
    stop_hook_active: bool,
    judge: PromiseJudgePort,
    evidence: TurnEvidencePort,
    state: PendingPromiseStatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    now_epoch: Callable[[], float],
    new_id: Callable[[], str],
    invocation_id: Optional[str] = None,
) -> CheckOutcome:
    spec = EMPTY_PROMISE_RULE
    mode = state.get_mode(spec.name, spec.default_mode)
    action_id = new_id()
    utc = now_utc()
    t0 = now_ms()
    session_key = session or "default"
    tag = {} if invocation_id is None else {"invocation_id": invocation_id}

    def record(
        outcome: str,
        *,
        confidence: Optional[float] = None,
        error: Optional[str] = None,
        model: Optional[str] = None,
        detail: Optional[str] = None,
    ) -> None:
        extra = dict(tag)
        if detail is not None:
            extra["detail"] = detail
        log.record_action(
            action_id=action_id,
            utc=utc,
            action="stop",
            rule=spec.name,
            playbook_id=spec.playbook_id,
            model=model or judge.model,
            mode=mode.value,
            outcome=outcome,
            confidence=confidence,
            duration_ms=now_ms() - t0,
            session=session,
            error=error,
            **extra,
        )

    def backing_detail(reason: str, creations_n: int, refs_n: int, open_n: int, cards_n: int) -> str:
        return f"{reason} (creations={creations_n} refs={refs_n} open={open_n} cards={cards_n})"

    if mode == CheckMode.OFF:
        record("skipped-off")
        return CheckOutcome(0, spec.name, spec.playbook_id, "skipped-off", "")

    scrubbed_reply = scrub_secrets(message_text)

    if stop_hook_active:
        pending = state.get_pending_promise(session_key)
        if pending is None:
            record("pass-retry")
            return CheckOutcome(0, spec.name, spec.playbook_id, "pass-retry", "")

        creations_now = list(evidence.read_turn_creations(transcript_path))
        new_creations = diff_new_creations(pending.pre_refusal_keys, creations_now)
        named_refs = extract_named_references(scrubbed_reply)
        lookup = evidence.lookup_open_references(named_refs)
        waiting_cards = list(evidence.list_waiting_cards()) if mentions_card(scrubbed_reply) else []
        backings = _format_backings(new_creations, lookup.open_refs, waiting_cards)

        if not scrubbed_reply.strip() and not backings:
            state.clear_pending_promise(session_key)
            record("error-let-through", error="empty retry reply")
            return CheckOutcome(0, spec.name, spec.playbook_id, "error-let-through", "empty retry reply")

        fail_reason = "no-backing" if not named_refs else "refs-not-open"
        if backings:
            matched_verdict: Optional[JudgeVerdict] = None
            try:
                for batch in chunk_backings(backings):
                    verdict = judge.backing_matches(pending.reply, batch, scrubbed_reply, promise=pending.promise)
                    if verdict.answer:
                        matched_verdict = verdict
                        break
            except Exception as exc:
                err = scrub_secrets(str(exc))[:240]
                state.clear_pending_promise(session_key)
                record("error-let-through", error=err)
                return CheckOutcome(0, spec.name, spec.playbook_id, "error-let-through", err)
            if matched_verdict is not None:
                state.clear_pending_promise(session_key)
                record(
                    "followed-through",
                    confidence=0.0,
                    model=matched_verdict.model,
                    detail=backing_detail("backing-matched", len(new_creations), len(named_refs), len(lookup.open_refs), len(waiting_cards)),
                )
                return CheckOutcome(0, spec.name, spec.playbook_id, "followed-through", "")
            fail_reason = "backing-mismatch"

        if lookup.had_error:
            err = scrub_secrets(lookup.error_detail or "open reference lookup failed")[:240]
            state.clear_pending_promise(session_key)
            record("error-let-through", error=err)
            return CheckOutcome(0, spec.name, spec.playbook_id, "error-let-through", err)

        detail_str = backing_detail(fail_reason, len(new_creations), len(named_refs), len(lookup.open_refs), len(waiting_cards))
        if pending.retries == 0 and mode in (CheckMode.ONCE, CheckMode.ALWAYS):
            state.set_pending_promise(
                PendingPromise(
                    session=session_key,
                    reply=pending.reply,
                    pre_refusal_keys=creation_keys(creations_now),
                    retries=1,
                    created_epoch=now_epoch(),
                    promise=pending.promise,
                )
            )
            msg = _refusal_message("dodged-retry", judge.model)
            record("dodged-retry", confidence=1.0, detail=detail_str)
            log.record_refusal(
                utc=utc,
                rule=f"{spec.name}:{spec.playbook_id}",
                reason=msg,
                exit_code=2,
                session=session,
            )
            return CheckOutcome(2, spec.name, spec.playbook_id, "dodged-retry", msg)

        state.clear_pending_promise(session_key)
        outcome_name = "counted" if mode == CheckMode.COUNT else "dodged-retry-exhausted"
        record(outcome_name, confidence=1.0, detail=detail_str)
        return CheckOutcome(0, spec.name, spec.playbook_id, outcome_name, "")

    state.clear_pending_promise(session_key)

    try:
        promise_verdict = judge.is_standing_promise(scrubbed_reply)
    except Exception as exc:
        err = scrub_secrets(str(exc))[:240]
        record("error-let-through", error=err)
        return CheckOutcome(0, spec.name, spec.playbook_id, "error-let-through", err)

    if not promise_verdict.answer:
        record("pass", confidence=0.0, model=promise_verdict.model)
        return CheckOutcome(0, spec.name, spec.playbook_id, "pass", "")

    creations = list(evidence.read_turn_creations(transcript_path))
    named_refs = extract_named_references(scrubbed_reply)
    lookup = evidence.lookup_open_references(named_refs)
    waiting_cards = list(evidence.list_waiting_cards()) if mentions_card(scrubbed_reply) else []
    backings = _format_backings(creations, lookup.open_refs, waiting_cards)

    fail_reason = "no-backing" if not named_refs else "refs-not-open"
    if backings:
        matched_verdict: Optional[JudgeVerdict] = None
        try:
            for batch in chunk_backings(backings):
                verdict = judge.backing_matches(scrubbed_reply, batch, promise=promise_verdict.promise)
                if verdict.answer:
                    matched_verdict = verdict
                    break
        except Exception as exc:
            err = scrub_secrets(str(exc))[:240]
            record("error-let-through", error=err)
            return CheckOutcome(0, spec.name, spec.playbook_id, "error-let-through", err)
        if matched_verdict is not None:
            record(
                "pass-backed",
                confidence=0.0,
                model=matched_verdict.model,
                detail=backing_detail("backing-matched", len(creations), len(named_refs), len(lookup.open_refs), len(waiting_cards)),
            )
            return CheckOutcome(0, spec.name, spec.playbook_id, "pass-backed", "")
        fail_reason = "backing-mismatch"

    if lookup.had_error:
        err = scrub_secrets(lookup.error_detail or "open reference lookup failed")[:240]
        record("error-let-through", error=err, model=promise_verdict.model)
        return CheckOutcome(0, spec.name, spec.playbook_id, "error-let-through", err)

    detail_str = backing_detail(fail_reason, len(creations), len(named_refs), len(lookup.open_refs), len(waiting_cards))
    if mode == CheckMode.COUNT:
        record("counted", confidence=1.0, model=promise_verdict.model, detail=detail_str)
        return CheckOutcome(0, spec.name, spec.playbook_id, "counted", "")

    state.set_pending_promise(
        PendingPromise(
            session=session_key,
            reply=scrubbed_reply[:MAX_PROMPT_REPLY_CHARS],
            pre_refusal_keys=creation_keys(creations),
            retries=0,
            created_epoch=now_epoch(),
            promise=promise_verdict.promise,
        )
    )
    msg = _refusal_message("initial", promise_verdict.model)
    record("refused", confidence=1.0, model=promise_verdict.model, detail=detail_str)
    log.record_refusal(
        utc=utc,
        rule=f"{spec.name}:{spec.playbook_id}",
        reason=msg,
        exit_code=2,
        session=session,
    )
    return CheckOutcome(2, spec.name, spec.playbook_id, "refused", msg)
