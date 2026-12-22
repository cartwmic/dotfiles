import type { Intent } from "./intent.ts";
import type { Hunk } from "./units.ts";

export type Row = { key: string; hunks: string[]; reason: string; verdict: "pass" | "fail" };
export type Flag = { id: string; hunks: string[] };
export type Ruling = { id: string; ruling: "confirmed-new" | "duplicate" | "dismissed"; reason: string };
export type FindingKind = "row" | "flag" | "compose";
export type Finding = {
  id: string;
  scope: string;
  reviewer: string;
  model: string;
  executedModel: string;
  kind: FindingKind;
  key: string;
  reason: string;
  hunks: string[];
};
export type AdjudicationDisposition = "fix" | "dismiss" | "unsure";
export type AdjudicationRuling = {
  id: string;
  reviewer: string;
  key: string;
  disposition: AdjudicationDisposition;
  reason: string;
  evidence: string[];
};
export type Adjudication = {
  rulings: AdjudicationRuling[];
  question: string;
  recommendation: string;
};
export type AdjudicationEvidenceContext = {
  hunkIds: Set<string>;
  obligationKeys: Set<string>;
  pathLineExists?: (filePath: string, line: number) => boolean;
};
export type DerivedAdjudication = {
  outcome: "dismiss" | "fix" | "unsure" | "fix-and-unsure";
  fixes: AdjudicationRuling[];
  unsures: AdjudicationRuling[];
  dismissed: AdjudicationRuling[];
};
export type CacheExpected = {
  repo: string;
  pr: number;
  intent: Intent & { sha256: string };
  units: Hunk[];
  builder: string;
  model: string;
  bar: string;
  principlesSha256: string;
  promptVersion: string;
  flags: Flag[];
  diff: string;
};
export type CacheCheckResult =
  | { hit: true; reason: "all-inputs-match"; executedModel: string; rows: Row[]; rulings: Ruling[] }
  | { hit: false; reason: string };

// Bump whenever ledgerPrompt instructions or output requirements change so
// cached passing ledgers produced under an older prompt are invalidated.
export function ledgerPromptVersion(): string {
  return "1";
}

export function canonicalFlags(flags: Flag[]): string {
  return JSON.stringify(flags.map(flag => ({ id: flag.id, hunks: [...flag.hunks] })));
}

export function obligationKeysFor(intents: Intent[]): Set<string> {
  const keys = new Set<string>();
  for (const intent of intents) {
    for (const key of requiredRows(intent)) {
      if (key !== "extras") keys.add(key);
    }
  }
  return keys;
}

export function requiredRows(intent: Intent): string[] {
  return [
    ...intent.lines.map((_, i) => "intent-" + (i + 1)),
    ...intent.exclusions.map((_, i) => "exclusion-" + (i + 1)),
    "extras",
    ...Array.from({ length: 16 }, (_, i) => "principle-" + (i + 1)),
  ];
}

// Antigravity reports the selected effort as a suffix on Gemini model IDs.
export function matchesExecution(model: string, executed: string): boolean {
  return !!executed && (model === executed ||
    (model.startsWith("gemini-") && model === executed.replace(/-(low|medium|high|xhigh)$/, "")));
}

function consume(pending: Set<string>, key: string) {
  if (!pending.delete(key)) throw Error("Unknown or duplicate review row " + key);
}

function complete(pending: Set<string>, kind: string) {
  if (pending.size) throw Error("Missing " + kind + " " + [...pending].join(", "));
}

// Validate structure even for a failed review. A failing verdict is never
// treated as a missing ledger.
export function validateLedger(intent: Intent, units: Hunk[], rows: Row[]): string[] {
  const pending = new Set(requiredRows(intent));
  const known = new Set(units.map(h => h.id));
  const uncovered = new Set(known);
  const failed: string[] = [];
  if (!Array.isArray(rows) || !known.size) throw Error("Expected ledger and hunks");
  for (const row of rows) {
    consume(pending, row.key);
    if (!Array.isArray(row.hunks) || typeof row.reason !== "string" || (!row.hunks.length && !row.reason.trim())) {
      throw Error("Cite a hunk or give a reason for " + row.key);
    }
    for (const id of row.hunks) {
      if (!known.has(id)) throw Error("Unknown hunk " + id);
      uncovered.delete(id);
    }
    if (!["pass", "fail"].includes(row.verdict)) throw Error("Missing verdict " + row.key);
    if (row.verdict === "fail") failed.push(row.key);
  }
  complete(pending, "row");
  complete(uncovered, "hunk");
  return failed;
}

export function validateRulings(flags: Flag[], rulings: Ruling[]): void {
  if (!Array.isArray(rulings)) throw Error("Expected flag rulings array");
  const pending = new Set(flags.map(flag => flag.id));
  for (const { id, ruling, reason } of rulings) {
    consume(pending, id);
    if (!["confirmed-new", "duplicate", "dismissed"].includes(ruling) || typeof reason !== "string" || !reason.trim()) {
      throw Error("Give a ruling and reason for " + id);
    }
  }
  complete(pending, "ruling");
}

export function findingId(scope: string, reviewer: string, kind: FindingKind, key: string): string {
  return scope + "/" + reviewer + "/" + kind + "/" + key;
}

const PATH_LINE_RE = /^([A-Za-z0-9._/@-]+):([1-9]\d*)(?:-([1-9]\d*))?$/;
const HUNK_ID_RE = /^H[1-9]\d*$/;

function isSafeRepoPath(filePath: string): boolean {
  if (!filePath || filePath.startsWith("/") || filePath.startsWith("-") || filePath.includes("//")) return false;
  if (filePath.includes("\0") || filePath.includes("\\")) return false;
  const segments = filePath.split("/");
  return segments.every(seg => seg.length > 0 && seg !== "." && seg !== "..");
}

function parsePathLine(ref: string): { filePath: string; start: number; end: number } | null {
  const match = PATH_LINE_RE.exec(ref);
  if (!match) return null;
  const filePath = match[1];
  if (!isSafeRepoPath(filePath)) return null;
  const start = Number(match[2]);
  const end = match[3] ? Number(match[3]) : start;
  if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start <= 0 || end < start) return null;
  return { filePath, start, end };
}

export function extractCitedPaths(rulings: unknown): string[] {
  const paths = new Set<string>();
  if (!Array.isArray(rulings)) return [];
  for (const ruling of rulings) {
    if (!Array.isArray(ruling?.evidence)) continue;
    for (const raw of ruling.evidence) {
      if (typeof raw !== "string") continue;
      const parsed = parsePathLine(raw.trim());
      if (parsed) paths.add(parsed.filePath);
    }
  }
  return [...paths];
}

export function checkCacheEntry(saved: unknown, expected: CacheExpected, sameDiffFn: (a: Uint8Array, b: Uint8Array) => boolean,
                                toBytes: (s: string) => Uint8Array): CacheCheckResult {
  if (!saved || typeof saved !== "object" || Array.isArray(saved)) return { hit: false, reason: "malformed" };
  const s = saved as Record<string, unknown>;
  if (s.promptVersion === undefined || s.principlesSha256 === undefined ||
      !Array.isArray(s.flags) || !Array.isArray(s.rulings)) {
    return { hit: false, reason: "legacy-missing-fields" };
  }
  if (s.repo !== expected.repo) return { hit: false, reason: "repo" };
  if (s.pr !== expected.pr) return { hit: false, reason: "pr" };
  if (s.intentSha256 !== expected.intent.sha256) return { hit: false, reason: "intent" };
  if (s.builder !== expected.builder) return { hit: false, reason: "builder" };
  if (s.model !== expected.model) return { hit: false, reason: "model" };
  if (typeof s.executedModel !== "string" || !matchesExecution(expected.model, s.executedModel)) {
    return { hit: false, reason: "executed-model" };
  }
  if (s.bar !== expected.bar) return { hit: false, reason: "bar" };
  if (s.principlesSha256 !== expected.principlesSha256) return { hit: false, reason: "principles" };
  if (s.promptVersion !== expected.promptVersion) return { hit: false, reason: "prompt-version" };
  try {
    if (canonicalFlags(s.flags as Flag[]) !== canonicalFlags(expected.flags)) return { hit: false, reason: "flags" };
  } catch { return { hit: false, reason: "flags" }; }
  if (typeof s.diff !== "string" || !sameDiffFn(toBytes(s.diff), toBytes(expected.diff))) {
    return { hit: false, reason: "diff" };
  }
  try {
    if (validateLedger(expected.intent, expected.units, s.rows as Row[]).length) return { hit: false, reason: "ledger-failed" };
    validateRulings(expected.flags, s.rulings as Ruling[]);
    if ((s.rulings as Ruling[]).some(item => item.ruling === "confirmed-new")) return { hit: false, reason: "flag-failed" };
  } catch { return { hit: false, reason: "invalid-saved-evidence" }; }
  return { hit: true, reason: "all-inputs-match", executedModel: s.executedModel, rows: s.rows as Row[], rulings: s.rulings as Ruling[] };
}

export function classifyEvidence(raw: string, ctx: AdjudicationEvidenceContext): "hunk" | "path-line" | "obligation" | null {
  const ref = raw.trim();
  if (!ref) return null;
  if (HUNK_ID_RE.test(ref)) return ctx.hunkIds.has(ref) ? "hunk" : null;
  if (ctx.obligationKeys.has(ref)) return "obligation";
  const parsed = parsePathLine(ref);
  if (parsed && ctx.pathLineExists && ctx.pathLineExists(parsed.filePath, parsed.start) && ctx.pathLineExists(parsed.filePath, parsed.end)) {
    return "path-line";
  }
  return null;
}

export function validateAdjudication(
  findings: Finding[],
  adjudication: unknown,
  ctx: AdjudicationEvidenceContext,
): Adjudication {
  if (!Array.isArray(findings) || !findings.length) {
    throw Error("Expected at least one finding to adjudicate");
  }
  const adj = adjudication as Record<string, unknown> | null;
  if (!adj || typeof adj !== "object" || !Array.isArray(adj.rulings) ||
      typeof adj.question !== "string" || typeof adj.recommendation !== "string") {
    throw Error("Expected structured adjudication with rulings, question and recommendation");
  }
  const byId = new Map<string, Finding>();
  for (const finding of findings) {
    if (byId.has(finding.id)) throw Error("Duplicate finding id " + finding.id);
    byId.set(finding.id, finding);
  }
  const pending = new Set(byId.keys());
  let hasUnsure = false;
  for (const ruling of adj.rulings as AdjudicationRuling[]) {
    if (!ruling || typeof ruling !== "object" || typeof ruling.id !== "string") {
      throw Error("Expected adjudication ruling object with id");
    }
    if (!pending.delete(ruling.id)) {
      throw Error("Unknown or duplicate adjudication ruling " + ruling.id);
    }
    const finding = byId.get(ruling.id)!;
    if (ruling.reviewer !== finding.reviewer || ruling.key !== finding.key) {
      throw Error("Adjudication ruling reviewer or key mismatch for " + ruling.id);
    }
    if (!["fix", "dismiss", "unsure"].includes(ruling.disposition)) {
      throw Error("Invalid adjudication disposition for " + ruling.id);
    }
    if (typeof ruling.reason !== "string" || !ruling.reason.trim()) {
      throw Error("Give a nonblank reason for adjudication ruling " + ruling.id);
    }
    if (!Array.isArray(ruling.evidence)) {
      throw Error("Expected evidence array for adjudication ruling " + ruling.id);
    }
    for (const entry of ruling.evidence) {
      if (typeof entry !== "string" || !entry.trim()) {
        throw Error("Expected nonblank evidence string for adjudication ruling " + ruling.id);
      }
    }
    if (ruling.disposition === "unsure") hasUnsure = true;
    if (ruling.disposition === "dismiss") {
      if (!ruling.evidence.length) {
        throw Error("Dismissal for " + ruling.id + " requires at least one pinned evidence reference");
      }
      const kinds: Array<{ ref: string; kind: "hunk" | "path-line" | "obligation" }> = [];
      for (const entry of ruling.evidence) {
        const ref = entry.trim();
        const kind = classifyEvidence(ref, ctx);
        if (!kind) {
          throw Error("Invalid dismissal evidence for " + ruling.id + ": " + ref);
        }
        kinds.push({ ref, kind });
      }
      if (finding.kind === "row" && (finding.key.startsWith("intent-") || finding.key.startsWith("exclusion-"))) {
        const hasExactKey = kinds.some(k => k.kind === "obligation" && k.ref === finding.key);
        const hasCodeRef = kinds.some(k => k.kind === "hunk" || k.kind === "path-line");
        if (!hasExactKey || !hasCodeRef) {
          throw Error("Dismissal of " + finding.key + " (" + ruling.id + ") requires both " + finding.key + " and a hunk or pinned path:line proving the claim false");
        }
      }
    }
  }
  complete(pending, "adjudication ruling");
  const question = adj.question as string;
  const recommendation = adj.recommendation as string;
  if (hasUnsure) {
    if (!question.trim() || !recommendation.trim()) {
      throw Error("Adjudication with unsure rulings requires nonblank question and recommendation");
    }
  } else if (question !== "" || recommendation !== "") {
    throw Error("Adjudication without unsure rulings must leave question and recommendation empty");
  }
  return { rulings: adj.rulings as AdjudicationRuling[], question, recommendation };
}

export function deriveAdjudicationOutcome(adjudication: Adjudication): DerivedAdjudication {
  const fixes = adjudication.rulings.filter(r => r.disposition === "fix");
  const unsures = adjudication.rulings.filter(r => r.disposition === "unsure");
  const dismissed = adjudication.rulings.filter(r => r.disposition === "dismiss");
  const outcome = fixes.length && unsures.length ? "fix-and-unsure"
    : unsures.length ? "unsure"
    : fixes.length ? "fix"
    : "dismiss";
  return { outcome, fixes, unsures, dismissed };
}

// ---- The review record: who reviewed which head, what they found and what the lead did about it.
// Pure. workflow_clients/land-io.ts stores it and CONTRACT.md describes it.
export type Marking = "fixed" | "declined" | "follow-up";
// `round` is the number of rounds there were when the lead marked it. A fix needs a later round.
export type Mark = { mark: Marking; reason: string; at: string; round: number; card: string };
export type ReviewFinding = {
  id: string; round: number; reviewer: string; key: string; where: string; breaks: string; serious: boolean;
};
export type Reviewed = {
  name: string; model: string; executedModel: string; kind: "full" | "fixes" | "unchanged";
  covered: string[]; fits: boolean; fitsReason: string;
};
export type Round = { head: string; fork: string; intent: string; run: string; reviewers: Reviewed[] };
export type ReviewRecord = {
  repo: string; pr: number; rounds: Round[]; findings: ReviewFinding[]; marks: Record<string, Mark>;
};
export type Seat = { name: string; model: string };

export function lineKeys(intent: Intent): string[] {
  return [
    ...intent.lines.map((_, i) => "line-" + (i + 1)),
    ...intent.exclusions.map((_, i) => "exclusion-" + (i + 1)),
    ...Array.from({ length: 16 }, (_, i) => "principle-" + (i + 1)),
  ];
}

export function finished(round: Round, seat: Seat): Reviewed | undefined {
  return round.reviewers.find(item => item.name === seat.name && item.model === seat.model);
}

// Fixes marked since round `from` and before round `to`.
function fixesBetween(record: ReviewRecord, from: number, to: number): ReviewFinding[] {
  return record.findings.filter(({ id }) => {
    const mark = record.marks[id];
    return mark?.mark === "fixed" && mark.round >= from && mark.round < to;
  });
}

// Stay in the last round when it is for this head and intent and no fix is waiting for a recheck.
export function newRound(record: ReviewRecord, at: { head: string; fork: string; intent: string; run: string }): ReviewRecord {
  const last = record.rounds.at(-1);
  if (last?.head === at.head && last.intent === at.intent && !fixesBetween(record, record.rounds.length, Infinity).length) return record;
  return { ...record, rounds: [...record.rounds, { ...at, reviewers: [] }] };
}

// What one reviewer still has to read in the last round. `since` is the last round it finished under this
// intent. With none it reads the whole change, so a reviewer that never finished cannot skip to the fixes.
export function assignment(record: ReviewRecord, seat: Seat): { since?: Round; before?: Reviewed; fixed: ReviewFinding[] } {
  const count = record.rounds.length;
  const index = record.rounds.slice(0, -1).findLastIndex(round => round.intent === record.rounds[count - 1].intent && !!finished(round, seat));
  const since = record.rounds[index];
  return { since, before: since && finished(since, seat), fixed: fixesBetween(record, index + 1, count) };
}

export function addReview(record: ReviewRecord, number: number, result: Reviewed, found: Omit<ReviewFinding, "id" | "round" | "reviewer">[]): ReviewRecord {
  const round = record.rounds[number - 1];
  if (finished(round, result)) return record;
  const start = record.findings.filter(item => item.round === number && item.reviewer === result.name).length;
  return {
    ...record,
    rounds: record.rounds.with(number - 1, { ...round, reviewers: [...round.reviewers.filter(item => item.name !== result.name), result] }),
    findings: [...record.findings, ...found.map((item, i) => ({
      id: [number, result.name, start + i + 1].join("-"), round: number, reviewer: result.name, ...item,
    }))],
  };
}

export function addMark(record: ReviewRecord, id: string, mark: Omit<Mark, "round">): ReviewRecord {
  if (!record.findings.some(item => item.id === id)) throw Error("No finding " + id);
  if (!["fixed", "declined", "follow-up"].includes(mark.mark)) throw Error("Mark " + id + " fixed, declined or follow-up");
  if (mark.mark !== "fixed" && !mark.reason.trim()) throw Error("Give a reason to mark " + id + " " + mark.mark);
  return { ...record, marks: { ...record.marks, [id]: { ...mark, round: record.rounds.length } } };
}

// Every reason the review is not complete for this head. What the reviewers thought of the work is not one.
export function openReasons(record: ReviewRecord | null, head: string, intent: string, reviewers: Seat[]): string[] {
  const last = record?.rounds.at(-1);
  if (!record || !last) return ["there is no review"];
  const reasons: string[] = [];
  if (last.head !== head) reasons.push("the last review is for " + last.head.slice(0, 9) + ", not " + head.slice(0, 9));
  if (last.intent !== intent) reasons.push("the last review is for an earlier approved text");
  for (const seat of reviewers) if (!finished(last, seat)) reasons.push(seat.name + " has not finished");
  for (const { id } of record.findings) {
    const mark = record.marks[id];
    if (!mark) reasons.push(id + " is not marked");
    else if (mark.mark !== "fixed" && !mark.reason.trim()) reasons.push(id + " is " + mark.mark + " without a reason");
    else if (mark.mark === "fixed" && mark.round >= record.rounds.length) reasons.push(id + " is marked fixed but not rechecked");
  }
  return reasons;
}

function ownerQuestion(key: string, decision: string, recommendation: string) {
  return { key, decision: decision.replace(/\s+/g, " "), recommendation, choices: ["approve", "reject"] };
}

export function markQuestion(record: ReviewRecord, id: string, mark: Pick<Mark, "mark" | "reason" | "at">) {
  const finding = record.findings.find(item => item.id === id)!;
  return ownerQuestion(["land-finding", record.repo + "#" + record.pr, id, mark.at].join("-"),
    "Merge " + record.repo + "#" + record.pr + " with this risk " + (mark.mark === "declined" ? "left as it is" : "left for a follow-up") +
      "? The reviewer says: " + finding.breaks + " The lead says: " + mark.reason,
    "Approve only if you accept this risk.");
}

export function misfits(record: ReviewRecord): Reviewed[] {
  return record.rounds.at(-1)!.reviewers.filter(item => !item.fits);
}

export function fitsQuestion(record: ReviewRecord) {
  const { head, intent } = record.rounds.at(-1)!;
  const target = record.repo + "#" + record.pr + "@" + head;
  return ownerQuestion("land-fits-" + intent + "-" + target,
    "Merge " + target + " although a reviewer says it does not fit what you approved? " +
      misfits(record).map(item => item.name + ": " + item.fitsReason).join(" "),
    "Approve only if this is still the work you want.");
}

export function leftOpen(record: ReviewRecord, mark: Marking): string[] {
  return record.findings.filter(({ id }) => record.marks[id]?.mark === mark)
    .map(({ id, breaks }) => "#" + record.pr + ": " + breaks + " (" + record.marks[id].reason + ")");
}
