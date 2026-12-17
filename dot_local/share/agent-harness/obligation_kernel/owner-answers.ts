import { readFileSync } from "node:fs";
import type { OwnerAnswer, OwnerBinding, OwnerSource } from "./kernel.ts";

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

type CommonRow = {
  ref: string;
  choice: string;
  opened: number;
  answered: number;
  session: Record<string, unknown> | null;
  message: Record<string, unknown> | null;
  messageAt: number | undefined;
  raw: Record<string, unknown>;
};

type WaiverCommand = { verb: "waive" | "override"; row: string; head: string };
type WaiverEntry = { explicitRow?: string; explicitHead?: string; parsed: WaiverCommand };

// Whole-message waiver command: `waive <row> on <head>` or `override <row> on <head>` (optional single
// trailing period, outer whitespace trimmed). Rejects extra prose, questions, negations, and extra targets.
function parseWaiverCommand(text: string): WaiverCommand | null {
  const trimmed = text.trim();
  const body = trimmed.endsWith(".") ? trimmed.slice(0, -1) : trimmed;
  const parts = body.split(" ");
  if (parts.length !== 4) return null;
  const verb = parts[0].toLowerCase();
  if (verb !== "waive" && verb !== "override") return null;
  if (parts[2].toLowerCase() !== "on") return null;
  const row = parts[1];
  const head = parts[3];
  if (row === "" || head === "" || /\s/.test(row) || /\s/.test(head)) return null;
  return { verb, row, head };
}

function parseCommon(row: Record<string, unknown>): { ref: string | null; common: CommonRow | null } {
  const ref = typeof row.ref === "string" ? row.ref : null;
  const opened = utcInstant(row.openedAt);
  const answered = utcInstant(row.answeredAt);
  const session = row.session;
  const message = row.ownerMessage;
  const sessionOk =
    session === null || (isObj(session) && typeof session.id === "string" && typeof session.deviceType === "string");
  const messageAt = isObj(message) ? utcInstant(message.createdAt) : undefined;
  const messageOk =
    message === null ||
    (isObj(message) &&
      typeof message.id === "string" &&
      typeof message.createdBy === "string" &&
      typeof message.creationSource === "string" &&
      messageAt !== undefined &&
      typeof message.text === "string");
  const actorOk = typeof row.answeredBy === "string" || row.answeredBy === null;
  if (ref === null || typeof row.choice !== "string" || opened === undefined || answered === undefined) {
    return { ref, common: null };
  }
  if (!actorOk || !sessionOk || !messageOk) return { ref, common: null };
  if (row.answeredBy === null) return { ref, common: null };
  return {
    ref,
    common: {
      ref,
      choice: row.choice,
      opened,
      answered,
      session: isObj(session) ? session : null,
      message: isObj(message) ? message : null,
      messageAt,
      raw: row,
    },
  };
}

// The two rules from the intent, section C. An owner row holds only on Michael's own approval:
//   1. He answered the card himself: a session is present and its deviceType is mobile or desktop.
//   2. He typed it in chat and Main relayed it: ownerMessage is a user message from mobile or web, created
//      after the card opened and before it was answered, whose text contains "approve".
// A pending-request answer records no actor (answeredBy null) and never counts. createdBy=user alone is not enough.
function judgeApprove(c: CommonRow | null): OwnerAnswer {
  if (c === null) return "unverified";
  if (c.choice !== "approve") return "unverified";
  if (c.session !== null && (c.session.deviceType === "mobile" || c.session.deviceType === "desktop")) {
    return "verified";
  }
  if (
    c.message !== null &&
    c.messageAt !== undefined &&
    c.message.createdBy === "user" &&
    (c.message.creationSource === "mobile" || c.message.creationSource === "web") &&
    c.opened < c.messageAt &&
    c.messageAt < c.answered &&
    typeof c.message.text === "string" &&
    c.message.text.toLowerCase().includes("approve")
  ) {
    return "verified";
  }
  return "unverified";
}

// A waiver requires a verified Michael ownerMessage (never session-only, never card-ref-only) with choice
// "waive" or "override" and an exact whole-message command bound to (row, head).
function judgeWaiver(c: CommonRow | null, msgId: string): WaiverEntry | "unverified" {
  if (c === null || msgId === "") return "unverified";
  if (c.choice !== "waive" && c.choice !== "override") return "unverified";
  if (c.raw.row !== undefined && typeof c.raw.row !== "string") return "unverified";
  if (c.raw.head !== undefined && typeof c.raw.head !== "string") return "unverified";
  if (
    c.message === null ||
    c.message.id !== msgId ||
    c.messageAt === undefined ||
    c.message.createdBy !== "user" ||
    (c.message.creationSource !== "mobile" && c.message.creationSource !== "web") ||
    !(c.opened < c.messageAt && c.messageAt < c.answered) ||
    typeof c.message.text !== "string"
  ) {
    return "unverified";
  }
  const parsed = parseWaiverCommand(c.message.text);
  if (parsed === null) return "unverified";
  return {
    ...(c.raw.row === undefined ? {} : { explicitRow: c.raw.row }),
    ...(c.raw.head === undefined ? {} : { explicitHead: c.raw.head }),
    parsed,
  };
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
  // Pass 1: count ref and ownerMessage.id across all object rows (including malformed ones) for duplicate poisoning.
  const refCounts = new Map<string, number>();
  const msgIdCounts = new Map<string, number>();
  for (const row of doc.answers) {
    if (!isObj(row)) continue;
    const ref = typeof row.ref === "string" ? row.ref : null;
    const msgId = isObj(row.ownerMessage) && typeof row.ownerMessage.id === "string" ? row.ownerMessage.id : null;
    if (ref !== null) refCounts.set(ref, (refCounts.get(ref) ?? 0) + 1);
    if (msgId !== null) msgIdCounts.set(msgId, (msgIdCounts.get(msgId) ?? 0) + 1);
  }
  // Pass 2: index approve answers by ref (ref-only poisoning) and waiver answers by ownerMessage.id (ref + msgId poisoning).
  const approveVerdicts = new Map<string, OwnerAnswer>();
  const waiverEntries = new Map<string, WaiverEntry | "unverified">();
  for (const row of doc.answers) {
    if (!isObj(row)) continue;
    const msgId = isObj(row.ownerMessage) && typeof row.ownerMessage.id === "string" ? row.ownerMessage.id : null;
    const parsed = parseCommon(row);
    if (parsed.ref !== null) {
      if ((refCounts.get(parsed.ref) ?? 0) > 1) {
        approveVerdicts.set(parsed.ref, "unverified");
      } else {
        approveVerdicts.set(parsed.ref, judgeApprove(parsed.common));
      }
    }
    if (msgId !== null) {
      const poisoned = (msgIdCounts.get(msgId) ?? 0) > 1 || (parsed.ref !== null && (refCounts.get(parsed.ref) ?? 0) > 1);
      waiverEntries.set(msgId, poisoned ? "unverified" : judgeWaiver(parsed.common, msgId));
    }
  }
  return {
    ok: true,
    source: {
      verify: (ref: string, binding?: OwnerBinding): OwnerAnswer => {
        if (binding === undefined) return approveVerdicts.get(ref) ?? "unverified";
        if (binding.verb !== "waive") return "unverified";
        const entry = waiverEntries.get(ref);
        if (entry === undefined || entry === "unverified") return "unverified";
        if (entry.explicitRow !== undefined && entry.explicitRow !== binding.row) return "unverified";
        if (entry.explicitHead !== undefined && entry.explicitHead !== binding.head) return "unverified";
        if (entry.parsed.row !== binding.row || entry.parsed.head !== binding.head) return "unverified";
        return "verified";
      },
    },
  };
}
