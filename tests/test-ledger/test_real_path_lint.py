"""Lint: the only way to mark a test @real_path is the bare decorator or the called form, imported from the marker module.

Every .py file under tests/ is parsed (no test runs). A file fails if it uses `real_path` in any other way: an alias
import, a decorator on a class, a decorator with arguments, an attribute form such as `support.real_path.real_path`,
or a plain call such as `real_path(f)`. A file that uses the decorator must import it from the marker module:
`from real_path import real_path` (tests/support is on sys.path) or `from tests.support.real_path import real_path`.

    python3 -m unittest discover -s tests/test-ledger -v
"""

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MARKER_MODULES = {"real_path", "tests.support.real_path"}


def problems_in(path, text):
    """The lint's complaints about one file, as strings. A file that does not parse is a complaint if it names real_path."""
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError:
        return [f"{path}: does not parse; cannot check its real_path use"] if "real_path" in text else []
    found = []
    imports_marker = False
    allowed = set()  # the Name nodes of the two valid decorator forms
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "real_path" or alias.asname == "real_path":
                    if node.module in MARKER_MODULES and alias.asname is None:
                        imports_marker = True
                    else:
                        found.append(f"{path}:{node.lineno}: real_path imported as {node.module}.{alias.name}"
                                     f" as {alias.asname}; import it bare from the marker module")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.endswith("real_path") or alias.asname == "real_path":
                    found.append(f"{path}:{node.lineno}: `import {alias.name}` gives another name for the marker")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for dec in node.decorator_list:
                if "real_path" not in ast.unparse(dec):
                    continue
                if isinstance(node, ast.ClassDef):
                    found.append(f"{path}:{dec.lineno}: @real_path on a class; mark the test function")
                    continue
                bare = isinstance(dec, ast.Name) and dec.id == "real_path"
                called = (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Name) and dec.func.id == "real_path"
                          and not dec.args and not dec.keywords)
                if bare or called:
                    allowed.add(id(dec.func if called else dec))
                else:
                    found.append(f"{path}:{dec.lineno}: decorator `{ast.unparse(dec)}` is not @real_path or @real_path()")
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "real_path" and id(node) not in allowed:
            found.append(f"{path}:{node.lineno}: `real_path` used outside a decorator")
        if isinstance(node, ast.Attribute) and node.attr == "real_path":
            found.append(f"{path}:{node.lineno}: `.real_path` attribute form; use the bare decorator")
    if allowed and not imports_marker:
        found.append(f"{path}: uses @real_path without importing it from the marker module")
    return found


class RealPathLint(unittest.TestCase):
    def test_every_test_file_uses_only_the_bare_or_called_decorator(self):
        complaints = []
        for path in sorted((ROOT / "tests").rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            complaints.extend(problems_in(path.relative_to(ROOT), path.read_text(encoding="utf-8")))
        self.assertEqual(complaints, [])

    def test_alias_import_is_refused(self):
        text = "from real_path import real_path as rp\n\n@rp\ndef test_x():\n    pass\n"
        self.assertTrue(problems_in(Path("t.py"), text))

    def test_attribute_form_is_refused(self):
        text = "import tests.support.real_path\n\n@tests.support.real_path.real_path\ndef test_x():\n    pass\n"
        self.assertTrue(problems_in(Path("t.py"), text))

    def test_decorator_with_arguments_is_refused(self):
        text = "from real_path import real_path\n\n@real_path(True)\ndef test_x():\n    pass\n"
        self.assertTrue(problems_in(Path("t.py"), text))

    def test_class_decorator_is_refused(self):
        text = "from real_path import real_path\n\n@real_path\nclass T:\n    pass\n"
        self.assertTrue(problems_in(Path("t.py"), text))

    def test_plain_call_is_refused(self):
        text = "from real_path import real_path\n\ndef test_x():\n    pass\n\nwrapped = real_path(test_x)\n"
        self.assertTrue(problems_in(Path("t.py"), text))

    def test_bare_and_called_forms_from_either_marker_module_pass(self):
        for head in ("from real_path import real_path", "from tests.support.real_path import real_path"):
            text = f"{head}\n\n@real_path\ndef test_a():\n    pass\n\n@real_path()\ndef test_b():\n    pass\n"
            self.assertEqual(problems_in(Path("t.py"), text), [], head)

    def test_decorator_without_an_import_is_refused(self):
        text = "@real_path\ndef test_x():\n    pass\n"
        self.assertTrue(problems_in(Path("t.py"), text))


if __name__ == "__main__":
    sys.exit(unittest.main())
