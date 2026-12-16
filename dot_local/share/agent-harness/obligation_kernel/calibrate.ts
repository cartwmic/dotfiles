// Offline shadow calibration for blind review routing. Routes every due judge row to blind review and writes the
// blind packets. No model or network request, no pass, no review recorded as done. Pinned invocation:
//   node --experimental-strip-types dot_local/share/agent-harness/obligation_kernel/calibrate.ts --contract C.json
//     --evidence E.json --target T.json --texts X.json --diff D.patch --bar personal|shared --boundary <label>
//     --out <new dir> --log <private.jsonl> [--screen S.json] [--fault-label <label>]
// Exit 0 complete, 4 incomplete, 2 bad input (refused before any output), 3 execution failure.
import { createHash, randomUUID } from "node:crypto";
import { closeSync, constants, fstatSync, mkdirSync, openSync, readFileSync, writeFileSync, writeSync } from "node:fs";
import { dirname, join, resolve, sep } from "node:path";
import type { Contract, Row, Target } from "./kernel.ts";
import { validateContract, validateEvidence, validateTarget } from "./validate.ts";
import { FAMILY, HEX_RE, STATES, countEvidence, isRec, judgment, rowFault, screenReport } from "./route.ts";
import type { Bar, ScreenSource, Screened } from "./route.ts";

type Stage = "args" | "log" | "contract" | "texts" | "target" | "evidence" | "screen" | "route" | "write" | "readback";
type Halt = { exit: 2 | 3; stage: Stage; field: string; reason: string; index: number | null };
type Ctx = { stage: Stage; fd: number | null; logPath: string; out: string };
type Facts = Record<string, any>;

const FLAGS = ["contract", "evidence", "target", "texts", "diff", "bar", "boundary", "out", "log", "screen", "fault-label"];
const REQUIRED = ["contract", "evidence", "target", "texts", "bar", "boundary", "out", "log"];
// Only these validator field names reach stderr or the log. The validator's reason text never does.
const VALIDATOR_FIELDS = ["contract", "schema", "not_rows", "rows", "rows.id", "rows.proof", "target", "head", "author", "tree", "base", "lines", "evidence"];
const OUTCOMES: Record<number, string> = { 0: "complete", 2: "bad-input", 3: "execution-failure", 4: "incomplete" };
const LABEL_RE = /^[A-Za-z0-9_.:-]{1,64}$/;

const sha = (data: Buffer | string): string => createHash("sha256").update(data).digest("hex");
const halt = (stage: Stage, field: string, reason: string, index: number | null = null): Halt => ({ exit: 2, stage, field, reason, index });
const broke = (stage: Stage, reason: string): Halt => ({ exit: 3, stage, field: stage, reason, index: null });
const codeOf = (e: unknown): string => (isRec(e) && typeof e.code === "string" ? e.code : "");
const isHalt = (e: unknown): e is Halt => isRec(e) && (e.exit === 2 || e.exit === 3) && typeof e.stage === "string";
const tally = (m: Facts, key: string): void => { m[key] = Number(m[key] ?? 0) + 1; };
// True when child is parent or sits under it. Both are resolved first.
const inside = (child: string, parent: string): boolean => (resolve(child) + sep).startsWith(resolve(parent) + sep);
const tryRead = (path: string): Buffer | null => { try { return readFileSync(path); } catch { return null; } };

function parseArgs(argv: string[]): Record<string, string> {
  const got: Record<string, string> = {};
  for (let i = 0; i < argv.length; i = i + 2) {
    const name = argv[i].slice(2);
    if (!argv[i].startsWith("--") || FLAGS.indexOf(name) < 0) throw halt("args", "args", "unknown-flag");
    if (Object.hasOwn(got, name)) throw halt("args", "args", "repeated-flag");
    if (i + 1 >= argv.length) throw halt("args", "args", "missing-flag");
    got[name] = argv[i + 1];
  }
  if (REQUIRED.some((n) => !Object.hasOwn(got, n))) throw halt("args", "args", "missing-flag");
  return got;
}

// Match only flag positions. A value such as the boundary label "--log" is still data.
function flagValue(argv: string[], name: string): string | undefined {
  const i = argv.findIndex((arg, index) => index % 2 === 0 && arg === "--" + name);
  return i < 0 ? undefined : argv[i + 1];
}

// Creation mode does not protect an existing log. Check the opened file before appending.
function openLog(path: string): number {
  let fd = -1;
  try { fd = openSync(path, constants.O_WRONLY | constants.O_APPEND | constants.O_CREAT | constants.O_NOFOLLOW, 0o600); }
  catch (e) { throw halt("log", "log", codeOf(e) === "ELOOP" ? "symlink" : "open-failed"); }
  const st = fstatSync(fd);
  if (st.isFile() && (st.mode & 0o077) === 0) return fd;
  closeSync(fd);
  throw halt("log", "log", st.isFile() ? "open-failed" : "not-regular");
}

function checkOk(check: { ok: true } | { ok: false; field: string }, stage: Stage): void {
  if (!check.ok) throw halt(stage, VALIDATOR_FIELDS.indexOf(check.field) >= 0 ? check.field : "unknown", "invalid");
}

// Local row checks run first (rowFault), then the validator, then the judge rule.
function checkRows(value: unknown): Row[] {
  const fault = rowFault(value);
  if (fault !== null) throw halt("contract", fault.field, fault.reason, fault.index);
  checkOk(validateContract(value), "contract");
  const rows = (value as Contract).rows;
  if (!rows.some((r) => r.proof.kind === "judge")) throw halt("contract", "rows", "judge-missing");
  return rows;
}

function checkTexts(value: unknown): Map<string, string> {
  if (!isRec(value)) throw halt("texts", "texts", "bad-value");
  for (const [key, text] of Object.entries(value)) {
    if (!HEX_RE.test(key)) throw halt("texts", "texts", "bad-key");
    if (typeof text !== "string") throw halt("texts", "texts", "bad-value");
    if (sha(text) !== key) throw halt("texts", "texts", "hash-mismatch");
  }
  return new Map(Object.entries(value) as [string, string][]);
}

// Empty, absent or non-utf8 diffs make the routes incomplete; they never make a packet.
function readDiff(path: string | undefined) {
  const bytes = path === undefined ? null : tryRead(path);
  const arg = path === undefined ? "omitted" : "absent";
  if (bytes === null) return { arg, text: null, sha: null, incomplete: "no-diff" };
  if (bytes.length === 0) return { arg: "empty", text: null, sha: sha(bytes), incomplete: "no-diff" };
  try {
    const text = new TextDecoder("utf8", { fatal: true, ignoreBOM: true }).decode(bytes);
    return { arg: "present", text, sha: sha(bytes), incomplete: null };
  } catch { return { arg: "present", text: null, sha: sha(bytes), incomplete: "diff-not-utf8" }; }
}

// The screen feeds log-only states. Its label is kept as a hash only.
function readScreen(path: string | undefined) {
  if (path === undefined) return { arg: "omitted", src: { kind: "omitted" } as ScreenSource, sha: null, label: null };
  let bytes: Buffer;
  try { bytes = readFileSync(path); } catch (e) {
    const why = codeOf(e) === "ENOENT" ? "absent" : "unreadable";
    return { arg: why, src: { kind: "unusable", reason: why } as ScreenSource, sha: null, label: null };
  }
  let value: unknown;
  try { value = JSON.parse(bytes.toString("utf8")); } catch { return { arg: "present", src: { kind: "unusable", reason: "not-json" } as ScreenSource, sha: sha(bytes), label: null }; }
  const label = isRec(value) && typeof value.label === "string" ? sha(value.label) : null;
  return { arg: "present", src: { kind: "parsed", value } as ScreenSource, sha: sha(bytes), label };
}

// Hashes of the four source files, read beside this script.
function candidate(): Facts {
  try { const dir = dirname(resolve(process.argv[1])); return Object.fromEntries(["route", "calibrate", "kernel", "validate"].map((n) => [n, sha(readFileSync(join(dir, n + ".ts")))])); }
  catch { return {}; }
}

// One action record per run. Every step writes into this record; nothing is copied into a second table.
function newRecord(actionId: string, t0: number): Facts {
  return {
    schema: 1, action: "obligation-calibrate", action_id: actionId, utc_start: new Date(t0).toISOString(), utc_end: null, elapsed_ms: null,
    outcome: null, exit: null, stage: null, cause: null, candidate_sha256: null, bar: null, boundary: null, fault_label: null,
    input_sha256: { contract: null, texts: null, target: null, evidence: null, diff: null, screen: null },
    diff_arg: "omitted", screen_arg: "omitted", screen_label_sha256: null, due: 0, slots: 0, routed: 0, skipped: 0, excess: 0,
    texts_extra: 0, screen_extra_keys: 0, incomplete: { count: 0, reasons: {} }, screen_faults: { count: 0, reasons: {} },
    screen_states: Object.fromEntries(STATES.map((s) => [s, 0])), matched: { evidence: 0 }, unmatched: { evidence: 0, screen: 0 },
    malformed: { evidence: 0, screen: 0 }, packets: [], attempts: null, requests: null, measured_by: "external observer, joined by action_id",
    cost: { known_usd: 0 }, recall: "unknown",
  };
}

// Runs every check, then routes and builds packets in memory. Nothing is written until all checks pass.
function calibrate(argv: string[], ctx: Ctx, rec: Facts): number {
  const a = parseArgs(argv);
  if (a.bar !== "personal" && a.bar !== "shared") throw halt("args", "bar", "bad-value");
  if (!LABEL_RE.test(a.boundary)) throw halt("args", "boundary", "bad-format");
  if (a["fault-label"] !== undefined && !LABEL_RE.test(a["fault-label"])) throw halt("args", "fault_label", "bad-format");
  const bar = a.bar as Bar; Object.assign(rec, { bar, boundary: a.boundary, fault_label: a["fault-label"] ?? null });
  const load = (stage: Stage, path: string): unknown => {
    ctx.stage = stage; const bytes = tryRead(path);
    if (bytes === null) throw halt(stage, stage, "unreadable");
    rec.input_sha256[stage] = sha(bytes);
    try { return JSON.parse(bytes.toString("utf8")); } catch { throw halt(stage, stage, "not-json"); }
  };
  const rows = checkRows(load("contract", a.contract));
  const texts = checkTexts(load("texts", a.texts));
  const target = load("target", a.target) as Target; checkOk(validateTarget(target), "target");
  const evidence = load("evidence", a.evidence) as unknown[]; checkOk(validateEvidence(evidence), "evidence");

  // Unmatched and malformed items go to the lead by index. Evidence itself is never copied.
  const lead: string[] = [];
  const note = (o: Facts): void => { lead.push(JSON.stringify(o) + "\n"); };
  const ev = countEvidence(evidence, new Set(rows.map((r) => r.id)));
  ev.notes.forEach((n) => note(n));

  ctx.stage = "screen"; const screen = readScreen(a.screen); ctx.stage = "route";
  const judges = rows.filter((r) => r.proof.kind === "judge");
  const diff = readDiff(a.diff);
  const report = screenReport(screen.src, judges.map((r) => r.id));
  report.malformed.forEach((index) => note({ kind: "malformed-screen", index }));
  report.unmatched.forEach((u) => note({ kind: "unmatched-screen", index: u.index, id_sha256: sha(u.id) }));
  Object.assign(rec, {
    due: judges.length, matched: { evidence: ev.matched }, diff_arg: diff.arg, screen_arg: screen.arg, screen_label_sha256: screen.label,
    screen_extra_keys: report.extra_keys, unmatched: { evidence: ev.unmatched, screen: report.unmatched.length },
    malformed: { evidence: ev.malformed, screen: report.malformed.length },
  });
  Object.assign(rec.input_sha256, { screen: screen.sha, diff: diff.sha });

  const packets: { judgment_id: string; file: string; body: string; sha: string }[] = [];
  const routeLines: string[] = [];
  for (const row of judges) {
    const shot = report.states.get(row.id) as Screened;
    tally(rec.screen_states, shot.state);
    if (shot.state === "unusable") {
      tally(rec.screen_faults, "count"); tally(rec.screen_faults.reasons, shot.reason ?? "unknown");
      note({ kind: "screen-fault", judgment_id: row.id, reason: shot.reason });
    }
    const j = judgment(row, bar, shot, texts.get(row.text_sha256), target, diff);
    const bodySha = j.built === null ? null : sha(j.built.body);
    if (j.built !== null && bodySha !== null) packets.push({ judgment_id: row.id, file: j.built.file, body: j.built.body, sha: bodySha });
    if (j.why.length > 0) {
      tally(rec.incomplete, "count"); j.why.forEach((r) => tally(rec.incomplete.reasons, r));
      note({ kind: "incomplete", judgment_id: row.id, reasons: j.why });
    }
    if (j.routes.length > FAMILY[bar].length) {
      rec.excess += 1;
      note({ kind: "excess", judgment_id: row.id, slots: j.routes.length, minimum: FAMILY[bar].length });
    }
    routeLines.push(...j.routes.map((r) => JSON.stringify({ ...r, packet_sha256: bodySha }) + "\n"));
  }
  const used = new Set(judges.map((r) => r.text_sha256));
  Object.assign(rec, {
    slots: routeLines.length, routed: routeLines.length, texts_extra: [...texts.keys()].filter((k) => !used.has(k)).length,
    packets: packets.map((p) => ({ judgment_id: p.judgment_id, sha256: p.sha })),
  });

  ctx.stage = "write";
  try { mkdirSync(a.out, { mode: 0o700 }); } catch (err) { throw broke("write", codeOf(err) === "EEXIST" ? "out-exists" : "write"); }
  ctx.out = a.out; const blind = resolve(a.out, "blind");
  const put = (name: string, body: string): void => writeFileSync(join(a.out, name), body, { flag: "wx", mode: 0o600 });
  try {
    mkdirSync(blind, { mode: 0o700 });
    for (const p of packets) { if (dirname(resolve(a.out, p.file)) !== blind) throw broke("write", "write"); put(p.file, p.body); }
    put("routes.jsonl", routeLines.join(""));
    put("lead.jsonl", lead.join(""));
  } catch (err) { throw isHalt(err) ? err : broke("write", "write"); }
  return packets.length === judges.length ? 0 : 4;
}

// Appends the action record to the private log, writes its copy beside the output, and reads both back.
function persist(ctx: Ctx, rec: Facts): Halt | null {
  if (ctx.fd === null) return null;
  const text = JSON.stringify(rec) + "\n";
  const made = ctx.out !== "";
  const readsBack = (path: string): boolean => JSON.parse(readFileSync(path, "utf8").trimEnd().split("\n").pop() ?? "").action_id === rec.action_id;
  try { if (made) writeFileSync(join(ctx.out, "log.json"), text, { flag: "wx", mode: 0o600 }); } catch { return broke("write", "write"); }
  try { writeSync(ctx.fd, text); } catch { return broke("write", "log-write"); }
  try { return readsBack(ctx.logPath) && (!made || readsBack(join(ctx.out, "log.json"))) ? null : broke("readback", "readback"); }
  catch { return broke("readback", "readback"); }
}

function main(): void {
  const t0 = Date.now();
  const argv = process.argv.slice(2);
  const rec = newRecord(randomUUID(), t0);
  const ctx: Ctx = { stage: "args", fd: null, logPath: "", out: "" };
  let halted: Halt | null = null; let exit = 0;
  try {
    const log = flagValue(argv, "log");
    if (log === undefined) throw halt("args", "args", "missing-flag");
    const out = flagValue(argv, "out");
    if (out !== undefined && inside(log, out)) throw halt("log", "log", "inside-out");
    ctx.logPath = log;
    ctx.fd = openLog(log);
    exit = calibrate(argv, ctx, rec);
  } catch (e) {
    halted = isHalt(e) ? e : broke(ctx.stage, "exception");
    exit = halted.exit;
  }
  const cause = halted === null ? null : { field: halted.field, reason: halted.reason, index: halted.index };
  Object.assign(rec, {
    utc_end: new Date().toISOString(), elapsed_ms: Date.now() - t0, outcome: OUTCOMES[exit], exit,
    stage: halted?.stage ?? ctx.stage, cause, candidate_sha256: candidate(),
  });
  // A refusal at the log stage has no valid log to write to, so stderr is then the only account.
  if (halted?.stage !== "log") {
    const failed = persist(ctx, rec);
    if (failed !== null) { halted = failed; exit = 3; }
  }
  if (exit === 0 || exit === 4) {
    const summary = {
      action_id: rec.action_id, outcome: OUTCOMES[exit], ok: exit === 0, due: rec.due, slots: rec.slots, routed: rec.routed, skipped: 0,
      incomplete: rec.incomplete.count, unmatched: rec.unmatched.evidence + rec.unmatched.screen, recall: "unknown",
    };
    process.stdout.write(JSON.stringify(summary) + "\n");
  } else {
    const h = halted ?? broke(ctx.stage, "exception");
    const at = h.index === null ? "" : " index=" + h.index;
    const line = h.exit === 3 ? "EXECUTION-FAILURE " + h.reason : "BAD-INPUT " + h.field + " " + h.reason + at;
    process.stderr.write(line + " action=" + rec.action_id + "\n");
  }
  process.exitCode = exit;
}

main();
