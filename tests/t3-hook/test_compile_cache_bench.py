"""scripts/hook-compile-cache-bench.py: the bench that measures what the compile cache saves on the coordinator's Node hook, and the count of hook runs.

It runs as a person runs it (`hook-compile-cache-bench.py bench|volume`) against a stand-in hook that records how each call was started, and a made-up folder of
session records. Nothing here measures speed (a stub is too small for that): the checks are that each arm starts the hook the way its name says, that a hook that
answers differently from call to call stops the bench, and that the count of runs follows the record's timestamp and leaves helper sessions' prompts out.

    python3 tests/t3-hook/test_compile_cache_bench.py
"""
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/hook-compile-cache-bench.py"

TRACING_HOOK = """import { appendFileSync, readFileSync } from 'node:fs';
readFileSync(0, 'utf8');
appendFileSync(process.env.TRACE_FILE!, JSON.stringify({ cache: process.env.NODE_COMPILE_CACHE ?? null, thread: process.env.T3CODE_THREAD_ID ?? null }) + '\\n');
process.stdout.write('same answer\\n');
"""
# Reads the bench's process id from a named pipe (it blocks until the test writes it), sends that process Ctrl-C, and answers. No waiting by the clock.
INTERRUPTING_HOOK = """import { readFileSync } from 'node:fs';
readFileSync(0, 'utf8');
process.kill(Number(readFileSync(process.env.PID_FIFO!, 'utf8')), 'SIGINT');
process.stdout.write('same answer\\n');
"""
CHANGING_HOOK = """import { appendFileSync, readFileSync } from 'node:fs';
readFileSync(0, 'utf8');
appendFileSync(process.env.TRACE_FILE!, 'x\\n');
process.stdout.write('answer ' + readFileSync(process.env.TRACE_FILE!, 'utf8').length + '\\n');
"""


def stamp(minutes_ago):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes_ago)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class BenchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.log = self.tmp / "bench.jsonl"
        self.trace = self.tmp / "trace.jsonl"

    def repo(self, source):
        repo = self.tmp / "coordinator"
        (repo / "src/t3-hook").mkdir(parents=True, exist_ok=True)
        (repo / "src/t3-hook/hook.ts").write_text(source)
        return str(repo)

    def run_script(self, *args):
        env = dict(os.environ, HOOK_CACHE_BENCH_LOG=str(self.log), TRACE_FILE=str(self.trace))
        return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=120)

    def test_each_arm_starts_the_hook_as_its_name_says(self):
        r = self.run_script("bench", "--calls", "3", "--repo", self.repo(TRACING_HOOK))
        self.assertEqual(r.returncode, 0, r.stderr)
        for word in ("off", "cold", "warm", "warm against off"):
            self.assertIn(word, r.stdout)
        calls = [json.loads(line) for line in self.trace.read_text().splitlines()]
        self.assertEqual(len(calls), 1 + 3 * 3)  # one priming call that is not counted, then three arms of three calls
        priming, rounds = calls[0], [calls[1 + 3 * i: 4 + 3 * i] for i in range(3)]
        self.assertTrue(priming["cache"])
        self.assertTrue(all(c["thread"] for c in calls), "the hook was run with no thread id")
        for off, cold, warm in rounds:
            self.assertIsNone(off["cache"], "the off arm ran with a cache")
            self.assertNotEqual(cold["cache"], priming["cache"], "the cold arm reused the warm folder")
            self.assertEqual(warm["cache"], priming["cache"], "the warm arm did not use the primed folder")
        self.assertEqual(len({cold["cache"] for _, cold, _ in rounds}), 3, "a cold call reused an earlier cold folder")
        line = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual((line["cmd"], line["outcome"], line["calls"]), ("bench", "ok", 3))

    def test_a_hook_that_answers_differently_each_time_stops_the_bench(self):
        r = self.run_script("bench", "--calls", "2", "--repo", self.repo(CHANGING_HOOK))
        self.assertEqual(r.returncode, 1)
        self.assertIn("bench stopped", r.stderr)
        self.assertNotIn("warm against off", r.stdout)
        line = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(line["outcome"], "failed")
        self.assertIn("differed from the first call's", line["reason"])
        self.assertIn("duration_ms", line)

    def test_a_missing_hook_is_said_and_the_exit_code_is_not_zero(self):
        r = self.run_script("bench", "--calls", "1", "--repo", str(self.tmp / "nothing"))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no hook at", r.stderr)
        line = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual((line["cmd"], line["outcome"]), ("bench", "failed"))
        self.assertIn("no hook at", line["reason"])
        self.assertIn("duration_ms", line)

    def test_a_count_or_window_that_cannot_work_is_a_usage_error_and_a_log_line(self):
        for args, word in ((("bench", "--calls", "0"), "--calls"), (("bench", "--calls", "-3"), "--calls"), (("volume", "--hours", "0"), "--hours"), (("volume", "--hours", "-1"), "--hours")):
            with self.subTest(args):
                r = self.run_script(*args)
                self.assertEqual(r.returncode, 2)
                self.assertNotIn("Traceback", r.stderr)
                line = json.loads(self.log.read_text().splitlines()[-1])
                self.assertEqual((line["cmd"], line["outcome"]), (args[0], "usage"))
                self.assertIn(word, line["reason"])
                self.assertIn("duration_ms", line)

    def test_an_unwritable_log_does_not_change_the_result(self):
        self.log = self.tmp / "file" / "bench.jsonl"
        (self.tmp / "file").write_text("x")
        r = self.run_script("bench", "--calls", "1", "--repo", self.repo(TRACING_HOOK))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("warm against off", r.stdout)

    def test_a_log_path_that_is_a_bare_file_name_is_written_in_the_current_folder(self):
        env = dict(os.environ, HOOK_CACHE_BENCH_LOG="bare.jsonl", TRACE_FILE=str(self.trace))
        r = subprocess.run([sys.executable, str(SCRIPT), "bench", "--calls", "1", "--repo", self.repo(TRACING_HOOK)], capture_output=True, text=True, env=env, cwd=str(self.tmp), timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads((self.tmp / "bare.jsonl").read_text().splitlines()[-1])["outcome"], "ok")

    def test_ctrl_c_is_logged_as_interrupted_with_the_usual_exit_code(self):
        fifo = self.tmp / "bench.pid"
        os.mkfifo(fifo)
        env = dict(os.environ, HOOK_CACHE_BENCH_LOG=str(self.log), PID_FIFO=str(fifo))
        proc = subprocess.Popen([sys.executable, str(SCRIPT), "bench", "--calls", "50", "--repo", self.repo(INTERRUPTING_HOOK)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        with open(fifo, "w") as pipe:  # opens when the hook opens its end; the hook then sends the bench Ctrl-C
            pipe.write(str(proc.pid))
        out, err = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 130, err)
        self.assertNotIn("Traceback", err)
        line = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual((line["cmd"], line["outcome"]), ("bench", "interrupted"))
        self.assertIn("duration_ms", line)

    def test_volume_counts_the_hook_runs_in_the_window_and_the_prompts_of_the_main_sessions_only(self):
        command = "COORDINATOR_STATE_DIR=\"$HOME/.local/share/coordinator\" node --experimental-strip-types '/x/src/t3-hook/hook.ts'"

        def hook(event, minutes_ago, cmd=command):
            return {"type": "attachment", "timestamp": stamp(minutes_ago), "attachment": {"type": "hook_success", "hookEvent": event, "command": cmd}}

        def user(text, minutes_ago):
            return {"type": "user", "timestamp": stamp(minutes_ago), "message": {"role": "user", "content": text}}

        tool_result = {"type": "user", "timestamp": stamp(5), "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}}
        records = [hook("PreToolUse", 5), hook("PreToolUse", 10), hook("PreToolUse", 600), hook("SessionStart", 20),
                   hook("PreToolUse", 5, cmd="node '/x/src/t3-coordinator/hook.ts'"), user("one", 6), user("two", 7), user("long ago", 600), tool_result,
                   {"type": "attachment", "timestamp": stamp(5), "attachment": {"type": "hook_additional_context", "hookEvent": "PreToolUse", "command": command}}]
        projects = self.tmp / "projects"
        (projects / "p/session/subagents").mkdir(parents=True)
        (projects / "p/session.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
        (projects / "p/session/subagents/helper.jsonl").write_text("".join(json.dumps(r) + "\n" for r in [hook("PreToolUse", 3), user("helper prompt", 3)]))
        r = self.run_script("volume", "--hours", "1", "--projects", str(projects), "--save-agent", "0.5", "--save-session", "1", "--save-prompt", "0.25")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"PreToolUse\s+3 runs")  # two in the window in the main session, one in a helper's; not the old one, the other hook or the other record type
        self.assertRegex(r.stdout, r"SessionStart\s+1 runs")
        self.assertRegex(r.stdout, r"UserPromptSubmit\s+12 runs")  # two prompts of the main session, six runs each
        self.assertIn("2 user prompts", r.stdout)
        # 3 runs / 60 min x 0.5 + 1 / 60 x 1 + 12 / 60 x 0.25 = 0.025 + 0.0167 + 0.05
        self.assertIn("computed: 0.092 cpu-seconds per minute", r.stdout)
        self.assertEqual(json.loads(self.log.read_text().splitlines()[-1])["prompts"], 2)


if __name__ == "__main__":
    unittest.main()
