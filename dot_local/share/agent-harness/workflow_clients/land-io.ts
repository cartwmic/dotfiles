// What the review and land workflows and `change settle` share: git, GitHub, T3 evidence and the review records.
// Never use the caller's checkout as a workspace or run code from the proposed tree.
import * as fs from "node:fs";
import * as path from "node:path";
import * as os from "node:os";
import { execFile } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { authorize, checkCloseout, closeoutTemplate, question, verifyIntent } from "../change/intent.ts";
import type { RecordFile } from "../change/intent.ts";
import { reviewRule, selectedReviewers } from "../seats/load-seat-models.ts";
import type { Reviewer } from "../seats/load-seat-models.ts";
import { mustHold, replay } from "../change/review.ts";
import type { Entry, ReviewRecord } from "../change/review.ts";
import { loadBars, normalizeRemote, resolveBarWithPaths } from "../seats/load-bars.ts";

export type Pin = { pr: number; head: string; branch: string; title: string; body: string; repaired?: string };
export type Loaded = Pin & { intent: RecordFile; bar: "personal" | "shared"; fork: string };
type Tolerated = "protection" | "workflows";

function stateDir(): string {
  return path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"), "coordinator");
}

export function reviewEvidenceFile(evidence: string) {
  const dir = path.join(stateDir(), "review-evidence");
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  const file = path.join(dir, createHash("sha256").update(evidence).digest("hex") + ".txt");
  fs.writeFileSync(file, evidence, { mode: 0o600 });
  return file;
}

export function openReport(intent: RecordFile) {
  const dir = path.join(stateDir(), "closeouts");
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  const original = path.join(dir, intent.sha256 + ".json");
  const guidance = (file: string) => "Reread the owner's messages at " + intent.source + ". Fill " + file +
    " and run the command again. For friction, none is the normal answer.";
  const read = (file: string) => {
    const body = fs.readFileSync(file, "utf8");
    try { return JSON.parse(body); } catch { throw Error("Invalid JSON. " + guidance(file)); }
  };
  const earlier = unlessMissing(() => read(original), null);
  const file = !earlier?.observations && Array.isArray(earlier?.lines) && earlier.lines.some((row: object) => row && Object.hasOwn(row, "proof")) ? original + ".new.json" : original;
  let created = false;
  try {
    fs.writeFileSync(file, JSON.stringify(closeoutTemplate(intent), null, 2) + "\n", { mode: 0o600, flag: "wx" });
    created = true;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "EEXIST") throw error;
  }
  const check = (mode: "review" | ((version: string) => void)) => {
    const input = read(file);
    let checking = "";
    try {
      const result = checkCloseout(intent, input, mode === "review");
      if (mode !== "review") for (const version of result.versions) {
        checking = version + ": ";
        mode(version);
      }
      return { ...result, friction: input.friction };
    } catch (error) { throw Error(checking + (error as Error).message + ". " + guidance(file)); }
  };
  return { file, created, guidance: guidance(file), check };
}

// Only a file or folder that is not there is empty. Anything else that stops a read is an error.
function unlessMissing<T>(read: () => T, empty: T): T {
  try { return read(); } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return empty;
    throw error;
  }
}

// The change action log.
export function actionLines(): string[] {
  return unlessMissing(() => fs.readFileSync(path.join(stateDir(), "actions.jsonl"), "utf8").split("\n"), []);
}

export function askedAt(change: string): string | undefined {
  try {
    const first = actionLines().find(line => line.includes(change));
    return first && JSON.parse(first).ts;
  } catch { return undefined; }
}

// One folder per PR, one file per entry: 1.json, 2.json and so on.
function recordDir(repo: string, pr: number): string {
  if (!/^[\w-]+\/[\w.-]+$/.test(repo) || !Number.isSafeInteger(pr) || pr <= 0) throw Error("Expected owner/repo and a PR number");
  return path.join(stateDir(), "reviews", repo.replace("/", "-") + "-" + pr);
}

// A gap in the numbers is an error too.
function readEntries(dir: string): Entry[] {
  const names = unlessMissing(() => fs.readdirSync(dir), []).filter(name => /^\d+\.json$/.test(name));
  return names.map((_, i) => {
    const file = path.join(dir, i + 1 + ".json");
    try { return JSON.parse(fs.readFileSync(file, "utf8")); } catch (error) {
      throw Error("The review record " + file + " cannot be read: " + (error as Error).message);
    }
  });
}

// With `run`, the record as it was when that run took the PR. Nothing can be added until the run ends or loses it.
export function readRecord(repo: string, pr: number, run?: string): ReviewRecord | null {
  const all = readEntries(recordDir(repo, pr));
  const entries = run ? all.slice(0, all.findIndex(entry => entry.type === "lock" && entry.run === run) + 1) : all;
  return entries.length ? replay(repo, pr, entries) : null;
}

// Add one entry and return the record up to it. `next` checks the record and gives the entry, or null for none.
// Nothing is ever overwritten: a link fails when its number is taken, and `next` then sees the entry that came first.
// An entry is complete before its link exists, so no reader sees half of one.
export function addEntry(repo: string, pr: number, next: (record: ReviewRecord) => Entry | null): ReviewRecord {
  const dir = recordDir(repo, pr);
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  for (;;) {
    const entries = readEntries(dir);
    const record = replay(repo, pr, entries);
    const entry = next(record);
    if (!entry) return record;
    const temporary = path.join(dir, "." + randomUUID());
    try {
      fs.writeFileSync(temporary, JSON.stringify(entry) + "\n", { mode: 0o600 });
      fs.linkSync(temporary, path.join(dir, entries.length + 1 + ".json"));
      return replay(repo, pr, [...entries, entry]);
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "EEXIST") throw error;
    } finally { fs.rmSync(temporary, { force: true }); }
  }
}

// What a merged repair says of the fault it repairs, in one `Caused by:` line of its PR body. It refuses nothing: change/CONTRACT.md, "The fault a repair names".
export type Caused = {
  outcome: "fault" | "not-recent" | "missing";
  // The change that brought the fault in, as OWNER/REPO#N, and the rest of the line as written.
  cause?: string; text?: string;
  // Whether a reviewer had named it. Left out when the line does not say.
  named?: boolean; serious?: boolean;
};

// A merge is a repair when its PR body has the line, or when its title or its branch starts with the word fix, repair or revert.
const REPAIR = /^(?:fix|repair|revert)(?![a-z])/i;

export function causedBy({ title, branch, body }: { title: string; branch: string; body: string }, repo: string): Caused | null {
  const line = /^Caused by:(.*)$/im.exec(body)?.[1].trim();
  if (line === undefined) return REPAIR.test(title) || REPAIR.test(branch) ? { outcome: "missing" } : null;
  if (/^not a recent change(?![\w-])/i.test(line)) return { outcome: "not-recent" };
  const said = /^([\w-]+\/[\w.-]+)?#([1-9]\d*),? +(.+)$/.exec(line);
  if (!said) return { outcome: "missing" };
  const [, other = repo, number, text] = said;
  const named = /A reviewer had named it: *(yes|no)\.?$/i.exec(text)?.[1].toLowerCase();
  const serious = /(?:^|\. )Serious: *(yes|no)\. A reviewer had named it: *(?:yes|no)\.?$/i.exec(text)?.[1].toLowerCase();
  return { outcome: "fault", ...(serious && { serious: serious === "yes" }), cause: other + "#" + number, text, ...(named && { named: named === "yes" }) };
}

// Copy the fault that a merged repair names into the review log, as an `escape` of the change that brought it in (findings-contract.md).
// `round` and `head` are those of that change's last review. When no record has them they are left out.
// A fault that is already there for this repair is not written again.
export function logEscape(repair: string, cause: string, text: string): void {
  const [repo, pr] = cause.split("#"), item = cause.slice(cause.indexOf("/") + 1);
  const file = path.join(process.env.AGENT_TRACES_DIR || path.join(os.homedir(), ".local/share/agent-traces"), "emitted/review", item, "findings.jsonl");
  const log = unlessMissing(() => fs.readFileSync(file, "utf8"), "");
  const rows = log.split("\n").flatMap(line => { try { return JSON.parse(line) ?? []; } catch { return []; } });
  if (rows.some(row => row.event === "escape" && row.found_by === repair)) return;
  const rounds = readRecord(repo, Number(pr))?.rounds ?? [];
  const { round, head } = rounds.length ? { round: rounds.length, head: rounds.at(-1)!.head } : rows.findLast(row => row.event === "round") ?? {};
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.appendFileSync(file, (log && !log.endsWith("\n") ? "\n" : "") +
    JSON.stringify({ event: "escape", at: new Date().toISOString().slice(0, 19) + "Z", item, head, round, found_by: repair, text }) + "\n");
}

export function sha(text: string): string {
  if (!/^[a-f0-9]{40}$/.test(text)) throw Error("Expected full commit or tree SHA");
  return text;
}

export function field(body: string, label: string): string {
  const matches = body.split(/\r?\n/).filter(line => line.startsWith(label + ": "));
  if (matches.length !== 1) throw Error("Use change brief and include one " + label + " line" +
    (label === "Plane" ? ". pr-open --edit adds it from the request" : ""));
  return matches[0].slice(label.length + 2);
}

// The managed gh caches reads and rejects integration PRs. Give the workflows and
// their helpers the same uncached CLI without changing the workflow host.
function githubEnv(home: string) {
  const wrappers = [".local/bin/gh", ".local/share/gh-wrapper/bin/gh"].map(name => path.join(home, name));
  for (const dir of (process.env.PATH || "").split(path.delimiter)) {
    if (!path.isAbsolute(dir)) continue;
    const bin = path.join(dir, "gh");
    try {
      if (wrappers.includes(bin) || wrappers.includes(fs.realpathSync(bin)) || !fs.statSync(bin).isFile()) continue;
      fs.accessSync(bin, fs.constants.X_OK);
      // Match scripts/gh-wrapper's marker for copies installed elsewhere.
      const fd = fs.openSync(bin, "r");
      try {
        const header = Buffer.alloc(4096);
        fs.readSync(fd, header);
        if (header.includes("gh wrapper (managed by chezmoi")) continue;
      } finally { fs.closeSync(fd); }
    } catch { continue; }
    return { ...process.env, PATH: dir + path.delimiter + process.env.PATH, COMMENT_SYNC_GH_BIN: bin, PR_BODY_CHECK_GH: bin };
  }
  throw Error("Cannot find GitHub CLI outside the managed gh wrapper");
}

export type ForgeInfo = { forge: "github" | "gitea"; host: string; repoArg: string; prUrl: (pr: number) => string };

export function landIo(p: { repo: string; projectPath: string }) {
  const home = os.homedir();
  const harness = path.join(home, ".local/share/agent-harness");
  const giteaHelper = process.env.GITEA_FORGE_HELPER || path.join(harness, "workflow_clients/gitea_forge.py");
  let env: ReturnType<typeof githubEnv> | undefined;
  let cachedForge: ForgeInfo | undefined;
  const run = async (bin: string, args: string[], input = "", tolerate?: Tolerated): Promise<string> => {
    const isGit = bin === "git" || path.basename(bin) === "git";
    const resolvedForge = isGit ? cachedForge : await forge();
    const needsGh = !isGit && resolvedForge?.forge !== "gitea";
    if (needsGh) env ??= githubEnv(home);
    return new Promise<string>((resolve, reject) => {
      const child = execFile(bin, args, { cwd: p.projectPath, env: needsGh ? env : process.env, encoding: "buffer", maxBuffer: Infinity }, (err, data, stderr) => {
        // Never copy stderr, private comments or the command's input into the log.
        if (err && (tolerate === "protection" || tolerate === "workflows")) {
          const message = stderr.toString();
          if (/\bHTTP 404\b/.test(message) || (tolerate === "protection" && /\bHTTP 403\b/.test(message) &&
              /\bUpgrade to GitHub Pro\b/i.test(message + data.toString()))) return resolve("null");
        }
        if (err) return reject(Error(path.basename(bin) + " " + args[0] + " failed (" + err.code + ")"));
        const text = data.toString("utf8");
        if (!Buffer.from(text).equals(data)) return reject(Error("Non-UTF8 output. Cannot review exact bytes."));
        resolve(text);
      });
      child.stdin?.on("error", () => {});
      child.stdin?.end(input);
    });
  };
  const git = (...args: string[]) => run("git", args).then(s => s.trimEnd());
  const originUrl = async (): Promise<string> => {
    const expanded = await git("remote", "get-url", "origin").catch(() => "");
    return (expanded && /:\/\/|@[^:/]+:/.test(expanded) ? expanded : "") || await git("config", "--get", "remote.origin.url").catch(() => "");
  };
  const forge = async (): Promise<ForgeInfo> => {
    if (cachedForge) return cachedForge;
    const raw = await originUrl();
    const norm = raw ? normalizeRemote(raw) : "";
    const host = norm.split("/")[0] || "github.com";
    const apiHost = (() => {
      const override = process.env.GITEA_API_URL || process.env.CI_MAIN_STATUS_GITEA_API;
      try { return override ? new URL(override).hostname.toLowerCase() : ""; } catch { return ""; }
    })();
    const rawGiteaHost = (process.env.GITEA_HOST || "gitea.internal.cartwmic.com").toLowerCase();
    const giteaHostName = rawGiteaHost.split(":")[0];
    if (host === giteaHostName || host === "gitea.internal.cartwmic.com" || (apiHost && host === apiHost)) {
      const effectiveHost = rawGiteaHost.includes(":") && host === giteaHostName ? rawGiteaHost : host;
      cachedForge = { forge: "gitea", host: effectiveHost, repoArg: effectiveHost + "/" + p.repo, prUrl: pr => "https://" + effectiveHost + "/" + p.repo + "/pulls/" + pr };
    } else {
      cachedForge = { forge: "github", host: "github.com", repoArg: p.repo, prUrl: pr => "https://github.com/" + p.repo + "/pull/" + pr };
    }
    return cachedForge;
  };
  const giteaApi = async (endpoint: string, opts: { method?: string; body?: unknown; paginate?: boolean; tolerate?: Tolerated } = {}) => {
    const f = await forge();
    const rel = endpoint.startsWith("/") ? endpoint : "/repos/" + p.repo + "/" + endpoint;
    const args = ["-IB", giteaHelper, "api", "--host", f.host];
    if (opts.method) args.push("-X", opts.method);
    if (opts.paginate) args.push("--paginate");
    if (opts.body !== undefined) args.push("--input-json", JSON.stringify(opts.body));
    args.push(rel);
    const out = await run("python3", args, "", opts.tolerate);
    return out.trim() ? JSON.parse(out) : null;
  };
  const api = async (endpoint: string, ...args: string[]) => {
    const f = await forge();
    if (f.forge === "gitea") {
      let method: string | undefined;
      let paginate = false;
      let slurp = false;
      const fields: Record<string, string> = {};
      let hasFields = false;
      for (let i = 0; i < args.length; i++) {
        const a = args[i];
        if (a === "--paginate") paginate = true;
        else if (a === "--slurp") slurp = true;
        else if ((a === "-X" || a === "--method") && i + 1 < args.length) method = args[++i];
        else if ((a === "-f" || a === "-F") && i + 1 < args.length) {
          const kv = args[++i];
          const eq = kv.indexOf("=");
          if (eq > 0) {
            fields[kv.slice(0, eq)] = kv.slice(eq + 1);
            hasFields = true;
          }
        }
      }
      const cleaned = endpoint.replace(/([?&])per_page=\d+&?/g, "$1").replace(/[?&]$/, "");
      const data = await giteaApi(cleaned, {
        method: method ?? (hasFields ? "POST" : "GET"),
        body: hasFields ? fields : undefined,
        paginate,
      });
      return slurp ? [data ?? []] : data;
    }
    return run("gh", ["api", "repos/" + p.repo + "/" + endpoint, ...args]).then(JSON.parse);
  };
  const helper = (name: string, args: string[], input = {}) =>
    run("python3", ["-IB", path.join(harness, "workflow_clients/land-" + name + ".py"), ...args], JSON.stringify(input)).then(JSON.parse);
  const evidence = (...args: string[]) => helper("evidence", args);
  const current = async () => {
    const f = await forge();
    if (f.forge === "gitea") return sha((await giteaApi("branches/main")).commit.id);
    return sha((await api("commits/main")).sha);
  };
  // A PR as GitHub or Gitea describes it.
  const toPin = (info: any, isGitea = cachedForge?.forge === "gitea"): Pin => {
    if (info.draft || (isGitea && /^(?:\[wip\]|wip:)\s*/i.test(String(info.title || "")))) throw Error("It is a draft. Expected an open same-repo PR to main");
    if (info.state !== "open" || info.base.ref !== "main" || String(info.head.repo?.full_name || "").toLowerCase() !== p.repo.toLowerCase()) {
      throw Error("Expected an open same-repo PR to main");
    }
    return { pr: info.number, head: sha(info.head.sha), branch: info.head.ref || "", title: info.title, body: info.body || "" };
  };
  const pin = async (pr: number): Promise<Pin> => {
    const f = await forge();
    return toPin({ ...await api("pulls/" + pr), number: pr }, f.forge === "gitea");
  };
  // Have the commits of these PRs and of main here, and return main.
  const fetchAll = async (pins: Pin[]): Promise<string> => {
    const f = await forge();
    const normHost = f.host.split(":")[0];
    if (!/^[\w-]+\/[\w.-]+$/.test(p.repo) || normalizeRemote(await originUrl()) !== normHost + "/" + p.repo.toLowerCase()) {
      throw Error("Repository mismatch");
    }
    const base = await current();
    if (f.forge === "gitea") {
      await git("fetch", "--no-tags", "origin", "refs/heads/main", ...pins.map(item => "refs/pull/" + item.pr + "/head"));
      await git("cat-file", "-e", base + "^{commit}");
      for (const item of pins) await git("cat-file", "-e", item.head + "^{commit}");
    } else {
      await git("fetch", "--no-tags", "origin", base, ...pins.map(item => item.head));
    }
    return base;
  };
  // The request, the bar and the owner's approval of that request. Personal work needs one only if the owner was asked.
  // A review may start before the owner answers. A "no" stops it, and a yes is checked as for a merge.
  const load = async (item: Pin, base: string, review = false): Promise<Loaded> => {
    const digest = field(item.body, "Intent");
    if (!/^[a-f0-9]{64}$/.test(digest)) throw Error("Run change verify-intent <file> and cite its SHA-256");
    const intent: RecordFile = JSON.parse(fs.readFileSync(path.join(stateDir(), "intents", digest + ".json"), "utf8"));
    verifyIntent(intent, digest);
    if (intent.repo !== p.repo || intent.plane !== "Plane: " + field(item.body, "Plane")) throw Error("Intent repo or Plane key mismatch");
    field(item.body, "Builder");
    const f = await forge();
    const normHost = f.host.split(":")[0];
    const fork = sha(await git("merge-base", base, item.head));
    const files = (await run("git", ["diff", "--name-only", "--no-renames", "-z", fork, item.head])).split("\0").filter(Boolean);
    const bar = resolveBarWithPaths(loadBars(), normHost + "/" + p.repo, files);
    if (!bar || bar.invalidPath) throw Error("Resolve repository bar before landing");
    if (intent.small && bar.bar === "personal") throw Error("Work here needs no card. Take out small and run change intent <file>");
    if (bar.bar === "shared" && !intent.card && (!intent.small || bar.escalated)) throw Error("Shared work requires an approved intent. Run change intent <file> --ask");
    if (intent.card) {
      const card = review ? await evidence("answer", question(intent).key)
        : await evidence("card", intent.card).catch(() => { throw Error("Await owner decision " + intent.card + ", then retry land. If that card was withdrawn, change a line or an example, run change intent <file> --ask and cite the new Intent line"); });
      if (review && card && card.choice !== "approve") {
        throw Error("The owner did not approve this request, so it is not reviewed. Change the request and run change intent <file> --ask");
      }
      if (!review || card) authorize(intent, card);
    }
    return { ...item, intent, bar: bar.bar, fork };
  };
  // What a reviewer that last finished `head` has to read. That head is put on the new base first, so a merge
  // of main is not something to review. If git cannot do that, or it never finished, it reads the whole change.
  const diffSince = async (item: { fork: string; head: string }, head?: string) => {
    const merged = head && await git("merge-tree", "--write-tree", head, item.fork).then(sha).catch(() => "");
    const from = merged || item.fork, conflict = merged === "";
    return { from, conflict, same: !conflict && !await git("diff", "--name-only", from, item.head) };
  };
  // A run has a PR from its lock entry until T3 says that it ended, so nothing has to give it back.
  // A crashed run, which T3 lists as paused, does not have it, nor does one whose workflow version is gone.
  const going = async (id: string): Promise<boolean> => {
    const { status, endedAt, retired } = await run("t3", ["workflow", "show", id, "--json"]).then(text => JSON.parse(text).run)
      .catch(() => { throw Error("T3 cannot say whether run " + id + " has ended. Check t3 workflow show " + id + ", then try again"); });
    return !endedAt && !retired && status !== "paused";
  };
  // T3 lets the step of a cancelled run go on to its end, so a run asks about itself before it saves an answer or merges.
  const mustGo = async (self: string) => { if (!await going(self)) throw Error("T3 ended or paused this run. It stops here"); };
  const mustHave = async (prs: number[], self: string) => {
    await mustGo(self);
    for (const pr of prs) mustHold(readRecord(p.repo, pr), pr, self);
  };
  // Refuses while another run has the PR.
  const free = async (pr: number, self = ""): Promise<string | undefined> => {
    const holder = readRecord(p.repo, pr)?.lock;
    if (holder && holder !== self && await going(holder)) throw Error("Run " + holder + " has #" + pr + ". Try again when it ends: t3 workflow show " + holder);
    return holder;
  };
  // Add an entry unless another run has the PR.
  const addUnlessHeld = async (pr: number, next: (record: ReviewRecord) => Entry | null, self = ""): Promise<ReviewRecord> => {
    for (;;) {
      const holder = await free(pr, self);
      // Another run can take the PR while T3 answers. Then ask again, about that run.
      let taken = false;
      const record = addEntry(p.repo, pr, now => {
        taken = now.lock !== holder;
        return taken ? null : next(now);
      });
      if (!taken) return record;
    }
  };
  // review and land both take a PR before they read its record.
  const take = (pr: number, self: string) => addUnlessHeld(pr, now => {
    if (!now.runs.includes(self)) return { type: "lock", run: self };
    mustHold(now, pr, self);
    return null;
  }, self);
  return { home, harness, run, git, forge, giteaApi, api, helper, evidence, current, toPin, pin, fetchAll, load, diffSince, mustGo, mustHave, free, addUnlessHeld, take };
}

type Log = (stage: string, outcome: string, start: number, extra?: object) => void;

// Run a task and log how it ended. A refusal is a value.
export function logged<T>(log: Log, name: string, stage: string, task: () => Promise<T>): Promise<{ value?: T; reason?: string }> {
  const start = Date.now();
  return task().then(value => {
    log(stage, "ok", start, { step: name });
    return { value };
  }).catch(error => {
    const reason = error instanceof SyntaxError ? "Invalid JSON" : String(error.message);
    log(stage, "refused", start, { step: name, reason });
    return { reason };
  });
}

// The same inside a journaled step, so resuming a run never repeats a finished one or turns an error into an approval.
export function steps(T3: any, deps: { Effect: any; Schema: any }, log: Log) {
  const { Effect, Schema } = deps;
  return (name: string, stage: string, task: () => Promise<unknown>) => Effect.gen(function* () {
    const json = yield* T3.step(name, { returns: Schema.String }, Effect.gen(function* () {
      return yield* Effect.promise(async () => JSON.stringify(await logged(log, name, stage, task)));
    }));
    return JSON.parse(json) as { value?: any; reason?: string };
  });
}

// A local round can require just the finder. Only the workflow step can
// authorize fewer reviewers at merge, for this exact change and head.
const requiredReviewers = async (record: ReviewRecord | null, all: Reviewer[], evidence: (...args: string[]) => Promise<any>) => {
  const last = record?.rounds.at(-1);
  const rule = reviewRule();
  selectedReviewers(all, all.map(r => r.instanceId));
  if (rule !== "any-two" || !record || !last || last.look || !last.required) return all;
  const accounts = await evidence("review-panel", last.run, record.repo, String(record.pr), last.head);
  if (!accounts) return all;
  if (accounts.some((key: string) => !all.some(r => r.instanceId === key))) return all;
  const selected = selectedReviewers(all, accounts);
  return selected.length === last.required.length && selected.every(s =>
    last.required!.some(r => r.model === s.model && r.name === s.name)) ? selected : all;
}
export { requiredReviewers };

export function saveCardStory(runId: string, storyText: string, stateDir?: string): void {
  const rid = typeof runId === "string" ? runId.replace(/\s+/g, " ").trim() : "";
  const text = typeof storyText === "string" ? storyText.trim() : "";
  if (!rid || !text) return;
  const dir = stateDir || process.env.FLEET_VIEW_STATE || path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"), "agent-ops");
  const file = path.join(dir, "card-paragraphs.json");
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  const lockPath = path.join(dir, ".card-store.lock.d");
  const deadline = Date.now() + 5000;
  let locked = false;
  while (Date.now() < deadline) {
    try {
      fs.mkdirSync(lockPath, { mode: 0o700 });
      locked = true;
      break;
    } catch {
      try {
        if (Date.now() - fs.statSync(lockPath).mtimeMs > 15000) fs.rmdirSync(lockPath);
      } catch { /* race */ }
    }
  }
  try {
    let data: Record<string, string> = {};
    try {
      const parsed = JSON.parse(fs.readFileSync(file, "utf8"));
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) data = parsed as Record<string, string>;
    } catch { /* fresh file */ }
    data[rid] = text;
    const tmp = path.join(dir, `.card-paragraphs-${process.pid}-${Date.now()}.tmp`);
    fs.writeFileSync(tmp, JSON.stringify(data, null, 2) + "\n", { encoding: "utf8", mode: 0o600 });
    fs.renameSync(tmp, file);
  } finally {
    if (locked) try { fs.rmdirSync(lockPath); } catch { /* ignore */ }
  }
}
