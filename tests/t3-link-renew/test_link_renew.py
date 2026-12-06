"""t3-link-renew: renew T3 environment links before they expire.

A stateful stub `t3` (a Python script that keeps its links in a JSON file and logs every call) stands in for the real one, so nothing here touches a real T3.
Run: python3 -m unittest discover -s tests/t3-link-renew
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import inproc  # noqa: E402
import old_suite  # noqa: E402

SCRIPT = REPO / "dot_local/bin/executable_t3-link-renew"
_RENEW_CONTRACT_RAN = False

STUB = r'''#!/usr/bin/env python3
import json, os, sys
from datetime import datetime, timedelta, timezone
state_path = os.environ["STUB_STATE"]
state = json.load(open(state_path))
side = os.environ.get("STUB_SIDE", "local")
argv = sys.argv[1:]
state["calls"].append([side] + argv)
def save():
    json.dump(state, open(state_path, "w"))
def fail(msg):
    save(); sys.stderr.write(msg + "\n"); sys.exit(3)
def later():
    return (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
if argv[:2] == ["environment", "list"]:
    if state.get("fail_list"):
        fail("list broke")
    save(); print(json.dumps(state["links"])); sys.exit(0)
if argv[:1] == ["pair"]:
    state["ttl"] = argv[argv.index("--ttl") + 1]
    if state.get("fail_pair"):
        fail("pair broke")
    save(); print("Token: " + ("" if state.get("no_token") else state["code"])); sys.exit(0)
if argv[:2] == ["environment", "link"]:
    code = argv[argv.index("--pairing-code") + 1]
    if state.get("fail_link"):
        fail("link broke with code " + code)
    env = state["env_for_url"][argv[2]]
    if not state.get("no_move"):
        rows = [r for r in state["links"] if r["environmentId"] == env]
        if rows:
            rows[0]["expiresAt"] = later()
        else:
            state["links"].append({"environmentId": env, "expiresAt": later()})
    save(); print("linked with " + code); sys.exit(0)
fail("unexpected " + " ".join(argv))
'''


def iso(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def link(env="env-a", days=3):
    return {"environmentId": env, "expiresAt": None if days is None else iso(days)}


DEFAULT_CONFIG = {"links": [
    {"environment": "env-a", "link_url": "https://a.example", "holder": "omarchy", "holder_exec": ["env", "STUB_SIDE=holder"], "host_exec": ["env", "STUB_SIDE=host"]},
]}


class Rig:
    def __init__(self, test, links, config=None):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.stub = d / "t3"
        self.stub.write_text(STUB)
        self.stub.chmod(0o755)
        self.state_file = d / "state.json"
        self.log = d / "state/agent-ops/t3-link-renew.jsonl"
        self.config = d / "t3-links.json"
        self.state = {"calls": [], "code": "SECRETCODE42", "links": links,
                      "env_for_url": {"https://a.example": "env-a", "https://b.example": "env-b"}}
        self.write_state()
        if config is not False:
            self.config.write_text(json.dumps(config if config is not None else DEFAULT_CONFIG))

    def write_state(self):
        self.state_file.write_text(json.dumps(self.state))

    def set(self, **flags):
        self.state.update(flags)
        self.write_state()

    def read_state(self):
        return json.loads(self.state_file.read_text())

    def run(self, *args):
        global _RENEW_CONTRACT_RAN
        env = {**os.environ, "STUB_STATE": str(self.state_file), "T3_LINK_RENEW_BIN": str(self.stub), "T3_LINK_RENEW_CONFIG": str(self.config),
               "T3_LINK_RENEW_LOG": str(self.log)}
        if old_suite.OLD or not _RENEW_CONTRACT_RAN:
            _RENEW_CONTRACT_RAN = True
            return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=60)
        return inproc.run_script(SCRIPT, *args, env=env, isolated=False)

    def calls(self):
        return self.read_state()["calls"]

    def paired(self):
        return [c for c in self.calls() if c[1] == "pair"]

    def log_rows(self):
        return [json.loads(l) for l in self.log.read_text().splitlines()] if self.log.exists() else []


class RenewTest(unittest.TestCase):
    def test_not_due_only_lists(self):
        rig = Rig(self, [link(days=25)])
        r = rig.run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c[1:3] for c in rig.calls()], [["environment", "list"]])
        self.assertIn("not-due", r.stdout)

    def test_due_runs_list_pair_link_list_in_order_on_the_right_sides(self):
        rig = Rig(self, [link(days=3)])
        r = rig.run()
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = rig.calls()
        self.assertEqual([c[0] for c in calls], ["holder", "host", "holder", "holder"])
        self.assertEqual([c[1] for c in calls], ["environment", "pair", "environment", "environment"])
        self.assertEqual([c[2] for c in calls if c[1] == "environment"], ["list", "link", "list"])
        self.assertIn("renewed", r.stdout)
        self.assertGreater(rig.read_state()["links"][0]["expiresAt"], iso(20))

    def test_pair_uses_a_label_and_a_ttl_that_follows_host_timeout(self):
        cfg = {"links": [{"environment": "env-a", "link_url": "https://a.example", "host_timeout_ms": 660000}]}
        rig = Rig(self, [link(days=3)], cfg)
        self.assertEqual(rig.run().returncode, 0)
        self.assertEqual(rig.read_state()["ttl"], "12m")
        self.assertIn("link-renew", rig.paired()[0])
        short = Rig(self, [link(days=3)])
        short.run()
        self.assertEqual(short.read_state()["ttl"], "5m")

    def test_null_expiry_is_due(self):
        rig = Rig(self, [link(days=None)])
        r = rig.run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(rig.paired()), 1)

    def test_a_link_missing_from_the_list_is_due(self):
        rig = Rig(self, [])
        self.assertEqual(rig.run().returncode, 0)
        self.assertEqual(len(rig.paired()), 1)

    def test_force_renews_a_link_that_is_not_due(self):
        rig = Rig(self, [link(days=25)])
        self.assertEqual(rig.run("--force").returncode, 0)
        self.assertEqual(len(rig.paired()), 1)

    def test_the_ten_day_edge_uses_the_real_expiry(self):
        outside = Rig(self, [link(days=11)])
        outside.run()
        self.assertEqual(outside.paired(), [])
        inside = Rig(self, [link(days=9)])
        inside.run()
        self.assertEqual(len(inside.paired()), 1)

    def test_failed_pair_exits_1_and_never_links(self):
        rig = Rig(self, [link(days=3)])
        rig.set(fail_pair=True)
        r = rig.run()
        self.assertEqual(r.returncode, 1)
        self.assertIn("failed", r.stdout)
        self.assertFalse(any(c[1:3] == ["environment", "link"] for c in rig.calls()))

    def test_failed_link_exits_1_and_hides_the_code_everywhere(self):
        rig = Rig(self, [link(days=3)])
        rig.set(fail_link=True)
        r = rig.run()
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("SECRETCODE42", r.stdout + r.stderr + rig.log.read_text())
        self.assertIn("failed", r.stdout)

    def test_an_expiry_that_did_not_move_is_a_failure(self):
        rig = Rig(self, [link(days=3)])
        rig.set(no_move=True)
        r = rig.run()
        self.assertEqual(r.returncode, 1)
        self.assertIn("did not move", r.stdout)

    def test_an_unparseable_token_is_a_failure(self):
        rig = Rig(self, [link(days=3)])
        rig.set(no_token=True)
        r = rig.run()
        self.assertEqual(r.returncode, 1)
        self.assertIn("printed no code", r.stdout)

    def test_a_failed_list_is_a_failure(self):
        rig = Rig(self, [link(days=3)])
        rig.set(fail_list=True)
        self.assertEqual(rig.run().returncode, 1)

    def test_one_bad_link_does_not_block_the_others(self):
        cfg = {"links": [
            {"environment": "env-a", "link_url": "https://a.example", "holder": "x", "host_exec": ["/nonexistent/prefix"]},
            {"environment": "env-b", "link_url": "https://b.example", "holder": "x"},
        ]}
        rig = Rig(self, [link("env-a", 3), link("env-b", 3)], cfg)
        r = rig.run("--json")
        self.assertEqual(r.returncode, 1)
        out = {x["link"]: x["outcome"] for x in json.loads(r.stdout)["results"]}
        self.assertEqual(out, {"link:env-a@x": "failed", "link:env-b@x": "renewed"})

    def test_link_filter_by_environment_and_by_name(self):
        cfg = {"links": [{"environment": "env-a", "link_url": "https://a.example"}, {"environment": "env-b", "link_url": "https://b.example"}]}
        rig = Rig(self, [link("env-a", 3), link("env-b", 3)], cfg)
        self.assertEqual(rig.run("--link", "env-b").returncode, 0)
        self.assertEqual(len(rig.paired()), 1)
        self.assertEqual(rig.run("--link", "link:env-a@local", "--force").returncode, 0)
        self.assertEqual(len(rig.paired()), 2)
        self.assertEqual(rig.run("--link", "nope").returncode, 1)

    def test_check_never_mutates(self):
        rig = Rig(self, [link(days=3)])
        r = rig.run("--check")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c[1:3] for c in rig.calls()], [["environment", "list"]])
        self.assertEqual(rig.run("--check", "--force").returncode, 2)

    def test_check_reports_days_left(self):
        rig = Rig(self, [link(days=3)])
        out = json.loads(rig.run("--check", "--json").stdout)["results"][0]
        self.assertEqual(out["outcome"], "due")
        self.assertAlmostEqual(out["days_left"], 3, delta=0.1)


class ConfigTest(unittest.TestCase):
    def test_missing_config_exits_1_and_logs_it(self):
        rig = Rig(self, [], config=False)
        r = rig.run()
        self.assertEqual(r.returncode, 1)
        self.assertIn("config not found", r.stderr)
        self.assertEqual(rig.log_rows()[0]["outcome"], "failed")
        self.assertEqual(rig.calls(), [])

    def test_bad_json_and_an_empty_list_exit_1(self):
        rig = Rig(self, [], config=False)
        rig.config.write_text("{not json")
        self.assertEqual(rig.run().returncode, 1)
        rig.config.write_text('{"links": []}')
        self.assertEqual(rig.run().returncode, 1)

    def test_a_duplicate_on_one_holder_is_rejected_but_two_holders_are_allowed(self):
        a = {"environment": "env-a", "link_url": "https://a.example", "holder": "omarchy"}
        rig = Rig(self, [link(days=25)], {"links": [a, dict(a)]})
        r = rig.run()
        self.assertEqual(r.returncode, 1)
        self.assertIn("duplicate", r.stderr)
        rig.config.write_text(json.dumps([a, dict(a, holder="pod")]))
        self.assertEqual(rig.run().returncode, 0)

    def test_bad_field_types_are_rejected(self):
        for bad in ({"environment": "e", "link_url": "u", "host_exec": "ssh"}, {"environment": "e"}, {"environment": "e", "link_url": "u", "host_timeout_ms": -1}):
            rig = Rig(self, [], {"links": [bad]})
            self.assertEqual(rig.run().returncode, 1, bad)


class LogTest(unittest.TestCase):
    def test_log_rows_are_valid_json_and_hold_no_code(self):
        rig = Rig(self, [link(days=3)])
        rig.run()
        rows = rig.log_rows()
        self.assertEqual(len(rows), 1)
        for key in ("utc", "run_id", "action", "outcome", "duration_ms", "link"):
            self.assertIn(key, rows[0])
        self.assertEqual(rows[0]["outcome"], "renewed")
        self.assertNotIn("SECRETCODE42", rig.log.read_text())

    def test_a_check_logs_a_check_action(self):
        rig = Rig(self, [link(days=25)])
        rig.run("--check")
        self.assertEqual((rig.log_rows()[0]["action"], rig.log_rows()[0]["outcome"]), ("check", "not-due"))


if __name__ == "__main__":
    unittest.main()
