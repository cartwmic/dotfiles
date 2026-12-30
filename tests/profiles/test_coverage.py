"""Every path that lands on one desktop profile only has a row in docs/profiles.md, and every row is still one-profile.

Runs `chezmoi managed` against the real source for personal and axon-work-computer with a minimal config
(no read-source-state hook, no secrets) and a throwaway HOME, on the network-free copy of the source from source_tree.py. Gates that also need darwin only show up on macOS;
rows marked "(macOS)" or "(Linux)" are skipped on the other OS, rows marked "(Mac mini)" or "(omarchy)" (gated on the hostname) are always skipped, and rows marked "(Windows)" are always skipped here:
chezmoi never deploys them (they are source files for a Windows install script), so no managed set can show them.
tests/profiles/test_windows_rows.py checks those rows.
"""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_tree  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
DOC = REPO / "docs/profiles.md"
PROFILES = ("personal", "axon-work-computer")
NEEDED = "reason needed (owner)"
DARWIN = sys.platform == "darwin"
LINUX = sys.platform.startswith("linux")


def managed(profile):
    return set(source_tree.managed(profile))   # a copy: shared across processes via DOTFILES_TEST_SOURCE_DIR unless CI_OLD_SUITE=1


def rows():
    """(paths, profile, os_flag, reason) for each coverage table row in docs/profiles.md (the table ends at "## Local data keys")."""
    out = []
    for line in DOC.read_text().split("\n## Local data keys")[0].splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not line.startswith("|") or len(cells) != 3 or not cells[0].startswith("`"):
            continue
        profile = cells[1].split()[0]
        if profile not in PROFILES:
            raise AssertionError("row %r: profile must be one of %s" % (line, PROFILES))
        flags = {"(macOS)": DARWIN, "(Linux)": LINUX, "(Windows)": False, "(Mac mini)": False, "(omarchy)": False}   # a host gate depends on the hostname this runs on
        runs_here = all(here for flag, here in flags.items() if flag in cells[1])   # a gate that also needs another OS cannot be checked here
        out.append((re.findall(r"`([^`]+)`", cells[0]), profile, runs_here, cells[2]))
    return out


def covers(row_path, path):
    return path == row_path or path.startswith(row_path + "/")


class CoverageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        m = {p: managed(p) for p in PROFILES}
        cls.only = {"personal": m["personal"] - m["axon-work-computer"],
                    "axon-work-computer": m["axon-work-computer"] - m["personal"]}
        cls.rows = rows()

    def test_extension_clock_tests_are_source_only(self):
        files = {"hindsight/index.test.ts"} | {
            f"learnings-monitor/{name}.test.mjs" for name in ("capture", "memory", "runtime", "worker")
        }
        for profile in PROFILES:
            installed = managed(profile)
            self.assertIn(".pi/agent/extensions/hindsight/index.ts", installed)
            self.assertEqual(installed.intersection(".pi/agent/extensions/" + f for f in files), set())

    def test_command_set_tracks_executables_and_links_but_not_data(self):
        from render_diff import check_command_diff, commands
        entries = {".local/bin/report": (0o755, b"first"),
                   ".local/bin/shortcut": ("link", "report"),
                   ".local/bin/data": (0o644, b"text"),
                   ".local/bin/helpers/tool": (0o755, b"nested")}
        self.assertEqual(commands(entries), {".local/bin/report", ".local/bin/shortcut"})
        entries[".local/bin/report"] = (0o644, b"second")
        self.assertEqual(commands(entries), {".local/bin/shortcut"})

        base_personal = {".local/bin/existing"}
        base_work = {".local/bin/shared"}
        self.assertEqual(check_command_diff([
            ("personal/linux/desktop", "personal", base_personal, base_personal | {".local/bin/brand-new"}),
            ("axon-work-computer/darwin/desktop", "axon-work-computer", base_work, base_work),
        ]), 0)
        self.assertEqual(check_command_diff([
            ("personal/linux/desktop", "personal", base_personal, base_personal),
            ("axon-work-computer/darwin/desktop", "axon-work-computer", base_work, base_work | {".local/bin/brand-new"}),
        ]), 1)
        self.assertEqual(check_command_diff([
            ("personal/linux/desktop", "personal", base_personal, base_personal),
            ("axon-work-computer/darwin/desktop", "axon-work-computer", base_work, base_work | {".local/bin/existing"}),
        ]), 1)
        self.assertEqual(check_command_diff([
            ("personal/linux/desktop", "personal", base_personal, set()),
            ("axon-work-computer/darwin/desktop", "axon-work-computer", base_work, base_work),
        ]), 1)

    def test_table_parses(self):
        self.assertTrue(self.rows, "no rows found in %s" % DOC)
        for paths, _, _, reason in self.rows:
            self.assertTrue(paths and reason, paths)

    def test_every_one_profile_path_has_a_row(self):
        missing = sorted("%s: %s" % (profile, p) for profile, paths in self.only.items() for p in paths
                         if not any(rp == profile and any(covers(x, p) for x in xs) for xs, rp, _, _ in self.rows))
        self.assertEqual(missing, [], "one-profile paths with no row in docs/profiles.md (add a row with the reason)")

    def test_every_row_is_still_one_profile(self):
        stale, skipped = [], 0
        for paths, profile, runs_here, _ in self.rows:
            if not runs_here:
                skipped += 1
                continue
            stale += ["%s: %s" % (profile, x) for x in paths if not any(covers(x, p) for p in self.only[profile])]
        if skipped:
            print("\nprofiles: skipped %d (macOS, Linux or Windows) rows that this OS cannot check" % skipped, file=sys.stderr)
        self.assertEqual(stale, [], "rows in docs/profiles.md whose path is gone or no longer one-profile")

    def test_reasons_needed_are_counted(self):
        n = sum(1 for *_, reason in self.rows if reason == NEEDED)
        print("\nprofiles: %d of %d rows say %r" % (n, len(self.rows), NEEDED), file=sys.stderr)

    def test_render_diff_includes_scripts_files_in_templates(self):
        import shutil
        import tempfile
        from render_diff import HEAD, home_for, render, target_state
        import source_tree
        tmpl = (HEAD / "run_onchange_after_47_install-gh-wrapper.sh.tmpl").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "chezmoi.yaml"
            cfg.write_text("{}\n")
            base_out = render(HEAD, tmpl, "axon-work-computer", "darwin", home_for("darwin"), cfg)
            self.assertIn("gh_policy.py", base_out)
            self.assertNotIn(str(HEAD), base_out)

            # Copy source_tree and edit a file under scripts/gh-wrapper-lib/ to prove both render() and strict target_state() detect the change.
            src_a = source_tree.source_for(HEAD)
            src_b = root / "src_b"
            shutil.copytree(src_a, src_b, symlinks=True)
            target_py = src_b / "scripts/gh-wrapper-lib/gh_policy.py"
            target_py.write_text(target_py.read_text(encoding="utf-8") + "\n# render-diff-probe\n", encoding="utf-8")

            edited_out = render(src_b, tmpl, "axon-work-computer", "darwin", home_for("darwin"), cfg)
            self.assertNotEqual(base_out, edited_out)
            self.assertNotIn(str(src_b), edited_out)

            state_a = target_state(src_a, "darwin", "axon-work-computer", cfg, root)
            state_b = target_state(src_b, "darwin", "axon-work-computer", cfg, root)
            key = "47_install-gh-wrapper.sh"
            self.assertIn(key, state_a)
            self.assertIn(key, state_b)
            self.assertNotEqual(state_a[key], state_b[key])
            self.assertNotIn(str(src_b).encode("utf-8"), state_b[key][1])


if __name__ == "__main__":
    unittest.main()
