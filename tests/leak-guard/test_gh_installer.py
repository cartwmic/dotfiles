"""The chezmoi step that installs the gh wrapper on every desktop profile (run_onchange_after_47_install-gh-wrapper.sh.tmpl), and a journey through what it installs.

Renders the real template with `chezmoi execute-template` against a throwaway config, then runs the rendered script with a throwaway HOME. The data is
invented ("fooco-dev/guarded" is a pretend guarded repository, "fooco" a pretend employer term).
"""
import functools
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_gh_wrapper import CLEAN, FAKE_GH, GUARD, GUARDED, HARNESS_MARKERS, LIB, PLANTED, script_copy
from test_leak_guard import FAKE_CLAUDE
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
import source_slice  # noqa: E402  (execute-template reads a slice of the source: only the files the template reaches)

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "run_onchange_after_47_install-gh-wrapper.sh.tmpl"
OLD_MARK = "# leak-guard gh wrapper (managed by chezmoi; old)\n"
DATA = '  leakGuard:\n    terms: ["fooco"]\n    context: "Fooco is the pretend employer."\n    repos:\n      - "%s"\n' % GUARDED


def render(tmp, data, profile="axon-work-computer", home=None):
    """The installer script for a profile and leakGuard/ghBudget data. The text depends on those and the template alone (it names no path under
    the home folder), so each pair is rendered once per process; `tmp` and `home` stay in the signature for the callers."""
    return _render(data, profile, TEMPLATE.read_text())


@functools.cache
def _render(data, profile, template):
    with tempfile.TemporaryDirectory(prefix="gi-render-") as scratch:
        cfg = Path(scratch) / "chezmoi.yaml"
        cfg.write_text("data:\n  profile: %s\n%s" % (profile, data))
        (Path(scratch) / "home").mkdir()
        return subprocess.run(["chezmoi", "--source", str(source_slice.source_for(template)), "--config", str(cfg), "--config-format", "yaml", "--destination", str(Path(scratch) / "home"),
                               "execute-template"], input=template, capture_output=True, text=True,
                              env=dict(os.environ, HOME=str(Path(scratch) / "home")), timeout=60)


def run_script(tmp, script, home):
    path = tmp / "script.sh"
    path.write_text(script)
    return subprocess.run(["sh", str(path)], capture_output=True, text=True, env=dict(os.environ, HOME=str(home)), timeout=30)


LIB_FILES = sorted(p.name for p in LIB.glob("*.py"))


class GhInstaller(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gi-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.base = self.home / ".local" / "share" / "gh-wrapper"
        self.bin = self.base / "bin"
        self.conf = self.home / ".config" / "mise" / "conf.d" / "gh-wrapper.toml"

    def install(self, data="", profile="personal"):
        done = render(self.tmp, data, profile=profile)
        self.assertEqual(done.returncode, 0, done.stderr)
        ran = run_script(self.tmp, done.stdout, self.home)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        return ran

    def budget(self):
        return (self.home / ".config" / "gh-wrapper" / "budget").read_text()

    def test_every_desktop_profile_installs_the_wrapper_the_lib_and_the_mise_file(self):
        for profile, data in (("personal", ""), ("axon-work-computer", ""), ("axon-work-computer", DATA)):
            with self.subTest(profile=profile, data=bool(data)):
                shutil.rmtree(self.home)
                self.home.mkdir()
                self.install(data, profile)
                gh = self.bin / "gh"
                self.assertEqual(gh.read_text(), (ROOT / "scripts/gh-wrapper").read_text())
                self.assertEqual(stat.S_IMODE(gh.stat().st_mode), 0o755)
                self.assertEqual(sorted(p.name for p in (self.base / "lib").iterdir()), LIB_FILES)
                for name in LIB_FILES:
                    source = (LIB / name).read_text()
                    if (name, profile) == ("gh_policy.py", "personal"):
                        source = source.replace('"issue create": "issue-form", "issue new": "issue-form", ', "")
                        source = source.replace("`issue-open` (Problem, Wanted, Done when, one kind label)", "`issue-open`")
                        self.assertNotIn('"issue-form"', source)
                        self.assertNotIn("one kind label)", source)
                    if name in ("gh_comment_check.py", "gh_comment.py") and profile != "personal":      # the private-words check and snapshot cleanup are personal only
                        source = re.sub(r"# --- private-words: personal only \(begin\) ---\n.*?# --- private-words: personal only \(end\) ---\n", "", source, flags=re.S)
                        self.assertNotIn("private_words", source)
                        self.assertNotIn("def after", source)
                    self.assertEqual((self.base / "lib" / name).read_text(), source)
                conf = self.conf.read_text()
                self.assertIn("[env]", conf)
                self.assertIn('_.path = ["%s"]' % self.bin, conf)
                self.assertFalse((self.home / ".local" / "bin" / "gh").exists())
        self.assertIn("gh_classify.py", LIB_FILES)

    def test_termux_gets_nothing(self):
        done = render(self.tmp, "", profile="termux")
        self.assertEqual((done.returncode, done.stdout.strip()), (0, ""), done.stderr)

    def test_the_budget_file_is_on_for_personal_off_for_work_and_the_data_overrides_it(self):
        for profile, data, want in (("personal", "", "on"), ("axon-work-computer", "", "off"), ("personal", "  ghBudget:\n    enabled: false\n", "off"),
                                    ("axon-work-computer", "  ghBudget:\n    enabled: true\n", "on")):
            with self.subTest(profile=profile, data=data):
                self.install(data, profile)
                self.assertEqual(self.budget(), want + "\n")

    def test_the_policy_file_is_on_for_personal_and_off_for_work_whatever_the_budget_data_says(self):
        for profile, data, want in (("personal", "", "on"), ("axon-work-computer", "", "off"), ("personal", "  ghBudget:\n    enabled: false\n", "on"),
                                    ("axon-work-computer", "  ghBudget:\n    enabled: true\n", "off")):
            with self.subTest(profile=profile, data=data):
                self.install(data, profile)
                self.assertEqual((self.home / ".config" / "gh-wrapper" / "policy").read_text(), want + "\n")

    def test_the_shartifacts_link_file_is_on_for_work_and_off_for_personal(self):
        for profile, data, want in (("personal", "", "off"), ("axon-work-computer", "", "on"), ("personal", "  ghBudget:\n    enabled: false\n", "off"),
                                    ("axon-work-computer", "  ghBudget:\n    enabled: true\n", "on")):
            with self.subTest(profile=profile, data=data):
                self.install(data, profile)
                self.assertEqual((self.home / ".config" / "gh-wrapper" / "shartifacts-link").read_text(), want + "\n")

    def test_an_issue_by_hand_needs_no_headings_and_no_label_on_personal(self):
        self.install()
        real = self.tmp / "real"
        real.mkdir()
        (real / "gh").write_text("#!/bin/sh\necho real gh: \"$@\"\n")
        (real / "gh").chmod(0o755)
        env = {"HOME": str(self.home), "PATH": "%s:%s:/usr/bin:/bin" % (self.bin, real)}
        run = lambda *args: subprocess.run([str(self.bin / "gh"), *args], capture_output=True, text=True, env=env, timeout=60)
        done = run("issue", "create", "--title", "t", "--body", "just a sentence")
        self.assertEqual((done.returncode, done.stdout), (0, "real gh: issue create --title t --body just a sentence\n"), done.stderr)
        self.assertIn("squash only", run("pr", "merge", "5", "--merge").stderr)

    def test_bad_budget_data_fails_the_render(self):
        for bad in ("  ghBudget: true\n", "  ghBudget:\n    enabled: yes please\n", "  ghBudget:\n    enabled: 1\n", "  ghBudget:\n    floor: 600\n"):
            with self.subTest(bad):
                done = render(self.tmp, bad)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("ghBudget", done.stderr)

    def test_the_repos_file_is_written_on_the_work_profile_only_and_with_repos(self):
        self.install(DATA, "axon-work-computer")
        repos = self.home / ".config" / "leak-guard" / "repos"
        self.assertEqual(repos.read_text(), GUARDED + "\n")
        self.assertEqual(stat.S_IMODE(repos.stat().st_mode), 0o600)
        shutil.rmtree(self.home)
        self.home.mkdir()
        self.install(DATA, "personal")      # the leakGuard data is the work profile's: another profile ignores it
        self.assertFalse((self.home / ".config" / "leak-guard").exists())

    def test_empty_or_missing_repos_still_install_the_wrapper_and_print_a_notice_on_the_work_profile(self):
        for data in (DATA.replace('    repos:\n      - "%s"\n' % GUARDED, "    repos: []\n"), DATA.replace('    repos:\n      - "%s"\n' % GUARDED, "")):
            with self.subTest(data):
                ran = self.install(data, "axon-work-computer")
                self.assertIn("NOTICE: leakGuard.repos is empty or missing", ran.stderr)
                self.assertTrue((self.bin / "gh").exists())
                self.assertFalse((self.home / ".config" / "leak-guard").exists())
        shutil.rmtree(self.home)
        self.home.mkdir()
        self.assertEqual(self.install("", "axon-work-computer").stderr, "")      # no leakGuard data at all: nothing to say

    def test_a_gh_that_is_not_ours_at_the_wrapper_path_is_left_alone_with_a_warning(self):
        self.bin.mkdir(parents=True)
        (self.bin / "gh").write_text("#!/bin/sh\necho mine\n")
        ran = self.install()
        self.assertEqual((self.bin / "gh").read_text(), "#!/bin/sh\necho mine\n")
        self.assertIn("already exists and is not the gh wrapper's", ran.stderr)
        self.assertIn("NOT installed", ran.stderr)

    def test_a_mise_file_that_is_not_ours_is_left_alone_with_a_warning(self):
        self.conf.parent.mkdir(parents=True)
        self.conf.write_text("[env]\nFOO = 'mine'\n")
        ran = self.install()
        self.assertEqual(self.conf.read_text(), "[env]\nFOO = 'mine'\n")
        self.assertIn("already exists and is not the gh wrapper's", ran.stderr)
        self.assertTrue((self.bin / "gh").exists())

    def test_an_existing_gh_in_the_home_local_bin_is_never_touched(self):
        (self.home / ".local" / "bin").mkdir(parents=True)
        (self.home / ".local" / "bin" / "gh").write_text("#!/bin/sh\necho mine\n")
        self.install()
        self.assertEqual((self.home / ".local" / "bin" / "gh").read_text(), "#!/bin/sh\necho mine\n")

    def test_changed_data_rewrites_the_repos_file_and_our_own_wrapper_and_lib_are_replaced(self):
        for repo in ("fooco-dev/guarded", "fooco-dev/other"):
            self.install(DATA.replace(GUARDED, repo), "axon-work-computer")
            self.assertEqual((self.home / ".config" / "leak-guard" / "repos").read_text(), repo + "\n")
        (self.bin / "gh").write_text("# gh wrapper (managed by chezmoi; old)\nold\n")
        (self.base / "lib" / "gh_classify.py").write_text("old\n")
        (self.base / "lib" / "gh_gone.py").write_text("a layer this version no longer ships\n")
        self.install(DATA, "axon-work-computer")
        self.assertEqual((self.bin / "gh").read_text(), (ROOT / "scripts/gh-wrapper").read_text())
        self.assertEqual(sorted(p.name for p in (self.base / "lib").iterdir()), LIB_FILES)
        self.assertEqual((self.base / "lib" / "gh_classify.py").read_text(), (LIB / "gh_classify.py").read_text())

    def test_the_old_leak_guard_install_is_removed_when_it_carries_the_old_mark(self):
        old = self.home / ".local" / "share" / "leak-guard" / "bin"
        oldconf = self.home / ".config" / "mise" / "conf.d" / "leak-guard-gh.toml"
        old.mkdir(parents=True)
        (old / "gh").write_text("#!/usr/bin/env python3\n# leak-guard gh wrapper (managed by chezmoi; run_onchange_after_47_install-leak-guard-gh).\n")
        oldconf.parent.mkdir(parents=True)
        oldconf.write_text("# leak-guard gh wrapper (managed by chezmoi; run_onchange_after_47_install-leak-guard-gh)\n[env]\n_.path = [\"x\"]\n")
        self.install(DATA, "axon-work-computer")
        self.assertFalse((self.home / ".local" / "share" / "leak-guard").exists())
        self.assertFalse(oldconf.exists())
        self.assertTrue((self.bin / "gh").exists())

    def test_an_old_path_file_without_the_old_mark_is_left_alone(self):
        old = self.home / ".local" / "share" / "leak-guard" / "bin"
        old.mkdir(parents=True)
        (old / "gh").write_text("#!/bin/sh\necho mine\n")
        self.install(DATA, "axon-work-computer")
        self.assertEqual((old / "gh").read_text(), "#!/bin/sh\necho mine\n")

    def test_the_old_install_stays_when_the_new_wrapper_could_not_be_installed(self):
        old = self.home / ".local" / "share" / "leak-guard" / "bin"
        old.mkdir(parents=True)
        (old / "gh").write_text("# leak-guard gh wrapper (managed by chezmoi; old)\n")
        self.bin.mkdir(parents=True)
        (self.bin / "gh").write_text("#!/bin/sh\necho mine\n")
        self.install(DATA, "axon-work-computer")
        self.assertTrue((old / "gh").exists())

    def test_bad_repos_data_fails_the_render(self):
        for bad in ('    repos: "fooco-dev/guarded"\n', "    repos: [1]\n", '    repos: ["noslash"]\n', '    repos: ["a/b/c/d"]\n'):
            with self.subTest(bad):
                done = render(self.tmp, DATA.replace('    repos:\n      - "%s"\n' % GUARDED, bad), profile="axon-work-computer")
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("leakGuard.repos", done.stderr)


class GhJourney(unittest.TestCase):
    """The installer, then the installed wrapper first on PATH, a fake real gh, a fake claude and the real leak-guard."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gj-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        (self.home / ".config" / "leak-guard").mkdir(parents=True)
        (self.home / ".local" / "bin").mkdir(parents=True)
        self.fake, self.realbin, self.cbin = self.tmp / "fake", self.tmp / "realbin", self.tmp / "cbin"
        for d in (self.fake, self.realbin, self.cbin):
            d.mkdir()
        (self.home / ".config" / "leak-guard" / "terms").write_text("fooco\nbar.*baz\n")
        (self.home / ".config" / "leak-guard" / "context").write_text("Fooco is the pretend employer.\n")
        script_copy(GUARD, self.home / ".local" / "bin" / "leak-guard")
        (self.realbin / "gh").write_text(FAKE_GH)
        (self.realbin / "gh").chmod(0o755)
        (self.cbin / "claude").write_text(FAKE_CLAUDE)
        (self.cbin / "claude").chmod(0o755)
        ran = run_script(self.tmp, render(self.tmp, DATA).stdout, self.home)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.cwd = self.tmp / "work"
        self.cwd.mkdir()
        subprocess.run(["git", "-C", str(self.cwd), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.cwd), "remote", "add", "origin", "git@github.com:%s.git" % GUARDED], check=True)
        self.path = "%s:%s:%s:/usr/bin:/bin" % (self.home / ".local" / "share" / "gh-wrapper" / "bin", self.realbin, self.cbin)

    def gh(self, *args):
        env = {k: v for k, v in os.environ.items() if k not in ("LEAK_GUARD_BIN", "LEAK_GUARD_SKIP", "GH_REPO", "XDG_STATE_HOME", "FAKE_CLAUDE", "CLAUDE_CONFIG_DIR", *HARNESS_MARKERS)}
        env.update(HOME=str(self.home), FAKE=str(self.fake), PATH=self.path)
        # `gh` is looked up on the PATH, as a person's shell does
        return subprocess.run(["sh", "-c", 'exec gh "$@"', "sh", *args], cwd=str(self.cwd), capture_output=True, text=True, env=env, timeout=60)

    def calls(self):
        path = self.fake / "gh-calls.jsonl"
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    @pruned
    def test_a_pr_create_with_a_term_in_the_body_file_is_blocked_and_a_clean_one_runs_the_real_gh(self):
        bad = self.tmp / "bad.md"
        bad.write_text(PLANTED + "\n")
        done = self.gh("pr", "create", "--title", "t", "--body-file", str(bad))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("body:1: term 1", done.stderr)
        self.assertEqual(self.calls(), [])
        ok = self.tmp / "ok.md"
        ok.write_text(CLEAN + "\n")
        done = self.gh("pr", "create", "--draft", "--title", "t", "--body-file", str(ok))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([c["argv"] for c in self.calls()], [["pr", "create", "--draft", "--title", "t", "--body-file", str(ok)]])

    @pruned
    def test_a_pr_comment_with_a_term_is_blocked_and_a_clean_comment_passes(self):
        done = self.gh("pr", "comment", "5", "--body", PLANTED)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertEqual(self.calls(), [])
        done = self.gh("pr", "comment", "5", "--body", CLEAN)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(self.calls()), 1)

    @pruned
    def test_the_installed_wrapper_leaves_other_repositories_alone(self):
        subprocess.run(["git", "-C", str(self.cwd), "remote", "set-url", "origin", "git@github.com:someone/other.git"], check=True)
        done = self.gh("pr", "comment", "5", "--body", PLANTED)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(self.calls()), 1)


class WorkShartifactsLinkJourney(unittest.TestCase):
    """Installed work-profile gh-wrapper refuses internal shartifacts links in agent sessions, including piped pr-open/issue-open bodies and query-string API calls."""

    LINK = "https://shartifacts.internal.cartwmic.com/a/1234"

    def setUp(self):
        import bin_render
        self.tmp = Path(tempfile.mkdtemp(prefix="wlink-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.fake, self.realbin, self.tools = self.tmp / "fake", self.tmp / "realbin", self.tmp / "tools"
        for d in (self.fake, self.realbin, self.tools):
            d.mkdir()
        fake_gh = FAKE_GH.replace(
            'stdin = sys.stdin.read() if os.environ.get("FAKE_GH_STDIN") else ""',
            'stdin = sys.stdin.read() if os.environ.get("FAKE_GH_STDIN") else ""\n'
            'body_text = ""\n'
            'for idx, a in enumerate(sys.argv[1:]):\n'
            '    if a == "--body-file" and idx + 2 < len(sys.argv) and sys.argv[idx + 2] != "-":\n'
            '        body_text = open(sys.argv[idx + 2], encoding="utf-8", errors="replace").read()\n',
        ).replace(
            '"prompt_disabled": os.environ.get("GH_PROMPT_DISABLED")})',
            '"prompt_disabled": os.environ.get("GH_PROMPT_DISABLED"), "body_text": body_text})',
        ).replace(
            'sys.stdout.write("real gh out\\n")',
            'sys.stdout.write("https://github.com/acme/app/%s/42\\n" % ("issues" if sys.argv[1:2] == ["issue"] else "pull"))',
        )
        (self.realbin / "gh").write_text(fake_gh)
        (self.realbin / "gh").chmod(0o755)
        ran = run_script(self.tmp, render(self.tmp, "", profile="axon-work-computer").stdout, self.home)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.pr_open = bin_render.script("pr-open", bin_render.WORK)
        self.issue_open = bin_render.script("issue-open", bin_render.WORK)
        for name, body in (
            ("known-limits-check", "#!/bin/sh\nexit 0\n"),
            ("public-text-check", "#!/bin/sh\nexit 0\n"),
            ("pr-body-check", '#!/bin/sh\nout=; prev=\nfor a in "$@"; do [ "$prev" = --claims-out ] && out=$a; prev=$a; done\nwhile [ $# -gt 0 ]; do [ "$1" = --body-file ] && body=$2; shift; done\n[ -z "$out" ] || cp "$body" "$out"\nexit 0\n'),
            ("claims", '#!/bin/sh\ncat "$2"\n'),
        ):
            p = self.tools / name
            p.write_text(body)
            p.chmod(0o755)
        self.origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "--bare", "-q", str(self.origin)], check=True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "-C", str(self.repo), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", "https://github.com/acme/app.git"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "set-url", "--push", "origin", str(self.origin)], check=True)
        (self.repo / "f.txt").write_text("hi\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "f.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "init"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "push", "-q", "-u", "origin", "main"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-q", "-b", "feat"], check=True)
        self.path = "%s:%s:%s:/usr/bin:/bin" % (self.home / ".local" / "share" / "gh-wrapper" / "bin", self.tools, self.realbin)

    def _env(self, agent=True, stdin_record=False):
        env = {k: v for k, v in os.environ.items() if k not in ("LEAK_GUARD_BIN", "LEAK_GUARD_SKIP", "GH_REPO", "XDG_STATE_HOME", *HARNESS_MARKERS)}
        env.update(HOME=str(self.home), FAKE=str(self.fake), PATH=self.path, XDG_STATE_HOME=str(self.tmp / "state"),
                   KNOWN_LIMITS_CHECK=str(self.tools / "known-limits-check"))
        if agent:
            env["CLAUDECODE"] = "1"
        if stdin_record:
            env["FAKE_GH_STDIN"] = "1"
        return env

    def calls(self):
        path = self.fake / "gh-calls.jsonl"
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    def clear_calls(self):
        (self.fake / "gh-calls.jsonl").unlink(missing_ok=True)

    def test_piped_and_redirected_pr_open_and_issue_open_bodies_are_checked(self):
        bad = self.tmp / "bad.md"
        bad.write_text("Summary\nsee %s\n" % self.LINK)
        clean = self.tmp / "clean.md"
        clean.write_text("Summary\nplain notes only\n")
        # Piped into pr-open with bad link: refused before real gh runs
        r = subprocess.run(["sh", "-c", 'cat "$1" | "$2" --title "t" --body-file - --base main', "sh", str(bad), str(self.pr_open)],
                           cwd=str(self.repo), capture_output=True, text=True, env=self._env(), timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("shartifacts-link", r.stderr)
        self.assertEqual(self.calls(), [])
        # Redirected into issue-open with bad link: refused before real gh runs
        r = subprocess.run(["sh", "-c", '"$2" --title "t" --body-file - < "$1"', "sh", str(bad), str(self.issue_open)],
                           cwd=str(self.repo), capture_output=True, text=True, env=self._env(), timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("shartifacts-link", r.stderr)
        self.assertEqual(self.calls(), [])
        # Clean piped body into pr-open and issue-open: both succeed with the exact body intact
        r = subprocess.run(["sh", "-c", 'cat "$1" | "$2" --title "t" --body-file - --base main', "sh", str(clean), str(self.pr_open)],
                           cwd=str(self.repo), capture_output=True, text=True, env=self._env(), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.calls()[0]["body_text"], clean.read_text())
        self.clear_calls()
        r = subprocess.run(["sh", "-c", 'cat "$1" | "$2" --title "t" --body-file -', "sh", str(clean), str(self.issue_open)],
                           cwd=str(self.repo), capture_output=True, text=True, env=self._env(), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.calls()[0]["body_text"], clean.read_text())

    def test_query_string_api_comment_and_stdin_are_checked_and_clean_passes(self):
        gh_bin = str(self.home / ".local" / "share" / "gh-wrapper" / "bin" / "gh")
        bad = self.tmp / "bad.md"
        bad.write_text("see %s\n" % self.LINK)
        # Query-string API comment with inline link and @file link: both refused
        r = subprocess.run([gh_bin, "api", "repos/acme/app/issues/5/comments?per_page=1", "-f", "body=see " + self.LINK],
                           cwd=str(self.repo), capture_output=True, text=True, env=self._env(), timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("shartifacts-link", r.stderr)
        self.assertNotIn(self.LINK, r.stderr)
        r = subprocess.run([gh_bin, "api", "repos/acme/app/pulls/5/comments?x=1", "-F", "body=@" + str(bad)],
                           cwd=str(self.repo), capture_output=True, text=True, env=self._env(), timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("shartifacts-link", r.stderr)
        # Direct stdin body with link: refused; clean stdin body: replayed to real gh
        r = subprocess.run([gh_bin, "api", "repos/acme/app/issues/5/comments?per_page=1", "--input", "-"],
                           input='{"body":"see %s"}\n' % self.LINK, cwd=str(self.repo), capture_output=True, text=True, env=self._env(stdin_record=True), timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.calls(), [])
        clean_json = '{"body":"clean note"}\n'
        r = subprocess.run([gh_bin, "api", "repos/acme/app/issues/5/comments?per_page=1", "--input", "-"],
                           input=clean_json, cwd=str(self.repo), capture_output=True, text=True, env=self._env(stdin_record=True), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.calls()[0]["stdin"], clean_json)
        # File descriptor path fails closed without consuming it
        self.clear_calls()
        r = subprocess.run([gh_bin, "issue", "comment", "5", "--body-file", "/dev/fd/3"],
                           cwd=str(self.repo), capture_output=True, text=True, env=self._env(), timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("shartifacts-link", r.stderr)
        self.assertEqual(self.calls(), [])
        # Non-agent (human) session and personal switch-off stay allowed
        self.clear_calls()
        r = subprocess.run([gh_bin, "api", "repos/acme/app/issues/5/comments?per_page=1", "-f", "body=see " + self.LINK],
                           cwd=str(self.repo), capture_output=True, text=True, env=self._env(agent=False), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls()), 1)
        self.clear_calls()
        (self.home / ".config" / "gh-wrapper" / "shartifacts-link").write_text("off\n")
        r = subprocess.run([gh_bin, "api", "repos/acme/app/issues/5/comments?per_page=1", "-f", "body=see " + self.LINK],
                           cwd=str(self.repo), capture_output=True, text=True, env=self._env(agent=True), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls()), 1)

    def test_guarded_repos_keep_clean_stdin_and_leading_repo_flag_and_repo_id_are_checked(self):
        gh_bin = str(self.home / ".local" / "share" / "gh-wrapper" / "bin" / "gh")
        # Install with leakGuard.repos set (a guarded repo that is NOT acme/app)
        ran = run_script(self.tmp, render(self.tmp, DATA, profile="axon-work-computer").stdout, self.home)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        clean_json = '{"body":"clean note with guarded repos configured"}\n'
        r = subprocess.run([gh_bin, "api", "repos/acme/app/issues/5/comments?per_page=1", "--input", "-"],
                           input=clean_json, cwd=str(self.repo), capture_output=True, text=True, env=self._env(stdin_record=True), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.calls()[0]["stdin"], clean_json)
        self.clear_calls()
        clean_comment = "clean comment from stdin\n"
        r = subprocess.run([gh_bin, "pr", "comment", "5", "--body-file", "-"],
                           input=clean_comment, cwd=str(self.repo), capture_output=True, text=True, env=self._env(stdin_record=True), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.calls()[0]["stdin"], clean_comment)
        # Leading -R before command words still checks --body-file
        self.clear_calls()
        bad = self.tmp / "bad-flag-first.md"
        bad.write_text("see %s\n" % self.LINK)
        clean = self.tmp / "clean-flag-first.md"
        clean.write_text("plain comment\n")
        r = subprocess.run([gh_bin, "-R", "acme/app", "issue", "comment", "5", "--body-file", str(bad)],
                           cwd=str(self.repo), capture_output=True, text=True, env=self._env(), timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("shartifacts-link", r.stderr)
        self.assertEqual(self.calls(), [])
        r = subprocess.run([gh_bin, "-R", "acme/app", "issue", "comment", "5", "--body-file", str(clean)],
                           cwd=str(self.repo), capture_output=True, text=True, env=self._env(), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls()), 1)
        # Numeric repository id API comment is checked too (when no leakGuard.repos blocks numeric ids)
        (self.home / ".config" / "leak-guard" / "repos").unlink(missing_ok=True)
        self.clear_calls()
        r = subprocess.run([gh_bin, "api", "repositories/12345/issues/5/comments", "-f", "body=see " + self.LINK],
                           cwd=str(self.repo), capture_output=True, text=True, env=self._env(), timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("shartifacts-link", r.stderr)
        self.assertEqual(self.calls(), [])
        r = subprocess.run([gh_bin, "api", "repositories/12345/issues/5/comments", "-f", "body=plain note"],
                           cwd=str(self.repo), capture_output=True, text=True, env=self._env(), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls()), 1)

    def test_unreadable_composed_or_unparsed_writes_fail_closed(self):
        gh_bin = str(self.home / ".local" / "share" / "gh-wrapper" / "bin" / "gh")
        bad = self.tmp / "changes.md"
        bad.write_text("see %s\n" % self.LINK)
        clean = self.tmp / "clean-edit.md"
        clean.write_text("clean status update\n")
        for argv in (
            ["pr", "create", "--fill"],
            ["pr", "create", "-d=true", "--title", "t", "--body-file", str(bad)],
            ["pr", "create", "-d=true", "-F" + str(bad), "-t", "t"],
            ["pr", "create", "-d=true", "-Ralpha/h-app", "--title", "t", "--body-file", str(bad)],
            ["pr", "create", "-d=true", "--help=false", "--title", "t", "--body-file", str(bad)],
            ["api", "repos/acme/app/issues/5/comments", "--unknown-flag", "-F", "body=@" + str(bad)],
            ["--unknown-flag", "issue", "comment", "5", "--body-file", str(bad)],
            ["pr", "comment", "5", "--edit-last"],
        ):
            with self.subTest(argv=argv):
                self.clear_calls()
                r = subprocess.run([gh_bin, *argv], cwd=str(self.repo), capture_output=True, text=True, env=self._env(), timeout=60)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn("shartifacts-link", r.stderr)
                self.assertEqual(self.calls(), [])
        # Clean --edit-last with --body-file, clean --attach, clean --help, and unrelated API endpoints stay allowed
        for argv in (
            ["pr", "comment", "5", "--edit-last", "--body-file", str(clean)],
            ["pr", "comment", "5", "--attach", "shot.png", "--body-file", str(clean)],
            ["pr", "create", "--fill", "--help"],
            ["api", "repos/acme/app/actions/runs", "--unknown-flag"],
        ):
            with self.subTest(allowed=argv):
                self.clear_calls()
                r = subprocess.run([gh_bin, *argv], cwd=str(self.repo), capture_output=True, text=True, env=self._env(), timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
        # --edit-last with a bad body file is still refused
        self.clear_calls()
        r = subprocess.run([gh_bin, "pr", "comment", "5", "--edit-last", "--body-file", str(bad)],
                           cwd=str(self.repo), capture_output=True, text=True, env=self._env(), timeout=60)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("shartifacts-link", r.stderr)


if __name__ == "__main__":
    unittest.main()
