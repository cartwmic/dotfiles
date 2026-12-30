// Shared story fields, validation, formatting, and single-store persistence for decision cards (TS mirror of card_story.py).
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

export type CardStory = {
  what: string;
  happened: string;
  his_words: string;
  today: string;
};

const STORY_FIELDS = ["what", "happened", "his_words", "today"] as const;
export { STORY_FIELDS };
const NO_SAID_PHRASE = "he has not said anything on this";
const MSG_LINK_RE = /(?:t3-citation|t3-thread):\/\/\S+/i;

const FILLER_PATTERNS = [
  /\bleft one issue unresolved\b/i,
  /\bthe review left\b.*\bunresolved\b/i,
  /\bthe lead needs your decision before the change can go ahead\b/i,
  /\bthe release check for change\s+\d+\b.*\bneeds your decision because\b/i,
  /\bcheck the numbered lines\b/i,
  /^(?:tbd|todo|n\/?a|none|see above|as before|same as before|unknown)\.?$/i,
];

function clean(value: unknown): string {
  return typeof value === "string" ? value.replace(/\s+/g, " ").trim() : "";
}

export function extractStory(input: Record<string, unknown> | undefined | null): CardStory {
  const src = input && typeof input === "object" ? input : {};
  const nested = src.story && typeof src.story === "object" ? (src.story as Record<string, unknown>) : {};
  return {
    what: clean("what" in nested ? nested.what : src.what),
    happened: clean("happened" in nested ? nested.happened : src.happened),
    his_words: clean("his_words" in nested ? nested.his_words : src.his_words),
    today: clean("today" in nested ? nested.today : src.today),
  };
}

export function isFiller(text: string): boolean {
  const s = clean(text);
  return !s || FILLER_PATTERNS.some(pat => pat.test(s));
}

export function hisWordsOk(text: string): boolean {
  const s = clean(text);
  if (!s) return false;
  if (s.toLowerCase().replace(/\.+$/, "") === NO_SAID_PHRASE) return true;
  return MSG_LINK_RE.test(s);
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
      "today (what is true today), and choices."
    );
  }
  for (const field of ["what", "happened", "today"] as const) {
    if (isFiller(story[field])) {
      return `story field "${field}" is generic filler and does not tell the story: "${story[field].slice(0, 120)}". Write the real plain-English facts for this item.`;
    }
  }
  if (!hisWordsOk(story.his_words)) {
    return 'story field "his_words" must include a message link (t3-citation:// or t3-thread://) with his words, or say "he has not said anything on this" after checking.';
  }
  return null;
}

function ensureSentence(text: string): string {
  const s = clean(text);
  if (!s) return "";
  return /[.?!\"'”’)]$/.test(s) ? s : s + ".";
}

export function formatStory(input: Record<string, unknown> | CardStory, decision = ""): string {
  const story = extractStory(input as Record<string, unknown>);
  const body = STORY_FIELDS.map(f => ensureSentence(story[f])).filter(Boolean).join(" ");
  const q = clean(decision || (typeof (input as Record<string, unknown>)?.decision === "string" ? (input as Record<string, unknown>).decision : ""));
  return q && body ? `${q}\n\n${body}` : body || q;
}

export function saveCardStory(runId: string, storyText: string, stateDir?: string): void {
  const rid = clean(runId);
  const text = typeof storyText === "string" ? storyText.trim() : "";
  if (!rid || !text) return;
  const dir = stateDir || path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"), "agent-ops");
  const file = path.join(dir, "card-paragraphs.json");
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  let data: Record<string, string> = {};
  try {
    const parsed = JSON.parse(fs.readFileSync(file, "utf8"));
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) data = parsed as Record<string, string>;
  } catch { /* fresh file */ }
  data[rid] = text;
  const tmp = path.join(dir, `.card-paragraphs-${process.pid}-${Date.now()}.tmp`);
  fs.writeFileSync(tmp, JSON.stringify(data, null, 2) + "\n", { encoding: "utf8", mode: 0o600 });
  fs.renameSync(tmp, file);
}
