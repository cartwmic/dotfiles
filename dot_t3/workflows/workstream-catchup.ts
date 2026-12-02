// Native T3 workflow: mechanical on-demand workstream catch-up (M4).
// Reads local agent-ops / guard JSONL logs + open PRs and publishes a shartifacts HTML page (zero model calls).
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
      windowHours: Schema.optionalKey(Schema.Number),
    }),
    returns: Schema.Struct({
      url: Schema.String,
      workflowEvents: Schema.Number,
      checkEvents: Schema.Number,
      refusals: Schema.Number,
    }),
  },
  Effect.fn(function* (payload: { windowHours?: number }) {
    const hours = payload.windowHours ?? 24;

    return yield* step(
      "build-and-publish-catchup",
      {
        returns: Schema.Struct({
          url: Schema.String,
          workflowEvents: Schema.Number,
          checkEvents: Schema.Number,
          refusals: Schema.Number,
        }),
      },
      Effect.gen(function* () {
        const since = Date.now() - hours * 3_600_000;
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
<html><head><meta charset="utf-8"><title>Workstream Catch-Up (${hours}h)</title>
<style>body{font-family:system-ui,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;color:#111}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:1rem;margin:1rem 0}
.card{border:1px solid #ddd;border-radius:8px;padding:1rem}
.num{font-size:1.8rem;font-weight:700}</style></head>
<body>
<h1>Workstream Catch-Up (last ${hours}h)</h1>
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
              JSON.stringify({ title: `Workstream Catch-Up (${hours}h)`, kind: "html", content: html }),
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
        };
      }),
    );
  }),
);
