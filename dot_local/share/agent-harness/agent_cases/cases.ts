// The part of agent-cases that needs no T3, git or model: what a list of cases may hold, the key of a result, how answers add up and what is
// said about them. docs/agent-cases.md explains the whole. workflow_clients/agent-cases.ts does the reading and running.
import { createHash } from "node:crypto";

export type Model = { instanceId: string; model: string; options: { id: string; value: string | boolean }[] };
export type Case = { id: string; from: string; given: unknown; at: string | null; right: string; control: boolean };
export type List = {
  agent: string; repo: string; instructions?: string[] | null; render?: string | null; model: string | { instanceId: string; model: string; effort?: string };
  allModels?: List["model"][]; tools: "none" | "read"; cases: Case[];
};
// One line of the report: a case on one model. `old` and `now` are keys of results, and `old` is "" when there is no earlier version.
export type Entry = { agent: string; id: string; control: boolean; label: string; old: string; oldLabel: string; now: string };
export type Row = { run: string; agent: string; case: string; key: string; model: string; effort: string | null; version: string; outcome: string; cost_usd: number | null };
type Tally = { right: number; graded: number; noAnswer: number; noGrade: number };

// What one run gave. A step is one turn of the model. null: not known.
export type Answer = { answer: string; cost: number | null; steps: number | null };

const RUNS = 3;

const number = (value: unknown) => typeof value === "number" ? value : null;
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

export function tally(rows: Row[], key: string): Tally {
  const mine = rows.filter(row => row.key === key), graded = mine.filter(row => ["right", "wrong"].includes(row.outcome)).slice(-RUNS);
  // A run without a grade counts only until another one took its place.
  const rest = mine.filter(row => !["right", "wrong"].includes(row.outcome)).reverse().slice(0, RUNS - graded.length);
  const count = (outcome: string, of: Row[]) => of.filter(row => row.outcome === outcome).length;
  return { right: count("right", graded), graded: graded.length, noAnswer: count("no-answer", rest), noGrade: count("no-grade", rest) };
}

export function missing(rows: Row[], key: string): number {
  return RUNS - tally(rows, key).graded;
}

export function shown({ right, graded, noAnswer, noGrade }: Tally): string {
  if (!graded && !noAnswer && !noGrade) return "not run";
  return right + " of " + graded + " right" + (noAnswer ? ", " + noAnswer + " no answer" : "") + (noGrade ? ", " + noGrade + " no grade" : "");
}

// A share of the runs that have a grade, so a run that broke never makes an agent look worse.
function worse(old: Tally, now: Tally): boolean {
  return !!old.graded && !!now.graded && now.right / now.graded < old.right / old.graded;
}

function line(entry: Entry, rows: Row[]): string {
  const now = shown(tally(rows, entry.now));
  const before = entry.old && shown(tally(rows, entry.old)) + (entry.oldLabel === entry.label ? "" : " on " + entry.oldLabel);
  return entry.agent + ", " + entry.id + (entry.control ? " (control)" : "") + ", " + entry.label + ": " +
    (!entry.old ? now + " (no earlier version)" : entry.old === entry.now ? now + ", same prompt before" : before + " before, " + now + " now");
}

export function planLines(entries: Entry[], jobs: { key: string; runs: number; label: string; agent: string; id: string; version: string }[], rows: Row[]): string[] {
  return [...entries.filter(entry => [entry.now, entry.old].some(key => rows.some(row => row.key === key))).map(entry => "Kept: " + line(entry, rows)),
    ...jobs.map(job => "To run: " + job.agent + ", " + job.id + ", " + job.label + " at " + job.version.slice(0, 9) + ": " + job.runs + " times")];
}

export function report(entries: Entry[], rows: Row[], run: string, problems: string[]): string {
  const mine = rows.filter(row => row.run === run), priced = mine.filter(row => typeof row.cost_usd === "number");
  const regressed = entries.filter(entry => !entry.control && entry.old && entry.old !== entry.now && worse(tally(rows, entry.old), tally(rows, entry.now)));
  const controls = entries.filter(entry => entry.control && entry.old && entry.old !== entry.now && worse(tally(rows, entry.old), tally(rows, entry.now)));
  return [
    ...entries.map(entry => line(entry, rows)),
    ...regressed.map(entry => "Warning: " + entry.agent + ", " + entry.id + ", " + entry.label + " misses a known fault more often than before (" +
      shown(tally(rows, entry.old)) + (entry.oldLabel === entry.label ? "" : " on " + entry.oldLabel) + " before, " + shown(tally(rows, entry.now)) + " now)."),
    ...controls.map(({ agent, id, label }) => "Worse: " + agent + ", " + id + ", " + label + " is a control case. The agent now does something where nothing was needed."),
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
export function gradeOf({ code, stdout, stderr }: { code: number | null; stdout: string; stderr: string }): "right" | "wrong" | "no-grade" {
  if (code === 0 && /^claim-check: pass$/m.test(stdout)) return "right";
  return code === 2 && stderr.includes("[claim-check / playbook:") ? "wrong" : "no-grade";
}
