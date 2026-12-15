// The one reader of vouch's sign-off answer for the workflows (imported by dot_t3/workflows/change.ts and merge-gate.ts).
// It asks `vouch verify --json FILE` and reads `sign_off`, and nothing else: no text of vouch's output is compared.
// Only `export`s, and only node: and sibling imports, so the workflow loader and the tests can both load it.
import { runCommand } from "../agent_check/intent-check.ts";

/** What the owner's waiver looks like in a refusal: the command, and the rule that the same intent file stays. Only `export function`s, as the workflow loader reads them. */
export function waiveHint(): string {
  return 'If the owner waived the findings, run vouch waive FILE --by owner --decision <ask-id> --reason "..." and keep the same ownerIntentFile; do not switch to inline ownerIntent.';
}

export interface VouchVerify {
  /** The exit code of `vouch verify --json`, or null when it did not run to an exit. */
  code: number | null;
  /** The one JSON object vouch printed, or null when its output is not one. */
  json: Record<string, unknown> | null;
  /** For a message: vouch's stderr when it printed JSON, else its stderr and stdout. */
  detail: string;
}

/** Run `vouch verify --json FILE` and read its answer. Stdout and stderr stay apart: stdout is parsed, stderr carries hints. */
export async function vouchVerify(bin: string, file: string): Promise<VouchVerify> {
  const v = await runCommand(bin, ["verify", "--json", file], { timeout: 60_000 });
  let json: Record<string, unknown> | null = null;
  try {
    const parsed: unknown = JSON.parse(v.stdout);
    if (parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)) json = parsed as Record<string, unknown>;
  } catch {
    json = null;
  }
  const detail = (json === null ? `${v.stderr}${v.stdout}` : v.stderr).trim().slice(0, 300);
  return { code: v.code, json, detail };
}

/** True only when vouch exits 0, prints one JSON object for this file, and that object says `sign_off` is true. */
export async function vouchSignOff(bin: string, file: string): Promise<boolean> {
  const v = await vouchVerify(bin, file);
  return v.code === 0 && v.json !== null && v.json.sign_off === true && v.json.file === file;
}
