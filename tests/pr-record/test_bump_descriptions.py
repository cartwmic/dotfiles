"""The two descriptions `t3_pin_check.py --open-prs` writes (dotfiles and budget-steward) carry no agent bookkeeping, so they pass the coordinator's pr-body-check.

The record test always runs. The checker test runs the real coordinator script and skips when it is not named: this repo's CI has no coordinator
checkout. Name it with PR_BODY_CHECK_TS=<coordinator checkout>/scripts/pr-body-check.ts (a checkout at or after the cutover change).

    python3 -m unittest discover -s tests/pr-record -v
    PR_BODY_CHECK_TS=~/git/coordinator/scripts/pr-body-check.ts python3 -m unittest discover -s tests/pr-record -v
"""

import importlib.util
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "dot_local/user_scripts"
CHECKER = os.environ.get("PR_BODY_CHECK_TS")


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


T3_PIN = load("t3_pin_check", "executable_t3_pin_check.py")


class Structure(unittest.TestCase):
    def test_the_record_holds_what_the_description_no_longer_does(self):
        for text in (T3_PIN.record_text("#3685"),):
            rows = re.findall(r"(?m)^\| (\d+) \| .+ \| (?:pass|fail|n/a) \| .+ \|$", text)
            self.assertEqual(rows, [str(n) for n in range(1, 17)])
            self.assertTrue(text.rstrip("\n").splitlines()[-1].startswith("Decisions: "))


@unittest.skipUnless(CHECKER and Path(CHECKER).is_file() and shutil.which("node"), "needs node and PR_BODY_CHECK_TS (the coordinator's pr-body-check.ts)")
class Checker(unittest.TestCase):
    def check(self, body):
        with tempfile.TemporaryDirectory(prefix="bump-body-") as scratch:
            file = Path(scratch) / "body.md"
            file.write_text(body, encoding="utf-8")
            # cwd is not a git work tree, so only the description itself is read.
            return subprocess.run(["node", "--experimental-strip-types", "--disable-warning=ExperimentalWarning", CHECKER, "--body-file", str(file)],
                                  cwd=scratch, capture_output=True, text=True, timeout=120)

    def test_the_t3_pin_descriptions_pass(self):
        sums = {"x64": "a" * 64, "arm64": "b" * 64}
        pin = {"version": "0.1.9"}
        bodies = {}
        original = T3_PIN.publish
        T3_PIN.publish = lambda *a, **k: "t3-pin/0.1.10"   # no git, no push: only the description text is wanted
        try:
            for name, opener, args in (("dotfiles", T3_PIN.open_dotfiles_pr, (Path("/x"), "cartwmic/dotfiles", "0.1.10", pin, sums, True)),
                                       ("steward", T3_PIN.open_steward_pr, (Path("/x"), None, None, "0.1.10", pin, sums, True))):
                printed = opener(*args)
                bodies[name] = printed.split("\n", 1)[1].split("\nand write its agent record:")[0]
        finally:
            T3_PIN.publish = original
        for name, body in bodies.items():
            result = self.check(body)
            self.assertEqual(result.returncode, 0, name + result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
