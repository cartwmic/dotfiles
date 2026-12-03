// Native T3 workflow: vouch (F1.1, dotfiles#1324). Sign-off for a file: fresh readers make the three checks, `vouch` records them against the file's exact
// bytes, and the file passes only when `vouch verify` exits 0. Faster than a serial run, never less trustworthy:
//  - the readers of a round run in parallel (payload `parallel: false` is the one-line way back to one after another);
//  - from round 3 a reader reads only the change since the last fully read version (references/checks.md of the auditing skill already says so);
//    a change of `oneReaderMaxLines` lines or fewer is read by one reader who makes all three checks, a bigger one by three. Which path a round
//    took is logged. A diff-only round still records all three checks, each against the final bytes;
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
    verdictScript?: string;
  }) {
    const level = payload.level || "sign-off";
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
          appendLog(payload.name, "start", outcome, Date.now() - t0, { level, file: base });
          appendLog(payload.name, "end", outcome, Date.now() - runStart.startedAtMs, { rounds: 0, verify_exit: -1, passed: false, level, file: base });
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
        appendLog(payload.name, "start", "recorded", Date.now() - t0, { level, file: base, parallel: payload.parallel !== false, max_rounds: maxRounds });
        return { ok: true, outcome: "recorded", detail: added.out.trim().slice(0, 200), seatsJson };
      }),
    );
    if (!start.ok) {
      return { name: payload.name, file, outcome: start.outcome, passed: false, rounds: 0, verifyExit: -1, summary: start.detail };
    }
    const seats = JSON.parse(start.seatsJson) as SeatModels;

    let round = 1;
    let fullBase = ""; // the last version every reader of its round read whole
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
            readersJson: Schema.String,
          }),
        },
        Effect.gen(function* () {
          const roundDir = path.join(outDir, `r${rd}`);
          fs.mkdirSync(path.join(roundDir, "checks"), { recursive: true });
          // Clear any stale verdict or report files from a prior run in a reused outDir so readers must produce fresh files.
          for (const c of checksForLevel) {
            fs.rmSync(path.join(roundDir, `VERDICT-${c}-${base}.md`), { force: true });
            fs.rmSync(path.join(roundDir, "checks", `${c}-r${rd}.md`), { force: true });
          }
          fs.copyFileSync(file, path.join(roundDir, base));
          const sha = sha256(file);
          let readPath = "full";
          let diffPath = "";
          let changed = 0;
          if (rd >= 3 && fullBase) {
            const d = sh("diff", ["-u", fullBase, file]); // exit 0 = identical, 1 = differ, >=2 = error
            const isBinary = /^Binary files .* differ$/m.test(d.out);
            if ((d.code === 0 || d.code === 1) && !isBinary) {
              diffPath = path.join(roundDir, "CHANGE.diff");
              fs.writeFileSync(diffPath, d.out, "utf8");
              changed = changedLines(d.out);
              readPath = changed <= oneReaderMaxLines || checksForLevel.length === 1 ? "diff-one" : "diff-three";
            }
          }
          const readers =
            readPath === "diff-one" && checksForLevel.length > 1
              ? [{ tag: "all", name: readerName(slug, rd, "all"), checks: checksForLevel }]
              : checksForLevel.map((c) => ({ tag: c, name: readerName(slug, rd, c), checks: [c] }));
          return { sha, path: readPath, roundDir, diffPath, changed, readersJson: JSON.stringify(readers) };
        }),
      );
      const readers = JSON.parse(prep.readersJson) as { tag: string; name: string; checks: string[] }[];
      // State lives outside the steps, set from what they returned, so a replay that skips a step body still has it.
      if (prep.path === "full") fullBase = path.join(prep.roundDir, base);
      lastSha = prep.sha;

      // 3. The readers: fresh Haiku builder-seat agents (`builder_small`), in parallel when `parallel` is not false.
      const readEffect = (r: { tag: string; name: string; checks: string[] }) =>
        Effect.gen(function* () {
          const t0 = yield* markStageStart(`mark-r${rd}-${r.tag}-start`);
          const scope =
            prep.path === "full"
              ? `Read the whole file.`
              : `Read only the change: ${prep.diffPath} is the diff (${prep.changed} changed lines) between the last version every reader read whole (${fullBase}) and the file now, ` +
                `plus the rows and files that change touches. The rest of the file was read whole by earlier readers.`;
          const perCheck = r.checks
            .map(
              (c) =>
                `- ${c}: ${CHECK_MEANING[c]}\n  Report: ${path.join(prep.roundDir, "checks", `${c}-r${rd}.md`)} (what you did, then "Repairs": a numbered list, most serious first, each with the exact words to change and the evidence)\n` +
                `  Verdict file for ${c}: ${path.join(prep.roundDir, `VERDICT-${c}-${base}.md`)}`,
            )
            .join("\n");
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
              contextBlock +
              instructionBlock +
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
        { returns: Schema.Struct({ verdicts: Schema.Number, verifyExit: Schema.Number, atLevel: Schema.Boolean, detail: Schema.String }) },
        Effect.gen(function* () {
          let verdicts = 0;
          for (const r of readers) {
            for (const c of r.checks) {
              if (fs.existsSync(path.join(prep.roundDir, `VERDICT-${c}-${base}.md`))) verdicts += 1;
            }
          }
          if (verdicts === 0) {
            return { verdicts: 0, verifyExit: -1, atLevel: false, detail: "no reader wrote a verdict file" };
          }
          for (const r of readers) {
            for (const c of r.checks) {
              const verdictFile = path.join(prep.roundDir, `VERDICT-${c}-${base}.md`);
              sh(vouchBin(), [
                "run", c, file, "--by", r.name, "--",
                "python3", "-I", verdictScript, c, "{file}", verdictFile, "--writer", payload.writer.trim(),
              ]);
            }
          }
          const v = sh(vouchBin(), ["verify", file]);
          // A pass is exit 0 AND the words of a pass at the level asked for: "let out at a lowered level" is exit 0 too, and is not a sign-off.
          const atLevel = v.code === 0 && v.out.trim() === `${file}: passed at level ${level}`;
          return { verdicts, verifyExit: v.code, atLevel, detail: v.out.trim().slice(0, 400) };
        }),
      );

      yield* step(
        `log-r${rd}-round`,
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          const wall = Date.now() - roundMark.startedAtMs;
          const summed = readerMs.reduce((a, b) => a + b, 0);
          appendLog(payload.name, "round", rec.atLevel ? "pass" : "not-passed", wall, {
            round: rd,
            path: prep.path,
            readers: readers.length,
            parallel: wantParallel,
            summed_reader_ms: summed,
            speedup: wall > 0 && summed > 0 ? Math.round((summed / wall) * 100) / 100 : null,
            changed_lines: prep.changed,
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
      yield* agent(`repair-r${rd}`, {
        project: payload.project,
        model: modelOf(seats.builder),
        title: `Vouch repair r${rd}: ${payload.name}`,
        brief:
          `Seat: Builder — ${seats.builder.label}\nBar: ${payload.project} = ${payload.bar}\n\n` +
          `You repair a file that did not pass its vouch checks. Your name is: ${repairName}. You are not its writer and not a reader.\n` +
          `File: ${file}\nRound ${rd} reports (each ends with a numbered "Repairs" list, most serious first): ${path.join(prep.roundDir, "checks")}\n` +
          `Verdict files for the round: ${prep.roundDir}\nWhere it stands: ${rec.detail}\n\n` +
          `Apply the repairs of every check that failed or is lacking, to ${file} in place, and nothing else. Name which finding each change fixes in your reply. ` +
          `Do not write verdict files or run vouch: the workflow records the new bytes and fresh readers check them.` +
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
        appendLog(payload.name, "end", outcome, Date.now() - runStart.startedAtMs, { rounds, verify_exit: finalVerify, passed, level, file: base });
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
