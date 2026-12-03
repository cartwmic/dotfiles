// The T3 workflows' client for `plane-item transition` (dot_local/bin/executable_plane-item). Personal profile only, like the workflows that import it.
//
// A workflow that names a `planeItem` moves that Plane work item to a state: In Progress when the build starts, Done after the merge. Plane being down must never
// stop code work, so this never throws and never rejects: a missing binary, a timeout or a non-zero exit comes back as { ok: false } and the caller logs it and goes on.
// The command runs through the caller's async runner (intent-check.ts `runCommand`, which wraps `execFile`), never the synchronous variant: T3 runs a workflow on the
// server's single Node event loop, and a blocked loop stalls every run.
import * as os from "node:os";
import * as path from "node:path";

export interface PlaneItemRunner {
  (bin: string, args: string[], opts: { timeout: number }): Promise<{ code: number | null; stdout: string; stderr: string }>;
}

export interface PlaneItemResult {
  ok: boolean;
  /** One short machine-readable reason; never what Plane or the command printed. */
  detail: string;
}

/** The plane-item binary: `override` (a test's stand-in) when set, else the personal install. */
export function planeItemBin(override: string | undefined): string {
  return override || path.join(os.homedir(), ".local/bin/plane-item");
}

/** Moves `item` (PROJECT-SEQ) to the state named `state`. */
export function transitionPlaneItem(run: PlaneItemRunner, opts: { bin: string; item: string; state: string; timeoutMs?: number }): Promise<PlaneItemResult> {
  return (async () => {
    try {
      const res = await run(opts.bin, ["transition", opts.item, "--state", opts.state], { timeout: opts.timeoutMs ?? 60_000 });
      if (res.code === null) return { ok: false, detail: "could not run (missing binary or timeout)" };
      if (res.code !== 0) return { ok: false, detail: `exit ${res.code}` };
      return { ok: true, detail: "moved" };
    } catch (err) {
      return { ok: false, detail: String((err as Error)?.message ?? err).slice(0, 120) };
    }
  })();
}
