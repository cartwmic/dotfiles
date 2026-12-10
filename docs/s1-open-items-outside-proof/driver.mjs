// Outside proof driver for S1 (stalled-items.ts at the PR head). Real: t3 CLI, probe run, thread sends. Stand-ins: the clock (offset), the open-items/log files (scratch dir),
// the paused-list file (real `t3 workflow list --json` filtered to the probe run) and the decision start (no real card; the card shows in a stand-in questions file).
import * as fs from "node:fs";
import * as path from "node:path";
import { spawn } from "node:child_process";
const [S, offsetArg, probe, lead, coord] = process.argv.slice(2);
const mod = await import(path.join(S, "stalled-items.ts"));
const base = Number(fs.readFileSync(path.join(S, "base"), "utf8"));
const now = base + Number(offsetArg);
const run = (bin, args, opts) => new Promise((resolve) => {
  const c = spawn(bin, args, { stdio: ["pipe", "pipe", "pipe"] });
  let out = "", err = "";
  const t = setTimeout(() => { c.kill(); resolve({ code: null, stdout: out, stderr: err, timedOut: true }); }, opts.timeout);
  c.stdout.on("data", (d) => (out += d)); c.stderr.on("data", (d) => (err += d));
  c.on("close", (code) => { clearTimeout(t); resolve({ code, stdout: out, stderr: err }); });
  c.on("error", (e) => { clearTimeout(t); resolve({ code: null, stdout: "", stderr: String(e) }); });
  c.stdin.end(opts.input ?? "");
});
const qfile = path.join(S, "questions.json");
if (!fs.existsSync(qfile)) fs.writeFileSync(qfile, "[]");
// the paused list: the real T3 list, only the probe run
const list = await run("t3", ["workflow", "list", "--json"], { timeout: 20000 });
const all = JSON.parse(list.stdout);
const mine = all.filter((r) => r.runId === probe);
fs.writeFileSync(path.join(S, "paused-list.json"), JSON.stringify(mine.filter((r) => r.status === "paused")));
console.log(`probe in real T3 list: status=${mine[0]?.status} pauses=${mine[0]?.pauses}`);
const cardStarts = [];
const deps = {
  runCmd: async (bin, args, opts) => {
    if (args[0] === "workflow" && args[1] === "start" && args[2] === "decision") {
      const payload = JSON.parse(args[args.indexOf("--input") + 1]);
      cardStarts.push({ key: args[args.indexOf("--key") + 1], payload });
      const q = JSON.parse(fs.readFileSync(qfile, "utf8"));
      q.push({ runId: "stand-in-card-1", name: "decision", kind: "decision", request: { data: { key: payload.key, item: payload.item, decision: payload.decision } } });
      fs.writeFileSync(qfile, JSON.stringify(q));
      return { code: 0, stdout: JSON.stringify({ status: "waiting", runId: "stand-in-card-1" }), stderr: "" };
    }
    return run(bin, args, opts);
  },
  sendToThread: async (threadId, message) => {
    const r = await run("t3", ["thread", "send", threadId, "-"], { timeout: 30000, input: message });
    const who = threadId === lead ? "LEAD" : threadId === coord ? "COORDINATOR" : threadId;
    console.log(`>> sent to ${who}: ${r.code === 0 ? "ok" : "FAILED " + r.stderr.slice(0, 100)}\n${message.split("\n").map((l) => "   | " + l).join("\n")}`);
    return { ok: r.code === 0, detail: r.code === 0 ? "" : r.stderr.slice(0, 160) };
  },
  readThreadId: () => ({ threadId: coord, source: "proof" }),
  appendWorkflowRow: (row) => fs.appendFileSync(path.join(S, "workflows.jsonl"), JSON.stringify({ utc: new Date().toISOString(), ...row }) + "\n"),
  logPath: path.join(S, "workflows.jsonl"),
  openItemsPath: path.join(S, "open-items.json"),
  t3Bin: "t3",
  t3PausedListFile: path.join(S, "paused-list.json"),
  t3QuestionsFile: qfile,
  pendingAsks: () => new Map(),
  openDisabled: false,
};
const res = await mod.processOpenItems(now, deps);
console.log("scan result:", JSON.stringify(res), `(clock = real + ${(Number(offsetArg) / 3600000).toFixed(2)} h)`);
if (cardStarts.length) console.log("card start (stand-in, no real decision run):", JSON.stringify(cardStarts.map((c) => ({ key: c.key, urgent: c.payload.urgent, item: c.payload.item, replyThreadId: c.payload.replyThreadId, decision: c.payload.decision.slice(0, 200) }))));
const items = fs.existsSync(path.join(S, "open-items.json")) ? JSON.parse(fs.readFileSync(path.join(S, "open-items.json"), "utf8")).items : {};
console.log("open-items.json:", JSON.stringify(Object.values(items).map((i) => ({ key: i.key, firstSeen: i.firstSeen, lastStep: i.lastStep, toldPauseCount: i.toldPauseCount, owner: i.owner, carded: i.carded }))));
