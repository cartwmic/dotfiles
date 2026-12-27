import { spawn } from "node:child_process";
import { appendFileSync, mkdirSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { AUTO_COMPACT_WILL_RESUME_EVENT } from "../auto-compact/events.ts";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

/** Runs a command with `input` on stdin and gives its exit status and stderr; never rejects (a spawn error or a timeout is a null status). */
export type Run = (command: string, args: readonly string[], input: string, env: NodeJS.ProcessEnv, timeoutMs: number) => Promise<{ status: number | null; stderr: string }>;

export const run: Run = (command, args, input, env, timeoutMs) =>
	new Promise((resolve) => {
		let stderr = "";
		let settled = false;
		const done = (status: number | null): void => {
			if (settled) return;
			settled = true;
			clearTimeout(timer);
			resolve({ status, stderr });
		};
		const child = spawn(command, [...args], { env, stdio: ["pipe", "ignore", "pipe"] });
		const timer = setTimeout(() => {
			child.kill("SIGKILL");
			done(null);
		}, timeoutMs);
		child.stderr.setEncoding("utf8");
		child.stderr.on("data", (chunk: string) => {
			stderr += chunk;
		});
		child.stdin.on("error", () => {});
		child.stdin.end(input);
		child.on("error", () => done(null));
		child.on("close", (code) => done(code));
	});

/** `agent-check stop` ends by its own 20 s wall-clock deadline (key lookup and retries included, agent_check CONTRACT.md); 25 s adds a 5 s margin. */
const STOP_TIMEOUT_MS = 25_000;

/** What `agent-check stop` came to: the reply may stand, it was refused (the text to send back), or the check could not run (why). */
export type StopResult = { kind: "pass" } | { kind: "refused"; message: string } | { kind: "failed"; reason: string };

/** The text of the last assistant message of an `agent_end` event (its text parts, joined), or "" when there is none. */
export function lastAssistantText(messages: unknown): string {
	if (!Array.isArray(messages)) return "";
	for (let i = messages.length - 1; i >= 0; i--) {
		const m = messages[i] as { role?: unknown; content?: unknown } | undefined;
		if (m?.role !== "assistant") continue;
		if (typeof m.content === "string") return m.content;
		if (!Array.isArray(m.content)) return "";
		return (m.content as { type?: unknown; text?: unknown }[])
			.filter((part) => part?.type === "text" && typeof part.text === "string")
			.map((part) => part.text as string)
			.join("\n");
	}
	return "";
}

/** The stop reason of the last assistant message of an `agent_end` event. Only a clean end ("stop") is checked: an abort or an error is not a reply to review. */
export function lastStopReason(messages: unknown): string | undefined {
	if (!Array.isArray(messages)) return undefined;
	for (let i = messages.length - 1; i >= 0; i--) {
		const m = messages[i] as { role?: unknown; stopReason?: unknown } | undefined;
		if (m?.role === "assistant") return typeof m.stopReason === "string" ? m.stopReason : undefined;
	}
	return undefined;
}

/** The binary: AGENT_CHECK_BIN when set (tests use it), else the personal install. */
export function agentCheckBin(env: NodeJS.ProcessEnv): string {
	return env.AGENT_CHECK_BIN || join(homedir(), ".local", "bin", "agent-check");
}

type CompletedTool = { name: string; input: unknown; output?: string; startedAt?: string };

/**
 * Hands the reply to `agent-check stop` the way Claude Code's Stop hook does: one JSON object on stdin (`last_assistant_message`, `session_id`, `completed_tools` and
 * `stop_hook_active`). The CLI owns everything else: the rules, the modes and the kill switch (`agent-check mode all off` makes it exit 0 at once), the refuse-once memory,
 * its own log and its fail-open. Exit 0 lets the reply stand, exit 2 refuses it (the reason is on stderr), and anything else, or no answer, is a check that could not run.
 */
export async function checkStop(options: { completedTools?: CompletedTool[]; env: NodeJS.ProcessEnv; text: string; sessionId: string | undefined; continued: boolean; run?: Run }): Promise<StopResult> {
	const input = JSON.stringify({
		hook_event_name: "Stop",
		session_id: options.sessionId ?? "",
		last_assistant_message: options.text,
		stop_hook_active: options.continued,
		completed_tools: options.completedTools,
	});
	const env = { ...options.env, AGENT_CHECK_HARNESS: "pi" };
	let done: { status: number | null; stderr: string };
	try {
		done = await (options.run ?? run)(agentCheckBin(env), ["stop"], input, env, STOP_TIMEOUT_MS);
	} catch (err) {
		return { kind: "failed", reason: String((err as Error)?.message ?? err).slice(0, 200) };
	}
	if (done.status === 0) return { kind: "pass" };
	if (done.status === null) return { kind: "failed", reason: "agent-check did not start or timed out" };
	const message = done.stderr.trim();
	if (done.status === 2 && message) return { kind: "refused", message };
	return { kind: "failed", reason: `agent-check exited ${done.status}${message ? `: ${message.slice(0, 200)}` : ""}` };
}

/** One line in <state>/agent-ops/agent-check-adapter.jsonl: an end that stood because the check could not run, or a second refusal this extension did not send. Best effort. */
export function logLine(env: NodeJS.ProcessEnv, session: string | undefined, cause: "check-failed" | "after-refusal", reason: string, startedAt: number): void {
	try {
		const state = env.AGENT_OPS_STATE_DIR || join(env.XDG_STATE_HOME || join(homedir(), ".local", "state"), "agent-ops");
		const file = join(state, "agent-check-adapter.jsonl");
		mkdirSync(dirname(file), { recursive: true });
		const line = { ts: new Date().toISOString(), adapter: "pi-extension", session: session ?? null, outcome: "allowed", cause, reason, duration_ms: Date.now() - startedAt };
		appendFileSync(file, `${JSON.stringify(line)}\n`);
	} catch {
		// nothing to do: the end stands either way
	}
}

interface Ctx {
	hasUI?: boolean;
	sessionManager?: { getSessionId?: () => string };
	ui?: { notify?: (message: string, level?: "info" | "warning" | "error") => void };
}

export function register(pi: Pick<ExtensionAPI, "on" | "sendUserMessage" | "events">, deps: { env: NodeJS.ProcessEnv; run?: Run }): void {
	let completed: CompletedTool[] = [];
	let startedAt = new Date().toISOString();
	pi.on("tool_result", (event) => {
		if (event.isError !== false) return;
		const { toolName: name, input } = event;
		if (name === "write" || name === "edit") completed.push({ name, input });
		if (name === "bash" || name.endsWith("__workitem") || name.endsWith("__t3_thread_launch")) {
			const output = event.content.filter(c => c.type === "text").map(c => c.text).join("\n");
			completed.push(name === "bash" ? { name, input: {}, output, startedAt } : { name, input, output });
		}
	});
	let refusedText: string | undefined;
	let sentDodge = false;
	let asking = false;
	let resuming = false;
	let interrupted = false;
	pi.events.on(AUTO_COMPACT_WILL_RESUME_EVENT, () => { resuming = true; });
	pi.on("agent_start", () => { resuming = false; });
	pi.on("input", async (event) => {
		if (event.streamingBehavior) return { action: "continue" as const };
		if (!resuming && event.text !== refusedText) {
			completed = [];
			startedAt = new Date().toISOString();
		}
		if (event.source !== "extension") interrupted = resuming;
		if (!interrupted && event.source !== "extension" && event.text !== refusedText) {
			refusedText = undefined;
			sentDodge = false;
		}
		return { action: "continue" as const };
	});
	pi.on("agent_end", async (event: { messages?: unknown }, ctx: Ctx) => {
		const reason = lastStopReason(event.messages);
		if (reason === "aborted" && !resuming) completed = [];
		if (reason !== "stop" || asking) return;
		resuming = false;
		const env = interrupted ? { ...deps.env, AGENT_CHECK_PI_INTERRUPTED: "1" } : deps.env;
		interrupted = false;
		const completedTools = completed;
		completed = [];
		const text = lastAssistantText(event.messages);
		if (!text.trim()) return;
		asking = true;
		try {
			const startedAt = Date.now();
			const session = ctx?.sessionManager?.getSessionId?.();
			const result = await checkStop({ completedTools, env, text, sessionId: session, continued: refusedText !== undefined, run: deps.run });
			if (result.kind === "pass") return;
			if (result.kind === "failed") {
				logLine(deps.env, session, "check-failed", result.reason, startedAt);
				if (ctx?.hasUI) ctx.ui?.notify?.(`agent-check could not run (${result.reason}); the reply stands.`, "warning");
				return;
			}
			const retry = refusedText !== undefined;
			if (retry && (sentDodge || !result.message.startsWith("agent-check [empty-promise /"))) {
				logLine(deps.env, session, "after-refusal", "agent-check refused an end that already followed a refusal", startedAt);
				return;
			}
			completed = completedTools;
			sentDodge = retry;
			refusedText = result.message;
			pi.sendUserMessage(result.message, { deliverAs: "followUp" });
		} finally {
			asking = false;
		}
	});
}

/**
 * Runs the personal System One checks (`agent-check stop`) when a turn ends, as Claude Code's Stop hook does. When a check refuses the reply, the refusal goes back to the
 * agent as a follow-up message and the next turn starts; only a dodged promise can trigger one more follow-up. A check that cannot run never stops the session: the end stands, one line says why,
 * and a warning shows when there is a UI. Personal profile only (.chezmoiignore keeps it off the work machine and Termux).
 */
export default function (pi: ExtensionAPI) {
	register(pi, { env: process.env });
}
