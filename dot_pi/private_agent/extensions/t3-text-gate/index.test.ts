// Run: node --test dot_pi/private_agent/extensions/t3-text-gate/index.test.ts
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import extension, { guard } from "./index.ts";

/** A gate that ends the way BODY says; `call` holds the payload it got. */
const gate = (body: string): string => {
	const script = join(mkdtempSync(join(tmpdir(), "t3-text-gate-")), "gate.py");
	writeFileSync(script, `import json, sys, time\ncall = json.load(sys.stdin)\n${body}\n`);
	return script;
};
const respond = (input: unknown, toolName = "mcp__t3-code__pull_request_respond") => ({ toolName, input });
const ctx = { cwd: "/work/tree" };

test("a refusal blocks the call with the gate's own words, and the gate gets the call and its folder", async () => {
	const script = gate("sys.stderr.write(json.dumps([sys.argv[1:], call])); sys.exit(2)");
	for (const toolName of ["mcp__t3-code__pull_request_respond", "mcp__t3_code__create_issue"]) {
		const answer = await guard({ script })(respond({ body: "text" }, toolName), ctx);
		assert.equal(answer?.block, true);
		assert.deepEqual(JSON.parse(answer!.reason), [["--harness", "pi"], { tool_name: toolName, tool_input: { body: "text" }, cwd: "/work/tree" }]);
	}
});

test("a call the gate passes goes through", async () => {
	assert.equal(await guard({ script: gate("sys.exit(10)") })(respond({ body: "text" }), ctx), undefined);
});

test("when the gate did not run, a call with text is refused and one without text passes", async () => {
	for (const [script, timeoutMs] of [[join(tmpdir(), "no-such-gate.py"), 5_000], [gate("sys.exit(0)"), 5_000], [gate("sys.exit(1)"), 5_000], [gate("sys.exit(2)"), 5_000], [gate("time.sleep(60)"), 300]] as const) {
		const handler = guard({ script, timeoutMs });
		for (const input of [{ body: "text" }, { title: "text" }, { comments: [{ body: "text" }] }]) assert.match((await handler(respond(input), ctx))?.reason ?? "", /did not run/);
		for (const input of [{ resolved: true }, { comments: [] }, { resolved: true, comments: [] }, {}, undefined]) assert.equal(await handler(respond(input), ctx), undefined);
	}
});

test("other tools never start the gate", async () => {
	const handler = guard({ run: async () => assert.fail("the gate was started") });
	for (const toolName of ["bash", "mcp__t3-code__t3_thread_send", "mcp__t3-code__pull_request_merge", "mcp__github__create_issue"]) assert.equal(await handler(respond({ body: "text" }, toolName), ctx), undefined);
});

test("the extension listens to tool calls", () => {
	const seen: string[] = [];
	extension({ on: (name: string) => seen.push(name) } as never);
	assert.deepEqual(seen, ["tool_call"]);
});
