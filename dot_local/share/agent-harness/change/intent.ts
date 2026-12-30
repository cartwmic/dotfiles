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
  /** A small repair of our own tests or agent set-up that nobody asks the owner about: why he would not notice it, and what he reads afterwards. */
  small?: { reason: string; repaired: string };
  /** What the owner's card advises. It is not hashed, and only `change intent --ask` needs it. */
  recommendation?: string;
  /** Writer context, outside the approved terms. Historical records may omit it. */
  background?: string;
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
  const { repo, source, lines, exclusions, plane, design, exceptions, examples, small } = input;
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
  if (small !== undefined) {
    requireText(small?.reason, "one line in small.reason: why the owner would not notice this repair");
    requireText(small.repaired, "one line in small.repaired: what was repaired, as the owner reads it afterwards");
    if (exceptions.length) throw Error("A request with exceptions is not small. Take out small and run change intent <file> --ask");
  }
  // JSON.stringify drops an undefined field, so an intent without examples or small keeps its hash.
  return JSON.stringify({ repo, source, lines, exclusions, plane, design, exceptions, examples, small: small && { reason: small.reason, repaired: small.repaired } });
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
  const background = intent.background;
  if (typeof background !== "string" || /[\r\n]/.test(background)) throw Error("Give background as one short paragraph.");
  const dated = /^(\d{4}-\d{2}-\d{2}) +\S/.exec(background);
  if (!/^origin not found in the records, looked in [\p{L}\p{N}_]/iu.test(background) &&
      (!dated || !Number.isFinite(Date.parse(dated[1])) || new Date(dated[1]).toISOString().slice(0, 10) !== dated[1])) {
    throw Error("Start background with YYYY-MM-DD and what happened, or 'Origin not found in the records, looked in …' naming the records checked");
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
  const key = "land-intent-" + createHash("sha256").update(body).digest("hex");
  return {
    key,
    decision: intentSummary(intent),
    intent: JSON.parse(body),
    recommendation: intent.recommendation,
    ...(intent.background ? { background: intent.background } : {}),
    choices: ["approve", "reject"],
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

type Result = { evidence: string[]; not_done: string };
type Observation = {
  kind: "use" | "instructions" | "installation";
  version: string; action: string; result: string; reader?: string; materials?: string;
};
export type Closeout = {
  intent: string;
  observations: Record<string, Observation>;
  asked: (Result & { words: string })[];
  lines: (Result & { line: string })[];
  examples: (Result & { example: string; test: { command: string; version: string; result: string } })[];
  seconds?: number | null;
  friction: string;
};

export function closeoutTemplate(record: RecordFile): Closeout {
  const blank = () => ({ evidence: [], not_done: "" });
  return {
    intent: record.sha256, observations: {},
    asked: [{ words: "", ...blank() }],
    lines: record.lines.map(line => ({ line, ...blank() })),
    examples: (record.examples ?? []).map(example => ({ example, test: { command: "", version: "", result: "" }, ...blank() })),
    seconds: null, friction: "",
  };
}

export function checkCloseout(record: RecordFile, input: Closeout, reviewing = false) {
  if (input?.intent !== record.sha256) throw Error("This closeout is for another intent");
  const { observations, asked, lines, examples, friction } = input;
  if (!observations || typeof observations !== "object" || Array.isArray(observations)) throw Error("Add observations");
  if (!Array.isArray(lines) || JSON.stringify(lines.map(row => row?.line)) !== JSON.stringify(record.lines))
    throw Error("The lines must repeat the intent in order");
  if (!Array.isArray(examples) || JSON.stringify(examples.map(row => row?.example)) !== JSON.stringify(record.examples ?? []))
    throw Error("The examples must repeat the intent in order");
  const seconds = input.seconds ?? null;
  if (seconds !== null && (!Number.isFinite(seconds) || seconds < 0)) throw Error("Give measured seconds or null");
  const versions = new Set<string>(), used = new Set<string>(), pending = new Set<string>();
  const version = (sha: string) => {
    if (typeof sha !== "string" || !/^[a-f0-9]{40}$/.test(sha)) throw Error("Give the full commit for each version");
    versions.add(sha);
  };
  const report: string[] = [];
  const visible = new Set([...lines, ...examples].flatMap(row => row.evidence));
  for (const [key, obs] of Object.entries(observations)) {
    if (reviewing && !visible.has(key)) continue;
    requireText(key, "an observation name");
    if (!["use", "instructions", "installation"].includes(obs?.kind)) throw Error("Choose use, instructions or installation for " + key);
    requireText(obs.action, "action for " + key);
    if (obs.kind === "installation" && obs.result === "") pending.add(key);
    else requireText(obs.result, "observed result for " + key);
    if (!pending.has(key) || obs.version !== "") version(obs.version);
    const details = [key + " (" + obs.kind + (obs.version ? " at " + obs.version : "") + ")"];
    if (obs.kind === "instructions") {
      requireText(obs.reader, "fresh reader for " + key);
      requireText(obs.materials, "complete materials for " + key);
      details.push("Reader: " + obs.reader, "Materials: " + obs.materials);
    }
    report.push([...details, "Action: " + obs.action, "Observed: " + (obs.result || "OPEN until installation is observed")].join("\n  "));
  }
  let notDone = 0, missing = 0, tests = 0;
  function account(label: string, row: Result) {
    if (!Array.isArray(row.evidence) || typeof row.not_done !== "string") throw Error("Add evidence and not_done for " + label);
    if (!row.evidence.length) {
      if (!reviewing || row.not_done) requireText(row.not_done, "evidence or not_done for " + label);
      missing++;
      notDone++;
      report.push("NOT DONE: " + label + "\n  " + (row.not_done || "No observation yet"));
      return;
    }
    if (row.not_done) throw Error("Use evidence or not_done, never both");
    for (const key of row.evidence) {
      if (typeof key !== "string" || !Object.hasOwn(observations, key)) throw Error("Unknown observation for " + label);
      used.add(key);
    }
    const open = row.evidence.some(key => pending.has(key));
    if (open) notDone++;
    report.push((open ? "OPEN: " : "Done: ") + label + "\n  Evidence: " + row.evidence.join(", "));
  }
  if (!reviewing) {
    if (!Array.isArray(asked) || !asked.length) throw Error("Copy the owner's words into asked");
    for (const row of asked) {
      requireText(row?.words, "the owner's words");
      account(row.words, row);
    }
    requireText(friction, "friction or none");
  }
  for (const row of lines) account(row.line, row);
  for (const row of examples) {
    account(row.example, row);
    const t = row.test;
    if ((reviewing || row.not_done) && t?.command === "" && t.version === "" && t.result === "") {
      report.push("Test: no result recorded");
      continue;
    }
    requireText(t?.command, "test command for " + row.example);
    requireText(t.result, "test result for " + row.example);
    version(t.version);
    tests++;
    report.push("Test at " + t.version + ": " + t.command + " — " + t.result);
  }
  if (!reviewing) for (const key of Object.keys(observations)) {
    if (!used.has(key)) throw Error("Unreferenced observation: " + key);
  }
  const filled = used.size || tests || [...lines, ...examples].some(row => row.not_done);
  const digest = filled ? createHash("sha256").update(JSON.stringify(report)).digest("hex") : undefined;
  return { notDone, missing, seconds, tests, pending: pending.size, versions: [...versions], report, digest };
}
