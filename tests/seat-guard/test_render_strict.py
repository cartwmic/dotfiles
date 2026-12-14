"""The render gate's own checks: tests/profiles/render_diff.py --strict (AGENT-41 run 2, plan check 1).

The gate compares the whole target state of two source trees (chezmoi archive, both OSes, both profiles). These tests run it on a copy of this
checkout, and on copies seeded with one fault in the base copy only (the real checkout is always the head). They check that the gate passes
identical trees; reports each difference and fails unless it is expected; accepts an expected key or whole-file spec and rejects a spec for
another profile, another key, a bare target name or an unknown profile; and fails closed (exit 2) on an empty render, a template error, a
zero-byte file, a missing darwin OS marker, and a base that is not a source tree.

    python3 tests/seat-guard/test_render_strict.py -v
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RENDER = REPO / "tests" / "profiles" / "render_diff.py"
SEAT_POLICY_SOURCE = "dot_local/share/agent-harness/seats/seat_policy.py"
SEAT_POLICY = ".local/share/agent-harness/seats/seat_policy.py"  # the target path chezmoi writes it to
SEATS_SOURCE = "dot_local/share/agent-harness/seats/seats.json"
SEATS = ".local/share/agent-harness/seats/seats.json"
CONTRACT_SOURCE = "dot_local/share/agent-harness/seats/CONTRACT.md"
CONTRACT = ".local/share/agent-harness/seats/CONTRACT.md"
DARWIN_MARKER_SOURCE = "Library/LaunchAgents/local.heavy-gate-watchdog.plist.tmpl"
# The Codex seat manifest records the sha256 of every seat dependency, so a change to one of them also changes its "seats" key. That
# derived difference is expected whenever a dependency changes, and each test names it instead of treating it as unrelated.
MANIFEST = ".local/share/agent-harness/codex-seat-manifest.json"
ONE = ("--os", "linux", "--profile", "personal")


def copy_checkout(dst):
    """A real copy of this checkout's files (no .git, no bytecode): a seeded change in it cannot reach the checkout."""
    shutil.copytree(REPO, dst, symlinks=True, ignore=shutil.ignore_patterns(".git", "__pycache__"))
    return dst


def strict(base, *args):
    return subprocess.run([sys.executable, "-I", str(RENDER), "--base", str(base), "--strict", *args],
                          capture_output=True, text=True, timeout=1500)


def seed(tree, rel, text):
    path = tree / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def shown(p):
    return p.stdout[-2000:] + p.stderr[-2000:]


def unexpected(p):
    """The UNEXPECTED line of a gate run, or '' when it reports none."""
    for line in p.stderr.splitlines():
        if "UNEXPECTED differences:" in line:
            return line
    return ""


class RenderStrictGate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = Path(tempfile.mkdtemp(prefix="render-strict-"))
        cls.base = copy_checkout(cls.scratch / "base")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.scratch, ignore_errors=True)

    def base_copy(self, name):
        path = copy_checkout(self.scratch / name)
        self.addCleanup(shutil.rmtree, str(path), ignore_errors=True)  # kgate's scratch is small: each copy (about 31 MB) goes when its test ends
        return path

    def test_identical_trees_render_the_same_and_every_render_has_files(self):
        p = strict(self.base)
        self.assertEqual(p.returncode, 0, shown(p))
        self.assertIn("strict: 0 differences found in 0 targets", p.stdout)
        sizes = [line for line in p.stdout.splitlines() if " files in head, " in line]
        self.assertEqual(len(sizes), 4, "two OSes times two profiles: %r" % sizes)
        for line in sizes:
            head, base = line.split(": ", 1)[1].split(" files in head, ")
            self.assertGreater(int(head), 100, line)
            self.assertEqual(int(head), int(base.split(" ")[0]), line)

    def test_a_seeded_difference_fails_unless_it_is_expected(self):
        seeded = self.base_copy("seeded")
        with open(seeded / SEAT_POLICY_SOURCE, "a", encoding="utf-8") as f:
            f.write("\n# seeded by test_render_strict: a comment the gate must report\n")
        p = strict(seeded, *ONE)
        self.assertEqual(p.returncode, 1, shown(p))
        self.assertIn("DIFFERS personal/linux: " + SEAT_POLICY, p.stdout)
        self.assertIn("personal:" + SEAT_POLICY, unexpected(p))
        self.assertIn("personal:" + MANIFEST + ":seats", unexpected(p))  # derived: the manifest records this file's digest
        p = strict(seeded, *ONE, "--expect-differ", "personal:" + SEAT_POLICY, "--expect-differ", "personal:" + MANIFEST + ":seats")
        self.assertEqual(p.returncode, 0, shown(p))
        p = strict(seeded, *ONE, "--expect-differ", "personal:" + SEAT_POLICY, "--expect-differ", "personal:" + MANIFEST + ":seats",
                   "--expect-differ", "personal:no/such/target")
        self.assertEqual(p.returncode, 1, "an expected spec that matches no difference must fail too")
        self.assertIn("expected to differ but identical: personal:no/such/target", p.stderr)

    def test_a_key_spec_covers_only_its_key(self):
        seeded = self.base_copy("seeded-key")
        path = seeded / SEATS_SOURCE
        text = path.read_text(encoding="utf-8")
        marker = '"read-only tools: read files,'
        self.assertEqual(text.count(marker), 1, "the seeded text is in the seats file once")
        path.write_text(text.replace(marker, '"SEEDED read-only tools: read files,'), encoding="utf-8")
        p = strict(seeded, *ONE, "--expect-differ", "personal:%s:seats" % SEATS)
        self.assertEqual(p.returncode, 1, shown(p))
        self.assertIn("DIFFERS personal/linux: %s (top-level keys: tool_classes)" % SEATS, p.stdout)
        self.assertIn("personal:%s:tool_classes" % SEATS, unexpected(p))
        self.assertIn("personal:%s:seats" % MANIFEST, unexpected(p))  # derived: the manifest records seats.json's digest
        self.assertIn("expected to differ but identical: personal:%s:seats" % SEATS, p.stderr)
        p = strict(seeded, *ONE, "--expect-differ", "personal:%s:tool_classes" % SEATS, "--expect-differ", "personal:%s:seats" % MANIFEST)
        self.assertEqual(p.returncode, 0, shown(p))

    def test_a_mode_change_is_not_covered_by_a_keyed_spec(self):
        # CONTRACT.md is no template's input. The executable_ prefix makes chezmoi write the target executable (a chmod on the source does not).
        seeded = self.base_copy("seeded-mode")
        os.rename(seeded / CONTRACT_SOURCE, seeded / CONTRACT_SOURCE.replace("/CONTRACT.md", "/executable_CONTRACT.md"))
        p = strict(seeded, *ONE, "--expect-differ", "personal:%s:tool_classes" % CONTRACT)
        self.assertEqual(p.returncode, 1, shown(p))
        self.assertIn("DIFFERS personal/linux: %s (mode " % CONTRACT, p.stdout)
        self.assertIn("UNEXPECTED differences: personal:%s" % CONTRACT, p.stderr)
        self.assertIn("expected to differ but identical: personal:%s:tool_classes" % CONTRACT, p.stderr)  # a keyed spec on a non-JSON target matches nothing
        p = strict(seeded, *ONE, "--expect-differ", "personal:%s" % CONTRACT)
        self.assertEqual(p.returncode, 0, shown(p))

    def test_a_file_missing_from_one_tree_is_reported(self):
        seeded = self.base_copy("seeded-missing")
        (seeded / CONTRACT_SOURCE).unlink()
        p = strict(seeded, *ONE)
        self.assertEqual(p.returncode, 1, shown(p))
        self.assertIn("ONLY IN HEAD personal/linux: " + CONTRACT, p.stdout)
        self.assertIn("UNEXPECTED differences: personal:" + CONTRACT, p.stderr)
        p = strict(seeded, *ONE, "--expect-differ", "personal:" + CONTRACT)
        self.assertEqual(p.returncode, 0, shown(p))

    def test_a_template_error_fails_closed(self):
        seeded = self.base_copy("seeded-template")
        seed(seeded, "dot_config/seeded-template-error.tmpl", '{{ fail "seeded by test_render_strict" }}\n')
        p = strict(seeded, *ONE)
        self.assertEqual(p.returncode, 2, shown(p))
        self.assertIn("GATE FAILED: chezmoi archive failed for personal as linux", p.stderr)

    def test_an_empty_file_fails_closed(self):
        seeded = self.base_copy("seeded-empty")
        seed(seeded, "dot_config/empty_seeded-zero-byte", "")  # the empty_ prefix keeps chezmoi from dropping an empty source file
        p = strict(seeded, *ONE)
        self.assertEqual(p.returncode, 2, shown(p))
        self.assertIn("GATE FAILED: zero-byte files in the personal render as linux: .config/seeded-zero-byte", p.stderr)

    def test_a_missing_darwin_marker_source_fails_closed(self):
        seeded = self.base_copy("seeded-marker-source")
        (seeded / DARWIN_MARKER_SOURCE).unlink()  # the launchd script includes this template, so the archive itself fails
        p = strict(seeded, "--os", "darwin", "--profile", "personal")
        self.assertEqual(p.returncode, 2, shown(p))
        self.assertIn("GATE FAILED: chezmoi archive failed for personal as darwin", p.stderr)

    def test_a_darwin_marker_missing_from_its_render_fails_closed(self):
        seeded = self.base_copy("seeded-marker")
        with open(seeded / ".chezmoiignore", "a", encoding="utf-8") as f:
            f.write("\nLibrary/LaunchAgents/local.heavy-gate-watchdog.plist\n")  # ignored on darwin too: the marker is not in the render
        p = strict(seeded, "--os", "darwin", "--profile", "personal")
        self.assertEqual(p.returncode, 2, shown(p))
        self.assertIn("OS marker failed: Library/LaunchAgents/local.heavy-gate-watchdog.plist is missing from the personal render as darwin", p.stderr)

    def test_a_marker_pattern_missing_from_the_ignore_file_fails_closed(self):
        seeded = self.base_copy("seeded-pattern")
        path = seeded / ".chezmoiignore"
        lines = path.read_text(encoding="utf-8").splitlines(True)
        kept = [line for line in lines if line.strip() != "Library/LaunchAgents/local.heavy-gate-watchdog.plist"]
        self.assertEqual(len(lines) - len(kept), 1, "the darwin marker pattern is in the ignore file once")
        path.write_text("".join(kept), encoding="utf-8")
        p = strict(seeded, *ONE)
        self.assertEqual(p.returncode, 2, shown(p))
        self.assertIn("OS marker failed: .chezmoiignore does not name the darwin marker Library/LaunchAgents/local.heavy-gate-watchdog.plist as a pattern", p.stderr)

    def test_a_spec_for_another_profile_is_rejected(self):
        seeded = self.base_copy("seeded-profile")
        with open(seeded / SEAT_POLICY_SOURCE, "a", encoding="utf-8") as f:
            f.write("\n# seeded by test_render_strict: a personal-only difference\n")
        p = strict(seeded, *ONE, "--expect-differ", "axon-work-computer:" + SEAT_POLICY)
        self.assertEqual(p.returncode, 1, shown(p))
        self.assertIn("personal:" + SEAT_POLICY, unexpected(p))
        self.assertIn("expected to differ but identical: axon-work-computer:" + SEAT_POLICY, p.stderr)

    def test_a_bare_target_or_unknown_profile_in_a_spec_fails_closed(self):
        bare = strict(self.base, *ONE, "--expect-differ", SEAT_POLICY)
        self.assertEqual(bare.returncode, 2, shown(bare))
        self.assertIn("is not PROFILE:TARGET or PROFILE:TARGET:KEY", bare.stderr)
        unknown = strict(self.base, *ONE, "--expect-differ", "work:" + SEAT_POLICY)
        self.assertEqual(unknown.returncode, 2, shown(unknown))
        self.assertIn("unknown profile 'work'", unknown.stderr)

    def test_an_empty_render_fails_closed(self):
        empty = self.base_copy("empty")
        (empty / ".chezmoiignore").write_text("*\n", encoding="utf-8")  # every target ignored: the base renders nothing
        p = strict(empty, *ONE)
        self.assertEqual(p.returncode, 2, shown(p))
        self.assertIn("GATE FAILED: empty render", p.stderr)

    def test_an_unknown_profile_fails_closed(self):
        p = strict(self.base, "--profile", "work")
        self.assertEqual(p.returncode, 2, shown(p))
        self.assertIn("unknown profile work", p.stderr)

    def test_a_base_that_is_not_a_source_tree_fails_closed(self):
        not_a_tree = self.scratch / "not-a-tree"
        not_a_tree.mkdir()
        p = strict(not_a_tree, *ONE)
        self.assertEqual(p.returncode, 2, shown(p))
        self.assertIn("is not a source tree", p.stderr)


if __name__ == "__main__":
    unittest.main()
