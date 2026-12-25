/**
 * Real Pi DefaultResourceLoader runtime proof for the personal profile trim.
 *
 * Applies the personal profile into a throwaway HOME (seeded with pre-existing retired terminal extras
 * and locally customized config files), runs run_once_after_98_retire_personal_pi_extras.sh, then loads
 * the resulting ~/.pi/agent through @earendil-works/pi-coding-agent's real DefaultResourceLoader.
 *
 * Proves both promised outcomes without mocks of Pi's extension loader:
 *  1. None of the retired terminal extras (goal, inspect-prompt, passage-review, pi-sub, pi-token-usage,
 *     pi-auto-session-name, pi-stamp) load, even when locally edited config.json files remain on disk.
 *  2. All kept extensions (safety hooks, hindsight memory, auto-compact, web-search, claude-compat-guard,
 *     role-reminder) load with zero errors, and the loaded safety hooks and tools act on real events.
 */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const moduleRoots = [
	...(process.env.NODE_PATH ?? "").split(path.delimiter).filter(Boolean),
	path.resolve(path.dirname(process.execPath), "../lib/node_modules"),
];
const sdkPath = moduleRoots
	.map((root) => path.join(root, "@earendil-works/pi-coding-agent", "dist", "index.js"))
	.find((filename) => existsSync(filename));
if (!sdkPath) throw new Error("Set NODE_PATH to the node_modules directory containing @earendil-works/pi-coding-agent");
const { DefaultResourceLoader, SettingsManager } = await import(pathToFileURL(sdkPath).href);

const ROOT = fileURLToPath(new URL("../../", import.meta.url));
const SOURCE_TREE = path.join(ROOT, "tests/support/source_tree.py");
const RETIRE_SCRIPT = path.join(ROOT, "run_once_after_98_retire_personal_pi_extras.sh");

const RETIRED_NAMES = [
	"goal",
	"inspect-prompt",
	"passage-review",
	"pi-sub",
	"pi-token-usage",
	"pi-auto-session-name",
	"pi-stamp",
];

const KEPT_EXTENSIONS = [
	"agent-check",
	"auto-compact",
	"bash-default-timeout",
	"browse-only",
	"claude-compat-guard",
	"coordinator-helper-gate",
	"hindsight",
	"lead-turn-end",
	"refuse-pattern-kill",
	"role-reminder",
	"shartifact-vouch",
	"t3-text-gate",
	"web-search",
];

test("rendered personal Pi loads kept extensions with zero errors, excludes retired terminal extras, and kept hooks act", async () => {
	const tmp = mkdtempSync(path.join(tmpdir(), "pi-trim-runtime-"));
	const home = path.join(tmp, "home");
	const agentDir = path.join(home, ".pi/agent");
	const cfgFile = path.join(tmp, "chezmoi.json");
	const stateDir = path.join(home, ".local/state");
	mkdirSync(agentDir, { recursive: true });
	mkdirSync(path.join(home, ".local/share/agent-harness"), { recursive: true });
	writeFileSync(cfgFile, JSON.stringify({ data: { profile: "personal" } }));

	// Pre-seed retired extensions, locally customized configs, and retired settings.json packages
	// (simulating an existing personal machine before applying this change).
	for (const ext of ["goal", "inspect-prompt", "passage-review"]) {
		const dir = path.join(agentDir, "extensions", ext);
		mkdirSync(dir, { recursive: true });
		writeFileSync(path.join(dir, "index.ts"), `export default function () {}\n`);
	}
	writeFileSync(path.join(agentDir, "extensions/goal/config.json"), JSON.stringify({ judgeModel: "custom/judge", maxTurns: 9 }));
	writeFileSync(path.join(agentDir, "extensions/auto-session-name.json"), JSON.stringify({ model: "custom/model" }));
	writeFileSync(path.join(agentDir, "pi-sub-bar-settings.json"), JSON.stringify({ display: { barStyle: "custom" } }));
	writeFileSync(path.join(agentDir, "pi-stamp.json"), JSON.stringify({ toolStamps: false }));
	writeFileSync(
		path.join(agentDir, "settings.json"),
		JSON.stringify(
			{
				theme: "dark",
				packages: [
					"https://github.com/cartwmic/pi-sub",
					"https://github.com/cartwmic/pi-token-usage",
					"git:github.com/patlux/pi-auto-session-name@19a83557d77638a25b065755be6779eaad901101",
					"npm:@narumitw/pi-stamp",
					{
						source: "git:github.com/cartwmic/pi-claude-request-compat@9ecb03a8cafa77b555f08f7d640762adeb89d219",
						extensions: [],
					},
				],
			},
			null,
			2,
		) + "\n",
	);

	// Minimal upstream package stub so claude-compat-guard loads cleanly offline in CI.
	const compatStubDir = path.join(agentDir, "git/github.com/cartwmic/pi-claude-request-compat/src");
	mkdirSync(compatStubDir, { recursive: true });
	writeFileSync(path.join(compatStubDir, "extension.js"), 'export function compatMode() { return "direct"; }\nexport default function () {}\n');

	const env = {
		...process.env,
		HOME: home,
		XDG_CONFIG_HOME: path.join(tmp, "config"),
		XDG_CACHE_HOME: path.join(tmp, "cache"),
		XDG_STATE_HOME: stateDir,
		PI_CODING_AGENT_DIR: agentDir,
		PI_CLAUDE_COMPAT_MODE: "direct",
	};

	try {
		// Apply the real personal profile (files + hooks + Pi extensions) offline via source_tree.py.
		execFileSync(
			"python3",
			[
				SOURCE_TREE,
				"--source",
				"{source}",
				"--config",
				cfgFile,
				"--config-format",
				"json",
				"--destination",
				home,
				"apply",
				"--exclude=scripts,externals",
				path.join(home, ".pi"),
				path.join(home, ".local/share/agent-harness/hooks"),
			],
			{ env, encoding: "utf8", timeout: 120_000 },
		);

		// Run the one-time personal cleanup script against this HOME.
		execFileSync("sh", [RETIRE_SCRIPT], { env, encoding: "utf8", timeout: 30_000 });

		// Verify user-editable configs were preserved on disk even though the extensions are retired.
		assert.equal(JSON.parse(readFileSync(path.join(agentDir, "extensions/goal/config.json"), "utf8")).maxTurns, 9);
		assert.ok(existsSync(path.join(agentDir, "pi-sub-bar-settings.json")));
		assert.ok(existsSync(path.join(agentDir, "pi-stamp.json")));
		assert.ok(existsSync(path.join(agentDir, "extensions/auto-session-name.json")));

		// Load the rendered personal agent directory with Pi's real DefaultResourceLoader.
		const origHome = process.env.HOME;
		const origAgentDir = process.env.PI_CODING_AGENT_DIR;
		const origCompatMode = process.env.PI_CLAUDE_COMPAT_MODE;
		const origOffline = process.env.PI_OFFLINE;
		process.env.HOME = home;
		process.env.PI_CODING_AGENT_DIR = agentDir;
		process.env.PI_CLAUDE_COMPAT_MODE = "direct";
		process.env.PI_OFFLINE = "1";
		let exts;
		try {
			const sm = SettingsManager.create(home, agentDir);
			const loader = new DefaultResourceLoader({ cwd: home, agentDir, settingsManager: sm, offline: true });
			await loader.reload();
			exts = loader.getExtensions();
		} finally {
			if (origHome === undefined) delete process.env.HOME;
			else process.env.HOME = origHome;
			if (origAgentDir === undefined) delete process.env.PI_CODING_AGENT_DIR;
			else process.env.PI_CODING_AGENT_DIR = origAgentDir;
			if (origCompatMode === undefined) delete process.env.PI_CLAUDE_COMPAT_MODE;
			else process.env.PI_CLAUDE_COMPAT_MODE = origCompatMode;
			if (origOffline === undefined) delete process.env.PI_OFFLINE;
			else process.env.PI_OFFLINE = origOffline;
		}

		assert.deepEqual(exts.errors, [], `Unexpected extension load errors: ${JSON.stringify(exts.errors)}`);

		const loadedPaths = exts.extensions.map((e) => e.path);
		for (const retired of RETIRED_NAMES) {
			assert.ok(
				!loadedPaths.some((p) => p.includes(`/${retired}/`) || p.endsWith(`/${retired}`)),
				`Retired extension should not load: ${retired} (loaded: ${loadedPaths.join(", ")})`,
			);
		}
		for (const kept of KEPT_EXTENSIONS) {
			assert.ok(
				loadedPaths.some((p) => p.includes(`/extensions/${kept}/`)),
				`Expected kept extension to load: ${kept}`,
			);
		}

		// Exercise real loaded extension handlers (memory, web search, safety checks).
		const findExt = (name) => exts.extensions.find((e) => e.path.includes(`/extensions/${name}/`));

		// 1. refuse-pattern-kill blocks pkill on a real tool_call event.
		const rpk = findExt("refuse-pattern-kill");
		let rpkBlock = null;
		for (const h of rpk.handlers.get("tool_call") ?? []) {
			const res = await h({ toolName: "bash", input: { command: "pkill -f test_probe" } }, { cwd: home });
			if (res?.block) rpkBlock = res.reason;
		}
		assert.ok(rpkBlock && rpkBlock.includes("kill-mine"), `refuse-pattern-kill did not block pkill: ${rpkBlock}`);

		// 2. browse-only blocks launch_browser on a real tool_call event.
		const bo = findExt("browse-only");
		let boBlock = null;
		for (const h of bo.handlers.get("tool_call") ?? []) {
			const res = await h({ toolName: "launch_browser", input: {} }, { cwd: home });
			if (res?.block) boBlock = res.reason;
		}
		assert.ok(boBlock, "browse-only did not block launch_browser");

		// 3. bash-default-timeout attaches a default timeout to bash calls without one.
		const bdt = findExt("bash-default-timeout");
		const bashInput = { command: "echo hi" };
		for (const h of bdt.handlers.get("tool_call") ?? []) {
			await h({ toolName: "bash", input: bashInput }, { cwd: home });
		}
		assert.equal(bashInput.timeout, 600);

		// 4. web-search registers the web_search tool.
		const ws = findExt("web-search");
		assert.ok(ws.tools.has("web_search"), "web-search did not register web_search tool");

		// 5. hindsight memory registers recall, retain, and shutdown hooks.
		const hs = findExt("hindsight");
		for (const hook of ["before_agent_start", "agent_end", "session_shutdown"]) {
			assert.ok((hs.handlers.get(hook) ?? []).length > 0, `hindsight missing ${hook} handler`);
		}

		// 6. Other required safety/role checks register their hooks.
		assert.ok((findExt("agent-check").handlers.get("agent_end") ?? []).length > 0);
		assert.ok((findExt("shartifact-vouch").handlers.get("tool_call") ?? []).length > 0);
		assert.ok((findExt("t3-text-gate").handlers.get("tool_call") ?? []).length > 0);
		assert.ok((findExt("role-reminder").handlers.get("session_compact") ?? []).length > 0);
	} finally {
		rmSync(tmp, { recursive: true, force: true });
	}
});
