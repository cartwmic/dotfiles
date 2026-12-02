"""tests/support/source_tree.py: the source copy that tests run chezmoi on has no way to reach the network, and leaves the repo alone."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_tree  # noqa: E402


OFFLINE = source_tree.REPO / "scripts/ci-offline"


def run_chezmoi(source, home, env):
    cfg = Path(home) / "chezmoi.yaml"
    cfg.write_text("data:\n  profile: personal\n")
    return subprocess.run(["chezmoi", "--source", str(source), "--config", str(cfg), "--config-format", "yaml", "--destination", str(Path(home) / "dest"), "managed"],
                          capture_output=True, text=True, env=env, timeout=120)


def managed(source, home):
    return run_chezmoi(source, home, source_tree.chezmoi_env(home))


class SourceTreeTest(unittest.TestCase):
    def test_a_command_run_in_the_chezmoi_environment_finds_an_op_that_refuses_not_a_real_one(self):
        with tempfile.TemporaryDirectory() as home:
            env = source_tree.chezmoi_env(home)
            r = subprocess.run(["sh", "-c", "command -v op; op read op://x/y/z"], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertTrue(r.stdout.startswith(str(source_tree.no_op_dir())), r.stdout)
        self.assertIn("refused", r.stderr)

    def test_the_command_line_bridge_for_tests_that_are_not_python_reads_the_copy_with_every_connection_refused(self):
        """dot_pi/private_agent/extensions/inspect-prompt/profile.test.ts (node) runs chezmoi through it."""
        with tempfile.TemporaryDirectory() as home:
            cfg = Path(home) / "chezmoi.yaml"
            cfg.write_text("data:\n  profile: personal\n")
            args = ["--source", "{source}", "--config", str(cfg), "--config-format", "yaml", "--destination", str(Path(home) / "dest"), "managed"]
            r = subprocess.run([sys.executable, str(Path(source_tree.__file__)), *args], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(".claude", r.stdout)

    def test_no_archive_url_in_the_copy_points_at_the_network_and_the_repo_file_is_unchanged(self):
        copy = (source_tree.source() / source_tree.EXTERNALS).read_text()
        self.assertEqual(re.findall(r'url\s*=\s*"https?://', copy), [])
        self.assertEqual(len(re.findall(r'url = "file://', copy)), len(source_tree.ARCHIVE.findall((source_tree.REPO / source_tree.EXTERNALS).read_text())))
        self.assertIn("https://github.com/", (source_tree.REPO / source_tree.EXTERNALS).read_text())

    def test_chezmoi_reads_the_copy_with_every_connection_refused(self):
        with tempfile.TemporaryDirectory() as home:
            r = managed(source_tree.source(), home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(".local/share/agent-harness/external-skills/pstack/statechart/SKILL.md", r.stdout.split())

    def test_the_real_source_fails_on_the_refused_connection_and_names_the_address(self):
        """The guard: a test that gives chezmoi the repo itself instead of the copy fails on every run, not only when GitHub is down."""
        with tempfile.TemporaryDirectory() as home:
            r = managed(source_tree.REPO, home)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("https://github.com/", r.stderr)

    def test_the_chezmoi_of_the_linux_run_fails_a_test_that_reads_the_real_source_and_passes_one_that_reads_the_copy(self):
        """The guard: scripts/ci-linux.sh puts scripts/ci-offline first on PATH, so a test that forgets the copy fails on every run, whatever its own environment says."""
        env_for = lambda home: {**{k: v for k, v in os.environ.items() if k.upper() not in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")},
                                "HOME": str(home), "PATH": "%s:%s" % (OFFLINE, os.environ["PATH"]), "NO_PROXY": "github.com,127.0.0.1"}
        for source, ok in ((source_tree.REPO, False), (source_tree.source(), True)):
            with tempfile.TemporaryDirectory() as home:
                r = run_chezmoi(source, home, env_for(home))
            if ok:
                self.assertEqual(r.returncode, 0, r.stderr)
            else:
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("https://github.com/", r.stderr)
                self.assertIn("127.0.0.1:1", r.stderr)

    def test_ci_linux_puts_the_offline_chezmoi_first_on_path_and_the_wrapper_runs(self):
        text = (source_tree.REPO / "scripts/ci-linux.sh").read_text()
        path_at = text.index('PATH="$(pwd)/scripts/ci-offline:$PATH"')
        self.assertIn("CI_OFFLINE_REAL_CHEZMOI", text)
        self.assertLess(path_at, text.index("python3 scripts/ci-par.py"), "the guard must be on PATH before the first suite starts")
        self.assertTrue(os.access(OFFLINE / "chezmoi", os.X_OK))

    def test_ci_macos_job_puts_the_offline_chezmoi_first_on_path_before_its_first_suite(self):
        """The macOS job (`mise-tests`) runs suites that run chezmoi too (agent-events, pnpm-store, agent-docker, ...): the guard must be on PATH there as well (dotfiles#827)."""
        text = (source_tree.REPO / ".github/workflows/ci.yml").read_text()
        job = text[text.index("\n  mise-tests:\n"):]  # the last job in the file
        self.assertIn('echo "CI_OFFLINE_REAL_CHEZMOI=$(command -v chezmoi)" >> "$GITHUB_ENV"', job)
        # the macOS job builds scripts/ci-offline/chezmoi.c and puts the build first on PATH (the C build is tested below)
        self.assertLess(job.index('cc -O2 -DSELF_DIR="\\"$RUNNER_TEMP/ci-offline\\"" -o "$RUNNER_TEMP/ci-offline/chezmoi" scripts/ci-offline/chezmoi.c'),
                        job.index('echo "$RUNNER_TEMP/ci-offline" >> "$GITHUB_PATH"'))
        guard_at = job.index('echo "$RUNNER_TEMP/ci-offline" >> "$GITHUB_PATH"')
        self.assertLess(guard_at, job.index("python3 -m unittest"), "the guard must be on PATH before the first suite starts")
        self.assertLess(job.index("scripts/ci-install-tool.sh chezmoi"), guard_at, "chezmoi is installed first, so the guard's PATH entry comes before it")

    @unittest.skipUnless(shutil.which("cc"), "needs a C compiler")
    def test_the_c_build_of_the_offline_chezmoi_refuses_like_the_script(self):
        """The macOS job's guard is scripts/ci-offline/chezmoi.c, built there: the same refusal as the script, the same pass on the copy, the same
        environment for chezmoi (proxies at the closed port, the lowercase ones gone, NO_PROXY empty), and the same search of PATH when
        CI_OFFLINE_REAL_CHEZMOI is unset."""
        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp) / "bin"
            build.mkdir()
            subprocess.run(["cc", "-O2", '-DSELF_DIR="%s"' % build, "-o", str(build / "chezmoi"), str(OFFLINE / "chezmoi.c")], check=True)
            real = shutil.which("chezmoi", path=os.environ["PATH"].replace(str(OFFLINE) + ":", ""))
            base = {**{k: v for k, v in os.environ.items() if k.upper() not in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY")},
                    "PATH": "%s:%s" % (build, os.environ["PATH"]), "CI_OFFLINE_REAL_CHEZMOI": real}
            for source, ok in ((source_tree.REPO, False), (source_tree.source(), True)):
                with tempfile.TemporaryDirectory() as home:
                    r = run_chezmoi(source, home, {**base, "HOME": home, "NO_PROXY": "github.com,127.0.0.1"})
                if ok:
                    self.assertEqual(r.returncode, 0, r.stderr)
                else:
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn("https://github.com/", r.stderr)
                    self.assertIn("127.0.0.1:1", r.stderr)
            seen = {}
            for wrapper in (build / "chezmoi", OFFLINE / "chezmoi"):
                r = subprocess.run([str(wrapper), "execute-template"], input='{{ env "HTTPS_PROXY" }}|{{ env "HTTP_PROXY" }}|{{ env "NO_PROXY" }}|{{ env "https_proxy" }}|{{ env "all_proxy" }}',
                                   capture_output=True, text=True, env={**base, "HOME": tmp, "https_proxy": "http://example.invalid", "all_proxy": "x", "NO_PROXY": "y"})
                self.assertEqual(r.returncode, 0, r.stderr)
                seen[wrapper.parent.name] = r.stdout
            self.assertEqual(seen["bin"], "http://127.0.0.1:1|http://127.0.0.1:1|||")
            self.assertEqual(seen["bin"], seen["ci-offline"])
            # without CI_OFFLINE_REAL_CHEZMOI: the first chezmoi on PATH after its own folder, as the script; none there is exit 127 with the message
            unset = {k: v for k, v in base.items() if k != "CI_OFFLINE_REAL_CHEZMOI"}
            found = subprocess.run([str(build / "chezmoi"), "execute-template", '{{ env "HTTPS_PROXY" }}'], capture_output=True, text=True,
                                   env={**unset, "HOME": tmp, "PATH": "%s:%s:%s" % (build, build, Path(real).parent)})
            self.assertEqual((found.returncode, found.stdout), (0, "http://127.0.0.1:1"), found.stderr)
            missing = subprocess.run([str(build / "chezmoi"), "--version"], capture_output=True, text=True, env={**unset, "PATH": "%s:/usr/bin:/bin" % build})
            self.assertEqual(missing.returncode, 127)
            self.assertIn("[ci-offline/chezmoi] ERROR: no chezmoi on PATH after", missing.stderr)

    def test_the_offline_chezmoi_linked_into_a_folder_of_its_own_still_finds_the_real_one_and_still_refuses(self):
        """tests/container-mode links the chezmoi it finds on PATH into a folder that holds nothing else."""
        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp) / "bin"
            bare.mkdir()
            (bare / "chezmoi").symlink_to(OFFLINE / "chezmoi")
            env = {"PATH": str(bare), "HOME": tmp, "CI_OFFLINE_REAL_CHEZMOI": shutil.which("chezmoi", path=os.environ["PATH"].replace(str(OFFLINE) + ":", ""))}
            ok = subprocess.run([str(bare / "chezmoi"), "--version"], capture_output=True, text=True, env=env)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("chezmoi version", ok.stdout)
            bad = run_chezmoi(source_tree.REPO, tmp, {**env, "PATH": str(bare)})
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("127.0.0.1:1", bad.stderr)

    def test_the_offline_chezmoi_says_so_when_there_is_no_chezmoi_behind_it(self):
        r = subprocess.run([str(OFFLINE / "chezmoi"), "--version"], capture_output=True, text=True, env={"PATH": str(OFFLINE) + ":/nonexistent"})
        self.assertEqual(r.returncode, 127)
        self.assertIn("no chezmoi on PATH", r.stderr)

    def test_an_include_pattern_of_an_unknown_shape_is_refused_by_name(self):
        with self.assertRaisesRegex(AssertionError, "cannot build an archive"):
            source_tree._stand_in_archive("skills/**")

    def test_the_scratch_chezmoi_reads_its_own_config_and_not_the_machines(self):
        """A machine this repo manages has a chezmoi.yaml under its HOME; a test through ScratchChezmoi sees none of it."""
        with tempfile.TemporaryDirectory() as home:
            config = Path(home) / ".config/chezmoi/chezmoi.yaml"
            config.parent.mkdir(parents=True)
            config.write_text("data:\n  profile: termux\n  container:\n    enabled: true\n")
            with unittest.mock.patch.dict(os.environ, {"HOME": home}):
                scratch = source_tree.ScratchChezmoi("personal")
                result = scratch.run("data", "--format", "json", text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["profile"], "personal")
        self.assertNotIn("container", data)
        self.assertEqual(scratch.run("managed", text=True).returncode, 0)
        self.assertEqual(os.listdir(scratch.home), [], "chezmoi ran in an empty destination and wrote nothing there")

    def test_no_template_run_by_the_scratch_chezmoi_reaches_a_real_op(self):
        """`op` first on PATH is a fake that fails at once, whether a template runs it directly or through the op shim."""
        scratch = source_tree.ScratchChezmoi("personal")
        direct = scratch.run("execute-template", '{{ output "op" "read" "op://v/i/f" }}', text=True)
        self.assertNotEqual(direct.returncode, 0)
        self.assertIn("a test must not reach 1Password", direct.stderr)
        # Without a token the shim refuses (exit 69) before it runs any op, so give it one: only then does it go on to the first op on PATH.
        shim_call = '{{ output "sh" (joinPath .chezmoi.sourceDir ".chezmoitemplates" "op-shim-service-account") "read" "op://v/i/f" }}'
        with unittest.mock.patch.dict(os.environ, {"OP_SERVICE_ACCOUNT_TOKEN": "dummy-token-for-the-fake-op"}):
            shim = scratch.run("execute-template", shim_call, text=True)
        self.assertNotEqual(shim.returncode, 0)
        self.assertIn("a test must not reach 1Password", shim.stderr)
        self.assertNotIn("op://v/i/f", shim.stdout)

    def test_env_drops_proxy_exemptions_and_keeps_the_rest(self):
        with unittest.mock.patch.dict(os.environ, {"NO_PROXY": "github.com", "HTTPS_PROXY": "http://elsewhere", "KEEP_ME": "1"}):
            env = source_tree.chezmoi_env("/h")
        self.assertNotIn("NO_PROXY", env)
        self.assertEqual((env["HOME"], env["HTTPS_PROXY"], env["KEEP_ME"]), ("/h", "http://127.0.0.1:1", "1"))



def render_both(text, profile, needed=None):
    """(exit code, stdout, stderr) of `execute-template TEXT` on the full copy and on its template subset, with each tree's own path
    replaced by SRC. NEEDED, when given, stands in for templates_needed (to prove a missing template shows)."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        cfg = Path(tmp) / "c.yaml"
        cfg.write_text("data:\n  profile: %s\n" % profile)
        if needed is None:
            sub = source_tree.template_subset(source_tree.source(), text)
        else:
            with unittest.mock.patch.object(source_tree, "templates_needed", return_value=needed):
                sub = source_tree.template_subset(source_tree.source(), text)
        out = []
        for tree in (source_tree.source(), sub):
            r = subprocess.run(["chezmoi", "--source", str(tree), "--config", str(cfg), "--config-format", "yaml", "--destination", str(home), "execute-template"],
                               input=text, capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=120)
            out.append((r.returncode, r.stdout.replace(str(tree), "SRC"), r.stderr.replace(str(tree), "SRC")))
        return sub, out[0], out[1]


class TemplateSubsetTest(unittest.TestCase):
    """template_subset: a test's execute-template runs on a source whose .chezmoitemplates holds only the shared templates the text reaches."""

    def test_every_repo_template_gets_a_subset_of_links_to_the_real_files_and_one_render_per_subset_prints_the_same(self):
        src = source_tree.source()
        firsts = {}
        for path in sorted(src.rglob("*.tmpl")):
            if path.relative_to(src).parts[0] in ("tests", "docs"):
                continue
            need = source_tree.templates_needed(src, path.read_text())
            if need is not None:
                firsts.setdefault(need, path)
        self.assertGreater(len(firsts), 10, "most templates reach a few shared ones")
        for need, path in sorted(firsts.items(), key=lambda kv: str(kv[1])):
            for profile in ("personal", "axon-work-computer"):
                sub, full, small = render_both(path.read_text(), profile)
                self.assertNotEqual(sub, src)
                # each kept template is a link to the real file, and nothing else is there
                self.assertEqual(source_tree.subset_drift(src, sub), [], path)
                self.assertEqual(sorted(str(p.relative_to(sub / source_tree.TEMPLATES)) for p in (sub / source_tree.TEMPLATES).rglob("*") if p.is_symlink()), sorted(need), path)
                self.assertEqual(full, small, (profile, str(path.relative_to(src))))

    def test_a_subset_missing_a_template_the_text_uses_fails_the_render_so_the_compare_above_would_see_it(self):
        text = '{{ template "shquote" "a b" }}'
        self.assertEqual(source_tree.templates_needed(source_tree.source(), text), frozenset({"shquote"}))
        _, full, small = render_both(text, "personal", needed=frozenset())
        self.assertEqual(full[0], 0, full)
        self.assertNotEqual(small, full)

    def test_a_name_it_cannot_read_off_the_text_keeps_the_whole_source(self):
        src = source_tree.source()
        for text in ('{{ includeTemplate (printf "%s" "shquote") }}', '{{ include ".chezmoitemplates/shquote" }}',
                     '{{ output "sh" (joinPath .chezmoi.sourceDir ".chezmoitemplates" "op-shim-connect") }}', '{{ template "no-such-template" }}'):
            self.assertIsNone(source_tree.templates_needed(src, text), text)
            self.assertEqual(source_tree.template_subset(src, text), src, text)
        # a name the text defines itself is not looked for in the folder
        self.assertEqual(source_tree.templates_needed(src, '{{ define "mine" }}x{{ end }}{{ template "mine" }}'), frozenset())

    def test_a_drifted_subset_is_reported(self):
        sub = source_tree.template_subset(source_tree.source(), '{{ template "shquote" "x" }}')
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "t"
            shutil.copytree(sub, bad, symlinks=True)
            target = bad / source_tree.TEMPLATES / "shquote"
            target.unlink()
            target.write_text("a copy that can drift")
            self.assertEqual(source_tree.subset_drift(source_tree.source(), bad), [".chezmoitemplates/shquote"])


def state_read(args, profile, trimmed):
    """(exit code, stdout, stderr) of chezmoi ARGS (managed or cat) on the copy: on its whole .chezmoitemplates, or (TRIMMED) through
    chezmoi_memo.execute, which runs it on the trimmed folder. The shadow compare is off, so the trimmed result is what comes back."""
    import chezmoi_memo
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        cfg = Path(tmp) / "c.yaml"
        cfg.write_text("data:\n  profile: %s\n" % profile)
        cmd = ["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--config-format", "yaml", "--destination", str(home),
               *[str(home / a) if i and args[0] == "cat" else a for i, a in enumerate(args)]]
        env = dict(source_tree.chezmoi_env(home))
        env.pop("TEMPLATE_SUBSET_SHADOW", None)
        with unittest.mock.patch.dict(os.environ, {"TEMPLATE_SUBSET_SHADOW": ""}):
            r = (chezmoi_memo.execute if trimmed else subprocess.run)(cmd, capture_output=True, text=True, env=env, timeout=120)
        return r.returncode, r.stdout.replace(str(home), "HOME"), r.stderr.replace(str(home), "HOME")


@unittest.skipUnless(sys.platform.startswith("linux"), "the compare runs once, on Linux; macOS runs the same code through its suites")
class StateReadTest(unittest.TestCase):
    """managed and cat on the copy run while its .chezmoitemplates holds only what the special files and the cat targets reach."""

    def test_every_managed_file_but_the_externals_is_one_source_file(self):
        ext = (source_tree.source() / source_tree.EXTERNALS).read_text()
        for profile in ("personal", "axon-work-computer"):
            code, out, err = state_read(["managed", "--include", "files"], profile, trimmed=False)
            self.assertEqual(code, 0, err)
            files = out.split()
            self.assertGreater(len(files), 300)
            for f in files:
                if f not in source_tree.target_sources():
                    self.assertTrue(any('["%s"]' % "/".join(f.split("/")[:n]) in ext for n in range(1, f.count("/") + 1)), (profile, f))
                else:
                    self.assertEqual(len(source_tree.target_sources()[f]), 1, f)

    def test_managed_and_a_cat_of_each_kind_of_template_print_the_same_on_the_trimmed_folder(self):
        src = source_tree.source()
        firsts = {}
        for target, files in sorted(source_tree.target_sources().items()):
            if len(files) == 1 and files[0].name.endswith(".tmpl") and not files[0].name.startswith(("run_", "modify_", "remove_")):
                need = source_tree.state_templates_needed([target])
                if need is not None:
                    firsts.setdefault(need, target)
        self.assertGreater(len(firsts), 5)
        for profile in ("personal", "axon-work-computer"):
            self.assertEqual(state_read(["managed"], profile, trimmed=True), state_read(["managed"], profile, trimmed=False), profile)
            for need, target in sorted(firsts.items(), key=lambda kv: kv[1]):
                full = state_read(["cat", target], profile, trimmed=False)
                if full[0] != 0:
                    continue  # not a target in this profile
                self.assertEqual(state_read(["cat", target], profile, trimmed=True), full, (profile, target))

    def test_the_trimmed_folder_holds_links_to_just_the_named_templates_and_the_whole_folder_comes_back_even_on_an_error(self):
        folder = source_tree.source() / source_tree.TEMPLATES
        before = sorted(str(p.relative_to(folder)) for p in folder.rglob("*"))
        with self.assertRaises(RuntimeError):
            with source_tree.trimmed_templates(frozenset({"shquote"})):
                self.assertEqual([p.name for p in folder.iterdir()], ["shquote"])
                self.assertTrue(os.path.samefile(folder / "shquote", source_tree.source().parent / "templates-full" / "shquote"))
                raise RuntimeError("inside the block")
        self.assertEqual(sorted(str(p.relative_to(folder)) for p in folder.rglob("*")), before)

    def test_a_cat_target_it_cannot_trace_runs_on_the_whole_folder(self):
        self.assertIsNone(source_tree.state_templates_needed(["no/such/target"]))


@unittest.skipUnless(sys.platform.startswith("linux"), "the compare runs once, on Linux")
class BatchTextTest(unittest.TestCase):
    """chezmoi_memo.batch_text: several templates rendered in one call split back into what each renders alone."""

    def render(self, text, profile):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            cfg = Path(tmp) / "c.yaml"
            cfg.write_text("data:\n  profile: %s\n" % profile)
            r = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--config-format", "yaml", "--destination", str(home),
                                "execute-template"], input=text, capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=120)
            return r.returncode, r.stdout.replace(str(home), "HOME"), r.stderr

    def test_the_fleet_seat_files_rendered_together_split_into_what_each_renders_alone(self):
        import chezmoi_memo
        paths = sorted((source_tree.REPO / "dot_claude/fleet").glob("*.tmpl"))
        self.assertGreater(len(paths), 5)
        for profile in ("personal", "axon-work-computer"):
            alone = [(p.read_text(), self.render(p.read_text(), profile)) for p in paths]
            texts = [t for t, r in alone if r[0] == 0]  # a profile without the data a file needs fails it alone; the caller renders those alone
            self.assertGreater(len(texts), 5, profile)
            text, split = chezmoi_memo.batch_text(texts)
            code, out, err = self.render(text, profile)
            self.assertEqual(code, 0, err)
            self.assertEqual(split(out), [r[1] for _, r in alone if r[0] == 0], profile)
            bad = [t for t, r in alone if r[0] != 0]
            if bad:
                self.assertNotEqual(self.render(chezmoi_memo.batch_text(texts + bad[:1])[0], profile)[0], 0, "a failing file fails the joined call")

    def test_a_variable_set_in_one_template_is_not_seen_by_the_next(self):
        import chezmoi_memo
        text, split = chezmoi_memo.batch_text(['{{ $x := "a" }}{{ $x }}', "{{ $x }}"])
        self.assertNotEqual(self.render(text, "personal")[0], 0)

    def test_output_that_does_not_split_cleanly_is_refused(self):
        import chezmoi_memo
        text, split = chezmoi_memo.batch_text(["a", "b"])
        code, out, _ = self.render(text, "personal")
        self.assertEqual(split(out), ["a", "b"])
        self.assertIsNone(split(out + "x"))
        self.assertIsNone(split(out.replace("b", "", 1)[:-3]))


if __name__ == "__main__":
    unittest.main()
