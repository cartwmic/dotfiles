import { answered, requireText } from "./intent.ts";
import type { Card } from "./intent.ts";

export function overrideTarget(card: Card & { answeredAt?: string }, id: string) {
  const match = /^land-override:([\w-]+\/[\w.-]+)#([1-9]\d*)@([0-9a-f]{40})$/.exec(card.key);
  if (!match) throw Error("Expected land-override:OWNER/REPO#N@HEAD card");
  const [, repo, pr, head] = match;
  answered(card, id, card.key, "override");
  const plain = "Override review for " + repo + "#" + pr + "?";
  const legacy = "Override review for " + repo + "#" + pr + "@" + head + "?";
  if (card.decision !== plain && card.decision !== legacy) {
    throw Error("Owner must approve this exact PR head");
  }
  requireText(card.reason, "owner override reason");
  return { repo, pr: Number(pr), head, reason: card.reason, card: id, answeredAt: card.answeredAt };
}

export function receipt(merge_sha: string, override?: ReturnType<typeof overrideTarget>) {
  if (!/^[a-f0-9]{40}$/.test(merge_sha)) throw Error("Missing full merge SHA");
  return override
    ? { action: "owner-override", outcome: "approved", merge_sha, reason: override.reason, card: override.card }
    : { action: "land", outcome: "merged", merge_sha };
}
