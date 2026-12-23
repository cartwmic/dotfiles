// What a merged repair says of the fault it repairs, in one `Caused by:` line of its PR body. Pure. It refuses nothing: CONTRACT.md, "The fault a repair names".
export type Caused = {
  outcome: "fault" | "not-recent" | "missing";
  // The change that brought the fault in, as OWNER/REPO#N, and the rest of the line as written.
  cause?: string; text?: string;
  // Whether a reviewer had named it. Left out when the line does not say.
  named?: boolean;
};

// A merge is a repair when its PR body has the line, or when its title or its branch starts with the word fix, repair or revert.
const REPAIR = /^(?:fix|repair|revert)(?![a-z])/i;

export function causedBy({ title, branch, body }: { title: string; branch: string; body: string }, repo: string): Caused | null {
  const line = /^Caused by:(.*)$/im.exec(body)?.[1].trim();
  if (line === undefined) return REPAIR.test(title) || REPAIR.test(branch) ? { outcome: "missing" } : null;
  if (/^not a recent change\.?$/i.test(line)) return { outcome: "not-recent" };
  const said = /^([\w-]+\/[\w.-]+)?#([1-9]\d*),? +(.+)$/.exec(line);
  if (!said) return { outcome: "missing" };
  const [, other = repo, number, text] = said;
  const named = /A reviewer had named it: *(yes|no)\.?$/i.exec(text)?.[1].toLowerCase();
  return { outcome: "fault", cause: other + "#" + number, text, ...(named && { named: named === "yes" }) };
}
