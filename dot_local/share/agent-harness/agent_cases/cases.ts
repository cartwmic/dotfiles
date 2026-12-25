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
export type Row = { utc?: string; run: string; why?: string; agent: string; case: string; key: string; model: string; effort: string | null; version: string; outcome: string; cost_usd: number | null; seconds?: number | null; steps?: number | null };
export type CurrentSetups = Record<string, { version: string; setups: { model: string; effort: string | null; keys: string[] }[] }>;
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

// Two versions of an agent, or two set-ups, on the same cases: right answers first (equal weight per case so uneven run counts never skew the verdict),
// then equal-weight cost, time and steps for each right answer across all runs (including paid runs with no answer or no grade).
// When some failed runs lack a figure, the known spend stays visible as "at least ...". Shared cases where one side has no graded answer are named.
export function sideBySide(before: Row[], now: Row[], names = ["before", "now"], newer = "the new version"): string {
  const allCases = [...new Set([...before, ...now].map(row => row.case ?? ""))];
  const gradedCases = (rows: Row[]) => new Set(rows.filter(graded).map(row => row.case ?? ""));
  const [gA, gB] = [gradedCases(before), gradedCases(now)];
  const matched = allCases.filter(id => gA.has(id) && gB.has(id));
  type Metric = { value: number | null; missing: number };
  const sides = [before, now].map(rows => {
    const answered = rows.filter(graded), right = answered.filter(row => row.outcome === "right").length;
    const noAnswer = rows.filter(row => row.outcome === "no-answer").length, noGrade = rows.filter(row => row.outcome === "no-grade").length;
    const byCase = new Map<string, Row[]>();
    for (const row of rows) { const id = row.case ?? ""; byCase.set(id, [...(byCase.get(id) ?? []), row]); }
    let matchedRate = 0, totalRightRate = 0;
    for (const id of allCases) {
      const list = byCase.get(id) ?? [], g = list.filter(graded), r = g.filter(row => row.outcome === "right").length;
      if (g.length) {
        totalRightRate += r / g.length;
        if (matched.includes(id)) matchedRate += r / g.length;
      }
    }
    const rate = matched.length ? matchedRate / matched.length : 0;
    const each = (field: "cost_usd" | "seconds" | "steps"): Metric => {
      let knownSum = 0, known = 0, missing = 0;
      for (const id of allCases) {
        const list = byCase.get(id) ?? [], weight = Math.max(1, list.filter(graded).length);
        for (const row of list) {
          const v = number(row[field]);
          if (v === null) missing++;
          else { known++; knownSum += v / weight; }
        }
      }
      return { value: totalRightRate && known ? knownSum / totalRightRate : null, missing };
    };
    return { right, runs: answered.length, noAnswer, noGrade, rate, cost: each("cost_usd"), seconds: each("seconds"), steps: each("steps"), byCase };
  });
  const [a, b] = sides;
  const formatMetric = (m: Metric, show: (n: number) => string, what: string, lack: string) =>
    m.value === null ? what + " not known" : m.missing ? "at least " + show(m.value) + " (" + m.missing + " without " + lack + ")" : show(m.value);
  const unanswered: { side: number; id: string; text: string }[] = [];
  for (const id of allCases) for (const [side, rows] of [before, now].entries()) {
    const list = sides[side].byCase.get(id) ?? [];
    if (!list.length || list.some(graded)) continue;
    const na = list.filter(r => r.outcome === "no-answer").length, ng = list.filter(r => r.outcome === "no-grade").length;
    const counts = [na && na + " no answer", ng && ng + " no grade"].filter(Boolean).join(", ");
    const prices = list.map(r => number(r.cost_usd)), known = prices.filter((x): x is number => x !== null), miss = prices.length - known.length;
    const spent = !known.length ? "cost not known" : miss ? "at least $" + known.reduce((s, n) => s + n, 0).toFixed(2) + " (" + miss + " without a known price)" : "$" + known.reduce((s, n) => s + n, 0).toFixed(2);
    unanswered.push({ side, id, text: names[side] + " on " + id + " (" + counts + ", " + spent + ")" });
  }
  const newerMissing = unanswered.filter(u => u.side === 1 && gA.has(u.id)).length;
  const more = Math.abs(b.rate - a.rate) < 1e-9 ? 0 : b.rate - a.rate;
  const fullCost = (m: Metric) => m.value !== null && !m.missing ? m.value : null;
  const [ca, cb] = [fullCost(a.cost), fullCost(b.cost)];
  const diff = ca === null || cb === null ? null : Math.abs(cb - ca) < 1e-9 ? 0 : cb - ca;
  const verdict = !matched.length ? "no shared case has a graded answer on both sides"
    : newerMissing ? newer + " gave no graded answer on " + newerMissing + " shared " + (newerMissing === 1 ? "case" : "cases") + ", so it is not better at any price"
    : more < 0 ? newer + " was right less often, so it is not better at any price"
    : diff === null ? (more ? newer + " was right more often; no cost to compare" : "no cost to compare")
    : diff < 0 ? newer + " cost less and was right " + (more ? "more often" : "as often") : more ? newer + " was right more often and cost " + (diff > 0 ? "more" : "the same")
    : diff > 0 ? newer + " was right as often and cost more" : "no difference";
  return [
    ...sides.map((side, i) => "  " + names[i] + ": " + shown({ right: side.right, graded: side.runs, noAnswer: side.noAnswer, noGrade: side.noGrade }) +
      (side.right ? "; for each right answer " + [formatMetric(side.cost, n => "$" + n.toFixed(2), "cost", "a known price"),
        formatMetric(side.seconds, n => n < 120 ? Math.round(n) + " s" : Math.round(n / 60) + " min", "time", "time"),
        formatMetric(side.steps, n => { const r = Math.round(n * 10) / 10; return (Number.isInteger(r) ? r : r.toFixed(1)) + (r === 1 ? " step" : " steps"); }, "steps", "steps")].join(", ") : "")),
    ...(unanswered.length ? ["  No graded answer: " + unanswered.map(u => u.text).join("; ") + "."] : []),
    "  In these runs " + verdict + ".",
  ].join("\n");
}

const setupKey = (row: Row) => JSON.stringify([row.version, row.model, row.effort ?? null]);
const setupText = (row: Row, ver = row.version.slice(0, 9)) => row.agent + " (" + [label(row.model, row.effort), ver].filter(Boolean).join(", ") + ")";
const timeOf = (row: Row) => { const t = row.utc ? Date.parse(row.utc) : NaN; return Number.isFinite(t) ? t : null; };
const byTime = (rows: Row[]) => rows.map((row, i) => ({ row, i, t: timeOf(row) }))
  .sort((a, b) => a.t !== null && b.t !== null && a.t !== b.t ? a.t - b.t : a.i - b.i).map(({ row }) => row);

// Two agents or set-ups on the cases both tried (with at least one graded answer).
// Accepts NAME, or NAME@FILTER[@FILTER] where each filter matches model, "model effort", or version/commit prefix.
// For listed agents without an explicit version filter, `current` picks the exact prompt keys at main regardless of which commit or review ran them.
export function compareAgents(rows: Row[], specs: string[], current: CurrentSetups = {}): string {
  const ordered = byTime(rows);
  const pick = (spec: string): { rows: Row[]; name: string } => {
    const [agent, ...filters] = spec.split("@").map(part => part.trim());
    const live = current[agent];
    const matchesModel = (m: string, e: string | null, f: string) => label(m, e) === f || m === f;
    const hasVersionFilter = filters.some(f => !live?.setups.some(s => matchesModel(s.model, s.effort, f)));
    if (live && !hasVersionFilter) {
      const setup = filters.length ? live.setups.find(s => filters.every(f => matchesModel(s.model, s.effort, f))) : live.setups[0];
      if (!setup) throw Error("No set-up of " + spec + " is on main");
      const wanted = new Set(setup.keys);
      const mine = ordered.filter(row => row.agent === agent && wanted.has(row.key));
      if (!mine.some(graded)) throw Error("No answered case of " + spec + " is in the log");
      return { rows: mine, name: agent + " (" + [label(setup.model, setup.effort), "main@" + live.version.slice(0, 9)].filter(Boolean).join(", ") + ")" };
    }
    const matches = (row: Row, f: string) => matchesModel(row.model, row.effort, f) || row.version === f || (f.length >= 6 && row.version.startsWith(f));
    const pool = ordered.filter(row => row.agent === agent && filters.every(f => matches(row, f)));
    const last = pool.filter(graded).at(-1);
    if (!last) throw Error("No answered case of " + spec + " is in the log");
    const chosen = setupKey(last);
    const mine = pool.filter(row => setupKey(row) === chosen);
    return { rows: mine, name: setupText(last) };
  };
  const picked = specs.map(pick);
  const tried = (list: Row[]) => new Set(list.map(row => row.case));
  const shared = new Set([...tried(picked[0].rows)].filter(id => tried(picked[1].rows).has(id)));
  const relevant = new Set([...shared].filter(id => picked.some(p => p.rows.some(r => r.case === id && graded(r)))));
  if (!relevant.size) throw Error(specs.join(" and ") + " have no case in common");
  const both = picked.map(p => p.rows.filter(row => relevant.has(row.case)));
  const names = picked.map(p => p.name);
  return relevant.size + " of their cases are the same:\n" + sideBySide(both[0], both[1], names, names[1]);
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

// One summary for each agent and model whose cases have runs in both versions (at least one graded), including unchanged cases, when at least one case changed.
function together(entries: Entry[], rows: Row[]): string[] {
  const groups = new Map<string, { before: Row[]; now: Row[]; changed: boolean }>();
  for (const { agent, label, oldLabel, old, now } of entries) {
    if (!old) continue;
    const [a, b] = [old, now].map(key => rows.filter(row => row.key === key));
    if (!a.length || !b.length || (!a.some(graded) && !b.some(graded))) continue;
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
