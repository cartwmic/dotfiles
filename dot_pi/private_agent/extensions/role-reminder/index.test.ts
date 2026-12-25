import assert from "node:assert/strict";
import test from "node:test";
import { CUSTOM_TYPE, fetchReminder, registerRoleReminder } from "./index.ts";

function harness(options: Parameters<typeof registerRoleReminder>[1] = {}) {
	const handlers: Record<string, Array<(...args: any[]) => any>> = {};
	const sent: Array<{ msg: any; opts: any }> = [];
	const pi: any = {
		on(event: string, handler: (...args: any[]) => any) {
			(handlers[event] ||= []).push(handler);
		},
		sendMessage(msg: any, opts: any) {
			sent.push({ msg, opts });
		},
	};
	registerRoleReminder(pi, options);
	return { handlers, sent };
}

test("idle compaction appends the reminder without starting a turn", () => {
	const text = "Your history was just shortened. Your first message began:\n\nSeat: Builder";
	const { handlers, sent } = harness({
		threadId: () => "t-builder",
		fetch: () => text,
	});
	for (const fn of handlers.session_compact) fn({ type: "session_compact", reason: "manual", willRetry: false }, { isIdle: () => true });
	assert.equal(sent.length, 1);
	assert.deepEqual(sent[0], { msg: { customType: CUSTOM_TYPE, content: text, display: false }, opts: { triggerTurn: false } });
	// Already persisted on idle compaction, so context handler does not duplicate it.
	for (const fn of handlers.context) {
		assert.equal(fn({ type: "context", messages: [{ role: "compactionSummary", summary: "s" }] }), undefined);
	}
});

test("mid-run compaction injects the reminder on the immediate next context event once", () => {
	const text = "Your history was just shortened. Your first message began:\n\nSeat: Builder";
	const { handlers, sent } = harness({
		threadId: () => "t-builder",
		fetch: () => text,
	});
	for (const fn of handlers.session_compact) fn({ type: "session_compact", reason: "threshold", willRetry: false }, { isIdle: () => false });
	assert.equal(sent.length, 1);
	const first = handlers.context[0]({ type: "context", messages: [{ role: "compactionSummary", summary: "s" }] });
	assert.equal(first.messages.length, 2);
	assert.equal(first.messages[1].customType, CUSTOM_TYPE);
	assert.equal(first.messages[1].content, text);
	// Second context event does not re-inject it.
	assert.equal(handlers.context[0]({ type: "context", messages: first.messages }), undefined);
});

test("thread without a role or without T3CODE_THREAD_ID gets no reminder", () => {
	const { handlers, sent } = harness({
		threadId: () => "t-plain",
		fetch: () => "",
	});
	for (const fn of handlers.session_compact) fn({ type: "session_compact", reason: "manual", willRetry: false }, { isIdle: () => true });
	assert.equal(sent.length, 0);

	let called = false;
	const noThread = harness({
		threadId: () => "",
		fetch: () => {
			called = true;
			return "should not run";
		},
	});
	for (const fn of noThread.handlers.session_compact) fn({ type: "session_compact", reason: "manual", willRetry: false }, { isIdle: () => true });
	assert.equal(called, false);
	assert.equal(noThread.sent.length, 0);
});

test("missing script fails open and returns empty string", () => {
	assert.equal(fetchReminder("/nonexistent/caller_limits.py", "t-1"), "");
});
