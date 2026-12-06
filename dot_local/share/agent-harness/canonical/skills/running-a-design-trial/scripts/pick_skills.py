#!/usr/bin/env python3
"""Pick the design skills for a trial from the skill's own list (references/skills.json) and print what a trial needs to fetch and brief each one.

Usage: pick_skills.py --list | --count N | --skill NAME [--skill NAME ...]   [--file PATH]
  --list     check the whole file, then print one line per skill: its number, name, whether it is vetted, repository and short commit.
  --count N  the first N skills in the list's order (a trial's default is 5).
  --skill    the named skills, in the order given (the caller's own choice from the list).
Each chosen skill is printed as a block: repository, ref, commit, the path of its SKILL.md, licence, what it teaches, the files a designer reads,
what a designer must not run, whether its output wants outside fonts or images, and its note. A trial downloads each chosen skill fresh at that
commit (references/vetting.md) and briefs the designer from the `read` and `skip` lines.
A skill whose `vetted` is not `yes` is never chosen: the script names it and exits 2. The file is checked on every run (each row has every field,
names are unique, a vetted row has a 40-character commit and a date); a refresh of the list ends with `--list`. Reads the file; fetches nothing.
Exit codes: 0 printed; 2 refused (nothing asked for, an unknown or unvetted skill, a count that is not in 1..the list's length, or a bad file).
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = not sys.pycache_prefix
from logged import logged  # noqa: E402
from refuse import ReasonParser  # noqa: E402

DEFAULT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "references", "skills.json")
TEXT = ("name", "repository", "path", "commit", "licence", "teaches", "outside_assets", "vetted", "vetted_on", "note")
LISTS = ("read", "skip")


def load(path):
    """Return (skills, problem): the rows of the file, or why it cannot be used."""
    try:
        data = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError) as e:
        return None, f"cannot read {path}: {e}"
    rows = data.get("skills") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        return None, f"{path} has no `skills` list"
    seen = set()
    for i, row in enumerate(rows, 1):
        where = f"row {i} ({row.get('name', '?') if isinstance(row, dict) else '?'})"
        if not isinstance(row, dict):
            return None, f"{where} is not an object"
        for key in TEXT:
            if not isinstance(row.get(key), str) or not row[key].strip():
                return None, f"{where} has no `{key}`"
        for key in LISTS:
            if not isinstance(row.get(key), list) or not all(isinstance(x, str) for x in row[key]):
                return None, f"{where}: `{key}` is not a list of text"
        if not isinstance(row.get("measures"), dict) or not row["measures"].get("read"):
            return None, f"{where} has no `measures` with the date they were read"
        if row["vetted"] not in ("yes", "no"):
            return None, f"{where}: `vetted` is not yes or no"
        if row["vetted"] == "yes" and not re.fullmatch(r"[0-9a-f]{40}", row["commit"]):
            return None, f"{where} is vetted but its commit is not a full 40-character id"
        if row["name"] in seen:
            return None, f"name {row['name']} appears twice"
        seen.add(row["name"])
    return rows, None


def show(n, row):
    m = row["measures"]
    measures = ", ".join(f"{k} {v}" for k, v in m.items() if k != "read" and v is not None)
    ref = f" (branch {row['ref']})" if row.get("ref") else ""
    out = [f"{n}. {row['name']}" + (f" (skill name {row['skill_name']})" if row.get("skill_name") else ""),
           f"   repository: {row['repository']}{ref} at {row['commit']}", f"   skill file: {row['path']}",
           f"   measures (read {m['read']}): {measures or 'none'}", f"   licence: {row['licence']}", f"   teaches: {row['teaches']}",
           f"   designer reads: {', '.join(row['read'])}", f"   designer runs none of: {'; '.join(row['skip']) or 'nothing to skip'}",
           f"   outside fonts or images: {row['outside_assets']}", f"   note: {row['note']}"]
    return "\n".join(out)


def cli(argv, stats):
    ap = ReasonParser(stats, prog="pick_skills.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--file", default=DEFAULT_FILE)
    what = ap.add_mutually_exclusive_group()
    what.add_argument("--list", action="store_true")
    what.add_argument("--count", type=int)
    what.add_argument("--skill", action="append")
    a = ap.parse_args(argv)

    def refuse(why):
        stats["reason"] = why
        print("pick_skills.py: " + why, file=sys.stderr)
        return 2

    if not (a.list or a.count is not None or a.skill):
        return refuse("ask for something: --list, --count N or --skill NAME")
    rows, problem = load(a.file)
    if problem:
        return refuse(problem)
    stats["listed"] = len(rows)
    if a.list:
        for n, row in enumerate(rows, 1):
            print(f"{n}. {row['name']}  vetted: {row['vetted']}  {row['repository']}@{row['commit'][:7]}")
        return 0
    if a.count is not None:
        if not 1 <= a.count <= len(rows):
            return refuse(f"--count must be between 1 and {len(rows)}")
        chosen = rows[:a.count]
    else:
        by_name = {r["name"]: r for r in rows}
        unknown = [s for s in a.skill if s not in by_name]
        if unknown:
            return refuse("not in the list: " + ", ".join(unknown))
        chosen = [by_name[s] for s in a.skill]
    unvetted = [r["name"] for r in chosen if r["vetted"] != "yes"]
    if unvetted:
        stats["unvetted"] = unvetted
        return refuse("not vetted, so not chosen: " + ", ".join(unvetted) + " (name the skills you want with --skill, or vet them: references/vetting.md)")
    stats["chosen"] = [r["name"] for r in chosen]
    for n, row in enumerate(chosen, 1):
        print(show(n, row))
    return 0


if __name__ == "__main__":
    sys.exit(logged("pick_skills.py", "pick-skills", cli, sys.argv[1:]))
