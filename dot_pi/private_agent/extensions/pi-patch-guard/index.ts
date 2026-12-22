/**
 * pi-patch-guard — pi extension: warn when a chezmoi-managed pi runtime patch
 * has been silently wiped by a pi self-update / `npm i -g` reinstall.
 *
 * Background: runtime patches (e.g. anthropic-idle-watchdog) edit files
 * *inside* the installed `@earendil-works/pi-coding-agent` package. Any reinstall
 * of that package rewrites `dist/` and erases the edit. Pi's own update command
 * runs our update_pi.sh, which moves Pi only to a version that has every patch
 * (off switch: piPatchedUpdate in .chezmoidata.toml). An update that does not
 * come through it (the switch is off, `npm i -g`, another updater) leaves an
 * unpatched Pi until the next `chezmoi apply`: the behavior silently reverts,
 * and fresh `pi` processes (subagents) read the unpatched file.
 *
 * This guard does NOT heal anything. It is a tripwire: at session start and
 * after each agent response it checks whether a patch that the state file says
 * *should* be applied is still present on disk. If not, it emits a UI warning
 * so you know to re-run the patch (`chezmoi apply` or the patch.mjs directly)
 * and reload.
 *
 * It also warns when the Pi this session runs in is not in the record of patched
 * versions, `~/.local/state/pi-patches/patched-versions`, which
 * apply_pi_patches.sh writes once every patch verified (one line per version:
 * the version, then its patches). The receipts below cannot show that: they
 * name the release that was patched last, not the one this session runs in. A
 * session still on the previous release stays quiet, because that release is in
 * the record too. No record yet, or a release that is gone from disk: quiet.
 *
 * Scope decisions (intentional, keep it minimal):
 *   - Warn only: it changes no patch, spawns no `node` and gives subagents no protection. The one thing it
 *     writes is a line in ~/.local/state/agent-ops/pi-patch-guard.jsonl the first time a session finds itself
 *     on an unpatched Pi: the running and the installed version, nothing of the conversation.
 *   - Interactive only (`ctx.hasUI`) — headless/subagent runs stay silent.
 *   - Fires on `session_start` (before you type) and `agent_end` (after the
 *     agent responds), and re-checks disk every time — so the reminder
 *     persists on every turn until the marker reappears.
 *   - Never throws into a turn: every path is wrapped.
 *
 * Source of truth: each patch's own state file under
 *   ~/.local/state/chezmoi-pi-patches/<patch>.json
 * which records `status` ("patched"/"already-patched" ⇒ intended-on) and the
 * resolved `target` file. We assert the target still contains the patch marker.
 *
 * Patches are auto-discovered by enumerating that state dir (no hardcoded list)
 * and deriving the marker from the convention `chezmoi-pi-patch:<name>`. This is
 * profile-aware for free: a patch gated off for the active chezmoi profile
 * writes `status:"unpatched"`, which is not intended-on ⇒ no drift.
 *
 * SECOND JOB — source assumptions (sentinels). Extensions may depend on
 * *unpatched* pi internals whose behavior is load-bearing but undocumented.
 * Those are not patches — nothing is edited — but they silently rot on a pi
 * upgrade. `assumptions.json` beside this module declares each one as a regex
 * over a file in the installed pi `dist/`; a non-match warns at session start.
 * Checked only on `session_start` (full-file reads are too costly per turn).
 */
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

/** Patches this guard watches. Marker is the literal string the patch injects. */
interface WatchedPatch {
	name: string;
	marker: string;
}

const STATE_DIR = path.join(os.homedir(), ".local", "state", "chezmoi-pi-patches");
const STATE_HOME = process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local", "state");
/** Not in STATE_DIR: every *.json there is read as a patch. */
const PATCHED_VERSIONS = path.join(STATE_HOME, "pi-patches", "patched-versions");
const LOG = path.join(STATE_HOME, "agent-ops", "pi-patch-guard.jsonl");

/**
 * Auto-discover every chezmoi-pi-patch from its state file, instead of a
 * hardcoded list. Each patch writes `<stateDir>/<name>.json` on apply; the
 * marker it injects is the universal convention `chezmoi-pi-patch:<name>`
 * (overridable by a `marker` field in the state file). Discovery is
 * profile-aware for free: `checkPatchDrift` treats any non-intended-on `status`
 * (e.g. `unpatched` for a profile-gated patch that's off on this profile) as
 * no-drift, so patches inactive for the active profile self-exclude.
 *
 * Returns [] on any error (missing dir, unreadable) so the guard stays quiet.
 */
export function discoverWatchedPatches(
	deps: {
		readDir?: (p: string) => string[];
		readFile?: (p: string) => string;
		stateDir?: string;
	} = {},
): WatchedPatch[] {
	const readDir = deps.readDir ?? ((p) => fs.readdirSync(p));
	const readFile = deps.readFile ?? ((p) => fs.readFileSync(p, "utf-8"));
	const stateDir = deps.stateDir ?? STATE_DIR;
	try {
		return readDir(stateDir)
			.filter((f) => f.endsWith(".json"))
			.map((f) => {
				const fallbackName = f.slice(0, -".json".length);
				let name = fallbackName;
				let marker: string | undefined;
				try {
					const state = JSON.parse(readFile(path.join(stateDir, f))) as {
						patchName?: string;
						marker?: string;
					};
					if (state.patchName) name = state.patchName;
					if (state.marker) marker = state.marker;
				} catch {
					// Malformed json: keep filename-derived name; checkPatchDrift will
					// re-read and bail to no-drift anyway.
				}
				return { name, marker: marker ?? `chezmoi-pi-patch:${name}` };
			});
	} catch {
		return [];
	}
}

interface GuardConfig {
	enabled: boolean;
}

function extensionDir(): string {
	return path.dirname(fileURLToPath(import.meta.url));
}

/** Read config.json beside this module. Missing/unreadable ⇒ enabled. */
export function loadConfig(dir: string): GuardConfig {
	try {
		const raw = fs.readFileSync(path.join(dir, "config.json"), "utf-8");
		const parsed = JSON.parse(raw) as Partial<GuardConfig>;
		return { enabled: parsed.enabled !== false };
	} catch {
		return { enabled: true };
	}
}

export interface DriftResult {
	/** true ⇒ patch is intended-on but its marker is absent from the target. */
	drift: boolean;
	/**
	 * true ⇒ intended-on, marker gone, but `catalogStopgap.id` is already in
	 * the unpatched target. Upstream caught up; this is not a wipe.
	 */
	upstream: boolean;
	/** Human-readable patch name (for the warning). */
	name: string;
	chezmoiSource?: string;
	catalogId?: string;
}

/**
 * Pure drift check for one patch. Returns drift=false on any ambiguity
 * (no state file, status not intended-on, target unresolved/unreadable) so the
 * guard never false-alarms.
 */
export function checkPatchDrift(
	patch: WatchedPatch,
	deps: {
		readFile?: (p: string) => string;
		exists?: (p: string) => boolean;
		stateDir?: string;
	} = {},
): DriftResult {
	const readFile = deps.readFile ?? ((p) => fs.readFileSync(p, "utf-8"));
	const exists = deps.exists ?? fs.existsSync;
	const stateDir = deps.stateDir ?? STATE_DIR;

	try {
		const quiet = { drift: false, upstream: false, name: patch.name };
		const stateFile = path.join(stateDir, `${patch.name}.json`);
		if (!exists(stateFile)) return quiet;
		const state = JSON.parse(readFile(stateFile)) as {
			status?: string;
			target?: string;
			catalogStopgap?: { provider?: string; id?: string };
			chezmoiSource?: string;
		};
		const intendedOn = state.status === "patched" || state.status === "already-patched";
		if (!intendedOn) return quiet;
		const target = state.target;
		if (!target || !exists(target)) return quiet;
		const content = readFile(target);
		if (content.includes(patch.marker)) return quiet;
		const catalogId = state.catalogStopgap?.id;
		if (typeof catalogId === "string" && catalogId.length > 0 && content.includes(catalogId)) {
			return {
				drift: false,
				upstream: true,
				name: patch.name,
				chezmoiSource: typeof state.chezmoiSource === "string" ? state.chezmoiSource : undefined,
				catalogId,
			};
		}
		return { drift: true, upstream: false, name: patch.name };
	} catch {
		return { drift: false, upstream: false, name: patch.name };
	}
}

/** One declared assumption about installed pi source. */
export interface SourceAssumption {
	name: string;
	/** Path relative to the pi package's `dist/` dir. */
	file: string;
	/** Regex source; must match the file for the assumption to hold. */
	pattern: string;
	flags?: string;
	message: string;
	/** pi version the pattern was last verified against (documentation only). */
	verifiedVersion?: string;
}

/** Read assumptions.json beside this module. Missing/malformed ⇒ [] (quiet). */
export function loadAssumptions(
	dir: string,
	deps: { readFile?: (p: string) => string } = {},
): SourceAssumption[] {
	const readFile = deps.readFile ?? ((p) => fs.readFileSync(p, "utf-8"));
	try {
		const parsed = JSON.parse(readFile(path.join(dir, "assumptions.json"))) as {
			assumptions?: SourceAssumption[];
		};
		return (parsed.assumptions ?? []).filter(
			(a) => typeof a?.name === "string" && typeof a?.file === "string" && typeof a?.pattern === "string",
		);
	} catch {
		return [];
	}
}

/**
 * Locate the installed pi package's `dist/` dir without importing it.
 * 1. any argv entry inside a `pi-coding-agent` package (the running cli.js), with
 *    links followed: a managed Pi is started as `node_modules/.bin/pi`;
 * 2. `<node>/../../lib/node_modules/@earendil-works/pi-coding-agent/dist`.
 * Returns undefined if neither resolves ⇒ assumption checks are skipped.
 */
export function resolvePiDistDir(
	deps: { argv?: string[]; execPath?: string; exists?: (p: string) => boolean; realPath?: (p: string) => string } = {},
): string | undefined {
	const argv = deps.argv ?? process.argv;
	const execPath = deps.execPath ?? process.execPath;
	const exists = deps.exists ?? fs.existsSync;
	const realPath = deps.realPath ?? fs.realpathSync;
	try {
		for (const given of argv) {
			if (typeof given !== "string") continue;
			let arg = given;
			try {
				arg = realPath(given);
			} catch {
				// Not a file: judge the text as it is.
			}
			const idx = arg.indexOf(`${path.sep}dist${path.sep}`);
			if (idx === -1 || !arg.includes("pi-coding-agent")) continue;
			const dist = arg.slice(0, idx + `${path.sep}dist`.length);
			if (exists(dist)) return dist;
		}
		const guess = path.join(
			path.dirname(path.dirname(execPath)),
			"lib",
			"node_modules",
			"@earendil-works",
			"pi-coding-agent",
			"dist",
		);
		return exists(guess) ? guess : undefined;
	} catch {
		return undefined;
	}
}

export interface AssumptionResult {
	name: string;
	/** true ⇒ the pattern no longer matches installed pi source. */
	broken: boolean;
}

/**
 * Pure assumption check. Returns broken=false on any ambiguity (no dist dir,
 * missing/unreadable file, bad regex) so the guard never false-alarms.
 */
export function checkAssumption(
	a: SourceAssumption,
	deps: { distDir?: string; readFile?: (p: string) => string; exists?: (p: string) => boolean } = {},
): AssumptionResult {
	const readFile = deps.readFile ?? ((p) => fs.readFileSync(p, "utf-8"));
	const exists = deps.exists ?? fs.existsSync;
	try {
		const distDir = deps.distDir ?? resolvePiDistDir();
		if (!distDir) return { name: a.name, broken: false };
		const target = path.join(distDir, a.file);
		if (!exists(target)) return { name: a.name, broken: false };
		const re = new RegExp(a.pattern, a.flags ?? "");
		return { name: a.name, broken: !re.test(readFile(target)) };
	} catch {
		return { name: a.name, broken: false };
	}
}

/** The version in the package.json beside `distDir`, when there is a record of patched versions and it does not name that version. */
export function unpatchedVersion(distDir: string | undefined, record: string = PATCHED_VERSIONS): string | undefined {
	try {
		if (!distDir) return undefined;
		const { version } = JSON.parse(fs.readFileSync(path.join(distDir, "..", "package.json"), "utf-8")) as { version?: string };
		const patched = fs.readFileSync(record, "utf-8").split("\n").map((line) => line.split(" ")[0]);
		return version && !patched.includes(version) ? version : undefined;
	} catch {
		return undefined;
	}
}

/** The version Pi's managed install starts now, or "" when there is none to read. A session keeps the one it started on. */
function installedVersion(): string {
	try {
		const agentDir = process.env.PI_CODING_AGENT_DIR || path.join(os.homedir(), ".pi", "agent");
		return fs.readFileSync(path.join(agentDir, "install", "current-version"), "utf-8").trim();
	} catch {
		return "";
	}
}

/** One line for "this session runs unpatched". Returns what to add to the warning when it cannot be written. */
function logUnpatched(running: string): string {
	try {
		fs.mkdirSync(path.dirname(LOG), { recursive: true });
		const line = { time: new Date().toISOString(), action: "unpatched-pi-warning", running, installed: installedVersion() };
		fs.appendFileSync(LOG, `${JSON.stringify(line)}\n`);
		return "";
	} catch {
		return ` (This could not be logged in ${LOG}.)`;
	}
}

export default function (pi: ExtensionAPI): void {
	const cfg = loadConfig(extensionDir());
	/** Found once, at the start: this session keeps running this release after Pi moves on. */
	const distDir = resolvePiDistDir();

	/** Set once this session's first warning is logged, so that one session is one line. */
	let unlogged: string | undefined;

	/** Warn when this session's Pi is not one that every patch was verified on. */
	const warnOnUnpatchedPi = (ctx: any): void => {
		try {
			if (!cfg.enabled || !ctx?.hasUI) return;
			const version = unpatchedVersion(distDir);
			if (!version) return;
			unlogged ??= logUnpatched(version);
			ctx.ui.notify(
				`⚠ This session runs on Pi ${version} without our patches (some or all are missing). Run: mise run apply-pi-patches, then restart pi.${unlogged}`,
				"warning",
			);
		} catch {
			// Never let the guard break a turn.
		}
	};

	/** Check every watched patch and warn (once per invocation) for any that drifted. */
	const warnOnDrift = (ctx: any, opts: { includeUpstream?: boolean } = {}): void => {
		try {
			if (!cfg.enabled || !ctx?.hasUI) return;
			for (const patch of discoverWatchedPatches()) {
				const r = checkPatchDrift(patch);
				if (r.upstream && opts.includeUpstream) {
					const where = r.chezmoiSource ?? `dot_local/share/pi-patches/${r.name}`;
					const id = r.catalogId ? ` (${r.catalogId})` : "";
					ctx.ui.notify(
						`⚠ pi patch "${r.name}" is obsolete${id} — the unpatched catalog already ships this id. ` +
							`Delete ${where} (and its hash-include) so official metadata applies.`,
						"warning",
					);
					continue;
				}
				if (!r.drift) continue;
				ctx.ui.notify(
					`⚠ pi patch "${r.name}" is missing on disk — likely wiped by a pi update. ` +
						`Re-run it (chezmoi apply or the patch.mjs) and reload pi; fresh subagents read the unpatched file until then.`,
					"warning",
				);
			}
		} catch {
			// Never let the guard break a turn.
		}
	};

	/** Check declared source assumptions against installed pi dist; warn on breaks. */
	const warnOnBrokenAssumptions = (ctx: any): void => {
		try {
			if (!cfg.enabled || !ctx?.hasUI) return;
			for (const a of loadAssumptions(extensionDir())) {
				if (!checkAssumption(a).broken) continue;
				ctx.ui.notify(
					`⚠ pi source assumption "${a.name}" no longer holds in ${a.file}` +
						(a.verifiedVersion ? ` (last verified on pi ${a.verifiedVersion})` : "") +
						`. ${a.message}`,
					"warning",
				);
			}
		} catch {
			// Never let the guard break a turn.
		}
	};

	// Session open/reload/resume — surface drift before the user types.
	pi.on("session_start", async (_event: unknown, ctx: any) => {
		warnOnUnpatchedPi(ctx);
		warnOnDrift(ctx, { includeUpstream: true });
		warnOnBrokenAssumptions(ctx);
	});
	// After the agent finishes responding — re-check disk so the reminder persists each turn.
	pi.on("agent_end", async (_event: unknown, ctx: any) => {
		warnOnUnpatchedPi(ctx);
		warnOnDrift(ctx);
	});
}
