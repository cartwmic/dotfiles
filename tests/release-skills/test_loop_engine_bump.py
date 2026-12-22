"""Black-box tests for dot_local/user_scripts/executable_loop_engine_bump.py (playbook rule 7c57de5a in one command).

Each test runs the real script against a scratch world: a bare git origin holding a small chezmoi source, a clone of it
as the source checkout, a scratch HOME (chezmoi's destination, config and state) applied from that source, a scripted
gh that serves a release and the PR (create, checks, squash merge into the bare origin), a fake mise that records
installs. chezmoi, git and apply_harness_config.sh (skills mode) are real. Nothing here reaches GitHub, the real chezmoi
source or the real home directory.

    python3 -m unittest discover -s tests/release-skills -v
"""

import atexit
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from test_import_release_skills import FAKE_GH, GOOD_TREE, RESEARCH_BUNDLES, RETIRED_BUNDLES, UNIMPORTED_DOCS, Fixture, importer_text

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
import gitcopy  # noqa: E402
import inproc  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = Path(os.environ.get("LOOP_ENGINE_BUMP_SCRIPT") or ROOT / "dot_local/user_scripts/executable_loop_engine_bump.py")   # a red control: another copy of the script (the one before this change); the tests must fail
_HEADINGS = re.findall(r"(?m)^## (\d+)\. (.+)$", (ROOT / "dot_local/share/agent-harness/design-principles.md").read_text())
LAST_PRINCIPLE = (int(_HEADINGS[-1][0]), _HEADINGS[-1][1])
README = ROOT / "dot_local/share/agent-harness/README.md.tmpl"
SKILLS_SRC = "dot_local/share/agent-harness/canonical/skills"
SKILLS_DEST = ".local/share/agent-harness/canonical/skills"
TOOLS = ("loop-engine", "lean-change", "policy-document", "bookends-check")
HEADER_TOOL = "scripts/gh-wrapper-lib/gh_agent_header.py"
HEADER_FILES = (HEADER_TOOL, "scripts/gh-wrapper-lib/gh_policy.py", "scripts/gh-wrapper-lib/gh_layers.py")      # and what it imports

PR_GH = r'''import subprocess
state.setdefault("calls", []).append(args)
def save():
    json.dump(state, open(os.environ["FAKE_GH_STATE"], "w"))
save()
with open(os.environ["FAKE_CALL_LOG"], "a") as call_log:  # one ordered log shared with the scripted gates
    call_log.write(" ".join(["gh"] + args) + "\n")
with open(os.environ["FAKE_GH_ENV_LOG"], "a") as env_log:  # what each gh call's environment said: the urgency test reads it
    env_log.write(json.dumps({"args": args, "urgent": os.environ.get("GH_URGENT"), "caller": os.environ.get("GH_CALLER")}) + "\n")
if args == ["api", "user", "--jq", ".login"]:
    print("octo-login")
    sys.exit(0)
if args[0] in ("issue", "label"):
    issues = state.setdefault("issues", [])
    if args[1] != "list" and args[0] == "issue" and state.get("issue_writes_fail"):
        print("HTTP 403: Resource not accessible by integration", file=sys.stderr)
        sys.exit(1)
    def opt(name):
        return args[args.index(name) + 1]
    if args[0] == "label":
        sys.exit(0)
    if args[1] == "list":
        out([{k: i[k] for k in ("number", "title", "body")} for i in issues if i["state"] == "OPEN" and opt("--label") in i["labels"]])
    if args[1] == "create":
        issues.append({"number": 900 + len(issues), "state": "OPEN", "labels": [opt("--label")], "title": opt("--title"), "body": opt("--body")})
        save()
        print("https://example.test/issues/%d" % issues[-1]["number"])
        sys.exit(0)
    issue = [i for i in issues if i["number"] == int(args[2])][0]
    if args[1] == "edit":
        issue.update(title=opt("--title"), body=opt("--body"))
    if args[1] == "close":
        issue.update(state="CLOSED", closed_with=opt("--comment"))
    save()
    sys.exit(0)
if args[0] == "pr":
    prs = state.setdefault("prs", [])
    def opt(name):
        return args[args.index(name) + 1]
    def git(*a):
        return subprocess.run(["git", "--git-dir", state["origin"], *a], check=True, capture_output=True, text=True).stdout.strip()
    if args[1] == "list":
        out([dict({k: p[k] for k in ("number", "state", "url", "mergeCommit")},
                  headRefOid=git("rev-parse", "refs/heads/%s" % p["head"])) for p in prs if p["head"] == opt("--head")])
    if args[1] == "create":
        n = 100 + len(prs)
        prs.append({"number": n, "state": "OPEN", "url": "https://example.test/pull/%d" % n, "head": opt("--head"),
                    "title": opt("--title"), "body": opt("--body"), "mergeCommit": None})
        save()
        print("https://example.test/pull/%d" % n)
        sys.exit(0)
    pr = [p for p in prs if p["number"] == int(args[2])][0]
    if args[1] == "checks":
        if state.get("no_checks"):  # as real gh on a PR that has no check: nothing on stdout, a line on stderr, exit 1
            print("no checks reported on the 'loop-engine' branch", file=sys.stderr)
            sys.exit(1)
        if state.get("move_head_after_checks"):  # someone pushes to the PR branch while the checks run
            tree = git("rev-parse", "refs/heads/%s^{tree}" % pr["head"])
            old = git("rev-parse", "refs/heads/%s" % pr["head"])
            git("update-ref", "refs/heads/%s" % pr["head"], git("commit-tree", tree, "-p", old, "-m", "pushed after the checks"))
            state["move_head_after_checks"] = False
        rounds = state["checks"]
        current = rounds.pop(0) if len(rounds) > 1 else rounds[0]
        save()
        out(current)
    if args[1] == "merge":
        if "--match-head-commit" in args:  # as real gh: refuse unless the branch is still that commit
            if args[args.index("--match-head-commit") + 1] != git("rev-parse", "refs/heads/%s" % pr["head"]):
                print("Head branch was modified. Review the latest version and try again.", file=sys.stderr)
                sys.exit(1)
        tree = git("rev-parse", "refs/heads/%s^{tree}" % pr["head"])
        sha = git("commit-tree", tree, "-p", "refs/heads/main", "-m", "%s (#%d)" % (pr["title"], pr["number"]))
        git("update-ref", "refs/heads/main", sha)
        pr.update(state="MERGED", mergeCommit={"oid": sha}, merge_args=args)   # the tests read what the merge was asked to do
        save()
        sys.exit(0)
    if args[1] == "view":
        out({k: pr[k] for k in ("number", "state", "url", "mergeCommit")})
'''
FAKE_GH_WITH_PRS = FAKE_GH.replace('if args[:2] == ["release", "view"]:', PR_GH + 'if args[:2] == ["release", "view"]:')

FAKE_MISE = r'''#!/usr/bin/env python3
import json, os, sys, tomllib
path = os.environ["FAKE_MISE_STATE"]
state = json.load(open(path)) if os.path.exists(path) else {"calls": [], "installed": {}}
args = sys.argv[1:]
state["calls"].append(args)
# As real mise: the global config is config.toml plus every conf.d/*.toml, whichever exist (the pod has only conf.d/container.toml).
config = {}
for name in ("config.toml", "conf.d/00-personal.toml", "conf.d/container.toml"):
    file = os.path.join(os.environ["HOME"], ".config/mise", name)
    if os.path.exists(file):
        with open(file, "rb") as stream:
            config.update(tomllib.load(stream))
def configured(tool):
    return config.get("tools", {}).get(tool, {}).get("version")
if args[0] == "install":
    for tool in args[1:]:
        state["installed"].setdefault(tool, []).append(configured(tool))
elif args[0] == "current":  # as real mise: the configured version, installed or not
    print(configured(args[1]) or "")
elif args[:3] == ["ls", "--installed", "--json"]:  # as real mise: installed versions only; active = the configured one
    print(json.dumps({tool: [{"version": v, "installed": True, "active": v == configured(tool)} for v in sorted(set(vs))]
                      for tool, vs in state["installed"].items() if vs}))
else:
    sys.exit(1)
json.dump(state, open(path, "w"))
'''

FAKE_GATE = r'''#!/bin/sh
# A scripted merge gate: logs its call to FAKE_CALL_LOG, and refuses when FAKE_GATE_REFUSE names it.
echo "$(basename "$0") $*" >> "$FAKE_CALL_LOG"
# `ci-main-status --tip dotfiles --contains SHA`, as dotfiles-apply asks it: green, on the tip of the fake origin's main (the merge commit, once there is one).
if [ "$(basename "$0")" = ci-main-status ] && [ "$3" = "--contains" ] && [ -z "${FAKE_GATE_REFUSE:-}" ]; then
  tip=$(git --git-dir "$FAKE_ORIGIN" rev-parse refs/heads/main)
  echo "dotfiles: GREEN  run 1 passed on $(echo "$tip" | cut -c1-7), which contains $(echo "$4" | cut -c1-7); commit $tip"
  exit 0
fi
if [ "${FAKE_GATE_REFUSE:-}" = "$(basename "$0")" ]; then
    echo "$(basename "$0"): RED on stdout"
    [ -z "${FAKE_GATE_SAY:-}" ] || echo "$FAKE_GATE_SAY"
    echo "refused by the fake $(basename "$0")" >&2
    exit 1
fi
[ "$(basename "$0")" != ci-main-status ] || [ -z "${FAKE_GATE_OUT:-}" ] || printf '%s\n' "$FAKE_GATE_OUT"   # what a passing gate prints on stdout
'''


# kgate, as the bump tools call it: the same scripted gate, and it also records the HEAD and the number of changed files of the worktree it runs in (FAKE_CALL_LOG.cwd).
FAKE_KGATE = FAKE_GATE.replace('echo "$(basename "$0") $*" >> "$FAKE_CALL_LOG"\n', 'echo "$(basename "$0") $*" >> "$FAKE_CALL_LOG"\necho "$(git rev-parse HEAD) $(git status --porcelain | wc -l | tr -d " ")" >> "${FAKE_CALL_LOG}.cwd"\n', 1)

FAKE_SETTINGS_CHECK = r'''#!/bin/sh
echo "repo-settings-check $*" >> "$FAKE_CALL_LOG"
printf '%s' "${FAKE_SETTINGS_OUT:-}"
exit "${FAKE_SETTINGS_EXIT:-0}"
'''

# A scripted `pr-record path [OWNER/]REPO#N`: logs its call and prints the record path under a scratch traces dir, so a test never writes the real agent-traces.
FAKE_PR_RECORD = r'''#!/bin/sh
echo "pr-record $*" >> "$FAKE_CALL_LOG"
[ "$1" = path ] || exit 2
echo "$FAKE_TRACES_DIR/emitted/review/${2#*/}/pr-record.md"
'''


def pins(version):
    return '[tools]\ngh = "latest"\n' + "".join('%s = { version = "%s", matching_regex = "^x-", rename_exe = "%s" }\n' % (t, version, t) for t in TOOLS)


def _load_body_check():
    spec = importlib.util.spec_from_file_location("bump_pr_body", ROOT / "tests/support/bump_pr_body.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


body_problems = _load_body_check().problems  # the check shared with tests/release-pins (agent_kit_bump.py)


def assert_clean_body(test, body, *scratch):
    test.assertEqual(body_problems(body, *scratch), [], "the PR body carries script bookkeeping")


def tree_digest(path):
    """Paths, modes, link targets and contents under `path` (a file or a folder)."""
    h = hashlib.sha256()
    for p in [path] + (sorted(path.rglob("*")) if path.is_dir() and not path.is_symlink() else []):
        st = p.lstat()
        h.update(("%s %o\0" % (p.relative_to(path.parent), st.st_mode)).encode())
        h.update(os.readlink(p).encode() if p.is_symlink() else p.read_bytes() if p.is_file() else b"")
    return h.hexdigest()


def copy_entry(src, dst):
    """A file, link or folder copied as it is (links stay links, modes and times kept)."""
    if src.is_dir() and not src.is_symlink():
        gitcopy.copytree(src, dst)
    else:
        shutil.copy2(src, dst, follow_symlinks=False)


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("git"), "needs chezmoi and git")
class BumpTests(Fixture):
    # Built worlds, one per distinct set of inputs (world_key), restored for each later test that asks for the same one. Every test of a
    # process gets the same folder path (_root/t), so the absolute paths a world holds (git remotes, chezmoi's config and state) stay true.
    _root = None
    _worlds = {}

    def make_dir(self):
        if BumpTests._root is None or BumpTests._root[0] != os.getpid():   # a forked child makes its own
            root = Path(tempfile.mkdtemp(prefix="bump-worlds-"))
            atexit.register(shutil.rmtree, root, True)
            BumpTests._root, BumpTests._worlds = (os.getpid(), root), {}
        d = BumpTests._root[1] / "t"
        d.mkdir()
        self.addCleanup(shutil.rmtree, d)
        return d

    def setUp(self):
        super().setUp()  # the scripted release v1.0.0 (GOOD_TREE) and a fake gh
        (self.bin / "gh").write_text(FAKE_GH_WITH_PRS)
        (self.bin / "mise").write_text(FAKE_MISE)
        (self.bin / "mise").chmod(0o755)
        for gate, text in (("ci-main-status", FAKE_GATE), ("pr-body-check", FAKE_GATE), ("kgate", FAKE_KGATE)):
            (self.bin / gate).write_text(text)
            (self.bin / gate).chmod(0o755)
        for name in ("dotfiles-apply", "dotfiles-update"):  # the real commands: the bump tools apply through them
            (self.bin / name).write_text('#!/bin/sh\nexec python3 "%s" "$@"\n' % (ROOT / "dot_local/bin" / ("executable_" + name)))  # git keeps dotfiles-update at mode 644: run it by its interpreter
            (self.bin / name).chmod(0o755)
        (self.bin / "pr-record").write_text(FAKE_PR_RECORD)
        (self.bin / "pr-record").chmod(0o755)
        (self.bin / "repo-settings-check").write_text(FAKE_SETTINGS_CHECK)
        (self.bin / "repo-settings-check").chmod(0o755)
        self.settings_out, self.settings_exit = "", 0
        self.refuse = ""  # the name of a gate the next run should refuse
        self.home = self.dir / "scratch-home"
        self.origin = self.dir / "origin.git"
        self.checkout = self.dir / "checkout"
        self.state["origin"] = str(self.origin)
        self.state["checks"] = [[{"name": "tests", "bucket": "pass"}]]
        self.save()
        self.git_env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@example.test", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        self.seed = {
            "dot_config/mise/config.toml": pins("0.9.0"),
            SKILLS_SRC + "/using-foo-provider/SKILL.md": "foo skill v0\n",
            SKILLS_SRC + "/my-own-skill/SKILL.md": "mine\n",
            "dot_unrelated": "unrelated v1\n",
            # As the real source: container mode leaves config.toml out and renders the same pins into conf.d/container.toml; otherwise the reverse.
            ".chezmoiignore": '{{ if dig "container" "enabled" false . }}\n.config/mise/config.toml\n{{ else }}\n.config/mise/conf.d/container.toml\n{{ end }}\n',
            "dot_config/mise/conf.d/container.toml.tmpl": '# Generated by chezmoi from dot_config/mise/config.toml\n{{ include "dot_config/mise/config.toml" }}',
        }

    def save(self):
        self.state_path.write_text(json.dumps(self.state))

    def load(self):
        self.state = json.loads(self.state_path.read_text())
        return self.state

    def env(self):
        return {"PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.home / ".config"), "XDG_CACHE_HOME": str(self.home / ".cache"),
                "XDG_STATE_HOME": str(self.home / ".local/state"), "FAKE_GH_STATE": str(self.state_path),
                "FAKE_MISE_STATE": str(self.dir / "mise.json"), "LOOP_ENGINE_BUMP_POLL_SECONDS": "0",
                "FAKE_CALL_LOG": str(self.dir / "calls.log"), "FAKE_GH_ENV_LOG": str(self.dir / "gh-env.jsonl"),
                "FAKE_ORIGIN": str(self.origin), "FAKE_GATE_REFUSE": self.refuse, "FAKE_SETTINGS_OUT": self.settings_out, "FAKE_SETTINGS_EXIT": str(self.settings_exit), "FAKE_TRACES_DIR": str(self.dir / "traces"), "TMPDIR": str(self.dir), **self.git_env,
                # Where this machine keeps compiled Python (a read-only stdlib has none): without it each of the ~1000 Python processes a run starts
                # compiles json, re and subprocess again.
                **{k: os.environ[k] for k in ("PYTHONPYCACHEPREFIX",) if k in os.environ}}

    def sh(self, *cmd, cwd=None):
        result = subprocess.run([str(c) for c in cmd], cwd=cwd, env=self.env(), capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, "%s: %s%s" % (cmd, result.stdout, result.stderr))
        return result.stdout

    def world_key(self, profile, extra, container, unrelated_pending, real_importer=False):
        """Everything a world is built from: the arguments, the seed, the fakes on PATH, the copied tools, the git identity and the gate settings."""
        tools = [(ROOT / n).read_bytes() for n in ("dot_local/user_scripts/executable_import_release_skills.py", "dot_local/user_scripts/executable_apply_harness_config.sh", *HEADER_FILES)]
        return json.dumps([profile, extra, container, unrelated_pending, real_importer, self.seed, self.git_env, self.refuse, self.settings_out, self.settings_exit,
                           tree_digest(self.bin), hashlib.sha256(b"\0".join(tools)).hexdigest()], sort_keys=True)

    def world(self, profile="personal", extra=None, container=False, unrelated_pending=False, real_importer=False):
        """Origin with the seed plus one later unrelated commit; HOME applied from the seed commit. `container` makes it the agent host pod. That later
        commit is already on this machine (dotfiles-apply stops at anything pending that the PR did not make), unless `unrelated_pending`.
        Built once per set of inputs in this process and restored, byte for byte at the same paths, for the next test that asks for the same."""
        key = self.world_key(profile, extra, container, unrelated_pending, real_importer)
        saved = BumpTests._worlds.get(key)
        if saved is not None:
            for name in sorted(os.listdir(saved)):
                copy_entry(saved / name, self.dir / name)
        else:
            state = lambda: {k: v for k, v in json.loads(self.state_path.read_text()).items() if k != "calls"}
            before, state_before = {n: tree_digest(self.dir / n) for n in os.listdir(self.dir) if n != "state.json"}, state()
            self.build_world(profile, extra, container, unrelated_pending, real_importer)
            made = sorted(set(os.listdir(self.dir)) - set(before) - {"state.json"})
            if state() == state_before and all(tree_digest(self.dir / n) == d for n, d in before.items()):   # only new folders and files: keep them
                saved = Path(tempfile.mkdtemp(prefix="world-", dir=BumpTests._root[1]))
                for name in made:
                    copy_entry(self.dir / name, saved / name)
                BumpTests._worlds[key] = saved
        self.load()
        self.state.pop("calls", None)
        self.save()

    def build_world(self, profile, extra, container, unrelated_pending, real_importer=False):
        self.sh("git", "init", "-q", "--bare", "-b", "main", self.origin)
        self.sh("git", "clone", "-q", self.origin, self.checkout)
        for path, text in {**self.seed, **(extra or {})}.items():
            (self.checkout / path).parent.mkdir(parents=True, exist_ok=True)
            (self.checkout / path).write_text(text)
        tools = self.checkout / "dot_local/user_scripts"
        tools.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "dot_local/user_scripts/executable_apply_harness_config.sh", tools / "executable_apply_harness_config.sh")
        (self.checkout / HEADER_TOOL).parent.mkdir(parents=True, exist_ok=True)
        for name in HEADER_FILES:
            shutil.copy(ROOT / name, self.checkout / name)
        # The made-up bundles of GOOD_TREE are imported by a copy of the importer that switches them on; the real one imports none (real_importer).
        (tools / "executable_import_release_skills.py").write_text((ROOT / "dot_local/user_scripts/executable_import_release_skills.py").read_text() if real_importer else importer_text())
        self.sh("git", "-C", self.checkout, "add", "-A")
        self.sh("git", "-C", self.checkout, "commit", "-q", "-m", "seed")
        self.sh("git", "-C", self.checkout, "push", "-q", "origin", "main")
        config = self.home / ".config/chezmoi/chezmoi.yaml"
        config.parent.mkdir(parents=True)
        config.write_text("sourceDir: %s\ndata:\n  profile: %s\n%s" % (self.checkout, profile, "  container:\n    enabled: true\n" if container else ""))
        self.sh("chezmoi", "--source", self.checkout, "--no-tty", "apply")
        self.sh("sh", self.checkout / "dot_local/user_scripts/executable_apply_harness_config.sh", "skills")
        # Harness settings the bump must leave alone (a full harness apply would rewrite them).
        (self.home / ".codex").mkdir(exist_ok=True)
        (self.home / ".codex/config.toml").write_text("# local edit\n")
        self.sh("mise", "install", *TOOLS)
        # Someone else's later change on main, not applied here: the bump must not apply it.
        other = self.dir / "other"
        self.sh("git", "clone", "-q", self.origin, other)
        (other / "dot_unrelated").write_text("unrelated v2\n")
        self.sh("git", "-C", other, "commit", "-q", "-am", "unrelated")
        self.sh("git", "-C", other, "push", "-q", "origin", "main")
        if not unrelated_pending:
            (self.home / ".unrelated").write_text("unrelated v2\n")

    def hook(self):
        """Add a side-effecting read-source-state hook to the scratch chezmoi config; return the file it would make."""
        marker = self.dir / "hook-ran"
        config = self.home / ".config/chezmoi/chezmoi.yaml"
        config.write_text(config.read_text() + "hooks:\n  read-source-state:\n    pre:\n      command: touch\n"
                          "      args: [%s]\n" % json.dumps(str(marker)))
        return marker

    def bump(self, tag="v1.0.0"):
        return inproc.run(SCRIPT, tag, "--source", self.checkout, env=self.env())  # a real start the first time, in process after (tests/support/inproc.py)

    def record(self, item):
        path = self.dir / "traces/emitted/review" / item / "pr-record.md"
        return path.read_text(encoding="utf-8") if path.exists() else None

    def live(self, path):
        target = self.home / path
        return target.read_text() if target.is_file() else None

    def gh_calls(self, verb):
        return [c for c in self.load().get("calls", []) if c[:2] == ["pr", verb]]

    def mise_installs(self):
        return [c for c in json.loads((self.dir / "mise.json").read_text())["calls"] if c[0] == "install"]

    def log_lines(self):
        path = self.home / ".local/state/loop-engine-bump/log.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_nothing_applied(self):
        self.assertEqual(self.live(".config/mise/config.toml"), self.seed["dot_config/mise/config.toml"])
        self.assertEqual(self.live(SKILLS_DEST + "/using-foo-provider/SKILL.md"), "foo skill v0\n")
        self.assertIsNone(self.live(SKILLS_DEST + "/using-loop-engine/SKILL.md"))
        self.assertEqual(len(self.mise_installs()), 1)  # the setup's own install only

    def assert_stopped(self, result, step, text):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("stopped at step %s:" % step, result.stderr)
        self.assertIn(text, result.stderr)
        self.assertEqual(self.log_lines()[-1]["step"], step)
        self.assertEqual(self.log_lines()[-1]["outcome"], "stopped")

    # the fixture ---------------------------------------------------------------------------------

    def test_a_world_is_reused_only_for_the_same_inputs_and_restored_as_built(self):
        """world() reuses a world built by an earlier test only when every input is the same: a change to any argument, the seed, a fake on
        PATH or a gate setting gets a world of its own. A restored world is the built one, file for file."""
        args = ("personal", None, False, False)
        base = self.world_key(*args)
        changed = [self.world_key("axon-work-computer", *args[1:]), self.world_key(args[0], {"dot_x": "x\n"}, *args[2:]),
                   self.world_key(*args[:2], True, False), self.world_key(*args[:3], True)]
        for change in (lambda: self.seed.update({"dot_unrelated": "other\n"}), lambda: (self.bin / "mise").write_text(FAKE_MISE + "\n"),
                       lambda: setattr(self, "refuse", "kgate"), lambda: setattr(self, "settings_exit", 1)):
            keep = (dict(self.seed), (self.bin / "mise").read_text(), self.refuse, self.settings_exit)
            change()
            changed.append(self.world_key(*args))
            self.seed, self.refuse, self.settings_exit = keep[0], keep[2], keep[3]
            (self.bin / "mise").write_text(keep[1])
        self.assertEqual(self.world_key(*args), base)
        self.assertEqual(len(set(changed + [base])), len(changed) + 1, changed)
        self.world()
        saved = BumpTests._worlds[base]
        names = sorted(os.listdir(saved))
        self.assertTrue({"checkout", "origin.git", "other", "scratch-home", "mise.json"} <= set(names), names)
        self.assertEqual({n: tree_digest(saved / n) for n in names}, {n: tree_digest(self.dir / n) for n in names})

    # d1 -------------------------------------------------------------------------------------------

    @pruned
    def test_every_gh_call_of_a_bump_is_urgent_and_names_the_script(self):
        # Reads too (pr list, pr checks, pr view, release view), not only the merge: the gh budget guard never refuses a
        # GH_URGENT=1 call, and GH_CALLER names the script in the gh wrapper's log.
        self.world()
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = [json.loads(line) for line in (self.dir / "gh-env.jsonl").read_text().splitlines()]
        verbs = {tuple(c["args"][:2]) for c in calls}
        for verb in (("pr", "list"), ("pr", "checks"), ("pr", "create"), ("pr", "view"), ("pr", "merge")):
            self.assertIn(verb, verbs)
        self.assertEqual({(c["urgent"], c["caller"]) for c in calls}, {("1", "loop_engine_bump")})

    def test_d1_happy_path_one_pr_one_merge_only_the_pr_targets_applied(self):
        self.world()
        marker = self.hook()
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(marker.exists(), "a configured chezmoi hook ran")
        self.assertEqual(len(self.gh_calls("create")), 1)
        self.assertEqual(len(self.gh_calls("merge")), 1)
        pr = self.load()["prs"][0]
        self.assertEqual(pr["head"], "loop-engine-v1.0.0")
        self.assertIn("Both profiles get the pins;", pr["body"])
        # The description holds none of the bookkeeping; the agent record, at the path `pr-record path dotfiles#100` gave, holds all of it.
        self.assertNotIn("| %d | %s |" % LAST_PRINCIPLE, pr["body"])
        self.assertNotIn("Decisions:", pr["body"])
        assert_clean_body(self, pr["body"], str(self.dir))
        self.assertNotIn("applied to ", pr["body"])  # the import tool's scratch-dir line is not carried into the description
        record = self.record("dotfiles#100")
        self.assertIn("| %d | %s |" % LAST_PRINCIPLE, record)  # the principles table pr-body-check reads (rule ecd63156)
        self.assertTrue(record.endswith("\nDecisions: none material\n"))  # rule ccc6c94b
        sha = pr["mergeCommit"]["oid"]
        changed = self.sh("git", "--git-dir", self.origin, "diff", "--name-only", sha + "^", sha).split()
        self.assertIn("dot_config/mise/config.toml", changed)
        self.assertTrue(all(p == "dot_config/mise/config.toml" or p.startswith(SKILLS_SRC + "/") for p in changed), changed)
        # Only the PR's targets were applied: pins, the imported skills; not main's unrelated later change.
        self.assertEqual(self.live(".config/mise/config.toml"), pins("1.0.0"))
        self.assertEqual(self.live(SKILLS_DEST + "/using-foo-provider/SKILL.md"), "foo skill v1\n")
        for skipped in ("using-loop-engine/references/PRD.md", "using-research-provider/SKILL.md", "using-generate-prd/SKILL.md"):
            self.assertIsNone(self.live(SKILLS_DEST + "/" + skipped), skipped)  # the tag ships them; dotfiles does not import them
        self.assertEqual(self.live(SKILLS_DEST + "/my-own-skill/SKILL.md"), "mine\n")
        self.assertEqual(self.live(".unrelated"), "unrelated v2\n")
        for harness in (".claude/skills", ".codex/skills", ".pi/agent/skills", ".agents/skills"):
            self.assertTrue((self.home / harness / "using-other").is_symlink(), harness)
        self.assertEqual(self.live(".codex/config.toml"), "# local edit\n")
        self.assertFalse((self.home / ".pi/agent/mcp.json").exists())
        self.assertFalse((self.home / ".local/share/agent-harness/generated").exists())
        self.assertEqual(self.mise_installs()[-1], ["install", *TOOLS])
        self.assertIn("PR #100 https://example.test/pull/100", result.stdout)
        self.assertIn("merge " + sha, result.stdout)
        self.assertIn("installed: loop-engine 1.0.0, lean-change 1.0.0, policy-document 1.0.0, bookends-check 1.0.0", result.stdout)
        self.assertIn("+foo skill v1", result.stdout)  # the diff it checked
        lines = self.log_lines()
        self.assertEqual(len({line["id"] for line in lines}), 1)
        self.assertEqual([line["step"] for line in lines],
                         ["profile", "settings", "pr", "import", "publish", "checks", "gates", "receipt", "merge", "drift", "apply",
                          "install", "verify"])
        self.assertTrue(all(line["outcome"] == "ok" and line["utc"].endswith("Z") for line in lines))
        self.assertEqual(len(self.sh("git", "-C", self.checkout, "worktree", "list").splitlines()), 1)

        # A rerun finds the merged PR and opens nothing new.
        again = self.bump()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("resuming PR #100 (MERGED)", again.stdout)
        self.assertEqual(len(self.gh_calls("create")), 1)
        self.assertEqual(len(self.gh_calls("merge")), 1)
        self.assertEqual(self.live(".unrelated"), "unrelated v2\n")

    def test_a_tag_that_ships_only_skipped_bundles_bumps_the_four_pins_and_nothing_else(self):
        """Since 2026-12-05 every bundle a Loop Engine tag ships is skipped, so the import reports 0 bundles: the bump must still reach the merge, drift and verify."""
        self.release("v1.0.0", {**RETIRED_BUNDLES, **RESEARCH_BUNDLES, **UNIMPORTED_DOCS})
        self.world(real_importer=True)
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        pr = self.load()["prs"][0]
        self.assertEqual(pr["title"], "feat(loop-engine): bump pins to 1.0.0")
        self.assertIn("0 bundles, 0 files", pr["body"])
        sha = pr["mergeCommit"]["oid"]
        changed = self.sh("git", "--git-dir", self.origin, "diff", "--name-only", sha + "^", sha).split()
        self.assertEqual(changed, ["dot_config/mise/config.toml"])  # the pins, no skill file
        self.assertEqual(self.live(".config/mise/config.toml"), pins("1.0.0"))
        self.assertEqual(self.live(SKILLS_DEST + "/using-foo-provider/SKILL.md"), "foo skill v0\n")  # a bundle the tag does not ship is left alone
        for retired in ("using-loop-engine", "coordinating-loop-engine", "using-lean-change-provider", "using-policy-document-provider"):
            self.assertIsNone(self.live(SKILLS_DEST + "/" + retired + "/SKILL.md"), retired)
        self.assertEqual(self.mise_installs()[-1], ["install", *TOOLS])
        self.assertIn("installed: loop-engine 1.0.0, lean-change 1.0.0, policy-document 1.0.0, bookends-check 1.0.0", result.stdout)
        lines = self.log_lines()
        self.assertEqual([line["step"] for line in lines],
                         ["profile", "settings", "pr", "import", "publish", "checks", "gates", "receipt", "merge", "drift", "apply", "install", "verify"])
        self.assertTrue(all(line["outcome"] == "ok" for line in lines))

    POD_PIN = "# Generated by chezmoi from dot_config/mise/config.toml\n"

    @pruned
    def test_d1_a_normal_machine_gets_the_pins_in_config_toml_and_has_no_container_file(self):
        self.world()
        self.assertFalse((self.home / ".config/mise/conf.d/container.toml").exists())
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.live(".config/mise/config.toml"), pins("1.0.0"))
        self.assertIsNone(self.live(".config/mise/conf.d/container.toml"))
        self.assertIn("installed: loop-engine 1.0.0", result.stdout)

    def test_a_desktop_pin_bump_updates_only_the_managed_personal_config(self):
        template = "dot_config/mise/conf.d/00-personal.toml.tmpl"
        self.seed[template] = (ROOT / template).read_text()
        self.seed[".chezmoiignore"] += ".config/mise/config.toml\n"
        self.world()
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(tomllib.loads(self.live(".config/mise/conf.d/00-personal.toml")), tomllib.loads(pins("1.0.0")))
        self.assertIsNone(self.live(".config/mise/config.toml"))
        self.assertIsNone(self.live(".config/mise/conf.d/container.toml"))

    def test_d1_the_agent_host_pod_gets_the_pins_in_the_container_file_it_manages(self):
        """dotfiles#723: on the pod chezmoi does not manage ~/.config/mise/config.toml; the drift step stopped on 'not managed'."""
        self.world(container=True)
        container = ".config/mise/conf.d/container.toml"
        self.assertIsNone(self.live(".config/mise/config.toml"))
        self.assertEqual(self.live(container), self.POD_PIN + pins("0.9.0"))
        marker = self.hook()
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(marker.exists(), "a configured chezmoi hook ran")
        self.assertEqual(self.live(container), self.POD_PIN + pins("1.0.0"))
        self.assertIsNone(self.live(".config/mise/config.toml"))  # still not created
        self.assertEqual(self.live(SKILLS_DEST + "/using-foo-provider/SKILL.md"), "foo skill v1\n")
        self.assertEqual(self.live(".unrelated"), "unrelated v2\n")  # main's later unrelated change is not applied
        self.assertEqual(self.mise_installs()[-1], ["install", *TOOLS])
        self.assertIn("installed: loop-engine 1.0.0, lean-change 1.0.0, policy-document 1.0.0, bookends-check 1.0.0", result.stdout)
        self.assertEqual([line["step"] for line in self.log_lines()],
                         ["profile", "settings", "pr", "import", "publish", "checks", "gates", "receipt", "merge", "drift", "apply", "install", "verify"])
        self.assertIn(str(self.home / container), self.log_lines()[-3]["detail"])  # the apply step's targets

    def test_d2_a_live_edit_to_the_pods_container_file_stops_before_apply(self):
        self.world(container=True)
        container = self.home / ".config/mise/conf.d/container.toml"
        container.write_text(container.read_text() + "# local\n")
        result = self.bump()
        self.assert_stopped(result, "drift", "neither the pre-PR nor the PR content: %s" % container)
        self.assertTrue(container.read_text().endswith("# local\n"))
        self.assertEqual(self.live(SKILLS_DEST + "/using-foo-provider/SKILL.md"), "foo skill v0\n")

    @pruned
    def test_d2_a_pod_rerun_after_the_apply_passes_the_drift_step_and_changes_nothing(self):
        """The live container file is the PR's rendered content, so a rerun's drift step accepts it."""
        self.world(container=True)
        self.assertEqual(self.bump().returncode, 0)
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("pr: resuming PR #100 (MERGED)", result.stdout)
        self.assertEqual(self.live(".config/mise/conf.d/container.toml"), self.POD_PIN + pins("1.0.0"))
        self.assertEqual(len(self.gh_calls("merge")), 1)

    # The pod's run_onchange scripts embed a hash of the mise pins, so a bump leaves them pending. 05 is the one the bump runs through chezmoi;
    # 06 stands for any other script and must stay untouched. Both write a line to a runs file in the scratch HOME each time they run.
    SCRIPT_RUNS = "$HOME/script-runs"
    SCRIPT_05 = ('#!/bin/sh\n# {{ include "dot_config/mise/config.toml" | sha256sum }}\necho 05 >> "%s"\n'
                 '[ ! -e "$HOME/container-tools.fail" ] || { echo "mise tools are still missing" >&2; exit 1; }\n' % SCRIPT_RUNS)
    SCRIPT_06 = '#!/bin/sh\n# {{ include "dot_config/mise/config.toml" | sha256sum }}\necho 06 >> "%s"\n' % SCRIPT_RUNS
    SCRIPTS = {"run_onchange_after_05_container_tools.sh.tmpl": SCRIPT_05, "run_onchange_after_06_other.sh.tmpl": SCRIPT_06,
               # As the real .chezmoiignore: 05 is a container-mode script, so every other machine leaves it out.
               ".chezmoiignore": '{{ if dig "container" "enabled" false . }}\n.config/mise/config.toml\n{{ else }}\n.config/mise/conf.d/container.toml\n05_container_tools.sh\n{{ end }}\n'}

    def script_runs(self):
        path = self.home / "script-runs"
        return path.read_text().split() if path.exists() else []

    def pending_scripts(self):
        return self.sh("chezmoi", "--source", self.checkout, "--no-tty", "status", "--include", "scripts").split()[1::2]

    def test_d1_the_pod_runs_its_one_pending_container_script_through_chezmoi_and_no_other(self):
        self.world(container=True, extra=self.SCRIPTS)
        self.assertEqual(self.script_runs(), ["05", "06"])  # the setup apply
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.script_runs(), ["05", "06", "05"])  # 05 once more; 06 did not run
        self.assertEqual(self.pending_scripts(), ["06_other.sh"])  # chezmoi recorded the 05 run; the other script is still pending
        steps = [line["step"] for line in self.log_lines()]
        self.assertEqual(steps[-2:], ["verify", "scripts"])
        self.assertLess(steps.index("install"), steps.index("scripts"))

    def test_d1_a_machine_without_the_container_script_runs_no_script(self):
        self.world(extra=self.SCRIPTS)
        self.assertEqual(self.script_runs(), ["06"])
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.script_runs(), ["06"])
        self.assertEqual([line["step"] for line in self.log_lines()][-1], "verify")

    @pruned
    def test_d2_a_failing_container_script_stops_at_scripts_and_a_rerun_picks_up_there(self):
        self.world(container=True, extra=self.SCRIPTS)
        (self.home / "container-tools.fail").write_text("")
        result = self.bump()
        self.assert_stopped(result, "scripts", "dotfiles-apply exited 1")
        self.assertIn("mise tools are still missing", result.stdout + result.stderr)
        self.assertEqual(self.live(".config/mise/conf.d/container.toml"), self.POD_PIN + pins("1.0.0"))  # the apply and install had finished
        self.assertEqual(self.pending_scripts(), ["05_container_tools.sh", "06_other.sh"])  # not recorded, so chezmoi still lists it
        (self.home / "container-tools.fail").unlink()
        again = self.bump()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("pr: resuming PR #100 (MERGED)", again.stdout)
        self.assertEqual(self.script_runs(), ["05", "06", "05", "05"])
        self.assertEqual(self.pending_scripts(), ["06_other.sh"])

    @pruned
    def test_d1_pending_checks_are_waited_for(self):
        self.world()
        self.state["checks"] = [[{"name": "tests", "bucket": "pending"}], [], [{"name": "tests", "bucket": "pass"}]]
        self.save()
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("checks: waiting, 1 pending: tests", result.stdout)
        self.assertEqual(len(self.gh_calls("checks")), 3)

    def no_checks_bump(self, **how):
        """A PR that never gets a check, because dotfiles runs its suite by hand only. The old loop polled "no checks reported yet" until killed."""
        self.world()
        self.state.update(how)
        self.save()
        try:
            result = inproc.run(SCRIPT, "v1.0.0", "--source", self.checkout, env=self.env(), timeout=60)   # in process after the first real start, still ended at 60 s
        except subprocess.TimeoutExpired:
            self.fail("the bump is still waiting for checks that will never come")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        checks = [line for line in self.log_lines() if line["step"] == "checks"][-1]
        self.assertIn("no checks reported on two polls", checks["detail"])
        self.assertEqual(len(self.gh_calls("merge")), 1)   # the gates and the merge still ran

    SUITES = ["kgate -- python3 -m unittest discover -s tests/release-skills", "kgate -- python3 -m unittest discover -s tests/loop-engine-bump"]

    @pruned
    def test_the_bump_runs_its_suites_on_kgate_on_the_pr_head_before_the_merge_and_starts_no_main_run(self):
        self.world()
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.ordered_calls()
        self.assertEqual([c for c in calls if c.startswith("kgate")], self.SUITES)   # one job per suite, in order
        merge = next(i for i, c in enumerate(calls) if c.startswith("gh pr merge"))
        self.assertLess(next(i for i, c in enumerate(calls) if c.startswith("pr-body-check")), calls.index(self.SUITES[0]))   # after the gates
        self.assertLess(calls.index(self.SUITES[-1]), merge)                                                                  # before the merge, so a red suite leaves the PR open
        self.assertLess(merge, next(i for i, c in enumerate(calls) if c.startswith("ci-main-status --tip")))                  # then dotfiles-apply asks the gate
        self.assertFalse(any("main-batch-run" in c for c in calls), calls)                                                  # no run on main starts after the merge
        head = calls[merge].split("--match-head-commit ")[1].split()[0]
        self.assertEqual((self.dir / "calls.log.cwd").read_text().split(), [head, "0", head, "0"])                          # kgate ran in a clean worktree of the PR head: its receipt is for that head and tree

    def test_a_red_suite_stops_the_bump_before_the_merge_with_the_pr_open(self):
        self.world()
        self.refuse = "kgate"
        result = self.bump()
        self.assert_stopped(result, "receipt", "kgate `python3 -m unittest discover -s tests/release-skills` on PR #100 head")
        self.assertIn("The PR is open and nothing was merged", result.stderr)
        calls = self.ordered_calls()
        self.assertEqual([c for c in calls if c.startswith("kgate")], self.SUITES[:1])   # the first red suite ends the run
        self.assertFalse(any(c.startswith("gh pr merge") for c in calls))
        self.assertFalse(any(c.startswith("ci-main-status --tip") for c in calls))       # dotfiles-apply never ran
        self.assert_nothing_applied()

    def test_a_pr_with_an_empty_check_list_is_not_waited_for_forever(self):
        self.no_checks_bump(checks=[[]])

    def test_a_pr_for_which_gh_reports_no_checks_is_not_waited_for_forever(self):
        self.no_checks_bump(no_checks=True)

    # d2 -------------------------------------------------------------------------------------------

    @pruned
    def test_d1_a_rerun_repairs_links_a_failed_run_left_behind(self):
        self.world()
        blocker = self.home / ".codex/skills"
        shutil.rmtree(blocker)
        blocker.write_text("not a directory\n")  # link_skill_dirs cannot mkdir it
        result = self.bump()
        self.assert_stopped(result, "apply", "apply_harness_config.sh")
        self.assertEqual(self.live(SKILLS_DEST + "/using-foo-provider/SKILL.md"), "foo skill v1\n")  # files were applied
        blocker.unlink()
        again = self.bump()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(len(self.gh_calls("create")), 1)
        self.assertEqual(len(self.gh_calls("merge")), 1)
        self.assertTrue((self.home / ".codex/skills/using-other").is_symlink())

    def test_d2_orphans_stop_at_import_with_the_list(self):
        self.world(extra={SKILLS_SRC + "/using-foo-provider/references/data/old.json": "stale\n"})
        result = self.bump()
        self.assert_stopped(result, "import", "ORPHAN  using-foo-provider/references/data/old.json")
        self.assertEqual(self.gh_calls("create"), [])
        self.assertEqual(self.sh("git", "--git-dir", self.origin, "branch", "--list", "loop-engine-*"), "")
        self.assert_nothing_applied()
        self.assertEqual(len(self.sh("git", "-C", self.checkout, "worktree", "list").splitlines()), 1)

    def test_d2_red_checks_stop_and_a_rerun_resumes_the_open_pr(self):
        self.world()
        self.state["checks"] = [[{"name": "tests", "bucket": "pass"}, {"name": "mise-tests", "bucket": "fail"}]]
        self.save()
        result = self.bump()
        self.assert_stopped(result, "checks", "red checks: mise-tests (fail); it is left open at https://example.test/pull/100")
        self.assertEqual(self.gh_calls("merge"), [])
        self.assert_nothing_applied()
        self.load()
        self.assertIsNotNone(self.record("dotfiles#100"))  # publish wrote it before the checks ran
        (self.dir / "traces/emitted/review/dotfiles#100/pr-record.md").unlink()  # a PR made before this script wrote records
        self.state["checks"] = [[{"name": "tests", "bucket": "pass"}, {"name": "mise-tests", "bucket": "pass"}]]
        self.save()
        again = self.bump()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("resuming PR #100 (OPEN)", again.stdout)
        # The gates step wrote the missing record and said so in its log line.
        self.assertIsNotNone(self.record("dotfiles#100"))
        gates = [line for line in self.log_lines() if line["step"] == "gates"][-1]
        self.assertTrue(gates["detail"].endswith("passed (the agent record was missing; wrote it)"), gates["detail"])
        self.assertEqual(len(self.gh_calls("create")), 1)
        self.assertEqual(self.live(".config/mise/config.toml"), pins("1.0.0"))

    @pruned
    def test_d2_a_change_outside_the_pr_under_the_skills_tree_stops_before_apply(self):
        self.world()
        (self.home / SKILLS_DEST / "my-own-skill/SKILL.md").write_text("edited live\n")
        result = self.bump()
        self.assert_stopped(result, "drift", "changes the PR did not make: %s" % (self.home / SKILLS_DEST / "my-own-skill/SKILL.md"))
        self.assertIn("nothing was applied", result.stderr)
        self.assertEqual(len(self.gh_calls("merge")), 1)
        self.assert_nothing_applied()
        self.assertEqual(self.live(SKILLS_DEST + "/my-own-skill/SKILL.md"), "edited live\n")

    def test_d2_drift_on_personal_stops_before_any_configured_hook_runs(self):
        self.world()
        marker = self.hook()
        (self.home / SKILLS_DEST / "my-own-skill/SKILL.md").write_text("edited live\n")
        result = self.bump()
        self.assert_stopped(result, "drift", "changes the PR did not make")
        self.assertFalse(marker.exists(), "a configured chezmoi hook ran before the drift stop")
        self.assert_nothing_applied()

    @pruned
    def test_d2_a_live_edit_to_a_pr_target_stops_before_apply(self):
        self.world()
        config = self.home / ".config/mise/config.toml"
        config.write_text(config.read_text() + "# local\n")
        result = self.bump()
        self.assert_stopped(result, "drift", "neither the pre-PR nor the PR content: %s" % config)
        self.assertTrue(config.read_text().endswith("# local\n"))
        self.assertEqual(self.live(SKILLS_DEST + "/using-foo-provider/SKILL.md"), "foo skill v0\n")

    def refused(self, profile):
        self.world(profile=profile)
        marker = self.hook()
        result = self.bump()
        self.assert_stopped(result, "profile", "profile is '%s'" % profile)
        self.assertFalse(marker.exists(), "a source-state hook ran before the refusal")
        self.assertEqual(self.load().get("calls", []), [])
        self.assertEqual(self.sh("git", "--git-dir", self.origin, "branch", "--list", "loop-engine-*"), "")
        self.assert_nothing_applied()

    @pruned
    def test_d2_the_work_profile_is_refused_before_anything(self):
        self.refused("axon-work-computer")

    def test_d2_the_termux_profile_is_refused_before_anything(self):
        self.refused("termux")

    DIFFERS = "differs: allow_merge_commit: expected false, read true\n"
    UNREAD = "could not read: secret_scanning: GitHub's answer has no security_and_analysis.secret_scanning.status\n"

    def settings_run(self, out, code=1):
        self.settings_out, self.settings_exit = out, code
        result = self.bump()
        self.assertEqual(result.returncode, 0, "a settings difference must not stop the bump: " + result.stdout + result.stderr)
        return [i for i in self.load().get("issues", [])]

    def test_the_settings_step_keeps_one_issue_in_step_with_the_check_and_never_stops_the_bump(self):
        self.world()
        (opened,) = self.settings_run(self.DIFFERS)
        self.assertEqual((opened["title"], opened["labels"], opened["state"]), ("Repo settings: cartwmic/loop-engine differs (1)", ["repo-settings"], "OPEN"))
        self.assertIn(self.DIFFERS.strip(), opened["body"])
        self.assertEqual(len(self.gh_calls("merge")), 1)
        self.assertEqual([l["outcome"] for l in self.log_lines() if l["step"] == "settings"], ["ok"])
        self.assertIn("issue opened #900", [l["detail"] for l in self.log_lines() if l["step"] == "settings"][0])
        (updated,) = self.settings_run(self.DIFFERS + "differs: delete_branch_on_merge: expected true, read false\n")
        self.assertEqual(updated["title"], "Repo settings: cartwmic/loop-engine differs (2)")
        (retitled,) = self.settings_run(self.UNREAD, 1)
        self.assertEqual(retitled["title"], "Repo settings: cartwmic/loop-engine could not be read at the last pin bump")
        (closed,) = self.settings_run("", 0)
        self.assertEqual((closed["state"], closed["closed_with"]), ("CLOSED", "Every value agrees with the expected file."))

    def test_an_agent_that_runs_the_bump_closes_the_settings_issue_under_the_agent_written_header(self):
        self.world()
        self.settings_run(self.DIFFERS)
        plain = self.env
        with patch.object(self, "env", side_effect=lambda: dict(plain(), CODEX_THREAD_ID="t")):
            (closed,) = self.settings_run("", 0)
        self.assertEqual(closed["closed_with"], "> [!NOTE]\n> 🤖 Agent-assisted reply for @octo-login\n\nEvery value agrees with the expected file.")

    def test_an_issue_that_cannot_be_written_or_a_check_that_cannot_run_is_one_logged_line_and_the_bump_goes_on(self):
        self.world()
        self.load()["issue_writes_fail"] = True
        self.save()
        self.settings_run(self.DIFFERS)
        (line,) = [l for l in self.log_lines() if l["step"] == "settings"]
        self.assertEqual(line["outcome"], "issue_error")
        self.assertIn("1 differ, 0 could not be read", line["detail"])
        self.assertEqual(self.load().get("issues", []), [])
        self.settings_run("", 2)
        self.assertEqual([l["outcome"] for l in self.log_lines() if l["step"] == "settings"][-1], "skipped")
        (self.bin / "repo-settings-check").unlink()
        self.settings_run(self.DIFFERS)
        self.assertEqual([l["outcome"] for l in self.log_lines() if l["step"] == "settings"][-1], "skipped")

    @pruned
    def test_the_title_the_settings_step_writes_is_the_one_the_merge_gate_shows(self):
        self.world()
        (issue,) = self.settings_run(self.DIFFERS)
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("ci_main_status", str(ROOT / "dot_local/bin/executable_ci-main-status"))
        gate = importlib.util.module_from_spec(importlib.util.spec_from_loader("ci_main_status", loader))
        loader.exec_module(gate)
        gate.gh = lambda args, not_found_ok=False: [{"title": issue["title"], "createdAt": "2026-11-28T00:00:00Z", "url": "https://example.test/issues/900"}]
        line, error = gate.repo_settings_line("cartwmic/loop-engine")
        self.assertEqual(error, None)
        self.assertTrue(line.startswith("repo-settings: cartwmic/loop-engine differs (1), open "), line)

    def test_d2_a_version_already_pinned_does_nothing(self):
        self.world()
        self.assertEqual(self.bump().returncode, 0)
        self.load()
        self.state["prs"] = []  # as if a person had made the bump PR by hand
        self.state["calls"] = []
        self.save()
        installs = len(self.mise_installs())
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("nothing to do: v1.0.0 is already pinned on origin/main and installed here", result.stdout)
        self.assertEqual(self.gh_calls("create"), [])
        self.assertEqual(len(self.mise_installs()), installs)

    def test_d2_already_pinned_but_not_installed_stops_and_says_so(self):
        self.world()
        self.assertEqual(self.bump().returncode, 0)
        self.load()
        self.state["prs"] = []  # as if a person had made the bump PR by hand
        self.save()
        mise = json.loads((self.dir / "mise.json").read_text())
        mise["installed"] = {tool: [v for v in versions if v != "1.0.0"] for tool, versions in mise["installed"].items()}
        (self.dir / "mise.json").write_text(json.dumps(mise))  # the pins are applied, the binaries are not
        result = self.bump()
        self.assert_stopped(result, "apply", "v1.0.0 is already pinned on origin/main")
        self.assertIn("loop-engine (not installed)", result.stderr)
        self.assertNotIn("nothing to do", result.stdout)

    # d3 -------------------------------------------------------------------------------------------

    def ordered_calls(self):
        path = self.dir / "calls.log"
        return path.read_text().splitlines() if path.exists() else []

    def checkout_head(self):
        return self.sh("git", "-C", self.checkout, "rev-parse", "HEAD").strip()

    def origin_head(self):
        return self.sh("git", "--git-dir", self.origin, "rev-parse", "refs/heads/loop-engine-v1.0.0").strip()

    # The merge links the reds the gate said the pin fix passes. The gate prints `  pin-fix-red: <full sha>` for each; the merge --body
    # carries one `Handles: <sha>` line for each of those and nothing else.
    RED_A, RED_B = "a" * 39 + "1", "b" * 39 + "2"
    GATE_OUT = ("dotfiles: RED  3 unhandled red(s) on main\n"
                "  run 4 failed on 1111111 first test red: no later commit on main links it\n"
                "  merge-gate: the test red 1111111 failed in the unit tests and this PR's run did not cover it\n"
                "  pin-fix-red: " + "a" * 39 + "1" + "\n"
                "  pin-fix-red: " + "b" * 39 + "2" + "\n"
                "  pin-fix-red: abc1234\n"                       # a short sha is not a link
                "pin-fix-red: " + "c" * 40 + "\n"                # not indented: not the gate's line
                "  pin-fix-red: " + "d" * 41 + "\n"             # too long
                "  pin-fix-red: " + "E" * 40 + "\n")            # not lower-case hex

    def merge_args(self):
        return self.load()["prs"][0]["merge_args"]

    @pruned
    def test_the_merge_body_handles_exactly_the_reds_the_gate_printed_as_pin_fix_red(self):
        self.world()
        self.git_env = {**self.git_env, "FAKE_GATE_OUT": self.GATE_OUT}
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        args = self.merge_args()
        self.assertEqual(args[args.index("--body") + 1], "Handles: %s\nHandles: %s" % (self.RED_A, self.RED_B), args)
        self.assertEqual(args.count("--body"), 1, args)
        self.assertIn("--squash", args)

    @pruned
    def test_a_gate_that_printed_no_pin_fix_red_leaves_the_merge_without_a_body(self):
        self.world()
        self.git_env = {**self.git_env, "FAKE_GATE_OUT": "dotfiles: GREEN  run 3 passed on abcdef1; main tip is tested"}
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("--body", self.merge_args())

    @pruned
    def test_a_pin_fix_red_line_from_a_gate_that_refused_links_nothing(self):
        self.world()
        self.refuse = "ci-main-status"
        self.git_env = {**self.git_env, "FAKE_GATE_SAY": "  pin-fix-red: " + self.RED_A}
        result = self.bump()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(c.startswith("gh pr merge") for c in self.ordered_calls()))

    @pruned
    def test_d3_checks_then_both_gates_then_a_merge_that_names_the_head_the_checks_ran_on(self):
        self.world()
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = self.ordered_calls()
        positions = [next(i for i, line in enumerate(lines) if line.startswith(p))
                     for p in ("gh pr checks", "ci-main-status --merge-gate dotfiles --pr 100", "pr-body-check dotfiles 100", "gh pr merge")]
        self.assertEqual(positions, sorted(positions), lines)
        # The record is asked for when the PR is made and again at the gates, before the check that reads it.
        records = [i for i, line in enumerate(lines) if line == "pr-record path dotfiles#100"]
        self.assertEqual(len(records), 2, lines)
        self.assertLess(records[0], positions[0])
        self.assertLess(records[1], positions[2])
        gates = next(line for line in self.log_lines() if line["step"] == "gates")
        self.assertTrue(gates["detail"].endswith(" passed"), gates["detail"])  # gates found the record and wrote nothing
        merge = self.gh_calls("merge")[0]
        self.assertEqual(merge[merge.index("--match-head-commit") + 1], self.origin_head())

    def test_d3_a_red_main_stops_before_the_merge_and_applies_nothing(self):
        self.world()
        before = self.checkout_head()
        self.refuse = "ci-main-status"
        result = self.bump()
        self.assert_stopped(result, "gates", "ci-main-status --merge-gate dotfiles --pr 100 exited 1")
        self.assertIn("ci-main-status: RED on stdout\nrefused by the fake ci-main-status", result.stderr, "stdout and the refusal reason from stderr both show")
        self.assertEqual(self.gh_calls("merge"), [])
        self.assertEqual(self.load()["prs"][0]["state"], "OPEN")
        self.assert_nothing_applied()
        self.assertEqual(self.checkout_head(), before)  # the source checkout did not move

    @pruned
    def test_d3_a_pr_body_that_fails_the_body_check_stops_before_the_merge_and_applies_nothing(self):
        self.world()
        self.refuse = "pr-body-check"
        result = self.bump()
        self.assert_stopped(result, "gates", "pr-body-check dotfiles 100 exited 1")
        self.assertEqual(self.gh_calls("merge"), [])
        self.assertEqual(self.load()["prs"][0]["state"], "OPEN")
        self.assert_nothing_applied()

    def test_d3_the_pr_body_stop_message_shows_the_gates_stdout_and_its_refusal_reason(self):
        self.world()
        self.refuse = "pr-body-check"
        result = self.bump()
        self.assert_stopped(result, "gates", "pr-body-check dotfiles 100 exited 1")
        self.assertIn("pr-body-check: RED on stdout\nrefused by the fake pr-body-check", result.stderr, "stdout and the refusal reason from stderr both show")

    def test_d3_an_unresolved_thread_refusal_says_so_in_the_stop_message(self):
        self.world()
        self.refuse = "pr-body-check"
        self.git_env = {**self.git_env, "FAKE_GATE_SAY": "cartwmic/dotfiles#100: RED  1 unresolved review thread: resolve each"}
        result = self.bump()
        self.assert_stopped(result, "gates", "pr-body-check dotfiles 100 exited 1: an unresolved review thread on the PR refuses it (resolve each thread, then run the bump again)")
        self.assert_nothing_applied()

    @pruned
    def test_d3_a_body_check_refusal_that_is_not_a_thread_gets_no_thread_hint(self):
        self.world()
        self.refuse = "pr-body-check"
        result = self.bump()
        self.assertNotIn("unresolved review thread", result.stderr)

    def test_d3_a_head_pushed_after_the_checks_is_not_merged(self):
        self.world()
        self.state["move_head_after_checks"] = True
        self.save()
        result = self.bump()
        self.assert_stopped(result, "merge", "gh pr merge 100 failed (exit 1)")
        merge = self.gh_calls("merge")[0]
        self.assertNotEqual(merge[merge.index("--match-head-commit") + 1], self.origin_head())  # the head the checks saw
        self.assertEqual(self.load()["prs"][0]["state"], "OPEN")
        self.assert_nothing_applied()

    @pruned
    def test_d3_the_source_checkout_moves_to_the_merge_commit(self):
        self.world()
        result = self.bump()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.checkout_head(), self.load()["prs"][0]["mergeCommit"]["oid"])
        self.assertEqual(self.sh("git", "-C", self.checkout, "status", "--porcelain"), "")
        self.assertIn("moved the source checkout", result.stdout)  # dotfiles-apply moved it, to the tested commit

    def test_d3_another_merged_change_still_pending_stops_the_apply_and_nothing_of_it_is_applied(self):
        self.world(unrelated_pending=True)
        result = self.bump()
        self.assert_stopped(result, "apply", "dotfiles-apply exited 1")
        self.assertIn(".unrelated", result.stdout)
        self.assertIn("settle that first", result.stderr)
        self.assertEqual(self.live(".unrelated"), "unrelated v1\n")  # not applied by the bump
        self.sh("chezmoi", "--source", self.checkout, "--no-tty", "apply", "-x", "scripts", self.home / ".unrelated")  # the person settles it
        again = self.bump()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)

    @pruned
    def test_d3_a_source_checkout_that_cannot_fast_forward_stops_before_apply_and_a_rerun_applies(self):
        self.world()
        self.sh("git", "-C", self.checkout, "commit", "-q", "--allow-empty", "-m", "local only, not pushed")
        result = self.bump()
        self.assert_stopped(result, "apply", "dotfiles-apply exited 1")
        self.assertIn("not behind the tested commit", result.stdout)
        self.assertEqual(self.load()["prs"][0]["state"], "MERGED")  # the merge happened; only the source is behind
        self.assert_nothing_applied()
        self.sh("git", "-C", self.checkout, "reset", "-q", "--hard", "origin/main")  # the fix a person makes
        again = self.bump()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("resuming PR #100 (MERGED)", again.stdout)
        self.assertEqual(self.checkout_head(), self.load()["prs"][0]["mergeCommit"]["oid"])
        self.assertEqual(self.live(".config/mise/config.toml"), pins("1.0.0"))

    @pruned
    def test_d3_a_source_checkout_not_on_main_stops_before_apply(self):
        self.world()
        self.sh("git", "-C", self.checkout, "checkout", "-q", "-b", "wip")
        result = self.bump()
        self.assert_stopped(result, "apply", "dotfiles-apply exited 1")
        self.assertIn("is on wip, not main", result.stdout)
        self.assertEqual(self.load()["prs"][0]["state"], "MERGED")
        self.assert_nothing_applied()
        self.assertEqual(self.sh("git", "-C", self.checkout, "branch", "--show-current").strip(), "wip")


class ReleaseBodyTests(unittest.TestCase):
    """The PR body the script writes, on the import output of dotfiles#670 (v0.60.0), whose body failed review on these lines."""

    IMPORT_OUTPUT = (
        "tag v0.60.0 of cartwmic/loop-engine = commit e1e526b93754ec786c47a7f3a7243a6d33328e79; 6 bundles, 29 files, every file matches its tree hash\n"
        "coordinating-loop-engine           +0 added  ~1 changed  -0 orphan  =0 same\n"
        "    change  coordinating-loop-engine/SKILL.md\n"
        "pins: 0.59.0 -> 0.60.0 (dot_config/mise/config.toml)\n"
        "applied to /tmp/loop-engine-bump-lm34crxi/wt\n"
        "next: review git diff; chezmoi --source /tmp/loop-engine-bump-lm34crxi/wt apply --dry-run --verbose ~/.local/share/agent-harness/canonical/skills ~/.config/mise/config.toml,\n"
        "      get approval, apply those targets, then run: import_release_skills.py verify-deployed --source /tmp/loop-engine-bump-lm34crxi/wt\n")
    HEAD = "1cb71c062018f0786f7d858436a47b1b98946d73"

    def setUp(self):
        spec = importlib.util.spec_from_file_location("loop_engine_bump_under_test", SCRIPT)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def body(self):
        return self.module.pr_body("v0.60.0", self.IMPORT_OUTPUT, self.HEAD, "2026-11-20")

    def test_the_check_names_each_thing_that_failed_dotfiles_670(self):
        old = ("made by `loop_engine_bump.py v0.60.0` (playbook rule 7c57de5a).\n" + self.IMPORT_OUTPUT)
        problems = body_problems(old)
        self.assertEqual(sorted({p.split(":")[0] for p in problems}), ["a next line", "a rule id", "a scratch path", "no Proven section"])
        clean = "## Proven\ncommit e1e526b93754ec786c47a7f3a7243a6d33328e79 matches\n"
        self.assertEqual(body_problems(clean), [])
        self.assertEqual(body_problems(clean + "the merge runs under the standing grant (rule 7c57de5a)"), ["a rule id: rule 7c57de5a"])

    @pruned
    def test_the_body_has_no_scratch_path_next_line_or_rule_id(self):
        assert_clean_body(self, self.body())

    @pruned
    def test_the_body_keeps_the_bundle_summary_and_drops_the_operator_steps(self):
        body = self.body()
        self.assertIn("coordinating-loop-engine           +0 added  ~1 changed", body)
        self.assertIn("    change  coordinating-loop-engine/SKILL.md", body)
        self.assertNotIn("get approval", body)
        self.assertNotIn("applied to", body)

    @pruned
    def test_the_proven_section_names_what_the_script_checked(self):
        proven = self.body().split("## Proven\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn("tag v0.60.0 of cartwmic/loop-engine = commit e1e526b9", proven)
        self.assertIn("every file matches its tree hash", proven)
        self.assertIn("pins: 0.59.0 -> 0.60.0 (dot_config/mise/config.toml)", proven)
        self.assertNotIn("|", proven)
        self.assertIn("2026-11-20", proven)
        self.assertIn(self.HEAD, proven)

    @pruned
    def test_the_body_holds_no_bookkeeping_and_says_both_profiles_get_the_pins(self):
        body = self.body()
        self.assertNotIn("| %d | %s |" % LAST_PRINCIPLE, body)
        self.assertNotIn("Decisions:", body)
        self.assertIn("Both profiles get the pins;", body)
        for heading in ("What changes", "Why", "How it was checked", "Proven", "Risk and rollback"):
            self.assertIn("## " + heading, body)


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("git"), "needs chezmoi and git")
class PrTargetsTests(unittest.TestCase):
    """pr_targets on a merge commit with the files of dotfiles#573: the Loop Engine bump and the agent-kit pin in one PR."""

    KIT = ("dot_local/share/agent-kit/package.json", "dot_local/share/agent-kit/package-lock.json")
    LE = ("dot_config/mise/config.toml", SKILLS_SRC + "/using-x/SKILL.md")

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="le-pr-targets-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.home = self.dir / "home"
        self.home.mkdir()
        self.repo = self.dir / "repo"
        self.git_env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@example.test", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        spec = importlib.util.spec_from_file_location("loop_engine_bump_under_test", SCRIPT)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def merge_commit(self, files):
        """A repo whose last commit (the stand-in for the squash merge) writes `files`; returns its sha."""
        env = {**os.environ, **self.git_env, "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config")}
        def git(*args):
            return subprocess.run(["git", "-C", str(self.repo), *args], env=env, check=True, capture_output=True, text=True).stdout.strip()
        self.repo.mkdir()
        git("init", "-q", "-b", "main")
        (self.repo / "seed").write_text("seed\n")
        git("add", "-A")
        git("commit", "-q", "-m", "seed")
        for name in files:
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text("changed %s\n" % name)
        git("add", "-A")
        git("commit", "-q", "-m", "the PR")
        self.env = patch.dict(os.environ, env)
        return git("rev-parse", "HEAD")

    def targets(self, files):
        sha = self.merge_commit(files)
        with self.env:
            return self.module.pr_targets(self.repo, sha)

    @pruned
    def test_a_combined_pr_gives_the_loop_engine_files_and_leaves_the_agent_kit_pins_out(self):
        targets = self.targets(self.LE + self.KIT)
        self.assertEqual(sorted(name for name, _, _ in targets.values()), sorted(self.LE))

    @pruned
    def test_a_third_file_in_a_combined_pr_still_stops_and_the_message_names_only_it(self):
        with self.assertRaises(self.module.Stop) as stop:
            self.targets(self.LE + self.KIT + ("dot_unrelated",))
        self.assertEqual(stop.exception.step, "drift")
        self.assertIn("outside the pins and skills: dot_unrelated", str(stop.exception))

    def test_one_agent_kit_pin_file_is_skipped_but_any_other_agent_kit_file_stops(self):
        with self.assertRaises(self.module.Stop) as stop:
            self.targets(self.LE + (self.KIT[0], "dot_local/share/agent-kit/dot_npmrc"))
        self.assertIn("outside the pins and skills: dot_local/share/agent-kit/dot_npmrc", str(stop.exception))

    def test_a_pr_with_only_the_agent_kit_pins_stops(self):
        with self.assertRaises(self.module.Stop) as stop:
            self.targets(self.KIT)
        self.assertIn("no Loop Engine pin or skill", str(stop.exception))


class ReadmeTests(unittest.TestCase):
    def test_d4_readme_names_bump_as_the_one_command(self):
        text = README.read_text()
        self.assertIn("loop_engine_bump.py vX.Y.Z", text)
        self.assertIn("7c57de5a", text)


if __name__ == "__main__":
    unittest.main()
