#!/usr/bin/env python3
"""Check that the macOS pool step in .github/workflows/ci.yml runs every test of its suites exactly once.

The pool lists its commands by file (-p) and by class (-k) so they can run at once. A test file or class added later that no command
names would silently not run on macOS. This loads (does not run) every test id of each suite the pool covers, and every id each pool
command selects, and fails on an id that no command selects or that two select.
"""
import contextlib
import io
import shlex
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
# The suites the macOS job runs. A suite whose every pool line is deleted would otherwise drop out of this check too.
SUITES = ("tests/agent-browser", "tests/agent-docker", "tests/agent-events", "tests/agent-scratch", "tests/hub", "tests/instances",
          "tests/launchd-reload", "tests/mise", "tests/pnpm-store", "tests/profiles", "tests/spotlight-workshop", "tests/t3-hub",
          "tests/work-mac-instances")

# Tests that already run on Linux (scripts/ci-linux.sh), start no shell script, and have no macOS-only branch: omitted from the
# macOS pool so mise-tests stays under the 120 s target without weakening macOS shell or Darwin coverage. Each entry is
# (file_pattern, k_patterns). Every other test in SUITES (including all tests/mise files and every shell-script test) must be in
# the macOS pool once.
LINUX_ONLY_NO_SHELL = {
    "tests/hub": (
        ("test_hub.py", ("GateTest", "SwitchTest")),
    ),
    "tests/instances": (
        ("test_retired_claude_files.py", ()),
        ("test_retired_files.py", ()),
        ("test_retired_vibe.py", ()),
    ),
    "tests/profiles": (
        ("test_cursor_paths.py", ()),
        ("test_formal_verification.py", ()),
        ("test_mac_backup_removed.py", ()),
        ("test_no_bytecode.py", ()),
        ("test_shared_text_paths.py", ()),
        ("test_windows_rows.py", ()),
    ),
    "tests/t3-hub": (
        ("test_bundled_skills_binary.py", ()),
        ("test_fizzy_grove_binary.py", ()),
        ("test_homelab_chat_standing.py", ()),
        ("test_scout_t3_tools_binary.py", ()),
        ("test_seat_env_binary.py", ()),
        ("test_t3_hub.py", ("SkillRequiresTest", "FizzyGroveTest", "WorkerInstructionsTest")),
    ),
}


def ci_and_pool():
    """ci.yml's text and its pool block: the heredoc of commands fed to mise-tests-par.py."""
    ci = (REPO / ".github/workflows/ci.yml").read_text()
    blk = ci[ci.index("scripts/mise-tests-par.py <<'EOF'"):]
    return ci, blk[:blk.index("          EOF\n")]


def ids(start, pattern="test*.py", ks=()):
    loader = unittest.TestLoader()
    if ks:
        loader.testNamePatterns = ["*%s*" % k for k in ks]
    out = []

    def walk(s):
        for t in s:
            walk(t) if isinstance(t, unittest.TestSuite) else out.append(t.id())
    with contextlib.redirect_stderr(io.StringIO()):
        walk(loader.discover(start, pattern=pattern, top_level_dir=start))
    sys.path[:] = [p for p in sys.path if p != start]
    for m in [m for m in sys.modules if m.startswith("test")]:
        del sys.modules[m]
    return out


def main():
    ci, pool = ci_and_pool()
    cmds = [shlex.split(l.strip()) for l in pool.splitlines()[1:] if l.strip()]
    dirs = sorted(set(SUITES) | {a[a.index("-s") + 1] for a in cmds})
    ci_linux_path = REPO / "scripts/ci-linux.sh"
    ci_linux = ci_linux_path.read_text() if ci_linux_path.is_file() else None
    bad = 0
    for d in dirs:
        start = str(REPO / d)
        want = ids(start)
        got = []
        for a in cmds:
            if a[a.index("-s") + 1] == d:
                got += ids(start, a[a.index("-p") + 1] if "-p" in a else "test*.py", [a[i + 1] for i, x in enumerate(a) if x == "-k"])
        skipped = []
        entries = LINUX_ONLY_NO_SHELL.get(d, ())
        if entries and ci_linux is not None and d not in ci_linux:
            print("LINUX_ONLY_NO_SHELL suite not run on Linux (scripts/ci-linux.sh): %s" % d)
            bad += 1
        for pat, ks in entries:
            matched = ids(start, pat, ks)
            if ci_linux is not None and not matched:
                print("STALE LINUX_ONLY_NO_SHELL entry (matched 0 tests): %s %s %s" % (d, pat, ks))
                bad += 1
            skipped += matched
        skipped_set = set(skipped)
        expected = [i for i in want if i not in skipped_set]
        missing = sorted(set(expected) - set(got))
        both = sorted(set(got) & skipped_set)
        twice = sorted({i for i in got if got.count(i) > 1})
        for i in missing:
            print("NOT RUN by any pool command: %s %s" % (d, i))
        for i in both:
            print("BOTH IN POOL AND LINUX_ONLY_NO_SHELL: %s %s" % (d, i))
        for i in twice:
            print("RUN TWICE by the pool: %s %s" % (d, i))
        bad += len(missing) + len(both) + len(twice)
        note = " (%d Linux-only no-shell omitted)" % len(skipped_set & set(want)) if (skipped_set & set(want)) else ""
        print("%s: %d tests, every one in the pool once%s" % (d, len(expected), note) if not (missing or both or twice) else "%s: %d problems" % (d, len(missing) + len(both) + len(twice)))
    sys.exit(1 if bad else 0)


main()
