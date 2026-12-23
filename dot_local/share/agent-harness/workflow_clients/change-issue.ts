// The GitHub issue of an approved request: one per request, written by the tool. `change` and `land` call ensureIssue once they have verified the owner's yes.
import * as fs from "node:fs";
import * as path from "node:path";
import * as timers from "node:timers/promises";
import { runCommand } from "../agent_check/intent-check.ts";
import { firstSentence } from "../change/intent.ts";
import type { RecordFile } from "../change/intent.ts";
import { landIo, stateDir } from "./land-io.ts";
import { makePlaneClient, planeItemBin } from "./plane-item.ts";

/** `noted` says that the Plane item has a comment with the link, `linked` that the tool did not write this issue: an open PR of the request links it. */
export type Issue = { number: number; url: string; noted: boolean; linked?: true };

const HIDDEN = "(kept in the private request)";
const TITLE_LIMIT = 256; // GitHub's

// The approved lines can quote the owner too. Nothing marks whose words a quotation holds, so only one or two words that `source` does not have, such as a label, stay.
const unquoted = (text: string, source: string) => text.replace(/"([^"]*)"|“([^”]*)”/g, (all, straight, curly) => {
  const words = (straight ?? curly).trim();
  return words.split(/\s+/).length > 2 || source.includes(words) ? "“…”" : all;
});

/** The title and the body, from the approved lines, exclusions and examples only, without the words in quotation marks: the other fields can quote the owner. `refused` names the lines that may not
 * be public as public-text-check does, `title:1` or `body:<line>`. Each keeps its place, without its words. */
export function issueText(record: RecordFile, refused: Set<string>) {
  const [lines, exclusions, examples] = [record.lines, record.exclusions, record.examples ?? ["Every line under Wanted holds."]].map(part => part.map(line => unquoted(line, record.source)));
  const first = firstSentence(lines[0]);
  const title = refused.has("title:1") ? "Approved request " + record.plane.slice("Plane: ".length)
    : first.length > TITLE_LIMIT ? first.slice(0, TITLE_LIMIT - 1) + "…" : first;
  const items = (lines: string[]) => lines.map(line => "- " + line);
  const rows = [
    "## Problem", "", refused.has("title:1") ? HIDDEN : first, "",
    "## Wanted", "", ...lines, "",
    ...(exclusions.length ? ["Not part of this:", "", ...items(exclusions), ""] : []),
    "## Done when", "", ...items(examples), "",
    record.plane, "Intent: " + record.sha256,
  ].map((row, i) => refused.has("body:" + (i + 1)) ? (/^(\d+\. |- )?/.exec(row)![0] + HIDDEN) : row);
  const hidden = rows.filter(row => /^(\d+\.|-) /.test(row) && row.endsWith(" " + HIDDEN)).length;
  if (rows.some(row => row.includes("“…”"))) rows.push("", "Quoted words are left out. They are in the private request.");
  if (hidden) rows.push("", hidden + (hidden === 1 ? " line is" : " lines are") + " kept in the private request, because the check for private details refused " + (hidden === 1 ? "it." : "them."));
  return { title, body: rows.join("\n") + "\n" };
}

const issueFile = (sha256: string) => path.join(stateDir(), "issues", sha256 + ".json");

/** The issue on record for this request. */
export function savedIssue(sha256: string): Issue | null {
  return fs.existsSync(issueFile(sha256)) ? JSON.parse(fs.readFileSync(issueFile(sha256), "utf8")) : null;
}

// One command at a time for a request. A lock whose process is gone was left by a crash.
async function alone<T>(lock: string, task: () => Promise<T>): Promise<T> {
  for (;;) {
    try { fs.writeFileSync(lock, String(process.pid), { flag: "wx", mode: 0o600 }); break; } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "EEXIST") throw error;
    }
    try { process.kill(Number(fs.readFileSync(lock, "utf8")), 0); } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "ESRCH") fs.rmSync(lock, { force: true });
    }
    await timers.setTimeout(100);
  }
  try { return await task(); } finally { fs.rmSync(lock, { force: true }); }
}

type Io = ReturnType<typeof landIo>;
const found = (issue: { number: number; html_url: string }) => ({ number: issue.number, url: issue.html_url });

// The open issue that an open PR of this request links on its first line.
async function linkedIssue(io: Io, sha256: string) {
  for (const { body } of await io.api("pulls?state=open&per_page=100")) {
    const lines = (body || "").split(/\r?\n/);
    const number = /^(?:Closes|Refs) #(\d+)\s*$/.exec(lines[0])?.[1];
    if (!number || !lines.includes("Intent: " + sha256)) continue;
    const issue = await io.api("issues/" + number).catch(() => null);
    if (issue?.state === "open" && !issue.pull_request) return found(issue);
  }
}

async function create(io: Io, record: RecordFile, projectPath: string) {
  // GitHub can have taken an earlier try whose answer never came.
  const made = (await io.api("issues?labels=change&state=all&per_page=100")).find((issue: any) => !issue.pull_request && issue.body?.split(/\r?\n/).includes("Intent: " + record.sha256));
  if (made) return found(made);
  await io.run("gh", ["label", "create", "change", "--repo", record.repo]).catch(() => {}); // a new repository has none; one that is there stays as it is
  const env = io.env();
  const bin = path.join(io.home, ".local/bin");
  let refused = new Set<string>();
  for (;;) {
    const { title, body } = issueText(record, refused);
    const done = await runCommand(path.join(bin, "issue-open"), ["--repo", record.repo, "--title", title, "--body-file", "-", "--label", "change"],
      { timeout: 120_000, cwd: projectPath, input: body, env: { ...env, PATH: env.PATH + path.delimiter + bin } });
    const url = /https:\S+\/issues\/(\d+)$/.exec(done.stdout.trim());
    if (done.code === 0 && url) return { number: Number(url[1]), url: url[0] };
    // issue-open passes on the lines public-text-check refused, never their text. Leave those out and try once more.
    const hits = [...done.stderr.matchAll(/^ {2}((?:title|body):\d+): /gm)].map(match => match[1]);
    if (refused.size || !hits.length) throw Error("The issue of this request was not written: " + (done.stderr.trim().split("\n").slice(-2).join(" ") || "issue-open did not answer"));
    refused = new Set(hits);
  }
}

/** The issue of a request whose approval was just verified: the one on record, the one an open PR of the request links, or a new one. */
export function ensureIssue(record: RecordFile, projectPath: string): Promise<Issue> {
  const io = landIo({ repo: record.repo, projectPath });
  const file = issueFile(record.sha256);
  fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  return alone(file + ".lock", async () => {
    const save = (issue: Issue) => { fs.writeFileSync(file, JSON.stringify(issue) + "\n", { mode: 0o600 }); return issue; };
    let issue = savedIssue(record.sha256);
    if (!issue || issue.linked) {
      const linked = await linkedIssue(io, record.sha256);
      if (!linked) issue = save({ ...await create(io, record, projectPath), noted: false });
      else if (linked.number !== issue?.number) issue = save({ ...linked, noted: false, linked: true });
    }
    // Plane can be away. The next command that sees the request tries again.
    if (!issue.noted && await makePlaneClient((bin, args, opts) => runCommand(bin, args, { ...opts, cwd: projectPath }), planeItemBin(undefined)).comment(record.plane.slice("Plane: ".length), "GitHub issue: " + issue.url)) {
      issue = save({ ...issue, noted: true });
    }
    return issue;
  });
}
