from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from agent_check.domain.empty_promise import (
    LookupResult,
    NamedReference,
    OpenReference,
    TurnCreation,
    TurnToolEvent,
    extract_turn_creations,
)


TAIL_BYTES = 2_000_000
LOOKUP_TIMEOUT_S = 5.0
CLOSED_PLANE_GROUPS = frozenset({"completed", "cancelled"})
CLOSED_PLANE_STATES = frozenset({"done", "cancelled", "canceled"})
_NONZERO_EXIT_RE = re.compile(r"(?:Command exited with code|Process exited with code|Exit code:?|exit status)\s*([1-9]\d*)", re.IGNORECASE)
_HEX_RE = re.compile(r"^[0-9a-f]{8,32}$")
_PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:Add|Update|Delete)\s+File:\s*(.+)$", re.MULTILINE)


def _read_tail_lines(path: Path) -> List[str]:
    size = path.stat().st_size
    with path.open("rb") as fh:
        fh.seek(max(0, size - TAIL_BYTES))
        chunk = fh.read()
    lines = chunk.decode("utf-8", "replace").splitlines()
    if size > TAIL_BYTES and lines:
        lines = lines[1:]
    return lines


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


def _output_indicates_failure(text: str) -> bool:
    if not text:
        return False
    return bool(_NONZERO_EXIT_RE.search(text))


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


def _edit_detail(inp: dict) -> str:
    for key in ("new_string", "Replacement", "content", "Content", "new_source"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return " ".join(_unquote_arg(val).split())[:400]
    edits = inp.get("Edits")
    if isinstance(edits, str) and edits.lstrip().startswith("["):
        try:
            edits = json.loads(edits)
        except ValueError:
            edits = None
    if isinstance(edits, list) and edits:
        parts = []
        for item in edits[:3]:
            if isinstance(item, dict) and isinstance(item.get("Replacement"), str):
                parts.append(" ".join(item["Replacement"].split())[:150])
        if parts:
            return "; ".join(parts)
    return ""


def _events_from_claude_rows(rows: Sequence[dict]) -> List[TurnToolEvent]:
    events: List[TurnToolEvent] = []
    by_call_id: Dict[str, int] = {}
    for row in rows:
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
                            idx = by_call_id[cid]
                            failed = bool(block.get("is_error")) or _output_indicates_failure(_result_text(block.get("content")))
                            if failed:
                                ev = events[idx]
                                events[idx] = TurnToolEvent(ev.kind, ev.name, ev.command, ev.args_text, ev.path, ev.detail, True)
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
                    ev = TurnToolEvent(kind="command", name=name, command=str(inp.get("command") or ""))
                else:
                    path = str(inp.get("file_path") or inp.get("path") or inp.get("Path") or "")
                    ev = TurnToolEvent(
                        kind="tool",
                        name=name,
                        args_text=json.dumps(inp, separators=(",", ":"))[:1500],
                        path=path,
                        detail=_edit_detail(inp),
                    )
                if cid:
                    by_call_id[cid] = len(events)
                events.append(ev)
    return events


def _events_from_antigravity_rows(rows: Sequence[dict]) -> List[TurnToolEvent]:
    steps = {}
    for row in rows:
        if isinstance(row.get("step_index"), int):
            steps[row["step_index"]] = row
    events: List[TurnToolEvent] = []
    ordered = [steps[idx] for idx in sorted(steps)]
    for pos, step in enumerate(ordered):
        if step.get("source") == "USER_EXPLICIT":
            events.clear()
            continue
        tool_calls = step.get("tool_calls")
        if step.get("type") == "PLANNER_RESPONSE" and isinstance(tool_calls, list):
            next_steps = []
            for look in ordered[pos + 1 : pos + 1 + len(tool_calls)]:
                if look.get("source") == "USER_EXPLICIT" or look.get("type") == "PLANNER_RESPONSE":
                    break
                next_steps.append(look)
            for idx, tc in enumerate(tool_calls):
                if not isinstance(tc, dict):
                    continue
                name = str(tc.get("name") or "")
                raw_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                args = {k: _unquote_arg(v) for k, v in raw_args.items()}
                failed = False
                if idx < len(next_steps):
                    nxt = next_steps[idx]
                    nxt_text = str(nxt.get("content") or nxt.get("output") or "")
                    exit_code = nxt.get("exit_code")
                    failed = (
                        _output_indicates_failure(nxt_text)
                        or (isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0)
                        or str(nxt.get("status") or "").upper() == "ERROR"
                    )
                if name == "run_command":
                    events.append(TurnToolEvent(kind="command", name=name, command=args.get("CommandLine", ""), failed=failed))
                elif name in ("write_file", "edit_file"):
                    events.append(
                        TurnToolEvent(
                            kind="tool",
                            name=name,
                            path=args.get("Path", ""),
                            detail=_edit_detail(args),
                            failed=failed,
                        )
                    )
                elif name == "call_mcp_tool":
                    srv = args.get("ServerName", "")
                    tname = args.get("ToolName", "")
                    full = f"mcp__{srv}__{tname}" if srv and tname else name
                    events.append(TurnToolEvent(kind="tool", name=full, args_text=args.get("Arguments", "")[:1500], failed=failed))
                elif name == "mcp_t3-code_tool_call":
                    tname = args.get("name", "")
                    events.append(TurnToolEvent(kind="tool", name=tname or name, args_text=args.get("arguments", "")[:1500], failed=failed))
                else:
                    events.append(TurnToolEvent(kind="tool", name=name, args_text=json.dumps(args, separators=(",", ":"))[:1500], failed=failed))
    return events


def _events_from_codex_rows(rows: Sequence[dict]) -> List[TurnToolEvent]:
    events: List[TurnToolEvent] = []
    by_call_id: Dict[str, int] = {}
    for row in rows:
        if row.get("type") != "response_item":
            continue
        pl = row.get("payload")
        if not isinstance(pl, dict):
            continue
        ptype = pl.get("type")
        if ptype == "message" and pl.get("role") == "user":
            if _is_stop_feedback_text(pl.get("content")):
                continue
            events.clear()
            by_call_id.clear()
            continue
        if ptype in ("function_call_output", "custom_tool_call_output"):
            cid = str(pl.get("call_id") or "")
            if cid in by_call_id:
                out_text = str(pl.get("output") or "")
                if _output_indicates_failure(out_text):
                    idx = by_call_id[cid]
                    ev = events[idx]
                    events[idx] = TurnToolEvent(ev.kind, ev.name, ev.command, ev.args_text, ev.path, ev.detail, True)
            continue
        if ptype == "function_call":
            name = str(pl.get("name") or "")
            cid = str(pl.get("call_id") or "")
            raw_args = pl.get("arguments")
            parsed_args = {}
            if isinstance(raw_args, str):
                try:
                    maybe = json.loads(raw_args)
                    if isinstance(maybe, dict):
                        parsed_args = maybe
                except ValueError:
                    pass
            elif isinstance(raw_args, dict):
                parsed_args = raw_args
            if name in ("exec_command", "shell_command", "shell"):
                cmd = str(parsed_args.get("cmd") or parsed_args.get("command") or raw_args or "")
                ev = TurnToolEvent(kind="command", name=name, command=cmd)
            else:
                path = str(parsed_args.get("file_path") or parsed_args.get("path") or "")
                ev = TurnToolEvent(
                    kind="tool",
                    name=name,
                    args_text=str(raw_args or "")[:1500],
                    path=path,
                    detail=_edit_detail(parsed_args),
                )
            if cid:
                by_call_id[cid] = len(events)
            events.append(ev)
        elif ptype == "custom_tool_call":
            name = str(pl.get("name") or "")
            cid = str(pl.get("call_id") or "")
            inp = str(pl.get("input") or "")
            if name == "apply_patch":
                patched = [m.group(1).strip() for m in _PATCH_FILE_RE.finditer(inp)]
                from agent_check.domain.empty_promise import is_note_path
                non_note = [p for p in patched if not is_note_path(p)]
                patch_path = non_note[0] if non_note else (patched[0] if patched else "")
                ev = TurnToolEvent(kind="tool", name="apply_patch", path=patch_path, detail=" ".join(inp.split())[:600])
            else:
                ev = TurnToolEvent(kind="command", name=name, command=inp)
            if cid:
                by_call_id[cid] = len(events)
            events.append(ev)
    return events


def _events_from_pi_rows(rows: Sequence[dict]) -> List[TurnToolEvent]:
    events: List[TurnToolEvent] = []
    by_call_id: Dict[str, int] = {}
    for row in rows:
        if row.get("type") != "message":
            continue
        msg = row.get("message")
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role == "user":
            if _is_stop_feedback_text(content):
                continue
            events.clear()
            by_call_id.clear()
            continue
        if role == "toolResult":
            cid = str(msg.get("toolCallId") or "")
            if cid in by_call_id:
                failed = bool(msg.get("isError")) or _output_indicates_failure(_result_text(content))
                if failed:
                    idx = by_call_id[cid]
                    ev = events[idx]
                    events[idx] = TurnToolEvent(ev.kind, ev.name, ev.command, ev.args_text, ev.path, ev.detail, True)
            continue
        if role == "assistant" and isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "toolCall":
                    continue
                name = str(block.get("name") or "")
                cid = str(block.get("id") or "")
                inp = block.get("arguments") if isinstance(block.get("arguments"), dict) else {}
                if name in ("bash", "Bash"):
                    ev = TurnToolEvent(kind="command", name=name, command=str(inp.get("command") or ""))
                else:
                    norm = {"write": "Write", "edit": "Edit"}.get(name, name)
                    path = str(inp.get("path") or inp.get("file_path") or "")
                    ev = TurnToolEvent(
                        kind="tool",
                        name=norm,
                        args_text=json.dumps(inp, separators=(",", ":"))[:1500],
                        path=path,
                        detail=_edit_detail(inp),
                    )
                if cid:
                    by_call_id[cid] = len(events)
                events.append(ev)
    return events


class LiveTurnEvidenceAdapter:
    def __init__(
        self,
        *,
        plane_bin: Optional[str] = None,
        gh_bin: Optional[str] = None,
        t3_db: Optional[Path] = None,
        deadline_at: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.plane_bin = plane_bin or os.environ.get("AGENT_CHECK_PLANE_BIN") or "plane-item"
        self.gh_bin = gh_bin or os.environ.get("AGENT_CHECK_GH_BIN") or "gh"
        env_db = os.environ.get("AGENT_CHECK_T3_DB")
        t3_home = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")
        self.t3_db = t3_db or (Path(env_db) if env_db else t3_home / "userdata/statev2.sqlite")
        self.deadline_at = deadline_at
        self._clock = clock

    def _lookup_timeout(self) -> Optional[float]:
        if self.deadline_at is None:
            return LOOKUP_TIMEOUT_S
        remaining = self.deadline_at - self._clock()
        if remaining <= 0.5:
            return None
        return min(LOOKUP_TIMEOUT_S, remaining)

    def read_turn_creations(self, transcript_path: Optional[str]) -> Sequence[TurnCreation]:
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
        is_codex = False
        is_pi = False
        for line in lines:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                if isinstance(obj.get("step_index"), int):
                    is_agy = True
                if obj.get("type") == "response_item":
                    is_codex = True
                if obj.get("type") == "session" or (obj.get("type") == "message" and isinstance(obj.get("message"), dict)):
                    is_pi = True
                rows.append(obj)
        if is_agy:
            events = _events_from_antigravity_rows(rows)
        elif is_codex:
            events = _events_from_codex_rows(rows)
        elif is_pi:
            events = _events_from_pi_rows(rows)
        else:
            events = _events_from_claude_rows(rows)
        return extract_turn_creations(events)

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
        if not isinstance(data, dict):
            return None, None
        grp = str(data.get("group") or "").lower()
        st = str(data.get("state") or "").lower()
        if grp in CLOSED_PLANE_GROUPS or st in CLOSED_PLANE_STATES:
            return None, None
        title = str(data.get("title") or "").strip()
        if not title:
            return None, None
        body = " ".join(str(data.get("text") or data.get("description") or "").split())[:220]
        summary = f"{title} — {body}" if body else title
        return OpenReference("plane", key, summary), None

    def _lookup_pr(self, ref: str, timeout: float) -> Tuple[Optional[OpenReference], Optional[str]]:
        cmd = [self.gh_bin, "pr", "view"]
        if "#" in ref and not ref.startswith("#"):
            repo, num = ref.split("#", 1)
            cmd.extend([num, "-R", repo])
        else:
            cmd.append(ref.lstrip("#"))
        cmd.extend(["--json", "state,title"])
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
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
        return (OpenReference("pr", ref, title), None) if title else (None, None)

    def _lookup_card(self, prefix: str) -> Tuple[Optional[OpenReference], Optional[str]]:
        if not _HEX_RE.fullmatch(prefix) or not self.t3_db.is_file():
            return None, None
        try:
            with closing(sqlite3.connect(self.t3_db.absolute().as_uri() + "?mode=ro", uri=True, timeout=2.0)) as conn:
                row = conn.execute(
                    "SELECT run_id, json_extract(input_json, '$.decision') "
                    "FROM workflow_runs "
                    "WHERE workflow = 'decision' AND status = 'waiting' AND run_id LIKE ? "
                    "LIMIT 1",
                    (prefix + "%",),
                ).fetchone()
        except sqlite3.Error as exc:
            return None, f"card lookup failed: {type(exc).__name__}"
        if not row or not isinstance(row[1], str) or not row[1].strip():
            return None, None
        return OpenReference("card", str(row[0])[:12], row[1].strip()[:300]), None

    def list_waiting_cards(self) -> Sequence[OpenReference]:
        if not self.t3_db.is_file():
            return ()
        try:
            with closing(sqlite3.connect(self.t3_db.absolute().as_uri() + "?mode=ro", uri=True, timeout=2.0)) as conn:
                rows = conn.execute(
                    "SELECT run_id, json_extract(input_json, '$.decision') "
                    "FROM workflow_runs "
                    "WHERE workflow = 'decision' AND status = 'waiting' "
                    "LIMIT 25"
                ).fetchall()
        except sqlite3.Error:
            return ()
        out = []
        for run_id, decision in rows:
            if isinstance(run_id, str) and isinstance(decision, str) and decision.strip():
                out.append(OpenReference("card", run_id[:12], " ".join(decision.split())[:240]))
        return tuple(out)

    def lookup_open_references(self, refs: Sequence[NamedReference]) -> LookupResult:
        out: List[OpenReference] = []
        errors: List[str] = []
        for ref in refs:
            timeout = self._lookup_timeout()
            if timeout is None:
                errors.append(f"lookup deadline exhausted before {ref.ref}")
                break
            found: Optional[OpenReference] = None
            err: Optional[str] = None
            if ref.kind == "plane":
                found, err = self._lookup_plane(ref.ref, timeout)
            elif ref.kind == "pr":
                found, err = self._lookup_pr(ref.ref, timeout)
            elif ref.kind == "card":
                found, err = self._lookup_card(ref.ref)
            if found is not None:
                out.append(found)
            if err:
                errors.append(err)
        return LookupResult(open_refs=tuple(out), had_error=bool(errors), error_detail="; ".join(errors[:2]))
