import type { Reviewer } from "../seats/load-seat-models.ts";
import { harnessOfInstance } from "../seats/load-seat-models.ts";

export const COUNCIL_COMPANIES = ["claude", "codex", "gemini"] as const;
export type CouncilCompany = (typeof COUNCIL_COMPANIES)[number];
export type CouncilSeat = Reviewer & { company: CouncilCompany };

export interface CouncilSelectionInput {
  only?: string[];
  quote?: string;
  messageId?: string;
}

export type CouncilSelection =
  | { ok: true; seats: CouncilSeat[]; waiver?: { quote: string; messageId: string } }
  | { ok: false; reason: string };

export interface UsageLimitsSnapshot {
  accounts?: Array<{
    driver?: string;
    error?: string;
    limits?: { windows?: Array<{ kind?: string; usedPercent?: number }> };
  }>;
}

export interface PaceListSnapshot {
  off?: boolean;
  paces?: Array<{ plan?: string; over_pace?: boolean; left_pct?: number }>;
}

export function companyOfSeat(seat: Reviewer): CouncilCompany | null {
  const harness = harnessOfInstance(seat.instanceId);
  if (harness === "claude") return "claude";
  if (harness === "codex") return "codex";
  if (harness === "antigravity") return "gemini";
  return null;
}

export function selectCouncilSeats(reviewers: Reviewer[], input: CouncilSelectionInput = {}): CouncilSelection {
  let required: CouncilCompany[] = [...COUNCIL_COMPANIES];
  let waiver: { quote: string; messageId: string } | undefined;

  if (input.only && input.only.length > 0) {
    const normalized: CouncilCompany[] = [];
    for (const raw of input.only) {
      const c = raw.trim().toLowerCase();
      if (!COUNCIL_COMPANIES.includes(c as CouncilCompany)) {
        return { ok: false, reason: `Refused: unknown company "${raw}". Expected claude, codex, or gemini.` };
      }
      if (!normalized.includes(c as CouncilCompany)) normalized.push(c as CouncilCompany);
    }
    if (normalized.length < COUNCIL_COMPANIES.length) {
      const quote = (input.quote ?? "").trim();
      const messageId = (input.messageId ?? "").trim();
      if (!quote || !messageId) {
        return {
          ok: false,
          reason: "Refused: starting a council with fewer than all three companies (Claude, Codex, Gemini) requires Michael's exact words (--quote) and their message id (--message-id).",
        };
      }
      waiver = { quote, messageId };
    }
    required = normalized;
  }

  const byCompany = new Map<CouncilCompany, CouncilSeat>();
  for (const r of reviewers) {
    const company = companyOfSeat(r);
    if (company && !byCompany.has(company)) byCompany.set(company, { ...r, company });
  }

  const missing = required.filter((c) => !byCompany.has(c));
  if (missing.length > 0) {
    return {
      ok: false,
      reason: `Refused: missing configured seat in seat-models for ${missing.join(", ")}. Tell the Coordinator instead of starting without all required companies.`,
    };
  }

  return { ok: true, seats: required.map((c) => byCompany.get(c)!), ...(waiver ? { waiver } : {}) };
}

export function checkCouncilReadiness(
  seats: CouncilSeat[],
  usage: UsageLimitsSnapshot | null,
  pace: PaceListSnapshot | null,
): { ok: true } | { ok: false; blockers: string[] } {
  const blockers: string[] = [];
  for (const seat of seats) {
    if (usage) {
      const matching = (usage.accounts ?? []).filter((a) => a.driver === seat.instanceId);
      if (matching.length === 0) {
        blockers.push(`${seat.company} (${seat.name}): no signed-in ${seat.instanceId} account found`);
      } else {
        const hasHealthy = matching.some((a) => {
          if (a.error) return false;
          const weekly = (a.limits?.windows ?? []).find((w) => w.kind === "weekly");
          return weekly === undefined || (typeof weekly.usedPercent === "number" && weekly.usedPercent < 100);
        });
        if (!hasHealthy) {
          blockers.push(`${seat.company} (${seat.name}): allowance exhausted or account error`);
        }
      }
    }
    if (pace && !pace.off) {
      const row = (pace.paces ?? []).find((p) => p.plan === seat.instanceId);
      if (row?.over_pace) {
        blockers.push(`${seat.company} (${seat.name}): plan ${seat.instanceId} is over pace (held)`);
      }
    }
  }
  return blockers.length === 0 ? { ok: true } : { ok: false, blockers };
}
