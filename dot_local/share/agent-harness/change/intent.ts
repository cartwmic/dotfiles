// Pure approval contract. Storage, the decision inbox and Main are adapters.
import { createHash } from "node:crypto";

export type CardStory = {
  what: string;
  happened: string;
  his_words: string;
  today: string;
};

const STORY_FIELDS = ["what", "happened", "his_words", "today"] as const;
export { STORY_FIELDS };
const NO_SAID_LOOKED_RE = /^he has not said anything on this\b.*?\blooked in\s+(.+)$/i;
const MSG_LINK_RE = /(?:t3-citation|t3-thread):\/\/\S+/i;
const ISO_DATE_RE = /\b(\d{4})-(\d{2})-(\d{2})\b/g;
const ORIGIN_NOT_FOUND_RE = /^origin not found in the records,\s*looked in\s+(.+)$/i;
const FILLER_PATTERNS = [
  /^(?:\d{4}-\d{2}-\d{2}\s+)?(?:the\s+)?review(?:\s+of\s+change\s+\d+(?:\s+in\s+\S+)?)?\s+left\s+(?:one|\d+)\s+issues?\s+unresolved\.?(?:\s+the\s+lead\s+needs\s+your\s+decision\s+before\s+the\s+change\s+can\s+go\s+ahead\.?)?$/i,
  /^(?:\d{4}-\d{2}-\d{2}\s+)?the\s+lead\s+needs\s+your\s+decision\s+before\s+the\s+change\s+can\s+go\s+ahead\.?$/i,
  /^(?:\d{4}-\d{2}-\d{2}\s+)?the\s+release\s+check\s+for\s+change\s+\d+\s+needs\s+your\s+decision\.?$/i,
  /^(?:\d{4}-\d{2}-\d{2}\s+)?check\s+the\s+numbered\s+lines(?:\s+and\s+exclusions)?(?:\s+against\s+the\s+original\s+request)?\.?$/i,
  /^(?:tbd|todo|n\/?a|none|see above|as before|same as before|unknown)\.?$/i,
];

function cleanStory(value: unknown): string {
  return typeof value === "string" ? value.replace(/\s+/g, " ").trim() : "";
}

export function extractStory(input: Record<string, unknown> | undefined | null): CardStory {
  const src = input && typeof input === "object" ? input : {};
  const nested = src.story && typeof src.story === "object" ? (src.story as Record<string, unknown>) : {};
  return {
    what: cleanStory("what" in nested ? nested.what : src.what),
    happened: cleanStory("happened" in nested ? nested.happened : src.happened),
    his_words: cleanStory("his_words" in nested ? nested.his_words : src.his_words),
    today: cleanStory("today" in nested ? nested.today : src.today),
  };
}

export function isFiller(text: string): boolean {
  const s = cleanStory(text);
  return !s || FILLER_PATTERNS.some(pat => pat.test(s));
}

function invalidCalendarDate(text: string): string | null {
  for (const m of text.matchAll(ISO_DATE_RE)) {
    const y = Number(m[1]), mo = Number(m[2]), d = Number(m[3]);
    const dt = new Date(Date.UTC(y, mo - 1, d));
    if (dt.getUTCFullYear() !== y || dt.getUTCMonth() + 1 !== mo || dt.getUTCDate() !== d) return m[0];
  }
  return null;
}

export function hisWordsOk(text: string): boolean {
  const s = cleanStory(text);
  if (!s) return false;
  for (const pat of [NO_SAID_LOOKED_RE, ORIGIN_NOT_FOUND_RE]) {
    const m = pat.exec(s);
    if (m) {
      const tail = m[1].replace(/^[ .…)]+|[ .…)]+$/g, "");
      return Boolean(tail) && !isFiller(tail);
    }
  }
  if (MSG_LINK_RE.test(s)) {
    const words = s.replace(new RegExp(MSG_LINK_RE.source, "gi"), " ").replace(/[\[\]()\"'.,;:!?-]+/g, " ").trim();
    return Boolean(words) && !isFiller(words);
  }
  return false;
}

export function storyProblem(input: Record<string, unknown> | undefined | null, requireChoices = true): string | null {
  const story = extractStory(input);
  const missing: string[] = STORY_FIELDS.filter(f => !story[f]);
  if (requireChoices) {
    const choices = input && typeof input === "object" ? input.choices : undefined;
    if (!Array.isArray(choices) || choices.length === 0) missing.push("choices");
  }
  if (missing.length) {
    return (
      "missing required story field(s): " + missing.join(", ") +
      '. Supply what (what it is and does), happened (what happened and when), ' +
      'his_words (his words with a t3-citation:// or t3-thread:// link, or "he has not said anything on this"), ' +
      "today (what is true today), and top-level choices."
    );
  }
  for (const field of ["what", "happened", "today"] as const) {
    if (isFiller(story[field])) {
      return `story field "${field}" is generic filler and does not tell the story: "${story[field].slice(0, 120)}". Write the real plain-English facts for this item.`;
    }
  }
  if (!/\b\d{4}-\d{2}-\d{2}\b/.test(story.happened)) return 'story field "happened" must include a real YYYY-MM-DD date saying when it happened.';
  const badDate = invalidCalendarDate(story.happened);
  if (badDate) return `story field "happened" has an invalid calendar date "${badDate}". Use a real YYYY-MM-DD date.`;
  const eventBody = cleanStory(story.happened.replace(ISO_DATE_RE, " ")).replace(/^[ .:\-—–]+|[ .:\-—–]+$/g, "");
  if (!eventBody || isFiller(eventBody)) return 'story field "happened" must describe what happened in addition to the YYYY-MM-DD date.';
  if (!hisWordsOk(story.his_words)) {
    return 'story field "his_words" must include the owner\'s words with a message link (t3-citation:// or t3-thread://), or say "he has not said anything on this" / "Origin not found in the records, looked in <places>" after checking.';
  }
  return null;
}

function ensureSentence(text: string): string {
  const s = cleanStory(text);
  if (!s) return "";
  return /[.?!\"'”’)]$/.test(s) ? s : s + ".";
}

export function formatStory(input: Record<string, unknown> | CardStory, decision = ""): string {
  const story = extractStory(input as Record<string, unknown>);
  const body = STORY_FIELDS.map(f => ensureSentence(story[f])).filter(Boolean).join(" ");
  const q = cleanStory(decision || (typeof (input as Record<string, unknown>)?.decision === "string" ? (input as Record<string, unknown>).decision : ""));
  return q && body ? `${q}\n\n${body}` : body || q;
}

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
  small?: { reason: string; repaired: string };
  urgent?: boolean;
  digest?: { question: string; context: string };
  recommendation?: string;
  /** Writer context, outside the approved terms. Historical records may omit it. */
  background?: string;
  /** Structured story fields; for formatted requests, what is hashed because its first sentence opens the card. */
  story?: Partial<CardStory>;
  what?: string;
  happened?: string;
  his_words?: string;
  today?: string;
  /** Plain-English descriptions of what approve and reject do (hashed for formatted requests). */
  approve?: string;
  reject?: string;
};
export type RecordFile = Intent & { sha256: string; card: string };
export type Card = {
  id: string;
  key: string;
  decision: string;
  choices: Array<string | { value: string; description?: string }>;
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

function intentBodyWith(input: Intent, includeWhat: boolean): string {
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
  const whatText = includeWhat && input.digest ? extractStory(input as unknown as Record<string, unknown>).what.replace(/\s+/g, " ").trim() : "";
  // JSON.stringify drops an undefined field, so an intent without examples keeps its hash.
  return JSON.stringify({ repo, source, lines, exclusions, plane, design, exceptions, examples,
    ...(input.digest ? { digest: { ...(whatText ? { what: whatText } : {}), question: input.digest.question, context: input.digest.context,
      approve: input.approve, reject: input.reject, recommendation: input.recommendation } } : {}),
    small: small && { reason: small.reason, repaired: small.repaired } });
}

export function intentBody(input: Intent): string {
  return intentBodyWith(input, true);
}

function legacyIntentBody(input: Intent): string {
  return intentBodyWith(input, false);
}

export function hashIntent(input: Intent): string {
  return createHash("sha256").update(intentBody(input)).digest("hex");
}

function legacyHashIntent(input: Intent): string {
  return createHash("sha256").update(legacyIntentBody(input)).digest("hex");
}

export function sameLegacyIntent(record: RecordFile, stored?: Intent | null): boolean {
  if (!record.sha256 || record.sha256 !== legacyHashIntent(record)) return false;
  if (record.sha256 === hashIntent(record)) return true;
  if (!stored) return false;
  const curWhat = extractStory(record as unknown as Record<string, unknown>).what.replace(/\s+/g, " ").trim();
  const oldWhat = extractStory(stored as unknown as Record<string, unknown>).what.replace(/\s+/g, " ").trim();
  return curWhat === oldWhat;
}

export function verifyIntent(record: RecordFile, expected = record.sha256): void {
  const ok = record.sha256 === hashIntent(record) || record.sha256 === legacyHashIntent(record);
  if (!ok || record.sha256 !== expected) {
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
  return flat.split(/(?<!\b[A-Z]\.)(?<!\bvs\.)(?<!\be\.g\.)(?<!\bi\.e\.)(?<!\betc\.)(?<!\bInc\.)(?<!\bLtd\.)(?<!\bMr\.)(?<!\bMs\.)(?<!\bDr\.)(?<!\bNo\.)(?<=[.!?])\s+(?=[A-Z"'`(])/)[0];
}

export function checkAsk(intent: Intent): void {
  const { recommendation, lines } = intent;
  if (typeof recommendation !== "string" || !recommendation.trim() || /[\r\n]/.test(recommendation.trim())) {
    throw Error("Add a recommendation: plain advice on one line with the reason. Sample:\n" +
      '  "recommendation": "Yes: the page gets shorter and one revert undoes it."');
  }
  if (intent.digest) {
    requireText(intent.digest.question, "digest.question: what should the owner decide?");
    requireText(intent.digest.context, "digest.context: why, what exists and evidence of the effect");
    requireText(intent.approve, "what yes does");
    requireText(intent.reject, "what no does");
  }
  const length = [...firstSentence(intent.digest?.question ?? lines[0])].length;
  if (length > LONGEST) {
    if (intent.digest) throw Error("The first sentence of digest.question is " + length + " characters and the limit is " + LONGEST + ". Shorten digest.question and put the background in digest.context.");
    throw Error("The first sentence of line 1 is " + length + " characters and the limit is " + LONGEST + ". Keep the original words. Add a short digest.question and put the background in digest.context.");
  }
  const problem = storyProblem(intent as Record<string, unknown>, false);
  if (problem) throw Error(problem);
  if (intent.approve !== undefined && isFiller(intent.approve)) throw Error("intent.approve must be a plain sentence, not placeholder text.");
  if (intent.reject !== undefined && isFiller(intent.reject)) throw Error("intent.reject must be a plain sentence, not placeholder text.");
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

export function questionUrgency(intent: Intent, override?: boolean): boolean {
  return override ?? (intent.urgent === true);
}

export function question(intent: Intent) {
  const body = intentBody(intent);
  const key = "land-intent-" + createHash("sha256").update(body).digest("hex");
  const story = extractStory(intent as Record<string, unknown>);
  const hasStory = Boolean(story.what || story.happened || story.his_words || story.today);
  const background = hasStory ? formatStory(story) : intent.background;
  return {
    key,
    decision: intentSummary(intent),
    intent: JSON.parse(body),
    recommendation: intent.recommendation,
    ...(hasStory ? { story } : {}),
    ...(background ? { background } : {}),
    choices: [
      { value: "approve", description: intent.approve?.trim() || "Start building this as described above" },
      { value: "reject", description: intent.reject?.trim() || "Do not start; say what should change" },
    ],
  };
}

export function legacyReservedDecision(intent: RecordFile, pr: number, head: string): string | undefined {
  const reserved = intent.exceptions.filter(action => action !== "work-machine" && action !== "protected-paths");
  if (!reserved.length) return;
  return "Approve " + reserved.join(", ") + " for " + intent.repo + "#" + pr +
    "@" + head + " under intent " + intent.sha256 + "?";
}

export function legacyShortReservedDecision(intent: RecordFile, pr: number, head: string): string | undefined {
  const reserved = intent.exceptions.filter(action => action !== "work-machine" && action !== "protected-paths");
  if (!reserved.length) return;
  return "Approve " + reserved.join(", ") + " for " + intent.repo + "#" + pr +
    " (commit " + head.slice(0, 8) + ", intent " + intent.sha256.slice(0, 8) + ")?";
}

export function reservedQuestion(intent: RecordFile, pr: number, head: string) {
  const reserved = intent.exceptions.filter(action => action !== "work-machine" && action !== "protected-paths");
  if (!reserved.length) return;
  const actions = reserved.join(", ");
  const advice = typeof intent.recommendation === "string" && intent.recommendation.trim()
    ? "Yes, if the " + actions + " matches this change: " + intent.recommendation.trim()
    : "Check " + actions + " before approving; independent review still applies.";
  return {
    key: "land-intent-reserved-" + intent.sha256 + "-" + pr + "-" + head,
    decision: "Allow " + actions + " for this change?",
    recommendation: advice,
    choices: [
      { value: "approve", description: "Allow " + actions + " and continue" },
      { value: "reject", description: "Block " + actions + " and hold this change" },
    ],
  };
}

export function answered(card: Card, id: string, key: string, choice: string): void {
  requireText(id, "answered card ID");
  const hasChoice = card.choices.some(c => (typeof c === "string" ? c : c?.value) === choice);
  if (card.id !== id || card.key !== key || card.choice !== choice || !hasChoice) {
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
  const key = record.sha256 === legacyHashIntent(record) && record.sha256 !== hashIntent(record)
    ? "land-intent-" + record.sha256
    : request.key;
  answered(card, record.card, key, "approve");
  const legacy = "Approve this intent? " + intentBody(record);
  const legacyOld = "Approve this intent? " + legacyIntentBody(record);
  if (card.decision !== request.decision && card.decision !== legacy && card.decision !== legacyOld) throw Error("Card does not contain the approved intent");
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
