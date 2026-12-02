// Native T3 workflows: 6 standing stewards + 1 deterministic hourly watchdog (M4).
// Every workflow checks ~/.config/agent-harness/schedule-approvals.yaml inside a journaled step (one-line kill switch).
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFileSync } from "node:child_process";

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
  brief: string;
}

const SCRATCH_PROJECT = path.join(os.homedir(), ".t3/scratch");
const SCOUT_MODEL = { instanceId: "seat-scout", model: "claude-haiku-5-5", options: [{ id: "effort", value: "xhigh" }] };

const STEWARDS: StewardSpec[] = [
  {
    name: "steward-budget",
    trigger: daily("08:00"),
    project: SCRATCH_PROJECT,
    brief:
      "Seat: Scout — Haiku 5.5 xhigh (via Claude Code)\n" +
      "Check ~/.local/state/agent-ops/agent-check.jsonl and recent OpenRouter/model usage logs for anomalies. " +
      "Report ONLY if spend or failure rate exceeds normal baseline; otherwise reply HEALTHY.",
  },
  {
    name: "steward-email",
    trigger: daily("08:30"),
    project: SCRATCH_PROJECT,
    brief:
      "Seat: Scout — Haiku 5.5 xhigh (via Claude Code)\n" +
      "Check actionable inbox items needing Michael's attention today. Summarize only urgent items; otherwise reply NONE.",
  },
  {
    name: "steward-homelab",
    trigger: daily("07:30"),
    project: SCRATCH_PROJECT,
    brief:
      "Seat: Scout — Haiku 5.5 xhigh (via Claude Code)\n" +
      "Check homelab cluster health (kubectl failed/CrashLoop pods, ArgoCD/Flux sync errors; repo ~/git/cartwmic-homelab-v2). " +
      "Report only real issues with exact pod/app names; otherwise reply HEALTHY.",
  },
  {
    name: "steward-backups",
    trigger: daily("07:00"),
    project: SCRATCH_PROJECT,
    brief:
      "Seat: Scout — Haiku 5.5 xhigh (via Claude Code)\n" +
      "Verify latest backup receipts across personal hosts and homelab volumes (repo ~/git/cartwmic-homelab-v2). " +
      "Report any missing or stale (>24h) backup; otherwise reply HEALTHY.",
  },
  {
    name: "steward-security",
    trigger: daily("09:00", { weekdays: [1] }),
    project: SCRATCH_PROJECT,
    brief:
      "Seat: Scout — Haiku 5.5 xhigh (via Claude Code)\n" +
      "Run a weekly security and pinned-dependency hygiene check on ~/.local/share/chezmoi and ~/git/cartwmic-homelab-v2. " +
      "Report actionable advisories only; otherwise reply HEALTHY.",
  },
  {
    name: "steward-dotfiles-hygiene",
    trigger: daily("09:30", { weekdays: [1, 4] }),
    project: SCRATCH_PROJECT,
    brief:
      "Seat: Scout — Haiku 5.5 xhigh (via Claude Code)\n" +
      "Check stale git worktrees, chezmoi drift (~/.local/share/chezmoi), and open dotfiles PRs. " +
      "Report actionable cleanup items only; otherwise reply HEALTHY.",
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

      const res = yield* agent("run-steward", {
        project: spec.project,
        model: SCOUT_MODEL,
        title: spec.name,
        brief: spec.brief,
        timeout: "10 minutes",
      });

      const reply = String(res?.value ?? "").trim();
      const needsAttention = reply.length > 0 && !/^(HEALTHY|NONE)\b/i.test(reply);
      if (needsAttention) {
        yield* ask("steward-alert", {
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
