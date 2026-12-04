import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

/**
 * Pi's side of the shared comment-sync adapter (personal profile only; docs/gate-coverage.md). The adapter runs the Claude-shaped comment-sync gate and the
 * shartifacts vouch gate; for Pi it answers a refusal with exit 2 and the reason on stderr, and with `--event inject` it prints the Claude-shaped
 * `hookSpecificOutput.additionalContext` for the unread owner comments. This file only maps Pi's tool call to the Claude shape and runs the adapter.
 */
/** The system interpreter by absolute path: a bare `python3` is looked up on PATH, and an agent can write to folders that come first. */
export const PYTHON = "/usr/bin/python3";
export const ADAPTER = join(homedir(), ".local/share/agent-harness/hooks/comment_sync_adapter.py");
/** The adapter bounds each gate script at 40 s; 45 s adds a margin. */
export const TIMEOUT_MS = 45_000;
export const CUSTOM_TYPE = "comment_sync";

/** Where the adapter is, with a test/ops override (`PI_COMMENT_SYNC_ADAPTER`). */
export const adapterPath = (env: NodeJS.ProcessEnv = process.env): string => env.PI_COMMENT_SYNC_ADAPTER || ADAPTER;

export type Mapped = { tool_name: string; tool_input: Record<string, unknown> };

/**
 * The Claude-shaped payload for a Pi tool_call (cwd is added by the caller), or undefined when this tool is not one the gates look at.
 * Pi names tools lowercase and a file `path`; the gates speak Claude names and `file_path`. MCP tools keep their `mcp__server__tool` name.
 */
export function payload(toolName: string, input: unknown): Mapped | undefined {
	const input_ = (input ?? {}) as Record<string, unknown>;
	if (toolName === "bash" || toolName === "powershell") {
		if (typeof input_.command !== "string") return undefined;
		return { tool_name: "Bash", tool_input: { command: input_.command } };
	}
	if (toolName === "write" || toolName === "edit") {
		if (typeof input_.path !== "string") return undefined;
		return { tool_name: toolName[0].toUpperCase() + toolName.slice(1), tool_input: { file_path: input_.path } };
	}
	if (toolName === "mcp__shartifacts__create_artifact" || toolName === "mcp__shartifacts__update_artifact" || toolName === "mcp__plane__page") return { tool_name: toolName, tool_input: input_ };
	return undefined;
}

export type Run = (args: readonly string[], input: string, script: string, timeoutMs: number) => Promise<{ status: number | null; stdout: string; stderr: string }>;

/** Runs the adapter with `input` on stdin; never rejects (a spawn error, a missing script or interpreter, or a timeout is a null status). */
export const run: Run = (args, input, script, timeoutMs) =>
	new Promise((resolve) => {
		if (!existsSync(script) || !existsSync(PYTHON)) return resolve({ status: null, stdout: "", stderr: "" });
		let stdout = "";
		let stderr = "";
		let settled = false;
		const done = (status: number | null): void => {
			if (settled) return;
			settled = true;
			clearTimeout(timer);
			resolve({ status, stdout, stderr });
		};
		let timer: ReturnType<typeof setTimeout> | undefined;
		try {
			const child = spawn(PYTHON, ["-I", "-X", "pycache_prefix=/var/empty", script, "--harness", "pi", ...args], { stdio: ["pipe", "pipe", "pipe"] });
			timer = setTimeout(() => {
				child.kill("SIGKILL");
				done(null);
			}, timeoutMs);
			child.stdout.setEncoding("utf8");
			child.stderr.setEncoding("utf8");
			child.stdout.on("data", (chunk: string) => {
				stdout += chunk;
			});
			child.stderr.on("data", (chunk: string) => {
				stderr += chunk;
			});
			child.stdin.on("error", () => {});
			child.stdin.end(input);
			child.on("error", () => done(null));
			child.on("close", (code) => done(code));
		} catch {
			done(null);
		}
	});

export interface Options {
	script?: string;
	timeoutMs?: number;
	env?: NodeJS.ProcessEnv;
	run?: Run;
}

/**
 * The tool_call handler: a covered call the adapter refuses (exit 2, reason on stderr) is blocked with that reason. Anything else, including a failure to run
 * the adapter, passes: the adapter itself refuses a shartifacts publish it cannot check. Uses the `ctx` of this call only.
 */
export const guard =
	(options: Options = {}) =>
	async (event: { toolName: string; input: unknown }, ctx: { cwd: string }) => {
		const mapped = payload(event.toolName, event.input);
		if (!mapped) return;
		try {
			const result = await (options.run ?? run)([], JSON.stringify({ ...mapped, cwd: ctx.cwd }), options.script ?? adapterPath(options.env), options.timeoutMs ?? TIMEOUT_MS);
			const reason = result.stderr.trim();
			if (result.status === 2 && reason) return { block: true as const, reason };
		} catch {
			return;
		}
	};

/**
 * The before_agent_start handler: the unread owner comments the adapter prints become a hidden message for this prompt. Nothing is injected when the
 * adapter prints nothing or anything that is not the expected JSON.
 */
export const inject =
	(options: Options = {}) =>
	async (_event: unknown, ctx: { cwd: string }) => {
		try {
			const result = await (options.run ?? run)(["--event", "inject"], JSON.stringify({ cwd: ctx.cwd }), options.script ?? adapterPath(options.env), options.timeoutMs ?? TIMEOUT_MS);
			if (result.status !== 0 || !result.stdout.trim()) return;
			const context = JSON.parse(result.stdout)?.hookSpecificOutput?.additionalContext;
			if (typeof context !== "string" || !context.trim()) return;
			return { message: { customType: CUSTOM_TYPE, content: context, display: false } };
		} catch {
			return;
		}
	};

export function create(options: Options = {}) {
	return function (pi: ExtensionAPI): void {
		// The owner's comments are injected into the top session only; a subagent child still runs the tool_call gates.
		pi.on("tool_call", guard(options));
		if ((options.env ?? process.env).PI_SUBAGENT_CHILD !== "1") pi.on("before_agent_start", inject(options));
	};
}

export default create();
