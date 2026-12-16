// Native T3 workflow: vouch (F1.1, dotfiles#1324). Sign-off for a file: fresh readers make the three checks, `vouch` records them against the file's exact
// bytes, and the file passes only when `vouch verify` exits 0. Faster than a serial run, never less trustworthy:
//  - the readers of a round run in parallel (payload `parallel: false` is the one-line way back to one after another);
//  - from round 3 a reader reads only the change since the last fully read version (references/checks.md of the auditing skill already says so);
//    a change of `oneReaderMaxLines` lines or fewer is read by one reader who makes all three checks, a bigger one by three. Which path a round
//    took is logged. A diff-only round still records all three checks, each against the final bytes;
//  - `fast` (payload, default true; `fast: false` with `gate: "all"` is the one-line way back to the schedule and prompts above and below, byte for byte) changes the slow part, the model calls
//    (Phase 4 step 1.1a: readers were 8.5 min median, 10 of 10 runs ended at max-rounds). With fast on:
//      * round 1 is exhaustive: one complete repair list in one pass, and a post-snapshot change of live state is drift, not a repair (the file's `Live state read at:` line is the snapshot);
//      * round 2 reads a diff too (against round 1's copy, so later rounds stay cumulative), and a diff round audits the diff, the failed checks' repair list and the totals the diff touches, not the whole file again;
//      * a check whose reader wrote no verdict in a round is read whole in the next one, never on a diff against a base nobody read for it;
//      * a diff that is big (over 60 changed lines, or over half of a base of 20+ lines) or cannot be made falls back to a full read;
//      * the repairer's brief names only the failed or lacking checks' reports, and ends with SURGICAL_REPAIR: change only the words a repair names, add no new claim or live-state fact
//        (a repair that adds new, wrong claims is what sent round 2 to round 3);
//      * the readers run at the builder_small harness's `fast_reader_effort` (seats.json t3_adapters; payload `readerEffort` changes it for one run; the shadow run, `fast: false`, keeps the seat's own effort, so it stays the independent trust check). The effort that ran is logged as `reader_effort`;
//      * one `build-context-r1` step copies the context paths once, and each round gets a line-numbered copy, so no reader re-derives them.
//    DEVIATION from references/checks.md ("Round 2 ... the three read the whole repaired report again"): that file is unchanged and the profile without this workflow still follows it; `fast: false` restores it.
//    Never weakened by `fast`: `vouch run` is called for every check against the final bytes, and the pass is `vouch verify` exit 0 with the words of a pass at the level asked.
//  - every shell step (`vouch add|run|verify`, the diff, the copies) runs in code. An agent never records a verdict and never says "pass":
//    the pass is `vouch verify` exit 0, and nothing else returns passed:true.
//  - severity gate (payload `gate`, default "severity"; `gate: "all"` is the per-run way back to "any repair item fails the check", and with `fast: false` to the old briefs byte for byte): each reader tags every repair item
//    [MATERIAL] or [TRIVIAL]. A check fails only on a MATERIAL or an untagged item; TRIVIAL items are listed as residuals on the sign-off record and in the end row. The repairer's brief is built by code from the
//    parsed MATERIAL items (a TRIVIAL item only when a MATERIAL one touches its line). check_verdict.py reads the tags (repair_items.py is the one parser).
//  - scoped repair (payload `repair`, default scoped with the severity gate; `repair: "agent"` or `gate: "all"` is the per-run way back to the repairer applying every item): repair_scope.py `plan` applies each clean
//    `Change "old" to "new"` of a precision or facts item itself, on its cited line, before any agent runs; the repairer gets only a recall item and what code cannot apply, and no agent starts when there is none.
//    After it, `scope` puts back every change on a line no repairer item cites. The `repair` row counts mechanical_applied, agent_items, unapplied and out_of_scope_reverted.
//  - second read (payload `secondRead`, default off; `secondRead: true` turns it on, and it takes effect only with the scoped repair and fast; with it off the run is the loop above, byte for byte): after `scope` and before the repaired bytes are recorded, ONE fresh
//    reader-seat agent (neither the writer, the repairer nor a round-1 reader) is handed the diff from the as-read copy to the repaired file and the keys of the changed lines (`repair_scope.py confirm --list`: `Line N` by as-read number,
//    `After line N` for an inserted block). It checks each against its evidence with the diff-round wording and writes SECOND-READ.md, one row per key: `Line N: CONFIRMED` or `Line N: WITHDRAW <reason>`. It writes no repair list and no
//    replacement text, and records nothing in vouch, so it is not a round. `repair_scope.py confirm` reads that one word per key (fail closed: no row, or any word but CONFIRMED, withdraws the change; no verdict file ends the run
//    not passed with the file back at the as-read bytes), keeps only the confirmed changes through `rebuild(adjacent=False)`, and appends a "Not checked" list (one fixed sentence per withdrawn line, by the check that raised it) at the end of the file.
//    It also rebuilds REPAIR-BRIEF.md: every item that cites a withdrawn line moves to "Withdrawn at the second read: not to be applied" (item and final-file line numbers only), so round 2 never reads it as unapplied; round 2 is unchanged.
//    Every file `confirm` reads is a private copy taken in `scope-rN` (`second-read-snap/`), its sha checked after the reader finished; a reader's edit to the owner's file, the as-read copy, the plan or the brief never reaches the record
//    (a changed snapshot ends the run `repair-failed`, reason `tampered`). Rows: the `reader` row of the second reader (`path: "second-read"`); on `repair` rows `second_read` (only when the run is scoped, `fast` is on and the payload names `secondRead`; a run that does not name it, and `fast: false` rows, get no such key), and when a read happened `changed_lines_judged`, `confirmed`, `withdrawn`
//    (keys), `withdrawn_lines` (final-file numbers), `second_read_no_verdict`, `second_read_ms`; `start` rows carry `second_read` (same rule); the `end` row `withdrawn` (lines listed in the passed file). The end notice says "N lines not checked".
//  - lineage (workflow_clients/vouch-lineage.ts): rounds are counted per real file path across launches, in agent-ops/vouch-lineage.jsonl. At 2 x maxRounds with MATERIAL items still open the run ends `non-converging`
//    and tells the Coordinator; the next launch on that file is refused until the payload's `resetLineage` gives a reason. Every launch takes a lock on the file (and a default folder `vouch-out-<run name>-<UTC stamp>`), so two
//    launches on one file are refused while the first is live (heartbeat, no pid).
// Readers are fresh Haiku builder-seat agents (`builder_small`, because the scout seat denies Write/Edit and readers write verdict files), and the repairer is a builder-seat agent; both models come from ~/.config/agent-harness/seat-models.json
// (no model id is written here). The file's writer and its repairer are never readers.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import * as crypto from "node:crypto";
import { execFileSync } from "node:child_process";
import { adapterOf, effortOptionOf, harnessOfInstance, loadSeatModels, modelOf, withEffort } from "../../.local/share/agent-harness/seats/load-seat-models.ts";
import type { SeatModel, SeatModels } from "../../.local/share/agent-harness/seats/load-seat-models.ts";
import { agentCheckBin, runAgentCheckChurn, runCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import type { ChurnRoundInput } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { appendWorkflowRow, makeAskOwner, workflowLogPath } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import { appendLineage, claimLocks, fileLockPath, folderLockPath, lineageState, nonConvergingText, peekLock, readLineage, releaseLocks, touchLocks } from "../../.local/share/agent-harness/workflow_clients/vouch-lineage.ts";
import type { OwnerCtx } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import { stageLimit } from "../../.local/share/agent-harness/workflow_clients/stage-limits.ts";
import { vouchVerify } from "../../.local/share/agent-harness/workflow_clients/vouch-sign-off.ts";

const { workflow, step, agent } = T3;
// The one way this workflow reaches the Coordinator thread and writes workflows.jsonl (workflow_clients/ask-owner.ts). It asks nobody today; a bare T3 `ask` is refused by tests/t3-workflows/test_ask_owner.py.
const { notifyRunEnd, resolveThread } = makeAskOwner(T3, { Effect, Schema, runCommand }, { workflow: "vouch" });

const LEVEL_CHECKS: Record<string, string[]> = {
  "sign-off": ["recall", "precision", "facts"],
  answer: ["precision"],
};

// One definition of material and trivial, for every reader brief (CHECK_MEANING and SEVERITY_RULE both carry it).
const MATERIAL_MEANING =
  "MATERIAL is a wrong fact, SHA or count; an unproven or overstated proof claim; or an omitted owner constraint. Everything else is TRIVIAL.";

const CHECK_MEANING: Record<string, string> = {
  recall:
    "did the file miss anything the request and the context required? Take a sample you did not choose, open the evidence yourself, and compare. FAIL if a miss would add or change something the owner acts on. " + MATERIAL_MEANING,
  precision:
    "which statements, findings or claims do not stand? For each, open the evidence and read it. A claim fails if it was done, tracked, decided, not yet due, a description and not a promise, or overstated. FAIL if one does not stand. " + MATERIAL_MEANING,
  facts:
    "which particulars are wrong? Check every number, name, time, line citation, count and quoted word against its source, and recount by the rule the file states. FAIL if any particular is wrong. " + MATERIAL_MEANING,
};

// Used instead of CHECK_MEANING in a diff round (fast only). Keeps the same fail rules, scoped to what changed.
// Three parts per check, so the second reader (below) takes the evidence part and not the repair-list part; DIFF_CHECK_MEANING is their concatenation, byte for byte what round 2 always got.
const DIFF_EVIDENCE: Record<string, string> = {
  recall: "does the change drop, add or move something the owner acts on? ",
  precision:
    "open the evidence for every statement the diff adds or changes, and for every statement that rests on a number the diff changed. A claim fails if it was done, tracked, decided, not yet due, a description and not a promise, or overstated. FAIL if one does not stand.",
  facts:
    "check every particular in the changed lines against its source (number, name, time, line citation, count, quoted word). Recount over the whole file any total, count or numbered list the change touches. Recheck line citations into this same file below a changed line: an insert or a delete shifts them. FAIL if any particular is wrong.",
};
const DIFF_REPAIR_LIST: Record<string, string> = {
  recall: "Was every item of the previous round's repair list for this check applied? An item left unapplied is a FAIL. ",
  precision: " Confirm each item of the previous round's repair list for this check was applied; an item left unapplied is a FAIL.",
  facts: " Confirm each item of the previous round's repair list for this check was applied; an item left unapplied is a FAIL.",
};
const DIFF_TAIL: Record<string, string> = { recall: "Do not re-sample the rest of the file: it was read whole.", precision: "", facts: "" };
const DIFF_CHECK_MEANING: Record<string, string> = Object.fromEntries(Object.keys(DIFF_EVIDENCE).map((c) => [c, DIFF_EVIDENCE[c] + DIFF_REPAIR_LIST[c] + DIFF_TAIL[c]]));

// Added to every reader brief when fast is on.
const BATCH_RULE = "Batch your commands (several greps or `gh` calls in one shell call)";
const EXHAUSTIVE_RULES =
  "List every repair in one pass, most serious first. Do not stop at the first few: a finding you leave out here is not looked for again. " +
  `${BATCH_RULE} and write the report tersely.`;
const FULL_READ_RULE = "This is the only full read of this file. ";
const SNAPSHOT_POLICY =
  "Snapshot rule. If the file has a `Live state read at:` line, judge every live-state claim (branches, PRs, heads, counts of open things) as of that time. " +
  "A change that happened after that time is drift: put it in your report under a heading \"Drift (not repairs)\" with its own timestamp; it never makes a check fail. " +
  "A check still FAILs when: (facts) a live-state claim was already wrong at the snapshot time; (precision) the file states a live-state claim with no snapshot time and the claim is wrong when you read it; " +
  "(recall or precision) the file misstates the snapshot itself, such as a wrong time or head, or says live state is current when its own text says otherwise.";

const CONTEXT_FILE_CAP = 40_000;
const CONTEXT_TOTAL_CAP = 200_000;
const FULL_FALLBACK_LINES = 60;
// Added to the repairer's brief when fast is on: the smoke run's repair added new, wrong live-state claims that the next round then failed.
const SURGICAL_REPAIR =
  "Surgical repair (this run is fast): change only the words each repair names. Add no new claim, number, name, PR, time or live-state fact that a report does not give you, " +
  "and do not re-read live state to improve the file. A file's `Live state read at:` line stays as it is, and an event after that time is drift: leave it out. " +
  "When a repair says a claim does not stand and gives no replacement words, delete or soften that claim; do not write a new one. " +
  "Do not rewrite, reorder or tidy anything a repair does not name: keep the diff as small as the repairs allow. If two repairs conflict, apply the earlier one and say so in your reply.";
// With the severity gate the brief names its own conflicts (the smaller change wins), so the sentence above is replaced.
const SURGICAL_REPAIR_SEVERITY = SURGICAL_REPAIR.replace("apply the earlier one and say so in your reply.", "apply the one the brief names (the smaller change) and say so in your reply.");
// Scoped repair (the default with the severity gate): the repairer gets only the items code could not apply, and `repair_scope.py scope` puts back anything it changes on a line no item cites.
const SCOPED_REPAIR =
  "Scoped repair. Rules, in order: (1) edit only the lines each item cites (a recall item with an anchor: only next to that anchor); (2) add no claim, number, name, time or live-state fact that the item does not give; " +
  "(3) a recall item may add its missing fact only as the item says, from the source it cites: use the reader's words and cite that source in the form the file already uses; " +
  "(4) where a claim cannot be fixed from the cited source, replace the claim with the same words plus \"(not checked as of <the Live state read at value given above>)\", or delete it when no Live state value is given; (5) touch nothing else. " +
  "Code has already applied the items listed under \"Applied by code\": do not redo or change them. Anything you change on a line no item cites is put back.";
type PlanKey = { check: string; index: number };
type PlanItem = PlanKey & { severity?: string; cites: number[]; text: string; sources?: string[]; report?: string; anchor?: { heading_line: number; last_line: number }; why?: string };
type RepairPlan = {
  mechanical_applied: PlanKey[]; agent_items: PlanItem[]; allowed_lines: number[]; insert_anchors: number[]; conflict_skipped: PlanKey[]; uncited: (PlanKey & { text: string })[];
  not_applied_no_anchor: (PlanKey & { text: string })[]; already_applied: PlanKey[]; unscoped_checks: string[]; live_state: string; pre: string;
  checked: (PlanKey & { by: string; cites: number[]; clauses: { old: string; new: string }[] })[];
};
type ScopeOut = { reverted: { kind: string; pre_line: number; lines: number }[]; out_of_scope_reverted: number; unapplied: PlanKey[]; unchecked: PlanKey[] };
const keyLabel = (k: PlanKey) => `${k.check} item ${k.index}`;

// The scoped repairer's brief (REPAIR-BRIEF.md), built from repair_scope.py's plan: what code applied, what is sent, and what was left out on purpose, so a diff reader never marks a dropped item as unapplied.
function buildScopedBrief(plan: RepairPlan, reportOf: (c: string) => string): string {
  const out: string[] = [];
  out.push("## Applied by code (confirm each is in the file)");
  const done = plan.checked.filter((c) => c.by === "code");
  out.push(...(done.length ? done.map((c) => `- ${keyLabel(c)} (L${c.cites.join(",L")}): ${c.clauses.map((x) => `Change "${x.old}" to "${x.new}"`).join("; ")}`) : ["- none"]));
  out.push("", "## Sent to the repairer");
  if (!plan.agent_items.length) out.push("- none");
  for (const it of plan.agent_items) {
    out.push(`- ${keyLabel(it)}${it.severity === "untagged" ? " [untagged: treated as MATERIAL]" : it.severity === "trivial" ? " [apply: shares a line with a MATERIAL item]" : ""} (${it.report || reportOf(it.check)})`);
    out.push(`  Cites: ${it.cites.length ? it.cites.map((n) => `L${n}`).join(",") : it.anchor ? `no line; anchor heading at line ${it.anchor.heading_line}, insert only after line ${it.anchor.heading_line} or line ${it.anchor.last_line}` : "-"}`);
    out.push(`  Reader's words: ${it.text}`);
    if (it.sources?.length) out.push(`  Cited source: ${it.sources.join(" | ")}`);
    if (plan.live_state) out.push(`  Live state read at: ${plan.live_state}`);
  }
  out.push("", "## Skipped, conflict: not to be applied (the smaller change wins)");
  out.push(...(plan.conflict_skipped.length ? plan.conflict_skipped.map((k) => `- ${keyLabel(k)}`) : ["- none"]));
  out.push("", "## Not applied: no cite, no anchor, or no parseable items");
  const none = [...plan.uncited.map((k) => `- ${keyLabel(k)}: no cite: ${oneLine(k.text, 300)}`), ...plan.not_applied_no_anchor.map((k) => `- ${keyLabel(k)}: not applied: no anchor: ${oneLine(k.text, 300)}`), ...plan.unscoped_checks.map((c) => `- ${c} failed but left no report or no parseable Repairs items (${reportOf(c)})`)];
  out.push(...(none.length ? none : ["- none"]));
  out.push("", "## Already applied");
  out.push(...(plan.already_applied.length ? plan.already_applied.map((k) => `- ${keyLabel(k)}`) : ["- none"]));
  return out.join("\n");
}

// Added to every reader brief when the severity gate is on (instead of the sentence that says what PASS means): the reader tags, the code reads the tags.
const SEVERITY_RULE =
  "Tag every item of your Repairs list [MATERIAL] or [TRIVIAL], right after its number. " + MATERIAL_MEANING + " " +
  "Begin each item with `Line N` of the owner's file. Write each text change as `Change \"old\" to \"new\"`. " +
  "Write `Repairs: none` when there is nothing to repair. An item with no tag counts as MATERIAL. Write `verdict: PASS` only when no item of your list is MATERIAL. " +
  "Do not pass a file to be kind.";

type ParsedItem = { index: number; text: string; severity: string; lines: number[]; change: { old: string; new: string } | null; colocated?: boolean };
type ParsedReports = {
  checks: Record<string, { section: boolean; empty: boolean; items: ParsedItem[] }>;
  material: number; trivial: number; untagged: number; cells: number[]; dropped?: number;
  conflicts: { line: number; a: { check: string; index: number }; b: { check: string; index: number }; smaller: string }[];
};

// The round's reports parsed by check_verdict.py `--items` (the one parser). null when no report can be read.
function parseReports(verdictScript: string, file: string, reports: string[]): ParsedReports | null {
  const here = reports.filter((f) => fs.existsSync(f));
  if (!here.length) return null;
  // --file: each item's lines are the checked file's, and a quote that is not on those lines is dropped before anything counts it.
  const r = sh("python3", ["-I", verdictScript, "--items", "--file", file, ...here]);
  if (r.code !== 0) return null;
  try {
    return JSON.parse(r.out.trim().split("\n").pop() || "") as ParsedReports;
  } catch {
    return null;
  }
}

const oneLine = (t: string, n = 700) => { const f = t.split(/\s+/).join(" "); return f.length > n ? f.slice(0, n - 1) + "\u2026" : f; };
const linesLabel = (i: ParsedItem) => i.lines.map((n) => `L${n}`).join(",") || "-";

// The repairer's brief, built from the parsed items: MATERIAL and untagged items of the failed or lacking checks, a TRIVIAL item only when a MATERIAL one cites its line, conflicts named with the smaller change,
// and a fallback line for a failed check with no report or no parseable item. Everything else TRIVIAL is left out on purpose.
function buildRepairBrief(parsed: ParsedReports | null, failed: string[], lacking: string[], reportOf: (c: string) => string, verdictOf: (c: string) => string): string {
  const out: string[] = [];
  const checks = [...failed, ...lacking];
  for (const c of checks) {
    const got = parsed?.checks[c];
    if (!got) {
      out.push(failed.includes(c) ? `- ${c} failed and its reader left no report: read ${verdictOf(c)} and fix what it says` : `- ${c} has no verdict and no report: nothing to apply for it`);
    } else if (!got.items.length && failed.includes(c)) {
      out.push(`- ${c} failed but its report has no parseable Repairs items: read ${reportOf(c)} and apply what it says`);
    }
  }
  for (const [c, got] of Object.entries(parsed?.checks || {})) {
    for (const it of got.items) {
      const hard = it.severity !== "trivial";
      if (hard && !checks.includes(c)) continue;
      if (!hard && !it.colocated) continue;
      const label = !hard ? ` [apply: shares a line with a MATERIAL item]` : it.severity === "untagged" ? ` [untagged: treated as MATERIAL]` : "";
      out.push(`- ${c} item ${it.index}${label} (${reportOf(c)}): ${oneLine(it.text)}`);
    }
  }
  for (const k of parsed?.conflicts || []) {
    const pick = k.smaller === "a" ? k.a : k.b;
    const skip = k.smaller === "a" ? k.b : k.a;
    out.push(`- Line ${k.line}: ${k.a.check} item ${k.a.index} and ${k.b.check} item ${k.b.index} give different text; apply ${pick.check} item ${pick.index} (the smaller change) only, skip ${skip.check} item ${skip.index}, and say so in your reply`);
  }
  return out.join("\n");
}

// The seat's own effort, from the option its harness names (seats.json harnesses.<h>.effort_option: `effort`, `thought_level`, `thinking`,
// `reasoningEffort`); null when the harness, the option or the value is missing (logged as null; `fast: false` still runs). Never throws.
function seatEffort(seat: SeatModel): string | null {
  const option = effortOptionOf(harnessOfInstance(seat.instanceId));
  const o = option ? seat.options.find((x) => x.id === option) : undefined;
  return o && typeof o.value === "string" ? o.value : null;
}

// `builder_small` with its effort replaced, through withEffort (the harness's own option, and only a value its harness allows: it throws otherwise),
// and in the label's effort word (whole word only), so the brief names the model that runs. Fails closed: a seat whose label does not hold its own
// effort word is refused rather than briefed with a wrong label.
function fastReaderSeat(seat: SeatModel, effort: string): SeatModel {
  const current = seatEffort(seat);
  if (!current) throw new Error(`builder_small has no effort option on ${harnessOfInstance(seat.instanceId) ?? "an unknown harness"} to lower`);
  const word = new RegExp(`\\b${current.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\b`);
  if (!word.test(seat.label)) throw new Error(`builder_small label "${seat.label}" does not hold its effort word "${current}"`);
  const lowered = withEffort(seat, effort);
  return { ...lowered, label: seat.label.replace(word, effort) };
}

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

// The churn judge over the rounds (`agent-check churn`): VOUCH_CHURN_BIN overrides it, as CHANGE_CHURN_BIN does for change.
const churnBin = () => process.env.VOUCH_CHURN_BIN || agentCheckBin(process.env.VOUCH_AGENT_CHECK_BIN);

// The findings a round gives the churn judge: every MATERIAL or untagged item of its reports, as text with its check. Trivial items are not findings.
function findingsOf(parsed: ParsedReports | null): string[] {
  return Object.entries(parsed?.checks ?? {}).flatMap(([c, v]) => v.items.filter((i) => i.severity !== "trivial").map((i) => `${c}: ${oneLine(i.text, 300)}`));
}

function vouchBin(): string {
  return process.env.VOUCH_BIN || path.join(os.homedir(), ".local/bin/vouch");
}

function defaultVerdictScript(): string {
  return path.join(
    os.homedir(),
    ".local/share/agent-harness/canonical/skills/auditing-obligations/scripts/check_verdict.py",
  );
}

function writeLog(bench: boolean, runName: string, stage: string, outcome: string, durationMs?: number, extra?: Record<string, unknown>): void {
  const row: Record<string, unknown> = { workflow: "vouch", run: runName, stage, outcome, ...(bench ? { bench: true } : {}) };
  if (typeof durationMs === "number") {
    row.duration_ms = Math.max(0, Math.round(durationMs));
  }
  appendWorkflowRow({ ...row, ...(extra || {}) });
}

function slugify(name: string): string {
  return name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40) || "run";
}

function utcStamp(): string {
  return new Date().toISOString().replace(/[-:]/g, "").replace(/\.\d+Z$/, "Z");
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

// Changed lines of a unified diff, headers not counted. Each contiguous block of removed and added lines counts once per line it replaces:
// max(removed, added), so 11 replaced lines count 11, and N removed lines count N.
function changedLines(diff: string): number {
  let total = 0;
  let removed = 0;
  let added = 0;
  const close = () => {
    total += Math.max(removed, added);
    removed = 0;
    added = 0;
  };
  for (const line of diff.split("\n")) {
    if (line.startsWith("-") && !line.startsWith("---")) removed += 1;
    else if (line.startsWith("+") && !line.startsWith("+++")) added += 1;
    else close();
  }
  close();
  return total;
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

// vouch-project-check:begin
// The payload's `project` must be a T3 project id. A title or a path used to be refused only inside the round-1 reader step ("Project X was not found"), and the run paused.
// So the payload schema asks the `t3` CLI at launch: the server encodes the payload before it makes any run, and a failure there prints "The payload does not fit workflow vouch: ..." with no run.
// The check is async (runCommand never blocks the server's event loop, which the `t3` CLI itself needs to answer) and runs on encode only, so a replay never asks again.
// It fails open: only a clear "No T3 Code project matches" answer refuses. Every call writes one `project-check` row to workflows.jsonl (outcome ok | refused | fail-open | skipped).
// Env: VOUCH_SKIP_PROJECT_CHECK=1 turns the check off (the one-line way back; the server reads its own env, so it needs a server restart);
//      VOUCH_T3_BIN (the t3 binary, for tests; else T3CODE_CLI_PATH, else ~/.local/bin/t3); VOUCH_PROJECT_CHECK_TIMEOUT_MS (default 10000).
const PROJECT_ID_SHAPE = /^[A-Za-z0-9][A-Za-z0-9:._-]{0,199}$/;
const PROJECT_NO_MATCH = "No T3 Code project matches";
const PROJECT_MAX_STDOUT = 4 * 1024 * 1024; // runCommand's own stdout cap

type ProjectVerdict = { verdict: "ok" } | { verdict: "refuse"; message: string } | { verdict: "open"; reason: string };

function projectRefusalMessage(value: string): string {
  return (
    `project "${value.slice(0, 200)}" is not a T3 project id. The vouch workflow takes a T3 project id (a uuid or an "mcp:..." id), not a title or a path. ` +
    `List the ids with the t3_project_list tool, then start vouch again.`
  );
}

function logProjectCheck(outcome: string, value: string, reason: string, ms: number): void {
  try {
    appendWorkflowRow({ workflow: "vouch", stage: "project-check", outcome, project: value.slice(0, 200), reason, duration_ms: Math.max(0, Math.round(ms)) });
  } catch {
    // a log that cannot be written never changes the verdict
  }
}

async function lookUpProject(value: string, t0: number): Promise<{ verdict: ProjectVerdict; outcome: string; reason: string }> {
  const ok = { verdict: { verdict: "ok" } as ProjectVerdict, outcome: "ok", reason: "found" };
  const open = (reason: string) => ({ verdict: { verdict: "open", reason } as ProjectVerdict, outcome: "fail-open", reason });
  const timeout = Number(process.env.VOUCH_PROJECT_CHECK_TIMEOUT_MS) > 0 ? Number(process.env.VOUCH_PROJECT_CHECK_TIMEOUT_MS) : 10_000;
  const bin = process.env.VOUCH_T3_BIN || process.env.T3CODE_CLI_PATH || path.join(os.homedir(), ".local/bin/t3");
  // `--project=<value>` is one argv token, so a value is never read as a flag. cwd "/" because from inside a project folder the CLI accepts any id.
  const res = await runCommand(bin, ["thread", "list", `--project=${value}`, "--json"], { timeout, cwd: "/" });
  if (res.code === null) {
    if (Buffer.byteLength(res.stdout, "utf8") >= PROJECT_MAX_STDOUT - 1024) return open("maxBuffer");
    return open(Date.now() - t0 >= timeout - 50 ? "timeout" : "spawn-error");
  }
  if (res.code === 0) return res.stdout.trimStart().startsWith("[") ? ok : open("non-json-output");
  if (res.code === 1 && res.stderr.includes(PROJECT_NO_MATCH)) {
    return { verdict: { verdict: "refuse", message: projectRefusalMessage(value) }, outcome: "refused", reason: "no-match" };
  }
  return open(`exit-${res.code}`);
}

export function checkProjectId(value: string): Promise<ProjectVerdict> {
  const t0 = Date.now();
  const text = String(value);
  const finish = (v: ProjectVerdict, outcome: string, reason: string) => {
    logProjectCheck(outcome, text, reason, Date.now() - t0);
    return v;
  };
  if (process.env.VOUCH_SKIP_PROJECT_CHECK === "1") return Promise.resolve(finish({ verdict: "ok" }, "skipped", "env"));
  // A path (it has a "/") is refused even though the CLI takes one: the agent step takes only an id. A leading "-" or "." would read as a flag or a folder.
  if (text.includes("/") || !PROJECT_ID_SHAPE.test(text)) {
    return Promise.resolve(finish({ verdict: "refuse", message: projectRefusalMessage(text) }, "refused", "shape"));
  }
  return lookUpProject(text, t0).then(
    (r) => finish(r.verdict, r.outcome, r.reason),
    () => finish({ verdict: "open", reason: "lookup-threw" }, "fail-open", "lookup-threw"),
  );
}

// A refusal as the server's encoder reports it: a one-value string schema whose filter always fails with the message.
function projectRefusal(message: string, value: string) {
  return Effect.mapError(Schema.encodeUnknownEffect(Schema.String.check(Schema.makeFilter(() => message)))(value), (e: any) => e.issue ?? e);
}

// Encode-only middleware: the server encodes the payload once, at `start`, before it makes a run row (a replay decodes, and never asks again).
const projectIdEncode = (eff: any) =>
  Effect.flatMap(eff, (opt: any) =>
    Option.isSome(opt)
      ? Effect.flatMap(Effect.promise(() => checkProjectId(opt.value)), (r: ProjectVerdict) => (r.verdict === "refuse" ? projectRefusal(r.message, opt.value) : Effect.succeed(opt)))
      : Effect.succeed(opt),
  );
const ProjectId = Schema.middlewareEncoding(projectIdEncode)(Schema.String);
// vouch-project-check:end

workflow(
  "vouch",
  {
    version: 1,
    payload: Schema.Struct({
      name: Schema.String,
      file: Schema.String,
      writer: Schema.String,
      project: ProjectId,
      projectPath: Schema.optionalKey(Schema.String),
      bar: Schema.Literals(["personal", "shared"]),
      notifyThreadId: Schema.optionalKey(Schema.String),
      level: Schema.optionalKey(Schema.Literals(["sign-off", "answer"])),
      maxRounds: Schema.optionalKey(Schema.Number),
      outDir: Schema.optionalKey(Schema.String),
      contextPaths: Schema.optionalKey(Schema.String),
      instructions: Schema.optionalKey(Schema.String),
      oneReaderMaxLines: Schema.optionalKey(Schema.Number),
      parallel: Schema.optionalKey(Schema.Boolean),
      fast: Schema.optionalKey(Schema.Boolean),
      readerEffort: Schema.optionalKey(Schema.Literals(["low", "medium", "high", "xhigh"])),
      verdictScript: Schema.optionalKey(Schema.String),
      gate: Schema.optionalKey(Schema.Literals(["severity", "all"])),
      repair: Schema.optionalKey(Schema.Literals(["scoped", "agent"])),
      secondRead: Schema.optionalKey(Schema.Boolean),
      resetLineage: Schema.optionalKey(Schema.String),
    }),
    returns: Schema.Struct({
      name: Schema.String,
      file: Schema.String,
      outDir: Schema.String,
      outcome: Schema.String,
      passed: Schema.Boolean,
      rounds: Schema.Number,
      verifyExit: Schema.Number,
      summary: Schema.String,
    }),
    // A cancelled run releases its locks (T3 calls this only for a real cancel; a throw ages the lock out after LOCK_TTL_MS). No run context here: no step, agent or ask. It never rejects.
    onEnd: (payload: { file: string; outDir?: string }, end: { id: string; outcome: string }) =>
      Effect.gen(function* () {
        if (end.outcome !== "cancelled") return;
        yield* Effect.promise(async () => {
          try {
            const real = fs.realpathSync(path.resolve(payload.file));
            const stateDir = path.dirname(workflowLogPath());
            releaseLocks([fileLockPath(stateDir, real), ...(payload.outDir ? [folderLockPath(path.resolve(payload.outDir))] : [])], String(end.id));
          } catch {
            // a lock that cannot be released ages out
          }
        });
      }),
  },
  Effect.fn(function* (payload: {
    name: string;
    file: string;
    writer: string;
    project: string;
    projectPath?: string;
    bar: "personal" | "shared";
    notifyThreadId?: string;
    level?: "sign-off" | "answer";
    maxRounds?: number;
    outDir?: string;
    contextPaths?: string;
    instructions?: string;
    oneReaderMaxLines?: number;
    parallel?: boolean;
    fast?: boolean;
    readerEffort?: "low" | "medium" | "high" | "xhigh";
    verdictScript?: string;
    gate?: "severity" | "all";
    repair?: "scoped" | "agent";
    secondRead?: boolean;
    resetLineage?: string;
  }, run?: { id: string }) {
    const level = payload.level || "sign-off";
    const fast = payload.fast !== false; // `fast: false` is the way back to the schedule and the prompts that checks.md describes
    // The fast readers' effort is the harness's own fast_reader_effort (seats.json t3_adapters), or the payload's readerEffort; resolved once the seat is read.
    let loggedEffort: string | null = fast ? (payload.readerEffort ?? null) : null; // what actually runs; set from the seat once it is read
    const slug = slugify(payload.name);
    const maxRounds = Math.min(8, Math.max(1, Math.floor(payload.maxRounds ?? 4)));
    const oneReaderMaxLines = Math.max(0, Math.min(10, payload.oneReaderMaxLines ?? 10)); // "a handful of lines" (checks.md), about 10: a caller may tighten it, never loosen it
    const file = path.resolve(payload.file);
    const base = path.basename(file);
    const gate = payload.gate ?? "severity"; // `gate: "all"` is the per-run way back to the old rule
    const severityOn = gate !== "all";
    const scoped = severityOn && payload.repair !== "agent"; // `repair: "agent"` and `gate: "all"` are the way back: every item goes to the repairer, nothing is applied or put back by code
    const secondOn = scoped && fast && payload.secondRead === true; // the second read is off by default; `secondRead: true` turns it on (bench: 12 runs each way, no gain in passes within 2 rounds)
    const secondLog = scoped && fast && payload.secondRead !== undefined ? { second_read: secondOn } : {}; // a run that does not name `secondRead` logs no `second_read` key
    const bench = payload.writer.trim().toLowerCase().startsWith("bench-"); // rows of the bench's runs carry bench: true, and the measures leave them out
    const appendLog = (runName: string, stage: string, outcome: string, durationMs?: number, extra?: Record<string, unknown>) => writeLog(bench, runName, stage, outcome, durationMs, extra);
    const stateDir = path.dirname(workflowLogPath());
    let outDir = ""; // set from `vouch-start`'s return: a default folder is new for every launch
    let realFile = file;
    let holder = "";
    let lockPaths: string[] = [];
    let lineageBase = 0;
    let lineageLimit = 2 * maxRounds;
    const touch = () => { try { const now = Date.now(); return touchLocks(lockPaths, { holder, run: payload.name, file: realFile, outDir, started: now, heartbeat: now }).held; } catch { return false; } };
    const verdictScript = payload.verdictScript || defaultVerdictScript();
    const scopeScript = path.join(path.dirname(verdictScript), "repair_scope.py");
    const checksForLevel = LEVEL_CHECKS[level] || LEVEL_CHECKS["sign-off"];
    const contextBlock = payload.contextPaths?.trim() ? `\nContext and evidence to open yourself (one path per line):\n${payload.contextPaths.trim()}\n` : "";
    const instructionBlock = payload.instructions?.trim() ? `\nWhat the owner asked for, and what the file must do:\n${payload.instructions.trim()}\n` : "";
    const runStart = yield* markStageStart("mark-run-start");

    // The Coordinator thread is told how the run ended. With no thread id the run still goes on (a sign-off is not held up by a missing notice): the notice is logged `notify-skipped`.
    const owner: OwnerCtx = { run: payload.name, threadId: "", threadSource: "none" };
    const thread = yield* resolveThread(payload.notifyThreadId);
    owner.threadId = thread.threadId;
    owner.threadSource = thread.source;

    // 1. Refuse what cannot be vouched, then record the file's bytes (code, never an agent).
    // The seat models are read here, in the same journaled step; a missing or invalid ~/.config/agent-harness/seat-models.json refuses the run before anything is recorded.
    const start = yield* step(
      "vouch-start",
      {
        returns: Schema.Struct({
          ok: Schema.Boolean, outcome: Schema.String, detail: Schema.String, seatsJson: Schema.String, effort: Schema.NullOr(Schema.String),
          outDir: Schema.String, realFile: Schema.String, holder: Schema.String, lockPathsJson: Schema.String, lineageBase: Schema.Number, lineageLimit: Schema.Number,
          journaledDiff: Schema.optionalKey(Schema.Boolean), // true from the journaled churn diff on: a start step journaled without it keeps its live diff on resume
        }),
      },
      Effect.gen(function* () {
        const t0 = Date.now();
        let claimed: string[] = [];
        let lineageSeen = 0;
        let startHolder = "";
        const fail = (outcome: string, detail: string) => {
          releaseLocks(claimed, startHolder);
          appendLog(payload.name, "start", outcome, Date.now() - t0, { level, file: base, fast, reader_effort: loggedEffort, gate, ...(scoped ? { repair_mode: "scoped", ...secondLog } : {}) });
          appendLog(payload.name, "end", outcome, Date.now() - runStart.startedAtMs, { rounds: 0, verify_exit: -1, passed: false, level, file: base, fast, reader_effort: loggedEffort, gate, residuals: [], lineage_rounds: lineageSeen });
          return { ok: false, outcome, detail, seatsJson: "", effort: null, outDir: "", realFile: file, holder: "", lockPathsJson: "[]", lineageBase: 0, lineageLimit: 0 };
        };
        let seatsJson = "";
        let runEffort: string | null = null;
        try {
          const loaded = loadSeatModels();
          if (fast) {
            const harness = harnessOfInstance(loaded.builder_small.instanceId);
            runEffort = payload.readerEffort ?? adapterOf(harness)?.fast_reader_effort ?? null;
            if (runEffort === null) return fail("refused-no-seat-models", `builder_small runs on ${harness ?? "an unknown harness"}, which has no effort option`);
            fastReaderSeat(loaded.builder_small, runEffort); // fails closed here, before anything is recorded
            loggedEffort = runEffort;
          } else loggedEffort = seatEffort(loaded.builder_small);
          seatsJson = JSON.stringify(loaded);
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
        // Lineage and locks come before any side effect: a refused launch leaves no folder, lock, record or lineage row.
        const real = fs.realpathSync(file);
        const stamp = utcStamp();
        startHolder = run?.id ? String(run.id) : `name:${payload.name}:${stamp}:${crypto.randomBytes(3).toString("hex")}`;
        const reason = (payload.resetLineage ?? "").trim();
        const state = lineageState(readLineage(stateDir), real, maxRounds);
        lineageSeen = state.rounds;
        if (state.blocked && !reason) return fail("refused-non-converging", nonConvergingText(state.rounds, state.launches, state.repeated));
        const explicit = payload.outDir ? path.resolve(payload.outDir) : "";
        let folder = explicit;
        if (!folder) {
          const stem = path.join(path.dirname(file), `vouch-out-${slug}-${stamp}`);
          folder = stem;
          for (let n = 2; fs.existsSync(folder); n += 1) folder = `${stem}-${n}`;
        }
        const filePath = fileLockPath(stateDir, real);
        const wanted = [filePath, ...(explicit ? [folderLockPath(folder)] : [])];
        for (const lp of wanted) {
          const seen = peekLock(lp, Date.now());
          if (seen.state === "live" && seen.lock && seen.lock.holder !== startHolder) {
            return fail(lp === filePath ? "refused-file-held" : "refused-outdir-held", `run ${seen.lock.run} (${seen.lock.holder}) holds ${lp === filePath ? "this file" : "this folder"} for about ${seen.minutesLeft} more minute(s); lock ${lp} (remove it if that run is dead)`);
          }
        }
        if (explicit && fs.existsSync(folder) && fs.readdirSync(folder).some((d) => /^r\d+$/.test(d) && fs.existsSync(path.join(folder, d)) && fs.readdirSync(path.join(folder, d)).some((f) => f.startsWith("VERDICT-")))) {
          return fail("refused-outdir-used", `${folder} already holds verdict files of an earlier run: omit outDir (a new folder is made) or give a new one`);
        }
        const nowMs = Date.now();
        const got = claimLocks(wanted, { holder: startHolder, run: payload.name, file: real, outDir: folder, started: nowMs, heartbeat: nowMs });
        if (!got.ok) return fail(got.heldPath === filePath ? "refused-file-held" : "refused-outdir-held", `run ${got.held?.run ?? "?"} holds ${got.heldPath}`);
        claimed = wanted;
        for (const dead of got.stale) {
          if (dead.holder && dead.file === real) appendLineage(stateDir, { t: "end", file: real, run: dead.run, holder: dead.holder, outcome: "abandoned", ...(bench ? { bench: true } : {}) });
        }
        fs.mkdirSync(folder, { recursive: true });
        const added = sh(vouchBin(), ["add", file, "--by", writer, "--level", level]);
        if (added.code !== 0) return fail("add-failed", added.out.slice(0, 300));
        // `vouch add` records a level once: bytes already recorded at a lighter level (or lowered) stay there, and would pass there.
        if (!added.out.includes(` at level ${level} (`)) {
          return fail("refused-level-mismatch", `these bytes are already recorded at another level than ${level}: ${added.out.trim().slice(0, 200)}`);
        }
        let base0 = state.rounds;
        let limit = state.limit;
        if (reason) {
          appendLineage(stateDir, { t: "reset", file: real, run: payload.name, holder: startHolder, reason: reason.slice(0, 300), ...(bench ? { bench: true } : {}) });
          base0 = 0;
          limit = 2 * maxRounds;
        }
        appendLog(payload.name, "start", "recorded", Date.now() - t0, { level, file: base, parallel: payload.parallel !== false, max_rounds: maxRounds, fast, reader_effort: loggedEffort, gate, ...(scoped ? { repair_mode: "scoped", ...secondLog } : {}), out_dir: folder, lineage_base: base0, ...(reason ? { lineage_reset: reason.slice(0, 300) } : {}) });
        return { ok: true, outcome: "recorded", detail: added.out.trim().slice(0, 200), seatsJson, effort: runEffort, outDir: folder, realFile: real, holder: startHolder, lockPathsJson: JSON.stringify(wanted), lineageBase: base0, lineageLimit: limit, journaledDiff: true };
      }),
    );
    if (!start.ok) {
      yield* notifyRunEnd(owner, { outcome: start.outcome, summary: `${base}: ${start.detail}` });
      return { name: payload.name, file, outDir: "", outcome: start.outcome, passed: false, rounds: 0, verifyExit: -1, summary: start.detail };
    }
    outDir = start.outDir;
    realFile = start.realFile;
    holder = start.holder;
    lockPaths = JSON.parse(start.lockPathsJson) as string[];
    lineageBase = start.lineageBase;
    lineageLimit = start.lineageLimit;
    const seats = JSON.parse(start.seatsJson) as SeatModels;
    if (fast && start.effort === null) throw new Error("the fast reader has no effort");
    const readerSeat = fast && start.effort !== null ? fastReaderSeat(seats.builder_small, start.effort) : seats.builder_small;
    const readerEffort = seatEffort(readerSeat); // what the readers run at; logged on every row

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
    let prevRepair: { unapplied: number; result: string } | null = null; // the last scoped repair's unapplied count and result path, set from the step's return so a replay keeps it
    let prevLacking: string[] = []; // the checks that wrote no verdict in the round before: nobody read the file for them, so a diff round gives each a full read
    let lastSha = "";
    let finalVerify = -1;
    let outcome = "max-rounds";
    let lastNote = "";
    let withdrawnTotal = 0; // lines left "not checked" in the file, summed over the repairs; set from step returns, so a replay keeps it
    let carried: { check: string; round: number; lines: string; text: string }[] = []; // TRIVIAL items no repair applied, as last reported, per check; rebuilt from step returns only
    let lineageRounds = lineageBase;
    let roundNotRun = false;
    // The churn judge's input: one entry per round so far, oldest first. Built in the loop from each round's step returns, so a replay keeps earlier rounds.
    let churnRounds: ChurnRoundInput[] = [];
    const churnStep = (stepName: string, rounds: ChurnRoundInput[], isRetry: boolean) =>
      step(
        stepName,
        { returns: Schema.Struct({ verdict: Schema.String, summary: Schema.String, source: Schema.String, error: Schema.optionalKey(Schema.String) }) },
        Effect.gen(function* () {
          const t0 = Date.now();
          const res = yield* Effect.promise(() => runAgentCheckChurn({ bin: churnBin(), kind: "review", rounds }));
          appendLog(payload.name, "churn", res.verdict, Date.now() - t0, {
            round: rounds[rounds.length - 1].round,
            source: res.source,
            summary: res.summary,
            ...(res.error ? { error: res.error } : {}),
            ...(isRetry ? { retry: true } : {}),
          });
          return { verdict: res.verdict, summary: res.summary, source: res.source, ...(res.error ? { error: res.error } : {}) };
        }),
      );
    // A judge that cannot run (source error) is retried once, as a new step; the retry's answer is the one that counts.
    const judgeChurn = (rd: number, rounds: ChurnRoundInput[]) =>
      Effect.gen(function* () {
        const first = yield* churnStep(`churn-r${rd}`, rounds, false);
        if (first.source !== "error") return first;
        return yield* churnStep(`churn-r${rd}-retry`, rounds, true);
      });
    while (round <= maxRounds) {
      const rd = round;
      const roundMark = yield* markStageStart(`mark-r${rd}-start`);
      // A run that lost its lock (a pause longer than the TTL while another launch took the file) stops here, before it can touch the owner's file.
      const lockStep = yield* step(`lock-r${rd}`, { returns: Schema.Struct({ held: Schema.Boolean }) }, Effect.gen(function* () { return { held: touch() }; }));
      if (!lockStep.held) {
        outcome = "lock-lost";
        roundNotRun = true; // round rd never ran: the end row counts the rounds before it
        lastNote = `another run took the lock on ${base}: this run stopped before it could change the file`;
        break;
      }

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
          const readers =
            readPath === "diff-one" && checksForLevel.length > 1 && fullChecks.length === 0
              ? [{ tag: "all", name: readerName(slug, rd, "all"), checks: checksForLevel, full: false }]
              : checksForLevel.map((c) => ({ tag: c, name: readerName(slug, rd, c), checks: [c], full: readPath === "full" || fullChecks.includes(c) }));
          // Residuals of earlier rounds go on the record only for a check that reads a diff now: a full read lists every item again, so its carried ones are dropped.
          if (severityOn) {
            for (const c of checksForLevel) {
              const full = readers.find((r) => r.checks.includes(c))?.full;
              const mine = carried.filter((x) => x.check === c);
              if (!full && mine.length) fs.writeFileSync(path.join(roundDir, `PRIOR-RESIDUALS-${c}.txt`), mine.map((x) => `r${x.round} ${x.check} ${x.lines}: ${x.text}`).join("\n") + "\n", "utf8");
            }
          }
          return { sha, path: readPath, roundDir, diffPath, changed, numberedPath, readersJson: JSON.stringify(readers) };
        }),
      );
      const readers = JSON.parse(prep.readersJson) as { tag: string; name: string; checks: string[]; full: boolean }[];
      // State lives outside the steps, set from what they returned, so a replay that skips a step body still has it.
      if (prep.path === "full") fullBase = path.join(prep.roundDir, base);
      lastSha = prep.sha;
      const fullThisRound = (c: string) => prep.path === "full" || !!readers.find((r) => r.checks.includes(c))?.full;

      // 3. The readers: fresh Haiku builder-seat agents (`builder_small`), in parallel when `parallel` is not false.
      const readEffect = (r: { tag: string; name: string; checks: string[]; full: boolean }) =>
        Effect.gen(function* () {
          const t0 = yield* markStageStart(`mark-r${rd}-${r.tag}-start`);
          const isDiff = prep.path !== "full" && !r.full; // a reader whose check lacked a verdict last round reads the whole file even in a diff round
          const scope =
            !isDiff
              ? `Read the whole file.`
              : `Read only the change: ${prep.diffPath} is the diff (${prep.changed} changed lines) between the last version every reader read whole (${fullBase}) and the file now, ` +
                `plus the rows and files that change touches. The rest of the file was read whole by earlier readers.`;
          const meaning = (c: string) => (fast && isDiff ? DIFF_CHECK_MEANING[c] : CHECK_MEANING[c]);
          const perCheck = r.checks
            .map(
              (c) =>
                `- ${c}: ${meaning(c)}\n  Report: ${path.join(prep.roundDir, "checks", `${c}-r${rd}.md`)} (what you did, then "Repairs": a numbered list, most serious first, each with the exact words to change and the evidence)\n` +
                `  Verdict file for ${c}: ${path.join(prep.roundDir, `VERDICT-${c}-${base}.md`)}`,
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
          const readLim = stageLimit("vouchRead");
          yield* agent(`read-r${rd}-${r.tag}`, {
            project: payload.project,
            model: modelOf(readerSeat),
            title: `Vouch r${rd} ${r.tag}: ${payload.name}`,
            brief:
              `Seat: Builder (small) — ${readerSeat.label}\nBar: ${payload.project} = ${payload.bar}\n${readLim.line}\n\n` +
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
              `then one paragraph of reason. ` +
              (severityOn
                ? `${SEVERITY_RULE} `
                : `PASS means the file can go to the owner as it is for this check: no repair would change a count, a verdict, a fact or what the owner would do. ` +
                  `A FAIL with a clear repair list is a good result; do not pass a file to be kind. `) +
              `You do not record anything: the workflow does, and the file passes only when \`vouch verify\` does.`,
            timeout: readLim.timeout,
          });
          const done = yield* step(
            `log-r${rd}-${r.tag}`,
            { returns: Schema.Struct({ ms: Schema.Number }) },
            Effect.gen(function* () {
              const ms = Date.now() - t0.startedAtMs;
              appendLog(payload.name, "reader", "done", ms, { round: rd, reader: r.name, checks: r.checks, path: prep.path, limit_ms: readLim.ms });
              touch(); // best effort: three serial readers still leave at most one agent step between refreshes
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
          let verdicts = 0;
          for (const r of readers) {
            for (const c of r.checks) {
              if (fs.existsSync(path.join(prep.roundDir, `VERDICT-${c}-${base}.md`))) verdicts += 1;
            }
          }
          if (verdicts === 0) {
            return { verdicts: 0, verifyExit: -1, atLevel: false, detail: "no reader wrote a verdict file", failedJson: "[]", lackingJson: JSON.stringify(checksForLevel) };
          }
          // `vouch run` exits 0 whenever the check ran, pass or fail (it exits non-zero only when it refused to run). The result is in its words, so parse those.
          // A check with no verdict file is not run: it is lacking, and nothing can pass for it.
          const failedRun: string[] = [];
          const lackingRun: string[] = [];
          for (const r of readers) {
            for (const c of r.checks) {
              const verdictFile = path.join(prep.roundDir, `VERDICT-${c}-${base}.md`);
              if (!fs.existsSync(verdictFile)) {
                lackingRun.push(c);
                continue;
              }
              const ran = sh(vouchBin(), [
                "run", c, file, "--by", r.name, "--",
                "python3", "-I", verdictScript, c, "{file}", verdictFile, "--writer", payload.writer.trim(),
                ...(severityOn
                  ? [
                      "--report", path.join(prep.roundDir, "checks", `${c}-r${rd}.md`), "--gate", "severity",
                      ...(fs.existsSync(path.join(prep.roundDir, `PRIOR-RESIDUALS-${c}.txt`)) ? ["--prior-residuals", path.join(prep.roundDir, `PRIOR-RESIDUALS-${c}.txt`)] : []),
                    ]
                  : []),
              ]);
              const said = new RegExp(`: ${c} (passed|failed) \\(command exited (\\d+)`).exec(ran.out);
              if (ran.code !== 0 || !said || said[1] !== "passed") failedRun.push(c);
            }
          }
          // One `vouch verify --json` answer: the same records the pass is decided on. Its `sign_off` is the sign-off rule; a lowered file is exit 0 and not a sign-off.
          const vv = yield* Effect.promise(() => vouchVerify(runCommand, vouchBin(), file));
          const json = vv.json;
          const failedSeen = Array.isArray(json?.failed) ? (json?.failed as string[]) : [];
          const lackingSeen = Array.isArray(json?.lacking) ? (json?.lacking as string[]) : [];
          const failedAll = Array.from(new Set([...failedRun, ...failedSeen]));
          const lackingAll = Array.from(new Set([...lackingRun, ...lackingSeen])).filter((c) => !failedAll.includes(c));
          const atLevel = level === "sign-off"
            ? vv.code === 0 && json?.sign_off === true
            : vv.code === 0 && json?.state === "passed" && json?.level === "answer";
          return { verdicts, verifyExit: vv.code ?? -1, atLevel, detail: vv.detail.slice(0, 400), failedJson: JSON.stringify(atLevel ? [] : failedAll), lackingJson: JSON.stringify(atLevel ? [] : lackingAll) };
        }),
      );

      const failedNow = JSON.parse(rec.failedJson) as string[];
      const lackingNow = JSON.parse(rec.lackingJson) as string[];
      const logged = yield* step(
        `log-r${rd}-round`,
        {
          returns: Schema.Struct({
            ok: Schema.Boolean, material: Schema.Number, trivial: Schema.Number, open: Schema.Number, conflicts: Schema.Number,
            repeatedJson: Schema.String, unappliedJson: Schema.String, launches: Schema.Number, lineageNow: Schema.Number, findingsJson: Schema.String,
          }),
        },
        Effect.gen(function* () {
          const wall = Date.now() - roundMark.startedAtMs;
          const parsed = parseReports(verdictScript, file, checksForLevel.map((c) => path.join(prep.roundDir, "checks", `${c}-r${rd}.md`)));
          const material = parsed?.material ?? 0;
          const trivial = parsed?.trivial ?? 0;
          // open = what still blocks a pass: material and untagged items of failed checks, a failed check whose report gave no item, a lacking check. gate "all": every item.
          let open = 0;
          if (!rec.atLevel) {
            for (const c of failedNow) {
              const its = parsed?.checks[c]?.items || [];
              const n = severityOn ? its.filter((i) => i.severity !== "trivial").length : its.length;
              open += Math.max(n, 1);
            }
            open += lackingNow.length;
          }
          const unapplied = (parsed ? Object.entries(parsed.checks) : []).flatMap(([c, v]) => v.items.filter((i) => i.severity === "trivial" && !i.colocated).map((i) => ({ check: c, round: rd, lines: linesLabel(i), text: oneLine(i.text, 160) })));
          const decided = rec.verdicts > 0 && !(rec.verifyExit === 0 && !rec.atLevel);
          let repeated: { cell: number; n: number }[] = [];
          let launches = 1;
          if (decided) {
            const lineageRow = {
              t: "round", file: realFile, run: payload.name, holder, round: rd, lineage_round: lineageBase + rd, max_rounds: maxRounds, outcome: rec.atLevel ? "pass" : "not-passed", dropped: parsed?.dropped ?? 0,
              material, trivial, open, cells: parsed?.cells ?? [], conflicts: parsed?.conflicts.length ?? 0, ...(bench ? { bench: true } : {}),
            };
            // The cells raised in 2 or more rounds, counting this row, go on the row itself so the log shows churn without a recount.
            const withThis = lineageState([...readLineage(stateDir), lineageRow], realFile, maxRounds);
            appendLineage(stateDir, { ...lineageRow, repeated_cells: withThis.repeated.map((x) => x.cell) });
            const st = lineageState(readLineage(stateDir), realFile, maxRounds);
            repeated = st.repeated;
            launches = Math.max(1, st.launches);
          }
          touch();
          let driftNoted = 0; // headings "Drift (not repairs)" in this round's reports: drift is never silently dropped
          for (const c of checksForLevel) {
            try {
              const text = fs.readFileSync(path.join(prep.roundDir, "checks", `${c}-r${rd}.md`), "utf8");
              driftNoted += (text.match(/^#+\s*Drift \(not repairs\)/gim) || []).length;
            } catch {
              // no report: nothing to count
            }
          }
          const summed = readerMs.reduce((a, b) => a + b, 0);
          appendLog(payload.name, "round", rec.atLevel ? "pass" : "not-passed", wall, {
            round: rd,
            dropped: parsed?.dropped ?? 0,
            path: prep.path,
            fast,
            reader_effort: readerEffort,
            drift_noted: driftNoted,
            gate,
            material,
            trivial,
            repeated_cells: repeated.map((x) => x.cell),
            conflicts: parsed?.conflicts.length ?? 0,
            readers: readers.length,
            parallel: wantParallel,
            summed_reader_ms: summed,
            speedup: wall > 0 && summed > 0 ? Math.round((summed / wall) * 100) / 100 : null,
            changed_lines: prep.changed,
            full_read_checks: readers.filter((r) => r.full && prep.path !== "full").flatMap((r) => r.checks),
            verify_exit: rec.verifyExit,
            at_level: rec.atLevel,
            verdicts: rec.verdicts,
            ...(prevRepair ? { prev_repair_unapplied: prevRepair.unapplied, prev_repair_result: prevRepair.result } : {}),
          });
          return { ok: true, material, trivial, open, conflicts: parsed?.conflicts.length ?? 0, repeatedJson: JSON.stringify(repeated), unappliedJson: JSON.stringify(unapplied), launches, lineageNow: lineageBase + rd, findingsJson: JSON.stringify(findingsOf(parsed)) };
        }),
      );
      if (severityOn) {
        const unapplied = JSON.parse(logged.unappliedJson) as typeof carried;
        const kept = carried.filter((x) => !fullThisRound(x.check));
        const seen = new Set(kept.map((x) => x.text));
        carried = [...kept, ...unapplied.filter((x) => !seen.has(x.text))].slice(0, 50);
      }

      finalVerify = rec.verifyExit;
      lastNote = rec.detail;
      if (rec.verdicts > 0 && !(rec.verifyExit === 0 && !rec.atLevel)) lineageRounds = lineageBase + rd; // a round that reached a verdict decision counts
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
      // The churn judge: every round goes into its input, oldest first, with its findings and its diff from the round before (empty on round 1).
      // From round 2 on it judges: a reversal of an earlier repair stops the run on the first reversal. progress goes on; churn and uncertain stop.
      // The copies are the ones prepare-r${rd} archived in OUT/rN/, so the diff is between two real files.
      // From `journaledDiff` on the diff is journaled (`churn-diff-rN`), so a replay reads the recorded diff and runs no second one.
      const prevCopy = rd > 1 ? path.join(outDir, `r${rd - 1}`, base) : "";
      let diffText = "";
      if (prevCopy && start.journaledDiff) {
        diffText = (yield* step(
          `churn-diff-r${rd}`,
          { returns: Schema.Struct({ diff: Schema.String }) },
          Effect.gen(function* () {
            return { diff: sh("diff", ["-u", prevCopy, path.join(prep.roundDir, base)]).out };
          }),
        )).diff;
      } else if (prevCopy) {
        diffText = sh("diff", ["-u", prevCopy, path.join(prep.roundDir, base)]).out; // a run journaled before journaledDiff keeps its live diff
      }
      const findings = JSON.parse(logged.findingsJson) as string[];
      churnRounds = [...churnRounds, { round: rd, findings, diff: diffText, diffStat: `${changedLines(diffText)} lines changed` }];
      if (rd >= 2) {
        const judged = yield* judgeChurn(rd, churnRounds);
        if (judged.verdict !== "progress") {
          outcome = judged.source === "error" ? "churn-error" : "churn";
          lastNote = judged.error ?? judged.summary;
          break;
        }
      }
      if (lineageRounds >= lineageLimit && logged.open > 0) {
        outcome = "non-converging";
        lastNote = nonConvergingText(lineageRounds, logged.launches, JSON.parse(logged.repeatedJson));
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
      const reportOf = (c: string) => path.join(prep.roundDir, "checks", `${c}-r${rd}.md`);
      // severity gate: the brief is built by code from the parsed items, in a journaled step (it also checks the lock before the repair agent can rewrite the file)
      const planPath = path.join(prep.roundDir, "REPAIR-PLAN.json");
      const resultPath = path.join(prep.roundDir, "REPAIR-RESULT.md");
      const preCopy = path.join(prep.roundDir, `REPAIR-PRE-${base}`);
      const readCopy = path.join(prep.roundDir, base); // the archived as-read copy: the restore point when plan or scope fails
      const planNames = [...failedChecks, ...lackingChecks].join(", ");
      const repairCounts = (plan: RepairPlan | null, res: ScopeOut | null) => ({
        mechanical_applied: plan?.mechanical_applied.length ?? 0, agent_items: plan?.agent_items.length ?? 0, unapplied: res?.unapplied.length ?? 0, out_of_scope_reverted: res?.out_of_scope_reverted ?? 0,
        uncited: plan?.uncited.length ?? 0, conflict_skipped: plan?.conflict_skipped.length ?? 0, not_applied_no_anchor: plan?.not_applied_no_anchor.length ?? 0, already_applied: plan?.already_applied.length ?? 0,
        unscoped_checks: plan?.unscoped_checks.length ?? 0, repair_mode: "scoped", ...secondLog,
      });
      const built = yield* step(
        `prepare-repair-r${rd}`,
        { returns: Schema.Struct({ held: Schema.Boolean, ok: Schema.Boolean, detail: Schema.String, text: Schema.String, path: Schema.String, planJson: Schema.String }) },
        Effect.gen(function* () {
          const held = touch();
          if (!severityOn) return { held, ok: true, detail: "", text: "", path: "", planJson: "" };
          if (scoped && !held) return { held, ok: true, detail: "", text: "", path: "", planJson: "" }; // the lock is checked before `plan` can rewrite the file
          if (!scoped) {
            const parsed = parseReports(verdictScript, file, checksForLevel.map((c) => reportOf(c)));
            const text = buildRepairBrief(parsed, failedChecks, lackingChecks, reportOf, (c) => path.join(prep.roundDir, `VERDICT-${c}-${base}.md`));
            const bp = path.join(prep.roundDir, "REPAIR-BRIEF.md");
            fs.writeFileSync(bp, text + "\n", "utf8");
            return { held, ok: true, detail: "", text, path: bp, planJson: "" };
          }
          const beforePlan = fs.readFileSync(file); // `plan` refuses a file someone else edited since the readers read it; that edit is theirs and must survive a failed plan
          const planned = sh("python3", ["-I", scopeScript, "plan", "--file", file, "--source", path.join(prep.roundDir, base), "--reports", ...checksForLevel.map((c) => reportOf(c)),
            "--failed", failedChecks.join(","), "--lacking", lackingChecks.join(","), "--pre", preCopy, "--out", planPath]);
          let plan: RepairPlan | null = null;
          if (planned.code === 0) {
            try { plan = JSON.parse(planned.out.trim().split("\n").pop() || "") as RepairPlan; } catch { plan = null; }
          }
          if (!plan) {
            const why = planned.code !== 0 ? `repair_scope.py plan exited ${planned.code}: ${planned.out.trim().split("\n").pop()?.slice(0, 200) ?? ""}` : "repair_scope.py plan printed no readable plan";
            // whatever `plan` did to the file is undone. When the file was this run's own bytes (as read, or the result an earlier try computed) it goes back to the bytes the readers read, not the half-built result;
            // when it held someone else's edit, only a change `plan` itself made is undone and that edit stays.
            const own = (f: string) => fs.existsSync(f) && sha256(f) === crypto.createHash("sha256").update(beforePlan).digest("hex");
            if (own(readCopy) || own(preCopy)) { if (fs.existsSync(readCopy)) fs.copyFileSync(readCopy, file); }
            else if (!fs.readFileSync(file).equals(beforePlan)) fs.writeFileSync(file, beforePlan);
            appendLog(payload.name, "repair", "plan-failed", Date.now() - repairMark.startedAtMs, { round: rd, reason: why, checks: [...failedChecks, ...lackingChecks], ...repairCounts(null, null) });
            return { held, ok: false, detail: why, text: "", path: "", planJson: "" };
          }
          const bp = path.join(prep.roundDir, "REPAIR-BRIEF.md");
          const text = buildScopedBrief(plan, reportOf);
          fs.writeFileSync(bp, text + "\n", "utf8");
          return { held, ok: true, detail: "", text, path: bp, planJson: JSON.stringify(plan) };
        }),
      );
      if (!built.held) {
        outcome = "lock-lost";
        lastNote = `another run took the lock on ${base}: this run stopped before the repair, so the file is as the readers saw it`;
        break;
      }
      if (!built.ok) {
        outcome = "repair-failed";
        lastNote = `not repaired: ${built.detail}; no repair was scoped for ${planNames}`;
        break;
      }
      const plan = built.planJson ? (JSON.parse(built.planJson) as RepairPlan) : null;
      const listed = (fast ? [...failedChecks, ...lackingChecks] : []).map((c) =>
        failedChecks.includes(c)
          ? fs.existsSync(reportOf(c))
            ? `- ${c} failed: apply the "Repairs" list of ${reportOf(c)}`
            : `- ${c} failed and its reader left no report: read ${path.join(prep.roundDir, `VERDICT-${c}-${base}.md`)} and fix what it says`
          : fs.existsSync(reportOf(c))
            ? `- ${c} has no verdict: apply the "Repairs" list of ${reportOf(c)}`
            : `- ${c} has no verdict and no report: nothing to apply for it`,
      );
      prevReports = scoped ? [] : severityOn ? [built.path] : fast ? [...failedChecks, ...lackingChecks].map(reportOf).filter((f) => fs.existsSync(f)) : [];
      prevLacking = fast ? lackingChecks : [];
      const repairInput = scoped
        ? `File: ${file}\nThe repairs to apply, built from the readers' reports and the plan code made (the full brief is ${built.path}). Apply only the items listed under "Sent to the repairer" and nothing else: an item in any other section was applied by code, judged trivial, skipped on purpose or has nothing to apply.\n${built.text}\nWhere it stands: ${rec.detail}\n\n`
        : severityOn
        ? `File: ${file}\nThe repairs to apply, built from the readers' reports (the full brief is ${built.path}). Apply these and nothing else: an item a report lists but this brief leaves out was judged trivial and stays unfixed on purpose.\n${built.text}\nWhere it stands: ${rec.detail}\n\n`
        : fast && listed.length
        ? `File: ${file}\nOnly these checks need a repair (each report ends with a numbered "Repairs" list, most serious first); the other checks passed and need nothing:\n${listed.join("\n")}\nWhere it stands: ${rec.detail}\n\n`
        : `File: ${file}\nRound ${rd} reports (each ends with a numbered "Repairs" list, most serious first): ${path.join(prep.roundDir, "checks")}\n` +
          `Verdict files for the round: ${prep.roundDir}\nWhere it stands: ${rec.detail}\n\n`;
      const repairLim = stageLimit("vouchRepair");
      if (!scoped || (plan?.agent_items.length ?? 0) > 0) yield* agent(`repair-r${rd}`, {
        project: payload.project,
        model: modelOf(seats.builder),
        title: `Vouch repair r${rd}: ${payload.name}`,
        brief:
          `Seat: Builder — ${seats.builder.label}\nBar: ${payload.project} = ${payload.bar}\n${repairLim.line}\n\n` +
          `You repair a file that did not pass its vouch checks. Your name is: ${repairName}. You are not its writer and not a reader.\n` +
          repairInput +
          (scoped ? `Apply only the items listed above, to ${file} in place, and nothing else. Name which finding each change fixes in your reply. ` : `Apply the repairs of every check that failed or is lacking, to ${file} in place, and nothing else. Name which finding each change fixes in your reply. `) +
          `Do not write verdict files or run vouch: the workflow records the new bytes and fresh readers check them.` +
          (scoped ? `\n\n${SCOPED_REPAIR}` : fast ? `\n\n${severityOn ? SURGICAL_REPAIR_SEVERITY : SURGICAL_REPAIR}` : "") +
          contextBlock,
        timeout: repairLim.timeout,
      });
      type Repaired = { changed: boolean; detail: string; held: boolean; unappliedJson: string; resultPath: string };
      const scopeCall = (): { res: ScopeOut | null; err: string } => {
        const scopedRun = sh("python3", ["-I", scopeScript, "scope", "--file", file, "--pre", preCopy, "--plan", planPath, "--result", resultPath]);
        if (scopedRun.code !== 0) return { res: null, err: `repair_scope.py scope exited ${scopedRun.code}: ${scopedRun.out.trim().split("\n").pop()?.slice(0, 200) ?? ""}` };
        try { return { res: JSON.parse(scopedRun.out.trim().split("\n").pop() || "") as ScopeOut, err: "" }; } catch { return { res: null, err: "repair_scope.py scope printed no readable result" }; }
      };
      let repaired: Repaired;
      if (!secondOn) {
      repaired = yield* step(
        `after-repair-r${rd}`,
        { returns: Schema.Struct({ changed: Schema.Boolean, detail: Schema.String, held: Schema.Boolean, unappliedJson: Schema.String, resultPath: Schema.String }) },
        Effect.gen(function* () {
          const t0 = Date.now();
          let res: ScopeOut | null = null;
          const scopeFailed = (why: string) => {
            if (fs.existsSync(readCopy)) fs.copyFileSync(readCopy, file); // the code's own edits are not recorded either, so the file goes back to what the readers read
            appendLog(payload.name, "repair", "scope-failed", Date.now() - repairMark.startedAtMs, { round: rd, reason: why, ...repairCounts(plan, null) });
            return { changed: false, detail: `not recorded: ${why}; the file is as the readers read it (${planNames})`, held: true, unappliedJson: "[]", resultPath: "" };
          };
          if (scoped && plan) {
            if (!touch()) { // the lock is checked before `scope` can rewrite the file
              appendLog(payload.name, "repair", "lock-lost", Date.now() - repairMark.startedAtMs, { round: rd, ...repairCounts(plan, null) });
              return { changed: false, detail: "", held: false, unappliedJson: "[]", resultPath: "" };
            }
            const called = scopeCall();
            if (!called.res) return scopeFailed(called.err);
            res = called.res;
          }
          const extra = scoped && plan ? repairCounts(plan, res) : {};
          if (sha256(file) === lastSha) {
            appendLog(payload.name, "repair", "no-change", Date.now() - repairMark.startedAtMs, { round: rd, ...extra });
            const why = scoped && plan
              ? `the repair left the bytes as they were (applied by code ${plan.mechanical_applied.length}, sent ${plan.agent_items.length}, put back ${res?.out_of_scope_reverted ?? 0}; no cite ${plan.uncited.length}, no anchor ${plan.not_applied_no_anchor.length}, skipped conflict ${plan.conflict_skipped.length}${plan.unscoped_checks.length ? `; no scope for ${plan.unscoped_checks.join(", ")}` : ""})`
              : "the repair left the bytes as they were";
            return { changed: false, detail: why, held: true, unappliedJson: "[]", resultPath: scoped && plan ? resultPath : "" };
          }
          // The repairer is credited only when its edits survived the scope check; code alone changed the file otherwise.
          const by = scoped && plan && (plan.agent_items.length === 0 || sha256(file) === sha256(preCopy)) ? `vouch-apply-${slug}-r${rd}` : repairName;
          const added = sh(vouchBin(), ["add", file, "--by", by, "--level", level]);
          const atLevel = added.code === 0 && added.out.includes(` at level ${level} (`);
          appendLog(payload.name, "repair", atLevel ? "recorded" : "add-failed", Date.now() - repairMark.startedAtMs, { round: rd, record_ms: Date.now() - t0, ...extra, limit_ms: repairLim.ms });
          touch();
          return { changed: atLevel, detail: added.out.trim().slice(0, 200), held: true, unappliedJson: JSON.stringify(res?.unapplied ?? []), resultPath: scoped && plan ? resultPath : "" };
        }),
      );
      } else if (plan) {
        // The second read (scoped, fast): the repaired bytes are recorded only after a fresh reader has confirmed each changed line, and only the confirmed lines are recorded.
        const snapDir = path.join(prep.roundDir, "second-read-snap");
        const snapOf = (n: string) => path.join(snapDir, n);
        const snapNames = [`asread-${base}`, `candidate-${base}`, "REPAIR-PLAN.json", "REPAIR-BRIEF.md", "REPAIR-RESULT.md"];
        const verdictPath = path.join(prep.roundDir, "SECOND-READ.md");
        const diffFile = path.join(prep.roundDir, "SECOND-READ.diff");
        const linesFile = path.join(prep.roundDir, "SECOND-READ-LINES.md");
        const secondName = readerName(slug, rd, "second");
        const scopedStep = yield* step(
          `scope-r${rd}`,
          {
            returns: Schema.Struct({
              stop: Schema.String, detail: Schema.String, resJson: Schema.String, needsRead: Schema.Boolean, by: Schema.String, judged: Schema.Number, shasJson: Schema.String, asReadB64: Schema.String,
            }),
          },
          Effect.gen(function* () {
            const blank = { stop: "", detail: "", resJson: "null", needsRead: false, by: repairName, judged: 0, shasJson: "{}", asReadB64: "" };
            if (!touch()) { // the lock is checked before `scope` can rewrite the file
              appendLog(payload.name, "repair", "lock-lost", Date.now() - repairMark.startedAtMs, { round: rd, ...repairCounts(plan, null) });
              return { ...blank, stop: "lock-lost" };
            }
            const called = scopeCall();
            if (!called.res) {
              if (fs.existsSync(readCopy)) fs.copyFileSync(readCopy, file); // the code's own edits are not recorded either, so the file goes back to what the readers read
              appendLog(payload.name, "repair", "scope-failed", Date.now() - repairMark.startedAtMs, { round: rd, reason: called.err, ...repairCounts(plan, null) });
              return { ...blank, stop: "failed", detail: `not recorded: ${called.err}; the file is as the readers read it (${planNames})` };
            }
            const res = called.res;
            const resJson = JSON.stringify(res);
            if (sha256(file) === lastSha) return { ...blank, resJson }; // nothing changed: nothing to read
            const by = plan.agent_items.length === 0 || sha256(file) === sha256(preCopy) ? `vouch-apply-${slug}-r${rd}` : repairName;
            const failClosed = (reason: string, restore: boolean) => {
              if (restore && fs.existsSync(readCopy) && sha256(readCopy) === lastSha) fs.copyFileSync(readCopy, file);
              appendLog(payload.name, "repair", "second-read-failed", Date.now() - repairMark.startedAtMs, { round: rd, reason, ...repairCounts(plan, res) });
              return { ...blank, stop: "failed", resJson, detail: `not recorded: ${reason}; the file is as the readers read it (${planNames})` };
            };
            if (!fs.existsSync(readCopy) || sha256(readCopy) !== lastSha) return failClosed("as-read copy changed", false);
            fs.rmSync(snapDir, { recursive: true, force: true });
            fs.rmSync(verdictPath, { force: true }); // a stale verdict file is never read
            fs.mkdirSync(snapDir, { recursive: true });
            fs.copyFileSync(readCopy, snapOf(snapNames[0]));
            fs.copyFileSync(file, snapOf(snapNames[1]));
            for (const [n, src] of [[snapNames[2], planPath], [snapNames[3], built.path], [snapNames[4], resultPath]] as const) if (fs.existsSync(src)) fs.copyFileSync(src, snapOf(n));
            const d = sh("diff", ["-u", snapOf(snapNames[0]), snapOf(snapNames[1])]); // exit 0 = identical, 1 = differ, >=2 = error
            if (d.code !== 0 && d.code !== 1) return failClosed(`diff exited ${d.code}`, true);
            fs.writeFileSync(diffFile, d.out, "utf8");
            const listed = sh("python3", ["-I", scopeScript, "confirm", "--pre", snapOf(snapNames[0]), "--post", snapOf(snapNames[1]), "--list", linesFile]);
            if (listed.code !== 0) return failClosed(`repair_scope.py confirm --list exited ${listed.code}`, true);
            let judged = 0;
            try { judged = (JSON.parse(listed.out.trim().split("\n").pop() || "") as { keys: string[] }).keys.length; } catch { return failClosed("repair_scope.py confirm --list printed no readable keys", true); }
            const shas: Record<string, string> = {};
            for (const n of snapNames) if (fs.existsSync(snapOf(n))) shas[n] = sha256(snapOf(n));
            return { ...blank, resJson, needsRead: true, by, judged, shasJson: JSON.stringify(shas), asReadB64: fs.readFileSync(snapOf(snapNames[0])).toString("base64") };
          }),
        );
        let secondMs = 0;
        if (scopedStep.needsRead) {
          const secondStart = yield* markStageStart(`mark-r${rd}-second-read-start`);
          const perCheck = checksForLevel.map((c) => `- ${c}: ${DIFF_EVIDENCE[c]}${DIFF_TAIL[c]}`).join("\n");
          const secondLim = stageLimit("vouchSecondRead");
          yield* agent(`second-read-r${rd}`, {
            project: payload.project,
            model: modelOf(readerSeat),
            title: `Vouch r${rd} second read: ${payload.name}`,
            brief:
              `Seat: Builder (small) — ${readerSeat.label}\nBar: ${payload.project} = ${payload.bar}\n${secondLim.line}\n\n` +
              `You are a fresh vouch reader, the second read of a repair. You wrote none of the file, you did not repair it and you read none of the round's checks.\n` +
              `Your reader name is: ${secondName}\n` +
              `Repaired file (the candidate; read it, do not edit it): ${file}\n` +
              `The file as the round's readers read it: ${readCopy}\n` +
              `The diff from that copy to the repaired file: ${diffFile}\n` +
              `A line-numbered copy of the file as read (use it for the numbers of the keys; do not run \`nl\` or \`sed\` on the report): ${prep.numberedPath}\n` +
              `The keys of the changed lines, one per line (\`Line N\` is line N of the file as read; \`After line N\` is a block inserted after line N, 0 being the top): ${linesFile}\n\n` +
              `Your job: for each key, say whether the change stands. The change was written by a reader and applied or edited by a repairer, and nobody who did not write it has checked it. Check it, with the check wording of a diff round:\n${perCheck}\n` +
              `Where the wording above says FAIL, the row is WITHDRAW. Open the evidence for every statement the diff adds or changes and check every particular of it yourself; a line you cannot check against evidence you opened is WITHDRAW. ` +
              `If a change makes another line of the file stale (a count, a cite or a statement that the new text no longer matches), say so in the reason of that row; still judge each line on its own evidence, and a change that stands is CONFIRMED.\n` +
              contextBlock +
              instructionBlock +
              `\nShared context, already copied for you: ${manifestPath} (read the manifest first; do not re-open what it already holds). ${BATCH_RULE}.\n${SNAPSHOT_POLICY}\n` +
              `\nWrite exactly one file: ${verdictPath}. It holds one row per key of ${linesFile}, each row on its own line, in this form and no other: \`Line N: CONFIRMED\` or \`Line N: WITHDRAW <one short reason>\` (\`After line N: ...\` for an inserted block). ` +
              `A key with no row counts as WITHDRAW. Write no Repairs list and no replacement text. Change nothing except that file: not the repaired file, not the copy as read, not any other file. You do not record anything: the workflow does.`,
            timeout: secondLim.timeout,
          });
          const logged2 = yield* step(
            `log-r${rd}-second-read`,
            { returns: Schema.Struct({ ms: Schema.Number }) },
            Effect.gen(function* () {
              const ms = Date.now() - secondStart.startedAtMs;
              appendLog(payload.name, "reader", "done", ms, { round: rd, reader: secondName, checks: checksForLevel, path: "second-read", limit_ms: secondLim.ms });
              touch();
              return { ms };
            }),
          );
          secondMs = logged2.ms;
        }
        repaired = yield* step(
          `after-repair-r${rd}`,
          {
            returns: Schema.Struct({
              changed: Schema.Boolean, detail: Schema.String, held: Schema.Boolean, unappliedJson: Schema.String, resultPath: Schema.String, withdrawn: Schema.Number, withdrawnLines: Schema.Number,
            }),
          },
          Effect.gen(function* () {
            const t0 = Date.now();
            const out = (r: Repaired, withdrawn = 0, withdrawnLines = 0) => ({ ...r, withdrawn, withdrawnLines });
            if (scopedStep.stop === "lock-lost") return out({ changed: false, detail: "", held: false, unappliedJson: "[]", resultPath: "" });
            if (scopedStep.stop) return out({ changed: false, detail: scopedStep.detail, held: true, unappliedJson: "[]", resultPath: "" });
            if (!touch()) { // the lock is checked again before the confirmed bytes are written
              appendLog(payload.name, "repair", "lock-lost", Date.now() - repairMark.startedAtMs, { round: rd, ...repairCounts(plan, null) });
              return out({ changed: false, detail: "", held: false, unappliedJson: "[]", resultPath: "" });
            }
            const res = JSON.parse(scopedStep.resJson) as ScopeOut;
            const tail = (unapplied: PlanKey[], sec: Record<string, unknown>, withdrawn: number, withdrawnLines: number) => {
              const extra = repairCounts(plan, { ...res, unapplied });
              if (sha256(file) === lastSha) {
                appendLog(payload.name, "repair", "no-change", Date.now() - repairMark.startedAtMs, { round: rd, ...extra });
                const why = `the repair left the bytes as they were (applied by code ${plan.mechanical_applied.length}, sent ${plan.agent_items.length}, put back ${res.out_of_scope_reverted}; no cite ${plan.uncited.length}, no anchor ${plan.not_applied_no_anchor.length}, skipped conflict ${plan.conflict_skipped.length}${plan.unscoped_checks.length ? `; no scope for ${plan.unscoped_checks.join(", ")}` : ""})`;
                return out({ changed: false, detail: why, held: true, unappliedJson: "[]", resultPath });
              }
              const added = sh(vouchBin(), ["add", file, "--by", scopedStep.by, "--level", level]);
              const atLevel = added.code === 0 && added.out.includes(` at level ${level} (`);
              appendLog(payload.name, "repair", atLevel ? "recorded" : "add-failed", Date.now() - repairMark.startedAtMs, { round: rd, record_ms: Date.now() - t0, ...extra, ...sec, limit_ms: repairLim.ms });
              touch();
              return out({ changed: atLevel, detail: added.out.trim().slice(0, 200), held: true, unappliedJson: JSON.stringify(unapplied), resultPath }, withdrawn, withdrawnLines);
            };
            if (!scopedStep.needsRead) return tail(res.unapplied, {}, 0, 0);
            const asRead = Buffer.from(scopedStep.asReadB64, "base64");
            const failed = (reason: string, more: Record<string, unknown> = {}) => {
              fs.writeFileSync(file, asRead); // the as-read bytes, from the journaled copy: nothing the second reader touched is recorded
              appendLog(payload.name, "repair", "second-read-failed", Date.now() - repairMark.startedAtMs, {
                round: rd, reason, ...repairCounts(plan, res), changed_lines_judged: scopedStep.judged, confirmed: 0, withdrawn: 0, withdrawn_lines: [], second_read_no_verdict: reason === "no verdict file" ? scopedStep.judged : 0, second_read_ms: secondMs, ...more,
              });
              return out({ changed: false, detail: `not recorded: ${reason}; the file is as the readers read it (${planNames})`, held: true, unappliedJson: "[]", resultPath });
            };
            // The second reader could write: every file `confirm` trusts is its private copy, and each copy must still hold the bytes the step took.
            const shas = JSON.parse(scopedStep.shasJson) as Record<string, string>;
            const changedSnap = Object.keys(shas).filter((n) => !fs.existsSync(snapOf(n)) || sha256(snapOf(n)) !== shas[n]);
            const restoredAsRead = !fs.existsSync(readCopy) || sha256(readCopy) !== lastSha;
            if (restoredAsRead) fs.writeFileSync(readCopy, asRead); // the archive is put back from the journaled bytes; this alone is not a failure
            if (changedSnap.length) return failed("tampered", { tampered: changedSnap, ...(restoredAsRead ? { as_read_restored: true } : {}) });
            if (!fs.existsSync(verdictPath)) return failed("no verdict file", restoredAsRead ? { as_read_restored: true } : {});
            for (const [n, dest] of [[snapNames[2], planPath], [snapNames[3], built.path], [snapNames[4], resultPath]] as const) if (fs.existsSync(snapOf(n))) fs.copyFileSync(snapOf(n), dest); // the live copies a reader may have edited are set back
            const c = sh("python3", ["-I", scopeScript, "confirm", "--pre", snapOf(snapNames[0]), "--post", snapOf(snapNames[1]), "--file", file, "--plan", snapOf(snapNames[2]), "--verdicts", verdictPath,
              "--brief-in", snapOf(snapNames[3]), "--brief", built.path, "--result-in", snapOf(snapNames[4]), "--result", resultPath]);
            let conf: { judged: number; confirmed: number; withdrawn: number; withdrawn_lines: number[]; no_verdict: number; withdrawn_items: PlanKey[] } | null = null;
            if (c.code === 0) { try { conf = JSON.parse(c.out.trim().split("\n").pop() || ""); } catch { conf = null; } }
            if (!conf) return failed(c.code === 0 ? "repair_scope.py confirm printed no readable result" : `repair_scope.py confirm exited ${c.code}: ${c.out.trim().split("\n").pop()?.slice(0, 200) ?? ""}`, restoredAsRead ? { as_read_restored: true } : {});
            const gone = new Set(conf.withdrawn_items.map(keyLabel));
            const unapplied = res.unapplied.filter((u) => !gone.has(keyLabel(u))); // an item whose change was taken out is not "unapplied": it is listed as withdrawn
            return tail(unapplied, {
              changed_lines_judged: conf.judged, confirmed: conf.confirmed, withdrawn: conf.withdrawn, withdrawn_lines: conf.withdrawn_lines, second_read_no_verdict: conf.no_verdict, second_read_ms: secondMs,
              ...(restoredAsRead ? { as_read_restored: true } : {}),
            }, conf.withdrawn, conf.withdrawn_lines.length);
          }),
        );
        withdrawnTotal += (repaired as Repaired & { withdrawn?: number; withdrawnLines?: number }).withdrawnLines ?? 0;
      } else {
        repaired = { changed: false, detail: "no repair plan", held: true, unappliedJson: "[]", resultPath: "" };
      }
      if (!repaired.held) {
        outcome = "lock-lost";
        lastNote = `another run took the lock on ${base}: this run stopped before it changed the file again`;
        break;
      }
      if (scoped && plan) {
        prevReports = [built.path, repaired.resultPath].filter((f) => f && fs.existsSync(f));
        prevRepair = { unapplied: (JSON.parse(repaired.unappliedJson) as PlanKey[]).length, result: repaired.resultPath };
      }
      if (!repaired.changed) {
        outcome = "repair-failed";
        lastNote = repaired.detail;
        break;
      }
      round += 1;
    }

    const rounds = roundNotRun ? round - 1 : Math.min(round, maxRounds);
    const passed = outcome === "passed" && finalVerify === 0; // the only way to true: `vouch verify` exited 0 with the words of a pass at the level asked for
    yield* step(
      `finish-r${rounds}`,
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        // `fp` is the file's sha256 as it stands now, cut to 12 hex digits as vouch.jsonl cuts it: the key that joins this row to the `verify` row of the same bytes.
        const fp = fs.existsSync(file) ? sha256(file).slice(0, 12) : undefined;
        appendLog(payload.name, "end", outcome, Date.now() - runStart.startedAtMs, {
          rounds, verify_exit: finalVerify, passed, level, file: base, fast, reader_effort: readerEffort, gate, out_dir: outDir,
          residuals: carried.map((x) => `r${x.round} ${x.check} ${x.lines}: ${x.text}`), lineage_rounds: lineageRounds, ...(secondOn ? { withdrawn: withdrawnTotal } : {}), ...(fp ? { fp } : {}),
        });
        appendLineage(stateDir, { t: "end", file: realFile, run: payload.name, holder, outcome, lineage_rounds: lineageRounds, ...(bench ? { bench: true } : {}) });
        releaseLocks(lockPaths, holder);
        return { ok: true };
      }),
    );
    const withdrawnNote = withdrawnTotal > 0 ? `; ${withdrawnTotal} line${withdrawnTotal === 1 ? "" : "s"} not checked` : "";
    const residualNote = carried.length ? `; ${carried.length} trivial finding(s) left unfixed, as reported, listed on the sign-off record` : "";
    const result = {
      name: payload.name,
      file,
      outDir,
      outcome: passed ? "passed" : outcome === "passed" ? "verify-not-zero" : outcome,
      passed,
      rounds,
      verifyExit: finalVerify,
      summary: passed ? `vouch run reached level ${level} in ${rounds} round(s)${withdrawnNote}${residualNote}` : lastNote.slice(0, 300),
    };
    yield* notifyRunEnd(owner, { outcome: result.outcome, summary: `${base}: ${result.summary}` });
    return result;
  }),
);
