import { spawnSync } from "node:child_process";
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

/** The shared classifier (agent-harness README, "Pattern-kill guard"): asked as "pi" it answers with the command to run instead when this one holds a big test run. */
export const GUARD_SCRIPT = join(homedir(), ".local/share/agent-harness/hooks/refuse_pattern_kill.py");

/** The tool_call handler: puts `kgate -- ` in front of a big test run, so it runs on the cluster. Any fault leaves the command as typed. Refusals are the refuse-pattern-kill extension's. */
export const move =
	(script: string = GUARD_SCRIPT) =>
	(event: { toolName: string; input: unknown }): void => {
		const input = event.input as { command?: unknown };
		if (event.toolName !== "bash" || typeof input.command !== "string") return;
		const run = spawnSync("python3", [script], { input: JSON.stringify({ tool_name: "pi", cwd: process.cwd(), tool_input: { command: input.command } }), encoding: "utf8", timeout: 25_000 });
		if (run.status !== 0 || !run.stdout) return;
		try {
			const { updatedInput, additionalContext } = JSON.parse(run.stdout).hookSpecificOutput;
			input.command = `printf '%s\\n' '${additionalContext.replaceAll("'", `'\\''`)}' >&2\n${updatedInput.command}`;
		} catch {}
	};

export default function (pi: ExtensionAPI) {
	pi.on("tool_call", move());
}
