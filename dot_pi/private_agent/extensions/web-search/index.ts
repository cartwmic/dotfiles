/**
 * Web Search + Web Fetch — pi extension
 *
 *   web_search  → configurable backend via /web-search or config.json:
 *                 Anthropic web_search_20250305 (default) or Codex Responses
 *                 `web_search`. Session model is independent of the search
 *                 backend. Codex has no named fetch twin.
 *
 *   web_fetch   → Anthropic web_fetch_20250910. Listed only when Anthropic is
 *                 the configured search provider; omitted for Codex because
 *                 Codex has no named fetch twin.
 *
 * Adapted from @oh-my-pi/anthropic-websearch (MIT, github.com/can1357/oh-my-pi).
 *
 * Search backend is configurable (Anthropic Messages or Codex Responses).
 * The Anthropic-only `web_fetch` tool is hidden while Codex is selected.
 *
 * Anthropic auth resolution (first match wins):
 *   1. ANTHROPIC_SEARCH_API_KEY / ANTHROPIC_SEARCH_BASE_URL env vars
 *   2. macOS Keychain `Claude Code-credentials` (your `claude login` token)
 *   3. OAuth credentials in ~/.pi/agent/auth.json
 *   4. ANTHROPIC_API_KEY / ANTHROPIC_BASE_URL fallback
 *
 * Codex auth: `openai-codex` OAuth in ~/.pi/agent/auth.json (`/login openai-codex`).
 */

import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Text } from "@earendil-works/pi-tui";
import { Type } from "@sinclair/typebox";
import {
  describeConfig,
  loadConfig,
  nextActiveWebSearchTools,
  parseWebSearchCommand,
  resolveEffectiveConfig,
  saveConfig,
  anthropicThinkingBudget,
  TOOL_NAME_FETCH,
  TOOL_NAME_SEARCH,
  TOOL_NAME_SEARCH_PRIVATE,
  WEB_SEARCH_COMMANDS,
  type SearchProvider,
  type WebSearchConfig,
} from "./config.ts";
import { callCodexSearch, describeCodexAuth } from "./codex.ts";

const DEFAULT_BASE_URL = "https://api.anthropic.com";

// ---------------------------------------------------------------------------
// Auth resolution
// ---------------------------------------------------------------------------

interface AuthConfig {
  apiKey: string;
  baseUrl: string;
  isOAuth: boolean;
  source: string;
}

interface AuthJson {
  anthropic?: { type: "oauth"; access: string; refresh?: string; expires: number };
}

function readJson<T>(filePath: string): T | null {
  try {
    if (!fs.existsSync(filePath)) return null;
    return JSON.parse(fs.readFileSync(filePath, "utf-8")) as T;
  } catch {
    return null;
  }
}

function isOAuthToken(apiKey: string): boolean {
  return apiKey.includes("sk-ant-oat");
}

interface ClaudeCodeKeychainCreds {
  claudeAiOauth?: {
    accessToken?: string;
    refreshToken?: string;
    expiresAt?: number;
    scopes?: string[];
  };
}

function readClaudeCodeKeychainCreds(): { accessToken: string; expiresAt?: number } | null {
  if (process.platform !== "darwin") return null;
  try {
    const raw = execFileSync(
      "security",
      ["find-generic-password", "-s", "Claude Code-credentials", "-a", os.userInfo().username, "-w"],
      { encoding: "utf-8", stdio: ["ignore", "pipe", "ignore"], timeout: 2000 }
    ).trim();
    if (!raw) return null;
    const parsed = JSON.parse(raw) as ClaudeCodeKeychainCreds;
    const oauth = parsed.claudeAiOauth;
    if (!oauth?.accessToken) return null;
    return { accessToken: oauth.accessToken, expiresAt: oauth.expiresAt };
  } catch {
    return null;
  }
}

function findAuthConfig(): AuthConfig | null {
  const piAgentDir = path.join(os.homedir(), ".pi", "agent");

  // 1. Explicit env override
  const envKey = process.env.ANTHROPIC_SEARCH_API_KEY;
  const envBase = process.env.ANTHROPIC_SEARCH_BASE_URL;
  if (envKey) {
    return {
      apiKey: envKey,
      baseUrl: envBase ?? DEFAULT_BASE_URL,
      isOAuth: isOAuthToken(envKey),
      source: "env:ANTHROPIC_SEARCH_API_KEY",
    };
  }

  // 2. macOS Keychain — Claude Code OAuth from `claude login`.
  const kc = readClaudeCodeKeychainCreds();
  if (kc && (!kc.expiresAt || kc.expiresAt > Date.now() + 5 * 60 * 1000)) {
    return {
      apiKey: kc.accessToken,
      baseUrl: DEFAULT_BASE_URL,
      isOAuth: true,
      source: "keychain:Claude Code-credentials",
    };
  }

  // 3. OAuth in auth.json (pi-managed Anthropic OAuth)
  const authJson = readJson<AuthJson>(path.join(piAgentDir, "auth.json"));
  if (
    authJson?.anthropic?.type === "oauth" &&
    authJson.anthropic.access &&
    authJson.anthropic.expires > Date.now() + 5 * 60 * 1000
  ) {
    return {
      apiKey: authJson.anthropic.access,
      baseUrl: DEFAULT_BASE_URL,
      isOAuth: true,
      source: "auth.json:oauth",
    };
  }

  // 4. Generic env fallback
  const apiKey = process.env.ANTHROPIC_API_KEY;
  if (apiKey) {
    return {
      apiKey,
      baseUrl: process.env.ANTHROPIC_BASE_URL ?? DEFAULT_BASE_URL,
      isOAuth: isOAuthToken(apiKey),
      source: "env:ANTHROPIC_API_KEY",
    };
  }

  return null;
}

// ---------------------------------------------------------------------------
// Live auth resolution
//
// Tokens (keychain `Claude Code-credentials`, ~/.pi/agent/auth.json) are
// refreshed out-of-band while a pi session runs. Resolving auth once at load
// captures a snapshot that expires mid-session → 401 → forced session reload,
// even though pi's own Claude path keeps working off the freshly-rotated token.
// Re-resolve on every tool call, with a short TTL cache so we don't spawn the
// `security` keychain subprocess on every invocation.
// ---------------------------------------------------------------------------

const AUTH_CACHE_TTL_MS = 60_000;
let cachedAuth: AuthConfig | null = null;
let cachedAuthAt = 0;

function resolveAuth(): AuthConfig | null {
  const now = Date.now();
  if (cachedAuth && now - cachedAuthAt < AUTH_CACHE_TTL_MS) return cachedAuth;
  cachedAuth = findAuthConfig();
  cachedAuthAt = now;
  return cachedAuth;
}

// ---------------------------------------------------------------------------
// Anthropic API call (shared between search + fetch)
// ---------------------------------------------------------------------------

interface WebSearchResult {
  type: "web_search_result";
  title: string;
  url: string;
  encrypted_content: string;
  page_age: string | null;
}

interface Citation {
  type: "web_search_result_location" | "char_location";
  url?: string;
  title?: string;
  cited_text: string;
  encrypted_index?: string;
}

interface WebFetchResultDocumentSource {
  type: "text" | "base64";
  media_type?: string;
  data: string;
}

interface WebFetchResultDocument {
  type: "document" | "text";
  title?: string;
  source: WebFetchResultDocumentSource;
}

interface WebFetchResult {
  type: "web_fetch_result";
  url: string;
  content?: WebFetchResultDocument;
  retrieved_at?: string;
}

interface ContentBlock {
  type: string;
  text?: string;
  citations?: Citation[];
  name?: string;
  input?: { query?: string; url?: string };
  content?: WebSearchResult[] | WebFetchResult | unknown;
}

interface ApiResponse {
  id: string;
  model: string;
  content: ContentBlock[];
  usage: {
    input_tokens: number;
    output_tokens: number;
    cache_read_input_tokens?: number;
    cache_creation_input_tokens?: number;
    server_tool_use?: { web_search_requests?: number; web_fetch_requests?: number };
  };
  stop_reason?: string;
}

function buildHeaders(auth: AuthConfig): Record<string, string> {
  const betas = ["web-search-2025-03-05", "web-fetch-2025-09-10"];
  if (auth.isOAuth) {
    betas.push("oauth-2025-04-20", "claude-code-20250219", "prompt-caching-2024-07-31");
    return {
      "anthropic-version": "2023-06-01",
      authorization: `Bearer ${auth.apiKey}`,
      accept: "application/json",
      "content-type": "application/json",
      "anthropic-dangerous-direct-browser-access": "true",
      "anthropic-beta": betas.join(","),
      "user-agent": "claude-cli/2.0.46 (external, cli)",
      "x-app": "cli",
      "x-stainless-arch": "x64",
      "x-stainless-lang": "js",
      "x-stainless-os": "Linux",
      "x-stainless-package-version": "0.60.0",
      "x-stainless-retry-count": "1",
      "x-stainless-runtime": "node",
      "x-stainless-runtime-version": "v24.3.0",
    };
  }
  return {
    "anthropic-version": "2023-06-01",
    "x-api-key": auth.apiKey,
    accept: "application/json",
    "content-type": "application/json",
    "anthropic-beta": betas.join(","),
  };
}

function buildUrl(auth: AuthConfig): string {
  const base = `${auth.baseUrl.replace(/\/$/, "")}/v1/messages`;
  return auth.isOAuth ? `${base}?beta=true` : base;
}

async function callAnthropic(
  auth: AuthConfig,
  body: Record<string, unknown>,
  signal?: AbortSignal
): Promise<ApiResponse> {
  // OAuth requires Claude Code identity in the system blocks.
  if (auth.isOAuth) {
    const existingSystem = (body.system as Array<Record<string, unknown>> | undefined) ?? [];
    body.system = [
      {
        type: "text",
        text: "You are Claude Code, Anthropic's official CLI for Claude.",
        cache_control: { type: "ephemeral" },
      },
      ...existingSystem,
    ];
  }

  const response = await fetch(buildUrl(auth), {
    method: "POST",
    headers: buildHeaders(auth),
    body: JSON.stringify(body),
    signal,
  });

  if (!response.ok) {
    const errorText = await response.text();
    throw new Error(`Anthropic API error (${response.status}): ${errorText}`);
  }

  return (await response.json()) as ApiResponse;
}

// ---------------------------------------------------------------------------
// web_search formatter
// ---------------------------------------------------------------------------

interface SearchDetails {
  model: string;
  usage: ApiResponse["usage"];
  searchQueries: string[];
  sources: Array<{ title: string; url: string; age: string | null }>;
  citations: Array<{ url?: string; title?: string; citedText: string }>;
  stopReason?: string;
  authSource?: string;
  error?: string;
}

function formatSearchResponse(
  response: ApiResponse,
  authSource: string
): { text: string; details: SearchDetails } {
  const parts: string[] = [];
  const searchQueries: string[] = [];
  const sources: Array<{ title: string; url: string; age: string | null }> = [];
  const seenUrls = new Set<string>();
  const citations: Citation[] = [];

  for (const block of response.content) {
    if (block.type === "server_tool_use" && block.name === "web_search") {
      searchQueries.push(block.input?.query ?? "");
    } else if (block.type === "web_search_tool_result" && Array.isArray(block.content)) {
      for (const result of block.content as WebSearchResult[]) {
        if (result.type === "web_search_result" && !seenUrls.has(result.url)) {
          seenUrls.add(result.url);
          sources.push({ title: result.title, url: result.url, age: result.page_age });
        }
      }
    } else if (block.type === "text" && block.text) {
      parts.push(block.text);
      if (block.citations) citations.push(...block.citations);
    }
  }

  let text = parts.join("\n\n").trim();

  // Surface the queries Claude actually issued so the calling agent can see how
  // the question was decomposed (and avoid repeating queries on a follow-up).
  const uniqueQueries: string[] = [];
  const seenQueries = new Set<string>();
  for (const q of searchQueries) {
    const norm = q.trim();
    if (!norm || seenQueries.has(norm)) continue;
    seenQueries.add(norm);
    uniqueQueries.push(norm);
  }
  if (uniqueQueries.length > 0) {
    text += `\n\n## Searches (${uniqueQueries.length})`;
    for (const q of uniqueQueries) {
      text += `\n- ${q}`;
    }
  }

  if (sources.length > 0) {
    text += "\n\n## Sources";
    for (const [i, src] of sources.entries()) {
      const age = src.age ? ` (${src.age})` : "";
      text += `\n[${i + 1}] ${src.title}${age}\n    ${src.url}`;
    }
  }

  return {
    text: text || "(no answer returned)",
    details: {
      model: response.model,
      usage: response.usage,
      searchQueries: uniqueQueries,
      sources,
      citations: citations.map((c) => ({
        url: c.url,
        title: c.title,
        citedText: c.cited_text,
      })),
      stopReason: response.stop_reason,
      authSource,
    },
  };
}

// ---------------------------------------------------------------------------
// web_fetch formatter
// ---------------------------------------------------------------------------

interface FetchDetails {
  model: string;
  usage: ApiResponse["usage"];
  url: string;
  fetchedUrls: string[];
  retrievedAt?: string;
  contentLength: number;
  truncated: boolean;
  authSource?: string;
  error?: string;
}

function decodeFetchSource(source: WebFetchResultDocumentSource): string {
  if (source.type === "text") return source.data;
  if (source.type === "base64") {
    try {
      return Buffer.from(source.data, "base64").toString("utf-8");
    } catch {
      return "";
    }
  }
  return "";
}

function formatFetchResponse(
  requestedUrl: string,
  response: ApiResponse,
  authSource: string,
  maxBytes: number
): { text: string; details: FetchDetails } {
  const fetchedUrls: string[] = [];
  let pageContent = "";
  let pageTitle: string | undefined;
  let retrievedAt: string | undefined;
  const commentary: string[] = [];

  for (const block of response.content) {
    if (block.type === "server_tool_use" && block.name === "web_fetch") {
      if (block.input?.url) fetchedUrls.push(block.input.url);
    } else if (block.type === "web_fetch_tool_result" && block.content) {
      const result = block.content as WebFetchResult;
      if (result?.type === "web_fetch_result") {
        retrievedAt = result.retrieved_at;
        if (result.content) {
          pageTitle = result.content.title;
          pageContent = decodeFetchSource(result.content.source);
        }
      }
    } else if (block.type === "text" && block.text) {
      commentary.push(block.text);
    }
  }

  // Truncate if too large (preserve head — that's where titles/intros live).
  let truncated = false;
  if (pageContent.length > maxBytes) {
    truncated = true;
    pageContent =
      pageContent.slice(0, maxBytes) +
      `\n\n[... truncated ${pageContent.length - maxBytes} bytes ...]`;
  }

  const headerLines: string[] = [];
  headerLines.push(`# Fetched: ${requestedUrl}`);
  if (pageTitle) headerLines.push(`Title: ${pageTitle}`);
  if (fetchedUrls.length > 0 && fetchedUrls[0] !== requestedUrl) {
    headerLines.push(`Final URL: ${fetchedUrls[fetchedUrls.length - 1]}`);
  }
  if (retrievedAt) headerLines.push(`Retrieved: ${retrievedAt}`);

  let text = headerLines.join("\n");
  if (pageContent) {
    text += `\n\n---\n\n${pageContent}`;
  } else {
    text += "\n\n(empty page content — Claude declined to return raw content; commentary below)";
  }

  // If Claude wrote commentary alongside the fetch, append it (rare with our prompt).
  const commentaryText = commentary.join("\n\n").trim();
  if (commentaryText && pageContent) {
    text += `\n\n---\n\n## Claude commentary\n\n${commentaryText}`;
  } else if (commentaryText && !pageContent) {
    text += `\n\n${commentaryText}`;
  }

  return {
    text,
    details: {
      model: response.model,
      usage: response.usage,
      url: requestedUrl,
      fetchedUrls,
      retrievedAt,
      contentLength: pageContent.length,
      truncated,
      authSource,
    },
  };
}

// ---------------------------------------------------------------------------
// Tool registration
// ---------------------------------------------------------------------------

const SearchSchema = Type.Object({
  query: Type.String({
    description: "The search query or question to answer using web search",
  }),
  system_prompt: Type.Optional(
    Type.String({
      description: "Optional system prompt to guide response style/focus",
    })
  ),
  max_tokens: Type.Optional(
    Type.Integer({
      minimum: 256,
      maximum: 16384,
      description: "Maximum tokens in response (default: 4096)",
    })
  ),
  max_searches: Type.Optional(
    Type.Integer({
      minimum: 1,
      maximum: 20,
      description:
        "Hard ceiling on Anthropic web_search tool calls (default: 5). Ignored on the Codex backend.",
    })
  ),
});

const FetchSchema = Type.Object({
  url: Type.String({
    description: "Absolute http(s) URL to fetch and return as extracted content",
  }),
  max_tokens: Type.Optional(
    Type.Integer({
      minimum: 1024,
      maximum: 32768,
      description: "Maximum tokens in API response (default: 8192)",
    })
  ),
  max_bytes: Type.Optional(
    Type.Integer({
      minimum: 1024,
      maximum: 1_000_000,
      description:
        "Maximum extracted page bytes to return; head-truncated past this (default: 200000)",
    })
  ),
});

type SearchParams = {
  query: string;
  system_prompt?: string;
  max_tokens?: number;
  max_searches?: number;
};

type FetchParams = {
  url: string;
  max_tokens?: number;
  max_bytes?: number;
};

function getDomain(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

function truncate(s: string, n: number): string {
  return s.length > n ? `${s.slice(0, n - 1)}…` : s;
}

function describeAnthropicAuth(): string {
  const auth = resolveAuth();
  return auth ? auth.source : "MISSING (claude login / ANTHROPIC_SEARCH_API_KEY / pi login)";
}

function extensionDir(): string {
  return path.dirname(fileURLToPath(import.meta.url));
}

export default function webSearchExtension(pi: ExtensionAPI): void {
  const configPath = path.join(extensionDir(), "config.json");
  let config: WebSearchConfig = loadConfig(configPath);

  const searchRegistered = () => pi.getAllTools().some((tool) => tool.name === TOOL_NAME_SEARCH);
  const syncActiveTools = (
    nextModelProvider: string | undefined,
    nextModelApi?: string
  ): void => {
    const activeTools = pi.getActiveTools();
    const nextTools = nextActiveWebSearchTools(
      activeTools,
      nextModelProvider,
      nextModelApi,
      resolveEffectiveConfig(config).searchProvider,
      searchRegistered()
    );
    if (
      nextTools.length !== activeTools.length ||
      nextTools.some((name, index) => name !== activeTools[index])
    ) {
      pi.setActiveTools(nextTools);
    }
  };

  pi.on("session_start", (_event, ctx) => {
    syncActiveTools(ctx.model?.provider, ctx.model?.api);
  });
  pi.on("model_select", (event) => {
    syncActiveTools(event.model.provider, event.model.api);
  });

  pi.registerCommand("web-search", {
    description: "View or set the web_search backend (status | config | provider | reload)",
    getArgumentCompletions: (prefix) =>
      WEB_SEARCH_COMMANDS.filter((value) => value.startsWith(prefix.toLowerCase())).map(
        (value) => ({ value, label: value })
      ),
    handler: async (args, ctx) => {
      const command = parseWebSearchCommand(args);
      const envOverride =
        resolveEffectiveConfig(config).providerSource === "env"
          ? " WEB_SEARCH_PROVIDER is set and overrides the saved provider until unset."
          : "";

      if (command.kind === "usage") {
        ctx.ui.notify(command.message, "warning");
        return;
      }

      if (command.kind === "reload") {
        config = loadConfig(configPath);
        syncActiveTools(ctx.model?.provider, ctx.model?.api);
        ctx.ui.notify(`${describeConfig(config)}; reloaded from ${configPath}.${envOverride}`, "info");
        return;
      }

      if (command.kind === "provider") {
        config = { ...config, searchProvider: command.provider };
        saveConfig(configPath, config);
        syncActiveTools(ctx.model?.provider, ctx.model?.api);
        ctx.ui.notify(`${describeConfig(config)}; saved ${configPath}.${envOverride}`, "info");
        return;
      }

      if (command.kind === "config") {
        if (!ctx.hasUI) {
          ctx.ui.notify(`Edit ${configPath} then /web-search reload`, "warning");
          return;
        }
        const selected = await ctx.ui.select("web_search provider (fetch listed for Anthropic only)", [
          "anthropic",
          "codex",
          "Cancel",
        ]);
        if (!selected || selected === "Cancel") return;
        config = { ...config, searchProvider: selected as SearchProvider };
        saveConfig(configPath, config);
        syncActiveTools(ctx.model?.provider, ctx.model?.api);
        ctx.ui.notify(`${describeConfig(config)}; saved ${configPath}.${envOverride}`, "info");
        return;
      }

      ctx.ui.notify(
        `${describeConfig(config)}; anthropic auth ${describeAnthropicAuth()}; ` +
          `codex auth ${describeCodexAuth()}; ${configPath}.${envOverride}`,
        "info"
      );
    },
  });

  // -------------------------------------------------------------------------
  // web_search / claude_web_search
  // -------------------------------------------------------------------------
  const registerSearchTool = (toolName: string): void => {
    pi.registerTool({
      name: toolName,
      label: "Web Search",
    description:
      "Search the web and return a synthesized answer with cited sources. " +
      "Backend is configurable via /web-search (Anthropic web_search_20250305 or Codex Responses web_search). " +
      "For page contents, use web_fetch when it is listed (Anthropic provider only).",
    parameters: SearchSchema,
    async execute(_toolCallId, params, signal) {
      if (!searchRegistered()) throw new Error("web_search is disabled");
      const p = params as SearchParams;
      const current = resolveEffectiveConfig(config);
      if (current.searchProvider === "codex") {
        try {
          const { text, details } = await callCodexSearch({
            query: p.query,
            model: current.codexModel,
            reasoningEffort: current.codexReasoningEffort,
            systemPrompt: p.system_prompt,
            signal,
          });
          return {
            content: [{ type: "text" as const, text }],
            details,
          };
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error);
          return {
            content: [{ type: "text" as const, text: `${toolName} failed: ${message}` }],
            isError: true,
            details: { error: message },
          };
        }
      }
      const model = current.anthropicModel;
      const auth = resolveAuth();
      if (!auth) {
        return {
          content: [{ type: "text" as const, text: `${toolName} failed: no Anthropic auth source found.` }],
          isError: true,
          details: { error: "no auth config" },
        };
      }
      try {
        const tool: Record<string, unknown> = {
          type: "web_search_20250305",
          name: "web_search",
          max_uses: p.max_searches ?? 5,
        };
        const body: Record<string, unknown> = {
          model,
          max_tokens: p.max_tokens ?? 4096,
          messages: [{ role: "user", content: p.query }],
          tools: [tool],
        };
        if (p.system_prompt) {
          body.system = [
            {
              type: "text",
              text: p.system_prompt,
              ...(auth.isOAuth ? { cache_control: { type: "ephemeral" } } : {}),
            },
          ];
        }
        const thinkingBudget = anthropicThinkingBudget(current.anthropicThinking);
        if (thinkingBudget) {
          // Anthropic requires budget_tokens < max_tokens; keep 1024 answer room like pi.
          body.max_tokens = Math.max(p.max_tokens ?? 4096, thinkingBudget + 1024);
          body.thinking = { type: "enabled", budget_tokens: thinkingBudget };
        }
        const response = await callAnthropic(auth, body, signal);
        const { text, details } = formatSearchResponse(response, auth.source);
        return {
          content: [{ type: "text" as const, text }],
          details,
        };
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error);
        return {
          content: [{ type: "text" as const, text: `${toolName} failed: ${message}` }],
          isError: true,
          details: { error: message, authSource: auth.source },
        };
      }
    },

    renderResult(result, options, theme) {
      const details = (result.details ?? {}) as Partial<SearchDetails>;
      const expanded = options.expanded;
      if (details.error) {
        return new Text(theme.fg("error", `✗ ${toolName}: ${details.error}`), 0, 0);
      }
      const current = resolveEffectiveConfig(config);
      const fallbackModel =
        current.searchProvider === "codex" ? current.codexModel : current.anthropicModel;
      const sources = details.sources ?? [];
      const queries = details.searchQueries ?? [];
      const wsReqs =
        details.usage?.server_tool_use?.web_search_requests ?? queries.length;
      const icon = sources.length > 0 ? theme.fg("success", "●") : theme.fg("warning", "●");
      const meta = theme.fg(
        "dim",
        `(${details.model ?? fallbackModel}) · ${sources.length} source${sources.length === 1 ? "" : "s"}` +
          ` · ${wsReqs} search${wsReqs === 1 ? "" : "es"}`
      );
      const answer = result.content[0]?.type === "text" ? result.content[0].text : "";
      let text = `${icon} ${theme.fg("toolTitle", "Web Search")} ${meta}`;
      if (!expanded) {
        const previewLines = answer
          .split("\n")
          .filter((l) => l.trim())
          .slice(0, 3)
          .map((l) => truncate(l.trim(), 100));
        for (const line of previewLines) {
          text += `\n  ${theme.fg("dim", "│")}  ${theme.fg("dim", line)}`;
        }
        const total = answer.split("\n").filter((l) => l.trim()).length;
        if (total > 3) {
          text += `\n  ${theme.fg("dim", "│")}  ${theme.fg("muted", `… ${total - 3} more lines`)}`;
        }
        text += `\n  ${theme.fg("dim", "└─")} ${theme.fg("dim", "Ctrl+O to expand")}`;
      } else {
        for (const line of answer.split("\n")) {
          text += `\n  ${theme.fg("dim", "│")}  ${line}`;
        }
        if (sources.length > 0) {
          text += `\n  ${theme.fg("dim", "│")}`;
          text += `\n  ${theme.fg("dim", "└─")} ${theme.fg("accent", "Sources")}`;
          for (const [i, src] of sources.entries()) {
            const last = i === sources.length - 1;
            const branch = last ? "└─" : "├─";
            const cont = last ? "  " : "│ ";
            const age = src.age ? theme.fg("muted", ` · ${src.age}`) : "";
            text += `\n     ${theme.fg("dim", branch)} ${theme.fg("accent", truncate(src.title, 60))} ${theme.fg("dim", `(${getDomain(src.url)})`)}${age}`;
            text += `\n     ${theme.fg("dim", `${cont} ↳ `)}${theme.fg("link", src.url)}`;
          }
        }
      }
      return new Text(text, 0, 0);
    },
    });
  };

  registerSearchTool(TOOL_NAME_SEARCH);
  registerSearchTool(TOOL_NAME_SEARCH_PRIVATE);

  // -------------------------------------------------------------------------
  // web_fetch (Anthropic only; syncActiveTools hides it for Codex)
  // -------------------------------------------------------------------------
  pi.registerTool({
    name: TOOL_NAME_FETCH,
    label: "Web Fetch",
    description:
      "Fetch a single URL via Anthropic web_fetch_20250910 and return the extracted page content. " +
      "Use this when you have a specific " +
      "URL (often from web_search) and want the full page rather than a synthesized summary. " +
      "Returns the page as markdown with title and final-URL metadata. Truncates past max_bytes " +
      "(default 200000).",
    parameters: FetchSchema,
    async execute(_toolCallId, params, signal) {
      const p = params as FetchParams;
      const maxBytes = p.max_bytes ?? 200_000;
      const model = resolveEffectiveConfig(config).anthropicModel;
      const auth = resolveAuth();
      if (!auth) {
        return {
          content: [{ type: "text" as const, text: "web_fetch failed: no Anthropic auth source found." }],
          isError: true,
          details: { error: "no auth config", url: p.url },
        };
      }
      try {
        const tool = { type: "web_fetch_20250910", name: "web_fetch", max_uses: 1 };
        const body: Record<string, unknown> = {
          model,
          max_tokens: p.max_tokens ?? 8192,
          messages: [
            {
              role: "user",
              content:
                `Fetch the page at ${p.url} using the web_fetch tool and return its raw content. ` +
                `Do not summarize, analyze, or comment on the content. ` +
                `If the fetch fails, report the error briefly.`,
            },
          ],
          tools: [tool],
          system: [
            {
              type: "text",
              text:
                "You are a URL-fetching tool. When asked to fetch a URL, call web_fetch on it " +
                "exactly once and then respond with a single empty line. Do not summarize or " +
                "analyze the page contents — the calling agent will read the fetched content " +
                "directly from the tool result block.",
              ...(auth.isOAuth ? { cache_control: { type: "ephemeral" } } : {}),
            },
          ],
        };
        const response = await callAnthropic(auth, body, signal);
        const { text, details } = formatFetchResponse(p.url, response, auth.source, maxBytes);
        return {
          content: [{ type: "text" as const, text }],
          details,
        };
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error);
        return {
          content: [{ type: "text" as const, text: `web_fetch failed: ${message}` }],
          isError: true,
          details: { error: message, authSource: auth.source, url: p.url },
        };
      }
    },
    renderResult(result, options, theme) {
      const details = (result.details ?? {}) as Partial<FetchDetails>;
      const expanded = options.expanded;
      if (details.error) {
        return new Text(theme.fg("error", `✗ web_fetch: ${details.error}`), 0, 0);
      }
      const len = details.contentLength ?? 0;
      const trunc = details.truncated ? " (truncated)" : "";
      const icon = len > 0 ? theme.fg("success", "●") : theme.fg("warning", "●");
      const url = details.url ?? "(no url)";
      const meta = theme.fg(
        "dim",
        `(${details.model ?? resolveEffectiveConfig(config).anthropicModel}) · ${len.toLocaleString()} bytes${trunc}`
      );
      const body = result.content[0]?.type === "text" ? result.content[0].text : "";
      let text = `${icon} ${theme.fg("toolTitle", "Web Fetch")} ${theme.fg("link", url)} ${meta}`;
      if (!expanded) {
        const previewLines = body
          .split("\n")
          .filter((l) => l.trim())
          .slice(0, 3)
          .map((l) => truncate(l.trim(), 100));
        for (const line of previewLines) {
          text += `\n  ${theme.fg("dim", "│")}  ${theme.fg("dim", line)}`;
        }
        text += `\n  ${theme.fg("dim", "└─")} ${theme.fg("dim", "Ctrl+O to expand")}`;
      } else {
        for (const line of body.split("\n")) {
          text += `\n  ${theme.fg("dim", "│")}  ${line}`;
        }
      }
      return new Text(text, 0, 0);
    },
  });
}
