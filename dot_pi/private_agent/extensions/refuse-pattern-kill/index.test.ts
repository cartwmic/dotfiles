// Run: node --test dot_pi/private_agent/extensions/refuse-pattern-kill/index.test.ts
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { chmodSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import extension, { guard, refusal } from "./index.ts";

const SUPPORT = join(dirname(fileURLToPath(import.meta.url)), "../../../../tests/support");
const REAL = join(mkdtempSync(join(tmpdir(), "rpk-real-")), "refuse_pattern_kill.py"); // a template: the tests' render helper prints it
writeFileSync(REAL, execFileSync("python3", ["-c", "import hooks_render as h; print(h.render('personal', h.CLASSIFIER), end='')"], { cwd: SUPPORT }));

test("a pattern kill is refused with the exact-PID reason; ordinary commands are not", () => {
	const reason = refusal("pkill -f something-harmless", REAL);
	assert.ok(reason?.includes("pkill is refused in agent sessions"), String(reason));
	assert.ok(reason?.includes("kill-mine") && reason.includes("kill <pid>") && reason.includes("kgate cancel <id>"));
	assert.ok(refusal("echo a && killall node", REAL)?.includes("killall is refused"));
	assert.ok(refusal("sh -c 'pkill x'", REAL));
	for (const ok of ["kill 123", "kgate cancel abc", "git commit -m 'no pkill'", "grep -rn pkill ."]) assert.equal(refusal(ok, REAL), undefined, ok);
});

test("fails open: a missing script, and a script that exits 2 for some other reason, allow the command", () => {
	assert.equal(refusal("pkill x", join(tmpdir(), "refuse-pattern-kill-missing.py")), undefined);
	const dir = mkdtempSync(join(tmpdir(), "rpk-"));
	const broken = join(dir, "broken.py");
	writeFileSync(broken, "import sys\nsys.stderr.write('some other failure')\nsys.exit(2)\n");
	chmodSync(broken, 0o644);
	assert.equal(refusal("pkill x", broken), undefined);
});

test("a classifier that hangs refuses the command, with a line in the guard log", () => {
	const dir = mkdtempSync(join(tmpdir(), "rpk-hang-"));
	const hang = join(dir, "hang.py");
	writeFileSync(hang, "import time\ntime.sleep(60)\n");
	const before = process.env.AGENT_HARNESS_GUARD_LOG;
	process.env.AGENT_HARNESS_GUARD_LOG = join(dir, "guard.jsonl");
	try {
		assert.ok(refusal("echo hello", hang, undefined, 300)?.includes("the shell command check did not finish in 0.3 seconds"));
		const line = JSON.parse(readFileSync(join(dir, "guard.jsonl"), "utf8"));
		assert.deepEqual([line.rule, line.check, line.limit, line.timed_out_s], ["timed-out", "shell command check", "pi", 0.3]);
	} finally {
		if (before === undefined) delete process.env.AGENT_HARNESS_GUARD_LOG;
		else process.env.AGENT_HARNESS_GUARD_LOG = before;
	}
});

test("the tool_call handler blocks only a refused bash call", () => {
	const handler = guard(REAL);
	assert.equal(handler({ toolName: "read", input: { command: "pkill x" } }), undefined);
	assert.equal(handler({ toolName: "bash", input: {} }), undefined);
	assert.equal(handler({ toolName: "bash", input: { command: "kill 123" } }), undefined);
	const blocked = handler({ toolName: "bash", input: { command: "pkill -f x" } });
	assert.equal(blocked?.block, true);
	assert.ok(blocked?.reason.includes("pkill is refused"));
});

test("the extension registers one tool_call handler", () => {
	const seen: string[] = [];
	extension({ on: (name: string) => seen.push(name) } as any);
	assert.deepEqual(seen, ["tool_call"]);
});

test("the session id and the adapter reach the classifier, so its door rule can tell a rule once per Pi session", () => {
	const dir = mkdtempSync(join(tmpdir(), "rpk-door-"));
	const stub = join(dir, "stub.py");
	writeFileSync(stub, "import json, sys\npayload = json.load(sys.stdin)\nsys.stderr.write('This call is refused in agent sessions this once: ' + json.dumps([payload.get('session_id'), payload.get('adapter')]))\nsys.exit(2)\n");
	const handler = guard(stub);
	const blocked = handler({ toolName: "bash", input: { command: "gh pr create" } }, { sessionManager: { getSessionId: () => "pi-session-7" } });
	assert.ok(blocked?.reason.includes('["pi-session-7", "pi"]'), String(blocked?.reason));
	const without = handler({ toolName: "bash", input: { command: "gh pr create" } }, { sessionManager: { getSessionId: () => { throw new Error("no session"); } } });
	assert.ok(without?.reason.includes("[null, \"pi\"]"), String(without?.reason));
});
