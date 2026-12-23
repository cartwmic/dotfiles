"""The Plane key gate in `pr-body-check` (personal profile only) and the run without a coordinator checkout.

The shim is a chezmoi template (dot_local/bin/executable_pr-body-check.tmpl). Here the personal render runs in a scratch HOME that holds the rendered `profile` file, the real helper
(dot_local/share/agent-harness/hooks/pr_plane_key.py) and its real Node verifier, plus stand-ins for `gh`, `plane-item` and the other checks. Nothing reaches GitHub, Plane or the real home.

    python3 tests/pr-body-check/test_plane_gate.py
"""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_pr_body_check import render_shim  # noqa: E402

HELPER = ROOT / "dot_local/share/agent-harness/hooks/pr_plane_key.py"
PERSONAL, WORK = render_shim("personal"), render_shim("axon-work-computer")
# The work render is pinned: a change to it must be deliberate. It was the shim as it was before the Plane gate (git show 5fe97327:dot_local/bin/executable_pr-body-check),
# and was re-pinned on 2026-12-05 when the stack-map-merge-check call was retired (the work profile never kept the checkouts that check built from).
# It was re-pinned again for A-SCR-3, a comment-only change: the `# errexit:` and `# shellcheck disable=SC2015` lines under the shebang.
WORK_SHA256 = "4c4101d8138e9dd4291cbe4c3bfa410de3f63cea938ef7c6315133a5bffd7efc"

FAKE_GH = r'''#!/bin/sh
# gh pr view N --repo R --json FIELDS: answers the file FAKE_PR_JSON (a whole PR object); any other call exits 1. Records the call.
# gh api .../commits/SHA/check-runs?...: the same object's CheckRuns in the REST list shape, on one page (the exact-head read of AGENT-323).
echo "$*" >> "$FAKE_GH_LOG"
if [ "$1" = api ]; then
  [ -n "${FAKE_GH_EXIT-}" ] && exit "$FAKE_GH_EXIT"
  exec python3 -I -c '
import json, re, sys
pr = json.load(open(sys.argv[1]))
route = sys.argv[-1]
if route in pr.get("api", {}):
    print(json.dumps(pr["api"][route]))
    sys.exit(0)
if route == "repos/cartwmic/dotfiles/actions/runs/1":
    print(json.dumps({"id": 1, "head_sha": pr["headRefOid"], "repository": {"full_name": "cartwmic/dotfiles"},
                      "status": "completed", "conclusion": "success", "run_attempt": 1}))
    sys.exit(0)
found = re.search(r"/commits/([0-9a-f]+)/check-runs", route)
if not found:
    sys.exit(1)
rollup = pr.get("statusCheckRollup")
rows = []
for c in (rollup if isinstance(rollup, list) else []):
    if not isinstance(c, dict) or "state" in c or "context" in c:
        continue
    rows.append({"name": str(c.get("name") or ""), "head_sha": found.group(1), "status": str(c.get("status") or "").lower(),
                 "conclusion": str(c["conclusion"]).lower() if c.get("conclusion") else None, "details_url": c.get("detailsUrl") or None})
    if c.get("detailsUrl"):
        rows[-1]["id"] = int(c["detailsUrl"].split("/job/")[-1])
print(json.dumps([{"total_count": len(rows), "check_runs": rows}]))
' "$FAKE_PR_JSON" "$@"
fi
[ "$1 $2" = "pr view" ] || exit 1
[ -n "${FAKE_GH_EXIT-}" ] && exit "$FAKE_GH_EXIT"
cat "$FAKE_PR_JSON"
'''
FAKE_PLANE_ITEM = r'''#!/bin/sh
# plane-item exists KEY: exit 0 for a key listed in $FAKE_PLANE_KEYS (space separated), 1 otherwise (or FAKE_PLANE_EXIT when set). Records the call.
echo "$*" >> "$FAKE_PLANE_LOG"
# plane-item show KEY --no-comments (the DEFER check): the group of KEY listed in $FAKE_PLANE_GROUPS ("AGENT-5:started AGENT-6:completed"), exit 3 for any other key, FAKE_SHOW_EXIT when set.
if [ "$1" = show ]; then
  [ -n "${FAKE_SHOW_EXIT-}" ] && { echo "plane-item: GET answered 503" >&2; exit "$FAKE_SHOW_EXIT"; }
  for pair in $FAKE_PLANE_GROUPS; do
    [ "${pair%%:*}" = "$2" ] && { echo "{\"key\": \"$2\", \"state\": \"s\", \"group\": \"${pair##*:}\", \"comments\": []}"; exit 0; }
  done
  echo "plane-item: no item with sequence number" >&2
  exit 3
fi
[ -z "${FAKE_PLANE_SLEEP-}" ] || sleep "$FAKE_PLANE_SLEEP"
[ -n "${FAKE_PLANE_EXIT-}" ] && { echo "plane-item: GET answered ${FAKE_PLANE_EXIT_TEXT:-500}" >&2; exit "$FAKE_PLANE_EXIT"; }
case " $FAKE_PLANE_KEYS " in *" $2 "*) echo "$2 exists"; exit 0 ;; esac
echo "plane-item: no item with sequence number" >&2
exit 1
'''
FAKE_OTHER = r'''#!/bin/sh
echo "$(basename "$0") $*" >> "$FAKE_ORDER_LOG"
exit 0
'''


def pr(title="feat: x", branch="feature/x", files=("a.py",), body="", changed=None):
    return {"title": title, "headRefName": branch, "files": [{"path": p} for p in files], "changedFiles": len(files) if changed is None else changed, "body": body}


def green():
    run = "https://github.com/cartwmic/dotfiles/actions/runs/1/job/"
    return [{"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": run + "2"}, {"name": "CI/fast", "status": "COMPLETED", "conclusion": "SKIPPED"},
            {"name": "ci-time-budget", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": run + "3"}]


class SameRunChecks(unittest.TestCase):
    def test_full_ci_pairs_and_legacy_precedence(self):
        subprocess.run(["node", "--experimental-strip-types", "--input-type=module", "-e", r"""
import assert from 'node:assert/strict';
import { requiredBudget, checksAreClean, budgetFromChecks } from './dot_local/share/agent-harness/workflow_clients/github-checks.ts';
const repo = 'cartwmic/dotfiles';
const job = (name, id, run = 1) => ({name, status:'COMPLETED', conclusion:'SUCCESS',
  detailsUrl:`https://github.com/${repo}/actions/runs/${run}/job/${id}`});
const tests = job('tests', 1), timer = job('ci-time-budget', 2);
const ok = job('ci-ok', 3), pr = job('pr-checks', 4), guard = job('guard', 5);
const clean = rows => checksAreClean(rows, repo).ok;
assert.equal(requiredBudget([tests, timer]).runId, '1');
assert.equal(clean([tests, timer]), false); // legacy still requires an ordinary check
assert.equal(clean([tests, timer, ok]), true);
assert.equal(clean([tests, timer, {...ok, conclusion:'FAILURE'}]), false);
assert.equal(requiredBudget([tests, ok, pr]).kind, 'budget-absent');
assert.equal(clean([timer, ok, pr]), false);
assert.equal(clean([ok, pr]), true);
assert.equal(clean([pr, ok, {...guard, conclusion:'FAILURE'}]), false);
assert.equal(requiredBudget([ok, {...pr, status:'IN_PROGRESS'}]).state, 'pending');
for (const [a,b] of [[tests,timer], [ok,pr]]) {
  for (const rows of [[a], [b], [a, job(b.name, 6, 2)], [a,b,a], [a,b,b],
      [a, {...b, detailsUrl:''}], [a, {...b, status:'QUEUED'}], [a, {...b, conclusion:'FAILURE'}],
      [{...a, conclusion:'SKIPPED'},b], [a,b,{context:b.name, state:'SUCCESS'}]]) {
    assert.notEqual(requiredBudget(rows).state, 'ok', JSON.stringify(rows));
    assert.equal(clean([...rows, guard]), false, JSON.stringify(rows));
  }
}
assert.equal(clean([ok, job('pr-checks', 3)]), false);
const runs = [ok, pr].map(({name, status, conclusion, detailsUrl}, i) =>
  ({id:i+3, head_sha:'abc', name, status, conclusion, details_url:detailsUrl}));
const pages = [{total_count:2, check_runs:runs}];
assert.equal(budgetFromChecks([ok,pr], pages, 'abc').state, 'ok');
assert.equal(budgetFromChecks([tests,ok,pr], pages, 'abc').state, 'refuse');
"""], cwd=ROOT, check=True)


class Gate(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="plane-gate-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.bin, self.home = self.dir / "bin", self.dir / "home"
        self.bin.mkdir()
        (self.bin / "agent-refuse").symlink_to(ROOT / "dot_local/bin/executable_agent-refuse")
        for name, text in (("gh", FAKE_GH), ("plane-item", FAKE_PLANE_ITEM), ("public-text-check", FAKE_OTHER),
                           ("ci-main-status", FAKE_OTHER)):
            (self.bin / name).write_text(text, encoding="utf-8")
            (self.bin / name).chmod(0o755)
        self.hooks = self.home / ".local/share/agent-harness/hooks"
        self.hooks.mkdir(parents=True)
        shutil.copy(HELPER, self.hooks / "pr_plane_key.py")
        (self.bin / "node").symlink_to(shutil.which("node"))
        (self.hooks.parent / "workflow_clients").symlink_to(HELPER.parents[1] / "workflow_clients", target_is_directory=True)
        (self.hooks / "profile").write_text("personal\n")
        (self.home / "git/coordinator/scripts").mkdir(parents=True)
        (self.home / "git/coordinator/scripts/pr-body-check.ts").write_text(
            'import { appendFileSync } from "node:fs";\nappendFileSync(process.env.FAKE_ORDER_LOG, "node coordinator\\n");\nprocess.exit(99);\n')
        self.logs = {n: self.dir / (n + ".log") for n in ("gh", "plane", "order")}
        self.pr_json = self.dir / "pr.json"
        self.set_pr(pr(body="Plane: AGENT-12\n"))
        self.pbc_log, self.guard_log = self.dir / "pr-body-check.jsonl", self.dir / "guard.jsonl"

    def set_pr(self, data, rollup=None):
        data = dict(data, statusCheckRollup=green() if rollup is None else rollup, headRefOid="abc")
        self.pr_json.write_text(json.dumps(data))

    def run_shim(self, *args, shim=None, keys="AGENT-12", env_extra=None, stdin=None):
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "FAKE_GH_LOG": str(self.logs["gh"]), "FAKE_PLANE_LOG": str(self.logs["plane"]),
               "FAKE_ORDER_LOG": str(self.logs["order"]), "FAKE_PR_JSON": str(self.pr_json), "FAKE_PLANE_KEYS": keys,
               "PR_BODY_CHECK_LOG": str(self.pbc_log), "AGENT_HARNESS_GUARD_LOG": str(self.guard_log), "PR_BODY_CHECK_TIMEOUT": "3"}
        env.update(env_extra or {})
        for name in ("gh", "plane", "order"):  # each run reads the logs of that run only
            self.logs[name].unlink(missing_ok=True)
        return subprocess.run(["sh", str(shim or PERSONAL), *args], env=env, capture_output=True, text=True, timeout=60, input=stdin)

    def body_file(self, text):
        path = self.dir / "body.md"
        path.write_text(text)
        return str(path)

    def lines(self, name):
        return self.logs[name].read_text().splitlines() if self.logs[name].exists() else []

    def rows(self, path=None):
        path = path or self.pbc_log
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def refused(self, result, code=1, rule=None):
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertEqual([x for x in self.lines("order") if x.startswith("node")], [], "the coordinator check must not run after a refusal")
        if rule:
            self.assertIn(rule, [r.get("rule") for r in self.rows(self.guard_log)], self.guard_log.read_text() if self.guard_log.exists() else "no guard log")


sys.path.insert(0, str(ROOT / "dot_local/share/agent-harness/hooks"))
import pr_plane_key  # noqa: E402

DEFER_CASES = json.loads((ROOT / "tests/t3-workflows/defer_cases.json").read_text())["cases"]


class DeferCheck(Gate):
    def groups(self, case):
        return " ".join("%s:%s" % (k, v) for k, v in case["plane"].items() if v not in ("missing", "down"))

    def test_the_grammar_reads_every_shared_case_the_same_way(self):
        for case in DEFER_CASES:
            with self.subTest(case=case["name"]):
                valid, invalid = pr_plane_key.parse_deferrals(case["text"])
                self.assertEqual(([list(x) for x in valid], [list(x) for x in invalid]), (case["parsed"]["valid"], case["parsed"]["invalid"]))

    def test_the_gate_refuses_with_the_first_reason_of_every_shared_case_and_passes_the_clean_ones(self):
        for case in DEFER_CASES:
            with self.subTest(case=case["name"]):
                env = {"FAKE_PLANE_GROUPS": self.groups(case)}
                if "down" in case["plane"].values():
                    env["FAKE_SHOW_EXIT"] = "1"
                result = self.run_shim("--body-file", self.body_file("Plane: AGENT-12\n\n" + case["text"]), env_extra=env)
                if case["checked"]["invalid"]:
                    self.refused(result, 1, case["checked"]["invalid"][0][1])
                else:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_plane_503_is_unverified_and_a_missing_key_is_plane_key_and_a_closed_item_is_closed(self):
        body = self.body_file("Plane: AGENT-12\nDEFER (AGENT-5): later\n")
        self.refused(self.run_shim("--body-file", body, env_extra={"FAKE_SHOW_EXIT": "1"}), 1, "defer-unverified")
        self.refused(self.run_shim("--body-file", body, env_extra={"FAKE_PLANE_GROUPS": "AGENT-9:started"}), 1, "defer-plane-key")
        self.refused(self.run_shim("--body-file", body, env_extra={"FAKE_PLANE_GROUPS": "AGENT-5:completed"}), 1, "defer-closed")
        self.assertEqual(self.run_shim("--body-file", body, env_extra={"FAKE_PLANE_GROUPS": "AGENT-5:started"}).returncode, 0)
        self.assertIn("show AGENT-5 --no-comments", self.lines("plane"))

    def test_the_deferred_keys_are_logged_and_a_body_with_none_is_not_checked_for_them(self):
        result = self.run_shim("--body-file", self.body_file("Plane: AGENT-12\nDEFER (AGENT-5): a\nDEFER (AGENT-5): b\n"), env_extra={"FAKE_PLANE_GROUPS": "AGENT-5:unstarted"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.rows()[0]["defer_keys"], ["AGENT-5"])
        self.assertEqual([x for x in self.lines("plane") if x.startswith("show")], ["show AGENT-5 --no-comments"], "one read per key")


class PlaneKey(Gate):
    def test_a_body_file_with_a_real_key_passes_and_the_native_rules_run_not_the_coordinator_check(self):
        result = self.run_shim("--body-file", self.body_file("What changes.\n\nPlane: AGENT-12\n"), "--title", "T")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.lines("plane"), ["exists AGENT-12"])
        self.assertEqual(self.lines("order"), [], "personal never starts node: no coordinator check, no thread check for a body-only form")
        self.assertEqual([(r["mode"], r["outcome"]) for r in self.rows()], [("gate", "ok"), ("degraded", "degraded")])

    def test_crlf_pr_body_from_github_json_passes(self):
        self.set_pr(pr(body="Summary.\r\n\r\nPlane: AGENT-12\r\n"))
        result = self.run_shim("cartwmic/dotfiles", "12")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("exists AGENT-12", "\n".join(self.lines("plane")))

    def test_a_merge_form_check_reads_the_pr_body_from_github_and_checks_the_key(self):
        result = self.run_shim("cartwmic/dotfiles", "12")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.lines("plane"), ["exists AGENT-12"])
        self.assertIn("pr view 12 --json body,title,headRefName,files,changedFiles --repo cartwmic/dotfiles", self.lines("gh")[0])
        order = self.lines("order")
        self.assertTrue(order[0].startswith("public-text-check "), "the gate ran first and passed; public-text-check is next")
        self.assertEqual([x for x in order if x.startswith("node")], [], "personal never starts the coordinator check")
        self.assertEqual(order[-1], "ci-main-status --threads cartwmic/dotfiles 12", "the thread check runs last")

    def test_the_forms_that_name_a_pr_all_read_its_body(self):
        for args in (("cartwmic/dotfiles", "12", "--skip-intent-review"), ("--pr", "12", "--repo", "cartwmic/dotfiles")):
            with self.subTest(args=args):
                self.assertEqual(self.run_shim(*args).returncode, 0)
                self.assertEqual(self.lines("plane"), ["exists AGENT-12"])

    def test_a_missing_key_line_is_refused(self):
        for body in ("No key here.\n", "Plane:\n", "Plane: \n", "see Plane: AGENT-12 in the text\n"):
            with self.subTest(body=body):
                self.assertEqual(self.run_shim("--body-file", self.body_file(body)).returncode, 1)
        self.refused(self.run_shim("--body-file", self.body_file("No key here.\n")), 1, "key-missing")
        self.assertIn("`pr-open` fills this line in", self.run_shim("--body-file", self.body_file("No key here.\n")).stderr)
        self.assertEqual(self.lines("plane"), [], "no Plane call without a key")

    def test_a_malformed_key_is_refused_before_any_plane_call(self):
        for value in ("AGENT", "AGENT-", "AGENT-1x", "-12", "AGENT 12", "../x-1", "AGENT-12 AGENT-13", "TBD"):
            with self.subTest(value=value):
                self.refused(self.run_shim("--body-file", self.body_file("Plane: %s\n" % value)), 1, "key-malformed")
        self.assertEqual(self.lines("plane"), [])

    def test_a_key_plane_does_not_have_is_refused(self):
        result = self.run_shim("--body-file", self.body_file("Plane: AGENT-99\n"), keys="AGENT-12")
        self.refused(result, 1, "plane-key")
        self.assertIn("AGENT-99", result.stderr)

    def test_every_plane_error_is_a_refusal_never_a_pass(self):
        for exit_code, text in ((1, "404"), (1, "500"), (1, "403"), (2, "bad"), (137, "killed")):
            with self.subTest(exit=exit_code, text=text):
                result = self.run_shim("--body-file", self.body_file("Plane: AGENT-12\n"), env_extra={"FAKE_PLANE_EXIT": str(exit_code), "FAKE_PLANE_EXIT_TEXT": text})
                self.refused(result, 1, "plane-key")

    def test_a_plane_that_hangs_is_a_refusal_after_the_time_limit(self):
        result = self.run_shim("--body-file", self.body_file("Plane: AGENT-12\n"), env_extra={"FAKE_PLANE_SLEEP": "30", "PR_BODY_CHECK_TIMEOUT": "1"})
        self.refused(result, 1, "plane-error")

    def test_a_missing_plane_item_is_127_not_a_skip(self):
        (self.bin / "plane-item").unlink()
        result = self.run_shim("--body-file", self.body_file("Plane: AGENT-12\n"))
        self.refused(result, 127, "helper-missing")
        self.assertIn("plane-item", result.stderr)

    def test_an_unreadable_body_or_pr_is_a_refusal(self):
        self.refused(self.run_shim("--body-file", str(self.dir / "nope.md")), 1, "body-unreadable")
        self.refused(self.run_shim("cartwmic/dotfiles", "12", env_extra={"FAKE_GH_EXIT": "1"}), 1, "gh-failed")
        self.assertEqual(self.run_shim().returncode, 2, "no arguments: nothing to read")

    def test_two_keys_are_each_checked_and_one_bad_one_refuses(self):
        self.assertEqual(self.run_shim("--body-file", self.body_file("Plane: AGENT-12\nPlane: AGENT-13\n"), keys="AGENT-12 AGENT-13").returncode, 0)
        self.assertEqual(self.lines("plane"), ["exists AGENT-12", "exists AGENT-13"])
        self.refused(self.run_shim("--body-file", self.body_file("Plane: AGENT-12\nPlane: AGENT-99\n")), 1, "plane-key")

    def test_stdin_body_is_buffered_once_and_both_the_gate_and_the_native_body_rules_read_it(self):
        out = self.dir / "claims-out.md"
        result = self.run_shim("--body-file", "-", "--title", "T", "--claims-out", str(out), stdin="Body.\n\nPlane: AGENT-12\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.lines("plane"), ["exists AGENT-12"])
        self.assertEqual(out.read_text(), "Body.\n\nPlane: AGENT-12\n", "the second reader (the native rules, which copy the body to --claims-out) got the whole buffered body, not an emptied stdin")
        self.assertEqual(self.lines("order"), [], "no coordinator check started")
        self.assertEqual([p for p in os.listdir(tempfile.gettempdir()) if p.startswith("pr-body-check-stdin.") and (Path(tempfile.gettempdir()) / p).stat().st_mtime > self.dir.stat().st_mtime - 5], [],
                         "the buffer is removed")
        self.refused(self.run_shim("--body-file=-", stdin="Body.\n"), 1, "key-missing")

    def test_the_gate_runs_before_public_text_and_the_coordinator_check(self):
        self.set_pr(pr(body="no key"))
        self.refused(self.run_shim("cartwmic/dotfiles", "12"), 1, "key-missing")
        self.assertEqual(self.lines("order"), [])

    def test_each_refusal_and_pass_is_logged_without_the_body(self):
        self.run_shim("--body-file", self.body_file("secret words\nPlane: AGENT-12\n"))
        self.run_shim("--body-file", self.body_file("secret words\n"))
        ok, refused = [r for r in self.rows() if r["mode"] == "gate"]
        self.assertEqual((ok["outcome"], ok["keys"], refused["outcome"], refused["reason"]), ("ok", ["AGENT-12"], "refused", "key-missing"))
        self.assertNotIn("secret", self.pbc_log.read_text())


class PlaneNoneExemption(Gate):
    PINS = {
        "loop-engine-pin": ("cartwmic/dotfiles", "feat(loop-engine): bump pins to 0.9.0", "loop-engine-v0.9.0",
                            ["dot_config/mise/config.toml", "dot_local/share/agent-harness/canonical/skills/x/SKILL.md"]),
        "loop-engine-release-prep": ("cartwmic/loop-engine", "release: prepare v0.9.0", "release/0.9.0", ["CHANGELOG.md", "Cargo.toml", "Cargo.lock"]),
    }

    KIT_PIN = ["dot_local/share/agent-kit/package.json", "dot_local/share/agent-kit/package-lock.json"]
    RETIRED = {   # what the two agent-kit version scripts made: retired, so each is a pull request like any other (docs/agent-kit-frozen.md)
        "agent-kit pin": ("cartwmic/dotfiles", "chore(agent-kit): pin @cartwmic/agent-kit 1.2.3", "agent-kit-v1.2.3", KIT_PIN),
        "agent-kit release": ("cartwmic/agent-kit", "release: v1.2.3", "release/1.2.3", ["package.json", "package-lock.json"]),
        "a loop-engine pin that also moves the agent-kit pin": ("cartwmic/dotfiles", "feat(loop-engine): bump pins to 0.9.0", "loop-engine-v0.9.0", ["dot_config/mise/config.toml", *KIT_PIN]),
    }

    def merge(self, repo, **kw):
        self.set_pr(pr(**kw))
        return self.run_shim(repo, "12")

    def test_an_agent_kit_version_pr_needs_a_work_item_like_any_other_and_passes_with_one(self):
        for label, (repo, title, branch, files) in self.RETIRED.items():
            made = dict(title=title, branch=branch, files=files)
            for body in ("", "Plane: none (script-made)\n"):
                with self.subTest(label=label, body=body):
                    self.pbc_log.unlink(missing_ok=True)
                    refused = self.merge(repo, body=body, **made)
                    self.refused(refused, 1)
                    self.assertNotIn("agent-kit pin", refused.stderr)   # the list of script-made kinds in the refusal
                    self.assertNotIn("exempt", [row["outcome"] for row in self.rows()])
            with self.subTest(label=label, body="a real key"):
                self.assertEqual(self.merge(repo, body="Plane: AGENT-12\n", **made).returncode, 0)

    def test_a_normal_pr_with_plane_none_is_refused(self):
        for body in ("Plane: none\n", "Plane: none, a docs fix\n", "Plane: NONE\n", ""):
            with self.subTest(body=body):
                self.refused(self.merge("cartwmic/dotfiles", body=body), 1)
        self.assertEqual(self.lines("plane"), [])

    def test_each_script_made_kind_passes_with_none_or_no_line_and_the_use_is_logged(self):
        for kind, (repo, title, branch, files) in self.PINS.items():
            for body in ("", "Plane: none\n", "Plane: none (script-made)\n"):
                with self.subTest(kind=kind, body=body):
                    self.pbc_log.unlink(missing_ok=True)
                    result = self.merge(repo, title=title, branch=branch, files=files, body=body)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    row = self.rows()[0]
                    self.assertEqual((row["outcome"], row["kind"], row["pr"], row["repo"]), ("exempt", kind, "12", repo))
        self.assertEqual(self.lines("plane"), [], "an exempt PR needs no Plane call")

    def test_a_pin_pr_that_does_carry_a_real_key_is_checked_like_any_other(self):
        repo, title, branch, files = self.PINS["loop-engine-pin"]
        self.assertEqual(self.merge(repo, title=title, branch=branch, files=files, body="Plane: AGENT-12\n").returncode, 0)
        self.assertEqual(self.lines("plane"), ["exists AGENT-12"])

    def test_the_right_title_with_a_wrong_file_branch_repo_or_unlisted_file_is_refused(self):
        repo, title, branch, files = self.PINS["loop-engine-pin"]
        for label, kw in (("extra file", dict(files=files + ["dot_local/bin/executable_gh"])), ("only a foreign file", dict(files=["README.md"])), ("wrong branch", dict(branch="feature/x")),
                          ("wrong title", dict(title="feat(loop-engine): something else")), ("no files", dict(files=[])), ("truncated list", dict(changed=len(files) + 1)),
                          ("repo", dict(repo="cartwmic/other"))):
            with self.subTest(label=label):
                args = dict(title=title, branch=branch, files=files, body="Plane: none\n")
                repo_used = args.pop("repo", repo)
                args.update({k: v for k, v in kw.items() if k != "repo"})
                self.refused(self.merge(kw.get("repo", repo), **args), 1)

    def test_none_is_never_accepted_where_no_pr_exists_yet(self):
        repo, title, branch, files = self.PINS["loop-engine-pin"]
        self.set_pr(pr(title=title, branch=branch, files=files))
        for body in ("Plane: none\n", ""):
            self.refused(self.run_shim("--body-file", self.body_file(body), "--repo", repo, "--title", title), 1)


class ProfileFailsClosed(Gate):
    def assert_nothing_ran(self, result):
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual((self.lines("plane"), self.lines("order"), self.lines("gh")), ([], [], []), "no Plane call, no gh call and no check after a profile refusal")
        self.assertIn("profile-unknown", [r.get("rule") for r in self.rows(self.guard_log)])

    def test_a_missing_empty_or_foreign_profile_file_refuses_with_exit_2_and_never_passes(self):
        (self.hooks / "profile").unlink()
        self.assert_nothing_ran(self.run_shim("--body-file", self.body_file("Plane: AGENT-12\n")))
        for text in ("", "\n", "axon-work-computer\n", "bogus", "termux"):
            with self.subTest(text=text):
                (self.hooks / "profile").write_text(text)
                self.guard_log.unlink(missing_ok=True)
                self.assert_nothing_ran(self.run_shim("--body-file", self.body_file("Plane: AGENT-12\n")))

    def test_an_unreadable_profile_file_refuses(self):
        (self.hooks / "profile").chmod(0)
        self.addCleanup((self.hooks / "profile").chmod, stat.S_IRUSR | stat.S_IWUSR)
        if os.access(self.hooks / "profile", os.R_OK):
            self.skipTest("root reads a mode 000 file")
        self.assert_nothing_ran(self.run_shim("--body-file", self.body_file("Plane: AGENT-12\n")))

    def test_a_missing_helper_is_127_and_not_a_pass(self):
        (self.hooks / "pr_plane_key.py").unlink()
        result = self.run_shim("--body-file", self.body_file("Plane: AGENT-12\n"))
        self.assertEqual(result.returncode, 127, result.stderr)
        self.assertEqual(self.lines("order"), [])
        self.assertIn("pr_plane_key.py is missing", result.stderr)


class CoordinatorAbsent(Gate):
    """Personal never runs the coordinator's script, so this class holds the personal merge and body behaviour with no checkout under HOME; CoordinatorIgnored holds the same with one present."""

    def setUp(self):
        super().setUp()
        shutil.rmtree(self.home / "git")

    def merge(self, rollup=None, *args, **kw):
        self.set_pr(pr(body="Plane: AGENT-12\n"), rollup)
        return self.run_shim("cartwmic/dotfiles", "12", *args, **kw)

    def test_the_merge_form_runs_the_native_rules_names_the_ones_it_did_not_run_and_still_reads_threads(self):
        result = self.merge()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("native rules only", result.stderr)
        self.assertIn("rules not run", result.stderr)
        self.assertIn("known-limits-record", result.stderr)
        self.assertNotIn("ledger", result.stderr)
        self.assertEqual([x for x in self.lines("order") if x.startswith("node")], [])
        self.assertEqual(self.lines("order")[-1], "ci-main-status --threads cartwmic/dotfiles 12", "the thread check still runs last")
        degraded = [r for r in self.rows() if r["mode"] == "degraded"]
        self.assertEqual((degraded[0]["outcome"], degraded[0]["lost"] > 0), ("degraded", True))

    def test_real_retry_through_the_shared_cli_and_missing_id_refusal(self):
        api = json.loads((ROOT / "tests/t3-workflows/fixtures/ci-retry.json").read_text())
        page = next(v for k, v in api.items() if "/check-runs?" in k)[0]
        checks = page["check_runs"]
        summary = [dict(name=c["name"], status=c["status"], conclusion=c["conclusion"], detailsUrl=c["details_url"]) for c in checks]
        data = dict(pr(body="Plane: AGENT-12\n"), headRefOid=checks[0]["head_sha"], statusCheckRollup=summary, api=api)
        self.pr_json.write_text(json.dumps(data))
        result = self.run_shim("cartwmic/dotfiles", "12")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.home / ".local/state/agent-ops/ci-retry-reconcile.jsonl"
        row, = self.rows(log)
        self.assertEqual((row["runId"], row["failedAttempts"], row["latestAttempt"]), (50308598881, [1], 2))

        # A green summary with no job IDs cannot establish which attempt won.
        jobs = next(v for k, v in api.items() if "/jobs?" in k)[0]["jobs"]
        current = {job["id"] for job in jobs if job["run_attempt"] == 2}
        data["statusCheckRollup"] = [c for c, row in zip(summary, checks) if row["id"] in current]
        page["check_runs"] = [c for c in checks if c["id"] in current]
        page["total_count"] = len(page["check_runs"])
        for check in page["check_runs"]:
            del check["id"]
        self.pr_json.write_text(json.dumps(data))
        result = self.run_shim("cartwmic/dotfiles", "12")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("check-run-missing-id", result.stderr)
        self.assertEqual(self.rows(log), [row])

    def test_first_attempt_advisory_checks_cannot_block_or_mask_required_failures(self):
        path = "repos/cartwmic/dotfiles/actions/runs/1"
        run = {"id": 1, "repository": {"full_name": "cartwmic/dotfiles"}, "head_sha": "abc", "run_attempt": 1}
        for name, status, conclusion, expected in (
            ("fast-time-budget", "completed", "failure", 0),
            ("reached-lines", "in_progress", None, 0),
            ("guard", "completed", "failure", 1),
        ):
            with self.subTest(name=name):
                run.update(status=status, conclusion=conclusion)
                check = dict(name=name, status=status, conclusion=conclusion,
                             detailsUrl="https://github.com/cartwmic/dotfiles/actions/runs/1/job/4")
                self.set_pr(dict(pr(body="Plane: AGENT-12\n"), api={path: run}), green() + [check])
                result = self.run_shim("cartwmic/dotfiles", "12")
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertIn("api " + path, self.lines("gh"))

    def test_missing_shared_verifier_refuses_a_green_summary(self):
        (self.hooks.parent / "workflow_clients").unlink()
        result = self.merge()
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot run the GitHub check verifier", result.stderr)

    def test_the_plane_gate_still_applies_without_the_coordinator(self):
        self.set_pr(pr(body="no key"))
        self.assertEqual(self.run_shim("cartwmic/dotfiles", "12").returncode, 1)
        self.assertEqual(self.run_shim("cartwmic/dotfiles", "12", keys="AGENT-1").returncode, 1)

    def test_the_head_runs_must_be_complete_and_green_or_the_merge_form_refuses(self):
        for label, rollup in (("red", [{"name": "tests", "status": "COMPLETED", "conclusion": "FAILURE"}]), ("pending", [{"name": "tests", "status": "IN_PROGRESS", "conclusion": ""}]),
                              ("none", []), ("one red among green", green() + [{"name": "x", "status": "COMPLETED", "conclusion": "CANCELLED"}]),
                              ("bad status", [{"context": "ci", "state": "PENDING"}] + green())):
            with self.subTest(label=label):
                result = self.merge(rollup)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("head", result.stderr)
        self.assertEqual(self.merge([{"context": "ci", "state": "SUCCESS"}] + green()).returncode, 0)

    def test_skipped_and_neutral_check_runs_and_a_mix_with_commit_statuses_are_green(self):
        run = "https://github.com/cartwmic/dotfiles/actions/runs/1/job/"
        mixed = [{"name": "path-filtered", "status": "COMPLETED", "conclusion": "SKIPPED"}, {"name": "bot review", "status": "COMPLETED", "conclusion": "NEUTRAL"},
                 {"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": run + "2"},
                 {"name": "ci-time-budget", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": run + "3"}, {"context": "merge-gate/passed", "state": "SUCCESS"}]
        self.assertEqual(self.merge(mixed).returncode, 0)
        for label, state in (("failed status", "FAILURE"), ("errored status", "ERROR"), ("pending status", "PENDING")):
            with self.subTest(label=label):
                self.assertEqual(self.merge(mixed[:4] + [{"context": "merge-gate/failed", "state": state}]).returncode, 1)
        # ci-time-budget is required on dotfiles; the pair alone does not satisfy head-runs.
        self.assertEqual(self.merge(green()[:2] + [{"name": "ci-time-budget", "status": "COMPLETED", "conclusion": "FAILURE", "detailsUrl": run + "4"}]).returncode, 1)
        self.assertEqual(self.merge(green()[:2] + [{"name": "ci-time-budget", "status": "IN_PROGRESS", "conclusion": ""}]).returncode, 1)
        self.assertEqual(self.merge([{"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": run + "2"},
                                     {"name": "ci-time-budget", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": run + "3"}]).returncode, 1)
        # reached-lines (the PR-only note job beside `fast`) is advisory too.
        self.assertEqual(self.merge(green() + [{"name": "reached-lines", "status": "COMPLETED", "conclusion": "FAILURE"}]).returncode, 0)
        self.assertEqual(self.merge(green() + [{"name": "reached-lines", "status": "IN_PROGRESS", "conclusion": ""}]).returncode, 0)
        self.assertEqual(self.merge([{"name": "reached-lines", "status": "COMPLETED", "conclusion": "SUCCESS"}]).returncode, 1)

    def test_a_check_before_a_review_round_and_a_body_check_do_not_read_the_head_runs(self):
        self.set_pr(pr(body="Plane: AGENT-12\n"), [])
        self.assertEqual(self.run_shim("cartwmic/dotfiles", "12", "--skip-intent-review").returncode, 0)
        self.assertEqual(self.run_shim("--body-file", self.body_file("Plane: AGENT-12\n")).returncode, 0)

    def test_claims_out_for_pr_open_gets_the_body_and_a_raw_claim_token_is_refused(self):
        out = self.dir / "rendered.md"
        body = self.body_file("Body text.\n\nPlane: AGENT-12\n")
        self.assertEqual(self.run_shim("--body-file", body, "--claims-out", str(out), "--repo", "cartwmic/dotfiles").returncode, 0)
        self.assertEqual(out.read_text(), "Body text.\n\nPlane: AGENT-12\n")
        token = "{" + "{claim:ran-1}" + "}"
        result = self.run_shim("--body-file", self.body_file("Plane: AGENT-12\nProof: %s\n" % token), "--claims-out", str(self.dir / "o2.md"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("claim token", result.stderr)
        self.assertIn("Write the evidence in plain text", result.stderr)
        self.assertNotIn("git/coordinator", result.stderr, "the refusal no longer sends the writer to restore the legacy checkout")
        self.assertFalse((self.dir / "o2.md").exists())

    def test_an_explicit_coordinator_repo_is_not_read_on_personal(self):
        result = self.run_shim("cartwmic/dotfiles", "12", env_extra={"COORDINATOR_REPO": str(self.dir / "nope")})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("pr-body-check.ts is missing", result.stderr)
        self.assertEqual([r["mode"] for r in self.rows()], ["gate", "degraded"])

    def test_an_existing_checkout_directory_with_no_script_changes_nothing(self):
        (self.home / "git/coordinator").mkdir(parents=True)
        result = self.run_shim("cartwmic/dotfiles", "12")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([x for x in self.lines("order") if x.startswith("node")], [])


class CoordinatorIgnored(Gate):
    """The Gate setUp puts a coordinator checkout with a stand-in script under HOME. Personal must never run it or read the instance file whatever it holds."""

    def decoy(self):
        script = self.home / "git/coordinator/scripts/pr-body-check.ts"
        script.write_text("// a decoy: running it would fail the check\nprocess.exit(99)\n")
        instance = self.home / ".local/share/agent-harness/coordinator-instance"
        other = self.dir / "elsewhere"
        (other / "scripts").mkdir(parents=True)
        (other / "scripts/pr-body-check.ts").write_text("process.exit(98)\n")
        instance.write_text("%s\n%s\n" % (other, self.dir / "state"))

    def test_the_present_checkout_the_instance_file_and_coordinator_repo_are_never_run(self):
        self.decoy()
        self.set_pr(pr(body="Plane: AGENT-12\n"))
        for env_extra in ({}, {"COORDINATOR_REPO": str(self.home / "git/coordinator")}):
            with self.subTest(env=env_extra):
                result = self.run_shim("cartwmic/dotfiles", "12", env_extra=env_extra)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual([x for x in self.lines("order") if x.startswith("node")], [], "the coordinator script was started")
        self.assertEqual([r["mode"] for r in self.rows()][:2], ["gate", "degraded"])

    def test_the_rendered_personal_shim_names_no_coordinator_checkout_or_node(self):
        text = PERSONAL.read_text()
        self.assertNotIn("git/coordinator", text)
        self.assertNotIn("--experimental-strip-types", text)
        self.assertNotIn("script-missing", text)
        self.assertNotIn("coordinator-instance\"", text)


class WorkProfile(Gate):
    def test_the_work_render_is_the_shim_as_it_was_and_holds_nothing_of_the_gate(self):
        text = WORK.read_text()
        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), WORK_SHA256)
        for needle in ("Plane", "plane", "pbc_", "pr_plane_key", "degraded", "profile-unknown"):
            self.assertNotIn(needle, text)

    def test_the_work_shim_never_calls_plane_or_reads_the_profile_file_and_still_fails_hard_without_a_checkout(self):
        shutil.rmtree(self.home / "git")
        (self.hooks / "profile").unlink()
        result = self.run_shim("cartwmic/dotfiles", "12", shim=WORK)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("pr-body-check.ts is missing", result.stderr)
        self.assertEqual((self.lines("plane"), self.lines("gh")), ([], []))
        (self.home / "git/coordinator/scripts").mkdir(parents=True)
        (self.home / "git/coordinator/scripts/pr-body-check.ts").write_text("//\n")
        self.assertEqual(self.run_shim("--body-file", self.body_file("no key at all\n"), shim=WORK).returncode, 0, "work has no Plane gate")
        self.assertEqual(self.lines("plane"), [])

    def test_the_helper_and_plane_item_are_not_managed_on_the_work_profile(self):
        sys.path.insert(0, str(ROOT / "tests/profiles"))
        from test_coverage import managed  # noqa: E402
        work = managed("axon-work-computer")
        for path in (".local/share/agent-harness/hooks/pr_plane_key.py", ".local/bin/plane-item"):
            self.assertNotIn(path, work)
        self.assertIn(".local/bin/pr-body-check", work)
        self.assertIn(".local/share/agent-harness/hooks/pr_plane_key.py", managed("personal"))


if __name__ == "__main__":
    unittest.main()
