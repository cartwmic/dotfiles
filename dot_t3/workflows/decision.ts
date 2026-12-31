// Native T3 workflow: the decision inbox (owner ask #1464, Plane AGENT-146). Personal profile only, like every T3 workflow.
// One decision for the owner is one T3 question card of kind `decision`. There is no model step: a run is code, one ask and a reply.
// Started with `t3 workflow start decision --key <short-name> --json --input '{...}'`; the same key is the same run, so a double start opens no second card.
//
// Payload: `key` (the same string as `--key`), `decision` (question and context), `recommendation`, `choices` (strings or { value, description?, requireReason? }), `links`, `replyThreadId` (where the answer goes,
// default the Coordinator thread), `urgent`, `mainThreadId` (default Main; gets the new-card message when the Coordinator cannot be told, or the question itself when the switch is off), `notifyThreadId` (the Coordinator thread, which gets the new-card message; when it is empty the thread is looked up), `timeout` (none by default).
// The card title is `<decision> Recommendation: <recommendation>`; `request.data` carries key, decision, recommendation, replyThreadId, urgent, choices and optional intent, so Main can list the card from `t3 workflow questions --kind decision --json`.
// Two doors answer one card: T3's Workflows page, and Main's chat turn (`t3 workflow signal --run <id> --wait decision --id <id> '{"choice":...,"reason":...}'`).
//
// When T3 does not confirm that message, or no Coordinator is known, the message goes to Main instead. The card stays the record, and the answer goes through it.
// That post lives INSIDE `log-opened`, not in a step of its own, on purpose: T3 replays a waiting run on the current code, so a new step before the ask would run when an already waiting card is answered.
// For the same reason the choice ids below must not change for a payload that is already on a card. Fix the input in decision-open instead.
//
// Choices: every caller choice becomes a safe id ([a-z0-9-], at most 40 characters; the original text moves to `description`), duplicates and a caller `dismissed` or `other` are dropped, and `dismissed` (the owner waves the card away) and `other` (requireReason) are always last.
// T3 itself refuses a signal at signal time (exit 1, nothing reaches this workflow) when the choice is not on the card or a choice marked requireReason has no reason (proved on T3 0.1.16). The checks here are
// defence in depth for an answer that gets past that: a choice that is not on the card, is not a string or is missing is recorded as `other` with `choiceValid:false` and the raw text kept, and the reply to
// the Coordinator says so; a choice that needs a reason (and `other`) with no reason is `reasonMissing:true` and the reply says so. Neither is a failed run: they are flags.
// A delivered answer is `{choice, answeredBy, answeredAt}` (+ `reason`); `answeredBy` is the TITLE of the signalling thread (not caller-controlled), and the reply ends with `(answered by <title>)` on its own last line.
//
// Links: T3 pauses the run, with no card, on any link that is not `{label, url}` with a non-blank label and an http or https url. So a link that fails that test is dropped before the card opens, and the `opened` row says
// `droppedLinks: n`. Thread ids (`replyThreadId`, `mainThreadId`) must match `THREAD_ID_SHAPE` (ask-owner.ts): a bad `replyThreadId` is treated as no reply thread (row `reply-undelivered`, "bad reply thread id"), a bad `mainThreadId` falls back to Main.
//
// The way back: `t3 workflow store set decision-inbox '"off"'`. With it set the run sends the question to Main as a chat message (never to the reply thread) and ends: outcome `off`.
// Rows (workflows.jsonl, stage `decision`, every row has workflow, run and key): `opened` {urgent, postedIn (`coordinator`, `main` when the Coordinator could not be told, or `nowhere`), and when that is not `coordinator` postDetail (why not)}; `answered` {choice, choiceValid, reasonMissing, hasReason, waitMs, answeredBy, rawChoice when invalid};
// `withdrawn` {waitMs} (withdrawn when no `timeout` is set); `timeout` {waitMs} (when `timeout` is set and no answer came); `off` {delivered, detail}; `off-notice-undelivered` {detail}; `reply-undelivered` {thread, detail, told} (T3's record does not show the answer in the waiting thread, or there is no thread: `thread` is then "") and `reply-unconfirmed` {thread, detail, told} (the record cannot be read, so it may be there), where `told` lists each thread that was warned and whether that arrived. One row has the stage `reply`: `asking` {thread}, written before a thread is asked to pass the answer on, so that a restart knows it. No outcome ends in `-failed` except `card-answer-forward-failed` (the forward-gate step: the forward did not reach the Coordinator, or it is not known which gate the card stood for): off, withdrawn, timeout and answered are normal ends.
// The `answered` row is written BEFORE the reply is sent, so a failed reply adds a row and loses nothing.
// One resume per answer: the answer is sent once, and never again when T3's own record already shows it (`deliverToThread`). When it is not confirmed, one other thread, the Coordinator or else Main, gets the answer with the words "Look there first".
// Every side effect is inside a journaled step, so a replay (a signal resumes the run) never sends a second message or writes a second row.
import { URL } from "node:url";
import { runCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { appendWorkflowRow, bareId, collectNotices, deliverToThread, jobAt, linkedAnswer, linkedStatus, linkedDispatch, linkedReceipt, linkedReply, makeAskOwner, messageRecord, stageRows, THREAD_ID_SHAPE } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import type { OwnerCtx } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";

const { workflow, step } = T3;
// The one way this workflow asks the owner (workflow_clients/ask-owner.ts). This workflow passes `notify: false`, because its own `log-opened` step already posts each new card once in the Coordinator's thread; a second notice would show the card twice.
// A bare T3 `ask` is refused by tests/t3-workflows/test_ask_owner.py.
const { askOwner, resolveThread } = makeAskOwner(T3, { Effect, Schema, runCommand }, { workflow: "decision" });

const MAIN_THREAD_ID = "a6ef7baf-c273-4a3e-91f8-535cef4d7aaf";
const SWITCH_KEY = "decision-inbox";
const RAW_MAX = 80;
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

/** The one choice list used for the card, `data` and answer checks: caller choices as safe ids, no duplicates, then `dismissed` and `other` (requireReason), which no caller can set. */
export function normaliseChoices(raw: unknown): DecisionChoice[] {
  const out: DecisionChoice[] = [];
  const seen = new Set<string>(["dismissed", "other"]);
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
  out.push({ value: "dismissed", description: "Set the card aside with no answer" });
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
  job?: string;
  links: Array<{ label: string; url: string }>;
  choice: string;
  text: string;
  coordinatorId: string;
  /** The answer text is already in the Coordinator's thread: `reply` delivered it there. */
  coordinatorHasAnswer: boolean;
}

/**
 * Forward a folded card's answer to the gate's run, by code (step 3 of gate movers). A card that matches no open owner gate writes nothing (mode `none`).
 * When `reply` already put the answer in the Coordinator's thread, only the routing line follows it (`route`); otherwise the Coordinator gets the routing line and the answer text (`full`).
 * A failure writes `card-answer-forward-failed`, with `thread` when a send was tried. The gate stays on the open list until it is answered. It never throws.
 */
async function forwardGateAnswer(p: ForwardInput): Promise<{ mode: string }> {
  if (p.choice === "dismissed") return { mode: "none" }; // no answer to deliver: the gate keeps waiting and stays on the open list
  const fail = (detail: string, extra: Record<string, unknown> = {}) => {
    appendWorkflowRow({ workflow: "decision", run: p.runId, stage: "forward-gate", key: p.key, outcome: "card-answer-forward-failed", card: p.runId, detail, ...extra });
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
    if (at <= 0) return fail("gate key has no run id");
    const gateRun = gate.slice(0, at);
    const name = gate.slice(at + 1);
    const sendLine = `decision-answer send --run ${gateRun} --wait ${name} --id ${p.key}-1 --choice ${p.choice} --reason-stdin`;
    if (p.coordinatorId === "") return fail("no coordinator thread id");
    const mode = p.coordinatorHasAnswer ? "route" : "full";
    const message = mode === "route"
      ? `Card ${p.runId} answers gate ${gate} with the answer above; deliver it once with: ${sendLine}`
      : `Card ${p.runId} answers gate ${gate} (ask ${name}):\n${sendLine}\n${p.text}`;
    const sent = await deliverToThread(runCommand, p.coordinatorId, message, false, p.job);
    if (sent.state !== "delivered") return fail(sent.detail, { thread: p.coordinatorId });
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

/** The message about a new card, for the Coordinator, or for Main (`inMain`) when the Coordinator could not be told. In Main the person reads it as it stands, so the decision comes first and the note for the agent comes last. */
export function newCardText(p: { key: string; runId: string; decision: string; recommendation: string; background?: string; missing?: string; links: Array<{ label: string; url: string }>; choices: DecisionChoice[] }, inMain = false): string {
  const card = `Card ${p.key}, runId ${p.runId}, name decision.`;
  const missing = String(p.missing ?? "").replace(/\s+/g, " ").trim();
  return [
    `New decision: ${p.decision}`,
    `Recommendation: ${p.recommendation}`,
    ...(p.background ? [p.background] : []),
    ...(missing !== "" ? [`Missing: ${missing}`] : []),
    `Choices: ${choicesLine(p.choices)}`,
    ...p.links.map((l) => `Link — ${l.label}: ${l.url}`),
    "",
    inMain
      ? `(For the agent in Main: the Coordinator could not be told about this card. Use the main-inbox check-in guidance for this decision and advice. Ask which choice. This message is not an answer: never choose, and answer no card until Michael answers in this chat. Then answer the card with the main-inbox skill. If Michael only waves the card away, answer it "dismissed". ${card})`
      : `(For the Coordinator: ping Main right away only if this card is urgent or materially corrects a choice or recommendation already shown in chat; leave other non-urgent cards in the inbox for catch-up. This message is not an answer: never choose for Michael. ${card})`,
  ].join("\n");
}

/** The question as one chat message for Main (the off switch), with the command that forwards Main's answer to the reply thread. */
export function offNoticeText(p: { linkedSend?: string; key: string; decision: string; recommendation: string; background?: string; missing?: string; replyThreadId: string; links: Array<{ label: string; url: string }>; choices: DecisionChoice[] }): string {
  const missing = String(p.missing ?? "").replace(/\s+/g, " ").trim();
  const lines = [
    `Decision needed [${p.key}] (reply thread: ${p.replyThreadId || "none"}): ${p.decision} Recommendation: ${p.recommendation}`,
    ...(p.background ? [p.background] : []),
    ...(missing !== "" ? [`Missing: ${missing}`] : []),
    ...p.links.map((l) => `Link — ${l.label}: ${l.url}`),
    `Choices: ${choicesLine(p.choices)}`,
  ];
  if (p.linkedSend) {
    lines.push("After the owner answers, replace only <choice> and <reason> in the message. Call t3_thread_send once with the resulting JSON. If uncertain, check the original linked chat before retrying with the same request id. Keep the answer pending while disconnected.", p.linkedSend);
  } else if (p.replyThreadId !== "") {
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
      correction: Schema.optionalKey(Schema.Boolean),
      original: Schema.optionalKey(Schema.String),
      mainThreadId: Schema.optionalKey(Schema.String),
      notifyThreadId: Schema.optionalKey(Schema.String),
      timeout: Schema.optionalKey(Schema.String),
      item: Schema.optionalKey(Schema.String),
      missing: Schema.optionalKey(Schema.String),
      background: Schema.optionalKey(Schema.String),
      story: Schema.optionalKey(Schema.Unknown),
      intent: Schema.optionalKey(Schema.Unknown),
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
      correction?: boolean;
      original?: string;
      mainThreadId?: string;
      notifyThreadId?: string;
      timeout?: string;
      item?: string;
      missing?: string;
      background?: string;
      story?: unknown;
      intent?: unknown;
    },
    run?: { id: string },
  ) {
    const key = String(payload.key);
    const runId = String(run?.id ?? key);
    const urgent = payload.urgent === true || payload.correction === true;
    const original = payload.original?.trim();
    const quote = original ? `Correction. Original: ${original}` : "Correction (original not given).";
    const decision = payload.correction ? `${payload.decision}\n${quote}` : payload.decision;
    // The open item this card is about (S1, stalled-items.ts): the watchdog reads it back from `request.data.item` and then sends nothing more about that item while the card is open.
    const itemKey = String(payload.item ?? "").trim();
    const job = /^[A-Z]{2,}-\d+$/.test(itemKey) ? itemKey : undefined;
    const missing = String(payload.missing ?? "").replace(/\s+/g, " ").trim();
    const noAnswerOutcome = payload.timeout ? "timeout" : "withdrawn";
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
    const noticeBackground = payload.background || (payload.story && typeof payload.story === "object"
      ? (["what", "happened", "his_words", "today"] as const)
          .map(k => typeof (payload.story as Record<string, unknown>)[k] === "string" ? String((payload.story as Record<string, unknown>)[k]).replace(/\s+/g, " ").trim() : "")
          .filter(Boolean)
          .map(s => /[.?!\"'”’)]$/.test(s) ? s : s + ".")
          .join(" ")
      : "");

    if (sw.off) {
      const sent = yield* step(
        "off-notice",
        { returns: Schema.Struct({ delivered: Schema.Boolean, detail: Schema.String }) },
        Effect.gen(function* () {
          const linked = yield* Effect.promise(() => linkedReply(runCommand, replyThreadId));
          const linkedSend = linked ? JSON.stringify(linkedDispatch(linked, runId, `Decision ${key}: <choice>. <reason>\n(answered by Main)`, job ?? key)) : undefined;
          const text = offNoticeText({ linkedSend, key, decision, recommendation: payload.recommendation, ...(noticeBackground ? { background: noticeBackground } : {}), ...(missing !== "" ? { missing } : {}), replyThreadId, links, choices: normChoices });
          const res = yield* Effect.promise(() => deliverToThread(runCommand, mainThreadId, text, false, job));
          const delivered = res.state === "delivered";
          row({ outcome: "off", delivered, detail: res.detail });
          if (!delivered && replyThreadId !== "") {
            // Main could not be reached: say so to the reply thread. A failure here is only logged.
            const told = yield* Effect.promise(() => deliverToThread(runCommand, linked?.parent ?? replyThreadId, `Decision ${key} could not reach Main (the inbox is off): ${payload.decision}`, false, job));
            if (told.state !== "delivered") row({ outcome: "off-notice-undelivered", detail: told.detail });
          }
          return { delivered, detail: res.detail };
        }),
      );
      return done(sent.delivered ? "off" : "off-undelivered", "");
    }

    const opened = yield* step(
      "log-opened",
      { returns: Schema.Struct({ startedAtMs: Schema.Number, linked: Schema.optionalKey(Schema.Struct({ parent: Schema.String, environment: Schema.String, child: Schema.String })) }) },
      Effect.gen(function* () {
        const linked = yield* Effect.promise(() => linkedReply(runCommand, replyThreadId));
        const route = linked ? { linked } : {};
        if (collectNotices() && payload.urgent === false && !urgent && !missing && !payload.notifyThreadId) {
          row({ outcome: "opened", urgent, postedIn: "inbox", ...(itemKey !== "" ? { item: itemKey } : {}) });
          return { startedAtMs: Date.now(), ...route };
        }
        // A restart runs this step again, so each thread is searched for its own message before it is sent there. When the record cannot be read it is sent: a card shown twice is better than one not shown.
        const about = { key, runId, decision, recommendation: payload.recommendation, ...(noticeBackground ? { background: noticeBackground } : {}), ...(missing !== "" ? { missing } : {}), links, choices: normChoices };
        const toCoordinator = thread.threadId === "" ? { state: "absent", detail: "no Coordinator thread id" } : yield* Effect.promise(() => deliverToThread(runCommand, thread.threadId, newCardText(about), false, job));
        let postedIn = "coordinator";
        if (toCoordinator.state !== "delivered") {
          const toMain = yield* Effect.promise(() => deliverToThread(runCommand, mainThreadId, newCardText(about, true), false, job));
          postedIn = toMain.state === "delivered" ? "main" : "nowhere";
        }
        row({ outcome: "opened", urgent, postedIn, ...(postedIn === "coordinator" ? {} : { postDetail: toCoordinator.detail }), ...(droppedLinks > 0 ? { droppedLinks } : {}), ...(itemKey !== "" ? { item: itemKey } : {}) });
        return { startedAtMs: Date.now(), ...route };
      }),
    );

    const askOpts: { title: string; kind: string; data: unknown; links?: Array<{ label: string; url: string }>; choices: DecisionChoice[]; timeout?: string; notify: boolean } = {
      title: `${decision} Recommendation: ${payload.recommendation}${missing !== "" ? ` Missing: ${missing}` : ""}`,
      kind: "decision",
      data: {
        key,
        decision,
        recommendation: payload.recommendation,
        replyThreadId,
        urgent,
        choices: normChoices,
        ...(itemKey !== "" ? { item: itemKey } : {}),
        ...(missing !== "" ? { missing } : {}),
        ...(payload.background !== undefined ? { background: payload.background } : {}),
        ...(payload.story !== undefined ? { story: payload.story } : {}),
        ...(payload.intent !== undefined ? { intent: payload.intent } : {}),
      },
      choices: normChoices,
      notify: false,
    };
    if (links.length > 0) askOpts.links = links;
    if (payload.timeout) askOpts.timeout = payload.timeout;
    const answer = yield* askOwner("decision", askOpts, owner);

    let justAnswered = false; // still false after a restart: a journaled step does not run again
    const given = yield* step(
      "log-answered",
      { returns: Schema.Struct({ answered: Schema.Boolean, choice: Schema.String, text: Schema.String, release: Schema.optionalKey(Schema.Boolean) }) },
      Effect.gen(function* () {
        justAnswered = true;
        const waitMs = Math.max(0, Date.now() - opened.startedAtMs);
        if (!Option.isSome(answer)) {
          row({ outcome: noAnswerOutcome, waitMs });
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
        return { answered: true, choice: j.choice, release: j.choiceValid && !j.reasonMissing && j.choice !== "dismissed", text: replyText(key, j, answeredBy) };
      }),
    );
    if (!given.answered) return done(noAnswerOutcome, "");

    const linked = opened.linked;
    if (linked) {
      const assignment = job ?? jobAt(linked.child, opened.startedAtMs);
      const dispatch = linkedDispatch(linked, runId, given.text, assignment);
      let warned = false;
      let queued = false;
      for (let attempt = 0; ; attempt++) {
        const receipt = yield* step(
          "linked-receipt-" + attempt,
          { returns: Schema.Struct({ detail: Schema.String, warned: Schema.Boolean }) },
          Effect.gen(function* () {
            const started = Date.now();
            let detail = yield* Effect.promise(() => linkedReceipt(runCommand, linked, dispatch.message, opened.startedAtMs));
            let failure = "";
            if (detail === "missing" || (detail === "busy" && !queued)) {
              detail = yield* Effect.promise(() => linkedStatus(runCommand, linked));
              if (detail === "reachable") {
                const request = linkedAnswer(linked, runId, given.text, assignment, attempt);
                const sent = yield* Effect.promise(() => deliverToThread(runCommand, linked.parent, request, true, job));
                failure = sent.detail;
                detail = sent.state === "delivered" ? "parent-queued" : "parent-" + sent.state;
              }
            }
            let notified = warned;
            const notices: Array<{ recipient: string; state: string; detail: string }> = [];
            if (!warned && (detail.startsWith("environment-") || ["parent-absent", "parent-unknown", "unreadable"].includes(detail))) {
              const warning = `Decision ${key} is saved but delivery to ${linked.child} is pending (${detail}). Check the original parent ${linked.parent} and its connection to ${linked.environment}. The workflow retries automatically. Do not forward the answer or start another job.`;
              for (const recipient of new Set([thread.threadId, mainThreadId])) {
                if (!recipient || bareId(recipient) === bareId(linked.child)) continue;
                const notice = yield* Effect.promise(() => deliverToThread(runCommand, recipient, warning, false, job));
                notices.push({ recipient, state: notice.state, detail: notice.detail });
                if (notice.state === "delivered") {
                  notified = true;
                  break;
                }
              }
            }
            row({ stage: "reply", outcome: detail === "received" ? "delivered" : "linked-pending", detail, failure, notified, notices,
              thread: linked.child, parent: linked.parent, environment: linked.environment, attempt, durationMs: Date.now() - started });
            return { detail, warned: notified };
          }),
        );
        if (receipt.detail === "received") break;
        warned = receipt.warned;
        queued = queued || receipt.detail === "parent-queued";
        const awaitingReceipt = receipt.detail === "parent-queued" || receipt.detail === "busy";
        yield* T3.sleep("linked-reconnect-" + attempt, awaitingReceipt ? "30 seconds" : "10 minutes");
      }
    }

    const reply = yield* step(
      "reply",
      { returns: Schema.Struct({ ok: Schema.Boolean, release: Schema.optionalKey(Schema.Boolean), forwarder: Schema.optionalKey(Schema.String), recipient: Schema.optionalKey(Schema.String) }) },
      Effect.gen(function* () {
        if (linked) return { ok: true, release: given.release };
        const opening = `Decision ${key} is answered, but it ${replyThreadId === "" ? "has no thread to go to" : `was not confirmed in thread ${replyThreadId}`}`;
        // The Coordinator hears it, or Main when the send to the Coordinator failed: two threads told to pass it on would resume the lead twice.
        const others = [...new Set([thread.threadId, mainThreadId])].filter((id) => id !== "" && bareId(id) !== bareId(replyThreadId));
        const told: Array<{ thread: string; state: string }> = [];
        // A try that a restart cut short may have asked one of them to pass it on. The log says which, because T3's record cannot always be read. Then the waiting thread does not hear it from here, and nobody else is asked unless that one refuses.
        const asked = justAnswered ? "" : String(stageRows("decision", "reply").filter((r) => r.run === runId).at(-1)?.thread ?? "");
        let res = { state: "unknown", detail: "a restart cut the first try short, after somebody was asked to pass the answer on" };
        const release = given.release ?? (given.answered && Boolean(given.choice?.trim()) && given.choice.trim().toLowerCase() !== "dismissed" && !given.text.includes("REASON MISSING") && !given.text.includes("NOT A LISTED CHOICE"));
        if (asked === "") res = replyThreadId === "" ? { state: "absent", detail: replyBad ? "bad reply thread id" : "no reply thread id" } : yield* Effect.promise(() => deliverToThread(runCommand, replyThreadId, given.text, !justAnswered, job ?? jobAt(replyThreadId, opened.startedAtMs)));
        if (res.state === "delivered") return { ok: true, release };
        const task = replyThreadId === "" ? "Find who is waiting for it and pass it on once" : "Look there first. If it is not there, pass it on once";
        const warning = `${opening} (${res.detail}). ${task}, exactly as it stands below:\n${given.text}`;
        for (const id of others.slice(Math.max(0, others.indexOf(asked)))) {
          // The first try gave another reason in the brackets, so its message is found by its opening.
          const heard = id === asked && (yield* Effect.promise(() => messageRecord(runCommand, id, opening))) === "here";
          if (!heard) row({ stage: "reply", outcome: "asking", thread: id });
          const { state } = heard ? { state: "delivered" } : yield* Effect.promise(() => deliverToThread(runCommand, id, warning, false, job));
          told.push({ thread: id, state });
          if (state !== "absent") break;
        }
        row({ outcome: res.state === "absent" ? "reply-undelivered" : "reply-unconfirmed", thread: replyThreadId, detail: res.detail, told });
        const relay = told.find(t => t.state !== "absent");
        return release && replyThreadId
          ? { ok: false, ...(relay ? { forwarder: relay.thread } : {}), recipient: replyThreadId }
          : { ok: false };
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
            job,
            links,
            choice: given.choice,
            text: given.text,
            coordinatorId: thread.threadId,
            coordinatorHasAnswer: reply.ok && bareId(replyThreadId) === bareId(thread.threadId),
          }),
        );
      }),
    );
    return done("answered", given.choice);
  }),
);
