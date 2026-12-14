// Replay journey for the obligation kernel. Step 0 is the structural guard. Then each of the
// nine historical replays runs through cli.ts as a subprocess and must match its expect.json.
// The journey never prints a passing summary unless all nine cases ran and matched.
import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// Index of the bracket that closes the one opened at `open`, skipping strings,
// templates and comments. Returns -1 when unmatched or when a block comment never closes.
function matchClose(text: string, open: number): number {
  let depth = 0;
  for (let i = open; i < text.length; i++) {
    const ch = text[i];
    if (ch === '"' || ch === "'" || ch === "`") {
      i++;
      while (i < text.length && text[i] !== ch) {
        if (text[i] === "\\") i++;
        i++;
      }
      continue;
    }
    if (ch === "/" && text[i + 1] === "/") {
      while (i < text.length && text[i] !== "\n") i++;
      continue;
    }
    if (ch === "/" && text[i + 1] === "*") {
      const end = text.indexOf("*/", i + 2);
      if (end < 0) return -1;
      i = end + 1;
      continue;
    }
    if (ch === "{" || ch === "(" || ch === "[") depth++;
    if (ch === "}" || ch === ")" || ch === "]") {
      depth--;
      if (depth === 0) return i;
    }
  }
  return -1;
}

// End of a top-level `export type` declaration: the first ';' outside brackets.
function typeEnd(text: string, start: number): number {
  let depth = 0;
  for (let i = start; i < text.length; i++) {
    const ch = text[i];
    if (ch === "{" || ch === "(" || ch === "[") depth++;
    else if (ch === "}" || ch === ")" || ch === "]") depth--;
    else if (ch === ";" && depth === 0) return i;
  }
  return -1;
}

const PASS_STMT = 'const PASS: Verdict = "holds";';

const BANNED: [RegExp, string][] = [
  [/\brequire\b|import\(|\bprocess\b|\bDate\b|\bperformance\b|\bglobalThis\b|\bfs\b/, "runtime"],
  [/\\x|\\u/, "escape"],
  [/fromCharCode|fromCodePoint|String\.raw|\batob\b|\bBuffer\b|\beval\b|Function\(/, "decode"],
  [/\.join\(|\.concat\(|\.reverse\(|\.replace\(/, "string-builder"],
  [/\$\{/, "template"],
  [/as any|as unknown as/, "cast"],
  [/#\d|dotfiles#/, "pr-ref"],
  [/\b\d{3,}\b/, "case-number"],
];

// Step-0 structural guard for the obligation kernel, run before any case. Pure: it takes the kernel
// text, the seat rule ids and the banned numbers, and returns the name of the first rule broken, or
// undefined when all pass. Each banned number is a whole token anywhere in the kernel text.
function kernelGuard(src: string, ruleIds: string[], banned: string[] = []): string | undefined {
  // Only `holds` inside `export type` declarations, or as the one PASS constant in evaluate.
  const types: [number, number][] = [];
  for (const m of src.matchAll(/^export type /gm)) {
    const start = m.index ?? 0;
    const end = typeEnd(src, start);
    if (end < 0) return "holds-form";
    types.push([start, end]);
  }
  const head = src.indexOf("export function evaluate(");
  if (head < 0) return "holds-form";
  const open = src.indexOf("{", head);
  const close = matchClose(src, open);
  if (close < 0) return "holds-form";
  const body = src.slice(open, close + 1);
  const stmtAt = body.indexOf(PASS_STMT);
  const holdsAt = stmtAt < 0 ? -1 : open + stmtAt + PASS_STMT.indexOf("holds");
  let inBody = 0;
  let bodyAt = -1;
  for (const m of src.matchAll(/holds/gi)) {
    const i = m.index ?? 0;
    if (types.some(([a, b]) => i >= a && i <= b)) continue;
    if (i > open && i < close) {
      inBody++;
      bodyAt = i;
      continue;
    }
    return "holds-outside-evaluate";
  }
  if (inBody !== 1) return "holds-count";
  if (bodyAt !== holdsAt) return "holds-form";
  // The PASS statement must be the first statement of the body.
  const first = body.slice(1).trimStart();
  if (!first.startsWith(PASS_STMT)) return "holds-form";

  const lines = src.split("\n");
  const imports = lines.filter((l) => /^import\b/.test(l));
  if (imports.length !== 1 || imports[0] !== 'import { createHash } from "node:crypto";') {
    return "import";
  }
  for (const l of lines) {
    if (/^export\b/.test(l) && !/^export (function|type|interface) /.test(l)) return "export-form";
  }

  for (const n of banned) {
    if (new RegExp("\\b" + n + "\\b").test(src)) return "case-number " + n;
  }
  for (const [re, name] of BANNED) {
    if (re.test(src)) return name;
  }
  if (/"[^"\n]*"\s*\+\s*"|'[^'\n]*'\s*\+\s*'/.test(src)) return "string-concat";
  for (const id of ruleIds) {
    if (src.includes(id)) return "rule-id";
  }
  return undefined;
}

const BEGIN = "# BEGIN CASE TABLE";
const END = "# END CASE TABLE";

// Step-0 rule for extract.py: every case constant sits in one delimited block. Outside
// it there is no PR reference and no number of four or more digits, so the reader and
// builder logic cannot branch on a case number.
function extractGuard(src: string, banned: string[] = []): string | undefined {
  const b = src.indexOf(BEGIN);
  const e = src.indexOf(END);
  if (b < 0 || e < 0 || e < b || src.split(BEGIN).length !== 2 || src.split(END).length !== 2) {
    return "case-table-block";
  }
  const outside = src.slice(0, b) + src.slice(e + END.length);
  if (/#\d|dotfiles#/.test(outside)) return "pr-ref";
  for (const n of banned) {
    if (new RegExp("\\b" + n + "\\b").test(outside)) return "case-number " + n;
  }
  if (/\b\d{4,}\b/.test(outside)) return "case-number";
  return undefined;
}


const here = fileURLToPath(new URL(".", import.meta.url));
const repo = here + "../../";
const KERNEL = repo + "dot_local/share/agent-harness/obligation_kernel/kernel.ts";
const CLI = repo + "dot_local/share/agent-harness/obligation_kernel/cli.ts";
const RULES = repo + "dot_local/share/agent-harness/seats/rule-tiers.json";
const EXTRACT = here + "extract.py";
const CASES = [
  "r0-1843", "r0-1850", "r1-1845", "r2-1715", "r3-1373",
  "r4-1376", "r5-1735", "r6-1854", "r7-verify",
];
// PRs named in the intent that are not case folders.
const FIXED_EXTRAS = ["1375", "1384", "1852"];

type Manifest = { case: string; cmd: string; inputs: Record<string, string>; legacy: string; tuned?: boolean };
type Expect = { exit: number; lines: string[]; other_refused?: number };

function failed(message: string, where: string): never {
  console.log("Error: assertion failed: " + message);
  console.log("journey obligation-replays failed (" + where + ")");
  process.exit(1);
}

function readJson(path: string): any {
  return JSON.parse(readFileSync(path, "utf8"));
}

// Digits that must not appear in kernel.ts or in extract.py outside its case table: the
// number in each case folder name, the number in each contract row id (V-nnn ordinals of
// r7 excluded), and the fixed extras.
function bannedNumbers(): string[] {
  const out = new Set<string>(FIXED_EXTRAS);
  for (const c of CASES) {
    const folder = /-(\d+)$/.exec(c);
    if (folder) out.add(folder[1]);
    const contract = here + "cases/" + c + "/contract.json";
    if (!existsSync(contract)) continue;
    for (const row of readJson(contract).rows ?? []) {
      const id = /^([A-Za-z]+)-(\d+)$/.exec(String(row.id ?? ""));
      if (id && id[1] !== "V") out.add(id[2]);
    }
  }
  return [...out];
}

// Step 0: the kernel and the extractor pass the structural guard.
const kernelSrc = readFileSync(KERNEL, "utf8");
const rules = readJson(RULES).rules as { id: string }[];
const banned = bannedNumbers();
const broken = kernelGuard(kernelSrc, rules.map((r) => r.id), banned);
if (broken !== undefined) failed("guard " + broken, "step 0");
if (!existsSync(EXTRACT)) failed("guard extract-missing", "step 0");
const extractBroken = extractGuard(readFileSync(EXTRACT, "utf8"), banned);
if (extractBroken !== undefined) failed("guard " + extractBroken, "step 0");
console.log("guard: ok");

for (const c of CASES) {
  for (const f of ["manifest.json", "expect.json"]) {
    if (!existsSync(here + "cases/" + c + "/" + f)) failed("setup case " + c + " missing", "setup");
  }
}

// Live measures stay clean: every CLI call here writes to a scratch log, removed at exit.
const work = mkdtempSync(join(tmpdir(), "obl-replay-"));
process.on("exit", () => rmSync(work, { recursive: true, force: true }));

// Row ids of the case contract, in contract order.
function rowOrder(contractPath: string): string[] {
  return (readJson(contractPath).rows ?? []).map((r: { id: string }) => r.id);
}

// Returns the first failed assertion as its message, or undefined when the case matches.
function assertCase(
  c: string,
  dir: string,
  m: Manifest,
  e: Expect,
  out: string[],
  code: number,
): string | undefined {
  // 1. Presence: each expected line occurs in the output, in list order.
  const rest = out.slice();
  for (const want of e.lines) {
    const at = rest.indexOf(want);
    if (at < 0) return c + " line missing: " + want + " (got " + out.length + " lines)";
    rest.splice(at, 1);
  }
  // 2. Extras: output lines not matched in step 1.
  if (e.other_refused !== undefined) {
    for (const l of rest) {
      if (!l.startsWith("REFUSED row=")) return c + " extra line: " + l;
    }
    if (rest.length !== e.other_refused) {
      return c + " other refused want " + e.other_refused + " got " + rest.length;
    }
  } else if (rest.length > 0) {
    return c + " extra line: " + rest[0];
  }
  // 3. Output order, checked against the inputs (contract rows, delta indexes).
  if (m.cmd === "evaluate" && m.inputs.contract !== undefined) {
    const order = rowOrder(dir + m.inputs.contract);
    let last = -1;
    for (const l of out) {
      const row = /^(?:REFUSED|VIOLATED) row=(\S+)/.exec(l);
      if (!row) continue;
      const at = order.indexOf(row[1]);
      if (at < 0 || at < last) return c + " order: " + l;
      last = at;
    }
    const verdict = out.findIndex((l) => l.startsWith("VERDICT "));
    if (verdict >= 0 && verdict !== out.length - 1) return c + " order: " + out[verdict];
  } else if (m.cmd === "amend") {
    let last = -1;
    for (const l of out) {
      const delta = /^(?:ACCEPTED|REFUSED) delta=(\d+)/.exec(l);
      if (!delta) continue;
      if (Number(delta[1]) <= last) return c + " order: " + l;
      last = Number(delta[1]);
    }
  } else if (m.cmd === "freeze" || (out[0] ?? "").startsWith("BAD-INPUT")) {
    if (out.length !== 1) return c + " order: " + out.join(" | ");
  }
  // 4. Exit code.
  if (code !== e.exit) return c + " exit want " + e.exit + " got " + code;
  return undefined;
}

let passed = 0;
for (const c of CASES) {
  const dir = here + "cases/" + c + "/";
  const m = readJson(dir + "manifest.json") as Manifest;
  const e = readJson(dir + "expect.json") as Expect;
  const argv = ["--experimental-strip-types", CLI, m.cmd];
  for (const [flag, file] of Object.entries(m.inputs)) argv.push("--" + flag, dir + file);
  const run = spawnSync(process.execPath, argv, {
    env: { ...process.env, OBL_LOG: join(work, c + ".jsonl") },
    encoding: "utf8",
  });
  const out = (run.stdout ?? "").split("\n").filter((l) => l !== "");
  const code = run.status ?? -1;
  // Fail closed before any assertion: a spawn error, a signal, an exit other than 0, 1 or 2,
  // a stack trace on stderr or empty stdout is a crash, never a named kill.
  const crash =
    run.error !== undefined ? "spawn " + run.error.message
    : run.signal !== null ? "signal " + run.signal
    : code !== 0 && code !== 1 && code !== 2 ? "exit " + code
    : /^(\w*Error\b|\s+at\s)/m.test(run.stderr ?? "") ? "stderr trace"
    : out.length === 0 ? "no output"
    : undefined;
  if (crash !== undefined) failed("cli crash " + c + ": " + crash, passed + 1 + " of " + CASES.length);
  const err = assertCase(c, dir, m, e, out, code);
  if (err !== undefined) failed(err, passed + 1 + " of " + CASES.length);
  passed++;
  let line = c + " as recorded | legacy: " + m.legacy;
  if (m.tuned) line += " | tuned";
  if (e.other_refused !== undefined) {
    const total = (readJson(dir + m.inputs.contract).rows ?? []).length;
    const commandless = e.lines.filter((l) => l.endsWith("causes=missing/no-command")).length;
    line += " | " + total + " rows: " + commandless + " missing/no-command, " + e.other_refused + " other";
  }
  console.log(line);
}

console.log("replays: " + passed + "/" + CASES.length + " as recorded");
