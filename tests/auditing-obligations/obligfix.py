"""Made-up registers, verdicts and reports for the tests of the obligation scripts. Import support first (it points HOME and the log at a scratch folder)."""
import tempfile
from pathlib import Path

import sys

import support
from obligations_cols import COLUMNS, VERDICT_COLUMNS  # noqa: F401

sys.path.insert(0, str(support.SCRIPTS))
import obligations  # noqa: E402


def folder():
    return Path(tempfile.mkdtemp(dir=support.SCRATCH))


def tsv(path, columns, rows):
    Path(path).write_text("\t".join(columns) + "\n" + "".join("\t".join(r) + "\n" for r in rows), encoding="utf-8")
    return path


def ob(i, target, type_="ask", kind="explicit", words="Move the export first", check="read the job order"):
    return [i, "plan.md", "plan.md:L3", "no time", type_, kind, words, target, check]


REGISTER = [
    ob("O1", "the nightly export job"),
    ob("O2", "dotfiles PR 1380", "promise", "explicit", "I will open the PR", "gh pr view 1380"),
    ob("O3", "The Nightly  Export Job", "expectation", "implicit", "it keeps running at night", "read the schedule"),
    ob("O4", "Sam's reply about the venue", "intent", "implicit", "get the venue settled", "find Sam's message"),
    ob("O5", "dotfiles PR 1380", "decision", "explicit", "Merge only after review", "gh pr view 1380 --json reviews"),
]


def verdict(i, v, probe="gh pr view 1380", at="2030-01-01T12:00:00Z", evidence="shown on the page"):
    return [i, v, probe, at, evidence]


def good_verdicts():
    return [verdict("O1", "DONE"), verdict("O2", "DONE"), verdict("O3", "PARTIAL"), ["O4", "UNVERIFIED", "", "", "no access to the mailbox"], ["O5", "GATED", "", "", "waits on the owner's review, tracked on PR 1380"]]


def report_for(register, verdicts, extra=""):
    vrows = [dict(zip(VERDICT_COLUMNS, v)) for v in verdicts]
    line = obligations.count_line(len(register), obligations.counts(vrows))
    body = "".join(f"| {v[0]} | {v[1]} | see probe |\n" for v in verdicts)
    return f"# Report\n\n{line}\n\nLive state read at: 2030-01-01T12:00:00Z\n\n{body}{extra}"
