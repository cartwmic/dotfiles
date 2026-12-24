"""Tests for a repository without settings and for unknown code (docs/kgate.md, "Any repository").

The client runs with the fake cluster of test_kgate, whose fake pod runs kgate's own pod side as a process. The agent of the machine, which an unknown job tries before anything
else, is a port of this machine whose queue is full: a connection to it gets no answer, which is what the network rule looks like. One that answers is a cluster without the rule.
"""
import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_kgate as T  # noqa: E402
from test_docker import DOCKER_TABLE  # noqa: E402

K = T.K
if T.SCRIPT_IS_SHARED:
    SCRIPT = T.SCRIPT
else:   # test_kgate removes its own copy when its module ends
    _SCRIPT_DIR = tempfile.mkdtemp(prefix="kgate-any-script-")
    SCRIPT = Path(_SCRIPT_DIR) / "kgate"
    SCRIPT.write_text(T.render_script("personal"))
    SCRIPT.chmod(0o755)
STRANGER = "https://github.com/BurntSushi/ripgrep"
TOKEN = "ghp_NotForStrangers"


def setUpModule():
    T.SCRIPT, setUpModule.before = SCRIPT, T.SCRIPT


def tearDownModule():
    T.SCRIPT = setUpModule.before
    if not T.SCRIPT_IS_SHARED:
        shutil.rmtree(_SCRIPT_DIR, True)


class Whose(unittest.TestCase):
    def test_both_address_forms_of_our_two_accounts_are_ours(self):
        for url in ("https://github.com/cartwmic/dotfiles", "https://github.com/cartwmic/dotfiles.git", "https://github.com/Cartwmic/dotfiles/", "https://user:tok@github.com/cartwmic/x", "git@github.com:cartwmic/x.git",
                    "ssh://git@github.com/cartwmic/x.git", "github.com:cartwmic/x", "https://gitea.internal.cartwmic.com/cartwmic/x.git", "ssh://git@gitea.internal.cartwmic.com:2222/cartwmic/x.git", "https://github.com/cartwmic/.github"):
            self.assertTrue(K.is_own(url), url)

    def test_everybody_elses_and_look_alikes_are_not(self):
        for url in (STRANGER, "git@github.com:BurntSushi/ripgrep.git", "https://github.com.evil.example/cartwmic/x", "https://github.com@evil.example/cartwmic/x", "https://evil.example/github.com/cartwmic/x",
                    "https://github.com/cartwmic-x/y", "https://github.com/x/cartwmic", "https://github.com/cartwmic/../evil", "https://github.com/cartwmic/..", "https://github.com/cartwmic/", "https://github.com/cartwmic", "https://github.com/cartwmic%2f../x",
                    "git@evil.example:cartwmic/x", "git@evil.example:github.com/cartwmic/x", "http://github.com/cartwmic/x", "git://github.com/cartwmic/x", "/home/me/cartwmic/x", "file:///github.com/cartwmic/x", "https://[github.com/cartwmic/x", ""):
            self.assertFalse(K.is_own(url), url)

    def test_the_origin_says_whose_it_is_and_no_origin_or_a_second_strange_address_is_not_ours(self):
        repo = Path(tempfile.mkdtemp(prefix="kt-any-"))
        self.addCleanup(shutil.rmtree, repo, True)
        T.git(repo, "init", "-q")
        self.assertFalse(K.own_repository(str(repo)))
        T.git(repo, "config", "remote.origin.url", "git@github.com:cartwmic/x.git")
        self.assertTrue(K.own_repository(str(repo)))
        T.git(repo, "config", "url.%s.insteadOf" % STRANGER, "git@github.com:cartwmic/x.git")
        self.assertTrue(K.own_repository(str(repo)), "how this computer reaches a repository does not say whose it is")
        T.git(repo, "config", "--add", "remote.origin.url", STRANGER)
        self.assertFalse(K.own_repository(str(repo)))


class Rule(unittest.TestCase):
    """What an unknown job does before it touches the repository."""

    def closed(self, home, names=(True,)):
        """home_is_closed, with what each try of the machine's agent and of the name server gives; the last one stays."""
        clock, tries = T.inproc.Clock(), {("10.0.0.1", 10250): list(home), ("10.96.0.10", 53): list(names)}
        clock.sleep = clock.advance

        def connect(at, timeout):
            answer = tries[at].pop(0) if len(tries[at]) > 1 else tries[at][0]
            if answer is True:
                return socket.socket()
            raise answer
        return K.home_is_closed("10.0.0.1:10250", "10.96.0.10:53", 10, 1, connect, clock)

    def test_it_waits_for_a_rule_that_comes_late_and_gives_up_on_one_that_does_not_come(self):
        self.assertTrue(self.closed([TimeoutError]))
        self.assertTrue(self.closed([True, True, True, TimeoutError]))
        self.assertFalse(self.closed([True]))

    def test_one_lost_connection_and_a_refused_one_do_not_prove_the_rule(self):
        self.assertFalse(self.closed([TimeoutError, True]))
        self.assertFalse(self.closed([True, TimeoutError, TimeoutError, True]))
        self.assertFalse(self.closed([ConnectionRefusedError]))

    def test_a_job_that_has_no_network_yet_does_not_take_that_for_the_rule(self):
        no_route = OSError(101, "Network is unreachable")
        self.assertFalse(self.closed([no_route, no_route, no_route, True]))
        self.assertFalse(self.closed([no_route], [no_route]))
        self.assertFalse(self.closed([TimeoutError], [TimeoutError]))
        self.assertTrue(self.closed([no_route, TimeoutError], [TimeoutError, True]))


class Pod(unittest.TestCase):
    FILES = {"size": "6Gi", "own": ["/home/me/x"]}

    def pod(self, **kw):
        return K.pod_manifests("kgate-1-2", T.DIGEST, 2, "2Gi", None, {}, None, files=self.FILES, **kw)["items"][-1]

    def test_unknown_code_has_the_label_and_its_own_cache_and_is_otherwise_a_pod_of_ours(self):
        ours, theirs = self.pod(), self.pod(unknown=True)
        self.assertEqual(theirs["metadata"]["labels"], {**ours["metadata"]["labels"], "kgate-code": "unknown"})
        self.assertNotIn("hostPath", json.dumps(theirs))
        cache = {who: [m for m in pod["spec"]["containers"][0]["volumeMounts"] if m["mountPath"] == "/cache"] for who, pod in (("ours", ours), ("theirs", theirs))}
        self.assertEqual(cache, {"ours": [{"name": "cache", "mountPath": "/cache"}], "theirs": [{"name": "files", "mountPath": "/cache", "subPath": "cache"}]})
        env = theirs["spec"]["containers"][0]["env"]
        only = [{"name": "KGATE_HOST_IP", "valueFrom": {"fieldRef": {"fieldPath": "status.hostIP"}}}, {"name": "KGATE_KUBELET", "value": "$(KGATE_HOST_IP):10250"}]
        self.assertEqual([e for e in env if e in only], only)
        theirs["spec"]["containers"][0]["env"] = [e for e in env if e not in only]
        for pod in (ours, theirs):   # the same but for those three
            pod["metadata"].pop("labels")
            pod["spec"]["volumes"] = [v for v in pod["spec"]["volumes"] if v["name"] != "cache"]
            pod["spec"]["containers"][0]["volumeMounts"] = [m for m in pod["spec"]["containers"][0]["volumeMounts"] if m["mountPath"] != "/cache"]
        self.assertEqual(ours, theirs)

    def test_with_its_files_on_disk_the_cache_is_still_not_the_machines(self):
        pod = K.pod_manifests("kgate-1-2", T.DIGEST, 2, "2Gi", None, {}, None, unknown=True)["items"][-1]
        self.assertIn({"name": "cache", "emptyDir": {}}, pod["spec"]["volumes"])
        self.assertNotIn("hostPath", json.dumps(pod))

    def test_no_job_carries_a_login_to_the_cluster(self):
        self.assertEqual([self.pod(unknown=u)["spec"]["automountServiceAccountToken"] for u in (False, True)], [False, False])


class Any(T.Black):
    """The whole way: the client, the fake cluster and the real pod side."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        names, silent = (socket.create_server(("127.0.0.1", 0), backlog=n) for n in (1000, 0))
        cls.addClassCleanup(names.close)
        cls.addClassCleanup(silent.close)
        cls.names, cls.silent = names.getsockname()[1], silent.getsockname()[1]
        for _ in range(4):   # nobody takes these; the queue has room for one, so it is full
            waiting = socket.socket()
            cls.addClassCleanup(waiting.close)
            waiting.setblocking(False)
            waiting.connect_ex(("127.0.0.1", cls.silent))

    def setUp(self):
        super().setUp()
        self.origin(STRANGER)

    def origin(self, url):
        T.git(self.repo, "config", "remote.origin.url", url)

    def run_job(self, *args, port=None, env=None):
        done = self.kgate(*args, env={"KGATE_KUBELET": "127.0.0.1:%d" % (port or self.silent), "KGATE_NAME_SERVER": "127.0.0.1:%d" % self.names, **(env or {})})
        return done, self.records()[-1]

    def sent(self, name="sent"):
        """The worktree of a job of an unknown repository, unpacked from the archive that went to the pod."""
        tar, to = self.tmp / ("tar-of-" + name), self.tmp / ("unpacked-" + name if name != "sent" else name)
        done, rec = self.run_job("--", "true", env={"FAKE_KEEP_SENT": str(tar)})
        self.assertEqual((done.returncode, rec["code"]), (0, "unknown"), done.stdout)
        to.mkdir()
        subprocess.run(["tar", "-xf", str(tar), "--no-same-owner", "-C", str(to)], check=True)
        return to / str(self.repo.resolve()).lstrip("/")

    def said(self, done):
        return done.stdout.splitlines()[0]

    def made(self):
        return [c["manifest"]["items"] for c in self.calls() if "manifest" in c]

    def test_a_strange_repository_without_settings_runs_with_the_standard_set_up_and_says_so_first(self):
        (self.repo / "kgate.toml").unlink()
        done, rec = self.run_job("--", "sh", "-c", "echo ran; cat tracked.txt")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("tracked and changed", done.stdout)
        self.assertRegex(self.said(done), "^kgate: no settings file, standard set-up; unknown repository .*internet only, empty home and cache, no secrets$")
        self.assertEqual({k: rec[k] for k in ("image", "cpu", "cpu_limit", "mem", "mem_limit", "files_in_memory", "code", "standard", "profile")},
                         {"image": K.STANDARD["image"], "cpu": 2, "cpu_limit": 4, "mem": "2Gi", "mem_limit": "6Gi", "files_in_memory": "6Gi", "code": "unknown", "standard": True, "profile": None})
        self.assertEqual(self.made()[-1][-1]["metadata"]["labels"]["kgate-code"], "unknown")

    def test_the_standard_image_is_the_one_of_dotfiles_own_settings(self):
        self.assertIn('"%s"' % K.STANDARD["image"], (T.ROOT / "kgate.toml").read_text())

    def test_its_settings_file_is_not_read_so_a_password_it_names_is_never_asked_for(self):
        self.profile(secrets='STOLEN = "op://developer/somebody/password"\n', extra='services = ["docker"]')
        done, rec = self.run_job("--", "sh", "-c", 'echo "stolen=[$STOLEN]"')
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("stolen=[]", done.stdout)
        self.assertRegex(self.said(done), "its kgate.toml is not read")
        self.assertNotIn("somebody", json.dumps(self.calls()) + "".join(p.read_text(errors="replace") for p in self.fake.glob("op*")))
        self.assertEqual(rec["image"], K.STANDARD["image"])
        self.assertNotIn("initContainers", self.made()[-1][-1]["spec"])

    def test_a_settings_file_from_outside_counts_but_not_its_secrets_or_docker(self):
        outside = self.tmp / "outside.toml"
        outside.write_text('image = "%s"\nmemory = "9Gi"\n' % T.DIGEST)
        done, rec = self.run_job("--profile", str(outside), "--", "true")
        self.assertEqual((done.returncode, rec["image"], rec["mem"], rec["code"]), (0, T.DIGEST, "9Gi", "unknown"), done.stdout)
        for extra, word in (('[secrets]\nX = "op://a/b/c"\n', "secrets"), ('services = ["docker"]\n' + DOCKER_TABLE, "Docker")):
            outside.write_text('image = "%s"\n%s' % (T.DIGEST, extra))
            pods = len(self.made())
            done, rec = self.run_job("--profile", str(outside), "--", "make", "check")
            self.assertEqual((done.returncode, rec["ran"], len(self.made())), (69, False, pods), done.stdout)
            self.assertIn("an unknown repository does not get %s" % word, rec["reason"])
            self.assertTrue(rec["reason"].endswith("kgate -- make check"), rec["reason"])

    def launcher(self):
        return T.stub_launcher(self.tmp, "kgate_launch.py", T.PLAIN_LAUNCH.replace("sys.exit(", "K.RULE_WAIT_S, K.RULE_TRY_S = 0.5, 0.05\nsys.exit("))

    def test_without_the_network_rule_nothing_of_the_repository_runs(self):
        with socket.create_server(("127.0.0.1", 0)) as home:
            done, rec = self.run_job("--", "sh", "-c", "echo RAN-ANYWAY > /dev/stderr", port=home.getsockname()[1])
            self.assertEqual((done.returncode, rec["ran"]), (69, False), done.stdout)
            self.assertIn("the network rule for unknown code was not seen in force", rec["reason"])
            self.assertNotIn("hash ok", done.stdout)
            pods = len(self.made())
            done, rec = self.run_job("--", "true", env={"FAKE_NO_RULE": "1"})
            self.assertEqual((done.returncode, len(self.made())), (69, pods), "no pod is made while the rule is not on the cluster")
            self.assertRegex(rec["reason"], "was not found on the cluster.* kgate -- true$")
            self.origin("https://github.com/cartwmic/repo")
            done, rec = self.run_job("--", "true", port=home.getsockname()[1], env={"FAKE_NO_RULE": "1"})
            self.assertEqual((done.returncode, rec["code"]), (0, "own"), "our own jobs reach the home network as before")

    def test_no_login_or_command_of_the_clones_settings_reaches_the_job(self):
        self.origin("https://me:%s@github.com/BurntSushi/ripgrep" % TOKEN)
        for key, value in (("http.https://github.com/.extraHeader", "AUTHORIZATION: basic " + TOKEN), ("core.fsmonitor", "touch " + TOKEN), ("credential.helper", "!echo " + TOKEN)):
            T.git(self.repo, "config", key, value)
        sent = self.sent()
        config = (sent / ".git/config").read_text()
        self.assertNotIn(TOKEN, config)
        self.assertNotRegex(config, "(?i)fsmonitor|helper|extraheader")
        for command, answer in ((("remote", "get-url", "origin"), "https://github.com/BurntSushi/ripgrep"), (("log", "--format=%s"), "init"), (("rev-parse", "HEAD"), T.gitout(self.repo, "rev-parse", "HEAD"))):
            self.assertEqual(T.gitout(sent, *command), answer)

    def test_of_the_git_folder_only_what_git_needs_goes(self):
        for name in ("config.local", "credentials", "hooks/pre-commit", "info/login", "lfs/cache/x"):
            (self.repo / ".git" / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / ".git" / name).write_text(TOKEN)
        (self.repo / ".git/config.local").write_text('[http]\n\textraHeader = "AUTHORIZATION: basic %s"\n' % TOKEN)
        T.git(self.repo, "config", "include.path", "config.local")
        (self.repo / ".git/info/exclude").write_text("*.kept-out\n")
        T.git(self.repo, "tag", "-a", "v1", "-m", "one")
        T.git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        T.git(self.repo, "checkout", "-q", "-b", "private")
        (self.repo / "tracked.txt").write_text("on a branch of my own")
        T.git(self.repo, "commit", "-q", "-am", "mine")
        T.git(self.repo, "tag", "backup")
        T.git(self.repo, "checkout", "-q", "-")
        (self.repo / ".env").write_text(TOKEN)
        (self.repo / "tracked.txt").write_text("staged and stashed")
        T.git(self.repo, "stash", "push", "-q", "--all")
        secrets = [T.gitout(self.repo, "rev-parse", name) for name in ("private", "stash", "stash^3:.env")]
        (self.repo / "tracked.txt").write_text("staged only")
        T.git(self.repo, "add", "tracked.txt")
        for folder in ("objects", "objects/pack"):   # nothing is written in the clone: git cannot move a pack from it to a temp folder on another disk
            self.addCleanup((self.repo / ".git" / folder).chmod, 0o755)
            (self.repo / ".git" / folder).chmod(0o555)
        sent = self.sent()
        objects = T.gitout(sent, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").split()
        self.assertEqual([s for s in secrets if s in objects], [], "a branch of my own, a stash and the login in it")
        self.assertEqual(T.gitout(sent, "for-each-ref", "--format=%(refname)").split(), [T.gitout(self.repo, "symbolic-ref", "HEAD"), "refs/remotes/origin/main", "refs/tags/v1"])
        self.assertEqual((T.gitout(sent, "describe"), T.gitout(sent, "show", ":tracked.txt")), ("v1", "staged only"))
        self.assertEqual([str(p) for p in sent.rglob("*") if p.is_file() and TOKEN.encode() in p.read_bytes()], [])
        self.assertEqual((sent / ".git/info/exclude").read_text(), "*.kept-out\n")
        self.assertEqual(T.gitout(sent, "fsck", "--no-dangling"), "")
        self.assertEqual(T.gitout(sent, "status", "--short").split(), T.gitout(self.repo, "status", "--short").split())

    def test_its_own_settings_file_is_not_read_under_another_name_either(self):
        link = self.tmp / "looks-outside.toml"
        link.symlink_to(self.repo / "kgate.toml")
        (self.repo / "to-outside.toml").symlink_to("/dev/null")
        (self.repo / ".git/settings.toml").write_text((self.repo / "kgate.toml").read_text())
        main, self.repo = self.repo, self.tmp / "linked"
        T.git(main, "worktree", "add", "-q", str(self.repo))
        for typed in ("kgate.toml", str(link), str(main / "to-outside.toml"), str(main / "kgate.toml"), str(main / ".git/settings.toml")):
            done, rec = self.run_job("--profile", typed, "--", "make", "check")
            self.assertEqual((done.returncode, rec["ran"], self.made()), (69, False, []), typed)
            self.assertRegex(rec["reason"], r"is not read, also not with --profile.* kgate -- make check\. ")

    def test_a_submodule_and_a_git_folder_kept_elsewhere_do_not_name_their_settings_either(self):
        self.repo, original = self.tmp / "elsewhere", self.repo
        T.git(self.tmp, "clone", "-q", "--separate-git-dir", str(self.tmp / "kept.git"), str(original), str(self.repo))
        outer = self.tmp / "outer"
        T.git(self.tmp, "init", "-q", str(outer))
        T.git(outer, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(original), "inner")
        T.git(outer / "inner", "worktree", "add", "-q", str(self.tmp / "inner-linked"))
        T.git(self.repo, "worktree", "add", "-q", str(self.tmp / "elsewhere-linked"))
        for repo, typed in ((self.repo, "kgate.toml"), (outer / "inner", "kgate.toml"), (self.tmp / "inner-linked", str(outer / "inner/kgate.toml")), (self.tmp / "elsewhere-linked", str(self.repo / "kgate.toml"))):
            self.repo = repo
            done, rec = self.run_job("--profile", typed, "--", "true")
            self.assertEqual((done.returncode, self.made()), (69, []), repo)
            self.assertIn("is not read, also not with --profile", rec["reason"])

    def test_a_clone_that_lacks_files_or_folder_listings_runs(self):
        old = T.gitout(self.repo, "rev-parse", "HEAD^{tree}")
        (self.repo / "docs").mkdir()
        (self.repo / "docs/big.txt").write_text("never downloaded")
        T.git(self.repo, "add", "docs", "tracked.txt")
        T.git(self.repo, "commit", "-q", "-m", "docs")
        T.git(self.repo, "config", "uploadpack.allowFilter", "true")
        original = self.repo
        for name, options, absent in (("blobless", ("--filter=blob:none", "--sparse"), T.gitout(original, "rev-parse", "HEAD:docs/big.txt")), ("treeless", ("--filter=tree:0",), old)):
            T.git(self.tmp, "clone", "-q", *options, original.as_uri(), name)
            self.repo = self.tmp / name
            here = lambda repo: T.gitout(repo, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").split()
            self.assertNotIn(absent, here(self.repo), "the clone is a partial one")
            sent = self.sent(name)
            self.assertNotIn(absent, here(self.repo) + here(sent), "nothing was downloaded for it")
            self.assertEqual((T.gitout(sent, "log", "--format=%s"), T.gitout(sent, "status", "--short")), ("docs\ninit", ""))

    def test_another_cluster_is_refused_before_anything_asks_for_it(self):
        outside = self.tmp / "outside.toml"
        outside.write_text('image = "%s"\ncluster = "elsewhere"\n' % T.DIGEST)
        done, rec = self.run_job("--profile", str(outside), "--", "make", "check")
        self.assertEqual((done.returncode, rec["cluster"]), (69, "homelab"), done.stdout)
        self.assertIn("an unknown repository does not get another cluster", rec["reason"])

    def test_a_linked_worktree_of_a_strange_repository_is_strange_and_its_login_stays_here_too(self):
        self.origin("https://me:%s@github.com/BurntSushi/ripgrep" % TOKEN)
        main, self.repo = self.repo, self.tmp / "linked"
        T.git(main, "worktree", "add", "-q", str(self.repo))
        self.sent()
        configs = list((self.tmp / "sent").rglob("config"))
        self.assertEqual(len(configs), 1, "the shared git folder's")
        self.assertIn(STRANGER, configs[0].read_text())
        self.assertEqual((self.tmp / "sent" / str(main.resolve()).lstrip("/") / ".git/worktrees/linked/HEAD").read_text(), "ref: refs/heads/linked\n")
        self.assertEqual(len(list((self.tmp / "sent").rglob("*.pack"))), 1)
        self.assertNotIn(TOKEN, configs[0].read_text())

    def test_a_settings_file_without_an_image_changes_only_what_it_sets(self):
        outside = self.tmp / "outside.toml"
        outside.write_text('files_in_memory = "12Gi"\n')
        done, rec = self.run_job("--profile", str(outside), "--", "true")
        self.assertEqual({k: rec[k] for k in ("exit", "image", "cpu_limit", "mem_limit", "files_in_memory", "code", "standard")},
                         {"exit": 0, "image": K.STANDARD["image"], "cpu_limit": 4, "mem_limit": "6Gi", "files_in_memory": "12Gi", "code": "unknown", "standard": True}, done.stdout)
        self.assertRegex(self.said(done), "^kgate: standard set-up, changed by .*outside.toml; unknown repository ")

    def test_when_the_standard_set_up_is_too_small_the_words_to_type_do_not_name_a_file_that_is_not_read(self):
        full, killed = (K.files_trouble("6Gi", "12544Mi", full=f, killed=not f, settings=None) for f in (True, False))
        self.assertIn('kgate --profile FILE -- CMD, where FILE is outside the repository and has the line files_in_memory = "12288Mi"', full)
        self.assertIn("kgate --mem-limit SIZE -- CMD with more than the standard 6Gi", killed)
        done, _ = self.run_job("--mem", "8Gi", "--", "true")
        self.assertIn("--mem-limit raises the limit", done.stdout)

    def test_a_language_that_is_not_there_is_named_with_a_command_that_fetches_it(self):
        (self.repo / "kgate.toml").unlink()
        done, rec = self.run_job("--", "go", "test", "./...")
        self.assertEqual((done.returncode, self.made()), (69, []), done.stdout)
        self.assertRegex(rec["reason"], r"^Go is not on the standard image.* kgate -- sh -c '.*mise exec go -- go test \./\.\.\.'$")

    def test_a_program_of_the_project_is_not_taken_for_a_missing_language(self):
        (self.repo / "bundle").write_text("#!/bin/sh\necho own launcher\n")
        (self.repo / "bundle").chmod(0o755)
        (self.repo / "kgate.toml").unlink()
        done, _ = self.run_job("--", "./bundle", "exec", "rake")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("own launcher", done.stdout)

    def test_our_own_repository_without_settings_gets_the_standard_set_up_and_everything_else_as_before(self):
        self.origin("git@github.com:cartwmic/repo.git")
        (self.repo / "kgate.toml").unlink()
        done, rec = self.run_job("--", "true")
        self.assertEqual((done.returncode, rec["code"], rec["standard"], rec["image"]), (0, "own", True, K.STANDARD["image"]), done.stdout)
        self.assertEqual(self.said(done), "kgate: no settings file, standard set-up")
        pod = self.made()[-1][-1]
        self.assertNotIn("kgate-code", pod["metadata"]["labels"])
        self.assertIn("/var/lib/kgate/cache", json.dumps(pod))
        done, rec = self.run_job("--image", T.DIGEST, "--", "true")
        self.assertEqual((rec["mem"], rec["files_in_memory"], rec.get("standard")), ("4Gi", "3Gi", None), "with --image it worked before, and is as it was")

    def test_our_own_repository_with_settings_says_nothing_new(self):
        self.origin("https://github.com/cartwmic/repo")
        done, rec = self.run_job("--", "true")
        self.assertEqual((done.returncode, rec["code"], rec.get("standard")), (0, "own", None), done.stdout)
        self.assertNotRegex(done.stdout, "standard set-up|unknown repository")


# test_kgate's own journeys run in test_kgate
for _name in [n for n in dir(T.Black) if n.startswith("test_") and n not in vars(Any)]:
    setattr(Any, _name, None)


class WayBack(unittest.TestCase):
    """One setting (.chezmoidata.toml, [kgate] anyRepository), and the work computer, which never had it."""

    def test_without_the_setting_a_repository_needs_its_own_settings_file_and_nobody_asks_whose_it_is(self):
        text = T.TEMPLATE.read_text()
        off = T._render_script("personal", text.replace(".kgate.anyRepository", "false"))
        for script in (off, T.render_script("axon-work-computer")):
            self.assertIn("\nSTANDARD = None ", script)
        self.assertNotIn("\nSTANDARD = None ", T.render_script("personal"))
        repo = Path(tempfile.mkdtemp(prefix="kt-off-")).resolve()
        self.addCleanup(shutil.rmtree, repo, True)
        (repo / "kgate").write_text(off)
        T.git(repo, "init", "-q")
        (repo / "test_y.py").write_text("import unittest\nclass C(unittest.TestCase):\n    def test_a(self):\n        pass\n")
        env = {**os.environ, "XDG_STATE_HOME": str(repo / "state"), "KGATE_SSH": "", "HOME": str(repo / "no-home")}   # a home without a cluster address
        for typed, code, says in ((("--", "true"), 69, "image must be pinned by digest"), (("test", "test_y.py"), 0, "ran here, exit 0")):
            done = subprocess.run([sys.executable, "kgate", *typed], cwd=repo, capture_output=True, text=True, timeout=60, env=env)
            self.assertEqual(done.returncode, code, done.stdout + done.stderr)
            self.assertIn(says, done.stdout + done.stderr)
        for name, text in (("kgate.toml", 'image = "%s"\n' % T.DIGEST), ("pytest.ini", ""), ("uv.lock", "")):   # its own image brings uv: the job gets the command as it is, with no fetch in front
            (repo / name).write_text(text)
        subprocess.run([sys.executable, "kgate", "test", "test_y.py"], cwd=repo, capture_output=True, timeout=60, env=env)
        self.assertEqual(json.loads((repo / "state/kgate/log.jsonl").read_text().splitlines()[-1])["cmd"], "uv run python3 -m pytest test_y.py")


class Test(unittest.TestCase):
    """`kgate test` in a repository without settings."""

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(prefix="kt-any-plan-")).resolve()
        self.addCleanup(shutil.rmtree, self.repo, True)
        T.git(self.repo, "init", "-q")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        (self.repo / "test_y.py").write_text("import unittest\nclass C(unittest.TestCase):\n    def test_a(self):\n        pass\n")

    def test_strange_code_never_runs_on_this_computer_and_one_named_test_of_ours_does(self):
        for typed, ours, here in ((["test_y.py"], False, False), (["test_y.py", "C.test_a"], False, False), (["test_y.py"], True, False), (["test_y.py", "C.test_a"], True, True)):
            T.git(self.repo, "config", "remote.origin.url", "https://github.com/cartwmic/x" if ours else STRANGER)
            _, _, one, _, settings = K.test_plan(typed)
            self.assertEqual((one, settings), (here, True), (typed, ours))

    def told(self, typed):
        with self.assertRaises(K.Refused) as got:
            K.test_plan([typed])
        return str(got.exception)

    def test_a_repository_git_cannot_read_runs_nowhere(self):
        (self.repo / ".git/HEAD").unlink()   # like a folder of another user: git refuses it, and the .git is there
        with self.assertRaisesRegex(K.Refused, "nobody can tell whose code it is and its tests run nowhere: type `git -C "):
            K.test_plan(["test_y.py"])

    def test_a_folder_of_go_tests_is_asked_for_with_all_below_it(self):
        (self.repo / "go.mod").write_text("")
        (self.repo / "test_y.py").unlink()
        (self.repo / "pkg").mkdir()
        (self.repo / "pkg/x_test.go").write_text("")
        for typed, want in ((".", "./..."), ("pkg", "./pkg/...")):
            self.assertIn("-- go test %s'`" % want, self.told(typed))

    LOOK_UP = "look up the project's own test command and run it with `run-and-wake -- kgate -- CMD`"

    def project(self, typed, *files):
        """What is said for `typed` in a repository of these files and nothing else."""
        for f in self.repo.iterdir():
            if f.name != ".git":
                shutil.rmtree(f) if f.is_dir() else f.unlink()
        for f in files:
            (self.repo / f).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / f).write_text("")
        return self.told(typed)

    def test_a_test_in_another_language_gets_its_command_where_the_project_file_settles_it(self):
        for typed, files, want in (   # the ending of the files says which project they belong to
                ("p/u/x_test.go", ["go.mod"], "mise exec go -- go test ./p/u'"), ("x_test.go", ["go.mod", "Cargo.toml", "package.json"], "mise exec go -- go test .'"),
                ("p/a.rs", ["Cargo.toml"], "kgate -- cargo test"), ("p/ATest.java", ["pom.xml"], "mise exec java maven -- mvn test'"),
                ("p", ["go.mod", "package.json", "Gemfile", "p/x_test.go", "p/eslint.config.js"], "mise exec go -- go test ./p/...'"), ("p", ["go.mod", "Cargo.toml", "cmd/a.go", "p/a.rs"], "kgate -- cargo test")):
            said = self.project(typed, *([] if typed == "p" else [typed]), *files)
            self.assertIn("runs no others: kgate runs these with `run-and-wake -- kgate -- ", said)
            self.assertTrue(said.endswith(want + "`"), (typed, files, said))

    def test_what_no_project_file_settles_gets_one_sentence_and_no_guess(self):
        for typed, *files in (("p/a_spec.rb", "Gemfile"), ("p/ATest.java", "build.gradle"), ("p/ATest.java", "pom.xml", "gradlew"), ("p/m/ATest.java", "pom.xml", "p/m/pom.xml"), ("p/a.zig", "go.mod"), ("p/x_test.go",),
                              ("p", "go.mod", "p/x"), ("p", "go.mod", "p/package.json", "p/a.js"), ("p", "Cargo.toml", "Gemfile", "p/a_spec.rb"), ("p", "pom.xml", "gradlew", "p/ATest.java"),
                              ("p", "go.mod", "Cargo.toml", "p/a.rs", "p/b_test.go"), ("p/main.go", "go.mod"), ("p", "go.mod", "p/main.go"),   # tests of two kinds, and no test at all
                              ("p", "go.mod", "p/in/go.mod", "p/in/x_test.go")):   # a module of its own further down, which `go test` from above leaves out
            said = self.project(typed, *([] if typed == "p" else [typed]), *files)
            self.assertTrue(said.endswith("runs no others: " + self.LOOK_UP), (typed, files, said))

    def test_a_folder_with_tests_for_two_runners_names_a_file_to_type(self):
        (self.repo / "test_y.py").unlink()
        rest = "type one file at a time, for example `kgate test %s`, or " + self.LOOK_UP
        (self.repo / "a b.test.js").write_text('import "node:test"')
        (self.repo / "b.test.js").write_text('import "bun:test"')
        self.assertTrue(self.told(".").endswith("has tests for bun:test and node:test: " + rest % "'a b.test.js'"), self.told("."))
        (self.repo / "test_y.py").write_text("")
        self.assertTrue(self.told(".").endswith("has Python and JavaScript tests: " + rest % "test_y.py"), self.told("."))

    def test_a_python_test_that_needs_uv_goes_to_the_cluster_with_uv_fetched_unless_our_image_has_it(self):
        for name in ("pytest.ini", "uv.lock"):
            (self.repo / name).write_text("")
        run = "uv run python3 -m pytest test_y.py"
        for ours, settings, want in ((False, None, ["sh", "-c", K.FETCH % ("uv", run)]), (True, 'image = "%s"\n' % T.DIGEST, run.split())):
            if ours:
                T.git(self.repo, "config", "remote.origin.url", "https://github.com/cartwmic/x")
                (self.repo / "kgate.toml").write_text(settings)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(K.test_main(["test_y.py"]), (None, ["--", *want]))

    def test_a_javascript_test_with_no_known_runner_gets_the_same_sentence(self):
        self.assertTrue(self.project("a.test.js", "a.test.js", "package.json").endswith("bun:test: " + self.LOOK_UP))

    def test_the_command_to_type_runs_in_the_projects_own_folder_and_a_settings_file_of_ours_is_trusted_to_have_the_language(self):
        (self.repo / "go/pkg").mkdir(parents=True)
        (self.repo / "go/go.mod").write_text("")
        (self.repo / "go/pkg/x_test.go").write_text("")

        self.assertRegex(self.told("go/pkg/x_test.go"), r"with `cd go && run-and-wake -- kgate -- sh -c '.*mise exec go -- go test \./pkg'`$")
        os.chdir(self.repo / "go/pkg")
        self.assertIn("with `cd .. && run-and-wake -- kgate -- sh -c ", self.told("x_test.go"))
        T.git(self.repo, "config", "remote.origin.url", "https://github.com/cartwmic/x")
        os.chdir(self.repo / "go")
        for settings, want in (("cpu = 2\n", "sh -c "), ('image = "%s"\n' % T.DIGEST, "go test ./pkg`")):
            (self.repo / "kgate.toml").write_text(settings)
            self.assertIn("with `run-and-wake -- kgate -- " + want, self.told("pkg/x_test.go"), "without an image it is the standard one")


if __name__ == "__main__":
    unittest.main()
