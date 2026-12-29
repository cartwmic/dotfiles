import type { Reviewer } from "../seats/load-seat-models.ts";
import { harnessOfInstance } from "../seats/load-seat-models.ts";
import { fromT3 } from "../../steward-checks/allowances.ts";

const COUNCIL_COMPANIES = ["claude", "codex", "gemini"] as const;
export { COUNCIL_COMPANIES };
export type CouncilCompany = (typeof COUNCIL_COMPANIES)[number];
export type CouncilSeat = Reviewer & { company: CouncilCompany };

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
    const omitted = COUNCIL_COMPANIES.filter((c) => !normalized.includes(c));
    if (omitted.length) {
      const quote = (input.quote ?? "").trim(), messageId = (input.messageId ?? "").trim();
      if (!quote || !messageId) {
        return { ok: false, reason: `Refused: missing ${omitted.join(", ")} — fewer than all three companies requires --quote and --message-id.` };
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
  usageText: string | null,
  pace: PaceSnap | null,
  stoppedPlans: string[] = [],
): { ok: boolean; blockers: string[]; overPace: string[] } {
  const blockers: string[] = [];
  const overPace: string[] = [];
  const stopped = new Set<string>([
    ...stoppedPlans,
    ...(pace?.stopped_plans ?? []).map((s) => (typeof s === "string" ? s : s.plan ?? "")).filter(Boolean),
  ]);

  const parsed = usageText ? fromT3(usageText) : undefined;
  if (!parsed) {
    return { ok: false, blockers: ["cannot read t3 usage limits"], overPace };
  }

  for (const seat of seats) {
    if (stopped.has(seat.instanceId)) {
      blockers.push(`${seat.company} (${seat.name}): plan ${seat.instanceId} is stopped`);
    }
    const matching = parsed.allowances.filter((a) => {
      if (a.driver !== seat.instanceId) return false;
      if (a.scope === "Fable") return false;
      if (seat.instanceId === "antigravity" && a.scope === "Claude and GPT") return false;
      return true;
    });
    if (!matching.length) {
      blockers.push(`${seat.company} (${seat.name}): not signed in or limits unreadable`);
    } else {
      const hasRoom = matching.some((a) => a.usedPercent < 100 && (a.sessionLeft === null || a.sessionLeft === undefined || a.sessionLeft > 0));
      if (!hasRoom) blockers.push(`${seat.company} (${seat.name}): allowance at zero`);
    }
    if (pace && !pace.off && (pace.paces ?? []).some((p) => p.plan === seat.instanceId && p.over_pace)) {
      overPace.push(seat.instanceId);
    }
  }
  return { ok: blockers.length === 0, blockers, overPace };
}
