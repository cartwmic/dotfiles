import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import register, { CUSTOM_TYPE, fetchReminder } from "./index.ts";

function withScratchHome(scriptBody: string, threadId: string | undefined, fn: () => void) {
	const dir = mkdtempSync(join(tmpdir(), "pi-role-reminder-"));
	const script = join(dir, ".local/share/agent-harness/hooks/caller_limits.py");
	mkdirSync(join(dir, ".local/share/agent-harness/hooks"), { recursive: true });
	writeFileSync(script, scriptBody);
	const prevHome = process.env.HOME;
	const prevThread = process.env.T3CODE_THREAD_ID;
	process.env.HOME = dir;
	if (threadId === undefined) delete process.env.T3CODE_THREAD_ID;
	else process.env.T3CODE_THREAD_ID = threadId;
	try {
		fn();
	} finally {
		if (prevHome === undefined) delete process.env.HOME;
		else process.env.HOME = prevHome;
		if (prevThread === undefined) delete process.env.T3CODE_THREAD_ID;
		else process.env.T3CODE_THREAD_ID = prevThread;
		rmSync(dir, { recursive: true, force: true });
	}
}

function wire(persistImmediately: boolean) {
	const handlers: Record<string, Array<(...args: any[]) => any>> = {};
	const sent: Array<{ msg: any; opts: any }> = [];
	const history: any[] = [{ role: "compactionSummary", summary: "s" }];
	const pi: any = {
		on(event: string, handler: (...args: any[]) => any) {
			(handlers[event] ||= []).push(handler);
		},
		sendMessage(msg: any, opts: any) {
			sent.push({ msg, opts });
			if (persistImmediately) {
				history.push({ role: "custom", ...msg, timestamp: 1 });
			}
		},
	};
	register(pi);
	return { handlers, sent, history };
}

test("manual/auto-compact sends once and context does not duplicate when already in history", () => {
	const text = "Your history was just shortened. Your first message began:\n\nSeat: Builder";
	withScratchHome(`import sys\nif "--remind" in sys.argv: print(${JSON.stringify(text)})\n`, "t-builder", () => {
		const { handlers, sent, history } = wire(true);
		for (const fn of handlers.session_compact) fn({ type: "session_compact", reason: "manual", willRetry: false });
		assert.equal(sent.length, 1);
		assert.deepEqual(sent[0], { msg: { customType: CUSTOM_TYPE, content: text, display: false }, opts: { triggerTurn: false } });
		history.push({ role: "user", content: "next step" });
		for (const fn of handlers.context) {
			assert.equal(fn({ type: "context", messages: history }), undefined);
		}
	});
});

test("deferred sendMessage during mid-run compaction injects once on the next context event", () => {
	const text = "Your history was just shortened. Your first message began:\n\nSeat: Builder";
	withScratchHome(`import sys\nif "--remind" in sys.argv: print(${JSON.stringify(text)})\n`, "t-builder", () => {
		const { handlers, sent, history } = wire(false);
		for (const fn of handlers.session_compact) fn({ type: "session_compact", reason: "threshold", willRetry: false });
		assert.equal(sent.length, 1);
		const first = handlers.context[0]({ type: "context", messages: history });
		assert.equal(first.messages.length, 2);
		assert.equal(first.messages[1].customType, CUSTOM_TYPE);
		assert.equal(first.messages[1].content, text);
		assert.equal(handlers.context[0]({ type: "context", messages: first.messages }), undefined);
	});
});

test("thread without a role or without T3CODE_THREAD_ID gets no reminder", () => {
	withScratchHome("import sys\n", "t-plain", () => {
		const { handlers, sent } = wire(true);
		for (const fn of handlers.session_compact) fn({ type: "session_compact", reason: "manual", willRetry: false });
		assert.equal(sent.length, 0);
	});
	withScratchHome("import sys\nprint('should not run')\n", undefined, () => {
		const { handlers, sent } = wire(true);
		for (const fn of handlers.session_compact) fn({ type: "session_compact", reason: "manual", willRetry: false });
		assert.equal(sent.length, 0);
	});
});

test("missing script fails open and returns empty string", () => {
	assert.equal(fetchReminder("/nonexistent/caller_limits.py", "t-1"), "");
});
