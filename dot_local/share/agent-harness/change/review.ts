import { createHash } from "node:crypto";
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
  decisionIds?: Set<string>;
  pathLineExists?: (filePath: string, line: number) => boolean;
};

// Bump whenever ledgerPrompt instructions or output requirements change so
// cached passing ledgers produced under an older prompt are invalidated.
export function ledgerPromptVersion(): string {
  return "1";
}

export function sha256Hex(text: string): string {
  return createHash("sha256").update(text, "utf8").digest("hex");
}

export function flagsDigest(flags: Flag[]): string {
  const canonical = flags.map(flag => ({ id: flag.id, hunks: [...flag.hunks] }));
  return sha256Hex(JSON.stringify(canonical));
}

export function sameFlags(a: unknown, b: Flag[]): boolean {
  if (!Array.isArray(a) || a.length !== b.length) return false;
  return a.every((item, i) => {
    const f = item as Flag;
    return f && typeof f === "object" && f.id === b[i].id &&
      Array.isArray(f.hunks) && f.hunks.length === b[i].hunks.length &&
      f.hunks.every((h, j) => h === b[i].hunks[j]);
  });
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

export function extractCitedPaths(rulings: AdjudicationRuling[]): string[] {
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

export function classifyEvidence(raw: string, ctx: AdjudicationEvidenceContext): "hunk" | "path-line" | "obligation" | "decision" | null {
  const ref = raw.trim();
  if (!ref) return null;
  if (HUNK_ID_RE.test(ref)) return ctx.hunkIds.has(ref) ? "hunk" : null;
  if (ctx.obligationKeys.has(ref)) return "obligation";
  if (ctx.decisionIds?.has(ref)) return "decision";
  const parsed = parsePathLine(ref);
  if (parsed && ctx.pathLineExists && ctx.pathLineExists(parsed.filePath, parsed.start) && ctx.pathLineExists(parsed.filePath, parsed.end)) {
    return "path-line";
  }
  return null;
}

export function validateAdjudication(
  findings: Finding[],
  adjudication: Adjudication,
  ctx: AdjudicationEvidenceContext,
): void {
  if (!Array.isArray(findings) || !findings.length) {
    throw Error("Expected at least one finding to adjudicate");
  }
  if (!adjudication || typeof adjudication !== "object" || !Array.isArray(adjudication.rulings) ||
      typeof adjudication.question !== "string" || typeof adjudication.recommendation !== "string") {
    throw Error("Expected structured adjudication with rulings, question and recommendation");
  }
  const byId = new Map(findings.map(f => [f.id, f]));
  const pending = new Set(byId.keys());
  let hasUnsure = false;
  for (const ruling of adjudication.rulings) {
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
      const kinds: Array<{ ref: string; kind: "hunk" | "path-line" | "obligation" | "decision" }> = [];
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
  if (hasUnsure) {
    if (!adjudication.question.trim() || !adjudication.recommendation.trim()) {
      throw Error("Adjudication with unsure rulings requires nonblank question and recommendation");
    }
  } else if (adjudication.question !== "" || adjudication.recommendation !== "") {
    throw Error("Adjudication without unsure rulings must leave question and recommendation empty");
  }
}

export function deriveAdjudicationOutcome(adjudication: Adjudication): {
  outcome: "dismiss" | "fix" | "unsure" | "fix-and-unsure";
  fixes: AdjudicationRuling[];
  unsures: AdjudicationRuling[];
  dismissed: AdjudicationRuling[];
} {
  const fixes = adjudication.rulings.filter(r => r.disposition === "fix");
  const unsures = adjudication.rulings.filter(r => r.disposition === "unsure");
  const dismissed = adjudication.rulings.filter(r => r.disposition === "dismiss");
  const outcome = fixes.length && unsures.length ? "fix-and-unsure"
    : unsures.length ? "unsure"
    : fixes.length ? "fix"
    : "dismiss";
  return { outcome, fixes, unsures, dismissed };
}
