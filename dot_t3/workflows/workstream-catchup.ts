// Native T3 workflow: mechanical on-demand workstream catch-up (M4).
// Reads local agent-ops / guard JSONL logs + open PRs and publishes a shartifacts HTML page (zero model calls).
// Each workstream keeps its own "last read" time in ~/.local/state/agent-ops/catchup-state.json (CATCHUP_STATE_PATH overrides the file). A run covers everything since that time
// (24 hours back on a workstream's first run) and, once the page is published, moves the time forward in a journaled step. `windowHours` looks back a fixed span instead and leaves the saved time alone.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFileSync } from "node:child_process";

const { workflow, step } = T3;

const STATE_DIR = path.join(
  process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"),
  "agent-ops",
);
const GUARD_LOG = path.join(
  process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"),
  "agent-harness",
  "guard.jsonl",
);

const DEFAULT_WORKSTREAM = "default";
const FIRST_RUN_HOURS = 24;

export function catchupStatePath(): string {
  return process.env.CATCHUP_STATE_PATH?.trim() || path.join(STATE_DIR, "catchup-state.json");
}

type CatchupState = Record<string, { lastReadUtc: string }>;

// A missing or unreadable file is an empty state: the next run falls back to 24 hours and writes a fresh file (a corrupt one is kept as <file>.corrupt).
export function readCatchupState(file: string = catchupStatePath()): CatchupState {
  let raw: string;
  try {
    raw = fs.readFileSync(file, "utf8");
  } catch {
    return {};
  }
  try {
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("not an object");
    return parsed as CatchupState;
  } catch {
    try {
      fs.renameSync(file, `${file}.corrupt`);
    } catch {
      // nothing more to do
    }
    return {};
  }
}

// The time to read from: the workstream's saved time when it is a valid time not in the future, else 24 hours before `nowMs`.
export function sinceFor(state: CatchupState, workstream: string, nowMs: number): number {
  const saved = Date.parse(String(state[workstream]?.lastReadUtc ?? ""));
  if (Number.isNaN(saved) || saved > nowMs) return nowMs - FIRST_RUN_HOURS * 3_600_000;
  return saved;
}

// Writes the whole file to a temp name beside it, then renames over it, so a reader never sees half a file. The time only moves forward.
export function saveLastRead(workstream: string, readAtMs: number, file: string = catchupStatePath()): string {
  const state = readCatchupState(file);
  const prev = Date.parse(String(state[workstream]?.lastReadUtc ?? ""));
  // A saved time in the future is as invalid as an unreadable one: keeping it would pin the mark there for good.
  const next = Number.isNaN(prev) || prev > Date.now() ? readAtMs : Math.max(prev, readAtMs);
  const lastReadUtc = new Date(next).toISOString();
  state[workstream] = { lastReadUtc };
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(state, null, 2) + "\n", "utf8");
  fs.renameSync(tmp, file);
  return lastReadUtc;
}

function readRecentJsonl(filePath: string, sinceMs: number): Record<string, unknown>[] {
  if (!fs.existsSync(filePath)) return [];
  const out: Record<string, unknown>[] = [];
  for (const line of fs.readFileSync(filePath, "utf8").split("\n")) {
    if (!line.trim()) continue;
    try {
      const row = JSON.parse(line);
      const ts = Date.parse(String(row.utc || row.ts || ""));
      if (!Number.isNaN(ts) && ts >= sinceMs) out.push(row);
    } catch {
      // skip malformed line
    }
  }
  return out;
}

export function escapeHtml(s: string): string {
  return s
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

workflow(
  "workstream-catchup",
  {
    version: 1,
    payload: Schema.Struct({
      workstream: Schema.optionalKey(Schema.String),
      windowHours: Schema.optionalKey(Schema.Number),
    }),
    returns: Schema.Struct({
      url: Schema.String,
      workflowEvents: Schema.Number,
      checkEvents: Schema.Number,
      refusals: Schema.Number,
      workstream: Schema.String,
      sinceUtc: Schema.String,
      markedRead: Schema.Boolean,
    }),
  },
  Effect.fn(function* (payload: { workstream?: string; windowHours?: number }) {
    const workstream = payload.workstream?.trim() || DEFAULT_WORKSTREAM;
    const fixedWindow = typeof payload.windowHours === "number" && payload.windowHours > 0;

    const built = yield* step(
      "build-and-publish-catchup",
      {
        returns: Schema.Struct({
          url: Schema.String,
          workflowEvents: Schema.Number,
          checkEvents: Schema.Number,
          refusals: Schema.Number,
          sinceUtc: Schema.String,
          readAtMs: Schema.Number,
        }),
      },
      Effect.gen(function* () {
        // readAtMs is taken before anything is read: an event that lands while the page is built is not marked read.
        const readAtMs = Date.now();
        const since = fixedWindow ? readAtMs - (payload.windowHours as number) * 3_600_000 : sinceFor(readCatchupState(), workstream, readAtMs);
        const sinceUtc = new Date(since).toISOString();
        const windowLabel = fixedWindow ? `last ${payload.windowHours}h` : `since ${sinceUtc}`;
        const wfRows = readRecentJsonl(path.join(STATE_DIR, "workflows.jsonl"), since);
        const chkRows = readRecentJsonl(path.join(STATE_DIR, "agent-check.jsonl"), since);
        const guardRows = readRecentJsonl(GUARD_LOG, since).filter((r) => r.action === "refuse");

        let openPrs: Array<{ repository?: { nameWithOwner?: string }; title?: string; url?: string }> = [];
        try {
          const raw = execFileSync(
            "gh",
            ["search", "prs", "--author", "@me", "--state", "open", "--limit", "20", "--json", "repository,title,url"],
            { encoding: "utf8", timeout: 15_000 },
          );
          openPrs = JSON.parse(raw);
        } catch {
          openPrs = [];
        }

        const prItems = openPrs
          .map(
            (p) =>
              `<li><a href="${escapeHtml(p.url || "")}">${escapeHtml(p.repository?.nameWithOwner || "")}: ${escapeHtml(p.title || "")}</a></li>`,
          )
          .join("");

        const html = `<!doctype html>
<html><head><meta charset="utf-8"><title>Workstream Catch-Up: ${escapeHtml(workstream)}</title>
<style>body{font-family:system-ui,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;color:#111}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:1rem;margin:1rem 0}
.card{border:1px solid #ddd;border-radius:8px;padding:1rem}
.num{font-size:1.8rem;font-weight:700}</style></head>
<body>
<h1>Workstream Catch-Up: ${escapeHtml(workstream)} (${escapeHtml(windowLabel)})</h1>
<p>Generated mechanically at ${new Date().toISOString()} (zero model calls).</p>
<div class="grid">
  <div class="card"><div class="num">${wfRows.length}</div><div>Workflow runs</div></div>
  <div class="card"><div class="num">${chkRows.length}</div><div>agent-check runs</div></div>
  <div class="card"><div class="num">${guardRows.length}</div><div>Guard refusals</div></div>
</div>
<h2>Open PRs (${openPrs.length})</h2>
<ul>${prItems || "<li>None</li>"}</ul>
</body></html>`;

        let url = "";
        let outcome = "published";
        try {
          const out = execFileSync(
            "curl",
            [
              "-fsS",
              "-X",
              "POST",
              "https://shartifacts.internal.cartwmic.com/api/artifacts",
              "-H",
              "Content-Type: application/json",
              "-H",
              "X-Thread: workstream-catchup",
              "-d",
              JSON.stringify({ title: `Workstream Catch-Up: ${workstream} (${windowLabel})`, kind: "html", content: html }),
            ],
            { encoding: "utf8", timeout: 15_000 },
          );
          const parsed = JSON.parse(out);
          url = `https://shartifacts.internal.cartwmic.com/view/${parsed.id}`;
        } catch (err) {
          url = "publish-failed";
          outcome = `publish-failed: ${String(err).slice(0, 120)}`;
        }

        fs.mkdirSync(STATE_DIR, { recursive: true });
        fs.appendFileSync(
          path.join(STATE_DIR, "workflows.jsonl"),
          JSON.stringify({
            utc: new Date().toISOString(),
            workflow: "workstream-catchup",
            action: "catchup",
            workstream,
            since: sinceUtc,
            outcome,
            url,
          }) + "\n",
          "utf8",
        );

        return {
          url,
          workflowEvents: wfRows.length,
          checkEvents: chkRows.length,
          refusals: guardRows.length,
          sinceUtc,
          readAtMs,
        };
      }),
    );

    // Marked read only after the page was delivered, and not for a fixed look-back (which would hide events from the next catch-up).
    const delivered = built.url !== "publish-failed";
    let markedRead = false;
    if (delivered && !fixedWindow) {
      const marked = yield* step(
        "mark-read",
        { returns: Schema.Struct({ lastReadUtc: Schema.String }) },
        Effect.gen(function* () {
          return { lastReadUtc: saveLastRead(workstream, built.readAtMs) };
        }),
      );
      markedRead = marked.lastReadUtc !== "";
    }

    return {
      url: built.url,
      workflowEvents: built.workflowEvents,
      checkEvents: built.checkEvents,
      refusals: built.refusals,
      workstream,
      sinceUtc: built.sinceUtc,
      markedRead,
    };
  }),
);
