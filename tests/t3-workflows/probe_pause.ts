// A probe for the open-items watchdog (S1, stalled-items.ts): one step that always fails, so the run pauses. It is a test fixture: chezmoi never deploys it, and a test or a
// live proof copies it into a T3 workflows folder by hand and removes the copy afterwards. Start it with
//   t3 workflow start probe-pause --key <key> --json --input '{"notifyThreadId":"<lead thread id>"}'
// Its owner is `notifyThreadId` (the resolve-thread step), so a probe started with a lead's thread is told to that lead.
// The original live proof is archived at 568ff84bb:docs/s1-open-items-live-proof.md.
import { runCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { makeAskOwner } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";

const { workflow, step } = T3;
const { resolveThread } = makeAskOwner(T3, { Effect, Schema, runCommand }, { workflow: "probe-pause" });

workflow(
  "probe-pause",
  {
    version: 1,
    payload: Schema.Struct({ notifyThreadId: Schema.optionalKey(Schema.String) }),
    returns: Schema.Struct({ outcome: Schema.String }),
  },
  Effect.fn(function* (payload: { notifyThreadId?: string }) {
    yield* resolveThread(payload.notifyThreadId);
    yield* step(
      "always-fail",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        return yield* Effect.fail(new Error("probe-pause: intentional failure"));
      }),
    );
    return { outcome: "done" };
  }),
);
