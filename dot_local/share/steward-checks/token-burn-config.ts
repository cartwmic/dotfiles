// The burn check's host-local config: ~/.config/agent-harness/token-burn.json (mode 0600, never in a repo). Keys: limits_hub_url, limits_hub_key (an op:// reference) and optional burn_accounts.
// Lookup: this file; else the old coordinator's config (read-only, FALLBACK-REMOVE in legacy-coordinator.ts), copied into this file the first time so the next call finds it here; else none.
import { chmodSync, linkSync, mkdirSync, readFileSync, unlinkSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import type { ConfigSource } from "./steward-log.ts";
import { readLegacyBurnConfig } from "./legacy-coordinator.ts";
import type { LegacyBurnConfig } from "./legacy-coordinator.ts";

export type BurnConfig = LegacyBurnConfig;

export interface LoadedConfig {
  source: ConfigSource;
  config?: BurnConfig;
  /** A sentence for the steward when the config cannot be used. It names the file, never a value in it. */
  error?: string;
}

export const configPathOf = (env: NodeJS.ProcessEnv, home: string): string => join(env.XDG_CONFIG_HOME || join(home, ".config"), "agent-harness", "token-burn.json");

function parseHostFile(text: string): { config?: BurnConfig; error?: string } {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return { error: "burn: token-burn.json is not valid JSON" };
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return { error: "burn: token-burn.json is not a JSON object" };
  const o = parsed as Record<string, unknown>;
  for (const key of ["limits_hub_url", "limits_hub_key"]) {
    if (o[key] !== undefined && typeof o[key] !== "string") return { error: `burn: ${key} in token-burn.json must be a string` };
  }
  if (o.burn_accounts !== undefined && !(Array.isArray(o.burn_accounts) && o.burn_accounts.every((a) => typeof a === "string"))) {
    return { error: "burn: burn_accounts in token-burn.json must be a list of names" };
  }
  const url = typeof o.limits_hub_url === "string" && o.limits_hub_url !== "" ? o.limits_hub_url : undefined;
  const key = typeof o.limits_hub_key === "string" && o.limits_hub_key !== "" ? o.limits_hub_key : undefined;
  return { config: { ...(url ? { limits_hub_url: url } : {}), ...(key ? { limits_hub_key: key } : {}), ...(o.burn_accounts ? { burn_accounts: o.burn_accounts as string[] } : {}) } };
}

/** Writes `config` as the host file, atomically, mode 0600, never over a file that is already there. Returns whether this call wrote it. */
function seed(path: string, config: BurnConfig): boolean {
  const temp = `${path}.tmp-${process.pid}`;
  try {
    mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
    writeFileSync(temp, `${JSON.stringify(config, null, 2)}\n`, { mode: 0o600 });
    chmodSync(temp, 0o600);
    linkSync(temp, path); // fails if the file exists: an existing file, even a damaged one, is never replaced
    return true;
  } catch {
    return false;
  } finally {
    try {
      unlinkSync(temp);
    } catch {
      // no temp file to remove
    }
  }
}

export function loadBurnConfig(env: NodeJS.ProcessEnv, home: string): LoadedConfig {
  const path = configPathOf(env, home);
  let text: string | undefined;
  try {
    text = readFileSync(path, "utf8");
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") return { source: "host", error: "burn: token-burn.json could not be read" };
  }
  if (text !== undefined) return { source: "host", ...parseHostFile(text) };

  // FALLBACK-REMOVE: no host file yet.
  const legacy = readLegacyBurnConfig(env, home);
  if (legacy === undefined) return { source: "missing", error: "burn: token-burn.json not set" };
  if (legacy.limits_hub_url === undefined || legacy.limits_hub_key === undefined) return { source: "coordinator-fallback", config: legacy };
  const seeded = seed(path, legacy);
  if (!seeded) {
    // Someone else wrote the file between our read and our write: that file wins.
    try {
      return { source: "host", ...parseHostFile(readFileSync(path, "utf8")) };
    } catch {
      // not there after all (a read-only folder, say): run on the fallback values
    }
  }
  return { source: seeded ? "seeded" : "coordinator-fallback", config: legacy };
}
