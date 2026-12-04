"""c11 (core half): the guard core does no input or output and imports no adapter. Parsed with
ast: only re is imported; no open/print/input call, no os/sys/subprocess/time/datetime, no
adapter import, no log path in the core - the hook is the only file that touches the log, and
it uses the shared core. Also asserts the docs/gate-coverage.md row for the guard (written by
the wire-up step; this assertion fails until that lands)."""
import ast
import unittest
from pathlib import Path

from _runner import CORE, HOOK, ROOT


ALLOWED_IMPORTS = {"re"}
FORBIDDEN_MODULES = {"os", "sys", "json", "subprocess", "time", "datetime", "pathlib",
                     "importlib", "io", "builtins"}
ADAPTERS = ("browse_only_hook", "refuse_pattern_kill", "bash_rules", "executable_shell_guard",
            "antigravity_guard")
FORBIDDEN_CALLS = {"open", "print", "input", "eval", "exec"}


def tree(path):
    return ast.parse(Path(path).read_text())


class CorePurity(unittest.TestCase):

    def test_the_core_imports_only_re(self):
        imports = set()
        for node in ast.walk(tree(CORE)):
            if isinstance(node, ast.Import):
                imports.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".")[0])
        self.assertTrue(imports, "the core imports nothing at all?")
        self.assertEqual(imports, ALLOWED_IMPORTS)

    def test_the_core_does_no_io_and_no_environment_or_clock_access(self):
        for node in ast.walk(tree(CORE)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, FORBIDDEN_CALLS, ast.dump(node)[:120])
            if isinstance(node, ast.Attribute):
                self.assertFalse(
                    (isinstance(node.value, ast.Name) and node.value.id in FORBIDDEN_MODULES),
                    "the core touches %s.%s" % (getattr(node.value, "id", "?"), node.attr))

    def test_the_core_imports_no_adapter(self):
        imported = set()
        for node in ast.walk(tree(CORE)):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertEqual(imported & set(ADAPTERS), set())

    def test_the_core_never_names_the_log_or_the_state_dir(self):
        source = CORE.read_text()
        self.assertNotIn("browse-only.log", source)
        self.assertNotIn("XDG_STATE_HOME", source)
        for node in ast.walk(tree(CORE)):
            if isinstance(node, ast.Attribute):
                self.assertNotEqual(node.attr, "environ", "the core reads the environment")

    def test_the_hook_is_the_only_file_that_touches_the_log_and_uses_the_shared_core(self):
        hook = HOOK.read_text()
        self.assertIn("browse-only.log", hook)
        self.assertIn("browse_only.decide(", hook)
        self.assertIn("def load_core(", hook)


class ScriptNames(unittest.TestCase):
    """The scripts this step owns, named so check-untested-hunks finds the tests that cover them."""

    def test_the_core_and_hook_files_are_the_ones_the_tests_drive(self):
        self.assertEqual(CORE.name, "browse_only.py")
        self.assertEqual(HOOK.name, "browse_only_hook.py")
        self.assertTrue(CORE.is_file() and HOOK.is_file())


class GateCoverageRow(unittest.TestCase):

    def test_gate_coverage_has_a_browse_only_row_for_both_profiles(self):
        # The wire-up step writes this row; until it lands this test fails, on purpose.
        doc = (ROOT / "docs/gate-coverage.md").read_text()
        rows = [line for line in doc.splitlines()
                if line.startswith("|") and "browse-only" in line.lower()]
        self.assertTrue(rows, "docs/gate-coverage.md has no browse-only row yet (wire-up step)")
        ok = [r for r in rows
              if len(r.strip().strip("|").split("|")) >= 4
              and r.strip().strip("|").split("|")[1].strip().startswith("yes")
              and r.strip().strip("|").split("|")[2].strip().startswith("yes")
              and "tests/browse-only" in r]
        self.assertTrue(ok, "the browse-only row lacks a yes on both profiles or its tests: %r" % rows)


if __name__ == "__main__":
    unittest.main()
