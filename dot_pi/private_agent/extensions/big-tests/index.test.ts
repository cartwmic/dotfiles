// Run: node --test dot_pi/private_agent/extensions/big-tests/index.test.ts
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import extension, { move } from "./index.ts";

const dir = mkdtempSync(join(tmpdir(), "big-tests-"));
/** A stand-in for the classifier, whose own answers are tested in tests/agent-kill-guard/test_big_tests_move.py. */
const script = (name: string, body: string) => {
	writeFileSync(join(dir, name), `import json, sys\nsent = json.load(sys.stdin)\n${body}\n`);
	return join(dir, name);
};
const run = (path: string, toolName = "bash", input: Record<string, unknown> = { command: "npm test", timeout: 5 }) => {
	move(path)({ toolName, input });
	return input;
};

test("a big test run is changed in place, the agent is told, and the other inputs stay", () => {
	const seen = join(dir, "seen.json");
	const mover = script("mover.py", `open(${JSON.stringify(seen)}, "w").write(json.dumps(sent))
print(json.dumps({"hookSpecificOutput": {"updatedInput": {"command": "kgate -- npm test"}, "additionalContext": "it's moved"}}))`);
	assert.deepEqual(run(mover), { command: `printf '%s\\n' 'it'\\''s moved' >&2\nkgate -- npm test`, timeout: 5 });
	assert.deepEqual(JSON.parse(readFileSync(seen, "utf8")), { tool_name: "pi", cwd: process.cwd(), tool_input: { command: "npm test" } });
});

test("no answer, a refusal, an answer that cannot be read and another tool leave the command as typed", () => {
	const typed = { command: "npm test", timeout: 5 };
	for (const [name, body] of [["silent", "pass"], ["refuses", "print('{}'); sys.exit(2)"], ["broken", "print('{')"]]) assert.deepEqual(run(script(`${name}.py`, body)), typed, name);
	assert.deepEqual(run(script("any.py", "print('x')"), "read", { command: "npm test" }), { command: "npm test" });
});

test("the extension listens to tool calls", () => {
	const events: string[] = [];
	extension({ on: (event: string) => events.push(event) } as never);
	assert.deepEqual(events, ["tool_call"]);
});
