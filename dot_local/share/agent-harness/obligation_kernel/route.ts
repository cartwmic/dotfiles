import type { Row, Target } from "./kernel.ts";

// Pure blind-review routing. No I/O, no clock, no environment, no randomness, no rule ids.
// A route says which blind review a judgment needs. It never says a review ran or passed.

export type Bar = "personal" | "shared";
export type Family = "gemini" | "claude" | "any";
export const STATES = ["clear", "flagged", "uncertain", "low-margin", "missing", "timed-out", "errored", "unusable"] as const;
export type ScreenState = (typeof STATES)[number];
export type Screened = { state: ScreenState; reason: string | null };
export type ScreenSource = { kind: "omitted" } | { kind: "unusable"; reason: string } | { kind: "parsed"; value: unknown };
export type ScreenReport = {
  states: Map<string, Screened>;
  malformed: number[];
  unmatched: { index: number; id: string }[];
  extra_keys: number;
};
export type PacketInput = { row: Row; text: string; target: Target; diff: string; diffSha256: string };
export type Fault = { field: string; reason: string; index: number };
export type Diff = { text: string | null; sha: string | null; incomplete: string | null };

// One slot per entry. Personal needs one any-family review; shared needs Gemini, then Claude.
export const FAMILY: Record<Bar, Family[]> = { personal: ["any"], shared: ["gemini", "claude"] };
export const KINDS = ["static", "observe", "judge", "owner"];
export const HEX_RE = /^[0-9a-f]{64}$/;
const ID_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
const RESERVED_RE = /^(con|nul|prn|aux|com[1-9]|lpt[1-9])$/;
const KNOWN_KEYS = ["judgment_id", "status", "flag", "uncertain", "low_margin"];
const QUESTION = "Does the change meet the requirement text? Cite file and line for each finding.";

export function isRec(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

// Local row checks, first failure only. They run before validateContract, so a bad id never reaches a validator message.
export function rowFault(value: unknown): Fault | null {
  const list: unknown[] = isRec(value) && Array.isArray(value.rows) ? value.rows : [];
  for (let index = 0; index < list.length; index = index + 1) {
    const r = list[index];
    if (!isRec(r)) continue;
    const p: Record<string, unknown> = isRec(r.proof) ? r.proof : {};
    const fail = (field: string, reason: string): Fault => ({ field, reason, index });
    if (typeof r.id !== "string" || !ID_RE.test(r.id)) return fail("rows.id", "bad-format");
    if (RESERVED_RE.test(r.id.toLowerCase())) return fail("rows.id", "reserved-name");
    if (typeof r.text_sha256 !== "string" || !HEX_RE.test(r.text_sha256)) return fail("rows.text_sha256", "bad-format");
    if (typeof p.kind !== "string" || KINDS.indexOf(p.kind) < 0) return fail("rows.proof.kind", "bad-kind");
    // Every slot lists all peers. Refuse oversized requests before allocating this quadratic output.
    const m = p.min_producers;
    if (m !== undefined && (typeof m !== "number" || !Number.isInteger(m) || m < 1 || m > 256)) return fail("rows.min_producers", "bad-value");
  }
  return null;
}

// Evidence is counted, never copied. Unmatched and malformed items are returned by index, in index order.
export function countEvidence(items: unknown[], ids: Set<string>) {
  const notes: { kind: "unmatched-evidence" | "malformed-evidence"; index: number }[] = [];
  let matched = 0;
  items.forEach((item, index) => {
    if (!isRec(item) || typeof item.row !== "string" || typeof item.kind !== "string" || KINDS.indexOf(item.kind) < 0) {
      notes.push({ kind: "malformed-evidence", index });
    } else if (ids.has(item.row)) {
      matched += 1;
    } else {
      notes.push({ kind: "unmatched-evidence", index });
    }
  });
  const count = (kind: string): number => notes.filter((n) => n.kind === kind).length;
  return { matched, notes, unmatched: count("unmatched-evidence"), malformed: count("malformed-evidence") };
}

// Slots for one judgment: the bar's table, or the row's own count when that is higher.
// Routes are private. Only the referenced blind packet may go to a reviewer.
export function routesFor(row: Row, bar: Bar, screen: Screened, packet: string | null, reasons: string[]) {
  const n = Math.max(FAMILY[bar].length, row.proof.min_producers ?? 1);
  const slots = Array.from({ length: n }, (_, i) => i + 1);
  return slots.map((slot) => ({
    judgment_id: row.id,
    slot,
    family: FAMILY[bar][slot - 1] ?? "any",
    distinct_from: slots.filter((other) => other !== slot),
    required: true,
    screen_state: screen.state,
    packet,
    status: reasons.length === 0 ? "routed-ready" : "routed-incomplete",
    reasons: reasons.slice(),
  }));
}

// One judgment: why it cannot be packeted yet, its packet when it can, and its routes. Pure; hashing is in the command.
export function judgment(row: Row, bar: Bar, shot: Screened, text: string | undefined, target: Target, diff: Diff) {
  const why = [diff.incomplete, text === undefined ? "text-missing" : null].filter((w): w is string => w !== null);
  const built = why.length === 0 && text !== undefined && diff.text !== null && diff.sha !== null
    ? { file: "blind/" + row.id + ".json", body: packet({ row, text, target, diff: diff.text, diffSha256: diff.sha }) }
    : null;
  return { why, built, routes: routesFor(row, bar, shot, built?.file ?? null, why) };
}

function fault(reason: string): Screened {
  return { state: "unusable", reason };
}

// One judgment's state from its only entry. The flags are read here and nowhere else.
function stateOf(e: Record<string, unknown>): Screened {
  const { status, flag, uncertain, low_margin: low } = e;
  if (status === "timed-out" || status === "errored") {
    for (const v of [flag, uncertain, low]) {
      if (v !== undefined && v !== null && typeof v !== "boolean") return fault("bad-field");
    }
    return { state: status, reason: null };
  }
  if (status !== "done") return fault("bad-status");
  for (const v of [flag, uncertain, low]) {
    if (v === undefined) return fault("missing-field");
    if (typeof v !== "boolean") return fault("bad-field");
  }
  if (flag === true) return { state: "flagged", reason: null };
  if (uncertain === true) return { state: "uncertain", reason: null };
  if (low === true) return { state: "low-margin", reason: null };
  return { state: "clear", reason: null };
}

// Screen states for the due judgments. Log-only: no state changes any route.
export function screenReport(src: ScreenSource, due: string[]): ScreenReport {
  const report: ScreenReport = { states: new Map(), malformed: [], unmatched: [], extra_keys: 0 };
  const failAll = (reason: string): ScreenReport => {
    for (const id of due) report.states.set(id, fault(reason));
    return report;
  };
  if (src.kind === "omitted") {
    for (const id of due) report.states.set(id, { state: "missing", reason: "screen-omitted" });
    return report;
  }
  if (src.kind === "unusable") return failAll(src.reason);
  const top = src.value;
  if (!isRec(top)) return failAll("not-object");
  if (top.schema !== 1) return failAll("schema");
  if (typeof top.label !== "string") return failAll("label");
  if (!Array.isArray(top.results)) return failAll("results");
  const dueSet = new Set(due);
  const byId = new Map<string, Record<string, unknown>[]>();
  top.results.forEach((item: unknown, index: number) => {
    if (!isRec(item) || typeof item.judgment_id !== "string") {
      report.malformed.push(index);
      return;
    }
    const id = item.judgment_id;
    report.extra_keys += Object.keys(item).filter((k) => KNOWN_KEYS.indexOf(k) < 0).length;
    if (!dueSet.has(id)) {
      report.unmatched.push({ index, id });
      return;
    }
    const list = byId.get(id) ?? [];
    list.push(item);
    byId.set(id, list);
  });
  for (const id of due) {
    const list = byId.get(id) ?? [];
    if (list.length === 0) report.states.set(id, { state: "missing", reason: "no-entry" });
    else if (list.length > 1) report.states.set(id, fault("duplicate"));
    else report.states.set(id, stateOf(list[0]));
  }
  return report;
}

// The blind packet: only the requirement text and the change. Keys are written in sorted order at every
// level, so equal evidence gives equal bytes. No evidence items, scores, labels, flags, peer answers or screen data.
export function packet(p: PacketInput): string {
  const body = {
    change: {
      base: p.target.base ?? null,
      diff: p.diff,
      diff_sha256: p.diffSha256,
      head: p.target.head,
      tree: p.target.tree ?? null,
    },
    judgment_id: p.row.id,
    question: QUESTION,
    requirement: { text: p.text, text_sha256: p.row.text_sha256 },
    response_shape: {
      citations: [{ file: "string", line: "integer" }],
      finding: ["meets", "does-not-meet", "unsure"],
      judgment_id: "string",
      notes: "string",
    },
    schema: 1,
  };
  return JSON.stringify(body, null, 2) + "\n";
}
