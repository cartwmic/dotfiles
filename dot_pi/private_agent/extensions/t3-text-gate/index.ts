import { appendFileSync, mkdirSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { run, type Run } from "../shartifact-vouch/index.ts";

/** The check of public text in T3's own pull request and issue tools, shared by every harness. */
export const GATE = join(homedir(), ".local/share/agent-harness/hooks/t3_text_gate.py");
/** The time the other harnesses give the hook. */
export const TIMEOUT_MS = 60_000;
/** The gate's "may go" and "refused" exit codes. Any other end means it did not run. */
const PASS = 10;
const REFUSED = 2;
/** The T3 tools that carry public text. tests/t3-text-gate checks this list against the gate's own. */
export const TOOLS = /^mcp__t3[-_]code__(pull_request_create|pull_request_update|pull_request_respond|pull_request_review|create_issue|comment_on_issue|t3_thread_launch|create_threads|delegate_task|t3_thread_send)$/;
const NOT_RUN =
	"t3-text-gate: the call was not sent, because the check of its public text did not run. Restore ~/.local/share/agent-harness/hooks/t3_text_gate.py from dotfiles, or post with pr-open or issue-open.";

/** Whether the call holds any field text can be in. The gate decides what counts; this is only for when it did not run. */
const carriesText = (input: Record<string, unknown>): boolean => ["title", "body", "comments"].some((field) => (Array.isArray(input[field]) ? input[field].length > 0 : Boolean(input[field])));

/** One row in the guard log for a refusal of our own, as vouch_adapter.log_row writes it. A log that cannot be written never changes the answer. */
const logNotRun = (tool: string, cwd: string): void => {
	const path = process.env.AGENT_HARNESS_GUARD_LOG || join(homedir(), ".local/state/agent-harness/guard.jsonl");
	const ts = new Date().toISOString().replace(/\.\d+Z$/, "Z");
	try {
		mkdirSync(dirname(path), { recursive: true });
		appendFileSync(path, `${JSON.stringify({ ts, action: "error", rule: "t3-text-gate", tool, harness: "pi", cwd, reason: "did not run" })}\n`);
	} catch {}
};

/** The tool_call handler: refuses a call the gate refuses, and a call that carries text when the gate did not run. */
export const guard =
	(options: { script?: string; timeoutMs?: number; run?: Run } = {}) =>
	async (event: { toolName: string; input: unknown }, ctx: { cwd: string }) => {
		const tool = TOOLS.exec(event.toolName)?.[1];
		if (!tool) return;
		const input = (event.input ?? {}) as Record<string, unknown>;
		const call = JSON.stringify({ tool_name: event.toolName, tool_input: input, cwd: ctx.cwd });
		const result = await (options.run ?? run)([], call, options.script ?? GATE, options.timeoutMs ?? TIMEOUT_MS);
		if (result.status === PASS) {
			if (result.stdout.trim()) Object.assign(input, JSON.parse(result.stdout).input);
			return;
		}
		const reason = result.stderr.trim();
		if (result.status === REFUSED && reason) return { block: true as const, reason };
		if (["t3_thread_launch", "create_threads", "delegate_task"].includes(tool) || !carriesText(input)) return;
		logNotRun(tool, ctx.cwd);
		return { block: true as const, reason: NOT_RUN };
	};

export default function (pi: ExtensionAPI): void {
	pi.on("tool_call", guard());
}
