import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

/** Shared role-reminder script: reuses the exact reminder text Claude Code and Codex use. */
export const PYTHON = "/usr/bin/python3";
export const REMIND_SCRIPT = join(homedir(), ".local/share/agent-harness/hooks/caller_limits.py");
export const REMIND_TIMEOUT_MS = 15_000;
export const CUSTOM_TYPE = "role-reminder";

export type FetchReminder = (script: string, threadId: string) => string;

/** Run caller_limits.py --remind and return its trimmed reminder text, or "" on any error or empty answer. */
export function fetchReminder(script: string = REMIND_SCRIPT, threadId: string = process.env.T3CODE_THREAD_ID ?? ""): string {
	if (!threadId || !existsSync(script) || !existsSync(PYTHON)) return "";
	const run = spawnSync(PYTHON, ["-I", script, "--remind"], {
		encoding: "utf8",
		timeout: REMIND_TIMEOUT_MS,
		env: { ...process.env, T3CODE_THREAD_ID: threadId },
		stdio: ["ignore", "pipe", "pipe"],
	});
	if (run.error || run.status !== 0) return "";
	return (run.stdout ?? "").trim();
}

export interface RoleReminderOptions {
	script?: string;
	fetch?: FetchReminder;
	threadId?: () => string;
}

/**
 * After a Pi session is compacted, remind the agent of its role and files using caller_limits.py --remind.
 * When idle (manual /compact or auto-compact's ctx.compact()), append a hidden custom message immediately so it is
 * persisted right after the compaction summary. When compaction runs during an active run (Pi's built-in threshold
 * or overflow compaction), inject it on the next `context` event and also persist it via sendMessage without
 * triggering a spurious turn.
 */
export function registerRoleReminder(pi: ExtensionAPI, options: RoleReminderOptions = {}): void {
	const script = options.script ?? REMIND_SCRIPT;
	const load = options.fetch ?? fetchReminder;
	const getThreadId = options.threadId ?? (() => process.env.T3CODE_THREAD_ID ?? "");
	let pending: string | undefined;

	const clear = () => {
		pending = undefined;
	};

	pi.on("session_start", clear);
	pi.on("session_shutdown", clear);

	pi.on("session_compact", (_event, ctx: Partial<ExtensionContext> = {}) => {
		const threadId = getThreadId();
		if (!threadId) return;
		const text = load(script, threadId).trim();
		if (!text) return;
		const message = { customType: CUSTOM_TYPE, content: text, display: false };
		const idle = typeof ctx.isIdle === "function" ? ctx.isIdle() : true;
		if (idle) {
			pending = undefined;
			try {
				pi.sendMessage(message, { triggerTurn: false });
			} catch {
				// stale runtime after session teardown
			}
			return;
		}
		pending = text;
		try {
			pi.sendMessage(message, { triggerTurn: false });
		} catch {
			// context handler still delivers pending on the immediate turn
		}
	});

	pi.on("context", (event) => {
		if (!pending) return;
		const text = pending;
		pending = undefined;
		return {
			messages: [
				...event.messages,
				{ role: "custom" as const, customType: CUSTOM_TYPE, content: text, display: false, timestamp: Date.now() },
			],
		};
	});
}

export default function (pi: ExtensionAPI): void {
	registerRoleReminder(pi);
}
