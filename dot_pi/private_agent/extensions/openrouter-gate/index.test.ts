// Tests for the openrouter-gate pure helpers.
// Run from this directory: node --test
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import {
	buildAllowedModels,
	mergeClassifierCatalog,
	toProviderModelConfig,
	catalogIdsFor,
	describeConfig,
	fallbackModel,
	filterModels,
	isGlobPattern,
	isProviderOpen,
	loadConfig,
	modelAllowed,
	normalizeConfig,
	saveConfig,
} from "./config.ts";
import { compatibleApiKeyReference, parseSubcommand, readStash, writeStash, catalogSignature, getOpenRouterModels, formatStatus, reply } from "./index.ts";
import {
	addAllowedModel,
	commandCompletions,
	fetchOpenRouterModels,
	getCachedDecisionModels,
	getCachedPickerModels,
	mergePickerModels,
	normalizeAllowId,
	parseCommand,
	parseDecisionModels,
	parseModelsResponse,
	pickerItemsExcluding,
	rankPickerModels,
	rememberPickerModels,
	removeAllowedModel,
	resetPickerCache,
} from "./catalog.ts";

const AUTH_PATH = "/fake/auth.json";

function reader(obj: unknown): { readFile: (p: string) => string; authPath: string } {
	return {
		readFile: (p) => {
			assert.equal(p, AUTH_PATH);
			return JSON.stringify(obj);
		},
		authPath: AUTH_PATH,
	};
}

function model(id: string, name = id) {
	return {
		id,
		name,
		reasoning: true,
		input: ["text"] as Array<"text" | "image">,
		cost: { input: 1, output: 2, cacheRead: 0, cacheWrite: 0 },
		contextWindow: 128000,
		maxTokens: 16384,
		api: "openai-completions",
		baseUrl: "https://openrouter.ai/api/v1",
	};
}

test("readStash: stash present with key", () => {
	const s = readStash(reader({ "openrouter-stashed": { type: "api_key", key: "sk-or-v1-abc" } }));
	assert.equal(s.key, "sk-or-v1-abc");
	assert.equal(s.stashPresent, true);
	assert.equal(s.liveEntryPresent, false);
	assert.equal(s.error, undefined);
});

test("readStash: stash present but malformed (no key)", () => {
	const s = readStash(reader({ "openrouter-stashed": { type: "api_key" } }));
	assert.equal(s.key, undefined);
	assert.equal(s.stashPresent, true);
});

test("readStash: empty-string key is unusable", () => {
	const s = readStash(reader({ "openrouter-stashed": { key: "" } }));
	assert.equal(s.key, undefined);
	assert.equal(s.stashPresent, true);
});

test("readStash: live openrouter entry detected (gate bypassed)", () => {
	const s = readStash(reader({ openrouter: { type: "api_key", key: "sk-or-v1-live" } }));
	assert.equal(s.liveEntryPresent, true);
	assert.equal(s.liveKey, "sk-or-v1-live");
	assert.equal(s.stashPresent, false);
	assert.equal(s.key, undefined);
});

test("readStash: both live and stash present", () => {
	const s = readStash(
		reader({
			openrouter: { type: "api_key", key: "live" },
			"openrouter-stashed": { type: "api_key", key: "stashed" },
		}),
	);
	assert.equal(s.liveEntryPresent, true);
	assert.equal(s.liveKey, "live");
	assert.equal(s.stashPresent, true);
	assert.equal(s.key, "stashed");
});

test("readStash: missing file reports error, never throws", () => {
	const s = readStash({
		readFile: () => {
			throw new Error("ENOENT");
		},
		authPath: AUTH_PATH,
	});
	assert.equal(s.stashPresent, false);
	assert.equal(s.liveEntryPresent, false);
	assert.match(s.error ?? "", /ENOENT/);
});

test("readStash: malformed json reports error, never throws", () => {
	const s = readStash({ readFile: () => "{not json", authPath: AUTH_PATH });
	assert.equal(s.stashPresent, false);
	assert.ok(s.error);
});

test("parseSubcommand: canonical values", () => {
	assert.equal(parseSubcommand("on"), "on");
	assert.equal(parseSubcommand(" OFF "), "off");
	assert.equal(parseSubcommand("status"), "status");
	assert.equal(parseSubcommand("reload"), "reload");
	assert.equal(parseSubcommand("allow"), "allow");
	assert.equal(parseSubcommand("deny z-ai/glm-5.3-flash"), "deny");
	assert.equal(parseSubcommand("stash"), "stash");
	assert.equal(parseSubcommand(""), "status");
	assert.equal(parseSubcommand("bogus"), "help");
});

test("normalizeConfig: defaults, omitted allowlist, explicit empty, trim/dedupe", () => {
	assert.deepEqual(normalizeConfig(undefined), {
		enabled: false,
		allowedModels: ["z-ai/glm-5.3-flash"],
	});
	assert.deepEqual(normalizeConfig({ enabled: true }), {
		enabled: true,
		allowedModels: ["z-ai/glm-5.3-flash"],
	});
	assert.deepEqual(normalizeConfig({ enabled: true, allowedModels: [] }), {
		enabled: true,
		allowedModels: [],
	});
	assert.deepEqual(
		normalizeConfig({
			enabled: false,
			allowedModels: [" z-ai/glm-5.3-flash ", "", "z-ai/glm-5.3", "z-ai/glm-5.3-flash", 12],
		}),
		{ enabled: false, allowedModels: ["z-ai/glm-5.3-flash", "z-ai/glm-5.3"] },
	);
});

test("isProviderOpen: enabled and non-empty allowlist only", () => {
	assert.equal(isProviderOpen({ enabled: false, allowedModels: ["z-ai/glm-5.3-flash"] }), false);
	assert.equal(isProviderOpen({ enabled: true, allowedModels: [] }), false);
	assert.equal(isProviderOpen({ enabled: true, allowedModels: ["z-ai/glm-5.3-flash"] }), true);
});

test("modelAllowed: exact, glob, plus variants, openrouter/ prefix, fail-closed", () => {
	assert.equal(modelAllowed("z-ai/glm-5.3-flash", []), false);
	assert.equal(modelAllowed("z-ai/glm-5.3-flash", ["z-ai/glm-5.3-flash"]), true);
	assert.equal(modelAllowed("z-ai/glm-5.3", ["z-ai/glm-5.3-flash"]), false);
	assert.equal(modelAllowed("z-ai/glm-5.3-flash", ["z-ai/*"]), true);
	assert.equal(modelAllowed("openai/gpt-5", ["z-ai/*"]), false);
	assert.equal(modelAllowed("openrouter/z-ai/glm-5.3-flash", ["z-ai/glm-5.3-flash"]), true);
	assert.equal(modelAllowed("@or:zhipu:fp8:z-ai/glm-5.3-flash", ["z-ai/glm-5.3-flash"]), true);
	assert.equal(modelAllowed("@or:zhipu:z-ai/glm-5.3-flash", ["z-ai/*"]), true);
	assert.equal(modelAllowed("@or:zhipu:fp8:openai/gpt-5", ["z-ai/glm-5.3-flash"]), false);
	assert.equal(isGlobPattern("z-ai/*"), true);
	assert.equal(isGlobPattern("z-ai/glm-5.3-flash"), false);
	assert.deepEqual(catalogIdsFor("@or:zhipu:fp8:z-ai/glm-5.3-flash"), [
		"@or:zhipu:fp8:z-ai/glm-5.3-flash",
		"z-ai/glm-5.3-flash",
	]);
});

test("filterModels and buildAllowedModels: drop others, stub missing exact ids", () => {
	const catalog = [
		model("z-ai/glm-5.3-flash", "GLM 5.3 Flash"),
		model("z-ai/glm-5.3", "GLM 5.3"),
		model("openai/gpt-5", "GPT-5"),
	];
	assert.deepEqual(
		filterModels(catalog, ["z-ai/glm-5.3-flash"]).map((m) => m.id),
		["z-ai/glm-5.3-flash"],
	);
	assert.deepEqual(filterModels(catalog, []), []);

	const fromCatalog = buildAllowedModels(catalog, ["z-ai/glm-5.3-flash"]);
	assert.equal(fromCatalog.length, 1);
	assert.equal(fromCatalog[0]?.id, "z-ai/glm-5.3-flash");
	assert.equal(fromCatalog[0]?.name, "GLM 5.3 Flash");

	const stubbed = buildAllowedModels([], ["z-ai/glm-5.3-flash", "acme/unreleased"]);
	assert.equal(stubbed.length, 2);
	assert.equal(stubbed[0]?.id, "z-ai/glm-5.3-flash");
	assert.equal(stubbed[0]?.name, "Z.ai: GLM 5.3 Flash");
	assert.equal(stubbed[1]?.id, "acme/unreleased");
	assert.equal(stubbed[1]?.name, "acme/unreleased");

	assert.deepEqual(buildAllowedModels(catalog, ["z-ai/*"]).map((m) => m.id), [
		"z-ai/glm-5.3-flash",
		"z-ai/glm-5.3",
	]);
	assert.deepEqual(buildAllowedModels(catalog, []), []);
	assert.equal(fallbackModel("z-ai/glm-5.3-flash").contextWindow, 1_048_576);
});

// Trimmed entries from the live /models?output_modalities=text,decisions list (2026-10-31).
const LIVE_LIST = {
	data: [
		{
			id: "liquid/d1.3-ultra",
			name: "LiquidAI: d1.3-ultra",
			context_length: 32768,
			architecture: { input_modalities: ["text", "image"], output_modalities: ["decisions"] },
			pricing: { prompt: "0.000000042", completion: "0", input_cache_read: "0.000000042" },
			top_provider: { context_length: 32768 },
		},
		{
			id: "typesafe/jev-1.13",
			name: "TypeSafe: Jev 1.13",
			context_length: 262144,
			architecture: { input_modalities: ["text", "image"], output_modalities: ["decisions"] },
			pricing: { prompt: "0.000000042", completion: "0" },
		},
		{
			id: "z-ai/glm-5.3-flash",
			name: "Z.ai: GLM 5.3 Flash",
			context_length: 1048576,
			architecture: { input_modalities: ["text", "image"], output_modalities: ["text"] },
			pricing: { prompt: "0.000000075", completion: "0.00000025" },
		},
	],
};

test("buildAllowedModels: allowed live decision model registers as a classifier; chat and unknown ids do not", () => {
	const decisions = parseDecisionModels(LIVE_LIST);
	assert.deepEqual(decisions.map((m) => m.id), ["liquid/d1.3-ultra", "typesafe/jev-1.13"]);
	const builtinJev = { ...decisions[1]!, name: "Builtin Jev", contextWindow: 64000 };
	const catalog = mergeClassifierCatalog([model("z-ai/glm-5.3-flash")], [builtinJev, ...decisions]);
	const built = buildAllowedModels(catalog, ["liquid/d1.3-ultra", "typesafe/jev-1.13", "z-ai/glm-5.3-flash", "acme/unknown"]);
	const byId = new Map(built.map((m) => [m.id, m]));
	assert.deepEqual(byId.get("liquid/d1.3-ultra"), {
		type: "classifier",
		id: "liquid/d1.3-ultra",
		name: "LiquidAI: d1.3-ultra",
		api: "typesafe-system-one",
		baseUrl: "https://openrouter.ai/api/v1",
		input: ["text"],
		inputLimits: undefined,
		cost: { input: 0.042, output: 0, cacheRead: 0.042, cacheWrite: 0 },
		contextWindow: 32768,
		headers: undefined,
	});
	// Pi's builtin definition wins over the live list.
	assert.equal(byId.get("typesafe/jev-1.13")?.name, "Builtin Jev");
	// A chat model on the list stays chat.
	assert.equal((byId.get("z-ai/glm-5.3-flash") as { type?: string }).type, undefined);
	assert.equal(byId.get("z-ai/glm-5.3-flash")?.api, "openai-completions");
	// An id that is not a decision model gets the chat stub, never a classifier.
	assert.deepEqual(byId.get("acme/unknown"), fallbackModel("acme/unknown"));
	// A decision model that is not allowed is not registered.
	assert.deepEqual(buildAllowedModels(catalog, ["z-ai/glm-5.3-flash"]).map((m) => m.id), ["z-ai/glm-5.3-flash"]);
	assert.deepEqual(buildAllowedModels(catalog, []), []);
});

test("loadConfig/saveConfig round-trip; missing file uses defaults", () => {
	const dir = mkdtempSync(join(tmpdir(), "openrouter-gate-"));
	try {
		const path = join(dir, "config.json");
		assert.deepEqual(loadConfig(path), {
			enabled: false,
			allowedModels: ["z-ai/glm-5.3-flash"],
		});
		saveConfig(path, { enabled: true, allowedModels: ["z-ai/glm-5.3", ""] });
		assert.equal(JSON.parse(readFileSync(path, "utf8")).enabled, true);
		assert.deepEqual(loadConfig(path), { enabled: true, allowedModels: ["z-ai/glm-5.3"] });
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
});

test("describeConfig: on/off and empty allowlist", () => {
	assert.equal(
		describeConfig({ enabled: false, allowedModels: ["z-ai/glm-5.3-flash"] }),
		"OpenRouter OFF; allowlist: z-ai/glm-5.3-flash",
	);
	assert.equal(
		describeConfig({ enabled: true, allowedModels: [] }),
		"OpenRouter ON; allowlist empty (fail-closed)",
	);
});

test("catalogSignature changes when plus expands the source catalog", () => {
	const config = { enabled: true, allowedModels: ["z-ai/glm-5.3-flash"] };
	const stub = catalogSignature(config, [], ["z-ai/glm-5.3-flash"]);
	const afterPlus = catalogSignature(
		config,
		["z-ai/glm-5.3-flash", "openai/gpt-5"],
		["z-ai/glm-5.3-flash"],
	);
	assert.notEqual(stub, afterPlus);
	assert.equal(
		afterPlus,
		catalogSignature(config, ["z-ai/glm-5.3-flash", "openai/gpt-5"], ["z-ai/glm-5.3-flash"]),
	);
});

test("parseCommand: allow/deny ids, globs, openrouter/ prefix", () => {
	assert.deepEqual(parseCommand(""), { kind: "status" });
	assert.deepEqual(parseCommand("allow"), { kind: "allow", id: undefined });
	assert.deepEqual(parseCommand("allow  openrouter/z-ai/glm-5.3-flash"), {
		kind: "allow",
		id: "z-ai/glm-5.3-flash",
	});
	assert.deepEqual(parseCommand("deny z-ai/*"), { kind: "deny", id: "z-ai/*" });
	assert.deepEqual(parseCommand("stash"), { kind: "stash", key: undefined });
	assert.deepEqual(parseCommand("stash  sk-or-v1-abc"), { kind: "stash", key: "sk-or-v1-abc" });
	assert.equal(normalizeAllowId("openrouter/z-ai/glm-5.3-flash"), "z-ai/glm-5.3-flash");
});

test("parseModelsResponse and merge skip plus variants and nameless junk", () => {
	assert.deepEqual(
		parseModelsResponse({
			data: [
				{ id: "z-ai/glm-5.3-flash", name: "Z.ai: GLM 5.3 Flash" },
				{ id: "@or:zhipu:fp8:z-ai/glm-5.3-flash", name: "variant" },
				{ id: "no-slash" },
				{ id: "z-ai/glm-5.3-flash", name: "dup" },
				{ name: "missing id" },
			],
		}),
		[{ id: "z-ai/glm-5.3-flash", name: "Z.ai: GLM 5.3 Flash" }],
	);
	assert.deepEqual(
		mergePickerModels(
			[{ id: "openai/gpt-5", name: "GPT-5" }],
			[{ id: "z-ai/glm-5.3-flash", name: "GLM" }, { id: "@or:x:openai/gpt-5", name: "x" }],
		).map((m) => m.id),
		["openai/gpt-5", "z-ai/glm-5.3-flash"],
	);
});

test("add/remove allowlist entries; glob-covered models stay out of the picker", () => {
	assert.deepEqual(addAllowedModel([], "openrouter/z-ai/glm-5.3-flash"), {
		allowed: ["z-ai/glm-5.3-flash"],
		added: true,
	});
	assert.equal(addAllowedModel(["z-ai/glm-5.3-flash"], "z-ai/glm-5.3-flash").added, false);
	assert.deepEqual(removeAllowedModel(["z-ai/glm-5.3-flash", "openai/gpt-5"], "z-ai/glm-5.3-flash"), {
		allowed: ["openai/gpt-5"],
		removed: true,
	});
	assert.equal(removeAllowedModel(["z-ai/*"], "z-ai/glm-5.3-flash").removed, false);
	assert.deepEqual(
		pickerItemsExcluding(
			[
				{ id: "z-ai/glm-5.3-flash", name: "flash" },
				{ id: "openai/gpt-5", name: "gpt" },
			],
			["z-ai/*"],
		).map((m) => m.id),
		["openai/gpt-5"],
	);
});

test("commandCompletions: subcommands, allow catalog, typed glob, deny allowlist", () => {
	const catalog = [
		{ id: "z-ai/glm-5.3-flash", name: "Z.ai: GLM 5.3 Flash" },
		{ id: "openai/gpt-5", name: "GPT-5" },
	];
	assert.deepEqual(
		commandCompletions("a", catalog, []).map((item) => item.value),
		["allow "],
	);
	assert.deepEqual(
		commandCompletions("allow ", catalog, ["z-ai/glm-5.3-flash"]).map((item) => item.value),
		["allow openai/gpt-5"],
	);
	const glob = commandCompletions("allow z-ai/*", catalog, []);
	assert.equal(glob[0]?.value, "allow z-ai/*");
	assert.equal(glob[0]?.description, "glob pattern");
	assert.deepEqual(
		commandCompletions("deny ", catalog, ["z-ai/glm-5.3-flash", "openai/gpt-5"]).map((item) => item.label),
		["openai/gpt-5", "z-ai/glm-5.3-flash"],
	);
	assert.deepEqual(
		commandCompletions("stas", catalog, []).map((item) => item.value),
		["stash"],
	);
});

test("rankPickerModels: empty query sorts; tokens match id fragments", () => {
	const ranked = rankPickerModels(
		[
			{ id: "openai/gpt-5", name: "GPT-5" },
			{ id: "z-ai/glm-5.3-flash", name: "Z.ai: GLM 5.3 Flash" },
		],
		"glm flash",
	);
	assert.equal(ranked[0]?.id, "z-ai/glm-5.3-flash");
	assert.deepEqual(
		rankPickerModels(
			[
				{ id: "z-ai/glm-5.3-flash", name: "flash" },
				{ id: "openai/gpt-5", name: "gpt" },
			],
			"",
		).map((m) => m.id),
		["openai/gpt-5", "z-ai/glm-5.3-flash"],
	);
});

test("fetchOpenRouterModels: caches, skips plus variants, throws on HTTP error", async () => {
	resetPickerCache();
	let calls = 0;
	const fetchOk = (async () => {
		calls += 1;
		return {
			ok: true,
			status: 200,
			statusText: "OK",
			json: async () => ({
				data: [
					{ id: "z-ai/glm-5.3-flash", name: "GLM" },
					{ id: "@or:zhipu:fp8:z-ai/glm-5.3-flash", name: "variant" },
				],
			}),
		};
	}) as typeof fetch;
	rememberPickerModels([{ id: "openai/gpt-5", name: "GPT-5" }]);
	const first = await fetchOpenRouterModels({ fetch: fetchOk, now: () => 1_000 });
	assert.deepEqual(
		first.map((m) => m.id),
		["openai/gpt-5", "z-ai/glm-5.3-flash"],
	);
	await fetchOpenRouterModels({ fetch: fetchOk, now: () => 2_000 });
	assert.equal(calls, 1);
	assert.deepEqual(
		getCachedPickerModels().map((m) => m.id),
		["openai/gpt-5", "z-ai/glm-5.3-flash"],
	);

	resetPickerCache();
	let url = "";
	const fetchLive = (async (input: string) => {
		url = input;
		return { ok: true, status: 200, statusText: "OK", json: async () => LIVE_LIST };
	}) as unknown as typeof fetch;
	await fetchOpenRouterModels({ fetch: fetchLive, now: () => 1 });
	assert.match(url, /\/models\?output_modalities=text,decisions$/);
	assert.deepEqual(getCachedDecisionModels().map((m) => m.id), ["liquid/d1.3-ultra", "typesafe/jev-1.13"]);
	assert.ok(getCachedPickerModels().some((m) => m.id === "liquid/d1.3-ultra"));

	resetPickerCache();
	assert.deepEqual(getCachedDecisionModels(), []);
	const fetchFail = (async () => ({ ok: false, status: 502, statusText: "Bad Gateway" })) as typeof fetch;
	await assert.rejects(() => fetchOpenRouterModels({ fetch: fetchFail, now: () => 1 }), /502/);
});

test("writeStash: creates file, preserves other keys, drops live openrouter, mode 0600", () => {
	const dir = mkdtempSync(join(tmpdir(), "openrouter-stash-"));
	try {
		const authPath = join(dir, "auth.json");
		assert.equal(writeStash("sk-or-v1-new", { authPath }).ok, true);
		assert.deepEqual(JSON.parse(readFileSync(authPath, "utf8")), {
			"openrouter-stashed": { type: "api_key", key: "sk-or-v1-new" },
		});

		writeFileSync(
			authPath,
			JSON.stringify({
				anthropic: { type: "oauth", access: "a", refresh: "r", expires: 1 },
				openrouter: { type: "api_key", key: "sk-or-v1-live" },
			}),
		);
		assert.equal(writeStash("sk-or-v1-stashed", { authPath }).ok, true);
		const json = JSON.parse(readFileSync(authPath, "utf8"));
		assert.equal(json.openrouter, undefined);
		assert.deepEqual(json["openrouter-stashed"], { type: "api_key", key: "sk-or-v1-stashed" });
		assert.deepEqual(json.anthropic, { type: "oauth", access: "a", refresh: "r", expires: 1 });
		assert.equal(statSync(authPath).mode & 0o777, 0o600);
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
});

test("writeStash: empty key and malformed json refuse to write", () => {
	const dir = mkdtempSync(join(tmpdir(), "openrouter-stash-"));
	try {
		const authPath = join(dir, "auth.json");
		assert.equal(writeStash("   ", { authPath }).ok, false);
		writeFileSync(authPath, "{not json");
		const result = writeStash("sk-or-v1-x", { authPath });
		assert.equal(result.ok, false);
		assert.equal(readFileSync(authPath, "utf8"), "{not json");
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
});

test("getOpenRouterModels: calls getAll bound so this.runtime exists", () => {
	const ctx = {
		modelRegistry: {
			runtime: {
				getModels: () => [{ id: "z-ai/glm-5.3-flash", provider: "openrouter", name: "flash" }],
			},
			getAll() {
				return [...this.runtime.getModels()];
			},
		},
	};
	const models = getOpenRouterModels(ctx);
	assert.equal(models.length, 1);
	assert.equal(models[0]?.id, "z-ai/glm-5.3-flash");
});

test("getOpenRouterModels: missing registry or throwing getAll never throws", () => {
	assert.deepEqual(getOpenRouterModels({}), []);
	assert.deepEqual(getOpenRouterModels(undefined), []);
	assert.deepEqual(
		getOpenRouterModels({
			modelRegistry: {
				getAll() {
					throw new Error("boom");
				},
			},
			}),
		[],
	);
});

test("formatStatus: reports toggle, stash, catalog", () => {
	const hidden = formatStatus({
		config: normalizeConfig({ enabled: false, allowedModels: ["z-ai/glm-5.3-flash"] }),
		configPath: "/tmp/config.json",
		keyInjected: false,
		stash: { stashPresent: false, liveEntryPresent: false },
		catalogCount: 0,
	});
	assert.match(hidden, /OpenRouter OFF/);
	assert.match(hidden, /stash: MISSING/);
	assert.match(hidden, /catalog: hidden/);
	assert.match(hidden, /config: \/tmp\/config.json/);

	const open = formatStatus({
		config: normalizeConfig({ enabled: true, allowedModels: ["z-ai/glm-5.3-flash"] }),
		configPath: "/tmp/config.json",
		keyInjected: true,
		stash: { stashPresent: true, liveEntryPresent: true, key: "sk" },
		catalogCount: 1,
	});
	assert.match(open, /OpenRouter ON/);
	assert.match(open, /runtime key: injected/);
	assert.match(open, /catalog: 1 OpenRouter/);
	assert.match(open, /live "openrouter" entry/);
});

test("reply: notifies TUI; ignores empty and missing notify", () => {
	const calls: Array<[string, string | undefined]> = [];
	reply({ ui: { notify: (message, type) => calls.push([message, type]) } }, "hello");
	reply({ ui: { notify: (message, type) => calls.push([message, type]) } }, "⚠ bad");
	reply({ ui: {} }, "nope");
	reply({ ui: { notify: (message, type) => calls.push([message, type]) } }, undefined);
	assert.deepEqual(calls, [
		["hello", "info"],
		["⚠ bad", "warning"],
	]);
});

const nativeFixture = {
 type: "classifier" as const, id: "~typesafe/jev-latest", name: "Native",
 api: "typesafe-system-one", baseUrl: "https://fixture.invalid/v1", input: ["text"] as Array<"text">,
 inputLimits: { text: 123 }, cost: { input: 0.042, output: 0, cacheRead: 0, cacheWrite: 0, tier: 7 }, contextWindow: 32000,
};
test("native conversion preserves metadata without chat defaults", () => {
 assert.deepEqual(toProviderModelConfig(nativeFixture), { ...nativeFixture, headers: undefined });
 assert.equal("maxTokens" in toProviderModelConfig(nativeFixture), false);
 assert.equal("reasoning" in toProviderModelConfig(nativeFixture), false);
});
test("native merge restores builtin over chat, current classifier wins", () => {
 const chat = model(nativeFixture.id);
 const builtin = nativeFixture;
 assert.equal(mergeClassifierCatalog([chat], [builtin])[0], builtin);
 const current = { ...builtin, contextWindow: 99, api: "other-native" };
 assert.equal(mergeClassifierCatalog([current], [builtin])[0], current);
 assert.equal(mergeClassifierCatalog([chat], [])[0], chat);
});
test("native exact/glob filtering and empty/off remain fail closed", () => {
 for (const pattern of [nativeFixture.id, "~typesafe/*"]) {
  assert.equal(buildAllowedModels([nativeFixture], [pattern])[0].type, "classifier");
 }
 assert.deepEqual(buildAllowedModels([nativeFixture], []), []);
 assert.equal(isProviderOpen({ enabled: false, allowedModels: [nativeFixture.id] }), false);
 assert.equal(buildAllowedModels([nativeFixture], ["chat-missing"])[0].type, undefined);
});
test("signature observes same-id type and native metadata refresh", () => {
 const config = { enabled: true, allowedModels: [nativeFixture.id] };
 const sig = catalogSignature(config, [nativeFixture], [toProviderModelConfig(nativeFixture)]);
 for (const changed of [{ ...nativeFixture, contextWindow: 10 }, { ...nativeFixture, api: "changed" }, model(nativeFixture.id)]) {
  assert.notEqual(catalogSignature(config, [changed], [toProviderModelConfig(changed)]), sig);
 }
});
test("typed registry discovery includes classifiers bound to current registry", () => {
 const ctx = { modelRegistry: { getAll() { return []; }, getModelsOfType(type: string, provider: string) {
  assert.equal(type, "classifier"); assert.equal(provider, "openrouter");
  return [{ ...nativeFixture, provider }];
 } } };
 assert.equal(getOpenRouterModels(ctx)[0].type, "classifier");
});

 test("only known legacy plus auth reference is normalized", () => {
 assert.equal(compatibleApiKeyReference("OPENROUTER_API_KEY"), "$OPENROUTER_API_KEY");
 for (const value of [undefined, "literal-key", "$OPENROUTER_API_KEY", "${OPENROUTER_API_KEY}", "OTHER_KEY", ""]) assert.equal(compatibleApiKeyReference(value), undefined);
 });
