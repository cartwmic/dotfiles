// Native T3 workflow: vouch (F1.1, dotfiles#1324). Sign-off for a file: fresh readers make the three checks, `vouch` records them against the file's exact
// bytes, and the file passes only when `vouch verify` exits 0. Faster than a serial run, never less trustworthy:
//  - the readers of a round run in parallel (payload `parallel: false` is the one-line way back to one after another);
//  - from round 3 a reader reads only the change since the last fully read version (references/checks.md of the auditing skill already says so);
//    a change of `oneReaderMaxLines` lines or fewer is read by one reader who makes all three checks, a bigger one by three. Which path a round
//    took is logged. A diff-only round still records all three checks, each against the final bytes;
//  - `fast` (payload, default true; `fast: false` is the one-line way back to the schedule and prompts above and below, byte for byte) changes the slow part, the model calls
//    (Phase 4 step 1.1a: readers were 8.5 min median, 10 of 10 runs ended at max-rounds). With fast on:
//      * round 1 is exhaustive: one complete repair list in one pass, and a post-snapshot change of live state is drift, not a repair (the file's `Live state read at:` line is the snapshot);
//      * round 2 reads a diff too (against round 1's copy, so later rounds stay cumulative), and a diff round audits the diff, the failed checks' repair list and the totals the diff touches, not the whole file again;
//      * a check whose reader wrote no verdict in a round is read whole in the next one, never on a diff against a base nobody read for it;
//      * a diff that is big (over 60 changed lines, or over half of a base of 20+ lines) or cannot be made falls back to a full read;
//      * the repairer's brief names only the failed or lacking checks' reports;
//      * one `build-context-r1` step copies the context paths once, and each round gets a line-numbered copy, so no reader re-derives them;
//      * (dotfiles#1324 gate, step 1.2) OPT IN, `split: true` (default off: one live run showed no gain, see below): a full read of a file of 80 lines or more splits `precision` and `facts`
//        into two readers each, by line range, run in parallel with `recall`. Measured once, on the 25 KB smoke document (2026-12-05): facts 7.4 and 9.5 min, recall 7.6, precision 11.2 and 20+
//        (that reader hit the 20 minute agent limit and paused the run), against 13.8 min for the slowest unsplit reader before. The slow reader is the one that opens live evidence, and it stays slow
//        when halved. Each part reader checks the claims on its own lines and may open the rest of the file; code merges the two verdicts into the one
//        verdict file `vouch run` reads, and the check passes only when BOTH parts PASS and wrote a verdict on these bytes. A part with no verdict leaves the check lacking, never passed;
//      * the repairer's brief is surgical: change only the words a repair names, add no new claim or live-state fact, leave the `Live state read at:` line alone
//        (the smoke run's repair added new, wrong live-state claims that the next round then failed).
//    DEVIATION from references/checks.md ("Round 2 ... the three read the whole repaired report again"): that file is unchanged and the profile without this workflow still follows it; `fast: false` restores it.
//    Never weakened by `fast`: `vouch run` is called for every check against the final bytes, and the pass is `vouch verify` exit 0 with the words of a pass at the level asked.
//  - every shell step (`vouch add|run|verify`, the diff, the copies) runs in code. An agent never records a verdict and never says "pass":
//    the pass is `vouch verify` exit 0, and nothing else returns passed:true.
// Readers are fresh Haiku builder-seat agents (`builder_small`, because the scout seat denies Write/Edit and readers write verdict files), and the repairer is a builder-seat agent; both models come from seats/models.json
// (no model id is written here). The file's writer and its repairer are never readers.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import * as crypto from "node:crypto";
import { execFileSync } from "node:child_process";
import { loadSeatModels, modelOf } from "../../.local/share/agent-harness/seats/load-seat-models.ts";
import type { SeatModels } from "../../.local/share/agent-harness/seats/load-seat-models.ts";

const { workflow, step, agent } = T3;

const LOG_PATH = path.join(
  process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"),
  "agent-ops",
  "workflows.jsonl",
);

const LEVEL_CHECKS: Record<string, string[]> = {
  "sign-off": ["recall", "precision", "facts"],
  answer: ["precision"],
};

const CHECK_MEANING: Record<string, string> = {
  recall:
    "did the file miss anything the request and the context required? Take a sample you did not choose, open the evidence yourself, and compare. FAIL if a miss would add or change something the owner acts on.",
  precision:
    "which statements, findings or claims do not stand? For each, open the evidence and read it. A claim fails if it was done, tracked, decided, not yet due, a description and not a promise, or overstated. FAIL if one does not stand.",
  facts:
    "which particulars are wrong? Check every number, name, time, line citation, count and quoted word against its source, and recount by the rule the file states. FAIL if any particular is wrong.",
};

// Used instead of CHECK_MEANING in a diff round (fast only). Keeps the same fail rules, scoped to what changed.
const DIFF_CHECK_MEANING: Record<string, string> = {
  recall:
    "does the change drop, add or move something the owner acts on? Was every item of the previous round's repair list for this check applied? An item left unapplied is a FAIL. Do not re-sample the rest of the file: it was read whole.",
  precision:
    "open the evidence for every statement the diff adds or changes, and for every statement that rests on a number the diff changed. A claim fails if it was done, tracked, decided, not yet due, a description and not a promise, or overstated. FAIL if one does not stand. Confirm each item of the previous round's repair list for this check was applied; an item left unapplied is a FAIL.",
  facts:
    "check every particular in the changed lines against its source (number, name, time, line citation, count, quoted word). Recount over the whole file any total, count or numbered list the change touches. Recheck line citations into this same file below a changed line: an insert or a delete shifts them. FAIL if any particular is wrong. Confirm each item of the previous round's repair list for this check was applied; an item left unapplied is a FAIL.",
};

// Added to every reader brief when fast is on.
const EXHAUSTIVE_RULES =
  "List every repair in one pass, most serious first. Do not stop at the first few: a finding you leave out here is not looked for again. " +
  "Batch your commands (several greps or `gh` calls in one shell call) and write the report tersely.";
const FULL_READ_RULE = "This is the only full read of this file. ";
const SNAPSHOT_POLICY =
  "Snapshot rule. If the file has a `Live state read at:` line, judge every live-state claim (branches, PRs, heads, counts of open things) as of that time. " +
  "A change that happened after that time is drift: put it in your report under a heading \"Drift (not repairs)\" with its own timestamp; it never makes a check fail. " +
  "A check still FAILs when: (facts) a live-state claim was already wrong at the snapshot time; (precision) the file states a live-state claim with no snapshot time and the claim is wrong when you read it; " +
  "(recall or precision) the file misstates the snapshot itself, such as a wrong time or head, or says live state is current when its own text says otherwise.";

const CONTEXT_FILE_CAP = 40_000;
const CONTEXT_TOTAL_CAP = 200_000;
const FULL_FALLBACK_LINES = 60;
const SPLIT_MIN_LINES = 80; // a full read of a file this long splits the checks below into SPLIT_PARTS readers by line range
const SPLIT_CHECKS = ["precision", "facts"]; // recall judges the whole file against the request, so it is never split
const SURGICAL_REPAIR =
  "Surgical repair (this run is fast): change only the words each repair names. Add no new claim, number, name, PR, time or live-state fact that a report does not give you, " +
  "and do not re-read live state to improve the file. A file's `Live state read at:` line stays as it is, and an event after that time is drift: leave it out. " +
  "When a repair says a claim does not stand and gives no replacement words, delete or soften that claim; do not write a new one. " +
  "Do not rewrite, reorder or tidy anything a repair does not name: keep the diff as small as the repairs allow. If two repairs conflict, apply the earlier one and say so in your reply.";

// Why a context path is not copied: a key, a secret file or .git must not be opened; a name that only looks secret may be real evidence.
function refusedContext(p: string): string {
  const parts = p.split(path.sep);
  const b = path.basename(p);
  const lower = b.toLowerCase();
  if (parts.includes(".git")) return "inside .git";
  if (lower.startsWith(".env")) return "an .env file";
  if (lower.endsWith(".pem")) return "a .pem file";
  if (lower.startsWith("id_")) return "an id_ key file";
  if (/token|secret|password/.test(lower)) return "a name with token, secret or password";
  return "";
}

// The failed and the lacking checks of a `vouch verify` that did not pass: "  failed: X (command exited N)" and "  lacking: X".
function parseVerify(out: string): { failed: string[]; lacking: string[] } {
  const failed: string[] = [];
  const lacking: string[] = [];
  for (const line of out.split("\n")) {
    const m = /^\s+(failed|lacking): (\w+)/.exec(line);
    if (m) (m[1] === "failed" ? failed : lacking).push(m[2]);
  }
  return { failed, lacking };
}

function vouchBin(): string {
  return process.env.VOUCH_BIN || path.join(os.homedir(), ".local/bin/vouch");
}

function defaultVerdictScript(): string {
  return path.join(
    os.homedir(),
    ".local/share/agent-harness/canonical/skills/auditing-dropped-asks/scripts/check_verdict.py",
  );
}

function appendLog(runName: string, stage: string, outcome: string, durationMs?: number, extra?: Record<string, unknown>): void {
  fs.mkdirSync(path.dirname(LOG_PATH), { recursive: true });
  const row: Record<string, unknown> = { utc: new Date().toISOString(), workflow: "vouch", run: runName, stage, outcome };
  if (typeof durationMs === "number") {
    row.duration_ms = Math.max(0, Math.round(durationMs));
  }
  fs.appendFileSync(LOG_PATH, JSON.stringify({ ...row, ...(extra || {}) }) + "\n", "utf8");
}

function slugify(name: string): string {
  return name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40) || "run";
}

function sh(cmd: string, args: string[]): { code: number; out: string } {
  try {
    const out = execFileSync(cmd, args, { encoding: "utf8", timeout: 180_000, stdio: ["ignore", "pipe", "pipe"] });
    return { code: 0, out: String(out) };
  } catch (err) {
    const e = err as { status?: number | null; stdout?: unknown; stderr?: unknown };
    return { code: typeof e.status === "number" ? e.status : 127, out: String(e.stdout ?? "") + String(e.stderr ?? "") };
  }
}

function sha256(file: string): string {
  return crypto.createHash("sha256").update(fs.readFileSync(file)).digest("hex");
}

// Added and removed lines of a unified diff, headers not counted.
function changedLines(diff: string): number {
  return diff.split("\n").filter((l) => (l.startsWith("+") && !l.startsWith("+++")) || (l.startsWith("-") && !l.startsWith("---"))).length;
}

function readerName(slug: string, round: number, tag: string): string {
  return `vouch-reader-${slug}-r${round}-${tag}`;
}

const PART_IDS = ["a", "b"];

// The verdict file of a check, or of one part of a split check (`VERDICT-facts-a-<file>.md`). The merged file keeps the unsplit name, so `vouch run` reads one path either way.
function verdictPath(roundDir: string, base: string, check: string, part?: string): string {
  return path.join(roundDir, part ? `VERDICT-${check}-${part}-${base}.md` : `VERDICT-${check}-${base}.md`);
}

// The reports a check's readers wrote this round: one, or one per part.
function reportPaths(roundDir: string, check: string, round: number): string[] {
  return [`${check}-r${round}.md`, ...PART_IDS.map((p) => `${check}-${p}-r${round}.md`)].map((n) => path.join(roundDir, "checks", n)).filter((f) => fs.existsSync(f));
}

// Splits the lines 1..n into PART_IDS.length contiguous ranges.
function lineRanges(n: number): { part: string; from: number; to: number }[] {
  const size = Math.ceil(n / PART_IDS.length);
  return PART_IDS.map((part, i) => ({ part, from: i * size + 1, to: Math.min(n, (i + 1) * size) })).filter((r) => r.from <= r.to);
}

function verdictHead(text: string): Record<string, string> {
  const head: Record<string, string> = {};
  for (const line of text.split("\n").slice(0, 12)) {
    const m = /^(check|file-sha256|reader|verdict):\s*(\S.*?)\s*$/.exec(line);
    if (m && !(m[1] in head)) head[m[1]] = m[2];
  }
  return head;
}

// Merges the part verdicts of one split check into the one verdict file `vouch run` reads. It PASSes only when every part exists, names the check, a reader other than the
// writer, these exact bytes, and PASS. Any other part leaves a FAIL in the merged file, and a missing part writes no file at all (the check is then lacking, never passed).
// Returns "" when no merged file was written, else the merged verdict.
function mergeParts(roundDir: string, base: string, check: string, parts: string[], fileSha: string, writer: string): string {
  const texts: string[] = [];
  for (const part of parts) {
    const f = verdictPath(roundDir, base, check, part);
    if (!fs.existsSync(f)) return "";
    texts.push(fs.readFileSync(f, "utf8"));
  }
  const heads = texts.map(verdictHead);
  const problems: string[] = [];
  heads.forEach((h, i) => {
    const who = `part ${parts[i]}`;
    if (h.check !== check) problems.push(`${who} is for check ${JSON.stringify(h.check)}`);
    else if (h["file-sha256"] !== fileSha) problems.push(`${who} read other bytes`);
    else if (!h.reader || h.reader.trim().toLowerCase() === writer.trim().toLowerCase()) problems.push(`${who} names no reader or the file's writer`);
    else if (h.verdict !== "PASS") problems.push(`${who} says ${h.verdict ?? "nothing"}`);
  });
  const verdict = problems.length === 0 ? "PASS" : "FAIL";
  const wrong = heads.find((h) => h["file-sha256"] !== fileSha);
  const readers = heads.map((h) => h.reader || "unnamed").join(" + ");
  const body = texts.map((t, i) => `--- part ${parts[i]} ---\n${t.split("\n").slice(4).join("\n").trim()}`).join("\n\n");
  fs.writeFileSync(
    verdictPath(roundDir, base, check),
    `check: ${check}\nfile-sha256: ${wrong ? wrong["file-sha256"] ?? "missing" : fileSha}\nreader: ${readers}\nverdict: ${verdict}\n\n` +
      `Merged by the workflow from ${parts.length} part readers (${problems.length ? problems.join("; ") : "every part PASS"}).\n\n${body}\n`,
    "utf8",
  );
  return verdict;
}

function markStageStart(stepName: string) {
  return step(
    stepName,
    { returns: Schema.Struct({ startedAtMs: Schema.Number }) },
    Effect.gen(function* () {
      return { startedAtMs: Date.now() };
    }),
  );
}

workflow(
  "vouch",
  {
    version: 1,
    payload: Schema.Struct({
      name: Schema.String,
      file: Schema.String,
      writer: Schema.String,
      project: Schema.String,
      projectPath: Schema.optionalKey(Schema.String),
      bar: Schema.Literals(["personal", "shared"]),
      level: Schema.optionalKey(Schema.Literals(["sign-off", "answer"])),
      maxRounds: Schema.optionalKey(Schema.Number),
      outDir: Schema.optionalKey(Schema.String),
      contextPaths: Schema.optionalKey(Schema.String),
      instructions: Schema.optionalKey(Schema.String),
      oneReaderMaxLines: Schema.optionalKey(Schema.Number),
      parallel: Schema.optionalKey(Schema.Boolean),
      fast: Schema.optionalKey(Schema.Boolean),
      split: Schema.optionalKey(Schema.Boolean),
      verdictScript: Schema.optionalKey(Schema.String),
    }),
    returns: Schema.Struct({
      name: Schema.String,
      file: Schema.String,
      outcome: Schema.String,
      passed: Schema.Boolean,
      rounds: Schema.Number,
      verifyExit: Schema.Number,
      summary: Schema.String,
    }),
  },
  Effect.fn(function* (payload: {
    name: string;
    file: string;
    writer: string;
    project: string;
    projectPath?: string;
    bar: "personal" | "shared";
    level?: "sign-off" | "answer";
    maxRounds?: number;
    outDir?: string;
    contextPaths?: string;
    instructions?: string;
    oneReaderMaxLines?: number;
    parallel?: boolean;
    fast?: boolean;
    split?: boolean;
    verdictScript?: string;
  }) {
    const level = payload.level || "sign-off";
    const fast = payload.fast !== false; // `fast: false` is the way back to the schedule and the prompts that checks.md describes
    const slug = slugify(payload.name);
    const maxRounds = Math.min(8, Math.max(1, Math.floor(payload.maxRounds ?? 4)));
    const oneReaderMaxLines = Math.max(0, Math.min(10, payload.oneReaderMaxLines ?? 10)); // "a handful of lines" (checks.md), about 10: a caller may tighten it, never loosen it
    const file = path.resolve(payload.file);
    const base = path.basename(file);
    const outDir = path.resolve(payload.outDir || path.join(path.dirname(file), "vouch-out"));
    const verdictScript = payload.verdictScript || defaultVerdictScript();
    const checksForLevel = LEVEL_CHECKS[level] || LEVEL_CHECKS["sign-off"];
    const contextBlock = payload.contextPaths?.trim() ? `\nContext and evidence to open yourself (one path per line):\n${payload.contextPaths.trim()}\n` : "";
    const instructionBlock = payload.instructions?.trim() ? `\nWhat the owner asked for, and what the file must do:\n${payload.instructions.trim()}\n` : "";
    const runStart = yield* markStageStart("mark-run-start");

    // 1. Refuse what cannot be vouched, then record the file's bytes (code, never an agent).
    // The seat models are read here, in the same journaled step; a missing or invalid seats/models.json refuses the run before anything is recorded.
    const start = yield* step(
      "vouch-start",
      { returns: Schema.Struct({ ok: Schema.Boolean, outcome: Schema.String, detail: Schema.String, seatsJson: Schema.String }) },
      Effect.gen(function* () {
        const t0 = Date.now();
        const fail = (outcome: string, detail: string) => {
          appendLog(payload.name, "start", outcome, Date.now() - t0, { level, file: base, fast });
          appendLog(payload.name, "end", outcome, Date.now() - runStart.startedAtMs, { rounds: 0, verify_exit: -1, passed: false, level, file: base, fast });
          return { ok: false, outcome, detail, seatsJson: "" };
        };
        let seatsJson = "";
        try {
          seatsJson = JSON.stringify(loadSeatModels());
        } catch (err) {
          return fail("refused-no-seat-models", String((err as Error).message ?? err).slice(0, 240));
        }
        if (!LEVEL_CHECKS[level]) return fail("refused-level", `level ${level} cannot be vouched here`);
        const writer = payload.writer.trim();
        if (!writer) return fail("refused-no-writer", "name the file's writer");
        const lower = writer.toLowerCase();
        if (lower.startsWith("vouch-reader-") || lower.startsWith("vouch-repair-")) {
          return fail("refused-writer-is-reader", `the writer ${writer} has the name of a reader or repairer this workflow makes`);
        }
        if (!fs.existsSync(file) || !fs.statSync(file).isFile()) return fail("refused-no-file", `not a file: ${file}`);
        fs.mkdirSync(outDir, { recursive: true });
        const added = sh(vouchBin(), ["add", file, "--by", writer, "--level", level]);
        if (added.code !== 0) return fail("add-failed", added.out.slice(0, 300));
        // `vouch add` records a level once: bytes already recorded at a lighter level (or lowered) stay there, and would pass there.
        if (!added.out.includes(` at level ${level} (`)) {
          return fail("refused-level-mismatch", `these bytes are already recorded at another level than ${level}: ${added.out.trim().slice(0, 200)}`);
        }
        appendLog(payload.name, "start", "recorded", Date.now() - t0, { level, file: base, parallel: payload.parallel !== false, max_rounds: maxRounds, fast });
        return { ok: true, outcome: "recorded", detail: added.out.trim().slice(0, 200), seatsJson };
      }),
    );
    if (!start.ok) {
      return { name: payload.name, file, outcome: start.outcome, passed: false, rounds: 0, verifyExit: -1, summary: start.detail };
    }
    const seats = JSON.parse(start.seatsJson) as SeatModels;

    // 1b. (fast) Copy the named context once, so no reader re-opens and re-derives it. Journaled, so a replay does not copy again.
    let manifestPath = "";
    if (fast) {
      const ctx = yield* step(
        "build-context-r1",
        { returns: Schema.Struct({ manifestPath: Schema.String, copied: Schema.Number, refused: Schema.Number }) },
        Effect.gen(function* () {
          const dir = path.join(outDir, "context");
          fs.rmSync(dir, { recursive: true, force: true });
          fs.mkdirSync(dir, { recursive: true });
          const lines: string[] = [];
          let total = 0;
          let copied = 0;
          let refused = 0;
          const wanted = (payload.contextPaths || "").split("\n").map((l) => l.trim().replace(/^[-*]\s+/, "")).filter(Boolean);
          wanted.forEach((raw, i) => {
            const home = (p: string) => (p.startsWith("~/") ? path.join(os.homedir(), p.slice(2)) : p);
            let src = home(raw);
            if (!fs.existsSync(src)) src = home(raw.split(/\s+/)[0]); // a path with a note after it
            const why = refusedContext(src);
            if (why) {
              refused += 1;
              lines.push(
                /token|secret|password/.test(why)
                  ? `- ${raw}: NOT COPIED (${why}); it may be real evidence, so open the original only if you need it, and never print a secret.`
                  : `- ${raw}: NOT COPIED (${why}); do not open it.`,
              );
            } else if (!fs.existsSync(src)) {
              lines.push(`- ${raw}: NOT FOUND when the context was copied.`);
            } else if (!fs.statSync(src).isFile()) {
              lines.push(`- ${src}: a directory, not copied; list and open what you need.`);
            } else if (total >= CONTEXT_TOTAL_CAP) {
              lines.push(`- ${src}: NOT COPIED (the context copy reached ${CONTEXT_TOTAL_CAP} bytes); open it yourself.`);
            } else {
              let data = fs.readFileSync(src);
              let note = "";
              if (data.length > CONTEXT_FILE_CAP || total + data.length > CONTEXT_TOTAL_CAP) {
                const keep = Math.min(CONTEXT_FILE_CAP, CONTEXT_TOTAL_CAP - total);
                note = ` TRUNCATED at ${keep} of ${data.length} bytes; open the original for the rest.`;
                data = Buffer.concat([data.subarray(0, keep), Buffer.from("\n[TRUNCATED]\n")]);
              }
              const dest = path.join(dir, `${String(i + 1).padStart(2, "0")}-${path.basename(src)}`);
              fs.writeFileSync(dest, data);
              total += data.length;
              copied += 1;
              lines.push(`- ${src} -> ${dest}${note}`);
            }
          });
          const mp = path.join(dir, "MANIFEST.md");
          fs.writeFileSync(mp, `# Context copied once for every reader of this run\n\nA copy is a snapshot taken before round 1; the original path is named so you can open it when live state matters.\n\n${lines.join("\n") || "(no context paths were named)"}\n`, "utf8");
          return { manifestPath: mp, copied, refused };
        }),
      );
      manifestPath = ctx.manifestPath;
    }

    let round = 1;
    let fullBase = ""; // the last version every reader of its round read whole
    let prevReports: string[] = []; // the reports of the checks that failed or lacked a verdict in the round before, for a diff round to confirm applied
    let prevLacking: string[] = []; // the checks that wrote no verdict in the round before: nobody read the file for them, so a diff round gives each a full read
    let lastSha = "";
    let finalVerify = -1;
    let outcome = "max-rounds";
    let lastNote = "";
    while (round <= maxRounds) {
      const rd = round;
      const roundMark = yield* markStageStart(`mark-r${rd}-start`);

      // 2. Archive this version in OUT/rN/ and decide who reads what.
      const prep = yield* step(
        `prepare-r${rd}`,
        {
          returns: Schema.Struct({
            sha: Schema.String,
            path: Schema.String,
            roundDir: Schema.String,
            diffPath: Schema.String,
            changed: Schema.Number,
            numberedPath: Schema.String,
            readersJson: Schema.String,
          }),
        },
        Effect.gen(function* () {
          const roundDir = path.join(outDir, `r${rd}`);
          fs.mkdirSync(path.join(roundDir, "checks"), { recursive: true });
          // Clear any stale verdict or report files from a prior run in a reused outDir so readers must produce fresh files.
          for (const c of checksForLevel) {
            fs.rmSync(verdictPath(roundDir, base, c), { force: true });
            fs.rmSync(path.join(roundDir, "checks", `${c}-r${rd}.md`), { force: true });
            for (const part of PART_IDS) {
              fs.rmSync(verdictPath(roundDir, base, c, part), { force: true });
              fs.rmSync(path.join(roundDir, "checks", `${c}-${part}-r${rd}.md`), { force: true });
            }
          }
          fs.copyFileSync(file, path.join(roundDir, base));
          const sha = sha256(file);
          let readPath = "full";
          let diffPath = "";
          let changed = 0;
          let numberedPath = "";
          if (fast) {
            numberedPath = path.join(roundDir, `${base}.numbered`);
            const numbered = fs.readFileSync(file, "utf8").split("\n").map((l, i) => `${String(i + 1).padStart(5)}\t${l}`).join("\n");
            fs.writeFileSync(numberedPath, numbered, "utf8");
          }
          if (rd >= (fast ? 2 : 3) && fullBase) {
            const d = sh("diff", ["-u", fullBase, file]); // exit 0 = identical, 1 = differ, >=2 = error
            const isBinary = /^Binary files .* differ$/m.test(d.out);
            if ((d.code === 0 || d.code === 1) && !isBinary) {
              diffPath = path.join(roundDir, "CHANGE.diff");
              fs.writeFileSync(diffPath, d.out, "utf8");
              changed = changedLines(d.out);
              readPath = changed <= oneReaderMaxLines || checksForLevel.length === 1 ? "diff-one" : "diff-three";
              if (fast) {
                // a change this big is not a diff to audit: read the whole file again, and the new full copy becomes the base
                const baseLines = fs.readFileSync(fullBase, "utf8").split("\n").length;
                if (changed > FULL_FALLBACK_LINES || (baseLines >= 20 && changed > baseLines / 2)) {
                  readPath = "full";
                  diffPath = "";
                }
              }
            }
          }
          // A check that wrote no verdict last round was never read for: it must not take a diff on trust of a base nobody read for it, so it reads the whole file (a reader of its own).
          const fullChecks = fast && readPath !== "full" ? checksForLevel.filter((c) => prevLacking.includes(c)) : [];
          type Reader = { tag: string; name: string; checks: string[]; full: boolean; part?: string; from?: number; to?: number; total?: number };
          // (fast, `split` not false) a full read of a long file: precision and facts are each read by one reader per line range, in parallel, so no reader holds all the claims
          const totalLines = fast && payload.split === true ? fs.readFileSync(file, "utf8").replace(/\n$/, "").split("\n").length : 0;
          const readers: Reader[] =
            readPath === "diff-one" && checksForLevel.length > 1 && fullChecks.length === 0
              ? [{ tag: "all", name: readerName(slug, rd, "all"), checks: checksForLevel, full: false }]
              : checksForLevel.flatMap((c): Reader[] => {
                  const full = readPath === "full" || fullChecks.includes(c);
                  if (full && totalLines >= SPLIT_MIN_LINES && SPLIT_CHECKS.includes(c)) {
                    return lineRanges(totalLines).map((r) => ({ tag: `${c}-${r.part}`, name: readerName(slug, rd, `${c}-${r.part}`), checks: [c], full, part: r.part, from: r.from, to: r.to, total: totalLines }));
                  }
                  return [{ tag: c, name: readerName(slug, rd, c), checks: [c], full }];
                });
          return { sha, path: readPath, roundDir, diffPath, changed, numberedPath, readersJson: JSON.stringify(readers) };
        }),
      );
      type ReaderPlan = { tag: string; name: string; checks: string[]; full: boolean; part?: string; from?: number; to?: number; total?: number };
      const readers = JSON.parse(prep.readersJson) as ReaderPlan[];
      // State lives outside the steps, set from what they returned, so a replay that skips a step body still has it.
      if (prep.path === "full") fullBase = path.join(prep.roundDir, base);
      lastSha = prep.sha;

      // 3. The readers: fresh Haiku builder-seat agents (`builder_small`), in parallel when `parallel` is not false.
      const readEffect = (r: ReaderPlan) =>
        Effect.gen(function* () {
          const t0 = yield* markStageStart(`mark-r${rd}-${r.tag}-start`);
          const isDiff = prep.path !== "full" && !r.full; // a reader whose check lacked a verdict last round reads the whole file even in a diff round
          const partScope = r.part
            ? ` You hold lines ${r.from} to ${r.to} of ${r.total} (the numbered copy gives the line numbers); another reader holds the rest. Judge only the statements, claims and particulars on your lines, ` +
              `but read the whole file for context and open any line that a claim of yours cites or depends on. A total, count or numbered list is yours when the line that states it is in your range. ` +
              `Your verdict covers your lines only; the workflow merges it with the other reader's, and the check passes only when both pass.`
            : "";
          const scope =
            !isDiff
              ? `Read the whole file.${partScope}`
              : `Read only the change: ${prep.diffPath} is the diff (${prep.changed} changed lines) between the last version every reader read whole (${fullBase}) and the file now, ` +
                `plus the rows and files that change touches. The rest of the file was read whole by earlier readers.`;
          const meaning = (c: string) => (fast && isDiff ? DIFF_CHECK_MEANING[c] : CHECK_MEANING[c]);
          const perCheck = r.checks
            .map(
              (c) =>
                `- ${c}: ${meaning(c)}\n  Report: ${path.join(prep.roundDir, "checks", r.part ? `${c}-${r.part}-r${rd}.md` : `${c}-r${rd}.md`)} (what you did, then "Repairs": a numbered list, most serious first, each with the exact words to change and the evidence)\n` +
                `  Verdict file for ${c}: ${verdictPath(prep.roundDir, base, c, r.part)}`,
            )
            .join("\n");
          const prevBlock =
            fast && isDiff && prevReports.length
              ? `\nThe previous round's repair list for the checks that failed or lacked a verdict is in these reports (confirm each item was applied):\n${prevReports.join("\n")}\n`
              : "";
          const fastBlock = fast
            ? `\n${prep.path === "full" ? FULL_READ_RULE : ""}${EXHAUSTIVE_RULES}\n${SNAPSHOT_POLICY}\n` +
              `Shared context, already copied for you: ${manifestPath} (read the manifest first; do not re-open what it already holds). ` +
              `A line-numbered copy of the file is ${prep.numberedPath}: use it for line numbers and do not run \`nl\` or \`sed\` on the report.\n`
            : "";
          yield* agent(`read-r${rd}-${r.tag}`, {
            project: payload.project,
            model: modelOf(seats.builder_small),
            title: `Vouch r${rd} ${r.tag}: ${payload.name}`,
            brief:
              `Seat: Builder (small) — ${seats.builder_small.label}\nBar: ${payload.project} = ${payload.bar}\n\n` +
              `You are a fresh vouch reader. You wrote none of the file and have seen none of its work.\n` +
              `Your reader name is: ${r.name}\n` +
              `File to check: ${file}\n` +
              `Version archived for this round: ${path.join(prep.roundDir, base)}\n` +
              `Round ${rd} of at most ${maxRounds}. ${scope}\n\n` +
              `Your check${r.checks.length > 1 ? "s" : ""}:\n${perCheck}\n` +
              prevBlock +
              contextBlock +
              instructionBlock +
              fastBlock +
              `\nRules: change nothing except your own report and verdict files above. Run \`sha256sum ${file}\` before you start and again at the end; if they differ, stop and say so. ` +
              `Each verdict file starts with exactly these four lines and nothing above them:\n` +
              `check: <the check name>\nfile-sha256: <the sha256sum of ${file} as you read it>\nreader: ${r.name}\nverdict: PASS or FAIL\n` +
              `then one paragraph of reason. PASS means the file can go to the owner as it is for this check: no repair would change a count, a verdict, a fact or what the owner would do. ` +
              `A FAIL with a clear repair list is a good result; do not pass a file to be kind. You do not record anything: the workflow does, and the file passes only when \`vouch verify\` does.`,
            timeout: "20 minutes",
          });
          const done = yield* step(
            `log-r${rd}-${r.tag}`,
            { returns: Schema.Struct({ ms: Schema.Number }) },
            Effect.gen(function* () {
              const ms = Date.now() - t0.startedAtMs;
              appendLog(payload.name, "reader", "done", ms, { round: rd, reader: r.name, checks: r.checks, path: prep.path });
              return { ms };
            }),
          );
          return done.ms;
        });

      const wantParallel = payload.parallel !== false && readers.length > 1 && typeof Effect.all === "function";
      let readerMs: number[] = [];
      if (wantParallel) {
        readerMs = (yield* Effect.all(readers.map((r) => readEffect(r)), { concurrency: "unbounded" })) as number[];
      } else {
        for (const r of readers) {
          readerMs.push(yield* readEffect(r));
        }
      }

      // 4. Record each check against these bytes with `vouch run` (code); then ask `vouch verify`.
      const rec = yield* step(
        `record-r${rd}`,
        {
          returns: Schema.Struct({
            verdicts: Schema.Number,
            verifyExit: Schema.Number,
            atLevel: Schema.Boolean,
            detail: Schema.String,
            failedJson: Schema.String,
            lackingJson: Schema.String,
          }),
        },
        Effect.gen(function* () {
          // One run of `vouch run` per check: a split check's part verdicts are merged first (in code), then recorded once under the check's own reader name.
          const runs: { c: string; by: string }[] = [];
          for (const r of readers) {
            if (r.part) {
              const c = r.checks[0];
              if (!runs.some((x) => x.c === c)) {
                mergeParts(prep.roundDir, base, c, readers.filter((x) => x.part && x.checks[0] === c).map((x) => x.part as string), prep.sha, payload.writer);
                runs.push({ c, by: readerName(slug, rd, c) });
              }
            } else {
              for (const c of r.checks) runs.push({ c, by: r.name });
            }
          }
          let verdicts = 0;
          for (const { c } of runs) {
            if (fs.existsSync(verdictPath(prep.roundDir, base, c))) verdicts += 1;
          }
          if (verdicts === 0) {
            return { verdicts: 0, verifyExit: -1, atLevel: false, detail: "no reader wrote a verdict file", failedJson: "[]", lackingJson: JSON.stringify(checksForLevel) };
          }
          // `vouch run` exits 0 whenever the check ran, pass or fail (it exits non-zero only when it refused to run). The result is in its words, so parse those.
          // A check with no verdict file is not run: it is lacking, and nothing can pass for it.
          const failedRun: string[] = [];
          const lackingRun: string[] = [];
          for (const { c, by } of runs) {
            const verdictFile = verdictPath(prep.roundDir, base, c);
            if (!fs.existsSync(verdictFile)) {
              lackingRun.push(c);
              continue;
            }
            const ran = sh(vouchBin(), [
              "run", c, file, "--by", by, "--",
              "python3", "-I", verdictScript, c, "{file}", verdictFile, "--writer", payload.writer.trim(),
            ]);
            const said = new RegExp(`: ${c} (passed|failed) \\(command exited (\\d+)`).exec(ran.out);
            if (ran.code !== 0 || !said || said[1] !== "passed") failedRun.push(c);
          }
          const v = sh(vouchBin(), ["verify", file]);
          const seen = parseVerify(v.out); // the same records the pass is decided on
          const failedAll = Array.from(new Set([...failedRun, ...seen.failed]));
          const lackingAll = Array.from(new Set([...lackingRun, ...seen.lacking])).filter((c) => !failedAll.includes(c));
          // A pass is exit 0 AND the words of a pass at the level asked for: "let out at a lowered level" is exit 0 too, and is not a sign-off.
          const atLevel = v.code === 0 && v.out.trim() === `${file}: passed at level ${level}`;
          return { verdicts, verifyExit: v.code, atLevel, detail: v.out.trim().slice(0, 400), failedJson: JSON.stringify(atLevel ? [] : failedAll), lackingJson: JSON.stringify(atLevel ? [] : lackingAll) };
        }),
      );

      yield* step(
        `log-r${rd}-round`,
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          const wall = Date.now() - roundMark.startedAtMs;
          let driftNoted = 0; // headings "Drift (not repairs)" in this round's reports: drift is never silently dropped
          for (const c of checksForLevel) {
            for (const report of reportPaths(prep.roundDir, c, rd)) {
              try {
                driftNoted += (fs.readFileSync(report, "utf8").match(/^#+\s*Drift \(not repairs\)/gim) || []).length;
              } catch {
                // no report: nothing to count
              }
            }
          }
          const summed = readerMs.reduce((a, b) => a + b, 0);
          appendLog(payload.name, "round", rec.atLevel ? "pass" : "not-passed", wall, {
            round: rd,
            path: prep.path,
            fast,
            drift_noted: driftNoted,
            readers: readers.length,
            split_parts: readers.filter((r) => r.part).length,
            parallel: wantParallel,
            summed_reader_ms: summed,
            speedup: wall > 0 && summed > 0 ? Math.round((summed / wall) * 100) / 100 : null,
            changed_lines: prep.changed,
            full_read_checks: readers.filter((r) => r.full && prep.path !== "full").flatMap((r) => r.checks),
            verify_exit: rec.verifyExit,
            at_level: rec.atLevel,
            verdicts: rec.verdicts,
          });
          return { ok: true };
        }),
      );

      finalVerify = rec.verifyExit;
      lastNote = rec.detail;
      if (rec.verdicts === 0) {
        outcome = "no-verdicts";
        break;
      }
      if (rec.verifyExit === 0 && !rec.atLevel) {
        outcome = "verify-wrong-level";
        break;
      }
      if (rec.atLevel) {
        outcome = "passed";
        break;
      }
      if (rd >= maxRounds) {
        outcome = "max-rounds";
        break;
      }

      // 5. Repair by an agent that is neither the writer nor a reader; then record the new bytes in code.
      const repairName = `vouch-repair-${slug}-r${rd}`;
      const repairMark = yield* markStageStart(`mark-r${rd}-repair-start`);
      const failedChecks = JSON.parse(rec.failedJson) as string[];
      const lackingChecks = JSON.parse(rec.lackingJson) as string[];
      const reportsOf = (c: string) => reportPaths(prep.roundDir, c, rd);
      const listed = (fast ? [...failedChecks, ...lackingChecks] : []).map((c) =>
        failedChecks.includes(c)
          ? reportsOf(c).length
            ? `- ${c} failed: apply the "Repairs" list of ${reportsOf(c).join(" and ")}`
            : `- ${c} failed and its reader left no report: read ${verdictPath(prep.roundDir, base, c)} and fix what it says`
          : reportsOf(c).length
            ? `- ${c} has no verdict: apply the "Repairs" list of ${reportsOf(c).join(" and ")}`
            : `- ${c} has no verdict and no report: nothing to apply for it`,
      );
      prevReports = fast ? [...failedChecks, ...lackingChecks].flatMap(reportsOf) : [];
      prevLacking = fast ? lackingChecks : [];
      const repairInput = fast && listed.length
        ? `File: ${file}\nOnly these checks need a repair (each report ends with a numbered "Repairs" list, most serious first); the other checks passed and need nothing:\n${listed.join("\n")}\nWhere it stands: ${rec.detail}\n\n`
        : `File: ${file}\nRound ${rd} reports (each ends with a numbered "Repairs" list, most serious first): ${path.join(prep.roundDir, "checks")}\n` +
          `Verdict files for the round: ${prep.roundDir}\nWhere it stands: ${rec.detail}\n\n`;
      yield* agent(`repair-r${rd}`, {
        project: payload.project,
        model: modelOf(seats.builder),
        title: `Vouch repair r${rd}: ${payload.name}`,
        brief:
          `Seat: Builder — ${seats.builder.label}\nBar: ${payload.project} = ${payload.bar}\n\n` +
          `You repair a file that did not pass its vouch checks. Your name is: ${repairName}. You are not its writer and not a reader.\n` +
          repairInput +
          `Apply the repairs of every check that failed or is lacking, to ${file} in place, and nothing else. Name which finding each change fixes in your reply. ` +
          `Do not write verdict files or run vouch: the workflow records the new bytes and fresh readers check them.` +
          (fast ? `\n\n${SURGICAL_REPAIR}` : "") +
          contextBlock,
        timeout: "20 minutes",
      });
      const repaired = yield* step(
        `after-repair-r${rd}`,
        { returns: Schema.Struct({ changed: Schema.Boolean, detail: Schema.String }) },
        Effect.gen(function* () {
          const t0 = Date.now();
          if (sha256(file) === lastSha) {
            appendLog(payload.name, "repair", "no-change", Date.now() - repairMark.startedAtMs, { round: rd });
            return { changed: false, detail: "the repair left the bytes as they were" };
          }
          const added = sh(vouchBin(), ["add", file, "--by", repairName, "--level", level]);
          const atLevel = added.code === 0 && added.out.includes(` at level ${level} (`);
          appendLog(payload.name, "repair", atLevel ? "recorded" : "add-failed", Date.now() - repairMark.startedAtMs, { round: rd, record_ms: Date.now() - t0 });
          return { changed: atLevel, detail: added.out.trim().slice(0, 200) };
        }),
      );
      if (!repaired.changed) {
        outcome = "repair-failed";
        lastNote = repaired.detail;
        break;
      }
      round += 1;
    }

    const rounds = Math.min(round, maxRounds);
    const passed = outcome === "passed" && finalVerify === 0; // the only way to true: `vouch verify` exited 0 with the words of a pass at the level asked for
    yield* step(
      `finish-r${rounds}`,
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        // `fp` is the file's sha256 as it stands now, cut to 12 hex digits as vouch.jsonl cuts it: the key that joins this row to the `verify` row of the same bytes.
        const fp = fs.existsSync(file) ? sha256(file).slice(0, 12) : undefined;
        appendLog(payload.name, "end", outcome, Date.now() - runStart.startedAtMs, { rounds, verify_exit: finalVerify, passed, level, file: base, fast, ...(fp ? { fp } : {}) });
        return { ok: true };
      }),
    );
    return {
      name: payload.name,
      file,
      outcome: passed ? "passed" : outcome === "passed" ? "verify-not-zero" : outcome,
      passed,
      rounds,
      verifyExit: finalVerify,
      summary: passed ? `vouch verify passed at level ${level} in ${rounds} round(s)` : lastNote.slice(0, 300),
    };
  }),
);
