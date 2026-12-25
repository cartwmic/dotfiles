// Reads ~/.config/agent-harness/schedule-approvals.yaml for one schedule, and the env kill switches that live in watchdog.env. Personal profile only, like the workflows that import it.
//
// The parsing is the same as stewards.ts (scheduleApproval, scheduleHosts, scalarOf), written a second time here so a workflow that is not stewards.ts can read the file without importing
// stewards.ts. Both copies are held to one answer by tests/support/schedule_approval_cases.json (tests/t3-workflows/test_schedule_approval.py runs every row). Consolidating the two copies
// is a tracked follow-up: Plane AGENT-205 (Agent Coordination). Written so tests/t3-workflows/ts_loader.js can load it: only `export function` and `export interface`/`export type`, and only `node:` imports.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

export type ApprovalReason = "ok" | "not-found" | "disabled" | "host-mismatch" | "approval-incomplete";
export interface ScheduleApproval {
  ok: boolean;
  reason: ApprovalReason;
}

// The approvals file, read from XDG_CONFIG_HOME each time so a test can point it elsewhere.
export function approvalsPath(): string {
  return path.join(process.env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config"), "agent-harness", "schedule-approvals.yaml");
}

// This machine's name; STEWARD_HOSTNAME replaces it (the tests).
export function stewardHostname(): string {
  return process.env.STEWARD_HOSTNAME || os.hostname();
}

// The host list of one schedule entry: `hosts: [a, b]` on one line, or `hosts:` with `- a` lines under it. Null when the entry has no `hosts:` key; an empty list when the key names nothing.
function scheduleHosts(entry: string[]): string[] | null {
  const at = entry.findIndex((l) => /^\s+hosts:/.test(l));
  if (at < 0) return null;
  const unquote = (h: string) => h.trim().replace(/^(["'])(.*)\1$/, "$2").trim().toLowerCase();
  const inline = /^\s+hosts:\s*(.*?)\s*(?:#.*)?$/.exec(entry[at])?.[1] ?? "";
  if (inline.startsWith("[") && inline.endsWith("]")) return inline.slice(1, -1).split(",").map(unquote).filter(Boolean);
  if (inline !== "") return [];
  const listed: string[] = [];
  for (const l of entry.slice(at + 1)) {
    const item = /^\s+-\s+(\S.*?)\s*(?:#.*)?$/.exec(l)?.[1];
    if (item === undefined) break;
    listed.push(unquote(item));
  }
  return listed.filter(Boolean);
}

// One YAML scalar from the text after `key:`: a quoted value is its inside; an unquoted one stops at a ` #` comment; `null` and `~` are empty.
function scalarOf(rest: string): string {
  const quoted = /^(["'])(.*?)\1\s*(?:#.*)?$/.exec(rest.trim());
  if (quoted) return quoted[2].trim();
  const bare = rest.replace(/(^|\s)#.*$/, "").trim();
  return bare === "null" || bare === "~" ? "" : bare;
}

function entryScalar(entry: string[], key: string): string {
  for (const l of entry) {
    const m = new RegExp(`^\\s+${key}:(.*)$`).exec(l);
    if (m) return scalarOf(m[1]);
  }
  return "";
}

const APPROVED_AT = /^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$/;

const SCHEDULE_HEADING = /^  ([A-Za-z0-9_-]+):(?:\s+#.*|\s*)$/;
const BLOCK_END = /^ {0,2}[^ \t#]/;

// Every two-space schedule block in `raw`, stopping each block at the next heading or any non-comment line at indent <= 2.
export function scheduleEntries(raw: string): Array<{ name: string; lines: string[] }> {
  const entries: Array<{ name: string; lines: string[] }> = [];
  let current: { name: string; lines: string[] } | null = null;
  for (const line of raw.split(/\r?\n/)) {
    const header = line.match(SCHEDULE_HEADING);
    if (header) {
      current = { name: header[1], lines: [] };
      entries.push(current);
      continue;
    }
    if (current && BLOCK_END.test(line)) {
      current = null;
      continue;
    }
    if (current) current.lines.push(line);
  }
  return entries;
}

// Every two-space schedule heading name in `raw`, allowing an optional trailing YAML comment.
export function scheduleEntryNames(raw: string): string[] {
  return scheduleEntries(raw).map((entry) => entry.name);
}

// Whether schedule `name` is approved to run on host `hostname`: `enabled: true`, the host is on `hosts:` when the entry has one (case ignored), and the entry names who approved it and when.
// Checked in this order: not-found, host-mismatch, disabled, approval-incomplete. Only `ok` runs, and `disabled` says that it is this host's and switched off.
export function scheduleApproval(raw: string, name: string, hostname?: string): ScheduleApproval {
  const found = scheduleEntries(raw).find((e) => e.name === name);
  if (!found) return { ok: false, reason: "not-found" };
  const entry = found.lines;
  const hosts = scheduleHosts(entry);
  if (!(hosts === null || (hostname !== undefined && hosts.includes(hostname.trim().toLowerCase())))) return { ok: false, reason: "host-mismatch" };
  if (!entry.some((l) => /^\s+enabled:\s*true\s*(?:#.*)?$/.test(l))) return { ok: false, reason: "disabled" };
  if (entryScalar(entry, "approved_by") === "" || !APPROVED_AT.test(entryScalar(entry, "approved_at"))) return { ok: false, reason: "approval-incomplete" };
  return { ok: true, reason: "ok" };
}

// Reads the approvals file and asks for one schedule on this host. No readable file means nothing is approved here.
export function scheduleApprovalNow(name: string): ScheduleApproval {
  try {
    return scheduleApproval(fs.readFileSync(approvalsPath(), "utf8"), name, stewardHostname());
  } catch {
    return { ok: false, reason: "not-found" };
  }
}

// The `skipped-disabled` row's detail, the same words stewards.ts writes.
export function approvalSkipDetail(reason: ApprovalReason, hostname: string): string {
  return reason === "approval-incomplete" ? "approval incomplete: missing approved_by/approved_at" : `not enabled for host ${hostname}`;
}

// The key=value lines of watchdog.env (the file the watchdog reads its switches from). A missing file is empty.
export function readWatchdogEnv(): Record<string, string> {
  const out: Record<string, string> = {};
  try {
    const file = path.join(process.env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config"), "agent-harness", "watchdog.env");
    for (const line of fs.readFileSync(file, "utf8").split("\n")) {
      const m = /^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$/.exec(line);
      if (m) out[m[1]] = scalarOf(m[2]);
    }
  } catch {
    // no file: nothing is set there
  }
  return out;
}

// A kill switch is on (off) only when the process env or watchdog.env says exactly 0. Setting either one is enough, as for the watchdog's own switches.
export function isEnvSwitchOff(name: string): boolean {
  return (process.env[name] ?? "").trim() === "0" || (readWatchdogEnv()[name] ?? "").trim() === "0";
}
