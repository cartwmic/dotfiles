#!/usr/bin/env python3
"""Contract test for node_worker.py: running scenarios in one long-lived node gives what a fresh node per scenario gives.

Each case runs the same script twice, once in the worker and once with T3_WF_NODE_ISOLATED=1 (a fresh node, the way back), and compares. A scenario that
leaves its environment, a global, an `exit` listener or an exit code behind must not change the next one; a failure, a process.exit and an unhandled
rejection must come back as a non-zero return code with their text on stderr; a scenario past its timeout must raise and leave the worker usable.
The real scenarios are the suite's other tests; the whole suite passes in both modes.

    python3 tests/t3-workflows/test_node_worker.py
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import node_worker


def both(src, argv=(), timeout=30, env=None):
    """(worker answer, fresh-node answer) of the same script."""
    with mock.patch.dict(os.environ, {"T3_WF_NODE_ISOLATED": "0"}):
        shared = node_worker.run_node(src, list(argv), timeout, env)
    with mock.patch.dict(os.environ, {"T3_WF_NODE_ISOLATED": "1"}):
        fresh = node_worker.run_node(src, list(argv), timeout, env)
    return shared, fresh


class NodeWorker(unittest.TestCase):
    def test_timeout_reports_scenario_and_last_land_step(self):
        from harness_lib import HANG_GUARD, run_harness

        def stall(src, argv, timeout, env):
            Path(env["TMPDIR"], "land-step").write_text("waiting for full-ci")
            raise subprocess.TimeoutExpired("node worker", timeout)

        with mock.patch.object(node_worker, "run_node", side_effect=stall):
            # real-clock: the stub raises the worker timeout immediately. This checks its message without waiting.
            with self.assertRaises(subprocess.TimeoutExpired) as caught:
                run_harness("interrupted-landing", "")
        self.assertEqual(caught.exception.timeout, HANG_GUARD)
        self.assertIn("interrupted-landing: waiting for full-ci", str(caught.exception))

    def test_real_commands_see_only_the_current_scenario(self):
        from harness_lib import run_harness

        # The second pass runs after the first scratch directory has been removed.
        for i in range(2):
            result = run_harness("fresh-child", r"""
runScenario(async () => {
  const { runCommand } = loadTs(path.join(harnessDir, 'agent_check/intent-check.ts'), globals);
  const run = (bin, args) => runCommand(bin, args, { timeout: 30000, cwd: repo });
  const repo = newRepo();
  const git = async (...args) => {
    const r = await run('git', ['-C', repo, ...args]);
    same(r.code, 0, r.stderr);
    return r.stdout.trim();
  };
  const head = await git('rev-parse', 'HEAD');
  const check = () => run('python3', ['-IB', path.join(clients, 'tier0-preflight.py'), '--base', head]);
  same(await git('status', '--porcelain'), '', 'fresh index');
  same((await check()).code, 0, 'clean preflight');
  fs.writeFileSync(path.join(repo, 'fault.txt'), 'trailing space \n');
  await git('add', 'fault.txt');
  await git('commit', '-m', 'fault');
  same((await check()).code, 1, 'a real fault after a clean run');
  const log = fs.readFileSync(path.join(tmpState, 'agent-ops/tier0-preflight.jsonl'), 'utf8');
  const rows = log.trim().split('\n').map(JSON.parse);
  same(rows.map(r => r.head), [head, await git('rev-parse', 'HEAD')], 'both real heads');
  same(rows.map(r => r.caught), [[], ['git-diff']], 'checks run against this checkout');
  console.log(JSON.stringify({ repo }));
});
""")
            self.assertFalse(Path(result["repo"]).exists(), i)

    def test_launcher_keeps_the_control_pipe_private_and_honors_an_empty_environment(self):
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "tier0-preflight.py"
            script.write_text(
                "import os\n"
                "print('PATH' in os.environ, os.path.samestat(os.fstat(0), os.stat(os.devnull)))\n"
            )
            request = dict(argv=["python3", "-IB", str(script)], cwd=td, input="", timeout=30000)
            path = {"PATH": os.environ["PATH"]}
            requests = "".join(json.dumps(dict(request, env=env)) + "\n" for env in (path, {}, path))
            result = subprocess.run(
                ["python3", "-IB", str(Path(__file__).with_name("fixture_launch.py"))],
                input=requests, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            warmed = [0, "True True\n", ""]
            self.assertEqual([json.loads(row) for row in result.stdout.splitlines()],
                             [warmed, [0, "False False\n", ""], warmed])

    def test_a_scenario_leaves_nothing_behind_for_the_next_one(self):
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "exit-ran"
            polluter = (
                "process.env.POLLUTE = '1'; delete process.env.T3_WF_PROBE; globalThis.leaked = 1; process.exitCode = 3;\n"
                f"process.on('exit', () => require('node:fs').writeFileSync({json.dumps(str(marker))}, 'ran'));\n"
                "process.argv.push('extra'); console.log('first line'); console.error('to stderr');\n"
            )
            probe = (
                "console.log(JSON.stringify({ pollute: process.env.POLLUTE ?? null, probe: process.env.T3_WF_PROBE, leaked: typeof globalThis.leaked,\n"
                "  argv: process.argv.slice(1), exitCode: process.exitCode === undefined ? null : process.exitCode, listeners: process.listenerCount('exit') }));\n"
            )
            env = None
            for mode in ("0", "1"):
                with self.subTest(isolated=mode), mock.patch.dict(os.environ, {"T3_WF_NODE_ISOLATED": mode, "T3_WF_PROBE": "kept"}):
                    marker.unlink(missing_ok=True)
                    first = node_worker.run_node(polluter, ["a"], 30, env)
                    self.assertEqual((first.returncode, first.stdout, first.stderr), (3, "first line\n", "to stderr\n"))
                    self.assertEqual(marker.read_text(), "ran", "the exit listener runs when the scenario ends")
                    second = node_worker.run_node(probe, ["b"], 30, env)
                    self.assertEqual(second.returncode, 0)
                    self.assertEqual(json.loads(second.stdout), {"pollute": None, "probe": "kept", "leaked": "undefined", "argv": ["b"], "exitCode": None, "listeners": 0})

    def test_a_failure_an_exit_and_an_unhandled_rejection_return_non_zero_with_their_text(self):
        cases = {
            "throw": ("throw new Error('boom-sentinel');", "boom-sentinel", 1),
            "exit": ("console.error('before exit'); process.exit(3);", "before exit", 3),
            "rejection": ("Promise.reject(new Error('late-sentinel'));", "late-sentinel", 1),
        }
        for name, (src, text, rc) in cases.items():
            shared, fresh = both(src)
            for label, got in (("worker", shared), ("fresh", fresh)):
                with self.subTest(case=name, mode=label):
                    self.assertEqual(got.returncode, rc)
                    self.assertIn(text, got.stderr)

    def test_the_last_stdout_line_is_the_answer_and_a_failed_scenario_does_not_spoil_the_next(self):
        shared, fresh = both("console.log('noise'); console.log(JSON.stringify({ ok: true, n: process.argv[1] }));", ["7"])
        self.assertEqual(shared.stdout.splitlines()[-1], fresh.stdout.splitlines()[-1])
        self.assertEqual(json.loads(shared.stdout.splitlines()[-1]), {"ok": True, "n": "7"})
        with mock.patch.dict(os.environ, {"T3_WF_NODE_ISOLATED": "0"}):
            self.assertEqual(node_worker.run_node("process.exit(9)", [], 30).returncode, 9)
            self.assertEqual(node_worker.run_node("console.log('fine')", [], 30).stdout, "fine\n")

    def test_a_scenario_past_its_timeout_raises_and_the_worker_serves_the_next(self):
        src = "globalThis.__scenarioDone = new Promise(() => {});"
        with mock.patch.dict(os.environ, {"T3_WF_NODE_ISOLATED": "0"}):
            # real-clock: verify that a hung Node worker times out and the next request succeeds
            with self.assertRaises(subprocess.TimeoutExpired):
                node_worker.run_node(src, [], 0.5)
            self.assertEqual(node_worker.run_node("console.log('again')", [], 30).stdout, "again\n")


def tearDownModule():
    node_worker.close()


if __name__ == "__main__":
    unittest.main()
