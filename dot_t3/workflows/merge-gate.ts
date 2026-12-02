// Native T3 workflow: PR merge gate (M3).
// Waits for checks, runs deterministic repo/CI check inside step(), asks Michael on shared repos, and merges only when checks pass.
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

function appendWorkflowLog(entry: Record<string, unknown>): void {
  fs.mkdirSync(path.dirname(LOG_PATH), { recursive: true });
  fs.appendFileSync(
    LOG_PATH,
    JSON.stringify({ utc: new Date().toISOString(), workflow: "merge-gate", ...entry }) + "\n",
    "utf8",
  );
}

export function checksAreClean(rollup: unknown): { ok: boolean; detail: string } {
  if (!Array.isArray(rollup)) return { ok: true, detail: "no-checks" };
  const bad = rollup.filter((c: Record<string, unknown>) => {
    if (!c || typeof c !== "object") return true;
    // GitHub StatusContext uses `state` (SUCCESS | FAILURE | ERROR | PENDING | EXPECTED)
    if ("state" in c && c.state !== undefined) {
      return String(c.state).toUpperCase() !== "SUCCESS";
    }
    // GitHub CheckRun uses `status` + `conclusion` (fail closed on missing/non-passing conclusion)
    const status = String(c.status ?? "").toUpperCase();
    const conclusion = String(c.conclusion ?? "").toUpperCase();
    if (status !== "COMPLETED") return true;
    return !["SUCCESS", "SKIPPED", "NEUTRAL"].includes(conclusion);
  });
  if (bad.length > 0) {
    return { ok: false, detail: `${bad.length} failing/pending check(s)` };
  }
  return { ok: true, detail: `${rollup.length} check(s) passed` };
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
    const prRef = { project: payload.project, url: payload.prUrl };
    const method = payload.mergeMethod ?? "squash";

    const standingOpt = yield* pullRequests.wait("wait-checks", prRef, {
      until: "checks",
      timeout: "30 minutes",
    });

    if (Option.isNone(standingOpt)) {
      yield* step(
        "log-timeout",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog({ action: "merge-gate", prUrl: payload.prUrl, bar: payload.bar, outcome: "checks-timeout" });
          return { ok: true };
        }),
      );
      return { merged: false, outcome: "blocked: checks timed out", prUrl: payload.prUrl };
    }

    const standing = standingOpt.value;
    if (
      (standing?.state && standing.state !== "open") ||
      standing?.checks === "failing" ||
      standing?.checks === "pending"
    ) {
      const reason = `state=${standing?.state ?? "unknown"} checks=${standing?.checks ?? "unknown"}`;
      yield* step(
        "log-standing-blocked",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog({ action: "merge-gate", prUrl: payload.prUrl, bar: payload.bar, outcome: "blocked", detail: reason });
          return { ok: true };
        }),
      );
      return { merged: false, outcome: `blocked: ${reason}`, prUrl: payload.prUrl };
    }

    const prInfo = yield* step(
      "read-and-verify-pr",
      {
        returns: Schema.Struct({
          ok: Schema.Boolean,
          title: Schema.String,
          detail: Schema.String,
        }),
      },
      Effect.gen(function* () {
        const pr = yield* pullRequests.read(prRef);
        const title = String(pr?.title ?? payload.prUrl);
        try {
          const out = execFileSync(
            "gh",
            ["pr", "view", payload.prUrl, "--json", "mergeable,state,statusCheckRollup"],
            { encoding: "utf8", timeout: 15_000 },
          );
          const parsed = JSON.parse(out);
          if (parsed.state !== "OPEN") {
            return { ok: false, title, detail: `state=${parsed.state}` };
          }
          if (parsed.mergeable !== "MERGEABLE") {
            return { ok: false, title, detail: `mergeable=${parsed.mergeable}` };
          }
          const chk = checksAreClean(parsed.statusCheckRollup);
          if (!chk.ok) {
            return { ok: false, title, detail: chk.detail };
          }
          return { ok: true, title, detail: `mergeable; ${chk.detail}` };
        } catch (err) {
          return { ok: false, title, detail: String(err).slice(0, 200) };
        }
      }),
    );

    if (!prInfo.ok) {
      yield* step(
        "log-blocked",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog({
            action: "merge-gate",
            prUrl: payload.prUrl,
            bar: payload.bar,
            outcome: "blocked",
            detail: prInfo.detail,
          });
          return { ok: true };
        }),
      );
      return { merged: false, outcome: `blocked: ${prInfo.detail}`, prUrl: payload.prUrl };
    }

    if (payload.bar === "shared") {
      const decisionOpt = yield* ask("approve-merge", {
        title: `Merge shared PR (${method}): ${prInfo.title}?`,
        links: [{ label: "Pull Request", url: payload.prUrl }],
        choices: [
          { value: "merge", description: `Checks passed (${prInfo.detail}) — ${method} and merge now` },
          { value: "hold", description: "Hold merge for changes", requireReason: true },
        ],
      });
      const choice = Option.isSome(decisionOpt) ? decisionOpt.value.choice : "timeout";
      if (choice !== "merge") {
        yield* step(
          "log-held",
          { returns: Schema.Struct({ ok: Schema.Boolean }) },
          Effect.gen(function* () {
            appendWorkflowLog({ action: "merge-gate", prUrl: payload.prUrl, bar: payload.bar, outcome: `held:${choice}` });
            return { ok: true };
          }),
        );
        return { merged: false, outcome: `held:${choice}`, prUrl: payload.prUrl };
      }
    }

    yield* step(
      "merge-pr",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        yield* pullRequests.act(prRef, "merge", { mergeMethod: method });
        appendWorkflowLog({
          action: "merge-gate",
          prUrl: payload.prUrl,
          bar: payload.bar,
          outcome: "merged",
          detail: prInfo.detail,
        });
        return { ok: true };
      }),
    );

    return { merged: true, outcome: "merged", prUrl: payload.prUrl };
  }),
);
