// The part of agent-cases that needs no T3, git or model: what a list of cases may hold, the key of a result, how answers add up and what is
// said about them. docs/agent-cases.md explains the whole. workflow_clients/agent-cases.ts does the reading and running.
import { createHash } from "node:crypto";

export type Model = { instanceId: string; model: string; options: { id: string; value: string | boolean }[] };
export type Case = { id: string; from: string; given: unknown; at: string | null; right: string; control: boolean };
export type List = {
  agent: string; repo: string; instructions?: string[] | null; render?: string | null; model: string | { instanceId: string; model: string; effort?: string };
  allModels?: List["model"][]; tools: "none" | "read"; cases: Case[];
};
// One line of the report: a case on one model. `old` and `now` are keys of results, and `old` is "" when there is no earlier version. `since`: when main last had
// something else; answers to `now` from before that do not count, so an old text that comes back is asked again.
export type Entry = { silent?: boolean; agent: string; id: string; control: boolean; label: string; old: string; oldLabel: string; now: string; slot?: string; since?: string };
export type Row = { silent?: boolean; grader_cost_usd?: number | null; tests_key_empty?: boolean; credit_issue?: string; utc?: string; run: string; agent: string; case: string; key: string; model: string; effort: string | null; version: string; outcome: string; cost_usd: number | null; seconds?: number | null; steps?: number | null };
// What main had on one morning: the key of a case with its three graded answers. `slot` is what stays the same when the instructions or the model change (slotOf).
export type Held = { agent: string; case: string; slot?: string; label: string; key: string };
type Tally = { right: number; graded: number; noAnswer: number; noGrade: number };

// What one run gave. A step is one turn of the model. null: not known.
export type Answer = { answer: string; cost: number | null; steps: number | null };

const RUNS = 3;

const number = (value: unknown) => typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
const text = (value: unknown): value is string => typeof value === "string" && value.trim() !== "";
const ofModel = (value: any) => text(value) || (!!value && Object.keys(value).every(key => ["instanceId", "model", "effort"].includes(key) && text(value[key])) && value.instanceId && value.model);

function known(where: string, value: unknown, fields: string[]): any {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw Error(where + " must be an object");
  const extra = Object.keys(value).filter(key => !fields.includes(key));
  if (extra.length) throw Error(where + " has an unknown field: " + extra.join(", "));
  return value;
}

export function parseList(json: string): List {
  const list = known("The list", JSON.parse(json), ["agent", "repo", "instructions", "render", "model", "allModels", "tools", "cases"]);
  const need = (ok: unknown, what: string) => { if (!ok) throw Error(what); };
  need(text(list.agent), "agent must be a name");
  need(/^[\w-]+\/[\w.-]+$/.test(list.repo), "repo must be OWNER/NAME");
  const files = list.instructions ?? [];
  need(Array.isArray(files) && files.every(text), "instructions must be a list of files");
  need(files.length ? !list.render : /^(?!.*\.\.)[\w-][\w./-]*$/.test(list.render ?? ""), "Give either instructions or render, a script of the repository");
  need(ofModel(list.model), "model must be a seat name or {instanceId, model, effort}");
  need(Array.isArray(list.allModels ?? []) && (list.allModels ?? []).every(ofModel), "allModels must be a list of models");
  need(["none", "read"].includes(list.tools), "tools must be none or read");
  need(Array.isArray(list.cases), "cases must be a list");
  const seen = new Set<string>();
  for (const item of list.cases) {
    known("A case", item, ["id", "from", "given", "at", "right", "control"]);
    const where = "Case " + item.id + ": ";
    need(text(item.id) && !seen.has(item.id), where + "id must be a name that no other case has");
    seen.add(item.id);
    need(text(item.from) && text(item.right), where + "from and right must be text");
    need(typeof item.control === "boolean", where + "control must be true or false");
    need(item.at == null || /^[a-f0-9]{40}$/.test(item.at), where + "at must be a full commit SHA or null");
    need(list.tools === "none" || item.at, where + "tools read needs at, the commit where the copy of the repository ends");
    // A render script reads what it likes from the case.
    need(list.render || (text(item.given) && item.given.includes("{{instructions}}")), where + "given must hold {{instructions}}, or the case does not test them");
  }
  need(list.cases.some((item: Case) => item.control), "At least one case needs control: true, where doing nothing or carrying on is right");
  return list;
}

// Every place of a mark, with the text as it is: a "$&" in it means nothing.
export function fill(prompt: string, mark: "instructions" | "repo", value: string): string {
  return prompt.replaceAll("{{" + mark + "}}", () => value);
}

export function seatModel(wanted: List["model"], seats: any): Model {
  if (typeof wanted !== "string") return { instanceId: wanted.instanceId, model: wanted.model, options: [] };
  const seat = wanted.startsWith("reviewers.") ? seats.reviewers.find((item: any) => "reviewers." + item.name === wanted) : seats[wanted];
  if (!seat?.model) throw Error("seat-models knows no seat " + wanted);
  return { instanceId: seat.instanceId, model: seat.model, options: seat.options };
}

export function label(model: string, effort: string | null): string {
  return effort ? model + " " + effort : model;
}

// Everything that can change an answer or its grade. The prompt still has {{repo}} in it: the folder of a copy is another one each time.
export function keyOf(prompt: string, model: string, effort: string | null, { right, at }: Case): string {
  return createHash("sha256").update(JSON.stringify([prompt, model, effort, right, at ?? null])).digest("hex");
}

// A question and the place of the model that answers it: the agent's own, or another one of its list. A seat keeps its place when its model changes. A question with other words is another one.
export function slotOf(agent: string, place: string, { id, given, right, at }: Case): string {
  return createHash("sha256").update(JSON.stringify([agent, place, id, given, right, at ?? null])).digest("hex");
}

const graded = (row: Row) => ["right", "wrong"].includes(row.outcome);

export function tally(rows: Row[], key: string): Tally {
  const mine = rows.filter(row => row.key === key), answered = mine.filter(graded).slice(-RUNS);
  // A run without a grade counts only until another one took its place.
  const rest = mine.filter(row => !graded(row)).reverse().slice(0, RUNS - answered.length);
  const count = (outcome: string, of: Row[]) => of.filter(row => row.outcome === outcome).length;
  return { right: count("right", answered), graded: answered.length, noAnswer: count("no-answer", rest), noGrade: count("no-grade", rest) };
}

export function missing(rows: Row[], key: string): number {
  const counted = rows.filter(row => row.key === key && row.silent && row.outcome === "counted").length;
  return Math.max(0, RUNS - tally(rows, key).graded - counted);
}

export function shown({ right, graded, noAnswer, noGrade }: Tally): string {
  if (!graded && !noAnswer && !noGrade) return "not run";
  return right + " of " + graded + " right" + (noAnswer ? ", " + noAnswer + " no answer" : "") + (noGrade ? ", " + noGrade + " no grade" : "");
}

// A share of the runs that have a grade, so a run that broke never makes an agent look worse.
function worse(old: Tally, now: Tally): boolean {
  return !!old.graded && !!now.graded && now.right / now.graded < old.right / old.graded;
}

function compared(entry: Entry, rows: Row[]): string {
  const now = shown(tally(current(entry, rows), entry.now));
  if (!entry.old) return now + " (no earlier version)";
  if (entry.old === entry.now) return now + ", same prompt before";
  const before = shown(tally(rows, entry.old)) + (entry.oldLabel === entry.label ? "" : " on " + entry.oldLabel);
  return before + " before, " + now + " now";
}

function line(entry: Entry, rows: Row[]): string {
  return entry.agent + ", " + entry.id + (entry.control ? " (control)" : "") + ", " + entry.label + ": " + compared(entry, rows);
}

// Exact identity of a logged building set-up: who builds (agent), instructions version, model, and thinking level.
export function setupId(row: Pick<Row, "agent" | "version" | "model" | "effort">): string {
  return [row.agent, row.version, row.model, row.effort || "-"].join(":");
}

// Compare two fully named imported building set-ups (agent:version:model:effort) on the jobs both were given.
// Shows per-job results and spend (including failures and ungraded runs) and totals, with no verdict.
export function compareBuilding(rows: Row[], names: string[]): string {
  const bySetup = new Map<string, Row[]>();
  for (const row of rows) {
    if (row.why !== "building") continue;
    const id = setupId(row);
    bySetup.set(id, [...(bySetup.get(id) ?? []), row]);
  }
  const available = [...bySetup.keys()].sort().join("\n") || "(none)";
  if (names.length !== 2) throw Error("Give two building set-ups to compare.\nBuilding set-ups with results:\n" + available);
  const mine = names.map(name => {
    const found = bySetup.get(name);
    if (!found) throw Error("Unknown building set-up: " + name + "\nBuilding set-ups with results:\n" + available);
    return found;
  });
  const casesOf = (list: Row[]) => [...new Set(list.map(row => row.case))].sort();
  const [casesA, casesB] = [casesOf(mine[0]), casesOf(mine[1])];
  const shared = casesA.filter(id => casesB.includes(id));
  if (!shared.length) throw Error(names.join(" and ") + " have no building job in common");
  const onlyA = casesA.filter(id => !casesB.includes(id)), onlyB = casesB.filter(id => !casesA.includes(id));
  const metric = (list: Row[], field: "cost_usd" | "seconds" | "steps", div: number, show: (n: number) => string, what: string, lack: string) => {
    const known = list.map(row => number(row[field])).filter((v): v is number => v !== null);
    const miss = list.length - known.length;
    if (!known.length) return what + " not known";
    const value = show(known.reduce((sum, v) => sum + v, 0) / div);
    return miss ? "at least " + value + " (" + miss + " without " + lack + ")" : value;
  };
  const dollars = (n: number) => "$" + n.toFixed(2);
  const dur = (n: number) => n < 120 ? Math.round(n) + " s" : Math.round(n / 60) + " min";
  const turns = (n: number) => { const r = Math.round(n * 10) / 10; return (Number.isInteger(r) ? r : r.toFixed(1)) + (r === 1 ? " step" : " steps"); };
  const describe = (list: Row[], perRight: boolean) => {
    const right = list.filter(row => row.outcome === "right").length;
    const noAnswer = list.filter(row => row.outcome === "no-answer").length, noGrade = list.filter(row => row.outcome === "no-grade").length;
    const count = right + " of " + list.length + (list.length === 1 ? " run" : " runs") + " right" +
      (noAnswer ? ", " + noAnswer + " no answer" : "") + (noGrade ? ", " + noGrade + " no grade" : "");
    const spend = metric(list, "cost_usd", 1, dollars, "cost", "a known price");
    if (!perRight) return count + "; " + [spend, metric(list, "seconds", 1, dur, "time", "time"), metric(list, "steps", 1, turns, "steps", "steps")].join(", ");
    const each = right ? "; for each right answer " + [metric(list, "cost_usd", right, dollars, "cost", "a known price"),
      metric(list, "seconds", right, dur, "time", "time"), metric(list, "steps", right, turns, "steps", "steps")].join(", ") : "";
    return count + "; total " + spend + each;
  };
  const only = [onlyA.length && names[0] + ": " + onlyA.join(", "), onlyB.length && names[1] + ": " + onlyB.join(", ")].filter(Boolean);
  return [
    shared.length + " shared building " + (shared.length === 1 ? "job" : "jobs") + ":",
    ...shared.flatMap(job => [
      "  " + job + ":",
      ...mine.map((list, i) => "    " + names[i] + ": " + describe(list.filter(row => row.case === job), false)),
    ]),
    "Totals:",
    ...mine.map((list, i) => "  " + names[i] + ": " + describe(list.filter(row => shared.includes(row.case)), true)),
    ...(only.length ? ["Only in one set-up (not counted): " + only.join("; ") + "."] : []),
  ].join("\n");
}

// Real building jobs (docs/agent-cases.md): the rows of the runner become rows of cases. lines: its trials.jsonl. faults: for each run the faults that a reading found in its code, so [] is none.
// A job is right when the tests of the real change pass and no such fault is in it. A run that nobody read yet, and one that is there already, is left out.
export function takeBuilding(lines: string, faults: Record<string, string[]>, version: string, there: Row[], actionId?: string) {
  if (!faults || typeof faults !== "object" || Array.isArray(faults)) throw Error("faults must be a JSON object");
  const known = new Set(there.map(row => row.run)), unread: string[] = [], rows = [];
  for (const line of lines.split("\n").filter(text)) {
    const { arm, case: job, kgate_id: run, outcome, model, effort, seconds, cost_usd, parse, utc } = JSON.parse(line);
    if (known.has(run) || ["void", "dry-run"].includes(outcome)) continue;
    const answered = ["pass", "fail"].includes(outcome), found = faults[run];
    if (outcome === "pass" && !Array.isArray(found)) { if (!unread.includes(run)) unread.push(run); continue; }
    known.add(run);
    const agent = "building-" + arm;
    rows.push({ ...(text(utc) && { utc }), ...(actionId && { action_id: actionId }), run, why: "building", agent, case: job, control: false,
      key: createHash("sha256").update(JSON.stringify([agent, job, model, effort, version])).digest("hex"), model, effort, version,
      outcome: !answered ? "no-answer" : outcome === "pass" && !found.length ? "right" : "wrong", seconds: number(seconds), cost_usd: number(cost_usd), steps: number(parse?.n_tool_calls),
      answer: outcome === "pass" ? found.join("; ") : outcome });
  }
  return { rows, unread };
}

export function planLines(entries: Entry[], jobs: { key: string; runs: number; label: string; agent: string; id: string; version: string }[], rows: Row[]): string[] {
  return [...entries.filter(entry => !entry.silent && [entry.now, entry.old].some(key => rows.some(row => row.key === key))).map(entry => "Kept: " + line(entry, rows)),
    ...jobs.map(job => "To run: " + job.agent + ", " + job.id + ", " + job.label + " at " + job.version.slice(0, 9) + ": " + job.runs + " times")];
}

export function current({ now, since }: Pick<Entry, "now" | "since">, rows: Row[]): Row[] {
  return since ? rows.filter(row => row.key === now && row.utc! > since) : rows;
}

export function complete(entry: Entry, rows: Row[]): boolean {
  return missing(current(entry, rows), entry.now) === 0;
}

export function heldNow(entries: Entry[], rows: Row[]): Held[] {
  return entries.filter(entry => !entry.silent && complete(entry, rows)).map(({ agent, id, slot, label, now }) => ({ agent, case: id, slot, label, key: now }));
}

// Only what has three graded answers on both sides.
export function changes(entries: Entry[], rows: Row[]) {
  const moved = [], agents = new Set<string>();
  let chance = 0;
  for (const entry of entries) {
    if (entry.silent || entry.old === entry.now || missing(rows, entry.old) || !complete(entry, rows)) continue;
    const before = tally(rows, entry.old), now = tally(current(entry, rows), entry.now);
    agents.add(entry.agent);
    const difference = Math.abs(now.right - before.right);
    if (difference === 1) chance++;
    if (difference >= 2) moved.push({ agent: entry.agent, case: entry.id, model: entry.label, key: entry.now, before: before.right, now: now.right });
  }
  return { agents: [...agents], moved, chance };
}

export function report(entries: Entry[], rows: Row[], run: string, problems: string[]): string {
  const mine = rows.filter(row => row.run === run), priced = mine.filter(row => typeof row.cost_usd === "number");
  entries = entries.filter(entry => !entry.silent);
  const regressed = entries.filter(entry => entry.old && worse(tally(rows, entry.old), tally(current(entry, rows), entry.now)));
  return [
    ...entries.map(entry => line(entry, rows)),
    ...regressed.filter(entry => !entry.control).map(entry => "Warning: " + entry.agent + ", " + entry.id + ", " + entry.label + " misses a known fault more often than before (" + compared(entry, rows) + ")."),
    ...regressed.filter(entry => entry.control).map(({ agent, id, label }) => "Worse: " + agent + ", " + id + ", " + label + " is a control case. The agent now does something where nothing was needed."),
    ...problems.map(problem => "Not tried: " + problem),
    mine.length + " runs, $" + priced.reduce((sum, row) => sum + row.cost_usd!, 0).toFixed(2) + ", " + (mine.length - priced.length) + " without a known price.",
    "This blocks nothing.",
  ].join("\n");
}

// What `claude -p --output-format json` printed. A run that failed has no answer, but it can have a price.
export function readClaude(stdout: string): Answer {
  let data: any = {};
  try { data = JSON.parse(stdout.slice(stdout.indexOf("{"))) ?? {}; } catch { /* it was stopped, or it never started */ }
  return { answer: !data.is_error && text(data.result) ? data.result : "", cost: number(data.total_cost_usd), steps: number(data.num_turns) };
}

// agent-check also exits 0 when its model cannot be reached or the check is switched off, and 2 on a file it cannot read. Neither is a grade.
export function gradeOf({ code, stdout, stderr }: { code: number | null; stdout: string; stderr: string }): "right" | "wrong" | "no-grade" | "counted" {
  if (code === 0 && /^claim-check: counted$/m.test(stdout)) return "counted";
  if (code === 0 && /^claim-check: pass$/m.test(stdout)) return "right";
  return code === 2 && stderr.includes("[claim-check / playbook:") ? "wrong" : "no-grade";
}
