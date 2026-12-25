import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import {
  DEFAULT_ANTHROPIC_MODEL,
  DEFAULT_CODEX_MODEL,
  DEFAULT_CONFIG,
  anthropicThinkingBudget,
  describeConfig,
  loadConfig,
  nextActiveWebSearchTools,
  normalizeConfig,
  parseWebSearchCommand,
  resolveEffectiveConfig,
  saveConfig,
  searchToolNameForProvider,
} from "./config.ts";
import { formatCodexItems, resolveCodexUrl } from "./codex.ts";

test("defaults to Anthropic search and Luna for Codex", () => {
  assert.deepEqual(normalizeConfig(undefined), DEFAULT_CONFIG);
  assert.equal(DEFAULT_CONFIG.searchProvider, "anthropic");
  assert.equal(DEFAULT_CONFIG.codexModel, DEFAULT_CODEX_MODEL);
});

test("accepts anthropic or codex and ignores unknown providers", () => {
  assert.equal(normalizeConfig({ searchProvider: "codex" }).searchProvider, "codex");
  assert.equal(normalizeConfig({ searchProvider: "openai" }).searchProvider, "anthropic");
});

test("trims models and drops empty anthropicModel", () => {
  const cfg = normalizeConfig({
    searchProvider: "codex",
    anthropicModel: " claude-opus-5 ",
    codexModel: " gpt-5.6-sol ",
  });
  assert.equal(cfg.anthropicModel, "claude-opus-5");
  assert.equal(cfg.codexModel, "gpt-5.6-sol");
  assert.equal(normalizeConfig({ anthropicModel: "   " }).anthropicModel, undefined);
  assert.equal(normalizeConfig({ codexModel: "" }).codexModel, DEFAULT_CODEX_MODEL);
});

test("anthropic thinking level is optional, normalized, and rejects unknown values", () => {
  assert.equal(normalizeConfig({}).anthropicThinking, undefined);
  assert.equal(normalizeConfig({ anthropicThinking: " XHIGH " }).anthropicThinking, "xhigh");
  assert.equal(normalizeConfig({ anthropicThinking: "off" }).anthropicThinking, "off");
  for (const value of ["", "turbo", 2, null]) {
    assert.equal(normalizeConfig({ anthropicThinking: value }).anthropicThinking, undefined);
  }
});

test("anthropic thinking budget maps levels and drops off", () => {
  assert.equal(anthropicThinkingBudget(undefined), undefined);
  assert.equal(anthropicThinkingBudget("off"), undefined);
  assert.equal(anthropicThinkingBudget("minimal"), 1024);
  assert.equal(anthropicThinkingBudget("low"), 2048);
  assert.equal(anthropicThinkingBudget("medium"), 8192);
  assert.equal(anthropicThinkingBudget("high"), 16384);
  assert.equal(anthropicThinkingBudget("xhigh"), 32000);
});

test("anthropic thinking env override falls through when empty or invalid", () => {
  const cfg = normalizeConfig({ anthropicThinking: "xhigh" });
  assert.equal(resolveEffectiveConfig(cfg, {}).anthropicThinking, "xhigh");
  assert.equal(
    resolveEffectiveConfig(cfg, { ANTHROPIC_SEARCH_THINKING: " LOW " }).anthropicThinking,
    "low"
  );
  for (const value of ["", "  ", "turbo"]) {
    assert.equal(
      resolveEffectiveConfig(cfg, { ANTHROPIC_SEARCH_THINKING: value }).anthropicThinking,
      "xhigh"
    );
  }
  assert.equal(resolveEffectiveConfig(DEFAULT_CONFIG, {}).anthropicThinking, undefined);
});

test("reasoning effort is optional, normalized, and rejects unknown values", () => {
  assert.equal(normalizeConfig({}).codexReasoningEffort, undefined);
  assert.equal(normalizeConfig({ codexReasoningEffort: " LOW " }).codexReasoningEffort, "low");
  for (const value of ["", "turbo", 2, null]) {
    assert.equal(normalizeConfig({ codexReasoningEffort: value }).codexReasoningEffort, undefined);
  }
});

test("reasoning effort env override falls through when empty or invalid", () => {
  const cfg = normalizeConfig({ codexReasoningEffort: "low" });
  assert.equal(resolveEffectiveConfig(cfg, {}).codexReasoningEffort, "low");
  assert.equal(
    resolveEffectiveConfig(cfg, { CODEX_SEARCH_REASONING_EFFORT: " HIGH " }).codexReasoningEffort,
    "high"
  );
  for (const value of ["", "  ", "turbo"]) {
    assert.equal(
      resolveEffectiveConfig(cfg, { CODEX_SEARCH_REASONING_EFFORT: value }).codexReasoningEffort,
      "low"
    );
  }
  assert.equal(resolveEffectiveConfig(DEFAULT_CONFIG, {}).codexReasoningEffort, undefined);
});

test("invalid WEB_SEARCH_PROVIDER falls through to config", () => {
  const cfg = normalizeConfig({ searchProvider: "codex" });
  const effective = resolveEffectiveConfig(cfg, { WEB_SEARCH_PROVIDER: "openai" });
  assert.equal(effective.searchProvider, "codex");
  assert.equal(effective.providerSource, "config");
});

test("env overrides provider and models without writing config", () => {
  const cfg = normalizeConfig({ searchProvider: "anthropic", codexModel: "gpt-5.6-sol" });
  const env = {
    WEB_SEARCH_PROVIDER: "codex",
    ANTHROPIC_SEARCH_MODEL: "claude-sonnet-5",
    CODEX_SEARCH_MODEL: "gpt-5.6-luna",
  };
  const effective = resolveEffectiveConfig(cfg, env);
  assert.equal(effective.searchProvider, "codex");
  assert.equal(effective.providerSource, "env");
  assert.equal(effective.anthropicModel, "claude-sonnet-5");
  assert.equal(effective.codexModel, "gpt-5.6-luna");
  assert.equal(resolveEffectiveConfig(cfg, {}).anthropicModel, DEFAULT_ANTHROPIC_MODEL);
});

test("describeConfig names the env override", () => {
  const text = describeConfig(DEFAULT_CONFIG, { WEB_SEARCH_PROVIDER: "codex" });
  assert.match(text, /provider codex \(WEB_SEARCH_PROVIDER\)/);
  assert.match(text, /fetch omitted \(codex\)/);
  assert.match(text, /effort backend default/);
  assert.match(describeConfig(normalizeConfig({ codexReasoningEffort: "low" }), {}), /effort low/);
  assert.match(
    describeConfig(normalizeConfig({ anthropicThinking: "xhigh" }), {}),
    /anthropic claude-opus-5 \(thinking xhigh\)/
  );
  assert.doesNotMatch(describeConfig(DEFAULT_CONFIG, {}), /thinking/);
});

test("active tool listing omits fetch for Codex and restores it for Anthropic", () => {
  const codexTools = nextActiveWebSearchTools(
    ["read", "web_search", "claude_web_search", "web_fetch"],
    "openrouter",
    undefined,
    "codex"
  );
  assert.deepEqual(codexTools, ["read", "web_search"]);

  const anthropicTools = nextActiveWebSearchTools(
    codexTools,
    "openrouter",
    undefined,
    "anthropic"
  );
  assert.deepEqual(anthropicTools, ["read", "web_search", "web_fetch"]);

  const privateTools = nextActiveWebSearchTools(
    ["read", "web_search", "web_fetch"],
    "work-anthropic",
    "anthropic-messages",
    "codex"
  );
  assert.deepEqual(privateTools, ["read", "claude_web_search"]);

  // work-glm is also served by the work LLM gateway, so it gets the same alias.
  const privateGlmTools = nextActiveWebSearchTools(
    ["read", "web_search", "web_fetch"],
    "work-glm",
    "anthropic-messages",
    "codex"
  );
  assert.deepEqual(privateGlmTools, ["read", "claude_web_search"]);

  // Switching back off the gateway restores the public name.
  const backToPublic = nextActiveWebSearchTools(
    ["read", "claude_web_search"],
    "anthropic",
    "anthropic-messages",
    "codex"
  );
  assert.deepEqual(backToPublic, ["read", "web_search"]);
});

test("loadConfig falls back on missing or invalid files", () => {
  const dir = mkdtempSync(join(tmpdir(), "web-search-config-"));
  try {
    const missing = join(dir, "missing.json");
    assert.deepEqual(loadConfig(missing), DEFAULT_CONFIG);
    const invalid = join(dir, "invalid.json");
    writeFileSync(invalid, "{not json");
    assert.deepEqual(loadConfig(invalid), DEFAULT_CONFIG);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("saveConfig round-trips a normalized file", () => {
  const dir = mkdtempSync(join(tmpdir(), "web-search-config-"));
  try {
    const file = join(dir, "config.json");
    saveConfig(file, {
      searchProvider: "codex",
      anthropicModel: " claude-opus-5 ",
      codexModel: "gpt-5.6-terra",
      codexReasoningEffort: "low",
    });
    const written = JSON.parse(readFileSync(file, "utf8"));
    assert.equal(written.searchProvider, "codex");
    assert.equal(written.anthropicModel, "claude-opus-5");
    assert.equal(written.codexModel, "gpt-5.6-terra");
    assert.equal(written.codexReasoningEffort, "low");
    assert.deepEqual(loadConfig(file), {
      searchProvider: "codex",
      anthropicModel: "claude-opus-5",
      codexModel: "gpt-5.6-terra",
      codexReasoningEffort: "low",
    });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("resolveCodexUrl appends /codex/responses", () => {
  assert.equal(resolveCodexUrl("https://chatgpt.com/backend-api"), "https://chatgpt.com/backend-api/codex/responses");
  assert.equal(resolveCodexUrl("https://chatgpt.com/backend-api/codex"), "https://chatgpt.com/backend-api/codex/responses");
  assert.equal(
    resolveCodexUrl("https://chatgpt.com/backend-api/codex/responses/"),
    "https://chatgpt.com/backend-api/codex/responses"
  );
});

test("parseWebSearchCommand defaults to status and rejects unknown actions", () => {
  assert.deepEqual(parseWebSearchCommand(""), { kind: "status" });
  assert.deepEqual(parseWebSearchCommand("STATUS"), { kind: "status" });
  assert.deepEqual(parseWebSearchCommand("reload"), { kind: "reload" });
  assert.deepEqual(parseWebSearchCommand("config"), { kind: "config" });
  assert.deepEqual(parseWebSearchCommand("provider codex"), {
    kind: "provider",
    provider: "codex",
  });
  assert.equal(parseWebSearchCommand("provider openai").kind, "usage");
  assert.equal(parseWebSearchCommand("on").kind, "usage");
});

test("formatCodexItems joins answer, queries, and citation sources", () => {
  const { text, details } = formatCodexItems(
    [
      {
        type: "web_search_call",
        action: { type: "search", queries: ["pi coding agent web search"] },
      },
      {
        type: "message",
        role: "assistant",
        content: [
          {
            type: "output_text",
            text: "Pi can search via an extension.",
            annotations: [
              {
                type: "url_citation",
                url: "https://example.com/docs",
                title: "Pi docs",
              },
            ],
          },
        ],
      },
    ],
    "gpt-5.6-luna",
    "auth.json:openai-codex"
  );
  assert.match(text, /Pi can search via an extension/);
  assert.match(text, /## Searches \(1\)/);
  assert.match(text, /pi coding agent web search/);
  assert.match(text, /\[1\] Pi docs/);
  assert.equal(details.model, "gpt-5.6-luna");
  assert.equal(details.sources[0]?.url, "https://example.com/docs");
  assert.equal(details.authSource, "auth.json:openai-codex");
});

test("work gateway uses the search alias and restores the public name on exit", () => {
  assert.equal(searchToolNameForProvider("work-llm"), "claude_web_search");
  const tools = nextActiveWebSearchTools(["read", "web_search"], "work-llm", "anthropic-messages", "codex");
  assert.deepEqual(tools, ["read", "claude_web_search"]);
  assert.deepEqual(nextActiveWebSearchTools(tools, "anthropic", "anthropic-messages", "codex"), ["read", "web_search"]);
});

test("resuming with only the gateway alias keeps search enabled", () => {
  assert.deepEqual(nextActiveWebSearchTools(["claude_web_search"], "work-llm", undefined, "codex"),
    ["claude_web_search"]);
  assert.deepEqual(nextActiveWebSearchTools(["read"], "work-llm", undefined, "codex"), ["read"]);
});

test("a search-only tool list still works on work gateway Responses models", () => {
  const allowed = ["web_search"];
  const tools = nextActiveWebSearchTools(allowed, "work-llm", "openai-responses", "codex");
  assert.deepEqual(tools.filter(name => allowed.includes(name)), allowed);
});

test("excluding web_search prevents the alias from sending a search", () => {
  const active = nextActiveWebSearchTools(["read", "claude_web_search"], "work-llm", "anthropic-messages", "codex", false);
  assert.deepEqual(active, ["read"]);
});
