"""The dedicated Codex seats (AGENT-41 run 4, Slice 2) are owned by one host: the personal Linux home, not container mode.

The proof runs with the Codex flag forced on. The source is a scratch copy in which only t3_adapters.codex.enabled is flipped
(flip_codex from tests/t3-hub, which asserts that no other byte of seats.json changed), with no network (source_tree.source_for).
For five profile, OS and container combinations it lists what chezmoi manages and renders the two seat run scripts. Nothing is
applied, no file in a home is written, and no T3 or provider is started.
"""
import atexit
import functools
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "t3-hub"))
sys.path.insert(0, str(ROOT / "tests" / "support"))
import test_codex_seat_instances as hub  # noqa: E402  (flip_codex: the one flag flip; it asserts that no other byte changed)
import old_suite  # noqa: E402
import source_slice  # noqa: E402
import source_tree  # noqa: E402

# Every seat-owned path name. codex-capabilities.json has no codex-seat prefix, so it is listed by name. The hook adapter and the mapper have
# none either, so they are listed by name too; codex_seat_protect.py already matches codex_seat.
SEAT_PATH = re.compile(r"codex[-_]seat|codex-capabilities|codex-hook-adapter|mappers/codex\.py|\.t3/codex-seats")
RUN_SCRIPTS = ("run_after_92_codex_seat_skills.sh.tmpl", "run_after_93_codex_seat_trust.sh.tmpl")
# name: (profile, OS, container mode). The owner comes first.
COMBOS = {
    "personal-linux": ("personal", "linux", False),
    "personal-linux-container": ("personal", "linux", True),
    "personal-darwin": ("personal", "darwin", False),
    "work-darwin": ("axon-work-computer", "darwin", False),
    "work-linux": ("axon-work-computer", "linux", False),
}
OWNER = "personal-linux"


@functools.cache
def forced_source():
    """The source with t3_adapters.codex.enabled forced on and no network: made once per process."""
    scratch = Path(tempfile.mkdtemp(prefix="codex-gate-"))
    atexit.register(shutil.rmtree, str(scratch), True)
    return source_tree.source_for(hub.flip_codex(scratch / "tree"))


@functools.cache
def forced_script_slice():
    """A minimal slice of forced_source() for execute-template on RUN_SCRIPTS (copies source_slice's dir so it never mutates shared slices)."""
    if old_suite.OLD:
        return forced_source()
    script_texts = [(ROOT / name).read_text() for name in RUN_SCRIPTS]
    base_slice = source_slice.source_for(*script_texts, keep=RUN_SCRIPTS)
    scratch = Path(tempfile.mkdtemp(prefix="codex-gate-slice-"))
    atexit.register(shutil.rmtree, str(scratch), True)
    dst = scratch / "tree"
    shutil.copytree(base_slice, dst, symlinks=True)
    policy_rel = "dot_local/share/agent-harness/seats/seats.json"
    (dst / policy_rel).unlink(missing_ok=True)
    shutil.copy2(forced_source() / policy_rel, dst / policy_rel)
    return dst


def _chezmoi(args, profile, os_name, container, stdin=None, source=None):
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        cfg = Path(tmp) / "chezmoi.yaml"
        text = "data:\n  profile: %s\n" % profile
        if container:
            text += "  container:\n    enabled: true\n"
        cfg.write_text(text)
        cmd = ["chezmoi", "--source", str(source or forced_source()), "--config", str(cfg), "--config-format", "yaml",
               "--destination", str(home)] + args + ["--override-data", json.dumps({"chezmoi": {"os": os_name}})]
        return subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=300,
                              env=source_tree.chezmoi_env(home))


def managed(profile, os_name, container):
    done = _chezmoi(["managed"], profile, os_name, container)
    if done.returncode:
        raise AssertionError("chezmoi managed (%s, %s) failed: %s" % (profile, os_name, done.stderr))
    return frozenset(done.stdout.split())


def rendered(name, profile, os_name, container):
    src = forced_script_slice()
    done = _chezmoi(["execute-template"], profile, os_name, container, stdin=(src / name).read_text(), source=src)
    if done.returncode:
        raise AssertionError("execute-template %s failed: %s" % (name, done.stderr))
    return done.stdout


class CodexSeatGateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.managed = {name: managed(*spec) for name, spec in COMBOS.items()}
        cls.owned = {name: sorted(p for p in paths if SEAT_PATH.search(p)) for name, paths in cls.managed.items()}
        cls.scripts = {(name, script): rendered(script, *spec) for name, spec in COMBOS.items() for script in RUN_SCRIPTS}
        for name in COMBOS:
            print("\ncodex-seat gate, flag forced on, %s owns %d seat paths: %s" % (name, len(cls.owned[name]), ", ".join(cls.owned[name]) or "none"),
                  file=sys.stderr)

    def test_the_owner_gets_the_seat_files_and_both_run_scripts(self):
        owned = set(self.owned[OWNER])
        for want in (".local/bin/codex-seat-launch", ".local/bin/codex-seat-launch-lead", ".local/bin/codex-seat-launch-builder",
                     ".local/bin/codex-seat-trust", ".local/share/agent-harness/codex-seat-manifest.json",
                     ".t3/codex-seats/lead/config.toml", ".t3/codex-seats/builder/config.toml", ".t3/codex-seats/lead/hooks.json",
                     ".local/share/agent-harness/seats/codex-capabilities.json", ".local/bin/codex-hook-adapter",
                     ".local/share/agent-harness/hooks/codex_seat_protect.py", ".local/share/agent-harness/seats/mappers/codex.py"):
            with self.subTest(path=want):
                self.assertIn(want, owned)
        self.assertIn("codex-seat-skills", self.scripts[(OWNER, RUN_SCRIPTS[0])])
        self.assertIn("codex-seat-trust", self.scripts[(OWNER, RUN_SCRIPTS[1])])

    def test_no_other_profile_host_or_container_owns_a_seat_file_or_runs_a_seat_script(self):
        for name in COMBOS:
            if name == OWNER:
                continue
            with self.subTest(combo=name):
                self.assertEqual(self.owned[name], [], "a seat path is managed on %s" % name)
                for script in RUN_SCRIPTS:
                    self.assertEqual(self.scripts[(name, script)].strip(), "", "%s renders on %s" % (script, name))

    def test_the_os_override_reaches_the_render(self):
        """The OS is not a no-op in these renders: personal macOS manages paths that personal Linux does not."""
        self.assertTrue(self.managed["personal-darwin"] - self.managed["personal-linux"])


if __name__ == "__main__":
    unittest.main()
