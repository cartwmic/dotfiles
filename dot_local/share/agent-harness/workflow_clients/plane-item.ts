// The T3 workflows' client for `plane-item transition` (dot_local/bin/executable_plane-item). Personal profile only, like the workflows that import it.
//
// A workflow that names a `planeItem` moves that Plane work item to a state: In Progress when the build starts and after a merge, never Done. This never throws and never rejects:
// a missing binary, a timeout or a non-zero exit comes back as { ok: false } and the caller decides.
// The command runs through the caller's async runner (intent-check.ts `runCommand`, which wraps `execFile`), never the synchronous variant: T3 runs a workflow on the
// server's single Node event loop, and a blocked loop stalls every run.
import * as os from "node:os";
import * as path from "node:path";

export interface PlaneItemRunner {
  (bin: string, args: string[], opts: { timeout: number; input?: string }): Promise<{ code: number | null; stdout: string; stderr: string }>;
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

// Only compare revisions here. The next scheduled scan decides what a changed job needs.
export { boardUnchanged };
async function boardUnchanged(run: PlaneItemRunner, revisions: Record<string, string>): Promise<boolean> {
  const bin = planeItemBin(process.env.LEAD_NEXT_PLANE_BIN || process.env.WATCHDOG_PLANE_ITEM_BIN);
  for (const [key, revision] of Object.entries(revisions)) {
    const result = await run(bin, ["show", key, "--revision"], { timeout: 15_000 });
    if (!revision || result.code !== 0 || result.stdout.trim() !== revision) return false;
  }
  return true;
}

/** Moves `item` (PROJECT-SEQ) to the state named `state`; `group` is the fallback when no state has that name (the project's first state in that group). */
export function transitionPlaneItem(run: PlaneItemRunner, opts: { bin: string; item: string; state: string; group?: string; timeoutMs?: number }): Promise<PlaneItemResult> {
  return (async () => {
    try {
      const res = await run(opts.bin, ["transition", opts.item, "--state", opts.state, ...(opts.group ? ["--group", opts.group] : [])], { timeout: opts.timeoutMs ?? 60_000 });
      if (res.code === null) return { ok: false, detail: "could not run (missing binary or timeout)" };
      if (res.code !== 0) return { ok: false, detail: `exit ${res.code}` };
      return { ok: true, detail: "moved" };
    } catch (err) {
      return { ok: false, detail: String((err as Error)?.message ?? err).slice(0, 120) };
    }
  })();
}

/** Client for `plane-item show`, `comment` and `transition`. Nothing here throws: a failure is `unreachable` or `false`. */
export function makePlaneClient(run: PlaneItemRunner, bin: string, timeoutMs = 60_000) {
  return {
    show(key: string, opts?: { comments?: boolean }): Promise<{ status: "ok"; item: { key: string; state: string; group: string; comments: Array<{ id: string; created_at: string; text: string }> } } | { status: "missing" } | { status: "unreachable" }> {
      return (async () => {
        try {
          const res = await run(bin, ["show", key, ...(opts?.comments === false ? ["--no-comments"] : [])], { timeout: timeoutMs });
          if (res.code === 3) return { status: "missing" as const };
          if (res.code !== 0) return { status: "unreachable" as const };
          const j = JSON.parse(res.stdout);
          if (!j || typeof j.group !== "string" || !Array.isArray(j.comments)) return { status: "unreachable" as const };
          return { status: "ok" as const, item: { key: String(j.key ?? key), state: String(j.state ?? ""), group: j.group, comments: j.comments } };
        } catch {
          return { status: "unreachable" as const };
        }
      })();
    },
    comment(key: string, text: string): Promise<boolean> {
      return (async () => {
        try {
          const res = await run(bin, ["comment", key, "--text", "-"], { timeout: timeoutMs, input: text });
          return res.code === 0;
        } catch {
          return false;
        }
      })();
    },
    transition(key: string, state: string, group: string): Promise<PlaneItemResult> {
      return transitionPlaneItem(run, { bin, item: key, state, group, timeoutMs });
    },
  };
}
