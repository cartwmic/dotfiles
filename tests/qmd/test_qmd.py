"""QMD install, collections and skill (docs/qmd.md). No qmd binary needed: renders the real chezmoi source.

The real-qmd proof (index, search, hybrid query, byte-identical index.yml) is tests/qmd/proof.sh; it needs the models and is not run in CI.
"""
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_slice  # noqa: E402  (execute-template reads a slice of the source: only the templates its text reaches)
import source_tree  # noqa: E402  (the repo's source with its archive URLs pointed at local stand-ins: chezmoi downloads nothing)
PIN = REPO / "dot_config/mise/conf.d/qmd.toml"
INDEX = REPO / "dot_config/qmd/index.yml.tmpl"
SKILL = REPO / "dot_local/share/agent-harness/canonical/skills/searching-with-qmd/SKILL.md.tmpl"
BOOTSTRAP = REPO / "run_onchange_after_10_mise_bootstrap.sh.tmpl"

DESKTOP = [  # personal and axon-work-computer; Termux gets none
    ".config/mise/conf.d/qmd.toml",
    ".config/qmd/index.yml",
    ".config/qmd/refresh.conf",
    ".local/bin/qmd-refresh",
    ".local/bin/qmd-export",
    ".local/share/agent-harness/canonical/skills/searching-with-qmd/SKILL.md",
]
# What qmd 2.8.3 itself writes as the models block; the template carries it so qmd leaves the file byte-identical.
MODELS = """models:
  embed: hf:ggml-org/embeddinggemma-300M-GGUF/embeddinggemma-300M-Q8_0.gguf
  generate: hf:tobil/qmd-query-expansion-1.7B-gguf/qmd-query-expansion-1.7B-q4_k_m.gguf
  rerank: hf:ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF/qwen3-reranker-0.6b-q8_0.gguf
"""


class Chezmoi:
    """chezmoi against the repo with a minimal config (no read-source-state hook) and a throwaway HOME."""

    def __init__(self, profile):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.cfg = Path(self.tmp.name) / "chezmoi.yaml"
        self.cfg.write_text("data:\n  profile: %s\n" % profile)
        self.env = source_tree.chezmoi_env(self.home)

    def run(self, *args, stdin=None):
        source = source_slice.source_for(stdin) if args[0] == "execute-template" else source_tree.source()
        r = subprocess.run(["chezmoi", "--source", str(source), "--config", str(self.cfg), "--config-format", "yaml",
                            "--destination", str(self.home), *args],
                           input=stdin, capture_output=True, text=True, env=self.env, timeout=120)
        self.last = r
        if r.returncode:
            raise AssertionError("chezmoi %s failed: %s" % (args, r.stderr))
        return r.stdout

    def close(self):
        self.tmp.cleanup()


class PinTest(unittest.TestCase):
    def test_exact_pin_and_nothing_else(self):
        cfg = tomllib.loads(PIN.read_text())
        self.assertEqual(cfg, {"tools": {"npm:@tobilu/qmd": "2.8.3"}})
        self.assertRegex(cfg["tools"]["npm:@tobilu/qmd"], r"^\d+\.\d+\.\d+$")

    def test_pin_is_not_in_the_shared_mise_config(self):
        # The shared config.toml reaches the work and Termux profiles; only the personal-only conf.d file may name qmd.
        self.assertNotIn("qmd", (REPO / "dot_config/mise/config.toml").read_text().lower())


class ProfileMatrixTest(unittest.TestCase):
    def managed(self, profile):
        c = Chezmoi(profile)
        try:
            return set(c.run("managed").split())
        finally:
            c.close()

    def test_personal_and_work_get_the_files(self):
        for profile in ("personal", "axon-work-computer"):
            m = self.managed(profile)
            for p in DESKTOP:
                self.assertIn(p, m, profile)

    def test_the_same_qmd_files_land_on_both_desktop_profiles(self):
        # Work is not a subset or a variant: the pin, the scripts and the skill are identical, only index.yml.tmpl renders differently.
        # The Linux-only systemd timer, its loader and its check script (personal Linux, docs/qmd.md "Linux timer") are the one intended difference.
        linux_only = ("qmd-refresh.service", "qmd-refresh.timer", "qmd_refresh_systemd", "qmd_refresh_check")
        pick = lambda m: sorted(p for p in m if "qmd" in p and not any(x in p for x in linux_only))
        self.assertEqual(pick(self.managed("personal")), pick(self.managed("axon-work-computer")))

    def test_the_neighbouring_personal_only_ignores_still_hold_on_work(self):
        # The QMD lines once shared an ignore block with these; widening that block to work would have deployed them.
        m = self.managed("axon-work-computer")
        for prefix in (".local/user_scripts/configure_rustdesk.sh", ".pi/agent/extensions/openrouter-gate",
                       ".pi/agent/extensions/claude-compat-guard", ".pi/agent/extensions/pi-codex-fast.json",
                       ".pi/agent/extensions/auto-session-name.json"):
            self.assertEqual([p for p in m if p.startswith(prefix)], [], prefix)

    def test_termux_gets_nothing(self):
        m = self.managed("termux")
        self.assertEqual([p for p in m if "qmd" in p], [])

    def test_bootstrap_script_hashes_the_pin_on_personal_and_work_only(self):
        # A hash line on Termux would rerun its bootstrap once for a file it never gets; on the others it is what makes mise install run.
        outs = {}
        for profile in ("personal", "axon-work-computer", "termux"):
            c = Chezmoi(profile)
            try:
                outs[profile] = c.run("execute-template", stdin=BOOTSTRAP.read_text())
            finally:
                c.close()
        self.assertRegex(outs["personal"], r"# Hash \(personal-only QMD pin\): [0-9a-f]{64}\n")
        self.assertRegex(outs["axon-work-computer"], r"# Hash \(work QMD pin\): [0-9a-f]{64}\n")
        self.assertEqual(re.search(r"QMD pin\): ([0-9a-f]{64})", outs["personal"]).group(1),
                         re.search(r"QMD pin\): ([0-9a-f]{64})", outs["axon-work-computer"]).group(1))
        self.assertNotIn("QMD", outs["termux"])
        # The hash block sits between "# Hash:" and the blank line; off personal that gap must be unchanged, or the script reruns.
        self.assertRegex(outs["termux"], r"# Hash: [0-9a-f]{64}\n\nset -eu")


class IndexTemplateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        c = Chezmoi("personal")
        cls.home = c.home
        try:
            cls.out = c.run("execute-template", stdin=INDEX.read_text())
        finally:
            c.close()

    def test_is_in_the_format_qmd_writes_back(self):
        # qmd rewrites index.yml on every run: comments and blank lines vanish and a models block is appended.
        # If the managed file differed, chezmoi would flag it as drifted after the first qmd call.
        lines = self.out.splitlines()
        self.assertFalse([l for l in lines if l.lstrip().startswith("#")], "comments are dropped by qmd")
        self.assertFalse([l for l in lines if not l.strip()], "blank lines are dropped by qmd")
        self.assertFalse([l for l in lines if "\t" in l])
        self.assertTrue(self.out.endswith(MODELS))
        self.assertTrue(lines[0].startswith("global_context: "))
        self.assertEqual(lines[1], "collections:")

    def test_collections(self):
        names = re.findall(r"^  ([a-z0-9-]+):$", self.out.split("models:")[0], re.M)
        self.assertEqual(names[:3], ["notes", "notes-internal", "repo-dotfiles"])
        self.assertEqual(names[-6:], ["sessions", "claude-sessions", "codex-sessions", "cursor-sessions", "antigravity-sessions", "recaps"])
        for n in names:
            self.assertTrue(n in ("notes", "notes-internal", "requests", "sessions", "claude-sessions", "codex-sessions", "cursor-sessions", "antigravity-sessions", "recaps") or n.startswith("repo-"), n)
        self.assertEqual(len(names), len(set(names)))
        home = str(self.home)
        # qmd does not follow links: `notes` reads the real directory on the Workshop SSD, `notes-internal` the ~/tmp that has not moved.
        self.assertIn("  notes:\n    path: /Volumes/Workshop/macbook/tmp-home\n    pattern: \"*/*.md\"", self.out)
        self.assertIn("  notes-internal:\n    path: %s/tmp\n    pattern: \"*/*.md\"" % home, self.out)
        self.assertIn("    path: %s/.local/share/chezmoi\n" % home, self.out)
        self.assertIn("    path: %s/.local/share/qmd-corpus/sessions\n" % home, self.out)
        self.assertIn("    path: %s/.local/share/qmd-corpus/recaps\n" % home, self.out)
        self.assertIn("    path: %s/.local/share/qmd-corpus/claude-sessions\n" % home, self.out)
        self.assertIn("    path: %s/.local/share/qmd-corpus/codex-sessions\n" % home, self.out)
        self.assertIn("    path: %s/.local/share/qmd-corpus/cursor-sessions\n" % home, self.out)
        self.assertIn("    path: %s/.local/share/qmd-corpus/antigravity-sessions\n" % home, self.out)

    def test_masks_and_contexts(self):
        # Parse each collection block; a wrong mask would silently index nothing (or everything).
        # includeByDefault: false (ask #1452) sits last in a block, where qmd itself writes it (checked against a scratch qmd 2.8.3: it round-trips byte for byte).
        blocks = re.findall(r"^  ([a-z0-9-]+):\n    path: (.*)\n    pattern: (.*)\n    context:\n      /: (.*)(\n    includeByDefault: false)?$",
                            self.out.split("\nmodels:")[0], re.M)
        by = {b[0]: b for b in blocks}
        self.assertEqual([b[0] for b in blocks if b[4]],
                         ["requests", "sessions", "claude-sessions", "codex-sessions", "cursor-sessions", "antigravity-sessions"],
                         "requests and session transcripts are left out of a plain search")
        self.assertEqual(self.out.count("includeByDefault"), 6)
        self.assertEqual(len(blocks), len(re.findall(r"^    path: ", self.out, re.M)), "every block parsed")
        self.assertEqual(by["requests"][1:3], (str(self.home / ".local/share/qmd-corpus/requests"), '"*.md"'))
        self.assertEqual(by["notes"][2], '"*/*.md"')
        self.assertEqual(by["notes-internal"][2], '"*/*.md"')
        self.assertEqual(by["sessions"][2], '"**/*.md"')
        self.assertEqual(by["recaps"][2], '"**/*.md"')
        self.assertEqual(by["claude-sessions"][2], '"**/*.md"')
        self.assertEqual(by["codex-sessions"][2], '"**/*.md"')
        self.assertEqual(by["cursor-sessions"][2], '"**/*.md"')
        self.assertEqual(by["antigravity-sessions"][2], '"**/*.md"')
        self.assertEqual(by["repo-dotfiles"][2], '"**/README.md,**/AGENTS.md,docs/**/*.md"')
        for name, _path, pattern, ctx, _excluded in blocks:
            if name.startswith("repo-"):
                self.assertEqual(pattern, '"**/README.md,**/AGENTS.md,docs/**/*.md"', name)
            self.assertTrue(ctx.strip(), name)

    def test_repo_collections_exist_only_for_checkouts_present(self):
        self.assertNotIn("repo-coordinator", self.out)   # retired on personal, although the folder stays on disk
        for name in ("retro", "loop-engine", "cartwmic-homelab-v2", "budget-steward"):
            present = Path("/Volumes/Workshop/macbook/git", name).exists()
            self.assertEqual("  repo-%s:\n" % name in self.out, present, name)

    def test_every_path_is_absolute_and_every_collection_has_a_context(self):
        paths = re.findall(r"^    path: (.*)$", self.out, re.M)
        self.assertTrue(paths)
        self.assertTrue(all(p.startswith("/") for p in paths), paths)
        self.assertEqual(len(re.findall(r"^    context:$", self.out, re.M)), len(paths))


class WorkIndexTemplateTest(unittest.TestCase):
    """The work Mac has its own ~/.pi sessions and recaps and its own checkouts (under ~/git); it has no ~/tmp notes unless it makes them."""

    def render(self, profile="axon-work-computer", dirs=()):
        c = Chezmoi(profile)
        try:
            for d in dirs:
                (c.home / d).mkdir(parents=True)
            return c.run("execute-template", stdin=INDEX.read_text()), str(c.home)
        finally:
            c.close()

    @staticmethod
    def names(out):
        return re.findall(r"^  ([a-z0-9-]+):$", out.split("models:")[0], re.M)

    def test_a_bare_work_home_gets_dotfiles_all_sessions_and_recaps(self):
        out, home = self.render()
        self.assertEqual(self.names(out), ["repo-dotfiles", "sessions", "claude-sessions", "codex-sessions", "recaps"])
        self.assertNotIn("cursor-sessions", out)
        self.assertNotIn("antigravity-sessions", out)
        self.assertNotIn("  requests:", out)
        self.assertEqual(out.count("includeByDefault"), 3)
        self.assertTrue(out.startswith('global_context: "Michael\'s agent work: design notes, repo docs, Pi session recaps and Pi, Claude Code and Codex sessions"\n'))
        self.assertIn("    path: %s/.local/share/qmd-corpus/sessions\n" % home, out)
        self.assertTrue(out.endswith(MODELS))
        self.assertFalse([l for l in out.splitlines() if not l.strip() or l.lstrip().startswith("#")])

    def test_work_notes_only_when_the_folder_exists(self):
        out, home = self.render(dirs=["tmp"])
        self.assertEqual(self.names(out)[0], "notes")
        self.assertIn("    path: %s/tmp\n    pattern: \"*/*.md\"" % home, out)

    def test_work_checkouts_are_the_coordinator_work_dir_and_retro_under_home_git(self):
        out, home = self.render(dirs=["coordinator-work", "git/retro", "git/unrelated"])
        self.assertEqual(self.names(out), ["repo-dotfiles", "repo-coordinator", "repo-retro", "sessions", "claude-sessions", "codex-sessions", "recaps"])
        self.assertIn("    path: %s/coordinator-work\n" % home, out)
        self.assertIn("    path: %s/git/retro\n" % home, out)
        self.assertNotIn("unrelated", out)
        self.assertNotIn("/Volumes/Workshop", out)

    def test_work_ignores_a_coordinator_under_home_git(self):
        out, _ = self.render(dirs=["git/coordinator"])
        self.assertNotIn("repo-coordinator", out)

    def test_work_never_lists_the_personal_only_repos(self):
        out, _ = self.render(dirs=["git/loop-engine", "git/budget-steward", "git/cartwmic-homelab-v2"])
        self.assertEqual(self.names(out), ["repo-dotfiles", "sessions", "claude-sessions", "codex-sessions", "recaps"])

    def test_personal_has_both_notes_collections_without_a_tmp_folder(self):
        # Static on purpose: ~/tmp stays a real directory of links (docs/agent-scratch.md), so nothing depends on its state.
        out, _ = self.render("personal")
        self.assertEqual(self.names(out)[:3], ["notes", "notes-internal", "repo-dotfiles"])

    def test_work_never_gets_notes_internal(self):
        out, _ = self.render(dirs=["tmp"])
        self.assertNotIn("notes-internal", out)


class SkillTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rendered = {}
        for profile in ("personal", "axon-work-computer"):
            c = Chezmoi(profile)
            try:
                cls.rendered[profile] = c.run("execute-template", stdin=SKILL.read_text())
            finally:
                c.close()
        cls.text = cls.rendered["personal"]

    def test_frontmatter(self):
        for profile, text in self.rendered.items():
            with self.subTest(profile=profile):
                m = re.match(r"---\nname: (.+)\ndescription: (.+)\n---\n", text)
                self.assertTrue(m)
                self.assertEqual(m.group(1), SKILL.parent.name)
                self.assertRegex(m.group(1), r"^[a-z0-9]+(-[a-z0-9]+)*$")
                self.assertLessEqual(len(m.group(2)), 1024)

    def test_it_stays_short_and_static(self):
        for profile, text in self.rendered.items():
            with self.subTest(profile=profile):
                self.assertLessEqual(len(text.splitlines()), 30)
                self.assertLessEqual(len(text), 2600)
                # No dates, versions or counts that would go stale.
                self.assertNotRegex(text, r"2\d{3}-\d\d-\d\d(?!/<)")

    def test_it_is_keyword_only_and_names_the_full_path_and_the_fallback(self):
        # ask #1452: keyword-only. Run by full path; reword; then add the transcript collections; never query or vsearch.
        t = self.rendered["personal"]
        self.assertLess(t.index("-c requests"), t.index("**Search:**"))
        self.assertIn('~/.local/bin/qmd search "', t)
        self.assertRegex(t, r"(?i)reword")
        self.assertIn("-c sessions -c claude-sessions -c codex-sessions -c cursor-sessions -c antigravity-sessions", t)
        self.assertLess(t.index("Reword"), t.index("-c sessions -c claude-sessions -c codex-sessions -c cursor-sessions -c antigravity-sessions"))
        self.assertRegex(t, r"Never run `qmd query` or `qmd vsearch`")
        self.assertNotRegex(t, r"(?i)semantic search\)|keyword plus semantic|the default:|5-28 s")
        self.assertNotIn('qmd query "', t)
        self.assertNotIn('qmd vsearch "', t)

    def test_work_profile_skill_keeps_only_the_three_work_collections(self):
        # qmd 2.8.3 exits 1 on the first unknown -c collection, and the work profile keeps its existing SKILL.md unchanged.
        w = self.rendered["axon-work-computer"]
        self.assertIn("-c sessions -c claude-sessions -c codex-sessions", w)
        self.assertNotIn("cursor-sessions", w)
        self.assertNotIn("antigravity-sessions", w)
        self.assertNotIn("Main", w)
        self.assertIn("Find his: `~/.local/bin/qmd search ownerturn -c claude-sessions -c codex-sessions`.", w)

    def test_the_description_says_keyword_only_and_not_semantic(self):
        for profile, text in self.rendered.items():
            with self.subTest(profile=profile):
                desc = re.match(r"---\nname: .+\ndescription: (.+)\n---\n", text).group(1)
                self.assertRegex(desc, r"(?i)keyword")
                self.assertRegex(desc, r"(?i)no semantic search")
                self.assertNotRegex(desc, r"(?i)keyword plus semantic")

    def test_it_does_not_hand_out_heavy_or_unbuilt_commands(self):
        for profile, text in self.rendered.items():
            with self.subTest(profile=profile):
                self.assertRegex(text, r"Do not run `qmd update`, `qmd embed`, `qmd pull` or `qmd mcp`")
                self.assertIn("run `qmd-refresh` only if they ask", text)
                self.assertNotRegex(text, r"(?i)qmd-refresh (--|\n)")  # no flags handed out; only the bare name and `status`
                self.assertNotRegex(text, r"(?i)primer|inject")


class DocTest(unittest.TestCase):
    def test_readme_links_the_doc_and_doc_exists(self):
        self.assertTrue((REPO / "docs/qmd.md").is_file())
        self.assertIn("docs/qmd.md", (REPO / "README.md").read_text())


if __name__ == "__main__":
    unittest.main()
