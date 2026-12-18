#!/usr/bin/env python3
"""Disposable Git tests for scripts/workflow-loc-ratchet (HARNESS_SCOPE + two-workflow rule).

Pure zero-mock tests: every case creates a fresh temporary Git repository, makes real commits,
and runs scripts/workflow-loc-ratchet as a subprocess with isolated XDG_STATE_HOME and
GITHUB_STEP_SUMMARY.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RATCHET = REPO / "scripts" / "workflow-loc-ratchet"

CHANGE_TS = "dot_t3/workflows/change.ts"
MERGE_GATE_TS = "dot_t3/workflows/merge-gate.ts"
OWNER_ANSWERS = "dot_local/bin/executable_owner-answers"
OBL_DIR = "dot_local/share/agent-harness/obligation_kernel"
CLIENTS_DIR = "dot_local/share/agent-harness/workflow_clients"
CI_YML = ".github/workflows/ci.yml"
RATCHET_PATH = "scripts/workflow-loc-ratchet"


def make_lines(prefix: str, n: int) -> str:
    return "".join(f"const {prefix}_{i} = {i};\n" for i in range(n))


def init_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    return repo


def commit_files(
    repo: Path,
    files: dict[str, str],
    *,
    delete: tuple[str, ...] = (),
    executable: tuple[str, ...] = (),
    non_executable: tuple[str, ...] = (),
    message: str = "commit",
    date: str = "2026-12-01T00:00:00+00:00",
    allow_empty: bool = False,
) -> str:
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        if rel in executable:
            os.chmod(path, 0o755)
        elif rel in non_executable:
            os.chmod(path, 0o644)
    for rel in delete:
        path = repo / rel
        if path.exists():
            path.unlink()
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
    }
    cmd = ["git", "commit", "-m", message]
    if allow_empty:
        cmd.append("--allow-empty")
    subprocess.run(cmd, cwd=repo, env=env, check=True, capture_output=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


def git_checkout_branch(repo: Path, branch: str, start_point: str) -> None:
    subprocess.run(["git", "checkout", "-b", branch, start_point], cwd=repo, check=True, capture_output=True)


def run_ratchet(
    repo: Path,
    *args: str,
    state_dir: Path,
    summary_path: Path | None,
) -> tuple[subprocess.CompletedProcess[str], list[dict]]:
    env = {k: v for k, v in os.environ.items() if k != "GITHUB_STEP_SUMMARY"}
    env["XDG_STATE_HOME"] = str(state_dir)
    if summary_path is not None:
        env["GITHUB_STEP_SUMMARY"] = str(summary_path)
    proc = subprocess.run(
        [sys.executable, str(RATCHET), *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    log_path = state_dir / "workflow-loc-ratchet" / "log.jsonl"
    records = []
    if log_path.exists():
        records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return proc, records


class WorkflowLocRatchetTests(unittest.TestCase):
    def test_negative_control_workflow_shrink_with_subsystem_growth_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_repo(root)
            c1 = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("chg", 60),
                    MERGE_GATE_TS: make_lines("mg", 20),
                    f"{CLIENTS_DIR}/existing.ts": make_lines("ex", 10),
                },
                message="base",
            )
            c2 = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("chg", 30),
                    f"{CLIENTS_DIR}/helper.ts": make_lines("help", 1260),
                },
                message="shrink workflow but grow helper",
            )
            summary = root / "summary.md"
            proc, records = run_ratchet(
                repo, "--base", c1, "--head", c2, state_dir=root / "state", summary_path=summary
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            row = records[-1]["rows"][0]
            self.assertEqual(row["verdict"], "grows")
            self.assertFalse(row["pass"])
            self.assertEqual(row["refusal_reasons"], ["subsystem-grows"])
            self.assertTrue(row["workflows_changed"])
            self.assertEqual(row["base"][0] - row["head"][0], 30)
            self.assertEqual(row["subsystem_base"][0], 90)
            self.assertEqual(row["subsystem_head"][0], 1320)
            self.assertEqual(row["subsystem_delta"], 1230)
            self.assertIn(f"{CLIENTS_DIR}/helper.ts", proc.stdout)
            self.assertIn("+1260", proc.stdout)
            self.assertIn("Coordinator", proc.stdout)
            summary_text = summary.read_text(encoding="utf-8")
            self.assertIn(f"{CLIENTS_DIR}/helper.ts", summary_text)
            self.assertIn("+1260", summary_text)

    def test_agent_418_shape_refused_with_per_file_attribution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_repo(root)
            c1 = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("c", 100),
                    MERGE_GATE_TS: make_lines("merge_gate", 100),
                    f"{CLIENTS_DIR}/existing.ts": make_lines("ex", 20),
                },
                message="base",
            )
            c2 = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("c", 161),
                    MERGE_GATE_TS: make_lines("merge_gate", 30),
                    f"{CLIENTS_DIR}/obl-context.ts": make_lines("obl", 1220),
                },
                message="agent-418 shape",
            )
            summary = root / "summary.md"
            proc, records = run_ratchet(
                repo, "--base", c1, "--head", c2, state_dir=root / "state", summary_path=summary
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            row = records[-1]["rows"][0]
            self.assertEqual(row["verdict"], "grows")
            self.assertEqual(row["refusal_reasons"], ["subsystem-grows"])
            self.assertEqual(row["base"][0], 200)
            self.assertEqual(row["head"][0], 191)
            self.assertEqual(row["subsystem_base"][0], 220)
            self.assertEqual(row["subsystem_head"][0], 1431)
            self.assertEqual(row["subsystem_delta"], 1211)
            self.assertEqual(row["subsystem_changed"][f"{CLIENTS_DIR}/obl-context.ts"]["delta"], 1220)
            self.assertEqual(row["subsystem_changed"][CHANGE_TS]["delta"], 61)
            self.assertEqual(row["subsystem_changed"][MERGE_GATE_TS]["delta"], -70)
            self.assertIn(f"{CLIENTS_DIR}/obl-context.ts", proc.stdout)
            self.assertIn("+1220", proc.stdout)

    def test_helper_only_growth_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_repo(root)
            c1 = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("chg", 20),
                    f"{OBL_DIR}/sub/x.ts": make_lines("x", 10),
                    OWNER_ANSWERS: "#!/bin/sh\necho ok\n",
                },
                executable=(OWNER_ANSWERS,),
                message="base",
            )
            c2 = commit_files(
                repo,
                {f"{OBL_DIR}/sub/x.ts": make_lines("x", 15)},
                message="grow nested ts",
            )
            proc1, rec1 = run_ratchet(
                repo, "--base", c1, "--head", c2, state_dir=root / "state", summary_path=root / "s1.md"
            )
            self.assertEqual(proc1.returncode, 1, proc1.stderr)
            self.assertEqual(rec1[-1]["rows"][0]["verdict"], "grows")
            self.assertEqual(rec1[-1]["rows"][0]["refusal_reasons"], ["subsystem-grows"])
            self.assertFalse(rec1[-1]["rows"][0]["workflows_changed"])

            git_checkout_branch(repo, "owner_grow", c1)
            c3 = commit_files(
                repo,
                {OWNER_ANSWERS: "#!/bin/sh\necho 1\necho 2\necho 3\necho 4\n"},
                executable=(OWNER_ANSWERS,),
                message="grow owner-answers",
            )
            proc2, rec2 = run_ratchet(
                repo, "--base", c1, "--head", c3, state_dir=root / "state", summary_path=root / "s2.md"
            )
            self.assertEqual(proc2.returncode, 1, proc2.stderr)
            self.assertEqual(rec2[-1]["rows"][0]["verdict"], "grows")
            self.assertEqual(rec2[-1]["rows"][0]["refusal_reasons"], ["subsystem-grows"])
            self.assertEqual(rec2[-1]["rows"][0]["subsystem_delta"], 3)

    def test_neutral_moves_respecting_both_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_repo(root)
            c1 = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("chg", 30),
                    f"{CLIENTS_DIR}/a.ts": make_lines("a", 12),
                },
                message="base",
            )
            c2 = commit_files(
                repo,
                {f"{CLIENTS_DIR}/sub/b.ts": make_lines("a", 12)},
                delete=(f"{CLIENTS_DIR}/a.ts",),
                message="move helper across subdirs",
            )
            proc1, rec1 = run_ratchet(
                repo, "--base", c1, "--head", c2, state_dir=root / "state", summary_path=root / "s1.md"
            )
            self.assertEqual(proc1.returncode, 0, proc1.stderr)
            r1 = rec1[-1]["rows"][0]
            self.assertEqual(r1["verdict"], "neutral")
            self.assertFalse(r1["workflows_changed"])
            self.assertEqual(r1["subsystem_delta"], 0)
            self.assertEqual(r1["subsystem_changed"][f"{CLIENTS_DIR}/a.ts"]["delta"], -12)
            self.assertEqual(r1["subsystem_changed"][f"{CLIENTS_DIR}/sub/b.ts"]["delta"], 12)

            git_checkout_branch(repo, "extract_from_wf", c1)
            c3 = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("chg", 20),
                    f"{CLIENTS_DIR}/a.ts": make_lines("a", 12) + make_lines("moved", 10),
                },
                message="extract 10 lines from change.ts to helper",
            )
            proc2, rec2 = run_ratchet(
                repo, "--base", c1, "--head", c3, state_dir=root / "state", summary_path=root / "s2.md"
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            r2 = rec2[-1]["rows"][0]
            self.assertEqual(r2["verdict"], "shrinks")
            self.assertTrue(r2["workflows_changed"])
            self.assertEqual(r2["subsystem_delta"], 0)
            self.assertEqual(r2["base"][0] - r2["head"][0], 10)

    def test_invalid_workflow_only_moves_blank_deletes_and_line_joining_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_repo(root)
            c1 = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("chg", 20) + "\n\n",
                    MERGE_GATE_TS: make_lines("mg", 20),
                },
                message="base",
            )
            c_move = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("chg", 10) + "\n\n",
                    MERGE_GATE_TS: make_lines("mg", 20) + make_lines("chg", 10),
                },
                message="move between main workflows",
            )
            proc_m, rec_m = run_ratchet(
                repo, "--base", c1, "--head", c_move, state_dir=root / "state", summary_path=root / "sm.md"
            )
            self.assertEqual(proc_m.returncode, 1, proc_m.stderr)
            self.assertEqual(rec_m[-1]["rows"][0]["verdict"], "grows")
            self.assertEqual(rec_m[-1]["rows"][0]["refusal_reasons"], ["workflows-not-shrinking"])

            git_checkout_branch(repo, "blank_del", c1)
            c_blank = commit_files(
                repo,
                {CHANGE_TS: make_lines("chg", 20)},
                message="delete blank lines only",
            )
            proc_b, rec_b = run_ratchet(
                repo, "--base", c1, "--head", c_blank, state_dir=root / "state", summary_path=root / "sb.md"
            )
            self.assertEqual(proc_b.returncode, 1, proc_b.stderr)
            self.assertEqual(rec_b[-1]["rows"][0]["refusal_reasons"], ["workflows-not-shrinking"])

            git_checkout_branch(repo, "join_lines", c1)
            lines = make_lines("chg", 20).splitlines()
            joined = lines[0] + " " + lines[1] + "\n" + "\n".join(lines[2:]) + "\n\n\n"
            c_join = commit_files(repo, {CHANGE_TS: joined}, message="join two lines")
            proc_j, rec_j = run_ratchet(
                repo, "--base", c1, "--head", c_join, state_dir=root / "state", summary_path=root / "sj.md"
            )
            self.assertEqual(proc_j.returncode, 1, proc_j.stderr)
            self.assertEqual(rec_j[-1]["rows"][0]["refusal_reasons"], ["workflows-not-shrinking"])

    def test_positive_controls_genuine_reductions_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_repo(root)
            c1 = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("chg", 20),
                    f"{CLIENTS_DIR}/a.ts": make_lines("a", 20),
                },
                message="base",
            )
            c_wf = commit_files(repo, {CHANGE_TS: make_lines("chg", 15)}, message="shrink workflow")
            proc1, rec1 = run_ratchet(
                repo, "--base", c1, "--head", c_wf, state_dir=root / "state", summary_path=root / "s1.md"
            )
            self.assertEqual(proc1.returncode, 0, proc1.stderr)
            self.assertEqual(rec1[-1]["rows"][0]["verdict"], "shrinks")
            self.assertEqual(rec1[-1]["rows"][0]["subsystem_delta"], -5)

            git_checkout_branch(repo, "shrink_helper", c1)
            c_helper = commit_files(repo, {f"{CLIENTS_DIR}/a.ts": make_lines("a", 10)}, message="shrink helper")
            proc2, rec2 = run_ratchet(
                repo, "--base", c1, "--head", c_helper, state_dir=root / "state", summary_path=root / "s2.md"
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertEqual(rec2[-1]["rows"][0]["verdict"], "shrinks")
            self.assertEqual(rec2[-1]["rows"][0]["subsystem_delta"], -10)
            self.assertEqual(rec2[-1]["rows"][0]["subsystem_changed"][f"{CLIENTS_DIR}/a.ts"]["delta"], -10)

    def test_unrelated_edits_and_excluded_siblings_are_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_repo(root)
            c1 = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("chg", 10),
                    "README.md": "hello\n",
                    f"{OBL_DIR}/README.md": "docs\n",
                    f"{OBL_DIR}/proof_run.py": "print(1)\n",
                    f"{CLIENTS_DIR}/gate-movers.json": "{}\n",
                    RATCHET_PATH: "#!/usr/bin/env python3\n",
                },
                message="base",
            )
            c2 = commit_files(
                repo,
                {
                    "README.md": "hello\nworld\n",
                    f"{OBL_DIR}/README.md": "docs\nmore\n",
                    f"{OBL_DIR}/proof_run.py": "print(1)\nprint(2)\n",
                    f"{CLIENTS_DIR}/gate-movers.json": '{"a": 1}\n',
                    RATCHET_PATH: "#!/usr/bin/env python3\n# edited\n",
                },
                message="edit unrelated and excluded files alongside ratchet",
            )
            proc, records = run_ratchet(
                repo, "--base", c1, "--head", c2, state_dir=root / "state", summary_path=root / "s.md"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            row = records[-1]["rows"][0]
            self.assertEqual(row["verdict"], "untouched")
            self.assertEqual(row["subsystem_changed"], {})

    def test_guarded_file_split_refuses_ratchet_or_ci_with_any_harness_scope_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_repo(root)
            c1 = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("chg", 10),
                    f"{OBL_DIR}/a.ts": make_lines("a", 10),
                    RATCHET_PATH: "# ratchet\n",
                    CI_YML: "name: ci\n",
                },
                message="base",
            )
            c_script = commit_files(
                repo,
                {
                    f"{OBL_DIR}/a.ts": make_lines("a", 8),
                    RATCHET_PATH: "# ratchet v2\n",
                },
                message="helper + ratchet",
            )
            proc1, rec1 = run_ratchet(
                repo, "--base", c1, "--head", c_script, state_dir=root / "state", summary_path=root / "s1.md"
            )
            self.assertEqual(proc1.returncode, 1, proc1.stderr)
            self.assertEqual(rec1[-1]["rows"][0]["verdict"], "guarded-together")
            self.assertEqual(rec1[-1]["rows"][0]["refusal_reasons"], ["guarded-together"])

            git_checkout_branch(repo, "ci_split", c1)
            c_ci = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("chg", 8),
                    CI_YML: "name: ci2\n",
                },
                message="workflow + ci",
            )
            proc2, rec2 = run_ratchet(
                repo, "--base", c1, "--head", c_ci, state_dir=root / "state", summary_path=root / "s2.md"
            )
            self.assertEqual(proc2.returncode, 1, proc2.stderr)
            self.assertEqual(rec2[-1]["rows"][0]["verdict"], "guarded-together")

    def test_exact_revert_vs_disguised_partial_reverts_from_same_post_intervention_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_repo(root)
            orig_change = make_lines("chg", 40)
            base = commit_files(
                repo,
                {
                    CHANGE_TS: orig_change,
                    f"{OBL_DIR}/other.ts": make_lines("other", 10),
                    "README.md": "v1\n",
                },
                message="base",
                date="2026-12-01T00:00:00+00:00",
            )
            commit_a = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("chg", 20),
                    f"{CLIENTS_DIR}/x.ts": make_lines("x", 10),
                },
                message="shrink workflow and add x",
                date="2026-12-02T00:00:00+00:00",
            )
            intervening = commit_files(
                repo,
                {
                    f"{OBL_DIR}/other.ts": make_lines("other", 9),
                    "README.md": "v2\n",
                },
                message="intervening unrelated harness edit",
                date="2026-12-03T00:00:00+00:00",
            )

            # Exact revert branching from `intervening`
            git_checkout_branch(repo, "exact_revert", intervening)
            commit_b = commit_files(
                repo,
                {
                    CHANGE_TS: orig_change,
                    "README.md": "v3\n",
                },
                delete=(f"{CLIENTS_DIR}/x.ts",),
                message="unrelated message",
                date="2026-12-04T00:00:00+00:00",
            )
            proc_b, rec_b = run_ratchet(
                repo, "--base", intervening, "--head", commit_b, state_dir=root / "state", summary_path=root / "sb.md"
            )
            self.assertEqual(proc_b.returncode, 0, proc_b.stderr)
            rb = rec_b[-1]["rows"][0]
            self.assertEqual(rb["verdict"], "revert-of")
            self.assertEqual(rb["revert_of"], commit_a)
            expected_revert_date = subprocess.check_output(
                ["git", "show", "-s", "--format=%cI", commit_a], cwd=repo, text=True
            ).strip()
            self.assertEqual(rb["revert_date"], expected_revert_date)

            # Partial revert 1 (sibling from `intervening`): restores change.ts, keeps x.ts untouched
            git_checkout_branch(repo, "partial_keep", intervening)
            commit_c1 = commit_files(
                repo,
                {CHANGE_TS: orig_change},
                message="partial revert keeping x.ts",
                date="2026-12-04T01:00:00+00:00",
            )
            proc_c1, rec_c1 = run_ratchet(
                repo, "--base", intervening, "--head", commit_c1, state_dir=root / "state", summary_path=root / "sc1.md"
            )
            self.assertEqual(proc_c1.returncode, 1, proc_c1.stderr)
            self.assertEqual(rec_c1[-1]["rows"][0]["verdict"], "grows")

            # Partial revert 2 (sibling from `intervening`): restores change.ts, adds 1 line to x.ts
            git_checkout_branch(repo, "partial_grow", intervening)
            commit_c2 = commit_files(
                repo,
                {
                    CHANGE_TS: orig_change,
                    f"{CLIENTS_DIR}/x.ts": make_lines("x", 11),
                },
                message="partial revert growing x.ts",
                date="2026-12-04T02:00:00+00:00",
            )
            proc_c2, rec_c2 = run_ratchet(
                repo, "--base", intervening, "--head", commit_c2, state_dir=root / "state", summary_path=root / "sc2.md"
            )
            self.assertEqual(proc_c2.returncode, 1, proc_c2.stderr)
            self.assertEqual(rec_c2[-1]["rows"][0]["verdict"], "grows")
            self.assertTrue(bool(base))

    def test_misplaced_identical_line_vs_genuine_inverse_as_siblings_from_commit_a(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_repo(root)
            commit_files(
                repo,
                {CHANGE_TS: "line1\nline2\nline3\nline4\n"},
                message="base",
                date="2026-12-01T00:00:00+00:00",
            )
            commit_a = commit_files(
                repo,
                {CHANGE_TS: "line1\nline3\nline4\n"},
                message="remove line2",
                date="2026-12-02T00:00:00+00:00",
            )

            # Sibling B from A: restore exact line text at wrong position (line 3)
            git_checkout_branch(repo, "misplaced", commit_a)
            commit_b = commit_files(
                repo,
                {CHANGE_TS: "line1\nline3\nline2\nline4\n"},
                message="restore line2 at line 3",
                date="2026-12-03T00:00:00+00:00",
            )
            proc_b, rec_b = run_ratchet(
                repo, "--base", commit_a, "--head", commit_b, state_dir=root / "state", summary_path=root / "sb.md"
            )
            self.assertEqual(proc_b.returncode, 1, proc_b.stderr)
            self.assertEqual(rec_b[-1]["rows"][0]["verdict"], "grows")

            # Sibling C from A: restore exact line text at original position (line 2)
            git_checkout_branch(repo, "genuine", commit_a)
            commit_c = commit_files(
                repo,
                {CHANGE_TS: "line1\nline2\nline3\nline4\n"},
                message="restore line2 at line 2",
                date="2026-12-03T01:00:00+00:00",
            )
            proc_c, rec_c = run_ratchet(
                repo, "--base", commit_a, "--head", commit_c, state_dir=root / "state", summary_path=root / "sc.md"
            )
            self.assertEqual(proc_c.returncode, 0, proc_c.stderr)
            rc = rec_c[-1]["rows"][0]
            self.assertEqual(rc["verdict"], "revert-of")
            self.assertEqual(rc["revert_of"], commit_a)

    def test_generated_tree_baseline_scope_boundaries_and_mode_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_repo(root)
            c1 = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("chg", 10),
                    MERGE_GATE_TS: make_lines("mg", 5),
                    "dot_t3/workflows/sub/nested.ts": make_lines("nst", 3),
                    f"{OBL_DIR}/k.ts": make_lines("k", 4),
                    f"{OBL_DIR}/deep/d.ts": make_lines("d", 6),
                    f"{CLIENTS_DIR}/c.ts": make_lines("c", 7),
                    OWNER_ANSWERS: "#!/bin/sh\necho hi\n",
                    # Excluded siblings and prefix traps
                    f"{OBL_DIR}/README.md": "ignored\n" * 50,
                    f"{OBL_DIR}/proof_run.py": "x = 1\n" * 50,
                    f"{CLIENTS_DIR}/gate-movers.json": "{}\n" * 50,
                    "dot_t3/workflows/notes.md": "ignored\n" * 50,
                    "dot_t3/workflows_extra/ignored.ts": make_lines("ign", 50),
                    f"{OWNER_ANSWERS}.bak": "ignored\n" * 50,
                    "other/foo.ts": make_lines("oth", 50),
                },
                executable=(OWNER_ANSWERS,),
                message="baseline",
            )
            proc1, rec1 = run_ratchet(
                repo, "--base", c1, "--head", c1, state_dir=root / "state", summary_path=root / "s1.md"
            )
            self.assertEqual(proc1.returncode, 0, proc1.stderr)
            r1 = rec1[-1]["rows"][0]
            self.assertEqual(r1["verdict"], "untouched")
            self.assertEqual(r1["subsystem_base_files"], 7)
            self.assertEqual(r1["subsystem_base"][0], 10 + 5 + 3 + 4 + 6 + 7 + 2)
            self.assertEqual(r1["base"][0], 15)

            # Mutate only excluded files -> still untouched with identical counts
            c2 = commit_files(
                repo,
                {
                    "dot_t3/workflows/notes.md": "changed\n" * 80,
                    "dot_t3/workflows_extra/ignored.ts": make_lines("ign", 99),
                    f"{OWNER_ANSWERS}.bak": "changed\n" * 80,
                    "other/foo.ts": make_lines("oth", 99),
                },
                message="mutate excluded",
            )
            proc2, rec2 = run_ratchet(
                repo, "--base", c1, "--head", c2, state_dir=root / "state", summary_path=root / "s2.md"
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertEqual(rec2[-1]["rows"][0]["verdict"], "untouched")
            self.assertEqual(rec2[-1]["rows"][0]["subsystem_head_files"], 7)
            self.assertEqual(rec2[-1]["rows"][0]["subsystem_head"][0], 37)

            # Mode-only change on OWNER_ANSWERS (100755 -> 100644) is detected as neutral
            c3 = commit_files(
                repo,
                {OWNER_ANSWERS: "#!/bin/sh\necho hi\n"},
                non_executable=(OWNER_ANSWERS,),
                message="chmod owner-answers",
            )
            proc3, rec3 = run_ratchet(
                repo, "--base", c2, "--head", c3, state_dir=root / "state", summary_path=root / "s3.md"
            )
            self.assertEqual(proc3.returncode, 0, proc3.stderr)
            r3 = rec3[-1]["rows"][0]
            self.assertEqual(r3["verdict"], "neutral")
            self.assertEqual(r3["subsystem_delta"], 0)
            self.assertEqual(r3["subsystem_changed"][OWNER_ANSWERS]["delta"], 0)

    def test_modes_pr_merge_base_main_range_and_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_repo(root)
            c1 = commit_files(
                repo,
                {
                    CHANGE_TS: make_lines("chg", 20),
                    f"{CLIENTS_DIR}/a.ts": make_lines("a", 10),
                    RATCHET_PATH: "# v1\n",
                    CI_YML: "ratchet: v1\n",
                },
                message="c1",
            )
            c2 = commit_files(repo, {RATCHET_PATH: "# v2\n"}, message="c2 script only")
            c3 = commit_files(repo, {CI_YML: "ratchet: v2\n"}, message="c3 ci-ratchet only")
            c4 = commit_files(repo, {f"{CLIENTS_DIR}/a.ts": make_lines("a", 8)}, message="c4 shrink helper")

            # Diverged PR branch from c2 ignores c3/c4 on main when computing merge-base(c4, pr_head)
            git_checkout_branch(repo, "pr_branch", c2)
            pr_head = commit_files(repo, {CHANGE_TS: make_lines("chg", 15)}, message="pr shrink")
            proc_pr, rec_pr = run_ratchet(
                repo, "--base", c4, "--head", pr_head, state_dir=root / "state", summary_path=root / "pr.md"
            )
            self.assertEqual(proc_pr.returncode, 0, proc_pr.stderr)
            self.assertEqual(rec_pr[-1]["mode"], "pull-request")
            self.assertEqual(rec_pr[-1]["rows"][0]["parent"], c2)
            self.assertEqual(rec_pr[-1]["rows"][0]["subsystem_delta"], -5)

            # --main with valid --before judges c2..c4 (3 commits)
            proc_main, rec_main = run_ratchet(
                repo, "--main", c4, "--before", c1, state_dir=root / "state", summary_path=root / "main.md"
            )
            self.assertEqual(proc_main.returncode, 0, proc_main.stderr)
            self.assertEqual(rec_main[-1]["mode"], "main")
            self.assertEqual(len(rec_main[-1]["rows"]), 3)
            self.assertEqual([r["guarded_touched"] for r in rec_main[-1]["rows"]], ["script", "ci-ratchet", "none"])

            # --main tip-only fallbacks: empty, all zeros, equal tip, non-ancestor
            for before_arg in ("", "0" * 40, c4, pr_head):
                proc_tip, rec_tip = run_ratchet(
                    repo, "--main", c4, "--before", before_arg, state_dir=root / "state", summary_path=None
                )
                self.assertEqual(proc_tip.returncode, 0, proc_tip.stderr)
                self.assertEqual(len(rec_tip[-1]["rows"]), 1)
                self.assertTrue(rec_tip[-1]["range"].startswith("tip-only"))

            # --audit-since flags script/ci-ratchet and hides untouched rows on stdout
            proc_aud, rec_aud = run_ratchet(
                repo, "--audit-since", c1, "--to", c4, state_dir=root / "state", summary_path=root / "audit.md"
            )
            self.assertEqual(proc_aud.returncode, 0, proc_aud.stderr)
            self.assertEqual(rec_aud[-1]["mode"], "audit")
            self.assertIn(f"audit: flagged {c2[:12]} guarded-touched=script", proc_aud.stdout)
            self.assertIn(f"audit: flagged {c3[:12]} guarded-touched=ci-ratchet", proc_aud.stdout)
            self.assertIn("audit: 3 first-parent commit(s) judged, 0 failed", proc_aud.stdout)
            self.assertNotIn("untouched", proc_aud.stdout)
            self.assertIn(c4[:12], proc_aud.stdout)

    def test_strict_git_and_usage_errors_exit_2_and_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_repo(root)
            c1 = commit_files(repo, {CHANGE_TS: make_lines("chg", 5)}, message="root")
            c2 = commit_files(repo, {CHANGE_TS: make_lines("chg", 4)}, message="second")
            state = root / "state"

            cases = [
                ("--base", "missing-ref", "--head", c2),
                ("--main", c1),
                ("--main", c2, "--before", "deadbeef" * 5),
                ("--base", c1),
                ("--unknown-flag",),
            ]
            for idx, argv in enumerate(cases):
                summary = root / f"err_{idx}.md"
                proc, records = run_ratchet(repo, *argv, state_dir=state, summary_path=summary)
                self.assertEqual(proc.returncode, 2, f"argv={argv} stdout={proc.stdout} stderr={proc.stderr}")
                self.assertEqual(records[-1]["exit"], 2)
                self.assertTrue(records[-1]["error"], f"missing error for {argv}")
                self.assertIn("ERROR", summary.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
