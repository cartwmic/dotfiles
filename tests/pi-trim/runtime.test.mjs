/**
 * Real Pi runtime proof for the personal profile trim.
 *
 * Applies the personal profile into a throwaway HOME (seeded with pre-existing standalone extras
 * and locally customized config files), runs the cleanup, then:
 *  1. Spawns the real Pi CLI (`--mode rpc`, offline) against the rendered ~/.pi/agent and verifies
 *     `get_state` and `get_commands` succeed with zero retired commands and kept `/hindsight` present.
 *  2. Loads ~/.pi/agent through `@earendil-works/pi-coding-agent`'s real `DefaultResourceLoader` with
 *     fully isolated HOME / XDG_STATE_HOME / AGENT_HARNESS_GUARD_LOG (never touching the caller's files)
 *     and exercises real loaded handlers:
 *     - Hindsight memory recall (`before_agent_start`) and retain (`agent_end` + `session_shutdown`)
 *       against a local loopback HTTP stub server.
 *     - Web search (`web_search` tool registered with parameters and execute function).
 *     - Safety hooks (`refuse-pattern-kill`, `browse-only` logging into the isolated guard log,
 *       `bash-default-timeout`, `t3-text-gate`, `shartifact-vouch`, `agent-check`, `role-reminder`).
 */
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import http from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const moduleRoots = [
	...(process.env.NODE_PATH ?? "").split(path.delimiter).filter(Boolean),
	path.resolve(path.dirname(process.execPath), "../lib/node_modules"),
];
const sdkDir = moduleRoots
	.map((root) => path.join(root, "@earendil-works/pi-coding-agent"))
	.find((dir) => existsSync(path.join(dir, "dist", "index.js")));
if (!sdkDir) throw new Error("Set NODE_PATH to the node_modules directory containing @earendil-works/pi-coding-agent");
const sdkPath = path.join(sdkDir, "dist", "index.js");
const cliPath = path.join(sdkDir, "dist", "cli.js");
const { DefaultResourceLoader, SettingsManager } = await import(pathToFileURL(sdkPath).href);

const ROOT = fileURLToPath(new URL("../../", import.meta.url));
const SOURCE_TREE = path.join(ROOT, "tests/support/source_tree.py");
const RETIRE_STANDALONE_SCRIPT = path.join(ROOT, "run_once_after_97_retire_personal_pi_standalone_extras.sh");

const RETIRED_NAMES = [
	"goal",
	"inspect-prompt",
	"passage-review",
	"pi-sub",
	"pi-token-usage",
	"pi-auto-session-name",
	"pi-stamp",
	"catalog-overlay-nudge",
	"learnings-monitor",
	"openrouter-gate",
	"subagent",
	"system-one",
	"winnow-local",
	"pi-cursor",
	"pi-openrouter-plus",
	"pi-subagents",
	"pi-rtk-optimizer",
	"pi-computer-use",
	"rpiv-ask-user-question",
	"system-one-tools",
	"pi-codex-fast",
	"pi-connect",
];

const RETIRED_COMMANDS = new Set([
	"goal",
	"inspect-prompt",
	"inspect-session",
	"review",
	"stamp",
	"auto-name",
	"tokens",
	"sub",
	"fast",
	"connect",
	"learnings",
	"so",
	"rtk",
	"subagent",
]);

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

function startLoopbackHindsight() {
	const requests = [];
	const server = http.createServer((req, res) => {
		const chunks = [];
		req.on("data", (c) => chunks.push(c));
		req.on("end", () => {
			const raw = Buffer.concat(chunks).toString("utf8");
			const body = raw ? JSON.parse(raw) : {};
			requests.push({ method: req.method, url: req.url, body });
			res.writeHead(200, { "Content-Type": "application/json" });
			if (req.url?.endsWith("/memories/recall")) {
				res.end(JSON.stringify({ results: [{ id: "m1", text: "Remembered personal convention", type: "observation" }] }));
			} else {
				res.end(JSON.stringify({ ok: true }));
			}
		});
	});
	return new Promise((resolve, reject) => {
		server.on("error", reject);
		server.listen(0, "127.0.0.1", () => {
			const addr = server.address();
			resolve({
				url: `http://127.0.0.1:${addr.port}`,
				requests,
				close: () => new Promise((done) => server.close(() => done())),
			});
		});
	});
}

function runPiRpcProbe(env, cwd, session) {
	return new Promise((resolve, reject) => {
		const child = spawn(process.execPath, [cliPath, "--mode", "rpc", "--session", session], {
			cwd,
			env,
			stdio: ["pipe", "pipe", "pipe"],
			timeout: 30_000,
			killSignal: "SIGKILL",
		});
		const responses = new Map();
		let buf = "";
		let stderr = "";

		child.stderr.setEncoding("utf8");
		child.stderr.on("data", (d) => {
			stderr += d;
		});
		child.stdout.setEncoding("utf8");
		child.stdout.on("data", (chunk) => {
			buf += chunk;
			let idx;
			while ((idx = buf.indexOf("\n")) !== -1) {
				const line = buf.slice(0, idx).trim();
				buf = buf.slice(idx + 1);
				if (!line) continue;
				try {
					const msg = JSON.parse(line);
					if (msg.type === "response" && msg.id) {
						responses.set(msg.id, msg);
						if (responses.size === 3) {
							child.kill("SIGTERM");
							resolve({ history: responses.get("h1"), state: responses.get("s1"), commands: responses.get("c1"), stderr });
						}
					}
				} catch {
					/* ignore non-JSON startup lines */
				}
			}
		});
		child.on("error", reject);
		child.on("close", (code, signal) => {
			if (responses.size < 3) {
				reject(new Error(`Pi RPC exited early (code=${code}, signal=${signal}). stderr: ${stderr.slice(0, 500)}`));
			}
		});
		child.stdin.write(JSON.stringify({ type: "get_messages", id: "h1" }) + "\n");
		child.stdin.write(`${JSON.stringify({ type: "get_state", id: "s1" })}\n`);
		child.stdin.write(`${JSON.stringify({ type: "get_commands", id: "c1" })}\n`);
	});
}

test("rendered personal Pi starts in RPC mode, loads kept extensions without retired extras, and kept memory/search/safety hooks act", async () => {
	const tmp = mkdtempSync(path.join(tmpdir(), "pi-trim-runtime-"));
	const home = path.join(tmp, "home");
	const agentDir = path.join(home, ".pi/agent");
	const cfgFile = path.join(tmp, "chezmoi.json");
	const stateDir = path.join(home, ".local/state");
	const guardLog = path.join(stateDir, "agent-harness/guard.jsonl");
	const browseLog = path.join(stateDir, "agent-harness/browse-only.log");
	mkdirSync(agentDir, { recursive: true });
	mkdirSync(path.join(home, ".local/share/agent-harness"), { recursive: true });
	writeFileSync(cfgFile, JSON.stringify({ data: { profile: "personal" } }));

	// Pre-seed retired extensions, locally customized configs, and retired settings.json packages
	// (simulating an existing personal machine before applying this change).
	for (const ext of [
		"catalog-overlay-nudge",
		"learnings-monitor",
		"winnow-local",
	]) {
		const dir = path.join(agentDir, "extensions", ext);
		cpSync(path.join(ROOT, "dot_pi/private_agent/extensions", ext), dir, { recursive: true });
	}
	mkdirSync(path.join(agentDir, "extensions/goal"), { recursive: true });
	writeFileSync(path.join(agentDir, "extensions/goal/config.json"), JSON.stringify({ judgeModel: "custom/judge", maxTurns: 9 }));
	mkdirSync(path.join(agentDir, "extensions/openrouter-gate"), { recursive: true });
	writeFileSync(path.join(agentDir, "extensions/openrouter-gate/config.json"), JSON.stringify({ enabled: true }));
	writeFileSync(path.join(agentDir, "extensions/auto-session-name.json"), JSON.stringify({ model: "custom/model" }));
	writeFileSync(path.join(agentDir, "extensions/pi-codex-fast.json"), JSON.stringify({ defaultEnabled: false }));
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
					"https://github.com/cartwmic/pi-rtk-optimizer",
					"https://github.com/cartwmic/pi-subagents",
					"https://github.com/hk-vk/pi-connect",
					"https://github.com/cartwmic/pi-cursor",
					"https://github.com/cartwmic/pi-codex-fast",
					"https://github.com/olixis/pi-openrouter-plus",
					"https://github.com/cartwmic/system-one-tools",
					"npm:@juicesharp/rpiv-ask-user-question",
					"npm:@injaneity/pi-computer-use",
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

	// Represent the four retired local entry points and nine package installs
	// offline. The old terminal-only packages are already absent on this home.
	const entry = "export default function () {}\n";
	writeFileSync(path.join(agentDir, "extensions/openrouter-gate/index.ts"), entry);
	const sources = JSON.parse(readFileSync(path.join(agentDir, "settings.json"), "utf8")).packages;
	for (const source of sources.slice(4, -1)) {
		const npm = source.startsWith("npm:");
		const name = npm ? source.slice(4) : source.split("/").at(-1);
		const dir = npm ? path.join(agentDir, "npm/node_modules", name)
			: path.join(agentDir, "git", source.slice("https://".length));
		mkdirSync(dir, { recursive: true });
		if (!npm) {
			mkdirSync(path.join(dir, ".git"));
			writeFileSync(path.join(dir, ".git/config"), `[remote "origin"]\nurl = ${source}\n`);
		}
		writeFileSync(path.join(dir, "package.json"), JSON.stringify({ name, version: "1.0.0", pi: { extensions: ["./index.ts"] } }));
		writeFileSync(path.join(dir, "index.ts"), entry);
	}

	// Minimal upstream package stub so claude-compat-guard loads cleanly offline in CI.
	const compatStubDir = path.join(agentDir, "git/github.com/cartwmic/pi-claude-request-compat/src");
	mkdirSync(compatStubDir, { recursive: true });
	writeFileSync(path.join(compatStubDir, "extension.js"), 'export function compatMode() { return "direct"; }\nexport default function () {}\n');

	const hindsightServer = await startLoopbackHindsight();
	const clearedEnvKeys = [
		"PI_SUBAGENT_CHILD",
		"HINDSIGHT_AUTO_RECALL",
		"HINDSIGHT_AUTO_RETAIN",
		"HINDSIGHT_API_TOKEN",
		"HINDSIGHT_BANK_ID",
	];
	const childEnv = {
		...process.env,
		HOME: home,
		XDG_CONFIG_HOME: path.join(tmp, "config"),
		XDG_CACHE_HOME: path.join(tmp, "cache"),
		XDG_STATE_HOME: stateDir,
		AGENT_HARNESS_GUARD_LOG: guardLog,
		PI_CODING_AGENT_DIR: agentDir,
		PI_CLAUDE_COMPAT_MODE: "direct",
		PI_OFFLINE: "1",
		HINDSIGHT_API_URL: hindsightServer.url,
	};
	for (const k of clearedEnvKeys) delete childEnv[k];

	const envKeys = [
		"HOME",
		"XDG_CONFIG_HOME",
		"XDG_CACHE_HOME",
		"XDG_STATE_HOME",
		"AGENT_HARNESS_GUARD_LOG",
		"PI_CODING_AGENT_DIR",
		"PI_CLAUDE_COMPAT_MODE",
		"PI_OFFLINE",
		"HINDSIGHT_API_URL",
		...clearedEnvKeys,
	];
	const savedEnv = Object.fromEntries(envKeys.map((k) => [k, process.env[k]]));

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
			{ env: childEnv, encoding: "utf8", timeout: 120_000 },
		);

		// Keep isolated env across all in-process DefaultResourceLoader and handler calls so nothing leaks to the caller's HOME or guard logs.
		for (const k of envKeys) {
			if (childEnv[k] === undefined) delete process.env[k];
			else process.env[k] = childEnv[k];
		}

		const session = path.join(agentDir, "sessions", "old.jsonl");
		mkdirSync(path.dirname(session), { recursive: true });
		const timestamp = new Date().toISOString();
		writeFileSync(session, [
			{ type: "session", version: 3, id: "old", timestamp, cwd: home },
			{ type: "model_change", id: "a1", parentId: null, timestamp, provider: "cursor", modelId: "old-model" },
			{ type: "message", id: "a2", parentId: "a1", timestamp,
				message: { role: "user", content: [{ type: "text", text: "saved before cleanup" }], timestamp: Date.now() } },
		].map((entry) => JSON.stringify(entry)).join("\n") + "\n");

		const terminal = () => execFileSync("python3", [path.join(ROOT, "tests/pi-trim/terminal.py"), process.execPath, cliPath],
			{ cwd: home, env: childEnv, encoding: "utf8", timeout: 35_000 }).trim();
		const beforeMs = terminal();
		// Measure pre-trim loaded extension count before cleanup.
		const beforeLoader = new DefaultResourceLoader({
			cwd: home,
			agentDir,
			settingsManager: SettingsManager.create(home, agentDir),
			offline: true,
		});
		await beforeLoader.reload();
		const beforeCount = beforeLoader.getExtensions().extensions.length;

		// Run the one-time cleanup against this HOME.
		execFileSync("sh", [RETIRE_STANDALONE_SCRIPT], { env: childEnv, encoding: "utf8", timeout: 30_000 });

		// Report timing without making shared CI load a pass/fail threshold.
		console.log(`Terminal startup in the offline fixture: ${beforeMs} -> ${terminal()} ms`);

		// Verify user-editable configs were preserved on disk even though the extensions are retired.
		assert.equal(JSON.parse(readFileSync(path.join(agentDir, "extensions/goal/config.json"), "utf8")).maxTurns, 9);
		assert.equal(JSON.parse(readFileSync(path.join(agentDir, "extensions/openrouter-gate/config.json"), "utf8")).enabled, true);
		assert.ok(existsSync(path.join(agentDir, "pi-sub-bar-settings.json")));
		assert.ok(existsSync(path.join(agentDir, "pi-stamp.json")));
		assert.ok(existsSync(path.join(agentDir, "extensions/auto-session-name.json")));
		assert.ok(existsSync(path.join(agentDir, "extensions/pi-codex-fast.json")));

		// Verify APPEND_SYSTEM.md on personal omits retired subagent/ask_user_question instructions while keeping bash and Hindsight guidance.
		const appendSystem = readFileSync(path.join(agentDir, "APPEND_SYSTEM.md"), "utf8");
		assert.ok(!appendSystem.includes("pi-subagents"), "APPEND_SYSTEM.md on personal should omit pi-subagents");
		assert.ok(!appendSystem.includes("rpiv-ask-user-question"), "APPEND_SYSTEM.md on personal should omit rpiv-ask-user-question");
		const guide = readFileSync(path.join(agentDir, "extensions/README.md"), "utf8");
		assert.doesNotMatch(guide, /\/(so off|auto-name|fast)\b|openrouter-gate|inspect-prompt\//);
		assert.ok(appendSystem.includes("## Bash tool usage"), "APPEND_SYSTEM.md on personal should keep bash guidance");

		// 1. Start the real Pi CLI in RPC mode (the same mode T3 uses) and verify startup + registered commands.
		const rpc = await runPiRpcProbe(childEnv, home, session);
		assert.equal(rpc.history.data.messages[0].content[0].text, "saved before cleanup");
		assert.equal(rpc.state.success, true, `Pi RPC get_state failed: ${JSON.stringify(rpc.state)}`);
		assert.equal(rpc.commands.success, true, `Pi RPC get_commands failed: ${JSON.stringify(rpc.commands)}`);
		const cmdNames = (rpc.commands.data?.commands ?? []).map((c) => String(c.name ?? "").replace(/^\//, ""));
		assert.ok(cmdNames.includes("hindsight"), `Expected /hindsight command in Pi RPC, got: ${cmdNames.join(", ")}`);
		for (const retiredCmd of RETIRED_COMMANDS) {
			assert.ok(!cmdNames.includes(retiredCmd), `Retired command should not be registered in Pi RPC: /${retiredCmd}`);
		}

		// 2. Load the trimmed personal agent directory with Pi's real DefaultResourceLoader and confirm extension count dropped.
		const sm = SettingsManager.create(home, agentDir);
		const loader = new DefaultResourceLoader({ cwd: home, agentDir, settingsManager: sm, offline: true });
		await loader.reload();
		const exts = loader.getExtensions();

		assert.deepEqual(exts.errors, [], `Unexpected extension load errors: ${JSON.stringify(exts.errors)}`);
		assert.equal(
			exts.extensions.length,
			beforeCount - 13,
			`Expected 13 fewer loaded extensions after cleanup (${beforeCount} -> ${exts.extensions.length})`,
		);
		assert.equal(exts.extensions.length, KEPT_EXTENSIONS.length, `Expected exactly ${KEPT_EXTENSIONS.length} kept extensions`);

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

		const findExt = (name) => exts.extensions.find((e) => e.path.includes(`/extensions/${name}/`));

		// 3. refuse-pattern-kill blocks pkill on a real tool_call event.
		const rpk = findExt("refuse-pattern-kill");
		let rpkBlock = null;
		for (const h of rpk.handlers.get("tool_call") ?? []) {
			const res = await h({ toolName: "bash", input: { command: "pkill -f test_probe" } }, { cwd: home });
			if (res?.block) rpkBlock = res.reason;
		}
		assert.ok(rpkBlock && rpkBlock.includes("kill-mine"), `refuse-pattern-kill did not block pkill: ${rpkBlock}`);

		// 4. browse-only blocks launch_browser and logs into the isolated throwaway browse-only.log (not caller HOME).
		const bo = findExt("browse-only");
		let boBlock = null;
		for (const h of bo.handlers.get("tool_call") ?? []) {
			const res = await h({ toolName: "launch_browser", input: {} }, { cwd: home });
			if (res?.block) boBlock = res.reason;
		}
		assert.ok(boBlock, "browse-only did not block launch_browser");
		assert.ok(existsSync(browseLog), `Expected isolated browse-only log at ${browseLog}`);
		assert.match(readFileSync(browseLog, "utf8"), /"outcome":\s*"refused"/);

		// 5. bash-default-timeout attaches a default timeout to bash calls without one.
		const bdt = findExt("bash-default-timeout");
		const bashInput = { command: "echo hi" };
		for (const h of bdt.handlers.get("tool_call") ?? []) {
			await h({ toolName: "bash", input: bashInput }, { cwd: home });
		}
		assert.equal(bashInput.timeout, 600);

		// 6. web-search registers an executable web_search tool.
		const ws = findExt("web-search");
		const webSearchTool = ws.tools.get("web_search");
		const webSearchExec = webSearchTool?.execute ?? webSearchTool?.definition?.execute;
		assert.ok(typeof webSearchExec === "function", "web-search did not register executable web_search tool");

		// 7. hindsight memory performs real recall (before_agent_start) and retain (agent_end + session_shutdown) against loopback HTTP.
		const hs = findExt("hindsight");
		const fakeSessionManager = {
			getBranch: () => [],
			getSessionId: () => "test-session-1",
			getCwd: () => home,
		};
		const hsCtx = { hasUI: true, cwd: home, sessionManager: fakeSessionManager, ui: { notify: () => {} } };
		let recallResult = null;
		for (const h of hs.handlers.get("before_agent_start") ?? []) {
			const res = await h({ prompt: "Check our personal Pi conventions" }, hsCtx);
			if (res?.message) recallResult = res.message;
		}
		assert.ok(
			recallResult && recallResult.customType === "hindsight_memories" && recallResult.content.includes("Remembered personal convention"),
			`hindsight recall did not inject memory: ${JSON.stringify(recallResult)}`,
		);
		for (const h of hs.handlers.get("agent_end") ?? []) {
			await h(
				{
					messages: [
						{ role: "user", content: "Check our personal Pi conventions" },
						{ role: "assistant", content: "Checked and confirmed." },
					],
				},
				hsCtx,
			);
		}
		for (const h of hs.handlers.get("session_shutdown") ?? []) {
			await h({}, hsCtx);
		}
		assert.ok(
			hindsightServer.requests.some((r) => r.url?.endsWith("/memories/recall")),
			"hindsight did not call /memories/recall",
		);
		assert.ok(
			hindsightServer.requests.some((r) => r.url?.endsWith("/memories") && r.body?.items?.[0]?.content?.includes("Checked and confirmed.")),
			`hindsight did not retain session transcript: ${JSON.stringify(hindsightServer.requests)}`,
		);

		// 8. shartifact-vouch blocks an unvouched shartifacts publish through the deployed vouch_adapter.py.
		const sv = findExt("shartifact-vouch");
		let svBlock = null;
		for (const h of sv.handlers.get("tool_call") ?? []) {
			const res = await h(
				{ toolName: "mcp__shartifacts__create_artifact", input: { title: "Unvouched report", html: "<h1>draft</h1>" } },
				{ cwd: home },
			);
			if (res?.block) svBlock = res.reason;
		}
		assert.ok(svBlock, "shartifact-vouch did not block an unvouched shartifacts publish");

		// 9. Other required safety/role checks register their hooks.
		assert.ok((findExt("agent-check").handlers.get("agent_end") ?? []).length > 0);
		assert.ok((findExt("t3-text-gate").handlers.get("tool_call") ?? []).length > 0);
		assert.ok((findExt("role-reminder").handlers.get("session_compact") ?? []).length > 0);
	} finally {
		for (const k of envKeys) {
			if (savedEnv[k] === undefined) delete process.env[k];
			else process.env[k] = savedEnv[k];
		}
		await hindsightServer.close();
		rmSync(tmp, { recursive: true, force: true });
	}
});
