#!/usr/bin/env python3
"""Join the parts of a guide into one GUIDE.md, print its header and evidence block, and list the appendix sentences for the front writer.

usage: assemble.py <work> <repo> [-o GUIDE.md] [--clean] [--index] [--date YYYY-MM-DD]
       assemble.py <work> <repo> --uncited [--gap-budget N]

<work> holds the parts, by name:
  part1.md          the front writer's text: `## ` sections only; assemble adds the `# Part 1: In plain English` heading
  A3.md, A4.md ...  the frame and the section writers, each starting `## A<n> <title>`; the numbers run from 3 with no gap; every prose line ends in an id
                    (`stamp.py A4.md` gives them), and no id is on two lines
  surfaces.json     from `surfaces.py <repo> --json`
  points.json       from `harvest_points.py <repo>` (optional: without it the evidence block says no tests were found)
  scout.resolved    from `surfaces.py <repo> --resolve scout.txt` (optional; copy it into <work>, or the header says no scout names were read); a NOT FOUND or WEAK MATCH row is counted in the header and left out of A1
  not-read.txt      one path or folder a line that nobody read (optional); each must exist in <repo>
Writes GUIDE.md (default <work>/GUIDE.md): the header, Part 1, then Part 2 with A1 Surfaces and A2 Evidence (both printed from the files above), A3, A4 and on,
and A-last Not read. Everything a script printed sits between `<!-- printed -->` and `<!-- /printed -->`: check_citations.py and lint_main.py do not
read it as claims or count it as words.
  header    repo, commit (git rev-parse HEAD, else "no git"), date, surface counts by kind, test cases and files, surfaces named in tests
  A2        a surface of kind command, flag, route, event or env is named in tests when its name (first word, at least 3 characters) is in the text of a test file of
            points.json; the ones never named are listed
--clean also writes the guide without tags and printed markers, next to -o as GUIDE.clean.md.
--index prints every appendix line as `A4.3f9a | sentences` (the id the line carries, citations taken out with the space before a stop or comma) and writes nothing: it is what the front writer tags from.
--uncited writes no guide and needs no part1.md (alone: with -o, --clean or --index it is a usage error). It reads the section drafts A3.md, A4.md and on (not GUIDE.md, not the printed
          A1, A2 and A-last), surfaces.json, and scout.resolved and not-read.txt when present, and prints two blocks and nothing else:
            1. the files no draft cites a line in, repo-relative, one a line, ranked by rank_files (most surfaces.json rows first, then docs before code, then larger first, then by path): the gap writer's brief takes it under `Files:`. With `--gap-budget N` (N words, 10 or more; needs --uncited) only the first N // 10 paths are printed, and `Cap: kept K of M files` goes to stderr; the full list stays in the runlog record. Candidates are the
               repo's tracked files. Left out: binary, over 800 KB, empty, lockfiles, generated files (*.min.js, *.map, *_pb2.py, *.pb.go, *.generated.*, or @generated, `Code generated`
               or DO NOT EDIT in the first 5 lines), snapshot docs (a line in the first 10 that starts `Snapshot of ... Not maintained`), docs/snapshots/, and what not-read.txt names (a
               folder name matches by whole path part). A test or fixture file (surfaces.py's TEST) is counted but not printed; a doc by extension counts as one only under a
               fixtures, testdata or __snapshots__ folder.
            2. the surfaces no draft covers: kinds command, flag, route, event, env and found scout names, as `kind | name | path:line` (`scout | name | path:line`), for the lead to read (the brief does not use them), from a file that passes
               every rule above. A surface is covered when its name (first word, at least 3 characters) is a whole token of the draft text with citations taken out, or its line sits in a
               cited range.
          Block 2 follows block 1 after one blank line; with block 1 empty the output starts with that blank line; with both empty it is empty. A file counts as cited when any draft
          cites any line of it. Log: action `assemble-uncited` with candidate_files, cited_files, uncited_files, uncited_doc_files, uncited_code_files, uncited_test_files, surfaces,
          uncited_surfaces and draft_sections.
Exit 1 when a part is missing or misnumbered, a prose line has no id or an id is on two lines, or a not-read path does not exist; 2 on bad usage.
Log: each run appends one JSON line (runlog.py: script, action `assemble` or `assemble-index`, outcome ok or refused, and the guide's line count or the reason it refused). Stdlib only.
"""
import datetime
import json
import os
import posixpath
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # python3 -I leaves the script's folder off the path
sys.dont_write_bytecode = not sys.pycache_prefix  # the skill folder is deployed; leave no __pycache__ in it
from claims import PRINTED_BEGIN, PRINTED_END, TAG, appendix_index, appendix_lines, appendix_problems, doc_lines, line_items, multi_sentence_lines  # noqa: E402
from runlog import log_run  # noqa: E402
from surfaces import TEST, list_files, read_text  # noqa: E402

SECTION_FILE = re.compile(r"^A(\d+)\.md$")
NAMED_KINDS = ("command", "flag", "route", "event", "env")
DOC_FILE = re.compile(r"\.(md|mdx|rst|txt)$", re.I)
SAMPLE_DIR = re.compile(r"(^|/)(fixtures?|testdata|__snapshots__)/")  # a doc in one of these is a sample, not a doc
LOCKFILE = re.compile(r"\.lock$|(^|/)(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|go\.sum)$")
GENERATED_NAME = re.compile(r"\.min\.js$|\.map$|_pb2\.py$|\.pb\.go$|\.generated\.")
GENERATED_HEAD = re.compile(r"@generated|Code generated|DO NOT EDIT")
SNAPSHOT_DOC = re.compile(r"^Snapshot of .+ Not maintained")
KINDS = ("entry", "command", "flag", "route", "event", "env", "config", "manifest", "export", "doc", "ci")


class AssembleError(Exception):
    pass


def read(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def commit_of(repo):
    r = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else "no git"


def snapshot_lines(repo, commit, date):
    """The two snapshot lines of the header: the fixed sentence that goes first under the title, and the `Snapshot:` key. lint_main.py checks both."""
    sha = commit if re.fullmatch(r"[0-9a-f]{40}", commit) else "no-git"
    name = os.path.basename(repo.rstrip("/"))
    return ("Snapshot of %s at %s on %s. Not maintained: it records the code at that commit, not today's." % (name, sha[:7] if sha != "no-git" else sha, date),
            "Snapshot: %s at %s." % (date, sha))


def printed(*lines):
    return "\n".join([PRINTED_BEGIN, *lines, PRINTED_END])


def row(r):
    return "%s | %s | %s:%d" % (r["kind"], r["name"], r["file"], r["line"])


def named_in_tests(repo, rows, test_files):
    """Split the surface rows of the user-visible kinds into those whose name is in the text of a test file, and those never named."""
    text = "\n".join(read(os.path.join(repo, f)) for f in test_files if os.path.isfile(os.path.join(repo, f)))
    named, never = [], []
    for r in rows:
        if r["kind"] not in NAMED_KINDS:
            continue
        word = r["name"].split()[0] if r["name"].split() else ""
        (named if len(word) >= 3 and word in text else never).append(r)
    return named, never


def read_not_read(work, repo):
    """The paths of not-read.txt (none when the file is absent); one the repo lacks is an error."""
    not_read = [l.strip() for l in read(os.path.join(work, "not-read.txt")).splitlines() if l.strip() and not l.startswith("#")] if os.path.isfile(os.path.join(work, "not-read.txt")) else []
    for p in not_read:
        if not os.path.exists(os.path.join(repo, p)):
            raise AssembleError("not-read.txt: %s is not in the repo" % p)
    return not_read


def sections(work):
    found = {}
    for name in os.listdir(work):
        m = SECTION_FILE.match(name)
        if m:
            found[int(m.group(1))] = name
    if not found or sorted(found) != list(range(3, 3 + len(found))):
        raise AssembleError("%s: need A3.md, then A4.md and on with no gap; found %s" % (work, ", ".join(sorted(found.values())) or "none"))
    out = []
    for n in sorted(found):
        text = read(os.path.join(work, found[n])).strip()
        if not re.match(r"## A%d\b" % n, text):
            raise AssembleError("%s must start with a `## A%d <title>` heading" % (found[n], n))
        out.append(text)
    return out


def build(work, repo, date, need_part1=True):
    secs = sections(work)
    path = os.path.join(work, "surfaces.json")
    if not os.path.isfile(path):
        raise AssembleError("%s has no surfaces.json (surfaces.py <repo> --json)" % work)
    rows = json.loads(read(path))
    points = json.loads(read(os.path.join(work, "points.json"))) if os.path.isfile(os.path.join(work, "points.json")) else []
    test_files = sorted({p["file"] for p in points})
    named, never = named_in_tests(repo, rows, test_files)
    per = {k: sum(1 for r in rows if r["kind"] == k) for k in KINDS}
    scout_present = os.path.isfile(os.path.join(work, "scout.resolved"))
    scout = [l.strip() for l in read(os.path.join(work, "scout.resolved")).splitlines() if l.strip()] if scout_present else []
    scout_weak = [l for l in scout if "| WEAK MATCH " in l]
    scout_found = [l for l in scout if not l.endswith("| NOT FOUND") and l not in scout_weak]
    part1 = ""
    if need_part1:
        if not os.path.isfile(os.path.join(work, "part1.md")):
            raise AssembleError("%s has no part1.md" % work)
        part1 = read(os.path.join(work, "part1.md")).strip()
    not_read = read_not_read(work, repo)
    commit = commit_of(repo)
    sentence, key = snapshot_lines(repo, commit, date)
    header = printed(
        "# %s guide" % os.path.basename(repo.rstrip("/")),
        "",
        sentence,
        "",
        "Repo: %s. Commit: %s. Date: %s. %s" % (os.path.basename(repo.rstrip("/")), commit, date, key),
        "Counts: %d surfaces (%s); %s; %d test cases in %d files; %d of %d named surfaces appear in tests."
        % (len(rows), ", ".join("%s %d" % (k, per[k]) for k in KINDS if per[k]) or "none",
           ("%d scout names found, %d not found and dropped, %d weak matches (only in scripts or tests) dropped" % (len(scout_found), len(scout) - len(scout_found) - len(scout_weak), len(scout_weak)))
           if scout_present else "no scout.resolved in the work folder, so no scout names were read",
           len(points), len(test_files), len(named), len(named) + len(never)),
        "Evidence: code and the repo's own words first; tests where the repo has them (A2).")
    a1 = ["## A1 Surfaces", "", printed(*([row(r) for r in rows] + ["scout | %s" % l for l in scout_found] or ["none found"]))]
    a2 = ["## A2 Evidence", "", printed("tests found: %d cases in %d files" % (len(points), len(test_files)),
                                       "surfaces named in tests: %d of %d (command, flag, route, event and env rows)" % (len(named), len(named) + len(never)),
                                       "never named in tests:", *([row(r) for r in never] or ["none"]))]
    last = ["## A-last Not read", "", printed(*(not_read or ["none"]))]
    parts = [header, "# Part 1: In plain English", part1, "# Part 2: Appendix: technical detail", "\n".join(a1), "\n".join(a2), *secs, "\n".join(last)]
    text = "\n\n".join(p for p in parts if p) + "\n"
    many = multi_sentence_lines(text)
    if many:
        raise AssembleError("; ".join("doc line %d holds %d sentences: write one sentence on each line, then run stamp.py" % m for m in many[:5]) + (" (and %d more lines)" % (len(many) - 5) if len(many) > 5 else ""))
    unstamped, dups = appendix_problems(text, repo)
    if unstamped:
        by_section = {}
        for l in appendix_lines(text, repo):
            if not l["ids"]:
                by_section.setdefault(l["section"], []).append(l["text"])
        raise AssembleError("; ".join("A%s.md has %d lines with no id (first: %s): run stamp.py on it" % (k, len(v), v[0][:50]) for k, v in sorted(by_section.items())))
    if dups:
        raise AssembleError("; ".join("id %s is on two lines (doc lines %d and %d): one line keeps it" % d for d in dups))
    return text


def candidate_files(repo, not_read):
    """{path: is_test} for the tracked files a guide could cite: not binary, not over 800 KB, not empty, not a lockfile, not generated, not a snapshot doc, not under a not-read path."""
    skip = [posixpath.normpath(p) for p in not_read]
    out = {}
    for f in list_files(repo):
        text = read_text(repo, f)
        if not text or not text.strip() or LOCKFILE.search(f) or GENERATED_NAME.search(f) or any(f == p or f.startswith(p + "/") for p in skip):
            continue
        head = text.split("\n", 10)[:10]
        if any(GENERATED_HEAD.search(l) for l in head[:5]) or any(SNAPSHOT_DOC.match(l) for l in head):
            continue
        out[f] = bool(TEST.search(f)) and (not DOC_FILE.search(f) or bool(SAMPLE_DIR.search(f)))
    return out


def cited_text(secs, repo):
    """({file: [(first, last)]} cited by the drafts, their prose with the citation spans taken out)."""
    ranges, prose = {}, []
    for text in secs:
        for _, line, _, _ in doc_lines(text):
            for start, end, cites, _ in reversed(line_items(line, repo)):
                for path, lo, hi in cites:
                    ranges.setdefault(posixpath.normpath(path), []).append((lo, hi))
                if cites:
                    line = line[:start] + " " + line[end:]
            prose.append(TAG.sub("", line))
    return ranges, "\n".join(prose)


def surface_rows(work, rows):
    """[(kind, name, file, line)] of the user-visible surfaces: the named kinds of surfaces.json, then the found scout names; a repeated name at the same line is listed once."""
    found = [(r["kind"], r["name"], r["file"], r["line"]) for r in rows if r["kind"] in NAMED_KINDS]
    scout_path = os.path.join(work, "scout.resolved")
    for l in read(scout_path).splitlines() if os.path.isfile(scout_path) else []:
        m = re.fullmatch(r"(.+?) \| (\S+):(\d+)", l.strip())
        if m:  # a NOT FOUND or WEAK MATCH row does not fit
            found.append(("scout", m.group(1), m.group(2), int(m.group(3))))
    seen, out = set(), []
    for r in found:
        if r[1:] not in seen:
            seen.add(r[1:])
            out.append(r)
    return out


GAP_WORDS_PER_FILE = 10  # the gap writer's Files list: one path a 10 budget words


def rank_files(repo, files, rows):
    """The files of block 1, most surfaces.json rows first, then docs before code, then larger first (bytes), then by path."""
    rows_of = {}
    for r in rows:
        f = posixpath.normpath(r["file"])
        rows_of[f] = rows_of.get(f, 0) + 1

    def key(f):
        full = os.path.join(repo, f)
        size = os.path.getsize(full) if os.path.isfile(full) else 0
        return (-rows_of.get(f, 0), 0 if DOC_FILE.search(f) else 1, -size, f)
    return sorted(files, key=key)


def uncited(work, repo):
    """(files, surfaces, counts): the files no draft cites a line in, ranked by rank_files, and the surfaces no draft covers, as the --uncited text of assemble.py describes."""
    secs = sections(work)
    path = os.path.join(work, "surfaces.json")
    if not os.path.isfile(path):
        raise AssembleError("%s has no surfaces.json (surfaces.py <repo> --json)" % work)
    rows = json.loads(read(path))
    cands = candidate_files(repo, read_not_read(work, repo))
    ranges, prose = cited_text(secs, repo)
    cited = {f for f in cands if f in ranges}
    docs = sorted(f for f, is_test in cands.items() if f not in cited and not is_test and DOC_FILE.search(f))
    code = sorted(f for f, is_test in cands.items() if f not in cited and not is_test and not DOC_FILE.search(f))
    surfaces = [r for r in surface_rows(work, rows) if r[2] in cands and not cands[r[2]]]
    left = []
    for kind, name, f, line in surfaces:
        word = name.split()[0] if name.split() else ""
        named = len(word) >= 3 and re.search(r"(?<![\w-])" + re.escape(word) + r"(?![\w-])", prose)
        if not named and not any(lo <= line <= hi for lo, hi in ranges.get(f, [])):
            left.append("%s | %s | %s:%d" % (kind, name, f, line))
    counts = {"candidate_files": len(cands), "cited_files": len(cited), "uncited_files": len(docs) + len(code), "uncited_doc_files": len(docs), "uncited_code_files": len(code),
              "uncited_test_files": sum(1 for f, is_test in cands.items() if f not in cited and is_test), "surfaces": len(surfaces), "uncited_surfaces": len(left), "draft_sections": len(secs)}
    return rank_files(repo, docs + code, rows), left, counts


def clean(text):
    text = "\n".join(l for l in text.splitlines() if l.strip() not in (PRINTED_BEGIN, PRINTED_END))
    return re.sub(r"[ \t]*" + TAG.pattern, "", text) + "\n"


def clean_path(out):
    """Where the guide without tags goes: next to the guide, GUIDE.md becoming GUIDE.clean.md."""
    return re.sub(r"(\.md)?$", ".clean.md", out, count=1)


def main(argv):
    args, out, flags, date, gap, it = [], None, set(), datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d"), None, iter(argv[1:])
    for a in it:
        if a == "-o":
            out = next(it, None)
        elif a == "--date":
            date = next(it, None)
        elif a == "--gap-budget":
            gap = next(it, "")  # a missing value is "" and is refused below
        elif a in ("--clean", "--index", "--uncited"):
            flags.add(a)
        else:
            args.append(a)
    if len(args) != 2 or not os.path.isdir(args[0]) or not os.path.isdir(args[1]) or (out is not None and not out) or not date or not re.match(r"^\d{4}-\d\d-\d\d$", date):
        print(__doc__.split("\n\n")[0], file=sys.stderr)
        return 2
    if "--uncited" in flags and (len(flags) > 1 or out is not None):
        print("--uncited writes no guide: it takes no -o, --clean or --index", file=sys.stderr)
        return 2
    if gap is not None and ("--uncited" not in flags or not re.fullmatch(r"\d+", gap) or int(gap) < GAP_WORDS_PER_FILE):
        print("--gap-budget N needs --uncited, and N is a whole number of words, 10 or more", file=sys.stderr)
        return 2
    work, repo = args[0], os.path.realpath(args[1])
    if "--uncited" in flags:
        try:
            files, left, counts = uncited(work, repo)
        except AssembleError as e:
            print(e, file=sys.stderr)
            log_run("assemble.py", "assemble-uncited", "refused", reason=str(e))
            return 1
        cap = int(gap) // GAP_WORDS_PER_FILE if gap is not None else None
        shown = files if cap is None else files[:cap]
        if gap is not None:
            print("Cap: kept %d of %d files (gap budget %s)" % (len(shown), len(files), gap), file=sys.stderr)
        lines = shown + ([""] + left if left else [])
        if lines:
            print("\n".join(lines))
        log_run("assemble.py", "assemble-uncited", "ok", **counts, block1_files=files, block1_count=len(files), cap=cap, capped=len(shown) < len(files))
        return 0
    action = "assemble-index" if "--index" in flags else "assemble"
    try:
        text = build(work, repo, date, need_part1="--index" not in flags)
    except AssembleError as e:
        print(e, file=sys.stderr)
        log_run("assemble.py", action, "refused", reason=str(e))
        return 1
    if "--index" in flags:
        index = appendix_index(text, repo)
        for tag, (_, sentence, _) in index.items():
            print("%s | %s" % (tag, sentence))
        log_run("assemble.py", action, "ok", appendix_lines=len(index))
        return 0
    out = out or os.path.join(work, "GUIDE.md")
    with open(out, "w", encoding="utf-8") as f:
        f.write(text)
    print("wrote %s" % out)
    if "--clean" in flags:
        with open(clean_path(out), "w", encoding="utf-8") as f:
            f.write(clean(text))
        print("wrote %s" % clean_path(out))
    log_run("assemble.py", action, "ok", guide_lines=text.count("\n"), clean="--clean" in flags)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
