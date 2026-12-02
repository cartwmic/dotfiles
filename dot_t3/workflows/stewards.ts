// Native T3 workflows: 6 standing stewards + 1 deterministic hourly watchdog (M4).
// Every workflow checks ~/.config/agent-harness/schedule-approvals.yaml before running (one-line kill switch).
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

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

function isScheduleEnabled(name: string): boolean {
  try {
    const raw = fs.readFileSync(APPROVALS_PATH, "utf8");
    const sectionRe = new RegExp(`^  ${name}:\\n([\\s\\S]*?)(?=^  \\S|\\Z)`, "m");
    const match = raw.match(sectionRe);
    if (!match) return false;
    return /^\s+enabled:\s*true\s*$/m.test(match[1]);
  } catch {
    return false;
  }
}

function logRun(name: string, outcome: string, durationMs: number, detail = ""): void {
  fs.mkdirSync(path.dirname(LOG_PATH), { recursive: true });
  fs.appendFileSync(
    LOG_PATH,
    JSON.stringify({
      utc: new Date().toISOString(),
      workflow: name,
      action: "scheduled-run",
      outcome,
      duration_ms: durationMs,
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

const STEWARDS: StewardSpec[] = [
  {
    name: "steward-budget",
    trigger: daily("08:00"),
    project: os.homedir(),
    brief:
      "Seat: Scout — Haiku 5.5 xhigh (via Claude Code)\n" +
      "Check ~/.local/state/agent-ops/agent-check.jsonl and recent OpenRouter/model usage logs for anomalies. " +
      "Report ONLY if spend or failure rate exceeds normal baseline; otherwise reply HEALTHY.",
  },
  {
    name: "steward-email",
    trigger: daily("08:30"),
    project: os.homedir(),
    brief:
      "Seat: Scout — Haiku 5.5 xhigh (via Claude Code)\n" +
      "Check actionable inbox items needing Michael's attention today. Summarize only urgent items; otherwise reply NONE.",
  },
  {
    name: "steward-homelab",
    trigger: daily("07:30"),
    project: path.join(os.homedir(), "git/cartwmic-homelab-v2"),
    brief:
      "Seat: Scout — Haiku 5.5 xhigh (via Claude Code)\n" +
      "Check homelab cluster health (kubectl failed/CrashLoop pods, Flux kustomization errors). " +
      "Report only real issues with exact pod/kustomization names; otherwise reply HEALTHY.",
  },
  {
    name: "steward-backups",
    trigger: daily("07:00"),
    project: path.join(os.homedir(), "git/cartwmic-homelab-v2"),
    brief:
      "Seat: Scout — Haiku 5.5 xhigh (via Claude Code)\n" +
      "Verify latest backup receipts across personal hosts and homelab volumes. " +
      "Report any missing or stale (>24h) backup; otherwise reply HEALTHY.",
  },
  {
    name: "steward-security",
    trigger: daily("09:00", { weekdays: [1] }),
    project: path.join(os.homedir(), ".local/share/chezmoi"),
    brief:
      "Seat: Scout — Haiku 5.5 xhigh (via Claude Code)\n" +
      "Run a weekly security and pinned-dependency hygiene check on dotfiles and homelab. " +
      "Report actionable advisories only; otherwise reply HEALTHY.",
  },
  {
    name: "steward-dotfiles-hygiene",
    trigger: daily("09:30", { weekdays: [1, 4] }),
    project: path.join(os.homedir(), ".local/share/chezmoi"),
    brief:
      "Seat: Scout — Haiku 5.5 xhigh (via Claude Code)\n" +
      "Check stale git worktrees, chezmoi drift, and open dotfiles PRs. " +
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
      const t0 = Date.now();
      const gate = yield* step(
        "check-approval",
        { returns: Schema.Struct({ enabled: Schema.Boolean }) },
        Effect.fn(function* () {
          return { enabled: isScheduleEnabled(spec.name) };
        }),
      );
      if (!gate.enabled) {
        logRun(spec.name, "skipped-disabled", Date.now() - t0);
        return { outcome: "skipped-disabled", summary: "Disabled in schedule-approvals.yaml" };
      }

      const res = yield* agent("run-steward", {
        project: spec.project,
        model: "claude-haiku-5-5",
        title: spec.name,
        brief: spec.brief,
        timeout: "10 minutes",
      });

      const reply = String(res?.reply ?? "").trim();
      const needsAttention = reply.length > 0 && !/^(HEALTHY|NONE)\b/i.test(reply);
      if (needsAttention) {
        yield* ask("steward-alert", {
          title: `${spec.name} flagged an item`,
          choices: [
            { value: "ack", description: "Acknowledge" },
            { value: "investigate", description: "Needs follow-up", requireReason: true },
          ],
        });
      }

      const outcome = needsAttention ? "flagged" : "healthy";
      logRun(spec.name, outcome, Date.now() - t0, reply);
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
    const t0 = Date.now();
    const check = yield* step(
      "scan-recent-logs",
      {
        returns: Schema.Struct({
          enabled: Schema.Boolean,
          errorsLastHour: Schema.Number,
        }),
      },
      Effect.fn(function* () {
        if (!isScheduleEnabled("watchdog-hourly")) {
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
      logRun("watchdog-hourly", "skipped-disabled", Date.now() - t0);
      return { outcome: "skipped-disabled", errorsLastHour: 0 };
    }

    if (check.errorsLastHour >= 5) {
      yield* ask("watchdog-error-spike", {
        title: `Watchdog: ${check.errorsLastHour} agent-check errors in the last hour`,
        choices: [
          { value: "ack", description: "Acknowledge" },
          { value: "disable-all", description: "Disable all checks (`agent-check mode all off`)" },
        ],
      });
      logRun("watchdog-hourly", "alerted", Date.now() - t0, `errors=${check.errorsLastHour}`);
      return { outcome: "alerted", errorsLastHour: check.errorsLastHour };
    }

    logRun("watchdog-hourly", "healthy", Date.now() - t0, `errors=${check.errorsLastHour}`);
    return { outcome: "healthy", errorsLastHour: check.errorsLastHour };
  }),
);
