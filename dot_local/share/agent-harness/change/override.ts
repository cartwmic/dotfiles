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
  return { repo, pr: Number(pr), head, approvedHead: head, reason: card.reason, card: id, answeredAt: card.answeredAt };
}

// Compare tree entries, not patches. This includes both blob IDs, both modes
// and the complete path even for binary files, renames and submodules.
const pinOverride = async (approval: ReturnType<typeof overrideTarget>, base: string, head: string,
                                  git: (...args: string[]) => Promise<string>) => {
  if (head === approval.approvedHead) return approval;
  const fork = await git("merge-base", "--all", base, approval.approvedHead);
  const entries = (from: string, to: string) => git("diff", "--raw", "-z", "--no-abbrev", "--no-renames",
    "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "--no-relative", from, to, "--");
  if (/^[a-f0-9]{40}$/.test(fork) && fork !== base && await git("merge-base", "--all", base, head) === base) {
    const original = await entries(fork, approval.approvedHead);
    if (original && original === await entries(base, head)) return { ...approval, head, fork, base };
  }
  throw Error("Cannot verify an unchanged update to current main. Obtain a new decision for changed content.");
};
export { pinOverride };

export function receipt(merge_sha: string, override?: ReturnType<typeof overrideTarget>) {
  if (!/^[a-f0-9]{40}$/.test(merge_sha)) throw Error("Missing full merge SHA");
  return override
    ? { action: "owner-override", outcome: "approved", merge_sha, reason: override.reason, card: override.card }
    : { action: "land", outcome: "merged", merge_sha };
}
