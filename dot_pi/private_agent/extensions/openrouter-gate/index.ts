/**
 * openrouter-gate — pi extension: OpenRouter default-OFF, with a persistent
 * on/off toggle and a fail-closed per-model allowlist.
 *
 * Auth still uses absence: `/openrouter stash` writes the API key to auth.json
 * as "openrouter-stashed" (invisible to the registry), adopting a live
 * "openrouter" entry if one exists. `/openrouter on` injects it as a runtime
 * it as a runtime credential + OPENROUTER_API_KEY for subagents. The enabled
 * flag is persisted in this extension's config.json so new sessions stay on
 * until `/openrouter off`.
 *
 * Catalog: pi-openrouter-plus (and the builtin provider) dump the live
 * OpenRouter list. This extension re-registers only allowlisted models via
 * `pi.registerProvider("openrouter", { models })`, which merges over plus's
 * stream/headers. Empty allowlist or enabled=false registers zero models.
 * `/openrouter allow` and `/openrouter deny` edit the allowlist from a
 * searchable picker (live OpenRouter /models, no key required).
 *
 * Plus load-order: packages load after ~/.pi/agent/extensions, and plus
 * re-syncs on session_start *after* this handler. Re-filter on
 * resources_discover, before_agent_start, and model_select, and once the
 * session_start fetch of the live list finishes.
 *
 * Hindsight rerank/embedding is unaffected: its OpenRouter key lives
 * server-side on hindsight-api, not in pi's auth.json.
 */
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import {
	type CatalogModel,
	type ClassifierCatalogModel,
	type TypedCatalogModel,
	mergeClassifierCatalog,
	toProviderModelConfig,
	type OpenRouterGateConfig,
	buildAllowedModels,
	describeConfig,
	isProviderOpen,
	loadConfig,
	saveConfig,
} from "./config.ts";
import {
	type PickerModel,
	addAllowedModel,
	commandCompletions,
	fetchOpenRouterModels,
	getCachedDecisionModels,
	getCachedPickerModels,
	parseCommand,
	pickerItemsExcluding,
	rememberPickerModels,
	removeAllowedModel,
} from "./catalog.ts";

const PROVIDER = "openrouter";
const STASH_ID = "openrouter-stashed";
const ENV_VAR = "OPENROUTER_API_KEY";

export function defaultAuthPath(): string {
	return path.join(os.homedir(), ".pi", "agent", "auth.json");
}

export function defaultConfigPath(): string {
	return path.join(path.dirname(fileURLToPath(import.meta.url)), "config.json");
}

export interface StashState {
	/** API key from the stash entry, when present and well-formed. */
	key?: string;
	/** true ⇒ "openrouter-stashed" entry exists in auth.json. */
	stashPresent: boolean;
	/** true ⇒ a LIVE "openrouter" entry exists ⇒ gate is bypassed. */
	liveEntryPresent: boolean;
	/** API key from a live "openrouter" entry, when present and well-formed. */
	liveKey?: string;
	/** Read/parse failure detail, if any. */
	error?: string;
}

/** Pure read of auth.json stash + live-entry state. Never throws. */
export function readStash(
	deps: { readFile?: (p: string) => string; authPath?: string } = {},
): StashState {
	const readFile = deps.readFile ?? ((p) => fs.readFileSync(p, "utf-8"));
	const authPath = deps.authPath ?? defaultAuthPath();
	try {
		const json = JSON.parse(readFile(authPath)) as Record<string, unknown>;
		const liveEntryPresent = Object.hasOwn(json, PROVIDER);
		const live = json[PROVIDER] as { key?: unknown } | undefined;
		const liveKey = typeof live?.key === "string" && live.key.length > 0 ? live.key : undefined;
		const entry = json[STASH_ID] as { key?: unknown } | undefined;
		const stashPresent = entry !== undefined;
		const key = typeof entry?.key === "string" && entry.key.length > 0 ? entry.key : undefined;
		return { key, stashPresent, liveEntryPresent, liveKey };
	} catch (e) {
		return {
			stashPresent: false,
			liveEntryPresent: false,
			error: e instanceof Error ? e.message : String(e),
		};
	}
}

export type Subcommand = "on" | "off" | "status" | "reload" | "help" | "allow" | "deny" | "stash";

function usableApiKey(value: unknown): string | undefined {
	return typeof value === "string" && value.trim().length > 0 ? value.trim() : undefined;
}

/** Merge `openrouter-stashed` into auth.json and drop a live `openrouter` entry. Never throws. */
export function writeStash(
	key: string,
	deps: {
		readFile?: (p: string) => string;
		writeFile?: (p: string, data: string, opts?: { mode?: number }) => void;
		rename?: (from: string, to: string) => void;
		chmod?: (p: string, mode: number) => void;
		authPath?: string;
	} = {},
): { ok: true } | { ok: false; error: string } {
	const trimmed = usableApiKey(key);
	if (!trimmed) return { ok: false, error: "API key is empty." };
	const authPath = deps.authPath ?? defaultAuthPath();
	const readFile = deps.readFile ?? ((p) => fs.readFileSync(p, "utf-8"));
	const writeFile =
		deps.writeFile ?? ((p, data, opts) => fs.writeFileSync(p, data, { encoding: "utf-8", ...opts }));
	const rename = deps.rename ?? ((from, to) => fs.renameSync(from, to));
	const chmod = deps.chmod ?? ((p, mode) => fs.chmodSync(p, mode));
	let json: Record<string, unknown> = {};
	try {
		const parsed = JSON.parse(readFile(authPath)) as unknown;
		if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
			return { ok: false, error: "auth.json is not a JSON object; refusing to overwrite." };
		}
		json = { ...(parsed as Record<string, unknown>) };
	} catch (e) {
		const code = (e as NodeJS.ErrnoException).code;
		if (code !== "ENOENT") {
			return { ok: false, error: e instanceof Error ? e.message : String(e) };
		}
	}
	json[STASH_ID] = { type: "api_key", key: trimmed };
	delete json[PROVIDER];
	const temporaryPath = `${authPath}.${process.pid}.tmp`;
	try {
		writeFile(temporaryPath, `${JSON.stringify(json, null, 2)}\n`, { mode: 0o600 });
		rename(temporaryPath, authPath);
		chmod(authPath, 0o600);
		return { ok: true };
	} catch (e) {
		return { ok: false, error: e instanceof Error ? e.message : String(e) };
	}
}

/** Parse the /openrouter argument string. Unknown/empty ⇒ help/status. */
export function parseSubcommand(args: string): Subcommand {
	return parseCommand(args).kind;
}

interface RuntimeLike {
	setRuntimeApiKey: (providerId: string, apiKey: string, opts?: unknown) => Promise<void>;
	removeRuntimeApiKey: (providerId: string) => Promise<void>;
}

/**
 * Reach the ModelRuntime behind the extension-facing ModelRegistry facade.
 * `runtime` is a public field on the facade but not part of the documented
 * extension surface — validate shape and fail soft if pi internals change.
 */
function getRuntime(ctx: unknown): RuntimeLike | undefined {
	const rt = (ctx as { modelRegistry?: { runtime?: unknown } })?.modelRegistry?.runtime as
		| Partial<RuntimeLike>
		| undefined;
	if (
		rt &&
		typeof rt.setRuntimeApiKey === "function" &&
		typeof rt.removeRuntimeApiKey === "function"
	) {
		return rt as RuntimeLike;
	}
	return undefined;
}

export function getOpenRouterModels(ctx: unknown): TypedCatalogModel[] {
	const registry = (ctx as { modelRegistry?: { getAll?: () => unknown; getModelsOfType?: (type: string, provider: string) => unknown } })?.modelRegistry;
	if (typeof registry?.getAll !== "function") return [];
	try {
		const chats = registry.getAll();
		const classifiers = registry.getModelsOfType?.("classifier", PROVIDER) ?? [];
		const all = Array.isArray(chats) && Array.isArray(classifiers) ? [...chats, ...classifiers] : chats;
		if (!Array.isArray(all)) return [];
		const models: TypedCatalogModel[] = [];
		for (const entry of all) {
			if (!entry || typeof entry !== "object") continue;
			const model = entry as Partial<CatalogModel> & { provider?: unknown };
			if (model.provider !== PROVIDER || typeof model.id !== "string" || model.id.length === 0) continue;
			models.push(model as TypedCatalogModel);
		}
		return models;
	} catch {
		return [];
	}
}

export function catalogSignature(
	config: OpenRouterGateConfig,
	catalogIds: readonly unknown[],
	registeredIds: readonly unknown[],
): string {
	return `${config.enabled}\0${config.allowedModels.join("\n")}\0${JSON.stringify(catalogIds)}\0${JSON.stringify(registeredIds)}`;
}

const MISSING_STASH_WARNING =
	`⚠ No "${STASH_ID}" entry in auth.json — cannot enable OpenRouter. ` +
	`Run /openrouter stash to prompt for a key (or adopt a live "openrouter" entry). ` +
	`If a stash was there before, pi may have rewritten auth.json (login/logout) and dropped the unknown key.`;

const LIVE_ENTRY_WARNING =
	`⚠ A live "${PROVIDER}" entry exists in auth.json — auth is always-on for every session ` +
	`and subagent. Rename it to "${STASH_ID}" to restore default-off. The allowlist still applies.`;

const EMPTY_ALLOWLIST_WARNING =
	"⚠ OpenRouter allowlist is empty — fail-closed. Add model ids to this extension's config.json.";

/** Pi drops command-handler return values; this is the documented print path. */
export function reply(
	ctx: { ui?: { notify?: (message: string, type?: "info" | "warning" | "error") => void } },
	message: string | undefined,
): void {
	if (!message) return;
	if (typeof ctx.ui?.notify !== "function") return;
	ctx.ui.notify(message, message.includes("⚠") ? "warning" : "info");
}

export function formatStatus(opts: {
	config: OpenRouterGateConfig;
	configPath: string;
	keyInjected: boolean;
	stash: StashState;
	catalogCount: number;
}): string {
	const lines = [
		describeConfig(opts.config),
		opts.keyInjected
			? `runtime key: injected (subagents inherit ${ENV_VAR})`
			: "runtime key: not injected",
		opts.stash.stashPresent
			? `stash: "${STASH_ID}" present in auth.json${opts.stash.key ? "" : " but has no usable key"}`
			: `stash: MISSING — ${MISSING_STASH_WARNING}`,
		`config: ${opts.configPath}`,
		isProviderOpen(opts.config)
			? `catalog: ${opts.catalogCount} OpenRouter model(s) currently registered`
			: "catalog: hidden (provider closed or allowlist empty)",
	];
	if (opts.stash.liveEntryPresent) lines.push(LIVE_ENTRY_WARNING);
	if (opts.stash.error) lines.push(`auth.json read error: ${opts.stash.error}`);
	if (opts.config.enabled && opts.config.allowedModels.length === 0) lines.push(EMPTY_ALLOWLIST_WARNING);
	return lines.join("\n");
}

/** Only plus's known legacy environment reference needs syntax compatibility. */
export function compatibleApiKeyReference(value: unknown): string | undefined {
	return value === ENV_VAR ? `$${ENV_VAR}` : undefined;
}

export default async function (pi: ExtensionAPI): Promise<void> {
	const { getBuiltinClassifierModels } = await import("@earendil-works/pi-ai/providers/all");
	const builtinClassifiers = getBuiltinClassifierModels(PROVIDER) as ClassifierCatalogModel[];
	const configPath = defaultConfigPath();
	let config = loadConfig(configPath);
	let keyInjected = false;
	let lastCatalogSignature = "";

	function applyCatalog(ctx: unknown): void {
		try {
			const current = getOpenRouterModels(ctx);
			// Pi's builtin classifier definitions win; the live decision list fills in the rest.
			const catalog = mergeClassifierCatalog(current, [...builtinClassifiers, ...getCachedDecisionModels()]);
			rememberPickerModels(catalog.filter((model): model is CatalogModel => model.type !== "classifier"));
			const models = isProviderOpen(config) ? buildAllowedModels(catalog, config.allowedModels) : [];
			const signature = catalogSignature(
				config,
				current,
				models,
			);
			if (
				signature === lastCatalogSignature &&
				JSON.stringify(current.map(toProviderModelConfig)) === JSON.stringify(models)
			) return;
			const registry = (ctx as { modelRegistry?: { getRegisteredProviderConfig?: (id: string) => { apiKey?: unknown } | undefined } })?.modelRegistry;
			const apiKey = compatibleApiKeyReference(registry?.getRegisteredProviderConfig?.(PROVIDER)?.apiKey);
			pi.registerProvider(PROVIDER, { models, ...(apiKey ? { apiKey } : {}) });
			lastCatalogSignature = signature;
		} catch {
			// Never break a turn.
		}
	}

	async function syncKey(ctx: unknown): Promise<string | undefined> {
		const runtime = getRuntime(ctx);
		if (!runtime) {
			return (
				"⚠ pi internals changed: ctx.modelRegistry.runtime.setRuntimeApiKey/removeRuntimeApiKey " +
				"not found. openrouter-gate needs updating for this pi version."
			);
		}
		const stash = readStash();
		const wantKey = isProviderOpen(config) && Boolean(stash.key);
		if (wantKey && stash.key) {
			if (!keyInjected) {
				try {
					await runtime.setRuntimeApiKey(PROVIDER, stash.key, { allowNetwork: true });
				} catch (e) {
					return `⚠ setRuntimeApiKey failed: ${e instanceof Error ? e.message : String(e)}`;
				}
				process.env[ENV_VAR] = stash.key;
				keyInjected = true;
			}
			return undefined;
		}
		if (keyInjected) {
			try {
				await runtime.removeRuntimeApiKey(PROVIDER);
			} catch (e) {
				return `⚠ removeRuntimeApiKey failed: ${e instanceof Error ? e.message : String(e)}`;
			}
			delete process.env[ENV_VAR];
			keyInjected = false;
		}
		return undefined;
	}

	function persist(next: OpenRouterGateConfig): void {
		config = next;
		lastCatalogSignature = "";
		saveConfig(configPath, config);
	}

	async function pickModel(
		ctx: { hasUI?: boolean; ui?: { custom?: Function } },
		title: string,
		models: readonly PickerModel[],
	): Promise<string | undefined> {
		if (!ctx.hasUI || typeof ctx.ui?.custom !== "function" || models.length === 0) return undefined;
		const { createModelPicker } = await import("./picker.ts");
		const result = await ctx.ui.custom(
			(tui: any, theme: any, keybindings: any, done: (value: string | null) => void) =>
				createModelPicker(tui, theme, keybindings, done, models, title),
			{
				overlay: true,
				overlayOptions: {
					width: "80%",
					maxHeight: "70%",
					row: "14%",
					col: "50%",
					minWidth: 60,
				},
			},
		);
		return result || undefined;
	}

	async function ensurePickerCatalog(ctx: unknown): Promise<PickerModel[]> {
		rememberPickerModels(getOpenRouterModels(ctx));
		try {
			await fetchOpenRouterModels();
		} catch {
			// Fall back to whatever we've already seen in the registry.
		}
		return getCachedPickerModels();
	}

	/** Without the live list, an allowed decision model would register as a chat stub. */
	async function ensureDecisionModels(): Promise<void> {
		if (!isProviderOpen(config) || getCachedDecisionModels().length > 0) return;
		await fetchOpenRouterModels().catch(() => {
			// Registry snapshot and chat stubs still apply.
		});
	}

	async function applyGate(ctx: unknown): Promise<string | undefined> {
		const keyError = await syncKey(ctx);
		await ensureDecisionModels();
		applyCatalog(ctx);
		return keyError;
	}

	pi.on("session_start", async (_event: unknown, ctx: any) => {
		try {
			config = loadConfig(configPath);
			lastCatalogSignature = "";
			if (ctx?.hasUI && readStash().liveEntryPresent) ctx.ui.notify(LIVE_ENTRY_WARNING, "warning");
			await syncKey(ctx);
			applyCatalog(ctx);
			// Decision models Pi does not ship arrive with this list; apply it as soon as it lands.
			void fetchOpenRouterModels()
				.then(() => applyCatalog(ctx))
				.catch(() => {
					// Completions still work from the registry snapshot.
				});
		} catch {
			// Never break a turn.
		}
	});

	pi.on("resources_discover", async (_event: unknown, ctx: any) => {
		try {
			applyCatalog(ctx);
		} catch {
			// Never break a turn.
		}
	});

	pi.on("before_agent_start", async (_event: unknown, ctx: any) => {
		try {
			await ensureDecisionModels();
			applyCatalog(ctx);
		} catch {
			// Never break a turn.
		}
	});

	pi.on("model_select", async (_event: unknown, ctx: any) => {
		try {
			applyCatalog(ctx);
		} catch {
			// Never break a turn.
		}
	});

	pi.registerCommand("openrouter", {
		description: "OpenRouter gate: /openrouter on | off | status | reload | allow | deny | stash",
		getArgumentCompletions: (prefix: string) =>
			commandCompletions(prefix, getCachedPickerModels(), config.allowedModels),
		handler: async (args: string, ctx: any) => {
			try {
				const cmd = parseCommand(args);
				const stash = readStash();
				const usage = "Usage: /openrouter on | off | status | reload | allow [id|glob] | deny [id] | stash";

				if (cmd.kind === "help") {
					reply(ctx, usage);
					return;
				}

				if (cmd.kind === "status") {
					config = loadConfig(configPath);
					reply(
						ctx,
						formatStatus({
							config,
							configPath,
							keyInjected,
							stash,
							catalogCount: getOpenRouterModels(ctx).length,
						}),
					);
					return;
				}

				if (cmd.kind === "reload") {
					config = loadConfig(configPath);
					lastCatalogSignature = "";
					const keyError = await applyGate(ctx);
					reply(
						ctx,
						keyError
							? `${describeConfig(config)}\n${keyError}`
							: `${describeConfig(config)}; reloaded from ${configPath}`,
					);
					return;
				}

				if (cmd.kind === "allow") {
					let id = cmd.id;
					if (!id) {
						const catalog = await ensurePickerCatalog(ctx);
						const choices = pickerItemsExcluding(catalog, config.allowedModels);
						id = await pickModel(ctx, "Allow OpenRouter model", choices);
						if (!id && ctx.hasUI && typeof ctx.ui?.input === "function" && choices.length === 0) {
							id = (await ctx.ui.input("OpenRouter model id or glob", "z-ai/glm-5.3-flash"))?.trim();
						}
					}
					if (!id) {
						if (!ctx.hasUI) reply(ctx, `${usage}\nPass a model id, or run this in the TUI to pick one.`);
						return;
					}
					const result = addAllowedModel(config.allowedModels, id);
					if (!result.added) {
						reply(ctx, `${id} is already on the allowlist.\n${describeConfig(config)}`);
						return;
					}
					persist({ ...config, allowedModels: result.allowed });
					const keyError = await applyGate(ctx);
					const extra = keyError ? `\n${keyError}` : "";
					reply(ctx, `+ allowed ${id}. ${describeConfig(config)}${extra}`);
					return;
				}

				if (cmd.kind === "deny") {
					let id = cmd.id;
					if (!id) {
						if (config.allowedModels.length === 0) {
							reply(ctx, `Allowlist already empty.\n${describeConfig(config)}`);
							return;
						}
						id = await pickModel(
							ctx,
							"Remove from OpenRouter allowlist",
							config.allowedModels.map((entry) => ({ id: entry, name: entry })),
						);
					}
					if (!id) {
						if (!ctx.hasUI) reply(ctx, `${usage}\nPass an allowlist entry, or run this in the TUI to pick one.`);
						return;
					}
					const result = removeAllowedModel(config.allowedModels, id);
					if (!result.removed) {
						reply(ctx, `${id} is not on the allowlist.\n${describeConfig(config)}`);
						return;
					}
					persist({ ...config, allowedModels: result.allowed });
					const keyError = await applyGate(ctx);
					const extra = [
						config.enabled && config.allowedModels.length === 0 ? EMPTY_ALLOWLIST_WARNING : "",
						keyError ?? "",
					].filter(Boolean);
					reply(
						ctx,
						`- removed ${id}. ${describeConfig(config)}${extra.length ? `\n${extra.join("\n")}` : ""}`,
					);
					return;
				}

				if (cmd.kind === "stash") {
					let key = usableApiKey(cmd.key);
					let adoptedLive = false;
					if (!key && stash.liveKey) {
						key = stash.liveKey;
						adoptedLive = true;
					}
					if (!key && ctx.hasUI && typeof ctx.ui?.input === "function") {
						key = usableApiKey(
							await ctx.ui.input(
								"OpenRouter API key (saved as openrouter-stashed)",
								"sk-or-v1-...",
							),
						);
					}
					if (!key) {
						if (!ctx.hasUI) {
							reply(
								ctx,
								`${usage}\nIn the TUI this prompts for a key. A live "openrouter" entry is adopted automatically.`,
							);
						}
						return;
					}
					const written = writeStash(key);
					if (!written.ok) {
						reply(ctx, `⚠ Could not write auth.json: ${written.error}`);
						return;
					}
					const keyError = await applyGate(ctx);
					const summary = adoptedLive
						? `Stashed the live "${PROVIDER}" key as "${STASH_ID}" and removed the live entry.`
						: `Stashed OpenRouter key as "${STASH_ID}".`;
					const next =
						keyError ??
						(config.enabled
							? isProviderOpen(config)
								? "Runtime key re-applied."
								: EMPTY_ALLOWLIST_WARNING
							: "Run /openrouter on to enable.");
					reply(ctx, `${summary} ${describeConfig(config)} ${next}`);
					return;
				}

				const runtimeErrorProbe = getRuntime(ctx);
				if (!runtimeErrorProbe) {
					reply(
						ctx,
						"⚠ pi internals changed: ctx.modelRegistry.runtime.setRuntimeApiKey/removeRuntimeApiKey " +
							"not found. openrouter-gate needs updating for this pi version.",
					);
					return;
				}

				if (cmd.kind === "on") {
					persist({ ...config, enabled: true });
					if (config.allowedModels.length === 0) {
						await applyGate(ctx);
						reply(ctx, `${describeConfig(config)}\n${EMPTY_ALLOWLIST_WARNING}`);
						return;
					}
					if (!stash.key) {
						await applyGate(ctx);
						reply(ctx, MISSING_STASH_WARNING);
						return;
					}
					const keyError = await applyGate(ctx);
					if (keyError) {
						reply(ctx, keyError);
						return;
					}
					const extra = stash.liveEntryPresent ? `\n${LIVE_ENTRY_WARNING}` : "";
					reply(
						ctx,
						`◉ OpenRouter enabled (persisted). ${describeConfig(config)}. ` +
							`Subagents spawned from here inherit ${ENV_VAR}.` +
							extra,
					);
					return;
				}

				if (!config.enabled && !keyInjected && !stash.liveEntryPresent) {
					reply(ctx, `${describeConfig(config)}\nOpenRouter already disabled.`);
					return;
				}
				persist({ ...config, enabled: false });
				const keyError = await applyGate(ctx);
				if (keyError) {
					reply(ctx, keyError);
					return;
				}
				reply(
					ctx,
					stash.liveEntryPresent
						? `○ OpenRouter disabled (persisted). Catalog hidden — but ${LIVE_ENTRY_WARNING}`
						: `○ OpenRouter disabled (persisted). ${describeConfig(config)}`,
				);
			} catch (e) {
				reply(ctx, `⚠ /openrouter failed: ${e instanceof Error ? e.message : String(e)}`);
			}
		},
	});
}
