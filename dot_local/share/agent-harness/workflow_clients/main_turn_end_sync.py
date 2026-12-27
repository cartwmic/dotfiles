#!/usr/bin/env python3
"""Detached end-of-turn background sorter for Main (personal profile only; excluded from work).

Started detached by Main's Stop hook so nobody waits at turn end:
1. Exits in <1ms for any non-Main thread or nested sync call.
2. Coalesces rapid back-to-back messages into one run via non-blocking flock + short debounce.
3. Uses a model-free pending check first: if nothing new arrived since the cursor, makes zero model calls.
4. Otherwise runs `unread-results sync` (and refreshes stale Plane cache) in the background so the next catch-up takes seconds.

Kept self-contained in one file so it is trivial to delete if per-message tagging (AGENT-741) replaces the sorter.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

_WORKFLOW_CLIENTS = str(Path(__file__).resolve().parent)
if _WORKFLOW_CLIENTS not in sys.path:
    sys.path.insert(0, _WORKFLOW_CLIENTS)


def _state_dir() -> Path:
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return Path(os.environ.get("FLEET_VIEW_STATE") or root / "agent-ops")


def _is_main_thread(db_path: Path, thread_id: str) -> bool:
    if not thread_id or not db_path.is_file():
        return False
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=0.5)
        try:
            con.execute("PRAGMA query_only=1")
            row = con.execute(
                "SELECT title FROM orchestration_v2_projection_threads WHERE thread_id = ? LIMIT 1",
                (thread_id,),
            ).fetchone()
            return bool(row and str(row[0] or "").strip().lower() == "main")
        finally:
            con.close()
    except sqlite3.Error:
        return False


def _append_log(state_dir: Path, row: dict) -> None:
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        with (state_dir / "main-turn-sync.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass


def _unread_bin() -> str:
    env_b = os.environ.get("FLEET_VIEW_UNREAD_RESULTS", "").strip()
    if env_b:
        return env_b
    local = Path.home() / ".local/bin/unread-results"
    if local.is_file():
        return str(local)
    return "unread-results"


def run_worker(thread_id: str, db_path: Path, state_dir: Path, delay_s: float) -> int:
    if not _is_main_thread(db_path, thread_id):
        return 0
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "main-turn-sync.lock"
    recheck_path = state_dir / "main-turn-sync.recheck"
    lock_fh = lock_path.open("a", encoding="utf-8")
    try:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Another worker is already debouncing or syncing: touch recheck so it coalesces this turn too
            try:
                recheck_path.write_text(str(time.time()), encoding="utf-8")
            except OSError:
                pass
            return 0

        import unread_results as ur
        try:
            import item_context as ic
        except ImportError:
            ic = None

        ur_state = Path(os.environ.get("UNREAD_RESULTS_STATE") or state_dir / "unread-results.json")
        sign_in = Path(os.environ.get("UNREAD_RESULTS_SIGN_IN") or ur.DEFAULT_SIGN_IN)
        notices_file = state_dir / "waiting-main.json"

        for _pass in range(3):
            if delay_s > 0:
                time.sleep(delay_s)
            try:
                recheck_path.unlink()
            except OSError:
                pass

            t0 = time.monotonic()
            try:
                pending = ur.check_pending_sync(
                    ur_state, thread_id, db_path, sign_in,
                    notices_path=notices_file if notices_file.is_file() else None,
                )
            except Exception as exc:
                _append_log(state_dir, {
                    "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "thread": thread_id,
                    "outcome": "error",
                    "error": str(exc)[:200],
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                })
                return 0
            if int(pending.get("pending_messages") or 0) == 0 and int(pending.get("pending_notices") or 0) == 0:
                _append_log(state_dir, {
                    "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "thread": thread_id,
                    "outcome": "skipped-no-new",
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                })
                if not recheck_path.exists():
                    break
                continue

            # Sync active_decisions from Main's latest saved check-in before running unread-results sync (1-astra-11)
            if ic is not None:
                safe_tid = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in thread_id)
                shot_p = state_dir / "check-ins" / f"{safe_tid}.json"
                if shot_p.is_file():
                    try:
                        shot_doc = json.loads(shot_p.read_text(encoding="utf-8"))
                        if isinstance(shot_doc, dict):
                            ic.save_active_decisions_to_cache(state_dir / "plane-context-cache.json", shot_doc, None)
                    except (OSError, ValueError):
                        pass

            action_id = f"turn-sync-{int(time.time() * 1000)}"
            cmd = [
                _unread_bin(), "sync",
                "--thread", thread_id,
                "--state", str(ur_state),
                "--db", str(db_path),
                "--check-in-id", action_id,
                "--budget-seconds", "90",
            ]
            if notices_file.is_file():
                cmd += ["--notices-file", str(notices_file)]
            env = dict(os.environ, UNREAD_RESULTS_IN_SYNC="1")
            info = {}
            sync_err = ""
            rc = None
            outcome = "ok"
            try:
                proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=110, env=env)
                rc = proc.returncode
                if rc == 0:
                    try:
                        info = json.loads(proc.stdout)
                    except ValueError:
                        outcome = "failed"
                        sync_err = "unreadable sync JSON"
                else:
                    outcome = "failed"
                    sync_err = (proc.stderr or proc.stdout or "").strip()[-200:]
            except subprocess.TimeoutExpired:
                outcome = "timeout"
                sync_err = "unread-results sync timed out after 110s"
            except OSError as exc:
                outcome = "error"
                sync_err = str(exc)[:200]

            if outcome == "ok" and int(info.get("remaining_chunks") or 0) > 0:
                outcome = "partial"

            # Refresh Plane cache if last actual Plane fetch is older than 5 minutes (use fetched_at, not mtime, 2-astra-16)
            plane_refreshed = False
            plane_err = None
            if ic is not None:
                pc = state_dir / "plane-context-cache.json"
                fetched_at = 0.0
                if pc.is_file():
                    try:
                        pdoc = json.loads(pc.read_text(encoding="utf-8"))
                        if isinstance(pdoc, dict):
                            ft = pdoc.get("fetched_at")
                            if isinstance(ft, (int, float)) and ft > 0:
                                fetched_at = float(ft)
                            elif isinstance(pdoc.get("items"), dict) and pdoc["items"]:
                                ts_vals = [
                                    float(v.get("fetched_at") or 0.0)
                                    for v in pdoc["items"].values()
                                    if isinstance(v, dict) and isinstance(v.get("fetched_at"), (int, float))
                                ]
                                if ts_vals:
                                    fetched_at = max(ts_vals)
                    except (OSError, ValueError):
                        fetched_at = 0.0
                stale = (fetched_at <= 0.0) or ((time.time() - fetched_at) > 300)
                if stale:
                    try:
                        pf = ic.fetch_plane_index(pc)
                        plane_err = pf.get("error") if isinstance(pf, dict) else None
                        plane_refreshed = not bool(plane_err)
                        if plane_err and outcome == "ok":
                            outcome = "partial"
                    except Exception as exc:
                        plane_err = str(exc)[:200]
                        if outcome == "ok":
                            outcome = "partial"

            _append_log(state_dir, {
                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "action_id": action_id,
                "thread": thread_id,
                "outcome": outcome,
                "exit": rc,
                "error": sync_err or plane_err or None,
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "messages": info.get("messages"),
                "added": info.get("added"),
                "updated": info.get("updated"),
                "chunks": info.get("chunks"),
                "remaining_chunks": info.get("remaining_chunks"),
                "cost_usd": info.get("cost_usd"),
                "plane_refreshed": plane_refreshed,
            })
            if not recheck_path.exists():
                break
        return 0
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fh.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="main_turn_end_sync")
    ap.add_argument("--thread", default=os.environ.get("T3CODE_THREAD_ID", ""))
    ap.add_argument("--db", default=os.environ.get("FLEET_VIEW_T3_DB") or str(Path.home() / ".t3/userdata/statev2.sqlite"))
    ap.add_argument("--state-dir", default="")
    ap.add_argument("--delay", type=float, default=None)
    ns = ap.parse_args(argv)
    if os.environ.get("UNREAD_RESULTS_IN_SYNC") == "1" or os.environ.get("MAIN_TURN_END_SYNC_DISABLE") == "1":
        return 0
    if not ns.thread:
        return 0
    delay_s = ns.delay
    if delay_s is None:
        raw_d = os.environ.get("MAIN_TURN_END_SYNC_DELAY_SECONDS", "8").strip()
        try:
            delay_s = max(0.0, float(raw_d))
        except ValueError:
            delay_s = 8.0
    sd = Path(ns.state_dir) if ns.state_dir else _state_dir()
    return run_worker(ns.thread, Path(ns.db), sd, delay_s)


if __name__ == "__main__":
    raise SystemExit(main())
