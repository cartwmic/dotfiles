#!/usr/bin/env python3
"""Render two source trees as one OS and compare, for both desktop profiles.

Evidence that a change for another OS does not change what this OS renders.

    git worktree add /tmp/dotfiles-base origin/main
    python3 tests/profiles/render_diff.py --base /tmp/dotfiles-base            # default: every template, as darwin, both profiles
    python3 tests/profiles/render_diff.py --base /tmp/dotfiles-base --os linux

--strict renders the whole target state of both trees (`chezmoi archive`, externals excluded) for linux and darwin, both profiles, and compares
every file. It fails closed (exit 2, never a skip) when a render is empty or has a zero-byte file (except ZERO_BYTE_ALLOWED), when the OS marker
pair from .chezmoiignore does not hold, when a template fails, when the OS marker does not come back as the OS and profile asked for, when the
base is not a source tree, or when a profile name is not one of the two desktop profiles.

--expect-differ PROFILE:TARGET or PROFILE:TARGET:KEY (repeatable) names what may differ. PROFILE is personal or axon-work-computer. KEY is a
top-level key of a JSON target; a target that is not JSON takes no key. A spec applies to both OSes. A spec without a key covers every key of
that target and a whole-file difference; a spec with a key covers only that key, so a mode change still needs a key-less spec. Any other
difference exits 1, and so does a spec that matches no difference.

    python3 tests/profiles/render_diff.py --base /tmp/dotfiles-base --strict --expect-differ axon-work-computer:.claude/fleet/seat-scout.json:hooks

The default mode prints one line per template whose render differs (a template that fails in both trees with the same message counts as equal),
then the non-template source files that changed between the trees (those deploy byte-for-byte on every OS that does not ignore them). The comment
lines of .chezmoiignore are not compared (only its patterns). Exit 0 when no template render differs, 1 otherwise. HOME is /Users/test (darwin)
or /home/test (linux) for both trees.

Exit codes: 0 same (or differs only as expected), 1 differs, 2 the gate could not render a trustworthy comparison.
"""
import argparse
import difflib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

HEAD = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(HEAD / "tests" / "support"))
import source_tree  # noqa: E402  (the repo's source with stand-in archives: `chezmoi archive` reads the externals table)
import work_data  # noqa: E402

PROFILES = work_data.PROFILES
OS_NAMES = ("linux", "darwin")
MARKER = "DOTFILES-RENDER-MARKER"
GATE_FAILED = 2
# A regular file with no bytes fails the strict gate unless its target is here. Only the T3 hub file may be empty (dot_config/t3-hub-claude-settings.json.tmpl).
ZERO_BYTE_ALLOWED = frozenset({".config/t3-hub-claude-settings.json"})
# The OS marker pair: one target that .chezmoiignore keeps off each OS. A strict render must hold the darwin target on darwin and not on linux, and the
# linux target on linux and not on darwin. Both lines must be in .chezmoiignore, or the gate fails closed (the marker is then not the one the ignore file names).
OS_MARKERS = {"darwin": "Library/LaunchAgents/local.heavy-gate-watchdog.plist", "linux": ".config/systemd/user/heavy-gate-watchdog.service"}
MISSING = object()


class GateFailed(Exception):
    """A render the strict gate cannot trust. Never skipped: the caller exits 2."""


def home_for(chezmoi_os):
    return "/Users/test" if chezmoi_os == "darwin" else "/home/test"


def overrides(profile, chezmoi_os, source_dir="/source"):
    # The profile's placeholder local data (tests/support/work_data.py) is what a machine of that profile has.
    # Callers pass the real source tree as source_dir so templates that glob/include files from scripts/ render
    # those files, then normalize source_dir -> "/source" in the rendered output so different checkout paths do not differ.
    return json.dumps({**work_data.data_for(profile), "profile": profile, "chezmoi": {"os": chezmoi_os, "homeDir": home_for(chezmoi_os), "sourceDir": str(source_dir)}})


def render(tree, text, profile, chezmoi_os, home, cfg):
    r = subprocess.run(["chezmoi", "--source", str(tree), "--config", str(cfg), "execute-template", "--override-data", overrides(profile, chezmoi_os, tree)],
                       input=text, capture_output=True, text=True, timeout=120, env={**os.environ, "HOME": str(cfg.parent)})
    out = r.stdout.replace(str(tree), "/source") if r.returncode == 0 else "RENDER FAILED: " + r.stderr.replace(str(tree), "<source>").strip()
    if text.lstrip().startswith("./example.chezmoi.yaml"):   # .chezmoiignore: the patterns are the contract, the comments are not
        out = "".join(line for line in out.splitlines(True) if line.strip() and not line.startswith("#"))
    return out


def sources(tree):
    out = [tree / ".chezmoiignore"]
    for path in sorted(tree.rglob("*.tmpl")):
        rel = path.relative_to(tree)
        if rel.parts[0] in (".git", "tests", "docs", "node_modules"):
            continue
        out.append(path)
    return out


def main_default(args, base):
    chezmoi_os = args.os or "darwin"
    home = home_for(chezmoi_os)
    differ = 0
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text("{}\n")
        checked = 0
        for profile in PROFILES:
            for path in sources(HEAD):
                rel = path.relative_to(HEAD)
                old_path = base / rel
                text_new = path.read_text(encoding="utf-8")
                if not old_path.exists():
                    print(f"{profile}: {rel}: new file (renders as {chezmoi_os}: {len(render(HEAD, text_new, profile, chezmoi_os, home, cfg))} bytes)")
                    continue
                new = render(HEAD, text_new, profile, chezmoi_os, home, cfg)
                old = render(base, old_path.read_text(encoding="utf-8"), profile, chezmoi_os, home, cfg)
                checked += 1
                if new != old:
                    differ += 1
                    print(f"DIFFERS {profile}: {rel}")
                    sys.stdout.writelines(list(difflib.unified_diff(old.splitlines(True), new.splitlines(True), "base", "head", n=1))[:40])
        print(f"\n{checked} template renders compared as {chezmoi_os} ({len(PROFILES)} profiles): {differ} differ")
    changed = subprocess.run(["git", "-C", str(HEAD), "diff", "--name-status", "--no-renames", subprocess.check_output(["git", "-C", str(base), "rev-parse", "HEAD"], text=True).strip()],
                             capture_output=True, text=True).stdout.splitlines()
    print("\nsource files changed since the baseline (non-templates deploy byte-for-byte where not ignored):")
    for line in changed:
        print("  " + line)
    return 1 if differ else 0


def target_state(src, chezmoi_os, profile, cfg, scratch, container=None):
    """Every target chezmoi would write for this source as OS and PROFILE: {target path: (mode, bytes) | ("link", target)}. Raises GateFailed."""
    home = scratch / ("home-%s-%s" % (chezmoi_os, profile))   # shared by both trees: archive writes nothing there
    home.mkdir(exist_ok=True)
    # The OS marker: a template that prints the OS and profile it sees. If the override did not take, the render is not the one asked for.
    data = json.loads(overrides(profile, chezmoi_os, src))
    env = source_tree.chezmoi_env(home)
    if container:
        data["container"] = {"enabled": True}
        env["STEWARD_HOSTNAME"] = container
    marker = subprocess.run(["chezmoi", "--source", str(src), "--config", str(cfg), "execute-template", "--override-data", json.dumps(data)],
                            input="%s {{ .chezmoi.os }} {{ .profile }}" % MARKER, capture_output=True, text=True, timeout=120,
                            env=env)
    want = "%s %s %s" % (MARKER, chezmoi_os, profile)
    if marker.returncode != 0 or marker.stdout.strip() != want:
        raise GateFailed("the OS marker for %s as %s did not render (want %r, got %r, exit %d): %s" % (
            profile, chezmoi_os, want, marker.stdout.strip()[:200], marker.returncode, marker.stderr.strip()[-300:]))
    r = subprocess.run(["chezmoi", "--source", str(src), "--config", str(cfg), "--config-format", "yaml", "--destination", str(home),
                        "archive", "--format", "tar", "--exclude", "externals", "--override-data", json.dumps(data)],
                       capture_output=True, env=env, timeout=600)
    if r.returncode != 0:
        raise GateFailed("chezmoi archive failed for %s as %s (exit %d): %s" % (profile, chezmoi_os, r.returncode, r.stderr.decode(errors="replace").strip()[-400:]))
    src_str = str(src)
    src_bytes = src_str.encode("utf-8")
    entries = {}
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tar:
        for member in tar.getmembers():
            name = member.name[2:] if member.name.startswith("./") else member.name
            if member.isdir():
                continue
            if member.issym():
                entries[name] = ("link", member.linkname.replace(src_str, "/source"))
            elif member.isfile():
                entries[name] = (member.mode & 0o777, tar.extractfile(member).read().replace(src_bytes, b"/source"))
            else:
                raise GateFailed("chezmoi archive of %s as %s has an entry that is neither a file nor a link: %s" % (profile, chezmoi_os, name))
    if not entries:
        raise GateFailed("empty render: chezmoi archive of %s as %s holds no files" % (profile, chezmoi_os))
    empty = sorted(n for n, v in entries.items() if v[0] != "link" and not v[1] and n not in ZERO_BYTE_ALLOWED)
    if empty:
        raise GateFailed("zero-byte files in the %s render as %s: %s" % (profile, chezmoi_os, ", ".join(empty)))
    if container:
        if (".config/mise/conf.d/container.toml" not in entries or
                ("95_agent_host_coordinator_thread_id.sh" in entries) != (container == "agent-host")):
            raise GateFailed(f"wrong container render for {container}")
        return entries
    patterns = {line.strip() for line in (src / ".chezmoiignore").read_text(encoding="utf-8").splitlines() if line.strip() and not line.lstrip().startswith("#")}
    for os_name, target in OS_MARKERS.items():
        if target not in patterns:
            raise GateFailed("OS marker failed: .chezmoiignore does not name the %s marker %s as a pattern" % (os_name, target))
    if OS_MARKERS[chezmoi_os] not in entries:
        raise GateFailed("OS marker failed: %s is missing from the %s render as %s" % (OS_MARKERS[chezmoi_os], profile, chezmoi_os))
    for os_name, target in OS_MARKERS.items():
        if os_name != chezmoi_os and target in entries:
            raise GateFailed("OS marker failed: %s (a %s-only target) is in the %s render as %s" % (target, os_name, profile, chezmoi_os))
    return entries


def top_keys(old, new):
    """The top-level keys whose values differ between two JSON objects (a key in one side only counts). None when either side is not a JSON
    object. Key order and whitespace are not compared: a keyed spec allows any change in its key's value and nothing else."""
    if old[0] == "link" or new[0] == "link":
        return None
    try:
        a, b = json.loads(old[1]), json.loads(new[1])
    except ValueError:  # includes UnicodeDecodeError
        return None
    if not isinstance(a, dict) or not isinstance(b, dict):
        return None
    return sorted(k for k in set(a) | set(b) if a.get(k, MISSING) != b.get(k, MISSING))


def show_difference(name, new, old, label):
    """Print one differing target and return what differs in it, as a list of keys: the top-level JSON keys that differ, plus None (the whole
    file) when the mode differs or the difference is not a JSON key change. [None] when one side is missing or the target is a link."""
    if new is None or old is None:
        print("ONLY IN %s %s: %s" % ("BASE" if new is None else "HEAD", label, name))
        return [None]
    if new[0] == "link" or old[0] == "link":
        print("DIFFERS %s: %s (link %s -> %s)" % (label, name, old[1] if old[0] == "link" else "file", new[1] if new[0] == "link" else "file"))
        return [None]
    keys = top_keys(old, new) or []
    if old[0] != new[0]:
        print("DIFFERS %s: %s (mode %o -> %o)" % (label, name, old[0], new[0]))
        keys = keys + [None]
    elif keys:
        print("DIFFERS %s: %s (top-level keys: %s)" % (label, name, ", ".join(keys)))
    else:
        print("DIFFERS %s: %s" % (label, name))
    try:
        old_text, new_text = old[1].decode("utf-8").splitlines(True), new[1].decode("utf-8").splitlines(True)
    except UnicodeDecodeError:
        print("  (binary)")
        return keys or [None]
    sys.stdout.writelines(list(difflib.unified_diff(old_text, new_text, "base", "head", n=1))[:40])
    return keys or [None]


def parse_expect(text):
    """--expect-differ PROFILE:TARGET or PROFILE:TARGET:KEY as a (profile, target, key) tuple; key is None for a key-less spec. Raises ValueError
    for a bad form or a profile that is not one of the two desktop profiles."""
    parts = text.split(":")
    if len(parts) not in (2, 3) or not parts[0] or not parts[1] or (len(parts) == 3 and not parts[2]):
        raise ValueError("%r is not PROFILE:TARGET or PROFILE:TARGET:KEY" % text)
    if parts[0] not in PROFILES:
        raise ValueError("unknown profile %r in %r; the profiles are %s" % (parts[0], text, ", ".join(PROFILES)))
    return (parts[0], parts[1], parts[2] if len(parts) == 3 else None)


def label_of(entry):
    profile, target, key = entry
    return "%s:%s%s" % (profile, target, ":" + key if key else "")


def covers(spec, observed):
    """Whether a parsed --expect-differ spec allows one observed difference (profile, target, key)."""
    return spec[0] == observed[0] and spec[1] == observed[1] and (spec[2] is None or spec[2] == observed[2])


def commands(entries):
    return {path for path, (mode, _) in entries.items()
            if Path(path).parent == Path(".local/bin") and (mode == "link" or mode & 0o111)}


def _retired_paths(src, chezmoi_os, profile, cfg, scratch, container=None):
    remove_file = src / ".chezmoiremove"
    if not remove_file.is_file():
        return frozenset()
    home = scratch / ("home-%s-%s" % (chezmoi_os, profile))
    home.mkdir(exist_ok=True)
    data = json.loads(overrides(profile, chezmoi_os))
    env = source_tree.chezmoi_env(home)
    if container:
        data["container"] = {"enabled": True}
        env["STEWARD_HOSTNAME"] = container
    data["chezmoi"]["sourceDir"] = str(src) if container else "/source"
    r = subprocess.run(
        ["chezmoi", "--source", str(src), "--config", str(cfg), "execute-template", "--override-data", json.dumps(data)],
        input=remove_file.read_text(encoding="utf-8"),
        capture_output=True, text=True, timeout=120, env=env,
    )
    if r.returncode != 0:
        raise GateFailed(f".chezmoiremove render failed for {profile}/{chezmoi_os}: {r.stderr.strip()[-300:]}")
    return frozenset(line.strip() for line in r.stdout.splitlines() if line.strip() and not line.strip().startswith("#"))


def check_command_diff(rendered, retired=None):
    all_old = set().union(*(old for _, _, old, _ in rendered))
    changed = False
    for label, profile, old, new in rendered:
        print(f"{label}: {len(old)} commands before, {len(new)} after")
        retired_here = (retired or {}).get(label, frozenset())
        for path in sorted(old - new):
            if path in retired_here:
                print(f"{label}: retired {path}")
            else:
                print(f"{label}: removed {path}")
                changed = True
        for path in sorted(new - old):
            if path in all_old or profile == "axon-work-computer":
                print(f"{label}: added {path}")
                changed = True
            else:
                print(f"{label}: new command {path}")
    return int(changed)


def compare_commands(head, base, cfg, scratch):
    cases = [(os_name, profile, None) for os_name in OS_NAMES for profile in PROFILES]
    cases.extend(("linux", "personal", host) for host in ("steward", "agent-host"))
    rendered = []
    retired = {}
    for os_name, profile, host in cases:
        label = f"{profile}/{os_name}/{host or 'desktop'}"
        old, new = (commands(target_state(src, os_name, profile, cfg, scratch, host)) for src in (base, head))
        if not old or not new:
            raise GateFailed(f"no commands rendered for {label}")
        rendered.append((label, profile, old, new))
        retired[label] = _retired_paths(head, os_name, profile, cfg, scratch, host)
    return check_command_diff(rendered, retired=retired)


def main_strict(args, base):
    unknown = [p for p in (args.profile or []) if p not in PROFILES]
    if unknown:
        print("strict: unknown profile %s; the profiles are %s" % (", ".join(unknown), ", ".join(PROFILES)), file=sys.stderr)
        return GATE_FAILED
    if not (base / ".chezmoiignore").is_file():
        print("strict: %s is not a source tree (no .chezmoiignore)" % base, file=sys.stderr)
        return GATE_FAILED
    profiles = args.profile or list(PROFILES)
    oses = [args.os] if args.os else list(OS_NAMES)
    observed = set()  # (profile, target, key): one per differing key of a target, and (profile, target, None) for a whole-file difference
    try:
        head_src = source_tree.source_for(HEAD)
        base_src = source_tree.source_for(base)
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            cfg = scratch / "chezmoi.yaml"
            cfg.write_text("{}\n")
            if args.commands:
                return compare_commands(head_src, base_src, cfg, scratch)
            for chezmoi_os in oses:
                for profile in profiles:
                    new = target_state(head_src, chezmoi_os, profile, cfg, scratch)
                    old = target_state(base_src, chezmoi_os, profile, cfg, scratch)
                    label = "%s/%s" % (profile, chezmoi_os)
                    print("%s: %d files in head, %d in base" % (label, len(new), len(old)))
                    for name in sorted(set(new) | set(old)):
                        if new.get(name) != old.get(name):
                            for key in show_difference(name, new.get(name), old.get(name), label):
                                observed.add((profile, name, key))
    except GateFailed as error:
        print("strict: GATE FAILED: %s" % error, file=sys.stderr)
        return GATE_FAILED
    expect = args.expect_differ  # parsed and checked in main()
    unexpected = sorted(o for o in observed if not any(covers(e, o) for e in expect))
    not_seen = sorted(e for e in expect if not any(covers(e, o) for o in observed))
    print("\nstrict: %d differences found in %d targets; %d expected specs" % (len(observed), len({o[:2] for o in observed}), len(expect)))
    if unexpected:
        print("strict: UNEXPECTED differences: %s" % ", ".join(label_of(o) for o in unexpected), file=sys.stderr)
    if not_seen:
        print("strict: expected to differ but identical: %s" % ", ".join(label_of(e) for e in not_seen), file=sys.stderr)
    return 1 if unexpected or not_seen else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True, help="a checkout of the baseline (for example origin/main)")
    ap.add_argument("--os", default=None, help="chezmoi.os to render as (default darwin; --strict default: linux and darwin)")
    ap.add_argument("--strict", action="store_true", help="compare the whole target state for both OSes and profiles; fail closed (exit 2)")
    ap.add_argument("--profile", action="append", help="--strict: a profile to render (repeatable; default: both desktop profiles)")
    ap.add_argument("--expect-differ", action="append", default=[], metavar="PROFILE:TARGET[:KEY]",
                    help="--strict: a difference that is allowed (repeatable): PROFILE is personal or axon-work-computer; KEY is a top-level JSON key; "
                         "a spec without KEY covers the whole target. It applies to both OSes. Nothing else may differ.")
    ap.add_argument("--commands", action="store_true", help="compare installed command names on all desktops and containers")
    args = ap.parse_args()
    if args.commands and (args.profile or args.os or args.expect_differ or args.strict):
        ap.error("--commands compares all machines and takes only --base")
    if args.expect_differ and not args.strict:
        ap.error("--expect-differ needs --strict")
    try:
        args.expect_differ = [parse_expect(text) for text in args.expect_differ]
    except ValueError as error:
        ap.error(str(error))
    if args.strict and args.os not in (None, *OS_NAMES):
        ap.error("--os must be linux or darwin")
    base = Path(args.base).resolve()
    if not base.is_dir():
        print("base is not a folder: %s" % base, file=sys.stderr)
        return GATE_FAILED
    return main_strict(args, base) if args.strict or args.commands else main_default(args, base)


if __name__ == "__main__":
    sys.exit(main())
