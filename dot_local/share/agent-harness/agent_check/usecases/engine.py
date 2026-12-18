"""Use cases for agent-check: pure orchestration over ports (zero I/O imports)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Dict, List, Optional, Protocol, Sequence, Tuple, Union

from agent_check.domain.models import (
    ALL_RULES,
    BenchResult,
    CheckMode,
    DecisionVerdict,
    INTENT_KINDS,
    INTENT_RULE,
    ManyVerdict,
    QuestionSpec,
    REQ_BATCH,
    RuleSpec,
    STOP_RULES,
    CLAIM_CHECK_RULE,
    CHURN_DEFAULT_MODE,
    TOGGLEABLE_JUDGES,
    UNVOUCHED_ARTIFACT_RULE,
    ArtifactRef,
    encode_delivered,
    evaluate_bench,
    extract_artifact_refs,
    plan_state_text,
    quote_text,
    requirement_question,
    split_requirements,
    validate_model,
)
from agent_check.domain.routing import (
    QuestionRoute,
    RoleRoute,
    default_routing_config,
    role_for_rule,
    score_is_positive,
)

# A T3 workflow thread logs as `workflow:<hash>`. Nobody reads it as a report, so a rule with `skip_on_workflow` has no job there.
WORKFLOW_SESSION_PREFIX = "workflow:"

SECRET_RE = re.compile(
    r"(sk-or-v1-[A-Za-z0-9_-]+|sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|op://[^\s\"']+)"
)


def scrub_secrets(text: str) -> str:
    return SECRET_RE.sub("[REDACTED]", text)


class ClassifierPort(Protocol):
    def classify(
        self,
        model: str,
        question: Union[str, QuestionSpec],
        text: str,
    ) -> DecisionVerdict:
        ...

    def classify_many(
        self,
        model: str,
        questions: Sequence[Union[str, QuestionSpec]],
        text: str,
    ) -> ManyVerdict:
        """One request, one yes/no question per entry of `questions` (1 to 16), keyed by question id."""
        ...


class VerifyResult(str, Enum):
    """What a verifier says about one referenced artifact. `unreadable` is the verifier's own failure (no `vouch`, a timeout, a failed fetch), never a verdict on the artifact."""

    PASSED = "passed"
    DRAFT = "draft"
    UNVOUCHED = "unvouched"
    UNREADABLE = "unreadable"


class VouchVerifierPort(Protocol):
    """Used only by `unvouched-artifact`. `budget_s` is the time this one check may take; the adapter must not run longer."""

    def verify_path(self, path: str, budget_s: float) -> VerifyResult:
        ...

    def verify_artifact(self, artifact_id: str, budget_s: float) -> VerifyResult:
        ...


# One verifier call gets at most this long, and never more than what is left of the run's wall-clock deadline.
VERIFY_BUDGET_S = 5.0
# With this little time left nothing is tried: the check fails open at once (as the classifier's retry wrapper does).
VERIFY_MIN_LEFT_S = 0.05


class StatePort(Protocol):
    def get_mode(self, rule: str, default: CheckMode) -> CheckMode:
        ...

    def set_mode(self, rule: str, mode: CheckMode) -> None:
        ...

    def clear_mode(self, rule: str) -> None:
        """Forget any saved mode for `rule` (and the one saved under its old name), so its code default applies again."""
        ...

    def all_modes(self) -> Dict[str, CheckMode]:
        ...

    def has_seen_refusal(self, key: str) -> bool:
        ...

    def mark_refusal_seen(self, key: str) -> None:
        ...


class LogPort(Protocol):
    def record_action(
        self,
        *,
        action_id: str,
        utc: str,
        action: str,
        rule: str,
        playbook_id: str,
        model: str,
        mode: str,
        outcome: str,
        confidence: Optional[float],
        duration_ms: int,
        session: Optional[str],
        error: Optional[str] = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
        requirement_index: Optional[int] = None,
        requirement_score: Optional[float] = None,
        kind: Optional[str] = None,
        returned_model: Optional[str] = None,
        returned_model_omitted: Optional[bool] = None,
        patch_encoding: Optional[dict] = None,
        retries: Optional[int] = None,
    ) -> None:
        ...

    def record_refusal(
        self,
        *,
        utc: str,
        rule: str,
        reason: str,
        exit_code: int,
        session: Optional[str],
    ) -> None:
        ...


@dataclass(frozen=True)
class CheckOutcome:
    exit_code: int
    rule: str
    playbook_id: str
    outcome: str
    message: str
    # Only for a delivered intent that failed on an HTTP 429: the checked diagnostic (adapters/openrouter.py). Logged on stderr only, never in the row.
    rate_limit: Optional[Dict[str, object]] = None


@dataclass
class BatchUsage:
    """Mutable accumulator for tokens, cost, retries, and returned-model identity across one or more requests."""

    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    retries: int = 0
    returned_model: Optional[str] = None
    returned_model_omitted: bool = False

    def absorb(self, obj: object, classifier: object) -> None:
        self.input_tokens += getattr(obj, "input_tokens", 0)
        self.output_tokens += getattr(obj, "output_tokens", 0)
        self.cost_usd += getattr(obj, "cost_usd", 0.0)
        self.retries += getattr(classifier, "last_retries", 0)
        returned = getattr(obj, "returned_model", None)
        self.returned_model = None
        self.returned_model_omitted = bool(getattr(obj, "returned_model_omitted", False))
        if returned is not None:
            if isinstance(returned, str) and returned and scrub_secrets(returned) == returned:
                self.returned_model = returned
            else:
                self.returned_model_omitted = True

    def log_kwargs(self) -> Dict[str, object]:
        return dict(input_tokens=self.input_tokens, output_tokens=self.output_tokens,
                    cost_usd=round(self.cost_usd, 8), retries=self.retries,
                    returned_model=self.returned_model, returned_model_omitted=self.returned_model_omitted)


def ask_question(
    classifier: ClassifierPort, model: str, route: RoleRoute, qid: str, text: str, usage: BatchUsage
) -> bool:
    """Ask one routed question, retaining evidence even on a rejected answer."""
    try:
        result = classifier.classify(model, route.question_spec(qid, spec_id="q1"), text)
    except Exception as exc:
        usage.absorb(exc, classifier)
        raise
    usage.absorb(result, classifier)
    return score_is_positive(result.confidence, route)


@dataclass(frozen=True)
class _ArtifactVerdict:
    """What the post-classifier step of `unvouched-artifact` decided. kind: vouched (every reference passed or is a draft), error (the verifier failed: fail open), flag (refuse)."""

    kind: str
    label: str = ""  # the outcome of a refusal: refused or no-path-refused
    detail: str = ""


def _check_artifact_refs(
    *,
    text: str,
    cwd: Optional[str],
    verifier: Optional[VouchVerifierPort],
    remaining_s: Optional[Callable[[], float]],
) -> _ArtifactVerdict:
    """The classifier said this reply hands off a sign-off document. Look up the files and shartifacts it names. No reference at all is a refusal of its own: a
    hand-off with nothing to verify cannot be let through. A verifier error fails open and is `error`, never the outage signal of the classifier."""
    refs: List[ArtifactRef] = extract_artifact_refs(text, cwd)
    if not refs:
        return _ArtifactVerdict("flag", "no-path-refused", "")
    if verifier is None:
        return _ArtifactVerdict("error", detail="no vouch verifier is wired")
    unvouched: List[str] = []
    failure = ""
    for ref in refs:
        left = remaining_s() if remaining_s else VERIFY_BUDGET_S
        if left <= VERIFY_MIN_LEFT_S:
            failure = "deadline exhausted before every reference was checked"
            break
        budget = min(VERIFY_BUDGET_S, left)
        try:
            result = verifier.verify_path(ref.value, budget) if ref.kind == "path" else verifier.verify_artifact(ref.value, budget)
        except Exception as exc:  # a verifier bug must not stop a turn from ending
            failure = f"verifier raised {type(exc).__name__}"
            break
        if result == VerifyResult.UNVOUCHED:
            unvouched.append(ref.value)
        elif result == VerifyResult.UNREADABLE:
            failure = f"could not check {ref.value}"
    if unvouched:
        return _ArtifactVerdict("flag", "refused", ", ".join(unvouched[:5]))
    if failure:
        return _ArtifactVerdict("error", detail=failure)
    return _ArtifactVerdict("vouched")


@dataclass(frozen=True)
class NamedRequirement:
    """The requirement that scored highest on a refused plan. `index` is 1-based and `total` counts the requirements asked about."""

    index: int
    total: int
    score: float
    text: str


@dataclass(frozen=True)
class NamingResult:
    """`named` is None when naming failed or there was nothing to ask about; include all reported usage even if an answer was invalid."""

    named: Optional[NamedRequirement]
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


def name_refused_requirement(
    *,
    classifier: ClassifierPort,
    model: str,
    owner: str,
    asks: str,
    text: str,
    req_route: Optional[QuestionRoute] = None,
) -> NamingResult:
    """Ask one yes/no question per requirement of the owner intent and asks (batches of REQ_BATCH) about the plan `text`, and name the highest scorer.
    Any failing batch means no name at all (a partial top pick could mislead); the gate's verdict is not touched by this."""
    reqs = split_requirements(owner, asks)
    if not reqs:
        return NamingResult(None)
    route_q = req_route or default_routing_config().role("intent").question("requirement")
    scores: List[float] = []
    in_tok = out_tok = 0
    cost = 0.0
    try:
        for start in range(0, len(reqs), REQ_BATCH):
            batch = reqs[start : start + REQ_BATCH]
            q_specs = [
                QuestionSpec(
                    id=f"q{i + 1}",
                    instructions=requirement_question(r, route_q.instructions),
                    criteria_true=route_q.criteria.true,
                    criteria_false=route_q.criteria.false,
                )
                for i, r in enumerate(batch)
            ]
            many = classifier.classify_many(model, q_specs, text)
            in_tok += many.input_tokens
            out_tok += many.output_tokens
            cost += many.cost_usd
            if len(many.scores) != len(batch):
                return NamingResult(None, in_tok, out_tok, cost)
            scores.extend(many.scores)
    except Exception as exc:
        # Rejected answers can still carry billed usage. Never let a partial ranking name a requirement.
        usage = BatchUsage(in_tok, out_tok, cost)
        usage.absorb(exc, classifier)
        return NamingResult(None, usage.input_tokens, usage.output_tokens, usage.cost_usd)
    top = max(range(len(scores)), key=lambda i: (scores[i], -i))
    return NamingResult(NamedRequirement(top + 1, len(reqs), scores[top], reqs[top]), in_tok, out_tok, cost)


def _evaluate_rule(
    *,
    spec: RuleSpec,
    text: str,
    model: str,
    session: Optional[str],
    turn_key: str,
    classifier: ClassifierPort,
    state: StatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    new_id: Callable[[], str],
    action_name: str,
    route: RoleRoute,
    question_id: str,
    verifier: Optional[VouchVerifierPort] = None,
    cwd: Optional[str] = None,
    remaining_s: Optional[Callable[[], float]] = None,
    strict_gt: bool = False,
    namer: Optional[Callable[[], NamingResult]] = None,
    kind: Optional[str] = None,
    patch_encoding: Optional[dict] = None,
) -> CheckOutcome:
    """Evaluate one rule with its configured question and threshold."""
    tag: Dict[str, object] = {} if kind is None else {"kind": kind}
    if patch_encoding is not None:
        tag["patch_encoding"] = patch_encoding

    def record(**row) -> None:
        log.record_action(**row, **tag)

    mode = state.get_mode(spec.name, spec.default_mode)
    action_id = new_id()
    t0 = now_ms()
    utc = now_utc()

    if mode == CheckMode.OFF:
        record(
            action_id=action_id,
            utc=utc,
            action=action_name,
            rule=spec.name,
            playbook_id=spec.playbook_id,
            model=model,
            mode=mode.value,
            outcome="skipped-off",
            confidence=None,
            duration_ms=now_ms() - t0,
            session=session,
        )
        return CheckOutcome(0, spec.name, spec.playbook_id, "skipped-off", "")

    if spec.skip_on_workflow and (session or "").startswith(WORKFLOW_SESSION_PREFIX):
        record(
            action_id=action_id,
            utc=utc,
            action=action_name,
            rule=spec.name,
            playbook_id=spec.playbook_id,
            model=model,
            mode=mode.value,
            outcome="skipped-workflow",
            confidence=None,
            duration_ms=now_ms() - t0,
            session=session,
        )
        return CheckOutcome(0, spec.name, spec.playbook_id, "skipped-workflow", "")

    q_spec = route.question_spec(question_id, spec_id="q1")
    try:
        verdict = classifier.classify(model, q_spec, text)
    except Exception as exc:
        err = scrub_secrets(str(exc))[:240]
        local_body = getattr(exc, "local_body", None)
        row_err = local_body if action_name == "intent" and kind is None and isinstance(local_body, str) else err
        rate_limit = getattr(exc, "rate_limit", None) if action_name == "intent" and kind is None else None
        ev = BatchUsage()
        ev.absorb(exc, classifier)
        record(
            action_id=action_id,
            utc=utc,
            action=action_name,
            rule=spec.name,
            playbook_id=spec.playbook_id,
            model=model,
            mode=mode.value,
            outcome="error-let-through",
            confidence=None,
            duration_ms=now_ms() - t0,
            session=session,
            error=row_err,
            **ev.log_kwargs(),
        )
        return CheckOutcome(0, spec.name, spec.playbook_id, "error-let-through", err, rate_limit=rate_limit if isinstance(rate_limit, dict) else None)

    dur = now_ms() - t0
    ev = BatchUsage()
    ev.absorb(verdict, classifier)
    usage_kw = ev.log_kwargs()
    flagged = score_is_positive(verdict.confidence, route, strict_gt=strict_gt)
    if not flagged:
        record(
            action_id=action_id,
            utc=utc,
            action=action_name,
            rule=spec.name,
            playbook_id=spec.playbook_id,
            model=verdict.model,
            mode=mode.value,
            outcome="pass",
            confidence=verdict.confidence,
            duration_ms=dur,
            session=session,
            **usage_kw,
        )
        return CheckOutcome(0, spec.name, spec.playbook_id, "pass", "")

    refusal_label = "refused"
    flagged_detail = ""
    if spec.name == UNVOUCHED_ARTIFACT_RULE.name:
        # A second, deterministic stage: the classifier only says "this is a hand-off"; the files and links it names are looked up through the verifier port.
        art = _check_artifact_refs(text=text, cwd=cwd, verifier=verifier, remaining_s=remaining_s)
        if art.kind == "vouched":
            log.record_action(
                action_id=action_id, utc=utc, action=action_name, rule=spec.name, playbook_id=spec.playbook_id, model=verdict.model, mode=mode.value,
                outcome="pass-vouched", confidence=verdict.confidence, duration_ms=now_ms() - t0, session=session, **usage_kw,
            )
            return CheckOutcome(0, spec.name, spec.playbook_id, "pass-vouched", "")
        if art.kind == "error":
            log.record_action(
                action_id=action_id, utc=utc, action=action_name, rule=spec.name, playbook_id=spec.playbook_id, model=verdict.model, mode=mode.value,
                outcome="verify-error-let-through", confidence=verdict.confidence, duration_ms=now_ms() - t0, session=session, error=scrub_secrets(art.detail)[:240], **usage_kw,
            )
            return CheckOutcome(0, spec.name, spec.playbook_id, "verify-error-let-through", "")
        refusal_label, flagged_detail = art.label, art.detail
        dur = now_ms() - t0  # the verifier's time counts for the counted, let-through and refused rows too

    named: Optional[NamedRequirement] = None

    def name_it() -> None:
        """Plan checks only: name the top requirement, add the naming calls' usage and time to the row. It never changes the verdict."""
        nonlocal named, dur
        if namer is None:
            return
        result = namer()
        named = result.named
        usage_kw["input_tokens"] += result.input_tokens
        usage_kw["output_tokens"] += result.output_tokens
        usage_kw["cost_usd"] += result.cost_usd
        dur = now_ms() - t0

    def named_kw() -> Dict[str, object]:
        return {} if named is None else {"requirement_index": named.index, "requirement_score": named.score}

    if mode == CheckMode.COUNT:
        name_it()
        record(
            action_id=action_id,
            utc=utc,
            action=action_name,
            rule=spec.name,
            playbook_id=spec.playbook_id,
            model=verdict.model,
            mode=mode.value,
            outcome="counted",
            confidence=verdict.confidence,
            duration_ms=dur,
            session=session,
            **usage_kw,
            **named_kw(),
        )
        return CheckOutcome(0, spec.name, spec.playbook_id, "counted", "")

    refusal_key = f"{session or 'default'}:{spec.name}:{turn_key}"
    if mode == CheckMode.ONCE and state.has_seen_refusal(refusal_key):
        record(
            action_id=action_id,
            utc=utc,
            action=action_name,
            rule=spec.name,
            playbook_id=spec.playbook_id,
            model=verdict.model,
            mode=mode.value,
            outcome="let-through",
            confidence=verdict.confidence,
            duration_ms=dur,
            session=session,
            **usage_kw,
        )
        return CheckOutcome(0, spec.name, spec.playbook_id, "let-through", "")

    if mode == CheckMode.ONCE:
        state.mark_refusal_seen(refusal_key)

    name_it()
    where = "" if named is None else f" [requirement {named.index}/{named.total} ({named.score:.2f})]"
    reason = (
        f"agent-check [{spec.name} / playbook:{spec.playbook_id}]: "
        f"flagged (confidence={verdict.confidence:.2f}, model={verdict.model}){where}; "
        f"disable with `agent-check mode {spec.name} off`"
    )
    if spec.name == UNVOUCHED_ARTIFACT_RULE.name:
        what = (
            "this reply hands off a document for sign-off but names no file path or shartifacts link to check: give the path of the vouched file"
            if refusal_label == "no-path-refused"
            else f"this reply hands off a document that is not vouched at sign-off: {flagged_detail}"
        )
        reason = (
            f"agent-check [{spec.name} / playbook:{spec.playbook_id}]: {what}. Run `vouch verify FILE` at level `sign-off` first "
            f"(`vouch add FILE --level sign-off` and its three checks), or say plainly that it is a draft. "
            f"(confidence={verdict.confidence:.2f}, model={verdict.model}); disable with `agent-check mode {spec.name} off`"
        )
    record(
        action_id=action_id,
        utc=utc,
        action=action_name,
        rule=spec.name,
        playbook_id=spec.playbook_id,
        model=verdict.model,
        mode=mode.value,
        outcome=refusal_label,
        confidence=verdict.confidence,
        duration_ms=dur,
        session=session,
        **usage_kw,
        **named_kw(),
    )
    log.record_refusal(
        utc=utc,
        rule=f"{spec.name}:{spec.playbook_id}",
        reason=reason,
        exit_code=2,
        session=session,
    )
    message = reason
    if named is not None:
        # The requirement's text goes only into this message (the CLI's stderr), never into a log row.
        message += f'\nrefused requirement {named.index}/{named.total} ({named.score:.2f}) "{quote_text(named.text)}"'
    return CheckOutcome(2, spec.name, spec.playbook_id, refusal_label, message)


def run_stop_check(
    *,
    message_text: str,
    model: str,
    rules: Optional[Sequence[str]],
    session: Optional[str],
    turn_key: str,
    classifier: ClassifierPort,
    state: StatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    new_id: Callable[[], str],
    verifier: Optional[VouchVerifierPort] = None,
    cwd: Optional[str] = None,
    remaining_s: Optional[Callable[[], float]] = None,
    route: Optional[RoleRoute] = None,
) -> List[CheckOutcome]:
    validate_model(model)
    active_route = (route or default_routing_config().role("stop")).require_active()
    target_names = list(rules) if rules else list(STOP_RULES.keys())
    for name in target_names:
        if name not in STOP_RULES:
            raise ValueError(f"unknown stop rule: {name!r}")

    outcomes: List[CheckOutcome] = []
    for name in target_names:
        if name not in STOP_RULES:
            raise ValueError(f"unknown stop rule: {name!r}")
        outcome = _evaluate_rule(
            spec=STOP_RULES[name],
            text=message_text,
            model=model,
            session=session,
            turn_key=turn_key,
            classifier=classifier,
            state=state,
            log=log,
            now_utc=now_utc,
            now_ms=now_ms,
            new_id=new_id,
            action_name="stop",
            route=active_route,
            question_id=name,
            verifier=verifier,
            cwd=cwd,
            remaining_s=remaining_s,
        )
        outcomes.append(outcome)
        # Only the classifier's own error is the outage signal. `verify-error-let-through` is the verifier's failure: the other Stop rules still run.
        if outcome.outcome == "error-let-through":
            # Short-circuit remaining stop rules during an OpenRouter outage so turn-end stalls at most once.
            break
    return outcomes


def run_intent_check(
    *,
    owner_messages: str,
    asks_text: str,
    diff_stat: str,
    model: str,
    session: Optional[str],
    turn_key: str,
    classifier: ClassifierPort,
    state: StatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    new_id: Callable[[], str],
    kind: str = "delivered",
    route: Optional[RoleRoute] = None,
) -> CheckOutcome:
    """`kind` "delivered" (the default, merge-gate's call) checks a diff stat as it always did. "plan" (the change workflow's call) checks a proposal:
    its own heading and question, a refusal only above t_high, and on a refusal the top requirement is named."""
    validate_model(model)
    active_route = (route or default_routing_config().role("intent")).require_active()
    if kind not in INTENT_KINDS:
        raise ValueError(f"unknown intent kind: {kind!r} (expected one of {', '.join(INTENT_KINDS)})")
    if kind == "plan":
        plan_text = plan_state_text(owner_messages, asks_text, diff_stat)
        return _evaluate_rule(
            spec=INTENT_RULE,
            text=plan_text,
            model=model,
            session=session,
            turn_key=turn_key,
            classifier=classifier,
            state=state,
            log=log,
            now_utc=now_utc,
            now_ms=now_ms,
            new_id=new_id,
            action_name="intent",
            route=active_route,
            question_id="plan",
            strict_gt=True,
            namer=lambda: name_refused_requirement(
                classifier=classifier,
                model=model,
                owner=owner_messages,
                asks=asks_text,
                text=plan_text,
                req_route=active_route.question("requirement"),
            ),
            kind="plan",
        )
    # The gate's oversized golden JSONL hunk, re-expressed as exact edits. Only the delivered text is encoded; the owner and asks text is not.
    diff_stat, patch_encoding = encode_delivered(diff_stat)
    combined = (
        f"OWNER MESSAGES:\n{owner_messages}\n\n"
        f"ASKS / INTENT CHECKLIST:\n{asks_text}\n\n"
        f"DELIVERED DIFF STAT:\n{diff_stat}"
    )
    return _evaluate_rule(
        spec=INTENT_RULE,
        text=combined,
        model=model,
        session=session,
        turn_key=turn_key,
        classifier=classifier,
        state=state,
        log=log,
        now_utc=now_utc,
        now_ms=now_ms,
        new_id=new_id,
        action_name="intent",
        route=active_route,
        question_id="delivered",
        patch_encoding=patch_encoding,
    )


def run_claim_check(
    *,
    claim: str,
    evidence: str,
    model: str,
    session: Optional[str],
    turn_key: str,
    classifier: ClassifierPort,
    state: StatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    new_id: Callable[[], str],
    route: Optional[RoleRoute] = None,
) -> CheckOutcome:
    """Ask whether EVIDENCE actually supports CLAIM. Refuses (exit 2) only when the model says it does not."""
    validate_model(model)
    active_route = (route or default_routing_config().role("claim-check")).require_active()
    if not claim.strip():
        raise ValueError("claim-check: claim is empty")
    combined = f"CLAIM:\n{claim}\n\nEVIDENCE:\n{evidence if evidence.strip() else '(none provided)'}"
    return _evaluate_rule(
        spec=CLAIM_CHECK_RULE,
        text=combined,
        model=model,
        session=session,
        turn_key=turn_key,
        classifier=classifier,
        state=state,
        log=log,
        now_utc=now_utc,
        now_ms=now_ms,
        new_id=new_id,
        action_name="claim-check",
        route=active_route,
        question_id="claim-check",
    )


def run_mode_set(
    *,
    target: str,
    mode: CheckMode,
    state: StatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    new_id: Callable[[], str],
    session: Optional[str],
) -> List[str]:
    names = list(ALL_RULES.keys()) if target == "all" else [target]
    for name in names:
        if name not in ALL_RULES and name not in TOGGLEABLE_JUDGES:
            raise ValueError(f"unknown rule: {name!r}")
    utc = now_utc()
    for name in names:
        state.set_mode(name, mode)
        log.record_action(
            action_id=new_id(),
            utc=utc,
            action="mode",
            rule=name,
            playbook_id=ALL_RULES[name].playbook_id if name in ALL_RULES else "",
            model="",
            mode=mode.value,
            outcome="mode-updated",
            confidence=None,
            duration_ms=0,
            session=session,
        )
    return names


def run_mode_reset(
    *,
    target: str,
    state: StatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    new_id: Callable[[], str],
    session: Optional[str],
) -> List[str]:
    """`mode RULE|all default`: drop the saved mode so each rule's built-in default applies. One `mode-reset` row per rule, with the default as its mode."""
    names = list(ALL_RULES.keys()) if target == "all" else [target]
    for name in names:
        if name not in ALL_RULES and name not in TOGGLEABLE_JUDGES:
            raise ValueError(f"unknown rule: {name!r}")
    utc = now_utc()
    for name in names:
        state.clear_mode(name)
        log.record_action(
            action_id=new_id(),
            utc=utc,
            action="mode",
            rule=name,
            playbook_id=ALL_RULES[name].playbook_id if name in ALL_RULES else "",
            model="",
            mode=ALL_RULES[name].default_mode.value if name in ALL_RULES else CHURN_DEFAULT_MODE.value,
            outcome="mode-reset",
            confidence=None,
            duration_ms=0,
            session=session,
        )
    return names


def run_bench(
    *,
    rule: str,
    model: str,
    samples: Sequence[Tuple[str, bool]],
    promote: bool,
    classifier: ClassifierPort,
    state: StatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    new_id: Callable[[], str],
    session: Optional[str],
    kind: str = "delivered",
    route: Optional[RoleRoute] = None,
) -> BenchResult:
    validate_model(model)
    if rule not in ALL_RULES:
        raise ValueError(f"unknown rule: {rule!r}")
    if kind not in INTENT_KINDS:
        raise ValueError(f"unknown bench kind: {kind!r} (expected one of {', '.join(INTENT_KINDS)})")
    if kind == "plan" and rule != INTENT_RULE.name:
        raise ValueError(f"--kind plan applies only to the {INTENT_RULE.name} rule, not {rule!r}")
    active_route = (route or default_routing_config().role(role_for_rule(rule))).require_active()
    spec = ALL_RULES[rule]
    if rule in STOP_RULES:
        qid = rule
    elif rule == INTENT_RULE.name:
        qid = "plan" if kind == "plan" else "delivered"
    else:
        qid = CLAIM_CHECK_RULE.name
    q_spec = active_route.question_spec(qid, spec_id="q1")
    strict_gt = kind == "plan"
    tag: Dict[str, object] = {"kind": "plan"} if kind == "plan" else {}
    t0 = now_ms()
    pairs: List[Tuple[bool, bool]] = []
    usage = BatchUsage()
    try:
        for text, expected in samples:
            verdict = classifier.classify(model, q_spec, text)
            usage.absorb(verdict, classifier)
            pairs.append((expected, score_is_positive(verdict.confidence, active_route, strict_gt=strict_gt)))
    except Exception as exc:
        usage.absorb(exc, classifier)
        err = scrub_secrets(str(exc))[:240]
        log.record_action(
            action_id=new_id(),
            utc=now_utc(),
            action="bench",
            rule=rule,
            playbook_id=spec.playbook_id,
            model=model,
            mode=state.get_mode(rule, spec.default_mode).value,
            outcome="error",
            confidence=None,
            duration_ms=now_ms() - t0,
            session=session,
            error=err,
            **usage.log_kwargs(),
            **tag,
        )
        raise RuntimeError(err) from exc

    res = evaluate_bench(rule=rule, model=model, pairs=pairs)
    promoted = False
    if promote and res.eligible:
        state.set_mode(rule, CheckMode.ONCE)
        promoted = True
    log.record_action(
        action_id=new_id(),
        utc=now_utc(),
        action="bench",
        rule=rule,
        playbook_id=spec.playbook_id,
        model=model,
        mode=CheckMode.ONCE.value if promoted else state.get_mode(rule, spec.default_mode).value,
        outcome="promoted" if promoted else ("eligible" if res.eligible else "not-eligible"),
        confidence=res.precision,
        duration_ms=now_ms() - t0,
        session=session,
        **usage.log_kwargs(),
        **tag,
    )
    return res
