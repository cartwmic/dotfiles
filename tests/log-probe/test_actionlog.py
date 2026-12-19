"""One contract, exercised in both runtimes and through the real probe."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
HARNESS = HERE.parents[1] / "dot_local/share/agent-harness"
sys.path.insert(0, str(HARNESS / "change"))
from actionlog import append_action, format_action, validate_action

CASES = json.loads((HERE / "actions.json").read_text(encoding="utf-8"))
BASE = CASES["valid"][0]


class Conformance(unittest.TestCase):
    def test_format(self):
        for record in CASES["valid"]:
            validate_action(record)
            line = format_action(record)
            self.assertEqual(json.loads(line), record)
            self.assertTrue(line.endswith("\n"))
            self.assertEqual(line.count("\n"), 1)

    def test_invalid(self):
        invalid = list(CASES["invalid"])
        for key in CASES["missing"]:
            invalid.append({k: v for k, v in BASE.items() if k != key})
        for key, values in CASES["invalidValues"].items():
            invalid.extend({**BASE, key: value} for value in values)
        for value in (float("inf"), float("nan")):
            invalid.extend([dict(BASE, duration_ms=value), dict(BASE, details={"cost": value})])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "actions.jsonl"
            for record in invalid:
                with self.subTest(record=record):
                    self.assertRaises(ValueError, validate_action, record)
                    self.assertRaises(ValueError, format_action, record)
                    self.assertRaises(ValueError, append_action, record, path)
            self.assertFalse(path.exists())

    def test_shared_fixture_appends_identical_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            env = dict(os.environ, HOME=tmp, XDG_STATE_HOME=str(state))
            override = Path(tmp) / "override/actions.jsonl"
            subprocess.run(["node", "--experimental-strip-types", HERE / "conformance.mjs", override],
                           check=True, env=env, timeout=15)
            log = state / "coordinator/actions.jsonl"
            expected = "".join(map(format_action, CASES["valid"])).encode()
            self.assertEqual(log.read_bytes(), expected)
            self.assertEqual(override.read_bytes(), expected)
            for record in CASES["valid"]:
                append_action(record, override)
            self.assertEqual(override.read_bytes(), expected * 2)


class Changed(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def probe(self, *args, command):
        return subprocess.run([sys.executable, HARNESS / "bin/executable_log-probe", "--changed", *args, "--", *command],
                              env=dict(os.environ, HOME=str(self.home), XDG_STATE_HOME=str(self.home / "state")),
                              capture_output=True, text=True, timeout=15)

    def test_real_writer_in_scratch_state_and_expect(self):
        command = [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(HARNESS / 'change')!r}); "
                   f"from actionlog import append_action; append_action({BASE!r}); sys.exit(3)"]
        result = self.probe("--expect", "land", command=command)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS 1 record", result.stdout)
        self.assertEqual(self.probe("--expect", "refused", command=command).returncode, 1)
        logs = (self.home / "state/log-probe/log.jsonl").read_text().splitlines()
        self.assertEqual([(json.loads(x)["changed"], json.loads(x)["outcome"]) for x in logs],
                         [(True, "pass"), (True, "fail")])
        fallback = self.probe("--env", "XDG_STATE_HOME=", command=command)
        self.assertEqual(fallback.returncode, 0, fallback.stdout + fallback.stderr)
        self.assertIn(".local/state/coordinator/actions.jsonl", fallback.stdout)

    def test_rejects_absent_partial_or_malformed_records_even_beside_good_ones(self):
        good = json.dumps(BASE) + "\n"
        seed = self.home / "seed"
        folder = seed / ".local/state/coordinator"
        folder.mkdir(parents=True)
        (folder / "actions.jsonl").write_text(good)
        bad = ["", "{}\n", "oops\n", good.rstrip(), good + "{\n", "{}\n" + good, good + "\n",
               '{"action":"",' + good[1:], good.replace('"duration_ms": 0', '"duration_ms": NaN')]
        bad.extend(json.dumps({k: v for k, v in BASE.items() if k != key}) + "\n" for key in BASE)
        for data in bad:
            with self.subTest(data=data):
                result = self.probe("--seed", str(seed), command=[
                    "sh", "-c", 'printf %s "$1" >> "$XDG_STATE_HOME/coordinator/actions.jsonl"; '
                    'printf %s "$2" > "$HOME/state.json"', "sh", data, good])
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("log-probe: FAIL", result.stdout)

    def test_watched_log_must_start_and_end_on_line_boundaries(self):
        watched = self.home / "watch"
        watched.mkdir()
        path = watched / "actions.jsonl"
        command = ["sh", "-c", 'printf %s "$1" >> "$2"', "sh", format_action(BASE), path]
        for prefix, status in [('{"legacy":true}\n', 0), ('{"legacy":true}', 1)]:
            path.write_text(prefix)
            result = self.probe("--watch", watched, command=command)
            self.assertEqual(result.returncode, status, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
