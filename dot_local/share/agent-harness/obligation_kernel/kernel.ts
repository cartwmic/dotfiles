import { createHash } from "node:crypto";

// Pure obligation kernel. No I/O, no clock, no environment. Only evaluate() may
// build a passing verdict: every other path returns unproven or violated.

export type Verdict = "holds" | "unproven" | "violated";
export type ProofKind = "static" | "observe" | "judge" | "owner";
export type Cause =
  | "missing"
  | "skipped"
  | "errored"
  | "stale-tree"
  | "moved-base"
  | "truncated"
  | "invalid-citation"
  | "author-produced"
  | "watched-path-changed";
export type Scope = "standing" | "owner" | "decision";
export type Proof = {
  kind: ProofKind;
  covers?: string[];
  watched?: string[];
  min_producers?: number;
  legacy_review_ok?: boolean;
  allowed_skips?: string[];
  standing_ok?: boolean;
};
export type Row = { id: string; text_sha256: string; source: string; scope: Scope; proof: Proof };
// A ruling is an operational decision Main records. It is text only: it adds no row and never weakens one.
export type Ruling = {
  id: string;
  text: string;
  text_sha256: string;
  scope: "decision";
  by: string;
  created_at: string;
  reason?: string;
  ref?: string;
};
// A waiver is a Michael-only, head-pinned override for one named row. It never clears an off-limits rail.
export type Waiver = {
  row: string;
  head: string;
  reason: string;
  followup: string;
  owner_ref: string;
  author: string;
  utc: string;
};
export type Contract = {
  schema: 1;
  rows: Row[];
  not_rows: { text_sha256: string; source: string; reason: string }[];
  rulings?: Ruling[];
  waivers?: Waiver[];
};
export type Citation = { file: string; line: number };
export type Evidence = {
  row: string;
  kind: ProofKind;
  producer: string;
  head?: string;
  tree?: string;
  base?: string;
  status?: "ok" | "degraded" | "error";
  command?: string;
  command_cut?: boolean;
  exit?: number | null;
  skipped?: number | null;
  skipped_ids?: string[];
  covered?: string[];
  complete?: boolean;
  watched_before?: Record<string, string>;
  watched_after?: Record<string, string>;
  verdict?: "pass" | "fail";
  citations?: Citation[];
  legacy?: boolean;
  owner_ref?: string;
  standing_ref?: string;
};
export type Target = {
  head: string;
  tree: string;
  base: string;
  author: string;
  lines?: Record<string, number>;
};
export type OwnerAnswer = "verified" | "unverified" | "unavailable";
export type OwnerBinding = { verb: "waive"; row: string; head: string };
export interface OwnerSource {
  verify(ref: string, binding?: OwnerBinding): OwnerAnswer;
}
export type StandingBinding = { row: string; head: string; tree: string; base: string };
export interface StandingSource {
  verify(ref: string, binding: StandingBinding): OwnerAnswer;
}
export type ItemResult = { producer: string; status: Verdict; cause?: Cause; detail?: string };
export type RowResult = { row: string; status: Verdict; causes: string[]; items: ItemResult[] };
export type EvalResult = { verdict: Verdict; rows: RowResult[] };
export type FreezeResult = { ok: true; sha256: string } | { ok: false; uncovered: string[] };
export type Delta = {
  op: string;
  author?: string;
  row?: unknown;
  owner_ref?: string;
  proof?: Proof;
  scope?: Scope;
  ruling?: unknown;
  waiver?: unknown;
};
export type AmendReason =
  | "untyped-rewrite"
  | "not-owner"
  | "proof-downgrade"
  | "decision-scope"
  | "duplicate-ruling"
  | "off-limits"
  | "bad-followup"
  | "duplicate-waiver";
export type AmendResult =
  | { ok: true; contract: Contract }
  | { ok: false; reason: AmendReason; detail: string };

type Failure = { status: "unproven" | "violated"; cause?: Cause; detail?: string };

// Fields every kind may carry: each one is read by a check for all kinds.
const COMMON_EVIDENCE = [
  "row", "kind", "producer", "status", "exit", "command_cut", "complete", "head", "tree",
  "base", "covered", "skipped", "skipped_ids",
];
// Kind-specific fields: each one is read only by the check for its own kind.
const EVIDENCE_BY_KIND: Record<ProofKind, string[]> = {
  static: [...COMMON_EVIDENCE, "command"],
  observe: [...COMMON_EVIDENCE, "command", "watched_before", "watched_after"],
  judge: [...COMMON_EVIDENCE, "verdict", "citations", "legacy"],
  owner: [...COMMON_EVIDENCE, "owner_ref", "standing_ref"],
};
const ROW_FIELDS = ["id", "text_sha256", "source", "scope", "proof"];
const PROOF_FIELDS = [
  "kind", "covers", "watched", "min_producers", "legacy_review_ok", "allowed_skips", "standing_ok",
];
const RULING_FIELDS = ["id", "text", "text_sha256", "scope", "by", "created_at", "reason", "ref"];
const WAIVER_FIELDS = ["row", "head", "reason", "followup", "owner_ref", "author", "utc"];

function exactToken(v: unknown): v is string {
  return typeof v === "string" && v !== "" && v.trim() === v;
}

function nonEmptyTrimmed(v: unknown): boolean {
  return typeof v === "string" && v.trim() !== "";
}

export function isValidFollowup(v: unknown): boolean {
  if (typeof v !== "string") return false;
  return /^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/issues\/[1-9][0-9]*$/.test(v) ||
    /^[A-Z][A-Z0-9]*-[1-9][0-9]*$/.test(v);
}

export function isOffLimitsRail(row: string): boolean {
  return /(?:^|[-_.:])(leaked-secret|secret-leak|secrets?)(?:$|[-_.:])/i.test(row) ||
    /(?:^|[-_.:])store[-_]?corrupt(?:$|[-_.:])/i.test(row) ||
    /(?:^|[-_.:])(signed-file|signed-input|signed-mutation|in-place-mutation|mutate-signed)(?:$|[-_.:])/i.test(row);
}

function isWatchedObserveRow(row: Row): boolean {
  return row.proof.kind === "observe" && Array.isArray(row.proof.watched) && row.proof.watched.length > 0;
}

function validWaiverShape(v: unknown): v is Waiver {
  if (typeof v !== "object" || v === null || Array.isArray(v)) return false;
  const w = v as Record<string, unknown>;
  if (hasUnknown(Object.keys(w), WAIVER_FIELDS)) return false;
  return (
    exactToken(w.row) &&
    exactToken(w.head) &&
    nonEmptyTrimmed(w.reason) &&
    isValidFollowup(w.followup) &&
    exactToken(w.owner_ref) &&
    nonEmptyTrimmed(w.author) &&
    nonEmptyTrimmed(w.utc)
  );
}

function hasVerifiedWaiver(c: Contract, row: Row, head: string, items: ItemResult[], owner: OwnerSource): boolean {
  if (isOffLimitsRail(row.id) || isWatchedObserveRow(row)) return false;
  if (items.some((it) => it.cause === "watched-path-changed")) return false;
  if (!Array.isArray(c.waivers)) return false;
  for (const w of c.waivers) {
    if (!validWaiverShape(w)) continue;
    if (w.row !== row.id || w.head !== head) continue;
    if (owner.verify(w.owner_ref, { verb: "waive", row: row.id, head }) === "verified") return true;
  }
  return false;
}

export function ownerNone(): OwnerSource {
  return { verify: () => "unavailable" };
}

export function standingNone(): StandingSource {
  return { verify: () => "unavailable" };
}

export function uniqueRowIds(c: Contract): boolean {
  return new Set(c.rows.map((r) => r.id)).size === c.rows.length;
}

export function contractDigest(c: Contract): string {
  return createHash("sha256").update(JSON.stringify(c)).digest("hex");
}

function unproven(cause: Cause, detail?: string): Failure {
  return { status: "unproven", cause, detail };
}

function hasUnknown(keys: string[], allowed: string[]): boolean {
  return keys.some((k) => allowed.indexOf(k) < 0);
}

function allIn(need: string[], have: string[] | undefined): boolean {
  const got = Array.isArray(have) ? have : [];
  return [...need].every((n) => got.indexOf(n) >= 0);
}

function skipsAllowed(row: Row, ev: Evidence, skips: number): boolean {
  const ids: unknown = ev.skipped_ids === undefined ? [] : ev.skipped_ids;
  if (!Array.isArray(ids)) return false;
  const named = ids.every((id) => typeof id === "string" && id !== "");
  return ids.length === skips && new Set(ids).size === ids.length && named && allIn(ids, row.proof.allowed_skips);
}

// A citation must be an object naming an own file entry of the target line map, with an integer
// line in range. Checked before any lookup, so a null citation never reaches a property read.
function citationOk(c: Citation, t: Target): boolean {
  if (typeof c !== "object" || c === null) return false;
  if (typeof c.file !== "string" || typeof t.lines !== "object" || t.lines === null) return false;
  if (!Object.hasOwn(t.lines, c.file)) return false;
  const count = t.lines[c.file];
  if (typeof count !== "number") return false;
  return Number.isInteger(c.line) && c.line >= 1 && c.line <= count;
}

// Checks in signed order, then the typed-field checks. Returns undefined when the item passes.
function checkItem(
  row: Row,
  ev: Evidence,
  t: Target,
  owner: OwnerSource,
  standing: StandingSource,
  forbidStandingWaiver: boolean,
): Failure | undefined {
  const kind = row.proof.kind;
  const local = kind === "static" || kind === "observe";
  if (typeof ev.producer !== "string" || ev.producer === "" || ev.producer === t.author) {
    return unproven("author-produced");
  }
  if (ev.status !== undefined && ev.status !== "ok") return unproven("errored");
  if (ev.exit !== undefined && ev.exit !== null && ev.exit !== 0) return unproven("errored");
  if (local && (typeof ev.command !== "string" || ev.command === "")) {
    return unproven("missing", "no-command");
  }
  if (ev.command_cut !== undefined && ev.command_cut !== false) return unproven("truncated");
  if (ev.complete !== undefined && ev.complete !== true) return unproven("truncated");
  if (local && ev.tree === undefined) return unproven("missing", "no-tree");
  if (kind === "judge" && ev.head === undefined) return unproven("missing", "no-head");
  if ((ev.tree !== undefined && ev.tree !== t.tree) || (ev.head !== undefined && ev.head !== t.head)) {
    return unproven("stale-tree");
  }
  if (ev.base !== undefined && ev.base !== t.base) return unproven("moved-base");
  if (local && (ev.exit === undefined || ev.exit === null)) return unproven("missing", "no-exit");
  if (local && (ev.skipped === undefined || ev.skipped === null)) {
    return unproven("missing", "no-skip-count");
  }
  const skips = ev.skipped ?? 0;
  if (!Number.isInteger(skips) || skips < 0) return unproven("missing", "no-skip-count");
  if (!skipsAllowed(row, ev, skips)) return unproven("skipped");
  if (row.proof.covers !== undefined && !allIn(row.proof.covers, ev.covered)) {
    return unproven("missing", "not-covered");
  }
  if (kind === "observe") {
    const before = ev.watched_before ?? {};
    const after = ev.watched_after ?? {};
    const watched = row.proof.watched ?? [];
    for (const w of watched) {
      if (typeof before[w] !== "string" || typeof after[w] !== "string") {
        return unproven("missing", "no-digest");
      }
    }
    for (const w of watched) {
      if (before[w] !== after[w]) return unproven("watched-path-changed");
    }
  }
  if (kind === "judge") {
    if (ev.verdict === undefined) return unproven("missing", "no-verdict");
    if (ev.verdict === "fail") return { status: "violated" };
    if (ev.verdict !== "pass") return unproven("missing", "unknown-field");
    const cites = ev.citations ?? [];
    if (!Array.isArray(cites)) return unproven("invalid-citation");
    if (cites.length === 0 && !(ev.legacy === true && row.proof.legacy_review_ok === true)) {
      return unproven("invalid-citation");
    }
    for (const c of cites) {
      if (!citationOk(c, t)) return unproven("invalid-citation");
    }
  }
  if (kind === "owner") {
    if (ev.standing_ref !== undefined) {
      if (ev.owner_ref !== undefined) return unproven("missing", "standing-conflict");
      if (row.proof.standing_ok !== true) return unproven("missing", "standing-disallowed");
      if (forbidStandingWaiver) return unproven("missing", "standing-waiver-forbidden");
      const answer = standing.verify(ev.standing_ref, { row: row.id, head: t.head, tree: t.tree, base: t.base });
      if (answer !== "verified") return unproven("missing", "standing-" + answer);
    } else {
      const answer = owner.verify(ev.owner_ref ?? "");
      if (answer !== "verified") return unproven("missing", "owner-" + answer);
    }
  }
  if (!local && kind !== "judge" && kind !== "owner") return unproven("missing", "unknown-kind");
  if (ev.kind !== kind) return unproven("missing", "kind-mismatch");
  if (
    hasUnknown(Object.keys(ev), EVIDENCE_BY_KIND[kind]) ||
    hasUnknown(Object.keys(row), ROW_FIELDS) ||
    hasUnknown(Object.keys(row.proof), PROOF_FIELDS)
  ) {
    return unproven("missing", "unknown-field");
  }
  return undefined;
}

function causeText(it: ItemResult): string {
  if (it.cause === undefined) return "";
  if (it.detail === undefined) return it.cause;
  return it.cause + "/" + it.detail;
}

export function evaluate(
  c: Contract,
  ev: Evidence[],
  t: Target,
  owner: OwnerSource,
  standing: StandingSource = standingNone(),
): EvalResult {
  const PASS: Verdict = "holds";
  const rows: RowResult[] = [];
  let verdict: Verdict = PASS;
  const usesStanding = ev.some((e) => e.standing_ref !== undefined);
  const hasAnyWaiver = Array.isArray(c.waivers) && c.waivers.length > 0;
  for (const row of c.rows) {
    const items: ItemResult[] = [];
    for (const e of ev) {
      if (e.row !== row.id) continue;
      const f = checkItem(row, e, t, owner, standing, usesStanding && hasAnyWaiver);
      items.push({ producer: e.producer, status: f?.status ?? PASS, cause: f?.cause, detail: f?.detail });
    }
    if (items.length === 0) {
      items.push({ producer: "-", status: "unproven", cause: "missing", detail: "no-evidence" });
    }
    // Row status is decided here, the only place a row verdict is built.
    const causes: string[] = [];
    const producers: string[] = [];
    let violated = false;
    let open = false;
    for (const it of items) {
      if (it.status === "violated") {
        violated = true;
      } else if (it.status === "unproven") {
        open = true;
        const text = causeText(it);
        if (causes.indexOf(text) < 0) causes.push(text);
      } else if (producers.indexOf(it.producer) < 0) {
        producers.push(it.producer);
      }
    }
    let status: Verdict = PASS;
    let rowCauses: string[] = [];
    if (violated) {
      status = "violated";
      rowCauses = causes;
    } else if (open) {
      status = "unproven";
      rowCauses = causes;
    } else if (producers.length < (row.proof.min_producers ?? 1)) {
      status = "unproven";
      rowCauses = ["missing/too-few-producers"];
    }
    if (status !== PASS && !usesStanding && hasVerifiedWaiver(c, row, t.head, items, owner)) {
      status = PASS;
      rowCauses = [];
    }
    rows.push({ row: row.id, status, causes: rowCauses, items });
    if (status === "violated") verdict = "violated";
    else if (status === "unproven" && verdict === PASS) verdict = "unproven";
  }
  return { verdict, rows };
}

function joinCauses(list: string[]): string {
  let out = "";
  for (let i = 0; i < list.length; i = i + 1) {
    if (i > 0) out = out + ",";
    out = out + list[i];
  }
  return out;
}

export function render(result: EvalResult): string[] {
  const lines: string[] = [];
  for (const r of result.rows) {
    if (r.status === "unproven") {
      lines.push("REFUSED row=" + r.row + " causes=" + joinCauses(r.causes));
    } else if (r.status === "violated") {
      lines.push("VIOLATED row=" + r.row);
    }
  }
  if (result.verdict === "unproven") lines.push("VERDICT unproven");
  if (result.verdict === "violated") lines.push("VERDICT violated");
  return lines;
}

export function freeze(c: Contract, sentences: string[]): FreezeResult {
  const known: string[] = [];
  for (const r of c.rows) known.push(r.text_sha256);
  for (const n of c.not_rows) known.push(n.text_sha256);
  const uncovered = sentences.filter((s) => known.indexOf(s) < 0);
  if (uncovered.length > 0) return { ok: false, uncovered };
  return { ok: true, sha256: contractDigest(c) };
}

function asDelta(v: unknown): Delta | undefined {
  const d = v as Delta | null;
  if (!["add", "remove", "edit", "ruling", "waive"].includes(d?.op ?? "")) return undefined;
  return d ?? undefined;
}

function refuse(reason: AmendReason, detail: string): AmendResult {
  return { ok: false, reason, detail };
}

// True when an edit drops or loosens any part of the old proof (kind, quorum, covers, watched,
// an added allowed skip, legacy allowance on). Malformed values count as weaker (fail closed).
function weakensProof(old: Proof, next: Proof): boolean {
  const kept = (was: string[] | undefined, now: string[] | undefined) =>
    was === undefined || (Array.isArray(was) && allIn(was, now));
  const nextMin: unknown = next.min_producers ?? 1;
  const skips = next.allowed_skips;
  return next.kind !== old.kind || typeof nextMin !== "number" || nextMin < (old.min_producers ?? 1) ||
    !kept(old.covers, next.covers) || !kept(old.watched, next.watched) ||
    (next.legacy_review_ok === true && old.legacy_review_ok !== true) ||
    (next.standing_ok === true && old.standing_ok !== true) ||
    (skips !== undefined && (!Array.isArray(skips) || !allIn(skips, old.allowed_skips)));
}

// Detail for an untyped rewrite: the frozen row ids the delta would drop (a whole-plan
// replacement lists its rows; any frozen id missing from that list is dropped).
function droppedDetail(frozen: Contract, delta: unknown): string {
  const rows = typeof delta === "object" && delta !== null ? (delta as { rows?: unknown }).rows : undefined;
  if (!Array.isArray(rows)) return "not a typed delta";
  let dropped = "";
  for (const r of frozen.rows) {
    const kept = rows.some((x) => typeof x === "object" && x !== null && (x as { id?: unknown }).id === r.id);
    if (!kept) dropped = dropped + " " + r.id;
  }
  return dropped === "" ? "not a typed delta" : "drops rows:" + dropped;
}

function nonEmpty(v: unknown): boolean {
  return typeof v === "string" && v !== "";
}

// Adds one ruling to contract.rulings. A ruling adds no row, so it cannot weaken one. Every existing entry is
// checked for shape before its id is read, because validateContract does not inspect rulings.
export function addRuling(frozen: Contract, ruling: unknown): AmendResult {
  if (!uniqueRowIds(frozen)) return refuse("untyped-rewrite", "duplicate row id");
  if (frozen.rulings !== undefined) {
    if (!Array.isArray(frozen.rulings)) return refuse("untyped-rewrite", "rulings must be an array");
    for (const x of frozen.rulings) {
      if (typeof x !== "object" || x === null || Array.isArray(x) || !nonEmpty((x as { id?: unknown }).id)) {
        return refuse("untyped-rewrite", "malformed existing ruling");
      }
    }
  }
  if (typeof ruling !== "object" || ruling === null || Array.isArray(ruling)) {
    return refuse("untyped-rewrite", "ruling must be an object");
  }
  const r = ruling as Record<string, unknown>;
  if (hasUnknown(Object.keys(r), RULING_FIELDS)) return refuse("untyped-rewrite", "ruling has an unknown field");
  if (!nonEmpty(r.id) || !nonEmpty(r.text) || !nonEmpty(r.by) || !nonEmpty(r.created_at)) {
    return refuse("untyped-rewrite", "ruling needs nonempty id, text, by and created_at");
  }
  if (r.scope !== "decision") return refuse("untyped-rewrite", "ruling scope must be decision");
  if (r.reason !== undefined && !nonEmpty(r.reason)) return refuse("untyped-rewrite", "ruling reason must be a nonempty string");
  if (r.ref !== undefined && !nonEmpty(r.ref)) return refuse("untyped-rewrite", "ruling ref must be a nonempty string");
  const text = r.text as string;
  if (r.text_sha256 !== createHash("sha256").update(text).digest("hex")) {
    return refuse("untyped-rewrite", "text_sha256 does not match text");
  }
  const id = r.id as string;
  if (frozen.rows.some((x) => x.id === id && (x.scope === "owner" || x.scope === "standing"))) {
    return refuse("decision-scope", "a ruling cannot use the id of an owner or standing row");
  }
  const existing = frozen.rulings ?? [];
  if (existing.some((x) => x.id === id)) return refuse("duplicate-ruling", "ruling id already recorded");
  const clean: Ruling = {
    id,
    text,
    text_sha256: r.text_sha256 as string,
    scope: "decision",
    by: r.by as string,
    created_at: r.created_at as string,
    ...(r.reason === undefined ? {} : { reason: r.reason as string }),
    ...(r.ref === undefined ? {} : { ref: r.ref as string }),
  };
  return { ok: true, contract: { ...frozen, rulings: [...existing, clean] } };
}

export function addWaiver(frozen: Contract, waiver: unknown, owner: OwnerSource): AmendResult {
  if (!uniqueRowIds(frozen)) return refuse("untyped-rewrite", "duplicate row id");
  if (frozen.waivers !== undefined) {
    if (!Array.isArray(frozen.waivers)) return refuse("untyped-rewrite", "waivers must be an array");
    for (const x of frozen.waivers) {
      if (
        typeof x !== "object" ||
        x === null ||
        Array.isArray(x) ||
        !exactToken((x as { row?: unknown }).row) ||
        !exactToken((x as { head?: unknown }).head)
      ) {
        return refuse("untyped-rewrite", "malformed existing waiver");
      }
    }
  }
  if (typeof waiver !== "object" || waiver === null || Array.isArray(waiver)) {
    return refuse("untyped-rewrite", "waiver must be an object");
  }
  const w = waiver as Record<string, unknown>;
  if (hasUnknown(Object.keys(w), WAIVER_FIELDS)) return refuse("untyped-rewrite", "waiver has an unknown field");
  if (
    !exactToken(w.row) ||
    !exactToken(w.head) ||
    !nonEmptyTrimmed(w.reason) ||
    !nonEmptyTrimmed(w.author) ||
    !nonEmptyTrimmed(w.utc)
  ) {
    return refuse("untyped-rewrite", "waiver needs exact row and head plus nonempty reason, author and utc");
  }
  const row = w.row;
  const head = w.head;
  const targetRow = frozen.rows.find((r) => r.id === row);
  if (isOffLimitsRail(row) || (targetRow !== undefined && isWatchedObserveRow(targetRow))) {
    return refuse("off-limits", "cannot waive an off-limits rail");
  }
  if (!isValidFollowup(w.followup)) {
    return refuse("bad-followup", "followup must be a GitHub issue URL or Plane key");
  }
  if (targetRow === undefined) return refuse("untyped-rewrite", "unknown row");
  if (!exactToken(w.owner_ref) || owner.verify(w.owner_ref, { verb: "waive", row, head }) !== "verified") {
    return refuse("not-owner", "waive needs a verified owner message");
  }
  const existing = frozen.waivers ?? [];
  if (existing.some((x) => x.row === row && x.head === head)) {
    return refuse("duplicate-waiver", "waiver already recorded for row and head");
  }
  const clean: Waiver = {
    row,
    head,
    reason: (w.reason as string).trim(),
    followup: w.followup as string,
    owner_ref: w.owner_ref,
    author: (w.author as string).trim(),
    utc: (w.utc as string).trim(),
  };
  return { ok: true, contract: { ...frozen, waivers: [...existing, clean] } };
}

export function amend(frozen: Contract, delta: unknown, author: string, owner: OwnerSource): AmendResult {
  if (!uniqueRowIds(frozen)) return refuse("untyped-rewrite", "duplicate row id");
  const d = asDelta(delta);
  if (d === undefined) return refuse("untyped-rewrite", droppedDetail(frozen, delta));
  if (d.op === "ruling") return addRuling(frozen, d.ruling);
  if (d.op === "waive") return addWaiver(frozen, d.waiver, owner);
  if (d.op === "add") {
    if (typeof d.row !== "object" || d.row === null || Array.isArray(d.row)) {
      return refuse("untyped-rewrite", "add needs a row object");
    }
    const r = d.row as Row;
    if (typeof r.id !== "string" || typeof r.proof !== "object" || r.proof === null) {
      return refuse("untyped-rewrite", "add needs a row object with a proof");
    }
    if (hasUnknown(Object.keys(r), ROW_FIELDS)) return refuse("untyped-rewrite", "add has an unknown row field");
    if (r.scope === "decision" && frozen.rows.some((x) => x.id === r.id && (x.scope === "owner" || x.scope === "standing"))) {
      return refuse("decision-scope", "decision row cannot replace an owner or standing row");
    }
    if (frozen.rows.some((x) => x.id === r.id)) {
      return refuse("untyped-rewrite", "add needs a new row id");
    }
    const rulings = frozen.rulings === undefined ? {} : { rulings: frozen.rulings };
    const waivers = frozen.waivers === undefined ? {} : { waivers: frozen.waivers };
    return { ok: true, contract: { schema: frozen.schema, rows: [...frozen.rows, r], not_rows: frozen.not_rows, ...rulings, ...waivers } };
  }
  const old = frozen.rows.find((r) => r.id === d.row);
  if (old === undefined) return refuse("untyped-rewrite", "unknown row");
  const verified = owner.verify(d.owner_ref ?? "") === "verified";
  if (d.op === "remove") {
    if (d.scope === "decision" && (old.scope === "owner" || old.scope === "standing")) {
      return refuse("decision-scope", "decision cannot remove an owner or standing row");
    }
    if (!verified) return refuse("not-owner", "remove needs a verified owner, asked by " + author);
    return { ok: true, contract: { ...frozen, rows: frozen.rows.filter((r) => r.id !== old.id) } };
  }
  if (typeof d.proof !== "object" || d.proof === null) return refuse("untyped-rewrite", "edit needs a proof");
  if (d.scope === "decision" && (old.scope === "owner" || (old.scope === "standing" && weakensProof(old.proof, d.proof)))) {
    return refuse("decision-scope", "decision cannot weaken or replace an owner or standing row");
  }
  const ownerScope = old.scope === "owner" || old.scope === "decision";
  if (ownerScope && !verified) return refuse("not-owner", "edit of an owner or decision row by " + author);
  if (weakensProof(old.proof, d.proof) && !verified) {
    return refuse("proof-downgrade", "proof weakened without a verified owner");
  }
  const next: Row = { ...old, proof: d.proof };
  return { ok: true, contract: { ...frozen, rows: frozen.rows.map((r) => (r.id === old.id ? next : r)) } };
}

export type AmendRecord = { prev_digest: string; digest: string; type: string; source: string; delta: unknown };
export type ChainResult =
  | { ok: true; contract: Contract; digest: string }
  | { ok: false; index: number; reason: string };

// Replays a typed amendment chain from the frozen contract. The frozen digest must match. Each
// record must name the digest it amends, pass amend() with its delta and author, and name the
// digest of the contract amend() returns. Any break stops the chain at that record. Pure.
export function verifyAmendChain(
  frozen: Contract,
  frozenDigest: string,
  records: unknown[],
  owner: OwnerSource,
): ChainResult {
  if (contractDigest(frozen) !== frozenDigest) return { ok: false, index: -1, reason: "frozen-digest-mismatch" };
  let current = frozen;
  let running = frozenDigest;
  for (let i = 0; i < records.length; i = i + 1) {
    const rec = records[i] as AmendRecord | null;
    if (typeof rec !== "object" || rec === null) return { ok: false, index: i, reason: "malformed-record" };
    if (rec.prev_digest !== running) return { ok: false, index: i, reason: "prev-digest-mismatch" };
    const d = rec.delta as Delta | null;
    const author = typeof d?.author === "string" ? d.author : "";
    const result = amend(current, rec.delta, author, owner);
    if (!result.ok) return { ok: false, index: i, reason: result.reason };
    const replayed = contractDigest(result.contract);
    if (replayed !== rec.digest) return { ok: false, index: i, reason: "digest-mismatch" };
    current = result.contract;
    running = replayed;
  }
  return { ok: true, contract: current, digest: running };
}
