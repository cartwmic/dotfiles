#!/usr/bin/env python3
"""Return true/false for whether a git diff touches Blood toolchain, scripts, CI, or packages.

Used by `.github/workflows/ci.yml` (`pr-checks`) so pull requests that touch no Blood files skip the `blood` job.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys

BLOOD_PATHS = re.compile(
    r"^(?:dot_local/share/steward-checks/(?:job-(?:pace|dispatch|records)|allowance-check|allowances)\.ts$|"
    r"dot_local/share/agent-harness/hooks/t3_text_gate\.py$|blood/|scripts/blood-release/|scripts/blood_release\.py$|tests/blood/|scripts/blood\.py$|scripts/blood-changed\.py$|scripts/ci-install-tool\.sh$|scripts/decision-measures\.py$|run_onchange_after_68_blood\.sh\.tmpl$|dot_config/mise/conf\.d/blood-bin\.toml$|dot_local/bin/executable_blood-exec$|dot_local/bin/executable_decision-measures$|dot_local/bin/executable_design-matrix$|dot_local/bin/executable_repo-facts$|dot_local/bin/executable_unread-results$|"
    r"dot_local/share/blood/expected\.txt$|\.github/workflows/blood-release\.yml$|"
    r"dot_local/bin/executable_phone-notice(?:\.py)?$|tests/t3-workflows/test_phone_notice\.py$|"
    r"dot_local/bin/executable_shx-waiting$|dot_local/share/shx/(?:core/)?waiting\.mjs$|tests/shx/test_waiting\.py$|"
    r"scripts/test-changed$|tests/ci-par/(?:selector_fixture|test_test_changed[^/]*)\.py$|"
    r"tests/designing-the-smallest-version/test_rust_edges\.py$|"
    r"dot_local/share/agent-harness/canonical/skills/(?:designing-the-smallest-version/scripts/(?:test_repo_facts|repo_facts|repo_facts_io|rust_imports)|deriving-readable-docs/scripts/surfaces)\.py$)"
)
BLOOD_PIN_TOOLS = ("blood", "decision-measures", "design-matrix", "lead-next", "pace-check", "phone-notice", "repo-facts", "shx-share", "shx-waiting", "test-changed", "unread-results")


def paths_touch_blood(changed_paths: list[str], pins_diff: str = "") -> bool:
    for path in changed_paths:
        if BLOOD_PATHS.search(path):
            return True
    if "scripts/ci-tool-pins.txt" in changed_paths:
        for line in pins_diff.splitlines():
            if line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
                first = line[1:].lstrip().split(" ", 1)[0]
                if first in BLOOD_PIN_TOOLS:
                    return True
    return False


def git_changed(base: str, head: str, repo: str | None = None) -> tuple[list[str], str]:
    cmd = ["git"] + (["-C", repo] if repo else [])
    diff_range = f"{base}...{head}"
    raw = subprocess.run([*cmd, "diff", "--name-only", "--no-renames", "-z", diff_range], capture_output=True, text=True, check=True).stdout
    names = [p for p in raw.split("\0") if p]
    pins_diff = ""
    if "scripts/ci-tool-pins.txt" in names:
        pins_diff = subprocess.run([*cmd, "diff", "-U0", diff_range, "--", "scripts/ci-tool-pins.txt"], capture_output=True, text=True, check=True).stdout
    return names, pins_diff


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--repo")
    args = ap.parse_args(argv)
    names, pins_diff = git_changed(args.base, args.head, args.repo)
    print("true" if paths_touch_blood(names, pins_diff) else "false")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
