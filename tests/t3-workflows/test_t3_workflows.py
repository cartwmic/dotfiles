#!/usr/bin/env python3
"""Black-box tests for native ~/.t3/workflows/ (M3, M4, M6) and schedule-approvals.yaml."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WF_DIR = REPO / "dot_t3/workflows"
APPROVALS = REPO / "dot_config/private_agent-harness/schedule-approvals.yaml"

EXPECTED_FILES = (
    "merge-gate.ts",
    "stewards.ts",
    "workstream-catchup.ts",
    "change.ts",
)

EXPECTED_SCHEDULED = (
    "steward-budget",
    "steward-email",
    "steward-homelab",
    "steward-backups",
    "steward-security",
    "steward-dotfiles-hygiene",
    "watchdog-hourly",
)


class T3WorkflowsTests(unittest.TestCase):
    def test_all_workflow_files_exist_and_parse_with_node(self):
        node = shutil.which("node")
        for name in EXPECTED_FILES:
            path = WF_DIR / name
            self.assertTrue(path.is_file(), f"missing workflow file: {path}")
            self.assertGreater(len(path.read_text(encoding="utf-8").strip()), 200)
            if node:
                r = subprocess.run(
                    [
                        node,
                        "-e",
                        "const m=require('node:module'),fs=require('node:fs'); "
                        "const js=m.stripTypeScriptTypes(fs.readFileSync(process.argv[1],'utf8')); "
                        "if(!js.includes('workflow(')) process.exit(2);",
                        str(path),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(r.returncode, 0, f"syntax error in {name}: {r.stderr}")

    def test_all_scheduled_workflows_have_approval_rows(self):
        approvals_text = APPROVALS.read_text(encoding="utf-8")
        stewards_text = (WF_DIR / "stewards.ts").read_text(encoding="utf-8")
        for name in EXPECTED_SCHEDULED:
            self.assertIn(f'"{name}"', stewards_text, f"{name} missing from stewards.ts")
            m = re.search(rf"^  {re.escape(name)}:\n([\s\S]*?)(?=^  \S|\Z)", approvals_text, re.M)
            self.assertIsNotNone(m, f"{name} missing from schedule-approvals.yaml")
            block = m.group(1)
            self.assertRegex(block, re.compile(r"^\s+enabled:\s*true\s*$", re.M), f"{name} not enabled in schedule-approvals.yaml")
            self.assertIn("approved_by: michael", block)

    def test_work_profile_excludes_workflows_and_schedule_approvals(self):
        if not shutil.which("chezmoi"):
            self.skipTest("chezmoi not installed")
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "chezmoi.yaml"
            cfg.write_text("{}\n", encoding="utf-8")

            work = subprocess.run(
                [
                    "chezmoi", "--source", str(REPO), "--config", str(cfg),
                    "--override-data", json.dumps({"profile": "axon-work-computer"}),
                    "managed",
                ],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()
            leaked = [
                p for p in work
                if ".t3/workflows" in p or "schedule-approvals.yaml" in p
            ]
            self.assertEqual(leaked, [], f"leaked to work profile: {leaked}")

            personal = subprocess.run(
                [
                    "chezmoi", "--source", str(REPO), "--config", str(cfg),
                    "--override-data", json.dumps({"profile": "personal"}),
                    "managed",
                ],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()
            for name in EXPECTED_FILES:
                self.assertIn(f".t3/workflows/{name}", personal)
            self.assertIn(".config/agent-harness/schedule-approvals.yaml", personal)


if __name__ == "__main__":
    unittest.main()
