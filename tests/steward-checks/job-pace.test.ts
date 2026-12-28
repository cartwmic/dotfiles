import assert from "node:assert/strict";
import { it } from "node:test";
import { account, forecast, pool, reviewPlan, reserveReviews } from "../../dot_local/share/steward-checks/job-pace.ts";
import type { Turn } from "../../dot_local/share/steward-checks/job-pace.ts";
import type { Judged } from "../../dot_local/share/steward-checks/allowances.ts";

const hour = 3600000;
const now = Date.parse("2026-12-26T07:00:00Z");
const time = (h: number) => new Date(now + h * hour).toISOString();
const row: Judged = {
  name: "weekly",
  state: "ok",
  key: "k",
  driver: "codex",
  kind: "weekly",
  scope: "",
  readingAt: time(0),
  left: 60,
  mayUsePerHour: 3,
  perHour: 1,
  resetsAt: time(120),
  expected: { resetsAt: time(16), keep: 10 },
};
const history = [-2, -1, 0].map((n) => ({
  at: time(n),
  account: "k",
  usedPercent: 40 + n,
  resetsAt: time(120),
  sessionLeft: 30 - 5 * n,
  sessionResetsAt: time(4),
}));
const done: Turn = { id: "done", start: now - 2 * hour, end: now, kind: "lead", finished: true };
const lead = (id: string): Turn => ({ ...done, id, start: now - hour / 8, end: now, finished: false });

it("maps pool and account names cleanly", () => {
  assert.equal(pool("antigravity", "claude-opus-5-5"), "antigravity/Claude and GPT");
  assert.equal(pool("antigravity", "gemini-4-neon"), "antigravity");
  assert.equal(account({ ...row, driver: "antigravity", scope: "Claude and GPT" }), "antigravity/Claude and GPT");
  assert.equal(account(row), "codex");
});

it("refuses an unsustainable reviewer when another allowed pair fits (AGENT-737)", () => {
  const meters = ["codex", "antigravity", "claudeAgent"].map((driver) =>
    forecast(
      { ...row, driver, perHour: driver === "codex" ? 12 : 0.2, left: 60 },
      [],
      history,
      now,
    ),
  );
  const plan = reviewPlan(meters, "any-two", "antigravity", { changesPerHour: 1 });
  assert.ok(plan);
  assert.equal(plan.budgets.find((b) => b.key === "codex")?.sustainable, false);
  assert.equal(plan.budgets.find((b) => b.key === "antigravity")?.sustainable, true);
  assert.equal(plan.budgets.find((b) => b.key === "claudeAgent")?.sustainable, true);
  assert.deepEqual(plan.accounts, ["antigravity", "claudeAgent"]);
  const withPrior = reviewPlan(meters, "any-two", "antigravity", { changesPerHour: 1, prior: ["codex", "antigravity"] });
  assert.deepEqual(withPrior?.accounts, ["antigravity", "claudeAgent"]);
});

it("falls back to fitting pair only when no sustainable pair exists", () => {
  const sample = [
    { key: "codex", standing: 0, margin: 3.057, recent: 7.99 },
    { key: "antigravity", standing: 0, margin: 0.447, recent: 1.71 },
    { key: "claudeAgent", standing: 0.316, margin: 0.115, recent: 0.67 },
  ];
  const meters = sample.map(({ key, standing, margin, recent }) => ({
    ...forecast({ ...row, driver: key, perHour: recent }, [], history, now),
    reviewBudget: () => ({ standing, margin, spare: 1 }),
  }));
  const options = { changesPerHour: 125 / 48 };
  const plan = reviewPlan(meters, "any-two", "codex", options);
  assert.deepEqual(plan?.accounts, ["codex", "antigravity"]);
  assert.deepEqual(plan?.budgets.map((b) => b.sustainable), [false, false, false]);
  meters[1]!.measuredRate = 0.2;
  const oneSustainable = reviewPlan(meters, "any-two", "codex", options);
  assert.deepEqual(oneSustainable?.accounts, ["antigravity", "codex"]);
});

it("budgets the lead and its reviews together and keeps families until exhaustion", () => {
  const meters = ["codex", "claudeAgent", "antigravity"].map((driver) =>
    forecast({ ...row, driver, left: driver === "claudeAgent" ? 10.1 : 60 }, [done], history, now),
  );
  const plan = reviewPlan(meters, "any-two", "codex", { leadCost: 2 });
  assert.deepEqual(plan?.accounts.sort(), ["antigravity", "codex"]);
  assert.equal(reviewPlan(meters, "any-two", "codex", { leadCost: 49.9 }), null);
  meters[2]!.setReviewHold(50);
  assert.equal(reviewPlan(meters, "any-two", "codex", { leadCost: 2 }), null);

  const full = ["codex", "claudeAgent", "antigravity"].map((driver) => forecast({ ...row, driver }, [done], history, now));
  const prior = ["codex", "claudeAgent"];
  assert.equal(reviewPlan(full, "any-two", "codex")?.accounts.length, 3);
  assert.deepEqual(reviewPlan(full, "any-two", "codex", { prior })?.accounts, prior);
  assert.deepEqual(reviewPlan(full.slice(1), "any-two", "codex", { prior })?.accounts.sort(), ["antigravity", "claudeAgent"]);
  assert.equal(reviewPlan([full[0]!, full[0]!], "any-two", "codex"), null);
});

it("counts recent use once and lets a third reader join only at a sustainable pace", () => {
  const readers = (rate: number) =>
    ["codex", "antigravity", "claudeAgent"].map((driver) =>
      forecast({ ...row, driver, perHour: driver === "claudeAgent" ? rate : 0.2 }, [], history, now),
    );
  const pick = (rate: number) => reviewPlan(readers(rate), "any-two", "", { changesPerHour: 2 })?.accounts;
  assert.deepEqual(pick(3), ["codex", "antigravity", "claudeAgent"]);
  assert.deepEqual(pick(4), ["codex", "antigravity"]);
  assert.deepEqual(reviewPlan(readers(4), "three", "")?.accounts, ["codex", "antigravity", "claudeAgent"]);
});

it("replaces a reservation with measured reviewer work once, then releases it on settlement", () => {
  const meter = forecast(row, [{ ...done, kind: "other", id: "reader", turnId: "reader" }], history, now);
  const start = { id: "author", reviews: ["codex", "antigravity"] };
  const rooms = [meter, forecast({ ...row, driver: "antigravity" }, [done], history, now)];
  const cost = reserveReviews(rooms, [start], () => ["reader", "reader"]);
  assert.equal(cost.codex, 0);
  assert.equal(cost.antigravity, 0.15);
  assert.equal(reserveReviews(rooms, [{ ...start, reported: true }], () => []).antigravity ?? 0, 0);
  assert.equal(reserveReviews(rooms, [start], () => []).codex, 0.18);
});

it("reserves the ongoing Homelab lead but not a one-off task about it", async () => {
  const { standingThread } = await import("../../dot_local/share/steward-checks/job-records.ts");
  for (const title of ["Main", "Coordinator", "Homelab", "Homelab Lead: ongoing work"]) assert.ok(standingThread(title));
  assert.equal(standingThread("Homelab: one repair"), false);
});

it("replaces an unaffordable prior reviewer and waits if no replacement fits", () => {
  const meters = ["codex", "antigravity", "claudeAgent"].map((driver) => forecast({ ...row, driver }, [], history, now));
  const prior = ["codex", "antigravity"];
  assert.equal(reviewPlan(meters, "three", "", { prior })?.accounts.length, 3);
  meters[1]!.setReviewHold(50);
  assert.deepEqual(reviewPlan(meters, "any-two", "", { prior })?.accounts, ["codex", "claudeAgent"]);
  assert.equal(reviewPlan(meters, "three", ""), null);
  assert.equal(reviewPlan(meters.slice(0, 2), "any-two", ""), null);
});

it("only this review's turns spend its hold when a finder resumes the same chat", () => {
  const older = { ...done, kind: "other" as const, id: "chat", turnId: "old" };
  const latest = { ...older, turnId: "repair", start: now - hour / 100 };
  const m = forecast(row, [older, latest], history, now);
  const cost = reserveReviews([m], [{ id: "run", reviews: ["codex"] }], () => ["repair"]);
  assert.ok(cost.codex! > 0.16 && cost.codex! < 0.18);
  assert.equal(reserveReviews([m], [{ id: "run", reviews: ["codex"] }], () => ["old"]).codex, 0);
});

it("a lead crossing the average keeps a bounded reserve for its review", () => {
  const weekly = { ...row, expected: undefined };
  const other = forecast({ ...weekly, driver: "antigravity" }, [], history, now);
  for (const offset of [0, -1, 1, hour]) {
    const active = { ...lead("writer"), start: now - 2 * hour - offset, end: null };
    const meter = forecast(weekly, [done, active], history, now);
    const held = weekly.left! - meter.reviewBudget(0).spare;
    assert.ok(held > 0 && held <= meter.estimates.lead!.ms * meter.price + 1e-8, String(held));
    for (const leadCost of [0, 1])
      assert.deepEqual(reviewPlan([meter, other], "any-two", "codex", { leadCost })?.accounts, ["codex", "antigravity"]);
  }
});
