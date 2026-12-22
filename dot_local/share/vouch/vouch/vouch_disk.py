"""The adapters: the record log as a JSON-lines file, the file's bytes from disk, the system clock, a command runner, and the owner's ledger (vouch_ledger).

The log is `<dir>/.vouch/records.jsonl`, one record per line, appended. A torn tail (a crash mid-append leaves a last line with no newline
that is not JSON) is skipped when reading, with one warning, and removed by the next append. Any other line that is not JSON fails.
One command writes at a time: it holds a lock on the file, which the system drops when the command ends or dies.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import subprocess
from datetime import datetime, timezone
from typing import Callable, Iterator, List, Optional, Sequence

from vouch.vouch_rules import OUTPUT_LIMIT, Record, VouchError
from vouch.vouch_actions import Ports, RunResult
from vouch.vouch_ledger import OwnerLedger


def records_path(directory: str) -> str:
    return os.path.join(directory, ".vouch", "records.jsonl")


def _is_json(text: bytes) -> bool:
    try:
        json.loads(text.decode("utf-8", errors="replace"))
        return True
    except ValueError:
        return False


def dumps(record: Record) -> str:
    """One record as the kit's `JSON.stringify` writes it: no spaces, non-ASCII kept as it is."""
    return json.dumps(record, separators=(",", ":"), ensure_ascii=False)


class FileStore:
    def __init__(self, directory: str, warn: Optional[Callable[[str], None]] = None) -> None:
        self.path = records_path(directory)
        self._dir = directory
        self._warn = warn or (lambda message: None)
        self._warned = False
        self._held = False

    def _warn_torn(self, what: str) -> None:
        if self._warned:
            return
        self._warned = True
        self._warn(f"vouch: {self.path} ends with a half-written line (a crash during an append); {what}")

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        """No other command can write while this is held, so what is read inside it is still the latest at the append."""
        if self._held:
            yield
            return
        os.makedirs(os.path.join(self._dir, ".vouch"), exist_ok=True)
        with open(self.path, "ab") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            self._held = True
            try:
                yield
            finally:
                self._held = False

    def append(self, *records: Record) -> None:
        """Add the records in one write."""
        with self.locked():
            with open(self.path, "rb") as fh:
                data = fh.read()
            if data != b"" and not data.endswith(b"\n"):
                start = data.rfind(b"\n") + 1
                if _is_json(data[start:]):
                    with open(self.path, "ab") as fh:
                        fh.write(b"\n")
                else:
                    self._warn_torn("it was removed before the new record was written")
                    with open(self.path, "r+b") as fh:
                        fh.truncate(start)
            with open(self.path, "ab") as fh:
                fh.write("".join(dumps(record) + "\n" for record in records).encode("utf-8", errors="replace"))

    def records(self) -> List[Record]:
        if not os.path.exists(self.path):
            return []
        with open(self.path, "rb") as fh:
            lines = fh.read().decode("utf-8", errors="replace").split("\n")
        out: List[Record] = []
        for index, line in enumerate(lines):
            if line.strip() == "":
                continue
            try:
                value = json.loads(line)
            except ValueError:
                if index == len(lines) - 1:
                    self._warn_torn("it is ignored")
                    continue
                raise VouchError(f"{self.path} line {index + 1} is not JSON")
            if isinstance(value, dict):  # a line that is JSON but not a record matches nothing, as in the kit
                out.append(value)
        return out


class DiskFiles:
    def read(self, path: str) -> bytes:
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except OSError as exc:
            raise VouchError(f"cannot read {path}: {exc.strerror or exc}") from exc


class SystemClock:
    def now(self) -> str:
        """ISO 8601 UTC to the millisecond with a Z, as the kit's `toISOString` writes it."""
        t = datetime.now(timezone.utc)
        return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


class SubprocessRunner:
    """Runs a command with standard input closed and stdout and stderr merged in the order they arrive. Only the end of the output is kept."""

    def run(self, argv: Sequence[str]) -> RunResult:
        program = argv[0] if argv else ""
        try:
            proc = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except FileNotFoundError:
            return RunResult(127, f"spawn {program} ENOENT")
        except OSError as exc:
            return RunResult(127, f"spawn {program} {exc.strerror or exc}")
        kept = b""
        cut = 0
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read1(65536)  # type: ignore[attr-defined]
            if not chunk:
                break
            kept += chunk
            if len(kept) > OUTPUT_LIMIT:
                cut += len(kept) - OUTPUT_LIMIT
                kept = kept[len(kept) - OUTPUT_LIMIT:]
        code = proc.wait()
        if code < 0:
            code = 128 + (-code)
        return RunResult(code, kept.decode("utf-8", errors="replace"), cut)


def ports_for(path: str, directory: Optional[str] = None, warn: Optional[Callable[[str], None]] = None) -> Ports:
    """The real ports for one file: the log in the folder the caller names (default: the file's own folder)."""
    folder = directory if directory is not None else (os.path.dirname(path) or ".")
    return Ports(store=FileStore(folder, warn), files=DiskFiles(), clock=SystemClock(), runner=SubprocessRunner(), ledger=OwnerLedger())
