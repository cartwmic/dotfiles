import { spawnSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { appendFileSync, existsSync, mkdirSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

/** The system interpreter by absolute path, as browse-only does: a bare `python3` is looked up on PATH. */
export const PYTHON = "/usr/bin/python3";
/** The deployed seat folder: the seat guard, its policy (seats.json) and the Pi mapper sit here. */
export const SEATS_DIR = join(homedir(), ".local/share/agent-harness/seats");
export const GUARD_SCRIPT = join(SEATS_DIR, "seat_guard.py");
/**
 * This extension as deployed. A managed seat launch names it with `--extension <this path>`. Pi fails startup when an explicit
 * extension path is missing, so the seat launch cannot run without this guard. Pi also loads the same file from the extensions
 * folder; it merges the two by path, so the extension loads once.
 */
export const GUARD_EXTENSION = join(homedir(), ".pi/agent/extensions/seat-guard/index.ts");
/** A managed seat launch names its seat as `--name seat:<seat>`. Any other name is not a seat. */
export const SEAT_PREFIX = "seat:";

/** What a tool call is judged by: whether the session is managed, the process argv (for `--name`) and the env (checked, never a role source). */
export type Launch = { managed: boolean; argv: readonly string[]; env: NodeJS.ProcessEnv };
export type Call = Launch & { toolName: string };

/**
 * The `--name` values on the command line, read the way Pi reads them: `--name` or `-n` takes the next token as its value, even
 * when it starts with "-". A value that starts with "-", or no value at all, is an empty name. `--name=x` is not a name for Pi,
 * so it is not a name here either.
 */
export function roleArgs(argv: readonly string[]): string[] {
	const names: string[] = [];
	for (let i = 0; i < argv.length; i++) {
		if (argv[i] !== "--name" && argv[i] !== "-n") continue;
		const value = argv[i + 1];
		i++;
		names.push(value !== undefined && !value.startsWith("-") ? value : "");
	}
	return names;
}

/** The paths on `--extension` or `-e`, read the way Pi reads them: the next token is the path, even when it starts with "-". */
export function extensionArgs(argv: readonly string[]): string[] {
	const paths: string[] = [];
	for (let i = 0; i < argv.length; i++) {
		if (argv[i] !== "--extension" && argv[i] !== "-e") continue;
		paths.push(argv[i + 1] ?? "");
		i++;
	}
	return paths;
}

/**
 * Whether the session is managed: it names a seat (`--name seat:<seat>`), or it carries the explicit path of this guard. The second
 * case catches a seat launch whose name went missing or was swallowed: it stays managed, and its role is then refused. A plain Pi
 * session with an ordinary name carries neither, so it stays plain. Failing closed: any sign of a seat launch makes it managed.
 */
export function isManaged(argv: readonly string[]): boolean {
	return roleArgs(argv).some((name) => name.startsWith(SEAT_PREFIX)) || extensionArgs(argv).some((path) => resolve(path) === GUARD_EXTENSION);
}

/**
 * The seat a managed session runs as, from `--name seat:<seat>` only. A missing name, a name without the seat prefix, or an empty
 * seat is refused even when COORDINATOR_SEAT is set, so an inherited variable never supplies a role. Two different seats conflict.
 * A COORDINATOR_SEAT that differs from the name conflicts too.
 */
export function roleOf(launch: Launch): { seat: string } | { refuse: string; rule: string } {
	const names = roleArgs(launch.argv);
	const seats = names.map((name) => (name.startsWith(SEAT_PREFIX) ? name.slice(SEAT_PREFIX.length) : ""));
	if (seats.length === 0 || seats.includes("")) {
		return { refuse: `missing role: a managed session names its seat with --name ${SEAT_PREFIX}<seat>`, rule: "missing_role" };
	}
	const distinct = [...new Set(seats)];
	if (distinct.length > 1) {
		return { refuse: `conflicting roles: --name given ${distinct.join(" and ")}`, rule: "conflicting_roles" };
	}
	const seat = distinct[0];
	const inherited = launch.env.COORDINATOR_SEAT ?? "";
	if (inherited !== "" && inherited !== seat) {
		return { refuse: `conflicting roles: --name ${seat}, COORDINATOR_SEAT ${inherited}`, rule: "conflicting_roles" };
	}
	return { seat };
}

export type GuardRun = (args: string[], env: NodeJS.ProcessEnv, input: string) => { status: number | null; stderr: string; error?: Error };

const defaultRun: GuardRun = (args, env, input) => {
	const run = spawnSync(PYTHON, args, { input, encoding: "utf8", env, timeout: 20_000 });
	return { status: run.status, stderr: run.stderr ?? "", error: run.error };
};

export type Options = { script?: string; run?: GuardRun; env?: NodeJS.ProcessEnv; logPath?: string };

export function defaultLogPath(env: NodeJS.ProcessEnv): string {
	return env.SEAT_GUARD_LOG || join(env.XDG_STATE_HOME || join(homedir(), ".local", "state"), "agent-harness", "seat-guard.jsonl");
}

/** One line for a refusal this extension makes itself, in the seat guard's log shape. Tool input is never written. Best effort. */
export function logRefusal(logPath: string, record: { seat: string; tool: string; rule: string; reason: string; startedAt: number }): void {
	try {
		mkdirSync(dirname(logPath), { recursive: true });
		const line = {
			id: randomUUID(),
			ts: new Date().toISOString(),
			kind: "tool",
			seat: record.seat,
			harness: "pi",
			tool: record.tool,
			mapped: null, // this line is written before the guard runs, so the Pi mapper has not named the tool
			class: null,
			outcome: "deny",
			rule: record.rule,
			reason: record.reason.slice(0, 512),
			policy_sha: null,
			duration_ms: Date.now() - record.startedAt,
			wall_ms: null,
		};
		appendFileSync(logPath, `${JSON.stringify(line)}\n`, { mode: 0o600 });
	} catch {
		// a log that cannot be written never changes the refusal
	}
}

/**
 * The reason to block a Pi tool call, or undefined to let it run. A plain session returns at once and spawns nothing.
 * A managed session is refused before any effect when its role is missing or conflicting, when its guard or policy is missing,
 * or when the guard does not answer with a clean allow or deny.
 */
export function refusalFor(call: Call, options: Options = {}): string | undefined {
	if (!call.managed) return undefined;
	const env = options.env ?? call.env;
	const logPath = options.logPath ?? defaultLogPath(env);
	const script = options.script ?? GUARD_SCRIPT;
	const startedAt = Date.now();
	const refuse = (seat: string, rule: string, reason: string): string => {
		logRefusal(logPath, { seat, tool: call.toolName, rule, reason, startedAt });
		return reason;
	};

	const role = roleOf(call);
	if ("refuse" in role) return refuse("", role.rule, role.refuse);
	const seat = role.seat;

	if (!existsSync(script) || !existsSync(join(dirname(script), "seats.json")) || !existsSync(PYTHON)) {
		return refuse(seat, "missing_control", `missing control: the seat guard, its policy or ${PYTHON} is not in place`);
	}

	// The guard runs unchanged, with the role from --name as COORDINATOR_SEAT (replacing any inherited value). It is sent the raw
	// Pi tool name; the Pi mapper names it. The guard never screens tool input, so none is sent.
	const args = ["-I", "-X", `pycache_prefix=${join(homedir(), ".cache/agent-harness/pycache")}`, script, "--harness", "pi", "--seat", seat];
	const result = (options.run ?? defaultRun)(args, { ...env, COORDINATOR_SEAT: seat }, JSON.stringify({ tool_name: call.toolName }));

	if (result.error || result.status === null) {
		return refuse(seat, "guard_failed", `guard_failed: the seat guard did not answer (${result.error?.name ?? "no exit code"})`);
	}
	if (result.status === 0) return undefined;
	if (result.status === 2 && result.stderr.trim() !== "") return result.stderr.trim(); // the guard already logged this deny
	return refuse(seat, "guard_failed", `guard_failed: the seat guard exited ${result.status} with no reason`);
}

/**
 * The tool_call result for one call: a block with the reason, or undefined to let the call run. A fault while checking a managed
 * call blocks it (guard_failed) and is logged; a managed call never runs unchecked because this extension broke.
 */
export function handleToolCall(event: { toolName: string }, launch: Launch, options: Options = {}): { block: true; reason: string } | undefined {
	let reason: string | undefined;
	try {
		reason = refusalFor({ ...launch, toolName: event.toolName }, options);
	} catch (error) {
		const role = roleOf(launch);
		const seat = "seat" in role ? role.seat : "";
		reason = `guard_failed: the seat guard extension faulted (${(error as Error | undefined)?.name ?? "error"})`;
		logRefusal(options.logPath ?? defaultLogPath(options.env ?? launch.env), {
			seat,
			tool: event.toolName,
			rule: "guard_failed",
			reason,
			startedAt: Date.now(),
		});
	}
	return reason === undefined ? undefined : { block: true, reason };
}

/**
 * Guard every tool call. Managed is read from this process's argv (see isManaged). Only one handler is registered, and no flag:
 * the seat launch says what it is with its name and its explicit guard path. Limit: the role is supplied on the launch line and is
 * not authenticated per process.
 */
export default function (pi: ExtensionAPI) {
	pi.on("tool_call", (event) =>
		handleToolCall(event, {
			managed: isManaged(process.argv),
			argv: process.argv,
			env: process.env,
		}),
	);
}
