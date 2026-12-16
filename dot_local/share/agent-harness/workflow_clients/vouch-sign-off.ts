// The one reader of vouch's sign-off answer for the workflows (imported by dot_t3/workflows/change.ts, merge-gate.ts and vouch.ts).
// It asks `vouch verify --json FILE` and reads `sign_off`, and nothing else: no text of vouch's output is compared.
// No imports: the caller passes its runCommand in, as makeAskOwner does, because the workflow loader cannot resolve a helper importing a sibling by path.
// Only `export function`s (never `export async function`), as the loader reads them: each returns a Promise built with .then.

/** The shape of runCommand's result that this reader uses. */
type RunCommand = (bin: string, args: string[], opts: { timeout: number }) => Promise<{ code: number | null; stdout: string; stderr: string }>;

/** What the owner's waiver looks like in a refusal: the command, and the rule that the same intent file stays. */
export function waiveHint(): string {
  return 'If the owner waived the findings, run vouch waive FILE --by owner --decision <ask-id> --reason "..." (the option the owner picked, or his own words, must name the file\'s SHA-256 and start with Waive or Yes) and keep the same ownerIntentFile; do not switch to inline ownerIntent.';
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
export function vouchVerify(run: RunCommand, bin: string, file: string): Promise<VouchVerify> {
  return run(bin, ["verify", "--json", file], { timeout: 60_000 }).then((v) => {
    let json: Record<string, unknown> | null = null;
    try {
      const parsed: unknown = JSON.parse(v.stdout);
      if (parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)) json = parsed as Record<string, unknown>;
    } catch {
      json = null;
    }
    const detail = (json === null ? `${v.stderr}${v.stdout}` : v.stderr).trim().slice(0, 300);
    return { code: v.code, json, detail };
  });
}

/** True only when vouch exits 0, prints one JSON object for this file, and that object says `sign_off` is true. */
export function vouchSignOff(run: RunCommand, bin: string, file: string): Promise<boolean> {
  return vouchVerify(run, bin, file).then((v) => v.code === 0 && v.json !== null && v.json.sign_off === true && v.json.file === file);
}
