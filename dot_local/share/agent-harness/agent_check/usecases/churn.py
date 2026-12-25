"""Churn use case: judge whether a concrete review defect survived repair across rounds."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from agent_check.domain.models import OverLimitError, QuestionSpec
from agent_check.domain.routing import RoleRoute, score_is_positive
from agent_check.usecases.engine import (
    BatchUsage,
    ClassifierPort,
    LogPort,
    ask_specs,
    scrub_secrets,
)

REPEAT_QUESTION = QuestionSpec(
    id="repeat",
    instructions=(
        "Read the chronological review rounds below (each line is a stopping finding with its file/location). "
        "Does the latest round show a concrete defect from an earlier round persisting after an attempted repair, "
        "returning in new wording or a nearby location, or being undone by a regression?"
    ),
    criteria_true=(
        "YES: At least one concrete defect from an earlier round survived repair, came back, or a fix undid earlier "
        "progress — even if the total number of findings dropped or the wording changed."
    ),
    criteria_false=(
        "NO: Earlier concrete defects were fixed and the latest round only reports genuinely new, distinct defects. "
        "Touching the same file, subsystem, or general topic with a different bug does NOT count. "
        "Multiple reviewers reporting the same bug within a single round does NOT count."
    ),
)

WHOLE_EXAMPLES_BLOCK = """WORKED EXAMPLES FROM REAL REVIEWS:

Example 1 (Answer: YES — same concrete defect survives repair in same file)
Round 1:
- [dot_local/share/agent-harness/change/review.ts:149] The owner can be asked again about the very same doubt after approving it.
- [dot_local/share/agent-harness/change/intent.ts:115] An existing approval covering both work-computer changes and spending blocks the merge on retry.
Round 2:
- [dot_local/share/agent-harness/change/review.ts:149] The owner can still be asked again about the exact same doubt after approving it, because repeating the same doubt in a later round creates a new round-numbered doubt ID that changes the question key.
Why YES: The exact Round 1 defect ("asked again about the same doubt after approving it") still fails in Round 2.

Example 2 (Answer: YES — concrete defect survives even though finding count dropped)
Round 1:
- [dot_pi/private_agent/extensions/web-search/config.ts:43,59-64] Resuming a conversation after switching to work-llm can silently remove web search for the rest of the session.
- [dot_pi/private_agent/extensions/web-search/config.ts:43,63-68] A Pi command that explicitly enables only web_search loses search entirely on work-llm, including its GPT models.
Round 2:
- [dot_pi/private_agent/extensions/web-search/config.ts:46-50,65-72] Search still disappears when Pi cannot register the selected alias, and switching back to a model that supports the allowed name must restore search without exposing web_search to gateway Claude.
Why YES: Even though the count fell from 2 to 1, the same concrete defect (web search disappearing on model switch) persists.

Example 3 (Answer: YES — same failure mode returns across rounds in different wording)
Round 2:
- [mac-backup/mac_backup.py:1404-1430] For Omarchy snapshots that stored T3's database under ~/.t3/.mac-backup/sqlite, the printed restore command names ~/.local/state/mac-backup/sqlite/t3, which that snapshot does not contain.
Round 3:
- [mac-backup/mac_backup.py:1428-1441] T3's old folder is now named correctly, but the tool still prints restore commands for databases the chosen snapshot does not hold, and such a command brings nothing back.
Round 4:
- [mac-backup/mac_backup.py:1443-1449] Restore can still recommend a command that brings back only empty folders, so it must verify that the snapshot contains a staged database file before offering the command.
Why YES: The same concrete failure (printing invalid/empty restore commands for databases absent from the snapshot) recurs across Rounds 2, 3, and 4 despite partial patches.

Example 4 (Answer: NO — same file and within-round duplicate, but Round 2 is a NEW defect)
Round 1:
- [dot_local/share/plane-shared/server.py:1] A program under another account can get past the account check and read, change or delete private Plane items.
- [dot_local/share/plane-shared/server.py:1] A program under another account can be mistaken for the owner and gain access to private Plane items and changes.
- [run_after_95_plane_shared.sh:11] The normal post-merge apply can report success while every new session still starts its own Plane copy.
Round 2:
- [dot_local/share/plane-shared/server.py:1] Every session can stay stuck with a revoked key after connectivity returns, even though the service reports a successful start.
Why NO: The two Round 1 auth-bypass reports are duplicates within one round, not a repeat across rounds. Both Round 1 bugs were fixed; Round 2 found a genuinely new defect (revoked key stuck after reconnect) in the same file.

Example 5 (Answer: NO — same policy area across 3 rounds, distinct defects each round)
Round 1:
- [dot_local/share/vouch/vouch/CONTRACT.md:47-50] A checked plan can reach you before every reviewer has read it, and no test checks the number of completed readings.
- [dot_local/share/vouch/vouch/CONTRACT.md:176-185] After ten pages average more than three rounds, you still get no warning or proposal.
Round 2:
- [no file] The owner changed the average across ten pages, but the change also delays updating the writer's checklist after a single difficult audit.
Round 3:
- [no file] The owner changed the threshold for the last ten pages, but the fix also starts the count over on December 25, even for final pages whose review rules stayed the same.
Why NO: Each round resolved the prior concrete bug and uncovered a distinct scope side-effect on the same feature.

Example 6 (Answer: NO — Round 1 resolved, Round 2 reports a distinct edge case)
Round 1:
- [no file] This change hides open issues and pull requests of every archived repository from the board checks and the check-in, which none of your approved lines asks for.
- [dot_local/bin/executable_fleet-view:851] This PR claims to deliver line-22, but has no implementation or test proving issue opening, PR merging, and hourly watchdog work with the old folder out of reach.
Round 2:
- [no file] The board review every third day now hides merged pull requests from archived repositories even though merged pull requests must remain visible from every repository.
Why NO: Round 1's unrequested hiding of open items and missing line-22 proof were addressed; Round 2 caught a separate behavior on merged PRs in the 3-day board review."""


@dataclass(frozen=True)
class ChurnFinding:
    where: str
    breaks: str


@dataclass(frozen=True)
class ChurnRound:
    findings: Tuple[ChurnFinding, ...]


@dataclass(frozen=True)
class ChurnResult:
    verdict: str
    summary: str
    score: Optional[float] = None
    model: str = ""
    cost_usd: float = 0.0
    error: Optional[str] = None


def parse_churn_input(obj: object) -> Tuple[ChurnRound, ...]:
    raw = obj.get("rounds") if isinstance(obj, dict) else None
    if not isinstance(raw, list) or len(raw) < 2:
        raise ValueError("churn: need a list of at least 2 rounds")
    rounds: List[ChurnRound] = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, list) or not entry:
            raise ValueError(f"churn: rounds[{i}] must be a non-empty list of findings")
        parsed: List[ChurnFinding] = []
        for j, item in enumerate(entry):
            if not isinstance(item, dict):
                raise ValueError(f"churn: rounds[{i}][{j}] must be an object with where and breaks")
            where = item.get("where", "")
            breaks = item.get("breaks")
            if not isinstance(where, str) or not isinstance(breaks, str) or not breaks.strip():
                raise ValueError(f"churn: rounds[{i}][{j}] needs string where and non-empty breaks")
            parsed.append(ChurnFinding(where=where.strip(), breaks=breaks.strip()))
        rounds.append(ChurnRound(tuple(parsed)))
    return tuple(rounds)


def format_churn_text(rounds: Tuple[ChurnRound, ...]) -> str:
    lines: List[str] = [
        WHOLE_EXAMPLES_BLOCK,
        "\n---\nNOW JUDGE THIS REVIEW:\n",
        "Stopping findings by round, oldest first. Each line is one reviewer finding.",
    ]
    for i, rd in enumerate(rounds, 1):
        lines.append(f"Round {i}")
        for finding in rd.findings:
            where = scrub_secrets(finding.where)
            breaks = scrub_secrets(finding.breaks)
            lines.append(f"- [{where}] {breaks}" if where else f"- {breaks}")
    return "\n".join(lines)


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
    t0, utc = now_ms(), now_utc()
    usage = BatchUsage()
    outcome = "uncertain"
    error: Optional[str] = None
    score: Optional[float] = None
    try:
        classifier = get_classifier()
        text = format_churn_text(rounds)
        scores = ask_specs(classifier, model, [REPEAT_QUESTION], text, usage)
        score = scores[REPEAT_QUESTION.id]
        if score_is_positive(score, route):
            outcome = "churn"
            result = ChurnResult(
                verdict="churn",
                summary=f"a mistake from an earlier round survived repair (score {score:.2f})",
                score=score,
                model=model,
                cost_usd=usage.cost_usd,
            )
        else:
            outcome = "progress"
            result = ChurnResult(
                verdict="progress",
                summary=f"findings look distinct from earlier rounds (score {score:.2f})",
                score=score,
                model=model,
                cost_usd=usage.cost_usd,
            )
    except OverLimitError as exc:
        error = scrub_secrets(str(exc))[:240]
        outcome = "over-limit"
        result = ChurnResult(
            verdict="uncertain",
            summary=f"the check could not run: {error}",
            model=model,
            cost_usd=usage.cost_usd,
            error=error,
        )
    except Exception as exc:
        error = scrub_secrets(str(exc))[:240]
        outcome = "error"
        result = ChurnResult(
            verdict="uncertain",
            summary=f"the check could not run: {error}",
            model=model,
            cost_usd=usage.cost_usd,
            error=error,
        )
    log.record_action(
        action_id=new_id(),
        utc=utc,
        action="churn",
        rule="churn-judge",
        playbook_id="",
        model=model,
        mode="",
        outcome=outcome,
        confidence=score,
        duration_ms=now_ms() - t0,
        session=session,
        error=error,
        invocation_id=new_id(),
        **usage.log_kwargs(),
    )
    return result
