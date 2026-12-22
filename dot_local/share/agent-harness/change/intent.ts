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
  // JSON.stringify drops an undefined field, so an intent without examples keeps its hash.
  return JSON.stringify({ repo, source, lines, exclusions, plane, design, exceptions, examples });
}

export function hashIntent(input: Intent): string {
  return createHash("sha256").update(intentBody(input)).digest("hex");
}

export function verifyIntent(record: RecordFile, expected = record.sha256): void {
  if (hashIntent(record) !== record.sha256 || record.sha256 !== expected) {
    throw Error("Intent SHA-256 mismatch. Run change intent <file> and obtain approval again.");
  }
}

export function question(intent: Intent) {
  const key = "land-intent-" + hashIntent(intent);
  return {
    key, decision: "Approve this intent? " + intentBody(intent),
    recommendation: "Check the numbered lines and exclusions against the original request.",
    choices: ["approve", "reject"],
  };
}

export function reservedQuestion(intent: RecordFile, pr: number, head: string) {
  return {
    key: "land-intent-reserved-" + intent.sha256 + "-" + pr + "-" + head,
    decision: "Approve " + intent.exceptions.join(", ") + " for " + intent.repo + "#" + pr +
      "@" + head + " under intent " + intent.sha256 + "?",
    recommendation: "Check the reserved actions on this exact head. Independent review still applies.",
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
  if (card.decision !== request.decision) throw Error("Card does not contain the approved intent");
}

// Closing out: the owner's ask, checked against the approved record. The change command reads files and Git and writes the logs.
export type Result = { proof: string; not_done: string };
export type Closeout = {
  intent: string;
  asked: (Result & { words: string })[];
  lines: (Result & { line: string })[];
  examples: (Result & { example: string; test: string; not_run: string })[];
  friction: string;
};

export function closeoutTemplate(record: RecordFile): Closeout {
  const blank = { proof: "", not_done: "" };
  return {
    intent: record.sha256,
    asked: [{ words: "", ...blank }],
    lines: record.lines.map(line => ({ line, ...blank })),
    examples: (record.examples ?? []).map(example => ({ example, test: "", ...blank, not_run: "" })),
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

function sameItems(actual: unknown, expected: string[], field: string): void {
  if (!Array.isArray(actual) || JSON.stringify(actual) !== JSON.stringify(expected)) {
    throw Error("Closeout " + field + " must repeat the approved intent exactly, in order");
  }
}

const SAID: [string, RegExp][] = [["failed", /^(not ok|FAIL|ERROR|expected failure)/], ["skipped", /^(# (SKIP|TODO)|skipped)/], ["unclear", /^(?!ok$)/]];

/** How to run one named test, and how to read the result. One rule: it passed only if the runner's own list has a test of exactly that name and says it
 * passed. Exit code 0 proves nothing, because runners also use it for a skipped test and for no test at all. */
export function namedTest(file: string, name: string) {
  const reader = (row: RegExp) => (status: number | null, output: string) => {
    const said = [...output.matchAll(row)].map(([, verdict, mark]) => mark?.trim() || verdict);
    if (!said.length) return status === 0 || status === 5 ? "missing" : "unclear"; // Python exits 5 when no test ran
    return SAID.find(([, words]) => said.some(text => words.test(text)))?.[0] ?? (status === 0 ? "passed" : "unclear");
  };
  const literal = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  if (/\.py$/.test(file) && /^\w+$/.test(name)) {
    return { command: ["python3", "-B", file, "-v", "-k", "*." + name],
      // "name (module.Class.name) ... ok", with the docstring's first line in between if it has one
      result: reader(RegExp("^" + name + " \\([\\w.<>]*\\)(?:\\n.*)? \\.\\.\\. (.*)$", "gm")) };
  }
  if (/\.[cm]?[jt]s$/.test(file)) {
    return { command: ["node", "--test-reporter=tap", "--test-name-pattern", "^" + literal(name) + "$", file],
      // "ok 1 - name", then its type; a group of tests has the type suite
      result: reader(RegExp("^ *((?:not )?ok) \\d+ - " + literal(name.replace(/[\\#]/g, "\\$&")) + "( # .*)?\\n *---\\n *duration_ms: .*\\n *type: 'test'$", "gm")) };
  }
  throw Error("Cannot run " + file + "::" + name + " by name. Say why in not_run");
}

/** Refuse a gap. `runTest` runs one test from main and throws unless it ran and passed. */
export function checkCloseout(record: RecordFile, input: Closeout, runTest: (path: string, name: string) => void) {
  if (input?.intent !== record.sha256) throw Error("This closeout is for another intent");
  if (!Array.isArray(input.asked) || !input.asked.length) throw Error("Copy each thing the owner asked for, in the owner's words, into asked");
  for (const part of input.asked) {
    requireText(part?.words, "words: the owner's words, on every row of asked");
    checkResult(part, part.words);
  }
  sameItems(input.lines?.map(row => row?.line), record.lines, "lines");
  input.lines.forEach(row => checkResult(row, row.line));
  sameItems(input.examples?.map(row => row?.example), record.examples ?? [], "examples");
  requireText(input.friction, 'friction: one line on what slowed the work, or "none"');
  for (const row of input.examples) {
    checkResult(row, row.example, ["test", "not_run"]);
    if (!row.proof.trim()) continue;
    const [path, name, extra] = row.test.split("::");
    if (!path || !name || extra !== undefined) throw Error("Name the test as path::name for: " + row.example);
    if (row.not_run.trim()) requireText(row.not_run, "one line of not_run (why its test cannot run here) for: " + row.example);
    else runTest(path, name);
  }
  const line = (text: string, row: Result) => (row.proof.trim() ? "Done: " : "NOT DONE: ") + text + "\n  " + (row.proof.trim() || row.not_done.trim());
  const notRun = input.examples.filter(row => row.proof.trim() && row.not_run.trim());
  return {
    notDone: [...input.asked, ...input.lines, ...input.examples].filter(row => row.not_done.trim()).length,
    notRun: notRun.length,
    report: [
      ...input.asked.map(row => line(row.words, row)),
      ...input.lines.map(row => line(row.line, row)),
      ...input.examples.map(row => notRun.includes(row) ? "NOT PROVEN, its test was not run: " + row.example + "\n  Test: " + row.test + "\n  Why it was not run: " + row.not_run.trim() + "\n  Seen by hand: " + row.proof.trim()
        : line(row.example, row) + (row.proof.trim() && "\n  " + row.test + " ran and passed on main")),
    ],
  };
}
