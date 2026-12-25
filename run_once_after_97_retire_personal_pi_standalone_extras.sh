#!/bin/sh
# Personal desktops only. Archive both generations in one pass, including edits.
# After rollback, change this script's contents to trigger chezmoi run_once again.
set -eu
exec python3 - <<'PYTHON'
import configparser
import hashlib
import plistlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time
import uuid

FILES = """
extensions/catalog-overlay-nudge/README.md
extensions/catalog-overlay-nudge/index.ts
extensions/goal/README.md
extensions/goal/helpers.test.ts
extensions/goal/helpers.ts
extensions/goal/index.ts
extensions/inspect-prompt/AGENTS.md
extensions/inspect-prompt/README.md
extensions/inspect-prompt/helpers.ts
extensions/inspect-prompt/index.test.ts
extensions/inspect-prompt/index.ts
extensions/inspect-prompt/profile.test.ts
extensions/inspect-prompt/session.test.ts
extensions/inspect-prompt/session.ts
extensions/learnings-monitor/AGENTS.md
extensions/learnings-monitor/README.md
extensions/learnings-monitor/capture.d.mts
extensions/learnings-monitor/capture.mjs
extensions/learnings-monitor/capture.test.mjs
extensions/learnings-monitor/control.d.mts
extensions/learnings-monitor/control.mjs
extensions/learnings-monitor/core/README.md
extensions/learnings-monitor/core/index.d.mts
extensions/learnings-monitor/core/index.mjs
extensions/learnings-monitor/core/index.test.mjs
extensions/learnings-monitor/core/portable-fixture.mjs
extensions/learnings-monitor/index.ts
extensions/learnings-monitor/memory.d.mts
extensions/learnings-monitor/memory.mjs
extensions/learnings-monitor/memory.test.mjs
extensions/learnings-monitor/review-ui.d.mts
extensions/learnings-monitor/review-ui.mjs
extensions/learnings-monitor/review-ui.test.mjs
extensions/learnings-monitor/review.d.mts
extensions/learnings-monitor/review.mjs
extensions/learnings-monitor/review.test.mjs
extensions/learnings-monitor/runtime.d.mts
extensions/learnings-monitor/runtime.mjs
extensions/learnings-monitor/runtime.test.mjs
extensions/learnings-monitor/store.d.mts
extensions/learnings-monitor/store.mjs
extensions/learnings-monitor/store.test.mjs
extensions/learnings-monitor/worker.d.mts
extensions/learnings-monitor/worker.mjs
extensions/learnings-monitor/worker.test.mjs
extensions/openrouter-gate/README.md
extensions/openrouter-gate/catalog.ts
extensions/openrouter-gate/config.ts
extensions/openrouter-gate/index.test.ts
extensions/openrouter-gate/index.ts
extensions/openrouter-gate/picker.ts
extensions/passage-review/AGENTS.md
extensions/passage-review/README.md
extensions/passage-review/helpers.ts
extensions/passage-review/index.test.ts
extensions/passage-review/index.ts
extensions/subagent/README.md
extensions/system-one/AGENTS.md
extensions/system-one/README.md
extensions/winnow-local/README.md
extensions/winnow-local/index.ts
""".split()
# Include downloads left by the earlier terminal cleanup.
GIT = """cartwmic/pi-rtk-optimizer cartwmic/pi-subagents hk-vk/pi-connect
cartwmic/pi-cursor cartwmic/pi-codex-fast olixis/pi-openrouter-plus
cartwmic/system-one-tools cartwmic/pi-sub cartwmic/pi-token-usage
patlux/pi-auto-session-name""".split()
NPM = ["@juicesharp/rpiv-ask-user-question", "@injaneity/pi-computer-use", "@narumitw/pi-stamp"]
sources = {"https://github.com/" + name for name in GIT} | {"npm:" + name for name in NPM}
sources.add("git:github.com/patlux/pi-auto-session-name")

home = Path.home()
agent = home / ".pi/agent"
state = Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state") / "agent-harness"
action = "retire-personal-pi-standalone-extras"
start = time.monotonic()
record = dict(action=action, action_id=str(uuid.uuid4()), ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              removed=[], packages=[], npm_dependencies=[], moved=[], helpers=[], updated=[], skipped=[], outcome="error")


backup = state / action / record["action_id"]


# Plan every move and replacement before changing Pi. A malformed package
# must not strand earlier downloads or their settings in a partial backup.
moves = []
updates = []


def archive(path, field):
    if not os.access(path, os.R_OK) or not os.access(path.parent, os.W_OK | os.X_OK):
        raise PermissionError(path)
    if path.stat().st_dev != state.stat().st_dev:
        raise ValueError("recovery directory must be on the same filesystem")
    moves.append((path, field))


def move(path, field):
    dest = backup / path.relative_to(home)
    dest.parent.mkdir(parents=True, exist_ok=True)
    path.rename(dest)
    record[field].append(str(path.relative_to(home if field == "helpers" else agent)))


def present(path, kind=stat.S_ISREG):
    # lstat each component. Missing is normal on a fresh home. Propagate I/O errors.
    current = home
    for part in path.relative_to(home).parts:
        current /= part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            return False
        if not (kind if current == path else stat.S_ISDIR)(mode):
            record["skipped"].append(str(current.relative_to(home)))
            return False
    return True


def replace_json(path, data, raw):
    if not os.access(path.parent, os.W_OK | os.X_OK):
        raise PermissionError(path.parent)
    text = json.dumps(data, ensure_ascii=False, indent=2) + ("\n" if raw.endswith(b"\n") else "")
    updates.append((path, text, raw))


def write_json(path, text, original):
    dest = backup / path.relative_to(home)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(original)
    # Replace only a complete write, with the same trailing newline as Pi.
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        replacement = Path(temp) / path.name
        replacement.write_text(text)
        os.replace(replacement, path)
    record["updated"].append(str(path.relative_to(agent)))


def origin_matches(path, url):
    config = configparser.RawConfigParser(strict=False, allow_no_value=True)
    with path.open() as stream:
        config.read_file(stream)
    return config.get('remote "origin"', "url", fallback="").removesuffix(".git") == url


def retire_git(name):
    rel = "git/github.com/" + name
    record["step"] = rel
    root = agent / rel
    if not present(root, stat.S_ISDIR):
        return
    proof = root / ".git/config"
    if not present(proof) or not origin_matches(proof, "https://github.com/" + name):
        record["skipped"].append(rel)
        return
    archive(root, "moved")


def retire_helpers():
    # These are the Linux arm64 and x64 releases in pi-computer-use 0.5.1.
    # Postinstall copies them outside npm, where they survive an uninstall.
    known = {
        "42e11b2e77fa3f9ec4b858c99cbc28703d086acc84c2bd19df2fb3dbceeab759",
        "671658d3dd237b5dc86bba0786a3cf48a9173ec24b9aa6775cb597b61b335eb9",
    }
    bridge = agent / "helpers/pi-computer-use/linux-bridge"
    record["step"] = str(bridge.relative_to(home))
    if present(bridge):
        package = agent / "npm/node_modules/@injaneity/pi-computer-use"
        if (package, "moved") in moves:
            for arch in ("arm64", "x64"):
                original = package / "prebuilt/linux" / arch / "linux-bridge"
                if present(original):
                    known.add(hashlib.sha256(original.read_bytes()).hexdigest())
        if hashlib.sha256(bridge.read_bytes()).hexdigest() in known:
            archive(bridge, "helpers")
        else:
            record["skipped"].append(record["step"])

    # The installer only reuses a pre-existing system app. Never take it
    # away from other accounts. New installs go in the user's Applications.
    system = Path("/Applications/pi-computer-use.app")
    record["step"] = str(system)
    try:
        system.lstat()
    except FileNotFoundError:
        pass
    else:
        record["skipped"].append(str(system))
    app = home / "Applications/pi-computer-use.app"
    record["step"] = str(app.relative_to(home))
    info = app / "Contents/Info.plist"
    if present(app, stat.S_ISDIR):
        meta = plistlib.loads(info.read_bytes()) if present(info) else {}
        if (meta.get("CFBundleIdentifier") == "com.injaneity.pi-computer-use"
                and meta.get("CFBundleExecutable") == "bridge" and present(app / "Contents/MacOS/bridge")):
            archive(app, "helpers")
        else:
            record["skipped"].append(record["step"])


def retire_npm():
    project = agent / "npm"
    modules = project / "node_modules"
    manifest = project / "package.json"
    record["step"] = "npm/package.json"
    raw = manifest.read_bytes() if present(manifest) else b"{}"
    data = json.loads(raw)
    private = data.get("name") == "pi-extensions" and data.get("private") is True
    deps = data.get("dependencies", {})
    if not isinstance(deps, dict):
        raise ValueError("invalid npm dependencies")
    lock = project / "package-lock.json"
    record["step"] = "npm/package-lock.json"
    lock_raw = lock.read_bytes() if private and present(lock) else b"{}"
    locked = json.loads(lock_raw)
    packages = locked.get("packages", {})
    if not isinstance(packages, dict):
        raise ValueError("invalid npm lock packages")

    # Only follow the known, flat dependency chains in Pi's lock. Keep a
    # dependency if any remaining package or the user still requests it.
    retired = set()
    candidates = NPM + ["@juicesharp/rpiv-config", "@narumitw/pi-tui-kit", "diff", "grok-mermaid", "highlight.js"]
    for name in candidates:
        key = "node_modules/" + name
        if name not in NPM:
            if key not in packages or name in deps or not any(
                    name in packages.get(parent, {}).get("dependencies", {}) for parent in retired):
                continue
        # A lock entry can also be required by a package the user keeps.
        if any(name in entry.get(field, {}) for parent, entry in [*packages.items(), ("", data)]
               if parent not in retired
               for field in ("dependencies", "optionalDependencies", "peerDependencies", "devDependencies")
               if not (parent == "" and field == "dependencies" and name in NPM)):
            record["skipped"].append(key)
            continue
        record["step"] = "npm/" + key
        root = modules / name
        marker = root / "package.json"
        if not present(root, stat.S_ISDIR):
            continue
        if not present(marker) or json.loads(marker.read_text()).get("name") != name:
            record["skipped"].append(record["step"])
            continue
        archive(root, "moved")
        retired.add(key)

    dropped = []
    if private:
        record["step"] = "npm/package.json"
        dropped = [name for name in NPM if name in deps and "node_modules/" + name in retired]
        if dropped:
            for name in dropped:
                del deps[name]
            replace_json(manifest, data, raw)
        if retired.intersection(packages) and locked.get("lockfileVersion") == 3:
            record["step"] = "npm/package-lock.json"
            for key in retired:
                packages.pop(key, None)
            for name in dropped:
                packages.get("", {}).get("dependencies", {}).pop(name, None)
            replace_json(lock, locked, lock_raw)
    return dropped


def cleanup():
    record["step"] = "settings.json"
    settings = agent / "settings.json"
    removed = []
    if present(settings):
        raw = settings.read_bytes()
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("packages", []), list):
            raise ValueError("invalid settings.json or packages")
        kept = []
        for item in data.get("packages", []):
            source = item.get("source") if isinstance(item, dict) else item
            if not isinstance(source, str):
                raise ValueError("invalid settings.json package")
            name = source.rsplit("@", 1)[0] if "@" in source.split("/")[-1] else source
            if name in sources:
                removed.append(name)
            else:
                kept.append(item)
        if removed:
            data["packages"] = kept
            replace_json(settings, data, raw)

    for rel in FILES:
        record["step"] = rel
        path = agent / rel
        if present(path):
            archive(path, "removed")

    for name in GIT:
        retire_git(name)
    dropped = retire_npm()
    retire_helpers()

    for path, text, original in updates:
        record["step"] = str(path.relative_to(agent))
        write_json(path, text, original)
        if path == settings:
            record["packages"] = removed
        elif path.name == "package.json":
            record["npm_dependencies"] = dropped
    for path, field in moves:
        record["step"] = str(path.relative_to(home))
        move(path, field)


os.umask(0o077)
state.mkdir(parents=True, exist_ok=True)
with (state / (action + ".jsonl")).open("a") as log:
    try:
        cleanup()
        record.pop("step")
        record["outcome"] = "ok"
    except Exception as exc:
        record["reason"] = f'{record["step"]}: {exc}'
        raise
    finally:
        record.update(duration_ms=round((time.monotonic() - start) * 1000),
                      removed_paths=len(record["removed"]), removed_packages=len(record["packages"]))
        print(json.dumps(record), file=log)
PYTHON
