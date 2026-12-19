// Scope comes from a previously *completed* review, never from a branch name.
// An older writer without a binding simply gets the ordinary whole review.
import * as fs from "node:fs";
import * as path from "node:path";
import * as os from "node:os";
import { createHash } from "node:crypto";
import { reviewRadius } from "./review-radius.ts";

type Route = { mode: "full" | "scoped" | "reuse"; reason: string };
type Prior = { head: string; baseSha?: string; tree?: string; binding?: string };

export function evidenceBinding(inputs: {
  head: string; base: string; tree: string; intent: string; command: string; reviewers: unknown;
  bar: string; branch: string; item: string; liveRequirements: string[];
}) {
  return createHash("sha256").update(JSON.stringify(["review-v1", inputs])).digest("hex");
}

// Caller has verified the prior vote origins, status, pins and intent. Require
// independent evidence from the same journal read, not the editable record.
export function resumeReview(cwd: string, base: string, head: string, prior: Prior | null, bind: (head: string, base: string, tree: string) => string): Promise<Route> {
  if (process.env.CHANGE_FORCE_FULL_REVIEW === "1") return Promise.resolve({ mode: "full", reason: "forced" });
  if (!prior?.binding || !prior.tree || !prior.baseSha || prior.binding !== bind(prior.head, prior.baseSha, prior.tree))
    return Promise.resolve({ mode: "full", reason: "no matching prior evidence" });
  return reviewRadius({ cwd, base, head, priorHead: prior.head, priorBase: prior.baseSha, priorTree: prior.tree, force: false })
    .then(({ mode, reason }) => ({ mode, reason }));
}

export function reviewScope(route: Route, prior: string, head: string, base: string) {
  if (route.mode === "full") return "";
  const task = route.mode === "reuse"
    ? "Both trees match. Reconcile the previous clean review with the current pins and verification."
    : "Independently inspect every changed hunk since that review, its dependencies and callers.";
  return `Prior approved review: ${prior}. Current range: ${base}..${head}. ${route.reason}. ${task} Check the whole branch if uncertain. A new independent verdict is required.\n`;
}

export function logReview(head: string, base: string, prior: string, route: Route, native: boolean | undefined) {
  const state = process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state");
  const file = process.env.REVIEW_RECONCILE_LOG || path.join(state, "agent-ops", "review-reconcile.jsonl");
  const row = { utc: new Date().toISOString(), head, base, prior, mode: route.mode, reason: route.reason,
    checkinReused: route.mode === "reuse", proof: native === undefined ? "shell" : native ? "native-hit" : "native-run" };
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.appendFileSync(file, JSON.stringify(row) + "\n", { mode: 0o600 });
  } catch {
    console.error("review-reconcile: telemetry unavailable");
  }
}
