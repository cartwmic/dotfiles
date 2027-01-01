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

async function pinOverride(approval: ReturnType<typeof overrideTarget>, base: string, head: string,
                           git: (...args: string[]) => Promise<string>) {
  if (head === approval.approvedHead) return approval;
  const approved = approval.approvedHead;
  if (await git("merge-base", "--all", base, head) !== base) {
    throw Error("Override requires current main. Update the branch and retry with the original card.");
  }
  await git("cat-file", "-e", approved + "^{commit}").catch(async () => {
    await git("fetch", "--no-tags", "origin", approved).catch(() => {
      throw Error("Cannot retrieve the approved commit. Restore it before comparing the change.");
    });
  });
  const fork = await git("merge-base", "--all", base, approved);
  if (!/^[a-f0-9]{40}$/.test(fork)) throw Error("Cannot identify a unique base for the approved change.");
  const entries = (from: string, to: string) => git("diff", "--raw", "-z", "--no-abbrev", "--no-renames",
    "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "--no-relative", from, to, "--");
  const original = await entries(fork, approved);
  const updated = await entries(base, head);
  if (!original || !updated) throw Error("Cannot transfer an override for an empty change.");
  if (original !== updated) return null;
  if (fork === base) throw Error("Only an unchanged update onto newer main can reuse an override.");
  return { ...approval, head, fork, base };
}
export { pinOverride };

export function receipt(merge_sha: string, override?: ReturnType<typeof overrideTarget>) {
  if (!/^[a-f0-9]{40}$/.test(merge_sha)) throw Error("Missing full merge SHA");
  return override
    ? { action: "owner-override", outcome: "approved", merge_sha, reason: override.reason, card: override.card }
    : { action: "land", outcome: "merged", merge_sha };
}
