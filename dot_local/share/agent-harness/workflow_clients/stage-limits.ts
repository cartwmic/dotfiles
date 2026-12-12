// The stage time limits of the `change` and `vouch` workflows (imported by dot_t3/workflows/change.ts and vouch.ts), and the one plain line each agent's brief shows about its own limit.
// Only `export function`s, and no imports, so the workflow loader and the tests can both load it.
//
// One table sets both the `timeout` of every agent call and the line in that call's brief, so the two cannot drift. A test reads the recorded calls and compares the minutes in each brief with the call's
// `timeout`, and a second test pins every value, so a limit cannot change without a test saying so. These are the values the workflows had before this file; none was changed.
//
// What the line says: the stage's limit, with no extension, and that all of it was left when the stage started. That is true because no run-wide clock shortens a stage. `change.ts` has one clock,
// `CHANGE_REPAIR_BUDGET_MS` (default 2 hours): it is checked only between repair rounds, asks the owner whether to go on, and never cuts a running stage off. `vouch.ts` has none.
// So the repair budget is not shown to an agent. Showing it would need a journaled start mark per revise and fix stage (a later increment, not done).
const STAGE_LIMIT_MINUTES = {
  explore: 15,
  planCheck: 10,
  revise: 15,
  prepare: 5,
  implement: 30,
  slice: 30,
  checkin: 15,
  diffReview: 15,
  closeoutReview: 15,
  fix: 30,
  assess: 15,
  vouchRead: 20,
  vouchRepair: 20,
  vouchSecondRead: 20,
};

export type StageLimitKey = keyof typeof STAGE_LIMIT_MINUTES;
export type StageLimit = { minutes: number; timeout: string; ms: number; line: string };

// A builder is told to start no new suite this many minutes before its limit (the "About 25 minutes" of a 30 minute turn).
const SUITE_STOP_MARGIN_MINUTES = 5;

export function stageLimit(key: StageLimitKey): StageLimit {
  const minutes = STAGE_LIMIT_MINUTES[key];
  if (typeof minutes !== "number") throw new Error(`stageLimit: unknown stage ${String(key)}`);
  return {
    minutes,
    timeout: `${minutes} minutes`,
    ms: minutes * 60_000,
    line: `Time limit: ${minutes} minutes for this stage, with no extension. All ${minutes} were left when the stage started. No run-wide deadline shortens it.`,
  };
}

export function suiteStopMinutes(lim: StageLimit): number {
  return lim.minutes - SUITE_STOP_MARGIN_MINUTES;
}
