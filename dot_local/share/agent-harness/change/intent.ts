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
