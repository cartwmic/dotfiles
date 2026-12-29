// allowance-check.ts run as a real process, the way the watchdog runs it: a stand-in `t3`, a stand-in hub, a fake `op`, and a scratch HOME. Nothing here touches the real home directory.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, it } from "node:test";
import { fileURLToPath } from "node:url";
import { codexBody, startHub, weekly } from "./hub.ts";
import type { Hub } from "./hub.ts";

const SCRIPT = fileURLToPath(new URL("../../dot_local/share/steward-checks/allowance-check.ts", import.meta.url));
const KEY = "HUB-KEY-VALUE";
const NOW = Date.parse("2026-11-11T12:00:00.000Z");
const RESET = "2026-11-14T16:00:00.000Z";
const hoursAgo = (h: number): string => new Date(NOW - h * 3_600_000).toISOString();
const minutesAgo = (m: number): string => new Date(NOW - m * 60_000).toISOString();

describe("allowance-check.ts as a process", () => {
  let hub: Hub;
  let home: string;
  beforeEach(async () => {
    hub = await startHub({ key: KEY });
    hub.setAccounts([
      { auth_index: "c", provider: "claude", email: "c@example.test", usage: weekly(95, RESET) },
      { auth_index: "x", provider: "codex", email: "x@example.test", usage: codexBody() },
    ]);
    home = mkdtempSync(join(tmpdir(), "allowance-check-"));
    mkdirSync(join(home, ".local/share/op-shim"), { recursive: true });
    writeFileSync(join(home, ".local/share/op-shim/op"), `#!/bin/sh\necho ${KEY}\n`, { mode: 0o755 });
    mkdirSync(join(home, ".config/agent-harness"), { recursive: true });
    writeFileSync(join(home, ".config/agent-harness/token-burn.json"), JSON.stringify({ limits_hub_url: hub.url, limits_hub_key: "op://v/i/f" }), { mode: 0o600 });
  });
  afterEach(async () => {
    await hub.stop();
    rmSync(home, { recursive: true, force: true });
  });

  const account = (driver: string, email: string, used: number, checkedAt: string) => ({ id: email, driver, email, plan: "Pro", limits: { checkedAt, windows: [{ kind: "weekly", label: "Weekly", usedPercent: used, resetsAt: RESET }] } });
  const history = (): string => join(home, "state/steward-checks/allowances/history.jsonl");
  /** Runs the check with a `t3` that is this shell script. */
  async function check(t3: string, beacon?: string, now = NOW, resets = ""): Promise<{ t3: string; hub: string; allowances: { name: string; state: string; left?: number; source?: string; expected?: unknown }[]; notices: { text: string }[] }> {
    const bin = join(home, "t3");
    writeFileSync(bin, `#!/bin/sh\n${t3}\n`, { mode: 0o755 });
    const child = spawn(process.execPath, ["--experimental-strip-types", "--disable-warning=ExperimentalWarning", SCRIPT, "--t3", bin], { env: { PATH: process.env.PATH, RESET_BEACON_URL: beacon, CODEX_RESETS_URL: resets, HOME: home, XDG_STATE_HOME: join(home, "state"), TZ: "UTC" } });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (d: Buffer) => (stdout += d));
    child.stderr.on("data", (d: Buffer) => (stderr += d));
    child.stdin.end(JSON.stringify({ now, marks: {}, balance: !!beacon }));
    const code = await new Promise((resolve) => child.on("close", resolve));
    assert.deepEqual([code, stderr], [0, ""]);
    const kept = existsSync(history()) ? readFileSync(history(), "utf8") : "";
    for (const secret of [KEY, "op://", "@example.test"]) assert.ok(!(stdout + kept).includes(secret), `${secret} leaked`);
    return JSON.parse(stdout);
  }
  const prints = (...accounts: unknown[]): string => {
    writeFileSync(join(home, "reply.json"), JSON.stringify({ accounts }));
    return `[ "$1 $2" = "usage limits" ] && cat "$HOME/reply.json"`;
  };

  it("an impossible November 31 cannot override the saved deadline in the same week, and does not discard another provider's valid hand entry", async () => {
    const dir = join(home, "state/steward-checks/allowances");
    mkdirSync(dir, { recursive: true });
    const checkedAt = "2026-11-30T12:00:00.000Z";
    const a = account("codex", "x@example.test", 30, checkedAt);
    a.limits.windows[0]!.resetsAt = "2026-12-04T00:00:00.000Z";
    const saved = { announcedAt: "2026-11-30T11:00:00.000Z", resetsAt: "2026-12-01T00:00:00.000Z" };
    writeFileSync(join(dir, "announced.json"), JSON.stringify(saved));
    writeFileSync(join(dir, "expected.json"), JSON.stringify({ codex: { resetsAt: "2026-11-31T13:00:00Z", keep: 1 } }));
    const got = await check(prints(a), undefined, Date.parse(checkedAt));
    assert.deepEqual(got.allowances[0]!.expected, { resetsAt: saved.resetsAt, keep: 10 });
    const validCodex = { resetsAt: "2026-12-01T13:00:00Z", keep: 5 };
    writeFileSync(join(dir, "expected.json"), JSON.stringify({
      codex: validCodex,
      claudeAgent: { resetsAt: "2026-11-31T13:00:00Z", keep: 1 },
      antigravity: { resetsAt: "11/31/2026 4:00 PM", keep: 1 },
      cursor: { resetsAt: "November 31, 2026", keep: 1 },
    }));
    const mixed = await check(prints(a), undefined, Date.parse(checkedAt));
    assert.deepEqual(mixed.allowances[0]!.expected, validCodex);
    assert.equal(mixed.expectedResets, "not understood");
  });

  it("uses the newest clear post from either site and keeps it during outages behind a manual entry", async () => {
    const checked = "2026-12-29T06:00:00.000Z";
    const a = account("codex", "x@example.test", 30, checked);
    a.limits.windows[0]!.resetsAt = "2027-01-04T23:23:14.000Z";
    const t3 = prints(a);
    const feed = (data: unknown) => "data:application/json," + encodeURIComponent(JSON.stringify(data));
    const second = feed({ scheduled: { reset_type: "regular", text: "@someone We will reset again tomorrow",
      tweet_url: "https://x.com/thsottiaux/status/123", announced_at: "2026-12-29T00:58:05.000Z", scheduled_for: "2026-12-30T08:00:00.000Z" } });
    const beacon = (hour: string) => feed({ items: [{ kind: "special_global", scope: "all", status: "active",
      evidenceClass: "named_public_source", eventKind: "scheduled", announcedAt: "2026-12-29T0" + hour + ":00:00.000Z",
      targetAt: "2026-12-30T00:00:00.000Z", summaryFull: "Reset tomorrow by 4pm PST." }] });
    const read = async (one: string, two: string) => (await check(t3, one, Date.parse(checked), two)).allowances[0]?.expected;
    const midnight = { resetsAt: "2026-12-30T08:00:00.000Z", keep: 10 };
    const four = { resetsAt: "2026-12-30T00:00:00.000Z", keep: 10 };
    assert.deepEqual(await read("bad", second), midnight);
    rmSync(join(home, "state/steward-checks/allowances/announced.json"));
    assert.deepEqual(await read(beacon("0"), second), midnight);
    assert.deepEqual(await read(beacon("2"), second), four);
    assert.deepEqual(await read("bad", "bad"), four);
    const manual = { resetsAt: "2026-12-29T22:00:00Z", keep: 4 };
    writeFileSync(join(home, "state/steward-checks/allowances/expected.json"), JSON.stringify({ codex: manual }));
    assert.deepEqual(await read(beacon("3"), second), manual);
  });

  it("keeps the last announced time across failures and leaves hand entries alone", async () => {
    const dir = join(home, "state/steward-checks/allowances");
    mkdirSync(dir, { recursive: true });
    const post = { kind: "special_global", scope: "all", status: "active", evidenceClass: "named_public_source", eventKind: "scheduled",
      announcedAt: hoursAgo(1), targetAt: hoursAgo(-20), summaryFull: "Global reset by 4pm PST today." };
    const t3 = prints(account("codex", "x@example.test", 30, minutesAgo(1)));
    const feed = (items: unknown[]) => "data:application/json," + encodeURIComponent(JSON.stringify({ items }));
    const read = (url: string) => check(t3, url).then(r => r.allowances[0]?.expected);
    const expected = { resetsAt: "2026-11-12T00:00:00.000Z", keep: 10 };
    assert.deepEqual(await read(feed([post])), expected);
    assert.deepEqual(await read(hub.url + "/missing"), expected);
    assert.deepEqual(await read(feed([null, {status:"active"}])), expected);
    const manual = { resetsAt: hoursAgo(-6), keep: 15 };
    const path = join(dir, "expected.json");
    writeFileSync(path, JSON.stringify({ codex: manual }));
    assert.deepEqual(await read(feed([post])), manual);
    assert.deepEqual(JSON.parse(readFileSync(path, "utf8")), { codex: manual });
  });

  it("fresh numbers (under 10 minutes): the hub is not asked, and one reading is kept however often T3 shows it", async () => {
    const t3 = prints(account("claudeAgent", "c@example.test", 95, minutesAgo(5)), account("cursor", "u@example.test", 8, minutesAgo(5)));
    const got = await check(t3);
    assert.deepEqual([got.t3, got.hub, hub.requests.length, got.notices.length], ["read", "not asked", 0, 1]);
    await check(t3);
    assert.equal(readFileSync(history(), "utf8").trim().split("\n").length, 2);
  });

  it("T3 copy older than 10 minutes asks the hub for Claude and Codex, falls back to T3 if the hub is down without duplicating history, and rejects older copies after a hub read", async () => {
    const t3 = prints(account("claudeAgent", "c@example.test", 83, minutesAgo(52)), account("codex", "x@example.test", 80, minutesAgo(52)));
    hub.failAll(503);
    const fallback = await check(t3);
    assert.equal(fallback.hub, "down");
    assert.deepEqual(fallback.allowances.map((a) => [a.name, a.source, a.left]), [["Claude weekly allowance", "t3", 17], ["Codex weekly allowance", "t3", 20]]);
    // Repeating the exact same checkedAt under two hours keeps the latest reading visible without adding another history line.
    const repeated = await check(t3);
    assert.deepEqual(repeated.allowances.map((a) => [a.name, a.source, a.left]), [["Claude weekly allowance", "t3", 17], ["Codex weekly allowance", "t3", 20]]);
    assert.equal(readFileSync(history(), "utf8").trim().split("\n").length, 2);
    // Once the hub answers, its fresh reading wins over the 52-minute-old T3 copy.
    hub.failAll(null);
    const fresh = await check(t3);
    assert.equal(fresh.hub, "read");
    assert.deepEqual(fresh.allowances.map((a) => [a.name, a.source, a.left]), [["Claude weekly allowance", "hub", 5], ["Codex weekly allowance", "hub", 45]]);
    // After a newer hub reading is in history, the older T3 copy is no longer used if the hub goes down again.
    hub.failAll(503);
    const older = await check(t3);
    assert.deepEqual(older.allowances.map((a) => [a.name, a.state]), [["Claude weekly allowance", "not known"], ["Codex weekly allowance", "not known"]]);
  });

  it("numbers of three hours ago: Claude and Codex come from the hub, Cursor is not known", async () => {
    const got = await check(prints(account("claudeAgent", "c@example.test", 1, hoursAgo(3)), account("codex", "x@example.test", 1, hoursAgo(3)), account("cursor", "u@example.test", 99, hoursAgo(3))));
    assert.equal(got.hub, "read");
    assert.deepEqual(got.allowances.map((a) => [a.name, a.state, a.left, a.source]), [["Claude weekly allowance", "low", 5, "hub"], ["Codex weekly allowance", "ok", 45, "hub"], ["Cursor weekly allowance", "not known", undefined, undefined]]);
    assert.deepEqual(got.notices.map((n) => n.text), ["Claude's weekly allowance has 5% left and resets on Saturday 14 November at 16:00. How long it will last is not known yet."]);
  });

  it("a T3 that crashes, prints rubbish or is not there: the hub still gives Claude and Codex", async () => {
    for (const [t3, why] of [["echo c@example.test >&2; exit 1", "exit 1"], ["echo rubbish", "reply not understood"], ["", "reply not understood"]]) {
      const got = await check(t3!);
      assert.deepEqual([got.t3, got.hub, got.notices.length], [why, "read", 1]);
      assert.deepEqual(got.allowances.map((a) => a.state), ["low", "ok", "not known"]);
    }
  });

  it("no T3 and no hub: nothing is known, nothing is said and nothing is kept", async () => {
    hub.failAll(503);
    const got = await check("exit 1");
    assert.deepEqual([got.hub, got.notices, got.allowances.map((a) => a.state)], ["down", [], ["not known"]]);
    assert.ok(!existsSync(history()));
  });
});
