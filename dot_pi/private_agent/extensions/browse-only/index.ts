import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { ranOut, timedOut } from "../refuse-pattern-kill/timed-out.ts";

/** The shared browse-only hook (one guard, four harness adapters); Claude, Cursor and Codex run the same script. */
/** The system interpreter by absolute path: a bare `python3` is looked up on PATH, and an agent can write to folders that come first. */
export const PYTHON = "/usr/bin/python3";
export const HOOK_SCRIPT = join(homedir(), ".local/share/agent-harness/hooks/browse_only_hook.py");
/** Longer than the hook's own 15 s, for one that is slow to start. */
export const GUARD_LIMIT_MS = 25_000;

/**
 * The PreToolUse payload the hook expects, built from a Pi tool_call event, or undefined when this
 * tool is not covered by the guard. Pi names its tools lowercase and paths `path`; the core's rule
 * table speaks Claude names and `file_path`. MCP tools keep their `mcp__server__tool` name so the
 * core can decide them by name. Pi's own browser tools are handed over as `mcp__pi-browser__<tool>`. Pi's web_search/web_fetch
 * (the web-search extension) are not a browser and are deliberately not covered.
 */
export function payload(toolName: string, input: unknown): { tool_name: string; tool_input: Record<string, unknown> } | undefined {
	const input_ = (input ?? {}) as Record<string, unknown>;
	if (toolName === "bash" || toolName === "powershell") {
		if (typeof input_.command !== "string") return undefined;
		return { tool_name: "Bash", tool_input: { command: input_.command } };
	}
	if (toolName === "write" || toolName === "edit" || toolName === "read") {
		if (typeof input_.path !== "string") return undefined;
		return { tool_name: toolName[0].toUpperCase() + toolName.slice(1), tool_input: { file_path: input_.path } };
	}
	if (toolName.startsWith("mcp__")) return { tool_name: toolName, tool_input: input_ };
	// Pi's own browser tools (launch_browser, navigate_browser, evaluate_browser) are not MCP tools. Hand them to the
	// core under a server name that holds "browser", which its MCP rule refuses; Browse itself arrives as mcp__browse__*.
	if (/browser/i.test(toolName)) return { tool_name: `mcp__pi-browser__${toolName}`, tool_input: input_ };
	return undefined;
}

/**
 * The hook's refusal reason for a mapped payload, or the time-out's when the hook does not answer in `limitMs`, else undefined.
 * Otherwise it fails open: a missing script, a missing python3 or any other exit code allows the call (the hook itself exits 0 on an
 * internal error and logs it; python3 exits 2 on a missing file, so the script's existence is
 * checked first and the stderr text must be non-empty).
 */
export function refuse(mapped: { tool_name: string; tool_input: Record<string, unknown> }, script: string = HOOK_SCRIPT, limitMs: number = GUARD_LIMIT_MS): string | undefined {
	if (!existsSync(script) || !existsSync(PYTHON)) return undefined;
	const run = spawnSync(PYTHON, ["-I", "-X", "pycache_prefix=/var/empty", script, "--harness", "pi"], { input: JSON.stringify(mapped), encoding: "utf8", timeout: limitMs });
	if (ranOut(run)) return timedOut("browse-only check", limitMs);
	return run.status === 2 && run.stderr.trim() ? run.stderr.trim() : undefined;
}

/** The tool_call handler: a covered call the hook refuses is blocked with the hook's reason. Others pass through. */
export const guard =
	(script: string = HOOK_SCRIPT) =>
	(event: { toolName: string; input: unknown }) => {
		const mapped = payload(event.toolName, event.input);
		if (!mapped) return;
		const reason = refuse(mapped, script);
		if (reason) return { block: true as const, reason };
	};

/**
 * A Pi tool call that would open or act on a web page outside Browse is blocked with a reason that
 * names Browse and the recovery steps. The user's own `!` bash in Pi is a different event
 * (user_bash) and is not touched.
 */
export default function (pi: ExtensionAPI) {
	pi.on("tool_call", guard());
}
