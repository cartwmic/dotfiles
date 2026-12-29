import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COUNCIL_START = ROOT / "dot_local/bin/executable_council-start"
CHEZMOIIGNORE = ROOT / ".chezmoiignore"


def make_seat_models(path: Path, reviewers: list[dict]) -> None:
    seat = {"label": "Opus", "instanceId": "claudeAgent", "model": "claude-opus-5-6", "options": [{"id": "effort", "value": "low"}]}
    data = {
        "version": 1,
        "main": seat,
        "coordinator": seat,
        "lead": seat,
        "builder": seat,
        "scout": {"label": "Haiku", "instanceId": "claudeAgent", "model": "claude-haiku-5-5", "options": [{"id": "effort", "value": "xhigh"}]},
        "computer": {"label": "Astra", "instanceId": "codex", "model": "gpt-6.3-astra", "options": [{"id": "reasoningEffort", "value": "medium"}]},
        "reviewers": reviewers,
    }
    path.write_text(json.dumps(data))


def make_fake_bin(path: Path, script: str) -> None:
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + script + "\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


ALL_THREE = [
    {"name": "opus", "label": "Opus", "instanceId": "claudeAgent", "model": "claude-opus-5-6", "options": [{"id": "effort", "value": "low"}]},
    {"name": "astra", "label": "Astra", "instanceId": "codex", "model": "gpt-6.3-astra", "options": [{"id": "reasoningEffort", "value": "medium"}]},
    {"name": "neon", "label": "Neon", "instanceId": "antigravity", "model": "gemini-4-neon", "options": [{"id": "thought_level", "value": "medium"}]},
]


class CouncilStartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.seats_file = self.dir / "seat-models.json"
        self.starts_log = self.dir / "starts.log"
        self.t3_bin = self.dir / "t3"
        self.pace_bin = self.dir / "pace-check"
        self.usage_json = {
            "accounts": [
                {"id": "a1", "driver": "claudeAgent", "email": "c@example.test", "plan": "Max", "limits": {"checkedAt": "2026-12-28T23:00:00Z", "windows": [{"kind": "weekly", "label": "Weekly", "usedPercent": 40, "resetsAt": "2027-01-01T00:00:00Z"}, {"kind": "session", "label": "Session", "usedPercent": 20, "resetsAt": "2026-12-29T04:00:00Z"}]}},
                {"id": "a2", "driver": "codex", "email": "x@example.test", "plan": "Pro", "limits": {"checkedAt": "2026-12-28T23:00:00Z", "windows": [{"kind": "weekly", "label": "Weekly", "usedPercent": 30, "resetsAt": "2027-01-01T00:00:00Z"}]}},
                {"id": "a3", "driver": "antigravity", "email": "g@example.test", "plan": "Pro", "limits": {"checkedAt": "2026-12-28T23:00:00Z", "windows": [
                    {"kind": "weekly", "label": "Gemini Weekly", "usedPercent": 10, "resetsAt": "2027-01-01T00:00:00Z"},
                    {"kind": "weekly", "label": "Claude and GPT Weekly", "usedPercent": 100, "resetsAt": "2027-01-01T00:00:00Z"},
                ]}},
            ]
        }
        self.pace_json = {
            "off": False,
            "paces": [
                {"plan": "claudeAgent", "over_pace": False, "left_pct": 60},
                {"plan": "codex", "over_pace": False, "left_pct": 70},
                {"plan": "antigravity", "over_pace": False, "left_pct": 90},
            ],
        }
        self._write_bins()

    def tearDown(self):
        self.tmp.cleanup()

    def _write_bins(self):
        usage_file = self.dir / "usage.json"
        pace_file = self.dir / "pace.json"
        usage_file.write_text(json.dumps(self.usage_json))
        pace_file.write_text(json.dumps(self.pace_json))
        make_fake_bin(
            self.t3_bin,
            f"""if [ "$1" = "usage" ] && [ "$2" = "limits" ] && [ "$#" -eq 2 ]; then cat "{usage_file}"; exit 0; fi
if [ "$1" = "usage" ]; then echo "Unrecognized flag" >&2; exit 2; fi
echo "$@" >> "{self.starts_log}"
echo '{{"runId":"council-run-1"}}'""",
        )
        make_fake_bin(self.pace_bin, f'cat "{pace_file}"')

    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = dict(
            os.environ,
            SEAT_MODELS_PATH=str(self.seats_file),
            SEATS_POLICY_PATH=str(ROOT / "dot_local/share/agent-harness/seats/seats.json"),
            COUNCIL_T3_BIN=str(self.t3_bin),
            COUNCIL_PACE_CHECK_BIN=str(self.pace_bin),
        )
        return subprocess.run(
            ["node", "--experimental-strip-types", str(COUNCIL_START), *args],
            env=env,
            text=True,
            capture_output=True,
        )

    def test_refuses_when_company_missing_from_seat_models_and_starts_nothing(self):
        make_seat_models(self.seats_file, ALL_THREE[:2])  # Gemini missing
        res = self._run("--title", "Design", "--brief", "Compare options")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("gemini", res.stderr.lower())
        self.assertFalse(self.starts_log.exists())

    def test_refuses_fewer_companies_without_quote_and_message_id(self):
        make_seat_models(self.seats_file, ALL_THREE)
        res = self._run("--title", "Design", "--brief", "Compare options", "--only", "claude,gemini")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("codex", res.stderr.lower())
        self.assertIn("--quote", res.stderr)
        self.assertIn("--message-id", res.stderr)
        self.assertFalse(self.starts_log.exists())

    def test_all_three_over_pace_still_starts_and_prints_notice(self):
        make_seat_models(self.seats_file, ALL_THREE)
        for row in self.pace_json["paces"]:
            row["over_pace"] = True
        self._write_bins()
        res = self._run("--title", "Design", "--brief", "Compare options")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("council-run-1", res.stdout)
        over_lines = [l for l in res.stderr.splitlines() if "over pace" in l.lower()]
        self.assertEqual(len(over_lines), 1, res.stderr)
        for plan in ("claudeAgent", "codex", "antigravity"):
            self.assertIn(plan, over_lines[0])
        self.assertTrue(self.starts_log.exists())

    def test_refuses_when_limits_unreadable_or_session_exhausted(self):
        make_seat_models(self.seats_file, ALL_THREE)
        # Session exhausted on Claude refuses even if weekly is 40%.
        self.usage_json["accounts"][0]["limits"]["windows"][1]["usedPercent"] = 100
        self._write_bins()
        res = self._run("--title", "Design", "--brief", "Compare options")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("claude", res.stderr.lower())
        self.assertFalse(self.starts_log.exists())

        # Unreadable usage limits fails closed.
        make_fake_bin(self.t3_bin, 'echo "boom" >&2; exit 1')
        res2 = self._run("--title", "Design", "--brief", "Compare options")
        self.assertNotEqual(res2.returncode, 0)
        self.assertIn("usage limits", res2.stderr.lower())
        self.assertFalse(self.starts_log.exists())

    def test_refuses_when_any_required_company_is_stopped_or_exhausted(self):
        make_seat_models(self.seats_file, ALL_THREE)
        self.pace_json["stopped_plans"] = ["codex"]
        self._write_bins()
        res = self._run("--title", "Design", "--brief", "Compare options")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("codex", res.stderr.lower())
        self.assertIn("stopped", res.stderr.lower())
        self.assertFalse(self.starts_log.exists())

        self.pace_json["stopped_plans"] = []
        self.usage_json["accounts"][0]["limits"]["windows"][0]["usedPercent"] = 100
        self._write_bins()
        res2 = self._run("--title", "Design", "--brief", "Compare options")
        self.assertNotEqual(res2.returncode, 0)
        self.assertIn("claude", res2.stderr.lower())
        self.assertIn("zero", res2.stderr.lower())
        self.assertFalse(self.starts_log.exists())

    def test_starts_all_three_when_ready_and_allows_waiver_with_quote_and_message_id(self):
        make_seat_models(self.seats_file, ALL_THREE)
        res = self._run("--title", "Design", "--brief", "Compare options")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("council-run-1", res.stdout)
        self.assertTrue(self.starts_log.exists())

        # With explicit owner waiver, two companies are allowed even if codex is stopped.
        self.pace_json["stopped_plans"] = ["codex"]
        self._write_bins()
        res2 = self._run(
            "--title", "Design", "--brief", "Compare options",
            "--only", "claude,gemini",
            "--quote", "run claude and gemini only",
            "--message-id", "t3:main/msg-123",
            "--dry-run",
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)
        out = json.loads(res2.stdout)
        self.assertEqual([s["company"] for s in out["seats"]], ["claude", "gemini"])

    def test_council_start_excluded_from_work_profile(self):
        self.assertIn(".local/bin/council-start", CHEZMOIIGNORE.read_text())

    def test_pure_selection_and_workflow_execution(self):
        # Pure zero-mock unit test of selectCouncilSeats and checkCouncilReadiness, plus workflow registration & execution.
        script = f"""
import assert from "node:assert/strict";
import {{ selectCouncilSeats, checkCouncilReadiness }} from {json.dumps(str(ROOT / "dot_local/share/agent-harness/workflow_clients/council.ts"))};
const seats = {json.dumps(ALL_THREE)};
const s1 = selectCouncilSeats(seats);
assert.equal(s1.ok, true);
assert.deepEqual(s1.seats.map(s => s.company), ["claude", "codex", "gemini"]);
const s2 = selectCouncilSeats(seats, {{ only: ["claude", "gemini"] }});
assert.equal(s2.ok, false);
assert.match(s2.reason, /codex/i);
const rFail = checkCouncilReadiness(s1.seats, null, null);
assert.equal(rFail.ok, false);
const rOk = checkCouncilReadiness(s1.seats, {json.dumps(json.dumps(self.usage_json))}, {{ off: false, paces: [{{ plan: "codex", over_pace: true }}] }});
assert.equal(rOk.ok, true);
assert.deepEqual(rOk.overPace, ["codex"]);
console.log("PURE_OK");
"""
        res = subprocess.run(["node", "--experimental-strip-types", "--input-type=module", "-e", script], text=True, capture_output=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("PURE_OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
