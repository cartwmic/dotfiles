// The vouch workflow's memory across launches (workflow_clients, imported by dot_t3/workflows/vouch.ts): the lineage log and the run locks.
// Only `export function`s, and only node: imports, so the workflow loader and the tests can both load it.
//
// Lineage log: <stateDir>/vouch-lineage.jsonl, one JSON row per line, keyed by the file's real path. Rows: `round` (one per round that reached a verdict decision),
// `end` (informational: state never depends on it) and `reset` (a person said start again, with a reason).
// A file's lineage state is the rows after its last `reset` or its last passing `round` row.
//
// Locks: <stateDir>/vouch-locks/<sha256(realpath) first 16 hex>.json holds {holder, run, file, outDir, started, heartbeat} (ms). A lock is live while
// `now - heartbeat < LOCK_TTL_MS`. The run refreshes the heartbeat after every agent step. No pid is read: inside T3 the pid is the long-lived server.
import * as fs from "node:fs";
import * as path from "node:path";
import * as crypto from "node:crypto";

const LOCK_TTL_MS = 45 * 60_000;
export function lockTtlMs(): number {
  return LOCK_TTL_MS;
}
export type LineageRow = Record<string, any>;
export type LockInfo = { holder: string; run: string; file: string; outDir: string; started: number; heartbeat: number };

export function lineagePath(stateDir: string): string {
  return path.join(stateDir, "vouch-lineage.jsonl");
}

export function readLineage(stateDir: string): LineageRow[] {
  try {
    return fs
      .readFileSync(lineagePath(stateDir), "utf8")
      .split("\n")
      .filter(Boolean)
      .map((l) => {
        try {
          return JSON.parse(l);
        } catch {
          return null;
        }
      })
      .filter(Boolean) as LineageRow[];
  } catch {
    return [];
  }
}

// Idempotent on (holder, round) for `round` rows and on (holder, t) for `end` rows (the holder is T3's run id), so a replayed step never counts a round twice
// and two launches under one name stay apart.
export function appendLineage(stateDir: string, row: LineageRow): boolean {
  fs.mkdirSync(stateDir, { recursive: true });
  const dupe = readLineage(stateDir).some(
    (r) => r.t === row.t && r.holder === row.holder && r.file === row.file && (row.t === "round" ? r.round === row.round : row.t === "end"),
  );
  if (dupe) return false;
  const now = new Date();
  fs.appendFileSync(lineagePath(stateDir), JSON.stringify({ utc: now.toISOString(), ...row }) + "\n");
  return true;
}

export type LineageState = { rounds: number; launches: number; limit: number; open: number; blocked: boolean; repeated: { cell: number; n: number }[] };

// The limit is 2 x the maxRounds of the span's FIRST round row (`thisMaxRounds` when there is none yet): a later launch with a higher or lower maxRounds cannot move it, so the
// run that stops at the limit and the launch after it agree on one number.
export function lineageState(rows: LineageRow[], realFile: string, thisMaxRounds: number): LineageState {
  const mine = rows.filter((r) => r.file === realFile);
  let start = 0;
  mine.forEach((r, i) => {
    if (r.t === "reset" || (r.t === "round" && r.outcome === "pass")) start = i + 1;
  });
  const span = mine.slice(start).filter((r) => r.t === "round");
  const first = span.length > 0 ? Number(span[0].max_rounds) || 0 : 0;
  const limit = 2 * (first || thisMaxRounds);
  const open = span.length ? Number(span[span.length - 1].open) || 0 : 0;
  const rounds = span.length;
  const perCell = new Map<number, Set<number>>();
  for (const r of span) for (const c of (r.cells as number[]) || []) perCell.set(c, (perCell.get(c) || new Set()).add(r.lineage_round));
  const repeated = [...perCell.entries()]
    .filter(([, s]) => s.size >= 2)
    .map(([cell, s]) => ({ cell, n: s.size }))
    .sort((a, b) => b.n - a.n || a.cell - b.cell);
  const launches = new Set(span.map((r) => r.holder)).size;
  return { rounds, launches, limit, open, blocked: rounds > 0 && rounds >= limit && open > 0, repeated };
}

export function fileLockPath(stateDir: string, realFile: string): string {
  return path.join(stateDir, "vouch-locks", crypto.createHash("sha256").update(realFile).digest("hex").slice(0, 16) + ".json");
}

export function folderLockPath(outDir: string): string {
  return path.join(outDir, ".vouch-run.lock");
}

function readLock(p: string): LockInfo | null {
  try {
    return JSON.parse(fs.readFileSync(p, "utf8"));
  } catch {
    return null;
  }
}

// none: no lock file; live: heartbeat inside the TTL; stale: older (a crashed run). A file that is not valid JSON counts as stale.
export function peekLock(p: string, nowMs: number): { state: "none" | "live" | "stale"; lock: LockInfo | null; minutesLeft: number } {
  if (!fs.existsSync(p)) return { state: "none", lock: null, minutesLeft: 0 };
  const lock = readLock(p);
  const left = lock ? LOCK_TTL_MS - (nowMs - Number(lock.heartbeat)) : 0;
  if (!lock || left <= 0) return { state: "stale", lock, minutesLeft: 0 };
  return { state: "live", lock, minutesLeft: Math.ceil(left / 60_000) };
}

function writeNew(p: string, info: LockInfo): boolean {
  try {
    fs.mkdirSync(path.dirname(p), { recursive: true });
    fs.writeFileSync(p, JSON.stringify(info), { flag: "wx" });
    return true;
  } catch {
    return false;
  }
}

// Claims every path for `holder` (flag wx: of two simultaneous launches one wins). A live lock of another holder refuses the whole claim and leaves no lock of ours behind.
// A stale lock is taken over (listed in `stale`, so the caller can log the dead run); a live lock of our own holder is refreshed.
export function claimLocks(paths: string[], info: LockInfo): { ok: boolean; heldPath: string; held: LockInfo | null; minutesLeft: number; stale: LockInfo[] } {
  const mine: string[] = [];
  const stale: LockInfo[] = [];
  for (const p of paths) {
    let got = writeNew(p, info);
    if (!got) {
      const seen = peekLock(p, info.heartbeat);
      if (seen.state === "live" && seen.lock && seen.lock.holder === info.holder) {
        fs.writeFileSync(p, JSON.stringify({ ...seen.lock, heartbeat: info.heartbeat }));
        got = true;
      } else if (seen.state === "stale" || seen.state === "none") {
        if (seen.lock) stale.push(seen.lock);
        fs.rmSync(p, { force: true });
        got = writeNew(p, info);
      }
    }
    if (!got) {
      releaseLocks(mine, info.holder);
      const now = peekLock(p, info.heartbeat);
      return { ok: false, heldPath: p, held: now.lock, minutesLeft: now.minutesLeft, stale: [] };
    }
    mine.push(p);
  }
  return { ok: true, heldPath: "", held: null, minutesLeft: 0, stale };
}

// Refreshes the heartbeat of every path this holder owns. It never takes a lock another holder has: a missing or stale lock is re-claimed (a resumed run), a fresh lock of
// another holder is left byte for byte as it was and the result is held:false.
export function touchLocks(paths: string[], info: LockInfo): { held: boolean } {
  let held = true;
  for (const p of paths) {
    try {
      const seen = peekLock(p, info.heartbeat);
      if (seen.state === "live" && seen.lock) {
        if (seen.lock.holder === info.holder) fs.writeFileSync(p, JSON.stringify({ ...seen.lock, heartbeat: info.heartbeat }));
        else held = false;
      } else {
        if (seen.state === "stale") fs.rmSync(p, { force: true });
        if (!writeNew(p, info)) held = false;
      }
    } catch {
      held = false;
    }
  }
  return { held };
}

export function releaseLocks(paths: string[], holder: string): void {
  for (const p of paths) {
    try {
      const lock = readLock(p);
      if (lock && lock.holder === holder) fs.rmSync(p, { force: true });
    } catch {
      // a lock that cannot be released ages out
    }
  }
}

// The stop text, action first so the 300-char summary slice never cuts it. `repeated` is lineageState's list (cells raised in 2 or more rounds).
export function nonConvergingText(rounds: number, launches: number, repeated: { cell: number; n: number }[]): string {
  const shown = repeated.slice(0, 8).map((c) => `L${c.cell} (${c.n})`);
  const more = repeated.length > 8 ? ` +${repeated.length - 8} more` : "";
  return (
    `non-converging after ${rounds} rounds over ${launches} launches; a person must decide; relaunch needs resetLineage with a reason. ` +
    `Cells raised in 2+ rounds: ${shown.length ? shown.join(", ") + more : "none cited"}`
  );
}
