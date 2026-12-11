"""The Linux run list: the suite folders scripts/ci-linux.sh runs, read from the text of that file.

Installed beside ledger.py, so it is always test-ledger's own parser. It is applied to the text of a PR head's
scripts/ci-linux.sh; nothing from the head is imported or run. scripts/check-ci-coverage.py loads this file by path from its
own folder, so there is one parser.

linux_suites(text, tree_root) returns [(folder, pattern)] in the order the file lists them. It raises RunListError on any
token it cannot place: an unknown ci-par.py flag, a flag with no value, or a suite that is not a folder of the tree (a shell
redirect, a `$variable` or a typo would otherwise pass as a suite).
"""
import os
import re

# scripts/ci-par.py's argparse (scripts/ci-par.py:146-150), copied: each flag and the values after it. DIR is the folder a suite is.
PAR_FLAGS = {
    "--per-test": ("DIR",),
    "--split": ("N", "DIR"),
    "--shards": ("N", "DIR"),
    "--hold": ("ID",),
    "--hold-file": ("FILE",),
}


class RunListError(ValueError):
    pass


def uncommented(text):
    """The text without its comments, as scripts/check-ci-coverage.py:70-72 strips them: a commented-out command runs nothing."""
    return "\n".join(re.sub(r"(^|\s)#.*$", "", line) for line in text.splitlines())


def par_suites(words):
    """The suite entries (SUITE[:PATTERN]) of one ci-par.py command's words. A flag's values are skipped; --split, --shards and --per-test name a DIR."""
    suites, i = [], 0
    while i < len(words):
        word = words[i]
        if not word.startswith("--"):
            suites.append(word)
            i += 1
            continue
        if word not in PAR_FLAGS:
            raise RunListError("ci-par.py flag %s is not in runlist.py's table (PAR_FLAGS, copied from scripts/ci-par.py); add it there with its values" % word)
        values = PAR_FLAGS[word]
        if i + len(values) >= len(words):
            raise RunListError("ci-par.py flag %s has no value after it in scripts/ci-linux.sh" % word)
        if "DIR" in values:
            suites.append(words[i + 1 + values.index("DIR")])
        i += 1 + len(values)
    return suites


def _folder(tree_root, suite):
    if not os.path.isdir(os.path.join(tree_root, suite)):
        raise RunListError("%s is named in scripts/ci-linux.sh but is not a folder of the tree" % suite)
    return suite


def linux_suites(text, tree_root):
    """[(folder, pattern)] for the suites scripts/ci-linux.sh runs: the ci-par.py suites, then each `unittest discover -s DIR [-p PATTERN]`."""
    sh = uncommented(text).replace("\\\n", " ")
    blocks = re.findall(r"python3 scripts/ci-par\.py(.*?)\|\| status=1", sh, re.S)
    if not blocks:
        raise RunListError("scripts/ci-linux.sh has no `python3 scripts/ci-par.py ... || status=1` command")
    if len(blocks) != len(re.findall(r"python3 scripts/ci-par\.py", sh)):
        raise RunListError("a `python3 scripts/ci-par.py` command in scripts/ci-linux.sh does not end in `|| status=1`; its suites cannot be read")
    specs = []
    for block in blocks:
        words = [w.strip("'\"") for w in block.split()]
        for entry in par_suites(words):
            folder, _, pattern = entry.partition(":")
            specs.append((_folder(tree_root, folder), pattern or "test*.py"))
    if not specs:
        raise RunListError("the ci-par.py command in scripts/ci-linux.sh names no suite")
    for m in re.finditer(r"unittest discover -s (\S+)(?: -p (\S+))?", sh):
        specs.append((_folder(tree_root, m.group(1)), m.group(2) or "test*.py"))
    return specs


JS_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts")


def _test_files(words):
    return [w.strip("'\"") for w in words.split() if ".test." in w and w.strip("'\"").endswith(JS_SUFFIXES)]


def js_runs(text):
    """[(runner, [file...])] for each `node ... --test FILES` and `bun test FILES` command of scripts/ci-linux.sh, in file order.
    The files are the words after --test (node) or after `test` (bun) that are JS test files. A command with no test file is dropped."""
    sh = uncommented(text).replace("\\\n", " ")
    runs = []
    for m in re.finditer(r"\bnode\b[^\n;&|>]*?\s--test(?=\s)([^\n;&|>]*)", sh):
        runs.append(("node", _test_files(m.group(1))))
    for m in re.finditer(r"\bbun test\b([^\n;&|>]*)", sh):
        runs.append(("bun", _test_files(m.group(1))))
    return [(runner, files) for runner, files in runs if files]
