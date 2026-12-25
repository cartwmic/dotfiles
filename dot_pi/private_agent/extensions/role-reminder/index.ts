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
 * After a Pi session is compacted (/compact or auto-compact; Pi's built-in mid-run compaction is off in settings),
 * append one hidden custom message with caller_limits.py --remind without starting a turn.
 */
export default function (pi: ExtensionAPI): void {
	pi.on("session_compact", () => {
		const threadId = process.env.T3CODE_THREAD_ID ?? "";
		if (!threadId) return;
		const text = fetchReminder(defaultScript(), threadId).trim();
		if (!text) return;
		try {
			pi.sendMessage({ customType: CUSTOM_TYPE, content: text, display: false }, { triggerTurn: false });
		} catch {
			// stale runtime after session teardown
		}
	});
}
