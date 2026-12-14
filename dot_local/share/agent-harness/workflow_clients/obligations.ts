// Shared caller of the installed obligation CLI for journaled workflow steps.
import { execFile } from "node:child_process";
import { randomUUID } from "node:crypto";
import { closeSync, fstatSync, openSync, readSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

// ok means the CLI appended the record and logged one measure for this action. It is not a receipt, an
// approval, or proof that the recorded work is right. A failed call does not prove nothing was appended:
// the CLI writes the store before its measure, so a measure failure can follow a store write. This helper
// never retries; the caller decides.

// The caller supplies id, event and the event's fields. The CLI checks them (obligation_kernel/validate.ts,
// parseRec). The helper sets utc when it runs.
export type ObligationRecord = {
  id: string;
  event: "open" | "progress" | "waiting" | "waiver-attempted" | "terminal";
  [field: string]: unknown;
};

export type AppendResult = { ok: boolean; reason: string; actionId: string };

type Measure = Record<string, unknown>;

const CLI_PATH = join(homedir(), ".local", "bin", "obl");
const TIMEOUT_MS = 15000;
const STDOUT_OK = "STORE appended\n";

// Same rules as logPath() and resolveMode() in obligation_kernel/cli.ts.
function logPath(): string {
  if (process.env.OBL_LOG) return process.env.OBL_LOG;
  if (process.env.XDG_STATE_HOME) return join(process.env.XDG_STATE_HOME, "agent-harness", "obl.jsonl");
  return join(homedir(), ".local", "state", "agent-harness", "obl.jsonl");
}

function modeOf(): string | undefined {
  const raw = process.env.OBLIGATIONS_MODE;
  if (raw === undefined) return "enforce";
  return raw === "enforce" || raw === "report" ? raw : undefined;
}

// Log size before the command: 0 if the log does not exist yet, null if it cannot be read.
function logSize(path: string): number | null {
  try {
    const stat = statSync(path, { throwIfNoEntry: false });
    return !stat ? 0 : stat.isFile() ? stat.size : null;
  } catch {
    return null;
  }
}

// Complete lines written after `offset`. A partial last line from another writer is left out.
function linesFrom(path: string, offset: number): string[] | null {
  try {
    const fd = openSync(path, "r");
    try {
      const size = fstatSync(fd).size - offset;
      if (size < 0) return null;
      const buf = Buffer.alloc(size);
      const n = readSync(fd, buf, 0, buf.length, offset);
      if (n !== size) return null;
      const text = buf.toString("utf8");
      const end = text.lastIndexOf("\n");
      return end === -1 ? [] : text.slice(0, end).split("\n");
    } finally {
      closeSync(fd);
    }
  } catch {
    return null;
  }
}

function parseMeasure(line: string): Measure | undefined {
  try {
    const v: unknown = JSON.parse(line);
    return typeof v === "object" && v !== null && !Array.isArray(v) ? (v as Measure) : undefined;
  } catch {
    return undefined;
  }
}

// Exactly one new measure must carry this action id and every expected field.
function measured(path: string, offset: number, want: Measure): string {
  const lines = linesFrom(path, offset);
  if (lines === null) return "log-unreadable";
  const mine = lines.map(parseMeasure).filter((m): m is Measure => m !== undefined && m.action_id === want.action_id);
  if (mine.length !== 1) return mine.length === 0 ? "measure-missing" : "measure-ambiguous";
  const m = mine[0] as Measure;
  return Object.entries(want).every(([k, v]) => m[k] === v) ? "appended" : "measure-mismatch";
}

// One CLI call, no retry. Never throws: every outcome resolves to a named reason.
export function appendObligation(runId: string, stage: string, record: ObligationRecord): Promise<AppendResult> {
  const actionId = randomUUID();
  return new Promise<AppendResult>((resolve) => {
    const finish = (reason: string): void => resolve({ ok: reason === "appended", reason, actionId });
    try {
      const mode = modeOf();
      if (mode === undefined) return finish("mode-unknown");
      if (!runId?.trim() || !stage?.trim()) return finish("binding-missing");
      const path = logPath();
      const offset = logSize(path);
      if (offset === null) return finish("log-unreadable");
      const body = JSON.stringify({ ...record, utc: new Date().toISOString() });
      const want: Measure = { action_id: actionId, run_id: runId, stage, cmd: "store", mode, verdict: "appended", outcome: "pass", crashed: false };
      const child = execFile(CLI_PATH, ["store", "append"], {
        timeout: TIMEOUT_MS,
        encoding: "utf8",
        env: { ...process.env, OBL_RUN_ID: runId, OBL_STAGE: stage, OBL_ACTION_ID: actionId },
      }, (error, stdout, stderr) => {
        try {
          if (error) {
            if (error.killed) return finish("cli-timeout");
            if (error.signal) return finish("cli-signalled");
            if (typeof error.code !== "number") return finish("cli-spawn-failed");
            const failure = /^EXECUTION-FAILURE (store-missing|store-unreadable|store-corrupt|store-write|store-lock|log-write)(?: |\n)/.exec(stdout);
            return finish(error.code === 3 && failure ? failure[1] : "cli-exit-" + error.code);
          }
          if (stderr !== "") return finish("cli-stderr");
          if (stdout !== STDOUT_OK) return finish("cli-stdout-mismatch");
          return finish(measured(path, offset, want));
        } catch {
          return finish("helper-failed");
        }
      });
      // A CLI that exits before reading stdin reports through the exit callback, so the write error is ignored.
      child.stdin?.on("error", () => undefined);
      child.stdin?.end(body);
    } catch {
      finish("helper-failed");
    }
  });
}
