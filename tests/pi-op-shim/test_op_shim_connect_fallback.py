"""Connect fallback (c2): when the Connect attempt fails, what the shim retries, what it prints, and how long it can take.

    python3 tests/pi-op-shim/test_op_shim_connect_fallback.py -v

Every test name here contains 'fallback'. Black-box, as connect_support.py describes: the real shim and a fake op. The silent
host case takes about 4 s, the Connect attempt's limit.

The silent host case checks the shim's own cut-off, not the wall time of the whole run: the promise is that Connect is cut off at
4 s, so the service account answers within 9 s. A loaded machine can add seconds to starting the shim, perl and the fake op, and
that is not the cut-off. The test watches the hung Connect op itself: it must be gone (killed) within the limit plus a margin for
this test's own wake-ups. A shim that does not kill it, or waits longer than 4 s, fails.
"""
import os
import subprocess
import time
import unittest

from connect_support import FAKE_CONNECT, ShimCase

CONNECT_ENV = {"OP_CONNECT_TOKEN": FAKE_CONNECT, "OP_CONNECT_HOST": "https://connect.example.test"}


class ConnectFallback(ShimCase):
    def setUp(self):
        super().setUp()
        self.write_service_token()

    def stderr_lines(self, result):
        return [line for line in result.stderr.splitlines() if line.strip()]

    def test_fallback_read_retries_once_on_the_service_account_and_returns_its_output(self):
        result = self.run_shim(["read", "op://v/i/f"], env={**CONNECT_ENV, "FAKE_CONNECT_MODE": "fail"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "from-service-account")
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual((calls[0]["connect"], calls[0]["token"]), ("match", "unset"))
        self.assertEqual((calls[1]["connect"], calls[1]["token"]), ("unset", "match"))
        self.assert_no_secret_in_output(result)

    def test_fallback_item_get_json_retries_once_on_the_service_account(self):
        args = ["item", "get", "My Item", "--format", "json"]
        result = self.run_shim(args, env={**CONNECT_ENV, "FAKE_CONNECT_MODE": "fail"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "from-service-account")
        calls = self.calls()
        self.assertEqual([c["args"] for c in calls], [args, args])
        self.assertEqual([c["token"] for c in calls], ["unset", "match"])

    def test_fallback_inject_retries_on_the_service_account_with_the_same_stdin(self):
        template = "{{ op://v/i/f }}"
        result = self.run_shim(["inject", "", "a b"], env={**CONNECT_ENV, "FAKE_CONNECT_MODE": "fail", "FAKE_OP_READ_STDIN": "1"},
                               stdin=template)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "from-service-account")
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual([c["stdin"] for c in calls], [template, template])
        self.assertEqual([c["args"] for c in calls], [["inject", "", "a b"], ["inject", "", "a b"]])

    def test_fallback_connect_output_is_not_printed_when_connect_fails(self):
        result = self.run_shim(["read", "op://v/i/f"],
                               env={**CONNECT_ENV, "FAKE_CONNECT_MODE": "fail", "FAKE_CONNECT_PARTIAL": "partial-connect-output"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "from-service-account")
        self.assertNotIn("partial", result.stdout + result.stderr)

    def test_fallback_op_run_is_not_retried_and_exits_with_the_connect_status(self):
        result = self.run_shim(["run", "--", "cmd"], env={**CONNECT_ENV, "FAKE_CONNECT_MODE": "fail", "FAKE_CONNECT_EXIT": "3"})
        self.assertEqual(result.returncode, 3, result.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 1, "a retry could run the wrapped command twice")
        self.assertEqual(calls[0]["connect"], "match")
        self.assertNotIn("retrying", result.stderr)

    def hung_connect_pid(self, shim, deadline):
        """The pid of the fake op's Connect call, once it has logged itself (it then execs sleep, so the pid is the hung process)."""
        # safety-deadline: Fail if the Connect process never logs its PID.
        while time.monotonic() < deadline and shim.poll() is None:
            calls = self.calls() if self.log.exists() else []
            if calls and calls[0].get("pid", "").isdigit() and calls[0].get("connect") is not None:
                return int(calls[0]["pid"])
            time.sleep(0.005)
        self.fail("the Connect call never started")

    def test_fallback_a_silent_connect_host_is_cut_off_and_the_service_account_answers_within_nine_seconds(self):
        limit = 4  # the promise: Connect is cut off after 4 s, so a silent host still answers within 9 s
        margin = 3  # this test's own wake-ups under load; a shim that cuts off at 2 x the limit (8 s) or never (30 s) is over it
        shim = subprocess.Popen(["op", "read", "op://v/i/f"], env=self.shim_env({**CONNECT_ENV, "FAKE_CONNECT_MODE": "hang"}),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            pid = self.hung_connect_pid(shim, time.monotonic() + 60)
            seen = time.monotonic()
            gone = None
            end = seen + 20  # a guard against a shim that never cuts off; the fake op hangs for 30 s
            # safety-deadline: Fail if the alarm leaves the hung Connect process running.
            while time.monotonic() < end:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    gone = time.monotonic()
                    break
                time.sleep(0.005)
            else:
                self.fail("the shim did not cut off Connect within 20 s")
            stdout, stderr = shim.communicate(timeout=60)
        finally:
            if shim.poll() is None:
                shim.kill()
                shim.communicate()
        self.assertLessEqual(gone - seen, limit + margin, "the hung Connect call lived %.1f s; the limit is %d s" % (gone - seen, limit))
        self.assertEqual(shim.returncode, 0, stderr)
        self.assertEqual(stdout, "from-service-account")
        self.assertIn("timed out after %d s" % limit, stderr)
        self.assertEqual([c["token"] for c in self.calls()], ["unset", "match"])

    def test_fallback_the_service_account_call_gets_no_connect_variables(self):
        self.run_shim(["read", "op://v/i/f"], env={**CONNECT_ENV, "FAKE_CONNECT_MODE": "fail"})
        retry = self.calls()[1]
        self.assertEqual((retry["connect"], retry["connect_host"]), ("unset", ""))
        self.assertEqual(retry["token"], "match")

    def test_fallback_without_a_service_token_exits_with_the_connect_error_and_does_not_retry(self):
        (self.home / ".config/agent-harness/op-service-token").unlink()
        result = self.run_shim(["read", "op://v/i/f"],
                               env={**CONNECT_ENV, "FAKE_CONNECT_MODE": "fail", "FAKE_CONNECT_EXIT": "2",
                                    "FAKE_CONNECT_ERROR": "item not found"})
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("item not found", result.stderr)
        self.assertIn("1Password Connect", result.stderr)
        self.assertIn("no service-account token to retry with", result.stderr)

    def test_fallback_an_item_missing_on_connect_and_on_the_service_account_gives_the_service_account_status(self):
        result = self.run_shim(["item", "get", "Missing", "--format", "json"],
                               env={**CONNECT_ENV, "FAKE_CONNECT_MODE": "fail", "FAKE_CONNECT_ERROR": "item not found",
                                    "FAKE_SA_EXIT": "5"})
        self.assertEqual(result.returncode, 5, result.stderr)
        self.assertEqual(len(self.calls()), 2)

    def test_fallback_writes_one_stderr_line_that_names_connect_and_the_reason(self):
        result = self.run_shim(["read", "op://v/i/f"],
                               env={**CONNECT_ENV, "FAKE_CONNECT_MODE": "fail", "FAKE_CONNECT_ERROR": "connection refused"})
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = self.stderr_lines(result)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("1Password Connect", lines[0])
        self.assertIn("connection refused", lines[0])
        self.assertIn("retrying on the service account", lines[0])

    def test_fallback_appends_the_same_line_with_a_time_to_the_fallback_log(self):
        result = self.run_shim(["read", "op://v/i/f"],
                               env={**CONNECT_ENV, "FAKE_CONNECT_MODE": "fail", "FAKE_CONNECT_ERROR": "connection refused"})
        self.assertEqual(result.returncode, 0, result.stderr)
        logged = self.fallback_log.read_text().splitlines()
        self.assertEqual(len(logged), 1, logged)
        self.assertRegex(logged[0], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ op: 1Password Connect .*connection refused; retrying on the service account$")

    def test_fallback_the_service_account_retry_runs_in_the_op_home_when_the_subcommand_takes_no_path(self):
        result = self.run_shim(["read", "op://v/i/f"], env={**CONNECT_ENV, "FAKE_CONNECT_MODE": "fail"}, cwd=self.caller)
        self.assertEqual(result.returncode, 0, result.stderr)
        retry = self.calls()[1]
        self.assertEqual(retry["token"], "match")
        self.assertEqual(retry["cwd"], self.op_home())


if __name__ == "__main__":
    unittest.main()
