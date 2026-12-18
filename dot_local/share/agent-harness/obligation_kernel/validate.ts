import { uniqueRowIds } from "./kernel.ts";
import type { Contract, Target } from "./kernel.ts";

// Container checks shared by the CLI and both workflows. They check shape only. Per-row and
// per-citation problems stay in evaluate(), which refuses that row. Each check names the first
// field that fails and why, so bad input is named before anything is read further or written.

export type Check = { ok: true } | { ok: false; kind: "bad-input"; field: string; reason: string };

const OK: Check = { ok: true };

function bad(field: string, reason: string): Check {
  return { ok: false, kind: "bad-input", field, reason };
}

function isObj(v: unknown): boolean {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function plainNumbers(v: unknown): boolean {
  if (!isObj(v)) return false;
  return Object.values(v as Record<string, unknown>).every((n) => typeof n === "number");
}

function absentOrList(v: unknown): boolean {
  return v === undefined || Array.isArray(v);
}

// A row needs a proof object. Its optional fields must have the shape the kernel reads.
function proofOk(proof: unknown): boolean {
  if (!isObj(proof)) return false;
  const p = proof as Record<string, unknown>;
  const count = p.min_producers === undefined || Number.isInteger(p.min_producers);
  const standing = p.standing_ok === undefined || typeof p.standing_ok === "boolean";
  return absentOrList(p.covers) && absentOrList(p.watched) && absentOrList(p.allowed_skips) && count && standing;
}

export function validateContract(v: unknown): Check {
  if (!isObj(v)) return bad("contract", "not an object");
  const c = v as Partial<Contract>;
  if (c.schema !== 1) return bad("schema", "must be 1");
  if (!Array.isArray(c.not_rows)) return bad("not_rows", "must be an array");
  if (!c.not_rows.every(isObj)) return bad("not_rows", "every entry must be an object");
  if (!Array.isArray(c.rows) || c.rows.length === 0) return bad("rows", "must be a nonempty array");
  for (const r of c.rows) {
    if (!isObj(r)) return bad("rows", "every row must be an object");
    const row = r as Record<string, unknown>;
    if (typeof row.id !== "string" || row.id === "") return bad("rows.id", "each row needs a nonempty string id");
    if (!proofOk(row.proof)) return bad("rows.proof", "row " + row.id + " has an invalid proof shape");
  }
  if (!uniqueRowIds(v as Contract)) return bad("rows.id", "row ids must be unique");
  return OK;
}

export function validateTarget(v: unknown): Check {
  if (!isObj(v)) return bad("target", "not an object");
  const t = v as Partial<Target>;
  if (typeof t.head !== "string") return bad("head", "must be a string");
  if (typeof t.author !== "string") return bad("author", "must be a string");
  if (t.tree !== undefined && typeof t.tree !== "string") return bad("tree", "must be a string when present");
  if (t.base !== undefined && typeof t.base !== "string") return bad("base", "must be a string when present");
  if (t.lines !== undefined && !plainNumbers(t.lines)) {
    return bad("lines", "must be an object of numbers when present");
  }
  return OK;
}

export function validateEvidence(v: unknown): Check {
  if (!Array.isArray(v)) return bad("evidence", "must be an array");
  if (!v.every(isObj)) return bad("evidence", "every entry must be an object");
  return OK;
}

export function validateDeltas(v: unknown): Check {
  if (!Array.isArray(v)) return bad("deltas", "must be an array");
  return OK;
}

// An amendment record names the digest it amends and the digest it produces. Its delta is an object.
export function validateAmendRecord(v: unknown): Check {
  if (!isObj(v)) return bad("record", "must be an object");
  const r = v as Record<string, unknown>;
  for (const k of ["prev_digest", "digest", "type", "source"]) {
    if (typeof r[k] !== "string") return bad(k, "must be a string");
  }
  if (!isObj(r.delta)) return bad("delta", "must be an object");
  return OK;
}

// Open-item store. The history is one JSON object per line and is append-only. The functions below are
// pure: no I/O and no clock. The `open` reader and `store append` call the same two functions, so a
// line a reader would refuse is never appended. A writer appends one line only when both steps pass:
//   1. parseStore(text) is ok;
//   2. foldItems([...parsed.records, next]) is ok.
// Refusals name the line, the field and a short reason. They never echo stored values.

export type StoreEvent = "open" | "progress" | "waiting" | "waiver-attempted" | "terminal";

export type Wait = { what: string; who: string; ref: string | null };

export type OpenItem = {
  id: string;
  title: string;
  owner_thread: string | null;
  tasks: string[];
  waiting_on: Wait | null;
  next_check_by: string | null;
  last_progress_utc: string;
  plane_item: string | null;
  state?: "waived";
};

export type StoreParse = { ok: true; records: unknown[] } | { ok: false; line: number; field: string; reason: string };
export type StoreFold = { ok: true; items: OpenItem[] } | { ok: false; line: number; field: string; reason: string };

type Refusal = { field: string; reason: string };

type Rec =
  | { id: string; utc: string; event: "open"; title: string; owner_thread: string | null; tasks: string[]; waiting_on: Wait | null; next_check_by: string | null; plane_item: string | null }
  | { id: string; utc: string; event: "progress"; tasks?: string[] }
  | { id: string; utc: string; event: "waiting"; waiting_on: Wait; next_check_by: string }
  | { id: string; utc: string; event: "waiver-attempted" | "terminal" };

type RecResult = { ok: true; rec: Rec } | { ok: false; field: string; reason: string };

type Entry = Omit<OpenItem, "id" | "state"> & { closed: boolean; waived: boolean };

const OPEN_KEYS: string[] = ["title", "owner_thread", "tasks", "waiting_on", "next_check_by", "plane_item"];
const ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:\/-]*$/;
const PLANE_PATTERN = /^[A-Z][A-Z0-9]*-[0-9]+$/;
const UTC_PATTERN = /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,3})?Z$/;
const REF_PATTERNS: RegExp[] = [
  /^ask:[0-9]+$/,
  /^pr:[A-Za-z0-9._\/-]+#[0-9]+$/,
  /^run:[A-Za-z0-9._-]+$/,
  /^gate:[A-Za-z0-9._-]+:[A-Za-z0-9._-]+$/,
];

function isText(v: unknown): v is string {
  return typeof v === "string" && v.trim() !== "";
}

function isId(v: unknown): v is string {
  return typeof v === "string" && ID_PATTERN.test(v);
}

function isPlane(v: unknown): v is string {
  return typeof v === "string" && PLANE_PATTERN.test(v);
}

function isRef(v: unknown): v is string {
  if (typeof v !== "string") return false;
  return REF_PATTERNS.some((p) => p.test(v));
}

// UTC to second or millisecond precision. The round trip rejects dates such as February 30.
function isUtc(v: unknown): v is string {
  if (typeof v !== "string" || !UTC_PATTERN.test(v)) return false;
  const ms = Date.parse(v);
  if (!Number.isFinite(ms)) return false;
  const [seconds, fraction = ""] = v.slice(0, -1).split(".");
  return new Date(ms).toISOString() === seconds + "." + fraction.padEnd(3, "0") + "Z";
}

function isTaskList(v: unknown): v is string[] {
  if (!Array.isArray(v)) return false;
  const seen = new Set<string>();
  for (const t of v) {
    if (!isId(t) || seen.has(t)) return false;
    seen.add(t);
  }
  return true;
}

// Returns the wait, null for no wait, or undefined when the value is not a complete wait.
function waitOf(v: unknown): Wait | null | undefined {
  if (v === null) return null;
  if (!isObj(v)) return undefined;
  const w = v as Record<string, unknown>;
  if (Object.keys(w).some((k) => !["what", "who", "ref"].includes(k))) return undefined;
  const what = w.what;
  const who = w.who;
  const ref = w.ref;
  if (!isText(what) || !isId(who)) return undefined;
  if (!(ref === null || isRef(ref))) return undefined;
  return { what, who, ref };
}

function eventOf(v: unknown): StoreEvent | undefined {
  if (v === "open" || v === "progress" || v === "waiting" || v === "waiver-attempted" || v === "terminal") return v;
  return undefined;
}

function allowedFor(event: StoreEvent): string[] {
  if (event === "open") return OPEN_KEYS;
  if (event === "progress") return ["tasks"];
  if (event === "waiting") return ["waiting_on", "next_check_by"];
  return [];
}

function refuse(field: string, reason: string): RecResult {
  return { ok: false, field, reason };
}

function parseOpen(id: string, utc: string, r: Record<string, unknown>): RecResult {
  for (const key of OPEN_KEYS) {
    if (!Object.hasOwn(r, key)) return refuse(key, "missing");
  }
  const title = r.title;
  if (!isText(title)) return refuse("title", "invalid");
  const owner = r.owner_thread;
  if (!(owner === null || isId(owner))) return refuse("owner_thread", "invalid");
  const tasks = r.tasks;
  if (!isTaskList(tasks)) return refuse("tasks", "invalid");
  const wait = waitOf(r.waiting_on);
  if (wait === undefined) return refuse("waiting_on", "invalid");
  const next = r.next_check_by;
  if (!(next === null || isUtc(next))) return refuse("next_check_by", "invalid");
  if (wait !== null && next === null) return refuse("next_check_by", "missing");
  if (next !== null && Date.parse(next) <= Date.parse(utc)) {
    return refuse("next_check_by", "not-future");
  }
  const plane = r.plane_item;
  if (!(plane === null || isPlane(plane))) return refuse("plane_item", "invalid");
  return {
    ok: true,
    rec: { id, utc, event: "open", title, owner_thread: owner, tasks, waiting_on: wait, next_check_by: next, plane_item: plane },
  };
}

function parseProgress(id: string, utc: string, r: Record<string, unknown>): RecResult {
  if (!Object.hasOwn(r, "tasks")) return { ok: true, rec: { id, utc, event: "progress" } };
  const tasks = r.tasks;
  if (!isTaskList(tasks)) return refuse("tasks", "invalid");
  return { ok: true, rec: { id, utc, event: "progress", tasks } };
}

function parseWaiting(id: string, utc: string, r: Record<string, unknown>): RecResult {
  for (const key of ["waiting_on", "next_check_by"]) {
    if (!Object.hasOwn(r, key)) return refuse(key, "missing");
  }
  const wait = waitOf(r.waiting_on);
  if (wait === null || wait === undefined) return refuse("waiting_on", "invalid");
  const next = r.next_check_by;
  if (!isUtc(next)) return refuse("next_check_by", "invalid");
  if (Date.parse(next) <= Date.parse(utc)) return refuse("next_check_by", "not-future");
  return { ok: true, rec: { id, utc, event: "waiting", waiting_on: wait, next_check_by: next } };
}

// Checks one record's own shape: its id, time, event and the keys that event may carry.
function parseRec(v: unknown): RecResult {
  if (!isObj(v)) return refuse("record", "not-object");
  const r = v as Record<string, unknown>;
  const id = r.id;
  const utc = r.utc;
  if (!isId(id)) return refuse("id", "invalid");
  if (!isUtc(utc)) return refuse("utc", "invalid");
  const event = eventOf(r.event);
  if (event === undefined) return refuse("event", "invalid");
  const allowed = allowedFor(event);
  for (const key of Object.keys(r)) {
    if (key === "id" || key === "utc" || key === "event") continue;
    if (!allowed.includes(key)) return refuse(OPEN_KEYS.includes(key) ? key : "unknown-key", "not-allowed");
  }
  if (event === "open") return parseOpen(id, utc, r);
  if (event === "progress") return parseProgress(id, utc, r);
  if (event === "waiting") return parseWaiting(id, utc, r);
  return { ok: true, rec: { id, utc, event } };
}

// Applies one checked record to the item history. Records apply in file order. Progress clears any wait
// it finds, because a wait is stale once work moves. A deadline is kept as declared until progress or
// terminal clears it.
function applyRec(byId: Map<string, Entry>, rec: Rec): Refusal | undefined {
  const prior = byId.get(rec.id);
  if (rec.event === "open") {
    if (prior !== undefined) return { field: "event", reason: "duplicate-open" };
    byId.set(rec.id, {
      closed: false,
      waived: false,
      title: rec.title,
      owner_thread: rec.owner_thread,
      tasks: rec.tasks,
      waiting_on: rec.waiting_on,
      next_check_by: rec.next_check_by,
      last_progress_utc: rec.utc,
      plane_item: rec.plane_item,
    });
    return undefined;
  }
  if (prior === undefined) return { field: "event", reason: "before-open" };
  if (prior.closed) return { field: "event", reason: "after-terminal" };
  if (rec.event === "progress") {
    if (Date.parse(rec.utc) > Date.parse(prior.last_progress_utc)) prior.last_progress_utc = rec.utc;
    if (rec.tasks !== undefined) prior.tasks = rec.tasks;
    prior.waiting_on = null;
    prior.next_check_by = null;
    return undefined;
  }
  if (rec.event === "waiting") {
    prior.waiting_on = rec.waiting_on;
    prior.next_check_by = rec.next_check_by;
    return undefined;
  }
  if (rec.event === "waiver-attempted") {
    prior.waived = true;
    return undefined;
  }
  prior.closed = true;
  return undefined;
}

function itemOf(id: string, e: Entry): OpenItem {
  const item: OpenItem = {
    id,
    title: e.title,
    owner_thread: e.owner_thread,
    tasks: e.tasks,
    waiting_on: e.waiting_on,
    next_check_by: e.next_check_by,
    last_progress_utc: e.last_progress_utc,
    plane_item: e.plane_item,
  };
  if (e.waived) item.state = "waived";
  return item;
}

// Splits the history into records. Every line must end in a newline and parse as JSON, so a torn last
// line is refused rather than merged with the next append. Empty text is an empty history.
export function parseStore(text: string): StoreParse {
  const parts = text.split("\n");
  const last = parts.length - 1;
  if (parts[last] !== "") return { ok: false, line: parts.length, field: "line", reason: "no-final-newline" };
  const records: unknown[] = [];
  for (const [i, raw] of parts.slice(0, last).entries()) {
    const line = i + 1;
    if (raw === "") return { ok: false, line, field: "line", reason: "blank" };
    try {
      records.push(JSON.parse(raw));
    } catch {
      return { ok: false, line, field: "line", reason: "not-json" };
    }
  }
  return { ok: true, records };
}

// Folds the records in file order into the open items. Terminal items are dropped from the result.
// `last_progress_utc` is the latest open or progress time seen for the item.
export function foldItems(records: unknown[]): StoreFold {
  const byId = new Map<string, Entry>();
  for (const [i, value] of records.entries()) {
    const line = i + 1;
    const parsed = parseRec(value);
    if (!parsed.ok) return { ok: false, line, field: parsed.field, reason: parsed.reason };
    const refusal = applyRec(byId, parsed.rec);
    if (refusal !== undefined) return { ok: false, line, field: refusal.field, reason: refusal.reason };
  }
  const items: OpenItem[] = [];
  for (const [id, entry] of byId) {
    if (!entry.closed) items.push(itemOf(id, entry));
  }
  return { ok: true, items };
}

export function validateGrantTerms(v: unknown): Check {
  if (!isObj(v)) return bad("terms", "must be an object");
  const r = v as Record<string, unknown>;
  if (r.schema !== 1) return bad("schema", "must be 1");
  for (const k of ["grantId", "repo", "profile", "automaticAuthorityNotice", "scope", "expiresAtUtc", "revokeCommand"]) {
    if (!isText(r[k])) return bad(k, "must be a nonempty string");
  }
  if (!isUtc(r.expiresAtUtc)) return bad("expiresAtUtc", "must be a valid UTC timestamp");
  if (!Array.isArray(r.allowedDecisions) || r.allowedDecisions.length === 0 || !r.allowedDecisions.every(isText)) {
    return bad("allowedDecisions", "must be a nonempty array of strings");
  }
  if (!Array.isArray(r.exclusions) || r.exclusions.length === 0 || !r.exclusions.every(isText)) {
    return bad("exclusions", "must be a nonempty array of strings");
  }
  return OK;
}

export function validateGrantCapture(v: unknown): Check {
  if (!isObj(v)) return bad("capture", "must be an object");
  const r = v as Record<string, unknown>;
  if (r.schema !== 1) return bad("schema", "must be 1");
  for (const k of ["ref", "runId", "waitId", "workflow", "openedAt", "requestJson", "inputJson"]) {
    if (k === "requestJson" || k === "inputJson") {
      if (!isObj(r[k])) return bad(k, "must be an object");
    } else if (!isText(r[k])) {
      return bad(k, "must be a nonempty string");
    }
  }
  if (!isUtc(r.openedAt)) return bad("openedAt", "must be a valid UTC timestamp");
  return OK;
}

export function validateHoldRecord(v: unknown): Check {
  if (!isObj(v)) return bad("hold", "must be an object");
  const r = v as Record<string, unknown>;
  if (r.schema !== 1) return bad("schema", "must be 1");
  if (!isUtc(r.utc)) return bad("utc", "must be a valid UTC timestamp");
  if (r.kind !== "hold" && r.kind !== "stop") return bad("kind", "must be hold or stop");
  for (const k of ["decisionInstance", "workflowRunId", "decisionKind", "repo", "targetDigest", "ownerRef"]) {
    if (!isText(r[k])) return bad(k, "must be a nonempty string");
  }
  return OK;
}

export function validateStandingDecisionProof(v: unknown): Check {
  if (!isObj(v)) return bad("decision", "must be an object");
  const r = v as Record<string, unknown>;
  if (r.schema !== 1) return bad("schema", "must be 1");
  if (r.path !== "standing-approved" && r.path !== "human-only" && r.path !== "blocked" && r.path !== "revoked-after-commit") {
    return bad("path", "invalid decision path");
  }
  if (!isText(r.decisionInstance) || !isText(r.workflowRunId) || !isText(r.decisionKind)) {
    return bad("decisionInstance", "must name decisionInstance, workflowRunId and decisionKind");
  }
  return OK;
}
