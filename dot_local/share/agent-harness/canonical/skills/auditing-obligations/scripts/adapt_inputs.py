#!/usr/bin/env python3
"""Turn any mix of inputs into small readable files for the extraction workers. No judgment.

Usage: adapt_inputs.py OUT_DIR [--intent FILE ...] [--shartifact FILE ...] [--workitem FILE ...] [--transcript CUT_DIR ...] [--thread FILE ...] [--kind-file KIND=PATH ...]
Inputs are saved files, never live reads (a run can be repeated and its inputs kept with the audit); references/inputs.md gives the command that saves each kind.
  --intent       an approved intent or spec, a Markdown file
  --shartifact   a shartifacts page and its comment threads (JSON saved from get_artifact and artifact_comments)
  --workitem     a GitHub or Plane work item, or a list of them (JSON)
  --transcript   the folder cut_window.py wrote for one session record (Claude Code, Codex, Pi, Cursor or Antigravity)
  --thread       the owner's side of one T3 thread (JSON written by standing.py inputs)
  --kind-file    the same for any adapter kind in adapters/__init__.py, so a new kind needs no new flag
Each flag may be repeated, and any mix is read. Writes into OUT_DIR, first removing the files an earlier run left there:
  sources/NNN-<kind>-<name>.md   the units of one input, each under `## <ref> at <time> [written by: <who>]`, in files of about 45,000 characters, never split inside a unit larger than that
  SOURCES.tsv                    file, kind, origin, units, chars: every input accounted for, so a worker's list can be checked against it
An input that cannot be read is named and the run stops (exit 1) with nothing half written: a silent gap here would be a silent gap in the audit.
Exit codes: 0 written; 1 an input could not be read; 2 bad usage or no input given.
"""
import argparse
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402
import adapters  # noqa: E402

CHUNK = 45000


def safe(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")[:40] or "input"


def render(doc, unit):
    return f"## {unit.ref} at {unit.time} [written by: {unit.author}]\n\n{unit.text.strip()}\n\n"


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="adapt_inputs.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("out")
    for kind, mod in adapters.ADAPTERS.items():
        ap.add_argument(f"--{kind}", action="append", default=[], metavar="PATH", help=mod.DESCRIBE)
    ap.add_argument("--kind-file", action="append", default=[], metavar="KIND=PATH")
    a = ap.parse_args(argv)
    jobs = [(k, p) for k in adapters.ADAPTERS for p in getattr(a, k)]
    for spec in a.kind_file:
        kind, _, path = spec.partition("=")
        if kind not in adapters.ADAPTERS or not path:
            stats["reason"] = "bad usage"
            print(f"adapt_inputs.py: --kind-file wants KIND=PATH with KIND one of {', '.join(adapters.ADAPTERS)}", file=sys.stderr)
            return 2
        jobs.append((kind, path))
    if not jobs:
        stats["reason"] = "no input"
        print("adapt_inputs.py: give at least one input (--intent, --shartifact, --workitem, --transcript, --thread)", file=sys.stderr)
        return 2
    docs, failures = [], []
    for kind, path in jobs:
        try:
            docs.append((kind, path, adapters.ADAPTERS[kind].read(path)))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            failures.append(f"{kind} {path}: {type(e).__name__}: {e}")
    stats.update(inputs=len(jobs), failed=len(failures))
    if failures:
        print("adapt_inputs.py: could not read:\n" + "\n".join(failures), file=sys.stderr)
        return 1
    sources = os.path.join(a.out, "sources")
    os.makedirs(sources, exist_ok=True)
    for f in os.listdir(sources):
        if f.endswith(".md"):
            os.remove(os.path.join(sources, f))
    index, files, units_total = ["file\tkind\torigin\tunits\tchars"], 0, 0
    for n, (kind, path, doc) in enumerate(docs, 1):
        stem = f"{n:03d}-{kind}-{safe(os.path.basename(os.path.normpath(path)))}"
        units_total += len(doc.units)
        if doc.verbatim:
            for unit in doc.units:
                name = f"{stem}-{unit.ref}"
                with open(os.path.join(sources, name), "w", encoding="utf-8") as f:
                    f.write(unit.text)
                index.append(f"sources/{name}\t{kind}\t{path}\t1\t{len(unit.text)}")
                files += 1
            continue
        parts, size = [], 0
        for unit in doc.units:
            piece = render(doc, unit)
            if parts and size + len(piece) > CHUNK:
                _write(sources, stem, files, parts, kind, path, index)
                files += 1
                parts, size = [], 0
            parts.append(piece)
            size += len(piece)
        if parts:
            _write(sources, stem, files, parts, kind, path, index)
            files += 1
    with open(os.path.join(a.out, "SOURCES.tsv"), "w", encoding="utf-8") as f:
        f.write("\n".join(index) + "\n")
    stats.update(files=files, units=units_total, kinds=sorted({k for k, _, _ in docs}))
    print(f"{len(jobs)} inputs, {units_total} units, {files} files in {sources}; index {os.path.join(a.out, 'SOURCES.tsv')}")
    return 0


def _write(sources, stem, count, parts, kind, path, index):
    name = f"{stem}-{count + 1:03d}.md"
    body = f"# {kind}: {path}\n\nEach unit starts with `## <where in the source> at <time> [written by: <who>]`.\n\n" + "".join(parts)
    with open(os.path.join(sources, name), "w", encoding="utf-8") as f:
        f.write(body)
    index.append(f"sources/{name}\t{kind}\t{path}\t{len(parts)}\t{len(body)}")


if __name__ == "__main__":
    sys.exit(logged("adapt_inputs.py", "adapt-inputs", cli, sys.argv[1:]))
