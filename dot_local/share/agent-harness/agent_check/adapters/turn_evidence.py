from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from agent_check.domain.empty_promise import (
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
_CARD_OPEN_RUN_RE = re.compile(r"Card open:\s*run\s+([0-9a-f]{8,32})\b", re.IGNORECASE)
_PATCH_FILE_RE = re.compile(r"\*\*\*\s+(?:Add|Update|Delete)\s+File:\s*([^\n'\"`\\]+)")
_DECISION_NOT_CARD_RE = re.compile(r"The decision inbox is off|Not opened:", re.IGNORECASE)
_JS_SCRIPT_FAIL_RE = re.compile(r"(?:^|\n)\s*(?:Script failed|Script error:)")
_JS_PATH_ARG_RE = re.compile(r'''(?:path|file_path|Path)\s*:\s*["'`]([^"'`\n]+)["'`]''')
_JS_EXEC_CALL_RE = re.compile(r"\btools\.(?:exec_command|shell_command|shell|bash)\s*\(")
_JS_APPLY_PATCH_CALL_RE = re.compile(r"\btools\.apply_patch\s*\(")
_JS_LAUNCH_CALL_RE = re.compile(r"\btools\.(?:mcp__t3[_-]code__)?t3_thread_launch\s*\(")
_JS_PLANE_CREATE_CALL_RE = re.compile(r"\btools\.(?:mcp__)?plane__workitem\s*\(")
_JS_EDIT_CALL_RE = re.compile(r"\btools\.(?:write_file|edit_file|write|edit)\s*\(")
_JS_PLANE_ACTION_CREATE_RE = re.compile(r'''["']?action["']?\s*:\s*["']create["']''')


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


def _edit_detail(inp: dict) -> str:
    for key in ("new_string", "Replacement", "content", "Content", "new_source", "newText", "contents"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return " ".join(_unquote_arg(val).split())[:1200]
    for list_key in ("Edits", "edits"):
        edits = inp.get(list_key)
        if isinstance(edits, str) and edits.lstrip().startswith("["):
            try:
                edits = json.loads(edits)
            except ValueError:
                edits = None
        if isinstance(edits, list) and edits:
            parts = []
            for item in edits[:5]:
                if isinstance(item, dict):
                    for k in ("Replacement", "newText", "new_string"):
                        if isinstance(item.get(k), str) and item[k].strip():
                            parts.append(" ".join(item[k].split())[:300])
                            break
            if parts:
                return "; ".join(parts)
    return ""


def _patch_path_and_repo(patch_text: str, cwd: Optional[str] = None) -> Tuple[str, bool]:
    patched = [m.group(1).strip() for m in _PATCH_FILE_RE.finditer(patch_text)]
    if not patched:
        return "", False
    non_note = [p for p in patched if not is_note_path(p)]
    if not non_note:
        return patched[0], False
    for p in non_note:
        if _path_in_git_repo(p, cwd=cwd):
            return p, True
    return non_note[0], False


def _decision_open_failed_output(command: str, output: str) -> bool:
    return bool(command and "decision-open" in command and _DECISION_NOT_CARD_RE.search(output))


def _call_window(script: str, start: int, span: int = 2400) -> str:
    return script[start : start + span]


def _extract_js_call_arg_slice(script: str, match_end: int, limit: int = 2400) -> str:
    depth = 1
    i = match_end
    end = min(len(script), match_end + limit)
    quote = ""
    escaped = False
    while i < end and depth > 0:
        ch = script[i]
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
        else:
            if ch in ("'", '"', "`"):
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
        i += 1
    return script[match_end : max(match_end, i - 1)]


def _json_obj_indicates_failure(obj: object) -> bool:
    if not isinstance(obj, dict):
        return False
    meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
    ec = obj.get("exit_code", obj.get("exitCode", meta.get("exit_code")))
    if isinstance(ec, int) and not isinstance(ec, bool) and ec != 0:
        return True
    if obj.get("ok") is False or obj.get("isError") is True:
        return True
    if obj.get("_tag") == "OrchestratorMcpFailure" or obj.get("status") == "error":
        return True
    return False


def _codex_output_meta(output: object) -> Tuple[bool, str, Optional[int], Optional[int]]:
    text = _result_text(output)
    if _JS_SCRIPT_FAIL_RE.search(text):
        return True, text, None, None
    chunks: List[str] = []
    if isinstance(output, list):
        for block in output:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                chunks.append(block["text"])
            elif isinstance(block, str):
                chunks.append(block)
    elif isinstance(output, str):
        chunks.append(output)
    failed = False
    pending_sid: Optional[int] = None
    finished_ec: Optional[int] = None
    for chunk in chunks:
        candidates = [chunk.strip()]
        candidates.extend(line.strip() for line in chunk.splitlines())
        for s in candidates:
            if not (s.startswith("{") and s.endswith("}")):
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            if _json_obj_indicates_failure(obj):
                failed = True
            meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
            ec = obj.get("exit_code", obj.get("exitCode", meta.get("exit_code")))
            if isinstance(ec, int) and not isinstance(ec, bool):
                finished_ec = ec
            sid = obj.get("session_id")
            if isinstance(sid, int) and not isinstance(sid, bool) and ec is None:
                pending_sid = sid
    return failed, text, pending_sid, finished_ec


def _events_from_script(
    script: str,
    *,
    confirmed: bool = False,
    cwd: Optional[str] = None,
    allowed_tools: Optional[Set[str]] = None,
) -> List[TurnToolEvent]:
    out: List[TurnToolEvent] = []
    allow_all = allowed_tools is None

    if allow_all or bool(allowed_tools & {"bash", "Bash", "exec_command", "shell_command", "shell"}):
        for m in _JS_EXEC_CALL_RE.finditer(script):
            arg_slice = _extract_js_call_arg_slice(script, m.end())
            out.append(TurnToolEvent(kind="command", name="exec", command=arg_slice, confirmed=confirmed))

    if allow_all or bool(allowed_tools & {"apply_patch", "ApplyPatch"}):
        for m in _JS_APPLY_PATCH_CALL_RE.finditer(script):
            arg_slice = _extract_js_call_arg_slice(script, m.end())
            patch_path, in_repo = _patch_path_and_repo(arg_slice, cwd=cwd)
            out.append(
                TurnToolEvent(
                    kind="tool",
                    name="apply_patch",
                    path=patch_path,
                    detail=" ".join(arg_slice.split())[:1200],
                    confirmed=confirmed,
                    in_repo=in_repo,
                )
            )

    if allow_all or any("t3_thread_launch" in t for t in (allowed_tools or ())):
        for m in _JS_LAUNCH_CALL_RE.finditer(script):
            arg_slice = _extract_js_call_arg_slice(script, m.end(), 1500)
            out.append(
                TurnToolEvent(
                    kind="tool",
                    name="t3_thread_launch",
                    args_text=arg_slice,
                    confirmed=confirmed,
                )
            )

    if allow_all or any("workitem" in t for t in (allowed_tools or ())):
        for m in _JS_PLANE_CREATE_CALL_RE.finditer(script):
            arg_slice = _extract_js_call_arg_slice(script, m.end(), 1500)
            if _JS_PLANE_ACTION_CREATE_RE.search(arg_slice):
                out.append(
                    TurnToolEvent(
                        kind="tool",
                        name="mcp__plane__workitem",
                        args_text=arg_slice,
                        confirmed=confirmed,
                    )
                )

    if allow_all or bool(allowed_tools & {"write", "edit", "Write", "Edit", "write_file", "edit_file"}):
        for m in _JS_EDIT_CALL_RE.finditer(script):
            arg_slice = _extract_js_call_arg_slice(script, m.end())
            pm = _JS_PATH_ARG_RE.search(arg_slice)
            path = pm.group(1) if pm else ""
            if path:
                out.append(
                    TurnToolEvent(
                        kind="tool",
                        name="edit_file",
                        path=path,
                        detail=" ".join(arg_slice.split())[:1200],
                        confirmed=confirmed,
                        in_repo=_path_in_git_repo(path, cwd=cwd),
                    )
                )
    return out


def _events_from_claude_rows(rows: Sequence[dict]) -> List[TurnToolEvent]:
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
                                failed = is_err or _decision_open_failed_output(ev.command, out_text)
                                events[idx] = TurnToolEvent(
                                    ev.kind,
                                    ev.name,
                                    ev.command,
                                    ev.args_text,
                                    ev.path,
                                    ev.detail,
                                    out_text[:400],
                                    failed,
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
                if name == "CallDynamicTool":
                    ns = str(inp.get("namespace") or "").strip()
                    tn = str(inp.get("toolName") or inp.get("name") or inp.get("tool") or "").strip()
                    inner_args = inp.get("arguments") or inp.get("input") or inp.get("args")
                    if isinstance(inner_args, str):
                        try:
                            parsed = json.loads(inner_args)
                            if isinstance(parsed, dict):
                                inner_args = parsed
                        except ValueError:
                            pass
                    if ns and tn:
                        name = f"mcp__{ns}__{tn}"
                    elif tn:
                        name = tn
                    if isinstance(inner_args, dict):
                        inp = inner_args
                if name in ("Bash", "Shell"):
                    ev = TurnToolEvent(kind="command", name=name, command=str(inp.get("command") or ""), confirmed=False)
                elif name in ("ApplyPatch", "apply_patch"):
                    patch_str = str(inp.get("patch") or inp.get("input") or "")
                    patch_path, in_repo = _patch_path_and_repo(patch_str, cwd=session_cwd)
                    ev = TurnToolEvent(
                        kind="tool",
                        name=name,
                        path=patch_path,
                        detail=" ".join(patch_str.split())[:1200],
                        confirmed=False,
                        in_repo=in_repo,
                    )
                else:
                    path = str(inp.get("file_path") or inp.get("path") or inp.get("Path") or "")
                    in_repo = _path_in_git_repo(path, cwd=session_cwd) if path else False
                    ev = TurnToolEvent(
                        kind="tool",
                        name=name,
                        args_text=json.dumps(inp, separators=(",", ":"))[:1500],
                        path=path,
                        detail=_edit_detail(inp),
                        confirmed=False,
                        in_repo=in_repo,
                    )
                if cid:
                    by_call_id.setdefault(cid, []).append(len(events))
                events.append(ev)
    return events


def _events_from_antigravity_rows(rows: Sequence[dict]) -> List[TurnToolEvent]:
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
            finished_tasks[tid] = (failed, body[:400])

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
                    cmd = args.get("CommandLine", "")
                    if _decision_open_failed_output(cmd, nxt_text):
                        failed = True
                    events.append(
                        TurnToolEvent(kind="command", name=name, command=cmd, output=nxt_text[:400], failed=failed, confirmed=confirmed)
                    )
                elif name in ("write_file", "edit_file"):
                    path = args.get("Path", "")
                    events.append(
                        TurnToolEvent(
                            kind="tool",
                            name=name,
                            path=path,
                            detail=_edit_detail(args),
                            output=nxt_text[:400],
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
                            args_text=args.get("Arguments", "")[:1500],
                            output=nxt_text[:400],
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
                            args_text=args.get("arguments", "")[:1500],
                            output=nxt_text[:400],
                            failed=failed,
                            confirmed=confirmed,
                        )
                    )
                else:
                    events.append(
                        TurnToolEvent(
                            kind="tool",
                            name=name,
                            args_text=json.dumps(args, separators=(",", ":"))[:1500],
                            output=nxt_text[:400],
                            failed=failed,
                            confirmed=confirmed,
                        )
                    )
    return events


def _events_from_codex_rows(rows: Sequence[dict]) -> List[TurnToolEvent]:
    events: List[TurnToolEvent] = []
    by_call_id: Dict[str, List[int]] = {}
    pending_by_sid: Dict[int, List[int]] = {}
    call_writes_sid: Dict[str, int] = {}
    session_cwd: Optional[str] = None
    for row in rows:
        if row.get("type") == "session_meta" and isinstance(row.get("payload"), dict):
            if isinstance(row["payload"].get("cwd"), str) and row["payload"]["cwd"].strip():
                session_cwd = row["payload"]["cwd"]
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
            pending_by_sid.clear()
            call_writes_sid.clear()
            continue
        if ptype in ("function_call_output", "custom_tool_call_output"):
            cid = str(pl.get("call_id") or "")
            failed, out_text, pending_sid, finished_ec = _codex_output_meta(pl.get("output"))
            if cid in call_writes_sid:
                target_sid = call_writes_sid.pop(cid)
                if target_sid in pending_by_sid and (failed or finished_ec is not None):
                    for idx in pending_by_sid.pop(target_sid):
                        ev = events[idx]
                        ev_failed = failed or (finished_ec is not None and finished_ec != 0) or _decision_open_failed_output(ev.command, out_text)
                        events[idx] = TurnToolEvent(
                            ev.kind, ev.name, ev.command, ev.args_text, ev.path, ev.detail, out_text[:400], ev_failed, True, ev.in_repo
                        )
            if cid in by_call_id:
                if pending_sid is not None and not failed and finished_ec is None:
                    pending_by_sid[pending_sid] = list(by_call_id[cid])
                else:
                    for idx in by_call_id[cid]:
                        ev = events[idx]
                        ev_failed = failed or _decision_open_failed_output(ev.command, out_text)
                        events[idx] = TurnToolEvent(
                            ev.kind,
                            ev.name,
                            ev.command,
                            ev.args_text,
                            ev.path,
                            ev.detail,
                            out_text[:400],
                            ev_failed,
                            True,
                            ev.in_repo,
                        )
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
            if name == "write_stdin" and isinstance(parsed_args.get("session_id"), int):
                call_writes_sid[cid] = parsed_args["session_id"]
                continue
            if name in ("exec_command", "shell_command", "shell"):
                cmd = str(parsed_args.get("cmd") or parsed_args.get("command") or raw_args or "")
                ev = TurnToolEvent(kind="command", name=name, command=cmd, confirmed=False)
            else:
                path = str(parsed_args.get("file_path") or parsed_args.get("path") or "")
                in_repo = _path_in_git_repo(path, cwd=session_cwd) if path else False
                ev = TurnToolEvent(
                    kind="tool",
                    name=name,
                    args_text=str(raw_args or "")[:1500],
                    path=path,
                    detail=_edit_detail(parsed_args),
                    confirmed=False,
                    in_repo=in_repo,
                )
            if cid:
                by_call_id.setdefault(cid, []).append(len(events))
            events.append(ev)
        elif ptype == "custom_tool_call":
            name = str(pl.get("name") or "")
            cid = str(pl.get("call_id") or "")
            inp = str(pl.get("input") or "")
            if name == "exec":
                ws = re.search(r"write_stdin\s*\(\s*\{[^}]*session_id\s*:\s*(\d+)", inp)
                if ws and cid:
                    call_writes_sid[cid] = int(ws.group(1))
                added = _events_from_script(inp, confirmed=False, cwd=session_cwd)
            elif name == "apply_patch":
                patch_path, in_repo = _patch_path_and_repo(inp, cwd=session_cwd)
                added = [
                    TurnToolEvent(
                        kind="tool",
                        name="apply_patch",
                        path=patch_path,
                        detail=" ".join(inp.split())[:1200],
                        confirmed=False,
                        in_repo=in_repo,
                    )
                ]
            else:
                added = [TurnToolEvent(kind="command", name=name, command=inp, confirmed=False)]
            for ev in added:
                if cid:
                    by_call_id.setdefault(cid, []).append(len(events))
                events.append(ev)
    return events


def _events_from_pi_rows(rows: Sequence[dict]) -> List[TurnToolEvent]:
    events: List[TurnToolEvent] = []
    by_call_id: Dict[str, List[int]] = {}
    codemode_code: Dict[str, str] = {}
    session_cwd: Optional[str] = None
    for row in rows:
        if row.get("type") == "session" and isinstance(row.get("cwd"), str) and row["cwd"].strip():
            session_cwd = row["cwd"]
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
            codemode_code.clear()
            continue
        if role == "toolResult":
            cid = str(msg.get("toolCallId") or "")
            out_text = _result_text(content)
            is_err = bool(msg.get("isError"))
            details = msg.get("details") if isinstance(msg.get("details"), dict) else {}
            calls = details.get("calls")
            script = codemode_code.pop(cid, None)
            if isinstance(calls, list) and calls:
                truncated_tools: Set[str] = set()
                for call in calls:
                    if not isinstance(call, dict) or call.get("status") != "ok":
                        continue
                    cname = str(call.get("name") or "")
                    raw_args = call.get("args")
                    cargs = None
                    if isinstance(raw_args, str):
                        try:
                            maybe = json.loads(raw_args)
                            if isinstance(maybe, dict):
                                cargs = maybe
                        except ValueError:
                            cargs = None
                    elif isinstance(raw_args, dict):
                        cargs = raw_args
                    if cargs is None:
                        truncated_tools.add(cname)
                        continue
                    if cname in ("bash", "Bash", "exec_command"):
                        cmd = str(cargs.get("command") or cargs.get("cmd") or "")
                        failed = _decision_open_failed_output(cmd, out_text)
                        events.append(TurnToolEvent(kind="command", name=cname, command=cmd, output=out_text[:400], failed=failed, confirmed=True))
                    elif cname in ("write", "edit", "Write", "Edit", "write_file", "edit_file"):
                        path = str(cargs.get("path") or cargs.get("file_path") or "")
                        events.append(
                            TurnToolEvent(
                                kind="tool",
                                name=cname,
                                path=path,
                                detail=_edit_detail(cargs),
                                output=out_text[:400],
                                confirmed=True,
                                in_repo=_path_in_git_repo(path, cwd=session_cwd),
                            )
                        )
                    elif cname in ("t3_thread_launch", "mcp__t3-code__t3_thread_launch", "mcp__t3_code__t3_thread_launch", "mcp__plane__workitem", "plane__workitem"):
                        events.append(
                            TurnToolEvent(
                                kind="tool",
                                name=cname,
                                args_text=json.dumps(cargs, separators=(",", ":"))[:1500],
                                output=out_text[:400],
                                confirmed=True,
                            )
                        )
                if script and truncated_tools:
                    for ev in _events_from_script(script, confirmed=True, cwd=session_cwd, allowed_tools=truncated_tools):
                        failed = _decision_open_failed_output(ev.command, out_text)
                        events.append(
                            TurnToolEvent(ev.kind, ev.name, ev.command, ev.args_text, ev.path, ev.detail, out_text[:400], failed, True, ev.in_repo)
                        )
                continue
            if script is not None:
                if not is_err:
                    for ev in _events_from_script(script, confirmed=True, cwd=session_cwd):
                        failed = _decision_open_failed_output(ev.command, out_text)
                        events.append(
                            TurnToolEvent(ev.kind, ev.name, ev.command, ev.args_text, ev.path, ev.detail, out_text[:400], failed, True, ev.in_repo)
                        )
                continue
            if cid in by_call_id:
                for idx in by_call_id[cid]:
                    ev = events[idx]
                    failed = is_err or _decision_open_failed_output(ev.command, out_text)
                    events[idx] = TurnToolEvent(
                        ev.kind, ev.name, ev.command, ev.args_text, ev.path, ev.detail, out_text[:400], failed, True, ev.in_repo
                    )
            continue
        if role == "assistant" and isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "toolCall":
                    continue
                name = str(block.get("name") or "")
                cid = str(block.get("id") or "")
                inp = block.get("arguments") if isinstance(block.get("arguments"), dict) else {}
                if name == "codemode":
                    if cid:
                        codemode_code[cid] = str(inp.get("code") or "")
                    continue
                if name in ("bash", "Bash"):
                    ev = TurnToolEvent(kind="command", name=name, command=str(inp.get("command") or ""), confirmed=False)
                else:
                    norm = {"write": "Write", "edit": "Edit"}.get(name, name)
                    path = str(inp.get("path") or inp.get("file_path") or "")
                    in_repo = _path_in_git_repo(path, cwd=session_cwd) if path else False
                    ev = TurnToolEvent(
                        kind="tool",
                        name=norm,
                        args_text=json.dumps(inp, separators=(",", ":"))[:1500],
                        path=path,
                        detail=_edit_detail(inp),
                        confirmed=False,
                        in_repo=in_repo,
                    )
                if cid:
                    by_call_id.setdefault(cid, []).append(len(events))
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
        self._cached_gh_owner: Optional[str] = os.environ.get("AGENT_CHECK_GH_OWNER") or None
        self._owner_checked = self._cached_gh_owner is not None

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

    def _enrich_opened_cards(self, creations: Sequence[TurnCreation]) -> Tuple[TurnCreation, ...]:
        out: List[TurnCreation] = []
        for c in creations:
            m = _CARD_OPEN_RUN_RE.search(c.description)
            if m:
                card, _ = self._lookup_card(m.group(1).lower())
                if card is not None and card.title not in c.description:
                    out.append(TurnCreation(c.kind, f"{c.description} | Card decision: {card.title}"))
                    continue
            out.append(c)
        return tuple(out)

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
        return self._enrich_opened_cards(extract_turn_creations(events))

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
        is_bare = ref.startswith("#")
        cmd = [self.gh_bin, "pr", "view"]
        if not is_bare and "#" in ref:
            repo_part, num = ref.split("#", 1)
            if "/" not in repo_part:
                owner = self._github_owner(timeout)
                if not owner:
                    return None, f"pr repo owner unresolved for {ref}"
                repo_part = f"{owner}/{repo_part}"
            cmd.extend([num, "-R", repo_part])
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
            if is_bare:
                return None, f"bare pr repo ambiguous for {ref}"
            if "could not resolve to a pullrequest" in err or "no pull requests found" in err or "404" in err:
                return None, None
            return None, f"pr lookup failed ({proc.returncode}) for {ref}"
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            return None, f"pr lookup returned invalid JSON for {ref}"
        if not isinstance(data, dict) or str(data.get("state") or "").upper() != "OPEN":
            if is_bare:
                return None, f"bare pr repo ambiguous for {ref}"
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
