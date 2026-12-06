// The burn-rate check against the stand-in hub: it reads the Weekly window of the chosen accounts, keeps the history, wakes once for each gap, and wakes with the reading under --always.
// Ported from the coordinator's burn-check-main.test.ts (node:test instead of vitest, a small in-test hub instead of the journey stand-in). The ledger is gone, so the workstream-list cases are too.
import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, it } from "node:test";
import { runBurnCheck } from "../../dot_local/share/steward-checks/burn-check.ts";
import type { BurnPorts } from "../../dot_local/share/steward-checks/burn-check.ts";
import { createLimitsReader } from "../../dot_local/share/steward-checks/limits-hub.ts";
import { codexBody, startHub, weekly } from "./hub.ts";
import type { Hub } from "./hub.ts";
import { match } from "./helpers.ts";

const KEY = "KEY-FOR-THE-TEST";
const A_RESET = "2026-11-26T20:00:00.000Z";
const B_RESET = "2026-11-28T02:00:00.000Z";
const C_RESET = "2026-11-25T02:00:00.000Z";

describe("the burn-rate check", () => {
  let hub: Hub;
  let burnDir: string;
  beforeEach(async () => {
    hub = await startHub({ key: KEY });
    burnDir = join(mkdtempSync(join(tmpdir(), "burn-check-")), "burn-rate");
  });
  afterEach(async () => {
    await hub.stop();
    rmSync(join(burnDir, ".."), { recursive: true, force: true });
  });

  /** The hub's accounts: A and B empty, C with `cUsed` percent used. A Codex account that must never count. */
  const setHub = (cUsed: number): void =>
    hub.setAccounts([
      { auth_index: "a", provider: "claude", email: "a@example.test", usage: weekly(100, A_RESET) },
      { auth_index: "b", provider: "claude", email: "b@example.test", usage: weekly(100, B_RESET) },
      { auth_index: "c", provider: "claude", email: "c@example.test", usage: weekly(cUsed, C_RESET) },
      { auth_index: "x", provider: "codex", email: "x@example.test", usage: codexBody() },
    ]);
  const ports = (time: string, over: Partial<BurnPorts> = {}): BurnPorts => ({
    now: () => new Date(`2026-11-23T${time}:00.000Z`),
    read: () => createLimitsReader({ hubUrl: hub.url, opRead: async () => KEY }).read(),
    burnDir,
    accounts: undefined,
    always: false,
    ...over,
  });
  const burnFile = (name: string): string => join(burnDir, name);
  const historyLines = (): Array<Record<string, unknown>> =>
    readFileSync(burnFile("history.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l) as Record<string, unknown>);

  it("wakes once for a gap: the first sight of it wakes with the working; the same gap an hour later does not wake again", async () => {
    setHub(27);
    const first = (await runBurnCheck(ports("18:20"))).output;
    assert.equal(first.wake, false); // C has room and no rate yet
    assert.equal(first.text, "");

    setHub(33);
    const second = await runBurnCheck(ports("19:29"));
    assert.equal(second.output.wake, true);
    assert.equal(second.hubStatus, "read");
    assert.ok(second.output.text.includes("Weekly-limit gap found at 19:29Z Nov 23."));
    assert.ok(second.output.text.includes("c@example.test: 67% left. Rate 5.22 points an hour (73% at 18:20Z → 67% at 19:29Z: 6 points ÷ 1.15 hours). Runs out in 12.8 hours (67 ÷ 5.22), about 08:20Z Nov 24. Resets 02:00Z Nov 25. Short by 17.7 hours."));
    assert.ok(second.output.text.includes("Cut = 1 − 2.2 ÷ 5.22 = 58%."));
    assert.ok(!second.output.text.includes("x@example.test")); // the Codex account does not count
    match(second.output.result, { key: `burn-gap:${C_RESET}`, woke: true, mode: "gap-only", hub: "read" });
    match(JSON.parse(readFileSync(burnFile("woke.json"), "utf8")), { key: `burn-gap:${C_RESET}` });

    setHub(36);
    const third = (await runBurnCheck(ports("20:29"))).output;
    assert.equal(third.wake, false);
    assert.equal(third.text, "");
    match(third.result, { key: `burn-gap:${C_RESET}`, woke: false });
  });

  it("a different gap wakes again: a new gap end is a new key", async () => {
    setHub(27);
    await runBurnCheck(ports("18:20"));
    setHub(33);
    assert.equal((await runBurnCheck(ports("19:29"))).output.wake, true);
    // A now resets during the gap, so the gap ends there instead of at C's reset.
    hub.setAccounts([
      { auth_index: "a", provider: "claude", email: "a@example.test", usage: weekly(100, "2026-11-24T20:00:00.000Z") },
      { auth_index: "b", provider: "claude", email: "b@example.test", usage: weekly(100, B_RESET) },
      { auth_index: "c", provider: "claude", email: "c@example.test", usage: weekly(36, C_RESET) },
    ]);
    const later = (await runBurnCheck(ports("20:29"))).output;
    assert.equal(later.wake, true);
    match(later.result, { key: "burn-gap:2026-11-24T20:00:00.000Z" });
  });

  it("--always wakes with the reading, with or without a gap, and says it is the daily reading when the gap is one it already woke for", async () => {
    setHub(27);
    const noGap = (await runBurnCheck(ports("18:20", { always: true }))).output;
    assert.equal(noGap.wake, true);
    assert.ok(noGap.text.includes("Daily weekly-limit reading at 18:20Z Nov 23."));
    assert.ok(noGap.text.includes("No rate yet"));
    match(noGap.result, { mode: "always", woke: true });

    setHub(33);
    assert.equal((await runBurnCheck(ports("19:29"))).output.wake, true);
    const sameGap = (await runBurnCheck(ports("20:29", { always: true }))).output;
    assert.equal(sameGap.wake, true);
    assert.ok(sameGap.text.includes("Daily weekly-limit reading"));
    assert.ok(sameGap.text.includes("Gap: every account is empty from"));
  });

  it("a daily wake that finds a new gap records it, so the 30-minute check does not wake for the same gap", async () => {
    setHub(27);
    await runBurnCheck(ports("18:20"));
    setHub(33);
    const daily = (await runBurnCheck(ports("19:29", { always: true }))).output;
    assert.equal(daily.wake, true);
    assert.ok(daily.text.includes("Weekly-limit gap found"));
    assert.equal((await runBurnCheck(ports("19:59"))).output.wake, false);
  });

  it("keeps one history line per chosen account (the Codex account is not kept), and the latest result", async () => {
    setHub(27);
    await runBurnCheck(ports("18:20"));
    const lines = historyLines();
    assert.deepEqual(lines.map((l) => l.account), ["a@example.test", "b@example.test", "c@example.test"]);
    assert.deepEqual(lines[2], { at: "2026-11-23T18:20:00.000Z", account: "c@example.test", usedPercent: 27, resetsAt: C_RESET });
    const latest = JSON.parse(readFileSync(burnFile("latest.json"), "utf8")) as { at: string; accounts: unknown[] };
    assert.equal(latest.at, "2026-11-23T18:20:00.000Z");
    assert.equal(latest.accounts.length, 3);
  });

  it("prunes history older than 14 days and drops a damaged line, and keeps the newer lines", async () => {
    mkdirSync(burnDir, { recursive: true });
    writeFileSync(
      burnFile("history.jsonl"),
      [
        JSON.stringify({ at: "2026-11-01T00:00:00.000Z", account: "c@example.test", usedPercent: 5, resetsAt: C_RESET }),
        "not json",
        JSON.stringify({ at: "2026-11-20T00:00:00.000Z", account: "c@example.test", usedPercent: 10, resetsAt: C_RESET }),
      ].join("\n") + "\n",
    );
    setHub(27);
    await runBurnCheck(ports("18:20"));
    assert.deepEqual(historyLines().map((l) => l.at), ["2026-11-20T00:00:00.000Z", "2026-11-23T18:20:00.000Z", "2026-11-23T18:20:00.000Z", "2026-11-23T18:20:00.000Z"]);
  });

  it("burn_accounts picks the accounts: only the named ones are read into the pool, and a name the hub does not return is not readable", async () => {
    setHub(27);
    await runBurnCheck(ports("18:20", { accounts: ["c@example.test"] }));
    setHub(33);
    const out = (await runBurnCheck(ports("19:29", { accounts: ["c@example.test", "gemini@example.test"], always: true }))).output;
    assert.ok(out.text.includes("gemini@example.test: not readable (not returned by the hub)."));
    assert.ok(!out.text.includes("a@example.test"));
    match(out.result, { pool: { counted: ["c@example.test"], leftOut: ["gemini@example.test"] } });
  });

  it("an account the hub could not read is listed as not readable and the rest still project", async () => {
    hub.setAccounts([
      { auth_index: "a", provider: "claude", email: "a@example.test", hubStatus: 502 },
      { auth_index: "c", provider: "claude", email: "c@example.test", usage: weekly(33, C_RESET) },
    ]);
    const out = (await runBurnCheck(ports("19:29", { always: true }))).output;
    assert.ok(out.text.includes("a@example.test: not readable (could not read (HTTP 502))."));
    assert.ok(out.text.includes("c@example.test: 67% left."));
    assert.deepEqual(historyLines().find((l) => l.account === "a@example.test"), { at: "2026-11-23T19:29:00.000Z", account: "a@example.test", failure: "could not read (HTTP 502)" });
  });

  it("a hub that cannot be reached never wakes from stale numbers, and --always says so; nothing is added to the history", async () => {
    setHub(33);
    await runBurnCheck(ports("19:29"));
    const before = readFileSync(burnFile("history.jsonl"), "utf8");
    hub.failAll(500);
    const quiet = await runBurnCheck(ports("20:29"));
    assert.equal(quiet.output.wake, false);
    assert.equal(quiet.hubStatus, "down");
    match(quiet.output.result, { hub: "the hub could not be reached (HTTP 500)", pool: null, key: null });
    const daily = (await runBurnCheck(ports("20:30", { always: true }))).output;
    assert.equal(daily.wake, true);
    assert.ok(daily.text.includes("The limits hub could not be read: the hub could not be reached (HTTP 500). There is no new reading, and nothing is projected from old numbers."));
    assert.equal(readFileSync(burnFile("history.jsonl"), "utf8"), before);
  });

  it("a hub that refuses the key is its own status, not 'down'; a key that cannot be read is op-failed", async () => {
    setHub(33);
    const refused = await runBurnCheck(ports("19:29", { read: () => createLimitsReader({ hubUrl: hub.url, opRead: async () => "WRONG-KEY" }).read() }));
    assert.equal(refused.hubStatus, "refused");
    assert.equal(refused.output.wake, false);
    const noKey = await runBurnCheck(ports("19:30", { read: () => createLimitsReader({ hubUrl: hub.url, opRead: async () => { throw new Error("op read failed"); } }).read() }));
    assert.equal(noKey.hubStatus, "op-failed");
  });

  it("writes only under the burn folder", async () => {
    setHub(27);
    await runBurnCheck(ports("18:20"));
    assert.ok(existsSync(burnFile("latest.json")));
    assert.ok(!existsSync(burnFile("woke.json"))); // no gap, no wake: nothing recorded
  });
});
