import { appendFileSync, mkdirSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { amend, evaluate, freeze, ownerNone, render, sha256Hex } from "./kernel.ts";
import type { Contract, Delta, Evidence, Target } from "./kernel.ts";

// Command-line entry for the obligation kernel. Exit codes: 0 holds, 1 refused, 2 bad input.
// One JSON line per call goes to the measures log.

class BadInput extends Error {}

type Flags = Record<string, string>;
type Outcome = { code: number; lines: string[]; verdict: string; contractSha: string; unmet: string[] };

function flags(rest: string[]): Flags {
  const out: Flags = {};
  for (let i = 0; i < rest.length; i = i + 2) {
    const key = rest[i] as string;
    const value = rest[i + 1];
    if (key.slice(0, 2) !== "--" || value === undefined) throw new BadInput("bad-args");
    out[key] = value;
  }
  return out;
}

function need(f: Flags, name: string): string {
  const v = f["--" + name];
  if (v === undefined) throw new BadInput("bad-args");
  return v;
}

function load(path: string): { value: unknown; text: string } {
  let text: string;
  try {
    text = readFileSync(path, "utf8");
  } catch {
    throw new BadInput("no-file");
  }
  try {
    return { value: JSON.parse(text), text };
  } catch {
    throw new BadInput("bad-json");
  }
}

function asArray(v: unknown): unknown[] {
  if (!Array.isArray(v)) throw new BadInput("bad-json");
  return v;
}

// Input shape only, so the kernel never crashes on it. A bad field type inside a row or an
// evidence item is not checked here: evaluate refuses it with a named cause.
const isObj = (v: unknown): boolean => typeof v === "object" && v !== null && !Array.isArray(v);
const absentOrList = (v: unknown): boolean => v === undefined || Array.isArray(v);

function rowOk(r: unknown): boolean {
  const row = r as Contract["rows"][number];
  if (!isObj(row) || typeof row.id !== "string" || !isObj(row.proof)) return false;
  const p = row.proof;
  const count = p.min_producers === undefined || Number.isInteger(p.min_producers);
  return absentOrList(p.covers) && absentOrList(p.watched) && absentOrList(p.allowed_skips) && count;
}

function contractOk(v: unknown): boolean {
  const c = v as Contract;
  if (!isObj(c) || c.schema !== 1 || !Array.isArray(c.not_rows)) return false;
  if (!c.not_rows.every(isObj)) return false;
  return Array.isArray(c.rows) && c.rows.length > 0 && c.rows.every(rowOk);
}

function targetOk(v: unknown): boolean {
  const t = v as Target;
  return isObj(t) && typeof t.head === "string" && typeof t.author === "string" && (t.tree === undefined || typeof t.tree === "string") && (t.base === undefined || typeof t.base === "string");
}

function evidenceOk(v: unknown): boolean {
  return Array.isArray(v) && v.every(isObj);
}

function doEvaluate(f: Flags): Outcome {
  const contract = load(need(f, "contract"));
  const evidence = load(need(f, "evidence"));
  const target = load(need(f, "target"));
  if (!contractOk(contract.value) || !evidenceOk(evidence.value) || !targetOk(target.value)) {
    throw new BadInput("bad-json");
  }
  const result = evaluate(contract.value as Contract, evidence.value as Evidence[], target.value as Target, ownerNone());
  const lines = render(result);
  if (result.verdict === "holds") lines.push("VERDICT holds");
  const unmet: string[] = [];
  for (const r of result.rows) {
    if (r.status === "violated") unmet.push(r.row + ":violated");
    else if (r.status === "unproven") unmet.push(r.row + ":" + r.causes.join(";"));
  }
  const code = result.verdict === "holds" ? 0 : 1;
  return { code, lines, verdict: result.verdict, contractSha: sha256Hex(contract.text), unmet };
}

function doFreeze(f: Flags): Outcome {
  const contract = load(need(f, "contract"));
  const sentences = load(need(f, "sentences"));
  if (!contractOk(contract.value)) throw new BadInput("bad-json");
  const result = freeze(contract.value as Contract, asArray(sentences.value) as string[]);
  const sha = sha256Hex(contract.text);
  if (result.ok) return { code: 0, lines: ["FROZEN " + result.sha256], verdict: "frozen", contractSha: sha, unmet: [] };
  const lines = ["REFUSED freeze uncovered=" + result.uncovered.length];
  return { code: 1, lines, verdict: "refused", contractSha: sha, unmet: [] };
}

function doAmend(f: Flags): Outcome {
  const contract = load(need(f, "contract"));
  const deltas = load(need(f, "deltas"));
  if (!contractOk(contract.value)) throw new BadInput("bad-json");
  const list = asArray(deltas.value);
  const owner = ownerNone();
  let current = contract.value as Contract;
  const lines: string[] = [];
  let refused = 0;
  for (let i = 0; i < list.length; i = i + 1) {
    const delta = list[i] as Delta;
    const author = typeof delta?.author === "string" ? delta.author : "";
    const result = amend(current, delta, author, owner);
    if (result.ok) {
      current = result.contract;
      lines.push("ACCEPTED delta=" + i);
    } else {
      refused = refused + 1;
      lines.push("REFUSED delta=" + i + " reason=" + result.reason);
    }
  }
  const code = refused > 0 ? 1 : 0;
  return { code, lines, verdict: refused > 0 ? "refused" : "accepted", contractSha: sha256Hex(contract.text), unmet: [] };
}

function run(cmd: string, rest: string[]): Outcome {
  const f = flags(rest);
  if (cmd === "evaluate") return doEvaluate(f);
  if (cmd === "freeze") return doFreeze(f);
  if (cmd === "amend") return doAmend(f);
  throw new BadInput("unknown-cmd");
}

function logPath(): string {
  const env = process.env;
  if (env.OBL_LOG) return env.OBL_LOG;
  if (env.XDG_STATE_HOME) return join(env.XDG_STATE_HOME, "agent-harness", "obl.jsonl");
  return join(homedir(), ".local", "state", "agent-harness", "obl.jsonl");
}

function writeLog(record: Record<string, unknown>): boolean {
  const path = logPath();
  const line = JSON.stringify(record) + "\n";
  try {
    mkdirSync(dirname(path), { recursive: true });
    appendFileSync(path, line);
    return true;
  } catch (e) {
    if (e instanceof Error && "syscall" in e) return false;
    throw e;
  }
}

function main(): void {
  const started = Date.now();
  const args = process.argv.slice(2);
  const cmd = args[0] ?? "";
  let out: Outcome;
  try {
    out = run(cmd, args.slice(1));
  } catch (e) {
    if (!(e instanceof BadInput)) throw e;
    out = { code: 2, lines: ["BAD-INPUT " + e.message], verdict: "bad-input", contractSha: "", unmet: [] };
  }
  const utc = new Date(started).toISOString();
  const logged = writeLog({ utc, cmd, contract_sha256: out.contractSha, verdict: out.verdict, unmet: out.unmet, duration_ms: Date.now() - started });
  if (!logged) out = { code: 2, lines: ["BAD-INPUT log-write"], verdict: "bad-input", contractSha: "", unmet: [] };
  for (const line of out.lines) console.log(line);
  process.exitCode = out.code;
}

main();
