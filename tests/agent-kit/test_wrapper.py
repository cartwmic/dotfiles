"""The agent-traces wrapper's node handling: the AGENT_TRACES_NODE override, mise's shim before node on PATH (launchd's PATH names the
install-path node, which hangs on the external disk), the 22.19 floor (exit 3), no node (exit 3, was 127), and the --disable-warning flag on
the node command line.

The wrapper is rendered by real chezmoi and run under `env -i` (no PATH unless a case gives one) against fake node scripts and a fake kit file,
so nothing here needs the kit or a real node. Needs chezmoi, sh.
"""
import functools
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_slice  # noqa: E402  (execute-template reads a slice of the source: only the templates its text reaches)
FLAG = "--disable-warning=ExperimentalWarning"
# A fake node: `-p` answers with $FAKE_NODE_VERSION (nothing if it is "none"); anything else records who ran and with what.
FAKE_NODE = """#!/bin/sh
if [ "$1" = "-p" ]; then
  [ "${FAKE_NODE_VERSION:-22.19.0}" = none ] && exit 1
  echo "${FAKE_NODE_VERSION:-22.19.0}"
  exit 0
fi
{ echo "$0"; for a in "$@"; do echo "$a"; done; } > "$FAKE_NODE_LOG"
exit 0
"""


@functools.cache
def wrapper_text():
    """The agent-traces wrapper as chezmoi renders it for the personal profile, from one call per process: the template names no path of the render, and
    every rig needs the same text."""
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "chezmoi.yaml"
        config.write_text("data:\n  profile: personal\n")
        text = (REPO / "dot_local/bin/executable_agent-traces.tmpl").read_text()
        rendered = subprocess.run(
            ["chezmoi", "--source", str(source_slice.source_for(text)), "--config", str(config), "--config-format", "yaml", "--destination", str(Path(tmp) / "home"),
             "--no-tty", "execute-template"],
            input=text, capture_output=True, text=True, env=dict(os.environ, HOME=tmp), timeout=120)
    assert rendered.returncode == 0, rendered.stderr
    return rendered.stdout


class Rig:
    def __init__(self, test):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.empty = self.root / "empty-path"  # a PATH with nothing on it
        self.empty.mkdir()
        self.log = self.root / "node.log"
        self.wrapper = self.root / "agent-traces"
        self.wrapper.write_text(wrapper_text())
        self.kit = self.root / "kit"
        self.cli = self.kit / "node_modules/@cartwmic/agent-kit/dist/traces/cli.js"
        self.cli.parent.mkdir(parents=True)
        self.cli.write_text("// fake\n")

    def fake_node(self, directory, version=None):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "node"
        path.write_text(FAKE_NODE)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def run(self, *args, path=None, **env):
        """The wrapper under `env -i`: HOME, the kit and the fake-node log, and a PATH only when asked for."""
        pairs = {"HOME": str(self.home), "AGENT_TRACES_KIT": str(self.kit), "FAKE_NODE_LOG": str(self.log)}
        if path is not None:
            pairs["PATH"] = str(path)
        pairs.update(env)
        return subprocess.run(["/usr/bin/env", "-i", *["%s=%s" % kv for kv in pairs.items()], "/bin/sh", str(self.wrapper), *args],
                              capture_output=True, text=True, timeout=60)

    def ran(self):
        return self.log.read_text().splitlines() if self.log.exists() else None


class WrapperNodeTest(unittest.TestCase):
    def test_the_node_command_line_carries_the_warning_flag_then_the_cli_then_the_arguments(self):
        rig = Rig(self)
        node = rig.fake_node(rig.root / "bin")
        r = rig.run("pi", "status", "--max-age", "0", path=rig.root / "bin")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(rig.ran(), [str(node), FLAG, str(rig.cli), "pi", "status", "--max-age", "0"])

    def test_agent_traces_node_beats_node_on_path_and_the_mise_shim(self):
        rig = Rig(self)
        rig.fake_node(rig.root / "on-path")
        rig.fake_node(rig.home / ".local/share/mise/shims")
        chosen = rig.fake_node(rig.root / "chosen")
        r = rig.run("review", "x", path=rig.root / "on-path", AGENT_TRACES_NODE=str(chosen))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(rig.ran()[0], str(chosen))

    def test_the_mise_shim_beats_node_on_path(self):
        rig = Rig(self)
        shim = rig.fake_node(rig.home / ".local/share/mise/shims")
        rig.fake_node(rig.root / "on-path")
        r = rig.run("x", path=rig.root / "on-path")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(rig.ran()[0], str(shim))
        rig.log.unlink()
        r = rig.run("x", path=rig.empty)  # and it is found with nothing on PATH
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(rig.ran()[0], str(shim))

    def test_a_missing_or_unrunnable_shim_falls_back_to_node_on_path(self):
        rig = Rig(self)
        on_path = rig.fake_node(rig.root / "on-path")
        r = rig.run("x", path=rig.root / "on-path")  # no shim at all
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(rig.ran()[0], str(on_path))
        rig.log.unlink()
        shim = rig.fake_node(rig.home / ".local/share/mise/shims")
        shim.chmod(0o644)  # there, but not executable
        r = rig.run("x", path=rig.root / "on-path")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(rig.ran()[0], str(on_path))

    def test_the_floor_applies_through_the_shim(self):
        rig = Rig(self)
        shim = rig.fake_node(rig.home / ".local/share/mise/shims")
        rig.fake_node(rig.root / "on-path")
        r = rig.run("x", path=rig.root / "on-path", FAKE_NODE_VERSION="22.18.0")
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("too old", r.stderr)
        self.assertIn(str(shim), r.stderr)
        self.assertIsNone(rig.ran(), "the CLI must not run below the floor")
        r = rig.run("x", path=rig.empty, FAKE_NODE_VERSION="22.19.0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(rig.ran()[0], str(shim))
        self.assertEqual(rig.ran()[1], FLAG)

    def test_the_22_19_floor_exits_3_below_it_and_runs_at_and_above_it(self):
        rig = Rig(self)
        node = rig.fake_node(rig.root / "bin")
        for version, ok in (("20.19.9", False), ("21.99.0", False), ("22.0.0", False), ("22.18.9", False), ("22.9.0", False),
                            ("22.19.0", True), ("22.20.1", True), ("22.100.0", True), ("23.0.0", True), ("24.18.1", True), ("100.0.0", True)):
            with self.subTest(version=version):
                if rig.log.exists():
                    rig.log.unlink()
                r = rig.run("x", path=rig.root / "bin", FAKE_NODE_VERSION=version)
                if ok:
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(rig.ran()[0], str(node))
                else:
                    self.assertEqual(r.returncode, 3, r.stderr)
                    self.assertIn("too old", r.stderr)
                    self.assertIn("22.19", r.stderr)
                    self.assertIn(version, r.stderr)
                    self.assertIsNone(rig.ran(), "the CLI must not run below the floor")

    def test_the_floor_also_applies_to_agent_traces_node(self):
        rig = Rig(self)
        old = rig.fake_node(rig.root / "old")
        r = rig.run("x", path=rig.empty, AGENT_TRACES_NODE=str(old), FAKE_NODE_VERSION="22.18.0")
        self.assertEqual(r.returncode, 3)
        self.assertIn(str(old), r.stderr)

    def test_no_node_anywhere_exits_3_not_127(self):
        rig = Rig(self)
        cases = [("empty PATH, no shim", dict(path=rig.empty))]
        # With no PATH at all, /bin/sh searches its own default path. On a host whose default path holds a node (the ubuntu CI
        # runner has one in /usr/local/bin) that node is a real find, not a fault, so this case runs only where the default
        # path has none.
        if subprocess.run(["/usr/bin/env", "-i", "/bin/sh", "-c", "command -v node"], capture_output=True).returncode != 0:
            cases.append(("no PATH at all, no shim", {}))
        for case, kw in cases:
            with self.subTest(case=case):
                r = rig.run("x", **kw)
                self.assertEqual(r.returncode, 3, r.stderr)
                self.assertIn("no node found", r.stderr)
                self.assertIn("AGENT_TRACES_NODE", r.stderr)

    def test_agent_traces_node_that_is_not_a_runnable_file_exits_3(self):
        rig = Rig(self)
        rig.fake_node(rig.root / "bin")  # a good node on PATH is not a fallback for a bad override
        r = rig.run("x", path=rig.root / "bin", AGENT_TRACES_NODE=str(rig.root / "missing-node"))
        self.assertEqual(r.returncode, 3)
        self.assertIn("no node found", r.stderr)
        self.assertIsNone(rig.ran())

    def test_a_node_that_gives_no_version_exits_3(self):
        rig = Rig(self)
        rig.fake_node(rig.root / "bin")
        for version in ("none", "v22.19.0", "banana", "22.19"):
            with self.subTest(version=version):
                r = rig.run("x", path=rig.root / "bin", FAKE_NODE_VERSION=version)
                self.assertEqual(r.returncode, 3, r.stderr)
                self.assertIn("could not read the node version", r.stderr)
                self.assertIsNone(rig.ran())

    def test_a_missing_kit_still_exits_3_before_node_is_looked_at(self):
        rig = Rig(self)
        rig.cli.unlink()
        rig.fake_node(rig.root / "bin")
        r = rig.run("x", path=rig.root / "bin")
        self.assertEqual(r.returncode, 3)
        self.assertIn("agent-traces:", r.stderr)
        self.assertIsNone(rig.ran())


CHECK = REPO / "dot_local/share/agent-harness/bin/executable_disposition-check"


class WrapperSweepGateTest(unittest.TestCase):
    """`review record disposition --outcome fixed --sha S` is refused before the kit runs when the finding's sweep still matches at S.
    The real disposition-check runs against a scratch repo and a scratch review folder; the kit is the fake node, so "the kit ran"
    means the disposition would have been recorded."""

    OLD = "run it as tool --legacy-run tests/x"

    def setUp(self):
        self.rig = Rig(self)
        self.rig.fake_node(self.rig.root / "bin")
        (self.rig.root / "bin/agent-refuse").write_text((REPO / "dot_local/bin/executable_agent-refuse").read_text())  # the real helper the refusal goes through
        (self.rig.root / "bin/agent-refuse").chmod(0o755)
        bin_dir = self.rig.home / ".local/share/agent-harness/bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "disposition-check").write_text(CHECK.read_text())
        (bin_dir / "disposition-check").chmod(0o755)
        self.repo = self.rig.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", ".")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        (self.repo / "a.md").write_text(self.OLD + "\n")
        (self.repo / "b.md").write_text(self.OLD + "\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        (self.repo / "a.md").write_text("fixed\n")
        self.git("commit", "-qam", "fix the named file")
        self.partial = self.git("rev-parse", "HEAD")
        (self.repo / "b.md").write_text("fixed\n")
        self.git("commit", "-qam", "fix the class")
        self.whole = self.git("rev-parse", "HEAD")
        self.traces = self.rig.root / "traces"
        round_dir = self.traces / "emitted/review/item#1/round-1"
        round_dir.mkdir(parents=True)
        (round_dir / "findings.json").write_text(json.dumps({"findings": [
            {"id": "old-form", "sweep": {"pattern": "tool --legacy-run", "paths": ["*.md"], "scope": "repo"}}]}))

    def git(self, *args):
        done = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def record(self, sha, outcome="fixed", item="item#1", **env):
        args = ["review", "record", "disposition", "--item", item, "--finding", "r1.old-form", "--outcome", outcome]
        if sha:
            args += ["--sha", sha]
        env.setdefault("DISPOSITION_CHECK_REPO", str(self.repo))
        return self.rig.run(*args, path="%s:/usr/bin:/bin" % (self.rig.root / "bin"), AGENT_TRACES_DIR=str(self.traces), XDG_STATE_HOME=str(self.rig.root / "state"), **env)

    def test_a_fix_that_leaves_the_class_behind_is_not_recorded(self):
        r = self.record(self.partial)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("b.md:1:", r.stderr)
        self.assertIn("not recorded", r.stderr)
        self.assertIsNone(self.rig.ran())
        log = (self.rig.root / "state/agent-harness/guard.jsonl").read_text().splitlines()  # and the refusal is logged like the others
        self.assertEqual(len(log), 1, log)
        entry = json.loads(log[0])
        self.assertEqual((entry["action"], entry["tool"], entry["rule"], entry["exit"]), ("refuse", "agent-traces", "disposition-class-left", 1))

    def test_a_fix_of_the_whole_class_is_recorded(self):
        r = self.record(self.whole)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--sha", self.rig.ran())

    def pull_request(self, head):
        """An origin named for the item (`item`), a fake gh that answers `pr view` with head, and the driver sitting on the base commit,
        which still holds the old form: the sweep must read the pull request's head, not this checkout."""
        remote = self.rig.root / "owner" / "item.git"
        remote.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "origin", "%s:refs/pull/1/head" % self.whole)
        self.git("checkout", "-q", self.git("rev-list", "--max-parents=0", "HEAD"))
        gh = self.rig.root / "bin" / "gh"
        gh.write_text("#!/bin/sh\necho %s\n" % head)
        gh.chmod(0o755)

    def test_an_artifact_only_fix_is_swept_at_the_pull_requests_head_not_where_the_driver_stands(self):
        self.pull_request(self.whole)
        r = self.record(None)
        self.assertEqual(r.returncode, 0, r.stderr)  # the checkout holds the old form, the pull request's head does not
        self.assertIsNotNone(self.rig.ran())

    def test_an_artifact_only_fix_whose_pull_request_head_leaves_the_class_is_not_recorded(self):
        self.pull_request(self.partial)
        self.git("push", "-q", "origin", "%s:refs/pull/1/head" % self.partial, "--force")
        r = self.record(None)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("b.md:1:", r.stderr)
        self.assertIsNone(self.rig.ran())

    def test_a_check_that_crashes_is_not_a_refusal(self):
        (self.rig.home / ".local/share/agent-harness/bin/disposition-check").write_text("#!/bin/sh\necho 'Traceback (most recent call last):' >&2\nexit 1\n")
        r = self.record(self.partial)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("could not run", r.stderr)
        self.assertNotIn("not recorded", r.stderr)
        self.assertIsNotNone(self.rig.ran())

    def test_a_disposition_that_is_not_fixed_is_not_swept(self):
        self.assertEqual(self.record(None, outcome="rejected").returncode, 0)
        self.assertIsNotNone(self.rig.ran())

    def test_a_sweep_that_cannot_run_warns_and_records(self):
        r = self.record("0" * 40)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("could not run", r.stderr)
        self.assertIsNotNone(self.rig.ran())

    def test_the_break_glass_records_without_the_search(self):
        r = self.record(self.partial, DISPOSITION_CHECK_SWEEP="off")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNotNone(self.rig.ran())

    def test_an_item_with_no_review_folder_is_recorded_as_before(self):
        self.assertEqual(self.record(self.partial, item="other#9").returncode, 0)
        self.assertIsNotNone(self.rig.ran())

    def test_a_command_that_is_not_a_disposition_never_looks_at_the_sweep(self):
        r = self.rig.run("review", "report", "--item", "item#1", path="%s:/usr/bin:/bin" % (self.rig.root / "bin"), AGENT_TRACES_DIR=str(self.traces))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNotNone(self.rig.ran())


if __name__ == "__main__":
    unittest.main()
