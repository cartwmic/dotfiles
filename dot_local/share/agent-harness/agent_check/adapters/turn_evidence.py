from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from agent_check.domain.promise_check import (
    LookupResult,
    NamedReference,
    OpenReference,
    TurnCreation,
    TurnToolEvent,
    extract_turn_creations,
    is_note_path,
)


TAIL_BYTES = 2_000_000
LOOKUP_TIMEOUT_S = 5.0
CLOSED_PLANE_GROUPS = frozenset({"completed", "cancelled"})
CLOSED_PLANE_STATES = frozenset({"done", "cancelled", "canceled"})
_AGY_LINE_EXIT_RE = re.compile(r"(?:^|\n)\s*Command exited with code\s+([1-9]\d*)\b")
_AGY_TASK_ID_RE = re.compile(r"task id:\s*(\S+)", re.IGNORECASE)
_AGY_TASK_DONE_RE = re.compile(r'Task id\s+"([^"]+)"\s+finished with result:(.*)', re.DOTALL)
_HEX_RE = re.compile(r"^[0-9a-f]{8,32}$")
_CARD_OPEN_RUN_RE = re.compile(r"\bCard(?: open:\s*run\s+|:\s*)([0-9a-f]{8,32})\b", re.IGNORECASE)
_REPO_HINT_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")


def _read_tail_lines(path: Path) -> List[str]:
    size = path.stat().st_size
    with path.open("rb") as fh:
        fh.seek(max(0, size - TAIL_BYTES))
        chunk = fh.read()
    lines = chunk.decode("utf-8", "replace").splitlines()
    if size > TAIL_BYTES and lines:
        lines = lines[1:]
    return lines


def _path_in_git_repo(path_str: str, cwd: Optional[str] = None) -> bool:
    if not path_str or not path_str.strip():
        return False
    p = Path(path_str).expanduser()
    if not p.is_absolute():
        base = Path(cwd).expanduser() if cwd else Path.cwd()
        p = base / p
    p = p.resolve(strict=False)
    cur = p if p.is_dir() else p.parent
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    if cur == cur.parent:
        return False
    check = cur
    while True:
        if (check / ".git").exists():
            return True
        if check == check.parent:
            return False
        check = check.parent


def _is_stop_feedback_text(content: object) -> bool:
    if isinstance(content, str):
        return content.lstrip().startswith("Stop hook feedback:")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                if block["text"].lstrip().startswith("Stop hook feedback:"):
                    return True
            elif isinstance(block, str) and block.lstrip().startswith("Stop hook feedback:"):
                return True
    return False


def _result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return ""


def _unquote_arg(val: object) -> str:
    if not isinstance(val, str):
        return json.dumps(val, separators=(",", ":")) if isinstance(val, (dict, list)) else str(val or "")
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            parsed = json.loads(s)
            if isinstance(parsed, str):
                return parsed
        except ValueError:
            pass
    return val


def _events_from_claude_rows(rows: Sequence[dict]) -> Tuple[List[TurnToolEvent], Optional[str]]:
    events: List[TurnToolEvent] = []
    by_call_id: Dict[str, List[int]] = {}
    session_cwd: Optional[str] = None
    for row in rows:
        if isinstance(row.get("cwd"), str) and row["cwd"].strip():
            session_cwd = row["cwd"]
        rtype = row.get("type")
        msg = row.get("message") if isinstance(row.get("message"), dict) else {}
        role = msg.get("role") or row.get("role")
        content = msg.get("content") if "content" in msg else row.get("content")
        if rtype == "user" or role == "user":
            if isinstance(content, list):
                saw_tool_result = False
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        saw_tool_result = True
                        cid = str(block.get("tool_use_id") or "")
                        if cid in by_call_id:
                            out_text = _result_text(block.get("content"))
                            is_err = bool(block.get("is_error"))
                            for idx in by_call_id[cid]:
                                ev = events[idx]
                                events[idx] = TurnToolEvent(
                                    ev.kind,
                                    ev.name,
                                    ev.cwd,
                                    ev.args_text,
                                    ev.path,
                                    out_text,
                                    is_err,
                                    True,
                                    ev.in_repo,
                                )
                if saw_tool_result and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                    continue
            if row.get("isMeta") is True or _is_stop_feedback_text(content):
                continue
            events.clear()
            by_call_id.clear()
            continue
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                name = str(block.get("name") or "")
                cid = str(block.get("id") or "")
                inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                if name == "Bash":
                    ev = TurnToolEvent(kind="command", name=name, cwd=session_cwd or "", confirmed=False)
                else:
                    path = str(inp.get("file_path") or inp.get("path") or inp.get("Path") or "")
                    in_repo = _path_in_git_repo(path, cwd=session_cwd) if path else False
                    ev = TurnToolEvent(
                        kind="tool",
                        name=name,
                        args_text="" if name in ("Write", "Edit", "NotebookEdit") else json.dumps(inp, separators=(",", ":")),
                        path=path,
                        confirmed=False,
                        in_repo=in_repo,
                    )
                if cid:
                    by_call_id.setdefault(cid, []).append(len(events))
                events.append(ev)
    return events, session_cwd


def _events_from_antigravity_rows(rows: Sequence[dict]) -> Tuple[List[TurnToolEvent], Optional[str]]:
    steps = {}
    for row in rows:
        if isinstance(row.get("step_index"), int):
            steps[row["step_index"]] = row
    ordered = [steps[idx] for idx in sorted(steps)]

    last_user_pos = -1
    session_cwd: Optional[str] = None
    for pos, step in enumerate(ordered):
        if isinstance(step.get("cwd"), str) and step["cwd"].strip():
            session_cwd = step["cwd"]
        if step.get("source") == "USER_EXPLICIT":
            last_user_pos = pos

    turn_steps = ordered[last_user_pos + 1 :]
    finished_tasks: Dict[str, Tuple[bool, str]] = {}
    for step in turn_steps:
        content = str(step.get("content") or step.get("output") or "")
        m = _AGY_TASK_DONE_RE.search(content)
        if m:
            tid = m.group(1)
            body = m.group(2)
            failed = bool(_AGY_LINE_EXIT_RE.search(body))
            finished_tasks[tid] = (failed, body)

    events: List[TurnToolEvent] = []
    for pos, step in enumerate(turn_steps):
        tool_calls = step.get("tool_calls")
        if step.get("type") == "PLANNER_RESPONSE" and isinstance(tool_calls, list):
            next_steps = []
            for look in turn_steps[pos + 1 : pos + 1 + len(tool_calls)]:
                if look.get("source") == "USER_EXPLICIT" or look.get("type") == "PLANNER_RESPONSE":
                    break
                next_steps.append(look)
            for idx, tc in enumerate(tool_calls):
                if not isinstance(tc, dict):
                    continue
                name = str(tc.get("name") or "")
                raw_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                args = {k: _unquote_arg(v) for k, v in raw_args.items()}
                confirmed = idx < len(next_steps)
                failed = False
                nxt_text = ""
                if confirmed:
                    nxt = next_steps[idx]
                    nxt_text = str(nxt.get("content") or nxt.get("output") or "")
                    exit_code = nxt.get("exit_code")
                    status = str(nxt.get("status") or "").upper()
                    if status in ("RUNNING", "PENDING") or "running as a background task" in nxt_text.lower():
                        tm = _AGY_TASK_ID_RE.search(nxt_text)
                        if tm and tm.group(1) in finished_tasks:
                            failed, done_body = finished_tasks[tm.group(1)]
                            nxt_text = done_body
                            confirmed = True
                        else:
                            confirmed = False
                    else:
                        failed = (
                            bool(_AGY_LINE_EXIT_RE.search(nxt_text))
                            or (isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0)
                            or status in ("ERROR", "CANCELLED", "CANCELED", "FAILED")
                        )
                if name == "run_command":
                    events.append(TurnToolEvent("command", name, cwd=args.get("Cwd") or session_cwd or "", output=nxt_text, failed=failed, confirmed=confirmed))
                elif name in ("write_file", "edit_file"):
                    path = args.get("Path", "")
                    events.append(
                        TurnToolEvent(
                            kind="tool",
                            name=name,
                            path=path,
                            output=nxt_text,
                            failed=failed,
                            confirmed=confirmed,
                            in_repo=_path_in_git_repo(path, cwd=session_cwd),
                        )
                    )
                elif name == "call_mcp_tool":
                    srv = args.get("ServerName", "")
                    tname = args.get("ToolName", "")
                    full = f"mcp__{srv}__{tname}" if srv and tname else name
                    events.append(
                        TurnToolEvent(
                            kind="tool",
                            name=full,
                            args_text=args.get("Arguments", ""),
                            output=nxt_text,
                            failed=failed,
                            confirmed=confirmed,
                        )
                    )
                elif name == "mcp_t3-code_tool_call":
                    tname = args.get("name", "")
                    events.append(
                        TurnToolEvent(
                            kind="tool",
                            name=tname or name,
                            args_text=args.get("arguments", ""),
                            output=nxt_text,
                            failed=failed,
                            confirmed=confirmed,
                        )
                    )
                else:
                    events.append(
                        TurnToolEvent(
                            kind="tool",
                            name=name,
                            args_text=json.dumps(args, separators=(",", ":")),
                            output=nxt_text,
                            failed=failed,
                            confirmed=confirmed,
                        )
                    )
    return events, session_cwd


def _versioned_summary(summary: str, content: object) -> str:
    version = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
    return " ".join(summary.split()) + "\n" + version


class LiveTurnEvidenceAdapter:
    def __init__(
        self,
        *,
        session: Optional[str] = None,
        completed_tools: Optional[list] = None,
        turn_id: Optional[str] = None,
        plane_bin: Optional[str] = None,
        gh_bin: Optional[str] = None,
        t3_db: Optional[Path] = None,
        deadline_at: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.session = session
        self.completed_tools = completed_tools
        self.turn_id = turn_id
        self.harness = os.environ.get("AGENT_CHECK_HARNESS") or ("codex" if os.environ.get("CODEX_THREAD_ID") else "")
        self.can_verify_turn = False
        self.observed_receipts: Tuple[TurnCreation, ...] = ()
        self._turn_start: Optional[str] = None
        self._thread_id: Optional[str] = None
        self.plane_bin = plane_bin or os.environ.get("AGENT_CHECK_PLANE_BIN") or "plane-item"
        self.gh_bin = gh_bin or os.environ.get("AGENT_CHECK_GH_BIN") or "gh"
        env_db = os.environ.get("AGENT_CHECK_T3_DB")
        t3_home = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")
        self.t3_db = t3_db or (Path(env_db) if env_db else t3_home / "userdata/statev2.sqlite")
        self.deadline_at = deadline_at
        self._clock = clock
        self._cached_gh_owner: Optional[str] = os.environ.get("AGENT_CHECK_GH_OWNER") or None
        self._owner_checked = self._cached_gh_owner is not None
        self._session_cwd: Optional[str] = None
        self._turn_repos: List[str] = []

    def _lookup_timeout(self) -> Optional[float]:
        if self.deadline_at is None:
            return LOOKUP_TIMEOUT_S
        remaining = self.deadline_at - self._clock()
        if remaining <= 0.5:
            return None
        return min(LOOKUP_TIMEOUT_S, remaining)

    def _github_owner(self, timeout: float) -> Optional[str]:
        if self._owner_checked:
            return self._cached_gh_owner
        self._owner_checked = True
        try:
            proc = subprocess.run([self.gh_bin, "api", "user", "--jq", ".login"], capture_output=True, text=True, timeout=timeout)
            if proc.returncode == 0:
                login = proc.stdout.strip()
                if login and re.fullmatch(r"[A-Za-z0-9_.-]+", login):
                    self._cached_gh_owner = login
                    return login
        except (subprocess.TimeoutExpired, OSError):
            pass
        return None

    def _receipts(self, events):
        # Snapshot identities before any clock, board, decision or Git lookup can fail.
        outputs = [e.output for e in events if e.kind == "command" and e.confirmed and not e.failed]
        cards = dict.fromkeys(rid.lower() for out in outputs for rid in _CARD_OPEN_RUN_RE.findall(out))
        items = dict.fromkeys(key for out in outputs for key in re.findall(r"(?m)^([A-Z][A-Z0-9]+-[1-9]\d*) added$", out))
        reported = dict.fromkeys(sha for out in outputs for sha in re.findall(r"(?m)^\[.+? ([a-f0-9]{4,64})\] ", out))
        self.observed_receipts = tuple(
            TurnCreation(kind, "", source_id=key)
            for kind, keys in (("card", cards), ("board-item", items), ("commit", reported))
            for key in keys
        )
        if not self._turn_start:
            return
        try:
            start = self._turn_start
            since = int(start if isinstance(start, (float, int)) else datetime.fromisoformat(start).timestamp())
        except (ValueError, TypeError, OverflowError):
            return
        repos = {Path(ev.path).parent for ev in events if ev.path and ev.confirmed and not ev.failed}
        repos.update(Path(ev.cwd) for ev in events if ev.cwd and ev.confirmed and not ev.failed)
        repos.add(Path(self._session_cwd or os.getcwd()))
        for rid in cards:
            card, _ = self._lookup_card(rid, since=self._turn_start)
            if card:
                yield TurnCreation("card", f"Card decision ({card.ref}): {card.title}", source_id=rid)
        for key in items:
            timeout = self._lookup_timeout()
            if timeout and self._board_added(key, since):
                item, _ = self._lookup_plane(key, timeout)
                if item:
                    yield TurnCreation("board-item", f"{key}: {item.title}", source_id=key)
        if reported:
            for repo in repos:
                yield from self._commits(repo, since, reported)

    def _board_added(self, key, since):
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        path = Path(os.environ.get("PLANE_ITEM_LOG") or state / "agent-harness/plane-item.jsonl")
        try:
            for line in reversed(_read_tail_lines(path)):
                try:
                    row = json.loads(line)
                    if (row.get("item") == key and row.get("command") == "add" and row.get("outcome") == "added"
                            and row.get("board") == key.rsplit("-", 1)[0]):
                        return datetime.fromisoformat(row["ts"]).timestamp() >= since
                except (KeyError, ValueError, TypeError, AttributeError):
                    continue
        except OSError:
            return False
        return False

    def _commits(self, repo, since, hashes):
        timeout = self._lookup_timeout()
        if not timeout:
            return
        try:
            result = subprocess.run(
                ["git", "-C", str(repo), "reflog", "show", "--all", f"--since=@{since}",
                 "--date=unix", "--format=%H%x00%gd%x00%gs%x00%s"],
                capture_output=True, text=True, errors="replace", timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired):
            return
        if result.returncode:
            return
        for line in result.stdout.splitlines():
            fields = line.split("\0")
            if len(fields) != 4:
                continue
            sha, selector, action, subject = fields
            stamp = re.fullmatch(r"(?:worktrees/[^/]+/)?HEAD@\{(\d+)\}", selector)
            if not stamp or int(stamp[1]) < since:
                continue
            receipt = next((prefix for prefix in hashes if sha.startswith(prefix)), None)
            if not receipt or not action.startswith(("commit:", "commit (")):
                continue
            # A subject alone cannot distinguish a real change from a committed note.
            timeout = self._lookup_timeout()
            if not timeout:
                return
            try:
                paths = subprocess.check_output(
                    ["git", "-C", str(repo), "diff-tree", "--root", "--no-commit-id",
                     "--name-only", "--no-renames", "-r", "-z", sha],
                    stderr=subprocess.DEVNULL, timeout=timeout,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if any(path and not is_note_path(os.fsdecode(path)) for path in paths.split(b"\0")):
                yield TurnCreation("commit", f"{sha}: {subject}", source_id=receipt)

    def _pi_events(self) -> List[TurnToolEvent]:
        events = []
        for tool in self.completed_tools or ():
            if not isinstance(tool, dict) or not isinstance(tool.get("input"), dict):
                continue
            name, args = tool.get("name"), tool["input"]
            output = str(tool.get("output") or "")
            if name in ("write", "edit"):
                path = args.get("path")
                if isinstance(path, str) and _path_in_git_repo(path):
                    events.append(TurnToolEvent("file_change", "", path=path))
            elif name == "bash":
                if not self._turn_start:
                    self._turn_start = tool.get("startedAt")
                events.append(TurnToolEvent("command", "", output=output))
            elif isinstance(name, str) and output:
                events.append(TurnToolEvent("tool", name, args_text=json.dumps(args), output=output))
        return events

    def _codex_events(self) -> List[TurnToolEvent]:
        """Ask Codex for structured results only when T3 cannot supply them."""
        timeout = self._lookup_timeout()
        if not self.session or not self.turn_id or not timeout:
            return []
        try:
            with subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True) as server:
                timer = threading.Timer(timeout, server.kill)
                timer.start()
                try:
                    def request(number, method, params):
                        print(json.dumps(dict(id=number, method=method, params=params)), file=server.stdin, flush=True)
                        for line in server.stdout:
                            response = json.loads(line)
                            if response.get("id") == number:
                                return response.get("result")
                        return None

                    if not request(1, "initialize", {"clientInfo": {"name": "agent_check", "version": "1"}, "capabilities": {}}):
                        return []
                    print('{"method":"initialized"}', file=server.stdin)
                    response = request(2, "thread/turns/list", {"threadId": self.session, "itemsView": "full", "limit": 1})
                finally:
                    timer.cancel()
                    server.kill()
            turn = response["data"][0]
            if turn["id"] != self.turn_id or turn["itemsView"] != "full":
                return []
            self._turn_start = turn.get("startedAt")
            events = []
            for item in turn["items"]:
                if item.get("status") != "completed":
                    continue
                if item["type"] == "fileChange":
                    for change in item["changes"]:
                        if _path_in_git_repo(change["path"]):
                            events.append(TurnToolEvent("file_change", "", path=change["path"]))
                elif item["type"] == "commandExecution" and item.get("exitCode") == 0:
                    events.append(TurnToolEvent("command", "", cwd=item.get("cwd") or "", output=item.get("aggregatedOutput") or ""))
                elif item["type"] == "mcpToolCall" and item.get("result") and not item.get("error"):
                    result = item["result"]
                    if not result.get("isError"):
                        events.append(TurnToolEvent("tool", f'{item["server"]}__{item["tool"]}',
                                                    args_text=json.dumps(item["arguments"]), output=json.dumps(result)))
            self.can_verify_turn = True
            return events
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
            return []

    def _running_turn(self, conn):
        return conn.execute("""
            SELECT r.run_id, p.driver, json_extract(r.payload_json, '$.startedAt'), r.thread_id FROM orchestration_v2_projection_runs r
            JOIN orchestration_v2_projection_provider_threads p USING (provider_thread_id)
            WHERE r.status IN ('queued','preparing','starting','running','waiting')
              AND r.status = 'running'
              AND (r.thread_id = ? OR json_extract(p.payload_json, '$.nativeThreadRef.nativeId') = ?)
        """, (self.session, self.session)).fetchone()

    def cursor_reply(self) -> str:
        """The last item must itself be a finished answer. Never search back past a tool or another prompt."""
        if not self.session or not self.t3_db.is_file():
            return ""
        try:
            with closing(sqlite3.connect(self.t3_db.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
                run = self._running_turn(conn)
                if not run or run[1] != "cursor":
                    return ""
                row = conn.execute("""
                    SELECT type, status, json_extract(payload_json, '$.text')
                    FROM orchestration_v2_projection_turn_items WHERE run_id = ?
                    ORDER BY ordinal DESC LIMIT 1
                """, (run[0],)).fetchone()
                if row and row[:2] == ("assistant_message", "completed") and isinstance(row[2], str):
                    return row[2]
        except sqlite3.Error:
            pass
        return ""

    def _current_events(self) -> List[TurnToolEvent]:
        if not self.session or not self.t3_db.is_file():
            return []
        events = []
        try:
            with closing(sqlite3.connect(self.t3_db.absolute().as_uri() + "?mode=ro", uri=True, timeout=2.0)) as conn:
                run = self._running_turn(conn)
                if not run or (self.harness and self.harness != run[1]):
                    return []
                self._turn_start, self._thread_id = run[2:]
                rows = conn.execute("""
                    SELECT type, payload_json FROM orchestration_v2_projection_turn_items
                    WHERE run_id = ? AND status = 'completed'
                      AND type IN ('command_execution', 'dynamic_tool', 'file_change')
                    ORDER BY ordinal
                """, (run[0],))
                for kind, raw in rows:
                    item = json.loads(raw)
                    if kind == "file_change":
                        path = item.get("fileName")
                        if path and _path_in_git_repo(path):
                            events.append(TurnToolEvent(kind, "", path=path))
                        continue
                    args = item.get("input")
                    if kind == "dynamic_tool":
                        name = item.get("toolName")
                        output = item.get("output")
                        if not name or not output or not isinstance(args, (str, dict)):
                            continue
                        result = output if isinstance(output, str) else json.dumps(output)
                        if not re.search(r'"isError"\s*:\s*true', result):
                            events.append(TurnToolEvent("tool", name.replace(".", "__"),
                                                        args_text=args if isinstance(args, str) else json.dumps(args),
                                                        output=result))
                        continue
                    result = str(item.get("output") or "")
                    if kind == "command_execution" and item.get("exitCode") == 0:
                        events.append(TurnToolEvent("command", "", cwd=item.get("cwd") or "", output=result))
                self.can_verify_turn = run[1] in ("codex", "pi", "cursor")
        except (sqlite3.Error, ValueError):
            return []
        return events

    def read_turn_creations(self, transcript_path: Optional[str]) -> Sequence[TurnCreation]:
        if not self.harness and transcript_path:
            for harness in ("codex", "pi", "cursor"):
                if f"/.{harness}/" in transcript_path or (harness == "codex" and "/rollout-" in transcript_path):
                    self.harness = harness
                    break
        events = self._current_events()
        projected_count = len(events)
        if self.harness == "pi" and isinstance(self.completed_tools, list):
            self.can_verify_turn = os.environ.get("AGENT_CHECK_PI_INTERRUPTED") != "1"
            events.extend(self._pi_events())
        if self.harness == "codex" and not self.can_verify_turn:
            events.extend(self._codex_events())
        if self.harness not in ("codex", "pi", "cursor"):
            self.can_verify_turn = True
            events.extend(self._transcript_events(transcript_path))
        repos: List[str] = []
        for ev in events:
            if ev.failed or not ev.confirmed:
                continue
            for m in _REPO_HINT_RE.finditer(ev.output):
                repo = m.group(1).rstrip(".").removesuffix(".git")
                if repo not in repos:
                    repos.append(repo)
        self._turn_repos = repos
        # A tool can appear in both T3 and the native history. Keep repeated
        # edits within one source without counting the other copy as follow-through.
        projected = Counter(extract_turn_creations(events[:projected_count]))
        native = Counter(extract_turn_creations(events[projected_count:]))
        receipts = dict.fromkeys(self._receipts(events))
        return (*(projected | native).elements(), *receipts)

    def _transcript_events(self, transcript_path: Optional[str]) -> Sequence[TurnToolEvent]:
        if not transcript_path:
            return ()
        path = Path(transcript_path)
        if not path.is_file():
            return ()
        try:
            lines = _read_tail_lines(path)
        except OSError:
            return ()
        rows = []
        is_agy = False
        for line in lines:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                if isinstance(obj.get("step_index"), int):
                    is_agy = True
                rows.append(obj)
        if is_agy:
            events, cwd = _events_from_antigravity_rows(rows)
            if not self._turn_start:
                self._turn_start = next((row.get("created_at") or row.get("timestamp") for row in reversed(rows) if row.get("source") == "USER_EXPLICIT"), None)
        else:
            events, cwd = _events_from_claude_rows(rows)
            if not self._turn_start:
                for row in reversed(rows):
                    message = row.get("message")
                    content = message.get("content") if isinstance(message, dict) else row.get("content")
                    if row.get("type") == "user" and not row.get("isMeta") and not _is_stop_feedback_text(content):
                        if isinstance(content, list) and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                            continue
                        self._turn_start = row.get("timestamp")
                        break
        if cwd:
            self._session_cwd = cwd
        return events

    def _lookup_plane(self, key: str, timeout: float) -> Tuple[Optional[OpenReference], Optional[str]]:
        try:
            proc = subprocess.run(
                [self.plane_bin, "show", key],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return None, f"plane lookup timed out for {key}"
        except OSError as exc:
            return None, f"plane lookup unavailable: {type(exc).__name__}"
        if proc.returncode == 3:
            return None, None
        if proc.returncode != 0:
            return None, f"plane lookup failed ({proc.returncode}) for {key}"
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            return None, f"plane lookup returned invalid JSON for {key}"
        if not isinstance(data, dict) or data.get("key", key) != key:
            return None, f"plane lookup returned invalid item for {key}"
        grp = str(data.get("group") or "").lower()
        st = str(data.get("state") or "").lower()
        if grp in CLOSED_PLANE_GROUPS or st in CLOSED_PLANE_STATES:
            return None, None
        title = str(data.get("title") or "").strip()
        if not title or not (grp or st):
            return None, f"plane lookup returned incomplete item for {key}"
        comments = [c for c in data.get("comments") or () if isinstance(c, dict) and isinstance(c.get("text"), str)]
        status = next((line.strip() for c in reversed(comments) for line in c["text"].splitlines()
                       if line.strip() and not line.startswith("Given to:")), "")
        summary = f"{title} — {status}" if status else title
        content = [title, data.get("text"), data.get("description"), data.get("state"), data.get("group"), comments]
        return OpenReference("plane", key, _versioned_summary(summary, content)), None

    def _run_gh_pr(self, num: str, repo_part: Optional[str], ref: str, timeout: float, is_bare: bool) -> Tuple[Optional[OpenReference], Optional[str]]:
        cmd = [self.gh_bin, "pr", "view", num]
        if repo_part:
            cmd.extend(["-R", repo_part])
        cmd.extend(["--json", "state,title,body"])
        run_cwd = self._session_cwd if (not repo_part and self._session_cwd and Path(self._session_cwd).is_dir()) else None
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=run_cwd)
        except subprocess.TimeoutExpired:
            return None, f"pr lookup timed out for {ref}"
        except OSError as exc:
            return None, f"pr lookup unavailable: {type(exc).__name__}"
        if proc.returncode != 0:
            err = (proc.stderr or "").lower()
            if "not a git repository" in err or "could not resolve to a pullrequest" in err or "no pull requests found" in err or "404" in err:
                return None, None
            return None, f"pr lookup failed ({proc.returncode}) for {ref}"
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            return None, f"pr lookup returned invalid JSON for {ref}"
        if not isinstance(data, dict) or str(data.get("state") or "").upper() != "OPEN":
            return None, None
        title = str(data.get("title") or "").strip()
        return (OpenReference("pr", ref, _versioned_summary(title, data)), None) if title else (None, None)

    def _lookup_pr(self, ref: str, timeout: float, candidate_repos: Sequence[str] = ()) -> Tuple[Optional[OpenReference], Optional[str]]:
        is_bare = ref.startswith("#")
        if not is_bare and "#" in ref:
            repo_part, num = ref.split("#", 1)
            if "/" not in repo_part:
                owner = self._github_owner(timeout)
                if not owner:
                    return None, f"pr repo owner unresolved for {ref}"
                repo_part = f"{owner}/{repo_part}"
            return self._run_gh_pr(num, repo_part, ref, timeout, False)
        num = ref.lstrip("#")
        for repo in candidate_repos:
            found, err = self._run_gh_pr(num, repo, ref, timeout, True)
            if found is not None or err is not None:
                return found, err
        return self._run_gh_pr(num, None, ref, timeout, True)

    def _lookup_card(self, prefix: str, *, since: Optional[str] = None) -> Tuple[Optional[OpenReference], Optional[str]]:
        if not _HEX_RE.fullmatch(prefix) or not self.t3_db.is_file():
            return None, None
        try:
            with closing(sqlite3.connect(self.t3_db.absolute().as_uri() + "?mode=ro", uri=True, timeout=2.0)) as conn:
                row = conn.execute(
                    "SELECT run_id, json_extract(input_json, '$.decision') "
                    "FROM workflow_runs "
                    "WHERE workflow = 'decision' AND status = 'waiting' AND run_id LIKE ? "
                    + ("AND julianday(started_at) >= julianday(?) "
                       "AND json_extract(input_json, '$.key') LIKE 'land-intent-%' "
                       "AND json_extract(input_json, '$.replyThreadId') = ? " if since else "") + "LIMIT 1",
                    (prefix + "%", since, self._thread_id) if since else (prefix + "%",),
                ).fetchone()
        except sqlite3.Error as exc:
            return None, f"card lookup failed: {type(exc).__name__}"
        if not row or not isinstance(row[1], str) or not row[1].strip():
            return None, None
        return OpenReference("card", str(row[0])[:12], row[1].strip()), None

    def lookup_open_references(self, refs: Sequence[NamedReference]) -> LookupResult:
        out: List[OpenReference] = []
        errors: List[str] = []
        unavailable_keys = []
        candidate_repos = list(self._turn_repos)
        for r in refs:
            if r.kind == "pr" and "/" in r.ref and "#" in r.ref:
                repo = r.ref.split("#", 1)[0]
                if repo not in candidate_repos:
                    candidate_repos.append(repo)
        for ref in refs:
            timeout = self._lookup_timeout()
            if timeout is None:
                if ref.kind == "plane":
                    unavailable_keys.append(ref.ref)
                errors.append(f"lookup deadline exhausted before {ref.ref}")
                break
            found: Optional[OpenReference] = None
            err: Optional[str] = None
            if ref.kind == "plane":
                found, err = self._lookup_plane(ref.ref, timeout)
                if err:
                    unavailable_keys.append(ref.ref)
            elif ref.kind == "pr":
                found, err = self._lookup_pr(ref.ref, timeout, candidate_repos)
            elif ref.kind == "card":
                found, err = self._lookup_card(ref.ref)
            if found is not None:
                out.append(found)
            if err:
                errors.append(err)
        return LookupResult(open_refs=tuple(out), had_error=bool(errors), error_detail="; ".join(errors[:2]),
                            unavailable_keys=tuple(unavailable_keys))
