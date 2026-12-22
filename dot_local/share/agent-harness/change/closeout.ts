// Pure closeout contract. The change command reads files and Git and writes the logs.
import { requireText, type RecordFile } from "./intent.ts";

export type Result = { proof: string; not_done: string };
export type Closeout = {
  intent: string;
  ask: (Result & { words: string })[];
  lines: (Result & { line: string })[];
  examples: (Result & { example: string; test: string })[];
  friction: string;
};

export function closeoutTemplate(record: RecordFile): Closeout {
  const blank = { proof: "", not_done: "" };
  return {
    intent: record.sha256,
    ask: [{ words: "", ...blank }],
    lines: record.lines.map(line => ({ line, ...blank })),
    examples: (record.examples ?? []).map(example => ({ example, test: "", ...blank })),
    friction: "",
  };
}

function checkResult(result: Result, what: string): void {
  const done = Boolean(result?.proof?.trim());
  if (done === Boolean(result?.not_done?.trim())) {
    throw Error("Fill exactly one of proof (what you saw working) or not_done (why, and where it went) for: " + what);
  }
  requireText(done ? result.proof : result.not_done, "one line of proof or not_done for: " + what);
}

function sameItems(actual: unknown, expected: string[], field: string): void {
  if (!Array.isArray(actual) || JSON.stringify(actual) !== JSON.stringify(expected)) {
    throw Error("Closeout " + field + " must repeat the approved intent exactly, in order");
  }
}

/** Refuse a gap. `landed` says whether `path::name` is in a test on main. */
export function checkCloseout(record: RecordFile, input: Closeout, landed: (path: string, name: string) => boolean) {
  if (input.intent !== record.sha256) throw Error("This closeout is for another intent");
  if (!Array.isArray(input.ask) || !input.ask.length) throw Error("Copy each thing the owner asked for, in the owner's words, into ask");
  for (const part of input.ask) {
    requireText(part?.words, "the owner's words in ask");
    checkResult(part, part.words);
  }
  sameItems(input.lines?.map(row => row.line), record.lines, "lines");
  input.lines.forEach(row => checkResult(row, row.line));
  sameItems(input.examples?.map(row => row.example), record.examples ?? [], "examples");
  for (const row of input.examples) {
    checkResult(row, row.example);
    if (!row.proof.trim()) continue;
    const [path, name, extra] = (row.test ?? "").split("::");
    if (!path || !name || extra !== undefined) throw Error("Name the test as path::name for: " + row.example);
    if (!landed(path, name)) throw Error("No test " + row.test + " on origin/main. Land it, or run git fetch, for: " + row.example);
  }
  requireText(input.friction, 'friction: one line on what slowed the work, or "none"');
  const rows = [
    ...input.ask.map(row => ({ text: row.words, ...row })),
    ...input.lines.map(row => ({ text: row.line, ...row })),
    ...input.examples.map(row => ({ text: row.example, ...row })),
  ];
  return {
    notDone: rows.filter(row => row.not_done.trim()).length,
    report: rows.map(row => (row.proof.trim() ? "Done: " : "NOT DONE: ") + row.text + "\n  " + (row.proof.trim() || row.not_done.trim())),
  };
}
