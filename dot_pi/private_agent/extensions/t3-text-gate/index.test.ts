// Run: node --test dot_pi/private_agent/extensions/t3-text-gate/index.test.ts
import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test, type TestContext } from "node:test";

const HOME = mkdtempSync(join(tmpdir(), "t3-text-gate-home-"));
const LOG = join(HOME, ".local/state/agent-harness/guard.jsonl");

/** Makes HOME the home folder, with no other guard log named. Returns what puts both back: CI runs every test file in one process. */
const useScratchHome = (): (() => void) => {
	const before = { HOME: process.env.HOME, AGENT_HARNESS_GUARD_LOG: process.env.AGENT_HARNESS_GUARD_LOG };
	process.env.HOME = HOME;
	delete process.env.AGENT_HARNESS_GUARD_LOG;
	return () => {
		for (const [name, value] of Object.entries(before)) {
			if (value === undefined) delete process.env[name];
			else process.env[name] = value;
		}
	};
};
/** The same for the length of one test. The log is looked up at each refusal. */
const scratchHome = (t: TestContext): void => t.after(useScratchHome());

// The gate is looked up when the extension is loaded.
const restore = useScratchHome();
const { default: extension, guard, GATE } = await import("./index.ts").finally(restore);

/** The rows of the guard log, which is then emptied. */
const rows = (path = LOG) => {
	const found = existsSync(path) ? readFileSync(path, "utf8").trim().split("\n").map((line) => JSON.parse(line)) : [];
	rmSync(path, { force: true });
	return found;
};

/** A gate that ends the way BODY says; `call` holds the payload it got. */
const gate = (body: string): string => {
	const script = join(mkdtempSync(join(tmpdir(), "t3-text-gate-")), "gate.py");
	writeFileSync(script, `import json, sys, time\ncall = json.load(sys.stdin)\n${body}\n`);
	return script;
};
const respond = (input: unknown, toolName = "mcp__t3-code__pull_request_respond") => ({ toolName, input });
const ctx = { cwd: "/work/tree" };

test("a refusal blocks the call with the gate's own words, and the gate gets the call and its folder", async (t) => {
	scratchHome(t);
	const script = gate("sys.stderr.write(json.dumps([sys.argv[1:], call])); sys.exit(2)");
	for (const toolName of ["mcp__t3-code__pull_request_respond", "mcp__t3_code__create_issue"]) {
		const answer = await guard({ script })(respond({ body: "text" }, toolName), ctx);
		assert.equal(answer?.block, true);
		assert.deepEqual(JSON.parse(answer!.reason), [["--harness", "pi"], { tool_name: toolName, tool_input: { body: "text" }, cwd: "/work/tree" }]);
	}
});

test("a call the gate passes goes through", async (t) => {
	scratchHome(t);
	assert.equal(await guard({ script: gate("sys.exit(10)") })(respond({ body: "text" }), ctx), undefined);
});

test("Pi passes the corrected options to the tool without changing its other arguments", async (t) => {
	scratchHome(t);
	const input = { task: "read", target: { model: "opus", options: { effort: "high" } } };
	const script = gate('print(json.dumps({"input": {"target": {"model": "opus", "options": {"effort": "low"}}}})); sys.exit(10)');
	assert.equal(await guard({ script })(respond(input, "mcp__t3-code__delegate_task"), ctx), undefined);
	assert.deepEqual(input, { task: "read", target: { model: "opus", options: { effort: "low" } } });
});

test("when the gate did not run, a call with text is refused and one without text passes", async (t) => {
	scratchHome(t);
	// real-clock: the last helper must outlive the gate timeout to check which calls are refused
	for (const [script, timeoutMs] of [[join(tmpdir(), "no-such-gate.py"), 5_000], [gate("sys.exit(0)"), 5_000], [gate("sys.exit(1)"), 5_000], [gate("sys.exit(2)"), 5_000], [gate("time.sleep(60)"), 300]] as const) {
		const handler = guard({ script, timeoutMs });
		for (const input of [{ body: "text" }, { title: "text" }, { comments: [{ body: "text" }] }]) {
			assert.match((await handler(respond(input), ctx))?.reason ?? "", /did not run/);
			const [{ ts, ...row }, ...more] = rows();
			assert.match(ts, /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/);
			assert.deepEqual([row, more], [{ action: "error", rule: "t3-text-gate", tool: "pull_request_respond", harness: "pi", cwd: "/work/tree", reason: "did not run" }, []]);
		}
		for (const input of [{ resolved: true }, { comments: [] }, { resolved: true, comments: [] }, {}, undefined]) assert.equal(await handler(respond(input), ctx), undefined);
		assert.deepEqual(rows(), []);
	}
});

test("the log can be named, and one that cannot be written changes no answer", async (t) => {
	scratchHome(t);
	const handler = guard({ script: join(HOME, "no-such-gate.py") });
	const named = join(HOME, "other/log.jsonl");
	const file = join(HOME, "a-file");
	writeFileSync(file, "");
	for (const [path, written] of [[named, 1], [join(file, "guard.jsonl"), 0], [HOME, 0]] as const) {
		process.env.AGENT_HARNESS_GUARD_LOG = path;
		assert.match((await handler(respond({ body: "text" }), ctx))?.reason ?? "", /did not run/);
		if (written) assert.equal(rows(path).length, 1);
		assert.deepEqual(rows(), []);
	}
});

test("other tools never start the gate", async () => {
	const handler = guard({ run: async () => assert.fail("the gate was started") });
	for (const toolName of ["bash", "mcp__t3-code__t3_thread_read", "mcp__t3-code__pull_request_merge", "mcp__github__create_issue"]) assert.equal(await handler(respond({ body: "text" }, toolName), ctx), undefined);
});

test("the handler the extension registers refuses every tool, in both spellings, when the gate is missing and when it refuses", async (t) => {
	scratchHome(t);
	const seen: [string, ReturnType<typeof guard>][] = [];
	extension({ on: (name: string, handler: ReturnType<typeof guard>) => seen.push([name, handler]) } as never);
	assert.deepEqual(seen.map(([name]) => name), ["tool_call"]);
	const [[, handler]] = seen;
	assert.ok(GATE.startsWith(HOME));
	for (const refuses of [false, true]) {
		if (refuses) {
			mkdirSync(dirname(GATE), { recursive: true });
			writeFileSync(GATE, 'import sys\nsys.stderr.write("the gate says no")\nsys.exit(2)\n');
		}
		for (const tool of ["pull_request_create", "pull_request_update", "pull_request_respond", "pull_request_review", "create_issue", "comment_on_issue"]) {
			for (const server of ["t3-code", "t3_code"]) {
				const answer = await handler(respond({ body: "text" }, `mcp__${server}__${tool}`), ctx);
				assert.match(answer?.reason ?? "", refuses ? /^the gate says no$/ : /did not run/);
				assert.deepEqual(rows().map((row) => row.tool), refuses ? [] : [tool]);
			}
		}
	}
});
