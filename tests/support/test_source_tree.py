"""tests/support/source_tree.py: the source copy that tests run chezmoi on has no way to reach the network, and leaves the repo alone."""
import json
import os
import re
import shutil
import signal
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
        guard_at = job.index('echo "$PWD/scripts/ci-offline" >> "$GITHUB_PATH"')
        self.assertLess(guard_at, job.index("python3 -m unittest"), "the guard must be on PATH before the first suite starts")
        self.assertLess(job.index("scripts/ci-install-tool.sh chezmoi"), guard_at, "chezmoi is installed first, so the guard's PATH entry comes before it")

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

    def _go_settings_seen_by(self, extra_env, found_on_path=False):
        """The Go settings a chezmoi started through the offline wrapper sees: the wrapper runs a stand-in that prints them. `found_on_path` takes the branch with no CI_OFFLINE_REAL_CHEZMOI."""
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / ("bin/chezmoi" if found_on_path else "real-chezmoi")
            stub.parent.mkdir(exist_ok=True)
            stub.write_text('#!/bin/sh\necho "GOGC=${GOGC-unset} GOMEMLIMIT=${GOMEMLIMIT-unset} GOMAXPROCS=${GOMAXPROCS-unset}"\n')
            stub.chmod(0o755)
            env = {"PATH": "%s:%s" % (OFFLINE, stub.parent) if found_on_path else str(OFFLINE), "HOME": tmp, **extra_env}
            if not found_on_path:
                env["CI_OFFLINE_REAL_CHEZMOI"] = str(stub)
            r = subprocess.run([str(OFFLINE / "chezmoi"), "--version"], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_the_offline_chezmoi_starts_chezmoi_with_the_collector_off_a_memory_cap_and_one_thread(self):
        """Each of the run's ~2,400 chezmoi starts is a short process: the wrapper turns the collector off (GOGC=off) and runs it on one thread, with a memory cap as a net."""
        self.assertEqual(self._go_settings_seen_by({}), "GOGC=off GOMEMLIMIT=256MiB GOMAXPROCS=1")
        self.assertEqual(self._go_settings_seen_by({}, found_on_path=True), "GOGC=off GOMEMLIMIT=256MiB GOMAXPROCS=1")

    def test_a_caller_that_sets_a_go_setting_for_itself_keeps_it(self):
        mine = {"GOGC": "100", "GOMEMLIMIT": "1GiB", "GOMAXPROCS": "4"}
        self.assertEqual(self._go_settings_seen_by(mine), "GOGC=100 GOMEMLIMIT=1GiB GOMAXPROCS=4")
        self.assertEqual(self._go_settings_seen_by(mine, found_on_path=True), "GOGC=100 GOMEMLIMIT=1GiB GOMAXPROCS=4")

    def test_the_go_settings_do_not_change_what_a_real_chezmoi_renders(self):
        real = shutil.which("chezmoi", path=os.environ["PATH"].replace(str(OFFLINE) + ":", ""))
        text = '{{ .chezmoi.os }} {{ add 1 2 }} {{ "a,b" | splitList "," | join "-" }} {{ .chezmoi.arch }}'
        outs = []
        with tempfile.TemporaryDirectory() as tmp:
            for go in ({}, {"GOGC": "100", "GOMEMLIMIT": "9223372036854775807B", "GOMAXPROCS": str(os.cpu_count())}):
                r = subprocess.run([str(OFFLINE / "chezmoi"), "execute-template", text], capture_output=True, text=True,
                                   env={"PATH": str(OFFLINE), "HOME": tmp, "CI_OFFLINE_REAL_CHEZMOI": real, **go})
                self.assertEqual(r.returncode, 0, r.stderr)
                outs.append(r.stdout)
        self.assertEqual(outs[0], outs[1])
        self.assertIn(" 3 a-b ", outs[0])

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
        shim_rel = ".texts" if (source_tree.REPO / ".texts/op-shim-service-account").exists() else ".chezmoitemplates"
        shim_call = '{{ output "sh" (joinPath .chezmoi.sourceDir "%s" "op-shim-service-account") "read" "op://v/i/f" }}' % shim_rel
        with unittest.mock.patch.dict(os.environ, {"OP_SERVICE_ACCOUNT_TOKEN": "dummy-token-for-the-fake-op"}):
            shim = scratch.run("execute-template", shim_call, text=True)
        self.assertNotEqual(shim.returncode, 0)
        self.assertIn("a test must not reach 1Password", shim.stderr)
        self.assertNotIn("op://v/i/f", shim.stdout)

    def test_env_drops_proxy_exemptions_and_keeps_the_rest(self):
        with unittest.mock.patch.dict(os.environ, {"NO_PROXY": "github.com", "HTTPS_PROXY": "http://elsewhere", "KEEP_ME": "1"}):
            env = source_tree.chezmoi_env("/h")
        self.assertFalse("NO_PROXY" in env)   # by key: a failure must not print the whole environment, tokens included
        self.assertEqual((env["HOME"], env["HTTPS_PROXY"], env["KEEP_ME"]), ("/h", "http://127.0.0.1:1", "1"))

    def test_env_drops_the_machines_host_name_and_xdg_folders_unless_the_caller_passes_them(self):   # a test apply must not write into the real state dir, or read the machine's STEWARD_HOSTNAME
        host = {"STEWARD_HOSTNAME": "agent-host", "XDG_STATE_HOME": "/real/state", "XDG_CONFIG_HOME": "/real/config", "XDG_DATA_HOME": "/real/data",
                "XDG_CACHE_HOME": "/real/cache", "XDG_RUNTIME_DIR": "/run/user/1"}
        with unittest.mock.patch.dict(os.environ, host):
            env = source_tree.chezmoi_env("/h")
            passed = source_tree.chezmoi_env("/h", STEWARD_HOSTNAME="omarchy", XDG_STATE_HOME="/own/state")
        for name in ("STEWARD_HOSTNAME", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
            self.assertFalse(name in env, name)   # by key: a failing assertNotIn on the dict would print the whole environment, tokens included
        self.assertEqual(env["XDG_RUNTIME_DIR"], "/run/user/1")
        self.assertEqual((passed["STEWARD_HOSTNAME"], passed["XDG_STATE_HOME"]), ("omarchy", "/own/state"))


def tree_of(root):
    """Every path under `root` with what it holds: a link's target, a file's bytes (a large file's size and time), or None for a folder."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            rel = str(p.relative_to(root))
            if p.is_symlink():
                out[rel] = ("link", os.readlink(p))
            elif p.is_dir():
                out[rel] = None
            else:   # a file's bytes, or for a large one (the copy is mostly a few of them) its size and time, which a link or copy2 keeps
                st = p.stat()
                out[rel] = ("file", p.read_bytes()) if st.st_size <= 65536 else ("big file", st.st_size, st.st_mtime_ns)
    return out


SNIPPET = ("import sys; sys.path.insert(0, %r); import source_tree, source_slice; "
           "print(source_tree.source()); print(source_slice.source_for('{{ .profile }}')); print(source_tree.externals_file())" % str(Path(__file__).resolve().parent))


def paths_in_a_new_process(**env):
    r = subprocess.run([sys.executable, "-c", SNIPPET], capture_output=True, text=True, timeout=120, env={**{k: v for k, v in os.environ.items() if k != source_tree.SHARED_ENV}, **env})
    assert r.returncode == 0, r.stderr
    return [Path(line) for line in r.stdout.split("\n") if line]


class SharedSourceTest(unittest.TestCase):
    """DOTFILES_TEST_SOURCE_DIR (scripts/ci-linux.sh sets it): every process of a run reads one copy, one set of stand-in archives and one slice per set of files."""

    def test_two_processes_share_one_copy_one_slice_and_one_externals_file_in_the_folder_and_it_holds_what_a_fresh_build_holds(self):
        with tempfile.TemporaryDirectory() as shared, tempfile.TemporaryDirectory() as fresh:
            first = paths_in_a_new_process(**{source_tree.SHARED_ENV: shared})
            second = paths_in_a_new_process(**{source_tree.SHARED_ENV: shared})
            self.assertEqual(first, second)
            copy, slice_, externals = first
            self.assertEqual((copy, slice_.parent, externals), (Path(shared) / "source", Path(shared), Path(shared) / "externals" / "externals.toml"))
            self.assertEqual(sorted(p.name for p in Path(shared).iterdir() if not p.name.endswith(".lock")), sorted(["externals", "source", slice_.name]), "no half-built folder is left")
            # The same bytes as a build of its own: the tracked tree (as the working copy holds it) with the stand-in externals file in place of the real one.
            own = Path(fresh) / "source"
            source_tree._make_source(own, externals)
            self.assertEqual(tree_of(copy), tree_of(own))
            with unittest.mock.patch.object(source_tree, "_externals", externals):   # the archives it names are the shared ones
                self.assertEqual(tree_of(slice_), tree_of(slice_of_its_own(Path(fresh) / "slice")))
            self.assertEqual((copy / source_tree.EXTERNALS).read_text(), externals.read_text())

    def test_processes_that_start_together_build_each_folder_once_and_all_get_the_same_paths(self):
        with tempfile.TemporaryDirectory() as shared:
            env = {**{k: v for k, v in os.environ.items()}, source_tree.SHARED_ENV: shared}
            procs = [subprocess.Popen([sys.executable, "-c", SNIPPET], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env) for _ in range(4)]
            outs = [p.communicate(timeout=120) for p in procs]
            self.assertEqual([p.returncode for p in procs], [0] * 4, [o[1] for o in outs])
            self.assertEqual(len({o[0] for o in outs}), 1, "one answer")
            self.assertEqual(sorted(p.name for p in Path(shared).glob("*.part*")), [])

    def test_without_the_folder_each_process_builds_its_own_and_removes_it_when_it_ends(self):
        first, second = paths_in_a_new_process(), paths_in_a_new_process()
        self.assertNotEqual(first[0], second[0])
        self.assertFalse(first[0].exists() or second[0].exists())

    def test_a_process_that_finds_the_folder_in_the_environment_leaves_it_in_place_when_it_ends(self):
        with tempfile.TemporaryDirectory() as shared:
            copy = paths_in_a_new_process(**{source_tree.SHARED_ENV: shared})[0]
            self.assertTrue(copy.is_dir())

    def test_ci_linux_makes_the_folder_before_the_first_suite_and_removes_it_on_both_exits(self):
        text = (source_tree.REPO / "scripts/ci-linux.sh").read_text()
        self.assertLess(text.index("DOTFILES_TEST_SOURCE_DIR=$(mktemp -d"), text.index("python3 scripts/ci-par.py"))
        self.assertIn("export DOTFILES_TEST_SOURCE_DIR", text)
        # Stop once the source is ready. Tool downloads, Chromium warmup and preflight are unrelated to cleanup.
        setup = text[:text.index('ci_linux_start_tools "$ci_pool_shard"')]
        probe = 'test -d "$DOTFILES_TEST_SOURCE_DIR"\nprintf "%s\\n" "$DOTFILES_TEST_SOURCE_DIR"\n'

        def reset_signals():
            # A shell cannot trap signals it inherited as ignored from a background runner.
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                signal.signal(sig, signal.SIG_DFL)

        for finish, expected in (("exit 0", 0), ("exit 42", 42), ("kill -TERM $$", -signal.SIGTERM),
                                 ("kill -INT $$", -signal.SIGINT), ("kill -HUP $$", -signal.SIGHUP),
                                 ("trap - EXIT; exit 0", 0)):
            with self.subTest(finish=finish), tempfile.TemporaryDirectory() as tmp:
                caller = Path(tmp) / "caller"
                caller.mkdir()
                sentinel = caller / "keep"
                sentinel.write_text("caller")
                env = dict(PATH=os.environ["PATH"], HOME=tmp, TMPDIR=tmp, XDG_RUNTIME_DIR=tmp,
                           DOTFILES_TEST_SOURCE_DIR=str(caller))
                result = subprocess.run(["sh", "-c", setup + probe + finish, "scripts/ci-linux.sh"],
                                        cwd=source_tree.REPO, env=env, preexec_fn=reset_signals,
                                        capture_output=True, text=True, timeout=90)
                self.assertEqual(result.returncode, expected, result.stderr)
                owned = Path(result.stdout.splitlines()[-1])
                self.assertEqual(owned.parent, Path(tmp))
                self.assertNotEqual(owned, caller)
                self.assertEqual(sentinel.read_text(), "caller")
                if finish == "trap - EXIT; exit 0":  # Negative control: without cleanup the directory survives.
                    self.assertTrue(owned.is_dir())
                else:
                    self.assertFalse(owned.exists())


def slice_of_its_own(out):
    """A slice built the old way, in `out`, for the same text as SNIPPET."""
    import source_slice
    out.mkdir()
    source_slice._fill(out, source_slice.closure("{{ .profile }}"))
    return out


class CopyIntoTreeTest(unittest.TestCase):
    """_make_source refuses a destination that is its tree or inside it, before any copy; a destination outside the tree still copies.

    Every case uses a tiny synthetic tree under a temporary folder. The refusals replace shutil.copytree with a sentinel that cannot copy, so
    on a base without the guard the case fails with the sentinel's message, and nothing is copied either way."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.tree = self.make_tree(self.base / "tree")
        self.ext = self.base / "externals.toml"   # beside the tree, not in it
        self.ext.write_text("# the copy's externals, written by the test\n")

    def make_tree(self, root):
        root.mkdir()
        (root / source_tree.EXTERNALS).write_text("# the tree's own externals, stand-ins not needed here\n")
        (root / "a.txt").write_text("alpha\n")
        return root

    def expected_copy(self, before):
        """The tree as a copy holds it: the same entries, with the test's externals file in place of the tree's."""
        return {**before, source_tree.EXTERNALS: ("file", self.ext.read_bytes())}

    def assertRefused(self, copy, tree=None, stat=None):
        """_make_source(copy, tree=tree) raises ValueError before copying: copytree is never called and the tree is unchanged.
        `stat`, when given, replaces os.stat only while _make_source runs."""
        tree = tree or self.tree
        before = tree_of(tree)
        sentinel = unittest.mock.patch.object(source_tree.shutil, "copytree", side_effect=AssertionError("copytree was called: the guard did not stop it"))
        with sentinel as copytree:
            with self.assertRaisesRegex(ValueError, "inside the tree it copies"):
                if stat is None:
                    source_tree._make_source(copy, self.ext, tree=tree)
                else:
                    with unittest.mock.patch.object(source_tree.os, "stat", stat):
                        source_tree._make_source(copy, self.ext, tree=tree)
        self.assertEqual(copytree.call_count, 0)
        self.assertEqual(tree_of(tree), before, "the tree changed")

    def test_refuses_equal(self):
        self.assertRefused(self.tree)

    def test_refuses_nested_missing_destination(self):
        self.assertRefused(self.tree / "x" / "y" / "source")

    def test_refuses_symlinked_parent(self):
        """The link points at a folder inside the tree, not at the root: only resolving the link shows the copy is inside."""
        sub = self.tree / "subdir"
        sub.mkdir()
        (self.base / "link").symlink_to(sub)
        self.assertRefused(self.base / "link" / "source")

    def test_refuses_symlink_to_tree(self):
        (self.base / "rootlink").symlink_to(self.tree)
        self.assertRefused(self.base / "rootlink")

    def test_refuses_dotdot_from_sibling(self):
        self.assertRefused(self.base / "sib" / ".." / "tree" / "source")

    def test_refuses_dotdot_inside(self):
        (self.tree / "x").mkdir()
        self.assertRefused(self.tree / "x" / ".." / "source")

    def test_refuses_relative(self):
        old = os.getcwd()
        self.addCleanup(os.chdir, old)
        os.chdir(self.tree)
        self.assertRefused(Path("tmp/source"))

    def test_refuses_alternate_tree(self):
        """source_for(tree) hands another checkout to _make_source, with that checkout as the tree."""
        other = self.make_tree(self.base / "other")
        self.assertNotEqual(other.resolve(), source_tree.REPO.resolve())
        self.assertRefused(other / "t" / "source", tree=other)

    def test_refuses_same_identity_alias(self):
        """A case-insensitive disk (a Mac) names the tree `TREE` as well as `tree`: the guard must find the match by identity, not spelling.
        On a case-sensitive disk (kgate) `TREE` is a separate folder, so os.stat is faked for that one path, and only while _make_source runs."""
        (self.base / "probe").mkdir()
        if (self.base / "PROBE").exists():   # case-insensitive: TREE is the tree itself, so no fake is needed
            self.assertRefused(self.base / "TREE" / "tmp" / "source")
            return
        alias = self.base / "TREE"
        alias.mkdir()
        real_stat = os.stat
        tree_stat = real_stat(self.tree)

        def stat(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and Path(os.fspath(path)) == alias:
                return tree_stat
            return real_stat(path, *args, **kwargs)

        self.assertRefused(alias / "tmp" / "source", stat=stat)

    def test_copies_to_external_sibling(self):
        out = self.base / "out"
        before = tree_of(self.tree)
        source_tree._make_source(out, self.ext, tree=self.tree)
        self.assertEqual(tree_of(out), self.expected_copy(before))
        self.assertEqual(tree_of(self.tree), before, "the tree changed")

    def test_copies_to_prefix_sharing_sibling(self):
        copy = self.base / "tree-copy"
        before = tree_of(self.tree)
        source_tree._make_source(copy, self.ext, tree=self.tree)
        self.assertEqual(tree_of(copy), self.expected_copy(before))
        self.assertEqual(tree_of(self.tree), before, "the tree changed")

    def test_copies_into_existing_folder_keeps_symlinks(self):
        (self.tree / "link").symlink_to("a.txt")
        out = self.base / "part"
        out.mkdir()
        before = tree_of(self.tree)
        source_tree._make_source(out, self.ext, tree=self.tree)
        self.assertTrue((out / "link").is_symlink())
        self.assertEqual(os.readlink(out / "link"), "a.txt")
        self.assertEqual(tree_of(out), self.expected_copy(before))
        self.assertEqual(tree_of(self.tree), before, "the tree changed")

    def test_copies_to_case_distinct_sibling(self):
        """On a case-sensitive disk (kgate) `Tree` and `tree` are two folders, so the copy is allowed."""
        (self.base / "probe").mkdir()
        if (self.base / "PROBE").exists():
            self.skipTest("this disk ignores case: Tree is the tree itself, and the guard is right to refuse it")
        (self.base / "Tree").mkdir()
        copy = self.base / "Tree" / "source"
        before = tree_of(self.tree)
        source_tree._make_source(copy, self.ext, tree=self.tree)
        self.assertEqual(tree_of(copy), self.expected_copy(before))
        self.assertEqual(tree_of(self.tree), before, "the tree changed")


class CloneTreeAndManagedTest(unittest.TestCase):
    def test_clone_tree_isolates_edits_and_keeps_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            (src / "sub").mkdir(parents=True)
            (src / "sub/file.txt").write_text("original\n")
            (src / "link").symlink_to("sub/file.txt")
            dst = root / "dst"
            source_tree.clone_tree(src, dst)
            self.assertEqual((dst / "sub/file.txt").read_text(), "original\n")
            self.assertTrue((dst / "link").is_symlink())
            self.assertEqual(os.readlink(dst / "link"), "sub/file.txt")
            (dst / "sub/file.txt").write_text("changed\n")
            self.assertEqual((src / "sub/file.txt").read_text(), "original\n")

    @unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
    def test_managed_shares_across_calls_under_shared_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if k != "CI_OLD_SUITE"}
            env["DOTFILES_TEST_SOURCE_DIR"] = tmp
            code = "import json, sys; sys.path.insert(0, %r); import source_tree; print(json.dumps(list(source_tree.managed('termux'))))" % str(Path(__file__).resolve().parent)
            first = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertTrue(list(Path(tmp).glob("managed-*")))
            second = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(first.stdout, second.stdout)
            self.assertTrue(json.loads(first.stdout))


if __name__ == "__main__":
    unittest.main()
