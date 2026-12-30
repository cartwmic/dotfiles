#!/usr/bin/env python3
"""Keep score for a hill climb.

The agent edits code. This script runs the check, decides keep or undo,
commits kept steps, and writes the log. The model never grades itself.
"""

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import statistics
import subprocess
import sys
import tarfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.dont_write_bytecode = not sys.pycache_prefix

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
NUMBER = re.compile(r"[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?")
BARS = "▁▂▃▄▅▆▇█"
PLATEAU = 5
FILE_LIMIT = 512_000
KIT_LIMIT = 2_000_000
COMMIT_LIMIT = 10_000_000
STATE_WARN = 200_000_000
KIT_KEYS = ("name", "goal", "check", "direction", "guards", "holdout", "lock", "runs", "paired", "min_gain", "timeout", "after", "max_steps", "max_hours", "hard", "repos", "score", "baseline", "perf", "errors", "work")
SLOW_STEP = 120
MORE = "Stop and report. If the user gives more, run: climb.py budget --hours N, --steps N, or --off"


class Fail(Exception):
    pass


def git(*args, check=True, cwd=None, index=None):
    env = {**os.environ, "GIT_INDEX_FILE": index} if index else None
    result = subprocess.run(["git", *args], capture_output=True, text=True, cwd=cwd, env=env)
    if check and result.returncode:
        raise Fail(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def repo():
    return Path(git("rev-parse", "--show-toplevel"))


def climbs_dir():
    return repo() / ".hill-climb"


def checkouts(card):
    return [repo(), *(Path(extra["path"]) for extra in card.get("repos", []))]


def resolve(name):
    if name:
        folder = climbs_dir() / name
        if not (folder / "card.json").is_file():
            raise Fail(f"No climb named {name!r}. Run: climb.py list")
        return folder
    found = sorted(path.parent for path in climbs_dir().glob("*/card.json"))
    if len(found) != 1:
        raise Fail("Name the climb. Run: climb.py list" if found else "No climb yet. Run: climb.py init")
    return found[0]


def load(folder):
    card = json.loads((folder / "card.json").read_text())
    if isinstance(card["check"], str):
        card["check"] = [card["check"]]
    card["score"] = card.get("score") or []
    return card


def save(folder, card):
    (folder / "card.json").write_text(json.dumps(card, indent=2) + "\n")


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def append(folder, row):
    row = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "ts": utc_now(), **row}
    with (folder / "log.jsonl").open("a") as handle:
        handle.write(json.dumps(row) + "\n")


def climb_home_dir():
    root = repo()
    local_dir = root / ".hill-climb"
    home_file = local_dir / "home"
    if home_file.is_file() and not list(local_dir.glob("*/card.json")):
        return Path(home_file.read_text().strip()) / ".hill-climb"
    return local_dir


def action_log_path():
    try:
        folder = climb_home_dir()
        if folder.exists():
            return folder / "actions.jsonl"
    except Fail:
        pass
    base = Path(os.environ.get("HILL_CLIMB_HOME") or Path.home() / ".hill-climb")
    base.mkdir(parents=True, exist_ok=True)
    return base / "actions.jsonl"


def log_action(action_id, command, started_mono, outcome, **fields):
    row = {
        "action_id": action_id,
        "ts": utc_now(),
        "command": command,
        "duration_ms": round((time.monotonic() - started_mono) * 1000, 1),
        "outcome": outcome,
        **fields,
    }
    try:
        path = action_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps(row) + "\n")
    except OSError:
        pass


def rows(folder):
    path = folder / "log.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line] if path.exists() else []


def tail(text, lines=15):
    return "\n".join(text.strip().splitlines()[-lines:])


def run(command, timeout):
    process = subprocess.Popen(
        command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        stdout = None
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    if stdout is None:
        process.communicate()
        return None
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def together(commands, timeout):
    with ThreadPoolExecutor() as pool:
        return list(pool.map(lambda command: run(command, timeout), commands))


def pull(text, pattern, flag="--score"):
    """The numbers the pattern captures on the last matching line, added up. None when no line matches."""
    lines = [line for line in text.splitlines() if re.search(pattern, line)]
    if not lines:
        return None
    found = [group for match in re.finditer(pattern, lines[-1])
             for group in (match.groups() if match.re.groups else [match.group()]) if group is not None]
    values = [value.replace(",", "") for value in found]
    if not all(NUMBER.fullmatch(value) for value in values):
        raise Fail(f"{flag} matched {found!r} in {lines[-1].strip()!r}, which is not a number")
    return sum(float(value) for value in values)


def read_score(result, pattern):
    text = ANSI.sub("", result.stdout + result.stderr)
    if pattern:
        value = pull(text, pattern)
        if value is not None:
            return value
        if not result.returncode:
            return 0.0
        raise Fail(f"check exited {result.returncode} and printed nothing that matches --score\n{tail(text)}")
    if result.returncode:
        raise Fail(f"check exited {result.returncode}\n{tail(text)}")
    lines = ANSI.sub("", result.stdout).strip().splitlines()
    if not lines or not NUMBER.fullmatch(lines[-1].strip()):
        raise Fail(f"the last line of check output must be the score\n{tail(text)}")
    return float(lines[-1])


def count_work(checks, results, counters, counts):
    """Read the error and work counters from every check's output into counts: the worst run wins."""
    for name, pattern in counters.items():
        total = 0.0
        for command, result in zip(checks, results):
            value = pull(ANSI.sub("", result.stdout + result.stderr), pattern, f"--{name}")
            if value is None:
                raise Fail(f"--{name} matched nothing in the output of: {command}. A run that crashed prints no count, "
                           f"so a missing count is never read as zero.")
            total += value
        worst = max if name == "errors" else min
        counts[name] = worst(counts.get(name, total), total)


def counter_patterns(card):
    return {name: card[name] for name in ("errors", "work") if card.get(name)}


def counter_regression(card, counts):
    """Why the counts rule the step out, or None. The best step so far (the baseline at first) sets the bar."""
    old = card.get("counts") or {}
    if counts.get("errors", 0) > old.get("errors", 0):
        return f"errors rose {number(old.get('errors', 0))} -> {number(counts['errors'])}"
    if "work" in counts and counts["work"] < old.get("work", 0):
        return f"work fell {number(old['work'])} -> {number(counts['work'])}"
    return None


def measure(checks, runs, timeout, output=None, patterns=None, counters=None, counts=None):
    patterns = patterns or [None]
    if len(patterns) not in (1, len(checks)):
        raise Fail(f"Give one --score for all checks, or one per check: {len(patterns)} for {len(checks)} checks.")
    patterns = patterns * len(checks) if len(patterns) == 1 else patterns
    scores, seconds = [], []
    for attempt in range(runs + (runs > 1)):
        start = time.monotonic()
        results = together(checks, timeout)
        seconds.append(time.monotonic() - start)
        if output:
            output.write_text("\n".join(f"$ {command}\n{result.stdout}{result.stderr}" for command, result in zip(checks, results) if result))
        if None in results:
            raise Fail(f"check timed out after {timeout}s: {checks[results.index(None)]}")
        score = sum(read_score(result, pattern) for result, pattern in zip(results, patterns))
        if runs > 1 and attempt == 0:
            seconds.pop()
            continue
        scores.append(score)
        if counters:
            count_work(checks, results, counters, counts)
    return statistics.median(scores), max(scores) - min(scores), sum(seconds) / len(seconds)


def switch_trees(trees):
    for path, tree in trees.items():
        git("clean", "-fdq", cwd=path)
        git("read-tree", "-u", "--reset", tree, cwd=path)


def head_of(path):
    return git("symbolic-ref", "-q", "--short", "HEAD", check=False, cwd=path), git("rev-parse", "HEAD", cwd=path)


def put_back(pins):
    moved = [path for path, at in pins.items() if head_of(path) != at]
    for path in moved:
        branch, head = pins[path]
        git("switch", "-f", "-q", *(["-C", branch] if branch else ["--detach"]), head, cwd=path)
    return bool(moved)


def paired(folder, card, snap, counts):
    trees = {path: tree for path, (tree, _) in snap.items()}
    (folder / "pending-tree").write_text(json.dumps(trees) + "\n")
    old = {path: git("rev-parse", "HEAD^{tree}", cwd=path) for path in trees}
    base, new, seconds = [], [], []
    for turn in range(card["runs"] + card["runs"] % 2):
        order = [(trees, new), (old, base)]
        for side, scores in order if turn % 2 == 0 else order[::-1]:
            switch_trees(side)
            score, _, took = measure(card["check"], 1, card["timeout"], folder / "last.txt" if side is trees else None, card["score"],
                                     counter_patterns(card) if side is trees else None, counts)
            fixed = side_index(side)
            try:
                edited = written(fixed)[0]
                if edited:
                    raise Fail(edited_while_scoring(edited, card["lock"]))
                drop_new(fixed)
            finally:
                forget(fixed)
            if card["lock"] and fingerprint(card["lock"]) != card["fingerprint"]:
                raise Fail("the check changed a locked file")
            scores.append(score)
            seconds.append(took)
    switch_trees(trees)
    for path in trees:
        git("read-tree", "HEAD", cwd=path)
    (folder / "pending-tree").unlink()
    new, base = statistics.median(new), statistics.median(base)
    if base == 0:
        raise Fail("--paired needs a score that is never 0")
    return card["best"]["score"] * new / base, [base, new], sum(seconds) / len(seconds)


def failing_guards(guards, timeout):
    for command in guards:
        result = run(command, timeout)
        if result is None:
            return command, f"timed out after {timeout}s"
        if result.returncode:
            return command, tail(result.stdout + result.stderr)
    return None


def ignored(files, folder):
    found = subprocess.run(["git", "check-ignore", "--stdin"], input="\n".join(map(str, files)), cwd=folder,
                           capture_output=True, text=True).stdout
    return set(found.splitlines())


def fingerprint(paths):
    digest = hashlib.sha256()
    root = repo()
    for name in paths:
        target = root / name
        if not target.exists():
            raise Fail(f"Locked path does not exist: {name}")
        files = [target] if target.is_file() else sorted(p for p in target.rglob("*") if p.is_file())
        skip = set() if ".hill-climb" in target.parts else ignored(files, target.parent)
        for path in files:
            digest.update(os.path.relpath(path, root).encode())
            digest.update(b"ignored" if str(path) in skip else path.read_bytes())
    return digest.hexdigest()


def threshold(min_gain, score):
    text = str(min_gain)
    if text.endswith("%"):
        return abs(score) * float(text[:-1]) / 100
    return float(text)


def better(card, new, old):
    gain = threshold(card["min_gain"], old)
    return new > old + gain if card["direction"] == "max" else new < old - gain


def reached(card, score):
    target = card["target"]
    if target is None:
        return False
    return score >= target if card["direction"] == "max" else score <= target


def bar(text, baseline, direction):
    if text is None:
        return None
    if text.endswith("x"):
        factor = float(text[:-1])
        if factor <= 1:
            raise Fail("A bar like 2x needs a factor above 1.")
        return baseline / factor if direction == "min" else baseline * factor
    return float(text)


def outside(paths, allowed):
    return [path for path in paths if not any(path == lock or path.startswith(lock.rstrip("/") + "/") for lock in allowed)]


def number(value):
    return f"{value:.6g}"


def counted(counts):
    return ", ".join(f"{name} {number(value)}" for name, value in counts.items())


def interrupted(folder):
    trees = json.loads((folder / "pending-tree").read_text())
    restore = " && ".join(shlex.join(["git", "-C", path, "read-tree", "-u", "--reset", tree]) for path, tree in trees.items())
    return (f"A paired step was cut off and the tree may hold the old code. Restore the edit with: "
            f"{restore} && rm {folder / 'pending-tree'}")


def gaining(steps):
    kept = [row for row in steps if row["result"] == "kept" and row.get("gain", True)]
    if not kept:
        return False
    at = time.mktime(time.strptime(kept[-1]["time"], "%Y-%m-%d %H:%M:%S"))
    return time.time() - at < 3600 and len(steps) - kept[-1]["step"] < PLATEAU


def hours(card):
    return (time.time() - card["started"]) / 3600 if card.get("started") else 0


def changed_files(roots):
    root = repo()
    return sorted({
        os.path.relpath(path / name, root)
        for path in roots
        for name in git("diff", "--name-only", "HEAD", cwd=path).splitlines()
        + git("ls-files", "--others", "--exclude-standard", cwd=path).splitlines()
    })


def too_big(paths):
    return [path for path in paths if os.path.isfile(path) and os.path.getsize(path) > COMMIT_LIMIT]


def folder_size(folder):
    return sum(path.stat().st_size for path in folder.rglob("*") if path.is_file() and not path.is_symlink())


def dirty(roots):
    return any(git("status", "--porcelain", cwd=path) for path in roots)


def undo(card):
    for path in checkouts(card):
        git("reset", "--hard", "-q", "HEAD", cwd=path)
        git("clean", "-fdq", cwd=path)


def snapshot(roots):
    """Record each checkout's tree before the check runs, in a private index, so the real one is untouched."""
    trees = {}
    for path in roots:
        index = str(Path(path) / git("rev-parse", "--git-path", "hill-climb.index", cwd=path))
        real = Path(path) / git("rev-parse", "--git-path", "index", cwd=path)
        if real.is_file():
            shutil.copy2(real, index)  # keep the mtime, or git's racy-file check misses same-second edits
        else:
            git("read-tree", "HEAD", cwd=path, index=index)
        git("add", "-A", cwd=path, index=index)
        trees[str(path)] = (git("write-tree", cwd=path, index=index), index)
    return trees


def side_index(side):
    trees = {}
    for path, tree in side.items():
        index = str(Path(path) / git("rev-parse", "--git-path", "hill-climb-side.index", cwd=path))
        git("read-tree", tree, cwd=path, index=index)
        git("update-index", "-q", "--refresh", check=False, cwd=path, index=index)
        trees[path] = (tree, index)
    return trees


def written(trees):
    """Files the check or a guard changed since the snapshot, and new files they made."""
    root, changed, made = repo(), [], []
    for path, (_, index) in trees.items():
        changed += [os.path.relpath(Path(path) / name, root) for name in git("diff", "--name-only", cwd=path, index=index).splitlines()]
        made += [os.path.relpath(Path(path) / name, root)
                 for name in git("ls-files", "--others", "--exclude-standard", cwd=path, index=index).splitlines()]
    return sorted(changed), sorted(made)


def drop_new(trees):
    for path, (_, index) in trees.items():
        git("clean", "-fdq", cwd=path, index=index)


def forget(trees):
    for _, index in trees.values():
        Path(index).unlink(missing_ok=True)


def listed(names):
    return ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")


def edited_while_scoring(changed, locks):
    if outside(changed, locks) != changed:
        return "the check or a guard changed a locked file"
    return f"the check or a guard changed {listed(changed)}, so the scored code is not what would be committed"


def commit(trees, message):
    """Commit exactly the snapshot trees, in every checkout that changed."""
    done = []
    try:
        for path, (tree, _) in trees.items():
            if tree != git("rev-parse", "HEAD^{tree}", cwd=path):
                head = git("rev-parse", "HEAD", cwd=path)
                git("read-tree", tree, cwd=path)
                git("commit", "-q", "--no-verify", "-m", message, cwd=path)
                done.append((path, head))
    except Fail:
        for path, head in done:
            git("reset", "--soft", "-q", head, cwd=path)
        raise


def keep_output(folder):
    if (folder / "last.txt").exists():
        shutil.copyfile(folder / "last.txt", folder / "best.txt")


def exclude_state(path=None):
    exclude = Path(git("rev-parse", "--git-path", "info/exclude", cwd=path))
    if not exclude.is_absolute():
        exclude = Path(path or repo()) / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    text = exclude.read_text() if exclude.exists() else ""
    if "/.hill-climb/" not in text.splitlines():
        exclude.write_text(text + ("" if text.endswith("\n") or not text else "\n") + "/.hill-climb/\n")


def hold_lock():
    handle = open(git("rev-parse", "--git-path", "hill-climb.lock"), "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Fail("Another climb.py command is still running in this checkout. Wait for it to finish. "
                   "A command you interrupted can still be running.")
    return handle


def kits_dir():
    return Path(os.environ.get("HILL_CLIMB_HOME") or Path.home() / ".hill-climb") / "kits"


def repo_key():
    url = git("remote", "get-url", "origin", check=False)
    name = url.rstrip("/").split("/")[-1].split(":")[-1].removesuffix(".git") if url else ""
    return name or repo().name


def save_kit(folder, card):
    root = repo()
    inside = [lock for lock in card["lock"] if not lock.startswith("..")]
    names = git("ls-files", "--", *inside).splitlines() if inside else []
    names += [str(path.relative_to(root)) for path in sorted(folder.rglob("*"))
              if path.name not in ("card.json", "log.jsonl", "last.txt", "best.txt", "pending-tree")
              and "data" not in path.relative_to(folder).parts[:1]]
    files = [name for name in dict.fromkeys(names) if (root / name).is_file() and (root / name).stat().st_size <= FILE_LIMIT]
    meta = {key: card.get(key) for key in KIT_KEYS}
    meta["repos"] = [{"path": os.path.relpath(extra["path"], root)} for extra in card.get("repos", [])]
    meta.update(repo=repo_key(), target=card.get("target_text"), best=card["best"]["score"], files=files, saved=time.strftime("%Y-%m-%d %H:%M"))
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        data = json.dumps(meta, indent=2).encode()
        info = tarfile.TarInfo("kit.json")
        info.size, info.mtime = len(data), time.time()
        tar.addfile(info, io.BytesIO(data))
        for name in files:
            tar.add(root / name, arcname=f"files/{name}")
    size = len(buffer.getvalue())
    if size > KIT_LIMIT:
        return f"Kit not saved: {size // 1000} KB is over {KIT_LIMIT // 1000} KB. Keep big data out of the locked paths."
    target = kits_dir() / meta["repo"] / f"{card['name']}.tar.gz"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(buffer.getvalue())
    except OSError as error:
        return f"Kit not saved: {error}"
    return f"Saved kit {meta['repo']}/{card['name']}: {len(files)} files, {max(1, size // 1000)} KB."


def read_kit(path):
    with tarfile.open(path) as tar:
        meta = json.load(tar.extractfile("kit.json"))
        files = {}
        for member in tar.getmembers():
            if member.name == "kit.json":
                continue
            name = member.name.removeprefix("files/")
            if not member.isfile() or name == member.name or Path(name).is_absolute() or ".." in Path(name).parts:
                raise Fail(f"Kit {path.name} has an unsafe entry: {member.name}")
            files[name] = (tar.extractfile(member).read(), member.mode & 0o777)
    return meta, files


def find_kit(spec):
    if "/" in spec:
        found = [kits_dir() / f"{spec}.tar.gz"]
    else:
        here = kits_dir() / repo_key() / f"{spec}.tar.gz"
        found = [here] if here.is_file() else sorted(kits_dir().glob(f"*/{spec}.tar.gz"))
    found = [path for path in found if path.is_file()]
    if len(found) != 1:
        raise Fail(f"Name one kit as repo/name. Run: climb.py kits" if found else f"No kit named {spec!r}. Run: climb.py kits")
    return found[0]


def init_command(meta):
    words = ["python3", os.path.abspath(__file__), "init", meta["name"], "--goal", meta["goal"], "--direction", meta["direction"]]
    for check in [meta["check"]] if isinstance(meta["check"], str) else meta["check"]:
        words += ["--check", check]
    for guard in meta["guards"]:
        words += ["--guard", guard]
    for extra in meta.get("repos") or []:
        words += ["--repo", extra["path"]]
    for pattern in meta.get("score") or []:
        words += ["--score", pattern]
    for flag, key in (("--target", "target"), ("--holdout", "holdout"), ("--max-steps", "max_steps"), ("--max-hours", "max_hours"),
                      ("--errors", "errors"), ("--work", "work")):
        if meta.get(key) is not None:
            words += [flag, str(meta[key])]
    words += ["--after", meta["after"], "--runs", str(meta["runs"]), "--min-gain", str(meta["min_gain"]), "--timeout", str(meta["timeout"])]
    for flag in ("paired", "hard", "perf"):
        if meta.get(flag):
            words.append(f"--{flag}")
    for lock in meta["lock"]:
        words += ["--lock", lock]
    words += ["--assignment", "<id>"]
    return shlex.join(words)


def run_holdout(folder, card, reason):
    if not card["holdout"]:
        return None
    score, _, _ = measure([card["holdout"]], card["runs"], card["timeout"])
    append(folder, {"kind": "holdout", "score": score, "visible": card["best"]["score"], "why": reason})
    return score


def refuse(folder, why, assignment=None):
    """Log an init that was turned away, in the climb's own log, then stop."""
    folder.mkdir(parents=True, exist_ok=True)
    row = {"kind": "refused", "why": why.splitlines()[0]}
    if assignment:
        row["assignment"] = assignment
    append(folder, row)
    raise Fail(why)


def cmd_init(args):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", args.name):
        raise Fail("Use a short lowercase name with dashes, like build-speed.")
    folder = climbs_dir() / args.name
    if (folder / "card.json").exists():
        raise Fail(f"Climb {args.name!r} already exists. Resume it with: climb.py status {args.name}")
    exclude_state()
    if args.perf and not (args.errors and args.work):
        refuse(folder, "--perf needs --errors and --work. A faster run that fails more requests, or skips the work, is not a win. "
                       "Print each count in the check output and name it with a regex, like "
                       "--errors 'errors: (\\d+)' --work 'processed: (\\d+)'.", assignment=args.assignment)
    threshold(args.min_gain, 1)
    lock = [os.path.relpath(os.path.abspath(path), repo()) for path in args.lock or []]
    roots = [repo()]
    for path in args.repo or []:
        top = Path(git("rev-parse", "--show-toplevel", cwd=path))
        if top in roots:
            raise Fail(f"--repo {path} is already part of this climb.")
        roots.append(top)
    changed = changed_files(roots)
    stray = outside(changed, lock)
    if stray:
        refuse(
            folder,
            "Commit or set aside changes outside the locked check files first: "
            + ", ".join(stray[:5]),
            assignment=args.assignment,
        )
    big = too_big(changed)
    if big:
        refuse(folder, f"A file is over {COMMIT_LIMIT // 1_000_000} MB and would be committed: {big[0]}. "
                       f"Move big data under .hill-climb/{args.name}/data/.", assignment=args.assignment)
    folder.mkdir(parents=True, exist_ok=True)
    trees = snapshot(roots)
    try:
        counts = {}
        score, spread, seconds = measure(args.check, args.runs, args.timeout, folder / "best.txt", args.score,
                                         {name: pattern for name, pattern in (("errors", args.errors), ("work", args.work)) if pattern}, counts)
        target = bar(args.target, score, args.direction)
        failed = failing_guards(args.guard or [], args.timeout)
        if failed:
            raise Fail(f"A guard already fails before the climb starts: {failed[0]}\n{failed[1]}")
        edited, made = written(trees)
        if edited:
            raise Fail(f"Can't start: {edited_while_scoring(edited, lock)}. A check and its guards must not edit files.")
        drop_new(trees)
    except Fail as error:
        refuse(folder, str(error), assignment=args.assignment)
    finally:
        forget(trees)
    locked = fingerprint(lock) if lock else None
    bases = [git("branch", "--show-current", cwd=path) for path in roots]
    if not args.here:
        for path in roots:
            git("switch", "-q", "-c", f"climb/{args.name}", cwd=path)
    commit(trees, f"climb({args.name}): add the check")
    base = bases[0]
    card = {
        "name": args.name,
        "goal": args.goal,
        "check": args.check,
        "score": args.score or [],
        "direction": args.direction,
        "guards": args.guard or [],
        "perf": args.perf,
        "errors": args.errors,
        "work": args.work,
        "counts": counts,
        "target": target,
        "target_text": args.target,
        "after": args.after,
        "runs": args.runs,
        "min_gain": args.min_gain,
        "timeout": args.timeout,
        "holdout": args.holdout,
        "lock": lock,
        "fingerprint": locked,
        "max_steps": args.max_steps,
        "paired": args.paired,
        "max_hours": args.max_hours,
        "hard": args.hard,
        "started": time.time(),
        "base": base,
        "branch": git("branch", "--show-current"),
        "start_commit": git("rev-parse", "HEAD"),
        "assignment": args.assignment,
        "repos": [{"path": str(path), "base": bases[index + 1], "branch": git("branch", "--show-current", cwd=path),
                   "start_commit": git("rev-parse", "HEAD", cwd=path)} for index, path in enumerate(roots[1:])],
    }
    for path in roots[1:]:
        exclude_state(path)
        (path / ".hill-climb").mkdir(exist_ok=True)
        (path / ".hill-climb" / "home").write_text(f"{repo()}\n")
    card["baseline"] = score
    card["best"] = {"score": score, "commit": card["start_commit"], "step": 0}
    save(folder, card)
    baseline_row = {"kind": "baseline", "score": score, "spread": spread, "seconds": round(seconds, 2), **counts}
    if args.assignment:
        baseline_row["assignment"] = args.assignment
    append(folder, baseline_row)
    holdout = run_holdout(folder, card, "baseline")
    also = f" in {len(roots)} repos" if len(roots) > 1 else ""
    print(f"Climb {args.name} started on {card['branch']}{also}. Check output: {folder / 'best.txt'}")
    if made:
        print(f"Not committed, written by the check or a guard: {listed(made)}")
    print(save_kit(folder, card))
    print(f"Baseline {number(score)} ({args.direction}), check takes {seconds:.1f}s.")
    print(f"Round choice: for multiple ideas, run: climb.py choose {args.name} --ideas N --independent yes|no --slots N --setup S --wait S --combine S --seq-cpu S --par-cpu S [--seq-extra S]")
    if counts:
        print(f"Counters {counted(counts)}. A step that raises errors or lowers work is undone, whatever it scores.")
    if holdout is not None:
        print(f"Holdout baseline {number(holdout)}.")
    step_seconds = seconds * step_repetition_factor(args.runs, args.paired)
    if step_seconds > SLOW_STEP:
        print(
            f"Warning: each step will take about {step_seconds / 60:.0f} min to score. Aim for under "
            f"{SLOW_STEP // 60} min: count the work instead of timing it, or score a sample, and move "
            f"the slow measure to --holdout. See 'Fast checks' in references/checks.md."
        )
    if args.runs > 1 and spread > threshold(args.min_gain, score):
        percent = 100 * spread / abs(score) if score else 0
        print(
            f"Warning: the score moved {number(spread)} ({percent:.1f}%) between runs with no code change. "
            f"Set --min-gain above that, or a lucky run will count as a win. A percent like "
            f"--min-gain {max(1, round(percent * 1.5))}% keeps working as the score shrinks. "
            f"If the machine's load changes the score, add --paired."
        )
    if not args.guard:
        risk = ("A crash that stops the tests can print fewer failures and win." if args.score and args.direction == "min"
                else "A kept step can break anything the check does not measure.")
        print(f"Warning: no guard. {risk} Add --guard with the tests that pass today, or a build or typecheck.")
    if target is not None:
        print(f"Bar {number(target)}, then {args.after}.")
    if target is not None and reached(card, score):
        print("Warning: the baseline already meets the bar. Pick a harder bar.")


def cmd_try(args):
    folder = resolve(args.name)
    card = load(folder)
    roots = checkouts(card)
    for path, branch in zip(roots, [card["branch"], *(extra["branch"] for extra in card.get("repos", []))]):
        if git("branch", "--show-current", cwd=path) != branch:
            raise Fail(f"Switch {path} to {branch} first.")
    steps = [row for row in rows(folder) if row["kind"] == "step"]
    over = []
    if card["max_steps"] and len(steps) >= card["max_steps"]:
        over.append(f"{len(steps)} of {card['max_steps']} steps")
    if card.get("max_hours") and hours(card) >= card["max_hours"]:
        over.append(f"{hours(card):.1f} of {number(card['max_hours'])} hours")
    if over and (card.get("hard") or not gaining(steps)):
        why = "" if card.get("hard") else f" and no gain in the last hour or {PLATEAU} steps"
        raise Fail(f"Budget used: {' and '.join(over)}{why}. {MORE}")
    if over:
        print(f"Past the limit ({' and '.join(over)}), but still gaining, so the climb goes on.")
    if (folder / "pending-tree").exists():
        raise Fail(interrupted(folder))
    if card["lock"] and fingerprint(card["lock"]) != card["fingerprint"]:
        raise Fail(
            "Locked files changed. Undo those edits, or if the check itself is wrong, "
            "run: climb.py relock --why '<reason>'"
        )
    if not dirty(roots):
        raise Fail("No change to try. Edit the code first.")
    step = len(steps) + 1
    best = card["best"]["score"]
    row = {"kind": "step", "step": step, "idea": args.idea}
    if card.get("assignment"):
        row["assignment"] = card["assignment"]
    big = too_big(changed_files(roots))
    if big:
        undo(card)
        append(folder, {**row, "result": "broke", "why": f"would commit a file over {COMMIT_LIMIT // 1_000_000} MB: {big[0]}"})
        print(f"step {step} broke   {args.idea}\nWould commit a file over {COMMIT_LIMIT // 1_000_000} MB: {big[0]}\n"
              f"Write big output under .hill-climb/{card['name']}/data/.\nUndone.")
        return
    trees = snapshot(roots)
    try:
        return scored_step(folder, card, args, roots, trees, step, best, row)
    finally:
        forget(trees)


def scored_step(folder, card, args, roots, trees, step, best, row):
    pins = {path: head_of(path) for path in trees}
    try:
        try:
            counts = {}
            if card.get("paired"):
                score, row["pair"], seconds = paired(folder, card, trees, counts)
            else:
                score, _, seconds = measure(card["check"], card["runs"], card["timeout"], folder / "last.txt", card["score"],
                                            counter_patterns(card), counts)
        finally:
            if put_back(pins):
                raise Fail("the check moved HEAD")
    except Fail as error:
        undo(card)
        (folder / "pending-tree").unlink(missing_ok=True)
        lines = str(error).splitlines()
        why = lines[0] if len(lines) == 1 else f"{lines[0]}: {lines[-1].strip()[:120]}"
        append(folder, {**row, "result": "broke", "why": why})
        print(f"step {step} broke   {args.idea}\n{error}\nUndone. Full output: {folder / 'last.txt'}")
        return
    row.update(score=score, seconds=round(seconds, 2), **counts)
    held = score >= best if card["direction"] == "max" else score <= best
    if not (better(card, score, best) or args.fix and held):
        undo(card)
        append(folder, {**row, "result": "undone", "why": "score got worse" if args.fix else "no gain"})
        print(f"step {step} undone  {number(score)} (best {number(best)})  {args.idea}\nOutput: {folder / 'last.txt'}")
        return
    regression = counter_regression(card, counts)
    failed = (regression, "") if regression else failing_guards(card["guards"], card["timeout"])
    if put_back(pins):
        failed = ("a guard moved HEAD", "")
    if failed:
        undo(card)
        append(folder, {**row, "result": "undone", "why": f"guard failed: {failed[0]}"})
        print(f"step {step} undone  {number(score)} but guard failed: {failed[0]}\n{failed[1]}")
        return
    edited, made = written(trees)
    why = edited_while_scoring(edited, card["lock"]) if edited else None
    if not why:
        drop_new(trees)
        try:
            if card["lock"] and fingerprint(card["lock"]) != card["fingerprint"]:
                why = "the check or a guard changed a locked file"
        except Fail:
            why = "the check or a guard changed a locked file"
    if why:
        undo(card)
        append(folder, {**row, "result": "broke", "why": why})
        print(f"step {step} broke   {args.idea}\n{why[0].upper() + why[1:]}.\nUndone.")
        return
    commit(trees, f"climb({card['name']}): step {step} {args.idea}\n\nscore {number(score)}, was {number(best)}")
    keep_output(folder)
    card["best"] = {"score": score, "commit": git("rev-parse", "HEAD"), "step": step}
    card["counts"] = counts
    save(folder, card)
    append(folder, {**row, "result": "kept", "gain": better(card, score, best)})
    print(f"step {step} kept    {number(score)} (was {number(best)}, start {number(card['baseline'])})  {args.idea}")
    if made:
        print(f"Not committed, written by the check or a guard: {listed(made)}")
    if reached(card, score):
        holdout = run_holdout(folder, card, "bar reached")
        print(f"BAR REACHED: {number(score)} meets {number(card['target'])}. The card says: {card['after']}.")
        if holdout is not None:
            print(f"Holdout now {number(holdout)}. Compare it with the holdout baseline before you claim a win.")


def spark(values, direction):
    if len(values) < 2:
        return ""
    low, high = min(values), max(values)
    span = (high - low) or 1
    levels = [(value - low) / span for value in values]
    if direction == "min":
        levels = [1 - level for level in levels]
    return "".join(BARS[round(level * (len(BARS) - 1))] for level in levels)


def cmd_status(args):
    folder = resolve(args.name)
    card = load(folder)
    log = rows(folder)
    steps = [row for row in log if row["kind"] == "step"]
    kept = [row for row in steps if row["result"] == "kept"]
    trail = [card["baseline"]] + [row["score"] for row in kept]
    since = len(steps) - card["best"]["step"]
    reviews = [row for row in log if row["kind"] == "review"]
    last_review = reviews[-1]["step"] if reviews else None
    stuck = len(reviews) >= 2 and reviews[-2]["step"] >= card["best"]["step"]
    timed = [row["seconds"] for row in log if "seconds" in row]
    print(f"Climb {card['name']} on {card['branch']}: {card['goal']}")
    print(f"Score {number(card['baseline'])} -> {number(card['best']['score'])} ({card['direction']})  {spark(trail, card['direction'])}")
    goal = "none" if card["target"] is None else f"{number(card['target'])}, then {card['after']}"
    budget = f" of {card['max_steps']}" if card["max_steps"] else ""
    print(f"Bar {goal}. Steps {len(steps)}{budget}, kept {len(kept)}, {since} since the last gain.")
    limit = f" of {number(card['max_hours'])}" if card.get("max_hours") else ""
    pace = f", about {60 * hours(card) / len(steps):.1f} min a step" if steps else ""
    print(f"Time {hours(card):.1f}{limit} hours{pace}.")
    if card.get("counts"):
        print(f"Counters at best: {counted(card['counts'])}.")
    if timed:
        print(f"Check takes {sum(timed) / len(timed):.1f}s on average.")
    for row in log:
        if row["kind"] == "raise":
            print(f"Raised {row['why']}")
    holdouts = [row for row in log if row["kind"] == "holdout"]
    if holdouts:
        print("Holdout " + ", ".join(f"{number(row['score'])} ({row['why']})" for row in holdouts))
    for row in log[-args.last:]:
        if row["kind"] == "step":
            score = number(row["score"]) if "score" in row else "-"
            note = "" if row["result"] == "kept" else f"  [{row['why']}]"
            print(f"  {row['step']:>4} {row['result']:<6} {score:>10}  {row['idea']}{note}")
        elif row["kind"] != "holdout":
            print(f"  ---- {row['kind']}: {row.get('why', number(row.get('score', 0)))}")
    if (folder / "pending-tree").exists():
        print(interrupted(folder))
    if (folder / "notes.md").exists():
        print("Notes:\n" + tail((folder / "notes.md").read_text(), 40))
    size = folder_size(climbs_dir())
    if size > STATE_WARN:
        print(f"STORAGE: .hill-climb holds {size // 1_000_000} MB. Shrink or delete .hill-climb/{card['name']}/data/.")
    if card["target"] is not None and reached(card, card["best"]["score"]):
        print(f"BAR REACHED. {'Check the holdout, then ' if card['holdout'] else 'Then '}{card['after']}.")
    elif stuck:
        print("STUCK: two blocker reviews with no gain between them. Stop and report.")
    elif since >= PLATEAU and (last_review is None or len(steps) - last_review >= PLATEAU):
        print(f"PLATEAU: {since} steps with no gain. Do a blocker review, then log it with: climb.py review")


def cmd_holdout(args):
    folder = resolve(args.name)
    card = load(folder)
    if not card["holdout"]:
        raise Fail("This climb has no holdout check.")
    print(f"Holdout {number(run_holdout(folder, card, args.why))}, visible best {number(card['best']['score'])}.")


def cmd_raise(args):
    folder = resolve(args.name)
    card = load(folder)
    if not reached(card, card["best"]["score"]):
        raise Fail("Reach the current bar before you raise it.")
    old = card["target"]
    card["target"] = bar(args.target, card["best"]["score"], card["direction"])
    if reached(card, card["best"]["score"]):
        raise Fail("The new bar is already met. Pick a harder one.")
    save(folder, card)
    append(folder, {"kind": "raise", "why": f"bar {number(old)} -> {number(card['target'])}: {args.why}"})
    print(f"Bar raised to {number(card['target'])}.")


def cmd_relock(args):
    folder = resolve(args.name)
    card = load(folder)
    if not card["lock"]:
        raise Fail("This climb locks no files.")
    stray = outside(changed_files(checkouts(card)), card["lock"])
    if stray:
        raise Fail("Relock changes only the locked check files. Undo or try these first: " + ", ".join(stray[:5]))
    trees = snapshot(checkouts(card))
    try:
        failed = failing_guards(card["guards"], card["timeout"])
        if failed:
            raise Fail(f"A guard fails with the changed check: {failed[0]}\n{failed[1]}")
        counts = {}
        score, _, _ = measure(card["check"], card["runs"], card["timeout"], folder / "best.txt", card["score"],
                              counter_patterns(card), counts)
        edited, made = written(trees)
        if edited:
            raise Fail(f"Not relocked: {edited_while_scoring(edited, card['lock'])}.")
        drop_new(trees)
    finally:
        forget(trees)
    card["fingerprint"] = fingerprint(card["lock"])
    commit(trees, f"climb({card['name']}): fix the check\n\n{args.why}")
    card["best"] = {"score": score, "commit": git("rev-parse", "HEAD"), "step": len([r for r in rows(folder) if r["kind"] == "step"])}
    card["counts"] = counts
    save(folder, card)
    append(folder, {"kind": "relock", "why": args.why, "score": score, **counts})
    print(f"Check relocked. New best {number(score)} measured with the changed check.")
    print(save_kit(folder, card))


def cmd_budget(args):
    folder = resolve(args.name)
    card = load(folder)
    if args.off:
        card["max_hours"] = card["max_steps"] = None
    if args.hours:
        card["max_hours"] = round(hours(card) + args.hours, 2)
    if args.steps:
        card["max_steps"] = len([row for row in rows(folder) if row["kind"] == "step"]) + args.steps
    save(folder, card)
    limits = [f"{number(card['max_hours'])} hours" if card.get("max_hours") else "",
              f"{card['max_steps']} steps" if card["max_steps"] else ""]
    text = " and ".join(item for item in limits if item) or "no limit"
    append(folder, {"kind": "budget", "why": text})
    print(f"Budget now {text}.")


def cmd_review(args):
    folder = resolve(args.name)
    steps = [row for row in rows(folder) if row["kind"] == "step"]
    append(folder, {"kind": "review", "step": len(steps), "why": args.found})
    print(f"Review logged after step {len(steps)}. Climb at least {PLATEAU} more steps before the next one.")


def cmd_drop(args):
    folder = resolve(args.name)
    card = load(folder)
    if dirty(checkouts(card)):
        raise Fail("Commit or undo the current edit first.")
    if card["branch"] == card["base"]:
        raise Fail("This climb ran on its own base branch, so there is nothing to switch back to. Remove its card by hand.")
    stamp = time.strftime("%Y%m%d%H%M%S")
    kept = f"{card['branch']}-dropped-{stamp}"
    root = repo()
    restored = []
    for path, branch, base in [(root, card["branch"], card["base"])] + [
            (Path(extra["path"]), extra["branch"], extra["base"]) for extra in card.get("repos", [])]:
        if branch == base:
            continue
        old = f"{branch}-dropped-{stamp}"
        git("switch", "-q", base, cwd=path)
        git("branch", "-m", branch, old, cwd=path)
        mine = [os.path.relpath(root / lock, path) for lock in card["lock"]]
        mine = [lock for lock in mine if not lock.startswith("..") and git("ls-tree", "-r", "--name-only", old, "--", lock, cwd=path)]
        if mine:
            git("checkout", old, "--", *mine, cwd=path)
            git("reset", "-q", "--", *mine, cwd=path)
            restored += [os.path.relpath(path / lock, root) for lock in mine]
    for name in ("card.json", "log.jsonl"):
        (folder / name).unlink(missing_ok=True)
    print(f"Dropped {card['name']}. Back on {card['base']}. The old climb is on branch {kept}.")
    if restored:
        print("The check files are back in the tree, uncommitted, ready for a new init: " + ", ".join(restored))


def cmd_save(args):
    folder = resolve(args.name)
    print(save_kit(folder, load(folder)))


def cmd_kits(args):
    here = repo_key()
    found = []
    for path in kits_dir().glob("*/*.tar.gz"):
        with tarfile.open(path) as tar:
            meta = json.load(tar.extractfile("kit.json"))
        meta["check"] = " ; ".join([meta["check"]] if isinstance(meta["check"], str) else meta["check"])
        text = f"{meta['repo']} {meta['name']} {meta['goal']} {meta['check']}".lower()
        if all(word in text for word in args.words.lower().split()):
            found.append((meta["repo"] != here, -path.stat().st_mtime, str(path), meta))
    if not found:
        print("No saved kits match." if args.words else "No saved kits yet. init saves one.")
    for _, _, _, meta in sorted(found, key=lambda item: item[:3]):
        print(f"{meta['repo']}/{meta['name']:<24} {number(meta['baseline'])} -> {number(meta['best'])}  {meta['goal']}")
        print(f"    check: {meta['check']}  saved {meta['saved']}")


def cmd_reuse(args):
    path = find_kit(args.kit)
    meta, files = read_kit(path)
    root = repo()
    linked = [name for name in files if any((root / part).is_symlink() for part in [*Path(name).parents][:-1] + [Path(name)])]
    if linked:
        raise Fail("These kit paths go through a symlink. Remove it first: " + ", ".join(linked[:5]))
    clashes = [name for name, (data, _) in files.items() if (root / name).exists() and (root / name).read_bytes() != data]
    if clashes:
        raise Fail("These files exist and differ. Move them first: " + ", ".join(clashes[:5]))
    exclude_state()
    for name, (data, mode) in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(mode)
    print(f"Restored {len(files)} files from {meta['repo']}/{meta['name']}, saved {meta['saved']}.")
    print(f"Goal then: {meta['goal']}. Result: {number(meta['baseline'])} -> {number(meta['best'])}.")
    print("Edit what differs for this goal, then start with:")
    print(init_command(meta))


def cmd_list(args):
    for path in sorted(climbs_dir().glob("*/card.json")):
        card = json.loads(path.read_text())
        print(f"{card['name']:<20} {card['branch']:<28} {number(card['baseline'])} -> {number(card['best']['score'])}  {card['goal']}")


def step_repetition_factor(runs, paired):
    return 2 * (runs + runs % 2) if paired else runs + (runs > 1)


def step_duration(card, log):
    timed = [row["seconds"] for row in log if "seconds" in row and row.get("kind") in ("baseline", "step")]
    check_s = sum(timed) / len(timed) if timed else 0.0
    return check_s, check_s * step_repetition_factor(card.get("runs", 1), card.get("paired", False))


def parse_iso(text):
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def load_records(path):
    text = Path(path).read_text().strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("assignments", "jobs", "items", "records"):
            if isinstance(data.get(key), list):
                return data[key]
        return [data]
    return []


def evaluate_round_choice(check_s, step_s, ideas=None, independent=None, slots=None,
                          setup=None, wait=None, combine=None, seq_extra=0.0,
                          seq_cpu=None, par_cpu=None, reason=None):
    for flag, val in (("--setup", setup), ("--wait", wait), ("--combine", combine),
                      ("--seq-extra", seq_extra), ("--seq-cpu", seq_cpu), ("--par-cpu", par_cpu)):
        if val is not None and val < 0:
            raise Fail(f"{flag} must be non-negative.")
    required = (("ideas", ideas), ("independent", independent), ("slots", slots),
                ("setup", setup), ("wait", wait), ("combine", combine),
                ("seq_cpu", seq_cpu), ("par_cpu", par_cpu))
    missing = [name for name, val in required if val is None]
    reasons = []
    recommendation = "sequential"
    metrics = {"measured_check_seconds": round(check_s, 2), "measured_step_seconds": round(step_s, 2)}
    if missing:
        reasons.append("missing estimate: " + ", ".join(missing))
    else:
        if ideas < 2:
            reasons.append(f"only {ideas} idea to test")
        if independent != "yes":
            reasons.append("ideas are not independent")
        if slots < 2:
            reasons.append(f"no room to run separate jobs (slots: {slots})")
        if not reasons:
            waves = (ideas + slots - 1) // slots
            seq_elapsed = ideas * step_s + seq_extra
            par_elapsed = setup + wait + waves * step_s + combine
            metrics.update(seq_elapsed=round(seq_elapsed, 2), par_elapsed=round(par_elapsed, 2),
                           seq_cpu=round(seq_cpu, 2), par_cpu=round(par_cpu, 2))
            if seq_elapsed <= 0 or seq_cpu <= 0:
                reasons.append("measured check time is too small to compare")
            else:
                time_saving = (seq_elapsed - par_elapsed) / seq_elapsed
                cpu_increase = (par_cpu - seq_cpu) / seq_cpu
                metrics.update(time_saving_pct=round(time_saving * 100, 1), cpu_increase_pct=round(cpu_increase * 100, 1))
                if time_saving < (1 / 3) - 1e-9:
                    if time_saving >= 0:
                        reasons.append(f"saves only {time_saving * 100:.1f}% elapsed time (needs at least 33.3%)")
                    else:
                        reasons.append(f"adds {-time_saving * 100:.1f}% elapsed time (needs at least 33.3% saving)")
                if cpu_increase > 0.25 + 1e-9:
                    reasons.append(f"adds {cpu_increase * 100:.1f}% processor time (limit 25.0%)")
                if not reasons:
                    recommendation = "parallel"
    if reason:
        reasons.append(reason.strip())
    if recommendation == "parallel":
        detail = f"saves {metrics['time_saving_pct']:.1f}% time, {metrics['cpu_increase_pct']:+.1f}% CPU"
    else:
        detail = "; ".join(reasons)
    return {
        "recommendation": recommendation,
        "reasons": reasons,
        "missing": missing,
        "detail": detail,
        "why": f"{recommendation} ({detail})",
        "inputs": {
            "ideas": ideas, "independent": independent, "slots": slots,
            "setup": setup, "wait": wait, "combine": combine,
            "seq_extra": seq_extra, "seq_cpu": seq_cpu, "par_cpu": par_cpu,
        },
        **metrics,
    }


def cmd_choose(args, action_id=None, started_mono=None):
    folder = resolve(args.name)
    card = load(folder)
    log = rows(folder)
    check_s, step_s = step_duration(card, log)
    result = evaluate_round_choice(
        check_s, step_s,
        ideas=args.ideas, independent=args.independent, slots=args.slots,
        setup=args.setup, wait=args.wait, combine=args.combine,
        seq_extra=args.seq_extra, seq_cpu=args.seq_cpu, par_cpu=args.par_cpu,
        reason=args.reason,
    )
    assignment = card.get("assignment")
    row = {
        "kind": "choice",
        "action_id": action_id or str(uuid.uuid4()),
        **{k: v for k, v in result.items() if k != "detail"},
    }
    if assignment:
        row["assignment"] = assignment
    append(folder, row)
    if action_id and started_mono is not None:
        log_action(action_id, "choose", started_mono, "ok",
                   climb=card["name"], assignment=assignment, recommendation=result["recommendation"])
    print(f"Choice: {result['recommendation']} ({result['detail']})")
    print(f"Measured step {step_s:.1f}s (check {check_s:.1f}s).")
    if "seq_elapsed" in result:
        print(f"Round estimate: parallel {result['par_elapsed']:.1f}s vs sequential {result['seq_elapsed']:.1f}s elapsed; "
              f"parallel {result['par_cpu']:.1f}s vs sequential {result['seq_cpu']:.1f}s CPU.")
    if result["recommendation"] == "parallel":
        print("Start separate worktree jobs yourself; record each job with climb.py record-job and combine winners with one ordinary try.")
    else:
        print("Keep ordinary try steps.")


def cmd_record_job(args, action_id=None, started_mono=None):
    folder = resolve(args.name)
    card = load(folder)
    start_dt, end_dt = parse_iso(args.started), parse_iso(args.ended)
    if not start_dt or not end_dt or end_dt < start_dt:
        raise Fail("--started and --ended must be valid ISO-8601 timestamps with ended >= started.")
    assignment = card.get("assignment")
    row = {"kind": "job", "action_id": action_id or str(uuid.uuid4()),
           "job": args.job, "started": args.started, "ended": args.ended,
           "why": f"job {args.job} ({args.started} -> {args.ended})"}
    if args.worktree:
        row["worktree"] = args.worktree
    if args.score is not None:
        row["score"] = args.score
    if args.guards_ok is not None:
        row["guards_ok"] = args.guards_ok == "yes"
    if args.kept is not None:
        row["kept"] = args.kept == "yes"
    if assignment:
        row["assignment"] = assignment
    append(folder, row)
    if action_id and started_mono is not None:
        log_action(action_id, "record-job", started_mono, "ok",
                   climb=card["name"], assignment=assignment, job=args.job)
    print(f"Recorded job {args.job} ({args.started} -> {args.ended}).")


def intervals_overlap(intervals):
    ordered = sorted(intervals, key=lambda pair: (pair[0], pair[1]))
    for index in range(len(ordered) - 1):
        if ordered[index][1] > ordered[index + 1][0]:
            return True
    return False


def utc_span(row):
    s_dt, e_dt = parse_iso(row.get("started")), parse_iso(row.get("ended"))
    s_key = s_dt.astimezone(timezone.utc).isoformat() if s_dt else str(row.get("started") or "")
    e_key = e_dt.astimezone(timezone.utc).isoformat() if e_dt else str(row.get("ended") or "")
    return str(row.get("assignment") or ""), s_key, e_key


def dedupe_jobs(jobs):
    named = [r for r in jobs if str(r.get("job") or "").strip()]
    anon = [r for r in jobs if not str(r.get("job") or "").strip()]
    seen_named = set()
    seen_spans = set()
    unique = []
    for row in named:
        aid, s_key, e_key = utc_span(row)
        job_id = str(row.get("job") or "").strip()
        key = (aid, job_id, s_key, e_key)
        if key in seen_named:
            continue
        seen_named.add(key)
        seen_spans.add((aid, s_key, e_key))
        unique.append(row)
    for row in anon:
        span = utc_span(row)
        if span in seen_spans:
            continue
        seen_spans.add(span)
        unique.append(row)
    return unique


def row_timestamp(row):
    return parse_iso(row.get("ts")) or parse_iso(row.get("ended")) or parse_iso(row.get("started"))


def classify_assignment(aid, a_climb, a_jobs_raw):
    used_tool = bool(a_climb) or any(r.get("tool") == "hill-climb" for r in a_jobs_raw)
    a_jobs = dedupe_jobs(a_jobs_raw)
    indexed = list(enumerate(a_climb))
    a_steps = [(idx, r) for idx, r in indexed if r.get("kind") == "step"]
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    a_choices = sorted(
        [(idx, r) for idx, r in indexed if r.get("kind") == "choice"],
        key=lambda pair: (row_timestamp(pair[1]) or epoch, pair[0]),
    )

    valid_jobs = []
    if a_jobs:
        parsed = [(parse_iso(r.get("started")), parse_iso(r.get("ended"))) for r in a_jobs]
        valid_jobs = [(s, e) for s, e in parsed if s is not None and e is not None and e >= s]

    latest_step_ts = None
    latest_step_idx = None
    if a_steps:
        step_keys = [((row_timestamp(r) or epoch), idx) for idx, r in a_steps]
        ts_val, latest_step_idx = max(step_keys)
        latest_step_ts = ts_val if ts_val != epoch else None

    latest_job_start = max((s for s, _ in valid_jobs), default=None)
    latest_job_end = max((e for _, e in valid_jobs), default=None)

    latest_is_step = bool(a_steps) and (
        not a_jobs or (latest_step_ts is not None and (latest_job_end is None or latest_step_ts > latest_job_end))
    )
    anchor_ts = latest_step_ts if latest_is_step else latest_job_start
    anchor_idx = latest_step_idx if latest_is_step else None

    applicable_pair = a_choices[-1] if a_choices else None
    if a_choices and (anchor_ts is not None or anchor_idx is not None):
        prior = []
        for c_idx, c in a_choices:
            c_ts = row_timestamp(c)
            if c_ts is None:
                prior.append((c_idx, c))
            elif anchor_ts is not None:
                if c_ts < anchor_ts or (c_ts == anchor_ts and (anchor_idx is None or c_idx < anchor_idx)):
                    prior.append((c_idx, c))
        applicable_pair = prior[-1] if prior else None

    applicable_choice = applicable_pair[1] if applicable_pair else None
    choice = applicable_choice.get("recommendation") if applicable_choice else None
    choice_reasons = list(applicable_choice.get("reasons") or []) if applicable_choice else []
    planned_ideas = (applicable_choice.get("inputs") or {}).get("ideas") if applicable_choice else None
    choice_ts = row_timestamp(applicable_choice) if applicable_choice else None

    if a_jobs and len(valid_jobs) >= 2 and intervals_overlap(valid_jobs):
        ran = "together"
    elif a_jobs and len(valid_jobs) == len(a_jobs) and choice == "parallel":
        round_jobs = [pair for pair in valid_jobs if choice_ts is None or pair[0] >= choice_ts]
        ran = "one_at_a_time" if planned_ideas and len(round_jobs) >= planned_ideas else "unknown"
    elif latest_is_step:
        ran = "unknown" if choice == "parallel" else "one_at_a_time"
    elif a_jobs:
        ran = "one_at_a_time" if len(valid_jobs) == len(a_jobs) else "unknown"
    else:
        ran = "unknown"

    one_with_reason = (
        ran == "one_at_a_time"
        and applicable_choice is not None
        and applicable_choice.get("recommendation") == "sequential"
        and bool(choice_reasons)
    )
    return {
        "id": aid,
        "used_tool": used_tool,
        "choice": choice,
        "choice_reasons": choice_reasons,
        "ran": ran,
        "one_at_a_time_with_reason": one_with_reason,
    }


def discover_climb_logs():
    try:
        local_dir = climb_home_dir()
    except Fail:
        return []
    return [str(p) for p in sorted(local_dir.glob("*/log.jsonl"))]


def discover_action_logs(log_paths):
    candidates = [Path(os.environ.get("HILL_CLIMB_HOME") or Path.home() / ".hill-climb") / "actions.jsonl"]
    try:
        candidates.append(climb_home_dir() / "actions.jsonl")
    except Fail:
        pass
    for path in log_paths:
        candidates.append(Path(path).resolve().parent.parent / "actions.jsonl")
    seen = set()
    rows_out = []
    for cand in candidates:
        key = str(cand.resolve()) if cand.exists() else None
        if key and key not in seen:
            seen.add(key)
            rows_out.extend(load_records(cand))
    return rows_out


def cmd_report(args, action_id=None, started_mono=None):
    assignments = load_records(args.assignments)
    job_rows = []
    for path in args.jobs or []:
        job_rows.extend(load_records(path))
    log_paths = list(args.logs or []) or discover_climb_logs()
    action_rows = discover_action_logs(log_paths)
    opened_in_actions = {
        str(r["assignment"]) for r in action_rows
        if r.get("assignment") and r.get("command") in ("init", "try", "choose", "record-job")
    }
    logs_by_owner = {}
    for path in log_paths:
        resolved = Path(path).resolve()
        recs = load_records(resolved)
        card_path = resolved.parent / "card.json"
        owner = None
        if card_path.is_file():
            try:
                owner = json.loads(card_path.read_text()).get("assignment")
            except (OSError, json.JSONDecodeError):
                owner = None
        if not owner:
            owner = next((r.get("assignment") for r in recs if r.get("assignment")), None)
        for rec in recs:
            rec_owner = rec.get("assignment") or owner
            if rec_owner:
                logs_by_owner.setdefault(str(rec_owner), []).append(rec)

    items = []
    excluded = 0
    for entry in assignments:
        if entry.get("eligible", True) is False:
            excluded += 1
            continue
        aid = str(entry["id"])
        a_climb = list(logs_by_owner.get(aid, []))
        a_jobs = [r for r in job_rows if r.get("assignment") == aid] + [r for r in a_climb if r.get("kind") == "job"]
        result = classify_assignment(aid, a_climb, a_jobs)
        if aid in opened_in_actions:
            result["used_tool"] = True
        items.append(result)

    summary = {
        "eligible": len(items),
        "excluded": excluded,
        "used_tool": sum(1 for i in items if i["used_tool"]),
        "missed_starts": sum(1 for i in items if not i["used_tool"]),
        "choice_parallel": sum(1 for i in items if i["choice"] == "parallel"),
        "choice_sequential": sum(1 for i in items if i["choice"] == "sequential"),
        "choice_none": sum(1 for i in items if i["choice"] is None),
        "ran_together": sum(1 for i in items if i["ran"] == "together"),
        "ran_one_at_a_time": sum(1 for i in items if i["ran"] == "one_at_a_time"),
        "ran_one_at_a_time_with_reason": sum(1 for i in items if i["one_at_a_time_with_reason"]),
        "ran_unknown": sum(1 for i in items if i["ran"] == "unknown"),
        "items": items,
    }
    if action_id and started_mono is not None:
        log_action(action_id, "report", started_mono, "ok",
                   assignments_file=str(args.assignments),
                   jobs_files=[str(p) for p in (args.jobs or [])],
                   logs_files=log_paths,
                   **summary)
    if args.json:
        print(json.dumps(summary, indent=2))
        return
    print(f"Eligible: {summary['eligible']} (used tool: {summary['used_tool']}, missed starts: {summary['missed_starts']})")
    print(f"Choices: parallel {summary['choice_parallel']}, sequential {summary['choice_sequential']}, none {summary['choice_none']}")
    print(f"Observed runs: together {summary['ran_together']}, one at a time {summary['ran_one_at_a_time']} "
          f"(with reason: {summary['ran_one_at_a_time_with_reason']}), unknown {summary['ran_unknown']}")
    for item in items:
        reason = f" ({'; '.join(item['choice_reasons'])})" if item["choice_reasons"] else ""
        tool = "tool" if item["used_tool"] else "missed-start"
        print(f"  {item['id']:<14} {tool:<12} choice={item['choice'] or 'none':<10} ran={item['ran']}{reason}")


class RecordingParser(argparse.ArgumentParser):
    last_error = ""

    def error(self, message):
        RecordingParser.last_error = message
        super().error(message)


def parse(argv):
    RecordingParser.last_error = ""
    parser = RecordingParser(prog="climb.py", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="write the card, measure the baseline, start the branch")
    init.add_argument("name")
    init.add_argument("--goal", required=True)
    init.add_argument("--check", action="append", required=True,
                      help="command that prints the score (repeatable: they run at once and their scores add)")
    init.add_argument("--score", action="append",
                      help="regex for the score in the check output, like '(\\d+) failed'; one for all checks or one per check; the matches on the last matching line add up, no match is 0")
    init.add_argument("--perf", action="store_true",
                      help="a speed climb: needs --errors and --work, so a faster run that fails more or does less work is undone")
    init.add_argument("--errors", help="regex for the count of errors or failed items in the check output; a step that raises it is undone")
    init.add_argument("--work", help="regex for the count of input handled (items, rows, requests) in the check output, never the quantity you are shrinking; a step that lowers it is undone")
    init.add_argument("--repo", action="append", help="another git checkout the climb edits (repeatable)")
    init.add_argument("--direction", choices=["max", "min"], required=True)
    init.add_argument("--guard", action="append", help="command that must exit 0 (repeatable)")
    init.add_argument("--target", help="the bar that means done, a number or a factor like 2x")
    init.add_argument("--after", choices=["stop", "raise"], default="stop", help="what to do at the bar")
    init.add_argument("--runs", type=int, default=1, help="runs per score, median wins, plus one warm-up run")
    init.add_argument("--min-gain", default="0", help="smallest change that counts, a number or a percent like 2%%")
    init.add_argument("--timeout", type=int, default=1800, help="seconds per check run")
    init.add_argument("--holdout", help="check on cases the climber never sees")
    init.add_argument("--lock", action="append", help="file or folder the climber may not edit")
    init.add_argument("--max-steps", type=int, help="soft limit: past it, steps go on while they still gain")
    init.add_argument("--max-hours", type=float, help="soft limit in hours since init, like --max-steps")
    init.add_argument("--hard", action="store_true", help="stop exactly at --max-steps and --max-hours")
    init.add_argument("--paired", action="store_true",
                      help="score each step against the best commit in alternating runs, for checks the machine's load moves")
    init.add_argument("--here", action="store_true", help="climb on the current branch")
    init.add_argument("--assignment", help="assignment id (e.g. AGENT-688) attached to this climb's logs")

    attempt = sub.add_parser("try", help="score the current edit, keep it or undo it")
    attempt.add_argument("idea")
    attempt.add_argument("--fix", action="store_true", help="keep a fix that holds the score, for a break the guards missed")
    attempt.add_argument("--name")

    status = sub.add_parser("status", help="where the climb stands")
    status.add_argument("name", nargs="?")
    status.add_argument("--last", type=int, default=10)

    holdout = sub.add_parser("holdout", help="run the holdout check now")
    holdout.add_argument("name", nargs="?")
    holdout.add_argument("--why", default="milestone")

    bump = sub.add_parser("raise", help="set a harder bar after reaching this one")
    bump.add_argument("target", help="a number or a factor like 2x over the current best")
    bump.add_argument("--why", required=True)
    bump.add_argument("--name")

    relock = sub.add_parser("relock", help="accept a fixed check and measure again")
    relock.add_argument("name", nargs="?", default=argparse.SUPPRESS)
    relock.add_argument("--why", required=True)
    relock.add_argument("--name")

    budget = sub.add_parser("budget", help="give more hours or steps, or remove the limits")
    budget.add_argument("--hours", type=float, help="hours from now")
    budget.add_argument("--steps", type=int, help="steps from now")
    budget.add_argument("name", nargs="?", default=argparse.SUPPRESS)
    budget.add_argument("--off", action="store_true", help="remove both limits")
    budget.add_argument("--name")

    review = sub.add_parser("review", help="log a blocker review and what it found")
    review.add_argument("found")
    review.add_argument("--name")

    drop = sub.add_parser("drop", help="abandon a climb, go back to the base branch, keep the old branch")
    drop.add_argument("name", nargs="?")

    listing = sub.add_parser("list", help="show every climb in this repo")

    keep = sub.add_parser("save", help="save the check, guards, and notes as a reusable kit")
    keep.add_argument("name", nargs="?")

    kits = sub.add_parser("kits", help="list saved kits from every repo, this repo first")
    kits.add_argument("words", nargs="?", default="", help="only kits whose name, goal, or check has these words")

    reuse = sub.add_parser("reuse", help="restore a kit's files and print its init command")
    reuse.add_argument("kit", help="name, or repo/name")

    choose = sub.add_parser("choose", help="recommend parallel or sequential for a round using measured check time")
    choose.add_argument("name", nargs="?", default=argparse.SUPPRESS)
    choose.add_argument("--name")
    choose.add_argument("--ideas", type=int, help="number of candidate ideas in this round")
    choose.add_argument("--independent", choices=["yes", "no"], help="whether ideas touch disjoint files/state and reproduce cleanly")
    choose.add_argument("--slots", type=int, help="available concurrent slots with room to run")
    choose.add_argument("--setup", type=float, help="estimated setup seconds for separate jobs")
    choose.add_argument("--wait", type=float, help="estimated waiting/queue seconds in the parallel round")
    choose.add_argument("--combine", type=float, help="estimated seconds to combine winners and run the final check")
    choose.add_argument("--seq-extra", type=float, default=0.0, help="extra elapsed seconds in the sequential round beyond ideas * measured step (e.g. required final check, setup, or wait; 0 if the last step verifies the final tree)")
    choose.add_argument("--seq-cpu", type=float, help="estimated total processor seconds for the sequential round (required; never inferred from elapsed time)")
    choose.add_argument("--par-cpu", type=float, help="estimated total processor seconds for the parallel round, summing every job plus setup and combined check (required)")
    choose.add_argument("--reason", help="optional extra reason for staying sequential")

    rec = sub.add_parser("record-job", help="record an observed worktree job receipt separately from choices")
    rec.add_argument("name", nargs="?", default=argparse.SUPPRESS)
    rec.add_argument("--name")
    rec.add_argument("--job", required=True, help="short job label")
    rec.add_argument("--started", required=True, help="ISO-8601 start timestamp")
    rec.add_argument("--ended", required=True, help="ISO-8601 end timestamp")
    rec.add_argument("--worktree", help="worktree path used")
    rec.add_argument("--score", type=float, help="measured score for this job")
    rec.add_argument("--guards-ok", choices=["yes", "no"], help="whether all guards passed")
    rec.add_argument("--kept", choices=["yes", "no"], help="whether this idea was kept in the combined try")

    rep = sub.add_parser("report", help="check eligible assignments against observed job records and climb logs")
    rep.add_argument("--assignments", required=True, help="JSON or JSONL file of eligible assignments")
    rep.add_argument("--jobs", action="append", help="JSON or JSONL file of observed job records (repeatable)")
    rep.add_argument("--logs", action="append", help="climb log.jsonl file (repeatable)")
    rep.add_argument("--json", action="store_true", help="print machine-readable JSON")
    return parser.parse_args(argv)


def main(argv=None):
    action_id = str(uuid.uuid4())
    started_mono = time.monotonic()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parse(argv)
    except SystemExit as exc:
        cmd = raw_argv[0] if raw_argv else ""
        if exc.code and cmd in ("init", "try", "choose", "record-job", "report"):
            detail = RecordingParser.last_error or f"argument parse error (exit {exc.code})"
            log_action(action_id, cmd, started_mono, "error", error=detail)
        raise
    if args.command == "report":
        try:
            cmd_report(args, action_id=action_id, started_mono=started_mono)
        except (Fail, ValueError, OSError, KeyError) as error:
            log_action(action_id, "report", started_mono, "error", error=str(error))
            print(error, file=sys.stderr)
            return 1
        return 0
    try:
        os.chdir(repo() if args.command == "init" else climb_home_dir().parent)
        held = None if args.command in ("status", "list", "kits") else hold_lock()
    except Fail as error:
        if args.command in ("init", "try", "choose", "record-job"):
            log_action(action_id, args.command, started_mono, "error",
                       error=str(error), assignment=getattr(args, "assignment", None))
        print(error, file=sys.stderr)
        return 1
    handlers = {
        "init": lambda a: (cmd_init(a), log_action(action_id, "init", started_mono, "ok", climb=a.name, assignment=a.assignment)),
        "try": cmd_try, "status": cmd_status, "holdout": cmd_holdout,
        "raise": cmd_raise, "relock": cmd_relock, "review": cmd_review, "budget": cmd_budget, "drop": cmd_drop, "list": cmd_list,
        "save": cmd_save, "kits": cmd_kits, "reuse": cmd_reuse,
        "choose": lambda a: cmd_choose(a, action_id=action_id, started_mono=started_mono),
        "record-job": lambda a: cmd_record_job(a, action_id=action_id, started_mono=started_mono),
    }
    try:
        handlers[args.command](args)
    except (Fail, ValueError) as error:
        if args.command in ("init", "try", "choose", "record-job"):
            log_action(action_id, args.command, started_mono, "error",
                       error=str(error), assignment=getattr(args, "assignment", None))
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
