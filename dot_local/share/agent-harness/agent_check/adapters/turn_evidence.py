from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from typing import Callable, List, Optional, Sequence

from agent_check.domain.empty_promise import (
    NamedReference,
    OpenReference,
    TurnCreation,
    TurnToolEvent,
    extract_turn_creations,
)


TAIL_BYTES = 2_000_000
LOOKUP_TIMEOUT_S = 4.0
CLOSED_PLANE_GROUPS = frozenset({"completed", "cancelled"})
CLOSED_PLANE_STATES = frozenset({"done", "cancelled", "canceled"})


def _read_tail_lines(path: Path) -> List[str]:
    size = path.stat().st_size
    with path.open("rb") as fh:
        fh.seek(max(0, size - TAIL_BYTES))
        chunk = fh.read()
    lines = chunk.decode("utf-8", "replace").splitlines()
    if size > TAIL_BYTES and lines:
        lines = lines[1:]
    return lines


def _events_from_claude_rows(rows: Sequence[dict]) -> List[TurnToolEvent]:
    events: List[TurnToolEvent] = []
    for row in rows:
        rtype = row.get("type")
        msg = row.get("message") if isinstance(row.get("message"), dict) else {}
        role = msg.get("role") or row.get("role")
        content = msg.get("content") if "content" in msg else row.get("content")
        if rtype == "user" or role == "user":
            if isinstance(content, list) and content and all(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content
            ):
                continue
            events.clear()
            continue
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                name = str(block.get("name") or "")
                inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                if name == "Bash":
                    events.append(TurnToolEvent(kind="command", name=name, command=str(inp.get("command") or "")))
                else:
                    path = str(inp.get("file_path") or inp.get("path") or inp.get("Path") or "")
                    events.append(
                        TurnToolEvent(
                            kind="tool",
                            name=name,
                            args_text=json.dumps(inp, separators=(",", ":"))[:400],
                            path=path,
                        )
                    )
    return events


def _events_from_antigravity_rows(rows: Sequence[dict]) -> List[TurnToolEvent]:
    steps = {}
    for row in rows:
        if isinstance(row.get("step_index"), int):
            steps[row["step_index"]] = row
    events: List[TurnToolEvent] = []
    for idx in sorted(steps):
        step = steps[idx]
        if step.get("source") == "USER_EXPLICIT":
            events.clear()
            continue
        stype = str(step.get("type") or "")
        if stype == "RUN_COMMAND":
            cmd = str(step.get("command") or step.get("commandLine") or step.get("content") or "")
            events.append(TurnToolEvent(kind="command", name="run_command", command=cmd))
        elif stype in ("WRITE_FILE", "EDIT_FILE", "FILE_CHANGE"):
            path = str(step.get("path") or step.get("filePath") or "")
            events.append(TurnToolEvent(kind="file_change", name=stype.lower(), path=path))
        elif stype in ("TOOL_CALL", "MCP_TOOL_CALL"):
            name = str(step.get("toolName") or step.get("name") or "")
            args = step.get("arguments") or step.get("input") or ""
            args_text = json.dumps(args, separators=(",", ":"))[:400] if isinstance(args, dict) else str(args)[:400]
            events.append(TurnToolEvent(kind="tool", name=name, args_text=args_text))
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
        for line in lines:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                if isinstance(obj.get("step_index"), int):
                    is_agy = True
                rows.append(obj)
        events = _events_from_antigravity_rows(rows) if is_agy else _events_from_claude_rows(rows)
        return extract_turn_creations(events)

    def _lookup_plane(self, key: str, timeout: float) -> Optional[OpenReference]:
        try:
            proc = subprocess.run(
                [self.plane_bin, "show", key],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if proc.returncode != 0:
                return None
            data = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        grp = str(data.get("group") or "").lower()
        st = str(data.get("state") or "").lower()
        if grp in CLOSED_PLANE_GROUPS or st in CLOSED_PLANE_STATES:
            return None
        title = str(data.get("title") or "").strip()
        if not title:
            return None
        body = " ".join(str(data.get("text") or data.get("description") or "").split())[:220]
        summary = f"{title} — {body}" if body else title
        return OpenReference("plane", key, summary)

    def _lookup_pr(self, ref: str, timeout: float) -> Optional[OpenReference]:
        cmd = [self.gh_bin, "pr", "view"]
        if "#" in ref and not ref.startswith("#"):
            repo, num = ref.split("#", 1)
            cmd.extend([num, "-R", repo])
        else:
            cmd.append(ref.lstrip("#"))
        cmd.extend(["--json", "state,title"])
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if proc.returncode != 0:
                return None
            data = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        if not isinstance(data, dict) or str(data.get("state") or "").upper() != "OPEN":
            return None
        title = str(data.get("title") or "").strip()
        return OpenReference("pr", ref, title) if title else None

    def _lookup_card(self, prefix: str) -> Optional[OpenReference]:
        if not self.t3_db.is_file():
            return None
        try:
            with closing(sqlite3.connect(self.t3_db.absolute().as_uri() + "?mode=ro", uri=True, timeout=2.0)) as conn:
                row = conn.execute(
                    "SELECT run_id, json_extract(input_json, '$.decision') "
                    "FROM workflow_runs "
                    "WHERE workflow = 'decision' AND status = 'waiting' AND run_id LIKE ? "
                    "LIMIT 1",
                    (prefix + "%",),
                ).fetchone()
        except sqlite3.Error:
            return None
        if not row or not isinstance(row[1], str) or not row[1].strip():
            return None
        return OpenReference("card", str(row[0])[:12], row[1].strip()[:300])

    def lookup_open_references(self, refs: Sequence[NamedReference]) -> Sequence[OpenReference]:
        out: List[OpenReference] = []
        for ref in refs:
            timeout = self._lookup_timeout()
            if timeout is None:
                break
            found: Optional[OpenReference] = None
            if ref.kind == "plane":
                found = self._lookup_plane(ref.ref, timeout)
            elif ref.kind == "pr":
                found = self._lookup_pr(ref.ref, timeout)
            elif ref.kind == "card":
                found = self._lookup_card(ref.ref)
            if found is not None:
                out.append(found)
        return tuple(out)
