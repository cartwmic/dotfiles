#!/usr/bin/env python3
"""Read-only installation parity. Never starts an agent or runs an apply script.

The pure checks take relative source inventories and snapshots of installed files.
They return failures with kind/profile/harness/item/detail, never file contents.
--live appends one record to harness-parity.jsonl. Exit 0/1/2 = pass/drift/error.
"""
import argparse
import hashlib
import json
import os
import shlex
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SHARE = Path(".local/share/agent-harness")
SOURCE = Path("dot_local/share/agent-harness")
BEGIN = "<!-- chezmoi:mcp-memory-guidance:begin -->"
END = "<!-- chezmoi:mcp-memory-guidance:end -->"
POINTER = "~/.local/share/agent-harness/seats/<seat>.md"
MARKER = "antigravity-exclude.txt"
WORK = "axon-work-computer"
POD = "personal-pod"
OUTPUTS = {
    "claude-main": ".claude/CLAUDE.md",
    "claude-worker": ".claude/fleet/worker/CLAUDE.md",
    "codex": ".codex/AGENTS.md",
    "gemini": ".gemini/GEMINI.md",
    "cursor": ".cursor/rules/agent-harness.mdc",
    "pi-agents": ".pi/agent/AGENTS.md",
    "pi-append": ".pi/agent/APPEND_SYSTEM.md",
}
ROOTS = {"claude": ".claude/skills", "codex": ".codex/skills", "pi": ".pi/agent/skills",
         "agents": ".agents/skills", "gemini": ".gemini/config/skills"}
APPLY = "20_apply_harness_config.sh"
REFRESH = "21_link_skills_and_refresh_seat_files.sh"

# Both kinds of source file install as <name>/SKILL.md.
SKILLS = {
    "adversarial-review-cycle": "SKILL.md",
    "auditing-design-principles": "SKILL.md",
    "auditing-obligations": "SKILL.md",
    "be-delusional": "SKILL.md",
    "correcting-repeated-mistakes": "SKILL.md",
    "creating-formal-verification": "SKILL.md",
    "deriving-readable-docs": "SKILL.md",
    "designing-the-smallest-version": "SKILL.md",
    "distilling-requirements": "SKILL.md",
    "forking-for-custom-patches": "SKILL.md",
    "hill-climb": "SKILL.md",
    "hindsight-memory": "SKILL.md.tmpl",
    "main-inbox": "SKILL.md",
    "minimizing-prompt-compat-edits": "SKILL.md",
    "no-ai-slop": "SKILL.md",
    "pi-tui-scenario-tests": "SKILL.md",
    "reading-review": "SKILL.md.tmpl",
    "research-method": "SKILL.md",
    "review-plans": "SKILL.md",
    "reviewing-prs": "SKILL.md.tmpl",
    "running-a-design-trial": "SKILL.md",
    "searching-with-qmd": "SKILL.md",
    "sync-custom-forks": "SKILL.md",
    "systematic-debugging": "SKILL.md.tmpl",
    "terminal-review-recording": "SKILL.md",
    "triaging-automated-review": "SKILL.md",
    "using-browse": "SKILL.md.tmpl",
    "using-computer": "SKILL.md.tmpl",
    "using-shartifacts": "SKILL.md.tmpl",
    "writing-skills": "SKILL.md",
}

# Auxiliary files are explicit too. A new script or nested skill needs a declaration.
SUPPORT = {
    "auditing-design-principles": ["checks.md"],
    "auditing-obligations": (
        "references/checks.md references/inputs.md references/obligations.md references/repair.md "
        "references/sources.md references/workers.md scripts/adapt_inputs.py scripts/adapters/__init__.py "
        "scripts/adapters/intent.py scripts/adapters/shartifact.py scripts/adapters/transcript.py "
        "scripts/adapters/workitem.py scripts/authors.py scripts/check_coverage.py scripts/cut_window.py "
        "scripts/logged.py scripts/merge_obligations.py scripts/obligations.py scripts/readers/__init__.py "
        "scripts/readers/antigravity.py scripts/readers/claude.py scripts/readers/codex.py "
        "scripts/readers/cursor.py scripts/readers/pi.py scripts/readers/shape.py scripts/runlog.py "
        "scripts/shard_obligations.py scripts/standing.py "
    ).split(),
    "be-delusional": ["LICENSE"],
    "deriving-readable-docs": (
        "references/check-brief.md references/drafting.md references/fix-rounds.md references/jargon.txt "
        "references/reader-check.md scripts/assemble.py scripts/check_citations.py scripts/claims.py "
        "scripts/early_exits.py scripts/final_recheck.py scripts/harvest_points.py scripts/lint_brief.py "
        "scripts/lint_main.py scripts/runlog.py scripts/score.py scripts/slice.py scripts/stamp.py "
        "scripts/surfaces.py "
    ).split(),
    "designing-the-smallest-version": (
        "references/axiomatic-design.md scripts/design_matrix.py scripts/logged.py scripts/repo_facts.py "
        "scripts/runlog.py scripts/rust_imports.py scripts/test_repo_facts.py "
    ).split(),
    "distilling-requirements": (
        "references/check-brief-owner-rows.md references/history.md references/interview.md "
        "references/output-shape.md references/truth-check.md scripts/check_history_refs.py "
        "scripts/check_shape.py scripts/check_truth.py scripts/history_signals.py scripts/logged.py "
        "scripts/runlog.py scripts/scopes.py scripts/surface_coverage.py "
    ).split(),
    "hill-climb": (
        "LICENSE references/checks.md references/helpers.md.tmpl references/templates.md "
        "scripts/executable_climb.py scripts/executable_judge.py "
    ).split(),
    "minimizing-prompt-compat-edits": (
        "scripts/pi_probe.py scripts/reduce.py scripts/verify_pi.py scripts/wire_guard.mjs "
        "tests/test_process.py "
    ).split(),
    "no-ai-slop": (
        "LICENSE eval.md tests.md voice-excerpts.md voice-profile.md "
    ).split(),
    "pi-tui-scenario-tests": (
        "examples/SCENARIOS.md examples/scripts/executable_run-all-scenarios.sh "
        "examples/scripts/executable_run-scenario-template.sh examples/scripts/executable_scenario-lib.sh "
    ).split(),
    "review-plans": (
        "agents/openai.yaml references/review-checklist.md "
    ).split(),
    "running-a-design-trial": (
        "references/designer-brief.md references/question-page.md references/requirements.md "
        "references/scout-rules.md references/skills.json references/vetting.md scripts/check_design.py "
        "scripts/log_trial.py scripts/logged.py scripts/pick_skills.py scripts/refuse.py scripts/runlog.py "
        "scripts/shoot.py "
    ).split(),
    "systematic-debugging": (
        "CREATION-LOG.md condition-based-waiting-example.ts condition-based-waiting.md find-polluter.sh "
        "root-cause-tracing.md tests/test-academic.md tests/test-pressure-1.md tests/test-pressure-2.md "
        "tests/test-pressure-3.md "
    ).split(),
}

HARNESS_MANIFEST = {
    "outputs": OUTPUTS,
    "instructions": ("AGENTS.md", "hindsight-guidance.md", "profile-personal.md",
                     "profile-work.md", "axon-playbook.md.tmpl"),
    "skills": SKILLS,
    "skill_files": {"README.md", *(f"{name}/{file}" for name, file in SKILLS.items()),
                    *(f"{name}/{file}" for name, files in SUPPORT.items() for file in files)},
    "exempt_seats": ("homelab-chat",),
    "profiles": {
        "personal": dict(variants=tuple(OUTPUTS), skill_roots=tuple(ROOTS), excluded_skills=(),
                         scripts=(APPLY, REFRESH), absent_consumers=()),
        WORK: dict(variants=tuple(k for k in OUTPUTS if k != "gemini"),
                   skill_roots=tuple(k for k in ROOTS if k != "gemini"),
                   excluded_skills=("main-inbox", "creating-formal-verification"),
                   scripts=(APPLY, REFRESH), absent_consumers=("gemini",)),
        # Script 20 alone still links skills, including Pi's, even without the Pi binary.
        POD: dict(variants=("claude-main", "claude-worker", "gemini", "pi-agents", "pi-append"),
                  skill_roots=("claude", "agents", "pi", "gemini"), excluded_skills=("using-browse",),
                  scripts=(APPLY,), absent_consumers=("codex", "cursor", "pi")),
    },
}


@dataclass(frozen=True)
class Skill:
    target: str
    symlink: bool
    readable: bool
    digest: str = ""


@dataclass(frozen=True)
class Skills:
    targets: dict[str, str]  # canonical name -> resolved path
    roots: dict[str, dict[str, Skill]]
    enabled: bool  # effective Antigravity setting
    marker: bool   # what the installer actually uses
    third_party: bool


@dataclass(frozen=True)
class Seats:
    roster: dict[str, str]  # seat -> source playbook
    playbooks: dict[str, str]  # installed playbooks
    rendered: dict[str, bytes]
    installed: dict[str, bytes]


def failure(kind, profile, harness, item, detail):
    return dict(kind=kind, profile=profile, harness=harness, item=item, detail=detail)


def brief_names(manifest, roster):
    # The rulebook publishes Main separately. Only fleet roles have seats.json entries.
    fleet = {name + ".md" for name in roster if name not in manifest["exempt_seats"]}
    return fleet | {"main.md"}


def check_manifest(manifest, listings):
    """Exact relative filenames. CONTRACT.md documents the roster and is not a brief."""
    expected = {"instructions": manifest["instructions"], "skills": manifest["skill_files"],
                "seats": brief_names(manifest, listings["roster"])}
    failures = []
    for group, names in expected.items():
        seen = set(listings[group])
        if group == "seats":
            seen.discard("CONTRACT.md")
        for name in sorted(set(names) ^ seen):
            kind = "undeclared" if name in seen else "missing"
            failures.append(failure(kind, "source", "manifest", f"{group}/{name}", "source inventory differs"))
    return failures


def selection(manifest, profile, enabled):
    spec = manifest["profiles"][profile]
    skipped = {key: "excluded by profile" for key in manifest["outputs"] if key not in spec["variants"]}
    if not enabled and "gemini" in spec["variants"]:
        skipped["gemini"] = "antigravity.enabled is false"
    return [key for key in spec["variants"] if key not in skipped], skipped


def instruction_failures(manifest, profile, expected, actual, variants):
    for variant in variants:
        item = manifest["outputs"][variant]
        text = actual.get(variant)
        if text is None:
            yield failure("instruction", profile, variant, item, "missing or unreadable")
            continue
        if variant == "codex":
            if text.count(BEGIN) != 1 or text.count(END) != 1 or text.index(END) < text.index(BEGIN):
                yield failure("markers", profile, variant, item, "expected one ordered begin/end pair")
                continue
            text = text[text.index(BEGIN):text.index(END) + len(END)]
        if variant == "cursor":
            header, sep, _ = text.removeprefix("---\n").partition("\n---\n")
            flags = [line for line in header.splitlines() if line.strip().startswith("alwaysApply:")]
            if not text.startswith("---\n") or not sep or flags != ["alwaysApply: true"]:
                yield failure("frontmatter", profile, variant, item, "expected alwaysApply: true")
        reference = expected[variant]
        if variant == "codex":
            reference = reference.removesuffix("\n")
        if text != reference:
            yield failure("instruction", profile, variant, item, "managed text differs")
        if profile != WORK and variant != "pi-append" and POINTER not in text:
            yield failure("pointer", profile, variant, POINTER, "missing playbook path")


def skill_failures(manifest, profile, skills):
    spec = manifest["profiles"][profile]
    excluded = set(spec["excluded_skills"])
    wanted = set(manifest["skills"]) - excluded
    by_path = {path: name for name, path in skills.targets.items()}
    if skills.marker != skills.enabled:
        kind = "stale-activation" if skills.marker else "missing-activation"
        yield failure(kind, profile, "gemini", MARKER, "installer marker disagrees with profile or flag")
    for root in spec["skill_roots"]:
        if root == "gemini" and not skills.enabled:
            continue
        entries = skills.roots.get(root, {})
        for name in sorted(wanted):
            entry = entries.get(name)
            if not entry:
                yield failure("missing-skill", profile, root, name, "expected a canonical link")
            elif not entry.symlink or entry.target != skills.targets[name]:
                yield failure("skill-target", profile, root, name, "not a symlink to the canonical directory")
            elif not entry.readable:
                yield failure("unreadable", profile, root, name, "cannot read SKILL.md")
        for name, entry in sorted(entries.items()):
            target = by_path.get(entry.target)
            if target in wanted and target != name and target in entries:
                yield failure("alias", profile, root, name, f"also links to {target}")
    for root, entries in skills.roots.items():
        for name, entry in sorted(entries.items()):
            if by_path.get(entry.target) in excluded:
                yield failure("forbidden", profile, root, name, "links to an excluded canonical skill")
    if "cursor" in spec["variants"]:
        shared = skills.roots.get("agents", {})
        imports = ("cursor-local", "claude", "codex") if skills.third_party else ("cursor-local",)
        for root in imports:
            for name, entry in sorted(skills.roots.get(root, {}).items()):
                if name in shared and (root == "cursor-local" or entry.target != shared[name].target):
                    yield failure("shadow", profile, "cursor", name, f"{root} conflicts with .agents/skills")


def compare_parity(manifest, profile, expected, actual, skills, seats):
    """Compare snapshots. Expected Codex text is the managed block, actual includes user text."""
    variants, _ = selection(manifest, profile, skills.enabled)
    failures = list(instruction_failures(manifest, profile, expected, actual, variants))
    failures.extend(skill_failures(manifest, profile, skills))
    if profile != WORK:
        for seat in sorted(set(seats.roster) - set(manifest["exempt_seats"])):
            if any(table.get(seat) != seat + ".md" for table in (seats.roster, seats.playbooks)):
                failures.append(failure("playbook", profile, "seats", seat, "expected seat name plus .md"))
        for name in sorted(brief_names(manifest, seats.roster)):
            if name not in seats.rendered or seats.installed.get(name) != seats.rendered[name]:
                failures.append(failure("brief", profile, "seats", name, "missing or different installed bytes"))
    return failures


CLAUDE = "claudeAgent"
CHAT = "seat-homelab-chat"
SCOUT = "seat-scout"
SCOUT_DENIES = ("Edit", "Write", "NotebookEdit", "CronCreate", "CronDelete",
                "ScheduleWakeup", "SendMessage", "mcp__t3-code")
JUDGE = "claude-judge"
FIZZY = "CLAUDE_CODE_FIZZY_GROVE"
ADVISOR_OFF = "CLAUDE_CODE_DISABLE_ADVISOR_TOOL"
PROVIDERS = ".t3/userdata/settings.json"
MODELS = ".config/agent-harness/seat-models.json"
ACTIVE = ("main", "lead", "builder", "computer", "scout", "coordinator")
RETIRED = {"seat-lead", "seat-builder", "seat-reviewer", "seat-computer",
           "seat-planner", "seat-lead-codex", "seat-builder-codex"}
ADAPTERS = ("agy-seat-", "pi-seat-", "codex-seat-", "cursor-seat-")


def mapping(value):
    return value if isinstance(value, dict) else {}


def strings(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def launch_options(args):
    """Group flag values, preserving duplicate/empty arguments as mismatches."""
    options = {}
    current = None
    for token in args:
        if token.startswith("--"):
            current, sep, value = token.partition("=")
            if current in options:
                options[current].append(None)
            else:
                options[current] = []
            if sep:
                options[current].append(value)
        elif token.startswith("-"):
            current = None
        elif current:
            options[current].append(token)
    return options


def provider_snapshot(provider):
    config = mapping(provider.get("config"))
    launch = config.get("launchArgs")
    try:
        args = shlex.split(launch) if isinstance(launch, str) else []
    except ValueError:
        args = []
    env = provider.get("environment")
    entries = env if isinstance(env, list) else []
    names = {entry["name"] for entry in entries if isinstance(mapping(entry).get("name"), str)}
    return dict(driver=provider.get("driver"), enabled=provider.get("enabled"), name=provider.get("displayName"),
                window=config.get("autoCompactWindow"), args=args, env=names)


def check_bindings(check, models, instances, defaults):
    def binding(label, entry):
        target = mapping(entry).get("instanceId")
        target = target if isinstance(target, str) else None
        instance = instances.get(target, {})
        if label in ("coordinator", "scout"):
            required = SCOUT if label == "scout" else "coordinator"
            valid = target == required and instance.get("driver") == CLAUDE
            detail = f"expected the enabled {required} instance"
        else:
            valid = target in defaults and instance.get("driver") == target
            detail = "expected an enabled default instance matching its driver"
        check(valid and instance.get("enabled") is True, "seat-models", label, detail)
        check(target != JUDGE, JUDGE, "binding", "judge must remain unbound")

    for name in ACTIVE:
        binding(name, models.get(name))
    reviewers = models.get("reviewers")
    if not isinstance(reviewers, list) or not reviewers:
        check(False, "seat-models", "reviewers", "expected at least one reviewer")
        return
    seen = set()
    for index, entry in enumerate(reviewers):
        name = mapping(entry).get("name")
        # Never copy arbitrary reviewer names or instance IDs into the record.
        label = f"reviewers.{name}" if name in ("opus", "neon", "astra") else f"reviewers[{index}]"
        if not isinstance(name, str) or not name.strip() or name in seen:
            check(False, "seat-models", label, "expected a unique reviewer name")
        else:
            seen.add(name)
        binding(label, entry)


def check_homelab(check, fleet, instance, settings, servers):
    flags = launch_options(instance["args"])
    check(ADVISOR_OFF in instance["env"], CHAT, ADVISOR_OFF)
    check(flags.get("--settings") == [str(fleet / "seat-homelab-chat.json")], CHAT, "--settings")
    check(flags.get("--strict-mcp-config") == [], CHAT, "--strict-mcp-config")
    check(flags.get("--mcp-config") == [str(fleet / "mcp-homelab-chat.json")], CHAT, "--mcp-config")
    check(set(servers) == {"hindsight"}, CHAT, "mcpServers", "expected only hindsight")
    hooks = mapping(settings.get("hooks")).get("PreToolUse")
    handlers = [mapping(h).get("hooks") for h in hooks] if isinstance(hooks, list) else []
    check(any(isinstance(group, list) and any(mapping(h) for h in group) for group in handlers), CHAT, "PreToolUse")
    allow = mapping(settings.get("permissions")).get("allow")
    check(strings(allow) and any(tool.strip() for tool in allow), CHAT, "permissions.allow")


def check_scout(check, fleet, instance, settings):
    paths = launch_options(instance["args"]).get("--settings")
    if paths != [str(fleet / "seat-scout.json")] or settings is None:
        check(False, SCOUT, "--settings", "expected the installed seat-scout.json")
        return
    deny = mapping(settings.get("permissions")).get("deny")
    for tool in SCOUT_DENIES:
        check(strings(deny) and tool in deny, SCOUT, "permissions.deny." + tool, "required denial missing")


def compare_t3_instances(profile, home, instances, models, coordinator, chat, servers, *, scout, linux):
    """Compare installed snapshots only. Diagnostics use fixed names, never observed values."""
    failures = []
    if profile == WORK:
        return failures

    def check(ok, instance, item, detail="missing or different from managed policy"):
        if not ok:
            failures.append(failure("t3", profile, instance, item, detail))

    desktop_linux = linux and profile != POD
    defaults = {CLAUDE, "codex", "antigravity", "cursor"}
    if desktop_linux:
        defaults.add("pi")
    check_bindings(check, models, instances, defaults)
    required = {name: name for name in sorted(defaults)}
    required["coordinator"] = CLAUDE
    required[SCOUT] = CLAUDE
    if linux:
        required[CHAT] = CLAUDE
    if desktop_linux:
        required[JUDGE] = CLAUDE
    for key in sorted(instances):
        if key in required:
            continue
        if key.startswith(("seat-", *ADAPTERS)) or key == JUDGE or key == "pi-lead":
            label = key if key in RETIRED | {CHAT, JUDGE, "pi-lead"} else "seat or adapter"
            check(False, label, "retired", "instance must be absent in this mode")

    fleet = home / ".claude/fleet"
    for key, driver in required.items():
        inst = instances.get(key)
        if inst is None:
            check(False, key, "providerInstances", "expected managed instance")
            continue
        check(inst["enabled"] is True, key, "enabled")
        check(inst["driver"] == driver, key, "driver")
        if key in ("coordinator", CHAT):
            check(inst["window"] == "200000", key, "autoCompactWindow")
            check(FIZZY in inst["env"], key, FIZZY)
        if key == "coordinator":
            check(inst["name"] == "Claude (coordinator)", key, "displayName")
            check(coordinator is not None, key, "--settings", "expected one readable settings file")
        elif key == SCOUT:
            check_scout(check, fleet, inst, scout)
        elif key == CHAT:
            check_homelab(check, fleet, inst, chat, servers)
        elif key == JUDGE:
            args = ["--bare", "--settings", str(fleet / "judge.json"), "--tools", "NoTools",
                    "--disallowedTools", "mcp__t3-code", "--strict-mcp-config", "--mcp-config",
                    str(fleet / "mcp-scout.json"), "--disable-slash-commands"]
            check(inst["args"] == args, key, "launchArgs")
    return failures


# Source and destination adapters.
def render(source, home, template, override=None):
    env = dict(os.environ, HOME=str(home))
    if home != Path.home().resolve():
        for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
            env.pop(key, None)
    cmd = ["chezmoi", "--source", source, "--destination", home, "--no-tty", "--no-pager"]
    if override:
        cmd += ["--override-data", json.dumps(override)]
    result = subprocess.run([*cmd, "execute-template"], env=env, input=template.encode(),
                            capture_output=True, check=True, timeout=10)
    return result.stdout.decode()


def settings(source, home, requested):
    # Ask for just these flags, never dump local data or pass it back on the command line.
    data = json.loads(render(source, home, """
        {{ dict "profile" (dig "profile" "" .)
                "os" .chezmoi.os
                "pod" (eq (dig "container" "enabled" false . | toString) "true")
                "enabled" (dig "antigravity" "enabled" true .)
                "imports" (dig "cursor" "thirdPartyExtensibilityEnabled" true .) | toJson }}
    """))
    profile = requested or (POD if data["pod"] else data["profile"])
    if profile not in HARNESS_MANIFEST["profiles"]:
        raise ValueError("unsupported profile")
    cursor = home / ".cursor/cli-config.json"
    if profile != POD and cursor.is_file():
        data["imports"] = json.loads(cursor.read_bytes()).get("thirdPartyExtensibilityEnabled", data["imports"])
    return profile, profile != WORK and data["enabled"], data["imports"], data


def read_roster(directory):
    seats = json.loads((directory / "seats.json").read_bytes())["seats"]
    return {name: spec.get("playbook") for name, spec in seats.items()}


def inventory(base):
    listings = {"roster": read_roster(base / "seats"),
                "seats": {p.name for p in (base / "seats").glob("*.md") if p.is_file()}}
    for group in ("instructions", "skills"):
        folder = base / "canonical" / group
        listings[group] = {str(p.relative_to(folder)) for p in folder.rglob("*")
                           if "__pycache__" not in p.parts and p.suffix != ".pyc"
                           and (p.is_file() or p.is_symlink())}
    return listings


def expected_outputs(source, profile, execute):
    """Assemble canonical bytes in declared order. Only take static prose from wrapper sources."""
    directory = source / SOURCE / "canonical/instructions"
    agents = (directory / "AGENTS.md").read_text()
    guide = (directory / "hindsight-guidance.md").read_text()
    if profile == WORK:
        playbook = execute((directory / "axon-playbook.md.tmpl").read_text())
        work = execute((directory / "profile-work.md").read_text())
        policy = playbook + "\n" + work
        pi_policy = playbook.removesuffix("\n") + "\n\n" + work.removesuffix("\n")
    else:
        policy = (directory / "profile-personal.md").read_text()
        pi_policy = policy.removesuffix("\n")
    common = agents + "\n" + guide + "\n" + policy
    # These sections contain no template actions, and are outside the canonical fragments.
    claude = (source / ".chezmoitemplates/claude_instructions").read_text()
    intro = claude.split("*/ -}}\n", 1)[1].split("{{", 1)[0]
    pi = source / "dot_pi/private_agent"
    notes = (pi / "APPEND_SYSTEM.md.tmpl").read_text().split("{{", 1)[0]
    authority = (pi / "literal_AGENTS.md.tmpl").read_text().split("\n## Authority\n", 1)[1]
    header = (source / "dot_cursor/rules/agent-harness.mdc.tmpl").read_text().split("\n---\n", 1)[0]
    return {
        "claude-main": intro + common,
        "claude-worker": intro + agents + "\n\n" + policy,
        "codex": BEGIN + "\n" + common + END + "\n",
        "cursor": header + "\n---\n\n" + common + "\n",
        "gemini": common,
        "pi-agents": "# Home agent instructions (Pi global)\n\n" + agents + "\n\n" + pi_policy
                     + "\n\n## Authority\n" + authority,
        "pi-append": notes + guide,
    }


def read_bytes(path):
    try:
        with path.open("rb") as stream:
            return stream.read()
    except OSError:
        return None


def snapshot_seats(base, installed, roster):
    names = brief_names(HARNESS_MANIFEST, roster)
    try:
        playbooks = read_roster(installed)
    except (OSError, ValueError, KeyError):
        playbooks = {}
    return Seats(roster, playbooks, {name: (base / name).read_bytes() for name in names},
                 {name: read_bytes(installed / name) for name in names})


def snapshot_skills(home, enabled, imports):
    canonical = home / SHARE / "canonical"
    targets = {name: str((canonical / "skills" / name).resolve()) for name in SKILLS}
    roots = {}
    for root, relative in {**ROOTS, "cursor-local": ".cursor/skills"}.items():
        folder = home / relative
        entries = roots[root] = {}
        if not folder.is_dir():
            continue
        for path in folder.iterdir():
            if not (path.is_symlink() or path.is_dir()):
                continue
            target = str(path.resolve())
            # Foreign skills may be user-owned. Never open their contents.
            data = read_bytes(path / "SKILL.md") if target == targets.get(path.name) else None
            entries[path.name] = Skill(target, path.is_symlink(), data is not None,
                                       hashlib.sha256(data).hexdigest() if data is not None else "")
    return Skills(targets, roots, enabled, (canonical / "mcp" / MARKER).is_file(), imports)


def json_object(path):
    try:
        obj = json.loads(path.read_bytes())
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def coordinator_settings(instances):
    flags = launch_options(instances.get("coordinator", {}).get("args", []))
    paths = flags.get("--settings", [])
    if len(paths) == 1 and paths[0]:
        path = Path(paths[0])
        if path.is_absolute() and path.is_file():
            return json_object(path)
    return None


def inspect_t3(home, profile, deployment, required, row):
    if profile == WORK or deployment["profile"] == WORK:
        return
    paths = (home / PROVIDERS, home / MODELS)
    # A home without T3 can still verify the CLI harnesses. A partial install always fails.
    if not required and not any(path.exists() or path.is_symlink() for path in paths):
        return
    providers = mapping(json_object(home / PROVIDERS)).get("providerInstances")
    models = json_object(home / MODELS)
    if not isinstance(providers, dict) or models is None:
        row["failures"].append(failure("t3", profile, "installation", "providerInstances",
                                       "T3 settings or seat-models missing, unreadable or invalid"))
        return
    instances = {key: provider_snapshot(mapping(value)) for key, value in providers.items()}
    linux = deployment["os"] == "linux"
    fleet = home / ".claude/fleet"
    chat = mapping(json_object(fleet / "seat-homelab-chat.json")) if linux else {}
    mcp = mapping(json_object(fleet / "mcp-homelab-chat.json")) if linux else {}
    row["t3_checked"] = True
    row["failures"].extend(compare_t3_instances(profile, home, instances, models, coordinator_settings(instances),
                                               chat, mapping(mcp.get("mcpServers")),
                                               scout=json_object(fleet / "seat-scout.json"), linux=linux))


def check_support(source, home, profile, execute):
    """Check the auxiliary files a linked skill reads, including rendered templates."""
    for name, files in SUPPORT.items():
        if name in HARNESS_MANIFEST["profiles"][profile]["excluded_skills"]:
            continue
        for file in files:
            relative = Path("canonical/skills") / name / file
            dest = relative.with_name(relative.name.removeprefix("executable_").removesuffix(".tmpl"))
            expected = (source / SOURCE / relative).read_bytes()
            if relative.suffix == ".tmpl":
                expected = execute(expected.decode()).encode()
            if read_bytes(home / SHARE / dest) != expected:
                yield failure("skill-file", profile, "canonical", str(dest.relative_to("canonical/skills")),
                              "missing or different installed bytes")


def digest(pairs):
    """SHA256 over sorted (relative name, SHA256 hex) pairs, encoded as compact JSON."""
    return hashlib.sha256(json.dumps(sorted(pairs), separators=(",", ":")).encode()).hexdigest()


def inspect_installation(args, row):
    source, home = args.source.resolve(), args.home.resolve()
    if not source.is_dir() or not home.is_dir():
        raise FileNotFoundError
    rev = subprocess.run(["git", "-C", source, "rev-parse", "--verify", "HEAD"], capture_output=True)
    if rev.returncode == 0:
        row["source_rev"] = rev.stdout.decode().strip()
    profile, enabled, imports, deployment = settings(source, home, args.profile)
    row["profile"] = profile
    manifest = HARNESS_MANIFEST
    base = source / SOURCE
    listings = inventory(base)
    row["failures"] = check_manifest(manifest, listings)
    if row["failures"]:
        row["skipped_variants"] = dict.fromkeys(OUTPUTS, "invalid source inventory")
        return
    variants, skipped = selection(manifest, profile, enabled)

    def execute(text):
        return render(source, home, text, {"profile": "personal" if profile == POD else profile})

    expected = expected_outputs(source, profile, execute)
    actual = {}
    for variant in variants:
        data = read_bytes(home / OUTPUTS[variant])
        if data is not None:
            actual[variant] = data.decode(errors="surrogateescape")
    skills = snapshot_skills(home, enabled, imports)
    seats = (snapshot_seats(base / "seats", home / SHARE / "seats", listings["roster"])
             if profile != WORK else Seats({}, {}, {}, {}))
    spec = manifest["profiles"][profile]
    row.update(checked_variants=variants, skipped_variants=skipped,
               skills_digest=digest((root + "/" + name, skill.digest) for root in spec["skill_roots"]
                                    if root != "gemini" or enabled
                                    for name, skill in skills.roots[root].items()
                                    if name in SKILLS and name not in spec["excluded_skills"]),
               briefs_digest=digest((name, hashlib.sha256(data).hexdigest())
                                    for name, data in seats.installed.items() if data is not None),
               failures=compare_parity(manifest, profile, expected, actual, skills, seats))
    row["failures"].extend(check_support(source, home, profile, execute))
    inspect_t3(home, profile, deployment, args.require_t3, row)


def main():
    parser = argparse.ArgumentParser(description="Check installed instructions, skill links, briefs and T3 settings.")
    parser.add_argument("--require-t3", action="store_true", help="fail if personal T3 inputs are absent")
    parser.add_argument("--live", action="store_true", required=True, help="read installed files without applying")
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--source", type=Path, default=os.environ.get("DOTFILES_ROOT", Path(__file__).resolve().parents[1]))
    parser.add_argument("--profile", choices=HARNESS_MANIFEST["profiles"])
    parser.add_argument("--log", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    state = Path(os.environ.get("XDG_STATE_HOME") or args.home / ".local/state")
    log = args.log or state / "agent-harness/harness-parity.jsonl"
    started = time.monotonic()
    row = dict(ts=datetime.now(timezone.utc).isoformat(), id=uuid.uuid4().hex, mode="live",
               profile=args.profile, source_rev=None, checked_variants=[], skipped_variants={},
               skills_digest=digest([]), briefs_digest=digest([]), failures=[], t3_checked=False)
    try:
        inspect_installation(args, row)
        code = int(bool(row["failures"]))
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        # Tool errors may contain resolved work data. Do not echo messages or stderr.
        row["failures"].append(failure("runtime", row["profile"], "installation", type(exc).__name__,
                                       "check source, home, profile and local chezmoi configuration"))
        code = 2
    row.update(duration_ms=round((time.monotonic() - started) * 1000), outcome=("pass", "fail", "error")[code])
    line = json.dumps(row, sort_keys=True)
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")
    except OSError:
        print("Cannot append installation record. Supply a writable --log path.", file=sys.stderr)
        return 2
    if args.json:
        print(line)
    else:
        print(f"Installation only ({row['profile']}): {row['outcome']}")
        for problem in row["failures"]:
            print("{harness} {item} ({kind}): {detail}".format(**problem))
    return code


if __name__ == "__main__":
    sys.exit(main())
