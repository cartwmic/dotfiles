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

# A T3 workflow or delegated-task thread logs as `workflow:<hash>` or `thread:delegated-task:<id>`.
# Opted-in rules (`skip_on_workflow`) skip on these prefixes; ordinary threads still run them.
WORKFLOW_SESSION_PREFIX = "workflow:"
WORKFLOW_SESSION_PREFIXES: Tuple[str, ...] = ("workflow:", "thread:delegated-task:")

SECRET_RE = re.compile(
    r"(sk-or-v1-[A-Za-z0-9_-]+|sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|op://[^\s\"']+)"
)


def scrub_secrets(text: str) -> str:
    return SECRET_RE.sub("[REDACTED]", text)


def is_workflow_session(session: Optional[str]) -> bool:
    if not session:
        return False
    return any(session.startswith(prefix) for prefix in WORKFLOW_SESSION_PREFIXES)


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

    def absorb(self, obj: object, classifier: object = None, *, count_retries: bool = True) -> None:
        in_tok = getattr(obj, "input_tokens", 0)
        out_tok = getattr(obj, "output_tokens", 0)
        cost = getattr(obj, "cost_usd", 0.0)
        if isinstance(in_tok, int) and not isinstance(in_tok, bool) and in_tok > 0:
            self.input_tokens += in_tok
        if isinstance(out_tok, int) and not isinstance(out_tok, bool) and out_tok > 0:
            self.output_tokens += out_tok
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost > 0.0:
            self.cost_usd += float(cost)

        returned = getattr(obj, "returned_model", None)
        omitted = bool(getattr(obj, "returned_model_omitted", False))
        if returned is not None:
            if isinstance(returned, str) and returned and scrub_secrets(returned) == returned:
                self.returned_model = returned
                self.returned_model_omitted = False
            else:
                self.returned_model = None
                self.returned_model_omitted = True
        elif omitted:
            self.returned_model = None
            self.returned_model_omitted = True

        if count_retries:
            r = getattr(obj, "retries", None)
            valid_r = isinstance(r, int) and not isinstance(r, bool)
            if (not valid_r or r == 0) and classifier is not None:
                last_r = getattr(classifier, "last_retries", 0)
                if isinstance(last_r, int) and not isinstance(last_r, bool):
                    r = last_r
                    valid_r = True
            if valid_r and r > 0:
                self.retries += r

    def identity_kwargs(self) -> Dict[str, object]:
        kw: Dict[str, object] = {}
        if self.returned_model is not None:
            kw["returned_model"] = self.returned_model
        elif self.returned_model_omitted:
            kw["returned_model_omitted"] = True
        return kw

    def log_kwargs(self, *, include_usage: bool = True, include_retries: bool = True) -> Dict[str, object]:
        kw = self.identity_kwargs()
        if include_usage:
            kw["input_tokens"] = self.input_tokens
            kw["output_tokens"] = self.output_tokens
            kw["cost_usd"] = round(self.cost_usd, 8)
        else:
            kw["input_tokens"] = 0
            kw["output_tokens"] = 0
            kw["cost_usd"] = 0.0
        if include_retries:
            kw["retries"] = self.retries
        return kw


def extract_answers(verdict: ManyVerdict, specs: Sequence[QuestionSpec]) -> Dict[str, float]:
    """Map ManyVerdict answers by question ID (with positional fallback only for legacy test doubles)."""
    if verdict.answers:
        ans_map = verdict.answer_map()
        expected = [s.id for s in specs]
        if set(ans_map.keys()) != set(expected):
            raise RuntimeError("answer key mismatch in ManyVerdict")
        return ans_map
    if len(verdict.scores) != len(specs):
        raise RuntimeError("wrong number of answers in ManyVerdict")
    return {s.id: float(score) for s, score in zip(specs, verdict.scores)}


def ask_batched_questions(
    *,
    classifier: ClassifierPort,
    model: str,
    specs: Sequence[QuestionSpec],
    text: str,
    batch_limit: int,
    usage: BatchUsage,
) -> Dict[str, float]:
    """Ask `specs` via `classify_many` in chunks of `batch_limit`, recording usage/identity in `usage`."""
    limit = max(1, batch_limit)
    answers: Dict[str, float] = {}
    for start in range(0, len(specs), limit):
        chunk = list(specs[start : start + limit])
        try:
            verdict = classifier.classify_many(model, chunk, text)
        except Exception as exc:
            usage.absorb(exc, classifier)
            raise
        usage.absorb(verdict, classifier)
        answers.update(extract_answers(verdict, chunk))
    return answers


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
    """`named` is None when naming failed or there was nothing to ask about; the usage is of the batches that completed (they cost money even when a later one failed)."""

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
                    instructions=requirement_question(r),
                    criteria_true=route_q.criteria.true,
                    criteria_false=route_q.criteria.false,
                )
                for i, r in enumerate(batch)
            ]
            many = classifier.classify_many(model, q_specs, text)
            in_tok += many.input_tokens
            out_tok += many.output_tokens
            cost += many.cost_usd
            ans_map = extract_answers(many, q_specs)
            scores.extend(ans_map[q.id] for q in q_specs)
    except Exception:
        return NamingResult(None, in_tok, out_tok, cost)
    top = max(range(len(scores)), key=lambda i: (scores[i], -i))
    return NamingResult(NamedRequirement(top + 1, len(reqs), scores[top], reqs[top]), in_tok, out_tok, cost)


def _finalize_flagged_or_pass(
    *,
    spec: RuleSpec,
    mode: CheckMode,
    confidence: float,
    flagged: bool,
    model: str,
    text: str,
    session: Optional[str],
    turn_key: str,
    state: StatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    action_id: str,
    utc: str,
    action_name: str,
    base_dur: int,
    usage_kw: Dict[str, object],
    tag: Dict[str, object],
    verifier: Optional[VouchVerifierPort] = None,
    cwd: Optional[str] = None,
    remaining_s: Optional[Callable[[], float]] = None,
    namer: Optional[Callable[[], NamingResult]] = None,
) -> CheckOutcome:
    """Apply pass / unvouched-artifact verification / count / once / refusal rules after a valid classifier score."""

    def record(**row) -> None:
        log.record_action(**row, **tag)

    dur = base_dur
    if not flagged:
        record(
            action_id=action_id,
            utc=utc,
            action=action_name,
            rule=spec.name,
            playbook_id=spec.playbook_id,
            model=model,
            mode=mode.value,
            outcome="pass",
            confidence=confidence,
            duration_ms=dur,
            session=session,
            **usage_kw,
        )
        return CheckOutcome(0, spec.name, spec.playbook_id, "pass", "")

    refusal_label = "refused"
    flagged_detail = ""
    if spec.name == UNVOUCHED_ARTIFACT_RULE.name:
        t_ver0 = now_ms()
        art = _check_artifact_refs(text=text, cwd=cwd, verifier=verifier, remaining_s=remaining_s)
        dur = base_dur + max(0, now_ms() - t_ver0)
        if art.kind == "vouched":
            record(
                action_id=action_id,
                utc=utc,
                action=action_name,
                rule=spec.name,
                playbook_id=spec.playbook_id,
                model=model,
                mode=mode.value,
                outcome="pass-vouched",
                confidence=confidence,
                duration_ms=dur,
                session=session,
                **usage_kw,
            )
            return CheckOutcome(0, spec.name, spec.playbook_id, "pass-vouched", "")
        if art.kind == "error":
            record(
                action_id=action_id,
                utc=utc,
                action=action_name,
                rule=spec.name,
                playbook_id=spec.playbook_id,
                model=model,
                mode=mode.value,
                outcome="verify-error-let-through",
                confidence=confidence,
                duration_ms=dur,
                session=session,
                error=scrub_secrets(art.detail)[:240],
                **usage_kw,
            )
            return CheckOutcome(0, spec.name, spec.playbook_id, "verify-error-let-through", "")
        refusal_label, flagged_detail = art.label, art.detail

    named: Optional[NamedRequirement] = None

    def name_it() -> None:
        """Plan checks only: name the top requirement, add the naming calls' usage and time to the row. It never changes the verdict."""
        nonlocal named, dur
        if namer is None:
            return
        t_name0 = now_ms()
        result = namer()
        named = result.named
        usage_kw["input_tokens"] = int(usage_kw.get("input_tokens", 0)) + result.input_tokens
        usage_kw["output_tokens"] = int(usage_kw.get("output_tokens", 0)) + result.output_tokens
        usage_kw["cost_usd"] = round(float(usage_kw.get("cost_usd", 0.0)) + result.cost_usd, 8)
        dur += max(0, now_ms() - t_name0)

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
            model=model,
            mode=mode.value,
            outcome="counted",
            confidence=confidence,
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
            model=model,
            mode=mode.value,
            outcome="let-through",
            confidence=confidence,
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
        f"flagged (confidence={confidence:.2f}, model={model}){where}; "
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
            f"(confidence={confidence:.2f}, model={model}); disable with `agent-check mode {spec.name} off`"
        )
    record(
        action_id=action_id,
        utc=utc,
        action=action_name,
        rule=spec.name,
        playbook_id=spec.playbook_id,
        model=model,
        mode=mode.value,
        outcome=refusal_label,
        confidence=confidence,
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
    """Single-question evaluation path (`intent`, `claim-check`)."""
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

    if spec.skip_on_workflow and is_workflow_session(session):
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
    return _finalize_flagged_or_pass(
        spec=spec,
        mode=mode,
        confidence=verdict.confidence,
        flagged=flagged,
        model=verdict.model,
        text=text,
        session=session,
        turn_key=turn_key,
        state=state,
        log=log,
        now_utc=now_utc,
        now_ms=now_ms,
        action_id=action_id,
        utc=utc,
        action_name=action_name,
        base_dur=dur,
        usage_kw=usage_kw,
        tag=tag,
        verifier=verifier,
        cwd=cwd,
        remaining_s=remaining_s,
        namer=namer,
    )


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

    classified: List[Tuple[str, RuleSpec, CheckMode]] = []
    for name in target_names:
        spec = STOP_RULES[name]
        mode = state.get_mode(spec.name, spec.default_mode)
        if mode == CheckMode.OFF:
            classified.append(("skipped-off", spec, mode))
        elif spec.skip_on_workflow and is_workflow_session(session):
            classified.append(("skipped-workflow", spec, mode))
        else:
            classified.append(("eligible", spec, mode))

    def emit_skipped(skip_kind: str, spec: RuleSpec, mode: CheckMode) -> CheckOutcome:
        log.record_action(
            action_id=new_id(),
            utc=now_utc(),
            action="stop",
            rule=spec.name,
            playbook_id=spec.playbook_id,
            model=model,
            mode=mode.value,
            outcome=skip_kind,
            confidence=None,
            duration_ms=0,
            session=session,
        )
        return CheckOutcome(0, spec.name, spec.playbook_id, skip_kind, "")

    outcomes: List[CheckOutcome] = []
    if not any(kind == "eligible" for kind, _, _ in classified):
        for kind, spec, mode in classified:
            outcomes.append(emit_skipped(kind, spec, mode))
        return outcomes

    idx = 0
    n = len(classified)
    while idx < n:
        kind, spec, mode = classified[idx]
        if kind != "eligible":
            outcomes.append(emit_skipped(kind, spec, mode))
            idx += 1
            continue

        span_end = idx
        eligible_indices: List[int] = []
        j = idx
        while j < n and len(eligible_indices) < active_route.batch_limit:
            if classified[j][0] == "eligible":
                eligible_indices.append(j)
                span_end = j + 1
            j += 1

        chunk = classified[idx:span_end]
        q_specs = [active_route.question_spec(classified[k][1].name) for k in eligible_indices]
        t_batch0 = now_ms()
        utc_batch = now_utc()
        ev = BatchUsage()
        try:
            verdict = classifier.classify_many(model, q_specs, message_text)
            batch_dur = max(0, now_ms() - t_batch0)
            ev.absorb(verdict, classifier)
            ans_map = extract_answers(verdict, q_specs)
        except Exception as exc:
            batch_dur = max(0, now_ms() - t_batch0)
            ev.absorb(exc, classifier)
            err = scrub_secrets(str(exc))[:240]
            first_eligible = True
            for c_kind, c_spec, c_mode in chunk:
                if c_kind != "eligible":
                    outcomes.append(emit_skipped(c_kind, c_spec, c_mode))
                    continue
                row_kw = ev.log_kwargs(include_usage=first_eligible, include_retries=first_eligible)
                row_dur = batch_dur if first_eligible else 0
                first_eligible = False
                log.record_action(
                    action_id=new_id(),
                    utc=utc_batch,
                    action="stop",
                    rule=c_spec.name,
                    playbook_id=c_spec.playbook_id,
                    model=model,
                    mode=c_mode.value,
                    outcome="error-let-through",
                    confidence=None,
                    duration_ms=row_dur,
                    session=session,
                    error=err,
                    **row_kw,
                )
                outcomes.append(CheckOutcome(0, c_spec.name, c_spec.playbook_id, "error-let-through", err))
            # Short-circuit remaining stop rules during an OpenRouter outage so turn-end stalls at most once.
            break

        first_eligible = True
        for c_kind, c_spec, c_mode in chunk:
            if c_kind != "eligible":
                outcomes.append(emit_skipped(c_kind, c_spec, c_mode))
                continue
            score = ans_map[c_spec.name]
            flagged = score_is_positive(score, active_route, strict_gt=False)
            row_kw = ev.log_kwargs(include_usage=first_eligible, include_retries=first_eligible)
            base_dur = batch_dur if first_eligible else 0
            first_eligible = False
            outcomes.append(
                _finalize_flagged_or_pass(
                    spec=c_spec,
                    mode=c_mode,
                    confidence=score,
                    flagged=flagged,
                    model=verdict.model,
                    text=message_text,
                    session=session,
                    turn_key=turn_key,
                    state=state,
                    log=log,
                    now_utc=now_utc,
                    now_ms=now_ms,
                    action_id=new_id(),
                    utc=utc_batch,
                    action_name="stop",
                    base_dur=base_dur,
                    usage_kw=row_kw,
                    tag={},
                    verifier=verifier,
                    cwd=cwd,
                    remaining_s=remaining_s,
                )
            )
        idx = span_end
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
