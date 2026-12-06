// Changes process state and puts it back, three ways: the guard must let all of them through.
import test from "node:test";
import assert from "node:assert/strict";

test("clean: env set and restored in try/finally", () => {
	const before = process.env.NODE_LEAK_FIXTURE;
	process.env.NODE_LEAK_FIXTURE = "inside";
	try { assert.equal(process.env.NODE_LEAK_FIXTURE, "inside"); } finally { if (before === undefined) delete process.env.NODE_LEAK_FIXTURE; else process.env.NODE_LEAK_FIXTURE = before; }
});

test("clean: env and a global set, restored in t.after", (t) => {
	process.env.NODE_LEAK_FIXTURE = "later";
	globalThis.__nodeLeakFixture = 1;
	t.after(() => { delete process.env.NODE_LEAK_FIXTURE; delete globalThis.__nodeLeakFixture; });
});

test("clean: a parent holds state while its subtests run, then puts it back", async (t) => {
	process.env.NODE_LEAK_FIXTURE = "held";
	try {
		await t.test("first subtest", () => {});
		await t.test("second subtest", () => {});
	} finally { delete process.env.NODE_LEAK_FIXTURE; }
});

test("clean: a mock restored by the test context", (t) => {
	t.mock.method(globalThis, "fetch", async () => new Response("x"));
});
