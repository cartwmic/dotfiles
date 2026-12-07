"""mac_backup.py and sqlite-backup.py must stay Python 3.9 syntax: the script header promises macOS system python (3.9) and later.
This host runs 3.14 and has no 3.9, so this is the only guard: it parses each file as 3.9 (`ast.parse(feature_version=(3, 9))`) and walks the tree for the
3.10+ forms that parse still accepts (`X | None` annotations, `match`, `zip(strict=)`). A syntax check, not a run on 3.9.
Run: python3 -m unittest discover -s tests/mac-backup
"""
import ast
import unittest
from pathlib import Path

DIR = Path(__file__).resolve().parents[2] / "dot_local/share/mac-backup"
FILES = ("executable_mac_backup.py", "executable_sqlite-backup.py")


def findings(source):
    """Forms newer than 3.9 that ast.parse(feature_version=(3, 9)) lets through."""
    tree = ast.parse(source, feature_version=(3, 9))
    found = []
    annotations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Match):
            found.append("match statement at line %d" % node.lineno)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "zip" and any(k.arg == "strict" for k in node.keywords):
            found.append("zip(strict=) at line %d" % node.lineno)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            annotations += [a.annotation for a in node.args.args + node.args.kwonlyargs if a.annotation] + ([node.returns] if node.returns else [])
        if isinstance(node, ast.AnnAssign):
            annotations.append(node.annotation)
    for ann in annotations:
        for sub in ast.walk(ann):
            if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                found.append("X | Y annotation at line %d" % sub.lineno)
    return found


class Python39Test(unittest.TestCase):
    def test_the_scripts_are_3_9_syntax(self):
        for name in FILES:
            self.assertEqual(findings((DIR / name).read_text()), [], name)

    def test_the_check_finds_what_it_looks_for(self):   # negative control
        self.assertTrue(findings("def f(x: int | None): pass\n"))
        self.assertTrue(findings("def f() -> int | None: pass\n"))
        self.assertTrue(findings("x: int | None = None\n"))
        self.assertTrue(findings("zip([1], [2], strict=True)\n"))
        with self.assertRaises(SyntaxError):
            findings("match x:\n    case 1:\n        pass\n")   # feature_version=(3, 9) already rejects match
        self.assertEqual(findings("def f(x: int): return x | 1\n"), [])


if __name__ == "__main__":
    unittest.main()
