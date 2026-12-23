"""scripts/watchdog-files.txt names the files the watchdog scenario reads (dotfiles#1960). A line that matches no tracked file is stale (a rename left it behind),
and a PR that changes the real file would then skip the scenario. This runs the real `git ls-files` and the same `grep -E` the CI step runs."""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIST = ROOT / "scripts" / "watchdog-files.txt"


def patterns():
    return [line for line in LIST.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]


def concrete_paths(pattern):
    """The plain paths a line spells out: expand one `(a|b)` group into each alternative and drop the anchors and escapes.
    A line that still has a regex operator after that (such as `[a-z-]+`) names no fixed path and gives none."""
    group = re.search(r"\(([^()]*)\)", pattern)
    options = [pattern[: group.start()] + alt + pattern[group.end():] for alt in group.group(1).split("|")] if group else [pattern]
    paths = []
    for option in options:
        plain = option.removeprefix("^").removesuffix("$").replace("\\.", ".")
        if not re.search(r"[\[\]()+*?|\\^$]", plain):
            paths.append(plain)
    return paths


def matches(pattern, paths):
    out = subprocess.run(["grep", "-E", pattern], input="\n".join(paths), capture_output=True, text=True)
    return out.stdout.split()


class WatchdogFilesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True, check=True).stdout.split("\n")

    def test_every_line_matches_a_tracked_file(self):
        for pattern in patterns():
            with self.subTest(pattern):
                self.assertTrue(matches(pattern, self.tracked), f"{pattern} matches no tracked file: a rename left it stale")

    def test_every_alternative_in_a_line_names_a_tracked_file(self):
        """A line like `^dir/(a|b|c)\\.ts$` holds several files; renaming one must fail the test even though the line still matches the others."""
        tracked = set(self.tracked)
        for pattern in patterns():
            for path in concrete_paths(pattern):
                with self.subTest(path):
                    self.assertIn(path, tracked, f"{path} (from {pattern}) is not a tracked file: a rename left it stale")

    def test_the_files_the_ci_step_used_to_name_are_still_covered(self):
        old = ["dot_t3/workflows/stewards.ts", "dot_local/share/agent-harness/agent_check/intent-check.ts", "dot_local/share/agent-harness/seats/load-seat-models.ts",
               "dot_local/share/agent-harness/workflow_clients/ask-owner.ts", "dot_local/share/agent-harness/workflow_clients/stalled-items.ts", "scripts/quiet-bench.py",
               "tests/t3-workflows/harness_lib.py", "tests/t3-workflows/test_t3_workflows_gate_and_watchdog.py"]
        joined = "\n".join(patterns())
        for path in old:
            with self.subTest(path):
                self.assertTrue(any(matches(p, [path]) for p in patterns()), f"{path} is no longer covered\n{joined}")

    def test_an_unrelated_file_is_not_covered(self):
        self.assertFalse(any(matches(p, ["README.md", "dot_local/bin/executable_pr-open.tmpl"]) for p in patterns()))


if __name__ == "__main__":
    unittest.main()
