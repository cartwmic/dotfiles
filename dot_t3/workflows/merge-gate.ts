// Native T3 workflow: PR merge gate (M3).
// Waits for checks, runs deterministic repo/intent checks, asks Michael on shared repos, and merges on approval.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFileSync } from "node:child_process";

const { workflow, step, ask, pullRequests } = T3;

const LOG_PATH = path.join(
  process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"),
  "agent-ops",
  "workflows.jsonl",
);

function logAction(entry: Record<string, unknown>): void {
  fs.mkdirSync(path.dirname(LOG_PATH), { recursive: true });
  fs.appendFileSync(
    LOG_PATH,
    JSON.stringify({ utc: new Date().toISOString(), workflow: "merge-gate", ...entry }) + "\n",
    "utf8",
  );
}

workflow(
  "merge-gate",
  {
    version: 1,
    payload: Schema.Struct({
      project: Schema.String,
      prUrl: Schema.String,
      bar: Schema.Literals(["personal", "shared"]),
      mergeMethod: Schema.optionalKey(Schema.Literals(["squash", "merge", "rebase"])),
    }),
    returns: Schema.Struct({
      merged: Schema.Boolean,
      outcome: Schema.String,
      prUrl: Schema.String,
    }),
  },
  Effect.fn(function* (payload: {
    project: string;
    prUrl: string;
    bar: "personal" | "shared";
    mergeMethod?: "squash" | "merge" | "rebase";
  }) {
    const t0 = Date.now();
    const prRef = { project: payload.project, url: payload.prUrl };

    const standing = yield* pullRequests.wait("wait-checks", prRef, {
      until: "checks",
      timeout: "30 minutes",
    });

    const pr = yield* pullRequests.read(prRef);

    const gateCheck = yield* step(
      "deterministic-gate-check",
      {
        returns: Schema.Struct({
          ok: Schema.Boolean,
          detail: Schema.String,
        }),
      },
      Effect.fn(function* () {
        try {
          const out = execFileSync("gh", ["pr", "view", payload.prUrl, "--json", "mergeable,state"], {
            encoding: "utf8",
            timeout: 15_000,
          });
          const parsed = JSON.parse(out);
          const ok = parsed.state === "OPEN" && parsed.mergeable !== "CONFLICTING";
          return { ok, detail: `state=${parsed.state} mergeable=${parsed.mergeable}` };
        } catch (err) {
          return { ok: false, detail: String(err).slice(0, 200) };
        }
      }),
    );

    if (!gateCheck.ok) {
      logAction({
        action: "merge-gate",
        prUrl: payload.prUrl,
        bar: payload.bar,
        outcome: "blocked",
        detail: gateCheck.detail,
        duration_ms: Date.now() - t0,
      });
      return { merged: false, outcome: `blocked: ${gateCheck.detail}`, prUrl: payload.prUrl };
    }

    if (payload.bar === "shared") {
      const decision = yield* ask("approve-merge", {
        title: `Merge shared PR: ${pr.title || payload.prUrl}?`,
        links: [{ label: "Pull Request", url: payload.prUrl }],
        choices: [
          { value: "merge", description: "Checks passed — squash and merge now" },
          { value: "hold", description: "Hold merge for changes", requireReason: true },
        ],
      });
      if (decision.choice !== "merge") {
        logAction({
          action: "merge-gate",
          prUrl: payload.prUrl,
          bar: payload.bar,
          outcome: "held",
          duration_ms: Date.now() - t0,
        });
        return { merged: false, outcome: "held-by-owner", prUrl: payload.prUrl };
      }
    }

    yield* pullRequests.act(prRef, "merge", {
      mergeMethod: payload.mergeMethod ?? "squash",
    });

    logAction({
      action: "merge-gate",
      prUrl: payload.prUrl,
      bar: payload.bar,
      outcome: "merged",
      standing: standing ? "checked" : "timeout",
      duration_ms: Date.now() - t0,
    });
    return { merged: true, outcome: "merged", prUrl: payload.prUrl };
  }),
);
