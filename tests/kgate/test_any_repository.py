"""Tests for a repository without settings and for unknown code (docs/kgate.md, "Any repository").

The client runs with the fake cluster of test_kgate, whose fake pod runs kgate's own pod side as a process. The agent of the machine, which an unknown job tries before anything
else, is a port of this machine whose queue is full: a connection to it gets no answer, which is what the network rule looks like. One that answers is a cluster without the rule.
"""
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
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
        self.mise = None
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
        return T.stub_launcher(self.tmp, "kgate_launch.py", T.PLAIN_LAUNCH.replace("sys.exit(", "K.RULE_WAIT_S, K.RULE_TRY_S, K.MISE = 0.5, 0.05, %r\nsys.exit(" % (self.mise,)))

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

    def with_mise(self, script, install="exit 0", listed=""):
        """A stand-in for the mise that a job downloads: `script` is what `mise env` does once `mise install` was asked for the same. Before that, `mise env` complains and ends with 0, as the real one can."""
        script = '#!/bin/sh\nasked=%s all=$*\ncase $1 in install) shift; echo "$*" > $asked; %s;; where) case $2 in *@1.23) echo /installs/go/1.23.12;; *@latest) echo /installs/x/9.9;; *) echo "/installs/x/${2#*@}";; esac; exit 0;; ls-remote) echo %s; exit 0;; esac\n[ "$(cat $asked 2>&1)" = "${all#env --json }" ] || { echo "mise ERROR $* not installed" >&2; echo "{}"; exit 0; }\n%s' % (self.tmp / "asked", install, listed, script)
        archive = self.tmp / "mise.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            info = tarfile.TarInfo("mise/bin/mise")
            info.size = len(script)
            tar.addfile(info, io.BytesIO(script.encode()))
        self.mise = {"url": archive.as_uri(), "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(), "member": "mise/bin/mise"}

    def test_the_language_a_project_names_is_there_when_its_command_starts(self):
        (self.repo / "kgate.toml").unlink()
        (self.repo / "go.mod").write_text("module x\n\ngo 1.23\n")
        (self.repo / "mise.toml").write_text("[env]\nOWN = 'read'\n")
        fetched = self.tmp / "fetched"
        fetched.mkdir()
        (fetched / "go").write_text("#!/bin/sh\necho fake go, asked for $FETCHED, in $PWD\n")
        (fetched / "go").chmod(0o755)
        self.with_mise('echo "{\\"PATH\\": \\"%s:$PATH\\", \\"FETCHED\\": \\"$* with no settings: $MISE_NO_CONFIG, from $PWD\\"}"\n' % fetched)
        done, rec = self.run_job("--", "go", "test", "./...")
        self.assertEqual((done.returncode, rec["languages"]), (0, ["go@1.23.12"]), done.stdout)
        self.assertRegex(self.said(done), r"^kgate: no settings file, standard set-up; fetches go@1.23 \(go.mod\); unknown repository ")
        self.assertRegex(done.stdout, r"\]: languages go@1\.23\.12 [\d.]+\n")   # the version that 1.23 became
        self.assertIn("fake go, asked for env --json go@1.23 with no settings: 1, from /, in %s" % self.repo.resolve(), done.stdout)
        self.assertGreaterEqual(rec["languages_s"], 0)

    def test_a_language_asked_for_takes_the_place_of_the_projects(self):
        (self.repo / "kgate.toml").unlink()
        (self.repo / "pom.xml").write_text("<project/>")
        self.with_mise('echo "{\\"FETCHED\\": \\"$*\\"}"\n')
        done, rec = self.run_job("--with", "java@17", "--with", "uv", "--", "sh", "-c", "echo $FETCHED")
        self.assertEqual((done.returncode, rec["languages"]), (0, ["java@17", "uv@9.9", "maven@3"]), done.stdout)
        self.assertIn("\nenv --json java@17 uv@latest maven@3\n", done.stdout)
        done, _ = self.run_job("--with", "npm:left-pad", "--", "true")
        self.assertEqual(done.returncode, 64, "only names that mise itself knows")

    def test_a_language_that_cannot_be_fetched_ends_the_job_before_its_command(self):
        (self.repo / "kgate.toml").unlink()
        (self.repo / "go.mod").write_text("go 9.99\n")
        self.with_mise("", install="echo 'mise ERROR no version 9.99' >&2; exit 1")   # `mise env` would still end with 0
        done, rec = self.run_job("--", "echo", "ran anyway")
        self.assertEqual((done.returncode, rec["ran"]), (69, False), done.stdout)
        self.assertRegex(rec["reason"], "could not be fetched: .*no version 9.99.* With the newest version: kgate --with go -- echo 'ran anyway'$")
        done, rec = self.run_job("--cpu", "2", "--with", "go@9.99", "--with", "uv", "--", "true")
        self.assertRegex(rec["reason"], "With the newest version: kgate --cpu 2 --with uv --with go -- true$")
        self.mise["sha256"] = "0" * 64
        done, rec = self.run_job("--", "true")
        self.assertRegex(rec["reason"], r"could not be fetched: .*mise does not have the checksum.* Again: kgate -- true$")

    def test_a_node_that_was_asked_for_is_fetched_whatever_the_image_has(self):
        (self.repo / "kgate.toml").unlink()
        (self.repo / ".nvmrc").write_text("1\n")   # what a file says gives way
        self.with_mise('echo "{\\"FETCHED\\": \\"$*\\"}"\n')
        for asked, want in (("node", "node@latest"), ("node@24.1.0", "node@24.1.0")):
            done, rec = self.run_job("--with", asked, "--", "sh", "-c", "echo $FETCHED")
            self.assertIn("\nenv --json %s\n" % want, done.stdout)

    def test_a_link_in_strange_code_shows_nothing_of_this_computer(self):
        (self.repo / "kgate.toml").unlink()
        (self.tmp / "private").write_text("22 letters\n")
        (self.repo / "ignored").write_text("22 letters\n")
        (self.repo / ".gitignore").write_text("ignored\n")
        for target in (self.tmp / "private", "ignored"):
            (self.repo / ".nvmrc").symlink_to(target)
            done, rec = self.run_job("--", "true")
            self.assertEqual((done.returncode, rec.get("languages")), (0, None), done.stdout)
            self.assertIn("fetches no node, as .nvmrc is not understood (--with node@22 fetches that one)", self.said(done))
            self.assertNotIn("letters", done.stdout)
            (self.repo / ".nvmrc").unlink()
        (self.repo / ".gitignore").write_text("ignored\n.nvmrc\n")   # a file of this computer only, which the job does not get
        (self.repo / ".nvmrc").write_text("22.7.1\n")
        self.assertNotIn("22.7.1", self.run_job("--", "true")[0].stdout)
        (self.repo / ".gitignore").write_text("ignored\n")
        (self.repo / ".nvmrc").write_text("22 is; not a version\n")
        self.assertIn("fetches no node", self.said(self.run_job("--", "true")[0]))

    def test_gradle_finds_the_second_java_where_it_looks(self):
        (self.repo / "kgate.toml").unlink()
        self.with_mise('echo "{}"\n')
        folder = self.tmp / "jvm"
        for javas, want in ((("java@21",), []), (("java@21", "java@17"), ["kgate-17", "kgate-21"])):
            self.run_job(*(word for java in javas for word in ("--with", java)), "--", "true", env={"KGATE_JVM_DIR": str(folder)})
            self.assertEqual(sorted(os.listdir(folder)) if folder.exists() else [], want)
        self.assertEqual(os.readlink(folder / "kgate-17"), "/installs/x/17")

    @unittest.skipUnless(shutil.which("npm"), "npm's semver reads the versions")
    def test_the_images_node_stays_only_when_the_project_allows_it(self):
        (self.repo / "kgate.toml").unlink()
        have = subprocess.run(["node", "-p", "process.versions.node"], stdout=subprocess.PIPE, text=True).stdout.strip()
        major = int(have.split(".")[0])
        self.with_mise('echo "{\\"FETCHED\\": \\"$3\\"}"\n', listed="16.0.0 18.1.0 18.20.8 22.3.0 22.4.9 22.5.0 22.24.0 99.0.1")
        for wish, want in ((">=16", None), (have, None), (">=22 <22.5", "22.4.9"), ("16 - 18", "18.20.8"), ("^18.12 || ^16", "18.20.8"), (">22.0.0 <22.4 || 18.1.0", "22.3.0"), (">%d" % major, "99.0.1"), ("v18.1.0", "18.1.0")):
            (self.repo / "package.json").write_text(json.dumps({"engines": {"node": wish}}))
            done, rec = self.run_job("--", "sh", "-c", "echo got $FETCHED")
            self.assertIn("\ngot%s\n" % (" node@" + want if want else ""), done.stdout, wish)
            self.assertEqual(rec["languages"], ["node@" + want] if want else [], wish)
        (self.repo / "package.json").unlink()
        (self.repo / ".nvmrc").write_text("22 or 23\n")
        (self.repo / "package.json").write_text('{"engines": {"node": "22.5.0"}}')
        done, rec = self.run_job("--", "true")
        self.assertIn("node: 22 or 23 is not understood, so 22.5.0 counts.", done.stdout)
        self.assertEqual(rec["languages"], ["node@22.5.0"])
        self.assertEqual(self.said(done).count("node"), 1)
        (self.repo / "package.json").unlink()
        done, _ = self.run_job("--", "true")
        self.assertIn("]: node: 22 or 23 is not understood, so the image's runs. This fetches another: --with node@22\n", done.stdout)
        (self.repo / ".nvmrc").write_text("77\n")
        done, rec = self.run_job("--", "true")
        self.assertRegex(rec["reason"], "could not be fetched: .no version of node fits 77.* With the newest version: kgate --with node -- true$")

    def test_the_advice_for_a_java_that_cannot_be_read_keeps_the_one_gradle_runs_on(self):
        (self.repo / "kgate.toml").unlink()
        self.with_mise('echo "{}"\n')
        (self.repo / "gradlew").write_text("")
        (self.repo / "build.gradle.kts").write_text("kotlin { jvmToolchain(Versions.JDK) }\njava { languageVersion = JavaLanguageVersion.of(11) }")
        said = self.said(self.run_job("--", "true")[0])
        advice = re.search(r"\(for 17: (.*?)\)", said)[1]
        done, rec = self.run_job(*shlex.split(advice), "--", "true", env={"KGATE_JVM_DIR": str(self.tmp / "jvm")})
        self.assertEqual(rec["languages"], ["java@temurin-21", "java@temurin-11", "java@temurin-17"], done.stdout)

    def test_a_command_whose_language_nothing_names_is_refused_with_one_that_fetches_it(self):
        (self.repo / "kgate.toml").unlink()
        for command, want in (("go vet", "--with go -- go vet"), ("mvn test", "--with java --with maven -- mvn test"), ("rake test", "--with ruby -- rake test")):
            done, rec = self.run_job("--", *command.split())
            self.assertEqual((done.returncode, self.made()), (69, []), done.stdout)
            self.assertTrue(rec["reason"].endswith(": kgate " + want), rec["reason"])

    def test_every_command_a_refusal_names_is_taken_and_does_what_it_says(self):
        """Each refusal is made, the command in its words is typed as it stands, and it has to run: kgate's own check of the command line and settings, the pod and CMD."""
        (self.repo / "kgate.toml").unlink()
        tools = self.tmp / "tools"
        tools.mkdir()
        for name in ("go", "mvn", "gradle", "bundle", "cargo", "java", "rake", "make"):
            (tools / name).write_text('#!/bin/sh\necho "DID $(basename "$0") $* in $(basename "$PWD")"\n')
            (tools / name).chmod(0o755)
        self.with_mise('echo "{}"\n')
        root, here = self.repo.resolve(), os.getcwd()
        self.addCleanup(os.chdir, here)

        def typed(words, cwd, **settings):
            """What the words in a refusal do when they are typed in `cwd`."""
            command = words.replace("run-and-wake -- ", "")
            if command.startswith("cd "):
                folder, _, command = command[3:].partition(" && ")
                cwd = os.path.join(cwd, *shlex.split(folder))
            for name, value in settings.items():
                self.assertIn(name, command)
                command = command.replace(name, value)
            args = shlex.split(command)
            self.assertEqual(args[0], "kgate", words)
            self.repo = Path(cwd)
            done, rec = self.run_job(*args[1:], env={"PATH": "%s:%s:%s" % (tools, self.bin, os.environ["PATH"])})
            self.repo = root
            self.assertEqual((done.returncode, rec["ran"]), (0, True), words + "\n" + done.stdout)
            return done.stdout, rec

        # `kgate test` of a test in another language: one file and a folder, at the top and from below
        for mark, file, did in (("go.mod", "x_test.go", "go test ./pkg"), ("Cargo.toml", "x_test.rs", "cargo test"), ("pom.xml", "x_test.java", "mvn test"), ("build.gradle", "x_test.kt", "gradle test"), ("Gemfile", "x_test.rb", "bundle exec rake test")):
            project = root / ("sub-" + mark.split(".")[0])
            (project / "pkg").mkdir(parents=True)
            (project / mark).write_text("")
            (project / "pkg" / file).write_text("")
            for cwd in (root, project, project / "pkg") if mark == "go.mod" else (root,):   # only Go's command names a folder
                for path, below in ((project / "pkg" / file, ""), (project / "pkg", "/..." if mark == "go.mod" else "")):
                    os.chdir(cwd)
                    with self.assertRaises(K.Refused) as got:
                        K.test_plan([os.path.relpath(path)])
                    os.chdir(here)
                    out, _ = typed(re.search("type `(.*)`$", str(got.exception))[1], cwd)
                    self.assertIn("DID %s%s in %s\n" % (did, below, project.name), out)

        # a refusal by the client: what was typed, and what the command it names has to do
        outside = self.tmp / "outside.toml"
        (root / "kgate.toml").write_text('image = "%s"\n' % T.DIGEST)
        for text, args, did in (
                ("", ("go", "vet"), "go vet"), ("", ("mvn", "verify"), "mvn verify"), ("", ("rake", "a b"), "rake a b"), ("", ("java", "-version"), "java -version"),
                ('[secrets]\nX = "op://a/b/c"\n', ("make", "check"), "make check"), ('services = ["docker"]\n' + DOCKER_TABLE, ("make", "check"), "make check"), ('cluster = "elsewhere"\n', ("make", "check"), "make check"),
                (None, ("make", "check"), "make check")):
            outside.write_text('image = "%s"\n%s' % (T.DIGEST, text))
            options = ("--profile", "kgate.toml") if text is None else ("--profile", str(outside)) if text else ()
            done, rec = self.run_job(*options, "--", *args)
            self.assertEqual((done.returncode, rec["ran"]), (69, False), done.stdout)
            out, _ = typed(re.search(r"\bkgate .*?-- .*?(?=\. For other settings|$)", rec["reason"])[0], root)
            self.assertIn("DID %s in " % did, out)

        done, rec = self.run_job("--profile", "kgate.toml", "--with", "go", "--cpu", "2", "--", "go", "version")   # what was typed stays
        self.assertIn(" runs: kgate --cpu 2 --with go -- go version. For ", rec["reason"])
        done, rec = self.run_job("--profile", "kgate.toml", "--wait", "60", "--sched-wait", "30", "--", "go", "version")   # and what the command needs comes with it
        self.assertIn(" runs: kgate --wait 60 --sched-wait 30 --with go -- go version. For ", rec["reason"])
        out, _ = typed(re.search("runs: (kgate .*?)\\. For ", rec["reason"])[1], root)
        self.assertIn("DID go version", out)
        done, rec = self.run_job("--profile", "kgate.toml", "--image", K.STANDARD["image"], "--", "go", "version")
        self.assertIn("--with go -- go version. For ", rec["reason"])

        # too little space or memory: the job then has more of it
        full, killed = (K.files_trouble("6Gi", "12544Mi", full=f, killed=not f, settings=None) for f in (True, False))
        outside.write_text(re.search("has the line (.*)$", full)[1] + "\n")
        _, rec = typed(re.search("type (kgate .*? CMD)", full)[1], root, FILE=str(outside), CMD="true")
        self.assertEqual((rec["files_in_memory"], rec["mem_limit"], rec["code"]), ("12288Mi", "6Gi", "unknown"))
        _, rec = typed(re.search("type (kgate .*? CMD)", killed)[1], root, SIZE="12Gi", CMD="true")
        self.assertEqual((rec["mem_limit"], rec["files_in_memory"]), ("12Gi", "6Gi"))
        done, rec = self.run_job("--mem", "8Gi", "--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        _, rec = typed("kgate --mem 8Gi %s -- true" % re.search("add (--mem-limit .*)$", rec["reason"])[1], root)
        self.assertEqual((rec["mem"], rec["mem_limit"]), ("8Gi", "8Gi"))

    def test_a_repository_with_an_image_of_its_own_fetches_nothing_it_did_not_ask_for(self):
        self.origin("https://github.com/cartwmic/repo")
        (self.repo / "go.mod").write_text("go 1.23\n")
        done, rec = self.run_job("--", "true")
        self.assertEqual((done.returncode, rec.get("languages")), (0, None), done.stdout)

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
        for typed, code, says in ((("--", "true"), 69, "image must be pinned by digest"), (("test", "test_y.py"), 0, "ran here, exit 0")):
            done = subprocess.run([sys.executable, "kgate", *typed], cwd=repo, capture_output=True, text=True, timeout=60, env={**os.environ, "XDG_STATE_HOME": str(repo / "state"), "KGATE_SSH": ""})
            self.assertEqual(done.returncode, code, done.stdout + done.stderr)
            self.assertIn(says, done.stdout + done.stderr)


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

    def test_a_test_file_that_git_ignores_does_not_count(self):
        (self.repo / ".gitignore").write_text("venv\n")
        (self.repo / "venv").mkdir()
        (self.repo / "venv/a.test.js").write_text('import test from "node:test"')
        self.assertEqual(K.test_plan(["."])[1][:3], ["python3", "-m", "unittest"])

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
        for typed, want in ((".", "./..."), ("pkg", "./pkg/...")):
            self.assertIn("-- go test %s`" % want, self.told(typed))

    def test_a_test_in_another_language_is_refused_with_the_command_to_type(self):
        for mark, want in (("go.mod", "kgate -- go test ./pkg/utils"), ("Cargo.toml", "kgate -- cargo test"), ("pom.xml", "kgate -- mvn test"), ("gradlew", "kgate -- ./gradlew test"), ("settings.gradle.kts", "kgate -- gradle test"), ("Gemfile", "kgate -- sh -c 'bundle install && bundle exec rake test'"), (None, "kgate -- CMD")):
            (self.repo / "pkg/utils").mkdir(parents=True, exist_ok=True)
            (self.repo / "pkg/utils/x_test.go").write_text("")
            if mark:
                (self.repo / mark).write_text("")
            with self.assertRaises(K.Refused) as got:
                K.test_plan(["pkg/utils/x_test.go"])
            self.assertIn(want + "`", str(got.exception))
            if mark:
                (self.repo / mark).unlink()

    def test_the_nearest_project_names_the_command(self):
        for name in ("gradlew", "settings.gradle", "pom.xml", "app/build.gradle", "examples/settings.gradle", "rust/Cargo.toml", "g/build.gradle", "g/settings.gradle"):
            (self.repo / name).parent.mkdir(exist_ok=True)
            (self.repo / name).write_text("")
        (self.repo / "docs").mkdir()
        for typed, want in (("app", "./gradlew test"), ("examples", "cd examples && run-and-wake -- kgate -- ../gradlew test"), ("rust", "cd rust && run-and-wake -- kgate -- cargo test"), ("docs", "kgate -- mvn test")):
            self.assertIn(want + "`", self.told(typed))
        (self.repo / "r/spec").mkdir(parents=True)
        (self.repo / "r/Gemfile").write_text("")
        self.assertIn("cd r && run-and-wake -- kgate -- sh -c 'bundle install && bundle exec rspec'`", self.told("r/spec"))
        (self.repo / "gradlew").unlink()
        self.assertIn("cd g && run-and-wake -- kgate -- gradle test`", self.told("g"))

    def test_the_command_for_the_python_part_of_a_mixed_folder_and_for_another_runner(self):
        (self.repo / "sub").mkdir()
        (self.repo / "sub/test_p.py").write_text("import pytest\n")
        (self.repo / "sub/a.test.js").write_text("")
        (self.repo / "package.json").write_text('{"scripts": {"test": "jest"}}')
        os.chdir(self.repo / "sub")
        self.assertIn("or `cd .. && run-and-wake -- kgate -- python3 -m pytest sub` for its Python tests", self.told("."))
        self.assertIn("own command, `cd .. && run-and-wake -- kgate -- sh -c 'npm install && npm test'`", self.told("a.test.js"))

    def test_the_command_to_type_runs_in_the_projects_own_folder(self):
        (self.repo / "go/pkg").mkdir(parents=True)
        (self.repo / "go/go.mod").write_text("")
        (self.repo / "go/pkg/x_test.go").write_text("")

        self.assertRegex(self.told("go/pkg/x_test.go"), r"type `cd go && run-and-wake -- kgate -- go test \./pkg`$")
        os.chdir(self.repo / "go/pkg")
        self.assertIn("type `cd .. && run-and-wake -- kgate -- go test ./pkg`", self.told("x_test.go"))


class Languages(unittest.TestCase):
    """What the project files name."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="kt-lang-")
        self.addCleanup(shutil.rmtree, self.root, True)

    def found(self, **files):
        folder = tempfile.mkdtemp(dir=self.root)
        for name, text in files.items():
            Path(folder, name.replace("__", ".")).write_text(text)
        return [f[:2] for f in K.project_languages(folder, folder)]

    def test_each_project_file_names_its_language_and_version(self):
        for files, want in (
                ({"go__mod": "module x\n\ngo 1.24.0\n"}, [("go", "1.24.0")]), ({"go__mod": "go 1.24\ntoolchain go1.25.1\n"}, [("go", "1.25.1")]), ({"go__mod": "module x\n"}, [("go", "latest")]),
                ({"pom__xml": "<project/>"}, [("java", "temurin-21"), ("maven", "3")]), ({"pom__xml": "<maven.compiler.release>8</maven.compiler.release>"}, [("java", "temurin-21"), ("maven", "3")]),
                ({"pom__xml": "<java.version>25</java.version>"}, [("java", "temurin-25"), ("maven", "3")]),
                ({"build__gradle": ""}, [("java", "temurin-21"), ("gradle", "latest")]), ({"settings__gradle__kts": "", "gradlew": ""}, [("java", "temurin-21")]), ({"build__gradle": "", "pom__xml": ""}, [("java", "temurin-21"), ("maven", "3")]),
                ({"build__gradle__kts": "java { toolchain { languageVersion = JavaLanguageVersion.of(17) } }", "gradlew": ""}, [("java", "temurin-17")]), ({"build__gradle__kts": "kotlin { jvmToolchain(8) }", "gradlew": ""}, [("java", "temurin-21"), ("java", "temurin-8")]),
                ({"Gemfile": "source 'x'\n"}, [("ruby", "latest")]), ({"Gemfile": "ruby '3.3.1'\n"}, [("ruby", "3.3.1")]), ({"Gemfile": "ruby '~> 3.2'\n", "__ruby-version": "ruby-3.4.2\n"}, [("ruby", "3.4.2")]),
                ({"uv__lock": ""}, [("uv", "latest")]), ({"pyproject__toml": "[tool.uv]\n"}, [("uv", "latest")]), ({"pyproject__toml": "[tool.black]\n"}, []), ({"Cargo__toml": ""}, []),
                ({"package__json": '{"engines": {"node": ">= 22"}}'}, [("node", ">= 22")]), ({"package__json": '{"engines": {"node": ">=22"}}', "__nvmrc": "v20\n"}, [("node", "v20"), ("node", ">=22")]),
                ({"__nvmrc": "\n22 # LTS\n"}, [("node", "22")]), ({"__nvmrc": "22; not a version\n"}, [("node", None)]), ({"__nvmrc": "lts/jod\n"}, [("node", None)]), ({"__nvmrc": "lts/jod\n", "package__json": '{"engines": {"node": "22"}}'}, [("node", "22")]), ({"build__gradle": "a(JavaLanguageVersion.of(\n  11\n)); b(JavaLanguageVersion.of(17)); c(JavaLanguageVersion.of(21))"}, [("java", "temurin-21"), ("java", "temurin-17"), ("java", "temurin-11"), ("gradle", "latest")]), ({"package__json": '{"engines": {"node": "*"}}'}, [("node", "*")]),
                ({"package__json": "{}"}, []), ({"package__json": "[1]"}, []), ({"package__json": "not json 1"}, [])):
            self.assertEqual(self.found(**files), want, files)

    def test_a_gradle_wrapper_gets_a_java_that_its_gradle_runs_on(self):
        folder = Path(self.root, "g")
        (folder / "gradle/wrapper").mkdir(parents=True)
        (folder / "gradlew").write_text("")
        for version, named, want in (("9.1.0", "", [21]), ("8.5", "", [21]), ("8.4", "", [17]), ("7.2", "", [11]), ("4.10.2", "", [8]), ("9.1.0", "25", [25]), ("8.14", "11", [11]), ("9.0.0", "11", [21, 11]), ("8.0", "21", [17, 21]), ("8.5", "12", [21, 12])):
            (folder / "gradle/wrapper/gradle-wrapper.properties").write_text("distributionUrl=https\\://services.gradle.org/distributions/gradle-%s-bin.zip\n" % version)
            (folder / "build.gradle").write_text("languageVersion = JavaLanguageVersion.of(%s)\n" % named if named else "")
            self.assertEqual(K.project_languages(str(folder), str(folder)), [("java", ("temurin-%d" if java != 12 else "zulu-%d") % java, "build.gradle") for java in want], (version, named))
        (folder / "build.gradle").write_text("")
        for name, text in (("app", "jvmToolchain(17)"), ("lib", "jvmToolchain(11)")):   # each part of the project has its own
            (folder / name).mkdir()
            (folder / name / (name + ".gradle.kts")).write_text(text)
        for at in (folder, folder / "app"):
            self.assertEqual(K.project_languages(str(at), str(folder)), [("java", "temurin-17", "app.gradle.kts"), ("java", "temurin-11", "lib.gradle.kts")])

    def test_a_java_that_is_kept_elsewhere_is_found_or_said(self):
        folder = Path(self.root, "v")
        (folder / "gradle").mkdir(parents=True)
        for name in ("gradlew", "settings.gradle.kts"):
            (folder / name).write_text("")
        (folder / "build.gradle.kts").write_text("kotlin { jvmToolchain(libs.versions.java.get().toInt()) }\n")
        found = lambda: [f for f in K.project_languages(str(folder), str(folder))]
        self.assertEqual(found(), [("java", "temurin-21", "build.gradle.kts"), ("java", None, "build.gradle.kts")])
        (folder / "gradle/libs.versions.toml").write_text('[versions]\njavax-inject = "1"\njavafx = "20.0.1"\njava = "17"\n')
        self.assertEqual(found(), [("java", "temurin-17", "libs.versions.toml")])
        (folder / "build.gradle.kts").write_text('version = "12"\nkotlin { jvmToolchain(libs.versions.java.lang.get().toInt()) }\n')   # not the project's own version
        self.assertEqual(found(), [("java", "temurin-21", "build.gradle.kts"), ("java", None, "build.gradle.kts")])
        (folder / "gradle/libs.versions.toml").write_text('[versions]\njava-lang = "17"\njava = "11"\n')
        self.assertEqual(found(), [("java", "temurin-17", "libs.versions.toml")])
        (folder / "gradle/libs.versions.toml").unlink()
        (folder / "build.gradle.kts").write_text('val target = "17"\nlanguageVersion = JavaLanguageVersion.of(property("javaVersion").toString())\njvmTarget = "8"\n')
        (folder / "gradle.properties").write_text("java=8\njavaVersion=11\norg.gradle.jvmargs=-Xmx2g\n")
        self.assertEqual(found(), [("java", "temurin-21", "build.gradle.kts"), ("java", "temurin-11", "gradle.properties")])
        (folder / "build.gradle.kts").write_text('kotlin { jvmToolchain(Versions.JDK) }\nkotlinOptions { jvmTarget = "11" }\n')   # kept in buildSrc, which is code
        (folder / "gradle.properties").write_text("jdk=11\n")   # another jdk than the one of Versions
        self.assertEqual(found(), [("java", "temurin-21", "build.gradle.kts"), ("java", None, "build.gradle.kts")])
        (folder / "build.gradle.kts").write_text('JavaLanguageVersion.of(Integer.parseInt(String.valueOf(project.property("jdk"))))')
        self.assertEqual(found(), [("java", "temurin-21", "build.gradle.kts"), ("java", "temurin-11", "gradle.properties")])

    def test_a_gradle_build_inside_a_maven_one_keeps_its_own_java_first(self):
        folder = Path(self.root, "m")
        (folder / "g").mkdir(parents=True)
        (folder / "pom.xml").write_text("<project/>")
        (folder / "g/build.gradle").write_text("languageVersion = JavaLanguageVersion.of(17)")
        self.assertEqual([f[1] for f in K.project_languages(str(folder / "g"), str(folder))], ["temurin-17", "temurin-21", "3", "latest"])   # Java for Gradle, Java for Maven, Maven, Gradle
        self.assertEqual([f[1] for f in K.project_languages(str(folder), str(folder))], ["temurin-21", "3"])
        (folder / "g/build.gradle").rename(folder / "g/build.gradle.kts")
        (folder.parent / "build.gradle").write_text("")   # a build further up does not hide the nearest one
        self.assertIn(("gradle", "latest", "build.gradle.kts"), K.project_languages(str(folder / "g"), str(folder.parent)))

    def test_the_file_nearest_to_the_command_counts_and_none_above_the_repository(self):
        inner = Path(self.root, "repo/sub")
        inner.mkdir(parents=True)
        Path(self.root, "go.mod").write_text("go 1.1\n")
        self.assertEqual(K.project_languages(str(inner), str(inner.parent)), [])
        (inner.parent / "go.mod").write_text("go 1.2\n")
        self.assertEqual(K.project_languages(str(inner), str(inner.parent)), [("go", "1.2", "go.mod")])


if __name__ == "__main__":
    unittest.main()
