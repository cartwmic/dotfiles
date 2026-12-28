from __future__ import annotations

from typing import Callable, List, Optional, Protocol, Sequence

from agent_check.domain.promise_check import (
    EMPTY_PROMISE_RULE,
    LookupResult,
    MAX_PROMPT_REPLY_CHARS,
    NamedReference,
    OpenReference,
    PendingPromise,
    TurnCreation,
    creation_keys,
    diff_new_creations,
    empty_promise_refusal,
    extract_named_references,
    record_keys,
)
from agent_check.domain.models import CheckMode
from agent_check.domain.routing import RoleRoute, score_is_positive
from agent_check.usecases.engine import ClassifierPort, CheckOutcome, LogPort, StatePort, scrub_secrets


class TurnEvidencePort(Protocol):
    can_verify_turn: bool
    observed_receipts: Sequence[TurnCreation]

    def read_turn_creations(self, transcript_path: Optional[str]) -> Sequence[TurnCreation]:
        ...

    def lookup_open_references(self, refs: Sequence[NamedReference]) -> LookupResult:
        ...


class PendingPromiseStatePort(StatePort, Protocol):
    def cached_board_open(self, key: str) -> Optional[bool]:
        ...

    def get_pending_promise(self, session: str) -> Optional[PendingPromise]:
        ...

    def set_pending_promise(self, pending: PendingPromise) -> None:
        ...

    def clear_pending_promise(self, session: str) -> None:
        ...


def _format_backings(
    creations: Sequence[TurnCreation],
    open_refs: Sequence[OpenReference],
) -> List[str]:
    out: List[str] = []
    seen = set()
    for r in open_refs:
        line = scrub_secrets(f"Open {r.kind} {r.ref}: {r.title}")
        if line not in seen:
            seen.add(line)
            out.append(line)
    priority = [c for c in reversed(creations) if c.kind != "code-edit"]
    edits = [c for c in reversed(creations) if c.kind == "code-edit"]
    for c in (*priority, *edits):
        line = scrub_secrets(f"New {c.kind} in this turn: {c.description}")
        if line not in seen:
            seen.add(line)
            out.append(line)
    return out


BOARD_UNVERIFIED = "not verified, board away"
BOARD_CACHED = "cached-open"


def board_choice_hash(key: str, evidence: TurnEvidencePort, state: PendingPromiseStatePort) -> str:
    ref = NamedReference("plane", key)
    if extract_named_references(key) != (ref,):
        raise ValueError("Choose a record number or an open board key.")
    result = evidence.lookup_open_references([ref])
    if result.had_error:
        cached = state.cached_board_open(key)
        if cached is False:
            raise ValueError("The board is slow or unavailable. The local copy shows this item is closed.")
        return BOARD_CACHED if cached else BOARD_UNVERIFIED
    if not result.open_refs:
        raise ValueError("This board item is missing or closed. Choose an open item.")
    return record_keys(_format_backings([], result.open_refs))[0]


def _refusal_message(request: str, model: str) -> str:
    spec = EMPTY_PROMISE_RULE
    return f"agent-check [{spec.name} / playbook:{spec.playbook_id}]: {empty_promise_refusal(request)} (model={model})"


def run_empty_promise_check(
    *,
    message_text: str,
    session: Optional[str],
    transcript_path: Optional[str],
    stop_hook_active: bool,
    classifier: Callable[[], ClassifierPort],
    model: str,
    route: RoleRoute,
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
            model=model,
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

    pending = state.get_pending_promise(session_key) if stop_hook_active else None
    if stop_hook_active and not pending:
        record("pass-retry")
        return CheckOutcome(0, spec.name, spec.playbook_id, "pass-retry", "")
    if not pending:
        state.clear_pending_promise(session_key)
        try:
            flag = classifier().classify(model, spec.question, scrubbed_reply)
        except Exception as exc:
            err = scrub_secrets(str(exc))[:240]
            record("error-let-through", error=err)
            return CheckOutcome(0, spec.name, spec.playbook_id, "error-let-through", err)
        tag.update(input_tokens=flag.input_tokens, output_tokens=flag.output_tokens,
                   cost_usd=flag.cost_usd, returned_model=flag.returned_model)
        if not score_is_positive(flag.confidence, route):
            record("pass", confidence=flag.confidence)
            return CheckOutcome(0, spec.name, spec.playbook_id, "pass", "")

    creations = evidence.read_turn_creations(transcript_path)
    if not evidence.can_verify_turn:
        mode = CheckMode.COUNT
    context = scrubbed_reply + ("\n" + pending.reply if pending else "")
    selected = pending.selected if pending else ""
    named = extract_named_references(context)
    if pending and pending.selected_key:
        choice = NamedReference("plane", pending.selected_key)
        named = (choice, *(ref for ref in named if ref != choice))
    lookup = evidence.lookup_open_references(named)
    records = _format_backings(creations, lookup.open_refs)
    sizes = (len(creations), len(named), len(lookup.open_refs), 0)
    if pending:
        fresh = diff_new_creations(pending.pre_refusal_keys, creations)
        confirmed = selected in record_keys(records)
        if scrubbed_reply.strip() and (fresh or confirmed):
            state.clear_pending_promise(session_key)
            record("followed-through", detail=backing_detail("new-work" if fresh else "writer-confirmed", *sizes))
            return CheckOutcome(0, spec.name, spec.playbook_id, "followed-through", "")
        if not scrubbed_reply.strip():
            state.clear_pending_promise(session_key)
            record("error-let-through", error="empty retry reply")
            return CheckOutcome(0, spec.name, spec.playbook_id, "error-let-through", "empty retry reply")
        key = pending.selected_key
        fallback = ""
        if key and key in lookup.unavailable_keys:
            cached = state.cached_board_open(key)
            if cached is not False:
                fallback = BOARD_CACHED if cached else BOARD_UNVERIFIED
        elif key and selected in (BOARD_UNVERIFIED, BOARD_CACHED) and any(
            ref.kind == "plane" and ref.ref == key for ref in lookup.open_refs
        ):
            # The board recovered, but there was no live version to compare at selection.
            fallback = selected
        if fallback:
            state.clear_pending_promise(session_key)
            record("let-through", detail=backing_detail(fallback, *sizes))
            return CheckOutcome(0, spec.name, spec.playbook_id, "let-through", "")

    reason = "writer-review" if records else "refs-not-open" if named else "no-backing"
    detail = backing_detail(reason, *sizes)
    if mode == CheckMode.COUNT or (pending and pending.retries):
        state.clear_pending_promise(session_key)
        outcome = "counted" if mode == CheckMode.COUNT else "dodged-retry-exhausted"
        record(outcome, detail=detail, confidence=None if pending else flag.confidence)
        return CheckOutcome(0, spec.name, spec.playbook_id, outcome, "")

    # Non-shell actions are observed directly. A shell receipt may verify only on a later retry.
    observed = [c for c in creations if not c.source_id]
    observed.extend(evidence.observed_receipts)
    state.set_pending_promise(PendingPromise(
        session=session_key, reply=context[:MAX_PROMPT_REPLY_CHARS],
        pre_refusal_keys=creation_keys(observed), request_id=action_id, choices=record_keys(records),
        board_keys={record_keys(_format_backings([], [r]))[0]: r.ref for r in lookup.open_refs if r.kind == "plane"},
        retries=int(bool(pending)), created_epoch=now_epoch(),
    ))
    outcome = "dodged-retry" if pending else "refused"
    message = _refusal_message(action_id, model)
    record(outcome, confidence=None if pending else flag.confidence, detail=detail,
           error=scrub_secrets(lookup.error_detail) if lookup.had_error else None)
    log.record_refusal(utc=utc, rule=f"{spec.name}:{spec.playbook_id}", reason=message,
                       exit_code=2, session=session)
    if lookup.had_error:
        message += "\nLookup not confirmed. Check the source before relying on it."
    if not records:
        message += "\nNo work confirmed."
    for number, record in enumerate(records, 1):
        summary = " ".join(record.partition("\n")[0].split())
        if len(summary) > 240:
            summary = summary[:239] + "…"
        message += f"\n{summary}\nConfirmation command: agent-check confirm {action_id} {number}"
    return CheckOutcome(2, spec.name, spec.playbook_id, outcome, message)
