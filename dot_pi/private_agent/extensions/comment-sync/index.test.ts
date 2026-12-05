// Run: node --test dot_pi/private_agent/extensions/comment-sync/index.test.ts
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import extension, { create, guard, inject, payload } from "./index.ts";

const REAL = join(dirname(fileURLToPath(import.meta.url)), "../../../../dot_local/share/agent-harness/hooks/executable_comment_sync_adapter.py");

/** A stub adapter: logs its argv and stdin to LOG, then behaves as MODE says. */
function stub(mode: string): { script: string; log: string } {
	const dir = mkdtempSync(join(tmpdir(), "comment-sync-stub-"));
	const script = join(dir, "adapter.py");
	const log = join(dir, "calls.jsonl");
	writeFileSync(
		script,
		[
			"import json, sys",
			"body = sys.stdin.read()",
			`open(${JSON.stringify(log)}, 'a').write(json.dumps({'argv': sys.argv[1:], 'stdin': json.loads(body)}) + '\\n')`,
			`mode = ${JSON.stringify(mode)}`,
			"if mode == 'unread':",
			"    sys.stderr.write('comment-sync: 2 unread owner comments on artifact abc'); sys.exit(2)",
			"if mode == 'crash': sys.exit(1)",
			"if mode == 'inject':",
			"    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': 'UNREAD: owner said fix the title'}}))",
			"if mode == 'garbage': print('not json')",
			"",
		].join("\n"),
	);
	return { script, log };
}
import { readFileSync } from "node:fs";
const readCalls = (log: string): any[] => {
	try {
		return readFileSync(log, "utf8").trim().split("\n").filter(Boolean).map((l) => JSON.parse(l));
	} catch {
		return [];
	}
};

test("Pi tool calls map to the Claude shape; other tools map to nothing", () => {
	assert.deepEqual(payload("bash", { command: "gh pr merge 1" }), { tool_name: "Bash", tool_input: { command: "gh pr merge 1" } });
	assert.deepEqual(payload("write", { path: "/tmp/x", content: "hi" }), { tool_name: "Write", tool_input: { file_path: "/tmp/x" } });
	assert.deepEqual(payload("edit", { path: "/tmp/x", edits: [] }), { tool_name: "Edit", tool_input: { file_path: "/tmp/x" } });
	for (const name of ["mcp__shartifacts__create_artifact", "mcp__shartifacts__update_artifact", "mcp__plane__page"])
		assert.deepEqual(payload(name, { id: "a" }), { tool_name: name, tool_input: { id: "a" } });
	for (const [name, input] of [["read", { path: "/x" }], ["grep", { pattern: "x" }], ["mcp__t3-code__preview_open", { url: "http://x" }], ["mcp__shartifacts__get_artifact", { id: "a" }], ["bash", {}], ["write", {}]] as const)
		assert.equal(payload(name, input), undefined, name);
});

test("unread comments: the adapter's exit 2 blocks the call with its stderr as the reason, and gets the Claude-shaped payload with the call's cwd", async () => {
	const s = stub("unread");
	const blocked = await guard({ script: s.script })({ toolName: "bash", input: { command: "gh pr merge 1" } }, { cwd: "/work/tree" });
	assert.deepEqual(blocked, { block: true, reason: "comment-sync: 2 unread owner comments on artifact abc" });
	assert.deepEqual(readCalls(s.log), [{ argv: ["--harness", "pi"], stdin: { tool_name: "Bash", tool_input: { command: "gh pr merge 1" }, cwd: "/work/tree" } }]);
});

test("clean: exit 0 lets the call through", async () => {
	const s = stub("clean");
	assert.equal(await guard({ script: s.script })({ toolName: "mcp__shartifacts__create_artifact", input: { title: "t" } }, { cwd: "/w" }), undefined);
	assert.equal(readCalls(s.log).length, 1);
});

test("a spawn failure (missing script) or a crashing adapter lets the call through", async () => {
	assert.equal(await guard({ script: join(tmpdir(), "comment-sync-missing.py") })({ toolName: "bash", input: { command: "x" } }, { cwd: "/w" }), undefined);
	assert.equal(await guard({ script: stub("crash").script })({ toolName: "bash", input: { command: "x" } }, { cwd: "/w" }), undefined);
	const throwing = guard({ run: async () => { throw new Error("boom"); } });
	assert.equal(await throwing({ toolName: "bash", input: { command: "x" } }, { cwd: "/w" }), undefined);
});

test("a hung adapter is killed at the time box and the call passes", async () => {
	const dir = mkdtempSync(join(tmpdir(), "comment-sync-hang-"));
	const script = join(dir, "hang.py");
	writeFileSync(script, "import time\ntime.sleep(60)\n");
	const started = Date.now();
	assert.equal(await guard({ script, timeoutMs: 300 })({ toolName: "bash", input: { command: "x" } }, { cwd: "/w" }), undefined);
	assert.ok(Date.now() - started < 10_000);
});

test("tools the gates do not look at never start the adapter", async () => {
	const s = stub("unread");
	const handler = guard({ script: s.script });
	for (const [toolName, input] of [["read", { path: "/x" }], ["grep", { pattern: "x" }], ["mcp__plane__workitem", { id: "1" }], ["bash", {}]] as const)
		assert.equal(await handler({ toolName, input }, { cwd: "/w" }), undefined, toolName);
	assert.deepEqual(readCalls(s.log), []);
});

test("turn start: the adapter's inject context becomes a hidden message", async () => {
	const s = stub("inject");
	const out = await inject({ script: s.script })({ prompt: "hi" }, { cwd: "/work/tree" });
	assert.deepEqual(out, { message: { customType: "comment_sync", content: "UNREAD: owner said fix the title", display: false } });
	assert.deepEqual(readCalls(s.log), [{ argv: ["--harness", "pi", "--event", "inject"], stdin: { cwd: "/work/tree" } }]);
});

test("turn start: empty output, garbage output, a crash and a missing script inject nothing", async () => {
	for (const mode of ["clean", "garbage", "crash"]) assert.equal(await inject({ script: stub(mode).script })({}, { cwd: "/w" }), undefined, mode);
	assert.equal(await inject({ script: join(tmpdir(), "comment-sync-missing.py") })({}, { cwd: "/w" }), undefined);
});

test("no ctx is kept across calls: each call's cwd is the one it was given", async () => {
	const s = stub("clean");
	const handler = guard({ script: s.script });
	await handler({ toolName: "bash", input: { command: "a" } }, { cwd: "/one" });
	await handler({ toolName: "bash", input: { command: "b" } }, { cwd: "/two" });
	assert.deepEqual(readCalls(s.log).map((c) => c.stdin.cwd), ["/one", "/two"]);
	const source = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "index.ts"), "utf8");
	assert.doesNotMatch(source, /=\s*ctx\b|savedCtx|\bctx\s*=/, "ctx must not be assigned to a longer-lived variable");
});

test("the extension registers tool_call and before_agent_start; a subagent child registers only tool_call", () => {
	const seen: string[] = [];
	extension({ on: (name: string) => seen.push(name) } as any);
	assert.deepEqual(seen, ["tool_call", "before_agent_start"]);
	const child: string[] = [];
	create({ env: { PI_SUBAGENT_CHILD: "1" } })({ on: (name: string) => child.push(name) } as any);
	assert.deepEqual(child, ["tool_call"]);
});

test("the real adapter (from this tree), run through the Pi extension, passes an ordinary Bash call", async () => {
	const out = await guard({ script: REAL })({ toolName: "bash", input: { command: "ls" } }, { cwd: tmpdir() });
	assert.equal(out, undefined);
});
