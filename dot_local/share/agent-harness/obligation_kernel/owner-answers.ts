import { execFileSync } from "node:child_process";
import { mkdtempSync, readdirSync, readFileSync, rmSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import type { OwnerAnswer, OwnerBinding, OwnerSource } from "./kernel.ts";
import { verifyGrantCreation, verifyStoredGrantProvenance } from "./standing.ts";
import type { VerifiedGrant } from "./standing.ts";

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
function judgeChoice(c: CommonRow | null, expectedChoice: string): OwnerAnswer {
  if (c === null) return "unverified";
  if (c.choice !== expectedChoice) return "unverified";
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
    c.message.text.toLowerCase().includes(expectedChoice.toLowerCase())
  ) {
    return "verified";
  }
  return "unverified";
}

function judgeApprove(c: CommonRow | null): OwnerAnswer {
  return judgeChoice(c, "approve");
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

/** Verify a specific human card answer (e.g. "approve", "merge", "revise", "override", "continue") with duplicate ref/message poisoning. */
export function verifyHumanChoice(path: string, ref: string, expectedChoice: string): { ok: true; verdict: OwnerAnswer } | { ok: false; reason: string } {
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
  if (!isObj(doc) || doc.schema !== 1 || !Array.isArray(doc.answers)) return { ok: false, reason: "schema" };
  const refCounts = new Map<string, number>();
  const msgIdCounts = new Map<string, number>();
  for (const row of doc.answers) {
    if (!isObj(row)) continue;
    const r = typeof row.ref === "string" ? row.ref : null;
    const msgId = isObj(row.ownerMessage) && typeof row.ownerMessage.id === "string" ? row.ownerMessage.id : null;
    if (r !== null) refCounts.set(r, (refCounts.get(r) ?? 0) + 1);
    if (msgId !== null) msgIdCounts.set(msgId, (msgIdCounts.get(msgId) ?? 0) + 1);
  }
  if ((refCounts.get(ref) ?? 0) !== 1) return { ok: true, verdict: "unverified" };
  for (const row of doc.answers) {
    if (!isObj(row) || row.ref !== ref) continue;
    const msgId = isObj(row.ownerMessage) && typeof row.ownerMessage.id === "string" ? row.ownerMessage.id : null;
    if (msgId !== null && (msgIdCounts.get(msgId) ?? 0) > 1) return { ok: true, verdict: "unverified" };
    const parsed = parseCommon(row);
    return { ok: true, verdict: judgeChoice(parsed.common, expectedChoice) };
  }
  return { ok: true, verdict: "unverified" };
}

/** Load and verify schema-2 grant evidence produced by `owner-answers --grant-finalize` against canonical terms. */
export function loadGrantEvidence(
  rawTerms: unknown,
  evidencePath: string,
  consumedMessageIds: ReadonlySet<string>,
): { ok: true; grant: VerifiedGrant } | { ok: false; reason: string } {
  let text: string;
  try {
    text = readFileSync(evidencePath, "utf8");
  } catch {
    return { ok: false, reason: "no-grant-evidence-file" };
  }
  let doc: unknown;
  try {
    doc = JSON.parse(text);
  } catch {
    return { ok: false, reason: "bad-grant-evidence-json" };
  }
  return verifyGrantCreation(rawTerms, doc, consumedMessageIds);
}

/** Fixed trusted path to T3's authoritative SQLite store under `homeDir` (defaults to OS home). */
export function trustedT3StorePath(homeDir = homedir()): string {
  return join(homeDir, ".t3", "userdata", "statev2.sqlite");
}

/** Fixed trusted path to the installed `owner-answers` binary under `homeDir`. */
export function trustedOwnerAnswersBin(homeDir = homedir()): string {
  return join(homeDir, ".local", "bin", "owner-answers");
}

/** Fixed trusted path to the installed `t3` binary under `homeDir`. */
export function trustedT3Bin(homeDir = homedir()): string {
  return join(homeDir, ".local", "bin", "t3");
}

export interface ConsumedMessageRecord {
  messageId: string;
  grantId: string;
  ref?: string;
}

/**
 * Parse `consumed-messages.jsonl` strictly (fail-closed if missing, truncated, or malformed).
 * Returns map from `messageId` to all claimed records so replay/duplicate claims are caught.
 */
export function readConsumedMessageRecords(
  grantsDirPath: string,
): { ok: true; byMessageId: Map<string, ConsumedMessageRecord[]> } | { ok: false; reason: string } {
  const path = join(grantsDirPath, "consumed-messages.jsonl");
  let text: string;
  try {
    text = readFileSync(path, "utf8");
  } catch {
    return { ok: false, reason: "consumed-messages-missing" };
  }
  const byMessageId = new Map<string, ConsumedMessageRecord[]>();
  if (text === "") return { ok: true, byMessageId };
  if (!text.endsWith("\n")) return { ok: false, reason: "consumed-messages-truncated" };
  const lines = text.slice(0, -1).split("\n");
  for (const line of lines) {
    if (line === "") return { ok: false, reason: "consumed-messages-blank-line" };
    let parsed: unknown;
    try {
      parsed = JSON.parse(line);
    } catch {
      return { ok: false, reason: "consumed-messages-corrupt-json" };
    }
    if (!isObj(parsed) || typeof parsed.messageId !== "string" || parsed.messageId === "" || typeof parsed.grantId !== "string" || parsed.grantId === "") {
      return { ok: false, reason: "consumed-messages-bad-entry" };
    }
    const rec: ConsumedMessageRecord = {
      messageId: parsed.messageId,
      grantId: parsed.grantId,
      ...(typeof parsed.ref === "string" && parsed.ref !== "" ? { ref: parsed.ref } : {}),
    };
    const arr = byMessageId.get(rec.messageId) ?? [];
    arr.push(rec);
    byMessageId.set(rec.messageId, arr);
  }
  return { ok: true, byMessageId };
}

function buildOtherConsumedMessageIds(
  byMessageId: Map<string, ConsumedMessageRecord[]>,
  grantId: string,
  ownMessageId: string | null,
): { ok: true; otherIds: Set<string> } | { ok: false; reason: string } {
  if (ownMessageId !== null) {
    const claims = byMessageId.get(ownMessageId) ?? [];
    if (claims.length === 0) return { ok: false, reason: "consumed-message-unrecorded" };
    if (claims.length > 1 || claims[0]!.grantId !== grantId) {
      return { ok: false, reason: "replayed-message-id" };
    }
  }
  const otherIds = new Set<string>();
  for (const [msgId, claims] of byMessageId.entries()) {
    if (ownMessageId !== null && msgId === ownMessageId && claims.length === 1 && claims[0]!.grantId === grantId) {
      continue;
    }
    otherIds.add(msgId);
  }
  return { ok: true, otherIds };
}

function verifySingleGrantWithConsumed(
  grantsDirPath: string,
  grantId: string,
  byMessageId: Map<string, ConsumedMessageRecord[]>,
  homeDir: string,
): { ok: true; grant: VerifiedGrant } | { ok: false; reason: string } {
  if (!grantId || grantId.includes("/") || grantId.includes("..")) {
    return { ok: false, reason: "invalid-grant-id" };
  }
  const grantPath = join(grantsDirPath, "grants", `${grantId}.json`);
  const capPath = join(grantsDirPath, "captures", `${grantId}.json`);
  let rawGrantText: string;
  try {
    rawGrantText = readFileSync(grantPath, "utf8");
  } catch {
    return { ok: false, reason: "grant-file-missing" };
  }
  let storedGrant: unknown;
  try {
    storedGrant = JSON.parse(rawGrantText);
  } catch {
    return { ok: false, reason: "corrupt-grant-file" };
  }
  let rawCapText: string;
  try {
    rawCapText = readFileSync(capPath, "utf8");
  } catch {
    return { ok: false, reason: "grant-capture-missing" };
  }
  let captureDoc: unknown;
  try {
    captureDoc = JSON.parse(rawCapText);
  } catch {
    return { ok: false, reason: "grant-capture-corrupt" };
  }
  if (!isObj(storedGrant) || typeof storedGrant.ref !== "string" || !/^t3:[^:]+:decision$/.test(storedGrant.ref)) {
    return { ok: false, reason: "grant-invalid-ref" };
  }
  if (storedGrant.grantId !== grantId) {
    return { ok: false, reason: "grant-id-filename-mismatch" };
  }
  const ownMsgId = typeof storedGrant.consumedMessageId === "string" && storedGrant.consumedMessageId !== ""
    ? storedGrant.consumedMessageId
    : storedGrant.consumedMessageId === null || storedGrant.consumedMessageId === undefined
      ? null
      : "__invalid__";
  if (ownMsgId === "__invalid__") {
    return { ok: false, reason: "grant-invalid-consumed-message-id" };
  }
  if (storedGrant.signingMethod === "human-message" && ownMsgId === null) {
    return { ok: false, reason: "missing-consumed-message-id" };
  }
  if (storedGrant.signingMethod === "click-session" && ownMsgId !== null) {
    return { ok: false, reason: "unexpected-consumed-message-id" };
  }
  const consumedSetRes = buildOtherConsumedMessageIds(byMessageId, grantId, ownMsgId);
  if (!consumedSetRes.ok) return consumedSetRes;

  const storePath = trustedT3StorePath(homeDir);
  const oaBin = trustedOwnerAnswersBin(homeDir);
  const tmpDir = mkdtempSync(join(tmpdir(), "obl-grant-verify-"));
  const outPath = join(tmpDir, "evidence.json");
  let storeEvidence: unknown;
  try {
    try {
      execFileSync(
        oaBin,
        [
          "--grant-finalize",
          "--ref",
          storedGrant.ref,
          "--capture",
          capPath,
          "--store",
          storePath,
          "--key",
          `grant-${grantId}`,
          "--out",
          outPath,
        ],
        { encoding: "utf8", timeout: 30_000, stdio: ["ignore", "pipe", "pipe"] },
      );
    } catch {
      return { ok: false, reason: "grant-store-verification-failed" };
    }
    try {
      storeEvidence = JSON.parse(readFileSync(outPath, "utf8"));
    } catch {
      return { ok: false, reason: "grant-store-verification-bad-json" };
    }
  } finally {
    rmSync(tmpDir, { recursive: true, force: true });
  }
  return verifyStoredGrantProvenance(storedGrant, grantId, captureDoc, storeEvidence, consumedSetRes.otherIds);
}

/**
 * Verify a single stored grant on disk against its immutable capture, consumed-messages log,
 * and authoritative T3 store via the trusted installed `owner-answers` binary.
 */
export function verifyGrantOnDiskWithStore(
  grantsDirPath: string,
  grantId: string,
  homeDir = homedir(),
): { ok: true; grant: VerifiedGrant } | { ok: false; reason: string } {
  const consumed = readConsumedMessageRecords(grantsDirPath);
  if (!consumed.ok) return consumed;
  return verifySingleGrantWithConsumed(grantsDirPath, grantId, consumed.byMessageId, homeDir);
}

/**
 * Load and cryptographically/store-verify all grants in `grantsDirPath/grants/*.json`.
 * Rejects self-signed grants, stripped/altered creationEvidence, missing captures/logs, and duplicate IDs/refs/tokens.
 */
export function loadVerifiedGrantsFromDisk(
  grantsDirPath: string,
  homeDir = homedir(),
): { ok: true; grants: VerifiedGrant[] } | { ok: false; reason: string } {
  const gSubdir = join(grantsDirPath, "grants");
  let names: string[];
  try {
    names = readdirSync(gSubdir).sort();
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code === "ENOENT") return { ok: true, grants: [] };
    return { ok: false, reason: "grants-dir-unreadable" };
  }
  const jsonNames = names.filter((n) => n.endsWith(".json"));
  if (jsonNames.length === 0) return { ok: true, grants: [] };

  const consumed = readConsumedMessageRecords(grantsDirPath);
  if (!consumed.ok) return consumed;

  const grants: VerifiedGrant[] = [];
  const seenRefs = new Set<string>();
  const seenRunIds = new Set<string>();
  const seenWaitIds = new Set<string>();
  const seenMsgs = new Set<string>();
  for (const name of jsonNames) {
    const grantId = name.slice(0, -".json".length);
    const verified = verifySingleGrantWithConsumed(grantsDirPath, grantId, consumed.byMessageId, homeDir);
    if (!verified.ok) return verified;
    const g = verified.grant;
    if (seenRefs.has(g.ref) || seenRunIds.has(g.runId) || seenWaitIds.has(g.waitId)) {
      return { ok: false, reason: "duplicate-grant-provenance-identity" };
    }
    if (g.consumedMessageId !== null) {
      if (seenMsgs.has(g.consumedMessageId)) {
        return { ok: false, reason: "duplicate-consumed-message-id" };
      }
      seenMsgs.add(g.consumedMessageId);
    }
    seenRefs.add(g.ref);
    seenRunIds.add(g.runId);
    seenWaitIds.add(g.waitId);
    grants.push(g);
  }
  return { ok: true, grants };
}
