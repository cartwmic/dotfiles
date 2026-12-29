import type { Reviewer } from "../seats/load-seat-models.ts";
import { harnessOfInstance } from "../seats/load-seat-models.ts";

export const COUNCIL_COMPANIES = ["claude", "codex", "gemini"] as const;
export type CouncilCompany = (typeof COUNCIL_COMPANIES)[number];
export type CouncilSeat = Reviewer & { company: CouncilCompany };

export interface UsageSnap {
  accounts?: Array<{ driver?: string; error?: string; limits?: { windows?: Array<{ kind?: string; usedPercent?: number }> } }>;
}
export interface PaceSnap {
  off?: boolean;
  stopped_plans?: Array<string | { plan?: string }>;
  paces?: Array<{ plan?: string; over_pace?: boolean }>;
}

const HARNESS_TO_COMPANY: Record<string, CouncilCompany> = { claude: "claude", codex: "codex", antigravity: "gemini" };

export function selectCouncilSeats(
  reviewers: Reviewer[],
  input: { only?: string[]; quote?: string; messageId?: string } = {},
): { ok: true; seats: CouncilSeat[]; waiver?: { quote: string; messageId: string } } | { ok: false; reason: string } {
  let required: CouncilCompany[] = [...COUNCIL_COMPANIES];
  let waiver: { quote: string; messageId: string } | undefined;

  if (input.only?.length) {
    const normalized: CouncilCompany[] = [];
    for (const raw of input.only) {
      const c = raw.trim().toLowerCase() as CouncilCompany;
      if (!COUNCIL_COMPANIES.includes(c)) return { ok: false, reason: `Refused: unknown company "${raw}".` };
      if (!normalized.includes(c)) normalized.push(c);
    }
    if (normalized.length < COUNCIL_COMPANIES.length) {
      const quote = (input.quote ?? "").trim(), messageId = (input.messageId ?? "").trim();
      if (!quote || !messageId) {
        return { ok: false, reason: "Refused: fewer than all three companies requires --quote and --message-id." };
      }
      waiver = { quote, messageId };
    }
    required = normalized;
  }

  const byCompany = new Map<CouncilCompany, CouncilSeat>();
  for (const r of reviewers) {
    const c = HARNESS_TO_COMPANY[harnessOfInstance(r.instanceId) ?? ""];
    if (c && !byCompany.has(c)) byCompany.set(c, { ...r, company: c });
  }
  const missing = required.filter((c) => !byCompany.has(c));
  if (missing.length) {
    return { ok: false, reason: `Refused: missing seat in seat-models for ${missing.join(", ")}. Tell the Coordinator.` };
  }
  return { ok: true, seats: required.map((c) => byCompany.get(c)!), ...(waiver ? { waiver } : {}) };
}

export function checkCouncilReadiness(
  seats: CouncilSeat[],
  usage: UsageSnap | null,
  pace: PaceSnap | null,
  stoppedPlans: string[] = [],
): { ok: boolean; blockers: string[]; overPace: string[] } {
  const blockers: string[] = [];
  const overPace: string[] = [];
  const stopped = new Set<string>([
    ...stoppedPlans,
    ...(pace?.stopped_plans ?? []).map((s) => (typeof s === "string" ? s : s.plan ?? "")).filter(Boolean),
  ]);

  for (const seat of seats) {
    if (stopped.has(seat.instanceId)) {
      blockers.push(`${seat.company} (${seat.name}): plan ${seat.instanceId} is stopped`);
    }
    if (usage) {
      const accts = (usage.accounts ?? []).filter((a) => a.driver === seat.instanceId);
      if (!accts.length) blockers.push(`${seat.company} (${seat.name}): not signed in`);
      else if (!accts.some((a) => !a.error && !((a.limits?.windows ?? []).some((w) => w.kind === "weekly" && (w.usedPercent ?? 0) >= 100)))) {
        blockers.push(`${seat.company} (${seat.name}): allowance at zero or account error`);
      }
    }
    if (pace && !pace.off && (pace.paces ?? []).some((p) => p.plan === seat.instanceId && p.over_pace)) {
      overPace.push(seat.instanceId);
    }
  }
  return { ok: blockers.length === 0, blockers, overPace };
}
