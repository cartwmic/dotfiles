"""Mutant check for the Codex protect hook and mapper (AGENT-41 run 4, Slice 4).

Each entry switches off one rule in a scratch copy of the hook, the mapper or their tests (a temporary folder outside the checkout). The
protect and mapper tests must fail on every mutant. A mutant that the tests still pass is a rule no test can see, and this test fails and
names it. The unmutated copy must pass first, so a red baseline cannot hide as a caught mutant.
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HOOK = "dot_local/share/agent-harness/hooks/codex_seat_protect.py"
MAPPER = "dot_local/share/agent-harness/seats/mappers/codex.py"
COPIED = ("dot_local/share/agent-harness/hooks", "dot_local/share/agent-harness/seats", "tests/seat-policy")
TESTS = ("tests/seat-policy/test_codex_seat_protect.py", "tests/seat-policy/test_codex_mapper.py")

# (rule, file, original text, mutated text). Each original must occur exactly once in its file.
MUTANTS = [
    ("an exact protected path is refused", HOOK, "        if candidate in exact:", "        if False:"),
    ("a protected tree is refused", HOOK, "        if any(_seat_io().inside(candidate, root) for root in trees):", "        if False:"),
    ("the seat table and its recovery files are refused", HOOK,
     "        if os.path.dirname(candidate) in table_dirs and os.path.basename(candidate).startswith(TABLE_NAME):", "        if False:"),
    ("a path is also judged through its symlink target", HOOK,
     "    for candidate in {os.path.abspath(str(path)), os.path.realpath(str(path))}:", "    for candidate in {os.path.abspath(str(path))}:"),
    ("a protected folder is also judged at its target", HOOK, "    trees = trees | {os.path.realpath(p) for p in trees}", "    trees = trees | set()"),
    ("a protected file is also judged at its target", HOOK, "    exact = exact | {os.path.realpath(p) for p in exact}", "    exact = exact | set()"),
    ("the inventory rows are protected", HOOK, '    exact = {os.path.join(home, row["installed"]) for row in rows}', "    exact = set()"),
    ("the paths_for locations are protected", HOOK, "    for key, path in _seat_io().paths_for(home, seats).items():",
     "    for key, path in {}.items():"),
    ("the fixed trees are protected", HOOK, '    trees = {os.path.join(home, rel) for rel in PROTECTED_TREES}', "    trees = set()"),
    ("a folder key from paths_for is a tree, not one file", HOOK, "        (trees if key in TREE_KEYS else exact).add(path)", "        exact.add(path)"),
    ("${HOME} is expanded before a path is judged", HOOK, "    text = HOME_BRACE.sub(lambda m: home, text)", "    text = text"),
    ("$HOME is expanded before a path is judged", HOOK, "    text = HOME_PLAIN.sub(lambda m: home, text)", "    text = text"),
    ("a leading ~ is expanded before a path is judged", HOOK, "    return HOME_TILDE.sub(lambda m: home, text)", "    return text"),
    ("a computed path is refused", HOOK, "    if computed and not plain:", "    if False:"),
    ("a substitution that builds a path is refused", HOOK, '(substitutes and any("/" in word for word in words))', "(False)"),
    ("a plain read is allowed", HOOK, "plain = os.path.basename(first[0]) in READ_ONLY or", "plain = os.path.basename(first[0]) in () or"),
    ("a command that is not a read is allowed through", HOOK, "plain = os.path.basename(first[0]) in READ_ONLY or", "plain = True or"),
    ("codex-seat-launch --check is allowed", HOOK, 'and first[1:] == ["--check"])', "and False)"),
    ("an override variable is refused", HOOK, "        if any(OVERRIDE.match(word) for word in segment):", "        if False:"),
    ("a nested agent or launcher is refused", HOOK,
     '    if base in CHILD_NAMES or (base.startswith("codex-") and not (base == "codex-seat-launch" and args == ["--check"])):',
     "    if False:"),
    ("a seat-models write is refused", HOOK, '    if base == "seat-models" and (not args or args[0] not in SEAT_MODELS_READS):', "    if False:"),
    ("a patch that names no file is refused", HOOK,
     '        return _deny("codex_protected_write", "the patch names no file, or has a line this hook does not read, so it is refused")',
     '        return _allow("codex_patch_unprotected")'),
    ("a patch or write that touches a protected path is refused", HOOK, "        if protected(path, home, locs):", "        if False:"),
    ("a write that names no path is refused", HOOK,
     '    if not names:\n        return _deny("codex_protected_write", "the write names no path, so it is refused")',
     '    if False:\n        return _deny("codex_protected_write", "the write names no path, so it is refused")'),
    ("Monitor runs the shell rules", HOOK, '    if mapped in ("Bash", "Monitor"):', '    if mapped in ("Bash",):'),
    ("Write and NotebookEdit are checked by path", HOOK, '    if mapped in ("Write", "NotebookEdit"):', "    if False:"),
    ("MCP tools are left to the guard", HOOK, '    if mapped.startswith("mcp__"):', "    if False:"),
    ("a classified tool is left to the guard", HOOK, "    if seat_policy.tool_class(policy, mapped) is not None:", "    if False:"),
    ("an unclassified tool is refused", HOOK,
     '    return _deny("codex_unknown_tool", "the tool is not a known Codex tool, so it is refused")',
     '    return _allow("codex_unknown_tool")'),
    ("a crash in the decision is refused", HOOK,
     '                result = _deny("codex_protect_crash", "the protect hook failed, so the action is refused")',
     '                result = _allow("codex_protect_crash")'),
    ("the home is the installed layout, not the environment", HOOK, "    return _seat_io().install_root(str(SEATS_DIR))",
     '    return os.environ.get("HOME", "/")'),
    ("a mapper fault is still answered as a native deny", HOOK, "    except Exception:\n        return _native_deny(FALLBACK_REASON)",
     "    except Exception:\n        return '', '', 0"),
    ("apply_patch maps to Edit", MAPPER, "    if raw in TOOL_ALIASES:", "    if False:"),
    ("the T3 aliases map to the canonical server", MAPPER, "        if raw.startswith(prefix):", "        if False:"),
    ("a payload with no tool name is refused by the mapper", MAPPER,
     '        raise ValueError("payload has no tool_name")', "        return name, name"),
]


def run_tests(root):
    """0 when both protect and mapper tests pass in the scratch copy, otherwise the first failing exit code."""
    for test in TESTS:
        proc = subprocess.run([sys.executable, str(root / test)], cwd=str(root), capture_output=True, text=True, timeout=600)
        if proc.returncode != 0:
            return proc.returncode
    return 0


class ProtectMutants(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="protect-mutants-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for rel in COPIED:
            shutil.copytree(REPO / rel, self.root / rel)

    def test_the_unmutated_copy_passes(self):
        self.assertEqual(run_tests(self.root), 0, "the baseline is red, so the mutant results mean nothing")

    def test_every_mutant_makes_a_protect_or_mapper_test_fail(self):
        self.assertEqual(run_tests(self.root), 0, "the baseline is red, so the mutant results mean nothing")
        survivors = []
        for rule, rel, old, new in MUTANTS:
            path = self.root / rel
            original = path.read_text(encoding="utf-8")
            self.assertEqual(original.count(old), 1, "mutant text not found once: %s" % rule)
            try:
                path.write_text(original.replace(old, new), encoding="utf-8")
                if run_tests(self.root) == 0:
                    survivors.append(rule)
            finally:
                path.write_text(original, encoding="utf-8")
        self.assertFalse(survivors, "mutants the tests did not catch (%d of %d): %s" % (len(survivors), len(MUTANTS), " | ".join(survivors)))


if __name__ == "__main__":
    unittest.main()
