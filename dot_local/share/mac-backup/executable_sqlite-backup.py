#!/usr/bin/env python3
"""Nightly consistent copy of an app's SQLite files (docs/sqlite-backups.md).

For each file named by SQLITE_FILES (space-separated globs under SRC_DIR,
minus SQLITE_EXCLUDE globs on the file name) it:
  1. copies it with SQLite's online backup API in one step, so it holds only a
     read lock for the copy (seconds at these sizes). Never a plain file copy.
  2. switches the copy to a rollback journal, so it is one standalone file,
  3. runs PRAGMA integrity_check on the copy and requires "ok",
  4. logs every ordinary table's row count, renames it to
     DEST_DIR/<name>-<UTC time><ext>, and keeps the newest KEEP per file.
When every file passed it writes DEST_DIR/last_success (UTC time). Any failure
exits 1 after trying the other files. A glob that matches no file is a
failure, so a renamed database is noticed.
"""
import datetime
import fnmatch
import glob
import os
import sqlite3
import sys
import time
import urllib.parse

SRC_DIR = os.environ["SRC_DIR"]
PATTERNS = os.environ["SQLITE_FILES"].split()
EXCLUDE = os.environ.get("SQLITE_EXCLUDE", "").split()
DEST_DIR = os.environ["DEST_DIR"]
KEEP = int(os.environ.get("KEEP", "7"))
STAMP = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def log(msg):
    print(msg, flush=True)


def sources():
    found, errors = [], []
    for pattern in PATTERNS:
        matches = [
            p for p in sorted(glob.glob(os.path.join(SRC_DIR, pattern)))
            if os.path.isfile(p)
            and not any(fnmatch.fnmatch(os.path.basename(p), x) for x in EXCLUDE)
        ]
        if not matches:
            errors.append(f"no file matches {pattern!r} under {SRC_DIR}")
        found += [p for p in matches if p not in found]
    names = [os.path.basename(p) for p in found]
    for n in sorted({n for n in names if names.count(n) > 1}):
        errors.append(f"two source files are both named {n}")
    return found, errors


def backup_one(path):
    stem, ext = os.path.splitext(os.path.basename(path))
    final = os.path.join(DEST_DIR, f"{stem}-{STAMP}{ext}")
    tmp = final + ".tmp"
    start = time.monotonic()
    try:
        # Read-only connection; waits up to 60 s if the app holds a write lock.
        uri = "file:" + urllib.parse.quote(path) + "?mode=ro"
        src = sqlite3.connect(uri, uri=True, timeout=60)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)  # pages=-1: the whole file in one short read transaction
        finally:
            src.close()
        copied = time.monotonic() - start
        dst.execute("PRAGMA journal_mode=DELETE")
        check = [r[0] for r in dst.execute("PRAGMA integrity_check")]
        if check != ["ok"]:
            dst.close()
            raise RuntimeError("integrity_check: " + "; ".join(check[:5]))
        # Virtual tables (frigate's sqlite-vec vec0) need their extension to be read;
        # their rows live in ordinary shadow tables, which are counted.
        tables, virtual = [], []
        for name, sql in dst.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'table' ORDER BY name"):
            (virtual if (sql or "").upper().startswith("CREATE VIRTUAL TABLE") else tables).append(name)
        counts = {t: dst.execute('SELECT count(*) FROM "%s"' % t.replace('"', '""')).fetchone()[0]
                  for t in tables}
        dst.close()
        os.replace(tmp, final)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    log(f"ok {path} -> {final} bytes={os.path.getsize(final)} copy_s={copied:.1f} "
        f"total_s={time.monotonic() - start:.1f} integrity=ok tables={len(tables)} "
        f"rows={sum(counts.values())}")
    for t in tables:
        log(f"  table {t} {counts[t]}")
    for t in virtual:
        log(f"  virtual table {t} (not counted)")
    prune(stem, ext)


def prune(stem, ext):
    # Names are <stem>-YYYYMMDDTHHMMSSZ<ext>, so a name sort is a time sort.
    pattern = f"{glob.escape(stem)}-[0-9]*T[0-9]*Z{glob.escape(ext)}"
    kept = sorted(glob.glob(os.path.join(glob.escape(DEST_DIR), pattern)))
    for p in kept[:-KEEP]:
        os.remove(p)
        log(f"pruned {p}")


def main():
    if KEEP < 1:
        log("FAIL KEEP must be at least 1")
        return 1
    os.makedirs(DEST_DIR, exist_ok=True)
    files, errors = sources()
    for e in errors:
        log(f"FAIL {e}")
    for path in files:
        try:
            backup_one(path)
        except Exception as e:  # keep going: one bad file must not skip the rest
            errors.append(f"{path}: {e}")
            log(f"FAIL {path}: {e}")
    if errors:
        log(f"FAILED: {len(errors)} problem(s); last_success not written")
        return 1
    with open(os.path.join(DEST_DIR, "last_success"), "w") as f:
        f.write(datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds") + "\n")
    log(f"done: {len(files)} file(s) backed up to {DEST_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
