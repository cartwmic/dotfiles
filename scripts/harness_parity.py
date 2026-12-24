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
        "personal": dict(variants=tuple(k for k in OUTPUTS if k != "claude-worker"), skill_roots=tuple(ROOTS), excluded_skills=()),
        WORK: dict(variants=tuple(k for k in OUTPUTS if k != "gemini"),
                   skill_roots=tuple(k for k in ROOTS if k != "gemini"),
                   excluded_skills=("main-inbox", "creating-formal-verification")),
        # Script 20 alone still links skills, including Pi's, even without the Pi binary.
        POD: dict(variants=("claude-main", "gemini", "pi-agents", "pi-append"),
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


FAULTS = (OSError, ValueError, re.error, KeyError, IndexError, TypeError, AttributeError, RecursionError, subprocess.SubprocessError)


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


CLAUDE = "claudeAgent"  # the one Claude set-up in T3
PROVIDERS = ".t3/userdata/settings.json"
MODELS = ".config/agent-harness/seat-models.json"
FLEET = Path(".claude/fleet")  # settings files of the separate Claude set-ups; only the work computer still has them
FIZZY = "CLAUDE_CODE_FIZZY_GROVE"
OLD_SET_UP = re.compile(r"coordinator|claude-judge|pi-lead|(?:(?:agy|pi|codex|cursor)-)?seat-.*")


def mapping(value):
    return value if isinstance(value, dict) else {}


def provider_snapshot(provider):
    config = mapping(provider.get("config"))
    env = provider.get("environment")
    entries = env if isinstance(env, list) else []
    names = {entry["name"] for entry in entries if isinstance(mapping(entry).get("name"), str)}
    return dict(driver=provider.get("driver"), enabled=provider.get("enabled"),
                window=config.get("autoCompactWindow"), setup_mode=config.get("setupMode"), env=names)


def separate_set_ups(instances):
    """The names of the set-ups that must not exist: every Claude one besides the shared one, and the old ones of any harness."""
    return [name for name, inst in sorted(instances.items())
            if name != CLAUDE and (OLD_SET_UP.fullmatch(name) or inst["driver"] == CLAUDE)]


def set_up_failures(profile, instances):
    """Name each one, so a person can find it. An odd name could hold anything, so it is not copied into the record."""
    for name in separate_set_ups(instances):
        label = name if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) else "a set-up with an unusual name"
        yield failure("t3", profile, label, "separate set-up", "T3 has one Claude set-up, claudeAgent; take this one out")


def fleet_failures(profile, paths):
    """`paths`: what chezmoi would install (the pull request check), or our files found in a home (--live)."""
    for path in sorted(paths):
        if Path(path).is_relative_to(FLEET):
            yield failure("fleet-file", profile, "claude", str(path), "a settings file of a separate Claude set-up; only the work computer has these")


def check_bindings(check, models, instances, defaults):
    def binding(label, entry):
        target = mapping(entry).get("instanceId")
        target = target if isinstance(target, str) else None
        instance = instances.get(target, {})
        check(target in defaults and instance.get("driver") == target and instance.get("enabled") is True,
              "seat-models", label, "expected an enabled default set-up matching its driver")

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


def compare_t3_instances(profile, instances, models, *, linux):
    """Compare installed snapshots only."""
    failures = []
    if profile == WORK:
        return failures

    def check(ok, instance, item, detail="missing or different from managed policy"):
        if not ok:
            failures.append(failure("t3", profile, instance, item, detail))

    defaults = {CLAUDE, "codex", "antigravity", "cursor"}
    if linux and profile != POD:
        defaults.add("pi")
    check_bindings(check, models, instances, defaults)
    # No pod has Cursor, and only the agent host has Codex. A seat bound to one of them still needs it enabled.
    for key in sorted(defaults - ({"codex", "cursor"} if profile == POD else set())):
        inst = instances.get(key)
        if inst is None:
            check(False, key, "providerInstances", "expected managed instance")
            continue
        check(inst["enabled"] is True, key, "enabled")
        check(inst["driver"] == key, key, "driver")
        if key == CLAUDE:
            check(inst["window"] == "500000", key, "autoCompactWindow")
            check(FIZZY in inst["env"], key, FIZZY)
        elif key == "codex":
            # T3 uses the existing home when setupMode is omitted.
            check(inst["setup_mode"] != "managed", key, "setupMode", "managed Codex ignores ~/.codex")
    failures.extend(set_up_failures(profile, instances))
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


def antigravity_links(home, profile):
    # T3 sets GEMINI_HOME to the instance directory. Check only the bridge links.
    instance = hashlib.sha256(b"antigravity").hexdigest()
    config = home / ".t3/userdata/providers/antigravity" / instance / "config"
    for name in ("hooks.json", "mcp_config.json"):
        link = config / name
        target = home / ".gemini/config" / name
        if not (link.is_symlink() and link.is_file() and link.resolve() == target.resolve()):
            yield failure("t3", profile, "antigravity", "config/" + name, f"expected a link to ~/.gemini/config/{name}")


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
    row["t3_checked"] = True
    if instances.get("antigravity", {}).get("enabled") is True:
        row["failures"].extend(antigravity_links(home, profile))
    row["failures"].extend(compare_t3_instances(profile, instances, models, linux=deployment["os"] == "linux"))


def written_set_ups(script):
    """The set-ups this checkout's T3 settings script writes into a new settings file."""
    providers = mapping(modify_json(script, {"providerInstances": {CLAUDE: {"driver": CLAUDE}}}).get("providerInstances"))
    return {key: provider_snapshot(mapping(value)) for key, value in providers.items()}


def left_fleet_files(source, home):
    """Our files still in ~/.claude/fleet. A file of someone else's there is theirs."""
    ours = {name.removesuffix(".tmpl") for name in bundle_files(source / "dot_claude/fleet")} | {"judge.json"}
    return [FLEET / name for name in ours if (home / FLEET / name).exists()]


def render_files(paths, execute):
    request = "".join('{{ includeTemplate ' + json.dumps(str(p)) + ' . | toJson }}\n' for p in paths)
    return dict(zip(paths, map(json.loads, execute(request).splitlines()), strict=True)) if request else {}


BARE_COLON = re.compile(r"""^[\w-]+: +[^\s"'|>\[{].*: """, re.M)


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
        if dest.parts[1:] == ("SKILL.md",) and BARE_COLON.search(expected.decode().split("\n---", 1)[0]):
            yield failure("skill-file", profile, "canonical", str(dest), "a header value with ': ' in it needs quotes: Pi leaves the skill out without a word")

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
# Every check of ours. When one harness has a check, every harness of that profile must have it, for every tool the check judges and the
# harness has, or LACKS says why not.
# Check -> (event, script names in the hook commands, kinds of tool it judges). Text in place of the kinds: the check needs a hook that is
# shown exactly that ("*" is everything). In Pi a check is the extension of that name.
GUARDS = {
    "refuse-pattern-kill": ("pretooluse", ("refuse_pattern_kill.py", "shell_guard.py", "antigravity_guard.py"), ("shell", "search")),
    "browse-only": ("pretooluse", ("browse_only_hook.py", "browse_only_guard.py", "browse_only_antigravity.py"), ("shell", "read", "server")),
    # The same scripts also guard the files of the checks (check_files.py). In Pi it is the browse-only extension.
    "protected-files": ("pretooluse", ("browse_only_hook.py", "browse_only_guard.py", "browse_only_antigravity.py"), ("shell", "edit", "delete")),
    "shartifact-vouch": ("pretooluse", ("shartifact_vouch_gate.py", "vouch_adapter.py"), ("shell", "edit", "page")),
    "t3-text-gate": ("pretooluse", ("t3_text_gate.py",), ("public-text",)),
    "caller-limits": ("pretooluse", ("caller_limits.py",), "*"),
    "agent-check": ("stop", ("bin/agent-check", "cursor_agent_check.py", "antigravity_agent_check.py"), "*"),
    "role-reminder": ("sessionstart", ("caller_limits.py",), "compact"),
}
# The server tools our checks judge, as (server, tool). The first stands for the check that looks at every tool of every server.
SERVER_TOOLS = {
    "server": (("any-server", "any_tool"),),
    "page": (("shartifacts", "create_artifact"), ("shartifacts", "update_artifact"), ("plane", "page")),
    "public-text": tuple(("t3-code", tool) for tool in ("pull_request_create", "pull_request_update", "pull_request_respond", "pull_request_review", "create_issue", "comment_on_issue")),
}


def server_tools(form, *others):
    """Every server tool by the name one harness gives it, and the tools of that harness that can call any of them."""
    return {kind: (*(form.format(server, tool) for server, tool in tools), *others) for kind, tools in SERVER_TOOLS.items()}


# The tools each harness has, by the names it gives its hooks. A kind that is not here is a tool the harness does not have: Codex reads and
# searches with its shell, Pi's own search tools are off, and only Cursor has a tool that deletes. For Pi: what the extension's code must name.
TOOLS = {
    "claude": {"shell": ("Bash", "Monitor"), "search": ("Glob", "Grep"), "read": ("Read",), "edit": ("Write", "Edit", "NotebookEdit"), **server_tools("mcp__{}__{}")},
    # Codex writes an underscore in the name of T3's server.
    "codex": {"shell": ("Bash",), "edit": ("apply_patch",), **server_tools("mcp__{}__{}"),
              "public-text": tuple("mcp__t3_code__" + tool for _, tool in SERVER_TOOLS["public-text"])},
    "cursor": {"shell": ("Shell",), "search": ("Grep",), "read": ("Read",), "edit": ("Write",), "delete": ("Delete",), **server_tools("MCP:{1}", "CallDynamicTool")},
    "gemini": {"shell": ("run_command",), "search": ("grep_search", "find_by_name"), "read": ("read_file",), "edit": ("write_file", "edit_file"),
               **server_tools("mcp_{}_{}", "call_mcp_tool", "mcp_t3-code_tool_call")},
    "pi": {"shell": ('"bash"',), "read": ('"read"',), "edit": ('"write"', '"edit"'), **server_tools("mcp__{}__{}"), "server": ('"mcp__"',),
           "public-text": tuple(tool for _, tool in SERVER_TOOLS["public-text"])},
}
PI_TOOLS = {name for names in TOOLS["pi"].values() for name in names}
# Names in our matchers for a tool the harness does not have (any more).
NO_TOOL = {"claude": {"MultiEdit"}, "cursor": {"Edit"}}
# What a harness lacks today, and why. An entry for something it has fails too, so the list cannot go stale.
# "Open" is a gap that can be closed. Anything else is a gap we accept. An entry goes when the check is shown the tool AND its script judges it:
# this file sees only the first.
NO_JOBS = "Read-only jobs never start here: the job starter takes only Claude Code and Antigravity for them."
SEARCH = "Open, small. Its own search tool is not shown to the check, so a search over the whole home folder can slow the computer."
LACKS = {
    "claude": {
        "shartifact-vouch/Monitor": "Open, small. The Monitor tool also runs commands, and the page check is shown only the Bash tool. Its script skips Monitor too, so both need the change.",
    },
    "codex": {
        "protected-files/apply_patch": "Open, the first to close. Its edit tool can change the files of our checks; only its shell commands are looked at.",
        "shartifact-vouch/apply_patch": "Open, close it with the one above. Its edit tool can make the file that switches the page check off.",
        "browse-only/mcp__any-server__any_tool": "Open. Codex can hook server tools (mcp__...).",
        "caller-limits": NO_JOBS,
        "role-reminder": "Open. Codex starts a SessionStart hook after it shortens a history.",
    },
    "cursor": {
        "protected-files/Delete": "Open. Its delete tool can remove the files of our checks; its edits and shell commands are looked at.",
        "refuse-pattern-kill/Grep": SEARCH,
        "caller-limits": NO_JOBS,
        "role-reminder": "Cursor's hook for a shortened history shows the user a message; its text never reaches the agent.",
    },
    "gemini": {
        "refuse-pattern-kill/grep_search": SEARCH,
        "refuse-pattern-kill/find_by_name": SEARCH,
        "role-reminder": "Antigravity documents no hook that says a history was shortened.",
    },
    "pi": {
        "caller-limits": NO_JOBS,
        "role-reminder": "Open. A Pi extension can see that a history was shortened.",
    },
}
# Scripts in our hook commands, and Pi extensions, that are no check every harness needs. A new one must be named here or in GUARDS.
# "event script" is a script of a check, on an event that is not the check itself.
NOT_GUARDS = {
    "lead-turn-end": "belongs to a role, on the work computer only",
    "lead_turn_end.py": "the same, in Claude Code",
    "afteragentresponse cursor_agent_check.py": "keeps the reply for the check at the end of the turn, which does not get it in Cursor",
    "coordinator-helper-gate": "the work computer's coordinator only",
    "axon-playbook": "the work computer's coordinator only",
    "playbook-context": "the same, in Claude Code",
    "hook.ts": "the coordinator's own hooks, where its checkout is",
    "hindsight": "recalls memory by itself; elsewhere the agent calls the memory tools, as the instructions say",
    "openrouter-gate": "for a model service that only Pi uses",
    "claude-compat-guard": "for the way Pi reaches Claude models",
    "catalog-overlay-nudge": "for Pi's own model list",
    "auto-compact": "Pi's own way to shorten a history",
    "bash-default-timeout": "Pi's shell has no time limit of its own",
    "goal": "a command for Pi", "inspect-prompt": "a command for Pi", "passage-review": "a command for Pi",
    "learnings-monitor": "off unless asked for", "subagent": "settings of a Pi package", "system-one": "notes on a Pi package",
    "web-search": "a tool Pi does not bring along", "winnow-local": "a tool for Pi",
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
        excluded.update(("caller_limits.py", "homelab_chat_allowlist.py", "pr_plane_key.py", "shartifact_vouch_gate.py", "vouch_adapter.py", "t3_text_gate.py", "t3_text_leak.py", "t3_text_header.py"))
    if profile in (WORK, POD):
        excluded.add("cursor_agent_check.py")
    if profile == POD or sys.platform != ("darwin" if profile == WORK else "linux"):
        excluded.add("check_files_watch.py")   # the look runs on the personal desktop only; the work Mac has the script for its message sender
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
        if profile == WORK and extension in ("agent-check", "shartifact-vouch", "t3-text-gate") or not (source / PI_EXTENSIONS / extension).is_dir():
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


def modify_json(script, installed):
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


def judged(guard, harness):
    """The tools of a harness that a check must be shown."""
    kinds = GUARDS[guard][2]
    return set() if isinstance(kinds, str) else {name for kind in kinds for name in TOOLS[harness].get(kind, ())}


def items(guard, names):
    """What the table holds for a check: one entry for each tool it is shown."""
    return {guard + "/" + name.strip('"') for name in names}


def required(guard, harness):
    return {guard} if isinstance(GUARDS[guard][2], str) else items(guard, judged(guard, harness))


def commands(harness, event, group):
    if harness == "gemini":
        if group.get("enabled") is True:
            for key, entries in group.items():
                for entry in entries if isinstance(entries, list) else ():
                    yield from commands("nested", key, entry)
        return
    for handler in group.get("hooks", [group]):
        yield event.lower(), handler.get("command", ""), group.get("matcher")


def lets(matcher, name):
    return matcher in (None, "", "*") or bool(re.fullmatch(matcher, name))


def in_command(guard, command):
    return [Path(name).name for name in GUARDS[guard][1] if "/" + name in command]


def wired_guards(harness, event, group, scripts):
    """What one installed group checks, counting only installed scripts and the tools it is shown."""
    for action, command, matcher in commands(harness, event, group):
        for guard, (target, _, kinds) in GUARDS.items():
            if action == target and scripts & set(in_command(guard, command)):
                if isinstance(kinds, str):
                    yield from [guard] if lets(matcher, kinds) else ()
                else:
                    yield from items(guard, [name for name in judged(guard, harness) if lets(matcher, name)])


def alternatives(matcher):
    """Every name or pattern that a matcher joins with `|`."""
    text = matcher.removeprefix("^").removesuffix("$").replace("(?:", "(")
    group = re.search(r"\(([^()?][^()]*)\)", text)
    if group:
        return {name for part in group[1].split("|") for name in alternatives(text[:group.start()] + part + text[group.end():])}
    return set(text.split("|"))


# A matcher of ours holds plain tool names (T3's server in both spellings) or stands for every server. Any other pattern is reported: nobody can
# read from it which tools it lets in.
PLAIN, EVERY_SERVER = re.compile(r"(?:[\w:-]|\[-_\])+"), {"mcp__.*", "MCP:.*"}
SHOWN = "it is shown {} here: name that tool in TOOLS, and its kind for this check in GUARDS"


def unnamed(harness, event, group):
    """(name, what to do) for a hook of ours that no list here names: then nobody has said which harnesses need it, or for which tools."""
    for action, command, matcher in commands(harness, event, group):
        guards = [guard for guard in GUARDS if GUARDS[guard][0] == action and in_command(guard, command)]
        scripts = set(re.findall(r"[\w-]+\.(?:py|sh|ts|js|mjs)\b|(?<=\w/bin/)(?<!/usr/bin/)[\w-]+", command)) or {f"a {action} hook without a script"}
        known = {name for guard in guards for name in in_command(guard, command)}
        yield from ((name, "a new check: name it in GUARDS or NOT_GUARDS")
                    for name in scripts - known if not {name, f"{action} {name}"} & set(NOT_GUARDS))
        tools = set().union(*(judged(guard, harness) for guard in guards))
        if tools and matcher not in (None, "", "*"):
            allowed = NO_TOOL.get(harness, set()) | (EVERY_SERVER if any("server" in GUARDS[guard][2] for guard in guards) else set())
            yield from ((in_command(guards[0], command)[0], SHOWN.format(name)) for name in alternatives(matcher) - allowed
                        if not PLAIN.fullmatch(name) or not any(re.fullmatch(name, tool) for tool in tools))
        yield from ((in_command(guard, command)[0], f"it runs on {matcher} here, and {guard} needs {GUARDS[guard][2]}")
                    for guard in guards if isinstance(GUARDS[guard][2], str) and (matcher or "*") != GUARDS[guard][2])


def check_wiring(home, profile, harness, script, scripts, guards, declared, ask_codex=codex_trust):
    """Adds to `guards` what the installed hooks check, and to `declared` every check that our hooks name, also one that checks nothing."""
    path = home / HOOK_MODIFIERS[harness][1]
    doc = json_object(path)
    if doc is None or doc.get("disableAllHooks"):
        yield failure("hooks", profile, harness, "wiring", "missing, unreadable or disabled")
        return
    # The empty install supplies exact matchers and commands. Replaying over the installed
    # entries catches obsolete hooks removed by the installer, while preserving user additions.
    hooks = doc if harness == "gemini" else {"hooks": doc.get("hooks", {})}
    with step("run the hook installer", HOOK_MODIFIERS[harness][0]):
        expected = hook_groups(harness, modify_json(script, {}))
    if not expected:
        raise ValueError("empty hook render")
    actual = hook_groups(harness, hooks)
    try:
        updated = hook_groups(harness, modify_json(script, hooks))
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
            declared.update(guard for action, command, _ in commands(harness, event, group) for guard in GUARDS if GUARDS[guard][0] == action and in_command(guard, command))
            for name, detail in sorted(unnamed(harness, event, group)):
                yield failure("guard", profile, harness, name, detail)
    if drift:
        yield failure("hooks", profile, harness, "wiring", "managed hooks missing, stale or changed")


def guard_failures(profile, table, declared=frozenset(), listed=LACKS):
    """A check that one harness has, or only names, is asked of all. Else a check that breaks where it was the only one goes unseen."""
    wired = declared | {item.split("/")[0] for guards in table.values() for item in guards}
    for harness, guards in table.items():
        lacks = listed.get(harness, {})
        wanted = set().union(*(required(guard, harness) for guard in wired))
        for guard in sorted(wanted - guards - set(lacks)):
            yield failure("guard", profile, harness, guard, "this harness lacks the check for that: add it, or say in LACKS why not")
        for guard in sorted(guards & set(lacks)):
            yield failure("guard", profile, harness, guard, "installed here, but LACKS says it is not: remove the entry")


def check_hooks(source, home, profile, variants, execute):
    files = hook_files(source, profile, variants)
    modifiers = {name: src for name, (src, _) in HOOK_MODIFIERS.items()
                 if name == "claude" or name in variants}
    rendered = render_files([*modifiers.values(), *(p for p in files if p.suffix == ".tmpl")], execute)
    table, declared = {"pi": set()}, set()
    scripts = set()
    for src, dest in files.items():
        expected = rendered[src].encode() if src in rendered else (source / src).read_bytes()
        if src in rendered and not expected.strip():
            continue   # chezmoi installs no file for a template that renders empty: this profile does not have it
        executable = src.name.startswith("executable_")
        if read_bytes(home / dest) != expected or (executable and not os.access(home / dest, os.X_OK)):
            yield failure("hook-file", profile, "pi" if PI_EXTENSIONS in src.parents else "hooks",
                          str(dest), "missing, changed or not executable")
        elif PI_EXTENSIONS in src.parents and src.parent.name in GUARDS:
            code = expected.decode()
            ours = (src.parent.name, *(["protected-files"] if src.parent.name == "browse-only" else []))
            tools = {name.strip('"') for guard in ours for name in judged(guard, "pi")}
            named = set(re.findall(r"""["'](mcp__[\w-]*)["']""", code)) | {word for word in re.findall(r"""["'](\w+)["']""", code) if f'"{word}"' in PI_TOOLS}
            for name in sorted(named - tools if tools else ()):
                yield failure("guard", profile, "pi", src.parent.name, SHOWN.format(name))
            for guard in ours:
                table["pi"] |= {guard} if isinstance(GUARDS[guard][2], str) else items(guard, [name for name in judged(guard, "pi") if name in code])
            if pi_switched_off(home, home / dest):
                yield failure("guard", profile, "pi", src.parent.name, "switched off by the extensions list in Pi's settings")
        else:
            scripts.add(dest.name)
    for path in sorted((source / PI_EXTENSIONS).iterdir()):
        if path.is_dir() and path.name not in {*GUARDS, *NOT_GUARDS}:
            yield failure("guard", profile, "pi", path.name, "a new extension: name it in GUARDS or NOT_GUARDS")
    for harness, src in modifiers.items():
        table[harness] = set()
        yield from check_wiring(home, profile, harness, rendered[src], scripts, table[harness], declared)
    yield from guard_failures(profile, table, declared)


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
    with step("look for old settings files", str(FLEET)):
        if profile != WORK:
            row["failures"].extend(fleet_failures(profile, left_fleet_files(source, home)))
    with step("check T3", PROVIDERS):
        inspect_t3(home, profile, deployment, args.require_t3, row)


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
