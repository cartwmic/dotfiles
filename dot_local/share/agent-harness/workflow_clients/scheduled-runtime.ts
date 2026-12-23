import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFile } from "node:child_process";
import { appendWorkflowRow, workflowLogPath } from "./ask-owner.ts";

const LOG_PATH = workflowLogPath();
function appendWorkflowLog(name: string, outcome: string, detail = "", extra: Record<string, unknown> = {}, detailMax = 240): void {
  appendWorkflowRow({ workflow: name, action: "scheduled-run", outcome, detail: detail.slice(0, detailMax), ...extra });
}
const DAY_MS = 86_400_000;
const DAILY_SLACK_MS = 2 * 3_600_000;
// The PATH a check or a report runs with: ~/.local/bin, the mise command wrappers and the op shim ahead of the daemon's own PATH (a T3 daemon starts with little of it).
function checkPath(): string {
  const home = os.homedir();
  return [path.join(home, ".local/bin"), path.join(home, ".local/share/mise/command-wrappers/bin"), path.join(home, ".local/share/op-shim"), path.join(home, ".local/share/mise/shims"), process.env.PATH ?? "/usr/local/bin:/usr/bin:/bin"].join(":");
}
// Runs a command without ever rejecting: a non-zero exit, a hang and a missing program all come back as a code. `timedOut` is true only when execFile killed the child at its timeout, not on a
// maxBuffer overflow (that code is ERR_CHILD_PROCESS_STDIO_MAXBUFFER). A failure with no stderr carries the error's own message, so a caller never gets an empty reason.
function runCommandResult(bin: string, args: string[], opts: { timeout: number; input?: string; cwd?: string; env?: NodeJS.ProcessEnv; maxBuffer?: number }): Promise<{ code: number; stdout: string; stderr: string; timedOut: boolean }> {
  return new Promise((resolve) => {
    const child = execFile(bin, args, { timeout: opts.timeout, encoding: "utf8", maxBuffer: opts.maxBuffer ?? 8 * 1024 * 1024, cwd: opts.cwd, env: opts.env }, (err, stdout, stderr) => {
      const code = err ? (typeof (err as { code?: unknown }).code === "number" ? ((err as { code: number }).code) : 1) : 0;
      const e = err as { code?: unknown; killed?: unknown; message?: unknown } | null;
      const timedOut = opts.timeout > 0 && e?.killed === true && e.code !== "ERR_CHILD_PROCESS_STDIO_MAXBUFFER";
      const text = String(stderr ?? "");
      resolve({ code, stdout: String(stdout ?? ""), stderr: e && !text.trim() ? String(e.message ?? "") : text, timedOut });
    });
    child.stdin?.on("error", () => {});
    child.stdin?.end(opts.input ?? "");
  });
}

// A model-free check of the steward-checks folder dotfiles deploys (personal profile), and how it is run. STEWARD_CHECKS_DIR and STEWARD_NODE_BIN replace the folder and node (the tests).
function stewardCheckPath(script: string): string {
  return path.join(process.env.STEWARD_CHECKS_DIR || path.join(os.homedir(), ".local/share/steward-checks"), script);
}
function runStewardCheck(script: string, args: string[], opts: { timeout: number; input: string }) {
  const shim = path.join(os.homedir(), ".local/share/mise/shims/node");
  const node = process.env.STEWARD_NODE_BIN || (fs.existsSync(shim) ? shim : "node");
  return runCommandResult(node, ["--experimental-strip-types", "--disable-warning=ExperimentalWarning", script, ...args], { ...opts, cwd: path.dirname(script), env: { ...process.env, PATH: checkPath() } });
}

const lastLineOf = (text: string): string => text.split("\n").map((l) => l.trim()).filter(Boolean).pop() ?? "";
function readLines(file: string): string[] {
  return fs.readFileSync(file, "utf8").split("\n").filter((line) => line.trim());
}
// A JSONL row's time in ms, or NaN.
function rowTime(row: Record<string, unknown>): number {
  return Date.parse(String(row.utc ?? ""));
}

export { LOG_PATH, DAY_MS, DAILY_SLACK_MS, appendWorkflowLog, checkPath, runCommandResult, stewardCheckPath, runStewardCheck, lastLineOf, readLines, rowTime };
