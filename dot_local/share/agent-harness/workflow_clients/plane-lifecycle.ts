// The Plane work-item lifecycle the T3 workflows share (AGENT-31). Personal profile only, like the workflows that import it.
//
// `change` must be given a live, open Plane work item (`planeItem`). One journaled step (`startRun`) checks it and claims it; progress comments follow the run; a run that ends
// without completing puts the item back to Todo; `merge-gate` moves it to Done after the merge. The structured `DEFER (PROJ-N):` check keeps a deferred review finding tied to an open item.
//
// This module IMPORTS NOTHING and does no I/O of its own: every call goes through an injected `PlaneClient` (workflow_clients/plane-item.ts `makePlaneClient`, which runs `plane-item`
// through the caller's async runner, never a blocking call: T3 runs a workflow on the server's single Node event loop). It uses only `export function` and returns promises, because the
// test loader (tests/t3-workflows/ts_loader.js) rewrites nothing else.
//
// The start guard and the claim are one step, so two runs cannot both pass it. A claim is a comment on the item, `[plane-lifecycle] run=<slug> id=<run id> event=started`, and a run's end
// is the same line with `event=ended`. A run is "held" by another when a `started` marker has no `ended` with the same id. After posting its own marker a run reads the comments back and
// the earliest unmatched marker (by created_at, then run id) wins: the loser posts `ended` and is refused. Reclaim limits: a holder that crashed without writing a `plane-run-end` row,
// or one on another personal host, holds the item until a caller sets `planeReclaim: true`.

export interface PlaneComment {
  id: string;
  created_at: string;
  text: string;
}

export interface PlaneShown {
  key: string;
  state: string;
  group: string;
  comments: PlaneComment[];
}

export type PlaneReadResult = { status: "ok"; item: PlaneShown } | { status: "missing" } | { status: "unreachable" };

export interface PlaneClient {
  /** Reads the item. `ok` with the item, `missing` when the project or item is not in Plane, `unreachable` for any other failure. */
  show(key: string, opts?: { comments?: boolean }): Promise<PlaneReadResult>;
  comment(key: string, text: string): Promise<boolean>;
  transition(key: string, state: string, group: string): Promise<{ ok: boolean; detail: string }>;
}

const KEY_RE = /^[A-Za-z][A-Za-z0-9]*-[0-9]+$/;
const MARKER_RE = /^\[plane-lifecycle\] run=(\S+) id=(\S+) event=(started|ended)(?: (.*))?$/;
const CLOSED_GROUPS = ["completed", "cancelled"];

export function planeKeyOk(key: string): boolean {
  return KEY_RE.test(String(key ?? ""));
}

function slugOfRunId(runId: string): string {
  return runId.replace(/-[0-9a-f]{8}$/, "");
}

function markerLine(runId: string, event: "started" | "ended", extra = ""): string {
  return `[plane-lifecycle] run=${slugOfRunId(runId)} id=${runId} event=${event}${extra ? ` ${extra}` : ""}`;
}

interface Marker {
  runId: string;
  event: string;
  createdAt: string;
  commentId: string;
}

function markersOf(comments: PlaneComment[]): Marker[] {
  const found: Marker[] = [];
  for (const c of comments) {
    for (const line of String(c.text ?? "").split("\n")) {
      const m = MARKER_RE.exec(line.trim());
      if (m) found.push({ runId: m[2], event: m[3], createdAt: String(c.created_at ?? ""), commentId: String(c.id ?? "") });
    }
  }
  return found;
}

/** The runs whose `started` marker has no `ended` marker with the same id, earliest first (created_at, then run id). */
export function unmatchedStarts(comments: PlaneComment[]): Array<{ runId: string; createdAt: string }> {
  const markers = markersOf(comments);
  const ended = new Set(markers.filter((m) => m.event === "ended").map((m) => m.runId));
  const seen = new Set<string>();
  const open: Marker[] = [];
  for (const m of markers) {
    if (m.event !== "started" || ended.has(m.runId) || seen.has(m.runId)) continue;
    seen.add(m.runId);
    open.push(m);
  }
  open.sort((a, b) => (a.createdAt < b.createdAt ? -1 : a.createdAt > b.createdAt ? 1 : a.runId < b.runId ? -1 : a.runId > b.runId ? 1 : 0));
  return open.map((m) => ({ runId: m.runId, createdAt: m.createdAt }));
}

export interface StartResult {
  /** `ok`, or why the run may not go on: `missing`, `closed`, `held`, `unreachable`, `invalid` (the key is not PROJ-N). */
  outcome: "ok" | "missing" | "closed" | "held" | "unreachable" | "invalid";
  runId: string;
  /** True when this run moved the item or took it over from a dead holder: only then does a failed run put it back to Todo. */
  owns: boolean;
  reclaimed: boolean;
  /** The run ids that held the item (a `held` outcome), or the ones reclaimed. */
  holders: string[];
  /** True when our `started` marker was posted (so a run-end row is owed whatever happens next). */
  markerPosted: boolean;
  detail: string;
}

/**
 * The start guard and the claim, as one step. In order: read the item (missing, closed or unreachable end it); look for runs holding it (held, unless every holder is reclaimable: `runEnded`
 * says its id has a run-end row, or `reclaim` is set); post our `started` marker; read back and let the earliest marker win; move the item to In Progress when it is not in a started state.
 * Every failure after the marker is posted posts our `ended` marker, best effort, so the next start does not find a holder that is gone.
 */
export function startRun(client: PlaneClient, opts: { key: string; runId: string; runName: string; reclaim: boolean; runEnded: (runId: string) => boolean }): Promise<StartResult> {
  return (async () => {
    const result = (outcome: StartResult["outcome"], detail: string, extra: Partial<StartResult> = {}): StartResult => ({
      outcome, runId: opts.runId, owns: false, reclaimed: false, holders: [], markerPosted: false, detail, ...extra,
    });
    if (!planeKeyOk(opts.key)) return result("invalid", `${JSON.stringify(String(opts.key ?? "").slice(0, 40))} is not a Plane work item key (PROJ-N)`);
    const read = await client.show(opts.key);
    if (read.status === "missing") return result("missing", `Plane has no work item ${opts.key}`);
    if (read.status !== "ok") return result("unreachable", `Plane could not be read for ${opts.key}`);
    if (CLOSED_GROUPS.includes(read.item.group)) return result("closed", `${opts.key} is ${read.item.state} (${read.item.group}): a run needs an open work item`);

    // Holders. Automatic reclaim needs every holder to have a run-end row; a forced one (planeReclaim) takes any.
    const holders = unmatchedStarts(read.item.comments).map((h) => h.runId);
    let reclaimed = false;
    if (holders.length > 0) {
      const how = opts.reclaim ? "forced" : holders.every((h) => opts.runEnded(h)) ? "automatic" : "";
      if (!how) {
        return result("held", `${opts.key} is held by run ${holders.join(", ")}; if it is dead (a cancelled run is), rerun with planeReclaim: true: that puts the item back to Todo and takes it`, { holders });
      }
      for (const h of holders) {
        const posted = await client.comment(opts.key, `${markerLine(h, "ended", `by=reclaim how=${how}`)}\nRun ${h} was reclaimed (${how}) by run ${opts.runId}.`);
        if (!posted) return result("unreachable", `Plane would not take the reclaim of run ${h} on ${opts.key}`, { holders });
      }
      reclaimed = true;
      // A forced reclaim takes an item from a run that may have been cancelled (a cancel delivers no rollback of its own), so the item goes back to Todo with the reason before our claim:
      // the previous holder abandoned it, and the move below to In Progress is ours. Warn-and-continue: a failed move leaves the item In Progress, which the claim accepts.
      if (how === "forced" && read.item.group !== "unstarted") {
        const back = await client.transition(opts.key, "Todo", "unstarted");
        if (back.ok) await client.comment(opts.key, `Run ${opts.runId} put this back to Todo: previous run ${holders.join(", ")} abandoned it.`).catch(() => false);
      }
    }

    const claimed = await client.comment(opts.key, `${markerLine(opts.runId, "started")}\nRun ${opts.runId} started.`);
    if (!claimed) return result("unreachable", `Plane would not take the start marker on ${opts.key}`, { reclaimed, holders });
    const abandon = async (outcome: StartResult["outcome"], detail: string, extra: Partial<StartResult> = {}) => {
      await client.comment(opts.key, `${markerLine(opts.runId, "ended", `outcome=${outcome}`)}\nRun ${opts.runId} did not start: ${outcome}.`).catch(() => false);
      return result(outcome, detail, { markerPosted: true, reclaimed, ...extra });
    };

    // Read back: the earliest unmatched marker is the holder. Two runs that read at the same moment both post; only one of them is first.
    const again = await client.show(opts.key);
    if (again.status !== "ok") return abandon("unreachable", `Plane could not be read back for ${opts.key}`);
    const first = unmatchedStarts(again.item.comments)[0];
    if (!first || first.runId !== opts.runId) {
      return abandon("held", `${opts.key} was claimed first by run ${first?.runId ?? "?"}; if it is dead, rerun with planeReclaim: true`, { holders: first ? [first.runId] : [] });
    }

    let moved = false;
    if (again.item.group !== "started") {
      const res = await client.transition(opts.key, "In Progress", "started");
      if (!res.ok) return abandon("unreachable", `${opts.key} could not be moved to In Progress (${res.detail})`);
      moved = true;
    }
    return result("ok", moved ? "claimed and moved to In Progress" : "claimed (already in progress)", { owns: moved || reclaimed, reclaimed, holders: reclaimed ? holders : [], markerPosted: true });
  })();
}

/** A progress comment (with links), warn-and-continue: never throws, `ok: false` when Plane would not take it. */
export function progress(client: PlaneClient, opts: { key: string; runId: string; text: string; links?: Array<{ label: string; url: string }> }): Promise<{ ok: boolean }> {
  return (async () => {
    try {
      const lines = [`Run ${opts.runId}: ${opts.text}`, ...(opts.links ?? []).map((l) => `${l.label}: ${l.url}`)];
      return { ok: await client.comment(opts.key, lines.join("\n")) };
    } catch {
      return { ok: false };
    }
  })();
}

/** Puts an item this run moved (or took over) back to Todo, with the reason. Warn-and-continue. `skipped` when the run does not own the item. */
export function rollback(client: PlaneClient, opts: { key: string; runId: string; owns: boolean; reason: string }): Promise<{ ok: boolean; skipped: boolean; detail: string }> {
  return (async () => {
    if (!opts.owns) return { ok: true, skipped: true, detail: "not owned" };
    try {
      const moved = await client.transition(opts.key, "Todo", "unstarted");
      if (!moved.ok) return { ok: false, skipped: false, detail: moved.detail };
      const said = await client.comment(opts.key, `Run ${opts.runId} put this back to Todo: ${opts.reason}`);
      return { ok: true, skipped: false, detail: said ? "moved to Todo" : "moved to Todo; the reason comment was not posted" };
    } catch (err) {
      return { ok: false, skipped: false, detail: String((err as Error)?.message ?? err).slice(0, 120) };
    }
  })();
}

/** The run's `ended` marker, so the next start does not find a holder that is gone. Warn-and-continue. */
export function endRun(client: PlaneClient, opts: { key: string; runId: string; outcome: string }): Promise<{ ok: boolean }> {
  return (async () => {
    try {
      return { ok: await client.comment(opts.key, `${markerLine(opts.runId, "ended", `outcome=${String(opts.outcome).replace(/\s+/g, "-").slice(0, 60)}`)}\nRun ${opts.runId} ended: ${opts.outcome}.`) };
    } catch {
      return { ok: false };
    }
  })();
}

/** The merge moved the item to Done. The caller retries a failure once; the PR-link comment is separate (`progress`) so a retry never repeats a transition that worked. */
export function markDone(client: PlaneClient, opts: { key: string }): Promise<{ ok: boolean; detail: string }> {
  return (async () => {
    try {
      return await client.transition(opts.key, "Done", "completed");
    } catch (err) {
      return { ok: false, detail: String((err as Error)?.message ?? err).slice(0, 120) };
    }
  })();
}

export interface PlaneClaim {
  key: string;
  runId: string;
  owns: boolean;
}

/** Closes a Plane claim (`plane-run-end`, rollback when incomplete, `ended` marker). Warn-and-continue: never throws. */
export function closePlaneClaim(client: PlaneClient, claim: PlaneClaim, result: { outcome: string; summary?: string }, log: (stage: string, outcome: string, extra: Record<string, unknown>) => void, checkReclaimed = false): Promise<void> {
  return (async () => {
    try {
      log("plane-run-end", result.outcome, { item: claim.key, run_id: claim.runId });
      if (checkReclaimed) {
        const read = await client.show(claim.key);
        if (read.status === "ok" && (!unmatchedStarts(read.item.comments).some((h) => h.runId === claim.runId) || CLOSED_GROUPS.includes(read.item.group))) {
          log("plane-rollback", "skipped", { item: claim.key, run_id: claim.runId, detail: "reclaimed or already ended", reason: result.outcome });
          return;
        }
      }
      if (result.outcome !== "completed") {
        const reason = `${result.outcome}${result.summary ? `: ${result.summary.replace(/\s+/g, " ").trim().slice(0, 160)}` : ""}`;
        const back = await rollback(client, { key: claim.key, runId: claim.runId, owns: claim.owns, reason });
        log("plane-rollback", back.skipped ? "skipped" : back.ok ? "moved" : "plane-degraded", { item: claim.key, run_id: claim.runId, detail: back.detail, reason: result.outcome });
      }
      const ended = await endRun(client, { key: claim.key, runId: claim.runId, outcome: result.outcome });
      if (!ended.ok) log("plane-end", "plane-degraded", { item: claim.key, run_id: claim.runId, detail: "the ended marker was not posted" });
    } catch (err) {
      log("plane-close", "failed", { item: claim.key, run_id: claim.runId, detail: String(err).slice(0, 120) });
    }
  })();
}

export interface PlaneKeys {
  /** The distinct keys, upper-cased, in order. */
  keys: string[];
  /** A `Plane: none` line. */
  none: boolean;
  /** `Plane:` lines whose value is neither a key nor `none`. */
  malformed: string[];
}

/** The `Plane:` lines of a PR body, read the way hooks/pr_plane_key.py reads them. */
export function extractPlaneKeys(body: string): PlaneKeys {
  const lines: string[] = [];
  const re = /^[ \t]*Plane:[ \t]*(.*?)[ \t\r]*$/gim;
  for (let m = re.exec(String(body ?? "")); m; m = re.exec(String(body ?? ""))) lines.push(m[1]);
  const keys: string[] = [];
  const malformed: string[] = [];
  let none = false;
  for (const v of lines) {
    if (KEY_RE.test(v)) {
      const k = v.toUpperCase();
      if (!keys.includes(k)) keys.push(k);
    } else if (v.toLowerCase() === "none" || v.toLowerCase().startsWith("none ")) none = true;
    else malformed.push(v.slice(0, 40));
  }
  return { keys, none, malformed };
}

export interface Deferral {
  key: string;
  text: string;
}

export interface InvalidDeferral {
  line: string;
  /** `defer-malformed`, `defer-plane-key`, `defer-closed` or `defer-unverified`. */
  reason: string;
}

const DEFER_LINE = /^DEFER(?:\*\*|__)?[ \t]*\(([A-Za-z][A-Za-z0-9]*-[0-9]+)\)(?:\*\*|__)?:(?:\*\*|__)?[ \t]+(\S.*)$/;

/**
 * The deferral lines of a review reply or PR body. Fenced code blocks and inline code spans are removed first (so quoted grammar cannot reject itself); leading list or quote markers and
 * bold marks are stripped; a line is a deferral when it then starts with the word DEFER (DEFERRED is not one, a lowercase defer is not one), and it must read exactly
 * `DEFER (PROJ-N): text` with a non-empty text. Anything else that starts with DEFER is `defer-malformed`.
 */
export function parseDeferrals(text: string): { valid: Deferral[]; invalid: InvalidDeferral[] } {
  let plain = String(text ?? "").replace(/^(`{3,}|~{3,})[^\n]*\n[\s\S]*?^\1[^\n]*$/gm, "");
  plain = plain.replace(/^(`{3,}|~{3,})[^\n]*\n[\s\S]*$/m, "").replace(/`[^`\n]*`/g, "");
  const valid: Deferral[] = [];
  const invalid: InvalidDeferral[] = [];
  for (const raw of plain.split("\n")) {
    let line = raw.trim();
    for (let prev = ""; prev !== line; ) {
      prev = line;
      line = line.replace(/^(?:[-*+]|\d+\.|>)[ \t]+/, "").trim();
    }
    line = line.replace(/^(?:\*\*|__)+/, "");
    if (!/^DEFER\b/.test(line)) continue;
    const m = DEFER_LINE.exec(line);
    if (m) valid.push({ key: m[1].toUpperCase(), text: m[2].trim() });
    else invalid.push({ line: line.slice(0, 120), reason: "defer-malformed" });
  }
  return { valid, invalid };
}

/**
 * Parses the deferrals and checks each key with `show` (0 read, 3 missing, 1 unreachable): a missing key is `defer-plane-key`, a Done or Cancelled one `defer-closed`, and a Plane that cannot
 * be read `defer-unverified` (fail closed: nothing passes on a key nobody checked). `unverified` is true when any key could not be read, so a caller can tell an outage from a bad finding.
 */
export function checkDeferrals(client: PlaneClient, text: string): Promise<{ valid: Deferral[]; invalid: InvalidDeferral[]; unverified: boolean }> {
  return (async () => {
    const parsed = parseDeferrals(text);
    const invalid = [...parsed.invalid];
    const valid: Deferral[] = [];
    const cache = new Map<string, string>();
    for (const d of parsed.valid) {
      if (!cache.has(d.key)) {
        let reason = "";
        try {
          const read = await client.show(d.key, { comments: false });
          reason = read.status === "missing" ? "defer-plane-key" : read.status !== "ok" ? "defer-unverified" : CLOSED_GROUPS.includes(read.item.group) ? "defer-closed" : "";
        } catch {
          reason = "defer-unverified";
        }
        cache.set(d.key, reason);
      }
      const reason = cache.get(d.key) ?? "";
      if (reason) invalid.push({ line: `DEFER (${d.key}): ${d.text}`.slice(0, 120), reason });
      else valid.push(d);
    }
    return { valid, invalid, unverified: invalid.some((i) => i.reason === "defer-unverified") };
  })();
}
