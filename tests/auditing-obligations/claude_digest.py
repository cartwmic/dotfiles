"""Prints one digest of the files the cutter writes for the made-up Claude Code record, so a change of the cutter that alters them shows.

Run: python3 tests/auditing-obligations/claude_digest.py
The files hashed are the chunks, INDEX.tsv and STATEMENTS.jsonl (WINDOW.json and the summary line carry the cut time and counts the readers added).
test_readers.py pins the digest. (Repinned when the cutter stopped cutting ledger commands: the only change in the files is the removed `LEDGER command` entry of sent-001.md and its INDEX.tsv row.)
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import support  # noqa: E402
import hashlib  # noqa: E402
import tempfile  # noqa: E402


def digest():
    record = support.session_record(Path(support.SCRATCH) / "record.jsonl")
    out = Path(tempfile.mkdtemp(dir=support.SCRATCH))
    r = support.run("cut_window.py", record, out, "--from", "2030-01-01T10:00:00Z", "--to", "2030-01-01T12:00:00Z")
    assert r.returncode == 0, r.stderr
    h = hashlib.sha256()
    for p in sorted(out.iterdir()):
        if p.name != "WINDOW.json":
            h.update(p.name.encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


if __name__ == "__main__":
    print(digest())
