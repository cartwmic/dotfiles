// The GitHub issue of an approved request: exactly the public text that the owner read on the card. `change` and `land` call ensureIssue once they have verified the yes.
import * as fs from "node:fs";
import * as path from "node:path";
import * as timers from "node:timers/promises";
import { runCommand } from "../agent_check/intent-check.ts";
import { issueText, publicLine } from "../change/intent.ts";
import type { PublicText, RecordFile } from "../change/intent.ts";
import { landIo, stateDir } from "./land-io.ts";
import { makePlaneClient, planeItemBin } from "./plane-item.ts";

/** `noted` says that the Plane item has a comment with the link. */
export type Issue = { number: number; url: string; noted: boolean };
type Io = ReturnType<typeof landIo>;

const issueFile = (sha256: string) => path.join(stateDir(), "issues", sha256 + ".json");

/** The issue the tool wrote for this request, if it did. */
export function savedIssue(sha256: string): Issue | null {
  return fs.existsSync(issueFile(sha256)) ? JSON.parse(fs.readFileSync(issueFile(sha256), "utf8")) : null;
}

// issue-open runs public-text-check first. The places it refuses come back as `lines`, never their words.
async function issueOpen(io: Io, repo: string, text: PublicText, projectPath: string, ...more: string[]) {
  const { title, body } = issueText(text), bin = path.join(io.home, ".local/bin"), env = io.env();
  const done = await runCommand(path.join(bin, "issue-open"), ["--repo", repo, "--title", title, "--body-file", "-", "--label", "change", ...more],
    { timeout: 120_000, cwd: projectPath, input: body, env: { ...env, PATH: env.PATH + path.delimiter + bin, PUBLIC_TEXT_SKIP: "" } }); // no way round the check here
  const lines = [...done.stderr.matchAll(/^ {2}(title|body):(\d+): (.*)$/gm)].map(([, label, line, kind]) => publicLine(text, label, Number(line)) + " (" + kind + ")");
  return { ok: done.code === 0, out: done.stdout.trim(), lines: [...new Set(lines)].join(", "), why: done.stderr.trim().split("\n").slice(-2).join(" ") || "issue-open did not answer" };
}

/** Refuse a public text that the check would not let out, before the owner is asked about it. */
export function checkIssue({ repo, public: text }: { repo: string; public: PublicText }, projectPath: string): Promise<void> {
  return issueOpen(landIo({ repo, projectPath }), repo, text, projectPath, "--dry-run").then(({ ok, lines, why }) => {
    if (!ok) throw Error(lines ? 'No card opens: the check for private details refuses the public text. Change this in "public" and run the command again: ' + lines
      : "No card opens: the public text could not be checked: " + why);
  });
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

async function create(io: Io, repo: string, text: PublicText, projectPath: string) {
  const { title, body } = issueText(text);
  // GitHub can have taken an earlier try whose answer never came.
  const made = (await io.api("issues?labels=change&per_page=100")).find((issue: any) => !issue.pull_request && issue.title === title && issue.body?.replaceAll("\r\n", "\n").trimEnd() === body.trimEnd());
  if (made) return { number: made.number, url: made.html_url };
  await io.run("gh", ["label", "create", "change", "--repo", repo]).catch(() => {}); // a new repository has none; one that is there stays as it is
  const { ok, out, lines, why } = await issueOpen(io, repo, text, projectPath);
  const url = /https:\S+\/issues\/(\d+)$/.exec(out);
  if (ok && url) return { number: Number(url[1]), url: url[0] };
  throw Error(lines ? "The check for private details now refuses the public text of this request, so no issue was written and nothing merges. Change this in \"public\" and run change intent <file> --ask again, because the owner has to say yes to the new text: " + lines
    : "The issue of this request was not written: " + why + ". Nothing merges without it. land tries again each time it runs");
}

/** Whether the tool writes the issue of this request. Any other request keeps an issue by hand. */
export function writesIssue(record: RecordFile): record is RecordFile & { public: PublicText } {
  return Boolean(record.card && record.public);
}

/** The issue of a request whose approval was just verified: the one on record or a new one. */
export function ensureIssue(record: RecordFile & { public: PublicText }, projectPath: string): Promise<Issue> {
  const io = landIo({ repo: record.repo, projectPath });
  const file = issueFile(record.sha256);
  fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  return alone(file + ".lock", async () => {
    const save = (issue: Issue) => { fs.writeFileSync(file, JSON.stringify(issue) + "\n", { mode: 0o600 }); return issue; };
    const issue = savedIssue(record.sha256) ?? save({ ...await create(io, record.repo, record.public, projectPath), noted: false });
    if (issue.noted) return issue;
    // Plane can be away. The next command that sees the request tries again.
    const plane = makePlaneClient((bin, args, opts) => runCommand(bin, args, { ...opts, cwd: projectPath }), planeItemBin(undefined));
    return await plane.comment(record.plane.slice("Plane: ".length), "GitHub issue: " + issue.url) ? save({ ...issue, noted: true }) : issue;
  });
}
