"""End-to-end tests for the review-gaps Blood command (WAL SQLite, scripted gh, bundles, chats, traces, floor)."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from blood_toolchain import BLOOD_CLI, PINS, compiler

REPO = Path(__file__).resolve().parents[2]
PKG = REPO / "blood/review-gaps"
sys.path.insert(0, str(REPO / "tests/support"))
import t3_store  # noqa: E402


def _build_binary(out_dir: Path) -> Path | None:
    binary = out_dir / "review-gaps"
    blood = compiler()
    # The release cannot be published until these tests pass. Build the checkout
    # with the pinned toolchain wherever possible, including a clean CI runner.
    if not blood and BLOOD_CLI.check_clang()[0] and BLOOD_CLI.read_pin(PINS, "blood", BLOOD_CLI.host_platform()):
        blood = BLOOD_CLI.ensure_cached_blood(PINS)
    if not blood:
        platform = BLOOD_CLI.host_platform()
        pin = BLOOD_CLI.read_pin(PINS, PKG.name, platform)
        source = BLOOD_CLI.expected_source_hashes(REPO, [PKG])[PKG.name][:12]
        if not pin or pin[2] != f"{PKG.name}-{source}-{platform}.tar.gz":
            return None
        subprocess.run(["sh", REPO / "scripts/ci-install-tool.sh", PKG.name, out_dir],
                       env={**os.environ, "CI_TOOL_PINS": str(PINS)}, check=True)
        return binary
    if not BLOOD_CLI.fetch_locked_deps(blood, PKG):
        raise AssertionError("blood pkg fetch failed for review-gaps")
    res = subprocess.run(
        [blood, "build", "-o", str(binary)],
        cwd=str(PKG),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if res.returncode != 0:
        raise AssertionError(f"blood build failed:\n{res.stdout}\n{res.stderr}")
    return binary


def _write_fake_gh(bin_dir: Path, list_by_repo: dict[str, list[dict]], view_by_key: dict[str, dict]) -> Path:
    data = bin_dir / "gh-data.json"
    data.write_text(json.dumps({"list": list_by_repo, "view": view_by_key}))
    script = bin_dir / "gh"
    script.write_text(
        f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
cfg = json.load(open({str(data)!r}))
repo = args[args.index("--repo") + 1]
if args[0] == "pr" and args[1] == "list":
    assert "--search" in args, args
    print(json.dumps(cfg["list"][repo]))
elif args[0] == "pr" and args[1] == "view":
    num = args[2]
    print(json.dumps(cfg["view"][f"{{repo}}#{{num}}"]))
else:
    sys.exit(2)
"""
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


class ReviewGapsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.binary = _build_binary(Path(cls._tmp.name))

    def setUp(self):
        if self.binary is None:
            self.skipTest("not run here, no compiler and no matching review-gaps release")

    def _populate_store(self, t3_home: Path) -> None:
        t3_store.add(
            t3_home,
            "workflow_runs",
            run_id="r1",
            workflow="review",
            input_json=json.dumps({"repo": "cartwmic/dotfiles", "pr": 3003}),
            result_json=json.dumps({"outcome": "reviewed"}),
            ended_at="2026-12-28T11:00:00Z",
            updated_at="2026-12-28T11:00:00Z",
        )
        t3_store.add(
            t3_home,
            "workflow_runs",
            run_id="r2",
            workflow="review",
            input_json=json.dumps({"repo": "cartwmic/dotfiles", "pr": 3002}),
            result_json=json.dumps({"outcome": "incomplete"}),
            ended_at="2026-12-27T11:00:00Z",
            updated_at="2026-12-27T11:00:00Z",
        )
        # Workflow child thread of an incomplete review run must NOT mark #3002 reviewed
        t3_store.add(
            t3_home,
            "orchestration_v2_projection_threads",
            thread_id="workflow:wf-incomplete",
            title="Review cartwmic/dotfiles#3002 neon",
            created_at="2026-12-27T10:00:00Z",
        )
        t3_store.add(
            t3_home,
            "orchestration_v2_projection_messages",
            message_id="m2",
            thread_id="workflow:wf-incomplete",
            role="assistant",
        )
        t3_store.add(
            t3_home,
            "orchestration_v2_projection_runs",
            run_id="run-wf-inc",
            thread_id="workflow:wf-incomplete",
            status="completed",
            completed_at="2026-12-27T10:05:00Z",
        )
        # Unfinished non-workflow chat (no assistant reply) must NOT mark #3002 reviewed
        t3_store.add(
            t3_home,
            "orchestration_v2_projection_threads",
            thread_id="mcp:empty-review",
            title="Review dotfiles #3002",
            created_at="2026-12-27T11:00:00Z",
        )
        # Interrupted non-workflow chat with an assistant progress message must NOT mark #3007 reviewed
        t3_store.add(
            t3_home,
            "orchestration_v2_projection_threads",
            thread_id="mcp:interrupted-review",
            title="Review dotfiles #3007",
            created_at="2026-12-26T10:00:00Z",
        )
        t3_store.add(
            t3_home,
            "orchestration_v2_projection_messages",
            message_id="m-int",
            thread_id="mcp:interrupted-review",
            role="assistant",
        )
        t3_store.add(
            t3_home,
            "orchestration_v2_projection_runs",
            run_id="run-int",
            thread_id="mcp:interrupted-review",
            status="interrupted",
            completed_at="2026-12-26T10:01:00Z",
        )
        # Completed non-workflow chat review from BEFORE Dec 22 (still counts for a PR merged after Dec 22)
        t3_store.add(
            t3_home,
            "orchestration_v2_projection_threads",
            thread_id="mcp:chat-1",
            title="Review dotfiles #3004",
            created_at="2026-12-20T10:00:00Z",
        )
        t3_store.add(
            t3_home,
            "orchestration_v2_projection_runs",
            run_id="run-chat-1",
            thread_id="mcp:chat-1",
            status="completed",
            completed_at="2026-12-20T10:05:00Z",
        )

    def test_end_to_end_wal_scripted_gh_bundles_traces_chats_and_floor(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            t3_home = root / "t3"
            self._populate_store(t3_home)
            db = t3_home / "userdata" / "statev2.sqlite"
            # Hold an open WAL writer with an uncheckpointed assistant reply for mcp:chat-1
            with t3_store.wal_writer(
                t3_home,
                "orchestration_v2_projection_messages",
                message_id="m1",
                thread_id="mcp:chat-1",
                role="assistant",
            ):
                traces = root / "traces"
                (traces / "dotfiles#3001").mkdir(parents=True)
                (traces / "dotfiles#3001" / "findings.jsonl").write_text(
                    json.dumps({"event": "round", "at": "2026-12-28T11:00:00Z", "round": 1}) + "\n"
                )
                # Escape-only findings.jsonl (like post-merge escape logged by land-io) must NOT mark #3002 reviewed
                (traces / "dotfiles#3002").mkdir(parents=True)
                (traces / "dotfiles#3002" / "body.src.md").write_text("draft\n")
                (traces / "dotfiles#3002" / "pr-record.md").write_text("record\n")
                (traces / "dotfiles#3002" / "findings.jsonl").write_text(
                    json.dumps({"event": "escape", "at": "2026-12-27T23:44:49Z", "item": "dotfiles#3002"}) + "\n"
                )

                bin_dir = root / "bin"
                bin_dir.mkdir()
                _write_fake_gh(
                    bin_dir,
                    {
                        "cartwmic/dotfiles": [
                            {
                                "number": 3010,
                                "title": "Land #3001, #3003, #3006, #3009",
                                "mergedAt": "2026-12-28T11:59:00Z",
                                "body": "Integrates #3001 at aaaa\nIntegrates #3003 at bbbb\nIntegrates #3006 at cccc\nIntegrates #3009 at dddd",
                                "reviews": [],
                            },
                            {"number": 3001, "title": "Trace reviewed", "mergedAt": "2026-12-28T11:59:00Z", "body": "", "reviews": []},
                            {"number": 3002, "title": "Missing real review", "mergedAt": "2026-12-27T12:00:00Z", "body": "", "reviews": []},
                            {"number": 3003, "title": "Workflow reviewed", "mergedAt": "2026-12-28T11:59:00Z", "body": "", "reviews": []},
                            {"number": 3004, "title": "Pre-Dec-22 chat reviewed", "mergedAt": "2026-12-26T12:00:00Z", "body": "", "reviews": []},
                            {"number": 3005, "title": "GitHub reviewed", "mergedAt": "2026-12-25T12:00:00Z", "body": "", "reviews": [{"state": "APPROVED", "submittedAt": "2026-12-25T11:00:00Z"}]},
                            {"number": 3007, "title": "Interrupted chat only", "mergedAt": "2026-12-26T12:00:00Z", "body": "", "reviews": []},
                            {"number": 3008, "title": "Reviewed after merge", "mergedAt": "2026-12-26T12:00:00Z", "body": "", "reviews": [{"state": "APPROVED", "submittedAt": "2026-12-27T09:00:00Z"}]},
                            {"number": 2500, "title": "Before Dec 22", "mergedAt": "2026-12-21T23:59:59Z", "body": "", "reviews": []},
                        ]
                    },
                    {
                        "cartwmic/dotfiles#3006": {
                            "number": 3006,
                            "title": "Unlisted bundle child",
                            "mergedAt": "2026-12-28T11:59:00Z",
                            "body": "",
                            "reviews": [],
                        },
                        "cartwmic/dotfiles#3009": {
                            "number": 3009,
                            "title": "Null mergedAt reviewed child",
                            "mergedAt": None,
                            "body": "",
                            "reviews": [{"state": "APPROVED", "submittedAt": "2026-12-28T11:00:00Z"}],
                        },
                    },
                )

                env = {
                    **os.environ,
                    "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                    "XDG_STATE_HOME": str(root / "state"),
                }
                base_cmd = [
                    str(self.binary),
                    "--repo",
                    "cartwmic/dotfiles",
                    "--since",
                    "2026-12-10",
                    "--until",
                    "2026-12-28T12:00:00Z",
                    "--db",
                    str(db),
                    "--traces-dir",
                    str(traces),
                ]
                res_json = subprocess.run([*base_cmd, "--json"], env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(res_json.returncode, 0, res_json.stderr)
                rep = json.loads(res_json.stdout)[0]
                self.assertEqual(rep["since"], "2026-12-22T00:00:00")
                self.assertEqual(rep["bundles"], 1)
                self.assertEqual(rep["merged"], 9)
                self.assertEqual(rep["reviewed"], 5)
                self.assertEqual(
                    [(g["number"], g.get("from_bundle")) for g in rep["gaps"]],
                    [(3008, None), (3007, None), (3006, 3010), (3002, None)],
                )

                res_txt = subprocess.run(base_cmd, env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(res_txt.returncode, 0, res_txt.stderr)
                self.assertIn("#3006 (2026-12-28) [via #3010]: Unlisted bundle child", res_txt.stdout)
                self.assertIn("#3002 (2026-12-27): Missing real review", res_txt.stdout)
                self.assertIn("#3007 (2026-12-26): Interrupted chat only", res_txt.stdout)
                self.assertIn("#3008 (2026-12-26): Reviewed after merge", res_txt.stdout)

                log_file = root / "state/review-gaps/log.jsonl"
                row = json.loads(log_file.read_text().splitlines()[-1])
                self.assertEqual(row["outcome"], "ok")
                self.assertEqual(row["repos"], ["cartwmic/dotfiles"])
                self.assertEqual(
                    row["gap_prs"],
                    ["cartwmic/dotfiles#3008", "cartwmic/dotfiles#3007", "cartwmic/dotfiles#3006", "cartwmic/dotfiles#3002"],
                )

    def test_fails_closed_when_gh_list_reaches_limit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            t3_home = root / "t3"
            self._populate_store(t3_home)
            db = t3_home / "userdata" / "statev2.sqlite"
            traces = root / "traces"
            traces.mkdir()
            bin_dir = root / "bin"
            bin_dir.mkdir()
            many = [
                {"number": 4000 + i, "title": f"PR {i}", "mergedAt": "2026-12-28T10:00:00Z", "body": "", "reviews": []}
                for i in range(1000)
            ]
            _write_fake_gh(bin_dir, {"cartwmic/dotfiles": many}, {})
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "XDG_STATE_HOME": str(root / "state"),
            }
            res = subprocess.run(
                [
                    str(self.binary),
                    "--repo",
                    "cartwmic/dotfiles",
                    "--since",
                    "2026-12-22",
                    "--db",
                    str(db),
                    "--traces-dir",
                    str(traces),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("reached limit 1000", res.stderr)

    def test_fails_closed_when_db_or_traces_dir_is_missing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = {**os.environ, "XDG_STATE_HOME": str(root / "state")}
            res_db = subprocess.run(
                [str(self.binary), "--repo", "cartwmic/dotfiles", "--db", str(root / "missing.sqlite")],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res_db.returncode, 1)
            self.assertIn("cannot open", res_db.stderr)

            t3_home = root / "t3"
            self._populate_store(t3_home)
            db = t3_home / "userdata" / "statev2.sqlite"
            res_tr = subprocess.run(
                [
                    str(self.binary),
                    "--repo",
                    "cartwmic/dotfiles",
                    "--db",
                    str(db),
                    "--traces-dir",
                    str(root / "missing-traces"),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res_tr.returncode, 1)
            self.assertIn("cannot read review traces dir", res_tr.stderr)


if __name__ == "__main__":
    unittest.main()
