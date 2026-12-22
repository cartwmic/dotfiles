import { appendFileSync, mkdirSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";

/**
 * A check still running when this extension's own limit ran out: one line in the guard log, and the refusal text to block the call with. The words and the line are the
 * ones of guard_deadline.py (agent-harness hooks); a test compares them. A write that fails is ignored: the call is refused either way.
 */
export function timedOut(check: string, limitMs: number, env: NodeJS.ProcessEnv = process.env): string {
	const seconds = limitMs / 1000;
	const log = env.AGENT_HARNESS_GUARD_LOG || join(env.XDG_STATE_HOME || join(homedir(), ".local/state"), "agent-harness/guard.jsonl");
	try {
		mkdirSync(dirname(log), { recursive: true });
		appendFileSync(log, `${JSON.stringify({ ts: new Date().toISOString(), action: "refuse", rule: "timed-out", check, limit: "pi", timed_out_s: seconds })}\n`);
	} catch {}
	return `refused in agent sessions: the ${check} did not finish in ${seconds} seconds, so this call was not checked and did not run. Run it once more. If it is refused again, stop and tell your lead: the check is hanging on this computer.`;
}

/** Whether a finished `spawnSync` ended because its `timeout` ran out. */
export const ranOut = (run: { error?: Error }): boolean => (run.error as NodeJS.ErrnoException | undefined)?.code === "ETIMEDOUT";
