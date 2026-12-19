// Trusted in-process standing-approval adapter (AGENT-441 v3).
// Imported directly by change.ts and merge-gate.ts (and tests). Never accepts untrusted caller flags or cached verdicts.
// Written with `export function` and `export type` only so tests/t3-workflows/ts_loader.js loads it directly.
import { createHash } from "node:crypto";
import {
  appendFileSync,
  closeSync,
  constants,
  existsSync,
  fsyncSync,
  mkdirSync,
  openSync,
  readFileSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { acquireFdLockAsync } from "./flock.ts";
import { appendJsonlLocked, ensureGrantsStoreLocked } from "./grants-store.ts";
import { evaluate, ownerNone } from "./kernel.ts";
import type { Contract, Evidence, StandingBinding, StandingSource, Target } from "./kernel.ts";
import { loadVerifiedGrantsFromDisk, verifyGrantOnDiskWithStore } from "./owner-answers.ts";
import {
  buildStandingRefusalContext,
  canonicalJson,
  checkStructuralDiff,
  checkStructuralPlan,
  foldHolds,
  foldRevocations,
  normalizeRefusalContext,
  parseUtcMs,
  sanitizeStandingReason,
  selectActiveGrant,
} from "./standing.ts";
import type { GrantTerms, HoldEntry, StandingDecisionKind, StandingRefusalContext, VerifiedGrant } from "./standing.ts";
import { validateHoldRecord } from "./validate.ts";
import { loadSeatModels } from "../seats/load-seat-models.ts";
import { recordRetryOverrides, standingChecksAreClean } from "../workflow_clients/github-checks.ts";
import type { FullRunEvidence } from "../workflow_clients/github-checks.ts";
import { resolveStandingVotes } from "../workflow_clients/review-acceptance.ts";

export type StandingEvalResult =
  | {
      path: "standing-approved";
      alreadyCommitted: boolean;
      decisionInstance: string;
      grantId: string;
      grantDigest: string;
      exclusions: string[];
      scope: string;
      ciIdentity?: Record<string, unknown>;
    }
  | {
      path: "human-only";
      reason: string;
      decisionInstance: string;
      questionKey: string;
      invalidAnswerConsumed: boolean;
      followupKey: string | null;
      reviseReason: string | null;
      reviewedSnapshotSha256: string | null;
      refusalContext: StandingRefusalContext;
    }
  | {
      path: "already-applied";
      decisionInstance: string;
      reason: string;
    }
  | {
      path: "revoked-after-commit";
      decisionInstance: string;
      reason: string;
      statusPostedId: string | null;
    }
  | {
      path: "blocked";
      decisionInstance: string;
      reason: string;
    };

export type StandingPrepareResult =
  | {
      path: "ready";
      decisionInstance: string;
      grantId: string;
      grantDigest: string;
      scope: string;
      exclusions: string[];
      expiresAtUtc: string;
      terms: GrantTerms | null;
    }
  | Exclude<StandingEvalResult, { path: "standing-approved" } | { path: "already-applied" }>;

function stateBaseDir(): string {
  return process.env.XDG_STATE_HOME ? resolve(process.env.XDG_STATE_HOME) : join(homedir(), ".local", "state");
}

export function grantsStateDir(): string {
  return join(stateBaseDir(), "agent-harness", "obl-grants");
}

export function grantsLockPath(): string {
  return join(grantsStateDir(), "lock");
}

function oblLogPath(): string {
  return process.env.OBL_LOG ? resolve(process.env.OBL_LOG) : join(stateBaseDir(), "agent-harness", "obl.jsonl");
}

function sha256Hex(text: string): string {
  return createHash("sha256").update(text, "utf8").digest("hex");
}

function appendAuditRow(row: Record<string, unknown>): void {
  try {
    const file = oblLogPath();
    mkdirSync(dirname(file), { recursive: true, mode: 0o700 });
    const fd = openSync(file, constants.O_APPEND | constants.O_CREAT | constants.O_WRONLY | constants.O_NOFOLLOW, 0o600);
    try {
      appendFileSync(fd, JSON.stringify({ utc: new Date().toISOString(), ...row }) + "\n");
    } finally {
      closeSync(fd);
    }
  } catch {
    // Audit write failure never turns a refusal into an approval; callers handle fail-closed checks.
  }
}

function writeAtomicSync(dest: string, data: unknown): void {
  mkdirSync(dirname(dest), { recursive: true, mode: 0o700 });
  const tmp = `${dest}.${process.pid}.${Math.random().toString(16).slice(2)}.tmp`;
  const fd = openSync(tmp, constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL, 0o600);
  try {
    writeFileSync(fd, JSON.stringify(data, null, 2) + "\n", "utf8");
    fsyncSync(fd);
  } catch (err) {
    try {
      closeSync(fd);
    } catch {
      // ignore
    }
    try {
      unlinkSync(tmp);
    } catch {
      // ignore
    }
    throw err;
  }
  closeSync(fd);
  renameSync(tmp, dest);
}

/** Explicit fail-closed activation guard (Section 4): off by default until enabled or explicitly set in disposable test runs. */
export function isStandingApprovalEnabled(): boolean {
  if (process.env.OBL_STANDING_APPROVAL === "0") return false;
  if (process.env.OBL_STANDING_APPROVAL === "1") return true;
  try {
    const flagFile = join(homedir(), ".config", "agent-harness", "standing-approval-enabled");
    const raw = readFileSync(flagFile, "utf8").trim();
    return raw === "enabled" || raw === "1";
  } catch {
    return false;
  }
}

export function readInstalledObligationsMode(): "enforce" | "report" | "invalid" {
  try {
    const raw = readFileSync(join(homedir(), ".config", "agent-harness", "obligations-mode"), "utf8");
    const word = raw.endsWith("\n") ? raw.slice(0, -1) : raw;
    return word === "enforce" || word === "report" ? word : "invalid";
  } catch {
    return "invalid";
  }
}

export function readInstalledProfile(): string {
  try {
    const yaml = readFileSync(join(homedir(), ".config", "chezmoi", "chezmoi.yaml"), "utf8");
    const m = /^\s*profile\s*:\s*['"]?([A-Za-z0-9_-]+)['"]?\s*$/m.exec(yaml);
    if (m) return m[1];
  } catch {
    // ignore
  }
  return "unknown";
}

export function standingDecisionInstance(workflowRunId: string, decisionKind: StandingDecisionKind, round = 0): string {
  return sha256Hex(canonicalJson({ workflowRunId, decisionKind, round }));
}

function decisionFilePath(decisionInstance: string): string {
  return join(grantsStateDir(), "decisions", `${decisionInstance}.json`);
}

function readOptionalText(filePath: string): { ok: true; text: string } | { ok: false } {
  try {
    return { ok: true, text: readFileSync(filePath, "utf8") };
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code === "ENOENT") return { ok: true, text: "" };
    return { ok: false };
  }
}

function loadGrantsFromDisk(dir: string): { ok: true; grants: VerifiedGrant[] } | { ok: false; reason: string } {
  return loadVerifiedGrantsFromDisk(dir, homedir());
}

function readRawOrNull(p: string): string | null {
  try { return readFileSync(p, "utf8"); } catch { return null; }
}

function readRevocationsAndHolds(dir: string): { revText: string | null; holdsText: string | null } {
  // Missing revocations.jsonl or holds.jsonl MUST fail closed ("unknown").
  return { revText: readRawOrNull(join(dir, "revocations.jsonl")), holdsText: readRawOrNull(join(dir, "holds.jsonl")) };
}

function checkStandingEnv(): { ok: true; profile: "personal" } | { ok: false; reason: string } {
  if (!isStandingApprovalEnabled()) return { ok: false, reason: "standing-approval-disabled" };
  if (readInstalledObligationsMode() !== "enforce") return { ok: false, reason: "obligations-mode-not-enforce" };
  const profile = readInstalledProfile();
  return profile === "personal" ? { ok: true, profile } : { ok: false, reason: `profile-not-personal:${profile}` };
}

/**
 * Lightweight pre-check before freezing snapshots and running `scope-fit` / `scope-excl` reviewers:
 * returns the single matching active grant (if enabled and in `enforce` mode), else null/reason.
 * Final authority ALWAYS re-evaluates inside `evaluateStandingDecision()`.
 */
export function findActiveStandingGrant(query: {
  repo: string;
  decisionKind: StandingDecisionKind;
  workflowRunId?: string;
  decisionInstance?: string;
  nowUtc?: string;
  revAndHolds?: { revText: string | null; holdsText: string | null };
}): { ok: true; grant: VerifiedGrant; profile: "personal" } | { ok: false; reason: string } {
  const env = checkStandingEnv();
  if (!env.ok) return env;
  const dir = grantsStateDir();
  const loaded = loadGrantsFromDisk(dir);
  if (!loaded.ok) return loaded;
  const { revText, holdsText } = query.revAndHolds ?? readRevocationsAndHolds(dir);
  const selected = selectActiveGrant(loaded.grants, revText, holdsText, {
    repo: query.repo,
    profile: env.profile,
    decisionKind: query.decisionKind,
    nowUtc: query.nowUtc ?? new Date().toISOString(),
    decisionInstance: query.decisionInstance,
    workflowRunId: query.workflowRunId,
  });
  return selected.ok ? { ok: true, grant: selected.grant, profile: env.profile } : selected;
}

function isPlainObj(v: unknown): v is Record<string, any> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

type ExistingDecisionRead =
  | { kind: "none" }
  | { kind: "standing-approved"; doc: Record<string, any> }
  | {
      kind: "done";
      result: Exclude<StandingEvalResult, { path: "standing-approved" } | { path: "already-applied" }>;
    };

function verifyPersistedRefusalContext(raw: unknown, fallbackReason: string): StandingRefusalContext {
  const ctx = normalizeRefusalContext(raw, fallbackReason);
  if (!ctx.termsAvailable || !ctx.grantId || !ctx.grantDigest || !ctx.terms) {
    return ctx;
  }
  const verified = verifyGrantOnDiskWithStore(grantsStateDir(), ctx.grantId, homedir());
  if (
    !verified.ok ||
    verified.grant.grantId !== ctx.grantId ||
    verified.grant.digest !== ctx.grantDigest ||
    canonicalJson(verified.grant.terms) !== canonicalJson(ctx.terms)
  ) {
    return {
      schema: 1,
      reason: ctx.reason,
      termsAvailable: false,
      termsUnavailableReason: "untrusted (grant provenance verification failed)",
      grantId: null,
      grantDigest: null,
      terms: null,
    };
  }
  return buildStandingRefusalContext(ctx.reason, verified.grant);
}

const HEX64_RE = /^[0-9a-f]{64}$/;
const HEX40_RE = /^[0-9a-f]{40}$/;

function isExactStr(v: unknown): v is string {
  return typeof v === "string" && v.trim() !== "" && v === v.trim() && !/[\x00-\x1f\x7f]/.test(v);
}

function isSafeDecisionId(v: unknown): v is string {
  return isExactStr(v) && !v.includes("/") && !v.includes("\\") && !v.includes("..");
}

function assertSafeDecisionId(v: unknown, op: string): string {
  if (!isSafeDecisionId(v)) throw new Error(`${op}-invalid-decision-instance`);
  return v;
}

function isDecisionKind(v: unknown): v is StandingDecisionKind {
  return v === "approve-plan" || v === "approve-adopt-intent" || v === "approve-merge";
}

function readJsonOrNull(p: string): Record<string, any> | null {
  if (!existsSync(p)) return null;
  try {
    const v = JSON.parse(readFileSync(p, "utf8"));
    return isPlainObj(v) ? v : null;
  } catch {
    return null;
  }
}

function readCheckedDecisionDoc(
  decFile: string,
  decisionInstance: string,
): { kind: "missing" } | { kind: "invalid" } | { kind: "ok"; doc: Record<string, any> } {
  if (!existsSync(decFile)) return { kind: "missing" };
  const parsed = readJsonOrNull(decFile);
  return parsed && parsed.schema === 1 && parsed.decisionInstance === decisionInstance
    ? { kind: "ok", doc: parsed }
    : { kind: "invalid" };
}

function hasStandingMergeShape(doc: Record<string, any>, decisionInstance: string): boolean {
  return (
    doc.decisionKind === "approve-merge" &&
    isExactStr(doc.workflowRunId) &&
    typeof doc.round === "number" &&
    Number.isInteger(doc.round) &&
    doc.round >= 0 &&
    standingDecisionInstance(doc.workflowRunId, "approve-merge", doc.round) === decisionInstance &&
    isExactStr(doc.grantId) &&
    typeof doc.grantDigest === "string" &&
    HEX64_RE.test(doc.grantDigest) &&
    isExactStr(doc.repo) &&
    doc.profile === "personal" &&
    typeof doc.head === "string" &&
    HEX40_RE.test(doc.head) &&
    typeof doc.tree === "string" &&
    HEX40_RE.test(doc.tree) &&
    typeof doc.base === "string" &&
    HEX40_RE.test(doc.base) &&
    parseUtcMs(doc.authorizedAtUtc) !== undefined
  );
}

async function mutateHumanOnlyRecord(
  op: "revise" | "followup",
  input: {
    decisionInstance: string;
    workflowRunId: string;
    decisionKind: StandingDecisionKind;
    questionKey: string;
    repo: string;
    targetDigest: string;
    utc?: string;
  },
  apply: (base: Record<string, any> | null, reason: string, refusalContext: StandingRefusalContext) => Record<string, any> | null,
): Promise<StandingRefusalContext> {
  const decisionInstance = assertSafeDecisionId(input.decisionInstance, op);
  if (!isDecisionKind(input.decisionKind)) throw new Error(`${op}-invalid-decision-kind`);
  if (!isExactStr(input.workflowRunId) || !isExactStr(input.questionKey) || !isExactStr(input.repo) || !isExactStr(input.targetDigest)) {
    throw new Error(`${op}-invalid-binding`);
  }
  const utc = input.utc ?? new Date().toISOString();
  if (parseUtcMs(utc) === undefined) throw new Error(`${op}-invalid-utc`);

  const lockHandle = await acquireFdLockAsync(grantsLockPath(), true);
  try {
    const decFile = decisionFilePath(decisionInstance);
    const read = readCheckedDecisionDoc(decFile, decisionInstance);
    if (read.kind === "invalid") throw new Error(`${op}-corrupt-or-mismatched-record`);
    let base: Record<string, any> | null = null;
    if (read.kind === "ok") {
      base = read.doc;
      if (base.path !== "human-only") throw new Error(`${op}-disallowed-in-state:${String(base.path ?? "unknown")}`);
      if (
        base.decisionKind !== input.decisionKind ||
        base.workflowRunId !== input.workflowRunId ||
        base.repo !== input.repo ||
        base.targetDigest !== input.targetDigest ||
        base.questionKey !== input.questionKey ||
        typeof base.round !== "number" ||
        !Number.isInteger(base.round) ||
        base.round < 0 ||
        standingDecisionInstance(input.workflowRunId, input.decisionKind, base.round) !== decisionInstance
      ) {
        throw new Error(`${op}-binding-mismatch`);
      }
    } else if (standingDecisionInstance(input.workflowRunId, input.decisionKind, 0) !== decisionInstance) {
      throw new Error(`${op}-unknown-decision-instance`);
    }
    const fallback = op === "revise" ? "human-revise-requested" : "invalid-answer-followup";
    const reason = sanitizeStandingReason(base?.reason ?? fallback);
    const refusalContext = base ? verifyPersistedRefusalContext(base.refusalContext, reason) : buildStandingRefusalContext(fallback, null);
    const patch = apply(base, reason, refusalContext);
    if (patch === null) return refusalContext;
    writeAtomicSync(decFile, {
      ...(base ?? {}),
      schema: 1,
      path: "human-only",
      decisionInstance,
      workflowRunId: input.workflowRunId,
      decisionKind: input.decisionKind,
      round: base ? base.round : 0,
      repo: input.repo,
      targetDigest: input.targetDigest,
      questionKey: input.questionKey,
      reason,
      refusalContext,
      utc,
      ...patch,
    });
    return refusalContext;
  } finally {
    lockHandle.releaseOnce();
  }
}

function humanOnlyResult(
  rec: Record<string, any>,
  decisionInstance: string,
  defaultQuestionKey: string,
  refusalContext: StandingRefusalContext,
): Extract<StandingEvalResult, { path: "human-only" }> {
  return {
    path: "human-only",
    reason: sanitizeStandingReason(rec.reason ?? "human-only-locked"),
    decisionInstance,
    questionKey: typeof rec.questionKey === "string" && rec.questionKey !== "" ? rec.questionKey : defaultQuestionKey,
    invalidAnswerConsumed: rec.invalidAnswerConsumed === true,
    followupKey: typeof rec.followupKey === "string" ? rec.followupKey : null,
    reviseReason: typeof rec.reviseReason === "string" ? rec.reviseReason : null,
    reviewedSnapshotSha256: typeof rec.reviewedSnapshotSha256 === "string" ? rec.reviewedSnapshotSha256 : null,
    refusalContext,
  };
}

function readExistingDecision(
  decFile: string,
  decisionInstance: string,
  defaultQuestionKey: string,
  verifyRefusalProvenance = true,
): ExistingDecisionRead {
  const read = readCheckedDecisionDoc(decFile, decisionInstance);
  if (read.kind === "missing") return { kind: "none" };
  if (read.kind === "invalid") {
    return { kind: "done", result: { path: "blocked", decisionInstance, reason: "corrupt-decision-record" } };
  }
  const existing = read.doc;
  if (existing.path === "human-only") {
    const reason = sanitizeStandingReason(existing.reason ?? "human-only-locked");
    const refusalContext = verifyRefusalProvenance
      ? verifyPersistedRefusalContext(existing.refusalContext, reason)
      : normalizeRefusalContext(existing.refusalContext, reason);
    return { kind: "done", result: humanOnlyResult(existing, decisionInstance, defaultQuestionKey, refusalContext) };
  }
  if (existing.path === "revoked-after-commit") {
    return {
      kind: "done",
      result: {
        path: "revoked-after-commit",
        decisionInstance,
        reason: sanitizeStandingReason(existing.reason ?? "revoked-after-commit"),
        statusPostedId: typeof existing.statusPostedId === "string" ? existing.statusPostedId : null,
      },
    };
  }
  if (existing.path === "blocked") {
    return {
      kind: "done",
      result: {
        path: "blocked",
        decisionInstance,
        reason: sanitizeStandingReason(existing.reason ?? "blocked"),
      },
    };
  }
  if (existing.path === "standing-approved") {
    return { kind: "standing-approved", doc: existing };
  }
  return { kind: "done", result: { path: "blocked", decisionInstance, reason: "corrupt-decision-record" } };
}

function persistHumanOnlyRecord(opts: {
  decFile: string;
  decisionInstance: string;
  workflowRunId: string;
  decisionKind: StandingDecisionKind;
  round: number;
  repo: string;
  targetDigest: string;
  questionKey: string;
  nowUtc: string;
  auditCmd: string;
  reason: string;
  verifiedGrant?: VerifiedGrant | null;
  verifiedRefusalContext?: StandingRefusalContext | null;
}): Extract<StandingEvalResult, { path: "human-only" }> {
  const refusalContext = opts.verifiedRefusalContext ?? buildStandingRefusalContext(opts.reason, opts.verifiedGrant);
  const rec = {
    schema: 1,
    path: "human-only",
    decisionInstance: opts.decisionInstance,
    workflowRunId: opts.workflowRunId,
    decisionKind: opts.decisionKind,
    round: opts.round,
    repo: opts.repo,
    targetDigest: opts.targetDigest,
    questionKey: opts.questionKey,
    invalidAnswerConsumed: false,
    followupKey: null,
    reviseReason: null,
    reviewedSnapshotSha256: null,
    reason: refusalContext.reason,
    refusalContext,
    utc: opts.nowUtc,
  };
  writeAtomicSync(opts.decFile, rec);
  if (opts.auditCmd !== "standing-prepare" || isStandingApprovalEnabled()) {
    appendAuditRow({
      cmd: opts.auditCmd,
      decision: opts.decisionKind,
      decision_instance: opts.decisionInstance,
      workflow_run_id: opts.workflowRunId,
      repo: opts.repo,
      target: opts.targetDigest,
      outcome: "human-only",
      refusal_reason: refusalContext.reason,
      terms_available: refusalContext.termsAvailable,
    });
  }
  return humanOnlyResult(rec, opts.decisionInstance, opts.questionKey, refusalContext);
}

/**
 * Lightweight pre-check before freezing plan snapshots: returns false immediately if prior durable state already locks
 * this decision to human-only/blocked/corrupt, without reselecting a grant.
 */
export function shouldFreezeStandingPlanSnapshot(query: {
  repo: string;
  workflowRunId: string;
  decisionInstance: string;
}): boolean {
  const prior = readExistingDecision(decisionFilePath(query.decisionInstance), query.decisionInstance, "approve-plan", false);
  if (prior.kind === "done") return false;
  return findActiveStandingGrant({
    repo: query.repo,
    decisionKind: "approve-plan",
    workflowRunId: query.workflowRunId,
    decisionInstance: query.decisionInstance,
  }).ok;
}

/**
 * Shared pre-check and early-refusal persistence for plan, adopt, and merge decisions.
 * Checks prior durable state BEFORE selecting a grant or running scope votes, and atomically persists `human-only`
 * on disabled mode, missing/ambiguous/untrusted grants, and early structural/stage refusals.
 */
export function prepareStandingDecision(input: {
  decisionKind: StandingDecisionKind;
  workflowRunId: string;
  round?: number;
  questionKey: string;
  repo: string;
  targetDigest: string;
  nowUtc?: string;
  earlyRefusalReason?: string | null;
  intendedPaths?: unknown;
  hasIntentOverride?: boolean;
  blockersCount?: number;
  liveRequirements?: unknown;
  snapshotOk?: boolean;
  expectedGrantId?: string;
  expectedGrantDigest?: string;
}): Promise<StandingPrepareResult> {
  return (async () => {
    const round = input.round ?? 0;
    const decisionInstance = standingDecisionInstance(input.workflowRunId, input.decisionKind, round);
    const nowUtc = input.nowUtc ?? new Date().toISOString();
    const decFile = decisionFilePath(decisionInstance);
    let lockHandle: Awaited<ReturnType<typeof acquireFdLockAsync>> | null = null;
    try {
      lockHandle = await acquireFdLockAsync(grantsLockPath(), true);
      const prior = readExistingDecision(decFile, decisionInstance, input.questionKey);
      if (prior.kind === "done") return prior.result;
      if (prior.kind === "standing-approved" && input.decisionKind === "approve-merge") {
        // Let evaluateStandingDecision re-verify existing standing merge commitment & remote PR state.
        return {
          path: "ready",
          decisionInstance,
          grantId: typeof prior.doc.grantId === "string" ? prior.doc.grantId : "",
          grantDigest: typeof prior.doc.grantDigest === "string" ? prior.doc.grantDigest : "",
          scope: "",
          exclusions: [],
          expiresAtUtc: "",
          terms: null,
        };
      }

      let verifiedGrant: VerifiedGrant | null = null;
      const persistRefusal = (reason: string) =>
        persistHumanOnlyRecord({
          decFile,
          decisionInstance,
          workflowRunId: input.workflowRunId,
          decisionKind: input.decisionKind,
          round,
          repo: input.repo,
          targetDigest: input.targetDigest,
          questionKey: input.questionKey,
          nowUtc,
          auditCmd: "standing-prepare",
          reason,
          verifiedGrant,
        });

      const selected = findActiveStandingGrant({
        repo: input.repo,
        decisionKind: input.decisionKind,
        nowUtc,
        decisionInstance,
        workflowRunId: input.workflowRunId,
      });
      if (!selected.ok) {
        if (input.decisionKind === "approve-plan" && round !== 0 && (selected.reason === "no-active-grant" || selected.reason.startsWith("grant-store") || selected.reason.startsWith("corrupt-"))) {
          return persistRefusal("only-round-0-plan-eligible");
        }
        return persistRefusal(selected.reason);
      }
      verifiedGrant = selected.grant;

      if (input.decisionKind === "approve-plan" && round !== 0) {
        return persistRefusal("only-round-0-plan-eligible");
      }
      if (input.earlyRefusalReason) {
        return persistRefusal(input.earlyRefusalReason);
      }
      if (input.hasIntentOverride) {
        return persistRefusal("intent-override-forbidden");
      }
      if ((input.blockersCount ?? 0) > 0) {
        return persistRefusal("blockers-present");
      }
      if (input.snapshotOk === false) {
        return persistRefusal("missing-standing-snapshot");
      }
      if (
        (input.expectedGrantId && verifiedGrant.grantId !== input.expectedGrantId) ||
        (input.expectedGrantDigest && verifiedGrant.digest !== input.expectedGrantDigest)
      ) {
        return persistRefusal("snapshot-grant-mismatch");
      }
      if (input.decisionKind === "approve-plan") {
        const structRes = checkStructuralPlan({
          intendedPaths: input.intendedPaths,
          waiversCount: 0,
          hasIntentOverride: Boolean(input.hasIntentOverride),
          blockersCount: input.blockersCount ?? 0,
          liveRequirements: input.liveRequirements,
        });
        if (!structRes.ok) return persistRefusal(structRes.reason);
      } else if (input.decisionKind === "approve-adopt-intent" && input.liveRequirements !== undefined) {
        if (!Array.isArray(input.liveRequirements) || input.liveRequirements.length > 0) {
          return persistRefusal("live-requirements-forbidden");
        }
      }

      return {
        path: "ready",
        decisionInstance,
        grantId: verifiedGrant.grantId,
        grantDigest: verifiedGrant.digest,
        scope: verifiedGrant.terms.scope,
        exclusions: verifiedGrant.terms.exclusions,
        expiresAtUtc: verifiedGrant.terms.expiresAtUtc,
        terms: verifiedGrant.terms,
      };
    } catch {
      return { path: "blocked", decisionInstance, reason: "decision-state-unwritable" };
    } finally {
      lockHandle?.releaseOnce();
    }
  })();
}

/**
 * Atomically persist a human-only refusal after `prepareStandingDecision` returned `ready` (for example, when snapshot
 * freezing failed) without reselecting a grant. Preserves any prior durable decision record.
 */
export function recordHumanOnlyRefusal(input: {
  decisionKind: StandingDecisionKind;
  workflowRunId: string;
  round?: number;
  questionKey: string;
  repo: string;
  targetDigest: string;
  reason: string;
  verifiedTerms?: {
    grantId: string;
    grantDigest: string;
    terms: GrantTerms;
  } | null;
  nowUtc?: string;
}): Promise<Exclude<StandingEvalResult, { path: "standing-approved" } | { path: "already-applied" }>> {
  return (async () => {
    if (!isPlainObj(input)) return { path: "blocked", decisionInstance: "", reason: "invalid-refusal-input" };
    const round = input.round ?? 0;
    if (
      !isDecisionKind(input.decisionKind) ||
      !isExactStr(input.workflowRunId) ||
      !isExactStr(input.questionKey) ||
      !isExactStr(input.repo) ||
      !isExactStr(input.targetDigest) ||
      !isExactStr(input.reason) ||
      !Number.isInteger(round) ||
      round < 0
    ) {
      return { path: "blocked", decisionInstance: "", reason: "invalid-refusal-input" };
    }
    const decisionInstance = standingDecisionInstance(input.workflowRunId, input.decisionKind, round);
    const nowUtc = input.nowUtc ?? new Date().toISOString();
    const decFile = decisionFilePath(decisionInstance);
    let lockHandle: Awaited<ReturnType<typeof acquireFdLockAsync>> | null = null;
    try {
      lockHandle = await acquireFdLockAsync(grantsLockPath(), true);
      const prior = readExistingDecision(decFile, decisionInstance, input.questionKey);
      if (prior.kind === "done") return prior.result;
      if (prior.kind === "standing-approved") {
        return { path: "blocked", decisionInstance, reason: "standing-approval-already-committed" };
      }
      let ctx: StandingRefusalContext;
      if (input.verifiedTerms) {
        const vt = input.verifiedTerms;
        const checked = buildStandingRefusalContext(input.reason, {
          grantId: vt.grantId,
          digest: vt.grantDigest,
          terms: vt.terms,
        });
        ctx = checked.termsAvailable ? verifyPersistedRefusalContext(checked, input.reason) : checked;
      } else {
        ctx = buildStandingRefusalContext(input.reason, null);
      }
      return persistHumanOnlyRecord({
        decFile,
        decisionInstance,
        workflowRunId: input.workflowRunId,
        decisionKind: input.decisionKind,
        round,
        repo: input.repo,
        targetDigest: input.targetDigest,
        questionKey: input.questionKey,
        nowUtc,
        auditCmd: "standing-prepare",
        reason: input.reason,
        verifiedRefusalContext: ctx,
      });
    } catch {
      return { path: "blocked", decisionInstance, reason: "decision-state-unwritable" };
    } finally {
      lockHandle?.releaseOnce();
    }
  })();
}

function liveRosterOfInstalledSeats(): {
  ok: true;
  roster: Array<{ name: string; instanceId: string }>;
  rosterSha256: string;
} | { ok: false; reason: string } {
  try {
    const seats = loadSeatModels();
    const roster = seats.reviewers.map((r) => ({ name: r.name, instanceId: r.instanceId }));
    if (roster.length === 0) return { ok: false, reason: "empty-installed-roster" };
    return { ok: true, roster, rosterSha256: sha256Hex(canonicalJson(roster)) };
  } catch {
    return { ok: false, reason: "seat-models-unreadable" };
  }
}

export function installedRosterDigest(): string | null {
  const r = liveRosterOfInstalledSeats();
  return r.ok ? r.rosterSha256 : null;
}

/**
 * Evaluate and atomically commit one standing decision (`approve-plan` round 0, `approve-adopt-intent`, or `approve-merge`).
 * Serialized on `obl-grants/lock` via `acquireFdLockAsync`. Never falls back on missing/refused evidence without locking `human-only`.
 */
export function evaluateStandingDecision(input: {
  decisionKind: StandingDecisionKind;
  workflowRunId: string;
  round?: number;
  questionKey: string;
  repo: string;
  author: string;
  targetDigest: string;
  nowUtc?: string;
  // Plan-specific
  intendedPaths?: unknown;
  waiversCount?: number;
  hasIntentOverride?: boolean;
  hasCloseoutOverride?: boolean;
  blockersCount?: number;
  liveRequirements?: unknown;
  deployRequested?: boolean;
  liveHostChange?: boolean;
  // Diff-specific
  rawDiffZ?: string | null;
  // Snapshot & review jobs
  snapshotStep: string;
  expectedSnapshot: Record<string, unknown>;
  planRevSuffix?: string;
  fixSuffix?: string;
  isAdopt?: boolean;
  stagePins?: Record<string, { stage: string; threadId: string; output_sha256: string }>;
  jobsResult: unknown;
  target: { head: string; tree: string; base: string; lines?: Record<string, number> };
  // Merge-specific
  contractHistory?: { chainSource: string; contractRoot: string; historyTip: string; ledgerLength: number; chainLedgerPath: string };
  prChecks?: {
    rollup: unknown;
    pages: unknown;
    fullRunEvidence?: FullRunEvidence;
    retryRuns?: FullRunEvidence[];
    expectedFullJobs?: readonly string[];
    expectedPrOnlyJobs?: readonly string[];
    expectedWorkflowId?: number;
  };
  checkAlreadyMerged?: () => Promise<boolean>;
}): Promise<StandingEvalResult> {
  return (async () => {
    const round = input.round ?? 0;
    const decisionInstance = standingDecisionInstance(input.workflowRunId, input.decisionKind, round);
    const nowUtc = input.nowUtc ?? new Date().toISOString();
    const decFile = decisionFilePath(decisionInstance);

    // Reconcile remote merged state OUTSIDE the fd lock so network I/O never blocks lock holders.
    let alreadyMergedOutsideLock = false;
    if (input.decisionKind === "approve-merge" && input.checkAlreadyMerged && existsSync(decFile)) {
      let preExistingPath: unknown = null;
      try {
        preExistingPath = (JSON.parse(readFileSync(decFile, "utf8")) as Record<string, unknown>)?.path;
      } catch {
        preExistingPath = null;
      }
      if (preExistingPath === "standing-approved") {
        alreadyMergedOutsideLock = await input.checkAlreadyMerged();
      }
    }

    let lockHandle: Awaited<ReturnType<typeof acquireFdLockAsync>> | null = null;
    try {
      lockHandle = await acquireFdLockAsync(grantsLockPath(), true);
      const dir = grantsStateDir();
      const { revText, holdsText } = readRevocationsAndHolds(dir);
      let verifiedGrant: VerifiedGrant | null = null;

      const persistHumanOnly = (reason: string): StandingEvalResult =>
        persistHumanOnlyRecord({
          decFile,
          decisionInstance,
          workflowRunId: input.workflowRunId,
          decisionKind: input.decisionKind,
          round,
          repo: input.repo,
          targetDigest: input.targetDigest,
          questionKey: input.questionKey,
          nowUtc,
          auditCmd: "standing-evaluate",
          reason,
          verifiedGrant,
        });

      // 1. Reconcile if a durable decision record already exists for this instance.
      let existingStanding: Record<string, any> | null = null;
      const prior = readExistingDecision(decFile, decisionInstance, input.questionKey);
      if (prior.kind === "done") return prior.result;
      if (prior.kind === "standing-approved") {
        if (input.decisionKind === "approve-merge" && alreadyMergedOutsideLock) {
          return { path: "already-applied", decisionInstance, reason: "pr-already-merged" };
        }
        existingStanding = prior.doc;
      }

      const failStanding = (reason: string): StandingEvalResult => {
        const safeReason = sanitizeStandingReason(reason);
        if (existingStanding && input.decisionKind === "approve-merge" && existingStanding.statusSuccessPosted === true) {
          const updated = { ...existingStanding, path: "revoked-after-commit", reason: safeReason, revokedAtUtc: nowUtc };
          writeAtomicSync(decFile, updated);
          appendAuditRow({
            cmd: "standing-evaluate",
            decision: input.decisionKind,
            decision_instance: decisionInstance,
            workflow_run_id: input.workflowRunId,
            outcome: "revoked-after-commit",
            refusal_reason: safeReason,
          });
          return {
            path: "revoked-after-commit",
            decisionInstance,
            reason: safeReason,
            statusPostedId: typeof existingStanding.statusPostedId === "string" ? existingStanding.statusPostedId : null,
          };
        }
        return persistHumanOnly(safeReason);
      };

      if (existingStanding) {
        if (
          existingStanding.targetDigest !== input.targetDigest ||
          existingStanding.head !== input.target.head ||
          existingStanding.tree !== input.target.tree ||
          existingStanding.base !== input.target.base
        ) {
          return failStanding("target-changed-since-decision");
        }
      }

      // 2. Full evaluation (fresh or idempotent re-verification of all current prerequisites).
      const env = checkStandingEnv();
      if (!env.ok) return failStanding(env.reason);
      if (input.decisionKind === "approve-plan" && round !== 0) {
        return failStanding("only-round-0-plan-eligible");
      }
      const selected = findActiveStandingGrant({
        repo: input.repo,
        decisionKind: input.decisionKind,
        nowUtc,
        decisionInstance,
        workflowRunId: input.workflowRunId,
        revAndHolds: { revText, holdsText },
      });
      if (!selected.ok) return failStanding(selected.reason);
      const { grant, profile } = selected;
      verifiedGrant = grant;
      if (existingStanding && (grant.grantId !== existingStanding.grantId || grant.digest !== existingStanding.grantDigest)) {
        return failStanding("grant-changed");
      }

      const installedSeats = liveRosterOfInstalledSeats();
      if (!installedSeats.ok) return failStanding(installedSeats.reason);
      if (existingStanding && typeof existingStanding.rosterSha256 === "string" && installedSeats.rosterSha256 !== existingStanding.rosterSha256) {
        return failStanding("roster-changed-since-decision");
      }

      // Structural refusal checks (pure §8 facts).
      const structRes = input.decisionKind === "approve-plan"
        ? checkStructuralPlan({
            intendedPaths: input.intendedPaths,
            waiversCount: input.waiversCount ?? 0,
            hasIntentOverride: input.hasIntentOverride ?? false,
            blockersCount: input.blockersCount ?? 0,
            liveRequirements: input.liveRequirements,
            deployRequested: input.deployRequested,
            liveHostChange: input.liveHostChange,
          })
        : checkStructuralDiff({
            rawDiffZ: input.rawDiffZ ?? null,
            waiversCount: input.waiversCount ?? 0,
            hasIntentOverride: input.hasIntentOverride ?? false,
            hasCloseoutOverride: input.hasCloseoutOverride ?? false,
            liveRequirements: input.liveRequirements,
            deployRequested: input.deployRequested,
            liveHostChange: input.liveHostChange,
          });
      if (!structRes.ok) return failStanding(structRes.reason);

      // Merge-only hosted CI & contract-history checks.
      let ciIdentity: Record<string, unknown> | undefined;
      if (input.decisionKind === "approve-merge") {
        const ch = input.contractHistory;
        if (!ch || ch.ledgerLength !== 0 || ch.historyTip !== ch.contractRoot) {
          return failStanding("contract-history-not-clean");
        }
        if (existingStanding && (existingStanding.contractRoot !== ch.contractRoot || existingStanding.historyTip !== ch.historyTip)) {
          return failStanding("contract-history-changed-since-decision");
        }
        const ledgerRaw = readOptionalText(ch.chainLedgerPath);
        if (!ledgerRaw.ok || ledgerRaw.text !== "") {
          return failStanding("contract-ledger-amended");
        }
        if (!input.prChecks) return failStanding("missing-hosted-ci-evidence");
        const ci = standingChecksAreClean(
          input.prChecks.rollup,
          input.prChecks.pages,
          input.target.head,
          input.repo,
          input.prChecks.fullRunEvidence,
          input.prChecks.expectedFullJobs,
          input.prChecks.expectedPrOnlyJobs ?? [],
          input.prChecks.expectedWorkflowId,
          input.prChecks.retryRuns,
        );
        if (!ci.ok) return failStanding(`hosted-ci:${ci.detail}`);
        recordRetryOverrides(input.repo, input.target.head, ci.overrides);
        ciIdentity = ci.ciIdentity as Record<string, unknown>;
      }

      // Independent authenticated reviewer jobs check (two separate single-axis questions per reviewer).
      const voteDecision = input.decisionKind === "approve-plan"
        ? "plan"
        : input.decisionKind === "approve-adopt-intent"
          ? "adopt"
          : "merge";
      const votes = resolveStandingVotes(
        {
          decision: voteDecision,
          jobs: input.jobsResult,
          liveRoster: installedSeats.roster,
          exclusions: grant.terms.exclusions,
          snapshotStep: input.snapshotStep,
          expectedSnapshot: {
            ...input.expectedSnapshot,
            rosterSha256: installedSeats.rosterSha256,
            grantId: grant.grantId,
            grantDigest: grant.digest,
            repo: input.repo,
          },
          planRevSuffix: input.planRevSuffix ?? "",
          fixSuffix: input.fixSuffix ?? "",
          isAdopt: input.isAdopt ?? false,
          stagePins: input.stagePins ?? {},
          target: {
            workflow: input.workflowRunId,
            author: input.author,
            head: input.target.head,
            tree: input.target.tree,
            base: input.target.base,
            lines: input.target.lines,
          },
          expectedContractHistory: input.contractHistory
            ? { chainSource: input.contractHistory.chainSource, ledgerLength: input.contractHistory.ledgerLength }
            : undefined,
        },
        sha256Hex,
      );
      if (!votes.ok || !votes.origins) return failStanding(`review-votes:${votes.reason}`);

      // Build complete obligation contract + evidence + target and evaluate with pure kernel.ts.
      const rows: Contract["rows"] = [];
      const ev: Evidence[] = [];
      const target: Target = {
        head: input.target.head,
        tree: input.target.tree,
        base: input.target.base,
        author: input.author,
        lines: input.target.lines,
      };
      const addStatic = (id: string, text: string, command: string) => {
        rows.push({ id, text_sha256: sha256Hex(text), source: "standing-adapter", scope: "standing", proof: { kind: "static" } });
        ev.push({
          row: id,
          kind: "static",
          producer: "standing-adapter",
          command,
          head: target.head,
          tree: target.tree,
          base: target.base,
          status: "ok",
          exit: 0,
          skipped: 0,
        });
      };

      if (input.decisionKind === "approve-plan") {
        addStatic("plan-intent-check", "Plan intent check passed.", "agent-check-intent");
      } else if (input.decisionKind === "approve-adopt-intent") {
        addStatic("adopt-preconditions", "Adopt branch preconditions verified.", "check-adopt-preconditions");
      } else {
        addStatic("historical-obligations", "Original record obligations verified with zero waivers.", "obl-evaluate");
        addStatic("hosted-ci", "Full hosted CI passed on exact head.", "github-checks");
      }
      addStatic("standing-structural", "No structural refusal applies.", "standing-structural");

      for (const origin of votes.origins) {
        const kind = origin.kind as string;
        const stage = origin.stage as string;
        const rowId = stage;
        const isPlanCheck = kind === "plan-check";
        rows.push({
          id: rowId,
          text_sha256: sha256Hex(`Standing judge ${stage}`),
          source: "standing-adapter",
          scope: "standing",
          proof: isPlanCheck ? { kind: "judge", legacy_review_ok: true } : { kind: "judge" },
        });
        const resObj = origin.result as Record<string, unknown>;
        const cites = isPlanCheck
          ? []
          : kind === "scope-fit"
            ? (resObj.citations as Array<{ file: string; line: number }>)
            : ((resObj.exclusionResults as Array<{ citations: Array<{ file: string; line: number }> }>).flatMap((x) => x.citations));
        ev.push({
          row: rowId,
          kind: "judge",
          producer: String(origin.providerInstanceId),
          head: target.head,
          tree: target.tree,
          base: target.base,
          verdict: "pass",
          citations: cites,
          ...(isPlanCheck ? { legacy: true } : {}),
        });
      }

      const ownerRowId = input.decisionKind === "approve-plan"
        ? "owner-plan-approval"
        : input.decisionKind === "approve-adopt-intent"
          ? "owner-adopt-approval"
          : "owner-merge-approval";
      rows.push({
        id: ownerRowId,
        text_sha256: sha256Hex(grant.digest),
        source: "standing-adapter",
        scope: "owner",
        proof: { kind: "owner", standing_ok: true },
      });
      ev.push({
        row: ownerRowId,
        kind: "owner",
        producer: "standing-adapter",
        standing_ref: decisionInstance,
      });

      const contract: Contract = { schema: 1, not_rows: [], rows, rulings: [], waivers: [] };
      const standingSource: StandingSource = {
        verify: (ref: string, binding: StandingBinding) => {
          if (ref !== decisionInstance || binding.row !== ownerRowId) return "unverified";
          if (binding.head !== target.head || binding.tree !== target.tree || binding.base !== target.base) return "unverified";
          const expMs = parseUtcMs(grant.terms.expiresAtUtc);
          const nowMs = parseUtcMs(nowUtc);
          if (expMs === undefined || nowMs === undefined || nowMs >= expMs) return "unverified";
          return "verified";
        },
      };

      const kernelResult = evaluate(contract, ev, target, ownerNone(), standingSource);
      const unmet = kernelResult.rows.filter((r) => r.status !== "holds").map((r) => `${r.row}:${r.causes.join(";")}`);
      if (kernelResult.verdict !== "holds" || unmet.length > 0) {
        return failStanding(`kernel-refused:${unmet.join(",")}`);
      }

      const approvedResult = (alreadyCommitted: boolean): StandingEvalResult => ({
        path: "standing-approved",
        alreadyCommitted,
        decisionInstance,
        grantId: grant.grantId,
        grantDigest: grant.digest,
        exclusions: grant.terms.exclusions,
        scope: grant.terms.scope,
        ...(ciIdentity ? { ciIdentity } : {}),
      });

      // 3. If an existing standing-approved decision was re-verified idempotently, preserve it without overwriting statusPosted fields.
      if (existingStanding) return approvedResult(true);

      // 4. Commit durable standing-approved decision proof outside checkout.
      const sourceJobIds = votes.origins.map((o) => ({
        stage: o.stage,
        runId: o.runId,
        threadId: o.threadId,
        executedModel: o.executedModel,
        providerInstanceId: o.providerInstanceId,
        output_sha256: o.output_sha256,
      }));
      const decisionDoc = {
        schema: 1,
        path: "standing-approved",
        decisionInstance,
        workflowRunId: input.workflowRunId,
        decisionKind: input.decisionKind,
        round,
        grantId: grant.grantId,
        grantDigest: grant.digest,
        repo: input.repo,
        profile,
        targetDigest: input.targetDigest,
        head: target.head,
        tree: target.tree,
        base: target.base,
        rosterSha256: installedSeats.rosterSha256,
        snapshotSha256: input.expectedSnapshot.snapshotSha256 ?? null,
        contractRoot: input.contractHistory?.contractRoot ?? null,
        historyTip: input.contractHistory?.historyTip ?? null,
        sourceJobs: sourceJobIds,
        ciIdentity: ciIdentity ?? null,
        authorizedAtUtc: nowUtc,
        statusSuccessPosted: false,
        statusPostedId: null,
      };
      writeAtomicSync(decFile, decisionDoc);
      appendAuditRow({
        cmd: "standing-evaluate",
        decision: input.decisionKind,
        decision_instance: decisionInstance,
        workflow_run_id: input.workflowRunId,
        grant_id: grant.grantId,
        grant_digest: grant.digest,
        repo: input.repo,
        profile,
        target: input.targetDigest,
        source_job_ids: sourceJobIds.map((j) => j.runId),
        ci_identity: ciIdentity ?? null,
        outcome: "standing-approved",
      });
      return approvedResult(false);
    } catch {
      return { path: "blocked", decisionInstance, reason: "decision-state-unwritable" };
    } finally {
      lockHandle?.releaseOnce();
    }
  })();
}

export function recordStandingHold(input: {
  decisionInstance: string;
  workflowRunId: string;
  decisionKind: StandingDecisionKind;
  repo: string;
  targetDigest: string;
  kind: "hold" | "stop";
  ownerRef: string;
  utc?: string;
}): Promise<void> {
  return (async () => {
    if (!isPlainObj(input)) throw new Error("hold-invalid-input");
    assertSafeDecisionId(input.decisionInstance, "hold");
    if (!isDecisionKind(input.decisionKind)) throw new Error("hold-invalid-decision-kind");
    const utc = input.utc === undefined ? new Date().toISOString() : input.utc;
    const entry: HoldEntry = {
      schema: 1,
      utc,
      decisionInstance: input.decisionInstance,
      workflowRunId: input.workflowRunId,
      decisionKind: input.decisionKind,
      repo: input.repo,
      targetDigest: input.targetDigest,
      kind: input.kind,
      ownerRef: input.ownerRef,
    };
    const check = validateHoldRecord(entry);
    if (!check.ok) throw new Error(`hold-${check.field}-${check.reason}`);

    const lockHandle = await acquireFdLockAsync(grantsLockPath(), true);
    try {
      const dir = grantsStateDir();
      const initRes = ensureGrantsStoreLocked(dir, true);
      if (!initRes.ok) throw new Error(initRes.reason);
      const holdsFile = join(dir, "holds.jsonl");
      const currentHolds = foldHolds(readFileSync(holdsFile, "utf8"));
      if (!currentHolds.ok) throw new Error(currentHolds.reason);
      appendJsonlLocked(holdsFile, entry);
      const decFile = decisionFilePath(input.decisionInstance);
      const base = readJsonOrNull(decFile) ?? {};
      // A hold after success must still tell the workflow which status to withdraw.
      const withdraw = base.path === "revoked-after-commit" ||
        (base.decisionKind === "approve-merge" && base.statusSuccessPosted === true);
      writeAtomicSync(decFile, {
        ...base,
        schema: 1,
        decisionInstance: input.decisionInstance,
        ...(withdraw
          ? { path: "revoked-after-commit", revokedAtUtc: base.revokedAtUtc ?? utc }
          : { path: "blocked", workflowRunId: input.workflowRunId, decisionKind: input.decisionKind }),
        reason: `human-${input.kind}`,
        heldAtUtc: utc,
        utc,
      });
      appendAuditRow({
        cmd: "standing-hold",
        decision: input.decisionKind,
        decision_instance: input.decisionInstance,
        workflow_run_id: input.workflowRunId,
        kind: input.kind,
        outcome: "recorded",
      });
    } finally {
      lockHandle.releaseOnce();
    }
  })();
}

export function recordStandingRevise(input: {
  decisionInstance: string;
  workflowRunId: string;
  questionKey: string;
  repo: string;
  targetDigest: string;
  reviseReason: string;
  reviewedSnapshotSha256: string;
  utc?: string;
}): Promise<void> {
  return (async () => {
    if (!isPlainObj(input)) throw new Error("revise-invalid-input");
    if (typeof input.reviseReason !== "string" || input.reviseReason.trim() === "" || !HEX64_RE.test(input.reviewedSnapshotSha256)) {
      throw new Error("revise-invalid-payload");
    }
    let wrote = false;
    await mutateHumanOnlyRecord("revise", { ...input, decisionKind: "approve-plan" }, (base) => {
      if (base && (base.reviseReason != null || base.reviewedSnapshotSha256 != null)) {
        if (base.reviseReason === input.reviseReason && base.reviewedSnapshotSha256 === input.reviewedSnapshotSha256) return null;
        throw new Error("revise-already-recorded");
      }
      wrote = true;
      return {
        invalidAnswerConsumed: base ? base.invalidAnswerConsumed === true : false,
        followupKey: base && typeof base.followupKey === "string" ? base.followupKey : null,
        reviseReason: input.reviseReason,
        reviewedSnapshotSha256: input.reviewedSnapshotSha256,
      };
    });
    if (wrote) {
      appendAuditRow({
        cmd: "standing-revise",
        decision: "approve-plan",
        decision_instance: input.decisionInstance,
        workflow_run_id: input.workflowRunId,
        snapshot_sha256: input.reviewedSnapshotSha256,
        outcome: "human-only-locked",
      });
    }
  })();
}

export function recordInvalidAnswerFollowup(input: {
  decisionInstance: string;
  workflowRunId: string;
  decisionKind: StandingDecisionKind;
  questionKey: string;
  followupKey: string;
  repo: string;
  targetDigest: string;
  utc?: string;
}): Promise<{ refusalContext: StandingRefusalContext }> {
  return (async () => {
    if (!isPlainObj(input)) throw new Error("followup-invalid-input");
    if (!isExactStr(input.followupKey) || input.followupKey !== `${input.questionKey}-followup-1`) {
      throw new Error("followup-invalid-key");
    }
    let wrote = false;
    const refusalContext = await mutateHumanOnlyRecord("followup", input, (base) => {
      if (base && (base.invalidAnswerConsumed === true || base.followupKey != null)) {
        if (base.invalidAnswerConsumed === true && base.followupKey === input.followupKey) return null;
        throw new Error("followup-already-consumed");
      }
      wrote = true;
      return {
        invalidAnswerConsumed: true,
        followupKey: input.followupKey,
        reviseReason: base && typeof base.reviseReason === "string" ? base.reviseReason : null,
        reviewedSnapshotSha256: base && typeof base.reviewedSnapshotSha256 === "string" ? base.reviewedSnapshotSha256 : null,
      };
    });
    if (wrote) {
      appendAuditRow({
        cmd: "standing-followup",
        decision: input.decisionKind,
        decision_instance: input.decisionInstance,
        workflow_run_id: input.workflowRunId,
        followup_key: input.followupKey,
        outcome: "opened",
      });
    }
    return { refusalContext };
  })();
}

export function recordStatusSuccessPosted(decisionInstance: string, statusId: string): Promise<void> {
  return (async () => {
    assertSafeDecisionId(decisionInstance, "status");
    if (typeof statusId !== "string" || (statusId !== "" && !isExactStr(statusId))) throw new Error("status-invalid-id");
    const lockHandle = await acquireFdLockAsync(grantsLockPath(), true);
    try {
      const decFile = decisionFilePath(decisionInstance);
      const read = readCheckedDecisionDoc(decFile, decisionInstance);
      if (read.kind === "missing") throw new Error("status-decision-record-missing");
      if (read.kind === "invalid") throw new Error("status-decision-record-corrupt");
      const cur = read.doc;
      if (cur.path !== "standing-approved") throw new Error(`status-disallowed-in-state:${String(cur.path ?? "unknown")}`);
      if (
        !hasStandingMergeShape(cur, decisionInstance) ||
        typeof cur.statusSuccessPosted !== "boolean" ||
        (cur.statusPostedId !== null && cur.statusPostedId !== undefined && typeof cur.statusPostedId !== "string")
      ) {
        throw new Error("status-invalid-merge-decision-record");
      }
      const existingId = typeof cur.statusPostedId === "string" && cur.statusPostedId !== "" ? cur.statusPostedId : null;
      if (cur.statusSuccessPosted === true) {
        if (existingId !== null && statusId !== "" && statusId !== existingId) throw new Error("status-posted-id-conflict");
        if (existingId !== null || statusId === "") return;
      }
      writeAtomicSync(decFile, {
        ...cur,
        statusSuccessPosted: true,
        statusPostedId: statusId !== "" ? statusId : existingId,
        statusPostedAtUtc: typeof cur.statusPostedAtUtc === "string" ? cur.statusPostedAtUtc : new Date().toISOString(),
      });
    } finally {
      lockHandle.releaseOnce();
    }
  })();
}

/**
 * Synchronous local verification called INSIDE `obl-grants/lock` by `submitStandingMerge` immediately before flushing
 * the HTTPS merge request. Checks grant, UTC expiry, revocations, holds, decision record, and contract ledger length.
 */
export function verifyStandingMergeLockSync(input: {
  decisionInstance: string;
  grantId: string;
  grantDigest: string;
  repo: string;
  workflowRunId: string;
  nowUtc?: string;
  chainLedgerPath: string;
}): { ok: true } | { ok: false; reason: string } {
  if (!isPlainObj(input) || !isSafeDecisionId(input.decisionInstance)) return { ok: false, reason: "invalid-decision-instance" };
  if (!isExactStr(input.grantId) || typeof input.grantDigest !== "string" || !HEX64_RE.test(input.grantDigest)) {
    return { ok: false, reason: "invalid-grant-binding" };
  }
  if (!isExactStr(input.repo) || !isExactStr(input.workflowRunId)) return { ok: false, reason: "invalid-run-binding" };
  const env = checkStandingEnv();
  if (!env.ok) return env;
  const read = readCheckedDecisionDoc(decisionFilePath(input.decisionInstance), input.decisionInstance);
  if (read.kind === "missing") return { ok: false, reason: "decision-record-missing" };
  if (read.kind === "invalid") return { ok: false, reason: "decision-record-corrupt" };
  const dec = read.doc;
  if (!hasStandingMergeShape(dec, input.decisionInstance) || dec.workflowRunId !== input.workflowRunId || dec.repo !== input.repo) {
    return { ok: false, reason: "decision-binding-mismatch" };
  }
  if (dec.path !== "standing-approved" || dec.grantId !== input.grantId || dec.grantDigest !== input.grantDigest) {
    return { ok: false, reason: `decision-not-standing:${String(dec.path ?? "unknown")}` };
  }
  const selected = findActiveStandingGrant({
    repo: input.repo,
    decisionKind: "approve-merge",
    nowUtc: input.nowUtc ?? new Date().toISOString(),
    decisionInstance: input.decisionInstance,
    workflowRunId: input.workflowRunId,
  });
  if (!selected.ok) return selected;
  if (selected.grant.grantId !== input.grantId || selected.grant.digest !== input.grantDigest) {
    return { ok: false, reason: "grant-mismatch" };
  }
  const ledgerRaw = readOptionalText(input.chainLedgerPath);
  if (!ledgerRaw.ok || ledgerRaw.text !== "") {
    return { ok: false, reason: "contract-ledger-amended" };
  }
  return { ok: true };
}
