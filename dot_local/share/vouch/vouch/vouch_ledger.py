"""The adapter for the owner's ledger: one ask, read from `coordinator/ledger.sqlite` under the data folder, opened read-only.

The path is `$XDG_DATA_HOME/coordinator/ledger.sqlite`, or `~/.local/share/coordinator/ledger.sqlite` when XDG_DATA_HOME is unset. It follows HOME
as the vouch records do, and there is no override variable. The file is opened `mode=ro` and never written. Anything that cannot be read is a
LedgerError, which the rules treat as not signed off.
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, List, Optional

from vouch.vouch_actions import AskRow
from vouch.vouch_rules import LedgerError


def ledger_path() -> str:
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "coordinator", "ledger.sqlite")


def _options(text: Any) -> List[Any]:
    if text is None or text == "":
        return []
    try:
        value = json.loads(text)
    except ValueError as error:
        raise LedgerError("the options of the ask are not JSON") from error
    if not isinstance(value, list):
        raise LedgerError("the options of the ask are not a list")
    return value


class SqliteLedger:
    """Reads one ask by id. Opened read-only: a missing or unreadable file is a LedgerError, never a created file."""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path or ledger_path()

    def ask(self, id: str) -> Optional[AskRow]:
        text = str(id).strip()
        if not text.isdigit():
            return None
        uri = Path(os.path.abspath(self.path)).as_uri() + "?mode=ro"
        try:
            con = sqlite3.connect(uri, uri=True)
        except sqlite3.Error as error:
            raise LedgerError(f"cannot open the owner's ledger: {error}") from error
        try:
            cur = con.execute(
                "SELECT id, state, question, summary, evidence, cites, recommendation, why, answer, answer_other, answer_choice, "
                "answered_at, answered_by, closed_by, options FROM asks WHERE id = ?",
                (int(text),),
            )
            row = cur.fetchone()
        except sqlite3.Error as error:
            raise LedgerError(f"cannot read the owner's ledger: {error}") from error
        finally:
            con.close()
        if row is None:
            return None
        (rid, state, question, summary, evidence, cites, recommendation, why, answer, answer_other, answer_choice,
         answered_at, answered_by, closed_by, options) = row
        return AskRow(
            id=str(rid), state=state, question=question, summary=summary, evidence=evidence, cites=cites,
            recommendation=recommendation, why=why, answer=answer, answer_other=answer_other,
            answer_choice=answer_choice, answered_at=answered_at, answered_by=answered_by, closed_by=closed_by,
            options=_options(options),
        )
