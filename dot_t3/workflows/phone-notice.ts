// Non-scheduled durable timer workflow for phone notices (personal profile, no standing schedule).
// Started on demand by `phone-notice arm` when an owner question opens, or by `phone-notice check`
// when a quiet window or ten-minute wait rolls over. Uses T3's durable sleep so no daemon or cron is needed.
import * as os from "node:os";
import * as path from "node:path";
import { runCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";

const { workflow, step, sleep } = T3;
const MAX_WAIT_SEC = 86400;

export function computeWaitSeconds(wakeAtMs: number, nowMs: number): number {
  if (!Number.isFinite(wakeAtMs) || !Number.isFinite(nowMs)) return 0;
  const diff = Math.ceil((wakeAtMs - nowMs) / 1000);
  if (diff <= 0) return 0;
  return Math.min(MAX_WAIT_SEC, diff);
}

export function phoneNoticeCli(): string {
  const override = process.env.PHONE_NOTICE_BIN;
  if (override) return override;
  const home = process.env.HOME || os.homedir();
  return path.join(home, ".local/bin/phone-notice");
}

workflow(
  "phone-notice",
  {
    version: 1,
    payload: Schema.Struct({
      wakeAtMs: Schema.Number,
    }),
    returns: Schema.Struct({
      outcome: Schema.String,
    }),
  },
  Effect.fn(function* (payload: { wakeAtMs: number }) {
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

    const res = yield* step(
      "run-check",
      { returns: Schema.Struct({ outcome: Schema.String }) },
      Effect.gen(function* () {
        const out = yield* Effect.promise(() => runCommand(phoneNoticeCli(), ["check", "--json"], { timeout: 60_000 }));
        try {
          const parsed = JSON.parse(String(out.stdout || "").trim());
          if (parsed && typeof parsed.outcome === "string" && parsed.outcome) {
            return { outcome: parsed.outcome };
          }
        } catch {
          // non-JSON output falls through to exit status
        }
        return { outcome: out.code === 0 ? "ok" : "check-error" };
      }),
    );

    return { outcome: res.outcome };
  }),
);
