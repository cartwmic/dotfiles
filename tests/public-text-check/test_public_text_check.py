"""Black-box test for dot_local/bin/executable_public-text-check: the check that refuses new public text carrying a private detail.

It runs the real command against the committed class table, with a made-up local terms file. Nothing reaches GitHub: `gh` is a stand-in on PATH. Every private-looking
string here is made up (10.0.0.9, host.internal.example, /home/someone, Pat Example).

    python3 -m unittest discover -s tests/public-text-check -v
"""

import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/bin/executable_public-text-check"
sys.path.insert(0, str(ROOT / "tests/support"))
import inproc  # noqa: E402  the first run of the script is a real start, later runs in this process as `python script` (tests/support/inproc.py)
import public_text_table  # noqa: E402
TABLE_DIR = tempfile.TemporaryDirectory(prefix="public-text-table-")
TABLE = Path(TABLE_DIR.name) / "public-text-classes.json"
TABLE.write_text(public_text_table.render())  # the personal render: every class

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
pr = json.load(open(os.environ["FAKE_PR"]))
args = sys.argv[1:]
if args[:2] == ["api", "repos/someone/else"] or args[1] == "repos/cartwmic/hidden":
    print("true"); sys.exit(0)
if args[1] == "repos/cartwmic/unreadable":
    sys.stderr.write("HTTP 502\n"); sys.exit(1)
if args[1].count("/") == 2 and args[-1] == ".private":
    print("false"); sys.exit(0)
if args[-1].endswith("/commits"):
    print(json.dumps([[{"sha": "abcdef0123456789", "commit": {"message": m}} for m in pr["commits"]]]))
else:
    print(json.dumps({"title": pr["title"], "body": pr["body"]}))
'''

# One made-up string per class of the committed table (the second column is the class the check must name).
SAMPLES = {
    "home path": "see /home/someone/work/notes.md",
    "private address": "it listens on 10.0.0.9",
    "internal host name": "reach host.internal.example",
    "host or pod name": "the pod svc-0a1b2c3d4-x9y8z restarted",
    "runner log line": "kgate[kgate-1-2]: step one done",
    "user name": "(host h, user agent, cwd c)",
    "session folder": "saved under .t3/scratch/2026-01-01-demo-ab12cd34",
    "ledger or rule id": "approved in decision #1234",
    "email address or secret reference": "fetch op://vault/item/field",
    "key or token": "the token is ghp_" + "aB3" * 12,
    "owner name": "Pat Example said yes",
}

# More made-up strings, one for each other way a class can match (an alternative of its pattern), so removing any one alternative fails a test.
MORE = [
    ("home path", "/Users/pat/work"), ("home path", "/root/.ssh/config"),
    ("private address", "192.168.1.20"), ("private address", "172.16.4.4"),
    ("internal host name", "box.lan"), ("internal host name", "nas.home.arpa"), ("internal host name", "svc.ns.cluster.local"),
    ("host or pod name", "node=worker-3"),
    ("runner log line", "kgate: control plane someone-host ready"),
    ("user name", "USER=pat"), ("user name", "user=root"), ("user name", "(host h, user agent, cwd c)"),
    ("session folder", "~/.claude/projects/-home-pat-demo"), ("session folder", "~/.local/share/coordinator/state"), ("session folder", "workstreams/some-sweep"),
    ("ledger or rule id", "rule 0a1b2c3d says no"), ("ledger or rule id", "see Ask #4321"), ("ledger or rule id", "Retro #12"),
    ("email address or secret reference", "write to pat@corp.test"), ("email address or secret reference", "pat@203.0.113.7"), ("email address or secret reference", "pat@1.23.corp.test"), ("email address or secret reference", "pat@1.23über.test"), ("email address or secret reference", "op://vault/item"),
    *(("email address or secret reference", text) for text in ("Co-authored-by: Codex <someone@openai.com>", "It wrote as noreply@openai.com.", "The example Co-authored-by: Codex <noreply@openai.com> is old.", "Co-authored-by: Codex <noreply@openai.com> and more", "Co-authored-by: Codex <noreply@openai.com.corp.test>", "x.noreply@openai.com", "noreply@openai.com.corp.test", "noreply@mail.openai.com")),
    # Made-up keys, put together here so that no scanner sees one in the repository.
    *(("key or token", key) for key in (
        *("gh%s_" % kind + "aB3" * 12 for kind in "opusr"), "github_pat_" + "aB3_" * 20,
        "AKIA" + "ABCD2345" * 2, "ASIA" + "ABCD2345" * 2,
        *("sk-%s-" % kind + "aB3_-" * 8 for kind in ("ant", "proj", "svcacct", "admin")), "sk-" + "aB3d" * 12,
        *("xox%s-" % kind + "123456789012-abcDEF" * 2 for kind in "abeoprs"), "xapp-1-" + "A1B2C3" * 5,
        "AIza" + "aB3_-" * 7, "glpat-" + "aB3_-" * 4, "ops_eyJ" + "aB3d" * 20,
        *("-----BEGIN %sPRIVATE KEY%s-----" % ends for ends in (("", ""), ("RSA ", ""), ("OPENSSH ", ""), ("EC ", ""), ("PGP ", " BLOCK"))))),
]
# Text that looks a little like a key and is not one.
NOT_KEYS = ["ghp_ is the prefix of a classic token", "github_pat_ tokens", "the AKIA prefix", "sk-ant-api03 keys", "sk-learn-like-names-are-fine", "a risk-ant-colony", "xoxb-token", "glpat-example",
            "AIza keys", "ops_eyJ starts one", "BEGIN PRIVATE KEY", "-----BEGIN CERTIFICATE-----", "-----BEGIN PUBLIC KEY-----", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            "asiapacificregionaldata", "desk-" + "abcd" * 12,
            # Words as long as a key. The random part of a key has a digit; these have none, or too few.
            "ghs_ThisIsALongCamelCaseIdentifierForOneTest", "github_pat_" + "rotation_reminder_for_the_owner_" * 2,
            "sk-admin-dashboard-navigation-component-library-v2", "sk-" + "LongCamelCaseName" * 2 + "UsedByOneTest" + "x", "xoxb-token-rotation-for-the-bot-owners",
            "xapp-2-migration-guide-for-the-bot-owners", "aizawa-shouta-character-profile-and-history", "glpat-rotation-for-the-runner-group"]
# A tool with its version: no address has a domain of two or three numbers.
VERSIONS = ["it runs with go@1.23.", "`--with go@1.23` forces one", "node@24.14.0, then npm@11.2"]
# Markdown emphasis and code names put an underscore right beside a key.
MORE += [("key or token", mark + key + mark) for name, key in MORE if name == "key or token" for mark in ("_", "__", "**", "`")]
# Words as long as an AWS key id, which is all capitals. In capitals they look the same as one: see the test of that limit.
AWS_LENGTH_WORDS = ["AsiaPacificTimeZones", "AsiaPacificCountries", "AsiaPacificDatasetV2", "AsiaPacificTimeZone2", "asiapacifictimezone2"]
KEY_CLASS = "key or token"


class PublicTextCheck(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="public-text-check-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        (self.dir / "bin").mkdir()
        (self.dir / "bin/gh").write_text(FAKE_GH)
        (self.dir / "bin/gh").chmod(0o755)
        self.terms = self.dir / "terms"
        self.terms.write_text("# a local term\nowner name\tPat Example\n")
        self.state = self.dir / "state"
        self.pr = self.dir / "pr.json"
        self.pr.write_text(json.dumps({"title": "A clean title", "body": "A clean body.\n", "commits": ["a clean message"]}))

    def run_check(self, *args, env=None, repo="cartwmic/dotfiles"):
        full = dict(os.environ, PATH="%s:%s" % (self.dir / "bin", os.environ["PATH"]), PUBLIC_TEXT_CLASSES_FILE=str(TABLE), PUBLIC_TEXT_TERMS_FILE=str(self.terms),
                    XDG_STATE_HOME=str(self.state), FAKE_PR=str(self.pr))
        full.pop("PUBLIC_TEXT_SKIP", None)
        full.update(env or {})
        return inproc.run(SCRIPT, "--repo", repo, *args, env=full, isolated=False)

    def body(self, text):
        path = self.dir / "body.md"
        path.write_text(text)
        return ["--file", "body=%s" % path]

    def records(self):
        path = self.state / "public-text-check/log.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_each_class_is_refused_by_name_and_line_and_the_string_is_never_printed(self):
        for name, sample in SAMPLES.items():
            with self.subTest(name):
                result = self.run_check(*self.body("first line is clean\n" + sample + "\n"))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("body:2: " + name, result.stderr)
                for piece in ("/home/someone", "10.0.0.9", "internal.example", "0a1b2c3d4", "kgate[", "user agent", "2026-01-01", "#1234", "op://", "ghp_", "Pat Example"):
                    self.assertNotIn(piece, result.stdout + result.stderr)
                (rec,) = self.records()[-1:]
                self.assertEqual((rec["outcome"], rec["exit"]), ("refused", 1))
                self.assertEqual(rec["classes"], {name: 1})
                self.assertNotIn(sample, json.dumps(rec))

    def test_each_way_a_class_can_match_is_refused_with_that_class_and_the_case_does_not_matter(self):
        for name, text in MORE + [(n, t.upper()) for n, t in MORE] + [(n, t) for n, t in SAMPLES.items() if n != "owner name"]:
            with self.subTest(name, text=text if name != "owner name" else "?"):
                result = self.run_check(*self.body(text + "\n"))
                self.assertEqual(result.returncode, 1)
                self.assertIn("body:1: " + name, result.stderr)

    def test_python_and_javascript_read_every_pattern_alike_on_each_sample_in_both_cases(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        rows = json.loads(TABLE.read_text())["classes"]
        lines = [t for _, t in MORE] + [t for n, t in SAMPLES.items() if n != "owner name"] + NOT_KEYS + VERSIONS + AWS_LENGTH_WORDS + ["a clean line", "user agent strings", "Decision #1234", "alice at example.com"]
        lines = lines + [x.upper() for x in lines] + [x.lower() for x in lines]
        script = "const [p,l]=JSON.parse(process.argv[1]);console.log(JSON.stringify(l.map(x=>p.map(r=>new RegExp(r,'iu').test(x)))))"
        done = subprocess.run([node, "-e", script, json.dumps([[r["pattern"] for r in rows], lines])], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        js = json.loads(done.stdout)
        py = [[bool(re.compile(r["pattern"], re.M | re.I).search(x)) for r in rows] for x in lines]
        self.assertEqual(py, js)

    def test_text_that_only_resembles_a_key_passes(self):
        result = self.run_check(*self.body("\n".join(NOT_KEYS + [line.upper() for line in NOT_KEYS if "BEGIN" not in line] + AWS_LENGTH_WORDS) + "\n"))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_twenty_letter_word_in_capitals_that_starts_like_an_aws_key_id_is_refused(self):
        # A known limit: nothing tells it from a key id. One letter more or less, or any small letter, and it passes.
        for word, status in (*((word.upper(), 1) for word in AWS_LENGTH_WORDS), ("ASIAPACIFICTIMEZONE", 0), ("ASIAPACIFICTIMEZONESX", 0), ("ASIAPACIFICTIMEZONEs", 0)):
            with self.subTest(word):
                self.assertEqual(self.run_check(*self.body(word + "\n")).returncode, status)

    def test_an_aws_key_id_is_refused_wherever_it_stands_and_with_or_without_a_digit(self):
        for prefix in ("AKIA", "ASIA"):
            for rest in ("QWERTYUIOPASDFGH", "ABCD2345" * 2, "7" * 16):
                key = prefix + rest
                for text in ("I used %s to sign in", "run it with `%s` set", "_%s_", '"%s"', "'%s'", "AWS_ACCESS_KEY_ID=%s", "https://host.example/a?AWSAccessKeyId=%s&Expires=1",
                             "https://host.example/%s/file", "the id is %s", "the id is %s."):
                    with self.subTest(prefix, rest=rest, text=text):
                        result = self.run_check(*self.body("clean\n" + text % key + "\nclean\n"))
                        self.assertEqual(result.returncode, 1)
                        self.assertIn("body:2: " + KEY_CLASS, result.stderr)
                        self.assertNotIn(key, result.stdout + result.stderr)

    def test_no_made_up_aws_key_id_is_missed(self):
        (pattern,) = [row["pattern"] for row in json.loads(TABLE.read_text())["classes"] if row["name"] == KEY_CLASS]
        found, pick = re.compile(pattern, re.M | re.I | re.A).search, random.Random(1)
        for prefix in ("AKIA", "ASIA"):
            missed = sum(not found(prefix + "".join(pick.choices("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", k=16))) for _ in range(20000))
            self.assertEqual(missed, 0, prefix)

    def test_a_refusal_names_the_logged_way_past_a_false_hit(self):
        result = self.run_check(*self.body(SAMPLES["home path"] + "\n"))
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stderr, r'A false hit: PUBLIC_TEXT_SKIP="reason" .*logged and counted')

    def test_a_long_line_of_key_prefixes_is_read_quickly(self):
        # A pattern that looks ahead without a limit reads the rest of the line again from each prefix: minutes for a line like this.
        (pattern,) = [row["pattern"] for row in json.loads(TABLE.read_text())["classes"] if row["name"] == "key or token"]
        for prefix in ("ghp_", "github_pat_", "AKIA", "sk-ant-", "sk-", "xoxb-", "xapp-1-", "AIza", "glpat-"):
            code = "import re, sys; re.search(sys.argv[1], sys.argv[2] * 40000, re.I)"
            with self.subTest(prefix):
                subprocess.run([sys.executable, "-c", code, pattern, prefix], check=True, timeout=10)

    def test_the_work_render_is_the_table_without_the_key_class_the_codex_address_and_versions(self):
        work, personal = (json.loads(public_text_table.render(profile))["classes"] for profile in ("axon-work-computer", "personal"))
        codex = r"(?!(?<=^co-authored-by: codex <)noreply@openai\.com>\s*$)"
        version = r"(?!\d+(?:\.\d+){1,2}(?!\.?(?:[\w-]|[^\x00-\x7f])))"
        for only in (codex, version):
            self.assertEqual(sum(only in row["pattern"] for row in personal), 1)
        self.assertEqual(work, [{**row, "pattern": row["pattern"].replace(codex, "").replace(version, "")} for row in personal if row["name"] != "key or token"])
        self.assertEqual(len(work), len(personal) - 1)

    def test_clean_text_passes_and_a_runner_line_in_a_title_is_a_scope_prefix_not_a_hit(self):
        self.assertEqual(self.run_check(*self.body("Closes #12. Nothing private here.\n")).returncode, 0)
        self.assertEqual(self.run_check(*self.body("\n".join(VERSIONS) + "\n")).returncode, 0)
        result = self.run_check("--title", "kgate: refuse a path outside the worktree")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_title_and_commit_messages_are_read_with_their_own_labels(self):
        git = lambda *a: subprocess.run(["git", "-C", str(self.dir / "repo"), *a], check=True, capture_output=True, text=True,
                                        env=dict(os.environ, GIT_AUTHOR_NAME="a", GIT_AUTHOR_EMAIL="a@x.test", GIT_COMMITTER_NAME="a", GIT_COMMITTER_EMAIL="a@x.test"))
        (self.dir / "repo").mkdir()
        git("init", "-q", "-b", "main")
        git("commit", "-q", "--allow-empty", "-m", "base")
        git("commit", "-q", "--allow-empty", "-m", "clean subject\n\nand a body line in /home/someone/x")
        result = self.run_check("--title", "Pat Example's title", "--commits", "HEAD~1..HEAD", "--git-dir", str(self.dir / "repo"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("title:1: owner name", result.stderr)
        self.assertRegex(result.stderr, r"commit [0-9a-f]{8}:3: home path")

    def test_the_standard_co_author_lines_of_claude_and_codex_pass(self):
        self.pr.write_text(json.dumps({"title": "A clean title", "body": "ok\n", "commits": [
            "one\n\nCo-Authored-By: Claude <noreply@anthropic.com>", "two\n\nCo-authored-by: Codex <noreply@openai.com>"]}))
        result = self.run_check("--pr", "5")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_made_up_key_in_a_commit_message_is_refused_before_and_after_the_pull_request_is_open(self):
        git = lambda *a: subprocess.run(["git", "-C", str(self.dir / "repo"), "-c", "user.name=a", "-c", "user.email=a@x.test", *a], check=True, capture_output=True)
        (self.dir / "repo").mkdir()
        git("init", "-q", "-b", "main")
        git("commit", "-q", "--allow-empty", "-m", "base")
        git("commit", "-q", "--allow-empty", "-m", "clean subject\n\n" + SAMPLES[KEY_CLASS])
        self.pr.write_text(json.dumps({"title": "A clean title", "body": "ok\n", "commits": ["fine\n\n" + SAMPLES[KEY_CLASS]]}))
        for args in (("--commits", "HEAD~1..HEAD", "--git-dir", str(self.dir / "repo")), ("--pr", "5")):
            with self.subTest(args=args[0]):
                result = self.run_check(*args)
                self.assertEqual(result.returncode, 1)
                self.assertRegex(result.stderr, r"commit [0-9a-f]{8}:3: key or token")
                self.assertNotIn(SAMPLES[KEY_CLASS], result.stderr)

    def test_a_pull_request_is_read_whole_from_github(self):
        self.pr.write_text(json.dumps({"title": "A clean title", "body": "ok\n", "commits": ["fine", "second\n\nran on host.internal.example"]}))
        result = self.run_check("--pr", "5")
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stderr, r"commit abcdef01:3: internal host name")

    def test_a_private_repository_is_not_read_and_one_that_cannot_be_told_is_checked(self):
        result = self.run_check(*self.body(SAMPLES["home path"]), repo="cartwmic/hidden")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.records()[-1]["outcome"], "not-checked")
        result = self.run_check(*self.body(SAMPLES["home path"] + "\n"), repo="cartwmic/unreadable")
        self.assertEqual(result.returncode, 1)
        self.assertIn("body:1: home path", result.stderr)

    def test_a_logged_way_past_with_a_reason_is_counted(self):
        result = self.run_check(*self.body(SAMPLES["home path"] + "\n"), env={"PUBLIC_TEXT_SKIP": "the path is a made-up example"})
        self.assertEqual(result.returncode, 0)
        rec = self.records()[-1]
        self.assertEqual((rec["outcome"], rec["skip_reason"], rec["classes"]), ("skipped", "the path is a made-up example", {"home path": 1}))
        clean = self.run_check(*self.body("clean\n"), env={"PUBLIC_TEXT_SKIP": "not needed"})
        self.assertEqual(clean.returncode, 0)
        self.assertEqual(self.records()[-1]["outcome"], "pass")  # no hit: the variable does nothing and is not counted as a use

    def test_nothing_is_passed_when_the_check_cannot_run(self):
        for env, why in (({"PUBLIC_TEXT_CLASSES_FILE": str(self.dir / "missing.json")}, "table-unreadable"), ({"PUBLIC_TEXT_TERMS_FILE": str(self.dir)}, "terms-unreadable")):
            with self.subTest(why):
                result = self.run_check(*self.body("clean\n"), env=env)
                self.assertEqual(result.returncode, 2)
                self.assertIn("[public-text-check] ERROR: " + why, result.stderr)
        self.assertEqual(self.run_check().returncode, 2)  # nothing to check
        self.assertEqual(self.run_check("--file", "body=%s" % (self.dir / "nope")).returncode, 2)

    def test_a_machine_without_local_terms_checks_the_table_and_says_how_many_terms_it_read(self):
        self.terms.unlink()
        result = self.run_check(*self.body(SAMPLES["owner name"] + "\n"))
        self.assertEqual(result.returncode, 0)  # the name is only in the local terms
        self.assertEqual(self.records()[-1]["local_terms"], 0)
        self.assertEqual(self.run_check(*self.body(SAMPLES["home path"] + "\n")).returncode, 1)

    def test_a_missing_terms_file_is_said_in_one_line_and_changes_no_exit_status(self):
        line = "public-text-check: note: the private-terms file %s is missing on this machine, so names cannot be checked here; the shape patterns still run." % self.terms
        with_file = self.run_check(*self.body("clean\n"))
        self.assertNotIn("private-terms file", with_file.stderr)
        self.terms.unlink()
        clean = self.run_check(*self.body("clean\n"))
        self.assertEqual((clean.returncode, clean.stderr.strip()), (0, line))
        refused = self.run_check(*self.body(SAMPLES["home path"] + "\n"))
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(refused.stderr.count("private-terms file"), 1)

    def test_a_local_term_is_literal_case_insensitive_and_named_by_its_class(self):
        self.terms.write_text("owner name\tPat Example\nprivate thing.*\n")
        hit = self.run_check(*self.body("pat example said yes\n"))
        self.assertEqual(hit.returncode, 1)
        self.assertIn("body:1: owner name", hit.stderr)
        self.assertNotIn("pat example", hit.stderr.lower())  # the term is never echoed
        self.assertEqual(self.run_check(*self.body("Pat Examples\n")).returncode, 0)  # a word edge, not a substring
        literal = self.run_check(*self.body("a private thing.* here\n"))
        self.assertIn("body:1: private term", literal.stderr)  # no class name given
        self.assertEqual(self.run_check(*self.body("a private things here\n")).returncode, 0)  # the term is not a pattern

    def test_a_comment_is_read_with_the_rules_of_a_body(self):
        path = self.dir / "comment.md"
        path.write_text("kgate[kgate-1-2]: step\n")
        result = self.run_check("--file", "comment=%s" % path)
        self.assertEqual(result.returncode, 1)
        self.assertIn("comment:1: runner log line", result.stderr)

    def test_home_path_lets_a_placeholder_name_pass_and_refuses_a_real_looking_one(self):
        for ok in ("/Users/alice/project/file.txt", "/home/bob/x", "/home/user/.config/y", "/Users/you/z"):
            with self.subTest(ok):
                self.assertEqual(self.run_check(*self.body(ok + "\n")).returncode, 0)
        for bad in ("/Users/alicia/project", "/home/pat/git/x", "/home/username2/x", "/root/.ssh"):
            with self.subTest(bad):
                self.assertEqual(self.run_check(*self.body(bad + "\n")).returncode, 1)

    def test_every_pattern_compiles_in_javascript_with_the_flags_iu_and_uses_no_python_only_syntax(self):
        patterns = [row["pattern"] for row in json.loads(TABLE.read_text())["classes"]]
        for forbidden in ("(?i", "(?P", "(?x", "(?s", "(?m", "\\A", "\\Z"):
            for pattern in patterns:
                self.assertNotIn(forbidden, pattern)
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed; the forbidden constructs were checked")
        script = "const p=JSON.parse(process.argv[1]);for(const x of p){new RegExp(x,'iu')}"
        done = subprocess.run([node, "-e", script, json.dumps(patterns)], capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stderr), (0, ""))

    def test_a_table_row_names_only_title_body_and_commit(self):
        for row in json.loads(TABLE.read_text())["classes"]:
            self.assertLessEqual(set(row.get("surfaces", ())), {"title", "body", "commit"})

    def test_help_writes_no_record(self):
        result = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, env=dict(os.environ, XDG_STATE_HOME=str(self.state)))
        self.assertEqual(result.returncode, 0)
        self.assertIn("A false hit: PUBLIC_TEXT_SKIP", result.stdout)
        self.assertEqual(self.records(), [])

    def test_the_table_is_one_file_of_named_patterns_and_nothing_else_in_the_repo_repeats_them(self):
        table = json.loads(TABLE.read_text())
        self.assertEqual(set(table), {"classes"})
        for row in table["classes"]:
            self.assertEqual(set(row) - {"surfaces"}, {"name", "pattern"})
        script = SCRIPT.read_text()
        for row in table["classes"]:
            self.assertNotIn(row["pattern"], script)

    def test_the_table_has_a_sample_for_every_class(self):
        names = {c["name"] for c in json.loads(TABLE.read_text())["classes"]} | {"owner name"}
        self.assertEqual(names, set(SAMPLES))


if __name__ == "__main__":
    unittest.main()
