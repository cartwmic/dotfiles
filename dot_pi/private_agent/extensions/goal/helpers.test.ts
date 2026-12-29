// Unit tests for goal-loop pure helpers.
//   goal-loop.bound-the-loop-with-a-turn-budget
//   goal-loop.evaluate-each-turn-once
//   goal-loop.pluggable-command-judge
import { describe, expect } from "bun:test";
import { nightlyTest } from "../../../../scripts/nightly-bun.ts";
const test = nightlyTest(import.meta.path.split("/").slice(-2).join("/"));
import {
	commandVerdict,
	decideAfterEvaluation,
	decideAgentEndBoundary,
	isInterruptedStop,
	lastAssistantInfo,
	normalizeGoalConfig,
	parseGoalArg,
	parseVerdict,
	resolveSetting,
	resolvesPendingErrorOnTurnStart,
	shouldStopForBudget,
	verdictFromToolArgs,
} from "./helpers.ts";

describe("parseVerdict — goal-loop.handle-evaluation-failure", () => {
	test("clean JSON object", () => {
		const v = parseVerdict('{"met": true, "reason": "all tests pass"}');
		expect(v.met).toBe(true);
		expect(v.reason).toBe("all tests pass");
	});

	test("JSON embedded in prose still parses", () => {
		const v = parseVerdict('Here is my verdict: {"met": false, "reason": "lint failed"} done');
		expect(v.met).toBe(false);
		expect(v.reason).toBe("lint failed");
	});

	test("garbage defaults to not-met with raw text as reason", () => {
		const v = parseVerdict("I think it is probably fine?");
		expect(v.met).toBe(false);
		expect(v.reason).toContain("probably fine");
	});

	test("empty input is non-fatal and not-met", () => {
		const v = parseVerdict("");
		expect(v.met).toBe(false);
		expect(typeof v.reason).toBe("string");
	});

	test("non-boolean met coerces to not-met", () => {
		const v = parseVerdict('{"met": "yes", "reason": "x"}');
		expect(v.met).toBe(false);
	});
});

describe("verdictFromToolArgs — goal-loop.judge-each-completed-turn (capture path)", () => {
	test("valid tool args become a verdict", () => {
		expect(verdictFromToolArgs({ met: true, reason: "echoed back" })).toEqual({ met: true, reason: "echoed back" });
		expect(verdictFromToolArgs({ met: false, reason: "  " })).toEqual({ met: false, reason: "(no reason given)" });
	});

	test("missing/invalid met → undefined (caller falls back to text parse)", () => {
		expect(verdictFromToolArgs({ reason: "x" })).toBeUndefined();
		expect(verdictFromToolArgs({ met: "yes", reason: "x" })).toBeUndefined();
		expect(verdictFromToolArgs(null)).toBeUndefined();
		expect(verdictFromToolArgs("nope")).toBeUndefined();
	});
});

describe("parseGoalArg — goal-loop.clear-a-goal", () => {
	test("empty arg is status", () => {
		expect(parseGoalArg("").mode).toBe("status");
		expect(parseGoalArg("   ").mode).toBe("status");
	});

	test("explicit status keyword and ? are status (not a set)", () => {
		expect(parseGoalArg("status").mode).toBe("status");
		expect(parseGoalArg("  STATUS ").mode).toBe("status");
		expect(parseGoalArg("?").mode).toBe("status");
		expect(parseGoalArg("check status of the build").mode).toBe("set");
	});

	test("clear and all aliases", () => {
		for (const a of ["clear", "stop", "off", "reset", "none", "cancel", "CLEAR", "  Stop "]) {
			expect(parseGoalArg(a).mode).toBe("clear");
		}
	});

	test("non-empty condition is set", () => {
		const r = parseGoalArg("all tests in test/auth pass");
		expect(r.mode).toBe("set");
		expect(r.condition).toBe("all tests in test/auth pass");
	});

	test("a condition that merely contains an alias word is still set", () => {
		expect(parseGoalArg("stop the flaky tests from failing").mode).toBe("set");
	});
});

describe("shouldStopForBudget — goal-loop.bound-the-loop-with-a-turn-budget / evaluate-each-turn-once", () => {
	test("stops once elapsed turns reach the budget", () => {
		expect(shouldStopForBudget(25, 25)).toBe(true);
		expect(shouldStopForBudget(26, 25)).toBe(true);
	});

	test("continues while under budget", () => {
		expect(shouldStopForBudget(1, 25)).toBe(false);
		expect(shouldStopForBudget(24, 25)).toBe(false);
	});
});

describe("commandVerdict — goal-loop.pluggable-command-judge", () => {
	test("exit 0 is met", () => {
		expect(commandVerdict(0, "GATE-PASS: x")).toEqual({ met: true, reason: "GATE-PASS: x" });
	});
	test("exit 0 with empty output still met", () => {
		expect(commandVerdict(0, "   ")).toEqual({ met: true, reason: "judge command exited 0" });
	});
	test("non-zero is not met, output surfaced as reason", () => {
		expect(commandVerdict(1, "GATE-FAIL tasks 1 3 unchecked")).toEqual({
			met: false,
			reason: "GATE-FAIL tasks 1 3 unchecked",
		});
	});
	test("non-zero with empty output reports the code", () => {
		expect(commandVerdict(7, "")).toEqual({ met: false, reason: "judge command exited 7" });
	});
	test("null code (spawn-level) is not met", () => {
		expect(commandVerdict(null, "").met).toBe(false);
	});
});

describe("normalizeGoalConfig — goal-loop.pluggable-command-judge", () => {
	test("accepts a judgeCommand string", () => {
		expect(normalizeGoalConfig({ judgeCommand: "make verify" })).toEqual({
			judgeCommand: "make verify",
		});
	});
	test("drops blank judgeCommand", () => {
		expect(normalizeGoalConfig({ judgeCommand: "   " })).toEqual({});
	});
});

describe("normalizeGoalConfig / resolveSetting — goal-loop.configurable-judge-and-budget", () => {
	test("valid config fields are kept", () => {
		expect(normalizeGoalConfig({ judgeModel: "deepseek/deepseek-v4-flash", maxTurns: 10 })).toEqual({
			judgeModel: "deepseek/deepseek-v4-flash",
			maxTurns: 10,
		});
	});

	test("invalid/empty fields are dropped, never throws", () => {
		expect(normalizeGoalConfig({ judgeModel: "  ", maxTurns: -3 })).toEqual({});
		expect(normalizeGoalConfig(null)).toEqual({});
		expect(normalizeGoalConfig("nope")).toEqual({});
		expect(normalizeGoalConfig({ maxTurns: 4.9 })).toEqual({ maxTurns: 4 });
	});

	const num = (s: string) => {
		const n = Number.parseInt(s, 10);
		return Number.isFinite(n) && n > 0 ? n : undefined;
	};

	test("env overrides config overrides default", () => {
		expect(resolveSetting("7", num, 10, 25)).toBe(7); // env wins
		expect(resolveSetting(undefined, num, 10, 25)).toBe(10); // config wins
		expect(resolveSetting("", num, undefined, 25)).toBe(25); // default
		expect(resolveSetting("garbage", num, 10, 25)).toBe(10); // bad env falls through to config
	});

	test("string setting precedence (judge model)", () => {
		const id = (s: string) => s;
		expect(resolveSetting("anthropic/claude-haiku-4-5", id, "deepseek/x", "")).toBe("anthropic/claude-haiku-4-5");
		expect(resolveSetting(undefined, id, "deepseek/x", "")).toBe("deepseek/x");
	});
});

describe("lastAssistantInfo / isInterruptedStop / decideAgentEndBoundary — goal-loop.interrupt-stops-the-loop / preserve-across-native-retries", () => {
	const mk = (role: string, text: string, stopReason?: string) => ({
		role,
		content: [{ type: "text", text }],
		stopReason,
	});

	test("returns latest assistant text + stopReason", () => {
		const info = lastAssistantInfo([mk("user", "hi"), mk("assistant", "working", "aborted")]);
		expect(info.text).toBe("working");
		expect(info.stopReason).toBe("aborted");
	});

	test("non-array / empty is safe", () => {
		expect(lastAssistantInfo(undefined)).toEqual({ text: "" });
		expect(lastAssistantInfo([])).toEqual({ text: "" });
	});

	test("only aborted counts as interrupted; error defers to settled", () => {
		expect(isInterruptedStop("aborted")).toBe(true);
		expect(isInterruptedStop("error")).toBe(false);
		expect(isInterruptedStop("stop")).toBe(false);
		expect(isInterruptedStop("toolUse")).toBe(false);
		expect(isInterruptedStop(undefined)).toBe(false);
	});

	test("agent_end boundary: user abort stops, resumed auto-compact preserves", () => {
		expect(decideAgentEndBoundary("aborted")).toBe("stop");
		expect(decideAgentEndBoundary("aborted", true)).toBe("preserve");
		expect(decideAgentEndBoundary("error", true)).toBe("defer");
		expect(decideAgentEndBoundary("stop", true)).toBe("evaluate");
		expect(decideAgentEndBoundary("toolUse")).toBe("evaluate");
		expect(decideAgentEndBoundary(undefined)).toBe("evaluate");
	});
});

describe("resolvesPendingErrorOnTurnStart — goal-loop.preserve-across-native-retries", () => {
	test("a turn starting after a deferred error supersedes it", () => {
		expect(resolvesPendingErrorOnTurnStart({ active: true, pendingError: true })).toBe(true);
	});

	test("no pending error → nothing to resolve", () => {
		expect(resolvesPendingErrorOnTurnStart({ active: true })).toBe(false);
		expect(resolvesPendingErrorOnTurnStart({ active: true, pendingError: false })).toBe(false);
	});

	test("an inactive or absent goal is never touched", () => {
		expect(resolvesPendingErrorOnTurnStart({ active: false, pendingError: true })).toBe(false);
		expect(resolvesPendingErrorOnTurnStart(undefined)).toBe(false);
	});
});

describe("decideAfterEvaluation — goal-loop.complete-when-condition-met / continue-when-condition-not-met", () => {
	test("met wins even when the budget is reached on the same turn (clarify I1)", () => {
		expect(decideAfterEvaluation({ turns: 4, maxTurns: 4 }, { met: true, reason: "ok" })).toBe("achieved");
	});

	test("not-met at budget → exhausted", () => {
		expect(decideAfterEvaluation({ turns: 4, maxTurns: 4 }, { met: false, reason: "nope" })).toBe("exhausted");
	});

	test("not-met under budget → continue", () => {
		expect(decideAfterEvaluation({ turns: 2, maxTurns: 4 }, { met: false, reason: "nope" })).toBe("continue");
	});

	test("met under budget → achieved", () => {
		expect(decideAfterEvaluation({ turns: 1, maxTurns: 4 }, { met: true, reason: "done" })).toBe("achieved");
	});
});
