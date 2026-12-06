"""The Plane key gate in `pr-body-check` (personal profile only) and the run without a coordinator checkout.

The shim is a chezmoi template (dot_local/bin/executable_pr-body-check.tmpl). Here the personal render runs in a scratch HOME that holds the rendered `profile` file, the real helper
(dot_local/share/agent-harness/hooks/pr_plane_key.py) and stand-ins for `gh`, `plane-item`, `node` and the other checks. Nothing reaches GitHub, Plane or the real home.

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
# The work render is pinned to the shim as it was before the Plane gate (git show 5fe97327:dot_local/bin/executable_pr-body-check): a change to it must be deliberate.
WORK_SHA256 = "aea8c058bc579704cb9648c6befb957507df6069bf544ab3fe082fc0e00d2cde"

FAKE_GH = r'''#!/bin/sh
# gh pr view N --repo R --json FIELDS: answers the file FAKE_PR_JSON (a whole PR object); any other call exits 1. Records the call.
echo "$*" >> "$FAKE_GH_LOG"
[ "$1 $2" = "pr view" ] || exit 1
[ -n "${FAKE_GH_EXIT-}" ] && exit "$FAKE_GH_EXIT"
cat "$FAKE_PR_JSON"
'''
FAKE_PLANE_ITEM = r'''#!/bin/sh
# plane-item exists KEY: exit 0 for a key listed in $FAKE_PLANE_KEYS (space separated), 1 otherwise (or FAKE_PLANE_EXIT when set). Records the call.
echo "$*" >> "$FAKE_PLANE_LOG"
[ -z "${FAKE_PLANE_SLEEP-}" ] || sleep "$FAKE_PLANE_SLEEP"
[ -n "${FAKE_PLANE_EXIT-}" ] && { echo "plane-item: GET answered ${FAKE_PLANE_EXIT_TEXT:-500}" >&2; exit "$FAKE_PLANE_EXIT"; }
case " $FAKE_PLANE_KEYS " in *" $2 "*) echo "$2 exists"; exit 0 ;; esac
echo "plane-item: no item with sequence number" >&2
exit 1
'''
FAKE_PR_RECORD = r'''#!/bin/sh
# pr-record path REPO#N: prints $FAKE_RECORD_FILE (the file may not exist, as with the real command before a record is written). Records the call.
echo "$*" >> "$FAKE_RECORD_LOG"
[ "$1" = path ] || exit 2
echo "$FAKE_RECORD_FILE"
'''
FAKE_LEDGER = r'''#!/bin/sh
# ledger show decision N --json: a decision listed in $FAKE_LEDGER_DECISIONS (space separated) answers with its JSON row, any other exits 1 as the real ledger does.
# FAKE_LEDGER_EXIT makes it fail with that code, FAKE_LEDGER_OUT replaces the answer, FAKE_LEDGER_SLEEP stalls it. Records the call.
echo "$*" >> "$FAKE_LEDGER_LOG"
[ -z "${FAKE_LEDGER_SLEEP-}" ] || sleep "$FAKE_LEDGER_SLEEP"
[ -n "${FAKE_LEDGER_EXIT-}" ] && { echo "ledger: cannot open the database" >&2; exit "$FAKE_LEDGER_EXIT"; }
[ "$1 $2 $4" = "show decision --json" ] || exit 2
case " $FAKE_LEDGER_DECISIONS " in
  *" $3 "*) if [ -n "${FAKE_LEDGER_OUT-}" ]; then echo "$FAKE_LEDGER_OUT"; else echo "{\"id\": $3, \"summary\": \"a made-up decision\", \"door\": \"two-way\"}"; fi; exit 0 ;;
esac
echo "ledger: no decision $3" >&2
exit 1
'''
FAKE_NODE = r'''#!/bin/sh
# The coordinator check: records its arguments (the script path dropped) and, for --body-file, the file's text.
shift 3
echo "node $*" >> "$FAKE_ORDER_LOG"
prev=
for a in "$@"; do
  [ "$prev" = --body-file ] && cat "$a" >> "$FAKE_BODY_SEEN"
  prev=$a
done
exit "${FAKE_NODE_EXIT:-0}"
'''
FAKE_OTHER = r'''#!/bin/sh
echo "$(basename "$0") $*" >> "$FAKE_ORDER_LOG"
exit 0
'''


def pr(title="feat: x", branch="feature/x", files=("a.py",), body="", changed=None):
    return {"title": title, "headRefName": branch, "files": [{"path": p} for p in files], "changedFiles": len(files) if changed is None else changed, "body": body}


def green():
    return [{"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"}, {"name": "CI/fast", "status": "COMPLETED", "conclusion": "SKIPPED"}]


class Gate(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="plane-gate-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.bin, self.home = self.dir / "bin", self.dir / "home"
        self.bin.mkdir()
        (self.bin / "agent-refuse").symlink_to(ROOT / "dot_local/bin/executable_agent-refuse")
        for name, text in (("gh", FAKE_GH), ("plane-item", FAKE_PLANE_ITEM), ("node", FAKE_NODE), ("public-text-check", FAKE_OTHER), ("stack-map-merge-check", FAKE_OTHER),
                           ("ci-main-status", FAKE_OTHER), ("pr-record", FAKE_PR_RECORD)):
            (self.bin / name).write_text(text, encoding="utf-8")
            (self.bin / name).chmod(0o755)
        # The fake ledger is NOT on PATH (a real run on this host has none there): LEDGER_BIN names it, and the tests of the other lookup steps put it where that step looks.
        self.ledger_dir = self.dir / "ledger-bin"
        self.ledger_dir.mkdir()
        self.fake_ledger = self.ledger_dir / "ledger"
        self.fake_ledger.write_text(FAKE_LEDGER, encoding="utf-8")
        self.fake_ledger.chmod(0o755)
        self.hooks = self.home / ".local/share/agent-harness/hooks"
        self.hooks.mkdir(parents=True)
        shutil.copy(HELPER, self.hooks / "pr_plane_key.py")
        (self.hooks / "profile").write_text("personal\n")
        (self.home / "git/coordinator/scripts").mkdir(parents=True)
        (self.home / "git/coordinator/scripts/pr-body-check.ts").write_text("// stand-in\n")
        self.logs = {n: self.dir / (n + ".log") for n in ("gh", "plane", "order", "body", "record", "ledger")}
        self.record = self.dir / "pr-record.md"  # the PR's agent record; absent until a test writes it
        self.pr_json = self.dir / "pr.json"
        self.set_pr(pr(body="Plane: AGENT-12\n"))
        self.pbc_log, self.guard_log = self.dir / "pr-body-check.jsonl", self.dir / "guard.jsonl"

    def set_pr(self, data, rollup=None):
        data = dict(data, statusCheckRollup=green() if rollup is None else rollup, headRefOid="abc")
        self.pr_json.write_text(json.dumps(data))

    def run_shim(self, *args, shim=None, keys="AGENT-12", env_extra=None, stdin=None):
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "FAKE_GH_LOG": str(self.logs["gh"]), "FAKE_PLANE_LOG": str(self.logs["plane"]),
               "FAKE_ORDER_LOG": str(self.logs["order"]), "FAKE_RECORD_LOG": str(self.logs["record"]), "LEDGER_BIN": str(self.fake_ledger), "FAKE_LEDGER_LOG": str(self.logs["ledger"]), "FAKE_LEDGER_DECISIONS": "4711", "FAKE_RECORD_FILE": str(self.record), "FAKE_BODY_SEEN": str(self.logs["body"]), "FAKE_PR_JSON": str(self.pr_json), "FAKE_PLANE_KEYS": keys,
               "PR_BODY_CHECK_LOG": str(self.pbc_log), "AGENT_HARNESS_GUARD_LOG": str(self.guard_log), "PR_BODY_CHECK_TIMEOUT": "3"}
        env.update(env_extra or {})
        for name in ("gh", "plane", "order", "body", "record", "ledger"):  # each run reads the logs of that run only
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
        self.assertEqual(order[0], "stack-map-merge-check cartwmic/dotfiles 12", "the gate ran first and passed; the stack map is next")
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

    def test_the_gate_runs_before_the_stack_map_and_the_coordinator_check(self):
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
        "agent-kit-pin": ("cartwmic/dotfiles", "chore(agent-kit): pin @cartwmic/agent-kit 1.2.3", "agent-kit-v1.2.3", ["dot_local/share/agent-kit/package.json", "dot_local/share/agent-kit/package-lock.json"]),
        "loop-engine-pin": ("cartwmic/dotfiles", "feat(loop-engine): import v0.9.0 skills; bump pins to 0.9.0", "loop-engine-v0.9.0",
                            ["dot_config/mise/config.toml", "dot_local/share/agent-harness/canonical/skills/x/SKILL.md", "dot_local/share/agent-kit/package.json"]),
        "agent-kit-release-prep": ("cartwmic/agent-kit", "release: v1.2.3", "release/1.2.3", ["package.json", "package-lock.json"]),
        "loop-engine-release-prep": ("cartwmic/loop-engine", "release: prepare v0.9.0", "release/0.9.0", ["CHANGELOG.md", "Cargo.toml", "Cargo.lock"]),
    }

    def merge(self, repo, **kw):
        self.set_pr(pr(**kw))
        return self.run_shim(repo, "12")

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
        repo, title, branch, files = self.PINS["agent-kit-pin"]
        self.assertEqual(self.merge(repo, title=title, branch=branch, files=files, body="Plane: AGENT-12\n").returncode, 0)
        self.assertEqual(self.lines("plane"), ["exists AGENT-12"])

    def test_the_right_title_with_a_wrong_file_branch_repo_or_unlisted_file_is_refused(self):
        repo, title, branch, files = self.PINS["agent-kit-pin"]
        for label, kw in (("extra file", dict(files=files + ["dot_local/bin/executable_gh"])), ("only a foreign file", dict(files=["README.md"])), ("wrong branch", dict(branch="feature/x")),
                          ("wrong title", dict(title="chore(agent-kit): pin something else")), ("no files", dict(files=[])), ("truncated list", dict(changed=len(files) + 1)),
                          ("repo", dict(repo="cartwmic/other"))):
            with self.subTest(label=label):
                args = dict(title=title, branch=branch, files=files, body="Plane: none\n")
                repo_used = args.pop("repo", repo)
                args.update({k: v for k, v in kw.items() if k != "repo"})
                self.refused(self.merge(kw.get("repo", repo), **args), 1)

    def test_none_is_never_accepted_where_no_pr_exists_yet(self):
        repo, title, branch, files = self.PINS["agent-kit-pin"]
        self.set_pr(pr(title=title, branch=branch, files=files))
        for body in ("Plane: none\n", ""):
            self.refused(self.run_shim("--body-file", self.body_file(body), "--repo", repo, "--title", title), 1)


GLASS_LINE = "Break-glass: #4711 service outage, the fix only sticks once it merges"
GLASS_VALUE = "#4711 service outage, the fix only sticks once it merges"


class BreakGlass(Gate):
    """Shared helpers: a PR with no Plane line whose agent record may hold a Break-glass line."""

    def with_record(self, text):
        self.record.write_text(text, encoding="utf-8")

    def exempt_row(self):
        """The one gate row of the run (the native rules log their own `degraded` row after it)."""
        rows = [r for r in self.rows() if r["mode"] == "gate"]
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def assert_native_rules_ran_after(self):
        self.assertEqual([r["mode"] for r in self.rows()], ["gate", "degraded"], "an exempt PR still gets the other checks")

    def assert_refused_by_the_gate(self, result, rule):
        self.refused(result, 1, rule)
        self.assertEqual(self.rows()[-1]["outcome"], "refused")
        self.assertEqual(self.lines("plane"), [], "no Plane call without a key")


class BreakGlassRecord(BreakGlass):
    """A PR that exists: the line is read from its agent record (`pr-record path REPO#N`), never from the description."""

    def test_a_pr_with_no_plane_line_passes_on_a_break_glass_line_in_its_record_and_the_use_is_logged(self):
        self.set_pr(pr(body="Outage fix.\n"))
        self.with_record("Decisions: #4711\n%s\nPrinciples: n/a\n" % GLASS_LINE)
        result = self.run_shim("cartwmic/dotfiles", "12")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        row = self.exempt_row()
        self.assertEqual((row["outcome"], row["kind"], row["decision"], row["reason"], row["pr"], row["repo"]),
                         ("exempt", "break-glass", 4711, "service outage, the fix only sticks once it merges", "12", "cartwmic/dotfiles"))
        self.assertEqual(self.lines("record"), ["path cartwmic/dotfiles#12"], "the record is found with pr-record, the one place that knows its path")
        self.assertEqual(self.lines("plane"), [], "no Plane call for an exempt PR")
        self.assert_native_rules_ran_after()

    def test_the_skip_intent_review_and_pr_forms_read_the_record_too(self):
        self.set_pr(pr(body="Outage fix.\n"))
        self.with_record(GLASS_LINE + "\n")
        for args in (("cartwmic/dotfiles", "12", "--skip-intent-review"), ("--pr", "12", "--repo", "cartwmic/dotfiles")):
            with self.subTest(args=args):
                self.pbc_log.unlink(missing_ok=True)
                result = self.run_shim(*args)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.exempt_row()["kind"], "break-glass")

    def test_a_plane_none_line_gives_way_to_the_record_line_too(self):
        self.set_pr(pr(body="Outage fix.\n\nPlane: none\n"))
        self.with_record(GLASS_LINE + "\n")
        self.assertEqual(self.run_shim("cartwmic/dotfiles", "12").returncode, 0)
        self.assertEqual(self.exempt_row()["kind"], "break-glass")

    def test_the_line_may_sit_anywhere_in_the_record_with_crlf_endings(self):
        self.set_pr(pr(body="Outage fix.\n"))
        self.with_record("# Record\r\n\r\n%s\r\nDecisions: none material\r\n" % GLASS_LINE)
        self.assertEqual(self.run_shim("cartwmic/dotfiles", "12").returncode, 0)
        self.assertEqual(self.exempt_row()["reason"], "service outage, the fix only sticks once it merges")

    def test_the_log_line_carries_no_body_or_record_text(self):
        self.set_pr(pr(body="secret body words\n"))
        self.with_record("secret record words\n" + GLASS_LINE + "\n")
        self.run_shim("cartwmic/dotfiles", "12")
        text = self.pbc_log.read_text()
        self.assertNotIn("secret", text)


class NoKeyStillRefused(BreakGlass):
    """Neither a valid Plane key nor a well-formed break-glass line: refused as before, and the coordinator check never runs."""

    def merge(self, body, record=None, *args):
        self.set_pr(pr(body=body))
        if record is not None:
            self.with_record(record)
        return self.run_shim("cartwmic/dotfiles", "12", *args)

    def test_no_line_with_no_record(self):
        self.assert_refused_by_the_gate(self.merge("Outage fix.\n"), "key-missing")

    def test_plane_none_with_no_record(self):
        self.assert_refused_by_the_gate(self.merge("Plane: none\n"), "none-refused")

    def test_a_record_with_no_break_glass_line(self):
        self.assert_refused_by_the_gate(self.merge("Outage fix.\n", "Decisions: #4711\nRewinds: none\n"), "key-missing")

    def test_a_break_glass_line_that_is_not_well_formed(self):
        for line in ("Break-glass: service outage", "Break-glass: #4711", "Break-glass: #4711    ", "Break-glass: #abc outage", "Break-glass: 4711 outage", "Break-glass:#", "break-glass: #4711 outage",
                     "  Break-glass: #4711 outage", "see Break-glass: #4711 outage"):
            with self.subTest(line=line):
                self.pbc_log.unlink(missing_ok=True)
                self.assert_refused_by_the_gate(self.merge("Outage fix.\n", line + "\n"), "key-missing")

    def test_a_break_glass_line_in_the_description_does_not_count(self):
        self.assert_refused_by_the_gate(self.merge("Outage fix.\n%s\n" % GLASS_LINE), "key-missing")

    def test_the_create_time_form_never_reads_a_record(self):
        self.with_record(GLASS_LINE + "\n")
        result = self.run_shim("--body-file", self.body_file("Outage fix.\n"), "--repo", "cartwmic/dotfiles", "--title", "T")
        self.assert_refused_by_the_gate(result, "key-missing")
        self.assertEqual(self.lines("record"), [], "no PR, so no record to look for")

    def test_a_flag_value_that_is_not_well_formed(self):
        for value in ("", "outage", "#4711", "#4711  ", "4711 outage", "#x outage"):
            with self.subTest(value=value):
                self.pbc_log.unlink(missing_ok=True)
                result = self.run_shim("--body-file", self.body_file("Outage fix.\n"), "--plane-break-glass", value)
                self.assert_refused_by_the_gate(result, "key-missing")

    def test_a_key_plane_does_not_have_is_refused_even_next_to_a_valid_break_glass_record(self):
        result = self.merge("Plane: AGENT-99\n", GLASS_LINE + "\n")
        self.refused(result, 1, "plane-key")
        self.assertEqual(self.rows()[-1]["outcome"], "refused")

    def test_a_malformed_key_is_refused_even_next_to_a_valid_break_glass_record(self):
        self.refused(self.merge("Plane: AGENT\n", GLASS_LINE + "\n"), 1, "key-malformed")


class BreakGlassDecisionChecked(BreakGlass):
    """The gate asks the ledger (read-only) whether the named decision exists, and fails closed: on personal nothing else checks the id."""

    def declare_in_record(self, line=GLASS_LINE):
        self.set_pr(pr(body="Outage fix.\n"))
        self.with_record(line + "\n")
        return self.run_shim("cartwmic/dotfiles", "12", env_extra=self.ledger_env)

    ledger_env = {}

    def test_a_decision_the_ledger_has_passes_after_one_read_only_lookup(self):
        result = self.declare_in_record()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.lines("ledger"), ["show decision 4711 --json"])
        self.assertEqual(self.exempt_row()["decision"], 4711)

    def test_a_decision_the_ledger_does_not_have_is_refused_and_not_logged_as_exempt(self):
        result = self.declare_in_record("Break-glass: #9999 service outage, the fix only sticks once it merges")
        self.assert_refused_by_the_gate(result, "glass-decision")
        self.assertEqual(self.lines("ledger"), ["show decision 9999 --json"])
        self.assertIn("no decision #9999", result.stdout + result.stderr)
        self.assertEqual([r for r in self.rows() if r["outcome"] == "exempt"], [])

    def test_the_create_time_flag_is_checked_the_same_way(self):
        body = self.body_file("Outage fix.\n")
        result = self.run_shim("--body-file", body, "--title", "T", "--plane-break-glass", "#9999 service outage")
        self.assert_refused_by_the_gate(result, "glass-decision")
        self.pbc_log.unlink()
        self.assertEqual(self.run_shim("--body-file", body, "--title", "T", "--plane-break-glass", GLASS_VALUE).returncode, 0)

    def test_a_ledger_that_cannot_be_read_is_a_refusal_not_a_pass(self):
        self.ledger_env = {"FAKE_LEDGER_EXIT": "3"}
        result = self.declare_in_record()
        self.assert_refused_by_the_gate(result, "glass-decision")
        self.assertIn("could not be read", result.stdout + result.stderr)

    def test_a_ledger_that_is_not_there_is_a_refusal_not_a_pass(self):
        self.ledger_env = {"LEDGER_BIN": str(self.dir / "no-such-ledger")}
        result = self.declare_in_record()
        self.assert_refused_by_the_gate(result, "glass-ledger")

    def test_a_ledger_that_stalls_is_a_refusal_not_a_pass(self):
        self.ledger_env = {"FAKE_LEDGER_SLEEP": "30", "PR_BODY_CHECK_TIMEOUT": "1"}
        self.assert_refused_by_the_gate(self.declare_in_record(), "glass-ledger")

    def test_an_answer_that_is_not_that_decision_is_a_refusal(self):
        for out in ("not json", "[]", "{}", '{"id": 12}', '{"id": "4711"}'):
            with self.subTest(out=out):
                self.pbc_log.unlink(missing_ok=True)
                self.ledger_env = {"FAKE_LEDGER_OUT": out}
                self.assert_refused_by_the_gate(self.declare_in_record(), "glass-decision")

    def test_the_ledger_is_not_asked_when_a_real_key_or_no_line_is_there(self):
        self.set_pr(pr(body="Plane: AGENT-12\n"))
        self.with_record(GLASS_LINE + "\n")
        self.assertEqual(self.run_shim("cartwmic/dotfiles", "12").returncode, 0)
        self.assertEqual(self.lines("ledger"), [])
        self.set_pr(pr(body="Outage fix.\n"))
        self.with_record("no line here\n")
        self.assertEqual(self.run_shim("cartwmic/dotfiles", "12").returncode, 1)
        self.assertEqual(self.lines("ledger"), [])

    def test_the_state_dir_names_the_ledger_when_no_ledger_bin_is_set(self):
        state = self.dir / "state"
        (state / "pane-bin").mkdir(parents=True)
        shutil.copy(self.fake_ledger, state / "pane-bin/ledger")
        (state / "pane-bin/ledger").chmod(0o755)
        self.ledger_env = {"LEDGER_BIN": "", "COORDINATOR_STATE_DIR": str(state)}
        self.assertEqual(self.declare_in_record().returncode, 0)
        self.assertEqual(self.lines("ledger"), ["show decision 4711 --json"])


    def test_with_nothing_set_the_ledger_on_path_is_used(self):
        self.ledger_env = {"LEDGER_BIN": "", "PATH": "%s:%s:/usr/bin:/bin" % (self.bin, self.ledger_dir)}
        self.assertEqual(self.declare_in_record().returncode, 0)
        self.assertEqual(self.lines("ledger"), ["show decision 4711 --json"])

    def test_with_nothing_set_and_no_ledger_on_path_the_state_dirs_are_tried_personal_first(self):
        for name in ("coordinator-work", "coordinator"):
            d = self.home / ".local/share" / name / "pane-bin"
            d.mkdir(parents=True)
            shutil.copy(self.fake_ledger, d / "ledger")
            (d / "ledger").chmod(0o755)
        (self.home / ".local/share/coordinator/pane-bin/ledger").write_text("#!/bin/sh\necho personal >> \"$FAKE_LEDGER_LOG\"\nexit 1\n")
        self.ledger_env = {"LEDGER_BIN": ""}
        result = self.declare_in_record()
        self.assert_refused_by_the_gate(result, "glass-decision")
        self.assertEqual(self.lines("ledger"), ["personal"], "the personal state dir is asked first")

    def test_with_nothing_set_and_no_ledger_on_path_the_work_state_dir_is_used_when_it_alone_holds_one(self):
        d = self.home / ".local/share/coordinator-work/pane-bin"
        d.mkdir(parents=True)
        shutil.copy(self.fake_ledger, d / "ledger")
        (d / "ledger").chmod(0o755)
        self.ledger_env = {"LEDGER_BIN": ""}
        self.assertEqual(self.declare_in_record().returncode, 0)
        self.assertEqual(self.lines("ledger"), ["show decision 4711 --json"])


class BreakGlassFlag(BreakGlass):
    """At create time there is no PR and no record: `--plane-break-glass '#<id> <reason>'` (from `pr-open --break-glass`) says it."""

    def test_the_flag_passes_a_body_with_no_plane_line_and_is_logged(self):
        body = self.body_file("Outage fix.\n")
        result = self.run_shim("--body-file", body, "--title", "T", "--plane-break-glass", GLASS_VALUE)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        row = self.exempt_row()
        self.assertEqual((row["outcome"], row["kind"], row["decision"], row["reason"], row["form"]), ("exempt", "break-glass", 4711, "service outage, the fix only sticks once it merges", "body-file"))
        self.assert_native_rules_ran_after()
        self.assertEqual((self.lines("plane"), self.lines("record")), ([], []))

    def test_the_equals_form_and_any_position_work(self):
        body = self.body_file("Outage fix.\n")
        for args in (("--plane-break-glass=" + GLASS_VALUE, "--body-file", body, "--title", "T"), ("--body-file", body, "--plane-break-glass=" + GLASS_VALUE, "--title", "T"),
                     ("--title", "T", "--body-file", body, "--plane-break-glass", GLASS_VALUE)):
            with self.subTest(args=args[:2]):
                self.pbc_log.unlink(missing_ok=True)
                result = self.run_shim(*args)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.exempt_row()["decision"], 4711)
                self.assert_native_rules_ran_after()

    def test_the_flag_gives_way_for_a_plane_none_body_and_for_a_body_read_from_stdin(self):
        self.assertEqual(self.run_shim("--body-file", self.body_file("Plane: none\n"), "--plane-break-glass", GLASS_VALUE).returncode, 0)
        self.pbc_log.unlink()
        result = self.run_shim("--body-file", "-", "--plane-break-glass", GLASS_VALUE, stdin="Outage fix.\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.exempt_row()["kind"], "break-glass")

    def test_a_real_key_is_still_checked_and_the_flag_is_not_used(self):
        result = self.run_shim("--body-file", self.body_file("Plane: AGENT-12\n"), "--plane-break-glass", GLASS_VALUE)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.lines("plane"), ["exists AGENT-12"])
        self.assertEqual(self.rows()[0]["outcome"], "ok", "the gate row: a real key is checked, not exempted")

    def test_in_a_pr_form_the_flag_is_taken_before_the_record_is_looked_up(self):
        self.set_pr(pr(body="Outage fix.\n"))
        result = self.run_shim("cartwmic/dotfiles", "12", "--plane-break-glass", GLASS_VALUE)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.exempt_row()["kind"], "break-glass")
        self.assertEqual(self.lines("record"), [], "the flag is the declaration: the record is not looked up")

    def test_a_flag_with_no_value_is_a_refusal_not_a_pass(self):
        result = self.run_shim("--body-file", self.body_file("Outage fix.\n"), "--plane-break-glass")
        self.assert_refused_by_the_gate(result, "key-missing")


class RefusalText(BreakGlass):
    """The refusal for a missing key says where the key usually is before it says how to break glass."""

    def assert_text(self, text, repo_pr=None):
        low = text.lower()
        for needle in ("project gh", "plane-item for-issue", "break-glass", "cannot wait"):
            self.assertIn(needle, low)
        self.assertLess(low.index("plane-item for-issue"), low.index("break-glass"), "where the key usually is comes first, break-glass last")
        self.assertLess(low.index("project gh"), low.index("break-glass"))
        if repo_pr:
            self.assertIn("agent record", low)
            self.assertIn("pr-record path %s" % repo_pr, text)

    def test_a_missing_line_names_the_mirror_in_project_gh_then_break_glass(self):
        result = self.run_shim("--body-file", self.body_file("Outage fix.\n"))
        self.refused(result, 1, "key-missing")
        self.assert_text(result.stderr)

    def test_plane_none_on_a_normal_pr_says_the_same(self):
        self.set_pr(pr(body="Plane: none\n"))
        result = self.run_shim("cartwmic/dotfiles", "12")
        self.refused(result, 1, "none-refused")
        self.assert_text(result.stderr, "cartwmic/dotfiles#12")

    def test_where_a_record_can_exist_the_text_says_to_write_the_line_there(self):
        self.set_pr(pr(body="Outage fix.\n"))
        result = self.run_shim("cartwmic/dotfiles", "12")
        self.refused(result, 1, "key-missing")
        self.assert_text(result.stderr, "cartwmic/dotfiles#12")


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
        self.assertEqual([x for x in self.lines("order") if x.startswith("node")], [])
        self.assertEqual(self.lines("order")[-1], "ci-main-status --threads cartwmic/dotfiles 12", "the thread check still runs last")
        degraded = [r for r in self.rows() if r["mode"] == "degraded"]
        self.assertEqual((degraded[0]["outcome"], degraded[0]["lost"] > 0), ("degraded", True))

    def test_the_plane_gate_still_applies_without_the_coordinator(self):
        self.set_pr(pr(body="no key"))
        self.assertEqual(self.run_shim("cartwmic/dotfiles", "12").returncode, 1)
        self.assertEqual(self.run_shim("cartwmic/dotfiles", "12", keys="AGENT-1").returncode, 1)

    def test_the_head_runs_must_be_complete_and_green_or_the_merge_form_refuses(self):
        for label, rollup in (("red", [{"name": "tests", "status": "COMPLETED", "conclusion": "FAILURE"}]), ("pending", [{"name": "tests", "status": "IN_PROGRESS", "conclusion": ""}]),
                              ("none", []), ("one red among green", green() + [{"name": "x", "status": "COMPLETED", "conclusion": "CANCELLED"}]),
                              ("bad status", [{"context": "ci", "state": "PENDING"}])):
            with self.subTest(label=label):
                result = self.merge(rollup)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("head", result.stderr)
        self.assertEqual(self.merge([{"context": "ci", "state": "SUCCESS"}]).returncode, 0)

    def test_skipped_and_neutral_check_runs_and_a_mix_with_commit_statuses_are_green(self):
        mixed = [{"name": "path-filtered", "status": "COMPLETED", "conclusion": "SKIPPED"}, {"name": "bot review", "status": "COMPLETED", "conclusion": "NEUTRAL"},
                 {"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"}, {"context": "merge-gate/passed", "state": "SUCCESS"}]
        self.assertEqual(self.merge(mixed).returncode, 0)
        for label, state in (("failed status", "FAILURE"), ("errored status", "ERROR"), ("pending status", "PENDING")):
            with self.subTest(label=label):
                self.assertEqual(self.merge(mixed[:3] + [{"context": "merge-gate/failed", "state": state}]).returncode, 1)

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
    """The Gate setUp puts a coordinator checkout with a stand-in script under HOME. Personal must never run it, read the instance file or start node, whatever it holds."""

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
        for env_extra in ({}, {"COORDINATOR_REPO": str(self.home / "git/coordinator")}, {"FAKE_NODE_EXIT": "99"}):
            with self.subTest(env=env_extra):
                result = self.run_shim("cartwmic/dotfiles", "12", env_extra=env_extra)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual([x for x in self.lines("order") if x.startswith("node")], [], "node was started")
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
