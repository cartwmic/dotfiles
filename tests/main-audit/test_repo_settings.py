"""main-audit.py repo-settings, run as a person runs it, against a scripted `gh` that answers like GitHub does for a repository whose settings are all as expected.

Each test changes the scripted answers (never GitHub) and reads the command's lines, exit code and log line.
"""
import copy
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import inproc  # noqa: E402
SCRIPT = ROOT / "scripts/main-audit.py"
SHIPPED = ROOT / "dot_local/share/repo-settings-check/expected.toml"
REPO = "cartwmic/loop-engine"

GH_FAKE = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys
    live = json.load(open(os.environ["FAKE_GH_LIVE"]))
    args = sys.argv[1:]
    line = " ".join(args)
    for needle, message in live.get("fail", {}).items():
        if needle in line:
            print(message, file=sys.stderr); sys.exit(1)
    def out(value):
        print(json.dumps(value)); sys.exit(0)
    if args[:2] == ["label", "list"]:
        out([{"name": n} for n in live["labels"]])
    path = next((a for a in args if a.startswith("repos/")), "")
    if args[1:2] == ["graphql"]:
        out({"data": {"repository": {"isSecurityPolicyEnabled": live["security_policy"]}}})
    if path == "repos/example/retired":
        out({"archived": True})
    if path.endswith("/private-vulnerability-reporting"):
        out(live["private_vulnerability_reporting"])
    if path.endswith("/vulnerability-alerts"):
        if live["vulnerability_alerts"]:
            sys.exit(0)
        print("gh: Not Found (HTTP 404)", file=sys.stderr); sys.exit(1)
    if path.endswith("/branches/main/protection"):
        out(live["protection"])
    if path.endswith("/contents/.github/workflows"):
        out([{"name": os.path.basename(p), "path": p} for p in live["workflows"]])
    if "/contents/" in path:
        sys.stdout.write(live["workflows"][path.split("/contents/")[1]]); sys.exit(0)
    out(live["repo"])
''')

EXPECTED = '''
["cartwmic/loop-engine"]
allow_squash_merge = true
allow_merge_commit = false
allow_rebase_merge = false
delete_branch_on_merge = true
squash_merge_commit_title = "PR_TITLE"
squash_merge_commit_message = "PR_BODY"
secret_scanning = "enabled"
secret_scanning_push_protection = "enabled"
dependabot_security_updates = "enabled"
private_vulnerability_reporting = true
vulnerability_alerts = true
security_policy = true
main_required_checks = ["checks"]
main_allow_force_pushes = false
main_allow_deletions = false
labels = ["bug", "change", "docs", "flaky test", "question"]
forbidden_actions = ["actions/stale"]
'''

AS_EXPECTED = {
    "repo": {"allow_squash_merge": True, "allow_merge_commit": False, "allow_rebase_merge": False, "delete_branch_on_merge": True,
             "squash_merge_commit_title": "PR_TITLE", "squash_merge_commit_message": "PR_BODY",
             "security_and_analysis": {"secret_scanning": {"status": "enabled"}, "secret_scanning_push_protection": {"status": "enabled"},
                                       "dependabot_security_updates": {"status": "enabled"}}},
    "private_vulnerability_reporting": {"enabled": True}, "vulnerability_alerts": True, "security_policy": True,
    "protection": {"required_status_checks": {"contexts": ["checks"]}, "allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False}},
    "labels": ["bug", "change", "docs", "flaky test", "question"],
    "workflows": {".github/workflows/ci.yml": "steps:\n  - uses: actions/checkout@v6\n"},
}


def changed(**edits):
    live = copy.deepcopy(AS_EXPECTED)
    for key, edit in edits.items():
        edit(live)
    return live


def merge(key, value):
    return lambda live: live["repo"].__setitem__(key, value)


def scanning(key, value):
    return lambda live: live["repo"]["security_and_analysis"][key].__setitem__("status", value)


ONE_DIFFERENCE = {
    "allow_squash_merge": merge("allow_squash_merge", False),
    "allow_merge_commit": merge("allow_merge_commit", True),
    "allow_rebase_merge": merge("allow_rebase_merge", True),
    "delete_branch_on_merge": merge("delete_branch_on_merge", False),
    "squash_merge_commit_title": merge("squash_merge_commit_title", "COMMIT_OR_PR_TITLE"),
    "squash_merge_commit_message": merge("squash_merge_commit_message", "COMMIT_MESSAGES"),
    "secret_scanning": scanning("secret_scanning", "disabled"),
    "secret_scanning_push_protection": scanning("secret_scanning_push_protection", "disabled"),
    "dependabot_security_updates": scanning("dependabot_security_updates", "disabled"),
    "private_vulnerability_reporting": lambda live: live["private_vulnerability_reporting"].__setitem__("enabled", False),
    "vulnerability_alerts": lambda live: live.__setitem__("vulnerability_alerts", False),
    "security_policy": lambda live: live.__setitem__("security_policy", False),
    "main_required_checks": lambda live: live["protection"]["required_status_checks"].__setitem__("contexts", ["checks", "lint"]),
    "main_allow_force_pushes": lambda live: live["protection"]["allow_force_pushes"].__setitem__("enabled", True),
    "main_allow_deletions": lambda live: live["protection"]["allow_deletions"].__setitem__("enabled", True),
    "labels": lambda live: live.__setitem__("labels", ["bug", "change", "docs", "question", "wontfix"]),
    "forbidden_actions": lambda live: live["workflows"].__setitem__(".github/workflows/stale.yml", "steps:\n  - uses: actions/stale@v9\n"),
}

MERGE = ["allow_squash_merge", "allow_merge_commit", "allow_rebase_merge", "delete_branch_on_merge", "squash_merge_commit_title", "squash_merge_commit_message"]
SCANNING = ["secret_scanning", "secret_scanning_push_protection", "dependabot_security_updates"]
UNREADABLE = {
    "gh fails": ({"fail": {"": "HTTP 403: Resource not accessible"}}, list(ONE_DIFFERENCE)),
    "no merge fields": (changed(**{"x": lambda live: [live["repo"].pop(k) for k in MERGE]}), MERGE),
    "no security_and_analysis block": (changed(**{"x": lambda live: live["repo"].pop("security_and_analysis")}), SCANNING),
    "alerts: a 403 is not a no": ({**AS_EXPECTED, "fail": {"vulnerability-alerts": "HTTP 403: forbidden"}}, ["vulnerability_alerts"]),
}


class RepoSettingsSubcommand(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        (t / "bin").mkdir()
        (t / "bin/gh").write_text(GH_FAKE)
        (t / "bin/gh").chmod(0o755)
        self.expected = t / "expected.toml"
        self.expected.write_text(EXPECTED)
        self.state = t / "state"
        self.env = {**os.environ, "PATH": "%s:%s" % (t / "bin", os.environ["PATH"]), "FAKE_GH_LIVE": str(t / "live.json"), "XDG_STATE_HOME": str(self.state)}
        self.live = t / "live.json"

    def tearDown(self):
        self.tmp.cleanup()

    def run_check(self, live, *args, repo=REPO):
        self.live.write_text(json.dumps(live))
        cmd = ["repo-settings", *(args or ["--expected", str(self.expected)])]
        if repo is not None:
            cmd.append(repo)
        result = inproc.run(SCRIPT, *cmd, env=self.env, timeout=60, isolated=False)
        return result.returncode, result.stdout.splitlines(), result.stderr

    def log(self):
        return [json.loads(line) for line in (self.state / "main-audit/repo-settings.jsonl").read_text().splitlines()]

    def test_every_value_as_expected_prints_one_ok_line_each_exits_0_and_logs_the_run(self):
        code, lines, err = self.run_check(AS_EXPECTED)
        self.assertEqual((code, len(lines), [l for l in lines if not l.startswith("ok: ")]), (0, len(ONE_DIFFERENCE), []), err)
        (record,) = self.log()
        self.assertEqual({k: record[k] for k in ("action", "repo", "differences", "unreadable", "exit")},
                         {"action": "repo-settings", "repo": REPO, "differences": 0, "unreadable": 0, "exit": 0})
        self.assertRegex(record["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIn("duration_ms", record)

    def test_omitting_repo_checks_every_table_in_expected_toml(self):
        code, lines, err = self.run_check(AS_EXPECTED, repo=None)
        self.assertEqual((code, len(lines), [l for l in lines if not l.startswith("ok: ")]), (0, len(ONE_DIFFERENCE), []), err)
        self.assertEqual(self.log()[-1]["repo"], REPO)

    def test_archived_repo_is_silent_and_next_active_repo_still_reports_drift(self):
        self.expected.write_text('["example/retired"]\nlabels = ["old"]\n' + EXPECTED)
        live = changed(x=ONE_DIFFERENCE["allow_merge_commit"])
        code, lines, err = self.run_check(live, repo="example/retired")
        self.assertEqual((code, lines, err), (0, [], ""))
        self.assertEqual(self.log()[-1]["skipped"], "archived")
        code, lines, err = self.run_check(live, repo=None)
        self.assertEqual(code, 1, err)
        self.assertEqual([line for line in lines if not line.startswith("ok: ")],
                         ["differs: allow_merge_commit: expected false, read true"])
        retired, active = self.log()[-2:]
        self.assertEqual((retired["skipped"], active["repo"], active["differences"]), ("archived", REPO, 1))

    def test_one_changed_value_exits_1_and_names_that_value_with_what_was_expected_and_read(self):
        for key, edit in ONE_DIFFERENCE.items():
            with self.subTest(key=key):
                code, lines, err = self.run_check(changed(x=edit))
                self.assertEqual(code, 1, err)
                self.assertEqual([l for l in lines if not l.startswith("ok: ")], [l for l in lines if l.startswith("differs: %s: expected " % key)])
                self.assertEqual(sum(l.startswith("differs: ") for l in lines), 1, lines)
                self.assertEqual(self.log()[-1]["differences"], 1)
                self.assertEqual([d.split(": ")[1] for d in self.log()[-1]["detail"]], [key])
        code, lines, _ = self.run_check(changed(x=ONE_DIFFERENCE["allow_merge_commit"]))
        self.assertIn("differs: allow_merge_commit: expected false, read true", lines)

    def test_a_value_it_cannot_read_says_so_apart_from_a_difference_and_is_never_ok(self):
        for name, (live, keys) in UNREADABLE.items():
            with self.subTest(name):
                code, lines, _ = self.run_check(live)
                self.assertEqual(code, 1)
                unread = {l.split(": ")[1] for l in lines if l.startswith("could not read: ")}
                self.assertEqual(unread, set(keys))
                self.assertFalse([l for l in lines if l.startswith("differs: ") or any(l.startswith("ok: %s " % k) for k in keys)], lines)
                self.assertEqual((self.log()[-1]["differences"], self.log()[-1]["unreadable"]), (0, len(keys)))
                self.assertEqual({d.split(": ")[1] for d in self.log()[-1]["detail"]}, set(keys))

    def test_wrong_usage_exits_2_prints_nothing_to_stdout_and_logs_why(self):
        missing, mine = ["--expected", "/nonexistent.toml"], ["--expected", str(self.expected)]
        for args, repo, why in ((missing, REPO, "cannot read the expected file"), (mine, "cartwmic/other", "cartwmic/other has no table"), (mine, "not-a-repo", "OWNER/REPO")):
            with self.subTest(why=why):
                code, lines, err = self.run_check(AS_EXPECTED, *args, repo=repo)
                self.assertEqual((code, lines), (2, []))
                self.assertIn(why, err)
                self.assertEqual((self.log()[-1]["exit"], why in self.log()[-1]["error"]), (2, True))

    def test_typo_respects_log_root(self):
        log = self.state / "alternate"
        code, lines, err = self.run_check({}, "--log-root", str(log), "--typo", repo=None)
        self.assertEqual((code, lines), (2, []))
        row = json.loads((log / "repo-settings.jsonl").read_text())
        self.assertIn("--typo", row["error"])

    def test_parser_errors_return_two_and_log_usage(self):
        for args in (("--typo",), ("--expected",), ("one", "two")):
            with self.subTest(args=args):
                code, lines, err = self.run_check({}, *args, repo=None)
                self.assertEqual((code, lines), (2, []))
                self.assertIn("usage:", err)
                self.assertEqual(self.log()[-1]["exit"], 2)
                self.assertTrue(self.log()[-1]["error"])

    def test_help_exits_0_prints_the_help_and_reads_nothing(self):
        helped = subprocess.run([sys.executable, str(SCRIPT), "repo-settings", "--help"], capture_output=True, text=True, env=self.env)
        self.assertEqual((helped.returncode, bool(helped.stdout.strip()), helped.stderr), (0, True, ""))
        for key in ONE_DIFFERENCE:
            self.assertIn(key, helped.stdout)
        for status in ("0", "1", "2"):
            self.assertIn(status, helped.stdout)
        self.assertFalse((self.state / "main-audit/repo-settings.jsonl").exists())

    def test_the_shipped_expected_file_has_a_table_for_loop_engine_with_only_known_keys(self):
        self.expected.write_bytes(SHIPPED.read_bytes())
        code, lines, err = self.run_check(AS_EXPECTED)
        self.assertNotEqual(code, 2, err)
        self.assertTrue(lines)


if __name__ == "__main__":
    unittest.main()
