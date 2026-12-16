import { readFileSync } from "node:fs";
import type { OwnerAnswer, OwnerSource } from "./kernel.ts";

// The owner adapter. It reads the answers file that `owner-answers` writes (schema 1, see README.md) and decides
// each owner row. The exporter only copies fields; this file is the only place that decides. cli.ts loads it
// lazily, and only when --owner-answers is passed.
//
// A whole-file problem fails the command (ok: false). Any problem inside one row makes that row unverified,
// and the kernel then reports missing/owner-unverified for it.

export type OwnerLoad = { ok: true; source: OwnerSource } | { ok: false; reason: string };

const UTC_PATTERN = /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,3})?Z$/;

function isObj(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

// A local copy of validate.ts isUtc: parse and calendar-check, so a bad date is not read as a date. Returns the
// instant in milliseconds, so times compare as instants: "...18.123Z" and "...18Z" order correctly.
function utcInstant(v: unknown): number | undefined {
  if (typeof v !== "string" || !UTC_PATTERN.test(v)) return undefined;
  const ms = Date.parse(v);
  if (!Number.isFinite(ms)) return undefined;
  const [seconds, fraction = ""] = v.slice(0, -1).split(".");
  return new Date(ms).toISOString() === seconds + "." + fraction.padEnd(3, "0") + "Z" ? ms : undefined;
}

// The two rules from the intent, section C. An owner row holds only on Michael's own approval:
//   1. He answered the card himself: a session is present and its deviceType is mobile or desktop.
//   2. He typed it in chat and Main relayed it: ownerMessage is a user message from mobile or web, created
//      after the card opened and before it was answered, whose text contains "approve".
// A pending-request answer records no actor (answeredBy null) and never counts. createdBy=user alone is not enough.
function judge(row: unknown): { ref: string | null; verdict: OwnerAnswer } {
  if (!isObj(row)) return { ref: null, verdict: "unverified" };
  const ref = typeof row.ref === "string" ? row.ref : null;
  const opened = utcInstant(row.openedAt);
  const answered = utcInstant(row.answeredAt);
  const session = row.session;
  const message = row.ownerMessage;
  const sessionOk =
    session === null || (isObj(session) && typeof session.id === "string" && typeof session.deviceType === "string");
  const at = isObj(message) ? utcInstant(message.createdAt) : undefined;
  const messageOk =
    message === null ||
    (isObj(message) &&
      typeof message.id === "string" &&
      typeof message.createdBy === "string" &&
      typeof message.creationSource === "string" &&
      at !== undefined &&
      typeof message.text === "string");
  const actorOk = typeof row.answeredBy === "string" || row.answeredBy === null;
  if (ref === null || typeof row.choice !== "string" || opened === undefined || answered === undefined) {
    return { ref, verdict: "unverified" };
  }
  if (!actorOk || !sessionOk || !messageOk) return { ref, verdict: "unverified" };
  if (row.answeredBy === null) return { ref, verdict: "unverified" };
  if (row.choice !== "approve") return { ref, verdict: "unverified" };
  if (isObj(session) && (session.deviceType === "mobile" || session.deviceType === "desktop")) {
    return { ref, verdict: "verified" };
  }
  if (
    isObj(message) &&
    at !== undefined &&
    message.createdBy === "user" &&
    (message.creationSource === "mobile" || message.creationSource === "web") &&
    opened < at &&
    at < answered &&
    typeof message.text === "string" &&
    message.text.toLowerCase().includes("approve")
  ) {
    return { ref, verdict: "verified" };
  }
  return { ref, verdict: "unverified" };
}

export function loadOwnerAnswers(path: string): OwnerLoad {
  let text: string;
  try {
    text = readFileSync(path, "utf8");
  } catch {
    return { ok: false, reason: "no-file" };
  }
  let doc: unknown;
  try {
    doc = JSON.parse(text);
  } catch {
    return { ok: false, reason: "bad-json" };
  }
  if (!isObj(doc) || doc.schema !== 1) return { ok: false, reason: "schema" };
  if (!Array.isArray(doc.answers)) return { ok: false, reason: "answers-not-list" };
  const verdicts = new Map<string, OwnerAnswer>();
  const seen = new Set<string>();
  for (const row of doc.answers) {
    const j = judge(row);
    if (j.ref === null) continue;
    // A repeated ref is unverified for every copy, so a second answer cannot overrule the first.
    if (seen.has(j.ref)) {
      verdicts.set(j.ref, "unverified");
      continue;
    }
    seen.add(j.ref);
    verdicts.set(j.ref, j.verdict);
  }
  return { ok: true, source: { verify: (ref: string) => verdicts.get(ref) ?? "unverified" } };
}
