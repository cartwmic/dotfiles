// Native T3 workflow: PR merge gate (M3).
// Waits for checks, runs deterministic repo/CI check inside step(), asks Michael on shared repos, and merges only when checks pass.
// When the payload names an `intentFile` that exists, `agent-check intent` (MERGE_GATE_AGENT_CHECK_BIN overrides the binary) compares the PR's changed files
// with the owner's intent before the merge, and before the owner is asked. Only its refusal stops the merge ("intent-blocked"); an error or a warning is logged and the merge goes on.
// When the payload names a `planeItem` (PROJECT-SEQ), `plane-item transition` (MERGE_GATE_PLANE_ITEM_BIN overrides the binary) moves it to Done after a successful merge; Plane being down is logged and never changes the merge result.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFileSync } from "node:child_process";
import { agentCheckBin, runAgentCheckIntent, runCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { planeItemBin, transitionPlaneItem } from "../../.local/share/agent-harness/workflow_clients/plane-item.ts";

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
      intentFile: Schema.optionalKey(Schema.String),
      planeItem: Schema.optionalKey(Schema.String),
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
    intentFile?: string;
    planeItem?: string;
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

    // The owner's intent, when the caller gave a file: ask `agent-check intent` before the owner is asked to approve, so a PR that dropped intent is not offered for merge.
    // The file's existence is read inside the step, so a durable replay after the owner's answer reads the recorded result, not the disk.
    if (payload.intentFile) {
      const intentFile = payload.intentFile;
      const intent = yield* step(
        "check-intent",
        { returns: Schema.Struct({ outcome: Schema.String, detail: Schema.String }) },
        Effect.gen(function* () {
          if (!fs.existsSync(intentFile)) return { outcome: "skipped", detail: "intent file does not exist" };
          const t0 = Date.now();
          const res = yield* Effect.promise(async () => {
            try {
              // What the PR delivered: its changed files with their line counts, read without blocking the event loop.
              const view = await runCommand("gh", ["pr", "view", payload.prUrl, "--json", "files"], { timeout: 15_000 });
              const files = JSON.parse(view.stdout).files as Array<{ path: string; additions: number; deletions: number }>;
              const delivered = files.map((f) => `${f.path} | +${f.additions} -${f.deletions}`).join("\n");
              if (!delivered) return { outcome: "error" as const, detail: "diff stat unavailable" };
              return await runAgentCheckIntent({
                bin: agentCheckBin(process.env.MERGE_GATE_AGENT_CHECK_BIN),
                ownerIntent: await fs.promises.readFile(intentFile, "utf8"),
                delivered,
                turnKey: `merge-gate:${payload.prUrl}`,
              });
            } catch {
              return { outcome: "error" as const, detail: "diff stat or intent file unreadable" };
            }
          });
          appendWorkflowLog({ action: "check-intent", prUrl: payload.prUrl, bar: payload.bar, outcome: res.outcome, detail: res.detail, duration_ms: Date.now() - t0 });
          return { outcome: res.outcome, detail: res.detail };
        }),
      );
      if (intent.outcome === "blocked") {
        return { merged: false, outcome: "intent-blocked", prUrl: payload.prUrl };
      }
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

    // After the merge, in a step of its own so a replay never merges twice and never moves the item twice. Async and fail-open.
    const planeItem = payload.planeItem?.trim() ?? "";
    if (planeItem) {
      yield* step(
        "plane-done",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          const t0 = Date.now();
          const res = yield* Effect.promise(() =>
            transitionPlaneItem(runCommand, { bin: planeItemBin(process.env.MERGE_GATE_PLANE_ITEM_BIN), item: planeItem, state: "Done" }),
          );
          appendWorkflowLog({
            action: "plane-done",
            prUrl: payload.prUrl,
            bar: payload.bar,
            outcome: res.ok ? "moved" : "failed",
            detail: res.ok ? planeItem : `${planeItem}: ${res.detail}`,
            duration_ms: Date.now() - t0,
          });
          return { ok: res.ok };
        }),
      );
    }

    return { merged: true, outcome: "merged", prUrl: payload.prUrl };
  }),
);
