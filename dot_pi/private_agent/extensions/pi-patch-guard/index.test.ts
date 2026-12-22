// Tests for the pi-patch-guard pure helpers.
// Run: node --test dot_pi/private_agent/extensions/pi-patch-guard/index.test.ts
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import {
	checkAssumption,
	checkPatchDrift,
	discoverWatchedPatches,
	loadAssumptions,
	loadConfig,
	resolvePiDistDir,
	unpatchedVersion,
} from "./index.ts";

const PATCH = {
	name: "hide-nonbridge-claude-models",
	marker: "chezmoi-pi-patch:hide-nonbridge-claude-models",
};

function tmp(): string {
	return fs.mkdtempSync(path.join(os.tmpdir(), "patch-guard-test-"));
}

function writeState(stateDir: string, obj: unknown): void {
	fs.mkdirSync(stateDir, { recursive: true });
	fs.writeFileSync(path.join(stateDir, `${PATCH.name}.json`), JSON.stringify(obj));
}

test("no state file ⇒ no drift", () => {
	const dir = tmp();
	const r = checkPatchDrift(PATCH, { stateDir: path.join(dir, "missing") });
	assert.equal(r.drift, false);
});

test("status patched + marker present ⇒ no drift", () => {
	const dir = tmp();
	const target = path.join(dir, "model-registry.js");
	fs.writeFileSync(target, `// ${PATCH.marker}\nfunction getAvailable(){}`);
	writeState(dir, { status: "patched", target });
	const r = checkPatchDrift(PATCH, { stateDir: dir });
	assert.equal(r.drift, false);
});

test("status patched + marker MISSING ⇒ drift", () => {
	const dir = tmp();
	const target = path.join(dir, "model-registry.js");
	fs.writeFileSync(target, `function getAvailable(){ return all; }`); // wiped by update
	writeState(dir, { status: "patched", target });
	const r = checkPatchDrift(PATCH, { stateDir: dir });
	assert.equal(r.drift, true);
	assert.equal(r.upstream, false);
	assert.equal(r.name, PATCH.name);
});

test("status unpatched (profile≠personal) ⇒ no drift even if marker absent", () => {
	const dir = tmp();
	const target = path.join(dir, "model-registry.js");
	fs.writeFileSync(target, `function getAvailable(){ return all; }`);
	writeState(dir, { status: "unpatched", target });
	const r = checkPatchDrift(PATCH, { stateDir: dir });
	assert.equal(r.drift, false);
});

test("status already-patched counts as intended-on", () => {
	const dir = tmp();
	const target = path.join(dir, "model-registry.js");
	fs.writeFileSync(target, `function getAvailable(){ return all; }`);
	writeState(dir, { status: "already-patched", target });
	const r = checkPatchDrift(PATCH, { stateDir: dir });
	assert.equal(r.drift, true);
});

test("target path no longer exists ⇒ no drift (ambiguous, stay quiet)", () => {
	const dir = tmp();
	writeState(dir, { status: "patched", target: path.join(dir, "gone.js") });
	const r = checkPatchDrift(PATCH, { stateDir: dir });
	assert.equal(r.drift, false);
});

test("malformed state json ⇒ no drift", () => {
	const dir = tmp();
	fs.mkdirSync(dir, { recursive: true });
	fs.writeFileSync(path.join(dir, `${PATCH.name}.json`), "{ not json");
	const r = checkPatchDrift(PATCH, { stateDir: dir });
	assert.equal(r.drift, false);
});

test("discover: derives name + marker from each state file", () => {
	const dir = tmp();
	fs.mkdirSync(dir, { recursive: true });
	fs.writeFileSync(path.join(dir, "custom-message-marker.json"), JSON.stringify({ status: "patched", patchName: "custom-message-marker" }));
	fs.writeFileSync(path.join(dir, "hide-nonbridge-claude-models.json"), JSON.stringify({ status: "unpatched" }));
	const found = discoverWatchedPatches({ stateDir: dir }).sort((a, b) => a.name.localeCompare(b.name));
	assert.deepEqual(found, [
		{ name: "custom-message-marker", marker: "chezmoi-pi-patch:custom-message-marker" },
		{ name: "hide-nonbridge-claude-models", marker: "chezmoi-pi-patch:hide-nonbridge-claude-models" },
	]);
});

test("discover: honors explicit marker override in state file", () => {
	const dir = tmp();
	fs.mkdirSync(dir, { recursive: true });
	fs.writeFileSync(path.join(dir, "custom.json"), JSON.stringify({ status: "patched", patchName: "custom", marker: "custom-sentinel" }));
	assert.deepEqual(discoverWatchedPatches({ stateDir: dir }), [{ name: "custom", marker: "custom-sentinel" }]);
});

test("discover: name falls back to filename when patchName absent; ignores non-json", () => {
	const dir = tmp();
	fs.mkdirSync(dir, { recursive: true });
	fs.writeFileSync(path.join(dir, "foo.json"), JSON.stringify({ status: "patched" }));
	fs.writeFileSync(path.join(dir, "README.md"), "not a state file");
	assert.deepEqual(discoverWatchedPatches({ stateDir: dir }), [{ name: "foo", marker: "chezmoi-pi-patch:foo" }]);
});

test("discover: missing state dir ⇒ [] (quiet)", () => {
	const dir = tmp();
	assert.deepEqual(discoverWatchedPatches({ stateDir: path.join(dir, "nope") }), []);
});

test("loadConfig: missing ⇒ enabled; enabled:false ⇒ disabled", () => {
	const dir = tmp();
	assert.equal(loadConfig(dir).enabled, true);
	fs.writeFileSync(path.join(dir, "config.json"), JSON.stringify({ enabled: false }));
	assert.equal(loadConfig(dir).enabled, false);
});

// --- source assumptions (sentinels) ------------------------------------------

const ASSUMPTION = {
	name: "example-call-order",
	file: "core/example.js",
	pattern: "async run\\(\\)\\s*\\{\\s*this\\.prepare\\(\\);\\s*await this\\.execute\\(\\);",
	message: "recheck dependent extension",
};

function writeDist(body: string): string {
	const dist = path.join(tmp(), "dist");
	fs.mkdirSync(path.join(dist, "core"), { recursive: true });
	fs.writeFileSync(path.join(dist, "core", "example.js"), body);
	return dist;
}

test("assumption holds when calls retain expected order", () => {
	const dist = writeDist(
		"    async run() {\n        this.prepare();\n        await this.execute();\n    }\n",
	);
	assert.equal(checkAssumption(ASSUMPTION, { distDir: dist }).broken, false);
});

test("assumption BREAKS when pi reorders calls", () => {
	const dist = writeDist(
		"    async run() {\n        await this.execute();\n        this.prepare();\n    }\n",
	);
	const r = checkAssumption(ASSUMPTION, { distDir: dist });
	assert.equal(r.broken, true);
	assert.equal(r.name, ASSUMPTION.name);
});

test("assumption BREAKS when pi drops a required call", () => {
	const dist = writeDist("    async run() {\n        await this.execute();\n    }\n");
	assert.equal(checkAssumption(ASSUMPTION, { distDir: dist }).broken, true);
});

test("assumption: missing file or unresolvable dist ⇒ quiet (not broken)", () => {
	const dist = path.join(tmp(), "dist");
	assert.equal(checkAssumption(ASSUMPTION, { distDir: dist }).broken, false);
	assert.equal(checkAssumption(ASSUMPTION, { distDir: undefined, exists: () => false }).broken, false);
});

test("assumption: invalid regex ⇒ quiet", () => {
	const dist = writeDist("whatever");
	assert.equal(checkAssumption({ ...ASSUMPTION, pattern: "([" }, { distDir: dist }).broken, false);
});

test("loadAssumptions: reads assumptions.json, drops malformed entries", () => {
	const dir = tmp();
	fs.writeFileSync(
		path.join(dir, "assumptions.json"),
		JSON.stringify({ assumptions: [ASSUMPTION, { name: "bad" }, { file: "x", pattern: "y" }] }),
	);
	const found = loadAssumptions(dir);
	assert.equal(found.length, 1);
	assert.equal(found[0]?.name, ASSUMPTION.name);
});

test("loadAssumptions: missing/malformed file ⇒ []", () => {
	const dir = tmp();
	assert.deepEqual(loadAssumptions(dir), []);
	fs.writeFileSync(path.join(dir, "assumptions.json"), "{ not json");
	assert.deepEqual(loadAssumptions(dir), []);
});

test("shipped assumptions.json has no obsolete source sentinels", () => {
	const shipped = loadAssumptions(path.dirname(fileURLToPath(import.meta.url)));
	assert.deepEqual(shipped, []);
});

test("resolvePiDistDir: finds the running pi cli in argv", () => {
	const cli = path.join("/opt", "node_modules", "@earendil-works", "pi-coding-agent", "dist", "cli.js");
	const dist = path.dirname(cli);
	assert.equal(
		resolvePiDistDir({ argv: ["/bin/node", cli], execPath: "/bin/node", exists: (p) => p === dist }),
		dist,
	);
});

test("resolvePiDistDir: falls back to the global npm root beside node", () => {
	const dist = path.join("/n", "lib", "node_modules", "@earendil-works", "pi-coding-agent", "dist");
	assert.equal(resolvePiDistDir({ argv: ["/n/bin/node"], execPath: "/n/bin/node", exists: (p) => p === dist }), dist);
});

test("resolvePiDistDir: nothing resolvable ⇒ undefined (quiet)", () => {
	assert.equal(resolvePiDistDir({ argv: ["/n/bin/node"], execPath: "/n/bin/node", exists: () => false }), undefined);
});

const ASTRA = {
	name: "openai-codex-gpt-6-astra",
	marker: "chezmoi-pi-patch:openai-codex-gpt-6-astra v2",
};

test("catalogStopgap: marker gone + id still in target ⇒ upstream, not wipe", () => {
	const dir = tmp();
	const target = path.join(dir, "chunk.js");
	fs.mkdirSync(dir, { recursive: true });
	fs.writeFileSync(target, `var openai_codex_default={"gpt-6-astra":{id:"gpt-6-astra"}};`);
	fs.writeFileSync(
		path.join(dir, `${ASTRA.name}.json`),
		JSON.stringify({
			status: "patched",
			target,
			catalogStopgap: { provider: "openai-codex", id: "gpt-6-astra" },
			chezmoiSource: "dot_local/share/pi-patches/openai-codex-gpt-6-astra",
		}),
	);
	const r = checkPatchDrift(ASTRA, { stateDir: dir });
	assert.equal(r.drift, false);
	assert.equal(r.upstream, true);
	assert.equal(r.catalogId, "gpt-6-astra");
	assert.equal(r.chezmoiSource, "dot_local/share/pi-patches/openai-codex-gpt-6-astra");
});

test("catalogStopgap: marker gone + id missing ⇒ wipe (re-apply)", () => {
	const dir = tmp();
	const target = path.join(dir, "chunk.js");
	fs.mkdirSync(dir, { recursive: true });
	fs.writeFileSync(target, `var openai_codex_default={"gpt-5.5":{id:"gpt-5.5"}};`);
	fs.writeFileSync(
		path.join(dir, `${ASTRA.name}.json`),
		JSON.stringify({
			status: "patched",
			target,
			catalogStopgap: { provider: "openai-codex", id: "gpt-6-astra" },
		}),
	);
	const r = checkPatchDrift(ASTRA, { stateDir: dir });
	assert.equal(r.drift, true);
	assert.equal(r.upstream, false);
});

test("catalogStopgap: marker present + id present ⇒ keep (our insert)", () => {
	const dir = tmp();
	const target = path.join(dir, "chunk.js");
	fs.mkdirSync(dir, { recursive: true });
	fs.writeFileSync(
		target,
		`/*${ASTRA.marker}*/var openai_codex_default={"gpt-6-astra":{id:"gpt-6-astra"}};`,
	);
	fs.writeFileSync(
		path.join(dir, `${ASTRA.name}.json`),
		JSON.stringify({
			status: "patched",
			target,
			catalogStopgap: { provider: "openai-codex", id: "gpt-6-astra" },
		}),
	);
	const r = checkPatchDrift(ASTRA, { stateDir: dir });
	assert.equal(r.drift, false);
	assert.equal(r.upstream, false);
});

/** Calls unpatchedVersion for a Pi `version`, with a record that holds `record` (undefined: there is no record). */
function unpatched(version: string, record: string | undefined): string | undefined {
	const dir = tmp();
	try {
		const distDir = path.join(dir, "pi/dist");
		fs.mkdirSync(distDir, { recursive: true });
		fs.writeFileSync(path.join(dir, "pi/package.json"), JSON.stringify({ version }));
		const recordFile = path.join(dir, "patched-versions");
		if (record !== undefined) fs.writeFileSync(recordFile, record);
		return unpatchedVersion(distDir, recordFile);
	} finally {
		fs.rmSync(dir, { recursive: true });
	}
}

test("unpatchedVersion: no record ⇒ undefined (quiet)", () => {
	assert.equal(unpatched("1.11.0", undefined), undefined);
});

test("unpatchedVersion: a version on the record ⇒ undefined, on any line, with or without a last newline", () => {
	const record = "1.10.0 alpha beta\n1.11.0 alpha beta";
	assert.equal(unpatched("1.10.0", record), undefined);
	assert.equal(unpatched("1.11.0", record), undefined);
});

test("unpatchedVersion: a version not on the record ⇒ that version, and versions match whole", () => {
	assert.equal(unpatched("1.12.0", "1.10.0 alpha\n1.11.0 alpha\n"), "1.12.0");
	assert.equal(unpatched("1.1.0", "1.1.01 alpha\n11.1.0 alpha\n1.10.0 1.1.0\n"), "1.1.0");
});

test("unpatchedVersion: a damaged record proves nothing about this Pi ⇒ that version; its whole lines still count", () => {
	assert.equal(unpatched("1.11.0", ""), "1.11.0");
	assert.equal(unpatched("1.11.0", "\0\0\0{not a record"), "1.11.0");
	assert.equal(unpatched("1.11.0", "1.10.0 alpha\n1.11"), "1.11.0");
	assert.equal(unpatched("1.10.0", "1.10.0 alpha\n1.11"), undefined);
});

test("unpatchedVersion: a record that cannot be read, or no Pi found ⇒ undefined (quiet)", () => {
	const dir = tmp();
	try {
		fs.mkdirSync(path.join(dir, "dist"));
		assert.equal(unpatchedVersion(path.join(dir, "dist"), path.join(dir, "record")), undefined, "no package.json");
		fs.writeFileSync(path.join(dir, "package.json"), JSON.stringify({ version: "1.11.0" }));
		assert.equal(unpatchedVersion(path.join(dir, "dist"), dir), undefined, "the record is a folder");
		assert.equal(unpatchedVersion(undefined, path.join(dir, "record")), undefined, "Pi not found");
	} finally {
		fs.rmSync(dir, { recursive: true });
	}
});

/**
 * What a session on Pi `version` shows, the way a managed Pi really starts: node runs releases/<version>/node_modules/.bin/pi, a link to
 * dist/cli.js. The stand-in cli.js loads the guard, fires both events and prints each warning. Own HOME, own process.
 */
function warningsOn(
	version: string,
	opts: { record?: string; hasUI?: boolean; removed?: boolean; receipts?: Record<string, unknown>; installed?: string; logBlocked?: boolean; log?: string[] } = {},
): string[] {
	const home = tmp();
	const modules = path.join(home, ".pi/agent/install/releases", version, "node_modules");
	const pkg = path.join(modules, "@earendil-works/pi-coding-agent");
	fs.mkdirSync(path.join(pkg, "dist"), { recursive: true });
	fs.mkdirSync(path.join(modules, ".bin"));
	fs.writeFileSync(path.join(pkg, "package.json"), JSON.stringify({ name: "@earendil-works/pi-coding-agent", version, type: "module" }));
	fs.writeFileSync(
		path.join(pkg, "dist/cli.js"),
		`import * as fs from "node:fs";
const guard = await import(process.env.GUARD);
const handlers = {};
guard.default({ on: (name, run) => (handlers[name] = run) });
if (process.env.REMOVED) fs.rmSync(process.env.REMOVED, { recursive: true });
const ctx = { hasUI: ${opts.hasUI ?? true}, ui: { notify: (text) => console.log(text) } };
await handlers.session_start({}, ctx);
await handlers.agent_end({}, ctx);
`,
	);
	fs.symlinkSync("../@earendil-works/pi-coding-agent/dist/cli.js", path.join(modules, ".bin/pi"));
	const state = path.join(home, ".local/state");
	fs.mkdirSync(path.join(state, "pi-patches"), { recursive: true });
	fs.mkdirSync(path.join(state, "chezmoi-pi-patches"));
	if (opts.record !== undefined) fs.writeFileSync(path.join(state, "pi-patches/patched-versions"), opts.record);
	for (const [name, receipt] of Object.entries(opts.receipts ?? {})) {
		fs.writeFileSync(path.join(state, "chezmoi-pi-patches", `${name}.json`), JSON.stringify(receipt));
	}
	if (opts.installed) fs.writeFileSync(path.join(home, ".pi/agent/install/current-version"), `${opts.installed}\n`);
	if (opts.logBlocked) fs.writeFileSync(path.join(state, "agent-ops"), "a file where the folder should be");
	const env: NodeJS.ProcessEnv = { ...process.env, HOME: home, GUARD: new URL("./index.ts", import.meta.url).href };
	delete env.XDG_STATE_HOME;
	delete env.PI_CODING_AGENT_DIR;
	delete env.NODE_TEST_CONTEXT;
	if (opts.removed) env.REMOVED = path.join(home, ".pi/agent/install/releases", version);
	const r = spawnSync(process.execPath, ["--experimental-strip-types", "--no-warnings", path.join(modules, ".bin/pi")], { env, encoding: "utf-8" });
	const log = path.join(state, "agent-ops/pi-patch-guard.jsonl");
	if (fs.existsSync(log)) opts.log?.push(...fs.readFileSync(log, "utf-8").trim().split("\n"));
	fs.rmSync(home, { recursive: true });
	assert.equal(r.status, 0, r.stderr);
	return r.stdout.split("\n").filter(Boolean);
}

test("a session on a Pi that is not in the record of patched versions warns, at the start and after each answer", () => {
	const shown = warningsOn("1.11.0", { record: "1.9.1 alpha beta\n1.10.0 alpha beta\n" });
	assert.equal(shown.length, 2, shown.join("\n"));
	for (const line of shown) assert.match(line, /Pi 1\.11\.0 .*without our patches.*mise run apply-pi-patches/);
});

test("a session on an unpatched Pi leaves one line in the log, with the running and the installed version and nothing else", () => {
	const log: string[] = [];
	warningsOn("1.11.0", { record: "1.10.0 alpha\n", installed: "1.12.0", log });
	assert.equal(log.length, 1, log.join("\n"));
	const { time, ...line } = JSON.parse(log[0]);
	assert.match(time, /^\d{4}-\d\d-\d\dT/);
	assert.deepEqual(line, { action: "unpatched-pi-warning", running: "1.11.0", installed: "1.12.0" });
	const quiet: string[] = [];
	warningsOn("1.10.0", { record: "1.10.0 alpha\n", log: quiet });
	assert.deepEqual(quiet, [], "a patched Pi logs nothing");
});

test("a log that cannot be written is said in the warning, which still shows", () => {
	const shown = warningsOn("1.11.0", { record: "1.10.0 alpha\n", logBlocked: true });
	assert.equal(shown.length, 2, shown.join("\n"));
	for (const line of shown) assert.match(line, /without our patches.*could not be logged in .*pi-patch-guard\.jsonl/);
});

test("the new release's receipts do not hide a session on an unpatched Pi", () => {
	const shown = warningsOn("1.11.0", { record: "1.10.0 alpha\n", receipts: { alpha: { status: "patched", target: "/nowhere" } } });
	assert.equal(shown.length, 2, shown.join("\n"));
});

test("a session still on the previous, patched Pi gets no warning after Pi moved on", () => {
	assert.deepEqual(warningsOn("1.10.0", { record: "1.10.0 alpha beta\n1.11.0 alpha beta\n" }), []);
});

test("a version is matched whole: 1.1.0 is not 1.1.01 or 11.1.0", () => {
	assert.equal(warningsOn("1.1.0", { record: "1.1.01 alpha\n11.1.0 alpha\n1.1.0-beta alpha\n" }).length, 2);
});

test("no record (dotfiles not applied yet), no UI, or a release that is gone from disk: no warning", () => {
	assert.deepEqual(warningsOn("1.11.0"), []);
	assert.deepEqual(warningsOn("1.11.0", { record: "1.10.0 alpha\n", hasUI: false }), []);
	assert.deepEqual(warningsOn("1.8.0", { record: "1.10.0 alpha\n1.11.0 alpha\n", removed: true }), []);
});
