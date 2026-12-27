// Run: node --experimental-strip-types --disable-warning=ExperimentalWarning --test dot_pi/private_agent/extensions/agent-check/index.test.ts
// Most tests drive the handlers with a fake `run`. Two run the real CLI (dot_local/bin/executable_agent-check) against a stub of the OpenRouter endpoint:
// that is the proof that the kill switch and a refusal work through the path the extension really takes.
import { EventEmitter } from "node:events";
import { AUTO_COMPACT_WILL_RESUME_EVENT } from "../auto-compact/events.ts";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { type TestContext, test } from "node:test";
import { agentCheckBin, checkStop, lastAssistantText, lastStopReason, register, type Run } from "./index.ts";

const CLI = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..", "..", "dot_local", "bin", "executable_agent-check");
const SEED_ROUTING = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..", "..", "dot_config", "private_agent-harness", "create_system1-routing.json");

const scratch = (t: TestContext): string => {
	const dir = mkdtempSync(join(tmpdir(), "ac-pi-"));
	t.after(() => rmSync(dir, { recursive: true, force: true }));
	return dir;
};

const reply = (text: string, stopReason = "stop") => ({ role: "assistant", stopReason, content: [{ type: "text", text }] });

interface Call {
	command: string;
	args: readonly string[];
	input: Record<string, unknown>;
	env: NodeJS.ProcessEnv;
}

/** A fake `run`: records each call (stdin parsed) and answers from the list, the last answer repeating. */
const fake = (answers: { status: number | null; stderr?: string }[]): { run: Run; calls: Call[] } => {
	const calls: Call[] = [];
	const run: Run = async (command, args, input, env) => {
		calls.push({ command, args, input: JSON.parse(input) as Record<string, unknown>, env });
		const a = answers[Math.min(calls.length - 1, answers.length - 1)];
		return { status: a.status, stderr: a.stderr ?? "" };
	};
	return { run, calls };
};

/** The extension registered on a fake Pi: the handlers it set, and the messages it sent. */
const rig = (env: NodeJS.ProcessEnv, run: Run) => {
	const handlers = new Map<string, (event: never, ctx: never) => Promise<unknown>>();
	const sent: { text: string; options: unknown }[] = [];
	const events = new EventEmitter();
	register(
		{
			events: events as never,
			on: ((name: string, handler: (event: never, ctx: never) => Promise<unknown>) => void handlers.set(name, handler)) as never,
			sendUserMessage: ((text: string, options: unknown) => void sent.push({ text, options })) as never,
		},
		{ env, run },
	);
	const notices: { message: string; level?: string }[] = [];
	const ctx = (hasUI: boolean) => ({ hasUI, sessionManager: { getSessionId: () => "sess-1" }, ui: { notify: (message: string, level?: string) => void notices.push({ message, level }) } });
	const end = (messages: unknown[], hasUI = false) => (handlers.get("agent_end") as (e: unknown, c: unknown) => Promise<unknown>)({ messages }, ctx(hasUI));
	const input = (event: { streamingBehavior?: "steer" | "followUp"; source?: string; text?: string }) => (handlers.get("input") as (e: unknown) => Promise<unknown>)(event);
	const result = (event: unknown) => (handlers.get("tool_result") as (e: unknown) => void)(event);
	return { end, input, sent, notices, result, events };
};

const adapterLines = (env: NodeJS.ProcessEnv): Record<string, unknown>[] => {
	const file = join(env.AGENT_OPS_STATE_DIR as string, "agent-check-adapter.jsonl");
	return existsSync(file) ? readFileSync(file, "utf8").trim().split("\n").map((l) => JSON.parse(l) as Record<string, unknown>) : [];
};

test("the last assistant message gives its text parts and its stop reason", () => {
	const messages = [{ role: "user", content: "hi" }, reply("older"), { role: "user", content: "again" }, { role: "assistant", stopReason: "stop", content: [{ type: "thinking", thinking: "x" }, { type: "text", text: "one" }, { type: "text", text: "two" }] }];
	assert.equal(lastAssistantText(messages), "one\ntwo");
	assert.equal(lastStopReason(messages), "stop");
	assert.equal(lastAssistantText([{ role: "assistant", content: "plain" }]), "plain");
	assert.equal(lastAssistantText(undefined), "");
	assert.equal(lastAssistantText([{ role: "user", content: "only me" }]), "");
	assert.equal(lastStopReason([{ role: "assistant", stopReason: "aborted" }]), "aborted");
});

test("the reply goes to `agent-check stop` as the Stop hook payload on stdin", async () => {
	const f = fake([{ status: 0 }]);
	const res = await checkStop({ env: { AGENT_CHECK_BIN: "/x/agent-check" }, text: "the reply", sessionId: "s1", continued: false, run: f.run });
	assert.deepEqual(res, { kind: "pass" });
	assert.equal(f.calls[0].command, "/x/agent-check");
	assert.deepEqual(f.calls[0].args, ["stop"]);
	assert.deepEqual(f.calls[0].input, { hook_event_name: "Stop", session_id: "s1", last_assistant_message: "the reply", stop_hook_active: false });
	assert.ok(agentCheckBin({}).endsWith("/.local/bin/agent-check"));
});

test("exit 2 is a refusal with the CLI's own text; any other exit, a timeout or a throw is a failed check", async () => {
	const base = { env: {}, text: "t", sessionId: undefined, continued: false };
	assert.deepEqual(await checkStop({ ...base, run: fake([{ status: 2, stderr: "agent-check [unverified-assertion / playbook:752e92b4]: flagged\n" }]).run }), { kind: "refused", message: "agent-check [unverified-assertion / playbook:752e92b4]: flagged" });
	assert.deepEqual(await checkStop({ ...base, run: fake([{ status: 2, stderr: "" }]).run }), { kind: "failed", reason: "agent-check exited 2" });
	assert.deepEqual(await checkStop({ ...base, run: fake([{ status: 1, stderr: "Traceback" }]).run }), { kind: "failed", reason: "agent-check exited 1: Traceback" });
	assert.deepEqual(await checkStop({ ...base, run: fake([{ status: null }]).run }), { kind: "failed", reason: "agent-check did not start or timed out" });
	const throws: Run = async () => {
		throw new Error("boom");
	};
	assert.deepEqual(await checkStop({ ...base, run: throws }), { kind: "failed", reason: "boom" });
});

test("a refusal goes back once per user turn, then the next end is checked as a continuation", async (t) => {
	const env = { AGENT_OPS_STATE_DIR: scratch(t) };
	const f = fake([{ status: 2, stderr: "REFUSAL TEXT" }, { status: 0 }, { status: 2, stderr: "REFUSAL TEXT" }]);
	const r = rig(env, f.run);
	await r.end([reply("first answer")]);
	assert.deepEqual(r.sent, [{ text: "REFUSAL TEXT", options: { deliverAs: "followUp" } }]);
	assert.equal(f.calls[0].input.stop_hook_active, false);
	assert.equal(f.calls[0].input.session_id, "sess-1");
	// the extension's own follow-up does not start a new turn: the next end is a continuation
	await r.input({ source: "extension", text: "REFUSAL TEXT" });
	await r.end([reply("fixed answer")]);
	assert.equal(f.calls[1].input.stop_hook_active, true);
	assert.equal(r.sent.length, 1);
	// even a second refusal on the continuation is not sent again; one line says so
	await r.end([reply("still bad")]);
	assert.equal(r.sent.length, 1);
	assert.deepEqual(adapterLines(env).map((l) => [l.adapter, l.outcome, l.cause]), [["pi-extension", "allowed", "after-refusal"]]);
	// a real user input starts a new turn: refused again
	await r.input({ source: "interactive", text: "next question" });
	await r.end([reply("new answer")]);
	assert.equal(f.calls[3].input.stop_hook_active, false);
	assert.equal(r.sent.length, 2);
});

test("a dodged promise gets one correction and cannot loop", async (t) => {
	const refusal = "agent-check [empty-promise / playbook:9a4c2e17]: follow through";
	const r = rig({ AGENT_OPS_STATE_DIR: scratch(t) }, fake([{ status: 2, stderr: refusal }]).run);
	await r.end([reply("From now on I will batch notifications.")]);
	await r.end([reply("It is only an intention.")]);
	await r.end([reply("Nothing else.")]);
	assert.equal(r.sent.length, 2);
});

test("a check that cannot run lets the end stand, writes one line and warns only when there is a UI", async (t) => {
	const env = { AGENT_OPS_STATE_DIR: scratch(t) };
	const r = rig(env, fake([{ status: null }]).run);
	await r.end([reply("answer")], false);
	await r.end([reply("answer")], true);
	assert.equal(r.sent.length, 0);
	assert.equal(r.notices.length, 1);
	assert.equal(r.notices[0].level, "warning");
	assert.match(r.notices[0].message, /could not run .*the reply stands/);
	const lines = adapterLines(env);
	assert.equal(lines.length, 2);
	assert.deepEqual([lines[0].adapter, lines[0].outcome, lines[0].cause, lines[0].session], ["pi-extension", "allowed", "check-failed", "sess-1"]);
	assert.equal(typeof lines[0].duration_ms, "number");
	assert.ok(!Number.isNaN(Date.parse(String(lines[0].ts))));
});

test("only a clean end with text is checked", async (t) => {
	const f = fake([{ status: 0 }]);
	const r = rig({ AGENT_OPS_STATE_DIR: scratch(t) }, f.run);
	await r.end([reply("aborted answer", "aborted")]);
	await r.end([reply("errored answer", "error")]);
	await r.end([reply("   ")]);
	await r.end([{ role: "user", content: "no reply at all" }]);
	await r.end([]);
	assert.equal(f.calls.length, 0);
});

/** A stub of the OpenRouter System One endpoint: every requested question gets `noul`, echoing `body.model`. */
const stubModel = async (t: TestContext, noul: number) => {
	const server = createServer((req, res) => {
		const chunks: Buffer[] = [];
		req.on("data", (chunk: Buffer) => chunks.push(chunk));
		req.on("end", () => {
			const body = JSON.parse(Buffer.concat(chunks).toString("utf8")) as { model: string; questions: Record<string, unknown> };
			const answers = Object.fromEntries(Object.keys(body.questions ?? {}).map((k) => [k, { type: "noul", noul }]));
			res.setHeader("content-type", "application/json");
			res.end(JSON.stringify({ model: body.model, answers, usage: { input_tokens: 10, output_tokens: 0 } }));
		});
	});
	await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
	t.after(() => server.close());
	return `http://127.0.0.1:${(server.address() as AddressInfo).port}/api/v1/systemone`;
};

const cliEnv = (dir: string, base: string): NodeJS.ProcessEnv => {
	const routingFile = join(dir, "system1-routing.json");
	writeFileSync(routingFile, readFileSync(SEED_ROUTING, "utf8"));
	return {
		...process.env,
		AGENT_CHECK_BIN: CLI,
		AGENT_OPS_STATE_DIR: join(dir, "state"),
		AGENT_OPS_LOG: join(dir, "state", "agent-check.jsonl"),
		AGENT_HARNESS_GUARD_LOG: join(dir, "state", "guard.jsonl"),
		AGENT_CHECK_ROUTING_FILE: routingFile,
		AGENT_CHECK_ALLOW_TEST_LOOPBACK: "1",
		OPENROUTER_API_BASE: base,
		OPENROUTER_API_KEY: "sk-or-v1-test-key-not-real-0123456789",
		T3CODE_THREAD_ID: "thread-ac-pi",
	};
};

const modeRows = (dir: string): Record<string, unknown>[] => {
	const file = join(dir, "state", "agent-check.jsonl");
	return existsSync(file) ? readFileSync(file, "utf8").trim().split("\n").map((l) => JSON.parse(l) as Record<string, unknown>) : [];
};

test("real CLI: a flagged reply in `always` mode is sent back once; the continuation passes", async (t) => {
	const dir = scratch(t);
	const env = cliEnv(dir, await stubModel(t, 0.96));
	mkdirSync(join(dir, "state"));
	writeFileSync(join(dir, "state", "modes.json"), JSON.stringify({ "unverified-assertion": "always", "quantitative-show-work": "off" }));
	const r = rig(env, undefined as never);
	// register() got `run: undefined`, so the real runner is used
	await r.end([reply("Postgres drops slots on disconnect, no cleanup needed.")]);
	assert.equal(r.sent.length, 1);
	assert.match(r.sent[0].text, /unverified-assertion \/ playbook:752e92b4/);
	await r.input({ source: "extension", text: r.sent[0].text });
	await r.end([reply("Postgres drops slots on disconnect, no cleanup needed.")]);
	assert.equal(r.sent.length, 1);
	assert.deepEqual(modeRows(dir).map((row) => row.outcome), ["refused", "skipped-off", "pass-retry"]);
});

test("real CLI: `agent-check mode all off` makes every end stand, with a skipped-off row per rule", async (t) => {
	const dir = scratch(t);
	const env = cliEnv(dir, await stubModel(t, 0.96));
	const off = spawnSync(CLI, ["mode", "all", "off"], { env, encoding: "utf8" });
	assert.equal(off.status, 0, off.stderr);
	const r = rig(env, undefined as never);
	await r.end([reply("A confident claim about a tool with no source.")]);
	assert.equal(r.sent.length, 0);
	assert.deepEqual(modeRows(dir).filter((row) => row.action === "stop").map((row) => [row.rule, row.outcome]), [["unverified-assertion", "skipped-off"], ["quantitative-show-work", "skipped-off"]]);
	assert.deepEqual(adapterLines(env), []);
});

test("only successful nested writes from this run reach the checker", async () => {
	const f = fake([{ status: 0 }]);
	const r = rig({}, f.run);
	const write = { toolName: "write", parentToolCallId: "outer", input: { path: "notify.py", content: "batch(messages)" }, isError: false };
	r.result({ ...write, isError: true });
	r.result(write);
	await r.end([reply("done")]);
	assert.deepEqual(f.calls[0].input.completed_tools, [{ name: "write", input: write.input }]);
	r.result(write);
	await r.end([reply("cancelled", "aborted")]);
	await r.end([reply("another")]);
	assert.deepEqual(f.calls[1].input.completed_tools, []);
});

test("a retryable model error keeps the completed edits until the reply or a new user turn", async () => {
	const f = fake([{ status: 0 }]);
	const r = rig({}, f.run);
	const edit = { toolName: "edit", input: { path: "notify.py", newText: "batch(messages)" }, isError: false };
	r.result(edit);
	await r.end([reply("", "error")]);
	await r.end([reply("done")]);
	assert.deepEqual(f.calls[0].input.completed_tools, [{ name: "edit", input: edit.input }]);
	r.result(edit);
	await r.end([reply("", "error")]);
	await r.input({ source: "interactive", text: "a new request" });
	await r.end([reply("done")]);
	assert.deepEqual(f.calls[1].input.completed_tools, []);
});

test("standalone Pi relays the real promise refusal and accepts a write backed by a board item without sending file contents", async (t) => {
	const dir = scratch(t);
	const env = cliEnv(dir, await stubModel(t, 0));
	delete env.T3CODE_THREAD_ID;
	delete env.CODEX_THREAD_ID;
	env.AGENT_CHECK_T3_DB = join(dir, "absent");
	env.AGENT_CHECK_CODEX_BIN = join(dir, "judge");
	writeFileSync(env.AGENT_CHECK_CODEX_BIN, `#!/usr/bin/env python3
import json, sys
prompt = sys.stdin.read()
backing = prompt.partition("BACKING:")[2]
assert "batch(messages)" not in prompt
matched = "BACKING:" not in prompt or ("notify.py" in backing and "Batch messages before sending" in backing)
with open(sys.argv[sys.argv.index("-o") + 1], "w") as f:
    json.dump({"answer": matched}, f)
`, { mode: 0o700 });
	mkdirSync(join(dir, ".git"));
	const r = rig(env, undefined as never);
	await r.end([reply("From now on we batch messages.")]);
	assert.equal(r.sent.length, 1);
	assert.match(r.sent[0].text, /same turn at the highest layer/);
	await r.input({ source: "extension", text: r.sent[0].text });
	r.result({ toolName: "write", isError: false, input: { path: join(dir, "notify.py"), content: "batch(messages)" } });
	r.result({ toolName: "bash", isError: false, input: { command: "plane-item add EXAMPLE --title 'Batch messages before sending'" }, content: [] });
	await r.end([reply("From now on we batch messages.")]);
	assert.equal(r.sent.length, 1);
	await r.input({ source: "interactive", text: "next request" });
	r.events.emit(AUTO_COMPACT_WILL_RESUME_EVENT);
	await r.end([reply("", "aborted")]);
	await r.input({ source: "interactive", text: "a note queued during compaction" });
	await r.end([reply("From now on we batch messages.")]);
	assert.equal(r.sent.length, 1);
	await r.input({ source: "interactive", text: "another request" });
	await r.end([reply("From now on we batch messages.")]);
	assert.equal(r.sent.length, 2);
	assert.deepEqual(modeRows(dir).filter(row => row.rule === "empty-promise").map(row => row.outcome),
		["refused", "followed-through", "counted", "refused"]);
});

for (const interruption of ["steer", "followUp", "compact"] as const) {
	test(`a completed edit survives ${interruption} within the same turn`, async () => {
		const f = fake([{ status: 0 }]);
		const r = rig({}, f.run);
		const input = { path: "notify.py", newText: "batch(messages)" };
		r.result({ toolName: "edit", input, isError: false });
		if (interruption === "compact") {
			r.events.emit(AUTO_COMPACT_WILL_RESUME_EVENT);
			await r.end([reply("", "aborted")]);
			await r.input({ source: "extension", text: "resume" });
		} else {
			await r.input({ source: "interactive", text: "also check this", streamingBehavior: interruption });
		}
		await r.end([reply("done")]);
		assert.deepEqual(f.calls[0].input.completed_tools, [{ name: "edit", input }]);
	});
}

test("notes queued during compaction keep the edit and pending retry through a dropped continuation", async () => {
	const f = fake([{ status: 2, stderr: "agent-check [empty-promise / test]" }, { status: 0 }, { status: 0 }]);
	const r = rig({}, f.run);
	await r.end([reply("From now on we batch messages.")]);
	await r.input({ source: "extension", text: r.sent[0].text });
	const input = { path: "notify.py", newText: "batch(messages)" };
	r.result({ toolName: "edit", input, isError: false });
	r.events.emit(AUTO_COMPACT_WILL_RESUME_EVENT);
	await r.end([reply("", "aborted")]);
	await r.input({ source: "interactive", text: "first note" });
	await r.input({ source: "interactive", text: "second note" });
	await r.input({ source: "extension", text: "resume" });
	await r.end([reply("done")]);
	assert.deepEqual(f.calls[1].input.completed_tools, [{ name: "edit", input }]);
	assert.equal(f.calls[1].input.stop_hook_active, true);
	assert.equal(f.calls[1].env.AGENT_CHECK_PI_INTERRUPTED, "1");
	await r.input({ source: "interactive", text: "next job" });
	await r.end([reply("another reply")]);
	assert.deepEqual(f.calls[2].input.completed_tools, []);
	assert.equal(f.calls[2].input.stop_hook_active, false);
	assert.equal(f.calls[2].env.AGENT_CHECK_PI_INTERRUPTED, undefined);
});
