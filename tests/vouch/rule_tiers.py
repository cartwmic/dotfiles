#!/usr/bin/env python3
"""Inverted-pyramid tier labels on the standing rules: the labels, the checker, the rekey tool and the lag report.

Every rule in the seat playbooks (dot_local/share/agent-harness/seats/*.md), in the canonical instructions (canonical/instructions/AGENTS.md and
profile-personal.md) and in the on-demand Main inbox skill (canonical/skills/main-inbox/SKILL.md, whose YAML frontmatter is not a rule) carries two tiers: `actual`, the layer that refuses a breach today, and `should_be`, the layer it ought to be at. Tiers are the pyramid in AGENTS.md:
1 codebase (API design, architecture), 2 static analysis (lints, types, tests, CI), 3 verification (a runtime hook, formal checks, System One), 4 prose (rules,
skills, AGENTS.md; a model reading it), 5 human review. A lower number is a stronger layer. `actual` is what refuses today, not what was meant to: a rule that only a model
reads is 4 however firmly it is worded. A rule tagged 1-3 names its enforcer, `path:line` in this repo, and the check fails when the path or line is not there. The gap
(`actual` worse than `should_be`) is the lag; `max_lag` in the sidecar is the number the check holds it under, and it is lowered by hand when rules improve.

What a unit is (one parser, `units()`, for every file): a block of text between blank lines or headings is split into
  - its intro lines (a paragraph, or the lines before a list), one unit;
  - each top-level list item (`- `, `1. `) with its indented continuation lines, one unit each;
  - each data row of a table, one unit each (the header and the separator row are not rules).
The `**Model:**` line and the Role paragraph of a seat are paragraphs, so they are units like any other.

Principles (dot_local/share/agent-harness/design-principles.md) are the one exception to `units()`: one unit per `## ` section, from its heading to the line before the next heading
(`section_units`). The text above the first heading is not a unit. The ids are DP-01 (section 1) ... DP-16 (section 16) and DP-ENF (the closing Enforcement section); the code
reads the numbers from the headings and holds no count. Each principle carries `actual`, `should_be` and an `enforcer` by these rules: tiers 1-3 a `path:line` that exists;
tier 4 null, or exactly `review:change-record principles row N (merge-gate.ts)` for the section's own number N (the Enforcement section is null); tier 5 null, or `human:<step>`
where the step is a `path:line` that exists or a playbook rule id. Every principle needs a one-line reason in the sidecar's notes (a REJUSTIFY: note, written by a rekey, is not a
reason). Principle lag is counted apart from the playbook's lag: `max_principle_lag` caps it, and `max_lag` is unchanged by principles.

Where the label lives: only in the sidecar `seats/rule-tiers.json`. Each rule is keyed by its file and the unit's whitespace-normalised full-text sha256. No rule file
carries a tag; a `[tier:` anywhere in one fails the check. Editing a rule's text changes its hash, so the entry is orphaned and the unit unlabelled: the check fails
until the label is moved with `rekey` (which shows the proposed pair and writes only when confirmed) or by hand.

The check fails on: an unlabelled unit; an orphan sidecar entry; a `[tier:` tag in a rule file; a sidecar key not in the whitelist (or a missing one, or a wrong type); a `paved_road` that is not a nonblank string (it is documentation only, never run); a `judge` that is not an object of exactly nonblank question and evidence strings (documentation only, never run);
a duplicate or malformed id; a tier outside 1-5; `should_be` worse than `actual`; a tier 1-3 with no enforcer, or an enforcer whose path or line is not there; a note
for an id nobody has; a required audit id (R16, L22, L23) missing from the unit that holds its phrase; and a lag above `max_lag`.

    python3 tests/vouch/rule_tiers.py check                  exit 1 and the problems when the check fails
    python3 tests/vouch/rule_tiers.py report [--log]         the matrix of actual by should_be, the lag and each lagging rule; every run appends one JSON line (--log is accepted and changes nothing)
    python3 tests/vouch/rule_tiers.py rekey                  preview: shows each proposed pair and writes nothing (exit 1 when pairs are pending)
    python3 tests/vouch/rule_tiers.py rekey --yes            confirm and write every proposed pair
    python3 tests/vouch/rule_tiers.py rekey --pair ID ...    confirm and write only the pairs for those ids
    python3 tests/vouch/rule_tiers.py check-trailer BASE HEAD  a commit that re-keys a label must say `Rekey: auto` or `Rekey: manual` (PR side); the
                                                              count of such commits on BASE since the labels moved into git is printed (advisory)

Exit codes: check and rekey: 0 when clean or written, 1 when a problem or a pending pair remains, 2 for bad arguments or an I/O error.
check-trailer: 0 when every re-key says why, 1 when one does not (refused), 2 for bad arguments or a git error.
report: 0 when it prints, 2 for bad arguments or a sidecar or playbook that cannot be read.
Log: log_path() (RULE_TIERS_LOG, else $XDG_STATE_HOME/agent-harness/rule-tiers.jsonl, else ~/.local/state/agent-harness/rule-tiers.jsonl), one JSON line per
`check`, `report`, `rekey` and `check-trailer` run, and one per bad command line (an unknown or missing subcommand is event `usage`). Each line has ts,
outcome and the ids; a check line also counts the problems of each rule that fired (tier-tag, sidecar, row, citation) and keeps their first strings. A log write
that fails never changes the exit code. In CI, check-trailer also appends the record to $GITHUB_STEP_SUMMARY.
"""
import hashlib
import json
import os
import re
import sys
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BASE = "dot_local/share/agent-harness"
SIDECAR = "seats/rule-tiers.json"
PLAYBOOK_FILES = ("seats/builder.md", "seats/computer.md", "seats/coordinator.md", "seats/lead.md", "seats/planner.md", "seats/reviewer.md", "seats/scout.md",
                  "canonical/instructions/profile-personal.md")
PRINCIPLES_FILE = "design-principles.md"
RULE_FILES = PLAYBOOK_FILES + ("canonical/instructions/AGENTS.md", "canonical/skills/main-inbox/SKILL.md", PRINCIPLES_FILE)
NO_TAG_FILES = RULE_FILES + ("canonical/instructions/profile-work.md",)
SIDECAR_PATH = BASE + "/" + SIDECAR
RULE_PATHS = [BASE + "/" + name for name in RULE_FILES] + [SIDECAR_PATH]  # the window's pathspec: the labelled files and the sidecar
sys.path.insert(0, str(REPO / "scripts"))
import commit_range  # noqa: E402  the git helper the other commit-range checks use (scripts/commit_range.py)
REQUIRED_AUDITS = {"R16": ("**Model:** `seat-models get scout`",), "L22": ("harness's question tool",), "L23": ("about 120 words",)}
TIERS = (1, 2, 3, 4, 5)
KINDS = ("paragraph", "item", "table-row", "section")
TOP_KEYS = {"version", "definition", "max_lag", "max_principle_lag", "notes", "rules"}
SECTION = re.compile(r"## (?:([0-9]+)\. )?(.+)")
REVIEW_ROW = "review:change-record principles row %d (merge-gate.ts)"
ENTRY_KEYS = {"id", "file", "kind", "text_sha256", "actual", "should_be", "enforcer", "audit_id"}
OPTIONAL_ENTRY_KEYS = {"paved_road", "judge"}  # documentation only, never run: paved_road is a rule's supported command (a nonblank string); judge is its outside-proof question and evidence
JUDGE_KEYS = ("question", "evidence")  # an inert judge description, plain text, never run
ID = re.compile(r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+")
SHA = re.compile(r"[0-9a-f]{64}")
ITEM = re.compile(r"^(?:- |\d+\. )")
ENFORCER = re.compile(r"([^\s:]+):([0-9]+)")


class Unit:
    def __init__(self, file, kind, text, line, last):
        self.file, self.kind, self.text, self.line, self.last = file, kind, text, line, last  # line: 1-based first line; last: 0-based index of the last line

    @property
    def sha(self):
        return hashlib.sha256(" ".join(self.text.split()).encode("utf-8")).hexdigest()

    def label(self):
        return "%s:%d %r" % (self.file, self.line, " ".join(self.text.split())[:60])


def units(file, text):
    """Every rule unit of one file's text (see the module docstring). A leading YAML frontmatter block (`---` ... `---`) is not a rule and is skipped."""
    lines = text.split("\n")
    out, i = [], 0
    if lines[0] == "---":
        close = next((k for k in range(1, len(lines)) if lines[k] == "---"), None)
        if close is not None:
            i = close + 1
    while i < len(lines):
        line = lines[i]
        if not line.strip() or line.startswith("#"):
            i += 1
            continue
        j = i
        while j < len(lines) and lines[j].strip() and not lines[j].startswith("#"):
            j += 1
        block = lines[i:j]
        if block[0].lstrip().startswith("|"):
            for k, row in enumerate(block):
                cells = [c.strip() for c in row.strip().strip("|").split("|")]
                if k == 0 or all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                    continue  # the header and the separator
                out.append(Unit(file, "table-row", row, i + k + 1, i + k))
        else:
            k = 0
            while k < len(block):
                start = k
                if ITEM.match(block[k]):
                    k += 1
                    while k < len(block) and not ITEM.match(block[k]) and block[k][:1] in (" ", "\t"):
                        k += 1
                    kind = "item"
                else:
                    while k < len(block) and not ITEM.match(block[k]):
                        k += 1
                    kind = "paragraph"
                out.append(Unit(file, kind, "\n".join(block[start:k]), i + start + 1, i + k - 1))
        i = j
    return out


def section_units(file, text):
    """One unit per `## ` section of the principles file: from its heading line to the line before the next `## ` heading, with trailing blank lines
    trimmed. The text above the first heading is not a unit."""
    lines = text.split("\n")
    starts = [k for k, line in enumerate(lines) if line.startswith("## ")]
    out = []
    for n, start in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else len(lines)
        last = end - 1
        while last > start and not lines[last].strip():
            last -= 1
        out.append(Unit(file, "section", "\n".join(lines[start:last + 1]), start + 1, last))
    return out


def parse(file, text):
    """The rule units of one file: sections for the principles, `units()` for every other file."""
    return section_units(file, text) if file == PRINCIPLES_FILE else units(file, text)


def section_heading(text):
    """(number, name) of a principles section from its heading line: `## 4. YAGNI and KISS` is (4, "YAGNI and KISS"); the Enforcement section is (None, its heading)."""
    match = SECTION.match(text.split("\n")[0])
    return (int(match.group(1)) if match.group(1) else None), match.group(2).strip()


def load(repo):
    base = Path(repo) / BASE
    found = {name: parse(name, (base / name).read_text(encoding="utf-8")) for name in RULE_FILES}
    sidecar = json.loads((base / SIDECAR).read_text(encoding="utf-8"))
    return found, sidecar


def schema_problems(sidecar):
    """The sidecar's keys: a whitelist at each level, so a stray or misspelt key fails (a typo such as `should` for `should_be` is caught here)."""
    problems = []
    if set(sidecar) - TOP_KEYS:
        problems.append("%s: unknown top-level key(s) %s" % (SIDECAR, ", ".join(sorted(set(sidecar) - TOP_KEYS))))
    if TOP_KEYS - set(sidecar):
        problems.append("%s: missing top-level key(s) %s" % (SIDECAR, ", ".join(sorted(TOP_KEYS - set(sidecar)))))
    cap = sidecar.get("max_principle_lag")
    if "max_principle_lag" in sidecar and (not isinstance(cap, int) or isinstance(cap, bool) or cap < 0):
        problems.append("%s: max_principle_lag must be a whole number 0 or more (got %r)" % (SIDECAR, cap))
    for entry in sidecar.get("rules", []):
        name = entry.get("id", "?")
        if set(entry) - ENTRY_KEYS - OPTIONAL_ENTRY_KEYS:
            problems.append("sidecar rule %s: unknown key(s) %s" % (name, ", ".join(sorted(set(entry) - ENTRY_KEYS - OPTIONAL_ENTRY_KEYS))))
        if ENTRY_KEYS - set(entry):
            problems.append("sidecar rule %s: missing key(s) %s" % (name, ", ".join(sorted(ENTRY_KEYS - set(entry)))))
        for key in ("actual", "should_be"):
            value = entry.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value not in TIERS:
                problems.append("sidecar rule %s: %s must be an integer 1-5 (got %r)" % (name, key, value))
        if entry.get("kind") not in KINDS:
            problems.append("sidecar rule %s: kind must be one of %s (got %r)" % (name, ", ".join(KINDS), entry.get("kind")))
        if not isinstance(entry.get("text_sha256"), str) or not SHA.fullmatch(entry.get("text_sha256", "")):
            problems.append("sidecar rule %s: text_sha256 must be 64 lowercase hex digits" % name)
        for key in ("enforcer", "audit_id"):
            if entry.get(key) is not None and not isinstance(entry.get(key), str):
                problems.append("sidecar rule %s: %s must be null or a string" % (name, key))
        if "paved_road" in entry and (not isinstance(entry["paved_road"], str) or not entry["paved_road"].strip()):
            problems.append("sidecar rule %s: paved_road must be a nonblank string (got %r)" % (name, entry["paved_road"]))
        if "judge" in entry:
            judge = entry["judge"]
            if not isinstance(judge, dict):
                problems.append("sidecar rule %s: judge must be an object with keys %s (got %r)" % (name, ", ".join(sorted(JUDGE_KEYS)), judge))
            else:
                if set(JUDGE_KEYS) - set(judge):
                    problems.append("sidecar rule %s: judge missing key(s) %s" % (name, ", ".join(sorted(set(JUDGE_KEYS) - set(judge)))))
                if set(judge) - set(JUDGE_KEYS):
                    problems.append("sidecar rule %s: judge has unknown key(s) %s" % (name, ", ".join(sorted(set(judge) - set(JUDGE_KEYS)))))
                for key in JUDGE_KEYS:
                    if key in judge and (not isinstance(judge[key], str) or not judge[key].strip()):
                        problems.append("sidecar rule %s: judge.%s must be a nonblank string (got %r)" % (name, key, judge[key]))
    return problems


def records(repo):
    """([row per unit: id, file, label, actual, should, enforcer, audit, text], [problems], sidecar)."""
    parsed, sidecar = load(repo)
    problems = schema_problems(sidecar)
    entries = {}
    for entry in sidecar.get("rules", []):
        key = (entry.get("file"), entry.get("text_sha256"))
        if key in entries:
            problems.append("sidecar has two entries for the same text in %s (%s and %s)" % (key[0], entries[key].get("id"), entry.get("id")))
        entries[key] = entry
    used, rows, unlabelled = set(), [], {}
    for name, file_units in parsed.items():
        for unit in file_units:
            entry = entries.get((name, unit.sha))
            if entry is None:
                unlabelled.setdefault(name, []).append(unit)
                continue
            used.add((name, unit.sha))
            number, section = section_heading(unit.text) if name == PRINCIPLES_FILE else (None, None)
            rows.append(dict(id=entry.get("id"), file=name, label=unit.label(), actual=entry.get("actual"), should=entry.get("should_be"),
                             enforcer=entry.get("enforcer"), audit=entry.get("audit_id"), text=unit.text, number=number, section=section))
    orphans = {}
    for key, entry in entries.items():
        if key not in used:
            orphans.setdefault(key[0], []).append(entry)
            problems.append("sidecar rule %s is orphaned: no unit in %s has that text any more (it was edited or removed)" % (entry.get("id"), key[0]))
    for name, file_units in unlabelled.items():
        for unit in file_units:
            problems.append("%s: no label (add a rule with text_sha256 %s to %s)" % (unit.label(), unit.sha, SIDECAR))
        for entry in orphans.get(name, []):
            problems.append("  pairing: orphan %s in %s (actual=%s should_be=%s enforcer=%s audit_id=%s): run `python3 tests/vouch/rule_tiers.py rekey` to pair it, or edit %s by hand"
                            % (entry.get("id"), name, entry.get("actual"), entry.get("should_be"), entry.get("enforcer"), entry.get("audit_id"), SIDECAR))
    return rows, problems, sidecar


def tag_problems(repo):
    """A `[tier:` anywhere in a rule file, heading or body. The labels live in the sidecar only."""
    problems = []
    for name in NO_TAG_FILES:
        text = (Path(repo) / BASE / name).read_text(encoding="utf-8")
        for number, line in enumerate(text.split("\n"), 1):
            if "[tier:" in line:
                problems.append("%s:%d: a [tier: ...] tag in a rule file; the labels are in %s, not in the text" % (name, number, SIDECAR))
    return problems


CITED_ID = re.compile(r"\b(?:P-\d{2,}|A-\d{2,}|T-(?:SEATS|BAR)-\d{2,}|S-(?:BUILDER|COMPUTER|COORDINATOR|LEAD|PLANNER|REVIEWER|SCOUT)-\d{2,})\b")
SCAN_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache", "gold"}
SCAN_SKIP_PREFIXES = ("tests/auditing-obligations/fixtures/", "dot_local/share/terminal-review-recording/assets/")
SCAN_SKIP_FILES = ("tests/vouch/test_seat_rules.py",)  # the checker's own fault suite: it cites synthetic ids on purpose
SCAN_SKIP_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".zip", ".gz", ".mp4", ".woff", ".woff2", ".ttf", ".ico", ".pyc", ".db", ".sqlite", ".bin")


def citation_problems(repo, sidecar):
    """Every rule id cited anywhere in the repo (a rule's id is a handle others write down) must be an id in the sidecar. A reword that drops or renames a rule fails here."""
    ids = {e.get("id") for e in sidecar.get("rules", [])}
    problems = []
    for root, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in SCAN_SKIP_DIRS]
        for name in files:
            path = Path(root) / name
            rel = path.relative_to(repo).as_posix()
            if rel in SCAN_SKIP_FILES or rel.startswith(SCAN_SKIP_PREFIXES) or name.endswith(SCAN_SKIP_SUFFIXES):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for number, line in enumerate(text.split("\n"), 1):
                for cited in CITED_ID.findall(line):
                    if cited not in ids:
                        problems.append("%s:%d cites %s, which no rule has (a rule id must be an id in %s)" % (rel, number, cited, SIDECAR))
    return problems


def principle_problems(repo, row, playbook_ids, notes):
    """A principle's owning check (tier 1-3: a path:line; tier 4: null or its own change-record row; tier 5: null or human:<step>) and its one-line reason."""
    name, tier, value = row["label"], row["actual"], row["enforcer"]
    out = []
    if not str(row["id"]).startswith("DP-"):
        out.append("%s: a principle's id must start with DP- (got %r)" % (name, row["id"]))
    note = notes.get(row["id"])
    if not isinstance(note, str) or not note.strip() or note.strip().startswith("REJUSTIFY:"):
        out.append("%s: no reason in notes for %s (one line on why this tier; a REJUSTIFY: note is a rekey still waiting for a reason)" % (name, row["id"]))
    if tier <= 3:
        where = ENFORCER.fullmatch(value or "")
        if not where:
            out.append("%s: actual=%d needs an enforcer path:line in %s (a principle at tier 1-3 cites the check that refuses it)" % (name, tier, SIDECAR))
        elif not (Path(repo) / where.group(1)).is_file():
            out.append("%s: enforcer %s: no such file" % (name, value))
        elif not 1 <= int(where.group(2)) <= len((Path(repo) / where.group(1)).read_text(encoding="utf-8", errors="replace").split("\n")):
            out.append("%s: enforcer %s: the file has no such line" % (name, value))
    elif tier == 4:
        want = REVIEW_ROW % row["number"] if row["number"] is not None else None
        if value is not None and value != want:
            out.append("%s: a tier 4 principle's enforcer is null or %s (got %r)" % (name, want or "null, because the Enforcement section has no row", value))
    else:
        step = value[len("human:"):] if isinstance(value, str) and value.startswith("human:") else None
        if value is not None and step is None:
            out.append("%s: a tier 5 principle's enforcer is null or human:<step> (got %r)" % (name, value))
        elif step is not None and step not in playbook_ids:
            where = ENFORCER.fullmatch(step)
            if not where:
                out.append("%s: enforcer %s: human: names a playbook rule id or a path:line (got %r)" % (name, value, step))
            elif not (Path(repo) / where.group(1)).is_file():
                out.append("%s: enforcer %s: no such file" % (name, value))
            elif not 1 <= int(where.group(2)) <= len((Path(repo) / where.group(1)).read_text(encoding="utf-8", errors="replace").split("\n")):
                out.append("%s: enforcer %s: the file has no such line" % (name, value))
    return out


def check_rows(repo, rows, sidecar):
    problems, seen = [], Counter()
    playbook_ids = {r["id"] for r in rows if r["file"] != PRINCIPLES_FILE}  # before the loop: a human: step may name any of these
    for row in rows:
        name = row["label"]
        seen[row["id"]] += 1
        if not isinstance(row["id"], str) or not ID.fullmatch(row["id"]):
            problems.append("%s: id %r must look like S-LEAD-02" % (name, row["id"]))
        if row["actual"] not in TIERS or row["should"] not in TIERS:
            problems.append("%s: tiers must be 1-5 (actual=%r should=%r)" % (name, row["actual"], row["should"]))
            continue
        if row["should"] > row["actual"]:
            problems.append("%s: the target (should=%d) is worse than today (actual=%d)" % (name, row["should"], row["actual"]))
        if row["file"] == PRINCIPLES_FILE:
            problems += principle_problems(repo, row, playbook_ids, sidecar.get("notes", {}))
        elif row["actual"] <= 3:
            where = ENFORCER.fullmatch(row["enforcer"] or "")
            path = Path(repo) / where.group(1) if where else None
            if not where:
                problems.append("%s: actual=%d needs an enforcer (enforcer: path:line in %s; a rule nothing refuses is tier 4)" % (name, row["actual"], SIDECAR))
            elif not path.is_file():
                problems.append("%s: enforcer %s: no such file" % (name, row["enforcer"]))
            elif not 1 <= int(where.group(2)) <= len(path.read_text(encoding="utf-8", errors="replace").split("\n")):
                problems.append("%s: enforcer %s: the file has no such line" % (name, row["enforcer"]))
    problems += ["id %s is used %d times" % (i, n) for i, n in seen.items() if n > 1]
    ids = set(seen)
    problems += ["a note names %s, which no rule has" % i for i in sorted(set(sidecar.get("notes", {})) - ids)]
    for audit, phrases in REQUIRED_AUDITS.items():
        for phrase in phrases:
            hits = [r for r in rows if phrase in r["text"] and r["file"] != PRINCIPLES_FILE]  # a principle never carries an audit id
            if not hits:
                problems.append("audit %s: no unit holds %r any more (move the label with the text)" % (audit, phrase))
            for r in hits:
                if r["audit"] != audit:
                    problems.append("%s: holds %r, so it needs audit_id=%s in %s" % (r["label"], phrase, audit, SIDECAR))
    lag = lagging([r for r in rows if r["file"] != PRINCIPLES_FILE])
    if len(lag) > sidecar.get("max_lag", 0):
        problems.append("lag is %d, above max_lag %d in %s: a rule's target moved away from its tier (or a new rule starts below its target)" % (len(lag), sidecar.get("max_lag", 0), SIDECAR))
    cap = sidecar.get("max_principle_lag")
    principle_lag = lagging([r for r in rows if r["file"] == PRINCIPLES_FILE])
    if isinstance(cap, int) and not isinstance(cap, bool) and len(principle_lag) > cap:
        problems.append("principle lag is %d, above max_principle_lag %d in %s: a principle's should_be moved away from its tier, or a new principle starts below its target" % (len(principle_lag), cap, SIDECAR))
    return problems


def lagging(rows):
    return [r for r in rows if r["actual"] in TIERS and r["should"] in TIERS and r["actual"] > r["should"]]


CHECK_GROUPS = ("tier-tag", "sidecar", "row", "citation")


def check_groups(repo=REPO):
    """The problems in four groups, in the order check() prints them: a [tier: tag in a rule file; a sidecar or pairing problem; a row problem (tiers,
    enforcers, notes, required audits, lag); a broken id citation. The group tells the log which refusal rule fired."""
    rows, problems, sidecar = records(repo)
    return {"tier-tag": tag_problems(repo), "sidecar": problems, "row": check_rows(repo, rows, sidecar), "citation": citation_problems(repo, sidecar)}


def flat(groups):
    return [problem for group in CHECK_GROUPS for problem in groups[group]]


def check(repo=REPO):
    """The list of problems (empty when the labels are whole). Writes nothing."""
    return flat(check_groups(repo))


def matrix(rows):
    count = Counter((r["actual"], r["should"]) for r in rows)
    return {"%d>%d" % k: v for k, v in sorted(count.items())}


def log_path():
    if os.environ.get("RULE_TIERS_LOG"):
        return Path(os.environ["RULE_TIERS_LOG"])
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state / "agent-harness/rule-tiers.jsonl"


def append_log(record):
    """One JSON line. A write that fails never changes the verdict or the exit code."""
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps(record) + "\n")
    except OSError:
        pass


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


REPORT_FIELDS = ("total", "lag", "matrix", "tags_in_files", "playbook_bytes", "principle_lag")


def tier_counts(rows, key):
    count = Counter(r[key] for r in rows if r[key] in TIERS)
    return ", ".join("%d x%d" % (tier, count[tier]) for tier in TIERS if count[tier]) or "none"


def report_text(rows, sidecar):
    playbook = [r for r in rows if r["file"] != PRINCIPLES_FILE]
    principles = [r for r in rows if r["file"] == PRINCIPLES_FILE]
    lag = lagging(playbook)
    lines = ["rules: %d   lag (actual worse than should_be): %d   max_lag: %s" % (len(playbook), len(lag), sidecar.get("max_lag"))]
    lines.append("actual>should_be: " + ", ".join("%s x%d" % kv for kv in matrix(playbook).items()))
    lines += ["  lag  %s  actual=%d should=%d  %s" % (r["id"], r["actual"], r["should"], r["label"]) for r in lag]
    if lag and len(lag) < sidecar.get("max_lag", 0):
        lines.append("lag is below max_lag: lower max_lag in %s to %d" % (SIDECAR, len(lag)))
    principle_lag = lagging(principles)
    cap = sidecar.get("max_principle_lag")
    lines += ["", "principles: %d   lag: %d   max_principle_lag: %s" % (len(principles), len(principle_lag), cap)]
    lines.append("principles actual tiers: %s   should_be tiers: %s" % (tier_counts(principles, "actual"), tier_counts(principles, "should")))
    for r in principles:
        label = "§%d %s" % (r["number"], r["section"]) if r["number"] is not None else r["section"]
        lines.append("  %s  actual=%d should=%d  check=%s%s" % (label, r["actual"], r["should"], r["enforcer"] or "none", " LAG" if r in principle_lag else ""))
    unchecked = [("§%d" % r["number"]) if r["number"] is not None else r["section"] for r in principles if r["enforcer"] is None]
    lines.append("Principles: lag %d of cap %s; unchecked: %s" % (len(principle_lag), cap, ", ".join(unchecked) or "none"))
    if isinstance(cap, int) and not isinstance(cap, bool) and len(principle_lag) < cap:
        lines.append("principle lag is below max_principle_lag: lower max_principle_lag in %s to %d" % (SIDECAR, len(principle_lag)))
    return "\n".join(lines)


def report(repo=REPO):
    """The report as text. Writes nothing: the command is run_report(), which logs every run."""
    rows, _, sidecar = records(repo)
    return report_text(rows, sidecar)


def run_report(repo=REPO):
    """`report` as the command runs it: the text and one log line on every run, with the same fields whether it succeeds or not. A sidecar or
    playbook that cannot be read is exit 2 and a logged error, not a traceback."""
    started = time.monotonic()
    record = new_record("report", **dict.fromkeys(REPORT_FIELDS))
    try:
        rows, _, sidecar = records(repo)
        base = Path(repo) / BASE
        tags = sum((base / name).read_text(encoding="utf-8").count("[tier:") for name in NO_TAG_FILES)
        playbook = sum(len((base / name).read_bytes()) for name in PLAYBOOK_FILES)
    except (OSError, ValueError) as error:
        return finish(record, started, "error", 2, error=str(error))
    playbook_rows = [r for r in rows if r["file"] != PRINCIPLES_FILE]
    principle_rows = [r for r in rows if r["file"] == PRINCIPLES_FILE]
    record.update(total=len(playbook_rows), lag=len(lagging(playbook_rows)), matrix=matrix(playbook_rows), tags_in_files=tags, playbook_bytes=playbook,
                  principle_lag=len(lagging(principle_rows)))
    return finish(record, started, "ok", 0, text=report_text(rows, sidecar))


def rekey_candidates(repo):
    """(sidecar, [(orphan entry, unlabelled unit)] 1:1 pairs, [(file, orphans, unlabelled)] ambiguous files). A file with no mismatch is not listed."""
    parsed, sidecar = load(repo)
    entries = sidecar.get("rules", [])
    keys = {(e.get("file"), e.get("text_sha256")) for e in entries}
    pairs, ambiguous = [], []
    for name in RULE_FILES:
        file_units = parsed[name]
        unit_keys = {(name, u.sha) for u in file_units}
        orphans = [e for e in entries if e.get("file") == name and (name, e.get("text_sha256")) not in unit_keys]
        unlabelled = [u for u in file_units if (name, u.sha) not in keys]
        if not orphans and not unlabelled:
            continue
        if len(orphans) == 1 and len(unlabelled) == 1:
            pairs.append((orphans[0], unlabelled[0]))
        else:
            ambiguous.append((name, orphans, unlabelled))
    return sidecar, pairs, ambiguous


def rejustify(sidecar, rule_id):
    """A rekeyed principle's reason is out of date: its note says REJUSTIFY: and the old reason, so the check fails until someone writes a new one. A note already
    marked REJUSTIFY: is left alone (one prefix only)."""
    notes = sidecar.setdefault("notes", {})
    old = notes.get(rule_id)
    if isinstance(old, str) and old.strip().startswith("REJUSTIFY:"):
        return
    reason = old.strip() if isinstance(old, str) and old.strip() else "(no reason)"
    notes[rule_id] = "REJUSTIFY: " + reason


def write_sidecar(repo, sidecar):
    path = Path(repo) / BASE / SIDECAR
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(sidecar, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def rekey(repo=REPO, yes=False, pair_ids=()):
    """Move a label to its rule's new text, only when confirmed. Returns (exit code, text). Writes nothing unless --yes or --pair names the pair."""
    started = time.monotonic()
    mode = "pair" if pair_ids else ("yes" if yes else "preview")
    record = new_record("rekey", mode=mode, requested_ids=list(pair_ids))
    try:
        sidecar, pairs, ambiguous = rekey_candidates(repo)
    except (OSError, ValueError) as error:
        return finish(record, started, "error", 2, error=str(error))
    candidate_ids = {orphan.get("id") for orphan, _ in pairs}
    unknown = [i for i in pair_ids if i not in candidate_ids]
    if unknown:
        return finish(record, started, "error", 2, error="not a pending 1:1 pair: %s (run `rekey` with no flag to list the pairs)" % ", ".join(unknown))
    lines, proposed = [], []
    for orphan, unit in pairs:
        proposed.append({"file": orphan.get("file"), "id": orphan.get("id"), "old_sha": orphan.get("text_sha256"), "new_sha": unit.sha, "line": unit.line})
        lines.append("pair %s in %s (actual=%s should_be=%s enforcer=%s audit_id=%s)\n  old %s\n  new line %d: %r\n  new %s"
                     % (orphan.get("id"), orphan.get("file"), orphan.get("actual"), orphan.get("should_be"), orphan.get("enforcer"), orphan.get("audit_id"),
                        orphan.get("text_sha256")[:12], unit.line, " ".join(unit.text.split())[:70], unit.sha[:12]))
    for name, orphans, unlabelled in ambiguous:
        lines.append("ambiguous %s: %d orphan(s) and %d unlabelled unit(s); edit %s by hand" % (name, len(orphans), len(unlabelled), SIDECAR))
    record["proposed"] = proposed
    record["ambiguous"] = [name for name, _, _ in ambiguous]
    if not pairs and not ambiguous:
        return finish(record, started, "noop", 0, text="rekey: every label is in step with its rule text; nothing to do")
    selected = pairs if yes else [p for p in pairs if p[0].get("id") in pair_ids]
    if selected:
        rekeyed = []
        for orphan, unit in selected:
            rekeyed.append({"file": orphan.get("file"), "id": orphan.get("id"), "old_sha": orphan.get("text_sha256"), "new_sha": unit.sha})
            orphan["text_sha256"], orphan["kind"] = unit.sha, unit.kind
            if orphan.get("file") == PRINCIPLES_FILE:
                rejustify(sidecar, orphan.get("id"))
        try:
            write_sidecar(repo, sidecar)
        except OSError as error:
            return finish(record, started, "error", 2, error="writing %s failed: %s" % (SIDECAR, error))
        record["rekeyed"] = rekeyed
        record["auto"] = len(rekeyed)
        record["manual"] = len(ambiguous)
        pending = len(pairs) - len(selected) + len(ambiguous)
        text = "\n\n".join(lines) + "\n\nrekeyed %d label(s) in %s; add the trailer `Rekey: auto` to the commit message" % (len(rekeyed), SIDECAR)
        if pending:
            return finish(record, started, "manual-needed", 1, text=text + "\n%d item(s) still pending" % pending)
        return finish(record, started, "ok", 0, text=text)
    record["auto"], record["manual"] = 0, len(ambiguous)
    if ambiguous:
        return finish(record, started, "manual-needed", 1, text="\n\n".join(lines) + "\n\nnothing written: edit %s by hand for the ambiguous file(s)" % SIDECAR)
    return finish(record, started, "preview", 1, text="\n\n".join(lines) + "\n\nnothing written. Confirm with `rekey --yes` (all pairs) or `rekey --pair <id>` (only those ids).")


def new_record(event, **fields):
    record = {"ts": now(), "action_id": event + "-" + uuid.uuid4().hex[:12], "event": event}
    record.update(fields)
    return record


def finish(record, started, outcome, code, text="", error=None):
    """Stamp the record, append it to the log (and to the CI step summary for check-trailer), and return (exit code, text to print)."""
    record.update(duration_ms=int((time.monotonic() - started) * 1000), outcome=outcome, exit_code=code, error=error)
    if record["event"] == "rekey":
        for key, default in (("rekeyed", []), ("proposed", []), ("ambiguous", []), ("auto", 0), ("manual", 0)):
            record.setdefault(key, default)
    append_log(record)
    if record["event"] == "check-trailer":
        summarise(record)
    return code, (text or ("%s error: %s" % (record["event"], error)))


def usage_error(event, message, error=None, **fields):
    """A bad command line is a logged error too (design principle 14): the record says what was passed, and the exit code is 2. `error` is the short
    reason kept in the record; the message (what the user reads) defaults to it."""
    return finish(new_record(event, **fields), time.monotonic(), "error", 2, text=message, error=error or message)


def run_check(repo=REPO):
    """`check` as the command runs it: the verdict and one log line. The line counts the problems of each rule that fired and keeps the first 20
    strings of each, so a citation problem is not hidden behind a pile of labels. A sidecar that cannot be read is an error (exit 2), not a traceback."""
    started = time.monotonic()
    record = new_record("check")
    try:
        groups = check_groups(repo)
    except (OSError, ValueError) as error:
        return finish(record, started, "error", 2, error=str(error))
    counts = {group: len(groups[group]) for group in CHECK_GROUPS}
    record.update(problem_count=sum(counts.values()), problem_groups=counts, problems={g: groups[g][:20] for g in CHECK_GROUPS if groups[g]})
    if record["problem_count"]:
        return finish(record, started, "refused", 1, text="\n".join(flat(groups)))
    return finish(record, started, "ok", 0, text="rule-tiers: every rule is labelled")


def summarise(record):
    """The CI job summary gets the record as a fenced block. A write that fails never changes the verdict."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("### rule-tiers check-trailer\n\n```json\n%s\n```\n\n" % json.dumps(record, indent=1))
    except OSError:
        pass


TRAILER_LINE = re.compile(r"(?mi)^Rekey:[ \t]*(auto|manual)[ \t]*$")


def sidecar_at(rev, cwd=None):
    """The sidecar's rules at a commit, or None when that commit has no sidecar (no parent, or the file was not there yet)."""
    try:
        text = commit_range.git("show", "%s:%s" % (rev, SIDECAR_PATH), cwd=cwd)
    except RuntimeError:
        return None
    return json.loads(text).get("rules", [])


def moved_ids(before, after):
    """The ids present on both sides whose text_sha256 changed: a label moved to new text (a re-key). A deleted or new id is not one."""
    old = {e.get("id"): e.get("text_sha256") for e in before or []}
    new = {e.get("id"): e.get("text_sha256") for e in after or []}
    return sorted(i for i in old if i in new and old[i] != new[i])


def changed_ids(before, after):
    """Every id whose entry differs between two sides: its text moved, or the id was deleted or added. Each of those touches the id."""
    old = {e.get("id"): e.get("text_sha256") for e in before or []}
    new = {e.get("id"): e.get("text_sha256") for e in after or []}
    return {i for i in old.keys() | new.keys() if old.get(i) != new.get(i)}


def rekey_marks(commit, cwd=None):
    """The `Rekey: auto` / `Rekey: manual` values in a commit's message, lower case."""
    message = commit_range.git("log", "-1", "--format=%B", commit, cwd=cwd)
    return {m.group(1).lower() for m in TRAILER_LINE.finditer(message)}


def is_post_migration(before):
    """A commit is after the migration when its parent's sidecar already has a seat-file label: the seat labels first entered the sidecar in one commit."""
    return any(str(e.get("file", "")).startswith("seats/") for e in before or [])


def trailer_check(base, head, cwd, record):
    """Fill `record` and return (exit code, text). Refused (1) when a re-key in BASE..HEAD has no Rekey line, per commit or across the range (a
    delete in one commit and a re-add in the next is one re-key). The window on BASE is printed and logged, never a refusal."""
    base_sha, head_sha = (commit_range.git("rev-parse", "--verify", "--quiet", rev + "^{commit}", cwd=cwd).strip() for rev in (base, head))
    commits = commit_range.git("rev-list", "--first-parent", "--no-merges", "--reverse", base_sha + ".." + head_sha, cwd=cwd).split()
    missing, rekeyed, marked = [], set(), set()  # marked: every id that a commit carrying a Rekey line touched (moved, deleted or added)
    for commit in commits:
        before, after = sidecar_at(commit + "^", cwd), sidecar_at(commit, cwd)
        touched = changed_ids(before, after)
        marks = rekey_marks(commit, cwd) if touched else set()
        if marks:
            marked |= touched
        moved = moved_ids(before, after)
        if moved:
            rekeyed.update(moved)
            if not marks:
                missing.append(commit)
    merge_base = commit_range.git("merge-base", base_sha, head_sha, cwd=cwd).strip()
    net = moved_ids(sidecar_at(merge_base, cwd), sidecar_at(head_sha, cwd))
    # An id that is not re-keyed in one commit (a delete in one, a re-add in another) needs a Rekey line on a commit that touched that id: a line on an
    # unrelated commit in the range does not cover it.
    net_unmarked = sorted(i for i in net if i not in rekeyed and i not in marked)
    window = {"commits": 0, "manual": 0, "auto": 0, "unmarked": 0}
    walked = commit_range.git("log", "--first-parent", "--no-merges", "--format=%H", "-n", "20", base_sha, "--", *[":(top)" + p for p in RULE_PATHS], cwd=cwd).split()
    for commit in walked:
        before = sidecar_at(commit + "^", cwd)
        if not is_post_migration(before):
            break  # the migration commit and everything before it: not counted
        window["commits"] += 1
        if not moved_ids(before, sidecar_at(commit, cwd)):
            continue
        marks = rekey_marks(commit, cwd)
        if "manual" in marks:
            window["manual"] += 1
        elif "auto" in marks:
            window["auto"] += 1
        else:  # no trailer (a squash merge can drop it): counted as manual, never as less
            window["manual"] += 1
            window["unmarked"] += 1
    record.update(checked_commits=len(commits), missing_commits=missing, rekeyed_ids=sorted(rekeyed), net_rekeyed_ids=net,
                  window_commits=window["commits"], window_manual=window["manual"], window_auto=window["auto"], window_unmarked=window["unmarked"],
                  threshold_reached=window["manual"] >= 3)
    lines = []
    if missing:
        lines.append("refused: %d commit(s) re-key a label with no `Rekey: auto` or `Rekey: manual` line: %s" % (len(missing), ", ".join(c[:12] for c in missing)))
    if net_unmarked:
        lines.append("refused: %s re-keyed across this range by a delete and a re-add, and no commit that touched it says `Rekey: auto` or `Rekey: manual`"
                     % ", ".join(net_unmarked))
    if not lines:
        lines.append("check-trailer: ok (%d commit(s) checked; re-keyed: %s)" % (len(commits), ", ".join(sorted(rekeyed)) or "none"))
    lines.append("rekey-window (last %d post-migration commits touching rule files on %s): manual=%d (unmarked=%d) auto=%d"
                 % (window["commits"], base, window["manual"], window["unmarked"], window["auto"]))
    if window["manual"] >= 3:
        lines.append("WARNING: course-change threshold reached (manual=%d >= 3)" % window["manual"])
    refused = bool(missing or net_unmarked)
    record["outcome"] = "refused" if refused else "ok"
    return (1 if refused else 0), "\n".join(lines)


def check_trailer(base, head, cwd=None):
    """The `check-trailer BASE HEAD` verdict as (exit code, text, record). Every run is logged, including a git error (exit 2)."""
    started = time.monotonic()
    record = new_record("check-trailer", range="%s..%s" % (base, head))
    try:
        code, text = trailer_check(base, head, cwd, record)
    except (RuntimeError, OSError, ValueError) as error:
        code, text = finish(record, started, "error", 2, error=str(error))
        return code, text, record
    code, text = finish(record, started, record["outcome"], code, text=text)
    return code, text, record


def main(argv):
    args = argv[1:]
    if args[:1] == ["check"]:
        if len(args) != 1:
            code, text = usage_error("check", "usage: rule_tiers.py check   (it takes no arguments; got: %s)" % " ".join(args[1:]))
            print(text, file=sys.stderr)
            return code
        code, text = run_check(REPO)
        print(text, file=sys.stderr if code == 2 else sys.stdout)
        return code
    if args[:1] == ["report"]:
        if args[1:] not in ([], ["--log"]):
            code, text = usage_error("report", "usage: rule_tiers.py report [--log]   (it takes no other arguments; got: %s)" % " ".join(args[1:]),
                                     **dict.fromkeys(REPORT_FIELDS), arguments=args[1:])
            print(text, file=sys.stderr)
            return code
        code, text = run_report(REPO)
        print(text, file=sys.stderr if code == 2 else sys.stdout)
        return code
    if args[:1] == ["rekey"]:
        yes, pair_ids, i, bad = False, [], 1, None
        while i < len(args):
            if args[i] == "--yes":
                yes = True
            elif args[i] == "--pair" and i + 1 < len(args):
                pair_ids.append(args[i + 1])
                i += 1
            else:
                bad = args[i]
            i += 1
        if bad or (yes and pair_ids):
            code, text = usage_error("rekey", "usage: rule_tiers.py rekey [--yes | --pair ID ...]   (bad argument: %s)" % (bad or "--yes with --pair"),
                                     mode="usage", requested_ids=pair_ids)
            print(text, file=sys.stderr)
            return code
        code, text = rekey(REPO, yes=yes, pair_ids=pair_ids)
        print(text)
        return code
    if args[:1] == ["check-trailer"]:
        if len(args) != 3 or any(a.startswith("-") for a in args[1:]):
            code, text = usage_error("check-trailer", "usage: rule_tiers.py check-trailer BASE HEAD   (got %d argument(s))" % (len(args) - 1),
                                     range=" ".join(args[1:]))
            print(text, file=sys.stderr)
            return code
        code, text, _ = check_trailer(args[1], args[2], cwd=REPO)
        print(text)
        return code
    command = args[0] if args else None
    error = "unknown or missing subcommand: %s" % (command or "(none)")
    code, text = usage_error("usage", error + "\n" + __doc__.split("\n\n")[-1], error=error, command=command)
    print(text, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
