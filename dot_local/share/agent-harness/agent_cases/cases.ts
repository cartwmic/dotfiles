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
export type Row = { utc?: string; run: string; agent: string; case: string; key: string; model: string; effort: string | null; version: string; outcome: string; cost_usd: number | null; seconds?: number | null; steps?: number | null };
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

const graded = (row: Row) => ["right", "wrong"].includes(row.outcome);

export function tally(rows: Row[], key: string): Tally {
  const mine = rows.filter(row => row.key === key), answered = mine.filter(graded).slice(-RUNS);
  // A run without a grade counts only until another one took its place.
  const rest = mine.filter(row => !graded(row)).reverse().slice(0, RUNS - answered.length);
  const count = (outcome: string, of: Row[]) => of.filter(row => row.outcome === outcome).length;
  return { right: count("right", answered), graded: answered.length, noAnswer: count("no-answer", rest), noGrade: count("no-grade", rest) };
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

// Exact identity of a logged set-up: who builds (agent), instructions version, model, and thinking level.
export function setupId(row: Pick<Row, "agent" | "version" | "model" | "effort">): string {
  return [row.agent, row.version, row.model, row.effort || "-"].join(":");
}

// Two set-ups on the cases both were given: right answers first (equal weight per case), then equal-weight cost, time and steps for each right answer.
// Runs with no answer or no grade count as not right and in cost, time and steps. Cases given to only one side are listed below and not counted.
// If any run on the shared cases has an unknown price, neither set-up is called cheaper.
export function sideBySide(before: Row[], now: Row[], names = ["before", "now"], newer = "the new version"): string {
  const casesOf = (rows: Row[]) => [...new Set(rows.map(row => row.case ?? ""))];
  const [casesA, casesB] = [casesOf(before), casesOf(now)];
  const shared = casesA.filter(id => casesB.includes(id));
  if (!shared.length) throw Error(names.join(" and ") + " have no case in common");
  const onlyA = casesA.filter(id => !casesB.includes(id)), onlyB = casesB.filter(id => !casesA.includes(id));
  type Metric = { value: number | null; missing: number };
  const sides = [before, now].map(rows => {
    const mine = rows.filter(row => shared.includes(row.case ?? ""));
    const right = mine.filter(row => row.outcome === "right").length;
    const noAnswer = mine.filter(row => row.outcome === "no-answer").length, noGrade = mine.filter(row => row.outcome === "no-grade").length;
    const byCase = new Map<string, Row[]>();
    for (const row of mine) { const id = row.case ?? ""; byCase.set(id, [...(byCase.get(id) ?? []), row]); }
    let totalRightRate = 0;
    for (const id of shared) {
      const list = byCase.get(id)!;
      totalRightRate += list.filter(row => row.outcome === "right").length / list.length;
    }
    const rate = totalRightRate / shared.length;
    const each = (field: "cost_usd" | "seconds" | "steps"): Metric => {
      let knownSum = 0, known = 0, missing = 0;
      for (const id of shared) {
        const list = byCase.get(id)!;
        for (const row of list) {
          const v = number(row[field]);
          if (v === null) missing++;
          else { known++; knownSum += v / list.length; }
        }
      }
      return { value: totalRightRate && known ? knownSum / totalRightRate : null, missing };
    };
    return { right, runs: mine.length, noAnswer, noGrade, rate, cost: each("cost_usd"), seconds: each("seconds"), steps: each("steps") };
  });
  const [a, b] = sides;
  const formatMetric = (m: Metric, show: (n: number) => string, what: string, lack: string) =>
    m.value === null ? what + " not known" : m.missing ? "at least " + show(m.value) + " (" + m.missing + " without " + lack + ")" : show(m.value);
  const more = Math.abs(b.rate - a.rate) < 1e-9 ? 0 : b.rate - a.rate;
  const fullCost = (m: Metric) => m.value !== null && !m.missing ? m.value : null;
  const [ca, cb] = [fullCost(a.cost), fullCost(b.cost)];
  const diff = ca === null || cb === null ? null : Math.abs(cb - ca) < 1e-9 ? 0 : cb - ca;
  const verdict = more < 0 ? newer + " was right less often, so it is not better at any price"
    : diff === null ? (more ? newer + " was right more often; no cost to compare" : "no cost to compare")
    : diff < 0 ? newer + " cost less and was right " + (more ? "more often" : "as often")
    : more ? newer + " was right more often and cost " + (diff > 0 ? "more" : "the same")
    : diff > 0 ? newer + " was right as often and cost more" : "no difference";
  const only = [onlyA.length && names[0] + ": " + onlyA.join(", "), onlyB.length && names[1] + ": " + onlyB.join(", ")].filter(Boolean);
  return [
    ...sides.map((side, i) => "  " + names[i] + ": " + shown({ right: side.right, graded: side.runs, noAnswer: side.noAnswer, noGrade: side.noGrade }) +
      (side.right ? "; for each right answer " + [formatMetric(side.cost, n => "$" + n.toFixed(2), "cost", "a known price"),
        formatMetric(side.seconds, n => n < 120 ? Math.round(n) + " s" : Math.round(n / 60) + " min", "time", "time"),
        formatMetric(side.steps, n => { const r = Math.round(n * 10) / 10; return (Number.isInteger(r) ? r : r.toFixed(1)) + (r === 1 ? " step" : " steps"); }, "steps", "steps")].join(", ") : "")),
    ...(only.length ? ["  Only in one set-up (not counted): " + only.join("; ") + "."] : []),
    "  In these runs " + verdict + ".",
  ].join("\n");
}

// Compare two fully named set-ups (agent:version:model:effort) as logged. If either is missing or unknown, list the set-ups that have results and stop.
export function compareAgents(rows: Row[], names: string[]): string {
  const bySetup = new Map<string, Row[]>();
  for (const row of rows) {
    const id = setupId(row);
    bySetup.set(id, [...(bySetup.get(id) ?? []), row]);
  }
  const available = [...bySetup.keys()].sort().join("\n") || "(none)";
  if (names.length !== 2) throw Error("Give two set-ups to compare.\nSet-ups with results:\n" + available);
  const mine = names.map(name => {
    const found = bySetup.get(name);
    if (!found) throw Error("Unknown set-up: " + name + "\nSet-ups with results:\n" + available);
    return found;
  });
  const casesA = new Set(mine[0].map(row => row.case)), shared = [...casesA].filter(id => mine[1].some(row => row.case === id));
  if (!shared.length) throw Error(names.join(" and ") + " have no case in common");
  return shared.length + " of their cases are the same:\n" + sideBySide(mine[0], mine[1], names, names[1]);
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

// One summary for each agent and model compared in this run, across the cases both versions were given.
function together(entries: Entry[], rows: Row[]): string[] {
  const groups = new Map<string, { before: Row[]; now: Row[]; changed: boolean }>();
  for (const { agent, label, oldLabel, old, now } of entries) {
    if (!old) continue;
    const [a, b] = [old, now].map(key => rows.filter(row => row.key === key));
    if (!a.length || !b.length) continue;
    const name = agent + ", " + (oldLabel === label ? label : oldLabel + " to " + label);
    const group = groups.get(name) ?? { before: [], now: [], changed: false };
    group.before.push(...a); group.now.push(...b); group.changed ||= old !== now;
    groups.set(name, group);
  }
  return [...groups].filter(([, group]) => group.changed).map(([name, group]) => name + ", all cases:\n" + sideBySide(group.before, group.now));
}

export function planLines(entries: Entry[], jobs: { key: string; runs: number; label: string; agent: string; id: string; version: string }[], rows: Row[]): string[] {
  return [...entries.filter(entry => [entry.now, entry.old].some(key => rows.some(row => row.key === key))).map(entry => "Kept: " + line(entry, rows)),
    ...jobs.map(job => "To run: " + job.agent + ", " + job.id + ", " + job.label + " at " + job.version.slice(0, 9) + ": " + job.runs + " times")];
}

export function report(entries: Entry[], rows: Row[], run: string, problems: string[]): string {
  const mine = rows.filter(row => row.run === run), priced = mine.filter(row => typeof row.cost_usd === "number");
  const controls = entries.filter(entry => entry.control && entry.old && worse(tally(rows, entry.old), tally(rows, entry.now)));
  return [
    ...entries.map(entry => line(entry, rows)),
    ...together(entries, rows),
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
