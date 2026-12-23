"""Every /bin/sh script in the script folders either stops on error or says why it does not (A-SCR-3).

A file under dot_local/bin, dot_local/user_scripts, bin, termux or scripts whose first line is exactly `#!/bin/sh` is checked, `.tmpl` files
included (their source text is read, without the lines that only hold a template action, such as `{{ if ... -}}`). It passes when either
- its second line is `# errexit: not used because <reason>` with a reason after `because`, or
- the first line after the shebang that is neither blank nor a comment is a `set` that turns on `-e` (`set -e`, `set -eu`, `set -u -e`, ...).

`set -o errexit` does not count, nor does a `set -e` that comes after another command. Symlinks and binary files are skipped.

    python3 tests/scripts-errexit/test_errexit.py               # the test suite, on this repo
    python3 tests/scripts-errexit/test_errexit.py --root DIR    # check another tree, e.g. a git archive of origin/main
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("dot_local/bin", "dot_local/user_scripts", "bin", "termux", "scripts")
SHEBANG = b"#!/bin/sh"
REASON = b"# errexit: not used because "
# a `set` whose flag group holds e, as the first word(s) of a command: `set -e`, `set -eu`, `set -u -e`; not `set -o errexit`, not `set -- -e`
SET_E = re.compile(r"(?:^|[;&|])\s*set\s+(?:-[A-Za-z]+\s+)*-[A-Za-z]*e[A-Za-z]*(?=$|[\s;&|])")

# whole lines that hold one template action or comment and nothing else; a template comment may run over several lines
TEMPLATE_LINES = re.compile(rb"^\{\{(?:-? ?/\*.*?\*/ ?-?|[^\n{}]*)\}\}[ \t]*\n", re.M | re.S)


def _passes(data: bytes) -> bool:
    lines = data.split(b"\n")
    if len(lines) > 1 and lines[1].startswith(REASON) and lines[1][len(REASON):].strip():
        return True
    for raw in lines[1:]:
        text = raw.decode("utf-8", "replace").strip()
        if not text or text.startswith("#"):
            continue
        return SET_E.search(text.split("#", 1)[0]) is not None
    return False


def find_offending(root: Path) -> list[str]:
    """The relative paths (sorted by folder, then name) of the /bin/sh scripts under `root` that neither stop on error nor give a reason."""
    offending = []
    for folder in SCAN_DIRS:
        top = root / folder
        if not top.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(top):  # followlinks stays False: a symlinked folder is not entered
            for name in sorted(filenames):
                path = Path(dirpath) / name
                if path.is_symlink():
                    continue
                try:
                    data = path.read_bytes()
                except OSError:
                    continue
                if name.endswith(".tmpl"):
                    data = TEMPLATE_LINES.sub(b"", data)
                if b"\x00" in data[:8192] or data.split(b"\n", 1)[0] != SHEBANG:
                    continue
                if not _passes(data):
                    offending.append(path.relative_to(root).as_posix())
    return offending


def _write(root: Path, rel: str, data: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


class ErrexitTest(unittest.TestCase):
    def test_repo_has_no_offending_sh_scripts(self):
        bad = find_offending(ROOT)
        self.assertEqual(
            [], bad,
            "these /bin/sh scripts neither stop on error (set -e) nor say why not (# errexit: not used because <reason>):\n  " + "\n  ".join(bad),
        )

    def test_rules_on_one_file_each(self):
        cases = {
            # offending
            "bare": (b"#!/bin/sh\necho hi\n", False),
            "set -o errexit": (b"#!/bin/sh\nset -o errexit\n", False),
            "commented set -e": (b"#!/bin/sh\n# set -e\necho hi\n", False),
            "bare reason": (b"#!/bin/sh\n# errexit: not used because\necho\n", False),
            "reason only on blank because": (b"#!/bin/sh\n# errexit: not used because   \necho\n", False),
            "reason on line 3": (b"#!/bin/sh\n# note\n# errexit: not used because a probe fails\necho\n", False),
            "set -e after a command": (b"#!/bin/sh\necho hi\nset -e\n", False),
            "set -- -e": (b"#!/bin/sh\nset -- -e\n", False),
            "echo set -e": (b"#!/bin/sh\necho set -e\n", False),
            # passing
            "set -e": (b"#!/bin/sh\n# doc\n\nset -e\n", True),
            "set -eu": (b"#!/bin/sh\nset -eu\n", True),
            "set -u -e": (b"#!/bin/sh\nset -u -e\n", True),
            "set -e with a trailing comment": (b"#!/bin/sh\nset -e  # stop on error\n", True),
            "reason on line 2": (b"#!/bin/sh\n# errexit: not used because a probe fails and the run goes on\necho\n", True),
        }
        with tempfile.TemporaryDirectory(prefix="errexit-cases-") as tmp:
            root = Path(tmp)
            for i, (label, (data, passes)) in enumerate(cases.items()):
                rel = f"dot_local/bin/case{i}"
                _write(root, rel, data)
                if passes:
                    self.assertNotIn(rel, find_offending(root), label)
                else:
                    self.assertEqual([rel], find_offending(root), label)
                (root / rel).unlink()

    def test_red_control_names_the_offender(self):
        # one offending file in a temp tree: the check fails, names the file, and the command line exits 1
        with tempfile.TemporaryDirectory(prefix="errexit-red-") as tmp:
            root = Path(tmp)
            _write(root, "dot_local/bin/offender.tmpl", b"#!/bin/sh\necho hi\n")
            self.assertEqual(["dot_local/bin/offender.tmpl"], find_offending(root))
            done = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--root", str(root)], capture_output=True, text=True, timeout=60)
            self.assertEqual(1, done.returncode, done.stdout + done.stderr)
            self.assertIn("dot_local/bin/offender.tmpl", done.stdout)

    def test_a_template_is_read_without_its_action_lines(self):
        header = b"{{- /* a note\nover two lines */ -}}\n{{ if ne .profile \"personal\" -}}\n"
        body = b"#!/bin/sh\n{{ if .x -}}\n# one\n{{ else -}}\n# two\n{{ end -}}\n"
        for label, data, passes in (("actions between the comments", body + b"set -eu\n", True), ("a header before the shebang", header + body + b"set -eu\n", True),
                                    ("no set -e", body + b"echo hi\n", False), ("a header hides nothing", header + body + b"echo hi\n", False)):
            with self.subTest(label), tempfile.TemporaryDirectory(prefix="errexit-template-") as tmp:
                _write(Path(tmp), "dot_local/bin/case.tmpl", data)
                self.assertEqual([] if passes else ["dot_local/bin/case.tmpl"], find_offending(Path(tmp)))

    def test_skips_symlinks_binaries_other_shebangs_and_other_folders(self):
        with tempfile.TemporaryDirectory(prefix="errexit-skip-") as tmp:
            root = Path(tmp)
            _write(root, "dot_local/bin/real-target", b"#!/bin/sh\necho hi\n")
            os.symlink(root / "dot_local/bin/real-target", root / "dot_local/bin/link")
            _write(root, "dot_local/bin/binary", b"#!/bin/sh\n\x00\x01echo\n")
            _write(root, "dot_local/bin/bash-script", b"#!/usr/bin/env bash\necho hi\n")
            _write(root, "tests/elsewhere", b"#!/bin/sh\necho hi\n")
            self.assertEqual(["dot_local/bin/real-target"], find_offending(root))

    def test_root_argument_on_a_missing_folder_finds_nothing(self):
        with tempfile.TemporaryDirectory(prefix="errexit-empty-") as tmp:
            self.assertEqual([], find_offending(Path(tmp)))


def main(argv=None):
    parser = argparse.ArgumentParser(description="List /bin/sh scripts that neither stop on error nor give a reason; no --root runs the tests.")
    parser.add_argument("--root", type=Path, help="check this tree instead of running the tests (for example a git archive of origin/main)")
    args = parser.parse_args(argv)
    if args.root is None:
        unittest.main(argv=[sys.argv[0]])
        return
    bad = find_offending(args.root)
    for rel in bad:
        print(rel)
    print(f"{len(bad)} /bin/sh script(s) neither stop on error nor give a reason")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
