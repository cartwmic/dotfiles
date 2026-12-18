// Pure standing-approval domain module (AGENT-441 v3).
// Zero I/O, zero clock, zero environment reads: callers pass parsed inputs, snapshots, and current UTC instant.
// Written with `export function` and `export type` only so tests/t3-workflows/ts_loader.js loads it directly.
import { createHash } from "node:crypto";

export type StandingDecisionKind = "approve-plan" | "approve-adopt-intent" | "approve-merge";

export type StandingRefusalContext = {
  schema: 1;
  reason: string;
  termsAvailable: boolean;
  termsUnavailableReason: string | null;
  grantId: string | null;
  grantDigest: string | null;
  terms: GrantTerms | null;
};

export type GrantTerms = {
  schema: 1;
  grantId: string;
  repo: string;
  profile: string;
  allowedDecisions: StandingDecisionKind[];
  automaticAuthorityNotice: string;
  scope: string;
  exclusions: string[];
  expiresAtUtc: string;
  revokeCommand: string;
};

export type GrantCreationEvidence = {
  schema: 2;
  ref: string;
  runId: string;
  waitId: string;
  workflow: string;
  openedAt: string;
  answeredAt: string | null;
  answeredBy: string | null;
  choice: string | null;
  choiceValid: boolean | null;
  rawChoice?: string | null;
  session: { id: string; deviceType: string } | null;
  ownerMessage: {
    id: string;
    createdBy: string | null;
    creationSource: string | null;
    createdAt: string | null;
    text: string | null;
  } | null;
  inputJson: Record<string, unknown>;
  requestJson: Record<string, unknown>;
  resultJson: Record<string, unknown>;
};

export type VerifiedGrant = {
  schema: 1;
  grantId: string;
  digest: string;
  terms: GrantTerms;
  ref: string;
  runId: string;
  waitId: string;
  openedAt: string;
  answeredAt: string;
  signingMethod: "click-session" | "human-message";
  consumedMessageId: string | null;
  creationEvidence?: GrantCreationEvidence;
};

export type RevocationEntry = {
  schema: 1;
  seq: number;
  utc: string;
  grantId: string;
  digest: string;
  prevDigest: string;
  entryDigest: string;
  actor: string;
};

export type HoldEntry = {
  schema: 1;
  utc: string;
  decisionInstance: string;
  workflowRunId: string;
  decisionKind: string;
  repo: string;
  targetDigest: string;
  kind: "hold" | "stop";
  ownerRef: string;
};

export type RawDiffEntry = {
  oldMode: string;
  newMode: string;
  oldSha: string;
  newSha: string;
  status: string;
  path: string;
  oldPath?: string;
};

export type SnapshotBundle = {
  schema: 1;
  snapshotSha256: string;
  intentSha256: string;
  termsSha256: string;
  planSha256: string;
  casesSha256: string;
  rosterSha256: string;
  lineMap: Record<string, number>;
  digests: Record<string, string>;
};

const HEX40 = /^[0-9a-f]{40}$/;
const HEX64 = /^[0-9a-f]{64}$/;
const UTC_PATTERN = /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,3})?Z$/;
const ALLOWED_DECISIONS: StandingDecisionKind[] = ["approve-plan", "approve-adopt-intent", "approve-merge"];

const PROTECTED_PREFIXES = [
  "dot_local/share/agent-harness/obligation_kernel/",
  "dot_local/share/agent-harness/workflow_clients/",
  "dot_local/share/agent-harness/hooks/",
  "dot_local/share/agent-harness/seats/",
  "dot_t3/workflows/",
  "dot_local/user_scripts/",
  ".github/workflows/",
];

const PROTECTED_EXACT = new Set([
  "dot_local/bin/executable_owner-answers",
  "dot_local/bin/executable_obl",
  "dot_local/bin/executable_vouch",
  "dot_local/bin/executable_decision-answer",
  "dot_local/bin/executable_dotfiles-apply",
  ".chezmoiremove",
]);

const LIFECYCLE_PREFIX = /^(?:run_once_|run_onchange_|run_after_|run_before_)/;

function isObj(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function sha256Hex(text: string): string {
  return createHash("sha256").update(text, "utf8").digest("hex");
}

function canonicalValue(v: unknown): unknown {
  if (Array.isArray(v)) return v.map(canonicalValue);
  if (isObj(v)) {
    const out: Record<string, unknown> = {};
    for (const k of Object.keys(v).sort()) {
      if (v[k] !== undefined) out[k] = canonicalValue(v[k]);
    }
    return out;
  }
  return v;
}

/** Deterministic sorted-key UTF-8 JSON bytes for canonical hashing. */
export function canonicalJson(v: unknown): string {
  return JSON.stringify(canonicalValue(v));
}

/** Parse and calendar-validate a strict UTC timestamp string; returns ms or undefined. */
export function parseUtcMs(v: unknown): number | undefined {
  if (typeof v !== "string" || !UTC_PATTERN.test(v)) return undefined;
  const ms = Date.parse(v);
  if (!Number.isFinite(ms)) return undefined;
  const [seconds, fraction = ""] = v.slice(0, -1).split(".");
  return new Date(ms).toISOString() === seconds + "." + fraction.padEnd(3, "0") + "Z" ? ms : undefined;
}

/** Mirrors decision.ts:64-93 safeChoiceId + normaliseChoices so creation validates exact choice fidelity. */
export function decisionSafeChoiceId(text: string, n: number): string {
  const id = String(text)
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 40)
    .replace(/-+$/g, "");
  return id === "" ? `choice-${n}` : id;
}

export function expectedDecisionChoices(raw: unknown): Array<{ value: string; description?: string; requireReason?: boolean }> {
  const out: Array<{ value: string; description?: string; requireReason?: boolean }> = [];
  const seen = new Set<string>(["other"]);
  const list = Array.isArray(raw) ? raw : [];
  list.forEach((c: any, i: number) => {
    const text = typeof c === "string" ? c : String(c?.value ?? "");
    const id = decisionSafeChoiceId(text, i + 1);
    if (seen.has(id)) return;
    seen.add(id);
    const own = typeof c === "object" && c !== null && typeof c.description === "string" ? c.description.trim() : "";
    const description = id !== text ? (own ? `${text} — ${own}` : text) : own;
    const choice: { value: string; description?: string; requireReason?: boolean } = { value: id };
    if (description !== "") choice.description = description;
    if (typeof c === "object" && c !== null && c.requireReason === true) choice.requireReason = true;
    out.push(choice);
  });
  out.push({ value: "other", description: "None of these: say what you want", requireReason: true });
  return out;
}

/** Validate and canonicalize grant terms. Computes digest over unambiguous versioned bytes. */
export function canonicalGrantTerms(raw: unknown): { ok: true; terms: GrantTerms; canonicalBytes: string; digest: string } | { ok: false; reason: string } {
  if (!isObj(raw)) return { ok: false, reason: "terms-not-object" };
  if (raw.schema !== 1) return { ok: false, reason: "terms-schema" };
  const str = (k: string) => (typeof raw[k] === "string" && (raw[k] as string).trim() !== "" ? (raw[k] as string) : null);
  const grantId = str("grantId");
  const repo = str("repo");
  const profile = str("profile");
  const automaticAuthorityNotice = str("automaticAuthorityNotice");
  const scope = str("scope");
  const expiresAtUtc = str("expiresAtUtc");
  const revokeCommand = str("revokeCommand");
  if (!grantId || !repo || !profile || !automaticAuthorityNotice || !scope || !expiresAtUtc || !revokeCommand) {
    return { ok: false, reason: "terms-missing-field" };
  }
  if (!/^[a-z0-9][a-z0-9._-]{1,63}$/.test(grantId)) return { ok: false, reason: "terms-bad-grant-id" };
  if (!/^[^/\s]+\/[^/\s]+$/.test(repo)) return { ok: false, reason: "terms-bad-repo" };
  if (parseUtcMs(expiresAtUtc) === undefined) return { ok: false, reason: "terms-bad-expiry" };
  if (revokeCommand !== `obl grant revoke ${grantId}`) return { ok: false, reason: "terms-bad-revoke-cmd" };
  if (!Array.isArray(raw.allowedDecisions) || raw.allowedDecisions.length === 0) return { ok: false, reason: "terms-no-decisions" };
  const decisions: StandingDecisionKind[] = [];
  for (const d of raw.allowedDecisions) {
    if (typeof d !== "string" || !ALLOWED_DECISIONS.includes(d as StandingDecisionKind)) {
      return { ok: false, reason: "terms-bad-decision" };
    }
    if (!decisions.includes(d as StandingDecisionKind)) decisions.push(d as StandingDecisionKind);
  }
  if (!Array.isArray(raw.exclusions) || raw.exclusions.length === 0 || !raw.exclusions.every((e) => typeof e === "string" && e.trim() !== "")) {
    return { ok: false, reason: "terms-bad-exclusions" };
  }
  const terms: GrantTerms = {
    schema: 1,
    grantId,
    repo,
    profile,
    allowedDecisions: decisions,
    automaticAuthorityNotice,
    scope,
    exclusions: raw.exclusions as string[],
    expiresAtUtc,
    revokeCommand,
  };
  const canonicalBytes = canonicalJson(terms);
  const digest = sha256Hex(canonicalBytes);
  return { ok: true, terms, canonicalBytes, digest };
}

/** Format the immutable decision card body displaying full terms, exclusions, digest, expiry, and revoke command inline. */
export function formatGrantCardText(terms: GrantTerms, digest: string): string {
  return [
    `Standing approval grant ${terms.grantId}`,
    `Repository: ${terms.repo} | Profile: ${terms.profile}`,
    `Allowed decisions: ${terms.allowedDecisions.join(", ")}`,
    `Authority: ${terms.automaticAuthorityNotice}`,
    `Expires (UTC): ${terms.expiresAtUtc}`,
    `Grant ID: ${terms.grantId}`,
    `Digest (sha256): ${digest}`,
    `Revoke command: ${terms.revokeCommand}`,
    `Scope: ${terms.scope}`,
    `Exclusions:\n${terms.exclusions.map((e) => `- ${e}`).join("\n")}`,
  ].join("\n");
}

/**
 * Verify disposable or real grant creation from immutable capture + finalized store evidence.
 * Enforces every AGENT-441 v3 creation rule against decision.ts normaliseChoices.
 */
export function verifyGrantCreation(
  rawTerms: unknown,
  ev: unknown,
  consumedMessageIds: ReadonlySet<string>,
): { ok: true; grant: VerifiedGrant } | { ok: false; reason: string } {
  const ct = canonicalGrantTerms(rawTerms);
  if (!ct.ok) return ct;
  const { terms, digest } = ct;
  if (!isObj(ev) || ev.schema !== 2) return { ok: false, reason: "bad-evidence-schema" };
  if (ev.workflow !== "decision") return { ok: false, reason: "wrong-workflow" };
  if (typeof ev.ref !== "string" || typeof ev.runId !== "string" || typeof ev.waitId !== "string") {
    return { ok: false, reason: "missing-capture-ids" };
  }
  if (ev.ref !== `t3:${ev.runId}:decision`) return { ok: false, reason: "ref-mismatch" };
  const openedMs = parseUtcMs(ev.openedAt);
  const answeredMs = parseUtcMs(ev.answeredAt);
  if (openedMs === undefined || answeredMs === undefined || !(openedMs <= answeredMs)) {
    return { ok: false, reason: "pending-or-bad-timestamps" };
  }
  if (typeof ev.answeredBy !== "string" || ev.answeredBy.trim() === "") {
    return { ok: false, reason: "missing-actor" };
  }
  if (!isObj(ev.inputJson) || !isObj(ev.requestJson) || !isObj(ev.resultJson)) {
    return { ok: false, reason: "missing-captured-json" };
  }
  // Reject links replacing terms or editable links on grant cards.
  if (ev.inputJson.links !== undefined && (!Array.isArray(ev.inputJson.links) || ev.inputJson.links.length > 0)) {
    return { ok: false, reason: "links-forbidden-on-grant" };
  }
  if (Array.isArray(ev.requestJson.links) && ev.requestJson.links.length > 0) {
    return { ok: false, reason: "links-forbidden-on-grant" };
  }
  // Validate caller choices against decision.ts normalization traps.
  const rawChoices = ev.inputJson.choices;
  if (!Array.isArray(rawChoices) || rawChoices.length === 0) return { ok: false, reason: "empty-choices" };
  const seenNormalized = new Set<string>();
  let signGrantCount = 0;
  for (let i = 0; i < rawChoices.length; i++) {
    const c = rawChoices[i];
    const orig = typeof c === "string" ? c : isObj(c) && typeof c.value === "string" ? c.value : null;
    if (orig === null || orig.trim() === "") return { ok: false, reason: "malformed-choice" };
    const norm = decisionSafeChoiceId(orig, i + 1);
    if (orig.trim().toLowerCase() === "other" || norm === "other") {
      return { ok: false, reason: "caller-supplied-other-forbidden" };
    }
    if (seenNormalized.has(norm)) return { ok: false, reason: "choice-normalization-collision" };
    seenNormalized.add(norm);
    if (orig === "sign-grant" && norm === "sign-grant") {
      signGrantCount += 1;
    }
  }
  if (signGrantCount !== 1 || rawChoices.length !== 1) {
    return { ok: false, reason: "requires-single-literal-sign-grant" };
  }
  // Validate grant card key matching decision.ts payload.
  const expectedKey = `grant-${terms.grantId}`;
  if (ev.inputJson.key !== expectedKey) {
    return { ok: false, reason: "input-key-mismatch" };
  }
  // Captured request_json must match actual decision.ts + T3.ask output:
  // choices is string[], choiceDetails holds choices with description/requireReason,
  // kind is "decision", and data carries key, decision, and normaliseChoices.
  const expectedChoices = expectedDecisionChoices(rawChoices);
  const expectedChoiceValues = expectedChoices.map((c) => c.value);
  const expectedChoiceDetails = expectedChoices.filter((c) => c.description !== undefined || c.requireReason === true);
  if (ev.requestJson.kind !== "decision") {
    return { ok: false, reason: "request-kind-mismatch" };
  }
  if (canonicalJson(ev.requestJson.choices) !== canonicalJson(expectedChoiceValues)) {
    return { ok: false, reason: "request-choices-mismatch" };
  }
  const reqDetails = ev.requestJson.choiceDetails ?? [];
  if (canonicalJson(reqDetails) !== canonicalJson(expectedChoiceDetails)) {
    return { ok: false, reason: "request-choice-details-mismatch" };
  }
  const reqData = isObj(ev.requestJson.data) ? ev.requestJson.data : null;
  if (!reqData || reqData.key !== expectedKey || canonicalJson(reqData.choices) !== canonicalJson(expectedChoices)) {
    return { ok: false, reason: "request-data-mismatch" };
  }
  // Verify exact visible card text (no truncation, no altered terms, full digest, full revoke cmd, all exclusions).
  const expectedCard = formatGrantCardText(terms, digest);
  const inputDecision = typeof ev.inputJson.decision === "string" ? ev.inputJson.decision : "";
  const reqTitle = typeof ev.requestJson.title === "string" ? ev.requestJson.title : "";
  const reqDecisionData = typeof reqData.decision === "string" ? reqData.decision : "";
  if (inputDecision !== expectedCard) return { ok: false, reason: "input-terms-mismatch" };
  if (reqDecisionData !== expectedCard) return { ok: false, reason: "request-data-terms-mismatch" };
  if (!reqTitle.startsWith(`${expectedKey}: ${expectedCard}`)) {
    return { ok: false, reason: "visible-card-terms-missing" };
  }
  // Verify final answer is literally sign-grant and valid.
  if (ev.choice !== "sign-grant" || ev.resultJson.choice !== "sign-grant") {
    return { ok: false, reason: "choice-not-sign-grant" };
  }
  if (ev.choiceValid === false || ev.resultJson.choiceValid === false) {
    return { ok: false, reason: "choice-invalid" };
  }
  const creationEvidence = ev as GrantCreationEvidence;
  // Verify human signing path: click session OR exact whole-message `sign grant <id> <sha256>`.
  const sess = isObj(ev.session) ? ev.session : null;
  if (sess !== null && typeof sess.id === "string" && sess.id !== "" && (sess.deviceType === "mobile" || sess.deviceType === "desktop")) {
    return {
      ok: true,
      grant: {
        schema: 1,
        grantId: terms.grantId,
        digest,
        terms,
        ref: ev.ref,
        runId: ev.runId,
        waitId: ev.waitId,
        openedAt: ev.openedAt as string,
        answeredAt: ev.answeredAt as string,
        signingMethod: "click-session",
        consumedMessageId: null,
        creationEvidence,
      },
    };
  }
  const msg = isObj(ev.ownerMessage) ? ev.ownerMessage : null;
  if (msg === null || typeof msg.id !== "string" || msg.id === "") {
    return { ok: false, reason: "missing-human-proof" };
  }
  if (consumedMessageIds.has(msg.id)) return { ok: false, reason: "replayed-message-id" };
  if (msg.createdBy !== "user" || (msg.creationSource !== "mobile" && msg.creationSource !== "web")) {
    return { ok: false, reason: "not-human-message" };
  }
  const msgMs = parseUtcMs(msg.createdAt);
  if (msgMs === undefined || !(openedMs < msgMs && msgMs < answeredMs)) {
    return { ok: false, reason: "message-outside-window" };
  }
  const expectedMsg = `sign grant ${terms.grantId} ${digest}`;
  if (msg.text !== expectedMsg) {
    return { ok: false, reason: "message-text-mismatch" };
  }
  return {
    ok: true,
    grant: {
      schema: 1,
      grantId: terms.grantId,
      digest,
      terms,
      ref: ev.ref,
      runId: ev.runId,
      waitId: ev.waitId,
      openedAt: ev.openedAt as string,
      answeredAt: ev.answeredAt as string,
      signingMethod: "human-message",
      consumedMessageId: msg.id,
      creationEvidence,
    },
  };
}

/**
 * Pure verification of a stored grant file against its immutable capture and authoritative store evidence.
 * Refuses self-signed grant files, missing/stripped/altered creationEvidence, capture mismatches, and ID mismatches.
 */
export function verifyStoredGrantProvenance(
  storedGrant: unknown,
  expectedGrantId: string,
  capture: unknown,
  storeEvidence: unknown,
  otherConsumedMessageIds: ReadonlySet<string>,
): { ok: true; grant: VerifiedGrant } | { ok: false; reason: string } {
  if (!isObj(storedGrant) || storedGrant.schema !== 1) {
    return { ok: false, reason: "corrupt-grant-file" };
  }
  if (storedGrant.grantId !== expectedGrantId) {
    return { ok: false, reason: "grant-id-filename-mismatch" };
  }
  const ct = canonicalGrantTerms(storedGrant.terms);
  if (!ct.ok || ct.terms.grantId !== expectedGrantId || storedGrant.digest !== ct.digest) {
    return { ok: false, reason: "corrupt-grant-terms" };
  }
  if (!isObj(storedGrant.creationEvidence)) {
    return { ok: false, reason: "missing-grant-creation-proof" };
  }
  const evCheck = verifyGrantCreation(storedGrant.terms, storedGrant.creationEvidence, otherConsumedMessageIds);
  if (!evCheck.ok) {
    return { ok: false, reason: `stored-creation-proof-invalid:${evCheck.reason}` };
  }
  const vg = evCheck.grant;
  if (
    storedGrant.ref !== vg.ref ||
    storedGrant.runId !== vg.runId ||
    storedGrant.waitId !== vg.waitId ||
    storedGrant.openedAt !== vg.openedAt ||
    storedGrant.answeredAt !== vg.answeredAt ||
    storedGrant.signingMethod !== vg.signingMethod ||
    (storedGrant.consumedMessageId ?? null) !== vg.consumedMessageId
  ) {
    return { ok: false, reason: "grant-metadata-mismatch" };
  }
  if (!isObj(capture) || capture.schema !== 1 || capture.workflow !== "decision") {
    return { ok: false, reason: "grant-capture-invalid" };
  }
  if (
    capture.ref !== vg.ref ||
    capture.runId !== vg.runId ||
    capture.waitId !== vg.waitId ||
    capture.openedAt !== vg.openedAt ||
    !isObj(capture.inputJson) ||
    !isObj(capture.requestJson)
  ) {
    return { ok: false, reason: "grant-capture-mismatch" };
  }
  if (
    canonicalJson(capture.inputJson) !== canonicalJson(vg.creationEvidence!.inputJson) ||
    canonicalJson(capture.requestJson) !== canonicalJson(vg.creationEvidence!.requestJson)
  ) {
    return { ok: false, reason: "grant-capture-bytes-mismatch" };
  }
  const storeCheck = verifyGrantCreation(storedGrant.terms, storeEvidence, otherConsumedMessageIds);
  if (!storeCheck.ok) {
    return { ok: false, reason: `store-evidence-invalid:${storeCheck.reason}` };
  }
  if (canonicalJson(storeEvidence) !== canonicalJson(storedGrant.creationEvidence)) {
    return { ok: false, reason: "store-evidence-mismatch" };
  }
  return { ok: true, grant: vg };
}

/** Hash-chain digest for revocations.jsonl entries. */
export function revocationEntryDigest(entry: Omit<RevocationEntry, "entryDigest">): string {
  return sha256Hex(canonicalJson(entry));
}

/** Fold revocations.jsonl fail-closed. Missing/unreadable/inconsistent/rolled-back state yields ok: false ("unknown"). */
export function foldRevocations(text: string | null): { ok: true; entries: RevocationEntry[]; byGrantId: Map<string, RevocationEntry> } | { ok: false; reason: string } {
  if (text === null) return { ok: false, reason: "revocation-history-missing" };
  if (text === "") return { ok: true, entries: [], byGrantId: new Map() };
  if (!text.endsWith("\n")) return { ok: false, reason: "revocation-history-truncated" };
  const lines = text.slice(0, -1).split("\n");
  const entries: RevocationEntry[] = [];
  const byGrantId = new Map<string, RevocationEntry>();
  let prevDigest = "0".repeat(64);
  for (let i = 0; i < lines.length; i++) {
    if (lines[i] === "") return { ok: false, reason: "revocation-history-blank-line" };
    let raw: unknown;
    try {
      raw = JSON.parse(lines[i]);
    } catch {
      return { ok: false, reason: "revocation-history-corrupt-json" };
    }
    if (!isObj(raw) || raw.schema !== 1 || raw.seq !== i + 1 || parseUtcMs(raw.utc) === undefined) {
      return { ok: false, reason: "revocation-history-seq-or-utc" };
    }
    if (typeof raw.grantId !== "string" || raw.grantId === "" || !HEX64.test(String(raw.digest ?? ""))) {
      return { ok: false, reason: "revocation-history-bad-grant" };
    }
    if (raw.prevDigest !== prevDigest || !HEX64.test(String(raw.entryDigest ?? "")) || typeof raw.actor !== "string" || raw.actor === "") {
      return { ok: false, reason: "revocation-history-chain-break" };
    }
    const computed = revocationEntryDigest({
      schema: 1,
      seq: raw.seq as number,
      utc: raw.utc as string,
      grantId: raw.grantId as string,
      digest: raw.digest as string,
      prevDigest: raw.prevDigest as string,
      actor: raw.actor as string,
    });
    if (computed !== raw.entryDigest) return { ok: false, reason: "revocation-history-digest-mismatch" };
    const entry = raw as RevocationEntry;
    entries.push(entry);
    if (!byGrantId.has(entry.grantId)) byGrantId.set(entry.grantId, entry);
    prevDigest = entry.entryDigest;
  }
  return { ok: true, entries, byGrantId };
}

/** Fold holds.jsonl fail-closed. Missing file is treated as empty only if explicitly absent (initialized dir), unreadable/corrupt fails closed. */
export function foldHolds(text: string | null): { ok: true; entries: HoldEntry[]; byInstance: Map<string, HoldEntry[]> } | { ok: false; reason: string } {
  if (text === null) return { ok: false, reason: "holds-history-missing" };
  if (text === "") return { ok: true, entries: [], byInstance: new Map() };
  if (!text.endsWith("\n")) return { ok: false, reason: "holds-history-truncated" };
  const lines = text.slice(0, -1).split("\n");
  const entries: HoldEntry[] = [];
  const byInstance = new Map<string, HoldEntry[]>();
  for (const line of lines) {
    if (line === "") return { ok: false, reason: "holds-history-blank-line" };
    let raw: unknown;
    try {
      raw = JSON.parse(line);
    } catch {
      return { ok: false, reason: "holds-history-corrupt-json" };
    }
    if (!isObj(raw) || raw.schema !== 1 || parseUtcMs(raw.utc) === undefined || (raw.kind !== "hold" && raw.kind !== "stop")) {
      return { ok: false, reason: "holds-history-malformed" };
    }
    for (const k of ["decisionInstance", "workflowRunId", "decisionKind", "repo", "targetDigest", "ownerRef"]) {
      if (typeof raw[k] !== "string" || (raw[k] as string).trim() === "") {
        return { ok: false, reason: "holds-history-missing-field" };
      }
    }
    const entry = raw as HoldEntry;
    entries.push(entry);
    const list = byInstance.get(entry.decisionInstance) ?? [];
    list.push(entry);
    byInstance.set(entry.decisionInstance, list);
  }
  return { ok: true, entries, byInstance };
}

/** Select the single active grant covering (repo, profile, decisionKind, nowUtc). Never combines grants; >1 is ambiguous -> refuse. */
export function selectActiveGrant(
  grants: readonly VerifiedGrant[],
  revocationsText: string | null,
  holdsText: string | null,
  query: { repo: string; profile: string; decisionKind: StandingDecisionKind; nowUtc: string; decisionInstance?: string; workflowRunId?: string },
): { ok: true; grant: VerifiedGrant } | { ok: false; reason: string } {
  const nowMs = parseUtcMs(query.nowUtc);
  if (nowMs === undefined) return { ok: false, reason: "bad-now-utc" };
  const rev = foldRevocations(revocationsText);
  if (!rev.ok) return { ok: false, reason: rev.reason };
  const holds = foldHolds(holdsText);
  if (!holds.ok) return { ok: false, reason: holds.reason };
  if (query.decisionInstance !== undefined && (holds.byInstance.get(query.decisionInstance)?.length ?? 0) > 0) {
    return { ok: false, reason: "human-hold-recorded" };
  }
  if (query.workflowRunId !== undefined && holds.entries.some((h) => h.workflowRunId === query.workflowRunId && h.decisionKind === query.decisionKind)) {
    return { ok: false, reason: "human-hold-recorded" };
  }
  const active: VerifiedGrant[] = [];
  for (const g of grants) {
    const ct = canonicalGrantTerms(g.terms);
    if (!ct.ok || ct.digest !== g.digest) return { ok: false, reason: "corrupt-grant-store" };
    if (rev.byGrantId.has(g.grantId)) continue;
    const expMs = parseUtcMs(g.terms.expiresAtUtc);
    if (expMs === undefined || nowMs >= expMs) continue;
    if (g.terms.repo.toLowerCase() !== query.repo.toLowerCase()) continue;
    if (g.terms.profile !== query.profile) continue;
    if (!g.terms.allowedDecisions.includes(query.decisionKind)) continue;
    active.push(g);
  }
  if (active.length === 0) return { ok: false, reason: "no-active-grant" };
  if (active.length > 1) return { ok: false, reason: "ambiguous-grants" };
  return { ok: true, grant: active[0] };
}

/** Normalize a repo-relative POSIX path, rejecting absolute paths, `..`, `.` segments, empty paths, NUL, and glob wildcards. */
export function normalizeRepoRelativePath(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  if (raw.includes("\0") || raw.includes("\\")) return null;
  let p = raw.trim();
  if (p.startsWith("./")) p = p.slice(2);
  if (p === "" || p.startsWith("/") || p.endsWith("/")) return null;
  if (/[*?[\]]/.test(p)) return null;
  const parts = p.split("/");
  if (parts.some((seg) => seg === "" || seg === "." || seg === "..")) return null;
  return parts.join("/");
}

/** True when a repo-relative path belongs to the protected-path manifest. */
export function isProtectedStandingPath(relPath: string): boolean {
  if (PROTECTED_EXACT.has(relPath)) return true;
  if (PROTECTED_PREFIXES.some((prefix) => relPath.startsWith(prefix))) return true;
  const parts = relPath.split("/");
  return parts.some((seg) => LIFECYCLE_PREFIX.test(seg));
}

/** Parse `git diff --raw -z` output (supports `--no-renames` and `-M`/`-C`). Fails closed on truncation, unknown status, or bad paths. */
export function parseRawDiffZ(raw: string): { ok: true; entries: RawDiffEntry[] } | { ok: false; reason: string } {
  if (raw === "") return { ok: true, entries: [] };
  if (!raw.endsWith("\0")) return { ok: false, reason: "diff-truncated" };
  const tokens = raw.slice(0, -1).split("\0");
  const entries: RawDiffEntry[] = [];
  let i = 0;
  while (i < tokens.length) {
    const meta = tokens[i++];
    if (!meta || !meta.startsWith(":")) return { ok: false, reason: "diff-malformed-header" };
    const m = /^:([0-7]{6}) ([0-7]{6}) ([0-9a-f]{40}) ([0-9a-f]{40}) ([A-Z][0-9]*)$/.exec(meta);
    if (!m) return { ok: false, reason: "diff-malformed-meta" };
    const [, oldMode, newMode, oldSha, newSha, status] = m;
    if (status.startsWith("R") || status.startsWith("C")) {
      const oldRaw = tokens[i++];
      const newRaw = tokens[i++];
      const oldNorm = normalizeRepoRelativePath(oldRaw);
      const newNorm = normalizeRepoRelativePath(newRaw);
      if (!oldNorm || !newNorm) return { ok: false, reason: "diff-invalid-rename-path" };
      entries.push({ oldMode, newMode, oldSha, newSha, status, oldPath: oldNorm, path: newNorm });
    } else {
      const rawPath = tokens[i++];
      const norm = normalizeRepoRelativePath(rawPath);
      if (!norm) return { ok: false, reason: "diff-invalid-path" };
      entries.push({ oldMode, newMode, oldSha, newSha, status, path: norm });
    }
  }
  return { ok: true, entries };
}

/**
 * Pure structural check for pre-build `approve-plan` (design-principles.md §8: observable facts only, zero prose heuristics).
 */
export function checkStructuralPlan(input: {
  intendedPaths: unknown;
  waiversCount: number;
  hasIntentOverride: boolean;
  blockersCount: number;
  liveRequirements: unknown;
  deployRequested?: boolean;
  liveHostChange?: boolean;
}): { ok: true; paths: string[] } | { ok: false; reason: string } {
  if (input.waiversCount > 0) return { ok: false, reason: "waivers-forbidden" };
  if (input.hasIntentOverride) return { ok: false, reason: "intent-override-forbidden" };
  if (input.blockersCount > 0) return { ok: false, reason: "blockers-present" };
  if (!Array.isArray(input.liveRequirements) || input.liveRequirements.length > 0) {
    return { ok: false, reason: "live-requirements-forbidden" };
  }
  if (input.deployRequested === true || input.liveHostChange === true) {
    return { ok: false, reason: "live-host-or-deploy-forbidden" };
  }
  if (!Array.isArray(input.intendedPaths) || input.intendedPaths.length === 0) {
    return { ok: false, reason: "unknown-proposed-paths" };
  }
  const normalized: string[] = [];
  for (const p of input.intendedPaths) {
    const norm = normalizeRepoRelativePath(p);
    if (!norm) return { ok: false, reason: "invalid-proposed-path" };
    if (isProtectedStandingPath(norm)) return { ok: false, reason: "protected-path-in-plan" };
    if (!normalized.includes(norm)) normalized.push(norm);
  }
  return { ok: true, paths: normalized };
}

/**
 * Pure structural check for actual Git diffs (`approve-adopt-intent`, `approve-merge`, post-build recheck).
 * Refuses deletions, unmerged/unknown statuses, symlinks, submodules, mode changes, non-test new executables, protected paths, and empty diffs.
 */
export function checkStructuralDiff(input: {
  rawDiffZ: string | null;
  waiversCount: number;
  hasIntentOverride?: boolean;
  hasCloseoutOverride?: boolean;
  liveRequirements: unknown;
  deployRequested?: boolean;
  liveHostChange?: boolean;
}): { ok: true; paths: string[] } | { ok: false; reason: string } {
  if (input.waiversCount > 0) return { ok: false, reason: "waivers-forbidden" };
  if (input.hasIntentOverride) return { ok: false, reason: "intent-override-forbidden" };
  if (input.hasCloseoutOverride) return { ok: false, reason: "closeout-override-forbidden" };
  if (!Array.isArray(input.liveRequirements) || input.liveRequirements.length > 0) {
    return { ok: false, reason: "live-requirements-forbidden" };
  }
  if (input.deployRequested === true || input.liveHostChange === true) {
    return { ok: false, reason: "live-host-or-deploy-forbidden" };
  }
  if (input.rawDiffZ === null) return { ok: false, reason: "diff-unreadable" };
  const parsed = parseRawDiffZ(input.rawDiffZ);
  if (!parsed.ok) return parsed;
  if (parsed.entries.length === 0) return { ok: false, reason: "empty-diff" };

  const paths: string[] = [];
  for (const e of parsed.entries) {
    if (e.status === "D") return { ok: false, reason: "file-deletion-forbidden" };
    if (!/^(?:A|M|T|R[0-9]*|C[0-9]*)$/.test(e.status)) {
      return { ok: false, reason: `unsupported-diff-status:${e.status}` };
    }
    if (e.oldMode === "120000" || e.newMode === "120000") {
      return { ok: false, reason: "symlink-forbidden" };
    }
    if (e.oldMode === "160000" || e.newMode === "160000") {
      return { ok: false, reason: "submodule-forbidden" };
    }
    if (e.oldMode !== "000000" && e.newMode !== "000000" && e.oldMode !== e.newMode) {
      return { ok: false, reason: "mode-change-forbidden" };
    }
    if (e.oldMode === "000000" && e.newMode === "100755" && !e.path.startsWith("tests/")) {
      return { ok: false, reason: "new-executable-outside-tests-forbidden" };
    }
    if (isProtectedStandingPath(e.path)) {
      return { ok: false, reason: `protected-path:${e.path}` };
    }
    if (e.oldPath && isProtectedStandingPath(e.oldPath)) {
      return { ok: false, reason: `protected-path:${e.oldPath}` };
    }
    if (!paths.includes(e.path)) paths.push(e.path);
    if (e.oldPath && !paths.includes(e.oldPath)) paths.push(e.oldPath);
  }
  return { ok: true, paths };
}

/** Count lines of a non-Git document using LF line boundaries (at least 1 line for non-empty content). */
export function lineCountOf(text: string): number {
  if (text === "") return 0;
  const trimmed = text.endsWith("\n") ? text.slice(0, -1) : text;
  return trimmed === "" ? 1 : trimmed.split("\n").length;
}

/** Freeze immutable bytes and SHA-256 digests for non-Git plan/adopt/merge snapshots. */
export function buildSnapshotBundle(docs: {
  intent: string;
  termsCanonical: string;
  plan?: string;
  cases?: string;
  diff?: string;
  rosterCanonical: string;
}): SnapshotBundle {
  const lineMap: Record<string, number> = {
    "intent.md": Math.max(1, lineCountOf(docs.intent)),
    "terms.json": Math.max(1, lineCountOf(docs.termsCanonical)),
  };
  const digests: Record<string, string> = {
    "intent.md": sha256Hex(docs.intent),
    "terms.json": sha256Hex(docs.termsCanonical),
  };
  if (docs.plan !== undefined) {
    lineMap["plan.md"] = Math.max(1, lineCountOf(docs.plan));
    digests["plan.md"] = sha256Hex(docs.plan);
  }
  if (docs.cases !== undefined) {
    lineMap["cases.json"] = Math.max(1, lineCountOf(docs.cases));
    digests["cases.json"] = sha256Hex(docs.cases);
  }
  if (docs.diff !== undefined) {
    lineMap["diff.patch"] = Math.max(1, lineCountOf(docs.diff));
    digests["diff.patch"] = sha256Hex(docs.diff);
  }
  const intentSha256 = digests["intent.md"];
  const termsSha256 = digests["terms.json"];
  const planSha256 = digests["plan.md"] ?? sha256Hex("");
  const casesSha256 = digests["cases.json"] ?? sha256Hex("");
  const rosterSha256 = sha256Hex(docs.rosterCanonical);
  const snapshotSha256 = sha256Hex(canonicalJson({ digests, rosterSha256 }));
  return {
    schema: 1,
    snapshotSha256,
    intentSha256,
    termsSha256,
    planSha256,
    casesSha256,
    rosterSha256,
    lineMap,
    digests,
  };
}

/** Validate non-Git citations strictly against a frozen snapshot's lineMap. */
export function verifySnapshotCitations(
  citations: unknown,
  lineMap: Record<string, number>,
): boolean {
  if (!Array.isArray(citations) || citations.length === 0) return false;
  for (const c of citations) {
    if (!isObj(c) || typeof c.file !== "string" || !Object.hasOwn(lineMap, c.file)) return false;
    const maxLine = lineMap[c.file];
    if (!Number.isInteger(c.line) || (c.line as number) < 1 || (c.line as number) > maxLine) return false;
  }
  return true;
}

/**
 * Reconstruct historical standing provenance for a completed change record (`hop === 0`).
 * Proves the grant was valid at authorization AND remained unrevoked, unheld, and unexpired through record completion.
 * Provably later revocation or expiry preserves historical validity only; pre-completion revocation or uncertain order fails.
 */
export function verifyHistoricalProvenance(input: {
  grant: VerifiedGrant;
  authorizedAtUtc: string;
  recordCompletedAtUtc: string;
  revocationsText: string | null;
  holdsText: string | null;
  decisionInstance: string;
  workflowRunId: string;
  decisionKind: "approve-plan" | "approve-adopt-intent";
}): { ok: true } | { ok: false; reason: string } {
  const ct = canonicalGrantTerms(input.grant.terms);
  if (!ct.ok || ct.digest !== input.grant.digest) return { ok: false, reason: "corrupt-grant" };
  const authMs = parseUtcMs(input.authorizedAtUtc);
  const recMs = parseUtcMs(input.recordCompletedAtUtc);
  const grantAnsMs = parseUtcMs(input.grant.answeredAt);
  const expMs = parseUtcMs(input.grant.terms.expiresAtUtc);
  if (authMs === undefined || recMs === undefined || grantAnsMs === undefined || expMs === undefined) {
    return { ok: false, reason: "uncertain-provenance-timestamps" };
  }
  if (!(grantAnsMs <= authMs && authMs <= recMs)) {
    return { ok: false, reason: "ambiguous-authorization-order" };
  }
  if (recMs >= expMs) {
    return { ok: false, reason: "expired-before-record-completion" };
  }
  const rev = foldRevocations(input.revocationsText);
  if (!rev.ok) return { ok: false, reason: rev.reason };
  const revoked = rev.byGrantId.get(input.grant.grantId);
  if (revoked !== undefined) {
    const revMs = parseUtcMs(revoked.utc);
    if (revMs === undefined || revMs <= recMs) {
      return { ok: false, reason: "revoked-before-record-completion" };
    }
  }
  const holds = foldHolds(input.holdsText);
  if (!holds.ok) return { ok: false, reason: holds.reason };
  for (const h of holds.entries) {
    const matchesInstance = h.decisionInstance === input.decisionInstance;
    const matchesRun = h.workflowRunId === input.workflowRunId && h.decisionKind === input.decisionKind;
    if (!matchesInstance && !matchesRun) continue;
    const holdMs = parseUtcMs(h.utc);
    if (holdMs === undefined || holdMs <= recMs) {
      return { ok: false, reason: "held-before-record-completion" };
    }
  }
  return { ok: true };
}

function redactSecretsAndInternalPaths(text: string): string {
  return text
    .replace(/\bBearer\s+[A-Za-z0-9._~+/=-]+/gi, "Bearer [redacted]")
    .replace(/\b(?:gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{10,}|sk-[A-Za-z0-9_-]{12,})\b/g, "[redacted]")
    .replace(/\b(token|secret|password|api[_-]?key|authorization)\s*[:=]\s*("[^"]*"|'[^']*'|\S+)/gi, "$1=[redacted]")
    .replace(/(?:file:\/\/)?(?:\/(?:home|Users|tmp|var\/tmp)\/[^\s,;)]+|[^\s,;)]*statev2\.sqlite)/g, "[internal-path]");
}

/** Sanitize owner-visible target pins and signed terms without arbitrary truncation or stack-frame stripping. */
function sanitizeOwnerVisibleText(raw: unknown, opts?: { preserveNewlines?: boolean }): string {
  let text = typeof raw === "string" ? raw : raw === null || raw === undefined ? "" : String(raw);
  if (opts?.preserveNewlines) {
    text = text.replace(/\r\n?/g, "\n").replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+/g, " [control-redacted] ");
    return redactSecretsAndInternalPaths(text);
  }
  text = text.replace(/[\x00-\x1f\x7f]+/g, " ");
  text = redactSecretsAndInternalPaths(text);
  return text.replace(/\s+/g, " ").trim();
}

/** Sanitize diagnostic text for owner-facing decision cards, stripping control chars, stack frames, internal paths, and secrets. */
export function sanitizeStandingText(raw: unknown, maxLen = 240): string {
  let text = typeof raw === "string" ? raw : raw === null || raw === undefined ? "" : String(raw);
  text = text.replace(/[\x00-\x1f\x7f]+/g, " ");
  text = text.replace(/\s+at\s+(?:\S+\s*\([^)]*\)|(?:\/|file:\/\/)\S+).*$/g, " [stack-redacted]");
  text = redactSecretsAndInternalPaths(text);
  text = text.replace(/\s+/g, " ").trim();
  if (Number.isFinite(maxLen) && text.length > maxLen) {
    const marker = " [truncated]";
    text = maxLen > marker.length ? text.slice(0, maxLen - marker.length).trimEnd() + marker : text.slice(0, maxLen).trimEnd();
  }
  return text;
}

/** Sanitize a standing refusal reason code/message, guaranteeing a safe non-empty reason. */
export function sanitizeStandingReason(raw: unknown): string {
  const safe = sanitizeStandingText(raw, 240);
  return safe || "standing-approval-refused";
}

/** Map a pre-selection or untrusted refusal reason to an explicit owner-facing unavailable terms/exclusions explanation. */
export function unavailableTermsReason(refusalReason: string): string {
  const r = sanitizeStandingReason(refusalReason);
  if (r === "no-active-grant") return "absent (no active verified grant)";
  if (r === "ambiguous-grants") return "ambiguous (multiple active grants match; never combined)";
  if (r === "standing-approval-disabled") return "unavailable (standing approval is disabled)";
  if (r === "obligations-mode-not-enforce") return "unavailable (obligations mode is not enforce)";
  if (r.startsWith("profile-not-personal")) return "unavailable (profile is not personal)";
  if (r === "human-hold-recorded") return "unavailable (human hold recorded)";
  if (r.startsWith("revocation-history-") || r.startsWith("holds-history-")) {
    return "untrusted (revocation or hold history unavailable or corrupt)";
  }
  if (
    r.startsWith("corrupt-grant") ||
    r.startsWith("grant-") ||
    r.startsWith("store-evidence-") ||
    r.startsWith("consumed-message") ||
    r.startsWith("missing-grant-") ||
    r === "replayed-message-id" ||
    r.startsWith("duplicate-") ||
    r === "invalid-grant-id"
  ) {
    return "untrusted (grant store verification failed)";
  }
  return "unavailable (no verified active grant)";
}

/** Construct a durable StandingRefusalContext using complete canonical signed grant terms only when verified. */
export function buildStandingRefusalContext(
  reason: string,
  verifiedGrant?: Pick<VerifiedGrant, "grantId" | "digest" | "terms"> | null,
): StandingRefusalContext {
  const safeReason = sanitizeStandingReason(reason);
  if (verifiedGrant !== null && verifiedGrant !== undefined) {
    const ct = isObj(verifiedGrant) ? canonicalGrantTerms(verifiedGrant.terms) : ({ ok: false, reason: "invalid-grant" } as const);
    if (
      ct.ok &&
      typeof verifiedGrant.grantId === "string" &&
      ct.terms.grantId === verifiedGrant.grantId &&
      typeof verifiedGrant.digest === "string" &&
      HEX64.test(verifiedGrant.digest) &&
      ct.digest === verifiedGrant.digest &&
      canonicalJson(verifiedGrant.terms) === ct.canonicalBytes
    ) {
      return {
        schema: 1,
        reason: safeReason,
        termsAvailable: true,
        termsUnavailableReason: null,
        grantId: ct.terms.grantId,
        grantDigest: ct.digest,
        terms: ct.terms,
      };
    }
    return {
      schema: 1,
      reason: safeReason,
      termsAvailable: false,
      termsUnavailableReason: "untrusted (grant terms digest or grant ID mismatch)",
      grantId: null,
      grantDigest: null,
      terms: null,
    };
  }
  return {
    schema: 1,
    reason: safeReason,
    termsAvailable: false,
    termsUnavailableReason: unavailableTermsReason(safeReason),
    grantId: null,
    grantDigest: null,
    terms: null,
  };
}

/** Reconstruct and validate persisted StandingRefusalContext on replay against canonicalGrantTerms digest and grant ID. */
export function normalizeRefusalContext(raw: unknown, fallbackReason: string): StandingRefusalContext {
  const safeFallback = sanitizeStandingReason(fallbackReason);
  if (raw === null || raw === undefined) {
    return buildStandingRefusalContext(safeFallback, null);
  }
  if (!isObj(raw) || raw.schema !== 1 || typeof raw.termsAvailable !== "boolean") {
    return {
      schema: 1,
      reason: safeFallback,
      termsAvailable: false,
      termsUnavailableReason: "untrusted (persisted grant context malformed)",
      grantId: null,
      grantDigest: null,
      terms: null,
    };
  }
  const safeReason = sanitizeStandingReason(raw.reason ?? safeFallback);
  if (raw.termsAvailable === true) {
    const hasParallelFields = "scope" in raw || "exclusions" in raw || "expiresAtUtc" in raw;
    const grantId = typeof raw.grantId === "string" ? raw.grantId : "";
    const grantDigest = typeof raw.grantDigest === "string" && HEX64.test(raw.grantDigest) ? raw.grantDigest : "";
    const ct = !hasParallelFields && isObj(raw.terms) ? canonicalGrantTerms(raw.terms) : ({ ok: false, reason: "invalid-terms" } as const);
    if (
      ct.ok &&
      grantId !== "" &&
      ct.terms.grantId === grantId &&
      grantDigest !== "" &&
      ct.digest === grantDigest &&
      canonicalJson(raw.terms) === ct.canonicalBytes
    ) {
      return {
        schema: 1,
        reason: safeReason,
        termsAvailable: true,
        termsUnavailableReason: null,
        grantId: ct.terms.grantId,
        grantDigest: ct.digest,
        terms: ct.terms,
      };
    }
    return {
      schema: 1,
      reason: safeReason,
      termsAvailable: false,
      termsUnavailableReason: "untrusted (persisted grant context malformed or tampered)",
      grantId: null,
      grantDigest: null,
      terms: null,
    };
  }
  const unavail =
    typeof raw.termsUnavailableReason === "string" && raw.termsUnavailableReason.trim() !== ""
      ? sanitizeStandingText(raw.termsUnavailableReason, 200)
      : unavailableTermsReason(safeReason);
  return {
    schema: 1,
    reason: safeReason,
    termsAvailable: false,
    termsUnavailableReason: unavail,
    grantId: null,
    grantDigest: null,
    terms: null,
  };
}
