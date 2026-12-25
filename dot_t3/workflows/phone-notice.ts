// Non-scheduled durable timer workflow for phone notices (personal profile, no standing schedule).
// Started on demand by `phone-notice arm` when an owner question opens, or by `phone-notice check`
// when a quiet window or ten-minute wait rolls over. Uses T3's durable sleep so no daemon or cron is needed.
import { runCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { phoneNoticeBin, safeWorkflowRow } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";

const { workflow, step, sleep } = T3;
const MAX_WAIT_SEC = 86400;
const RETRY_BACKOFF_SEC = [120, 300, 900, 1800, 3600];

export function computeWaitSeconds(wakeAtMs: number, nowMs: number): number {
  if (!Number.isFinite(wakeAtMs) || !Number.isFinite(nowMs)) return 0;
  const diff = Math.ceil((wakeAtMs - nowMs) / 1000);
  if (diff <= 0) return 0;
  return Math.min(MAX_WAIT_SEC, diff);
}

function fallbackRetrySec(attempt: number): number {
  return RETRY_BACKOFF_SEC[Math.max(0, Math.min(attempt, RETRY_BACKOFF_SEC.length - 1))];
}

workflow(
  "phone-notice",
  {
    version: 1,
    payload: Schema.Struct({
      wakeAtMs: Schema.Number,
      wakeKey: Schema.optionalKey(Schema.String),
      expectRun: Schema.optionalKey(Schema.String),
      expectAttempt: Schema.optionalKey(Schema.Number),
    }),
    returns: Schema.Struct({
      outcome: Schema.String,
    }),
  },
  Effect.fn(function* (payload: { wakeAtMs: number; wakeKey?: string; expectRun?: string; expectAttempt?: number }) {
    const plan = yield* step(
      "compute-wait",
      { returns: Schema.Struct({ waitSec: Schema.Number }) },
      Effect.gen(function* () {
        return { waitSec: computeWaitSeconds(payload.wakeAtMs, Date.now()) };
      }),
    );

    if (plan.waitSec > 0) {
      yield* sleep("wait", `${plan.waitSec} seconds`);
    }

    let attempt = 0;
    while (true) {
      const stepName = attempt === 0 ? "run-check" : `run-check-${attempt}`;
      const res = yield* step(
        stepName,
        {
          returns: Schema.Struct({
            outcome: Schema.String,
            scheduleFailed: Schema.Boolean,
            retryAfterSec: Schema.Number,
          }),
        },
        Effect.gen(function* () {
          const args = ["check", "--json"];
          if (payload.wakeKey) args.push("--run", payload.wakeKey);
          if (payload.expectRun) args.push("--expect-run", payload.expectRun);
          const effAttempt = (typeof payload.expectAttempt === "number" ? payload.expectAttempt : 0) + attempt;
          if (payload.expectRun && effAttempt > 0) {
            args.push("--expect-attempt", String(effAttempt));
          }
          const out = yield* Effect.promise(() => runCommand(phoneNoticeBin(), args, { timeout: 60_000 }));
          try {
            const parsed = JSON.parse(String(out.stdout || "").trim());
            if (parsed && typeof parsed.outcome === "string" && parsed.outcome) {
              const scheduleFailed = Boolean(parsed.scheduleFailed === true || parsed.outcome === "schedule-failed");
              const retryAfterSec =
                typeof parsed.retryAfterSec === "number" && Number.isFinite(parsed.retryAfterSec) && parsed.retryAfterSec > 0
                  ? Math.min(MAX_WAIT_SEC, Math.ceil(parsed.retryAfterSec))
                  : fallbackRetrySec(attempt);
              return { outcome: parsed.outcome, scheduleFailed, retryAfterSec };
            }
          } catch {
            // non-JSON output falls through to exit status
          }
          if (out.code === 0) {
            return { outcome: "ok", scheduleFailed: false, retryAfterSec: 0 };
          }
          // Record the failure in workflows.jsonl if check timed out or crashed before logging its own row.
          const detail = out.timedOut
            ? "phone-notice check timed out"
            : String(out.stderr || "").trim().split("\n")[0]?.slice(0, 200) || `phone-notice check exited ${out.code ?? "null"}`;
          safeWorkflowRow({
            workflow: "phone-notice",
            run: payload.wakeKey || "phone-notice",
            stage: "phone-notice",
            outcome: "check-failed",
            detail,
          });
          return { outcome: "check-error", scheduleFailed: true, retryAfterSec: fallbackRetrySec(attempt) };
        }),
      );

      if (!res.scheduleFailed) {
        return { outcome: res.outcome };
      }
      attempt += 1;
      yield* sleep(`retry-wait-${attempt}`, `${res.retryAfterSec} seconds`);
    }
  }),
);
