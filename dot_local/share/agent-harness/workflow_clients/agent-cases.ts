// What the agent-cases command, its workflow and the review workflow share: reading the lists, making the prompts, starting the run, and one try
// of a case. The rules are in agent_cases/cases.ts, and docs/agent-cases.md explains the whole.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fill, gradeOf, keyOf, label, missing, parseList, readClaude, seatModel } from "../agent_cases/cases.ts";
import type { Answer, CurrentSetups, Entry, List, Model, Row } from "../agent_cases/cases.ts";
import { agentCheckBin, runCommand } from "../agent_check/intent-check.ts";
import { effortOptionOf, harnessOfInstance, loadSeatModels } from "../seats/load-seat-models.ts";
import { appendWorkflowRow, workflowLogPath } from "./ask-owner.ts";

// With `base` and `head` it compares two commits of `repo`. Without them it takes main of every repository.
export type CasesRequest = { repo?: string; base?: string; head?: string; checkout?: string; agent?: string; allModels?: boolean };
export type Job = {
  key: string; runs: number; agent: string; id: string; control: boolean; right: string; at: string | null; tools: List["tools"]; repo: string;
  version: string; prompt: string; model: Model; effort: string | null; label: string;
};
export type Plan = { entries: Entry[]; jobs: Job[]; problems: string[] };

const MINUTE = 60_000;
// A reviewer needs the diff, so git may show things. `dontAsk` denies every other command, also one behind a ";" or a ">"; git's own --output would write a file.
const readOnly = (copy: string) => ["--tools", "Read,Grep,Glob,Bash", "--disallowedTools", "Bash(*--output*)", "--permission-mode", "dontAsk", "--allowedTools",
  ["Read", "Grep", "Glob", ...["git", "git -C " + copy, `git -C "${copy}"`].flatMap(git => ["diff", "show", "log"].map(show => "Bash(" + git + " " + show + " *)"))].join()];

async function output(bin: string, args: string[], opts: { timeout?: number; cwd?: string; input?: string; env?: NodeJS.ProcessEnv } = {}): Promise<string> {
  const { code, stdout, stderr } = await runCommand(bin, args, { timeout: MINUTE, ...opts });
  if (code !== 0) throw Error([path.basename(bin), ...args].join(" ").slice(0, 200) + " failed: " + (stderr.trim().split("\n").at(-1) || "exit " + code).slice(0, 300));
  return stdout;
}
const git = (dir: string, ...args: string[]) => output("git", ["-C", dir, ...args], { timeout: 10 * MINUTE });

// A temporary folder for one task.
async function inFolder<T>(task: (folder: string) => Promise<T>): Promise<T> {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), "case-"));
  try { return await task(folder); } finally { fs.rmSync(folder, { recursive: true, force: true }); }
}

// The bare clone of a repository. Two runs can make it at the same time: the first one there stays.
async function clone(repo: string): Promise<string> {
  const dir = path.join(os.homedir(), ".cache/agent-cases", repo + ".git");
  if (fs.existsSync(dir)) return dir;
  fs.mkdirSync(path.dirname(dir), { recursive: true });
  const made = fs.mkdtempSync(dir + "-");
  try {
    await output("git", ["clone", "--quiet", "--bare", "https://github.com/" + repo + ".git", made], { timeout: 10 * MINUTE });
    try { fs.renameSync(made, dir); } catch (error) { if (!fs.existsSync(dir)) throw error; }
  } finally { fs.rmSync(made, { recursive: true, force: true }); }
  return dir;
}

// Have this commit in the clone. No branch moves, so runs at the same time do not get in each other's way.
async function bring(dir: string, sha: string, from = "origin"): Promise<void> {
  const { code } = await runCommand("git", ["-C", dir, "cat-file", "-e", sha + "^{commit}"], { timeout: MINUTE });
  if (code !== 0) await git(dir, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", from, sha);
}

async function mainOf(repo: string): Promise<string> {
  const dir = await clone(repo), sha = (await git(dir, "ls-remote", "origin", "refs/heads/main")).split("\t")[0];
  if (!sha) throw Error(repo + " has no main");
  await bring(dir, sha);
  return sha;
}

// The rows of all runs, oldest first. The kept results are these rows.
export function caseRows(): Row[] {
  let log = "";
  try { log = fs.readFileSync(workflowLogPath(), "utf8"); } catch (error) { if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error; }
  return log.split("\n").filter(line => line.includes('"agent-cases"')).flatMap(line => { try { return [JSON.parse(line)]; } catch { return []; } })
    .filter(row => row.workflow === "agent-cases" && row.action === "case");
}

// The prompt of every case, as the instructions were at this commit.
async function prompts(list: List, dir: string, version: string): Promise<string[]> {
  if (!list.render) {
    const files: string[] = [];
    for (const file of list.instructions!) files.push(await git(dir, "show", version + ":" + file));
    return list.cases.map(item => fill(item.given as string, "instructions", files.join("\n\n")));
  }
  return inFolder(async folder => {
    const tar = path.join(folder, "export.tar"), tree = path.join(folder, "tree");
    fs.mkdirSync(tree);
    await git(dir, "archive", "--output=" + tar, version);
    await output("tar", ["-xf", tar, "-C", tree]);
    return Promise.all(list.cases.map(async item => {
      // It is code of a change that nobody merged yet: it can read the export and nothing else, and it can write nothing, start nothing and reach no network.
      // It gets the situation alone, so no prompt can hold the right answer, the source or the name, and not the environment, where a sign-in can stand. HOME stays: node starts through mise here, which needs it.
      const prompt = await output("node", ["--permission", "--allow-fs-read=" + fs.realpathSync(tree), path.join(fs.realpathSync(tree), list.render!)], { cwd: tree, input: JSON.stringify(item.given), env: { PATH: process.env.PATH, HOME: process.env.HOME } });
      if (!prompt.trim()) throw Error(list.render + " printed nothing for " + item.id);
      return prompt;
    }));
  });
}

async function planCases(request: CasesRequest): Promise<Plan> {
  const { repos } = JSON.parse(fs.readFileSync(path.join(os.homedir(), ".config/agent-harness/agent-cases.json"), "utf8"));
  const plan: Plan = { entries: [], jobs: [], problems: [] };
  // A list that cannot be used is named, and the others still run.
  const guarded = async (name: string, task: () => Promise<void>) => { try { await task(); } catch (error) { plan.problems.push(name + ": " + (error as Error).message); } };
  const mains = new Map<string, Promise<string>>();
  const main = (repo: string) => { if (!mains.has(repo)) mains.set(repo, mainOf(repo)); return mains.get(repo)!; };
  const lists: List[] = [];
  for (const repo of repos) await guarded(repo, async () => {
    const sha = await main(repo), dir = await clone(repo);
    const files = (await git(dir, "ls-tree", "--name-only", sha, "agent-cases/")).split("\n").filter(file => file.endsWith(".json"));
    for (const file of files) await guarded(repo + " " + file, async () => { lists.push(parseList(await git(dir, "show", sha + ":" + file))); });
  });
  if (request.agent && !lists.some(list => list.agent === request.agent)) plan.problems.push("There is no list for " + request.agent);
  const wanted = lists.filter(list => (!request.agent || list.agent === request.agent) && (!request.repo || list.repo.toLowerCase() === request.repo.toLowerCase()));
  const rows = wanted.length ? caseRows() : [], seats = wanted.length ? loadSeatModels() : null;
  for (const list of wanted) await guarded(list.agent, async () => {
    // `allModels` get the same text, so a change of that text concerns them all.
    const models = [list.model, ...(request.allModels || request.base ? list.allModels ?? [] : [])].map(name => {
      const model = seatModel(name, seats), harness = harnessOfInstance(model.instanceId);
      if (typeof name !== "string" && name.effort) model.options = [{ id: effortOptionOf(harness), value: name.effort }];
      if (list.tools === "none" && harness !== "claude") throw Error(model.model + " is not a Claude model, and a case without tools runs only on Claude");
      const effort = String(model.options.find(({ id }) => id === effortOptionOf(harness))?.value ?? "") || null;
      return { model, effort, label: label(model.model, effort) };
    });
    const dir = await clone(list.repo), versions = request.base ? [request.base, request.head!] : [await main(list.repo)];
    for (const sha of versions) await bring(dir, sha, request.checkout);
    const made: string[][] = [];
    for (const sha of versions) made.push(await prompts(list, dir, sha));
    if (request.base && JSON.stringify(made[0]) === JSON.stringify(made[1])) return;
    // What main had before: the newest result of this case from a commit that is part of main, first on the same model.
    const earlier = async (id: string, key: string, model: string) => {
      const others = rows.filter(row => row.agent === list.agent && row.case === id && row.key !== key).reverse();
      for (const row of [...others.filter(row => row.model === model), ...others.filter(row => row.model !== model)]) {
        const { code } = await runCommand("git", ["-C", dir, "merge-base", "--is-ancestor", row.version, versions[0]], { timeout: MINUTE });
        if (code === 0) return { old: row.key, oldLabel: label(row.model, row.effort) };
      }
      return { old: "", oldLabel: "" };
    };
    for (const { model, effort, label } of models) {
      const mine: Entry[] = [];
      let needed = 0;
      for (const [i, item] of list.cases.entries()) {
        const keys = made.map(all => keyOf(all[i], model.model, effort, item)), now = keys.at(-1)!;
        const before = request.base ? { old: keys[0], oldLabel: label } : !missing(rows, now) ? { old: now, oldLabel: label } : await earlier(item.id, now, model.model);
        for (const [v, key] of keys.entries()) if (missing(rows, key) && !plan.jobs.some(job => job.key === key)) {
          needed += missing(rows, key);
          plan.jobs.push({ key, runs: missing(rows, key), agent: list.agent, id: item.id, control: item.control, right: item.right, at: item.at ?? null,
            tools: list.tools, repo: list.repo, version: versions[v], prompt: made[v][i], model, effort, label });
        }
        mine.push({ agent: list.agent, id: item.id, control: item.control, label, now, ...before });
      }
      if (request.base || needed) plan.entries.push(...mine);
    }
  });
  return plan;
}

// For listed agents, the exact prompt keys at main for each configured model and thinking level, so `compare` reads what main has now rather than whichever commit logged last.
async function currentSetups(agents: string[]): Promise<CurrentSetups> {
  const config = path.join(os.homedir(), ".config/agent-harness/agent-cases.json");
  if (!fs.existsSync(config)) return {};
  const wanted = new Set(agents), out: CurrentSetups = {}, lists: List[] = [];
  const { repos } = JSON.parse(fs.readFileSync(config, "utf8"));
  for (const repo of repos) {
    try {
      const sha = await mainOf(repo), dir = await clone(repo);
      const files = (await git(dir, "ls-tree", "--name-only", sha, "agent-cases/")).split("\n").filter(file => file.endsWith(".json"));
      for (const file of files) {
        try {
          const list = parseList(await git(dir, "show", sha + ":" + file));
          if (wanted.has(list.agent)) lists.push(list);
        } catch { /* skip broken lists of other agents */ }
      }
    } catch { /* list repo unavailable */ }
  }
  if (!lists.length) return out;
  const seats = loadSeatModels();
  for (const list of lists) {
    const sha = await mainOf(list.repo), dir = await clone(list.repo), made = await prompts(list, dir, sha);
    const seen = new Set<string>(), setups: CurrentSetups[string]["setups"] = [];
    for (const name of [list.model, ...(list.allModels ?? [])]) {
      const model = seatModel(name, seats), harness = harnessOfInstance(model.instanceId);
      if (typeof name !== "string" && name.effort) model.options = [{ id: effortOptionOf(harness), value: name.effort }];
      const effort = String(model.options.find(({ id }) => id === effortOptionOf(harness))?.value ?? "") || null;
      const tag = JSON.stringify([model.model, effort]);
      if (seen.has(tag)) continue;
      seen.add(tag);
      setups.push({ model: model.model, effort, keys: list.cases.map((item, i) => keyOf(made[i], model.model, effort, item)) });
    }
    out[list.agent] = { version: sha, setups };
  }
  return out;
}

// `agent-cases off` stops the whole loop: no case starts, by hand or by a review. The logs, the lists and the results stay.
const offFile = () => path.join(path.dirname(workflowLogPath()), "agent-cases-off");
const isOff = () => fs.existsSync(offFile());
function switchCases(on: boolean): void {
  if (on) fs.rmSync(offFile(), { force: true });
  else { fs.mkdirSync(path.dirname(offFile()), { recursive: true }); fs.writeFileSync(offFile(), new Date().toISOString() + "\n"); }
}

// Start the workflow when there is something to compare or to run. The same key starts one run, however often it is asked for.
// The commits are in the clone after the plan, so the run does not need the checkout they came from.
async function startCases({ checkout, key, project, ...rest }: CasesRequest & { key: string; why: string; project?: string; pr?: number; notifyThreadId?: string }): Promise<{ plan: Plan; run: string }> {
  if (isOff()) throw Error("The cases are switched off. `agent-cases on` switches them on");
  const plan = await planCases({ ...rest, checkout });
  if (!(rest.base ? plan.entries : plan.jobs).length) return { plan, run: "" };
  if (!project && plan.jobs.some(job => job.tools === "read" && !byClaude(job))) {
    project = JSON.parse(await output("python3", ["-IB", path.join(os.homedir(), ".local/share/agent-harness/workflow_clients/land-evidence.py"), "project", checkout ?? process.cwd()])
      .catch(() => { throw Error("A case with tools read on a model that is not Claude needs a T3 project. Run this from the checkout of one"); }));
  }
  const started = JSON.parse(await output("t3", ["workflow", "start", "agent-cases", "--key", key, "--json", "--input", JSON.stringify({ ...rest, ...(project && { project }) })],
    checkout ? { cwd: checkout } : {}));
  const run = started.runId ?? started.id ?? started.run?.runId;
  if (!run) throw Error("T3 did not return a run ID");
  return { plan, run };
}

// A copy that holds the commit and what came before it, and nothing that says where the rest is.
async function makeCopy(repo: string, at: string, folder: string): Promise<void> {
  const dir = await clone(repo);
  await bring(dir, at);
  fs.rmSync(folder, { recursive: true, force: true });
  fs.mkdirSync(folder, { recursive: true });
  await git(folder, "init", "--quiet");
  await git(folder, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", dir, at);
  await git(folder, "checkout", "--quiet", "--detach", at);
}

const byClaude = (job: Job) => harnessOfInstance(job.model.instanceId) === "claude";

// Claude without any tools in an empty folder, or with what only reads in this copy. The options and the environment are those of call_claude in mistakes_report.py.
async function askClaude({ prompt, model, effort }: Pick<Job, "prompt" | "model" | "effort">, copy = ""): Promise<Answer> {
  const call = async (cwd: string) => readClaude((await runCommand("claude", ["-p", "--model", model.model, "--output-format", "json", "--no-session-persistence", ...(copy ? readOnly(copy) : ["--tools", ""]),
    "--disable-slash-commands", "--strict-mcp-config", "--setting-sources", "user", "--settings", '{"disableAllHooks":true}', ...(effort ? ["--effort", effort] : [])],
    { timeout: (copy ? 20 : 4) * MINUTE, cwd, input: prompt })).stdout);
  return copy ? call(copy) : inFolder(call);
}

// Grade one answer and log the run. An empty answer is no answer.
async function gradeAndLog(job: Job, from: { run: string; why: string; pr?: number }, start: number, { answer, cost, steps }: Answer): Promise<void> {
  const seconds = Math.round((Date.now() - start) / 1000);
  const outcome = !answer.trim() ? "no-answer" : await inFolder(async folder => {
    const [claim, evidence] = ["claim", "evidence"].map(name => path.join(folder, name));
    fs.writeFileSync(claim, job.right);
    fs.writeFileSync(evidence, answer);
    // Its refusals stay out of the real logs: a replayed old mistake is no failure of today, and the page of repeated failures counts those rows.
    return gradeOf(await runCommand(agentCheckBin(undefined), ["claim-check", "--claim-file", claim, "--evidence-file", evidence, "--timeout", "20"],
      { timeout: MINUTE, env: { ...process.env, AGENT_OPS_LOG: path.join(folder, "checks"), AGENT_HARNESS_GUARD_LOG: path.join(folder, "refusals") } }));
  });
  appendWorkflowRow({ workflow: "agent-cases", action: "case", ...from, agent: job.agent, case: job.id, control: job.control, key: job.key, model: job.model.model,
    effort: job.effort, version: job.version, outcome, seconds, cost_usd: cost, steps, answer: answer.slice(0, 1500) });
}

export { askClaude, byClaude, currentSetups, gradeAndLog, isOff, makeCopy, planCases, startCases, switchCases };
