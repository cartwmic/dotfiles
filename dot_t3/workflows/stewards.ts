// Native T3 workflows: 6 standing stewards, each on its own durable T3 thread, + 1 deterministic hourly watchdog (M4, F1.2).
// The scout model comes from seats/models.json. Every workflow checks ~/.config/agent-harness/schedule-approvals.yaml inside a journaled step (one-line kill switch).
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFileSync } from "node:child_process";
import { loadSeatModels, modelOf } from "../../.local/share/agent-harness/seats/load-seat-models.ts";

const { workflow, step, agent, ask, daily, every } = T3;

const APPROVALS_PATH = path.join(
  process.env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config"),
  "agent-harness",
  "schedule-approvals.yaml",
);
const LOG_PATH = path.join(
  process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"),
  "agent-ops",
  "workflows.jsonl",
);

export function isScheduleEnabledInText(raw: string, name: string): boolean {
  const lines = raw.split(/\r?\n/);
  let inTarget = false;
  for (const line of lines) {
    const header = line.match(/^  ([A-Za-z0-9_-]+):\s*$/);
    if (header) {
      if (inTarget) return false;
      inTarget = header[1] === name;
      continue;
    }
    if (inTarget && /^\S/.test(line)) {
      return false;
    }
    if (inTarget && /^\s+enabled:\s*true\s*$/.test(line)) {
      return true;
    }
  }
  return false;
}

function isScheduleEnabled(name: string): boolean {
  try {
    return isScheduleEnabledInText(fs.readFileSync(APPROVALS_PATH, "utf8"), name);
  } catch {
    return false;
  }
}

function appendWorkflowLog(name: string, outcome: string, detail = ""): void {
  fs.mkdirSync(path.dirname(LOG_PATH), { recursive: true });
  fs.appendFileSync(
    LOG_PATH,
    JSON.stringify({
      utc: new Date().toISOString(),
      workflow: name,
      action: "scheduled-run",
      outcome,
      detail: detail.slice(0, 240),
    }) + "\n",
    "utf8",
  );
}

interface StewardSpec {
  name: string;
  trigger: unknown;
  project: string;
  task: string;
}

const SCRATCH_PROJECT = path.join(os.homedir(), ".t3/scratch");

// One durable T3 thread per steward: its id is kept here so each day's run continues the same thread and the thread is the steward's history.
function stewardThreadsPath(): string {
  return (
    process.env.STEWARD_THREADS_PATH ||
    path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"), "agent-ops", "steward-threads.json")
  );
}

function readStewardThreads(): Record<string, string> {
  const file = stewardThreadsPath();
  if (!fs.existsSync(file)) return {};
  try {
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    return raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
  } catch (err) {
    appendWorkflowLog("stewards", "threads-file-corrupt", String((err as Error).message ?? err));
    return {};
  }
}

// Write to a temp file in the same folder, then rename it over the real one: a reader never sees half a file.
function saveStewardThread(name: string, threadId: string): void {
  const file = stewardThreadsPath();
  const next = { ...readStewardThreads(), [name]: threadId };
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(next, null, 2) + "\n", "utf8");
  fs.renameSync(tmp, file);
}

const REPLY_RULE = "Reply HEALTHY if there is nothing to report, otherwise report only what needs Michael, with exact names and sources.";

const STEWARDS: StewardSpec[] = [
  {
    name: "steward-alert",
    trigger: daily("08:15"),
    project: SCRATCH_PROJECT,
    task:
      "Triage the homelab and agent alerts and anomalies since yesterday: read ~/.local/state/agent-ops/*.jsonl and any alert logs you can reach. " +
      `Read-only: change nothing. ${REPLY_RULE}`,
  },
  {
    name: "steward-budget",
    trigger: daily("08:00"),
    project: SCRATCH_PROJECT,
    task:
      "Check ~/.local/state/agent-ops/agent-check.jsonl and recent OpenRouter/model usage logs for anomalies. " +
      "Report ONLY if spend or failure rate exceeds the normal baseline; otherwise reply HEALTHY.",
  },
  {
    name: "steward-retro",
    trigger: daily("09:00", { weekdays: [1] }),
    project: SCRATCH_PROJECT,
    task:
      "Weekly retro of the last 7 days of agent work: find recurring mistakes and friction (the same correction twice, repeated review findings, failed or stalled runs) " +
      "from ~/.local/state/agent-ops/*.jsonl and recent session records. Read-only: change nothing. Name each pattern with evidence and a suggested fix; otherwise reply NONE.",
  },
  {
    name: "steward-board-grooming",
    trigger: daily("08:30"),
    project: SCRATCH_PROJECT,
    task:
      "Daily board hygiene on GitHub and Plane: stale PRs and issues, items with no owner or no next step, and drift between a PR and its issue. " +
      `Read-only: change nothing. List each item with its link. ${REPLY_RULE}`,
  },
  {
    name: "steward-homelab",
    trigger: daily("07:30"),
    project: SCRATCH_PROJECT,
    task:
      "Check homelab cluster health: failed or CrashLoop pods, Flux/ArgoCD reconciliation errors (repo ~/git/cartwmic-homelab-v2). " +
      "Read-only: use read-only kubectl (get, describe, logs) and inspection only, and NEVER the cluster-admin `kubectl.sh`. " +
      "Report only real issues with exact pod/app names; otherwise reply HEALTHY.",
  },
  {
    name: "steward-x-list",
    trigger: daily("09:00"),
    project: SCRATCH_PROJECT,
    task:
      "Daily reading digest from Michael's X list: the posts of the last 24 hours worth his time, each with its link and one line on why. " +
      "Read-only: never post, like, follow or message. If you cannot reach the list, say so in one line. If nothing is worth reading, reply NONE.",
  },
];

for (const spec of STEWARDS) {
  workflow(
    spec.name,
    {
      version: 1,
      payload: Schema.Struct({}),
      returns: Schema.Struct({ outcome: Schema.String, summary: Schema.String }),
      triggers: [spec.trigger],
    },
    Effect.fn(function* () {
      const gate = yield* step(
        "check-approval",
        { returns: Schema.Struct({ enabled: Schema.Boolean }) },
        Effect.gen(function* () {
          const enabled = isScheduleEnabled(spec.name);
          if (!enabled) appendWorkflowLog(spec.name, "skipped-disabled");
          return { enabled };
        }),
      );
      if (!gate.enabled) {
        return { outcome: "skipped-disabled", summary: "Disabled in schedule-approvals.yaml" };
      }

      // The scout seat's model comes from seats/models.json, and the steward's saved thread from steward-threads.json, both read in one journaled step.
      // A missing or invalid seats/models.json ends this run only; the other workflows in this file are not affected.
      const loaded = yield* step(
        "load-steward-thread",
        { returns: Schema.Struct({ ok: Schema.Boolean, detail: Schema.String, scoutJson: Schema.String, label: Schema.String, threadId: Schema.String }) },
        Effect.gen(function* () {
          try {
            const scout = loadSeatModels().scout;
            const rawId = readStewardThreads()[spec.name];
            const threadId = typeof rawId === "string" ? rawId.trim() : "";
            return { ok: true, detail: "", scoutJson: JSON.stringify(modelOf(scout)), label: scout.label, threadId };
          } catch (err) {
            const detail = String((err as Error).message ?? err).slice(0, 240);
            appendWorkflowLog(spec.name, "config-failed", detail);
            return { ok: false, detail, scoutJson: "", label: "", threadId: "" };
          }
        }),
      );
      if (!loaded.ok) {
        return { outcome: "config-failed", summary: loaded.detail };
      }
      const scoutModel = JSON.parse(loaded.scoutJson);
      const brief = `Seat: Scout — ${loaded.label}\n${spec.task}`;
      const fresh = { project: spec.project, model: scoutModel, title: spec.name, brief, timeout: "10 minutes" };

      // Continue the saved thread.
      // - If the turn failed on a live thread (`reused.thread` is attached, e.g. 10-minute timeout or transient provider error),
      //   keep the saved threadId, log `turn-failed`, and stop without spawning a second thread.
      // - Only when the thread itself could not be started (`!reused.thread`, e.g. deleted thread) fall back to `run-steward-new-thread`.
      let res: { value?: unknown; thread?: { threadId?: string } } | undefined;
      if (loaded.threadId) {
        const reused = yield* agent.try("run-steward", { thread: { threadId: loaded.threadId }, brief, timeout: "10 minutes" });
        if (reused.outcome === "done") {
          res = reused;
        } else if (reused.thread?.threadId) {
          const reason = String(reused.reason ?? "turn failed");
          yield* step(
            "log-turn-failed",
            { returns: Schema.Struct({ ok: Schema.Boolean }) },
            Effect.gen(function* () {
              appendWorkflowLog(spec.name, "turn-failed", reason);
              return { ok: true };
            }),
          );
          return { outcome: "failed", summary: reason.slice(0, 500) };
        } else {
          yield* step(
            "log-thread-lost",
            { returns: Schema.Struct({ ok: Schema.Boolean }) },
            Effect.gen(function* () {
              appendWorkflowLog(spec.name, "thread-reuse-failed", reused.reason);
              return { ok: true };
            }),
          );
        }
      }
      if (!res) {
        res = yield* agent(loaded.threadId ? "run-steward-new-thread" : "run-steward", fresh);
      }

      const threadId = String(res?.thread?.threadId ?? "");
      yield* step(
        "save-steward-thread",
        { returns: Schema.Struct({ saved: Schema.Boolean }) },
        Effect.gen(function* () {
          if (!threadId || threadId === loaded.threadId) return { saved: false };
          saveStewardThread(spec.name, threadId);
          return { saved: true };
        }),
      );

      const reply = String(res?.value ?? "").trim();
      const needsAttention = reply.length > 0 && !/^(HEALTHY|NONE)\b/i.test(reply);
      if (needsAttention) {
        yield* ask("steward-flag", {
          title: `${spec.name}: ${reply.slice(0, 140)}`,
          choices: [
            { value: "ack", description: "Acknowledge" },
            { value: "investigate", description: "Needs follow-up", requireReason: true },
          ],
        });
      }

      const outcome = needsAttention ? "flagged" : "healthy";
      yield* step(
        "log-result",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog(spec.name, outcome, reply);
          return { ok: true };
        }),
      );
      return { outcome, summary: reply.slice(0, 500) };
    }),
  );
}

// Deterministic hourly watchdog: zero model calls unless a threshold is breached.
workflow(
  "watchdog-hourly",
  {
    version: 1,
    payload: Schema.Struct({}),
    returns: Schema.Struct({ outcome: Schema.String, errorsLastHour: Schema.Number }),
    triggers: [every("1 hour")],
  },
  Effect.fn(function* () {
    const check = yield* step(
      "scan-recent-logs",
      {
        returns: Schema.Struct({
          enabled: Schema.Boolean,
          errorsLastHour: Schema.Number,
        }),
      },
      Effect.gen(function* () {
        if (!isScheduleEnabled("watchdog-hourly")) {
          appendWorkflowLog("watchdog-hourly", "skipped-disabled");
          return { enabled: false, errorsLastHour: 0 };
        }
        const cutoff = Date.now() - 3_600_000;
        const logFile = path.join(path.dirname(LOG_PATH), "agent-check.jsonl");
        let errors = 0;
        if (fs.existsSync(logFile)) {
          for (const line of fs.readFileSync(logFile, "utf8").split("\n")) {
            if (!line.trim()) continue;
            try {
              const row = JSON.parse(line);
              const ts = Date.parse(row.utc || "");
              if (ts >= cutoff && (row.outcome === "error-let-through" || row.outcome === "error")) {
                errors += 1;
              }
            } catch {
              // ignore malformed lines
            }
          }
        }
        return { enabled: true, errorsLastHour: errors };
      }),
    );

    if (!check.enabled) {
      return { outcome: "skipped-disabled", errorsLastHour: 0 };
    }

    if (check.errorsLastHour >= 5) {
      const choiceOpt = yield* ask("watchdog-error-spike", {
        title: `Watchdog: ${check.errorsLastHour} agent-check errors in the last hour`,
        choices: [
          { value: "ack", description: "Acknowledge" },
          { value: "disable-all", description: "Disable all checks (`agent-check mode all off`)" },
        ],
      });
      const choice = Option.isSome(choiceOpt) ? choiceOpt.value.choice : "timeout";
      yield* step(
        "handle-watchdog-choice",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          if (choice === "disable-all") {
            const bin = path.join(os.homedir(), ".local/bin/agent-check");
            if (fs.existsSync(bin)) {
              execFileSync(bin, ["mode", "all", "off"], { timeout: 5_000 });
            }
          }
          appendWorkflowLog("watchdog-hourly", `alerted:${choice}`, `errors=${check.errorsLastHour}`);
          return { ok: true };
        }),
      );
      return { outcome: `alerted:${choice}`, errorsLastHour: check.errorsLastHour };
    }

    yield* step(
      "log-healthy",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        appendWorkflowLog("watchdog-hourly", "healthy", `errors=${check.errorsLastHour}`);
        return { ok: true };
      }),
    );
    return { outcome: "healthy", errorsLastHour: check.errorsLastHour };
  }),
);
