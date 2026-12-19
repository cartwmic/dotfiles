// Personal pr-body-check bridge. Only the PR summary comes from stdin.
// Read exact-head checks and retry evidence directly from GitHub.
import { execFile } from "node:child_process";
import { readFileSync } from "node:fs";
import { readHeadChecks } from "./github-checks.ts";
import type { CheckRunner } from "./github-checks.ts";

const gh: CheckRunner = (bin, args, opts) => new Promise((resolve) => {
  execFile(process.env.PR_BODY_CHECK_GH || bin, args, { ...opts, maxBuffer: 32 * 1024 * 1024 }, (err, stdout, stderr) => {
    resolve({ code: err ? 1 : 0, stdout, stderr });
  });
});

const { repo, head, rollup } = JSON.parse(readFileSync(0, "utf8"));
console.log(JSON.stringify(await readHeadChecks(gh, repo, head, rollup, true)));
