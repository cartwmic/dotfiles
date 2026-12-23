#!/usr/bin/env python3
"""Render the standing instructions, check their proofs, or report current coverage."""
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "dot_local/share/agent-harness"
BOOK = HARNESS / "rules"
GLOBAL = "canonical/instructions/AGENTS.md"
PERSONAL = "canonical/instructions/profile-personal.md"
OUTPUTS = (GLOBAL, PERSONAL, "canonical/instructions/profile-work.md", "design-principles.md",
           "canonical/skills/main-inbox/SKILL.md",
           *(f"seats/{seat}.md" for seat in ("computer", "coordinator", "lead", "main", "reviewer")))
REQUIRED_AUDITS = {
    "R16": ("seats/lead.md", "scout model setting (`seat-models get scout`)"),
    "L22": (GLOBAL, "harness's question tool"),
    "L23": (GLOBAL, "about 120 words"),
}
TAG = re.compile(r"<!-- rule ([a-z][a-z0-9]*(?:-[a-z0-9]+)*) tier=([1-5])(?: target=([1-5]))?(?: proof=([a-z]+\.[a-z][a-z0-9_-]*))? -->")
METADATA = re.compile(r"<!--\s*rule|\[tier:|\b(?:tier|target|proof)=", re.I)
CITED_ID = re.compile(r"\b(?:P-\d{2,}|A-\d{2,}|T-(?:SEATS|BAR)-\d{2,}|S-(?:BUILDER|COMPUTER|COORDINATOR|LEAD|REVIEWER|SCOUT)-\d{2,})\b")
PROFILES = ("personal", "axon-work-computer")


@dataclass(frozen=True)
class Rule:
    slug: str
    tier: int
    target: int
    proof: str | None
    source: str


def parse(source, text):
    """A comment starts a named block. Only its own line disappears."""
    rules, clean = [], []
    pending = None
    for number, line in enumerate(text.splitlines(keepends=True), 1):
        match = TAG.fullmatch(line.rstrip("\n"))
        if match:
            if pending:
                raise ValueError(f"{source}: empty rule {pending}")
            slug, tier, target, proof = match.groups()
            if int(target or tier) > int(tier) or (int(tier) <= 3) != bool(proof):
                raise ValueError(f"{source}: invalid target or proof for {slug}")
            rules.append(Rule(slug, int(tier), int(target or tier), proof, source))
            pending = slug
        else:
            if METADATA.search(line):
                raise ValueError(f"{source}:{number}: malformed rule metadata")
            if line.strip() and not line.startswith("#"):
                pending = None
            clean.append(line)
    if pending or not rules:
        raise ValueError(f"{source}: empty rule {pending or 'file'}")
    return rules, "".join(clean)


def render(sources, table):
    rules, outputs = [], {}
    for path, text in sorted(sources.items()):
        entries, clean = parse(path, text)
        rules.extend(entries)
        if path == PERSONAL:
            if clean.count("{{ bars }}") != 1:
                raise ValueError(f"{path}: expected one bar table slot")
            clean = clean.replace("{{ bars }}", table)
        if path != "guards.md":
            outputs[path] = clean
    for field in ("slug", "proof"):
        counts = Counter(getattr(rule, field) for rule in rules)
        for key, count in counts.items():
            if key and count > 1:
                raise ValueError(f"duplicate {field}: {key}")
    for audit, (path, phrase) in REQUIRED_AUDITS.items():
        if phrase not in outputs[path]:
            raise ValueError(f"{path}: missing {audit}: {phrase}")
    return rules, outputs


def check_outputs(outputs, actual):
    for path, expected in outputs.items():
        for text in (expected, actual.get(path, "")):
            if METADATA.search(text):
                raise ValueError(f"{path}: leaked rule metadata")
            if cited := CITED_ID.search(text):
                raise ValueError(f"{path} cites {cited[0]}")
        if actual.get(path) != expected:
            raise ValueError(f"{path}: drift, run python3 scripts/rules.py render")


def check_proofs(rules, coverage):
    claims = {r.proof for r in rules if r.proof}
    if claims != coverage.keys():
        raise ValueError(f"unmatched rule or proof: {sorted(claims ^ coverage.keys())}")
    for rule in rules:
        if rule.proof and (rule.tier != 3 or not coverage[rule.proof]):
            raise ValueError(f"{rule.slug}: no passing tier {rule.tier} proof")


def report(rules, coverage):
    counts = Counter(r.tier for r in rules)
    lines = ["Pyramid  " + "  ".join(f"{i}: {counts[i]}" for i in range(1, 6))]
    gaps = [r for r in rules if r.target < r.tier]
    lines.append(f"Target gaps ({len(gaps)})")
    lines.extend(f"  {r.slug}  {r.tier} -> {r.target}  {r.source}" for r in gaps)
    lines.append(f"{'Proof':36} {'personal':12} axon-work-computer")
    for proof, hits in sorted(coverage.items()):
        lines.append(f"{proof:36} {hits.get(PROFILES[0], '-'):12} {hits.get(PROFILES[1], '-')}")
    return "\n".join(lines)


def check_exception(label, seat, server, tool):
    """The rendered SEAT file blocks SERVER's tools but TOOL, with the one form of PreToolUse hook that is known to.

    One group with one handler and these settings is the only form accepted. Another may block just as well, but whether it does depends on how
    Claude Code combines groups and reads each setting, so a person should look at it and change this check with it."""
    if seat.get("disableAllHooks"):
        raise ValueError(f"{label}: the seat turns hooks off")
    groups = seat.get("hooks", {}).get("PreToolUse", [])
    if len(groups) != 1 or len(groups[0]["hooks"]) != 1:
        raise ValueError(f"{label}: needs one group with one handler")
    (group,), (handler,) = groups, groups[0]["hooks"]
    # Compared as text: trying tool names would miss a second one let through.
    if (found := group.get("matcher")) != (matcher := f"^{server}__(?!{tool}$)"):
        raise ValueError(f"{label}: the matcher is {found}, not {matcher}")
    # No other key: `async` and `asyncRewake` run the hook beside the call, and `if` can keep it from running.
    if handler != {"type": "command", "command": handler.get("command"), "onFailure": "block", "timeout": 10}:
        raise ValueError(f"{label}: the handler must be a command with onFailure block and a timeout of 10, and nothing else")
    for helper in (None, "exit 0", "exit 1", "kill -9 $$", "if"):  # the last is one the shell cannot parse
        with tempfile.TemporaryDirectory() as home:
            if helper:
                path = Path(home) / ".local/bin/agent-refuse"
                path.parent.mkdir(parents=True)
                path.write_text(f"#!/bin/sh\n{helper}\n")
                path.chmod(0o755)
            code = subprocess.run(["/bin/sh", "-c", handler["command"]], input="{}", text=True, capture_output=True, timeout=30,
                                  env={"PATH": os.environ["PATH"], "HOME": home}).returncode
            if code != 2:
                raise ValueError(f"{label}: the hook exits {code}, not 2, when its helper is {helper or 'missing'}")


def caller_proofs(policy, refusal):
    """Personal has one Claude set-up: there the check of the caller refuses a read-only thread each of these tools, but for a class's one exception."""
    for name, tool_class in policy["tool_classes"].items():
        tools, one = tool_class["harnesses"]["claude"], tool_class.get("except")
        if not tools:
            raise ValueError(f"{name}: empty tool class")
        if let_through := [t for t in tools if not refusal("read-only", {"tool_name": f"{t}__any" if one else t})]:
            raise ValueError(f"{name}: a read-only thread may use {let_through}")
        if one and any(refusal("read-only", {"tool_name": f"{t}__{one}"}) for t in tools):
            raise ValueError(f"{name}: a read-only thread may not use {one}")
    return set(policy["tool_classes"])


def seat_proofs(policy, seats):
    """Check omissions, extra denials and the one-tool exceptions against the work computer's rendered Claude settings."""
    covered = set()
    for seat, definition in {**policy["seats"], **policy.get("helper_settings", {})}.items():
        classes = set(definition["deny_tool_classes"])
        expected = set()
        for name in classes:
            tool_class = policy["tool_classes"][name]
            tools = tool_class["harnesses"]["claude"]
            if not tools:
                raise ValueError(f"{name}: empty tool class")
            if "except" in tool_class:
                for server in tools:
                    check_exception(f"{seat}/{name}", seats[seat], server, tool_class["except"])
            else:
                expected.update(tools)
        actual = set(seats[seat]["permissions"]["deny"])
        if expected != actual:
            raise ValueError(f"{seat}: wrong denials {sorted(expected ^ actual)}")
        covered.update(classes)
    return covered


def execute(template, profile, home):
    config = home / "chezmoi.yaml"
    config.write_text("{}\n")
    result = subprocess.run(["chezmoi", "--source", ROOT, "--config", config, "execute-template",
                             "--override-data", json.dumps({"profile": profile})],
                            input=template, text=True, capture_output=True, env={**os.environ, "HOME": str(home)}, timeout=30)
    if result.returncode:
        raise ValueError(result.stderr.strip())
    return result.stdout


def evidence():
    sys.path.insert(0, str(ROOT / "tests/profiles"))
    from test_gate_coverage import bash_proofs
    sys.path.insert(0, str(HARNESS))
    from agent_check.domain.models import ALL_RULES

    policy = json.loads((HARNESS / "seats/seats.json").read_text())
    coverage = {"seat." + name: {} for name in policy["tool_classes"]}
    names = [*policy["seats"], *policy["helper_settings"]]
    template = "\n".join('{{ includeTemplate "fleet_seat" (dict "seat" "' + seat + '" "ctx" .) | fromJson | toJson }}'
                         for seat in names)
    for profile in PROFILES:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            hook = execute((HARNESS / "hooks/bash_rules.py.tmpl").read_text(), profile, home)
            for name, status in bash_proofs(profile, home, hook).items():
                coverage.setdefault("bash." + name, {})[profile] = status
            if profile == "personal":
                proved = caller_proofs(policy, runpy.run_path(str(HARNESS / "hooks/caller_limits.py"))["refusal"])
            else:
                proved = seat_proofs(policy, dict(zip(names, map(json.loads, execute(template, profile, home).splitlines()), strict=True)))
            for name in proved:
                coverage["seat." + name][profile] = "yes"
    sys.path.insert(0, str(ROOT / "tests/agent-check"))
    from test_agent_check import AgentCheckBlackBoxTests
    case = AgentCheckBlackBoxTests("test_rulebook_decisions")
    result = unittest.TestSuite([case]).run(unittest.TestResult())
    if not result.wasSuccessful() or result.skipped:
        raise ValueError(f"agent-check proofs failed: {result.errors or result.failures or result.skipped}")
    if getattr(case, "proved", set()) != {(name, bad) for name in ALL_RULES for bad in (True, False)}:
        raise ValueError("missing agent-check decisions")
    coverage.update({"agent." + name: {"personal": "yes"} for name in ALL_RULES})
    return coverage


def run(args):
    if args not in (["render"], ["render", "--check"], ["check"], ["report"]):
        raise ValueError("usage: rules.py render [--check] | check | report")
    sources = {p.relative_to(BOOK).as_posix(): p.read_bytes().decode() for p in BOOK.rglob("*.md")}
    if mismatch := sources.keys() ^ {*OUTPUTS, "guards.md"}:
        raise ValueError(f"unexpected or missing sources: {sorted(mismatch)}")
    bars = runpy.run_path(str(ROOT / "scripts/render-bar-table.py"))
    rules, outputs = render(sources, "\n".join(bars["table_lines"](bars["load_bars"](bars["DEFAULT_BARS"]))))
    if args == ["render"]:
        check_outputs(outputs, outputs)
        for path, text in outputs.items():
            (HARNESS / path).write_bytes(text.encode())
        return f"Rendered {len(outputs)} files"
    check_outputs(outputs, {p: (HARNESS / p).read_bytes().decode() for p in outputs if (HARNESS / p).exists()})
    if args[0] == "render":
        return f"{len(outputs)} files match"
    coverage = evidence()
    check_proofs(rules, coverage)
    return report(rules, coverage) if args[0] == "report" else f"{len(rules)} rules, {len(coverage)} proofs passed"


def main(args):
    start = time.monotonic()
    row = {"ts": datetime.now(timezone.utc).isoformat(), "id": str(uuid.uuid4()), "action": " ".join(args)}
    try:
        output = run(args)
        outcome, code = "passed", 0
    except (ValueError, KeyError, OSError, subprocess.SubprocessError, SystemExit) as error:
        output, outcome, code = str(error), "failed", 1
    except Exception as error:
        output, outcome, code = f"{type(error).__name__}: {error}", "error", 1
    row.update(outcome=outcome, result=output, duration_ms=round((time.monotonic() - start) * 1000))
    log = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agent-harness/rules.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as stream:
        print(json.dumps(row), file=stream)
    print(output, file=sys.stderr if code else sys.stdout)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
