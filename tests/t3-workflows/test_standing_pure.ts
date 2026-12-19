// Pure zero-mock tests for AGENT-441 standing approval logic:
// standing.ts, kernel.ts, validate.ts, review-acceptance.ts, and github-checks.ts.
// Run via: node --experimental-strip-types tests/t3-workflows/test_standing_pure.ts
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { amend, evaluate, ownerNone } from "../../dot_local/share/agent-harness/obligation_kernel/kernel.ts";
import type { Contract, Evidence, StandingSource, Target } from "../../dot_local/share/agent-harness/obligation_kernel/kernel.ts";
import {
  buildSnapshotBundle,
  buildStandingRefusalContext,
  canonicalGrantTerms,
  checkStructuralDiff,
  checkStructuralPlan,
  foldHolds,
  foldRevocations,
  formatGrantCardText,
  normalizeRefusalContext,
  revocationEntryDigest,
  sanitizeStandingReason,
  sanitizeStandingText,
  selectActiveGrant,
  unavailableTermsReason,
  verifyGrantCreation,
  verifyHistoricalProvenance,
  verifySnapshotCitations,
  verifyStoredGrantProvenance,
} from "../../dot_local/share/agent-harness/obligation_kernel/standing.ts";
import {
  validateGrantCapture,
  validateGrantTerms,
  validateHoldRecord,
  validateStandingDecisionProof,
} from "../../dot_local/share/agent-harness/obligation_kernel/validate.ts";
import {
  expectedFullJobsFromWorkflowYaml,
  standingChecksAreClean,
} from "../../dot_local/share/agent-harness/workflow_clients/github-checks.ts";
import {
  resolveStandingJobOrigin,
  resolveStandingVotes,
} from "../../dot_local/share/agent-harness/workflow_clients/review-acceptance.ts";
import { planReviewReads } from "../../dot_local/share/agent-harness/workflow_clients/review-jobs.ts";

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(here, "../..");
const sha256 = (s: string) => createHash("sha256").update(s, "utf8").digest("hex");

function testGrantTermsAndCreation(): void {
  const baseTerms = {
    schema: 1 as const,
    grantId: "fast-ci-2026-12",
    repo: "cartwmic/dotfiles",
    profile: "personal",
    allowedDecisions: ["approve-plan", "approve-adopt-intent", "approve-merge"] as const,
    automaticAuthorityNotice: "Automatic proceeding enabled for matching covered changes without asking again.",
    scope: "Improve Fast CI scheduling preserving the same required tests.",
    exclusions: ["dropping or hiding tests", "raising budgets", "deploying to a live host"],
    expiresAtUtc: "2026-12-31T23:59:59.000Z",
    revokeCommand: "obl grant revoke fast-ci-2026-12",
  };
  assert.equal(validateGrantTerms(baseTerms).ok, true);
  const ct = canonicalGrantTerms(baseTerms);
  assert.equal(ct.ok, true);
  if (!ct.ok) return;
  const cardText = formatGrantCardText(ct.terms, ct.digest);
  const makeEv = (overrides: Record<string, unknown> = {}) => ({
    schema: 2,
    ref: "t3:run-1:decision",
    runId: "run-1",
    waitId: "wait-tok-1",
    workflow: "decision",
    openedAt: "2026-12-18T08:00:00.000Z",
    answeredAt: "2026-12-18T08:05:00.000Z",
    answeredBy: "Workflows page",
    choice: "sign-grant",
    choiceValid: true,
    session: { id: "sess-1", deviceType: "desktop" },
    ownerMessage: null,
    inputJson: { key: "grant-fast-ci-2026-12", decision: cardText, recommendation: "Review terms.", choices: ["sign-grant"] },
    requestJson: {
      kind: "decision",
      title: `grant-fast-ci-2026-12: ${cardText} Recommendation: Review terms.`,
      choices: ["sign-grant", "other"],
      choiceDetails: [
        { value: "other", description: "None of these: say what you want", requireReason: true },
      ],
      data: {
        key: "grant-fast-ci-2026-12",
        decision: cardText,
        recommendation: "Review terms.",
        choices: [
          { value: "sign-grant" },
          { value: "other", description: "None of these: say what you want", requireReason: true },
        ],
      },
    },
    resultJson: { choice: "sign-grant", choiceValid: true, answeredBy: "Workflows page", answeredAt: "2026-12-18T08:05:00.000Z" },
    ...overrides,
  });

  // 1. Valid click session with built-in `other` present
  const clickOk = verifyGrantCreation(baseTerms, makeEv(), new Set());
  assert.equal(clickOk.ok, true);
  if (clickOk.ok) {
    assert.equal(clickOk.grant.signingMethod, "click-session");
    assert.ok(clickOk.grant.creationEvidence);
    const matchingCap = {
      schema: 1,
      ref: "t3:run-1:decision",
      runId: "run-1",
      stepName: "decision",
      waitId: "wait-tok-1",
      workflow: "decision",
      openedAt: "2026-12-18T08:00:00.000Z",
      inputJson: makeEv().inputJson,
      requestJson: makeEv().requestJson,
    };
    assert.equal(
      verifyStoredGrantProvenance(clickOk.grant, "fast-ci-2026-12", matchingCap, makeEv(), new Set()).ok,
      true,
    );
    // Reject stripped creationEvidence, mismatched ID, tampered evidence, and store mismatch
    const { creationEvidence: _stripped, ...withoutEvidence } = clickOk.grant;
    assert.equal(
      verifyStoredGrantProvenance(withoutEvidence, "fast-ci-2026-12", matchingCap, makeEv(), new Set()).ok,
      false,
    );
    assert.equal(
      verifyStoredGrantProvenance(clickOk.grant, "other-grant-id", matchingCap, makeEv(), new Set()).ok,
      false,
    );
    assert.equal(
      verifyStoredGrantProvenance(
        { ...clickOk.grant, creationEvidence: makeEv({ runId: "run-tampered", ref: "t3:run-tampered:decision" }) },
        "fast-ci-2026-12",
        matchingCap,
        makeEv(),
        new Set(),
      ).ok,
      false,
    );
    assert.equal(
      verifyStoredGrantProvenance(clickOk.grant, "fast-ci-2026-12", { ...matchingCap, waitId: "other" }, makeEv(), new Set()).ok,
      false,
    );
    assert.equal(
      verifyStoredGrantProvenance(clickOk.grant, "fast-ci-2026-12", matchingCap, makeEv({ session: null }), new Set()).ok,
      false,
    );
    assert.equal(
      verifyStoredGrantProvenance(
        { ...clickOk.grant, waitId: "", creationEvidence: makeEv({ waitId: "" }) },
        "fast-ci-2026-12",
        { ...matchingCap, waitId: "" },
        makeEv({ waitId: "" }),
        new Set(),
      ).ok,
      false,
    );
  }

  // 2. Valid human web/mobile message `sign grant <id> <sha256>`
  const msgOk = verifyGrantCreation(
    baseTerms,
    makeEv({
      session: null,
      ownerMessage: {
        id: "msg-101",
        createdBy: "user",
        creationSource: "mobile",
        createdAt: "2026-12-18T08:02:00.000Z",
        text: `sign grant ${baseTerms.grantId} ${ct.digest}`,
      },
    }),
    new Set(),
  );
  assert.equal(msgOk.ok, true);
  if (msgOk.ok) {
    assert.equal(msgOk.grant.signingMethod, "human-message");
    assert.equal(msgOk.grant.consumedMessageId, "msg-101");
  }

  // 3. Refusals
  const badCases: Array<[string, Record<string, unknown>, Set<string>]> = [
    ["selecting-other", { choice: "other", resultJson: { choice: "other", choiceValid: true } }, new Set()],
    ["caller-supplied-other", { inputJson: { key: "grant-fast-ci-2026-12", decision: cardText, recommendation: "Review terms.", choices: ["sign-grant", "other"] } }, new Set()],
    ["choice-collision", { inputJson: { key: "grant-fast-ci-2026-12", decision: cardText, recommendation: "Review terms.", choices: ["sign-grant", "Sign Grant"] } }, new Set()],
    ["links-replacing-terms", { inputJson: { key: "grant-fast-ci-2026-12", decision: cardText, recommendation: "Review terms.", choices: ["sign-grant"], links: [{ label: "doc", url: "https://example.com" }] } }, new Set()],
    ["empty-run-id", { runId: "", ref: "t3::decision" }, new Set()],
    ["blank-wait-id", { waitId: "" }, new Set()],
    ["untrimmed-wait-id", { waitId: " wait-tok-1 " }, new Set()],
    ["altered-sign-grant-label", {
      inputJson: { ...makeEv().inputJson, choices: [{ value: "sign-grant", description: "Do not give permission" }] },
      requestJson: {
        ...makeEv().requestJson,
        choiceDetails: [{ value: "sign-grant", description: "Do not give permission" }, ...makeEv().requestJson.choiceDetails],
        data: {
          ...makeEv().requestJson.data,
          choices: [{ value: "sign-grant", description: "Do not give permission" }, makeEv().requestJson.data.choices[1]],
        },
      },
    }, new Set()],
    ["altered-request-choice-details", {
      requestJson: {
        ...makeEv().requestJson,
        choiceDetails: [{ value: "sign-grant", description: "Misleading" }, ...makeEv().requestJson.choiceDetails],
      },
    }, new Set()],
    ["missing-recommendation", { inputJson: { key: "grant-fast-ci-2026-12", decision: cardText, choices: ["sign-grant"] } }, new Set()],
    ["blank-recommendation", {
      inputJson: { ...makeEv().inputJson, recommendation: "  " },
      requestJson: {
        ...makeEv().requestJson,
        title: `grant-fast-ci-2026-12: ${cardText} Recommendation:   `,
        data: { ...makeEv().requestJson.data, recommendation: "  " },
      },
    }, new Set()],
    ["mismatched-recommendation", {
      requestJson: { ...makeEv().requestJson, data: { ...makeEv().requestJson.data, recommendation: "Changed." } },
    }, new Set()],
    ["misleading-title-suffix", {
      requestJson: { ...makeEv().requestJson, title: `${makeEv().requestJson.title} Nothing signed.` },
    }, new Set()],
    ["wrong-request-kind", { requestJson: { ...makeEv().requestJson, kind: "note" } }, new Set()],
    ["altered-choice-details", { requestJson: { ...makeEv().requestJson, choiceDetails: [] } }, new Set()],
    ["mismatched-request-data-key", { requestJson: { ...makeEv().requestJson, data: { ...makeEv().requestJson.data, key: "grant-other" } } }, new Set()],
    ["edited-card-bytes", { requestJson: { ...makeEv().requestJson, title: "edited", data: { ...makeEv().requestJson.data, decision: "edited" } } }, new Set()],
    ["replayed-message-id", { session: null, ownerMessage: { id: "msg-101", createdBy: "user", creationSource: "web", createdAt: "2026-12-18T08:02:00.000Z", text: `sign grant ${baseTerms.grantId} ${ct.digest}` } }, new Set(["msg-101"])],
    ["agent-message", { session: null, ownerMessage: { id: "msg-102", createdBy: "agent", creationSource: "web", createdAt: "2026-12-18T08:02:00.000Z", text: `sign grant ${baseTerms.grantId} ${ct.digest}` } }, new Set()],
    ["generic-approve", { session: null, ownerMessage: { id: "msg-103", createdBy: "user", creationSource: "mobile", createdAt: "2026-12-18T08:02:00.000Z", text: "approve" } }, new Set()],
    ["extra-words", { session: null, ownerMessage: { id: "msg-104", createdBy: "user", creationSource: "mobile", createdAt: "2026-12-18T08:02:00.000Z", text: `sign grant ${baseTerms.grantId} ${ct.digest} please` } }, new Set()],
    ["outside-time-window", { session: null, ownerMessage: { id: "msg-105", createdBy: "user", creationSource: "mobile", createdAt: "2026-12-18T07:59:59.000Z", text: `sign grant ${baseTerms.grantId} ${ct.digest}` } }, new Set()],
    ["pending-answer", { answeredAt: null }, new Set()],
    ["wrong-card-ref", { ref: "t3:run-2:decision" }, new Set()],
    ["missing-session-and-message", { session: null, ownerMessage: null }, new Set()],
  ];
  for (const [label, ov, consumed] of badCases) {
    const res = verifyGrantCreation(baseTerms, makeEv(ov), consumed);
    assert.equal(res.ok, false, `expected refusal for ${label}`);
  }

  assert.equal(
    validateGrantCapture({
      schema: 1,
      ref: "t3:run-1:decision",
      runId: "run-1",
      waitId: "w-1",
      workflow: "decision",
      openedAt: "2026-12-18T08:00:00.000Z",
      requestJson: {},
      inputJson: {},
    }).ok,
    true,
  );
  assert.equal(
    validateHoldRecord({
      schema: 1,
      utc: "2026-12-18T08:10:00.000Z",
      decisionInstance: "a".repeat(64),
      workflowRunId: "run-1",
      decisionKind: "approve-merge",
      repo: "cartwmic/dotfiles",
      targetDigest: "t",
      kind: "hold",
      ownerRef: "t3:run-1:approve-merge",
    }).ok,
    true,
  );
  assert.equal(
    validateStandingDecisionProof({
      schema: 1,
      path: "standing-approved",
      decisionInstance: "a".repeat(64),
      workflowRunId: "run-1",
      decisionKind: "approve-plan",
    }).ok,
    true,
  );
}

function testRevocationsHoldsAndSelection(): void {
  const ct = canonicalGrantTerms({
    schema: 1,
    grantId: "g1",
    repo: "cartwmic/dotfiles",
    profile: "personal",
    allowedDecisions: ["approve-plan", "approve-merge"],
    automaticAuthorityNotice: "Auto",
    scope: "Scope",
    exclusions: ["Excl"],
    expiresAtUtc: "2026-12-31T00:00:00.000Z",
    revokeCommand: "obl grant revoke g1",
  });
  assert.equal(ct.ok, true);
  if (!ct.ok) return;
  const g1 = {
    schema: 1 as const,
    grantId: "g1",
    digest: ct.digest,
    terms: ct.terms,
    ref: "t3:r1:decision",
    runId: "r1",
    waitId: "w1",
    openedAt: "2026-12-18T01:00:00.000Z",
    answeredAt: "2026-12-18T01:01:00.000Z",
    signingMethod: "click-session" as const,
    consumedMessageId: null,
  };

  // Missing revocations history is unknown -> refuse
  const missRev = selectActiveGrant([g1], null, "", {
    repo: "cartwmic/dotfiles",
    profile: "personal",
    decisionKind: "approve-plan",
    nowUtc: "2026-12-18T02:00:00.000Z",
  });
  assert.equal(missRev.ok, false);

  // Clean active selection
  const okSel = selectActiveGrant([g1], "", "", {
    repo: "cartwmic/dotfiles",
    profile: "personal",
    decisionKind: "approve-plan",
    nowUtc: "2026-12-18T02:00:00.000Z",
  });
  assert.equal(okSel.ok, true);

  // Ambiguous >1 active grants -> never combine
  const ct2 = canonicalGrantTerms({ ...ct.terms, grantId: "g2", revokeCommand: "obl grant revoke g2" });
  assert.equal(ct2.ok, true);
  if (!ct2.ok) return;
  const g2 = { ...g1, grantId: "g2", digest: ct2.digest, terms: ct2.terms };
  const ambig = selectActiveGrant([g1, g2], "", "", {
    repo: "cartwmic/dotfiles",
    profile: "personal",
    decisionKind: "approve-plan",
    nowUtc: "2026-12-18T02:00:00.000Z",
  });
  assert.equal(ambig.ok, false);
  if (!ambig.ok) assert.equal(ambig.reason, "ambiguous-grants");

  // Revocation entry chain
  const baseRev = {
    schema: 1 as const,
    seq: 1,
    utc: "2026-12-18T02:05:00.000Z",
    grantId: "g1",
    digest: g1.digest,
    prevDigest: "0".repeat(64),
    actor: "michael",
  };
  const revLine = JSON.stringify({ ...baseRev, entryDigest: revocationEntryDigest(baseRev) }) + "\n";
  assert.equal(foldRevocations(revLine).ok, true);
  assert.equal(foldRevocations(revLine.slice(0, -1)).ok, false);
  const afterRev = selectActiveGrant([g1], revLine, "", {
    repo: "cartwmic/dotfiles",
    profile: "personal",
    decisionKind: "approve-plan",
    nowUtc: "2026-12-18T02:10:00.000Z",
  });
  assert.equal(afterRev.ok, false);

  // Historical provenance: later revocation preserves completed record; earlier revocation fails
  const histOk = verifyHistoricalProvenance({
    grant: g1,
    authorizedAtUtc: "2026-12-18T01:30:00.000Z",
    recordCompletedAtUtc: "2026-12-18T02:00:00.000Z",
    revocationsText: revLine,
    holdsText: "",
    decisionInstance: "d1",
    workflowRunId: "wf1",
    decisionKind: "approve-plan",
  });
  assert.equal(histOk.ok, true);

  const histFail = verifyHistoricalProvenance({
    grant: g1,
    authorizedAtUtc: "2026-12-18T01:30:00.000Z",
    recordCompletedAtUtc: "2026-12-18T02:06:00.000Z",
    revocationsText: revLine,
    holdsText: "",
    decisionInstance: "d1",
    workflowRunId: "wf1",
    decisionKind: "approve-plan",
  });
  assert.equal(histFail.ok, false);
  assert.equal(foldHolds("").ok, true);
}

function testStructuralAndMotivatingCases(): void {
  const fixturePath = join(here, "fixtures", "standing-approval", "motivating-cases.json");
  const cases = JSON.parse(readFileSync(fixturePath, "utf8")) as Array<{
    id: string;
    category: string;
    raw: string;
    expectedStructural: boolean;
    expectedReason: string;
  }>;
  assert.equal(cases.length, 15);
  for (const c of cases) {
    const res = checkStructuralDiff({ rawDiffZ: c.raw, waiversCount: 0, liveRequirements: [] });
    assert.equal(res.ok, c.expectedStructural, `motivating case ${c.id} mismatch`);
    if (!res.ok) assert.equal(res.reason, c.expectedReason, `motivating case ${c.id} reason mismatch`);
  }

  // Plan structural refusals
  assert.equal(
    checkStructuralPlan({ intendedPaths: ["scripts/ci-par.py"], waiversCount: 0, hasIntentOverride: false, blockersCount: 0, liveRequirements: [] }).ok,
    true,
  );
  assert.equal(
    checkStructuralPlan({ intendedPaths: ["scripts/*.py"], waiversCount: 0, hasIntentOverride: false, blockersCount: 0, liveRequirements: [] }).ok,
    false,
  );
  assert.equal(
    checkStructuralPlan({ intendedPaths: [".chezmoiremove"], waiversCount: 0, hasIntentOverride: false, blockersCount: 0, liveRequirements: [] }).ok,
    false,
  );
  assert.equal(
    checkStructuralPlan({ intendedPaths: ["scripts/ci-par.py"], waiversCount: 0, hasIntentOverride: false, blockersCount: 0, liveRequirements: ["check live"] }).ok,
    false,
  );

  // Diff structural refusals: deletion, symlink, submodule, mode change, new executable outside tests, rename from protected path
  const h40 = "a".repeat(40);
  const b40 = "b".repeat(40);
  assert.equal(checkStructuralDiff({ rawDiffZ: `:100644 000000 ${h40} ${"0".repeat(40)} D\0scripts/ci-par.py\0`, waiversCount: 0, liveRequirements: [] }).ok, false);
  assert.equal(checkStructuralDiff({ rawDiffZ: `:000000 120000 ${"0".repeat(40)} ${h40} A\0scripts/link\0`, waiversCount: 0, liveRequirements: [] }).ok, false);
  assert.equal(checkStructuralDiff({ rawDiffZ: `:000000 160000 ${"0".repeat(40)} ${h40} A\0vendor/sub\0`, waiversCount: 0, liveRequirements: [] }).ok, false);
  assert.equal(checkStructuralDiff({ rawDiffZ: `:100644 100755 ${h40} ${b40} M\0scripts/ci-par.py\0`, waiversCount: 0, liveRequirements: [] }).ok, false);
  assert.equal(checkStructuralDiff({ rawDiffZ: `:000000 100755 ${"0".repeat(40)} ${h40} A\0scripts/new-bin\0`, waiversCount: 0, liveRequirements: [] }).ok, false);
  assert.equal(checkStructuralDiff({ rawDiffZ: `:100644 100644 ${h40} ${b40} R100\0dot_t3/workflows/change.ts\0scripts/moved.ts\0`, waiversCount: 0, liveRequirements: [] }).ok, false);
  assert.equal(checkStructuralDiff({ rawDiffZ: `:000000 100644 ${"0".repeat(40)} ${h40} A\0dot_local/run_onchange_after_99.sh\0`, waiversCount: 0, liveRequirements: [] }).ok, false);
}

function testKernelZeroWaiverAndWeakens(): void {
  const target: Target = { head: "a".repeat(40), tree: "b".repeat(40), base: "c".repeat(40), author: "builder" };
  const contract: Contract = {
    schema: 1,
    not_rows: [],
    rows: [
      { id: "suite", text_sha256: sha256("s"), source: "test", scope: "standing", proof: { kind: "static" } },
      { id: "owner-intent", text_sha256: sha256("o"), source: "test", scope: "owner", proof: { kind: "owner", standing_ok: true } },
    ],
    waivers: [
      { row: "suite", head: "d".repeat(40), reason: "off-head", followup: "AGENT-1", owner_ref: "msg-1", author: "michael", utc: "2026-12-18T00:00:00Z" },
    ],
  };
  const ev: Evidence[] = [
    { row: "suite", kind: "static", producer: "ci", command: "test", head: target.head, tree: target.tree, base: target.base, status: "ok", exit: 0, skipped: 0 },
    { row: "owner-intent", kind: "owner", producer: "standing-adapter", standing_ref: "dec-1" },
  ];
  const standing: StandingSource = { verify: () => "verified" };
  // Zero-waiver enforcement: even an off-head waiver on an already-passing row refuses when standing_ref is used.
  const res = evaluate(contract, ev, target, ownerNone(), standing);
  assert.equal(res.verdict, "unproven");
  assert.equal(res.rows[1].causes[0], "missing/standing-waiver-forbidden");

  // Without waivers, standing holds
  const clean = evaluate({ ...contract, waivers: [] }, ev, target, ownerNone(), standing);
  assert.equal(clean.verdict, "holds");

  // weakensProof prevents amendment enabling standing_ok
  const humanContract: Contract = {
    schema: 1,
    not_rows: [],
    rows: [{ id: "owner-intent", text_sha256: sha256("o"), source: "test", scope: "owner", proof: { kind: "owner" } }],
  };
  const am = amend(
    humanContract,
    { op: "edit", row: "owner-intent", author: "agent", proof: { kind: "owner", standing_ok: true } },
    "agent",
    ownerNone(),
  );
  assert.equal(am.ok, false);
}

function testStandingReviewsAndSnapshot(): void {
  const snap = buildSnapshotBundle({
    intent: "Improve Fast CI\nLine 2",
    termsCanonical: '{"grantId":"g1"}',
    plan: "## Summary\n- What changes: fast ci\n- What you decide: approve\n- Recommendation: approve\n- Risks: none",
    cases: "[]",
    rosterCanonical: JSON.stringify([{ name: "alpha", instanceId: "inst-a" }]),
  });
  assert.equal(verifySnapshotCitations([{ file: "plan.md", line: 2 }], snap.lineMap), true);
  assert.equal(verifySnapshotCitations([{ file: "plan.md", line: 99 }], snap.lineMap), false);

  const planCheckRes = { verdict: "pass", findings: "", deferrals: [] };
  const fitRes = { fitsStandingApproval: true, citations: [{ file: "plan.md", line: 1 }], notes: "fits" };
  const exclRes = {
    exclusionsClear: true,
    exclusionResults: [{ exclusion: "no test drops", clear: true, citations: [{ file: "plan.md", line: 2 }] }],
    notes: "clear",
  };
  const jobs = {
    ok: true,
    familyByModel: [{ executedModel: "claude-opus-5-5", family: "claude" }],
    journal: {
      run: { runId: "wf-1", workflow: "change", status: "running", result: null },
      reviewers: [{ name: "alpha", instanceId: "inst-a" }],
      steps: [
        {
          name: "freeze-standing-snapshot-plan",
          kind: "step",
          status: "completed",
          startedAt: "2026-12-18T08:00:00.000Z",
          endedAt: "2026-12-18T08:00:01.000Z",
          result: {
            ok: true,
            snapshotSha256: snap.snapshotSha256,
            termsSha256: snap.termsSha256,
            intentSha256: snap.intentSha256,
            planSha256: snap.planSha256,
            casesSha256: snap.casesSha256,
            rosterSha256: snap.rosterSha256,
            grantId: "g1",
            grantDigest: "d".repeat(64),
            repo: "cartwmic/dotfiles",
            lineMap: snap.lineMap,
          },
        },
        { name: "plan-check-alpha", kind: "agent", status: "completed", attempts: 1, threadId: "t1", startedAt: "2026-12-18T08:00:02.000Z", endedAt: "2026-12-18T08:00:10.000Z", result: planCheckRes },
        { name: "scope-fit-plan-alpha", kind: "agent", status: "completed", attempts: 1, threadId: "t2", startedAt: "2026-12-18T08:00:02.000Z", endedAt: "2026-12-18T08:00:11.000Z", result: fitRes },
        { name: "scope-excl-plan-alpha", kind: "agent", status: "completed", attempts: 1, threadId: "t3", startedAt: "2026-12-18T08:00:02.000Z", endedAt: "2026-12-18T08:00:12.000Z", result: exclRes },
      ],
    },
    reads: [
      { stage: "plan-check-alpha", threadRead: { thread: { threadId: "t1", runCount: 1, providerInstanceId: "inst-a" }, recentRuns: [{ runId: "j1", providerInstanceId: "inst-a", executedModel: "claude-opus-5-5", status: "completed", startedAt: "2026-12-18T08:00:03.000Z", completedAt: "2026-12-18T08:00:09.000Z" }] } },
      { stage: "scope-fit-plan-alpha", threadRead: { thread: { threadId: "t2", runCount: 1, providerInstanceId: "inst-a" }, recentRuns: [{ runId: "j2", providerInstanceId: "inst-a", executedModel: "claude-opus-5-5", status: "completed", startedAt: "2026-12-18T08:00:03.000Z", completedAt: "2026-12-18T08:00:10.000Z" }] } },
      { stage: "scope-excl-plan-alpha", threadRead: { thread: { threadId: "t3", runCount: 1, providerInstanceId: "inst-a" }, recentRuns: [{ runId: "j3", providerInstanceId: "inst-a", executedModel: "claude-opus-5-5", status: "completed", startedAt: "2026-12-18T08:00:03.000Z", completedAt: "2026-12-18T08:00:11.000Z" }] } },
    ],
  };
  const votesOk = resolveStandingVotes(
    {
      decision: "plan",
      jobs,
      liveRoster: [{ name: "alpha", instanceId: "inst-a" }],
      exclusions: ["no test drops"],
      snapshotStep: "freeze-standing-snapshot-plan",
      expectedSnapshot: {
        snapshotSha256: snap.snapshotSha256,
        termsSha256: snap.termsSha256,
        intentSha256: snap.intentSha256,
        planSha256: snap.planSha256,
        casesSha256: snap.casesSha256,
        rosterSha256: snap.rosterSha256,
        grantId: "g1",
        grantDigest: "d".repeat(64),
        repo: "cartwmic/dotfiles",
      },
      stagePins: {
        "plan-check-alpha": { stage: "plan-check-alpha", threadId: "t1", output_sha256: sha256(JSON.stringify(planCheckRes)) },
        "scope-fit-plan-alpha": { stage: "scope-fit-plan-alpha", threadId: "t2", output_sha256: sha256(JSON.stringify(fitRes)) },
        "scope-excl-plan-alpha": { stage: "scope-excl-plan-alpha", threadId: "t3", output_sha256: sha256(JSON.stringify(exclRes)) },
      },
      target: { workflow: "wf-1", author: "change-planner", head: snap.snapshotSha256, tree: snap.planSha256, base: snap.intentSha256 },
    },
    sha256,
  );
  assert.equal(votesOk.ok, true, votesOk.reason);

  // Roster drift must fail
  const votesDrift = resolveStandingVotes(
    {
      decision: "plan",
      jobs,
      liveRoster: [{ name: "alpha", instanceId: "inst-OTHER" }],
      exclusions: ["no test drops"],
      snapshotStep: "freeze-standing-snapshot-plan",
      expectedSnapshot: { snapshotSha256: snap.snapshotSha256, termsSha256: snap.termsSha256, intentSha256: snap.intentSha256, planSha256: snap.planSha256, casesSha256: snap.casesSha256, rosterSha256: snap.rosterSha256, grantId: "g1", grantDigest: "d".repeat(64), repo: "cartwmic/dotfiles" },
      stagePins: {},
      target: { workflow: "wf-1", author: "change-planner" },
    },
    sha256,
  );
  assert.equal(votesDrift.ok, false);

  // Swapped job (excl result passed as fit) fails
  const swapped = resolveStandingJobOrigin(
    {
      target: { workflow: "wf-1", author: "change-planner" },
      assignment: {
        stage: "scope-excl-plan-alpha",
        kind: "scope-fit",
        reviewer: "alpha",
        role: "judge",
        attempt: 1,
        output_sha256: sha256(JSON.stringify(exclRes)),
        snapshotStep: "freeze-standing-snapshot-plan",
        lineMap: snap.lineMap,
        exclusions: ["no test drops"],
      },
      journal: jobs.journal,
      threadRead: jobs.reads[2].threadRead,
      familyByModel: jobs.familyByModel,
    },
    sha256,
  );
  assert.equal(swapped.ok, false);

  // Shared builder for plan / adopt / merge vote verification and targeted negative cases.
  const h40a = "a".repeat(40);
  const h40b = "b".repeat(40);
  const h40c = "c".repeat(40);
  const diffSha = sha256("diff --git a/scripts/ci-par.py b/scripts/ci-par.py\n");
  const makeVoteCase = (decision: "plan" | "adopt" | "merge") => {
    const lineRef = decision === "plan" ? { file: "plan.md", line: 1 } : { file: "scripts/ci-par.py", line: 1 };
    const snapStep = `freeze-standing-snapshot-${decision}`;
    const snapRes: Record<string, unknown> = {
      ok: true,
      snapshotSha256: snap.snapshotSha256,
      termsSha256: snap.termsSha256,
      intentSha256: snap.intentSha256,
      planSha256: snap.planSha256,
      casesSha256: snap.casesSha256,
      rosterSha256: snap.rosterSha256,
      grantId: "g1",
      grantDigest: "d".repeat(64),
      repo: "cartwmic/dotfiles",
      ...(decision === "plan"
        ? { lineMap: snap.lineMap }
        : { base: h40a, head: h40b, tree: h40c }),
      ...(decision === "merge"
        ? { diffSha256: diffSha, contractHistory: { chainSource: "wf-1", observedLedgerLength: 0 } }
        : {}),
    };
    const steps: Array<Record<string, unknown>> = [
      ...(decision === "adopt"
        ? [{ name: "check-adopt-preconditions", kind: "step", status: "completed", startedAt: "2026-12-18T07:59:00.000Z", endedAt: "2026-12-18T07:59:01.000Z", result: { ok: true, baseSha: h40a, pinnedHead: h40b } }]
        : decision === "merge"
          ? [
              { name: "check-worktree-preconditions", kind: "step", status: "completed", startedAt: "2026-12-18T07:59:00.000Z", endedAt: "2026-12-18T07:59:01.000Z", result: { ok: true, baseSha: h40a } },
              { name: "commit-work", kind: "step", status: "completed", startedAt: "2026-12-18T07:59:10.000Z", endedAt: "2026-12-18T07:59:11.000Z", result: { ok: true, head: h40b } },
            ]
          : []),
      { name: snapStep, kind: "step", status: "completed", startedAt: "2026-12-18T08:00:00.000Z", endedAt: "2026-12-18T08:00:01.000Z", result: snapRes },
    ];
    const reads: Array<Record<string, unknown>> = [];
    const stagePins: Record<string, { stage: string; threadId: string; output_sha256: string }> = {};
    const addStage = (stage: string, idx: number, result: Record<string, unknown>) => {
      const threadId = `t-${decision}-${idx}`;
      steps.push({ name: stage, kind: "agent", status: "completed", attempts: 1, threadId, startedAt: "2026-12-18T08:00:02.000Z", endedAt: "2026-12-18T08:00:10.000Z", result });
      reads.push({
        stage,
        threadRead: {
          thread: { threadId, runCount: 1, providerInstanceId: "inst-a" },
          recentRuns: [{ runId: `j-${decision}-${idx}`, providerInstanceId: "inst-a", executedModel: "claude-opus-5-5", status: "completed", startedAt: "2026-12-18T08:00:03.000Z", completedAt: "2026-12-18T08:00:09.000Z" }],
        },
      });
      stagePins[stage] = { stage, threadId, output_sha256: sha256(JSON.stringify(result)) };
    };
    if (decision === "plan") addStage("plan-check-alpha", 1, planCheckRes);
    addStage(`scope-fit-${decision}-alpha`, 2, { fitsStandingApproval: true, citations: [lineRef], notes: "fits" });
    addStage(`scope-excl-${decision}-alpha`, 3, {
      exclusionsClear: true,
      exclusionResults: [{ exclusion: "no test drops", clear: true, citations: [lineRef] }],
      notes: "clear",
    });
    const expectedSnapshot: Record<string, unknown> = {
      snapshotSha256: snap.snapshotSha256,
      termsSha256: snap.termsSha256,
      intentSha256: snap.intentSha256,
      rosterSha256: snap.rosterSha256,
      grantId: "g1",
      grantDigest: "d".repeat(64),
      repo: "cartwmic/dotfiles",
      ...(decision === "plan" ? { planSha256: snap.planSha256, casesSha256: snap.casesSha256 } : {}),
      ...(decision === "merge" ? { diffSha256: diffSha } : {}),
    };
    return {
      decision,
      isAdopt: decision === "adopt",
      jobs: {
        ok: true,
        familyByModel: [{ executedModel: "claude-opus-5-5", family: "claude" }],
        journal: {
          run: {
            runId: "wf-1",
            workflow: "change",
            status: decision === "merge" ? "completed" : "running",
            result: decision === "merge" ? { outcome: "completed" } : null,
          },
          reviewers: [{ name: "alpha", instanceId: "inst-a" }],
          steps,
        },
        reads,
      },
      liveRoster: [{ name: "alpha", instanceId: "inst-a" }],
      exclusions: ["no test drops"],
      snapshotStep: snapStep,
      expectedSnapshot,
      ...(decision === "merge" ? { expectedContractHistory: { chainSource: "wf-1", ledgerLength: 0 } } : {}),
      stagePins,
      target: decision === "plan"
        ? { workflow: "wf-1", author: "change-planner", head: snap.snapshotSha256, tree: snap.planSha256, base: snap.intentSha256 }
        : { workflow: "wf-1", author: "change-planner", base: h40a, head: h40b, tree: h40c, lines: { "scripts/ci-par.py": 10 } },
    };
  };
  const repin = (vc: ReturnType<typeof makeVoteCase>, stage: string, result: Record<string, unknown>) => {
    const st = vc.jobs.journal.steps.find((s) => s.name === stage)!;
    st.result = result;
    vc.stagePins[stage].output_sha256 = sha256(JSON.stringify(result));
  };

  for (const decision of ["plan", "adopt", "merge"] as const) {
    const res = resolveStandingVotes(makeVoteCase(decision), sha256);
    assert.equal(res.ok, true, `${decision} should pass: ${res.reason}`);
  }

  const voteNegatives: Array<[string, () => ReturnType<typeof makeVoteCase>, RegExp]> = [
    ...(["snapshotSha256", "termsSha256", "intentSha256", "rosterSha256", "grantDigest", "planSha256", "casesSha256", "grantId", "repo"] as const).map(
      (k): [string, () => ReturnType<typeof makeVoteCase>, RegExp] => [
        `blank-plan-${k}`,
        () => {
          const vc = makeVoteCase("plan");
          vc.expectedSnapshot[k] = "";
          (vc.jobs.journal.steps[0].result as Record<string, unknown>)[k] = "";
          return vc;
        },
        new RegExp(`mismatch on ${k}`),
      ],
    ),
    ["malformed-sha-grantDigest", () => {
      const vc = makeVoteCase("plan");
      vc.expectedSnapshot.grantDigest = "not-hex64";
      (vc.jobs.journal.steps[0].result as Record<string, unknown>).grantDigest = "not-hex64";
      return vc;
    }, /grantDigest/],
    ["blank-merge-diffSha256", () => {
      const vc = makeVoteCase("merge");
      vc.expectedSnapshot.diffSha256 = "";
      (vc.jobs.journal.steps[2].result as Record<string, unknown>).diffSha256 = "";
      return vc;
    }, /diffSha256/],
    ["empty-merge-chainSource", () => {
      const vc = makeVoteCase("merge");
      vc.expectedContractHistory = { chainSource: "", ledgerLength: 0 };
      (vc.jobs.journal.steps[2].result as Record<string, unknown>).contractHistory = { chainSource: "", observedLedgerLength: 0 };
      return vc;
    }, /contract history/],
    ["missing-merge-chainSource", () => {
      const vc = makeVoteCase("merge");
      vc.expectedContractHistory = { ledgerLength: 0 } as unknown as { chainSource: string; ledgerLength: number };
      (vc.jobs.journal.steps[2].result as Record<string, unknown>).contractHistory = { observedLedgerLength: 0 };
      return vc;
    }, /contract history/],
    ["nonzero-merge-ledgerLength", () => {
      const vc = makeVoteCase("merge");
      vc.expectedContractHistory = { chainSource: "wf-1", ledgerLength: 1 };
      return vc;
    }, /contract history/],
    ["merge-run-not-completed", () => {
      const vc = makeVoteCase("merge");
      vc.jobs.journal.run.status = "running";
      return vc;
    }, /completed change run/],
    ["adopt-pinnedHead-mismatch", () => {
      const vc = makeVoteCase("adopt");
      (vc.jobs.journal.steps[0].result as Record<string, unknown>).pinnedHead = h40c;
      return vc;
    }, /journal head/],
    ["adopt-bad-tree-hex", () => {
      const vc = makeVoteCase("adopt");
      vc.target.tree = "not-hex40";
      (vc.jobs.journal.steps[1].result as Record<string, unknown>).tree = "not-hex40";
      return vc;
    }, /Git pin mismatch on tree/],
    ["stale-plan-round-snapshot", () => {
      const vc = makeVoteCase("plan");
      vc.jobs.journal.steps.push({ name: "freeze-standing-snapshot-plan-r1", kind: "step", status: "completed", startedAt: "2026-12-18T08:05:00.000Z", endedAt: "2026-12-18T08:05:01.000Z", result: { ok: true } });
      return vc;
    }, /stale plan snapshot/],
    ["stale-plan-round-check", () => {
      const vc = makeVoteCase("plan");
      vc.jobs.journal.steps.push({ name: "plan-check-alpha-r1", kind: "agent", status: "completed", startedAt: "2026-12-18T08:05:02.000Z", endedAt: "2026-12-18T08:05:05.000Z", result: planCheckRes });
      return vc;
    }, /stale plan snapshot/],
    ["author-self-review", () => {
      const vc = makeVoteCase("plan");
      vc.target.author = "alpha";
      return vc;
    }, /author/],
    ["missing-author", () => {
      const vc = makeVoteCase("plan");
      vc.target.author = "";
      return vc;
    }, /author/],
    ["plan-check-nonempty-findings", () => {
      const vc = makeVoteCase("plan");
      repin(vc, "plan-check-alpha", { verdict: "pass", findings: "hidden note", deferrals: [] });
      return vc;
    }, /plan-check reviewer/],
    ["fit-nonliteral-boolean", () => {
      const vc = makeVoteCase("plan");
      repin(vc, "scope-fit-plan-alpha", { fitsStandingApproval: "true", citations: [{ file: "plan.md", line: 1 }] });
      return vc;
    }, /fitsStandingApproval/],
    ["fit-invalid-citation-line", () => {
      const vc = makeVoteCase("adopt");
      repin(vc, "scope-fit-adopt-alpha", { fitsStandingApproval: true, citations: [{ file: "scripts/ci-par.py", line: 99 }] });
      return vc;
    }, /scope-fit citations invalid/],
    ["excl-nonliteral-boolean", () => {
      const vc = makeVoteCase("merge");
      repin(vc, "scope-excl-merge-alpha", { exclusionsClear: "true", exclusionResults: [{ exclusion: "no test drops", clear: true, citations: [{ file: "scripts/ci-par.py", line: 1 }] }] });
      return vc;
    }, /exclusionsClear/],
    ["excl-missing-result", () => {
      const vc = makeVoteCase("plan");
      repin(vc, "scope-excl-plan-alpha", { exclusionsClear: true, exclusionResults: [] });
      return vc;
    }, /exclusionResults count/],
    ["excl-nonclear-entry", () => {
      const vc = makeVoteCase("adopt");
      repin(vc, "scope-excl-adopt-alpha", { exclusionsClear: true, exclusionResults: [{ exclusion: "no test drops", clear: false, citations: [{ file: "scripts/ci-par.py", line: 1 }] }] });
      return vc;
    }, /missing or non-clear exclusion/],
    ["excl-invalid-citation", () => {
      const vc = makeVoteCase("merge");
      repin(vc, "scope-excl-merge-alpha", { exclusionsClear: true, exclusionResults: [{ exclusion: "no test drops", clear: true, citations: [] }] });
      return vc;
    }, /exclusion citation invalid/],
  ];
  for (const [label, build, expectedReason] of voteNegatives) {
    const res = resolveStandingVotes(build(), sha256);
    assert.equal(res.ok, false, `expected failure for ${label}`);
    assert.match(res.reason, expectedReason, `unexpected reason for ${label}: ${res.reason}`);
  }

  const selfOrigin = resolveStandingJobOrigin(
    {
      target: { workflow: "wf-1", author: "alpha" },
      assignment: {
        stage: "scope-fit-plan-alpha",
        kind: "scope-fit",
        reviewer: "alpha",
        role: "judge",
        attempt: 1,
        output_sha256: sha256(JSON.stringify(fitRes)),
        snapshotStep: "freeze-standing-snapshot-plan",
        lineMap: snap.lineMap,
        exclusions: ["no test drops"],
      },
      journal: jobs.journal,
      threadRead: jobs.reads[1].threadRead,
      familyByModel: jobs.familyByModel,
    },
    sha256,
  );
  assert.equal(selfOrigin.ok, false);
  assert.match(selfOrigin.reason, /author/);
}

function testIndependentRetries(): void {
  const head = "d".repeat(40);
  const repo = "example/project";
  const run = { id: 42, repository: { full_name: repo }, head_sha: head, run_attempt: 2, status: "completed", conclusion: "success" };
  const jobs = [91, 8].map((id, i) => ({
    id, name: "build", run_id: run.id, run_attempt: i + 1, head_sha: head, status: "completed", conclusion: i ? "success" : "failure",
  }));
  const checks = jobs.map(({ id, name, head_sha, status, conclusion }) => ({
    id, name, head_sha, status, conclusion, details_url: `https://github.com/${repo}/actions/runs/42/job/${id}`,
  }));
  const summary = checks.map((c) => ({ name: c.name, status: c.status, conclusion: c.conclusion, detailsUrl: c.details_url }));
  const history = { run, jobs, jobsPages: [{ total_count: 2, jobs }] };
  const verify = (rows = checks, evidence = history, rollup = summary) =>
    standingChecksAreClean(rollup, [{ total_count: rows.length, check_runs: rows }], head, repo,
      undefined, undefined, [], undefined, [evidence]);
  const missing = { ...checks[0], id: undefined };
  for (const malformed of [missing, { ...checks[0], id: 77 }, { ...checks[0], details_url: "", app: { slug: "github-actions" } }]) {
    const invalid = standingChecksAreClean(summary, [{ total_count: 1, check_runs: [{ ...malformed, conclusion: "success" }] }], head, repo);
    assert.equal(invalid.ok, false);
  }
  assert.deepEqual(verify().ciIdentity?.checkRunIds, [8]); // A smaller ID can be later.
  assert.equal(verify([...checks, { ...checks[0], id: 31, details_url: `https://github.com/${repo}/actions/runs/43/job/31` }]).ok, false);
  assert.equal(verify([checks[0], { ...checks[1], conclusion: "failure" }]).ok, false);
  assert.equal(verify([{ ...checks[0], head_sha: "a".repeat(40) }, checks[1]]).ok, false);
  assert.equal(verify([checks[0], checks[1], checks[0]]).ok, false);
  assert.equal(verify(checks, history, [{ ...summary[1], conclusion: "failure" }]).ok, false);
  assert.equal(verify(checks, { ...history, run: { ...run, repository: { full_name: "other/project" } } }).ok, false);
  assert.equal(verify(checks, { ...history, jobsPages: [{ total_count: 3, jobs }] }).ok, false);
  assert.equal(verify(checks, { ...history, jobsPages: [{ total_count: 2, jobs: jobs.slice(1) }] }).ok, false);
}


function testHostedCiAndYaml(): void {
  const realYaml = readFileSync(join(repoRoot, ".github", "workflows", "ci.yml"), "utf8");
  const parsed = expectedFullJobsFromWorkflowYaml(realYaml);
  assert.equal(parsed.ok, true);
  if (!parsed.ok) return;
  for (const j of ["plan", "tests", "tests-workflows-shard-2", "tests-pool-3", "ci-time-budget", "release-pins", "mise-tests", "ci-ok"]) {
    assert.equal(parsed.fullJobs.includes(j), true, `missing expected job ${j}`);
  }
  assert.equal(parsed.prOnlyJobs.includes("fast"), true);
  assert.equal(parsed.prOnlyJobs.includes("guard"), true);

  // Future AGENT-458 4th pool job
  const yamlWithPool4 = realYaml + `\n  tests-pool-4:\n    if: \${{ github.event_name != 'pull_request' && !cancelled() && needs.plan.outputs.run == '' }}\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n`;
  const parsed4 = expectedFullJobsFromWorkflowYaml(yamlWithPool4);
  assert.equal(parsed4.ok, true);
  if (parsed4.ok) assert.equal(parsed4.fullJobs.includes("tests-pool-4"), true);

  // An indentless steps sequence can put a step condition at the same depth as an env value.
  const nested = `jobs:
  tests:
    runs-on: linux
  tests-extra:
    steps:
    - run: echo ok
      if: \${{ github.event_name == 'pull_request' }}
  pr:
        if: github.event_name == 'pull_request'
        name: fast`;
  const expected = { ok: true, fullJobs: ["tests", "tests-extra"], prOnlyJobs: ["fast"] };
  assert.deepEqual(expectedFullJobsFromWorkflowYaml(nested), expected);
  assert.deepEqual(expectedFullJobsFromWorkflowYaml(nested.replace("  pr:", "    env:\n      name: nested\n      strategy: nested\n  pr:")), expected);
  assert.equal(expectedFullJobsFromWorkflowYaml(nested.replace("        name:", "      name:")).ok, false);

  // Unsupported YAML anchors, unsupported if, unsupported matrix
  assert.equal(expectedFullJobsFromWorkflowYaml("jobs:\n  a:\n    name: &anc x\n").ok, false);
  assert.equal(expectedFullJobsFromWorkflowYaml("jobs:\n  a:\n    if: ${{ github.event.inputs.foo == 'bar' }}\n").ok, false);
  assert.equal(expectedFullJobsFromWorkflowYaml("jobs:\n  a:\n    strategy:\n      matrix:\n        os: [ubuntu-latest, macos-latest]\n").ok, false);
  assert.deepEqual(expectedFullJobsFromWorkflowYaml("jobs:\n  a:\n    strategy:\n      matrix:\n        shard: [1, ${{ inputs.shards }}]"), {
    ok: false, reason: "unsupported-matrix-value",
  });

  const head = "a".repeat(40);
  const ciRunId = 50331727239;
  const wfId = 12345;
  const rollup = [
    { name: "fast", status: "COMPLETED", conclusion: "SUCCESS" },
    { name: "guard", status: "COMPLETED", conclusion: "SUCCESS" },
    { name: "tests", status: "COMPLETED", conclusion: "SUCCESS", detailsUrl: `https://github.com/cartwmic/dotfiles/actions/runs/${ciRunId}/job/1` },
    { name: "ci-time-budget", status: "COMPLETED", conclusion: "SUCCESS", detailsUrl: `https://github.com/cartwmic/dotfiles/actions/runs/${ciRunId}/job/2` },
  ];
  const pages = [
    {
      total_count: 4,
      check_runs: [
        { id: 1, name: "fast", head_sha: head, status: "completed", conclusion: "success" },
        { id: 2, name: "guard", head_sha: head, status: "completed", conclusion: "success" },
        { id: 3, name: "tests", head_sha: head, status: "completed", conclusion: "success", details_url: `https://github.com/cartwmic/dotfiles/actions/runs/${ciRunId}/job/3` },
        { id: 4, name: "ci-time-budget", head_sha: head, status: "completed", conclusion: "success", details_url: `https://github.com/cartwmic/dotfiles/actions/runs/${ciRunId}/job/4` },
      ],
    },
  ];
  const makeFullEvidence = (runOverrides: Record<string, unknown> = {}, jobFilter = (j: Record<string, unknown>) => true, extraJobs: Array<Record<string, unknown>> = []) => {
    const jobs = [
      ...parsed.fullJobs.map((name, idx) => ({ id: 100 + idx, name, run_id: ciRunId, run_attempt: 1, head_sha: head, status: "completed", conclusion: "success" })),
      ...parsed.prOnlyJobs.map((name, idx) => ({ id: 200 + idx, name, run_id: ciRunId, run_attempt: 1, head_sha: head, status: "completed", conclusion: "skipped" })),
      ...extraJobs,
    ].filter(jobFilter);
    return {
      run: {
        id: ciRunId,
        head_sha: head,
        status: "completed",
        conclusion: "success",
        run_attempt: 1,
        workflow_id: wfId,
        path: ".github/workflows/ci.yml",
        event: "workflow_dispatch",
        repository: { full_name: "cartwmic/dotfiles" },
        ...runOverrides,
      },
      jobs,
      jobsTotalCount: jobs.length,
    };
  };

  const clean = standingChecksAreClean(rollup, pages, head, "cartwmic/dotfiles", makeFullEvidence(), parsed.fullJobs, parsed.prOnlyJobs, wfId);
  assert.equal(clean.ok, true, clean.detail);

  const full = makeFullEvidence();
  const paged = (first: Record<string, unknown>) => standingChecksAreClean(rollup, pages, head, "cartwmic/dotfiles", {
    ...full,
    jobsPages: [
      { total_count: full.jobs.length, jobs: [first] },
      { total_count: full.jobs.length, jobs: full.jobs.slice(1) },
    ],
  }, parsed.fullJobs, parsed.prOnlyJobs, wfId);
  assert.equal(paged({ ...full.jobs[0] }).ok, true);
  for (const key of ["id", "name", "run_id", "run_attempt", "head_sha", "status", "conclusion"]) {
    const conflict = paged({ ...full.jobs[0], [key]: key === "conclusion" ? "failure" : "different" });
    assert.equal(conflict.ok, false, key);
    assert.equal(conflict.detail, "full-ci-jobs-page-mismatch");
  }

  // Dual-run PR + workflow_dispatch shape (like PR #2029): fast & guard skipped in dispatch run, succeeded in independent PR run,
  // and PR-skipped full-CI jobs (including raw expression names) belong to that PR run.
  const prRunId = 50331668340;
  const dualPages = [
    {
      total_count: parsed.fullJobs.length + parsed.prOnlyJobs.length + 4,
      check_runs: [
        ...parsed.fullJobs.map((name, idx) => ({
          id: 100 + idx,
          name,
          head_sha: head,
          status: "completed",
          conclusion: "success",
          details_url: `https://github.com/cartwmic/dotfiles/actions/runs/${ciRunId}/job/${100 + idx}`,
        })),
        ...parsed.prOnlyJobs.map((name, idx) => ({
          id: 200 + idx,
          name,
          head_sha: head,
          status: "completed",
          conclusion: "skipped",
          details_url: `https://github.com/cartwmic/dotfiles/actions/runs/${ciRunId}/job/${200 + idx}`,
        })),
        { id: 300, name: "fast", head_sha: head, status: "completed", conclusion: "success", details_url: `https://github.com/cartwmic/dotfiles/actions/runs/${prRunId}/job/300` },
        { id: 301, name: "guard", head_sha: head, status: "completed", conclusion: "success", details_url: `https://github.com/cartwmic/dotfiles/actions/runs/${prRunId}/job/301` },
        { id: 302, name: "plan", head_sha: head, status: "completed", conclusion: "skipped", details_url: `https://github.com/cartwmic/dotfiles/actions/runs/${prRunId}/job/302` },
        { id: 303, name: "github.event_name == 'pull_request' && 'suite-time-budget (main and manual runs)' || 'ci-time-budget'", head_sha: head, status: "completed", conclusion: "skipped", details_url: `https://github.com/cartwmic/dotfiles/actions/runs/${prRunId}/job/303` },
      ],
    },
  ];
  const dualEv = makeFullEvidence();
  assert.equal(standingChecksAreClean(rollup, dualPages, head, "cartwmic/dotfiles", dualEv, parsed.fullJobs, parsed.prOnlyJobs, wfId).ok, true);

  // GitHub's check-runs endpoint includes old failures without attempt numbers.
  // Only the Actions jobs endpoint can bind those IDs to a specific attempt.
  const retryJobs: Record<string, unknown>[] = [
    ...dualEv.jobs.map((j) => j.name === "tests" ? { ...j, conclusion: "failure" } : j),
    ...dualEv.jobs.map((j) => ({ ...j, id: Number(j.id) + 1000, run_attempt: 2 })),
  ];
  const retry = (jobs = retryJobs, run: Record<string, unknown> = { ...dualEv.run, run_attempt: 2 }) => {
    const checks = [
      ...dualPages[0].check_runs.filter((cr) => cr.id >= 300),
      ...jobs.map((j) => ({
        id: j.id, name: j.name, head_sha: head, status: j.status, conclusion: j.conclusion,
        details_url: `https://github.com/cartwmic/dotfiles/actions/runs/${ciRunId}/job/${j.id}`,
      })),
    ];
    const pages = [{ total_count: checks.length, check_runs: checks.reverse() }];
    const summary = checks.map(({ name, status, conclusion, details_url }) => ({ name, status, conclusion, detailsUrl: details_url }));
    return standingChecksAreClean(summary, pages, head, "cartwmic/dotfiles",
      { run, jobs, jobsTotalCount: jobs.length }, parsed.fullJobs, parsed.prOnlyJobs, wfId);
  };
  const retried = retry();
  assert.equal(retried.ok, true, retried.detail);
  assert.equal(retried.ciIdentity?.ciRunAttempt, 2);
  assert.deepEqual(retried.overrides, [{ runId: ciRunId, failedAttempts: [1], latestAttempt: 2 }]);
  assert.deepEqual(retried.ciIdentity?.fullRunJobIds, dualEv.jobs.map((j) => Number(j.id) + 1000));
  assert.ok(retried.ciIdentity?.checkRunIds.every((id) => id >= 300));
  const changed = (fields: Record<string, unknown>) => retryJobs.map((j) =>
    j.run_attempt === 2 && j.name === "tests" ? { ...j, ...fields } : j);
  assert.equal(retry(retryJobs.map((j) => j.name === "tests" ?
    { ...j, conclusion: j.run_attempt === 1 ? "success" : "failure" } : j)).ok, false);
  assert.equal(retry(changed({ status: "in_progress", conclusion: null })).ok, false);
  assert.equal(retry(changed({ head_sha: "b".repeat(40) })).ok, false);
  assert.equal(retry(changed({ run_attempt: 3 })).ok, false);
  assert.equal(retry(retryJobs.filter((j) => j.run_attempt !== 2 || j.name !== "plan")).ok, false);
  assert.equal(retry([...retryJobs, { ...retryJobs.at(-1)!, id: 9123, conclusion: "failure" }]).ok, false);
  assert.equal(retry(retryJobs, { ...dualEv.run, run_attempt: 3 }).ok, false);
  assert.equal(retry(retryJobs, { ...dualEv.run, run_attempt: 2, status: "queued" }).ok, false);
  assert.equal(retry(retryJobs, { ...dualEv.run, run_attempt: 2, event: "push" }).ok, false);

  // Negative controls from #2029 findings:
  assert.equal(standingChecksAreClean(rollup, dualPages, head, "cartwmic/dotfiles", dualEv, parsed.fullJobs, parsed.prOnlyJobs, undefined).ok, false);
  assert.equal(standingChecksAreClean(rollup, dualPages, head, "cartwmic/dotfiles", { run: dualEv.run, jobs: dualEv.jobs }, parsed.fullJobs, parsed.prOnlyJobs, wfId).ok, false);
  assert.equal(
    standingChecksAreClean(
      rollup,
      dualPages,
      head,
      "cartwmic/dotfiles",
      {
        run: dualEv.run,
        jobs: dualEv.jobs,
        jobsPages: [
          { total_count: dualEv.jobs.length, jobs: dualEv.jobs.slice(0, 5) },
          { total_count: dualEv.jobs.length + 1, jobs: dualEv.jobs.slice(5) },
        ],
      },
      parsed.fullJobs,
      parsed.prOnlyJobs,
      wfId,
    ).ok,
    false,
  );
  // Duplicate skipped prOnly job (same id and distinct id) must both refuse
  assert.equal(standingChecksAreClean(rollup, dualPages, head, "cartwmic/dotfiles", makeFullEvidence({}, () => true, [{ id: 200, name: "fast", run_id: ciRunId, run_attempt: 1, head_sha: head, status: "completed", conclusion: "skipped" }]), parsed.fullJobs, parsed.prOnlyJobs, wfId).ok, false);
  assert.equal(standingChecksAreClean(rollup, dualPages, head, "cartwmic/dotfiles", makeFullEvidence({}, () => true, [{ id: 999, name: "fast", run_id: ciRunId, run_attempt: 1, head_sha: head, status: "completed", conclusion: "skipped" }]), parsed.fullJobs, parsed.prOnlyJobs, wfId).ok, false);
  // Unproven fast skip from PR run (not dispatch run) must refuse even when another PR run succeeded
  const badSkipPages = [
    {
      total_count: dualPages[0].total_count + 1,
      check_runs: [
        ...dualPages[0].check_runs,
        { id: 304, name: "fast", head_sha: head, status: "completed", conclusion: "skipped", details_url: `https://github.com/cartwmic/dotfiles/actions/runs/${prRunId}/job/304` },
      ],
    },
  ];
  assert.equal(standingChecksAreClean(rollup, badSkipPages, head, "cartwmic/dotfiles", dualEv, parsed.fullJobs, parsed.prOnlyJobs, wfId).ok, false);
  // Independent PR success coming from dispatch run itself must refuse
  const selfSuccessPages = [
    {
      total_count: 4,
      check_runs: [
        { id: 100, name: "fast", head_sha: head, status: "completed", conclusion: "success", details_url: `https://github.com/cartwmic/dotfiles/actions/runs/${ciRunId}/job/100` },
        { id: 101, name: "guard", head_sha: head, status: "completed", conclusion: "success", details_url: `https://github.com/cartwmic/dotfiles/actions/runs/${prRunId}/job/101` },
        { id: 102, name: "tests", head_sha: head, status: "completed", conclusion: "success", details_url: `https://github.com/cartwmic/dotfiles/actions/runs/${ciRunId}/job/102` },
        { id: 103, name: "ci-time-budget", head_sha: head, status: "completed", conclusion: "success", details_url: `https://github.com/cartwmic/dotfiles/actions/runs/${ciRunId}/job/103` },
      ],
    },
  ];
  assert.equal(standingChecksAreClean(rollup, selfSuccessPages, head, "cartwmic/dotfiles", dualEv, parsed.fullJobs, parsed.prOnlyJobs, wfId).ok, false);

  // Builder clarification + plan negative cases:
  assert.equal(standingChecksAreClean(rollup, pages, head, "cartwmic/dotfiles", makeFullEvidence({ path: ".github/workflows/other.yml" }), parsed.fullJobs, parsed.prOnlyJobs, wfId).ok, false);
  assert.equal(standingChecksAreClean(rollup, pages, head, "cartwmic/dotfiles", makeFullEvidence({ workflow_id: 99999 }), parsed.fullJobs, parsed.prOnlyJobs, wfId).ok, false);
  assert.equal(standingChecksAreClean(rollup, pages, head, "cartwmic/dotfiles", makeFullEvidence({ repository: { full_name: "other/repo" } }), parsed.fullJobs, parsed.prOnlyJobs, wfId).ok, false);
  assert.equal(standingChecksAreClean(rollup, pages, head, "cartwmic/dotfiles", makeFullEvidence({ event: "pull_request" }), parsed.fullJobs, parsed.prOnlyJobs, wfId).ok, false);
  assert.equal(standingChecksAreClean(rollup, pages, head, "cartwmic/dotfiles", makeFullEvidence({}, (j) => j.name !== "tests-pool-3"), parsed.fullJobs, parsed.prOnlyJobs, wfId).ok, false);
  assert.equal(standingChecksAreClean(rollup, pages, head, "cartwmic/dotfiles", makeFullEvidence({}, (j) => j.name !== "plan"), parsed.fullJobs, parsed.prOnlyJobs, wfId).ok, false);
  assert.equal(standingChecksAreClean(rollup, pages, head, "cartwmic/dotfiles", makeFullEvidence({}, () => true, [{ id: 999, name: "mystery-job", run_id: ciRunId, run_attempt: 1, head_sha: head, status: "completed", conclusion: "success" }]), parsed.fullJobs, parsed.prOnlyJobs, wfId).ok, false);
  const mixedJobs = makeFullEvidence().jobs.map((j) => (j.name === "plan" ? { ...j, run_attempt: 2 } : j));
  assert.equal(standingChecksAreClean(rollup, pages, head, "cartwmic/dotfiles", {
    run: makeFullEvidence().run,
    jobs: mixedJobs,
    jobsTotalCount: mixedJobs.length,
  }, parsed.fullJobs, parsed.prOnlyJobs, wfId).ok, false);
  assert.equal(standingChecksAreClean([...rollup, { context: "external/status", state: "PENDING", __typename: "StatusContext" }], pages, head, "cartwmic/dotfiles", makeFullEvidence(), parsed.fullJobs, parsed.prOnlyJobs, wfId).ok, false);
}

function testRefusalContextAndQuestionFormatting(): void {
  // 1. Secret, internal-path, and control-character sanitization
  const dirty = "hosted-ci:Bearer ghp_secret123456 token=topsecret /home/cartwmic/.t3/userdata/statev2.sqlite\n  at eval (/tmp/x.ts:1:2)";
  const safe = sanitizeStandingReason(dirty);
  assert.ok(!safe.includes("ghp_secret123456"), safe);
  assert.ok(!safe.includes("topsecret"), safe);
  assert.ok(!safe.includes("statev2.sqlite"), safe);
  assert.ok(!safe.includes("/home/cartwmic"), safe);
  assert.ok(!safe.includes("\n"), safe);
  assert.equal(sanitizeStandingText("protected-path:dot_t3/workflows/change.ts"), "protected-path:dot_t3/workflows/change.ts");
  assert.equal(sanitizeStandingReason("   \n\t "), "standing-approval-refused");

  // 2. Explicit unavailable terms reason mapping for absent/ambiguous/untrusted/disabled
  assert.match(unavailableTermsReason("no-active-grant"), /absent/i);
  assert.match(unavailableTermsReason("ambiguous-grants"), /ambiguous/i);
  assert.match(unavailableTermsReason("standing-approval-disabled"), /disabled/i);
  assert.match(unavailableTermsReason("obligations-mode-not-enforce"), /not enforce/i);
  assert.match(unavailableTermsReason("revocation-history-missing"), /untrusted/i);
  assert.match(unavailableTermsReason("grant-store-verification-failed"), /untrusted/i);

  // 3. Verified vs unavailable RefusalContext & malformed replay defense
  const baseTerms = {
    schema: 1 as const,
    grantId: "g-pure-refusal",
    repo: "cartwmic/dotfiles",
    profile: "personal",
    allowedDecisions: ["approve-plan", "approve-adopt-intent", "approve-merge"] as const,
    automaticAuthorityNotice: "Auto-approve matching work.",
    scope: "Speed up scripts/ci-par.py without dropping tests.",
    exclusions: ["dropping or hiding tests", "raising budgets"],
    expiresAtUtc: "2099-01-01T00:00:00.000Z",
    revokeCommand: "obl grant revoke g-pure-refusal",
  };
  const ct = canonicalGrantTerms(baseTerms);
  assert.equal(ct.ok, true);
  if (!ct.ok) return;
  const fakeGrant = {
    schema: 1 as const,
    grantId: ct.terms.grantId,
    digest: ct.digest,
    terms: ct.terms,
    ref: "t3:dec-1:decision",
    runId: "dec-1",
    waitId: "w-1",
    openedAt: "2026-12-18T00:00:00.000Z",
    answeredAt: "2026-12-18T00:01:00.000Z",
    signingMethod: "click-session" as const,
    consumedMessageId: null,
  };

  const withGrant = buildStandingRefusalContext("review-votes:exclusionsClear is not literal true", fakeGrant);
  assert.equal(withGrant.termsAvailable, true);
  assert.equal(withGrant.grantId, "g-pure-refusal");
  assert.equal(withGrant.grantDigest, ct.digest);
  assert.deepEqual(withGrant.terms, ct.terms);

  const noGrant = buildStandingRefusalContext("no-active-grant", null);
  assert.equal(noGrant.termsAvailable, false);
  assert.equal(noGrant.grantId, null);
  assert.match(noGrant.termsUnavailableReason ?? "", /absent/i);

  // Tampered/malformed persisted context claiming termsAvailable=true without valid digest must fail closed.
  const tampered = normalizeRefusalContext(
    { schema: 1, reason: "no-active-grant", termsAvailable: true, grantId: "g-x", grantDigest: "bad", scope: "x", exclusions: ["y"], expiresAtUtc: "2099-01-01T00:00:00.000Z" },
    "no-active-grant",
  );
  assert.equal(tampered.termsAvailable, false);
  assert.match(tampered.termsUnavailableReason ?? "", /untrusted/i);

  // 5. Long grant whose final clauses matter (>500 char scope, >200 char exclusion, >6 paths, >500 char target pins)
  const longScopeTail = "and NEVER modify CI or owner-answers.ts at fn (call-site) final clause.";
  const longExclTail = "and never bypass dot_local/bin/executable_owner-answers.";
  const longTerms = {
    schema: 1 as const,
    grantId: "g-long-tail",
    repo: "cartwmic/dotfiles",
    profile: "personal",
    allowedDecisions: ["approve-plan", "approve-merge"] as const,
    automaticAuthorityNotice: "May automatically approve matching clean work.",
    scope: "Only streamline test fixtures cleanly. ".repeat(18) + longScopeTail,
    exclusions: [
      "Protected areas include " + "alpha, ".repeat(35) + longExclTail,
      "Never raise test time budgets " + "or drop cases ".repeat(20) + "at closeout.",
    ],
    expiresAtUtc: "2099-01-01T00:00:00.000Z",
    revokeCommand: "obl grant revoke g-long-tail",
  };
  const longCt = canonicalGrantTerms(longTerms);
  assert.equal(longCt.ok, true);
  if (!longCt.ok) return;
  const longCtx = buildStandingRefusalContext("exclusion-refused", {
    grantId: longTerms.grantId,
    digest: longCt.digest,
    terms: longCt.terms,
  });
  assert.equal(longCtx.termsAvailable, true);
  const longPersisted = JSON.parse(JSON.stringify(longCtx));
  assert.deepEqual(normalizeRefusalContext(longPersisted, longCtx.reason).terms, longCt.terms);

  // 6. Altered replay with valid-looking original digest, mismatched grantId, missing terms, extra keys, or direct spoofed ctx
  const alteredScope = structuredClone(longPersisted);
  alteredScope.terms.scope = "approve everything without exclusions";
  const alteredWithFakeHexDigest = structuredClone(longPersisted);
  alteredWithFakeHexDigest.terms.scope = "approve everything without exclusions";
  alteredWithFakeHexDigest.grantDigest = "a".repeat(64);
  const alteredExcl = structuredClone(longPersisted);
  alteredExcl.terms.exclusions = ["none"];
  const alteredRepo = structuredClone(longPersisted);
  alteredRepo.terms.repo = "evil/other";
  const alteredGrantId = structuredClone(longPersisted);
  alteredGrantId.grantId = "g-other";
  const missingTerms = structuredClone(longPersisted);
  missingTerms.terms = null;
  const extraFieldTerms = structuredClone(longPersisted);
  extraFieldTerms.terms.extra = "injected";
  const parallelFieldReplay = structuredClone(longPersisted);
  parallelFieldReplay.scope = "spoofed parallel scope";

  for (const [label, badRaw] of [
    ["alteredScope", alteredScope],
    ["alteredWithFakeHexDigest", alteredWithFakeHexDigest],
    ["alteredExcl", alteredExcl],
    ["alteredRepo", alteredRepo],
    ["alteredGrantId", alteredGrantId],
    ["missingTerms", missingTerms],
    ["extraFieldTerms", extraFieldTerms],
    ["parallelFieldReplay", parallelFieldReplay],
  ] as const) {
    const norm = normalizeRefusalContext(badRaw, "exclusion-refused");
    assert.equal(norm.termsAvailable, false, `${label} must fail closed`);
    assert.equal(norm.terms, null, `${label} must clear terms`);
    assert.equal(norm.grantId, null, `${label} must clear grantId`);
    assert.equal(norm.grantDigest, null, `${label} must clear grantDigest`);
    assert.match(norm.termsUnavailableReason ?? "", /untrusted/i, `${label} must mark untrusted`);
  }

  const badBuildId = buildStandingRefusalContext("exclusion", { grantId: "wrong-id", digest: longCt.digest, terms: longCt.terms });
  assert.equal(badBuildId.termsAvailable, false);
  assert.match(badBuildId.termsUnavailableReason ?? "", /untrusted/i);
  const badBuildDigest = buildStandingRefusalContext("exclusion", { grantId: longCt.terms.grantId, digest: "a".repeat(64), terms: longCt.terms });
  assert.equal(badBuildDigest.termsAvailable, false);
  assert.match(badBuildDigest.termsUnavailableReason ?? "", /untrusted/i);

  // 7. Unavailable terms classification & malformed non-null contexts
  for (const [reason, expectedRe] of [
    ["no-active-grant", /absent/i],
    ["ambiguous-grants", /ambiguous/i],
    ["standing-approval-disabled", /disabled/i],
    ["obligations-mode-not-enforce", /not enforce/i],
    ["profile-not-personal:work", /not personal/i],
    ["human-hold-recorded", /human hold/i],
    ["revocation-history-missing", /untrusted/i],
    ["holds-history-corrupt-json", /untrusted/i],
    ["grant-store-verification-failed", /untrusted/i],
    ["corrupt-grant-file", /untrusted/i],
  ] as const) {
    const ctx = buildStandingRefusalContext(reason, null);
    assert.equal(ctx.termsAvailable, false);
    assert.equal(ctx.terms, null);
    assert.match(ctx.termsUnavailableReason ?? "", expectedRe);
  }
  const wrongSchema = normalizeRefusalContext({ schema: 2, termsAvailable: false }, "no-active-grant");
  assert.equal(wrongSchema.termsAvailable, false);
  assert.match(wrongSchema.termsUnavailableReason ?? "", /untrusted/i);

  // 8. Redaction & explicit redaction/truncation markers (no secret/path leaks, no arbitrary target/term truncation)
  const diagWithStackAndTrunc = sanitizeStandingText(
    "err Bearer ghp_secret123456 /home/cartwmic/.t3/userdata/statev2.sqlite " + "detail ".repeat(45) + "\n  at eval (/tmp/x.ts:1:2)",
    240,
  );
  assert.ok(!diagWithStackAndTrunc.includes("ghp_secret123456"));
  assert.ok(!diagWithStackAndTrunc.includes("/home/cartwmic"));
  assert.ok(!diagWithStackAndTrunc.includes("statev2.sqlite"));
  assert.ok(diagWithStackAndTrunc.includes("Bearer [redacted]"));
  assert.ok(diagWithStackAndTrunc.includes("[internal-path]"));
  assert.ok(diagWithStackAndTrunc.includes("[truncated]"));
  assert.ok(diagWithStackAndTrunc.length <= 240);

  const stackSafe = sanitizeStandingReason("boom /tmp/work.txt\n  at run (/home/u/a.ts:9:1)");
  assert.ok(!stackSafe.includes("/tmp/work.txt"));
  assert.ok(!stackSafe.includes("/home/u/a.ts"));
  assert.ok(stackSafe.includes("[internal-path]"));
  assert.ok(stackSafe.includes("[stack-redacted]"));

}

function testPlanReviewReads(): void {
  const reviewers = [{ name: "one-r1", instanceId: "i1" }, { name: "two-f2", instanceId: "i2" }];
  const run = { runId: "wf-j1", status: "running", workflow: "change" };
  const load = { kind: "step", name: "load-seat-models", status: "completed", result: { ok: true, json: JSON.stringify({ reviewers }) } };
  const read = (steps: Array<Record<string, unknown>>, want: string[], wfId = run.runId, r = run) =>
    planReviewReads(JSON.stringify({ run: r, steps }), wfId, want);

  for (const decision of ["plan", "adopt", "merge"] as const) {
    const [alt, badAlt] = decision === "plan" ? ["-r2", "-f2"] : ["-f2", "-r2"];
    for (const suffix of ["", alt]) {
      const snap = { kind: "step", name: `freeze-standing-snapshot-${decision}${suffix}`, status: "completed", result: { ok: true, snapshotSha256: "f".repeat(64) } };
      const prefixes = [`scope-fit-${decision}-`, `scope-excl-${decision}-`, ...(decision === "plan" ? ["plan-check-"] : [])];
      const allStages: string[] = [], allAgents: Array<Record<string, unknown>> = [];
      for (const prefix of prefixes) {
        const stages = reviewers.map((r) => `${prefix}${r.name}${suffix}`);
        const agents = stages.map((name, i) => ({ kind: "agent", name, status: "completed", threadId: `th-${prefix}${i}`, result: { ok: true } }));
        allStages.push(...stages); allAgents.push(...agents);
        const ok = read([load, snap, ...agents], stages);
        assert.equal(ok.ok, true, `${decision}${suffix} ${prefix}`);
        if (ok.ok) {
          assert.deepEqual(ok.threads.map((t) => t.instanceId), ["i1", "i2"]);
          assert.deepEqual(ok.journal.steps[1].result, snap.result);
        }
        const bads: Array<[Array<Record<string, unknown>>, string[]]> = [
          [[snap, ...agents], stages], [[load, load, snap, ...agents], stages],
          [[{ ...load, environmentId: "foreign" }, snap, ...agents], stages],
          [[load, { ...snap, environmentId: "foreign" }, ...agents], stages],
          [[load, { ...snap, kind: "agent" }, ...agents], stages],
          [[load, snap, agents[0], { ...agents[1], threadId: agents[0].threadId }], stages],
          [[load, snap, agents[0], agents[0], agents[1]], stages],
          [[load, snap, agents[0], { ...agents[1], environmentId: "foreign" }], stages],
          [[load, snap, ...agents], stages.slice(0, 1)],
          [[load, snap, agents[0], { ...agents[1], name: `${prefix}other${suffix}` }], [stages[0], `${prefix}other${suffix}`]],
          [[load, snap, agents[0], { ...agents[1], name: `${prefix}${reviewers[1].name}${badAlt}` }], [stages[0], `${prefix}${reviewers[1].name}${badAlt}`]],
          [[load, snap, agents[0], { ...agents[1], name: `${stages[1]}-f9` }], [stages[0], `${stages[1]}-f9`]],
        ];
        for (const [bs, w] of bads) assert.equal(read(bs, w).ok, false, `${decision}${suffix} ${prefix}`);
      }
      assert.equal(read([load, snap, ...allAgents], allStages).ok, true, `combined ${decision}${suffix}`);
    }
  }
  assert.equal(planReviewReads(null, run.runId, ["plan-check-one-r1"]).ok, false);
  assert.equal(read([load], ["plan-check-one-r1"], "other-wf").ok, false);
  assert.equal(read([load], ["plan-check-one-r1"], run.runId, { ...run, workflow: "decision" }).ok, false);
}

testGrantTermsAndCreation();
testRevocationsHoldsAndSelection();
testStructuralAndMotivatingCases();
testKernelZeroWaiverAndWeakens();
testStandingReviewsAndSnapshot();
testIndependentRetries();
testHostedCiAndYaml();
testRefusalContextAndQuestionFormatting();
testPlanReviewReads();
console.log("test_standing_pure: all checks passed");
