import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

/** Shared role-reminder script: reuses the exact reminder text Claude Code and Codex use. */
export const PYTHON = "/usr/bin/python3";
export const REMIND_TIMEOUT_MS = 15_000;
export const CUSTOM_TYPE = "role-reminder";

export function defaultScript(): string {
	return join(homedir(), ".local/share/agent-harness/hooks/caller_limits.py");
}

/** Run caller_limits.py --remind and return its trimmed reminder text, or "" on any error or empty answer. */
export function fetchReminder(script: string = defaultScript(), threadId: string = process.env.T3CODE_THREAD_ID ?? ""): string {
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

/**
 * After a Pi session is compacted, remind the agent of its role and files using caller_limits.py --remind.
 * Always calls sendMessage(..., { triggerTurn: false }). During manual /compact or auto-compact (not streaming),
 * Pi appends the hidden custom message to session history immediately; the context handler checks whether it is
 * already present in event.messages so it is never duplicated, while still injecting once if sendMessage was
 * deferred during a mid-run compaction.
 */
export default function (pi: ExtensionAPI): void {
	let pending: string | undefined;

	const clear = () => {
		pending = undefined;
	};

	pi.on("session_start", clear);
	pi.on("session_shutdown", clear);

	pi.on("session_compact", () => {
		const threadId = process.env.T3CODE_THREAD_ID ?? "";
		if (!threadId) return;
		const text = fetchReminder(defaultScript(), threadId).trim();
		if (!text) return;
		pending = text;
		try {
			pi.sendMessage({ customType: CUSTOM_TYPE, content: text, display: false }, { triggerTurn: false });
		} catch {
			// context handler still delivers pending if sendMessage could not persist it
		}
	});

	pi.on("context", (event) => {
		if (!pending) return;
		const text = pending;
		pending = undefined;
		const already = event.messages.some(
			(m: any) => m && m.role === "custom" && m.customType === CUSTOM_TYPE && m.content === text,
		);
		if (already) return;
		return {
			messages: [
				...event.messages,
				{ role: "custom" as const, customType: CUSTOM_TYPE, content: text, display: false, timestamp: Date.now() },
			],
		};
	});
}
