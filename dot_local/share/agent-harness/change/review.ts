// The review record: who reviewed which head, what they found and what the lead did about it.
// It is stored as entries, and `replay` adds them up. Pure. workflow_clients/land-io.ts stores them and CONTRACT.md describes them.
import { isFiller, type Intent } from "./intent.ts";

export type Marking = "fixed" | "declined" | "follow-up";
// `round` is the number of rounds there were when the lead marked it. A fix needs a later round.
export type Cut = { impact: "small" | "noticeable" | "safety" | "proof" | "cost"; loss: string; recommendation: string; list: string; comment: string; replaces?: string };
export type WrongCheck = { agreed: boolean; reviewer: string; model?: string; reason: string; at: string };
export type Mark = {
  proof?: string;
  wrongCheck?: WrongCheck;
  cut?: Cut;
  mark: Marking;
  reason: string;
  at: string;
  round: number;
  card: string;
  question?: string;
  approveText?: string;
  rejectText?: string;
  story?: Record<string, string>;
  withdrawn?: { card: string; reason: string };
};
export type Finding = {
  id: string; round: number; reviewer: string; approved?: boolean; key: string; where: string; breaks: string; serious: boolean;
  // What somebody does in normal use so that it occurs. Findings from before this field, and those the tool adds, have none.
  happens?: string;
  // The version before the change does just the same. It is reported, but it does not hold this change up.
  already?: boolean;
};
// `skipped` holds the keys it gave no row for, also after it was asked again. With any, it has not finished.
export type Reviewed = {
  name: string; model: string; executedModel: string; kind: "full" | "fixes" | "unchanged";
  covered: string[]; skipped: string[]; fits: boolean; fitsReason: string;
  checks?: { key: string; checked: string }[];
  thread?: string;
  answerRun?: string;
};
export type Round = { report?: string; head: string; fork: string; intent: string; run: string; required?: Seat[]; look?: "first"; reviewers: Reviewed[] };
export type ReviewRecord = {
  repo: string; pr: number; rounds: Round[]; findings: Finding[]; marks: Record<string, Mark>;
  // The T3 run that last took the PR. A mark clears it, so a run that stood still while the lead marked starts again.
  lock?: string;
  // Every run that ever took it. A run that had the PR and lost it never gets it back.
  runs: string[];
  lastCuts?: Record<string, Mark>;
  disagreed?: Record<string, WrongCheck>;
};
export type Seat = { name: string; model: string };
type Found = Omit<Finding, "id" | "round" | "reviewer">;
export type Entry =
  | { type: "lock"; run: string }
  | ({ type: "round" } & Omit<Round, "reviewers">)
  | { type: "answer"; round: number; reviewer: Reviewed; findings: Found[] }
  | { type: "mark"; id: string; mark: Omit<Mark, "round"> };

// The entries were checked when they were added, so none is checked again and a later rule cannot make an old record unreadable.
export function replay(repo: string, pr: number, entries: Entry[]): ReviewRecord {
  let record: ReviewRecord = { repo, pr, rounds: [], findings: [], marks: {}, runs: [] };
  for (const entry of entries) {
    if (entry.type === "lock") record = { ...record, lock: entry.run, runs: [...record.runs, entry.run] };
    else if (entry.type === "round") record = openRound(record, entry);
    else if (entry.type === "answer") {
      const reviewer = entry.reviewer.thread ? entry.reviewer :
        { ...entry.reviewer, answerRun: record.lock ?? record.rounds[entry.round - 1].run };
      record = addReview(record, entry.round, reviewer, entry.findings);
    }
    else record = { ...putMark(record, entry.id, entry.mark), lock: undefined };
  }
  return record;
}

// T3 can go on with a step of a cancelled run, and can retry a crashed one after another run took the PR.
export function mustHold(record: ReviewRecord | null, pr: number, run: string): void {
  if (record?.lock !== run) throw Error("This run no longer has #" + pr + ": another run took it, or a finding was marked. It stops here");
}

// `principles` is the text of the design principles. Each numbered heading is one key.
export function lineKeys(intent: Intent, principles: string): string[] {
  const sections = [...principles.matchAll(/^## (\d+)\. /gm)].map(match => "principle-" + match[1]);
  if (!sections.length) throw Error("No numbered headings in the design principles");
  return [
    ...intent.lines.map((_, i) => "line-" + (i + 1)),
    ...intent.exclusions.map((_, i) => "exclusion-" + (i + 1)),
    ...sections,
  ];
}

export function finished(round: Round, seat: Seat): Reviewed | undefined {
  return round.reviewers.find(item => item.name === seat.name && item.model === seat.model && !item.skipped.length);
}

// The approved lines a PR's author claims it covers, from one `Covers: 1, 5, 7` line. Anything else is no claim.
export function claimedLines(body: string, count: number): number[] {
  const lines = body.split(/\r?\n/).filter(line => line.startsWith("Covers:"));
  if (lines.length !== 1 || !/^Covers: *\d+( *, *\d+)* *$/.test(lines[0])) return [];
  const claimed = lines[0].slice("Covers:".length).split(",").map(Number);
  return claimed.every(line => line >= 1 && line <= count) ? claimed : [];
}

// The round an answer was asked for. Undefined when the record no longer has it for that head and approved text.
export function askedRound(record: ReviewRecord | null, number: number, at: { head: string; intent: string }): Round | undefined {
  const round = record?.rounds[number - 1];
  return round?.head === at.head && round.intent === at.intent ? round : undefined;
}

// The reviewer left it empty, so it is dropped. Only the stored answer keeps it.
export function madeUp({ happens }: Found): boolean {
  return happens?.trim() === "";
}

// Fixes marked since round `from` and before round `to`.
function fixesBetween(record: ReviewRecord, from: number, to: number): Finding[] {
  return record.findings.filter(({ id }) => {
    const mark = record.marks[id];
    return mark?.mark === "fixed" && mark.round >= from && mark.round < to;
  });
}

function openRound(record: ReviewRecord, { head, fork, intent, run, required, look, report }: Omit<Round, "reviewers">): ReviewRecord {
  return { ...record, rounds: [...record.rounds, { head, fork, intent, run, ...(report ? { report } : {}), ...(required?.length ? { required } : {}), ...(look ? { look } : {}), reviewers: [] }] };
}

// Stay in the last round when it is for this head and intent and no fix is waiting for a recheck.
export function newRound(record: ReviewRecord, at: Omit<Round, "reviewers">): ReviewRecord {
  const last = record.rounds.at(-1);
  if (last?.head === at.head && last.intent === at.intent && last.fork === at.fork && last.look === at.look && last.report === at.report && !fixesBetween(record, record.rounds.length, Infinity).length) return record;
  return openRound(record, at);
}

function serious(item: Finding): boolean {
  return item.serious && !item.already;
}

function raisedBy(record: ReviewRecord, item: Finding): Reviewed | undefined {
  return record.rounds[item.round - 1].reviewers.find(r => r.name === item.reviewer && r.kind !== "unchanged");
}

function pendingRepairs(record: ReviewRecord) {
  const whole = record.rounds.findLastIndex(round => !round.look) + 1;
  return { whole, pending: fixesBetween(record, whole, Infinity).filter(serious) };
}

export function firstLook(record: ReviewRecord, at: { head: string; fork: string; intent: string }, reviewers: Seat[]): Seat[] {
  const { whole, pending } = pendingRepairs(record);
  if (!pending.length || !whole) return [];
  if (record.rounds.at(-1)?.head === at.head && firstLookPassed(record, record.rounds.length)) return [];
  const from = Math.min(whole, ...pending.map(item => item.round));
  if (record.rounds.slice(from - 1).some(r => r.intent !== at.intent || r.fork !== at.fork)) return [];
  const raised = new Set(record.findings.filter(item => item.round >= from && serious(item)).map(item => item.reviewer));
  if (reviewers.every(seat => raised.has(seat.name))) return [];
  return reviewers.filter(seat => pending.some(item => {
    const author = raisedBy(record, item);
    return author?.name === seat.name && author.model === seat.model;
  }));
}

export function firstLookPassed(record: ReviewRecord, number: number): boolean {
  const round = record.rounds[number - 1];
  return !!round?.look && !!round.required?.length && round.required.every(seat => finished(round, seat)) &&
    !fixesBetween(record, number, Infinity).length &&
    !record.findings.some(item => item.round === number && !record.marks[item.id] && needsAnswer(item));
}

export function assignment(record: ReviewRecord, seat: Seat): { since?: Round; before?: Reviewed; raiser?: Reviewed; fixed: Finding[] } {
  const count = record.rounds.length;
  const intent = record.rounds[count - 1].intent;
  const index = record.rounds.slice(0, -1).findLastIndex(round => !round.look && round.intent === intent && !!finished(round, seat));
  const before = record.rounds.filter(round => round.intent === intent).flatMap(round => round.reviewers)
    .findLast(item => item.name === seat.name && item.model === seat.model);
  const fixed = fixesBetween(record, index + 1, count);
  const own = record.rounds[count - 1].look ? pendingRepairs(record).pending.findLast(item => item.reviewer === seat.name) : undefined;
  const since = record.rounds[index];
  return { since: since?.report === record.rounds[count - 1].report ? since : undefined, before, raiser: own && raisedBy(record, own), fixed };
}

// A doubt is the finding the tool adds when a reviewer says that shared work does not fit what the owner approved.
function isDoubt({ id }: Finding): boolean {
  return id.endsWith("-fits");
}

// One per reviewer and round, with an ID that shifts no other. A new reason in the same round needs a new mark.
function putDoubt(record: ReviewRecord, doubt: Finding): ReviewRecord {
  if (record.findings.some(item => item.id === doubt.id && item.breaks === doubt.breaks)) return record;
  return { ...record, findings: [...record.findings.filter(item => item.id !== doubt.id), doubt],
    marks: Object.fromEntries(Object.entries(record.marks).filter(([id]) => id !== doubt.id)) };
}

// A reviewer can answer a round more than once. New findings and a "does not fit" add up, and a later
// answer never undoes a finished one. Once anyone called a finding serious, or the owner was asked about it, a repeat of it is serious too, and
// so is a finding that names it, or a repeat of it, as not really fixed. A repeat that is newly serious is a finding of its own.

export function addReview(record: ReviewRecord, number: number, result: Reviewed, found: Found[]): ReviewRecord {
  const round = record.rounds[number - 1];
  const before = round.reviewers.find(item => item.name === result.name);
  const unfit = [before, result].filter(item => item && !item.fits).map(item => item!.fitsReason);
  const checks = [...(before?.checks ?? []), ...(result.checks ?? [])];
  const entry = { ...(finished(round, result) ?? result), ...(checks.length ? { checks } : {}),
    ...(unfit.length ? { fits: false, fitsReason: [...new Set(unfit)].join(" ") } : {}) };
  const mine = record.findings.filter(item => item.round === number && item.reviewer === result.name && !isDoubt(item));
  const same = (old: Found, item: Found) => old.key === item.key && old.where === item.where && old.breaks === item.breaks;
  const copy = (old: Found, item: Found) => same(old, item) || record.findings.some(named => named.id === item.key && same(old, named));
  const added = found.filter(item => !madeUp(item))
    .map(item => ({ ...item, serious: item.serious !== false || record.findings.some(old => (old.serious || record.marks[old.id]?.card) && copy(old, item)) }))
    .filter(item => !mine.some(old => same(old, item) && old.serious === item.serious && !!old.already === !!item.already));
  const next = {
    ...record,
    rounds: record.rounds.with(number - 1, { ...round, reviewers: [...round.reviewers.filter(item => item !== before), entry] }),
    findings: [...record.findings, ...added.map((item, i) => ({
      id: [number, result.name, mine.length + i + 1].join("-"), round: number, reviewer: result.name, ...item,
      ...(record.findings.some(old => old.id === item.key && approvedFinding(old)) ? { approved: true } : {}),
    }))],
  };
  // On personal work review.ts gives this finding itself, and it is not a doubt. Only the tool leaves out `happens`.
  if (result.fits || result.kind === "unchanged" || found.some(item => item.key === "fits" && item.happens === undefined)) return next;
  return putDoubt(next, { id: [number, result.name, "fits"].join("-"), round: number, reviewer: result.name, key: "fits", where: "", breaks: entry.fitsReason, serious: true });
}

export function addMark(record: ReviewRecord, id: string, mark: Omit<Mark, "round">): ReviewRecord {
  const finding = record.findings.find(item => item.id === id);
  if (!finding) throw Error("No finding " + id);
  if (!["fixed", "declined", "follow-up"].includes(mark.mark)) throw Error("Mark " + id + " fixed, declined or follow-up");
  const priorDisagreed = record.disagreed?.[id];
  if (priorDisagreed && mark.mark === "declined" && !mark.card) {
    throw Error("Reviewer " + priorDisagreed.reviewer + " already disagreed that " + id + " is wrong (" + priorDisagreed.reason + "). Fix it (`fixed`), mark it `cut`, or ask the owner with --owner.");
  }
  const problem = answerProblem(finding, mark, record);
  const savedDisagreement = mark.mark === "declined" && !!mark.proof?.trim() && !!mark.wrongCheck &&
    !mark.wrongCheck.agreed && mark.wrongCheck.reviewer === finding.reviewer && !mark.card;
  if (problem && !savedDisagreement) throw Error(problem);
  const next = putMark(record, id, mark);
  if (next.marks[id].card && !mark.card && mark.mark !== "fixed") throw Error("The owner was asked about " + id + ". Mark it fixed, or add --owner to ask again");
  // A follow-up leaves a real risk in place. Declined says the risk is not real, and the owner reads that after the merge.
  if (finding.serious && !finding.already && !mark.card && mark.mark === "follow-up") {
    throw Error("The reviewer called " + id + " serious. Two choices need no question. " +
      "Repair it and mark it fixed. If the report is wrong, mark it declined and say what you checked. " +
      "Add --owner only to open a question card asking the owner to approve leaving a real risk for later.");
  }
  if (mark.mark !== "fixed" && !mark.reason.trim()) throw Error("Give a reason to mark " + id + " " + mark.mark);
  return next;
}

// The mark belongs to the last round there is when it is stored, so a review that was already open never counts as its recheck.
function putMark(record: ReviewRecord, id: string, mark: Omit<Mark, "round">): ReviewRecord {
  const previous = (record.marks[id] ?? record.lastCuts?.[id])?.card;
  const card = mark.card || (previous && previous !== mark.withdrawn?.card ? previous : "");
  const saved = { ...mark, card, round: record.rounds.length };
  return { ...record, marks: { ...record.marks, [id]: saved },
    ...(mark.cut || mark.card ? { lastCuts: { ...record.lastCuts, [id]: saved } } : {}),
    ...(mark.wrongCheck && !mark.wrongCheck.agreed ? { disagreed: { ...record.disagreed, [id]: mark.wrongCheck } } : {}) };
}

type Comment = { id: string; text: string };
export function activeComments(rows: Comment[]) {
  const replaced = new Set(rows.flatMap(row => row.text.match(/^Replaces comment: (\S+)$/m)?.[1] ?? []));
  return rows.filter(row => !replaced.has(row.id));
}

export function delayGroup(row: Comment) {
  return row.text.match(/^Same delay as comment: (\S+)$/m)?.[1] ?? row.id;
}

export function checkDelay(unavailable: boolean, released: boolean, open: string[], waiting: string[], lost: string[]) {
  return !unavailable && !released && !open.length && !waiting.length && !lost.length;
}

export function approvedFinding(item: Finding): boolean {
  return !!item.approved || item.key === "fits" || /^(line|exclusion)-[1-9]\d*$/.test(item.key);
}

// Approved-line findings where a unilateral `wrong` mark must be confirmed by the reviewer who raised it:
// any `fits` doubt, or a repeat of an earlier finding raised by 2+ distinct reviewers in the same round.
export function needsWrongCheck(record: ReviewRecord, item: Finding): boolean {
  if (item.key === "fits") return true;
  if (!record.findings.some(earlier => earlier.id === item.key)) return false;
  const reviewers = new Set(record.findings.filter(f => f.round === item.round && f.key === item.key).map(f => f.reviewer));
  return reviewers.size >= 2;
}

export function answerProblem(item: Finding, answer: Omit<Mark, "round">, record?: ReviewRecord): string {
  const needsCheck = !!record && needsWrongCheck(record, item);
  if (!approvedFinding(item) && !needsCheck) return "";
  if (!answer.reason.trim()) return "Give a reason for " + item.id;
  if (answer.mark === "fixed") return "";
  if (answer.mark === "declined") {
    if (approvedFinding(item) && !answer.proof?.trim()) return "Use wrong 'claim and rebuttal' 'evidence reference'";
    if (needsCheck) {
      const recordedModel = record!.rounds[item.round - 1]?.reviewers.find(r => r.name === item.reviewer)?.model;
      const modelOk = !recordedModel || !answer.wrongCheck?.model || answer.wrongCheck.model === recordedModel;
      if (answer.wrongCheck?.agreed && answer.wrongCheck.reviewer === item.reviewer && modelOk) return "";
      if (answer.card) return "";
      if (answer.wrongCheck && (answer.wrongCheck.reviewer !== item.reviewer || !modelOk)) {
        return "Wrong proof for " + item.id + " must be confirmed by " + item.reviewer +
          (recordedModel ? " (" + recordedModel + ")" : "") + ", not " + answer.wrongCheck.reviewer +
          (answer.wrongCheck.model ? " (" + answer.wrongCheck.model + ")" : "");
      }
      return answer.wrongCheck
        ? "Reviewer " + answer.wrongCheck.reviewer + " disagreed that " + item.id + " is wrong; fix it, mark it cut, or ask the owner"
        : "Reviewer must check the proof before marking " + item.id + " wrong";
    }
    return "";
  }
  if (!approvedFinding(item)) return "";
  const cut = answer.cut;
  if (!cut || !["small", "noticeable", "safety", "proof", "cost"].includes(cut.impact) ||
      !cut.loss.trim() || !cut.recommendation.trim() || !cut.list.trim() || !cut.comment.trim()) {
    return "Use cut small|noticeable|safety|proof|cost 'loss' 'reason' 'recommendation' and record it on the shared list";
  }
  if ((cut.impact !== "small" || item.serious) && !answer.card) return "This cut needs owner approval";
  return "";
}

export function needsAnswer(item: Finding, mark?: Mark): boolean {
  return approvedFinding(item) || (item.serious && !item.already) || !!mark?.card;
}

function refersTo(item: Finding, earlier: Finding) {
  return item.key === earlier.id || (item.key === "fits" && (" " + item.breaks).includes(" " + earlier.id + ":"));
}

export function repairList(record: ReviewRecord) {
  const ordered = new Set<Finding>();
  const include = (item: Finding) => {
    if (ordered.has(item)) return;
    ordered.add(item);
    for (const earlier of record.findings) {
      if (earlier.round >= item.round) continue;
      const sameScope = item.key === "fits" && earlier.key === "fits" && item.reviewer === earlier.reviewer &&
        record.rounds[item.round - 1].intent === record.rounds[earlier.round - 1].intent;
      if (sameScope || refersTo(item, earlier)) include(earlier);
    }
  };
  for (const item of record.findings) if (needsAnswer(item) && (!record.marks[item.id] || answerProblem(item, record.marks[item.id], record))) include(item);
  const active = ordered.size;
  for (const item of record.findings) ordered.add(item);
  const ids = new Set(record.findings.map(item => item.id));
  const rounds = record.rounds.map(({ reviewers }, index) => {
    const rows = reviewers.flatMap(({ name, kind, checks }) => kind === "unchanged" ? [] :
      (checks ?? []).map(({ key, checked }) => ({ reviewer: name, key, checked })));
    const unique = [...new Map(rows.map(row => [JSON.stringify(row), row])).values()];
    return { round: index + 1, rows: unique };
  });
  const repairs = rounds.map(({ round, rows }) => ({ round, checks: rows.filter(row => ids.has(row.key)) }))
    .filter(group => group.checks.length).reverse();
  const shown = new Set<string>();
  const findings = [...ordered].map((item, index) => {
    const key = JSON.stringify([item.round, item.key]);
    const checks = shown.has(key) || ids.has(item.key) ? [] : rounds[item.round - 1].rows.filter(row => row.key === item.key);
    shown.add(key);
    return { item, active: index < active, checks };
  });
  return { findings, repairs };
}

// Every reason the review is not complete for this head. What the reviewers thought of the work is not one.
export function openReasons(record: ReviewRecord | null, head: string, intent: string, reviewers: Seat[]): string[] {
  const last = record?.rounds.at(-1);
  if (!record || !last) return ["there is no review"];
  const reasons: string[] = [];
  if (last.look) reasons.push("a first look still needs a whole review. Run change review " + record.pr);
  if (last.head !== head) reasons.push("the last review is for " + last.head.slice(0, 9) + ", not " + head.slice(0, 9));
  if (last.intent !== intent) reasons.push("the last review is for an earlier approved text");
  const required = new Map([...reviewers, ...(last.required ?? [])].map(s => [JSON.stringify([s.name, s.model]), s]));
  for (const seat of required.values()) if (!finished(last, seat)) {
    const skipped = last.reviewers.find(item => item.name === seat.name)?.skipped ?? [];
    reasons.push(seat.name + " has not finished" + (skipped.length ? " and skipped " + skipped.join(", ") : ""));
  }
  for (const finding of record.findings) {
    const { id, breaks } = finding, mark = record.marks[id];
    if (!needsAnswer(finding, mark)) continue;
    if (!mark && isDoubt(finding)) reasons.push("one reviewer says #" + record.pr + " does not fit (" + breaks + "). Run change settle " +
      record.pr + " " + id + " with fixed, wrong or cut");
    else if (!mark) reasons.push(id + " is not marked");
    else if (mark.cut?.comment === "pending") reasons.push(id + ": repeat the cut answer to confirm the shared entry");
    else if (mark.mark !== "fixed" && !mark.reason.trim()) reasons.push(id + " is " + mark.mark + " without a reason");
    else if (answerProblem(finding, mark, record)) reasons.push(id + ": " + answerProblem(finding, mark, record));
    else if (mark.mark === "fixed" && mark.round >= record.rounds.length) reasons.push(id + " is marked fixed but not rechecked");
  }
  return reasons;
}

const REPO_OR_PR_RE = /(?:github\.com\/[a-z0-9_.-]+\/[a-z0-9_.-]+|\bcartwmic\/[a-z0-9_.-]+|[a-z0-9_.-]+\/[a-z0-9_.-]+#\d+|#\d+\b)/i;
const THIRD_PERSON_OWNER_RE = /\b(?:the owner(?:'s)?|he asked|his priority|his changes|under his name)\b/i;

export function ownerQuestionProblem(
  questionText: string | undefined,
  approveText: string | undefined,
  rejectText: string | undefined,
  story?: { what?: string; happened?: string; today?: string },
): string | null {
  const q = (questionText ?? "").replace(/\s+/g, " ").trim();
  const a = (approveText ?? "").replace(/\s+/g, " ").trim();
  const r = (rejectText ?? "").replace(/\s+/g, " ").trim();
  if (!q || isFiller(q)) return "missing --question (a plain-English question addressed to 'you', with no repo name, PR number, or placeholder).";
  if (REPO_OR_PR_RE.test(q)) return "--question must not contain a repository name or PR number (write plain words for you).";
  if (THIRD_PERSON_OWNER_RE.test(q)) return "--question must address the owner as 'you', not 'the owner' or 'he'.";
  if (!a || isFiller(a)) return "missing --approve (one plain sentence saying what approving does for you, not placeholder text).";
  if (!r || isFiller(r)) return "missing --reject (one plain sentence saying what rejecting does for you, not placeholder text).";
  if (THIRD_PERSON_OWNER_RE.test(a) || THIRD_PERSON_OWNER_RE.test(r)) {
    return "--approve and --reject must address the owner as 'you', not 'the owner' or 'he'.";
  }
  for (const field of ["what", "happened", "today"] as const) {
    const val = story?.[field] ?? "";
    if (val && THIRD_PERSON_OWNER_RE.test(val)) {
      return `story.${field} must address the owner as 'you', not 'the owner' or 'he'.`;
    }
  }
  return null;
}

/** Pre-update decision wording accepted by land-ready.ts so cards already open before this change still merge when approved. */
export function legacyMarkDecision(
  record: ReviewRecord,
  id: string,
  mark: Pick<Mark, "mark" | "reason" | "at" | "cut">,
): string {
  const finding = record.findings.find(item => item.id === id)!;
  const raw = mark.cut
    ? ("Accept this " + mark.cut.impact + " cut in " + record.repo + "#" + record.pr + "? " + finding.breaks +
      " You lose " + mark.cut.loss + ". Reason: " + mark.reason)
    : ("Merge " + record.repo + "#" + record.pr + " with this risk " + (mark.mark === "declined" ? "left as it is" : "left for a follow-up") +
      "? The reviewer says: " + finding.breaks + " The lead says: " + mark.reason);
  return raw.replace(/\s+/g, " ");
}

function trimPeriod(text: string): string {
  return text.replace(/\s+/g, " ").trim().replace(/\.+$/, "");
}

function ownerQuestion(key: string, decision: string, recommendation: string, approveText: string, rejectText: string) {
  return {
    key,
    decision: decision.replace(/\s+/g, " ").trim(),
    recommendation,
    choices: [
      { value: "approve", description: approveText.replace(/\s+/g, " ").trim() },
      { value: "reject", description: rejectText.replace(/\s+/g, " ").trim() },
    ],
  };
}

// What the key of every question about this finding starts with, whenever the lead marked it. Without the time it finds the newest answer.
export function markKey(record: ReviewRecord, id: string): string {
  return ["land-finding", record.repo + "#" + record.pr, id, ""].join("-");
}

export function markQuestion(
  record: ReviewRecord,
  id: string,
  mark: Pick<Mark, "mark" | "reason" | "at" | "cut" | "proof" | "wrongCheck" | "question" | "approveText" | "rejectText">,
) {
  const finding = record.findings.find(item => item.id === id)!;
  if (mark.cut) {
    const decision = mark.question?.trim()
      || ("Accept this " + mark.cut.impact + " cut? " + trimPeriod(finding.breaks) +
        ". What you lose: " + trimPeriod(mark.cut.loss) + ". Why: " + trimPeriod(mark.reason) + ".");
    const approveText = mark.approveText?.trim() || "Accept this cut and merge the change as it is";
    const rejectText = mark.rejectText?.trim() || "Hold the merge and fix this gap first";
    return ownerQuestion(markKey(record, id) + mark.at, decision, mark.cut.recommendation, approveText, rejectText);
  }
  if (mark.wrongCheck && !mark.wrongCheck.agreed) {
    const decision = mark.question?.trim()
      || ("Go ahead although reviewer " + mark.wrongCheck.reviewer + " still stands by this finding? " +
        trimPeriod(finding.breaks) + ". The lead called it wrong (" + trimPeriod(mark.reason) + "; proof: " +
        trimPeriod(mark.proof ?? "") + "). The reviewer replied: " + trimPeriod(mark.wrongCheck.reason) + ".");
    const approveText = mark.approveText?.trim() || "Accept leaving this unfixed and merge the change";
    const rejectText = mark.rejectText?.trim() || "Hold the merge until this is fixed";
    return ownerQuestion(markKey(record, id) + mark.at, decision, "Approve only if you accept leaving this unfixed.", approveText, rejectText);
  }
  const decision = mark.question?.trim()
    || ("Go ahead with this risk " + (mark.mark === "declined" ? "left as it is" : "left for a follow-up") +
      "? " + trimPeriod(finding.breaks) + ". Why: " + trimPeriod(mark.reason) + ".");
  const approveText = mark.approveText?.trim() || "Accept this risk and merge the change";
  const rejectText = mark.rejectText?.trim() || "Hold the merge until this is fixed";
  return ownerQuestion(markKey(record, id) + mark.at, decision, "Approve only if you accept this risk.", approveText, rejectText);
}

// Every finding that repeats earlier ones with an owner card: its reviewer names the ID, for a misfit in the reason, or says the same again.
export function askedBefore({ findings, marks, lastCuts }: ReviewRecord): { id: string; before: string[] }[] {
  const repeats = (item: Finding, old: Finding) => item.key === old.id || (item.key === "fits" && (" " + item.breaks).includes(" " + old.id + ":")) ||
    (item.key === old.key && item.where === old.where && item.breaks === old.breaks);
  return findings.flatMap((item, i) => {
    const same = [item];
    for (const old of findings.slice(0, i).toReversed()) if (same.some(later => repeats(later, old))) same.push(old);
    const before = same.slice(1).map(({ id }) => id).filter(id => (marks[id] ?? lastCuts?.[id])?.card);
    return before.length ? [{ id: item.id, before }] : [];
  });
}

// The findings that repeat a fault the owner said no to, by his newest answer about it under any ID. No answer is not a no,
// and an unproven "approve" (empty answeredBy) never overrides an earlier refusal.
export function refusedBefore(record: ReviewRecord, answer: (key: string) => Promise<{ choice: string; answeredAt: string; answeredBy?: string } | null>) {
  return Promise.all(askedBefore(record).map(async ({ id, before }) => {
    const cards = await Promise.all([id, ...before].map(async from => ({ from, card: await answer(markKey(record, from)) })));
    const ordered = cards.flatMap(({ from, card }) => card ? { from, ...card } : []).toSorted((a, b) => Date.parse(b.answeredAt) - Date.parse(a.answeredAt));
    const last = ordered.find(card => card.choice !== "approve" || card.answeredBy !== "");
    return last && last.choice !== "approve" && last.from !== id ? [{ id, before: last.from, answeredAt: last.answeredAt }] : [];
  })).then(found => found.flat());
}

// The doubts raised under the approved text of the last round. One is open until it is marked fixed, its reviewer says
// that the work fits, or it gets an owner card of its own.
export function doubts(record: ReviewRecord): { raised: Finding[]; open: Finding[] } {
  const intent = record.rounds.at(-1)?.intent;
  const answers = record.rounds.filter(round => round.intent === intent).flatMap(round => round.reviewers);
  const raised = record.findings.filter(item => isDoubt(item) && record.rounds[item.round - 1].intent === intent);
  const open = raised.filter(({ id, reviewer }) => record.marks[id]?.mark !== "fixed" && !record.marks[id]?.card &&
    !answers.findLast(item => item.name === reviewer)!.fits);
  return { raised, open };
}

// What the key of every question about the fit starts with, whichever doubts it names.
export function fitsKey(record: ReviewRecord): string {
  return "land-fits-" + record.rounds.at(-1)!.intent + "-" + record.repo + "#" + record.pr + "-";
}

// What the owner reads of the open doubts: what each reviewer said last, because that is about the whole change.
export function shownDoubts(record: ReviewRecord): Finding[] {
  const { open } = doubts(record);
  return open.filter((item, i) => !open.slice(i + 1).some(({ reviewer }) => reviewer === item.reviewer));
}

// The owner is asked when a doubt is open and two reviewers (one on a small repair) raised one. The key names every doubt raised, not the head or
// what is still open, so the answer holds until there is a new doubt. The advice is why the lead would merge all the same.
// The question and the advice each start with one short sentence: the check-in shows only that (workflow_clients/plain_sentence.py).
export function fitsQuestion(record: ReviewRecord, small = false) {
  const { raised } = doubts(record), last = shownDoubts(record);
  if (!last.length || new Set(raised.map(item => item.reviewer)).size < (small ? 1 : 2)) return;
  const others = raised.length - last.length;
  return ownerQuestion(
    fitsKey(record) + raised.map(item => item.id).join("-"),
    (small
      ? "Merge this repair although a reviewer objects? You were not asked before, because the lead called it a small repair. "
      : "Merge this change although a reviewer says it does not fit what you approved? ") +
      last.map(item => "Reviewer " + item.reviewer + " says: " + trimPeriod(item.breaks) + ".").join(" ") +
      (others ? " Other doubts, solved, no longer raised or asked on their own card: " + others + "." : ""),
    "The lead would merge it. The reason: " + last.map(item => record.marks[item.id]?.reason).join(" "),
    "Allow this change to merge as it is",
    "Hold the merge until the reviewer's objection is resolved",
  );
}

// The findings the lead gave this mark, with the reason. Without a mark, the ones nobody marked.
export function withMark({ pr, findings, marks }: ReviewRecord, mark?: Marking) {
  return findings.filter(({ id }) => marks[id]?.mark === mark).map(finding => ({ ...finding, pr, reason: marks[finding.id]?.reason }));
}

// What a reviewer said of a finding, for a list.
export function noted({ serious, already }: Pick<Finding, "serious" | "already">): string {
  return [serious && "serious", already && "already so before"].filter(Boolean).join(", ");
}

const OLD_FAULTS = "Faults from before this change. Give each one to somebody to repair:";

// The declined doubts that their reviewer took back, or said again in a later round.
function solvedDoubts(record: ReviewRecord): Finding[] {
  const answers = record.rounds.flatMap(round => round.reviewers);
  return withMark(record, "declined").filter(item => isDoubt(item) && (answers.findLast(({ name }) => name === item.reviewer)!.fits ||
    item.id !== record.findings.findLast(other => isDoubt(other) && other.reviewer === item.reviewer)!.id));
}

// What the Coordinator reads after the merge: every finding that was not fixed, all serious ones first. Of the solved doubts it reads only how many.
// The owner reads only the serious ones of this change that were declined or that nobody marked. The Coordinator is asked to find somebody for an old one.
export function leftOpen(records: ReviewRecord[], toOwner = false): string[] {
  const titles: [string, Marking?][] = [["Findings left as they are:", "declined"], ["Findings for a follow-up:", "follow-up"], ["Findings nobody marked:"]];
  const solved = records.map(record => ({ pr: record.pr, ids: solvedDoubts(record).map(({ id }) => id) }));
  return [...titles.flatMap(([title, mark]) => records.flatMap((record, i) => withMark(record, mark).filter(({ id }) => !solved[i].ids.includes(id)))
    .map(finding => ({ ...finding, mark, title: finding.serious && finding.already && mark !== "declined" ? OLD_FAULTS : title })))
    .filter(({ serious, already, mark }) => !toOwner || (serious && !already && mark !== "follow-up"))
    .toSorted((a, b) => Number(b.serious) - Number(a.serious))
    .flatMap(({ title, pr, serious, already, breaks, reason }, i, all) => [...(all[i - 1]?.title === title ? [] : [title]),
      "#" + pr + (serious || already ? " (" + noted({ serious, already }) + ")" : "") + ": " + breaks + (reason ? " (" + reason + ")" : "")]),
    ...(toOwner ? [] : solved.filter(({ ids }) => ids.length).map(({ pr, ids }) => "#" + pr + ": " + ids.length + " solved doubt" + (ids.length > 1 ? "s" : "") +
      " about the fit left out. Read with: change settle " + pr))];
}

// Antigravity reports the selected effort as a suffix on Gemini model IDs.
export function matchesExecution(model: string, executed: string): boolean {
  return !!executed && (model === executed ||
    (model.startsWith("gemini-") && model === executed.replace(/-(low|medium|high|xhigh)$/, "")));
}

export type CirclesFinding = { where: string; breaks: string };
export type CirclesDecision =
  | { kind: "progress"; reason: string }
  | { kind: "churn"; source: "links"; reason: string; links: string[] }
  | { kind: "check-model"; rounds: CirclesFinding[][] };

export function circles(record: ReviewRecord, reviewers?: Seat[]): CirclesDecision | null {
  const latestRaw = record.rounds.at(-1);
  if (!latestRaw || !latestRaw.reviewers.some(({ kind }) => kind !== "unchanged")) return null;
  const isComplete = (round: Round, isLatest: boolean): boolean => {
    if (round.required?.length) return round.required.every(seat => !!finished(round, seat));
    if (round.look) return false;
    if (isLatest) {
      return reviewers?.length
        ? reviewers.every(seat => !!finished(round, seat))
        : round.reviewers.length > 0 && round.reviewers.every(r => !r.skipped.length);
    }
    return round.reviewers.length > 0 && round.reviewers.every(r => !r.skipped.length) && (!reviewers?.length || round.reviewers.length >= reviewers.length);
  };
  const readRounds: { round: number; complete: boolean; findings: Finding[] }[] = [];
  record.rounds.forEach((round, i) => {
    if (!round.reviewers.some(({ kind }) => kind !== "unchanged")) return;
    const number = i + 1;
    readRounds.push({
      round: number,
      complete: isComplete(round, i === record.rounds.length - 1),
      findings: record.findings.filter(f => f.round === number && needsAnswer(f, record.marks[f.id])),
    });
  });
  if (readRounds.length < 2) return null;
  const latest = readRounds.at(-1)!;
  if (latestRaw.look && !latest.findings.length) return null;
  const lastClean = readRounds.findLastIndex(r => !record.rounds[r.round - 1].look && r.complete && r.findings.length === 0);
  if (lastClean === readRounds.length - 1) return { kind: "progress", reason: "no stopping findings" };
  const episode = lastClean >= 0 ? readRounds.slice(lastClean + 1) : readRounds;
  const episodeStart = episode[0]!.round;

  const priorFixed = record.findings.filter(parent => {
    const mark = record.marks[parent.id];
    return parent.round >= episodeStart && parent.round < latest.round && mark?.mark === "fixed" && mark.round < latest.round;
  });
  const linkedIds: string[] = [];
  for (const f of latest.findings) {
    for (const parent of priorFixed) {
      if (refersTo(f, parent)) linkedIds.push(parent.id);
    }
  }
  if (linkedIds.length) {
    const links = [...new Set(linkedIds)];
    return {
      kind: "churn",
      source: "links",
      reason: "reviewer linked unfixed " + links.join(", "),
      links,
    };
  }
  if (!latest.complete) return null;
  const failingEpisode = episode.filter(r => r.findings.length > 0);
  if (failingEpisode.length < 2) return { kind: "progress", reason: "first failing round after a clean round" };
  return {
    kind: "check-model",
    rounds: failingEpisode.map(r => r.findings.map(({ where, breaks }) => ({ where, breaks }))),
  };
}

export type CirclesSourceCounts = { total: number; right: number; wrong: number; ungraded: number };
export type CirclesCountsSummary = {
  total: number;
  graded: number;
  right: number;
  wrong: number;
  ungraded: number;
  reasons: Record<string, { grade: "right" | "wrong"; reason: string }>;
  bySource: Record<"links" | "model" | "unknown", CirclesSourceCounts>;
};

export function summarizeCirclesAlerts(rows: Record<string, unknown>[]): CirclesCountsSummary {
  const alerts = new Map<string, { source: "links" | "model" | "unknown"; grade?: "right" | "wrong"; reason?: string }>();
  const reasons: CirclesCountsSummary["reasons"] = {};
  const normSource = (v: unknown): "links" | "model" | "unknown" => (v === "links" || v === "model" ? v : "unknown");
  for (const row of rows) {
    const isAlert = row.action === "review" && row.stage === "circles" && row.outcome === "churn";
    const isGrade = row.action === "circles-grade" && (row.outcome === "right" || row.outcome === "wrong");
    if (!isAlert && !isGrade) continue;
    const repo = typeof row.repo === "string" ? row.repo : "";
    const pr = typeof row.pr === "number" ? row.pr : Number.NaN;
    const round = typeof row.round === "number" ? row.round : Number.NaN;
    if (!repo || !Number.isInteger(pr) || !Number.isInteger(round)) continue;
    const key = `${repo}#${pr}@${round}`;
    const existing = alerts.get(key);
    if (isAlert) {
      alerts.set(key, { ...existing, source: normSource(row.source) });
    } else {
      alerts.set(key, { source: existing?.source ?? normSource(row.source), grade: row.outcome as "right" | "wrong",
        reason: typeof row.reason === "string" ? row.reason : "" });
    }
  }
  const empty = (): CirclesSourceCounts => ({ total: 0, right: 0, wrong: 0, ungraded: 0 });
  const bySource: Record<"links" | "model" | "unknown", CirclesSourceCounts> = { links: empty(), model: empty(), unknown: empty() };
  let total = 0, graded = 0, right = 0, wrong = 0;
  for (const [key, item] of alerts) {
    if (item.grade && item.reason) reasons[key] = { grade: item.grade, reason: item.reason };
    total += 1;
    bySource[item.source].total += 1;
    if (item.grade === "right") {
      graded += 1; right += 1; bySource[item.source].right += 1;
    } else if (item.grade === "wrong") {
      graded += 1; wrong += 1; bySource[item.source].wrong += 1;
    } else {
      bySource[item.source].ungraded += 1;
    }
  }
  return { total, graded, right, wrong, ungraded: total - graded, reasons, bySource };
}
