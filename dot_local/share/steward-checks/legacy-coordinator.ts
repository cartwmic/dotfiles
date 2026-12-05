// FALLBACK-REMOVE: everything in this file reads the old coordinator's folder, read-only, so the burn check keeps working on a machine that has not got its own
// token-burn.json yet and keeps the burn history the coordinator wrote. Remove this file, its calls and its test once a log row with config_source "host" shows on every host that runs the check.
// It never reads `op_command` or any other key: the burn check does not depend on the coordinator's op wrapper.
import { copyFileSync, existsSync, linkSync, mkdirSync, readFileSync, unlinkSync } from "node:fs";
import { join } from "node:path";

export interface LegacyBurnConfig {
  limits_hub_url?: string;
  limits_hub_key?: string;
  burn_accounts?: string[];
}

/** FALLBACK-REMOVE: the old coordinator's state folder, as the coordinator picked it. */
export function legacyStateDir(env: NodeJS.ProcessEnv, home: string): string {
  return env.COORDINATOR_STATE_DIR || join(home, ".local", "share", "coordinator");
}

/** FALLBACK-REMOVE: the three burn keys of the old coordinator's config.json; undefined when there is no readable file. */
export function readLegacyBurnConfig(env: NodeJS.ProcessEnv, home: string): LegacyBurnConfig | undefined {
  let parsed: unknown;
  try {
    parsed = JSON.parse(readFileSync(join(legacyStateDir(env, home), "config.json"), "utf8"));
  } catch {
    return undefined;
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return undefined;
  const o = parsed as Record<string, unknown>;
  const accounts = Array.isArray(o.burn_accounts) && o.burn_accounts.every((a) => typeof a === "string") ? (o.burn_accounts as string[]) : undefined;
  return {
    ...(typeof o.limits_hub_url === "string" && o.limits_hub_url !== "" ? { limits_hub_url: o.limits_hub_url } : {}),
    ...(typeof o.limits_hub_key === "string" && o.limits_hub_key !== "" ? { limits_hub_key: o.limits_hub_key } : {}),
    ...(accounts === undefined ? {} : { burn_accounts: accounts }),
  };
}

/**
 * FALLBACK-REMOVE: copies history.jsonl and woke.json from the old coordinator's burn-rate folder into `burnDir` when `burnDir` has none of its own. Copy, never move,
 * and never over an existing file: the copy is made under a temp name and linked into place, which fails if the name is taken. Returns the names it copied.
 */
export function migrateBurnState(env: NodeJS.ProcessEnv, home: string, burnDir: string): string[] {
  const from = join(legacyStateDir(env, home), "burn-rate");
  const copied: string[] = [];
  for (const name of ["history.jsonl", "woke.json"]) {
    const source = join(from, name);
    const target = join(burnDir, name);
    if (!existsSync(source) || existsSync(target)) continue;
    const temp = `${target}.migrate-${process.pid}`;
    try {
      mkdirSync(burnDir, { recursive: true });
      copyFileSync(source, temp);
      linkSync(temp, target);
      copied.push(name);
    } catch {
      // the target appeared meanwhile, or the old file could not be read: leave it, the check starts without it
    } finally {
      try {
        unlinkSync(temp);
      } catch {
        // no temp file to remove
      }
    }
  }
  return copied;
}
