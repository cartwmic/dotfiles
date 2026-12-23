// Run: node --test dot_pi/private_agent/extensions/browse-only/index.test.ts
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { chmodSync, copyFileSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
// The hook logs refusals under XDG_STATE_HOME; point it at a scratch dir so the real state log is never touched.
process.env.XDG_STATE_HOME = mkdtempSync(join(tmpdir(), "browse-only-state-"));
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import extension, { guard, payload, refuse } from "./index.ts";

// The real hook as the personal profile gets it: its core is a template.
const HOOKS = join(dirname(fileURLToPath(import.meta.url)), "../../../../dot_local/share/agent-harness/hooks");
const INSTALLED = mkdtempSync(join(tmpdir(), "browse-only-hooks-"));
const REAL = join(INSTALLED, "browse_only_hook.py");
for (const name of ["browse_only_hook.py", "check_files.py"]) copyFileSync(join(HOOKS, name), join(INSTALLED, name));
writeFileSync(join(INSTALLED, "browse_only.py"), execFileSync("chezmoi", ["--source", mkdtempSync(join(tmpdir(), "browse-only-source-")), "execute-template", "--override-data", '{"profile": "personal"}'],
	{ input: readFileSync(join(HOOKS, "browse_only.py.tmpl"), "utf8"), encoding: "utf8" }));

test("Pi tool calls map to the payload the shared core's rule table speaks", () => {
	assert.deepEqual(payload("bash", { command: "open -a 'Google Chrome'" }), { tool_name: "Bash", tool_input: { command: "open -a 'Google Chrome'" } });
	assert.deepEqual(payload("powershell", { command: "curl 127.0.0.1:9333/json" }), { tool_name: "Bash", tool_input: { command: "curl 127.0.0.1:9333/json" } });
	assert.deepEqual(payload("write", { path: "/tmp/x", content: "hi" }), { tool_name: "Write", tool_input: { file_path: "/tmp/x" } });
	assert.deepEqual(payload("edit", { path: "/tmp/x", edits: [] }), { tool_name: "Edit", tool_input: { file_path: "/tmp/x" } });
	assert.deepEqual(payload("read", { path: "/tmp/x" }), { tool_name: "Read", tool_input: { file_path: "/tmp/x" } });
	assert.deepEqual(payload("mcp__t3-code__preview_open", { url: "http://x" }), { tool_name: "mcp__t3-code__preview_open", tool_input: { url: "http://x" } });
	assert.deepEqual(payload("mcp__browse__browse", { url: "http://x" }), { tool_name: "mcp__browse__browse", tool_input: { url: "http://x" } });
});

test("Pi's own browser tools reach the hook as a browser MCP server and the real hook refuses them", () => {
	for (const name of ["launch_browser", "navigate_browser", "evaluate_browser"]) {
		const mapped = payload(name, { url: "https://example.com" });
		assert.deepEqual(mapped, { tool_name: `mcp__pi-browser__${name}`, tool_input: { url: "https://example.com" } });
		assert.ok(refuse(mapped!, REAL), name);
	}
});

test("tools the guard does not cover, and malformed input, map to nothing", () => {
	for (const [name, input] of [["grep", { pattern: "x" }], ["find", { pattern: "x" }], ["ls", { path: "/" }], ["web_search", { query: "x" }], ["web_fetch", { url: "http://x" }], ["bash", {}], ["write", {}]] as const)
		assert.equal(payload(name, input), undefined, name);
	assert.equal(payload("bash", undefined), undefined);
});

test("a stub hook shows the mapped payload reaches the hook and its stderr becomes the reason", () => {
	const dir = mkdtempSync(join(tmpdir(), "browse-only-stub-"));
	const stub = join(dir, "stub.py");
	writeFileSync(stub, "import json, sys\npayload = json.load(sys.stdin)\nsys.stderr.write('refused: ' + payload['tool_name'] + ' ' + json.dumps(payload['tool_input']))\nsys.exit(2)\n");
	chmodSync(stub, 0o644);
	assert.equal(refuse({ tool_name: "Bash", tool_input: { command: "open -a Chrome" } }, stub), "refused: Bash {\"command\": \"open -a Chrome\"}");
});

test("fails open: a missing script, a missing python3 and an erroring script allow the call", () => {
	assert.equal(refuse({ tool_name: "Bash", tool_input: { command: "open -a Chrome" } }, join(tmpdir(), "browse-only-missing.py")), undefined);
	const dir = mkdtempSync(join(tmpdir(), "browse-only-broken-"));
	const broken = join(dir, "broken.py");
	// An internal error is the hook's own fail-open (exit 0, logged); any other non-refusal exit, like this crash, allows too.
	writeFileSync(broken, "import sys\nsys.stderr.write('boom')\nsys.exit(1)\n");
	chmodSync(broken, 0o644);
	assert.equal(refuse({ tool_name: "Bash", tool_input: { command: "open -a Chrome" } }, broken), undefined);
});

test("a hook that hangs refuses the call, with a line in the guard log", () => {
	const dir = mkdtempSync(join(tmpdir(), "browse-only-hang-"));
	const hang = join(dir, "hang.py");
	writeFileSync(hang, "import time\ntime.sleep(60)\n");
	const before = process.env.AGENT_HARNESS_GUARD_LOG;
	process.env.AGENT_HARNESS_GUARD_LOG = join(dir, "guard.jsonl");
	try {
		assert.ok(refuse({ tool_name: "Bash", tool_input: { command: "echo hello" } }, hang, 300)?.includes("the browse-only check did not finish in 0.3 seconds"));
		const line = JSON.parse(readFileSync(join(dir, "guard.jsonl"), "utf8"));
		assert.deepEqual([line.rule, line.check, line.limit, line.timed_out_s], ["timed-out", "browse-only check", "pi", 0.3]);
	} finally {
		if (before === undefined) delete process.env.AGENT_HARNESS_GUARD_LOG;
		else process.env.AGENT_HARNESS_GUARD_LOG = before;
	}
});

test("the tool_call handler blocks only a covered call the hook refuses", () => {
	const dir = mkdtempSync(join(tmpdir(), "browse-only-handler-"));
	const stub = join(dir, "stub.py");
	writeFileSync(stub, "import json, sys\npayload = json.load(sys.stdin)\nif payload['tool_name'] == 'Bash' and 'open -a' in payload['tool_input']['command']: sys.stderr.write('refused'); sys.exit(2)\n");
	chmodSync(stub, 0o644);
	const handler = guard(stub);
	assert.equal(handler({ toolName: "grep", input: { pattern: "open -a" } }), undefined);
	assert.equal(handler({ toolName: "bash", input: {} }), undefined);
	assert.equal(handler({ toolName: "bash", input: { command: "browse status" } }), undefined);
	const blocked = handler({ toolName: "bash", input: { command: "open -a 'Google Chrome'" } });
	assert.equal(blocked?.block, true);
	assert.equal(blocked?.reason, "refused");
});

test("the extension registers one tool_call handler", () => {
	const seen: string[] = [];
	extension({ on: (name: string) => seen.push(name) } as any);
	assert.deepEqual(seen, ["tool_call"]);
});

// The rest runs the real hook from the clone (step B1's browse_only_hook.py + browse_only.py).

test("the real hook refuses the routes Browse must own, through the Pi adapter", () => {
	const handler = guard(REAL);
	for (const [toolName, input] of [
		["bash", { command: "open -a \"Google Chrome\"" }],
		["bash", { command: "python3 - <<'EOF'\nimport playwright\nEOF" }],
		["bash", { command: "curl 127.0.0.1:9333/json" }],
		["bash", { command: "cat ~/.config/*/Default/*" }],
		["mcp__t3-code__preview_open", { url: "http://localhost:4173" }],
	] as const) {
		const blocked = handler({ toolName, input } as any);
		assert.equal(blocked?.block, true, toolName);
		assert.ok(blocked?.reason.includes("Browse"), String(blocked?.reason));
	}
});

test("the real hook allows ordinary work through the Pi adapter", () => {
	const handler = guard(REAL);
	assert.equal(handler({ toolName: "bash", input: { command: "browse status" } }), undefined);
	assert.equal(handler({ toolName: "bash", input: { command: "rg playwright ." } }), undefined);
	assert.equal(handler({ toolName: "bash", input: { command: "cat docs/*/*" } }), undefined);
	assert.equal(handler({ toolName: "mcp__browse__browse", input: { url: "http://example.com" } }), undefined);
});
