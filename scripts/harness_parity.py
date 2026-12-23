#!/usr/bin/env python3
"""Check installed files, hook wiring and settings. Never starts an agent session or runs an apply script.

The pure checks take relative source inventories and snapshots of installed files.
They return failures with kind/profile/harness/item/detail, never file contents.
Every difference we detect in those files, wiring or settings goes in failures, so an empty list means none was found.
--live appends one record to harness-parity.jsonl. Exit 0/1/2 = pass/drift/error.

The checker itself writes only that record and changes no setting. Only Codex can say whether it trusts a hook, so --live
starts `codex app-server` in the checked home. That program keeps its own files in ~/.codex: databases (*.sqlite),
installation_id, skills/.system and .tmp (its plugin catalogue). It leaves config.toml and hooks.json alone.
"""
import argparse
import fnmatch
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # leave no cache beside the scripts chezmoi installs
sys.path.append(str(Path(__file__).resolve().parents[1] / "dot_local/user_scripts"))
import executable_codex_trust_hooks as codex_hooks  # noqa: E402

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

HARNESS_MANIFEST = {
    "outputs": OUTPUTS,
    # Filenames alone cannot tell us whether a new fragment is consumed by the right wrappers.
    "instructions": ("AGENTS.md", "hindsight-guidance.md", "profile-personal.md",
                     "profile-work.md", "axon-playbook.md.tmpl"),
    "exempt_seats": ("homelab-chat",),
    "profiles": {
        "personal": dict(variants=tuple(OUTPUTS), skill_roots=tuple(ROOTS), excluded_skills=()),
        WORK: dict(variants=tuple(k for k in OUTPUTS if k != "gemini"),
                   skill_roots=tuple(k for k in ROOTS if k != "gemini"),
                   excluded_skills=("main-inbox", "creating-formal-verification")),
        # Script 20 alone still links skills, including Pi's, even without the Pi binary.
        POD: dict(variants=("claude-main", "claude-worker", "gemini", "pi-agents", "pi-append"),
                  skill_roots=("claude", "agents", "pi", "gemini"), excluded_skills=("using-browse",)),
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
    directory: Path
    names: set[str]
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


FAULTS = (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError, subprocess.SubprocessError)


@contextmanager
def step(name, target):
    """Name the step a fault came from. The innermost step wins. Both names are fixed text, safe to log."""
    try:
        yield
    except FAULTS as exc:
        exc.step = getattr(exc, "step", (name, target))
        raise


def failure(kind, profile, harness, item, detail):
    return dict(kind=kind, profile=profile, harness=harness, item=item, detail=detail)


def brief_names(manifest, roster):
    # The rulebook publishes Main separately. Only fleet roles have seats.json entries.
    fleet = {name + ".md" for name in roster if name not in manifest["exempt_seats"]}
    return fleet | {"main.md"}


def check_manifest(manifest, listings):
    """Exact relative filenames. CONTRACT.md documents the roster and is not a brief."""
    expected = {"instructions": manifest["instructions"],
                "seats": brief_names(manifest, listings["roster"])}
    failures = []
    for group, names in expected.items():
        seen = set(listings[group])
        if group == "seats":
            seen.discard("CONTRACT.md")
        for name in sorted(set(names) ^ seen):
            kind = "undeclared" if name in seen else "missing"
            failures.append(failure(kind, "source", "manifest", f"{group}/{name}", "source inventory differs"))
    skills = listings["skills"]
    if not skills:
        failures.append(failure("missing", "source", "manifest", "skills", "no canonical skills found"))
    for name in sorted(skills):
        entries = {f"{name}/SKILL.md", f"{name}/SKILL.md.tmpl"} & listings["skill_files"]
        if len(entries) != 1:
            failures.append(failure("skill-source", "source", "manifest", f"skills/{name}",
                                    "expected exactly one SKILL.md or SKILL.md.tmpl"))
    for profile, spec in manifest["profiles"].items():
        for name in sorted(set(spec["excluded_skills"]) - skills):
            failures.append(failure("stale-exclusion", profile, "manifest", name, "excluded skill missing from source"))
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
    wanted = skills.names - excluded
    targets = {name: str(skills.directory / name) for name in skills.names}
    by_path = {path: name for name, path in targets.items()}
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
            elif not entry.symlink or entry.target != targets[name]:
                yield failure("skill-target", profile, root, name, "not a symlink to the canonical directory")
            elif not entry.readable:
                yield failure("unreadable", profile, root, name, "cannot read SKILL.md")
        for name, entry in sorted(entries.items()):
            target = by_path.get(entry.target)
            if target in wanted and target != name and target in entries:
                yield failure("alias", profile, root, name, f"also links to {target}")
    for root, entries in skills.roots.items():
        for name, entry in sorted(entries.items()):
            target = Path(entry.target)
            if entry.symlink and target.is_relative_to(skills.directory):
                parts = target.relative_to(skills.directory).parts
                if parts and parts[0] not in skills.names:
                    yield failure("stale-skill", profile, root, name, "links to a removed canonical skill")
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
JUDGE = "claude-judge"
FIZZY = "CLAUDE_CODE_FIZZY_GROVE"
ADVISOR_OFF = "CLAUDE_CODE_DISABLE_ADVISOR_TOOL"
PROVIDERS = ".t3/userdata/settings.json"
MODELS = ".config/agent-harness/seat-models.json"
# `coordinator t3 setup` writes this file and the instance that names it, so a computer without the file needs no such instance.
COORDINATOR = ".local/share/coordinator/t3/settings.json"
RETIRED = {"seat-lead", "seat-builder", "seat-reviewer", "seat-computer",
           "seat-planner", "seat-lead-codex", "seat-builder-codex"}
ADAPTERS = ("agy-seat-", "pi-seat-", "codex-seat-", "cursor-seat-")


def mapping(value):
    return value if isinstance(value, dict) else {}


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
                window=config.get("autoCompactWindow"), setup_mode=config.get("setupMode"), args=args, env=names)


def check_bindings(check, models, instances, defaults, coordinated):
    def binding(label, entry):
        target = mapping(entry).get("instanceId")
        if label == target == "coordinator" and not coordinated:
            return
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

    # Builder and scout stay as model settings even when the roster has no playbook for them.
    required = {"main", "lead", "computer", "coordinator", "builder", "scout"}
    for name in sorted(required - models.keys()):
        binding(name, None)
    for index, (name, entry) in enumerate(models.items()):
        if name in required:
            binding(name, entry)
        elif "instanceId" in mapping(entry):
            binding(f"row[{index}]", entry)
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


def check_homelab(check, fleet, instance, servers):
    flags = launch_options(instance["args"])
    check(ADVISOR_OFF in instance["env"], CHAT, ADVISOR_OFF)
    check(flags.get("--settings") == [str(fleet / "seat-homelab-chat.json")], CHAT, "--settings")
    check(flags.get("--strict-mcp-config") == [], CHAT, "--strict-mcp-config")
    check(flags.get("--mcp-config") == [str(fleet / "mcp-homelab-chat.json")], CHAT, "--mcp-config")
    check(set(servers) == {"hindsight"}, CHAT, "mcpServers", "expected only hindsight")


def compare_t3_instances(profile, home, instances, models, coordinator, installed, expected, servers, *, linux, coordinated):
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
    coordinated = coordinated or "coordinator" in instances
    check_bindings(check, models, instances, defaults, coordinated)
    # The pod installs neither Codex nor Cursor. A seat bound to one of them still needs it enabled.
    required = {name: name for name in sorted(defaults - ({"codex", "cursor"} if profile == POD else set()))}
    if coordinated:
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
        if key == "codex":
            # T3 uses the existing home when setupMode is omitted.
            check(inst["setup_mode"] != "managed", key, "setupMode", "managed Codex ignores ~/.codex")
        elif key == "coordinator":
            check(inst["name"] == "Claude (coordinator)", key, "displayName")
            check(coordinator is not None, key, "--settings", "expected one readable settings file")
        elif key == SCOUT:
            paths = launch_options(inst["args"]).get("--settings")
            if paths != [str(fleet / "seat-scout.json")] or installed[SCOUT] is None:
                check(False, SCOUT, "--settings", "expected the installed seat-scout.json")
                continue
        elif key == CHAT:
            check_homelab(check, fleet, inst, servers)
        elif key == JUDGE:
            args = ["--bare", "--settings", str(fleet / "judge.json"), "--tools", "NoTools",
                    "--disallowedTools", "mcp__t3-code", "--strict-mcp-config", "--mcp-config",
                    str(fleet / "mcp-scout.json"), "--disable-slash-commands"]
            check(inst["args"] == args, key, "launchArgs")
        if key in (SCOUT, CHAT):
            check(installed[key] == expected[key], key, "settings", "installed policy differs from source")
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


def bundle_files(folder):
    return {str(p.relative_to(folder)) for p in folder.rglob("*")
            if "__pycache__" not in p.parts and p.suffix != ".pyc"
            and (p.is_file() or p.is_symlink())}


def inventory(base):
    listings = {"roster": read_roster(base / "seats"),
                "seats": {p.name for p in (base / "seats").glob("*.md") if p.is_file()}}
    for group, key in (("instructions", "instructions"), ("skills", "skill_files")):
        listings[key] = bundle_files(base / "canonical" / group)
    skills = base / "canonical/skills"
    listings["skills"] = {p.name for p in skills.iterdir() if p.is_dir() and p.name != "__pycache__"}
    return listings


def expected_outputs(source, profile, execute, variants):
    """Assemble canonical bytes in declared order. Only take static prose from the wrapper of a requested output."""
    directory = source / SOURCE / "canonical/instructions"
    agents = (directory / "AGENTS.md").read_text()
    if profile != WORK:  # as .chezmoitemplates/common_instructions does
        agents = re.sub(r"Advisor tool\. .*\n\n", "", agents)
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
    pi = source / "dot_pi/private_agent"

    # These sections contain no template actions, and are outside the canonical fragments.
    def claude():
        text = (source / ".chezmoitemplates/claude_instructions").read_text()
        return re.sub(r"\{\{(?:- )?/\*.*?\*/(?:\}\}| -\}\}\s*)", "", text, flags=re.S).split("{{", 1)[0]

    def cursor():
        header = (source / "dot_cursor/rules/agent-harness.mdc.tmpl").read_text().split("\n---\n", 1)[0]
        return header + "\n---\n\n" + common + "\n"

    def pi_agents():
        authority = (pi / "literal_AGENTS.md.tmpl").read_text().split("\n## Authority\n", 1)[1]
        return ("# Home agent instructions (Pi global)\n\n" + agents + "\n\n" + pi_policy
                + "\n\n## Authority\n" + authority)

    build = {
        "claude-main": lambda: claude() + common,
        "claude-worker": lambda: claude() + agents + "\n\n" + policy,
        "codex": lambda: BEGIN + "\n" + common + END + "\n",
        "cursor": cursor,
        "gemini": lambda: common,
        "pi-agents": pi_agents,
        "pi-append": lambda: (pi / "APPEND_SYSTEM.md.tmpl").read_text().split("{{", 1)[0] + guide,
    }
    return {variant: build[variant]() for variant in variants}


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


def snapshot_skills(home, enabled, imports, names):
    canonical = home / SHARE / "canonical"
    directory = (canonical / "skills").resolve()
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
            data = read_bytes(path / "SKILL.md") if path.name in names and target == str(directory / path.name) else None
            entries[path.name] = Skill(target, path.is_symlink(), data is not None,
                                       hashlib.sha256(data).hexdigest() if data is not None else "")
    return Skills(directory, names, roots, enabled, (canonical / "mcp" / MARKER).is_file(), imports)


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


def antigravity_links(home, profile):
    # T3 sets GEMINI_HOME to the instance directory. Check only the bridge links.
    instance = hashlib.sha256(b"antigravity").hexdigest()
    config = home / ".t3/userdata/providers/antigravity" / instance / "config"
    for name in ("hooks.json", "mcp_config.json"):
        link = config / name
        target = home / ".gemini/config" / name
        if not (link.is_symlink() and link.is_file() and link.resolve() == target.resolve()):
            yield failure("t3", profile, "antigravity", "config/" + name, f"expected a link to ~/.gemini/config/{name}")


def inspect_t3(home, profile, deployment, required, row, execute):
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
    mcp = mapping(json_object(fleet / "mcp-homelab-chat.json")) if linux else {}
    row["t3_checked"] = True
    if instances.get("antigravity", {}).get("enabled") is True:
        row["failures"].extend(antigravity_links(home, profile))
    seats = (SCOUT, CHAT) if linux else (SCOUT,)
    installed = {key: json_object(fleet / f"{key}.json") for key in seats}
    paths = {f"dot_claude/fleet/{key}.json.tmpl": key for key in seats}
    expected = {paths[path]: json.loads(text) for path, text in render_files(paths, execute).items()}
    row["failures"].extend(compare_t3_instances(profile, home, instances, models, coordinator_settings(instances),
                                               installed, expected, mapping(mcp.get("mcpServers")), linux=linux,
                                               coordinated=(home / COORDINATOR).is_file()))


def render_files(paths, execute):
    request = "".join('{{ includeTemplate ' + json.dumps(str(p)) + ' . | toJson }}\n' for p in paths)
    return dict(zip(paths, map(json.loads, execute(request).splitlines()), strict=True)) if request else {}


def check_skill_files(source, home, profile, files, execute):
    """Render templates together, then compare each skill and its supporting files byte for byte."""
    excluded = HARNESS_MANIFEST["profiles"][profile]["excluded_skills"]
    paths = [Path(name) for name in sorted(files) if name.partition("/")[0] not in excluded]
    folder = Path("canonical/skills")
    contents = render_files([SOURCE / folder / p for p in paths if p.suffix == ".tmpl"], execute)
    expected_files = set()
    for path in paths:
        dest = path.with_name(path.name.removeprefix("executable_").removesuffix(".tmpl"))
        expected_files.add(str(dest))
        actual = read_bytes(home / SHARE / folder / dest)
        if actual is None and dest.parts[1:] == ("SKILL.md",):
            # Each consuming root already reports its missing or unreadable entry point.
            continue
        src = SOURCE / folder / path
        expected = contents[src].encode() if src in contents else (source / src).read_bytes()
        if actual != expected:
            yield failure("skill-file", profile, "canonical", str(dest), "missing or different installed bytes")

    for name in sorted({p.parts[0] for p in paths if len(p.parts) > 1}):
        for file in sorted(bundle_files(home / SHARE / folder / name)):
            if f"{name}/{file}" not in expected_files:
                yield failure("stale-file", profile, "canonical", f"{name}/{file}", "removed from skill source")


HOOK_MODIFIERS = {
    "claude": ("dot_claude/modify_settings.json.tmpl", ".claude/settings.json"),
    "codex": ("dot_codex/modify_hooks.json.tmpl", ".codex/hooks.json"),
    "cursor": ("dot_cursor/modify_hooks.json.tmpl", ".cursor/hooks.json"),
    "gemini": ("dot_gemini/config/modify_hooks.json.tmpl", ".gemini/config/hooks.json"),
}
# Lead turn-end belongs to a role, so check its installation but never require it across defaults.
# Pi extension -> (event, script names in the other harnesses' managed commands).
GUARDS = {
    "refuse-pattern-kill": ("pretooluse", ("refuse_pattern_kill.py", "shell_guard.py", "antigravity_guard.py")),
    "browse-only": ("pretooluse", ("browse_only_hook.py", "browse_only_guard.py", "browse_only_antigravity.py")),
    "shartifact-vouch": ("pretooluse", ("shartifact_vouch_gate.py", "vouch_adapter.py")),
    "agent-check": ("stop", ("bin/agent-check", "cursor_agent_check.py", "antigravity_agent_check.py")),
}
PI_EXTENSIONS = Path("dot_pi/private_agent/extensions")
# Spell no installed guard file out from the home folder in this script: the browse-only guard then refuses to let an agent run it.


def hook_files(source, profile, variants):
    """Source -> installed path. The profile gates are checked against chezmoi managed."""
    files = {}
    excluded = set()
    if "gemini" not in variants:
        excluded.update(("antigravity_guard.py", "browse_only_antigravity.py", "antigravity_agent_check.py"))
    if profile == WORK:
        excluded.update(("caller_limits.py", "pr_plane_key.py", "shartifact_vouch_gate.py", "vouch_adapter.py", "t3_text_gate.py", "t3_text_leak.py"))
    if profile in (WORK, POD):
        excluded.add("cursor_agent_check.py")
    if profile in (WORK, POD) or sys.platform != "linux":
        excluded.add("check_files_watch.py")   # the look runs on the personal desktop only
    for name in sorted(bundle_files(source / SOURCE / "hooks")):
        dest = name.removeprefix("executable_").removesuffix(".tmpl")
        if dest not in excluded:
            files[SOURCE / "hooks" / name] = SHARE / "hooks" / dest
    if "cursor" in variants:
        for path in sorted((source / "dot_cursor/hooks").glob("executable_*.py")):
            files[path.relative_to(source)] = Path(".cursor/hooks") / path.name.removeprefix("executable_")
    # A whole folder on the list of the checks' own files: every file chezmoi installs there is compared, not only index.ts.
    protected = {entry["path"] for entry in tomllib.loads((source / ".chezmoidata.toml").read_text())["checkFiles"]["files"]}
    if profile != WORK:
        files[Path("dot_local/bin/executable_agent-check")] = Path(".local/bin/agent-check")
    for extension in (*GUARDS, "lead-turn-end"):
        if profile == WORK and extension in ("agent-check", "shartifact-vouch"):
            continue
        names = {"index.ts", "config.json.tmpl"} if extension == "lead-turn-end" else {"index.ts"}
        if f".pi/agent/extensions/{extension}/" in protected:
            names |= {name for name in bundle_files(source / PI_EXTENSIONS / extension) if ".test." not in name}
        for name in sorted(names):
            files[PI_EXTENSIONS / extension / name] = Path(".pi/agent/extensions") / extension / name.removesuffix(".tmpl")
    return files


def pi_switched_off(home, path):
    """Whether a `-path` or `!glob` in Pi's settings names this extension file. A doubtful glob, or one that a `+path` undoes, counts too."""
    base = home / ".pi/agent"
    entries = mapping(json_object(base / "settings.json")).get("extensions") or ()
    patterns = [re.sub(r"\{.*?\}", "*", re.sub("^~", str(home), entry[1:])).removeprefix("./")
                for entry in entries if isinstance(entry, str) and entry[:1] in ("!", "-")]
    return any(fnmatch.fnmatchcase(str(name), pattern) for pattern in patterns for name in (path, path.relative_to(base), path.name))


def modify_hooks(script, installed):
    """Run only the repository's JSON transformer in scratch space. Never run installed commands."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "modify.sh"
        path.write_text(script)
        env = dict(HOME=tmp, TMPDIR=tmp, PATH=os.environ["PATH"])
        result = subprocess.run(["sh", path], input=json.dumps(installed).encode(), capture_output=True,
                                cwd=tmp, env=env, timeout=10, check=True)
        return json.loads(result.stdout)


def hook_groups(harness, doc):
    if harness == "gemini":
        # Antigravity owns whole named entries, including their enabled flags.
        return {name: [entry] for name, entry in doc.items()}
    return mapping(doc.get("hooks"))


def normalized(groups):
    # Installers can move a user's group past our groups without changing any wiring.
    return {event: sorted(json.dumps(g, sort_keys=True) for g in entries)
            for event, entries in groups.items() if isinstance(entries, list) and entries}


def codex_trust_event(event):
    """Codex stores PascalCase hook events as snake_case in hooks.state."""
    return re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()


def trusted_hooks(answer):
    """Codex's hooks/list answer as {hook key: whether Codex runs that hook}."""
    return {hook["key"]: hook["trustStatus"] in ("trusted", "managed") and hook.get("enabled") is not False
            for entry in answer["data"] for hook in entry["hooks"]}


def codex_trust(home):
    """Ask Codex which hooks it will run: {hook key: trusted}. None when no Codex program answers."""
    env = dict(os.environ, HOME=str(home), CODEX_HOME=str(home / ".codex"))
    for program in codex_hooks.codex_candidates():
        try:
            server = codex_hooks.Server(program, env)
        except (OSError, ValueError, RuntimeError):
            continue
        try:
            return trusted_hooks(server.call("hooks/list", {"cwds": [str(home)]}))
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            continue
        finally:
            server.close()
    return None


# Antigravity shows a hook every tool call, so a guard that also judges files and MCP calls must listen to all of them.
EVERY_TOOL = {"browse-only", "shartifact-vouch"}


def commands(harness, event, group):
    if harness == "gemini":
        if group.get("enabled") is True:
            for key in ("PreToolUse", "Stop"):
                for entry in group.get(key, []):
                    yield from commands("nested", key, entry)
        return
    for handler in group.get("hooks", [group]):
        yield event.lower(), handler.get("command", ""), group.get("matcher")


def wired_guards(harness, event, group, scripts):
    """The guards one installed group runs, counting only installed scripts and a guard that sees every tool it judges."""
    for action, command, matcher in commands(harness, event, group):
        for guard, (target, markers) in GUARDS.items():
            if harness == "gemini" and guard in EVERY_TOOL and matcher != "*":
                continue
            if action == target and any("/" + name in command and Path(name).name in scripts for name in markers):
                yield guard


def check_wiring(home, profile, harness, script, scripts, guards, ask_codex=codex_trust):
    path = home / HOOK_MODIFIERS[harness][1]
    doc = json_object(path)
    if doc is None or doc.get("disableAllHooks"):
        yield failure("hooks", profile, harness, "wiring", "missing, unreadable or disabled")
        return
    # The empty install supplies exact matchers and commands. Replaying over the installed
    # entries catches obsolete hooks removed by the installer, while preserving user additions.
    hooks = doc if harness == "gemini" else {"hooks": doc.get("hooks", {})}
    with step("run the hook installer", HOOK_MODIFIERS[harness][0]):
        expected = hook_groups(harness, modify_hooks(script, {}))
    if not expected:
        raise ValueError("empty hook render")
    actual = hook_groups(harness, hooks)
    try:
        updated = hook_groups(harness, modify_hooks(script, hooks))
    except subprocess.CalledProcessError:
        yield failure("hooks", profile, harness, "wiring", "invalid installed hooks")
        return
    drift = normalized(updated) != normalized(actual)
    trust = ask_codex(home) if harness == "codex" else {}
    if trust is None:
        yield failure("hook-trust", profile, harness, "trust", "could not be confirmed: no Codex program answered")
    for event, groups in expected.items():
        entries = actual.get(event)
        for group in groups:
            if not isinstance(entries, list) or entries.count(group) != 1:
                drift = True
                continue
            if harness == "codex" and trust is not None:
                name = codex_trust_event(event)
                for index in range(len(group["hooks"])):
                    if not trust.get(f"{path}:{name}:{entries.index(group)}:{index}"):
                        yield failure("hook-trust", profile, harness, event, "Codex does not trust the installed hook, so it skips it")
            guards.update(wired_guards(harness, event, group, scripts))
    if drift:
        yield failure("hooks", profile, harness, "wiring", "managed hooks missing, stale or changed")


def guard_failures(profile, table):
    required = set().union(*table.values())
    for harness, guards in table.items():
        for guard in sorted(required - guards):
            yield failure("guard", profile, harness, guard, "guard of another default is missing or does not see every tool it judges")


def check_hooks(source, home, profile, variants, execute):
    files = hook_files(source, profile, variants)
    modifiers = {name: src for name, (src, _) in HOOK_MODIFIERS.items()
                 if name == "claude" or name in variants}
    rendered = render_files([*modifiers.values(), *(p for p in files if p.suffix == ".tmpl")], execute)
    table = {"pi": set()}
    scripts = set()
    for src, dest in files.items():
        expected = rendered[src].encode() if src in rendered else (source / src).read_bytes()
        executable = src.name.startswith("executable_")
        if read_bytes(home / dest) != expected or (executable and not os.access(home / dest, os.X_OK)):
            yield failure("hook-file", profile, "pi" if PI_EXTENSIONS in src.parents else "hooks",
                          str(dest), "missing, changed or not executable")
        elif PI_EXTENSIONS in src.parents and src.parent.name in GUARDS:
            table["pi"].add(src.parent.name)
            if pi_switched_off(home, home / dest):
                yield failure("guard", profile, "pi", src.parent.name, "switched off by the extensions list in Pi's settings")
        else:
            scripts.add(dest.name)
    for harness, src in modifiers.items():
        table[harness] = set()
        yield from check_wiring(home, profile, harness, rendered[src], scripts, table[harness])
    yield from guard_failures(profile, table)


def digest(pairs):
    """SHA256 over sorted (relative name, SHA256 hex) pairs, encoded as compact JSON."""
    return hashlib.sha256(json.dumps(sorted(pairs), separators=(",", ":")).encode()).hexdigest()


def inspect_installation(args, row):
    source, home = args.source.resolve(), args.home.resolve()
    for name, folder in (("--source", source), ("--home", home)):
        with step("open the folder", name):
            if not folder.is_dir():
                raise FileNotFoundError
    rev = subprocess.run(["git", "-C", source, "rev-parse", "--verify", "HEAD"], capture_output=True)
    if rev.returncode == 0:
        row["source_rev"] = rev.stdout.decode().strip()
    with step("read the profile", "chezmoi configuration"):
        profile, enabled, imports, deployment = settings(source, home, args.profile)
    row["profile"] = profile
    manifest = HARNESS_MANIFEST
    base = source / SOURCE
    with step("list the source", str(SOURCE)):
        listings = inventory(base)
    row["failures"] = check_manifest(manifest, listings)
    if row["failures"]:
        row["skipped_variants"] = dict.fromkeys(OUTPUTS, "invalid source inventory")
        return
    variants, skipped = selection(manifest, profile, enabled)

    def execute(text):
        return render(source, home, text, {"profile": "personal" if profile == POD else profile})

    with step("render the instructions", str(SOURCE / "canonical/instructions")):
        expected = expected_outputs(source, profile, execute, variants)
    actual = {}
    for variant in variants:
        data = read_bytes(home / OUTPUTS[variant])
        if data is not None:
            actual[variant] = data.decode(errors="surrogateescape")
    skills = snapshot_skills(home, enabled, imports, listings["skills"])
    seats = (snapshot_seats(base / "seats", home / SHARE / "seats", listings["roster"])
             if profile != WORK else Seats({}, {}, {}, {}))
    spec = manifest["profiles"][profile]
    row.update(checked_variants=variants, skipped_variants=skipped,
               skills_digest=digest((root + "/" + name, skill.digest) for root in spec["skill_roots"]
                                    if root != "gemini" or enabled
                                    for name, skill in skills.roots[root].items()
                                    if name in skills.names and name not in spec["excluded_skills"]),
               briefs_digest=digest((name, hashlib.sha256(data).hexdigest())
                                    for name, data in seats.installed.items() if data is not None),
               failures=compare_parity(manifest, profile, expected, actual, skills, seats))
    with step("check the skills", str(SOURCE / "canonical/skills")):
        row["failures"].extend(check_skill_files(source, home, profile, listings["skill_files"], execute))
    with step("check the hooks", str(SOURCE / "hooks")):
        row["failures"].extend(check_hooks(source, home, profile, variants, execute))
    with step("check T3", PROVIDERS):
        inspect_t3(home, profile, deployment, args.require_t3, row, execute)


def fault(profile, exc):
    """The record of a step that broke. Tool errors may contain resolved work data, so it holds no message and no stderr."""
    name, target = getattr(exc, "step", ("compare the installation", "installed files"))
    return failure("runtime", profile, target, name, type(exc).__name__ + "; run this step by hand to see its message")


def main():
    parser = argparse.ArgumentParser(description="Check installed instructions, skills, briefs, hooks and T3 settings.")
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
    except FAULTS as exc:
        row["failures"].append(fault(row["profile"], exc))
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
