"""t3_pin_check.py: the host's T3, dotfiles' [t3Pin] and the budget-steward Dockerfile pin must name the same release.

The real script runs against real git repositories (a bare "origin" and a clone for each of dotfiles and budget-steward), a stand-in `t3`
and `gh` on PATH, a file:// mirror of the release (SHA256SUMS only: no tarball, so a hash cannot come from a download) and a small
in-process Gitea. Run: python3 -m unittest discover -s tests/t3-pin-check
"""
import json
import os
import re
import shutil
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import tomllib
from urllib.parse import parse_qs, urlparse
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import gitcopy  # noqa: E402
import inproc  # noqa: E402
SCRIPT = ROOT / "dot_local/user_scripts/executable_t3_pin_check.py"
HERE = Path(__file__).resolve().parent
OLD = "0.1.10-nightly.20261116.4800"
NEW = "0.1.10-nightly.20261117.4900"
NEW_X64 = "a" * 63 + "1"
NEW_ARM = "b" * 63 + "2"
GITHUB_URL = "https://github.com/cartwmic/dotfiles.git"
def branch(version):
    return "t3-pin/" + version


GITEA_URL = "https://gitea.example.test/cartwmic/budget-steward.git"

# `gh pr list` reads gh-prs.json; a successful `gh pr create` adds its PR to that file (so the next run sees it open); the file gh-fail makes create fail.
FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
open(os.environ["FAKE_GH_LOG"], "a").write(" ".join(args) + "\\n")
prs = os.environ["FAKE_GH_PRS"]
if args[:2] == ["pr", "list"]:
    want = args[args.index("--state") + 1] if "--state" in args else "open"   # like gh: open unless told otherwise
    every = json.load(open(prs)) if os.path.exists(prs) else []
    print(json.dumps([p for p in every if want == "all" or p.get("state", "open").lower() == want]))
elif args[:2] == ["pr", "create"]:
    if os.path.exists(os.path.join(os.path.dirname(prs), "gh-fail")):
        print("gh: HTTP 401: Bad credentials", file=sys.stderr)
        sys.exit(1)
    open(os.path.join(os.path.dirname(prs), "gh-body.md"), "w").write(open(args[args.index("--body-file") + 1]).read())  # the description it was given
    current = json.load(open(prs)) if os.path.exists(prs) else []
    number = 100 + len(current)
    current.append({"number": number, "url": "https://github.com/cartwmic/dotfiles/pull/%d" % number, "title": args[args.index("--title") + 1],
                    "headRefName": args[args.index("--head") + 1]})
    json.dump(current, open(prs, "w"))
    if os.path.exists(os.path.join(os.path.dirname(prs), "gh-lose")):  # the PR is made but the answer is lost
        print("gh: connection reset", file=sys.stderr)
        sys.exit(1)
    print("https://github.com/cartwmic/dotfiles/pull/%d" % number)
else:
    print("unexpected gh call: " + " ".join(args), file=sys.stderr)
    sys.exit(9)
"""


# A scripted `pr-record path [OWNER/]REPO#N`: the record path under a scratch traces dir, so a test never writes the real agent-traces.
FAKE_PR_RECORD = """#!/bin/sh
[ "$1" = path ] || exit 2
echo "$FAKE_TRACES_DIR/emitted/review/${2#*/}/pr-record.md"
"""


# The three commands a dotfiles bump PR now goes through. Each logs its arguments to fake-calls.log (one line each); `issue-open` prints an issue URL and keeps the body it was
# given; `plane-item create` prints a key; `t3 workflow start change` prints a run. The file fake-fail-<name> makes that command fail.
FAKE_ISSUE_OPEN = """#!/bin/sh
d=$(dirname "$FAKE_GH_PRS")
echo "issue-open $*" >> "$d/fake-calls.log"
[ ! -e "$d/fake-fail-issue-open" ] || { echo "issue-open: no" >&2; exit 2; }
while [ $# -gt 0 ]; do [ "$1" = --body-file ] && cp "$2" "$d/issue-body.md"; shift; done
for part in Problem Wanted "Done when"; do grep -qi "^## $part" "$d/issue-body.md" || { echo "issue-open: no $part" >&2; exit 2; }; done
echo "https://github.com/cartwmic/dotfiles/issues/77"
"""
FAKE_PLANE_ITEM = """#!/bin/sh
d=$(dirname "$FAKE_GH_PRS")
echo "plane-item $*" >> "$d/fake-calls.log"
[ ! -e "$d/fake-fail-plane-item" ] || { echo "plane-item: no" >&2; exit 1; }
echo "AGENT-300 created"
"""


def write_exec(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def git(repo, *args, env=None):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env).stdout


class FakeGitea(BaseHTTPRequestHandler):
    open_prs = []
    created = []
    fail_post = False

    def log_message(self, *_):
        pass

    def _send(self, payload):
        raw = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        want = parse_qs(urlparse(self.path).query).get("state", ["open"])[0]
        self._send([p for p in self.open_prs if want == "all" or p.get("state", "open") == want])

    def do_POST(self):
        if self.fail_post:
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.created.append(body)
        url = "https://gitea.example.test/cartwmic/budget-steward/pulls/%d" % (70 + len(self.created))
        self.open_prs.append({"html_url": url, "title": body["title"], "head": {"ref": body["head"]}})
        self._send({"html_url": url, "number": 70 + len(self.created)})


class Inbox(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    events = []

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            Inbox.events.append(json.loads(self.rfile.readline()))
            self.wfile.write(b'{"ok":true,"id":1,"duplicate":false}\n')


_GITEA = []
_REPOS = {}


def gitea_server():
    """One in-process Gitea for the whole run: a test only resets FakeGitea's state, so none pays a server, a thread and a 0.5 s shutdown poll."""
    if not _GITEA:
        server = HTTPServer(("127.0.0.1", 0), FakeGitea)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        _GITEA.append(server)

        def stop():
            server.shutdown()
            server.server_close()
        unittest.addModuleCleanup(stop)
    return _GITEA[0]


class Case(unittest.TestCase):
    host = OLD          # what the stand-in `t3 --version` prints
    dotfiles_pin = OLD
    steward_pin = OLD

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.gitea = gitea_server()
        FakeGitea.open_prs, FakeGitea.created, FakeGitea.fail_post = [], [], False
        self.env = {
            "PATH": "%s:%s" % (self.dir / "bin", os.environ["PATH"]),
            "HOME": str(self.dir / "home"), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
            "XDG_STATE_HOME": str(self.dir / "state"), "FAKE_GH_LOG": str(self.dir / "gh.log"), "FAKE_GH_PRS": str(self.dir / "gh-prs.json"),
            "T3_PIN_CHECK_STEWARD_API": "http://127.0.0.1:%d" % self.gitea.server_port,
            "T3_PIN_CHECK_RELEASE_BASE": (self.dir / "release").as_uri(), "FAKE_TRACES_DIR": str(self.dir / "traces"),
        }
        self.set_host(self.host)
        write_exec(self.dir / "bin/gh", FAKE_GH)
        write_exec(self.dir / "bin/pr-record", FAKE_PR_RECORD)
        write_exec(self.dir / "bin/issue-open", FAKE_ISSUE_OPEN)
        write_exec(self.dir / "bin/plane-item", FAKE_PLANE_ITEM)
        (self.dir / "gh.log").write_text("")
        self.dotfiles, self.steward = self.copy_repos()
        self.release(NEW, NEW_X64, NEW_ARM)

    def set_host(self, version):
        """The stand-in `t3`. `t3 workflow start change` enforces what the real `change` workflow does for an adopt run (dot_t3/workflows/change.ts, adopt-failed,
        adopt-dirty-worktree and adopt-not-rebased): adoptBranch must be a local branch of projectPath that descends from origin/main, checked out in a clean worktree
        whose HEAD is the branch head. Otherwise it fails."""
        write_exec(self.dir / "bin/t3", """#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
if args[:1] == ["workflow"]:
    d = os.path.dirname(os.environ["FAKE_GH_PRS"])
    open(os.path.join(d, "fake-calls.log"), "a").write("t3 " + " ".join(args) + "\\n")
    if os.path.exists(os.path.join(d, "fake-fail-t3")):
        print("t3: no", file=sys.stderr)
        sys.exit(1)
    given = json.loads(args[args.index("--input") + 1])
    os.chdir("/")  # the workflow runs in its own process, in its own working directory: a relative projectPath names another place
    repo, branch = given["projectPath"], given["adoptBranch"]
    def refuse(outcome, summary):  # what the real change workflow does: the run ends at once, completed, with the reason as its outcome (dot_t3/workflows/change.ts, adopt-*)
        print(json.dumps({"run": {"runId": "run-refused", "workflow": "change", "status": "completed", "result": {"name": given["name"], "outcome": outcome, "summary": summary}}, "steps": []}))
        sys.exit(0)
    def git(*a, cwd=repo):
        return subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True)
    forced = os.path.join(d, "fake-refuse")  # a test names the outcome the run should end with
    if os.path.exists(forced):
        refuse(open(forced).read().strip(), "refused by the test")
    forced_status = os.path.join(d, "fake-status")  # a test names the status the run comes back in ("-" for none)
    if os.path.exists(forced_status):
        status = open(forced_status).read().strip()
        run = {"runId": "run-ended", "workflow": "change"}
        if status == "running-with-endedAt":
            run.update({"status": "running", "endedAt": "2026-12-12T20:00:00Z"})
        elif status != "-":
            run["status"] = status
        print(json.dumps({"run": run, "steps": []}))
        sys.exit(0)
    head = git("rev-parse", "--verify", "refs/heads/" + branch)
    if head.returncode:
        refuse("adopt-failed", "%s is not a local branch of %s" % (branch, repo))
    held = None
    listing = git("worktree", "list", "--porcelain").stdout.split("\\n\\n")
    for block in listing:
        fields = dict(line.split(" ", 1) for line in block.splitlines() if " " in line)
        if fields.get("branch") == "refs/heads/" + branch:
            held = fields["worktree"]
    if not held:
        refuse("adopt-failed", "%s is not checked out in any worktree of %s" % (branch, repo))
    if git("status", "--porcelain", cwd=held).stdout.strip():
        refuse("adopt-dirty-worktree", "%s" % held)
    if git("rev-parse", "HEAD", cwd=held).stdout != head.stdout:
        refuse("adopt-head-moved", "%s" % held)
    git("fetch", "-q", "origin", "main")
    if git("merge-base", "--is-ancestor", "origin/main", branch).returncode:
        refuse("adopt-not-rebased", "%s does not descend from origin/main" % branch)
    print(json.dumps({"run": {"runId": "run-abc123", "workflow": "change", "status": "running"}, "steps": []}))
    sys.exit(0)
print("t3 v@VERSION@")
""".replace("@VERSION@", version))

    def release(self, version, x64, arm64):
        out = self.dir / "release" / ("v" + version)
        out.mkdir(parents=True, exist_ok=True)
        (out / "SHA256SUMS").write_text("%s  t3-%s-linux-x64.tar.gz\n%s  t3-%s-linux-arm64.tar.gz\n%s  t3-%s-darwin-arm64.zip\n"
                                        % (x64, version, arm64, version, "c" * 64, version))

    @staticmethod
    def shas(version):
        """The fixture's sha256s: the same for both repos at one version, and never the release's own (so a copy of them is caught)."""
        return ("1" * 64, "2" * 64) if version == OLD else ("d" * 64, "e" * 64)

    def retoml(self, text, version):
        x64, arm = self.shas(version)
        text = re.sub(r'(?m)^(version = ")0\.1\.10-nightly[^"]*"', r'\g<1>%s"' % version, text)
        text = re.sub(r'(?m)^sha256X64 = "[^"]*"', 'sha256X64 = "%s"' % x64, text)
        return re.sub(r'(?m)^sha256Arm64 = "[^"]*"', 'sha256Arm64 = "%s"' % arm, text)

    def redocker(self, text, version):
        x64, arm = self.shas(version)
        text = re.sub(r"t3_version=[^;\s]+;", "t3_version=%s;" % version, text)
        text = re.sub(r"(amd64\) t3_arch=x64; t3_sha256=)[0-9a-f]{64}", r"\g<1>" + x64, text)
        return re.sub(r"(arm64\) t3_arch=arm64; t3_sha256=)[0-9a-f]{64}", r"\g<1>" + arm, text)

    def copy_repos(self):
        """This test's own copy of the two repos (bare origin and clone each), made once per pair of pins and then copied: the clone's one path, its insteadOf line, is rewritten."""
        key = (self.dotfiles_pin, self.steward_pin)
        if key not in _REPOS:
            held = tempfile.TemporaryDirectory()
            unittest.addModuleCleanup(held.cleanup)
            base = Path(held.name)
            self.make_repo(base, "dotfiles", GITHUB_URL, {".chezmoidata.toml": (HERE / "chezmoidata.fixture.toml").read_text()},
                           lambda t: self.retoml(t, self.dotfiles_pin))
            self.make_repo(base, "steward", GITEA_URL, {"Dockerfile": (HERE / "Dockerfile.fixture").read_text()},
                           lambda t: self.redocker(t, self.steward_pin))
            _REPOS[key] = base
        base = _REPOS[key]
        for name in ("dotfiles", "steward"):
            if os.environ.get("CI_OLD_SUITE") == "1":
                shutil.copytree(base / (name + ".git"), self.dir / (name + ".git"), symlinks=True)
                shutil.copytree(base / name, self.dir / name, symlinks=True)
            else:
                gitcopy.copytree(base / (name + ".git"), self.dir / (name + ".git"))
                gitcopy.copytree(base / name, self.dir / name)
            config = self.dir / name / ".git/config"
            config.write_text(config.read_text().replace(str(base / (name + ".git")), str(self.dir / (name + ".git"))))
        return self.dir / "dotfiles", self.dir / "steward"

    def make_repo(self, base, name, url, files, transform):
        bare = base / (name + ".git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        clone = base / name
        subprocess.run(["git", "init", "-q", "-b", "main", str(clone)], check=True)
        for key, value in (("user.name", "t"), ("user.email", "t@example.test")):
            git(clone, "config", key, value)
        for rel, text in files.items():
            (clone / rel).write_text(transform(text))
        git(clone, "add", "-A")
        git(clone, "commit", "-q", "-m", "init")
        git(clone, "remote", "add", "origin", url)
        git(clone, "config", "url.%s.insteadOf" % bare, url)  # the raw url stays the github or gitea one; git reaches the bare repo
        git(clone, "push", "-q", "origin", "main")
        git(clone, "fetch", "-q", "origin")
        return clone

    def run_check(self, *flags, state=None, dotfiles_source=None):
        cli_args = ("--dotfiles-source", str(dotfiles_source or self.dotfiles), "--steward-repo", str(self.steward),
                    "--coordinator-state", str(state or self.dir / "no-coordinator"), *flags)
        if os.environ.get("CI_OLD_SUITE") == "1":
            return subprocess.run(["python3", str(SCRIPT), *cli_args], capture_output=True, text=True, env=self.env, timeout=120)
        return inproc.run(SCRIPT, *cli_args, env=self.env, timeout=120, isolated=False)

    def gh_create_body(self):
        return (self.dir / "gh-body.md").read_text()

    def fake_calls(self):
        path = self.dir / "fake-calls.log"
        return path.read_text().splitlines() if path.exists() else []

    def gh_calls(self):
        return (self.dir / "gh.log").read_text().splitlines()

    def show(self, bare, path, branch="main"):
        return git(self.dir / bare, "show", "%s:%s" % (branch, path))

    def branches(self, bare):
        return git(self.dir / bare, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()


class VersionOrder(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location("t3_pin_check", SCRIPT)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def less(self, a, b):
        self.assertEqual(self.mod.compare(a, b), -1, "%s should be older than %s" % (a, b))
        self.assertEqual(self.mod.compare(b, a), 1)

    def test_compare_flag_prints_the_order_install_t3_relies_on(self):
        # install_t3.sh asks `t3_pin_check.py --compare A B` before it moves a pod's service-state.json; a release is newer than its own nightlies.
        def ask(a, b):
            r = subprocess.run([sys.executable, "-I", str(SCRIPT), "--compare", a, b], capture_output=True, text=True, timeout=30)
            return r.returncode, r.stdout.strip()
        self.assertEqual(ask("0.1.16-nightly.20261211.6068", "0.1.16"), (0, "-1"))
        self.assertEqual(ask("0.1.16", "0.1.16-nightly.20261211.6068"), (0, "1"))
        self.assertEqual(ask("0.1.16", "0.1.16"), (0, "0"))
        self.assertEqual(ask("not-a-version", "0.1.16")[0], 3)

    def test_the_incident_pods_on_the_stable_release_are_older_than_the_host_nightly(self):
        self.less("0.1.9", "0.1.10-nightly.20261116.4800")

    def test_numeric_prerelease_parts_compare_as_numbers_not_text(self):
        self.less("0.1.10-nightly.20261116.999", "0.1.10-nightly.20261116.4800")
        self.less("0.1.10-nightly.20261111.4529", "0.1.10-nightly.20261116.4800")

    def test_a_nightly_is_older_than_the_stable_of_the_same_core(self):
        self.less("0.1.10-nightly.20261116.4800", "0.1.10")

    def test_equal_versions_are_equal(self):
        self.assertEqual(self.mod.compare(OLD, OLD), 0)

    def test_a_malformed_version_is_refused_not_ordered(self):
        with self.assertRaises(self.mod.Stop):
            self.mod.compare("latest", OLD)


class SecondTable(unittest.TestCase):
    def test_the_second_table_is_a_pin_not_older_than_the_default(self):
        import importlib.util
        import tomllib
        spec = importlib.util.spec_from_file_location("t3_pin_check", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        data = tomllib.loads((ROOT / ".chezmoidata.toml").read_text())
        default, second = data["t3Pin"], data["t3PinNext"]
        mod.check_pin("t3PinNext", second["version"], second["sha256X64"], second["sha256Arm64"])
        self.assertGreaterEqual(mod.compare(second["version"], default["version"]), 0)
        if second["version"] == default["version"]:
            self.assertEqual(second, default)


class BumpMovesBothTables(unittest.TestCase):
    def test_a_bump_rewrites_t3pin_and_t3pinnext_and_nothing_else(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("t3_pin_check", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        o, n = "0.1.16-nightly.20261210.1", "0.1.17-nightly.20261211.1"
        old = '[t3Pin]\nversion = "%s"\nsha256X64 = "a"\nsha256Arm64 = "b"\n\n[other]\nversion = "keep"\n\n[t3PinNext]\nversion = "%s"\nsha256X64 = "a"\nsha256Arm64 = "b"\n' % (o, o)
        new = mod.dotfiles_edit(old, n, {"x64": "c", "arm64": "d"})
        table = '\nversion = "%s"\nsha256X64 = "c"\nsha256Arm64 = "d"\n' % n
        self.assertEqual(new, "[t3Pin]" + table + '\n[other]\nversion = "keep"\n\n[t3PinNext]' + table)

    def test_a_second_table_at_the_same_version_gets_the_release_hashes_too(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("t3_pin_check", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        v = "0.1.17-nightly.20261211.1"
        old = '[t3Pin]\nversion = "%s"\nsha256X64 = "a"\nsha256Arm64 = "b"\n\n[t3PinNext]\nversion = "%s"\nsha256X64 = "a"\nsha256Arm64 = "b"\n' % (v, v)
        new = mod.dotfiles_edit(old, v, {"x64": "c", "arm64": "d"})
        self.assertEqual(new, old.replace('"a"', '"c"').replace('"b"', '"d"'))

    def test_a_second_table_already_newer_is_left_alone(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("t3_pin_check", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        old = ('[t3Pin]\nversion = "0.1.16-nightly.20261210.1"\nsha256X64 = "a"\nsha256Arm64 = "b"\n\n'
               '[t3PinNext]\nversion = "0.1.18-nightly.20261212.1"\nsha256X64 = "e"\nsha256Arm64 = "f"\n')
        new = mod.dotfiles_edit(old, "0.1.17-nightly.20261211.1", {"x64": "c", "arm64": "d"})
        self.assertEqual(new, old.replace('"0.1.16-nightly.20261210.1"', '"0.1.17-nightly.20261211.1"').replace('"a"', '"c"').replace('"b"', '"d"'))

    def test_a_file_without_the_second_table_stops(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("t3_pin_check", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with self.assertRaises(mod.Stop):
            mod.dotfiles_edit('[t3Pin]\nversion = "0.1.16-nightly.20261210.1"\nsha256X64 = "a"\nsha256Arm64 = "b"\n', "0.1.17-nightly.20261211.1", {"x64": "c", "arm64": "d"})


class InStep(Case):
    def test_all_three_equal_is_in_step_and_exits_0(self):
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("in step", r.stdout)

    def test_it_reads_origin_main_not_the_working_tree(self):
        # the working tree holds an old pin and a stray edit; origin/main is in step
        (self.dotfiles / ".chezmoidata.toml").write_text("[t3Pin]\nversion = \"0.0.1\"\n")
        (self.steward / "Dockerfile").write_text("junk\n")
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stderr)


class Drift(Case):
    host = NEW

    def test_host_newer_than_both_pins_is_drift_and_exits_1(self):
        r = self.run_check()
        self.assertEqual(r.returncode, 1)
        self.assertIn("drift:", r.stdout)
        self.assertIn("dotfiles is behind the host", r.stdout)
        self.assertIn("steward is behind the host", r.stdout)


class PinAhead(Case):
    host = OLD
    steward_pin = NEW

    def test_one_pin_behind_and_one_ahead_is_reported_and_is_never_a_downgrade(self):
        self.dotfiles_pin = OLD
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 1)
        self.assertIn("steward is ahead of the host", r.stdout)
        self.assertIn("no downgrade", r.stdout)
        self.assertEqual(self.gh_calls(), [], "no gh call may follow")
        self.assertEqual(FakeGitea.created, [])
        self.assertEqual(self.branches("steward.git"), ["main"])


class SameVersionDifferentSha(Case):
    def test_same_version_with_different_sha256s_is_drift(self):
        text = (self.steward / "Dockerfile").read_text().replace("1" * 64, "f" * 64)
        (self.steward / "Dockerfile").write_text(text)
        git(self.steward, "commit", "-qam", "different sha")
        git(self.steward, "push", "-q", "origin", "main")
        r = self.run_check()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("different sha256s", r.stdout)


class HostOlderThanPins(Case):
    host = "0.1.9"

    def test_it_reports_and_opens_nothing(self):
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 1)
        self.assertIn("ahead of the host", r.stdout)
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(FakeGitea.created, [])
        self.assertEqual(self.branches("dotfiles.git"), ["main"])
        self.assertEqual(self.branches("steward.git"), ["main"])


class OpenPrs(Case):
    host = NEW

    def test_it_opens_one_pr_per_repo_with_the_shas_from_SHA256SUMS(self):
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        br = branch(NEW)
        dot = self.show("dotfiles.git", ".chezmoidata.toml", br)
        self.assertIn('version = "%s"' % NEW, dot)
        self.assertIn('sha256X64 = "%s"' % NEW_X64, dot)
        self.assertIn('sha256Arm64 = "%s"' % NEW_ARM, dot)
        dock = self.show("steward.git", "Dockerfile", br)
        self.assertIn("t3_version=%s;" % NEW, dock)
        self.assertIn("t3_sha256=%s;;" % NEW_X64, dock)
        self.assertIn("t3_sha256=%s;;" % NEW_ARM, dock)
        # nothing else changed in either file
        # (dotfiles moves both pin tables, three lines each)
        for bare, path, lines in (("dotfiles.git", ".chezmoidata.toml", "6"), ("steward.git", "Dockerfile", "3")):
            diff = git(self.dir / bare, "diff", "--numstat", "main", br, "--", path).split()
            self.assertEqual(diff[:2], [lines, lines], diff)
        creates = [c for c in self.gh_calls() if c.startswith("pr create")]
        self.assertEqual(len(creates), 1)
        self.assertEqual(len(FakeGitea.created), 1)
        self.assertEqual(FakeGitea.created[0]["head"], br)
        self.assertIn("https://github.com/cartwmic/dotfiles/pull/100", r.stdout)
        self.assertIn("pulls/71", r.stdout)

    def test_the_dotfiles_pr_goes_through_an_adopt_run(self):
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.fake_calls()
        self.assertEqual([c.split()[0] for c in calls], ["issue-open", "plane-item", "t3"])  # issue, then Plane item, then (after the PR) the run
        self.assertIn("--repo cartwmic/dotfiles", calls[0])
        self.assertIn("--label change", calls[0])
        self.assertTrue(calls[1].startswith("plane-item create AGENT --title"), calls[1])
        body = self.gh_create_body()
        self.assertTrue(body.startswith("Closes #77\n"), body[:40])
        issue = (self.dir / "issue-body.md").read_text()
        for part in ("## Problem", "## Wanted", "## Done when"):
            self.assertIn(part, issue)
        self.assertTrue(body.rstrip().endswith("Plane: AGENT-300"), body[-60:])
        self.assertIn("Moves `[t3Pin]` from %s to %s" % (OLD, NEW), body)
        self.assertIn("behind this host's T3", json.loads(calls[2].split(" --input ", 1)[1])["ownerIntent"])
        for heading in ("## Known limits", "## Proven", "## Risk and rollback"):
            self.assertIn(heading, body)
        self.assertIn("workflow start change --key t3-pin-%s-100 --json --input" % re.sub(r"[^A-Za-z0-9]+", "-", NEW).strip("-"), calls[2])
        payload = json.loads(calls[2].split(" --input ", 1)[1])
        self.assertEqual(payload["adoptBranch"], branch(NEW))
        self.assertEqual(payload["planeItem"], "AGENT-300")
        self.assertEqual(payload["commentSync"], {"pr": "cartwmic/dotfiles#100"})
        self.assertEqual(payload["projectPath"], str(self.dotfiles))
        self.assertIn("adopt run run-abc123", r.stdout)
        self.assertIn("Plane AGENT-300", r.stdout)

    def test_a_dry_run_files_no_issue_makes_no_item_and_starts_no_run(self):
        r = self.run_check("--open-prs", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.fake_calls(), [])
        self.assertIn("start the adopt `change` run", r.stdout)

    def test_a_run_that_does_not_start_leaves_the_pr_open_and_says_how_to_start_it(self):
        (self.dir / "fake-fail-t3").write_text("")
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("https://github.com/cartwmic/dotfiles/pull/100", r.stderr)
        self.assertIn("adopt run did not start", r.stderr)
        self.assertIn("t3 workflow start change", r.stderr)
        self.assertEqual(len([c for c in self.gh_calls() if c.startswith("pr create")]), 1)

    def adopt_payload(self):
        call = [c for c in self.fake_calls() if c.startswith("t3 workflow start")][-1]
        return json.loads(call.split(" --input ", 1)[1])

    def run_stand_in_t3(self, payload):
        return subprocess.run(["t3", "workflow", "start", "change", "--key", "k", "--json", "--input", json.dumps(payload)], capture_output=True, text=True,
                              env=dict(os.environ, **self.env))

    def test_the_stand_in_t3_refuses_a_missing_branch_a_missing_worktree_and_a_dirty_one(self):
        # The stand-in must refuse what the real adopt run refuses, or a script that deletes the branch or worktree before the run would pass.
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        good = self.adopt_payload()
        self.assertEqual(json.loads(self.run_stand_in_t3(good).stdout)["run"]["status"], "running")

        def refused(given):  # like the real workflow: the run ends at once, completed, with the reason as its outcome
            run = json.loads(self.run_stand_in_t3(given).stdout)["run"]
            self.assertEqual(run["status"], "completed")
            return run["result"]["outcome"] + " " + run["result"]["summary"]
        self.assertIn("not a local branch", refused(dict(good, adoptBranch="t3-pin/no-such-branch")))
        kept = Path(self.dir / "state/t3-pin-check/worktrees")
        (path,) = list(kept.iterdir())
        (path / "scratch.txt").write_text("dirty")
        self.assertIn("adopt-dirty-worktree", refused(good))
        (path / "scratch.txt").unlink()
        git(self.dotfiles, "worktree", "remove", "--force", str(path))
        self.assertIn("not checked out in any worktree", refused(good))

    def test_the_run_gets_a_local_branch_checked_out_clean_at_its_head(self):
        # The stand-in t3 already refused the start if not; this names what it checked.
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        br = branch(NEW)
        self.assertEqual(git(self.dotfiles, "rev-parse", "refs/heads/" + br).strip(), git(self.dir / "dotfiles.git", "rev-parse", br).strip())
        (path,) = list((self.dir / "state/t3-pin-check/worktrees").iterdir())
        self.assertEqual(git(path, "status", "--porcelain"), "")
        self.assertEqual(git(path, "rev-parse", "--abbrev-ref", "HEAD").strip(), br)
        self.assertIn(str(path), r.stdout, "the kept worktree is named so it can be removed after the merge")

    def test_the_owner_text_says_t3pinnext_moves_only_when_it_is_not_already_newer(self):
        self.run_check("--open-prs")
        intent = self.adopt_payload()["ownerIntent"]
        self.assertIn("[t3Pin]", intent)
        self.assertIn("unless it is already newer", intent)

    def test_a_failed_pr_create_stops_loudly_names_what_was_made_and_retries_nothing(self):
        (self.dir / "gh-fail").write_text("")
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("NOT COMPLETE", r.stderr)
        self.assertIn("opening the PR failed", r.stderr)
        for made in ("issue #77", "Plane item AGENT-300", "branch " + branch(NEW)):
            self.assertIn(made, r.stderr)
        self.assertEqual([c.split()[0] for c in self.fake_calls()], ["issue-open", "plane-item"], "no run, and nothing was tried a second time")
        self.assertEqual(len(self.creates()), 1, "one attempt at the PR")

    def logged(self):
        return [json.loads(line) for line in (self.dir / "state/t3-pin-check/log.jsonl").read_text().splitlines()]

    def invoked(self):
        return [r["detail"] for r in self.logged() if r["step"] == "open-prs" and r["detail"].startswith("invoked: --open-prs")]

    def test_every_open_prs_invocation_is_counted_whatever_its_outcome(self):
        # a bump, a repeat that is refused or finds nothing, a dry run, and a release whose SHA256SUMS cannot be read
        codes = [self.run_check("--open-prs").returncode, self.run_check("--open-prs").returncode, self.run_check("--open-prs", "--dry-run").returncode]
        (self.dir / "release" / ("v" + NEW) / "SHA256SUMS").unlink()
        codes.append(self.run_check("--open-prs").returncode)
        self.assertNotEqual(codes[-1], 0, "an unreadable SHA256SUMS is a failure")
        self.assertEqual(self.invoked(), ["invoked: --open-prs", "invoked: --open-prs", "invoked: --open-prs --dry-run", "invoked: --open-prs"])
        self.assertEqual([r["exit"] for r in self.logged() if r["step"] == "end"], codes, "each invocation ends with its exit code")

    def test_what_was_made_is_logged(self):
        self.run_check("--open-prs")
        rows = [json.loads(line) for line in (self.dir / "state/t3-pin-check/log.jsonl").read_text().splitlines()]
        text = " ".join(r["detail"] for r in rows)
        for part in ("issue #77", "AGENT-300", "adopt run run-abc123"):
            self.assertIn(part, text)

    def kept_worktree(self):
        (path,) = list((self.dir / "state/t3-pin-check/worktrees").iterdir())
        return path

    def test_a_checkout_that_has_the_bump_branch_is_never_deleted(self):
        git(self.dotfiles, "switch", "-q", "-c", branch(NEW))
        (self.dotfiles / "mine.txt").write_text("local work")
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual((self.dotfiles / "mine.txt").read_text(), "local work")
        self.assertEqual(git(self.dotfiles, "rev-parse", "--abbrev-ref", "HEAD").strip(), branch(NEW), "the checkout is still on its branch")
        self.assertEqual(self.fake_calls(), [], "nothing was filed before the refusal")

    def test_a_kept_worktree_that_already_exists_is_left_alone_and_nothing_is_filed(self):
        kept = self.dir / "state/t3-pin-check/worktrees" / re.sub(r"[^A-Za-z0-9.]+", "-", branch(NEW)).strip("-")
        kept.mkdir(parents=True)
        (kept / "mine.txt").write_text("someone's files")
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("already exists", r.stderr)
        self.assertEqual((kept / "mine.txt").read_text(), "someone's files")
        self.assertEqual(self.fake_calls(), [])
        self.assertNotIn(branch(NEW), self.branches("dotfiles.git"), "nothing was pushed")

    def test_a_dry_run_leaves_a_kept_worktree_and_its_edits_alone(self):
        (self.dir / "gh-fail").write_text("")
        self.run_check("--open-prs")
        path = self.kept_worktree()
        (path / "mine.txt").write_text("staged")
        git(path, "add", "mine.txt")
        r = self.run_check("--open-prs", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((path / "mine.txt").read_text(), "staged")
        self.assertEqual(git(path, "status", "--porcelain").strip(), "A  mine.txt")

    def adopt_names(self):
        return [json.loads(c.split(" --input ", 1)[1])["name"] for c in self.fake_calls() if c.startswith("t3 workflow start")]

    def remote_head(self):
        return git(self.dir / "dotfiles.git", "rev-parse", "refs/heads/" + branch(NEW)).strip()

    def test_someone_elses_commit_on_the_bump_branch_is_never_overwritten(self):
        git(self.dotfiles, "switch", "-q", "-c", branch(NEW))
        (self.dotfiles / "theirs.txt").write_text("another person's work")
        git(self.dotfiles, "add", "theirs.txt")
        git(self.dotfiles, "-c", "user.name=them", "-c", "user.email=them@example.test", "commit", "-qm", "their work")
        git(self.dotfiles, "push", "-q", "origin", branch(NEW))
        git(self.dotfiles, "switch", "-q", "main")
        git(self.dotfiles, "branch", "-q", "-D", branch(NEW))
        theirs = self.remote_head()
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.remote_head(), theirs, "their commit is still the branch head")
        self.assertEqual([c.split()[0] for c in self.fake_calls()], [], "nothing was filed")
        self.assertEqual(self.branches("dotfiles.git").count(branch(NEW)), 1)

    def test_a_local_branch_of_that_name_is_never_reset(self):
        git(self.dotfiles, "branch", branch(NEW), "main")
        git(self.dotfiles, "-c", "user.name=me", "-c", "user.email=me@example.test", "commit", "-q", "--allow-empty", "-m", "unused")  # main moves; the branch must not follow
        before = git(self.dotfiles, "rev-parse", "refs/heads/" + branch(NEW)).strip()
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(git(self.dotfiles, "rev-parse", "refs/heads/" + branch(NEW)).strip(), before)
        self.assertEqual(self.fake_calls(), [])

    def test_a_push_to_the_branch_that_lands_first_is_not_overwritten(self):
        import importlib.util
        from unittest import mock
        spec = importlib.util.spec_from_file_location("t3_pin_check_race", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        bare, real, landed = self.dir / "dotfiles.git", mod.git, []

        def racing(repo, *args, **kw):
            if "push" in args and not landed:  # someone pushes to the branch between the script's commit and its push
                tree = git(bare, "rev-parse", "main^{tree}").strip()
                parent = git(bare, "rev-parse", "main").strip()
                new = git(bare, "-c", "user.name=them", "-c", "user.email=them@example.test", "commit-tree", tree, "-p", parent, "-m", "their work").strip()
                git(bare, "update-ref", "refs/heads/" + branch(NEW), new)
                landed.append(new)
            return real(repo, *args, **kw)
        mod.git = racing
        cli = ["--open-prs", "--dotfiles-source", str(self.dotfiles), "--steward-repo", str(self.steward), "--coordinator-state", str(self.dir / "no-coordinator")]
        with mock.patch.dict(os.environ, self.env):
            code = mod.main(cli)
        self.assertTrue(landed, "the push by someone else landed")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.remote_head(), landed[0], "the push that landed first is still the head")
        self.assertEqual(self.fake_calls(), [], "nothing was filed")

    def test_a_relative_dotfiles_source_reaches_the_workflow_as_an_absolute_path(self):
        here = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, here)
        r = self.run_check("--open-prs", dotfiles_source="dotfiles")  # the workflow runs elsewhere and reads the path from there
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.adopt_payload()["projectPath"], str(self.dotfiles.resolve()))
        self.assertIn("adopt run run-abc123", r.stdout)

    def assert_not_started(self, r, what):
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("NOT STARTED", r.stderr)
        self.assertIn(what, r.stderr)
        self.assertIn("https://github.com/cartwmic/dotfiles/pull/100", r.stderr, "the open PR is named")
        self.assertNotIn("adopt run run-", r.stdout, "it is not reported as a started run")
        self.assertEqual([c.split()[0] for c in self.fake_calls()].count("t3"), 1, "one start, no retry")
        self.assertEqual(len(self.creates()), 1)

    def refused_with(self, outcome):
        (self.dir / "fake-refuse").write_text(outcome)
        self.assert_not_started(self.run_check("--open-prs"), outcome)

    def ended_as(self, status):
        (self.dir / "fake-status").write_text(status)
        self.assert_not_started(self.run_check("--open-prs"), "status " + status)

    def test_a_run_refused_at_once_as_not_rebased_is_not_started_and_is_not_retried(self):
        self.refused_with("adopt-not-rebased")

    def test_a_run_refused_at_once_as_a_dirty_worktree_is_not_started_and_is_not_retried(self):
        self.refused_with("adopt-dirty-worktree")

    def test_a_run_refused_at_once_as_head_moved_is_not_started_and_is_not_retried(self):
        self.refused_with("adopt-head-moved")

    def test_a_run_refused_at_once_as_failed_is_not_started_and_is_not_retried(self):
        self.refused_with("adopt-failed")

    def test_a_run_that_comes_back_completed_is_not_started(self):
        self.ended_as("completed")

    def test_a_run_that_comes_back_failed_is_not_started(self):
        self.ended_as("failed")

    def test_a_run_that_comes_back_cancelled_is_not_started(self):
        self.ended_as("cancelled")

    def test_a_run_that_comes_back_in_error_is_not_started(self):
        self.ended_as("error")

    def test_a_run_that_comes_back_stopped_is_not_started(self):
        self.ended_as("stopped")

    def test_a_run_that_comes_back_skipped_is_not_started(self):
        self.ended_as("skipped")

    def test_a_run_with_no_status_is_not_a_started_run(self):
        (self.dir / "fake-status").write_text("-")
        self.assert_not_started(self.run_check("--open-prs"), "status None")

    def test_the_not_started_message_says_the_script_does_not_retry_and_a_rerun_does_nothing(self):
        (self.dir / "fake-status").write_text("skipped")
        r = self.run_check("--open-prs")
        self.assertIn("does not retry", r.stderr)
        self.assertIn("by hand", r.stderr)
        again = self.run_check("--open-prs")
        self.assertEqual(again.returncode, 4, "a rerun sees the PR as open and does nothing")
        self.assertEqual([c.split()[0] for c in self.fake_calls()].count("t3"), 1)

    def test_a_hand_opened_pr_with_no_saved_state_is_still_done(self):
        # (already covered for the steward order above; this one names the no-state case for the resume rule)
        (self.dir / "gh-prs.json").write_text(json.dumps([{"number": 5, "url": "https://github.com/cartwmic/dotfiles/pull/5", "title": "t3 pin: " + NEW, "headRefName": branch(NEW)}]))
        self.run_check("--open-prs")
        self.assertEqual([c for c in self.fake_calls() if c.startswith("t3 ")], [])

    def test_each_invocation_logs_one_run_id_on_every_row_and_a_closing_row_with_exit_and_duration(self):
        self.run_check("--open-prs")
        self.run_check("--open-prs")  # the second invocation is the refusal: both PRs are open
        rows = [json.loads(line) for line in (self.dir / "state/t3-pin-check/log.jsonl").read_text().splitlines()]
        ids = []
        for row in rows:
            if row["run"] not in ids:
                ids.append(row["run"])
        self.assertEqual(len(ids), 2)
        for run_id in ids:
            mine = [r for r in rows if r["run"] == run_id]
            self.assertEqual(mine[-1]["step"], "end")
            self.assertIn("exit", mine[-1])
            self.assertIsInstance(mine[-1]["duration_ms"], int)
            self.assertEqual([r["step"] for r in mine].count("end"), 1)

    def test_a_failing_issue_opens_no_dotfiles_pr_and_names_the_branch(self):
        (self.dir / "fake-fail-issue-open").write_text("")
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("NOT COMPLETE: filing the issue failed", r.stderr)
        self.assertEqual([c.split()[0] for c in self.fake_calls()], ["issue-open"], "the Plane item was not made")
        self.assertEqual([c for c in self.gh_calls() if c.startswith("pr create")], [])

    def test_a_failing_plane_item_opens_no_dotfiles_pr_and_names_the_issue(self):
        (self.dir / "fake-fail-plane-item").write_text("")
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("NOT COMPLETE: making the Plane item failed", r.stderr)
        self.assertIn("issue #77", r.stderr)
        self.assertEqual([c.split()[0] for c in self.fake_calls()], ["issue-open", "plane-item"], "the Plane helper was called, and nothing after it")
        self.assertEqual([c for c in self.gh_calls() if c.startswith("pr create")], [])

    def test_a_run_that_says_running_but_has_an_end_time_is_not_started(self):
        (self.dir / "fake-status").write_text("running-with-endedAt")
        self.assert_not_started(self.run_check("--open-prs"), "status running, ended at 2026-12-12T20:00:00Z")

    def test_a_record_folder_that_cannot_be_made_is_reported_with_the_open_pr_and_logged(self):
        review = self.dir / "traces/emitted/review"
        review.mkdir(parents=True)
        (review / "dotfiles#100").write_text("a file where the record's folder must go")
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("NOT COMPLETE: writing the agent record failed", r.stderr)
        self.assertIn("https://github.com/cartwmic/dotfiles/pull/100", r.stderr, "the open PR is named")
        self.assertEqual([c.split()[0] for c in self.fake_calls()].count("t3"), 0, "no run was started")
        rows = [json.loads(line) for line in (self.dir / "state/t3-pin-check/log.jsonl").read_text().splitlines()]
        self.assertTrue([r for r in rows if r["step"] == "stopped" or "record" in r["detail"]], "the log has the failure")
        self.assertEqual(rows[-1]["step"], "end")
        self.assertEqual(rows[-1]["exit"], 3, "and the closing row")

    def test_an_origin_branch_of_that_name_that_could_be_fast_forwarded_is_left_alone(self):
        git(self.dotfiles, "push", "-q", "origin", "main:refs/heads/" + branch(NEW))  # the branch exists on origin at main: a plain push would move it forward
        before = self.remote_head()
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("origin already has the branch", r.stderr)
        self.assertEqual(self.remote_head(), before, "the branch did not move")
        self.assertEqual(self.fake_calls(), [], "nothing was filed and no run started")

    def test_only_the_steward_pr_needed_means_no_issue_no_item_no_run(self):
        (self.dir / "gh-prs.json").write_text(json.dumps([{"number": 5, "url": "https://github.com/cartwmic/dotfiles/pull/5",
                                                           "title": "t3 pin: " + NEW, "headRefName": branch(NEW)}]))
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.fake_calls(), [])

    def test_a_dry_run_prints_the_diffs_and_pushes_and_opens_nothing(self):
        r = self.run_check("--open-prs", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("+version = \"%s\"" % NEW, r.stdout)
        self.assertIn("+ t3_version=%s;" % NEW, r.stdout)
        self.assertEqual([c for c in self.gh_calls() if c.startswith("pr create")], [])
        self.assertEqual(FakeGitea.created, [])
        self.assertEqual(self.branches("dotfiles.git"), ["main"])
        self.assertEqual(self.branches("steward.git"), ["main"])

    def record(self, item):
        path = self.dir / "traces/emitted/review" / item / "pr-record.md"
        return path.read_text() if path.exists() else None

    def test_the_bookkeeping_is_in_each_prs_agent_record_and_not_in_its_description(self):
        self.run_check("--open-prs")
        steward_body = FakeGitea.created[0]["body"]
        for body in (steward_body, self.gh_create_body()):
            self.assertIn("SHA256SUMS", body)
            self.assertNotIn("|", body)           # no table
            self.assertNotIn("Decisions:", body)
            self.assertNotIn("#3685", body)
        for item in ("dotfiles#100", "budget-steward#71"):  # the dotfiles PR as gh numbers it, the steward PR as Gitea does
            record = self.record(item)
            self.assertIsNotNone(record, item)
            self.assertEqual(record.count("| pass |") + record.count("| n/a |") + record.count("| fail |"), 16)
            self.assertTrue(record.endswith("\nDecisions: #3685\n"))

    def test_an_existing_record_is_never_overwritten(self):
        existing = self.dir / "traces/emitted/review/dotfiles#100/pr-record.md"
        existing.parent.mkdir(parents=True)
        existing.write_text("kept\n")
        self.run_check("--open-prs")
        self.assertEqual(existing.read_text(), "kept\n")

    def test_a_dry_run_prints_the_record_and_writes_none(self):
        r = self.run_check("--open-prs", "--dry-run")
        self.assertEqual(r.stdout.count("| 16 | Built to last |"), 2)  # one record for the steward PR and one for the dotfiles PR
        self.assertEqual(r.stdout.count("Decisions: #3685"), 2)
        self.assertFalse((self.dir / "traces").exists())

    def test_the_bump_is_never_merged_and_main_does_not_move(self):
        self.run_check("--open-prs")
        self.assertFalse([c for c in self.gh_calls() if c.startswith("pr merge")])
        self.assertEqual(git(self.dir / "dotfiles.git", "log", "--format=%s", "main").split("\n")[0], "init")

    def test_a_dirty_checkout_is_left_alone(self):
        (self.dotfiles / "scratch.txt").write_text("keep me")
        (self.steward / "Dockerfile").write_text("# my local edit\n")
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.dotfiles / "scratch.txt").read_text(), "keep me")
        self.assertEqual((self.steward / "Dockerfile").read_text(), "# my local edit\n")
        self.assertEqual(git(self.steward, "for-each-ref", "--format=%(refname:short)", "refs/heads").split(), ["main"])

    def test_a_failing_gitea_call_leaves_no_dotfiles_pr_behind(self):
        FakeGitea.fail_post = True
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual([c for c in self.gh_calls() if c.startswith("pr create")], [], "the Gitea PR goes first, so its failure leaves no GitHub PR that blocks a rerun")

    def test_a_release_with_no_sha256_line_opens_nothing(self):
        (self.dir / "release" / ("v" + NEW) / "SHA256SUMS").write_text("%s  t3-%s-linux-x64.tar.gz\n" % (NEW_X64, NEW))
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 3)
        self.assertEqual([c for c in self.gh_calls() if c.startswith("pr create")], [])
        self.assertEqual(FakeGitea.created, [])

    def test_a_release_whose_SHA256SUMS_cannot_be_read_opens_nothing(self):
        (self.dir / "release" / ("v" + NEW) / "SHA256SUMS").unlink()
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(FakeGitea.created, [])

    def creates(self):
        return [c for c in self.gh_calls() if c.startswith("pr create")]

    def test_an_open_dotfiles_bump_pr_is_done_and_only_the_steward_one_is_opened(self):
        (self.dir / "gh-prs.json").write_text(json.dumps([{"number": 5, "url": "https://github.com/cartwmic/dotfiles/pull/5",
                                                           "title": "t3 pin: " + NEW, "headRefName": branch(NEW)}]))
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.creates(), [], "dotfiles already has its PR: no second one")
        self.assertEqual(len(FakeGitea.created), 1)
        self.assertIn("dotfiles: PR open https://github.com/cartwmic/dotfiles/pull/5", r.stdout)
        self.assertIn("steward: opened ", r.stdout)

    def test_an_open_steward_bump_pr_is_done_and_only_the_dotfiles_one_is_opened(self):
        FakeGitea.open_prs = [{"html_url": "https://gitea.example.test/cartwmic/budget-steward/pulls/3", "title": "t3 pin: " + NEW,
                               "head": {"ref": branch(NEW)}}]
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.creates()), 1)
        self.assertEqual(FakeGitea.created, [], "steward already has its PR: no second one")
        self.assertIn("steward: PR open https://gitea.example.test/cartwmic/budget-steward/pulls/3", r.stdout)
        self.assertIn("dotfiles: opened ", r.stdout)

    def test_both_already_open_is_the_refusal_and_opens_nothing(self):
        FakeGitea.open_prs = [{"html_url": "https://gitea.example.test/cartwmic/budget-steward/pulls/3", "title": "t3 pin: " + NEW,
                               "head": {"ref": branch(NEW)}}]
        (self.dir / "gh-prs.json").write_text(json.dumps([{"number": 5, "url": "https://github.com/cartwmic/dotfiles/pull/5",
                                                           "title": "t3 pin: " + NEW, "headRefName": branch(NEW)}]))
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("steward: PR open", r.stderr)
        self.assertIn("dotfiles: PR open", r.stderr)
        self.assertEqual(self.creates(), [])
        self.assertEqual(FakeGitea.created, [])

    def test_half_state_gitea_opened_then_github_fails_is_reported_and_a_rerun_changes_nothing(self):
        (self.dir / "gh-fail").write_text("")
        r1 = self.run_check("--open-prs")
        self.assertEqual(r1.returncode, 3, r1.stdout + r1.stderr)
        self.assertEqual(len(FakeGitea.created), 1)
        self.assertIn("steward: opened ", r1.stdout, "what was opened before the failure is still reported")
        self.assertIn("NOT COMPLETE", r1.stderr)
        (self.dir / "gh-fail").unlink()
        calls = self.fake_calls()
        r2 = self.run_check("--open-prs")  # the kept worktree from the first run is still there: the script stops before it files or pushes anything
        self.assertEqual(r2.returncode, 3, r2.stdout + r2.stderr)
        self.assertIn("already exists", r2.stderr)
        self.assertEqual(self.fake_calls(), calls, "no second issue, item or run")
        self.assertEqual(len(FakeGitea.created), 1, "the steward PR is not opened twice")

    def test_half_state_the_other_order_dotfiles_open_steward_missing(self):
        # the dotfiles PR exists (opened by hand, or by an earlier run); the steward one was never made
        (self.dir / "gh-prs.json").write_text(json.dumps([{"number": 5, "url": "https://github.com/cartwmic/dotfiles/pull/5",
                                                           "title": "t3 pin: " + NEW, "headRefName": branch(NEW)}]))
        FakeGitea.fail_post = True
        r1 = self.run_check("--open-prs")
        self.assertEqual(r1.returncode, 3, r1.stdout + r1.stderr)
        FakeGitea.fail_post = False
        r2 = self.run_check("--open-prs")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertIn("dotfiles: PR open", r2.stdout)
        self.assertIn("steward: opened ", r2.stdout)
        r3 = self.run_check("--open-prs")
        self.assertEqual(r3.returncode, 4, r3.stdout + r3.stderr)
        self.assertEqual(len(FakeGitea.created), 1)
        self.assertEqual(self.creates(), [])
        self.assertEqual(len(json.loads((self.dir / "gh-prs.json").read_text())), 1)

    def test_no_duplicates_however_many_times_it_runs(self):
        for _ in range(4):
            self.run_check("--open-prs")
        self.assertEqual(len(self.creates()), 1)
        self.assertEqual(len(FakeGitea.created), 1)

    def test_an_open_pr_for_another_version_does_not_block(self):
        (self.dir / "gh-prs.json").write_text(json.dumps([{"number": 5, "url": "u", "title": "t3 pin: 0.1.9", "headRefName": branch("0.1.9")}]))
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_only_the_repo_that_needs_a_bump_gets_one(self):
        # dotfiles was already bumped by hand (version and the release's sha256s)
        text = (self.dotfiles / ".chezmoidata.toml").read_text()
        text = text.replace('version = "%s"' % OLD, 'version = "%s"' % NEW)
        text = re.sub(r'(?m)^sha256X64 = "[^"]*"', 'sha256X64 = "%s"' % NEW_X64, text)
        text = re.sub(r'(?m)^sha256Arm64 = "[^"]*"', 'sha256Arm64 = "%s"' % NEW_ARM, text)
        (self.dotfiles / ".chezmoidata.toml").write_text(text)
        git(self.dotfiles, "commit", "-qam", "bump")
        git(self.dotfiles, "push", "-q", "origin", "main")
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([c for c in self.gh_calls() if c.startswith("pr create")], [])
        self.assertEqual(len(FakeGitea.created), 1)

    def test_a_pin_at_the_host_version_with_a_wrong_sha_is_corrected(self):
        # steward already says NEW but with different sha256s than the release lists: not a downgrade, the release's sha256s win
        text = (self.steward / "Dockerfile").read_text().replace("t3_version=%s;" % OLD, "t3_version=%s;" % NEW)
        (self.steward / "Dockerfile").write_text(text)
        git(self.steward, "commit", "-qam", "wrong sha")
        git(self.steward, "push", "-q", "origin", "main")
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("t3_sha256=%s;;" % NEW_X64, self.show("steward.git", "Dockerfile", branch(NEW)))


class SameVersionDotfiles(Case):
    """The dotfiles pin already names the host's version but holds hashes that are not the release's; the steward pin is behind."""
    host = NEW
    dotfiles_pin = NEW

    def test_the_owner_texts_say_the_hashes_are_corrected_and_not_that_the_version_moves(self):
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        body = self.gh_create_body()
        self.assertNotIn("from %s to %s" % (NEW, NEW), body)
        self.assertIn("Sets the sha256s", body)
        self.assertIn("the version is already %s" % NEW, body)
        call = [c for c in self.fake_calls() if c.startswith("t3 workflow start")][0]
        intent = json.loads(call.split(" --input ", 1)[1])["ownerIntent"]
        self.assertNotIn("behind", intent)
        self.assertIn("the version does not change", intent)
        issue = (self.dir / "issue-body.md").read_text()
        self.assertNotIn("is %s and the host's T3 is %s" % (NEW, NEW), issue)
        self.assertIn("not the release's", issue)
        dot = tomllib.loads(self.show("dotfiles.git", ".chezmoidata.toml", branch(NEW)))
        self.assertEqual((dot["t3Pin"]["sha256X64"], dot["t3Pin"]["sha256Arm64"]), (NEW_X64, NEW_ARM))
        self.assertEqual(dot["t3PinNext"], dot["t3Pin"], "the second table at this version holds the release's hashes too, as SecondTable requires")


class OpenPrsWhenInStep(Case):
    """Both pins already match the host, so `--open-prs` has nothing to open and returns at the check; the attempt still has to be counted."""
    host = NEW
    dotfiles_pin = NEW
    steward_pin = NEW

    def test_the_run_is_counted_and_says_so(self):
        r = self.run_check("--open-prs")
        rows = [json.loads(line) for line in (self.dir / "state/t3-pin-check/log.jsonl").read_text().splitlines()]
        self.assertEqual([x["detail"] for x in rows if x["detail"].startswith("invoked:")], ["invoked: --open-prs"])
        self.assertIn("in step", " ".join(x["detail"] for x in rows))
        self.assertEqual([x["exit"] for x in rows if x["step"] == "end"], [r.returncode])
        self.assertEqual(self.fake_calls(), [], "nothing was filed")


class WhichPrIsTheBump(Case):
    """An open PR counts as the bump for a version only when its head branch is exactly t3-pin/<that version>. Titles are display."""
    host = "0.1.10"
    STABLE = "0.1.10"
    STABLE_X64, STABLE_ARM = "c" * 63 + "3", "c" * 63 + "4"

    def setUp(self):
        super().setUp()
        self.release(self.STABLE, self.STABLE_X64, self.STABLE_ARM)

    def gh_pr(self, version, number, state="OPEN", title=None):
        return {"number": number, "url": "https://github.com/cartwmic/dotfiles/pull/%d" % number, "state": state,
                "title": title or "t3 pin: " + version, "headRefName": branch(version)}

    def gitea_pr(self, version, number, state="open", title=None):
        return {"html_url": "https://gitea.example.test/cartwmic/budget-steward/pulls/%d" % number, "state": state,
                "title": title or "t3 pin: " + version, "head": {"ref": branch(version)}}

    def seed(self, gh=(), gitea=()):
        (self.dir / "gh-prs.json").write_text(json.dumps(list(gh)))
        FakeGitea.open_prs[:] = list(gitea)

    def assert_both_opened_for(self, version, r):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        creates = [c for c in self.gh_calls() if c.startswith("pr create")]
        self.assertEqual(len(creates), 1, creates)
        self.assertIn("--head " + branch(version) + " ", creates[0])
        self.assertEqual([c["head"] for c in FakeGitea.created], [branch(version)])
        self.assertIn(version, self.show("dotfiles.git", ".chezmoidata.toml", branch(version)))
        self.assertIn("t3_version=%s;" % version, self.show("steward.git", "Dockerfile", branch(version)))

    def test_an_open_nightly_pr_does_not_count_as_the_bump_for_the_stable_release_it_prefixes(self):
        self.seed([self.gh_pr(OLD, 5, title="t3 pin: 0.1.10-nightly.20261117.4900")], [self.gitea_pr(OLD, 3, title="t3 pin: 0.1.10-nightly.20261117.4900")])
        r = self.run_check("--open-prs")
        self.assert_both_opened_for(self.STABLE, r)

    def test_an_open_nightly_pr_in_one_repo_only_does_not_split_the_pins(self):
        self.seed([self.gh_pr(OLD, 5)], [])
        r = self.run_check("--open-prs")
        self.assert_both_opened_for(self.STABLE, r)

    def test_a_pr_for_a_version_that_is_a_prefix_of_the_target_does_not_count(self):
        self.seed([self.gh_pr("0.1.1", 5)], [self.gitea_pr("0.1.1", 3)])
        self.assert_both_opened_for(self.STABLE, self.run_check("--open-prs"))

    def test_a_closed_pr_for_the_target_does_not_count(self):
        self.seed([self.gh_pr(self.STABLE, 5, state="CLOSED")], [self.gitea_pr(self.STABLE, 3, state="closed")])
        self.assert_both_opened_for(self.STABLE, self.run_check("--open-prs"))

    def test_an_open_pr_for_exactly_the_target_does_count(self):
        self.seed([self.gh_pr(self.STABLE, 5)], [self.gitea_pr(self.STABLE, 3)])
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)

    def test_the_title_is_display_only(self):
        # the branch is the target's, the title is something else entirely: it still counts. A matching title on another branch does not.
        self.seed([self.gh_pr(self.STABLE, 5, title="Bump the pods")], [self.gitea_pr(OLD, 3, title="t3 pin: " + self.STABLE)])
        r = self.run_check("--open-prs")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("dotfiles: PR open", r.stdout)
        self.assertIn("steward: opened", r.stdout)


class WhichPrIsTheBumpReverse(WhichPrIsTheBump):
    """The reverse: the target is a nightly and the open PR is for the stable release it is a prerelease of (or an older nightly, or a different version)."""
    host = NEW

    def setUp(self):
        Case.setUp(self)

    def test_an_open_pr_for_the_stable_release_does_not_count_for_a_nightly_target(self):
        self.seed([self.gh_pr("0.1.10", 5)], [self.gitea_pr("0.1.10", 3)])
        self.assert_both_opened_for(NEW, self.run_check("--open-prs"))

    def test_an_open_pr_for_an_older_nightly_does_not_count(self):
        older = "0.1.10-nightly.20261117.490"
        self.seed([self.gh_pr(older, 5)], [self.gitea_pr(older, 3)])
        self.assert_both_opened_for(NEW, self.run_check("--open-prs"))

    def test_an_open_pr_for_an_older_release_does_not_count(self):
        self.seed([self.gh_pr("0.1.9", 5)], [self.gitea_pr("0.1.9", 3)])
        self.assert_both_opened_for(NEW, self.run_check("--open-prs"))

    # the stable-target tests above do not apply to a nightly target
    test_an_open_nightly_pr_does_not_count_as_the_bump_for_the_stable_release_it_prefixes = None
    test_an_open_nightly_pr_in_one_repo_only_does_not_split_the_pins = None
    test_a_pr_for_a_version_that_is_a_prefix_of_the_target_does_not_count = None
    test_a_closed_pr_for_the_target_does_not_count = None
    test_an_open_pr_for_exactly_the_target_does_count = None
    test_the_title_is_display_only = None


class NotRead(Case):
    def test_a_missing_checkout_is_not_read_and_not_drift(self):
        shutil.rmtree(self.steward)
        r = self.run_check()
        self.assertEqual(r.returncode, 3)
        self.assertIn("does not exist", r.stderr)

    def test_a_dockerfile_with_no_pin_line_is_not_read(self):
        (self.steward / "Dockerfile").write_text("FROM scratch\n")
        git(self.steward, "commit", "-qam", "no pin")
        git(self.steward, "push", "-q", "origin", "main")
        r = self.run_check()
        self.assertEqual(r.returncode, 3, r.stdout)


class Notify(Case):
    host = NEW

    def test_drift_is_posted_to_the_coordinator_inbox(self):
        sock = self.dir / "inbox.sock"
        Inbox.events = []
        server = Inbox(str(sock), Inbox.Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        r = self.run_check("--notify", state=self.dir)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(len(Inbox.events), 1)
        event = Inbox.events[0]
        self.assertEqual(event["source"], "t3-pin-drift")
        self.assertIn("behind the host", event["payload"]["text"])
        self.assertRegex(event["external_key"], r"^t3-pin-drift:[0-9a-f]{12}:\d{4}-\d\d-\d\d$")

    def test_with_no_state_folder_named_nothing_is_posted_and_no_default_folder_is_read(self):
        home = self.dir / "fakehome"
        (home / ".local/share/coordinator").mkdir(parents=True)
        env = dict(self.env, HOME=str(home))
        env.pop("COORDINATOR_STATE_DIR", None)
        cli_args = ("--dotfiles-source", str(self.dotfiles), "--steward-repo", str(self.steward), "--notify")
        if os.environ.get("CI_OLD_SUITE") == "1":
            r = subprocess.run(["python3", str(SCRIPT), *cli_args], capture_output=True, text=True, env=env, timeout=120)
        else:
            r = inproc.run(SCRIPT, *cli_args, env=env, timeout=120, isolated=False)
        self.assertEqual(r.returncode, 1, r.stderr)
        said = "not posted: no coordinator inbox is named (set COORDINATOR_STATE_DIR or --coordinator-state)"
        self.assertIn(said, r.stdout)
        self.assertIn(said, (ROOT / "docs/profiles.md").read_text(), "docs/profiles.md must quote the exact line the script prints")

    def test_no_inbox_is_said_and_still_exits_1(self):
        r = self.run_check("--notify")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not posted to the coordinator inbox", r.stdout)

    def test_the_dedupe_key_is_stable_for_the_same_drift_and_day_and_differs_for_another_version(self):
        sock = self.dir / "inbox.sock"
        Inbox.events = []
        server = Inbox(str(sock), Inbox.Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.run_check("--notify", state=self.dir)
        self.run_check("--notify", state=self.dir)
        self.set_host("0.1.11-nightly.20261118.5000")
        self.run_check("--notify", state=self.dir)
        keys = [e["external_key"] for e in Inbox.events]
        self.assertEqual(len(keys), 3)
        self.assertEqual(keys[0], keys[1], "the inbox drops the repeat because the key repeats")
        self.assertNotEqual(keys[0], keys[2])

    def test_a_source_that_cannot_be_read_is_posted_too(self):
        sock = self.dir / "inbox.sock"
        Inbox.events = []
        server = Inbox(str(sock), Inbox.Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        shutil.rmtree(self.steward)
        r = self.run_check("--notify", state=self.dir)
        self.assertEqual(r.returncode, 3)
        self.assertEqual(len(Inbox.events), 1)
        self.assertIn("could not read", Inbox.events[0]["payload"]["text"])

    def test_in_step_posts_nothing(self):
        self.set_host(OLD)
        sock = self.dir / "inbox.sock"
        Inbox.events = []
        server = Inbox(str(sock), Inbox.Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        r = self.run_check("--notify", state=self.dir)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(Inbox.events, [])


class Wiring(unittest.TestCase):
    def test_the_retired_schedules_check_unit_is_gone_and_nothing_else_schedules_the_check(self):
        # The daily schedules-check unit (which ran the check as its ExecStopPost) was retired with the coordinator's schedules check (2026-12-04).
        self.assertFalse((ROOT / "dot_config/systemd/user/schedules-check.service.tmpl").exists())
        self.assertFalse((ROOT / "dot_config/systemd/user/schedules-check.timer").exists())

    def test_no_new_timer_or_recurring_job_was_added(self):
        units = sorted(p.name for p in (ROOT / "dot_config/systemd/user").glob("*pin*"))
        self.assertEqual(units, [])


if __name__ == "__main__":
    unittest.main()
