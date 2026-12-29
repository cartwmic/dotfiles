// Pure approval contract. Storage, the decision inbox and Main are adapters.
import { createHash } from "node:crypto";

export type Intent = {
  repo: string;
  source: string;
  lines: string[];
  exclusions: string[];
  plane: string;
  design: string;
  exceptions: string[];
  /** What the owner will be able to do. Absent only on intents approved before the field existed. */
  examples?: string[];
  jobs?: Array<{ title: string; owner?: string; day?: string }>;
  /** What the owner's card advises. It is not hashed, and only `change intent --ask` needs it. */
  recommendation?: string;
};
export type RecordFile = Intent & { sha256: string; card: string };
export type Card = {
  id: string;
  key: string;
  decision: string;
  choices: string[];
  choice: string;
  answeredBy: string;
  reason?: string;
  ownerMessage?: string;
  messageText?: string;
};

export function requireText(value: unknown, field: string): asserts value is string {
  if (typeof value !== "string" || !value.trim() || /[\r\n]/.test(value)) throw Error("Expected " + field);
}

/** The `Plane:` line for an item given as its key, that line or its link. Anything else stays as it is, and `intentBody` refuses it. */
export function planeLine(given: unknown): unknown {
  const key = /^(?:plane:)?\s*(?:https?:\/\/\S+\/)?([a-z][a-z0-9]*-[1-9]\d*)\/?$/i.exec(String(given).trim())?.[1];
  return key ? "Plane: " + key.toUpperCase() : given;
}

export function intentBody(input: Intent): string {
  const { repo, source, lines, exclusions, plane, design, exceptions, examples } = input;
  requireText(repo, "owner/repo");
  if (!/^[\w-]+\/[\w.-]+$/.test(repo) || /\/\.{1,2}$/.test(repo)) throw Error("Expected owner/repo");
  requireText(source, "owner ask or message ID");
  if (!Array.isArray(lines) || !lines.length) throw Error("Copy numbered owner lines verbatim");
  lines.forEach((line, i) => {
    requireText(line, "numbered owner line");
    if (!line.startsWith((i + 1) + ". ") || !line.slice(line.indexOf(" ") + 1).trim()) {
      throw Error("Expected consecutive numbered owner lines starting at 1.");
    }
  });
  if (!Array.isArray(exclusions)) throw Error("List exclusions explicitly, [] for none");
  exclusions.forEach(line => requireText(line, "exclusion"));
  requireText(plane, "Plane: PROJ-N");
  if (!/^Plane: [A-Z][A-Z0-9]*-[1-9]\d*$/.test(plane)) throw Error("Expected Plane: PROJ-N");
  requireText(design, "design line");
  if (!/^design: (reviewed [\w.:-]+|skipped \S.*)$/.test(design) || /[.?!]\s+\S/.test(design)) {
    throw Error("Use design: reviewed <id> or design: skipped <one reversible sentence>");
  }
  if (!Array.isArray(exceptions) || exceptions.some(v =>
    !["spend", "protected-paths", "one-way-door", "work-machine"].includes(v))) {
    throw Error("Declare authorization exceptions, [] for none");
  }
  if (examples !== undefined) {
    if (!Array.isArray(examples) || !examples.length) throw Error("List examples: plain sentences on what the owner will be able to do");
    examples.forEach(example => requireText(example, "one plain sentence per example"));
  }
  const jobs = input.jobs;
  if (jobs !== undefined) {
    if (!Array.isArray(jobs)) throw Error("List new jobs only");
    const titles = new Set<string>();
    for (const job of jobs) {
      requireText(job?.title, "new job title");
      const title = job.title.trim().toLowerCase();
      if (titles.has(title)) throw Error("List each new job once");
      titles.add(title);
      if (job.owner !== undefined) requireText(job.owner, "job owner");
      if (job.day !== undefined) {
        requireText(job.day, "start day");
        if (!/^\d{4}-\d{2}-\d{2}$/.test(job.day) || new Date(job.day).toISOString().slice(0, 10) !== job.day)
          throw Error("Use YYYY-MM-DD for the start day");
      }
    }
  }
  // JSON.stringify drops an undefined field, so an intent without examples keeps its hash.
  return JSON.stringify({ repo, source, lines, exclusions, plane, design, exceptions, examples, jobs });
}

export function hashIntent(input: Intent): string {
  return createHash("sha256").update(intentBody(input)).digest("hex");
}

export function verifyIntent(record: RecordFile, expected = record.sha256): void {
  if (hashIntent(record) !== record.sha256 || record.sha256 !== expected) {
    throw Error("Intent SHA-256 mismatch. Run change intent <file> and obtain approval again.");
  }
}

/** The longest first sentence the owner's check-in shows, in characters. */
const LONGEST = 120;
export { LONGEST };

/** The first sentence, on one line, without the "1. " of a numbered line. workflow_clients/plain_sentence.py has the same rule for the check-in,
 * and tests/fleet-view/test_plain_sentence.py holds the two to one table of examples. */
export function firstSentence(text: string): string {
  const flat = text.replace(/\s+/g, " ").trim().replace(/^\d+\.(?!\d)\s*/, "");
  return flat.split(/(?<=[.!?])\s+(?=[A-Z"'`(])/)[0];
}

/** The owner's check-in shows a request as the first sentence of line 1 and the recommendation. This refuses a request that has no such pair. */
export function checkAsk(intent: Intent): void {
  const { recommendation, lines } = intent;
  if (typeof recommendation !== "string" || !recommendation.trim() || /[\r\n]/.test(recommendation.trim())) {
    throw Error("Add a recommendation: one plain sentence, on one line, that tells the owner what you advise and why. Sample:\n" +
      '  "recommendation": "Yes: the page gets shorter and one revert undoes it."');
  }
  const length = [...firstSentence(lines[0])].length;
  if (length > LONGEST) {
    throw Error("The first sentence of line 1 is " + length + " characters and the limit is " + LONGEST + ". Put a short sentence in front of it that says what " +
      'is asked and ends with a full stop, and start the next sentence with a capital letter. Sample:\n  "lines": ["1. Make the shop page fit one screen. It now takes three."]');
  }
}

function intentSummary(intent: Intent): string {
  return [
    ...intent.lines,
    ...(intent.exclusions.length ? ["Not included:\n" + intent.exclusions.map(line => "- " + line).join("\n")] : []),
    ...(intent.examples?.length ? ["Examples:\n" + intent.examples.map(line => "- " + line).join("\n")] : []),
    ...(intent.exceptions.length ? ["Needs your yes for: " + intent.exceptions.join(", ")] : []),
    "Repository: " + intent.repo + " (" + intent.plane + ").",
  ].join("\n");
}

export function question(intent: Intent) {
  const body = intentBody(intent);
  const { jobs, ...details } = JSON.parse(body);
  const key = "land-intent-" + createHash("sha256").update(body).digest("hex");
  return {
    key,
    decision: intentSummary(intent),
    intent: details,
    recommendation: intent.recommendation,
    choices: [jobs?.length ? { value: "approve", jobs } : "approve", "reject"],
  };
}

export function legacyReservedDecision(intent: RecordFile, pr: number, head: string): string | undefined {
  const reserved = intent.exceptions.filter(action => action !== "work-machine" && action !== "protected-paths");
  if (!reserved.length) return;
  return "Approve " + reserved.join(", ") + " for " + intent.repo + "#" + pr +
    "@" + head + " under intent " + intent.sha256 + "?";
}

export function reservedQuestion(intent: RecordFile, pr: number, head: string) {
  const reserved = intent.exceptions.filter(action => action !== "work-machine" && action !== "protected-paths");
  if (!reserved.length) return;
  const actions = reserved.join(", ");
  return {
    key: "land-intent-reserved-" + intent.sha256 + "-" + pr + "-" + head,
    decision: "Approve " + actions + " for " + intent.repo + "#" + pr +
      " (commit " + head.slice(0, 8) + ", intent " + intent.sha256.slice(0, 8) + ")?",
    recommendation: "Check " + actions + " on " + intent.repo + "#" + pr + " before approving; independent review still applies.",
    choices: ["approve", "reject"],
  };
}

export function answered(card: Card, id: string, key: string, choice: string): void {
  requireText(id, "answered card ID");
  if (card.id !== id || card.key !== key || card.choice !== choice || !card.choices.includes(choice)) {
    throw Error("An answered owner card for this exact request is required");
  }
  if (card.answeredBy === "Main") {
    requireText(card.ownerMessage, "Main owner message ID");
    if (typeof card.messageText !== "string" || !card.messageText.trim()) throw Error("Expected a nonblank Main owner message");
  } else if (card.answeredBy !== "owner") {
    throw Error("Use the owner card or a verified Main relay");
  }
}

export function authorize(record: RecordFile, card: Card): void {
  verifyIntent(record);
  const request = question(record);
  answered(card, record.card, request.key, "approve");
  const legacy = "Approve this intent? " + intentBody(record);
  if (card.decision !== request.decision && card.decision !== legacy) throw Error("Card does not contain the approved intent");
}

// Closing out: the owner's ask, checked against the approved record. The change command reads files and Git and writes the logs.
export type Result = { proof: string; not_done: string };
export type Closeout = {
  intent: string;
  asked: (Result & { words: string })[];
  lines: (Result & { line: string })[];
  examples: (Result & { example: string; test: string })[];
  friction: string;
};

export function closeoutTemplate(record: RecordFile): Closeout {
  const blank = { proof: "", not_done: "" };
  return {
    intent: record.sha256,
    asked: [{ words: "", ...blank }],
    lines: record.lines.map(line => ({ line, ...blank })),
    examples: (record.examples ?? []).map(example => ({ example, test: "", ...blank })),
    friction: "",
  };
}

function checkResult(result: Result, what: string, more: string[] = []): void {
  for (const field of ["proof", "not_done", ...more]) {
    if (typeof (result as Record<string, unknown>)[field] !== "string") throw Error("Add the field " + field + ' (use "" when it is empty) for: ' + what);
  }
  const done = Boolean(result.proof.trim());
  if (done === Boolean(result.not_done.trim())) {
    throw Error("Fill exactly one of proof (what you saw working) or not_done (why, and where it went) for: " + what);
  }
  requireText(done ? result.proof : result.not_done, "one line of proof or not_done for: " + what);
}

function sameItems(rows: unknown, expected: string[], field: string, key: string): void {
  if (!Array.isArray(rows)) throw Error("Add the field " + field);
  rows.forEach((row, i) => {
    if (typeof row?.[key] !== "string") throw Error("Add the field " + key + " to row " + (i + 1) + " of " + field);
  });
  if (JSON.stringify(rows.map(row => row[key])) !== JSON.stringify(expected)) throw Error("Closeout " + field + " must repeat the approved intent exactly, in order");
}

/** Refuse a gap. `onMain` gives the text of a file on main and throws if main has no such file. No test is run here, so none is reported as proven. */
export function checkCloseout(record: RecordFile, input: Closeout, onMain: (path: string) => string) {
  if (input?.intent !== record.sha256) throw Error("This closeout is for another intent");
  if (!Array.isArray(input.asked) || !input.asked.length) throw Error("Copy each thing the owner asked for, in the owner's words, into asked");
  for (const part of input.asked) {
    requireText(part?.words, "words: the owner's words, on every row of asked");
    checkResult(part, part.words);
  }
  sameItems(input.lines, record.lines, "lines", "line");
  input.lines.forEach(row => checkResult(row, row.line));
  sameItems(input.examples, record.examples ?? [], "examples", "example");
  requireText(input.friction, 'friction: "none" is the normal answer; one line only if something really cost time');
  const found = input.examples.map(row => {
    checkResult(row, row.example, ["test"]);
    if (!row.proof.trim()) return "";
    const [path, name, extra] = row.test.split("::");
    if (!path || !name?.trim() || extra !== undefined) throw Error("Name the test as path::name for: " + row.example);
    const whole = RegExp("(?<![\\p{L}\\p{N}_])" + name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "(?![\\p{L}\\p{N}_])", "u"); // test_old_text is not test_old
    try {
      const text = onMain(path).split("\n");
      const at = text.findIndex(part => whole.test(part));
      if (at < 0) throw Error("that name is not in the file on origin/main");
      return "\n  Test named, not run: " + row.test + "\n  Found at line " + (at + 1) + ": " + text[at].trim();
    } catch (err) { throw Error(row.test + ": " + (err as Error).message + ". Correct the name, or run git fetch if main is behind"); }
  });
  const line = (text: string, row: Result) => (row.proof.trim() ? "Done: " : "NOT DONE: ") + text + "\n  " + (row.proof.trim() || row.not_done.trim());
  return {
    notDone: [...input.asked, ...input.lines, ...input.examples].filter(row => row.not_done.trim()).length,
    notRun: input.examples.filter(row => row.proof.trim()).length,
    report: [
      ...input.asked.map(row => line(row.words, row)),
      ...input.lines.map(row => line(row.line, row)),
      ...input.examples.map((row, i) => line(row.example, row) + found[i]),
    ],
  };
}
