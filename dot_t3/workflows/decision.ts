// Native T3 workflow: the decision inbox (owner ask #1464, Plane AGENT-146). Personal profile only, like every T3 workflow.
// One decision for the owner is one T3 question card of kind `decision`. There is no model step: a run is code, one ask and a reply.
// Started with `t3 workflow start decision --key <short-name> --json --input '{...}'`; the same key is the same run, so a double start opens no second card.
//
// Payload: `key` (the same string as `--key`), `decision` (one sentence), `recommendation`, `choices` (strings or { value, description?, requireReason? }), `links`, `replyThreadId` (where the answer goes,
// default the Coordinator thread), `urgent`, `mainThreadId` (default Main; gets the new-decision message, or the question itself when the switch is off), `notifyThreadId` (the Coordinator thread; where the run-level thread is looked up, since the card itself sends no notice), `timeout` (none by default).
// The card title is `<key>: <decision> Recommendation: <recommendation>`; `request.data` carries key, decision, recommendation, replyThreadId, urgent and the choices, so Main can list the card from `t3 workflow questions --kind decision --json`.
// Two doors answer one card: T3's Workflows page, and Main's chat turn (`t3 workflow signal --run <id> --wait decision --id <id> '{"choice":...,"reason":...}'`).
//
// Main hears about every new card: the `log-opened` step also posts one short message there (`mainNoticeText`), so a phone shows the decision without asking. The card stays the record, and the answer goes through it.
// That post lives INSIDE `log-opened`, not in a step of its own, on purpose: T3 replays a waiting run on the current code, so a new step before the ask would run when an already waiting card is answered.
// For the same reason the choice ids below must not change for a payload that is already on a card. Fix the input in decision-open instead.
//
// Choices: every caller choice becomes a safe id ([a-z0-9-], at most 40 characters; the original text moves to `description`), duplicates and a caller `other` are dropped, and `other` (requireReason) is always last.
// T3 itself refuses a signal at signal time (exit 1, nothing reaches this workflow) when the choice is not on the card or a choice marked requireReason has no reason (proved on T3 0.1.16). The checks here are
// defence in depth for an answer that gets past that: a choice that is not on the card, is not a string or is missing is recorded as `other` with `choiceValid:false` and the raw text kept, and the reply to
// the Coordinator says so; a choice that needs a reason (and `other`) with no reason is `reasonMissing:true` and the reply says so. Neither is a failed run: they are flags.
// A delivered answer is `{choice, answeredBy, answeredAt}` (+ `reason`); `answeredBy` is the TITLE of the signalling thread (not caller-controlled), and the reply ends with `(answered by <title>)` on its own last line.
//
// Links: T3 pauses the run, with no card, on any link that is not `{label, url}` with a non-blank label and an http or https url. So a link that fails that test is dropped before the card opens, and the `opened` row says
// `droppedLinks: n`. Thread ids (`replyThreadId`, `mainThreadId`) must match /^[A-Za-z0-9._:-]{1,200}$/: a bad `replyThreadId` is treated as no reply thread (row `reply-undelivered`, "bad reply thread id"), a bad `mainThreadId` falls back to Main.
//
// The way back: `t3 workflow store set decision-inbox '"off"'`. With it set the run sends the question to Main as a chat message (never to the reply thread) and ends: outcome `off`.
// Rows (workflows.jsonl, stage `decision`, every row has workflow, run and key): `opened` {urgent, mainNotified, and when that is false mainDetail and coordinatorTold (did the warning reach the Coordinator)}; `answered` {choice, choiceValid, reasonMissing, hasReason, waitMs, answeredBy, rawChoice when invalid};
// `timeout` {waitMs} (a timeout or `t3 workflow withdraw`); `off` {delivered, detail}; `off-notice-undelivered` {detail}; `reply-undelivered` {thread, detail, told} (T3 refused the answer: it did not arrive) and `reply-unconfirmed` {thread, detail, told} (it may have arrived), where `told` is the thread that was warned, or "". No outcome ends in `-failed` except `card-answer-forward-failed` (the forward-gate step: a forward that did not reach its gate's run, or with `uncertain: true` one that may have, or that had no gate to reach): off, timeout and answered are normal ends.
// The `answered` row is written BEFORE the reply is sent, so a failed reply adds a row and loses nothing.
// One resume per answer: the answer is sent to the waiting thread once. Only when T3 refused it (`sendAndClassify`) is another thread given the text to pass on. After a timeout, or any failure that does not prove a refusal,
// the warning says not to send it again and carries no answer text, because the first send may still arrive.
// Every side effect is inside a journaled step, so a replay (a signal resumes the run) never sends a second message or writes a second row.
import { URL } from "node:url";
import { runCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { appendWorkflowRow, makeAskOwner, sendToThread } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import type { OwnerCtx } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";

const { workflow, step } = T3;
// The one way this workflow asks the owner (workflow_clients/ask-owner.ts). This workflow passes `notify: false`: the Coordinator starts it and opens the card itself, so a notice to its own thread would only wake it for nothing.
// A bare T3 `ask` is refused by tests/t3-workflows/test_ask_owner.py.
const { askOwner, resolveThread } = makeAskOwner(T3, { Effect, Schema, runCommand }, { workflow: "decision" });

const MAIN_THREAD_ID = "a6ef7baf-c273-4a3e-91f8-535cef4d7aaf";
const SWITCH_KEY = "decision-inbox";
const RAW_MAX = 80;
const THREAD_ID_SHAPE = /^[A-Za-z0-9._:-]{1,200}$/;
const BY_MAX = 80;
// A link is checked the way real T3 checks it: `URL.parse` (null on a bad url) and an http or https protocol. `node:url` loads in the workflow sandbox.
// Anything that fails is dropped: it costs a link on the card, never the card.
function linkOk(url: string): boolean {
  const p = URL.parse(url)?.protocol;
  return p === "http:" || p === "https:";
}

/** The links T3 accepts on a card: `{ label, url }`, a non-blank label and an http or https url. Anything else is dropped (T3 would pause the run with no card). */
export function usableLinks(raw: unknown): { links: Array<{ label: string; url: string }>; dropped: number } {
  const list = Array.isArray(raw) ? raw : [];
  const links: Array<{ label: string; url: string }> = [];
  for (const l of list as any[]) {
    const ok = l && typeof l.label === "string" && l.label.trim() !== "" && typeof l.url === "string" && linkOk(l.url.trim());
    if (ok) links.push({ label: l.label, url: l.url.trim() });
  }
  return { links, dropped: list.length - links.length };
}

export interface DecisionChoice {
  value: string;
  description?: string;
  requireReason?: boolean;
}

/** A safe choice id: lowercase letters, digits and hyphens, at most 40 characters, so the signal command never needs quoting. Empty gives `choice-<n>`. */
export function safeChoiceId(text: string, n: number): string {
  const id = String(text)
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 40)
    .replace(/-+$/g, "");
  return id === "" ? `choice-${n}` : id;
}

/** The one choice list used for the card, `data` and answer checks: caller choices as safe ids, no duplicates, no caller `other`, then `other` (requireReason). */
export function normaliseChoices(raw: unknown): DecisionChoice[] {
  const out: DecisionChoice[] = [];
  const seen = new Set<string>(["other"]);
  const list = Array.isArray(raw) ? raw : [];
  list.forEach((c: any, i: number) => {
    const text = typeof c === "string" ? c : String(c?.value ?? "");
    const id = safeChoiceId(text, i + 1);
    if (seen.has(id)) return;
    seen.add(id);
    const own = typeof c === "object" && c !== null && typeof c.description === "string" ? c.description.trim() : "";
    const description = id !== text ? (own ? `${text} — ${own}` : text) : own;
    const choice: DecisionChoice = { value: id };
    if (description !== "") choice.description = description;
    if (typeof c === "object" && c !== null && c.requireReason === true) choice.requireReason = true;
    out.push(choice);
  });
  out.push({ value: "other", description: "None of these: say what you want", requireReason: true });
  return out;
}

export interface JudgedAnswer {
  choice: string;
  reason: string;
  ownReason: string;
  choiceValid: boolean;
  reasonMissing: boolean;
  hasReason: boolean;
  rawChoice: string;
}

/**
 * Reads what was signalled. An object `{choice, reason}`, or a bare string (the choice, no reason); anything else is a non-choice.
 * A choice that is not exactly one of `choices` (typo, other case, non-string, absent) is recorded as `other`, `choiceValid:false`, with the raw text kept. No fuzzy guess.
 */
export function judgeAnswer(value: unknown, choices: DecisionChoice[]): JudgedAnswer {
  const isObj = typeof value === "object" && value !== null && !Array.isArray(value);
  const v: any = isObj ? value : undefined;
  const given: unknown = isObj ? v.choice : value;
  const rawFull = typeof given === "string" ? given : given === undefined ? "" : (JSON.stringify(given) ?? "");
  const rawChoice = rawFull.slice(0, RAW_MAX);
  const ownReason = isObj && typeof v.reason === "string" ? v.reason.trim() : "";
  const hasReason = ownReason !== "";
  const choiceValid = typeof given === "string" && choices.some((c) => c.value === given);
  if (!choiceValid) {
    return { choice: "other", reason: `(unlisted choice "${rawChoice}") ${ownReason}`.trim(), ownReason, choiceValid: false, reasonMissing: false, hasReason, rawChoice };
  }
  const needsReason = choices.find((c) => c.value === given)?.requireReason === true;
  return { choice: given as string, reason: ownReason, ownReason, choiceValid: true, reasonMissing: needsReason && !hasReason, hasReason, rawChoice };
}

// What `t3 thread send` prints when T3 refused the message before taking it. Any other failure (a timeout, a lost connection, an unreadable result, wording not listed here) may have delivered it.
const REFUSED = /^(No running T3 Code server uses |This T3 Code server has no |The server refused the arguments: |The thread was not found\.|Thread \S+ was not found\.|Thread \S+ is waiting on )/;

/** `sendToThread`, and on a failure whether T3 refused the message for certain (`refused`) or it may still have arrived. */
async function sendAndClassify(threadId: string, message: string): Promise<{ ok: boolean; detail: string; refused: boolean }> {
  let last: Awaited<ReturnType<typeof runCommand>> | undefined;
  const res = await sendToThread(async (bin, args, opts) => (last = await runCommand(bin, args, opts)), threadId, message);
  const refused = !res.ok && last !== undefined && last.code !== null && last.code !== 0 && REFUSED.test(last.stderr.trim());
  return { ok: res.ok, detail: res.detail, refused };
}

/** open-items: OPEN_ITEMS_BIN, else ~/.local/bin/open-items (HOME from the environment; no new import), else open-items on PATH. */
function openItemsBin(): string {
  const env = process.env.OPEN_ITEMS_BIN;
  if (env) return env;
  const home = process.env.HOME ?? "";
  return home !== "" ? `${home}/.local/bin/open-items` : "open-items";
}

export interface ForwardInput {
  runId: string;
  key: string;
  item: string;
  links: Array<{ label: string; url: string }>;
  choice: string;
  text: string;
  coordinatorId: string;
  replyThreadId: string;
}

/**
 * Forward a folded card's answer to the gate's run, by code (step 3 of gate movers). A card that matches no open owner gate writes nothing (mode `none`).
 * A matched card whose reply thread is the Coordinator gets only the routing line (`route`: `reply` already sent the answer there). Any other reply thread
 * gets the header, the decision-answer line and the answer text (`full`). A failure writes `card-answer-forward-failed`, with `uncertain: true` when the message
 * may have arrived or when it is not known that the card stood for a gate. The gate stays on the open list until it is answered, so an uncertain forward is still seen. It never throws.
 */
async function forwardGateAnswer(p: ForwardInput): Promise<{ mode: string }> {
  const fail = (detail: string, certain = false) => {
    appendWorkflowRow({ workflow: "decision", run: p.runId, stage: "forward-gate", key: p.key, outcome: "card-answer-forward-failed", card: p.runId, detail, ...(certain ? {} : { uncertain: true }) });
    return { mode: "failed" };
  };
  try {
    const match = await runCommand(openItemsBin(), ["--match"], { timeout: 30000, input: JSON.stringify({ runId: p.runId, item: p.item, links: p.links }) });
    if (match.code !== 0) return fail(`open-items --match failed (exit ${match.code ?? "none"})`);
    let found: any;
    try {
      found = JSON.parse(match.stdout);
    } catch {
      return fail("open-items --match printed no JSON");
    }
    if (!found || typeof found !== "object") return fail("open-items --match printed no object");
    if (found.gate === null || found.gate === undefined || found.gate === "") return { mode: "none" };
    if (typeof found.gate !== "string") return fail("open-items --match printed a gate that is not a key");
    const gate: string = found.gate;
    const at = gate.lastIndexOf(":");
    if (at <= 0) return fail("gate key has no run id", true);
    const gateRun = gate.slice(0, at);
    const name = gate.slice(at + 1);
    const sendLine = `decision-answer send --run ${gateRun} --wait ${name} --id ${p.key}-1 --choice ${p.choice} --reason-stdin`;
    const route = p.replyThreadId !== "" && p.replyThreadId === p.coordinatorId;
    if (p.coordinatorId === "") return fail("no coordinator thread id", true);
    const message = route
      ? `The card answer above (card ${p.runId}) is for gate ${gate}; deliver it once with: ${sendLine}`
      : `Card ${p.runId} answers gate ${gate} (ask ${name}):\n${sendLine}\n${p.text}`;
    const sent = await sendAndClassify(p.coordinatorId, message);
    if (!sent.ok) return fail(sent.detail, sent.refused);
    const mode = route ? "route" : "full";
    appendWorkflowRow({ workflow: "decision", run: p.runId, stage: "forward-gate", key: p.key, outcome: "card-answer-forwarded", card: p.runId, gate, mode });
    return { mode };
  } catch (error) {
    return fail(String(error).slice(0, 200));
  }
}

/** The one line the Coordinator receives. A flagged answer says so in words: the Coordinator must not act on it. The signalling thread's title goes on its OWN trailing line `(answered by <title>)` (`unknown` when T3 gave none), never inline after the reason, so a reason cannot imitate it. The line is always there. The title is cut at 80 characters. */
export function replyText(key: string, j: JudgedAnswer, answeredBy = ""): string {
  const by = String(answeredBy).replace(/\s+/g, " ").trim().slice(0, BY_MAX);
  const tail = `\n(answered by ${by !== "" ? by : "unknown"})`;
  if (!j.choiceValid) {
    return `Decision ${key}: other. NOT A LISTED CHOICE "${j.rawChoice}"${j.ownReason !== "" ? `: ${j.ownReason}` : ""}. Ask Michael what he meant before acting.${tail}`;
  }
  if (j.reasonMissing) return `Decision ${key}: ${j.choice}. REASON MISSING: this choice needs a reason and none came. Ask Michael for it before acting.${tail}`;
  return (j.reason !== "" ? `Decision ${key}: ${j.choice}. ${j.reason}` : `Decision ${key}: ${j.choice}.`) + tail;
}

function choicesLine(choices: DecisionChoice[]): string {
  return choices.map((c) => `${c.value}${c.requireReason ? " (needs a reason)" : ""}${c.description ? ` — ${c.description}` : ""}`).join("; ");
}

/** The message Main gets when a card opens. The person reads it as it stands, so the decision comes first and the note for the agent comes last. */
export function mainNoticeText(p: { key: string; runId: string; decision: string; recommendation: string; links: Array<{ label: string; url: string }>; choices: DecisionChoice[] }): string {
  return [
    `New decision: ${p.decision}`,
    `Recommendation: ${p.recommendation}`,
    `Choices: ${choicesLine(p.choices)}`,
    ...p.links.map((l) => `Link — ${l.label}: ${l.url}`),
    "",
    `(For the agent in Main: reply with this decision and its recommendation in one to three plain sentences, then ask which choice. This message is not an answer: never choose, and answer no card until Michael answers in this chat. Then answer the card with the main-inbox skill. Card ${p.key}, runId ${p.runId}, name decision.)`,
  ].join("\n");
}

/** The question as one chat message for Main (the off switch), with the command that forwards Main's answer to the reply thread. */
export function offNoticeText(p: { key: string; decision: string; recommendation: string; replyThreadId: string; links: Array<{ label: string; url: string }>; choices: DecisionChoice[] }): string {
  const lines = [
    `Decision needed [${p.key}] (reply thread: ${p.replyThreadId || "none"}): ${p.decision} Recommendation: ${p.recommendation}`,
    ...p.links.map((l) => `Link — ${l.label}: ${l.url}`),
    `Choices: ${choicesLine(p.choices)}`,
  ];
  if (p.replyThreadId !== "") {
    lines.push(
      `Answer here in chat. Then forward your answer to the reply thread with: t3 thread send ${p.replyThreadId} - <<'DECISION_MSG_END'`,
      `Decision ${p.key}: <choice>. <reason>`,
      "(answered by Main)",
      "DECISION_MSG_END",
    );
  } else {
    lines.push("Answer here in chat.");
  }
  return lines.join("\n");
}

workflow(
  "decision",
  {
    version: 1,
    asks: { decision: "Decisions waiting on you" },
    payload: Schema.Struct({
      key: Schema.String,
      decision: Schema.String,
      recommendation: Schema.String,
      choices: Schema.Array(Schema.Unknown),
      links: Schema.optionalKey(Schema.Array(Schema.Struct({ label: Schema.String, url: Schema.String }))),
      replyThreadId: Schema.optionalKey(Schema.String),
      urgent: Schema.optionalKey(Schema.Boolean),
      mainThreadId: Schema.optionalKey(Schema.String),
      notifyThreadId: Schema.optionalKey(Schema.String),
      timeout: Schema.optionalKey(Schema.String),
      item: Schema.optionalKey(Schema.String),
    }),
    returns: Schema.Struct({ outcome: Schema.String, key: Schema.String, choice: Schema.String }),
  },
  Effect.fn(function* (
    payload: {
      key: string;
      decision: string;
      recommendation: string;
      choices: unknown[];
      links?: Array<{ label: string; url: string }>;
      replyThreadId?: string;
      urgent?: boolean;
      mainThreadId?: string;
      notifyThreadId?: string;
      timeout?: string;
      item?: string;
    },
    run?: { id: string },
  ) {
    const key = String(payload.key);
    const runId = String(run?.id ?? key);
    const urgent = payload.urgent === true;
    // The open item this card is about (S1, stalled-items.ts): the watchdog reads it back from `request.data.item` and then sends nothing more about that item while the card is open.
    const itemKey = String(payload.item ?? "").trim();
    const { links, dropped: droppedLinks } = usableLinks(payload.links);
    const normChoices = normaliseChoices(payload.choices);
    const wantMain = String(payload.mainThreadId ?? "").trim();
    const mainThreadId = wantMain !== "" && THREAD_ID_SHAPE.test(wantMain) ? wantMain : MAIN_THREAD_ID;
    const row = (extra: Record<string, unknown>) => appendWorkflowRow({ workflow: "decision", run: runId, stage: "decision", key, ...extra });
    const done = (outcome: string, choice: string) => ({ outcome, key, choice });

    const sw = yield* step(
      "read-switch",
      { returns: Schema.Struct({ off: Schema.Boolean }) },
      Effect.gen(function* () {
        const entry = yield* T3.store.entry(SWITCH_KEY, Schema.Unknown).get;
        return { off: Option.isSome(entry) && entry.value === "off" };
      }),
    );

    const thread = yield* resolveThread(payload.notifyThreadId);
    const owner: OwnerCtx = { run: runId, threadId: thread.threadId, threadSource: thread.source };
    // An empty reply thread falls back to the Coordinator thread. A non-empty one that is not shaped like a thread id is no reply thread at all (no fallback): the `reply` step records "bad reply thread id".
    const wantReply = String(payload.replyThreadId ?? "").trim();
    const replyBad = wantReply !== "" && !THREAD_ID_SHAPE.test(wantReply);
    const replyThreadId = replyBad ? "" : wantReply || thread.threadId;

    if (sw.off) {
      const sent = yield* step(
        "off-notice",
        { returns: Schema.Struct({ delivered: Schema.Boolean, detail: Schema.String }) },
        Effect.gen(function* () {
          const text = offNoticeText({ key, decision: payload.decision, recommendation: payload.recommendation, replyThreadId, links, choices: normChoices });
          const res = yield* Effect.promise(() => sendToThread(runCommand, mainThreadId, text));
          row({ outcome: "off", delivered: res.ok, detail: res.detail });
          if (!res.ok && replyThreadId !== "") {
            // Main could not be reached: say so to the reply thread. A failure here is only logged.
            const told = yield* Effect.promise(() => sendToThread(runCommand, replyThreadId, `Decision ${key} could not reach Main (the inbox is off): ${payload.decision}`));
            if (!told.ok) row({ outcome: "off-notice-undelivered", detail: told.detail });
          }
          return { delivered: res.ok, detail: res.detail };
        }),
      );
      return done(sent.delivered ? "off" : "off-undelivered", "");
    }

    const opened = yield* step(
      "log-opened",
      { returns: Schema.Struct({ startedAtMs: Schema.Number }) },
      Effect.gen(function* () {
        // Main first, then the card: a failed post never stops the card. The Coordinator is told, because the phone will not show this one.
        const text = mainNoticeText({ key, runId, decision: payload.decision, recommendation: payload.recommendation, links, choices: normChoices });
        const sent = yield* Effect.promise(() => sendToThread(runCommand, mainThreadId, text));
        let coordinatorTold = false;
        if (!sent.ok && thread.threadId !== "") {
          const told = yield* Effect.promise(() => sendToThread(runCommand, thread.threadId, `Decision ${key} is open, but T3 did not confirm its message in Main: ${payload.decision}`));
          coordinatorTold = told.ok;
        }
        row({ outcome: "opened", urgent, mainNotified: sent.ok, ...(sent.ok ? {} : { mainDetail: sent.detail, coordinatorTold }), ...(droppedLinks > 0 ? { droppedLinks } : {}), ...(itemKey !== "" ? { item: itemKey } : {}) });
        return { startedAtMs: Date.now() };
      }),
    );

    const askOpts: { title: string; kind: string; data: unknown; links?: Array<{ label: string; url: string }>; choices: DecisionChoice[]; timeout?: string; notify: boolean } = {
      title: `${key}: ${payload.decision} Recommendation: ${payload.recommendation}`,
      kind: "decision",
      data: { key, decision: payload.decision, recommendation: payload.recommendation, replyThreadId, urgent, choices: normChoices, ...(itemKey !== "" ? { item: itemKey } : {}) },
      choices: normChoices,
      notify: false,
    };
    if (links.length > 0) askOpts.links = links;
    if (payload.timeout) askOpts.timeout = payload.timeout;
    const answer = yield* askOwner("decision", askOpts, owner);

    const given = yield* step(
      "log-answered",
      { returns: Schema.Struct({ answered: Schema.Boolean, choice: Schema.String, text: Schema.String }) },
      Effect.gen(function* () {
        const waitMs = Math.max(0, Date.now() - opened.startedAtMs);
        if (!Option.isSome(answer)) {
          row({ outcome: "timeout", waitMs });
          return { answered: false, choice: "", text: "" };
        }
        const raw: any = answer.value;
        const j = judgeAnswer(raw, normChoices);
        const answeredBy = typeof raw === "object" && raw !== null && typeof raw.answeredBy === "string" ? raw.answeredBy : "";
        row({
          outcome: "answered",
          choice: j.choice,
          choiceValid: j.choiceValid,
          reasonMissing: j.reasonMissing,
          hasReason: j.hasReason,
          waitMs,
          answeredBy,
          ...(j.choiceValid ? {} : { rawChoice: j.rawChoice }),
        });
        return { answered: true, choice: j.choice, text: replyText(key, j, answeredBy) };
      }),
    );
    if (!given.answered) return done("timeout", "");

    yield* step(
      "reply",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        if (replyThreadId === "") {
          row({ outcome: "reply-undelivered", detail: replyBad ? "bad reply thread id" : "no reply thread id" });
          return { ok: false };
        }
        const res = yield* Effect.promise(() => sendAndClassify(replyThreadId, given.text));
        if (!res.ok) {
          const passOn = `T3 refused this answer for thread ${replyThreadId}, so it did not arrive. Pass it on once, exactly as it stands below:\n${given.text}`;
          const look = `The answer to decision ${key} was sent to thread ${replyThreadId}, but T3 did not confirm it, so it may still arrive. Do not send it again: the waiting thread must hear it once. Read that thread, and if the answer is not there, tell Michael. Workflow run ${runId} holds the answer.`;
          // The Coordinator hears it, or Main when the Coordinator cannot. At most one thread is ever given the answer to pass on.
          let warning = res.refused ? passOn : look;
          let toldThread = "";
          for (const id of new Set([thread.threadId, mainThreadId])) {
            if (id === "" || id === replyThreadId) continue;
            const told = yield* Effect.promise(() => sendAndClassify(id, warning));
            if (told.ok) {
              toldThread = id;
              break;
            }
            if (!told.refused) warning = look;
          }
          row({ outcome: res.refused ? "reply-undelivered" : "reply-unconfirmed", thread: replyThreadId, detail: res.detail, told: toldThread });
        }
        return { ok: res.ok };
      }),
    );
    // Step 3 (gate movers): appended after `reply`, so a run journaled before it replays unchanged. A card about an open owner gate also reaches that gate's run.
    yield* step(
      "forward-gate",
      { returns: Schema.Struct({ mode: Schema.String }) },
      Effect.gen(function* () {
        return yield* Effect.promise(() =>
          forwardGateAnswer({
            runId,
            key,
            item: itemKey,
            links,
            choice: given.choice,
            text: given.text,
            coordinatorId: thread.threadId,
            replyThreadId,
          }),
        );
      }),
    );
    return done("answered", given.choice);
  }),
);
