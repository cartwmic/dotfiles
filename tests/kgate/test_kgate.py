"""Tests for dot_local/bin/executable_kgate.tmpl (rendered here for the personal profile).

Pure parts are called directly (tree hash against real git, profile, version match, pod spec, markers, peak meter).
The client also runs as a real process against a scripted cluster: a fake `ssh` first on PATH answers the kubectl
commands the client sends and runs the "pod" on this machine, and a fake `op` returns scripted secrets. Everything is
checked from outside: exit codes, output, the job record, files that came back, and what the fake cluster was sent.
"""
import contextlib
import fcntl
import functools
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import tarfile
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import inproc
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_slice  # noqa: E402  (execute-template reads a slice of the source: only the templates its text reaches)
TEMPLATE = ROOT / "dot_local/bin/executable_kgate.tmpl"
DIGEST = "ghcr.io/cartwmic/kgate@sha256:" + "ab" * 32
G14 = "cartwmic-g14-wsl"
FAKE_TOKEN = "ops_fake-token-for-tests-only"  # a stand-in service-account token; never a real one
NO_TOKEN = "1Password service account token not set; refusing to use the desktop app (playbook 78819cbd)"


FAKE_NPM = """#!/bin/sh
echo "npm $*" >> "$FAKE_LOG"
case "$1" in
  -v|--version) echo 11.0.0 ;;
  ci)
    [ -z "$FAKE_NPM_FAIL" ] || { echo "npm error broke" >&2; exit 1; }
    mkdir -p node_modules/pkg && echo "built by npm ci" > node_modules/pkg/index.js
    ;;
  *) echo "ran npm $*" ;;
esac
"""
FAKE_NODE = """#!/bin/sh
echo v24.0.0
"""


def live_client(test, **kwargs):
    child = subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, **kwargs)
    test.addCleanup(child.communicate, timeout=10)
    return child


def render_script(profile):
    return _render_script(profile, TEMPLATE.read_text())


@functools.cache
def _render_script(profile, template):
    """kgate as chezmoi deploys it for a profile: the template through real chezmoi, with a throwaway config (the user's own
    config and its hooks are never read). Only the 1Password help lines depend on the profile. One call per profile and template text in a process."""
    with tempfile.TemporaryDirectory(prefix="kgate-render-") as tmp:
        config = Path(tmp) / "chezmoi.yaml"
        config.write_text("data:\n  profile: %s\n" % profile)
        r = subprocess.run(["chezmoi", "--source", str(source_slice.source_for(template)), "--config", str(config), "--config-format", "yaml", "--destination",
                            str(Path(tmp) / "home"), "--persistent-state", str(Path(tmp) / "state.boltdb"), "--no-tty", "execute-template"],
                           input=template, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    return r.stdout


_SCRIPT_DIR = None if os.environ.get("KGATE_SCRIPT") else tempfile.mkdtemp(prefix="kgate-script-")
if _SCRIPT_DIR:
    SCRIPT = Path(_SCRIPT_DIR) / "kgate"
    SCRIPT.write_text(render_script("personal"))
    SCRIPT.chmod(0o755)
else:
    SCRIPT = Path(os.environ["KGATE_SCRIPT"])
SCRIPT_IS_SHARED = _SCRIPT_DIR is None   # KGATE_SCRIPT names a script some other process rendered and will remove: no module here removes it, or needs a copy of it


def load():
    sys.dont_write_bytecode = True  # the script lives in dot_local/bin; leave no __pycache__ there
    loader = importlib.machinery.SourceFileLoader("kgate_under_test", str(SCRIPT))
    spec = importlib.util.spec_from_loader("kgate_under_test", loader)
    mod = importlib.util.module_from_spec(spec)
    code = loader.get_code("kgate_under_test")   # what exec_module compiles, kept: inproc runs the same code for each client it makes, so the script is compiled once per process
    inproc.share_code(SCRIPT, code)
    exec(code, mod.__dict__)
    return mod


K = load()

_CACHE_HOME = tempfile.mkdtemp(prefix="kt-cache-")
os.environ["XDG_CACHE_HOME"] = _CACHE_HOME  # no test reads or writes the real ~/.cache/kgate, even one that calls op_read in this process
_COORDINATOR_STATE = tempfile.mkdtemp(prefix="kt-coordinator-")
os.environ["COORDINATOR_STATE_DIR"] = _COORDINATOR_STATE  # no test reads the real coordinator's brake/ folder: a pause that is on there would hold every job


def tearDownModule():
    for kept in _COMMITTED.values():
        shutil.rmtree(kept, True)
    _COMMITTED.clear()   # another module of this process may still call commit_once
    shutil.rmtree(_CACHE_HOME, True)
    shutil.rmtree(_COORDINATOR_STATE, True)
    if _SCRIPT_DIR:
        shutil.rmtree(_SCRIPT_DIR, True)


def git(cwd, *args, **env):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t", **env})


def gitout(cwd, *args):
    """git's stdout as text (stripped)."""
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout.strip()


class TreeHash(unittest.TestCase):
    @pruned
    def test_equals_what_git_write_tree_gives(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            git(d, "init", "-q")
            (d / "a.b").write_text("one\n")
            (d / "a").mkdir()
            (d / "a" / "b").write_text("two\n")
            (d / "a" / "run.sh").write_text("#!/bin/sh\n")
            (d / "a" / "run.sh").chmod(0o755)
            (d / "z").mkdir()
            (d / "z" / "deep").mkdir()
            (d / "z" / "deep" / "f").write_bytes(b"\x00\x01binary\xff")
            (d / "empty").write_text("")
            (d / "link").symlink_to("a/b")
            (d / "üñí code.txt").write_text("unicode name\n")
            git(d, "add", "-A")
            want = subprocess.run(["git", "-C", str(d), "write-tree"], check=True, stdout=subprocess.PIPE, text=True).stdout.strip()
            files = subprocess.run(["git", "-C", str(d), "ls-files", "-z"], check=True, stdout=subprocess.PIPE).stdout.split(b"\0")
            files = [os.fsdecode(f) for f in files if f]
            self.assertEqual(K.tree_hash(str(d), files), want)

    def test_one_changed_byte_changes_it(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "f").write_text("x")
            before = K.tree_hash(d, ["f"])
            (Path(d) / "f").write_text("y")
            self.assertNotEqual(K.tree_hash(d, ["f"]), before)

    def test_mode_matters(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "f"
            f.write_text("x")
            before = K.tree_hash(d, ["f"])
            f.chmod(0o755)
            self.assertNotEqual(K.tree_hash(d, ["f"]), before)


class Profile(unittest.TestCase):
    GOOD = '''
image = "%s"
cpu = 2
memory = "4Gi"
[tools]
node = "24.22.2"
helm = { version = "4.2.3", cmd = "helm version --short" }
[secrets]
NODE_AUTH_TOKEN = "op://developer/item/password"
''' % DIGEST

    @pruned
    def test_parses(self):
        p = K.parse_profile(self.GOOD)
        self.assertEqual(p["tools"], {"node": ("24.22.2", None), "helm": ("4.2.3", "helm version --short")})
        self.assertEqual(p["secrets"], {"NODE_AUTH_TOKEN": "op://developer/item/password"})

    @pruned
    def test_user_defaults_to_non_root_and_must_be_uid_gid(self):
        self.assertEqual(K.parse_profile("")["user"], "1000:1000")
        self.assertEqual(K.parse_profile('user = "0:0"')["user"], "0:0")
        for bad in ('user = "node"', 'user = 1000', 'user = "1000"'):
            with self.assertRaises(K.Unavailable, msg=bad):
                K.parse_profile(bad)

    @pruned
    def test_the_split_table_is_kgate_splits_and_does_not_change_the_profile(self):
        with_split = K.parse_profile(self.GOOD + '\n[split]\nlist = "ls"\nrun = "sh {items}"\npods = 4\n')
        self.assertEqual(with_split, K.parse_profile(self.GOOD))
        with self.assertRaises(K.Unavailable) as e:
            K.parse_profile('nope = 1\n[split]\nlist = "ls"')
        self.assertIn("unknown keys: nope", str(e.exception))

    @pruned
    def test_rejects_bad_shapes(self):
        for bad in ['nope = 1', '[tools]\nnode = 24', '[tools]\nnode = {cmd = "x"}', '[secrets]\nX = "plain"',
                    '[secrets]\n"1X" = "op://a/b/c"', 'services = "docker"', 'image = ']:
            with self.assertRaises(K.Unavailable, msg=bad):
                K.parse_profile(bad)

    def test_settings(self):
        K.check_settings(DIGEST, 2, "4Gi")
        for args in [("node:24", 2, "4Gi"), (DIGEST, 0, "4Gi"), (DIGEST, 2, "4G"), (DIGEST, "2", "4Gi"), (None, 2, "4Gi")]:
            with self.assertRaises(K.Unavailable, msg=str(args)):
                K.check_settings(*args)

    @pruned
    def test_memory_limit_parses_and_defaults_to_none(self):
        self.assertIsNone(K.parse_profile(self.GOOD)["memory_limit"])
        self.assertEqual(K.parse_profile('memory = "1Gi"\nmemory_limit = "2Gi"')["memory_limit"], "2Gi")

    def test_homelab_ephemeral_storage_and_its_limit_parse(self):
        p = K.parse_profile('ephemeral_storage = "8Gi"\nephemeral_storage_limit = "12Gi"')
        self.assertEqual((p["ephemeral_storage"], p["ephemeral_storage_limit"]), ("8Gi", "12Gi"))
        p = K.parse_profile("")
        self.assertEqual((p["ephemeral_storage"], p["ephemeral_storage_limit"]), (None, None))
        K.parse_profile('ephemeral_storage_limit = "1Gi"')   # equal to the default request is allowed

    def test_bad_homelab_ephemeral_storage_is_refused(self):
        for bad in ('ephemeral_storage = "20G"', 'ephemeral_storage = 20', 'ephemeral_storage_limit = "20G"', 'ephemeral_storage_limit = 1',
                    'ephemeral_storage_limit = "512Mi"',                                # below the default request
                    'files_on_disk = "a reason"\nephemeral_storage_limit = "2Gi"',      # below the default request of a job with its files on disk
                    'ephemeral_storage = "8Gi"\nephemeral_storage_limit = "4Gi"',       # below the request
                    'cluster = "example"\nephemeral_storage_limit = "20Gi"'):           # a kubectl cluster's limit is its request
            with self.assertRaises(K.Unavailable, msg=bad):
                K.parse_profile(bad)

    @pruned
    def test_priority_class_is_kgate_or_kgate_first_on_the_homelab_only(self):
        # opt-in (coordinator decision #2874): unset keeps the pod in `kgate`; `kgate-first` puts it ahead of waiting `kgate` pods (homelab `k8s/kgate/priorityclass-first.yaml`).
        self.assertIsNone(K.parse_profile("")["priority_class"])
        for ok in ("kgate", "kgate-first", "kgate-main"):   # `kgate-main` (homelab#440, value -40) is the coordinator's main run
            self.assertEqual(K.parse_profile('priority_class = "%s"' % ok)["priority_class"], ok)
        for bad in ('priority_class = "homelab-critical"', 'priority_class = "kgate-last"', 'priority_class = ""', 'priority_class = 1', 'priority_class = true',
                    'cluster = "example"\npriority_class = "kgate"', 'cluster = "example"\npriority_class = "kgate-first"'):   # a kubectl cluster's own policy decides its class
            with self.assertRaises(K.Unavailable, msg=bad):
                K.parse_profile(bad)

    def test_a_homelab_profile_may_set_a_cpu_limit_that_is_a_whole_number(self):
        self.assertIsNone(K.parse_profile("")["cpu_limit"])
        self.assertEqual(K.parse_profile("cpu_limit = 8")["cpu_limit"], 8)
        for bad in ("cpu_limit = 0", 'cpu_limit = "8"', "cpu_limit = true", "cpu_limit = 2.5"):
            with self.assertRaises(K.Unavailable, msg=bad):
                K.parse_profile(bad)

    def test_memory_limit_must_be_at_least_the_request(self):
        K.check_settings(DIGEST, 2, "256Mi", "512Mi")
        K.check_settings(DIGEST, 2, "1Gi", "1024Mi")  # equal is the old behaviour
        for args in [(DIGEST, 2, "1Gi", "512Mi"), (DIGEST, 2, "1Gi", "2G"), (DIGEST, 2, "1Gi", "0Mi"), (DIGEST, 2, "1Gi", 512)]:
            with self.assertRaises(K.Unavailable, msg=str(args)):
                K.check_settings(*args)

    def test_version_match_is_whole_version(self):
        self.assertTrue(K.version_found("v24.22.2", "24.22.2"))
        self.assertTrue(K.version_found("ansible-lint 26.10.1 using ansible-core:2.19.14", "2.19.14"))
        self.assertTrue(K.version_found("rustc 1.98.0 (abc 2026-01-01)", "1.98.0"))
        self.assertFalse(K.version_found("rustc 11.98.0", "1.98.0"))
        self.assertFalse(K.version_found("rustc 1.98.01", "1.98.0"))
        self.assertFalse(K.version_found("rustc 1.98.0.1", "1.98.0"))
        self.assertFalse(K.version_found("", "1.0.0"))


class PodSpec(unittest.TestCase):
    def pod(self, **kw):
        args = dict(job="kgate-1-2", image=DIGEST, cpu=3, memory="6Gi", node=None, secret_env={}, pull=None, memory_limit=None,
                    ephemeral=K.EPHEMERAL_DEFAULT, ephemeral_limit=None)
        extra = {k: kw.pop(k) for k in ("priority_class", "cpu_limit", "pool_labels", "queue_active") if k in kw}   # passed only when a test sets them: the defaults are the signature's own
        args.update(kw)
        items = K.pod_manifests(args["job"], args["image"], args["cpu"], args["memory"], args["node"], args["secret_env"], args["pull"],
                                memory_limit=args["memory_limit"], ephemeral=args["ephemeral"],
                                ephemeral_limit=args["ephemeral_limit"], **extra)["items"]
        return items[-1], items[:-1]

    @pruned
    def test_limits_and_jobs_follow_the_request(self):
        pod, _ = self.pod()
        c = pod["spec"]["containers"][0]
        self.assertEqual(c["resources"]["requests"], {"cpu": "3", "memory": "6Gi", "ephemeral-storage": "4Gi"})
        self.assertEqual(c["resources"]["limits"], {"memory": "6Gi", "ephemeral-storage": "12Gi", "cpu": "3"})
        env = {e["name"]: e.get("value") for e in c["env"]}
        self.assertEqual((env["CARGO_BUILD_JOBS"], env["RAYON_NUM_THREADS"], env["MAKEFLAGS"]), ("3", "3", "-j3"))
        self.assertEqual(c["image"], DIGEST)
        self.assertEqual(c["command"], ["tini", "--", "sleep", "infinity"], "PID 1 is an init, so orphans are reaped")

    @pruned
    def test_request_and_limit_render_separately(self):
        pod, _ = self.pod(memory="256Mi", memory_limit="512Mi")
        c = pod["spec"]["containers"][0]
        self.assertEqual(c["resources"], {"requests": {"cpu": "3", "memory": "256Mi", "ephemeral-storage": "4Gi"}, "limits": {"memory": "512Mi", "ephemeral-storage": "12Gi", "cpu": "3"}})

    @pruned
    def test_the_pod_asks_for_ephemeral_storage_and_a_profile_can_change_it(self):
        # dotfiles#484: a pod with no request is the first one the kubelet evicts when the node is short on disk, and the scheduler cannot keep it off a full node.
        self.assertEqual(K.EPHEMERAL_DEFAULT, "4Gi")
        pod, _ = self.pod()
        self.assertEqual(pod["spec"]["containers"][0]["resources"]["requests"]["ephemeral-storage"], "4Gi")
        pod, _ = self.pod(ephemeral="8Gi")
        self.assertEqual(pod["spec"]["containers"][0]["resources"]["requests"]["ephemeral-storage"], "8Gi")

    @pruned
    def test_the_pod_has_a_default_ephemeral_storage_limit_that_never_falls_below_the_request(self):
        # 2026-11-16 13:37Z (agent-4): a gate with no limit fills the node's disk and the kubelet evicts its neighbours. With a limit it is the one evicted, reported as `evicted:`.
        self.assertEqual(K.EPHEMERAL_LIMIT_DEFAULT, "12Gi")
        pod, _ = self.pod()
        self.assertEqual(pod["spec"]["containers"][0]["resources"]["limits"]["ephemeral-storage"], "12Gi")
        pod, _ = self.pod(ephemeral="25Gi")   # a profile that raises only the request (a Python environment build): a limit below it would be refused by the API
        self.assertEqual(pod["spec"]["containers"][0]["resources"]["limits"]["ephemeral-storage"], "25Gi")
        pod, _ = self.pod(ephemeral="12Gi")
        self.assertEqual(pod["spec"]["containers"][0]["resources"]["limits"]["ephemeral-storage"], "12Gi")
        pod, _ = self.pod(ephemeral_limit="40Gi")   # an explicit limit wins, larger or smaller than the default
        self.assertEqual(pod["spec"]["containers"][0]["resources"]["limits"]["ephemeral-storage"], "40Gi")
        pod, _ = self.pod(ephemeral_limit="5Gi")
        self.assertEqual(pod["spec"]["containers"][0]["resources"]["limits"]["ephemeral-storage"], "5Gi")

    def test_an_ephemeral_storage_limit_is_rendered_when_set(self):
        pod, _ = self.pod(ephemeral="1Gi", ephemeral_limit="2Gi")
        self.assertEqual(pod["spec"]["containers"][0]["resources"]["limits"], {"memory": "6Gi", "ephemeral-storage": "2Gi", "cpu": "3"})

    @pruned
    def test_the_pod_runs_in_the_kgate_priority_class_and_only_on_the_homelab(self):
        # A PriorityClass orders scheduling, preemption and eviction: below every app and system pod (homelab `k8s/kgate/priorityclass.yaml`, -100, preemptionPolicy Never).
        # It gives the pod no CPU share at run time. The kubectl cluster's own policy decides its pods' class.
        pod, _ = self.pod()
        self.assertEqual(pod["spec"].get("priorityClassName"), "kgate")
        self.assertEqual(K.PRIORITY_CLASS, "kgate")

    @pruned
    def test_the_pod_runs_in_kgate_first_only_when_asked(self):
        pod, _ = self.pod(priority_class="kgate-first")
        self.assertEqual(pod["spec"]["priorityClassName"], "kgate-first")
        pod, _ = self.pod(priority_class="kgate")
        self.assertEqual(pod["spec"]["priorityClassName"], "kgate")

    def test_the_cpu_limit_defaults_to_the_request_and_a_profile_value_replaces_it(self):
        # a pod can never use more CPU than the slot it asked for (docs/kgate.md "CPU slots"); a profile that sets cpu_limit gets limits.cpu equal to it, a string like the request.
        pod, _ = self.pod()
        res = pod["spec"]["containers"][0]["resources"]
        self.assertEqual(res["limits"], {"memory": "6Gi", "ephemeral-storage": "12Gi", "cpu": "3"})
        self.assertEqual(res["limits"]["cpu"], res["requests"]["cpu"])
        pod, _ = self.pod(cpu_limit=5)
        res = pod["spec"]["containers"][0]["resources"]
        self.assertEqual((res["requests"]["cpu"], res["limits"]["cpu"]), ("3", "5"))

    @pruned
    def test_default_render_is_byte_identical_to_the_one_before_memory_limit(self):
        # the pins moved once, when every pod gained the compile caches and the worker counts (tuning_env), and again when the compile caches moved from /tmp to /var/tmp (the only change: NODE_COMPILE_CACHE and PYTHONPYCACHEPREFIX); a profile without scratch_tmpfs or tmp_tmpfs still renders no memory volume
        # sha256 of json.dumps(manifests); re-pinned 2026-12-24 for automountServiceAccountToken false (the only change), 2026-12-03 for the default CPU limit (limits.cpu = the request) and the removal of the agent-host pod anti-affinity (the only two changes), 2026-12-01 for the G14 becoming pin-only (the weight-100 G14 term goes; an unpinned pod gains the G14 in its required NotIn; the only change), 2026-11-08 for the G14 preference (the only change from the agent-4 overflow render, #263), 2026-11-16 for the 4 h pod bound (the only change: activeDeadlineSeconds 28800 to 14400, dotfiles#479), and 2026-11-16 for the ephemeral-storage request (the only change: requests gain "ephemeral-storage": "4Gi", dotfiles#484), and 2026-11-16 for the default ephemeral-storage limit (the only changes: the request 3Gi to 4Gi, and limits gain "ephemeral-storage": "12Gi"), and 2026-11-16 for the PriorityClass (the only change: the pod spec gains "priorityClassName": "kgate"), and 2026-11-16 for agent-3 (the only change: the NotIn hostname list gains "ubuntu-server-k8s-agent-3", decision #3311), and 2026-11-22 for the agent host pod anti-affinity (the only change: the affinity gains "podAntiAffinity" against app=agent-host in namespace agent-host), and 2026-12-22 for the machines' label in place of their names (the only changes: the node affinity, and topologySpreadConstraints on an unpinned pod)
        cases = [
            (K.pod_manifests("kgate-1-2", DIGEST, 3, "6Gi", None, {}, None), "64bed6c5a49b93fbf3017e4d4f26583d03f9436443b0ac336c6b10a79b329bac"),
            (K.pod_manifests("kgate-1-2", DIGEST, 2, "1Gi", "ubuntu-server-k8s-agent-1", {"TOK": b"s3cret"}, ("ghcr.io", "u", b"pw")),
             "02c8739e9a8fbe7584e7236e59d7b62b3c4b87622170a43aed2e83c1997e7f74"),
            (K.pod_manifests("kgate-9-9", DIGEST, 1, "512Mi", None, {}, None, 1000), "3b07420eb3e755bc140d91a8b6dab4b8c80faf3949bc51f68e029290b6cb8df0"),
        ]
        for manifests, want in cases:
            self.assertEqual(hashlib.sha256(json.dumps(manifests).encode()).hexdigest(), want)

    ARCH = {"key": "kubernetes.io/arch", "operator": "In", "values": ["amd64"]}

    def affinity(self, **kw):
        a = self.pod(**kw)[0]["spec"]["affinity"]["nodeAffinity"]
        (term,) = a["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]   # two terms would be an "or"
        return term["matchExpressions"], a["preferredDuringSchedulingIgnoredDuringExecution"]

    def test_the_machines_label_says_which_take_an_ordinary_job_and_which_only_when_the_others_are_full(self):
        required, preferred = self.affinity()
        self.assertEqual(required, [self.ARCH, {"key": K.NODE_LABEL, "operator": "In", "values": ["yes", "last"]}])
        self.assertEqual(preferred, [{"weight": 100, "preference": {"matchExpressions": [{"key": K.NODE_LABEL, "operator": "In", "values": ["yes"]}]}}])

    def test_ordinary_jobs_are_spread_over_the_machines_softly_and_a_last_machine_stays_behind(self):
        sent = self.pod()[0]
        (rule,) = sent["spec"]["topologySpreadConstraints"]
        self.assertEqual((rule["topologyKey"], rule["whenUnsatisfiable"]), ("kubernetes.io/hostname", "ScheduleAnyway"))
        self.assertEqual(rule["labelSelector"], {"matchLabels": {"app": sent["metadata"]["labels"]["app"]}}, "it counts kgate's own pods")
        self.assertNotIn("topologySpreadConstraints", self.pod(node=G14)[0]["spec"])

        def score(counts, i, yes):   # the scheduler's sum for machine i: node affinity and spread, both of weight 2 (kubernetes v1.33, podtopologyspread/scoring.go)
            raw = [n * math.log(len(counts) + 2) + rule["maxSkew"] - 1 for n in counts]
            return 2 * 100 * yes + 2 * int(100 * (max(raw) + min(raw) - raw[i]) / max(raw))
        for n in range(1, 11):
            self.assertGreater(score([n, n, 0], 0, True), score([n, n, 0], 2, False) + 20, "two `yes` machines with %d jobs each, an empty `last` one" % n)
            self.assertGreater(score([n, n - 1], 1, True), score([n, n - 1], 0, True) + 10, "the `yes` machine with fewer jobs")

    def test_a_pinned_pod_lands_on_that_machine_only_and_only_while_its_label_allows_it(self):
        required, _ = self.affinity(node=G14)
        self.assertEqual(required, [self.ARCH, {"key": K.NODE_LABEL, "operator": "In", "values": ["yes", "pinned"]},
                                    {"key": "kubernetes.io/hostname", "operator": "In", "values": [G14]}])

    def test_kgate_names_no_machine_and_writes_the_label_once(self):
        text = SCRIPT.read_text()
        self.assertEqual([n for n in FAKE_NODE_NAMES.split() if n in text and n != "omarchy"], [])   # omarchy is also the name of a Linux distribution
        self.assertEqual(text.count(K.NODE_LABEL), 1)

    @pruned
    def test_prefer_nodes_in_a_profile_is_still_read_so_old_profiles_parse(self):
        base = 'image = "%s"\n' % DIGEST
        self.assertTrue(K.parse_profile(base)["prefer_nodes"])
        self.assertFalse(K.parse_profile(base + "prefer_nodes = false\n")["prefer_nodes"])
        with self.assertRaises(K.Unavailable):
            K.parse_profile(base + 'prefer_nodes = "no"\n')

    def test_a_pod_may_share_a_node_with_the_agent_host(self):
        # the required pod anti-affinity against the agent host (2026-11-22, agent-1 load 82) is gone: each pod's CPU limit equals its request, so it cannot take the host's headroom; pinned jobs too
        for kw in ({}, {"node": "ubuntu-server-k8s-agent-1"}, {"node": G14}):
            pod, _ = self.pod(**kw)
            self.assertNotIn("podAntiAffinity", pod["spec"]["affinity"])
            self.assertNotIn("agent-host", json.dumps(pod))

    def test_finishing_groups_make_room_for_a_second_worker_without_cutting_live_memory(self):
        mib = 1 << 20
        before = {"cpu": 8, "memory": 4864 * mib}
        spare = {"cpu": 6, "memory": 3500 * mib}
        self.assertFalse(all(spare[k] >= v for k, v in before.items()))
        after = K.workflow_reservation(before, 6, 2400 * mib, 768 * mib)
        self.assertTrue(all(spare[k] + before[k] - after[k] >= v for k, v in before.items()))
        self.assertEqual(after["memory"], 3168 * mib)
        for used in (None, 5200 * mib):
            self.assertEqual(K.workflow_reservation(before, 2, used, 768 * mib), dict(before, cpu=2))

    def test_workflow_workers_use_separate_hosts_without_naming_either(self):
        def preference(path):
            pod = self.pod(pool_labels=[K.NODE_LABEL + "-large"], queue_active=path)[0]
            affinity = pod["spec"]["affinity"]
            self.assertNotIn("kubernetes.io/hostname", str(affinity["nodeAffinity"]))
            anti = affinity["podAntiAffinity"]
            term = anti["requiredDuringSchedulingIgnoredDuringExecution"][0]
            self.assertEqual(term["topologyKey"], "kubernetes.io/hostname")
            run = pod["metadata"]["labels"]["kgate-workflow"]
            self.assertEqual(term["labelSelector"]["matchLabels"], {"kgate-workflow": run})
            return run
        self.assertEqual(preference("one/active-1"), preference("one/active-2"))
        self.assertNotEqual(preference("one/active-1"), preference("two/active-1"))

    def test_a_compiler_wait_only_blocks_jobs_that_need_the_same_pool(self):
        large, compiler = K.NODE_LABEL + "-large", K.NODE_LABEL + "-avx2"
        def shape(*labels, node=None):
            return K.pod_shape(self.pod(node=node, pool_labels=labels)[0])
        linux = shape(large, compiler)
        workflow = shape(large, node="second")
        for ahead, mine, expected in ((linux, workflow, False), (linux, shape(large), False),
                                      (linux, linux, True), (shape(large), linux, True),
                                      (shape(large), shape(), False), (shape(), workflow, True)):
            self.assertEqual(K.blocks(ahead, mine), expected)
            self.assertEqual(K.holds_back({"shape": json.loads(json.dumps(ahead))}, mine), expected)

    @pruned
    def test_an_unpinned_pod_waiting_for_room_does_not_block_a_pod_pinned_to_a_pin_only_node(self):
        # blocks() answers "does the wait of `ahead` mean `mine` cannot be placed either"; an unpinned pod can never use a machine labelled `pinned`, so it does not
        shape = lambda node: K.pod_shape(self.pod(node=node)[0])
        unpinned, g14, agent1 = shape(None), {**shape(G14), "pin_only": True}, shape("ubuntu-server-k8s-agent-1")
        self.assertFalse(K.blocks(unpinned, g14))
        self.assertFalse(K.holds_back({"shape": unpinned}, g14))     # a local queue ticket
        self.assertTrue(K.blocks(unpinned, agent1))                   # a node that takes unpinned pods is still shared
        self.assertTrue(K.blocks(unpinned, unpinned))
        self.assertTrue(K.blocks(g14, g14))                           # two jobs pinned to the G14 still queue behind each other
        self.assertFalse(K.blocks(g14, unpinned))                     # and a G14-pinned wait says nothing about an unpinned job

    @pruned
    def test_secrets_are_secrets_not_env_values(self):
        pod, secrets = self.pod(secret_env={"TOK": b"s3cret"}, pull=("ghcr.io", "u", b"pw"))
        self.assertNotIn("s3cret", json.dumps(pod))
        self.assertEqual({s["metadata"]["name"] for s in secrets}, {"kgate-1-2-env", "kgate-1-2-pull"})
        self.assertEqual(pod["spec"]["containers"][0]["envFrom"], [{"secretRef": {"name": "kgate-1-2-env"}}])
        self.assertEqual(pod["spec"]["imagePullSecrets"], [{"name": "kgate-1-2-pull"}])


class RunAsUser(unittest.TestCase):
    def test_root_in_the_pod_hands_the_tree_to_the_user(self):
        with tempfile.TemporaryDirectory() as d:
            tree = Path(d) / "wt"
            (tree / "sub").mkdir(parents=True)
            (tree / "sub" / "f").write_text("x")
            made_by_root = Path(d + K.PYCACHE_DIR) / "usr/lib/python3/json"   # what the runner's own imports leave before CMD's user exists
            made_by_root.mkdir(parents=True)
            (made_by_root / "__init__.cpython-314.pyc").write_bytes(b"")
            owned = []
            job = {"uid": 1000, "gid": 1001, "own": [str(tree)]}
            how, env = K.prepare_user(job, euid=0, chown=lambda p, u, g: owned.append((p, u, g)), root=d)
            self.assertEqual(how, {"user": 1000, "group": 1001, "extra_groups": []})
            self.assertEqual(env, {"HOME": "/cache/u1000/home", "npm_config_cache": "/cache/u1000/npm", "CARGO_HOME": "/cache/u1000/cargo"})
            paths = {p for p, u, g in owned}
            self.assertTrue({str(tree), str(tree / "sub"), str(tree / "sub" / "f"), d + "/out", d + "/cache/u1000/home"} <= paths)
            # the compile caches are the user's, with what root already wrote in them, so CMD's Python and node can write their caches
            self.assertTrue({d + K.PYCACHE_DIR, str(made_by_root), str(made_by_root / "__init__.cpython-314.pyc"), d + K.NODE_CACHE_DIR} <= paths, paths)
            self.assertTrue(all((u, g) == (1000, 1001) for p, u, g in owned))

    def test_a_cache_the_image_made_a_link_is_not_walked(self):
        with tempfile.TemporaryDirectory() as d:
            elsewhere = Path(d) / "elsewhere"
            elsewhere.mkdir()
            (elsewhere / "f").write_text("x")
            link = Path(d + K.PYCACHE_DIR)
            link.parent.mkdir(parents=True)
            link.symlink_to(elsewhere)
            owned = []
            K.prepare_user({"uid": 1000, "gid": 1001, "own": []}, euid=0, chown=lambda p, u, g: owned.append(p), root=d)
            self.assertNotIn(str(link), owned)
            self.assertFalse([p for p in owned if p.startswith(str(link) + "/")], owned)
            self.assertIn(d + K.NODE_CACHE_DIR, owned)

    def test_the_pod_runner_writes_no_bytecode_even_when_it_stops_early(self):
        """Root's imports after prepare_user would put root-owned folders back into the cache it handed over."""
        keep = sys.dont_write_bytecode
        try:
            sys.dont_write_bytecode = False
            with tempfile.TemporaryDirectory() as d, self.assertRaises(OSError):
                K.pod_main(os.path.join(d, "no-such-job.json"))
            self.assertTrue(sys.dont_write_bytecode)
        finally:
            sys.dont_write_bytecode = keep

    def test_uid_zero_or_a_non_root_pod_changes_nothing(self):
        self.assertEqual(K.prepare_user({"uid": 0, "gid": 0, "own": []}, euid=0), ({}, {}))
        self.assertEqual(K.prepare_user({"uid": 1000, "gid": 1000, "own": []}, euid=1000), ({}, {}))


class NodeCache(unittest.TestCase):
    """The node cache (/cache in the pod, /var/lib/kgate/cache on the node) is bounded: dotfiles#484, coordinator decision #2755."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kc-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "cache"
        self.root.mkdir()
        self.fds = []
        # Entry times count back from an hour ahead of the real clock. An entry's ctime (set when the test makes it) and the atime a listing sets are the real now,
        # and a tree's use is the newest of mtime, atime and ctime; times in the future keep every entry's age above both, whatever the clock or its tie-breaks do.
        self.epoch = time.time() + 3600

    def lock(self):
        fd = os.open(str(self.root / K.CACHE_LOCK), os.O_RDWR | os.O_CREAT, 0o666)
        self.fds.append(fd)
        self.addCleanup(os.close, fd)
        return fd

    def entry(self, rel, age, kib=64):
        """An entry of about `kib` KiB whose newest file was last used `age` seconds ago."""
        path = self.root / rel
        path.mkdir(parents=True)
        (path / "blob").write_bytes(b"x" * kib * 1024)
        t = self.epoch - age
        for each in (path / "blob", path):
            os.utime(each, (t, t))
        return path

    def size(self, *paths):
        return sum(K.entry_use(str(p))[0] for p in paths)

    @pruned
    def test_entries_are_whole_trees_below_the_user_folders(self):
        for rel in ("npm", "cargo-registry", "u1000/npm", "u1000/cargo", "u1000/home/go", "u1000/home/n26", "u1000/home/.cache/go-build", "u1000/home/.cache/ms-playwright"):
            self.entry(rel + "/x", 1)
        (self.root / K.CACHE_LOCK).write_text("")
        self.assertEqual(sorted(os.path.relpath(p, self.root) for p in K.cache_entries(str(self.root))),
                         ["cargo-registry", "npm", "u1000/cargo", "u1000/home/.cache/go-build", "u1000/home/.cache/ms-playwright", "u1000/home/go", "u1000/home/n26", "u1000/npm"])

    @pruned
    def test_each_repo_folder_of_the_npm_install_cache_is_its_own_entry(self):
        for rel in ("u1000/nm/alert-steward", "u1000/nm/budget-steward"):
            self.entry(rel, 1)
        self.assertEqual(sorted(os.path.relpath(p, self.root) for p in K.cache_entries(str(self.root))), ["u1000/nm/alert-steward", "u1000/nm/budget-steward"])

    @pruned
    def test_over_the_cap_the_least_recently_used_entries_go_first_until_it_fits(self):
        old, mid, new = self.entry("u1000/home/old", 3000), self.entry("u1000/npm", 2000), self.entry("u1000/home/.cache/new", 10)
        lock = self.lock()
        gone, freed, skipped = K.trim_cache(str(self.root), self.size(mid, new), lock)
        self.assertEqual((gone, skipped), (1, None))
        self.assertEqual((old.exists(), mid.exists(), new.exists()), (False, True, True))
        self.assertGreaterEqual(freed, 64 * 1024)
        gone, _, _ = K.trim_cache(str(self.root), self.size(new), lock)
        self.assertEqual((gone, mid.exists(), new.exists()), (1, False, True), "the newest entry is the last to go")

    @pruned
    def test_a_recently_used_file_keeps_its_whole_entry_young(self):
        a, b = self.entry("u1000/home/a", 3000), self.entry("u1000/home/b", 2000)
        t = self.epoch
        os.utime(a / "blob", (t, t))   # a's old directory, but a file in it was just used
        K.trim_cache(str(self.root), self.size(a), self.lock())
        self.assertEqual((a.exists(), b.exists()), (True, False))

    def test_within_the_cap_nothing_is_removed(self):
        a = self.entry("npm", 5000)
        self.assertEqual(K.trim_cache(str(self.root), self.size(a) + 1, self.lock()), (0, 0, None))
        self.assertTrue(a.exists())

    def test_nothing_is_removed_while_another_job_is_running(self):
        a, b = self.entry("u1000/home/a", 3000), self.entry("u1000/home/b", 2000)
        other = self.lock()
        fcntl.flock(other, fcntl.LOCK_SH)   # a running job holds the shared lock
        self.assertEqual(K.trim_cache(str(self.root), 1, self.lock()), (0, 0, "another job is running on this node"))
        self.assertTrue(a.exists() and b.exists(), "an entry a running job may be using is never removed, over the cap or not")
        fcntl.flock(other, fcntl.LOCK_UN)
        self.assertEqual(K.trim_cache(str(self.root), 1, self.lock())[0], 2)

    @pruned
    def test_a_cut_short_trim_leaves_no_half_entry_and_the_next_one_empties_the_trash(self):
        left = self.root / K.CACHE_TRASH / "0"
        left.mkdir(parents=True)
        (left / "blob").write_text("left over")
        a = self.entry("npm", 100)
        K.trim_cache(str(self.root), 10 ** 9, self.lock())
        self.assertFalse((self.root / K.CACHE_TRASH).exists())
        self.assertTrue(a.exists())

    @pruned
    def test_a_job_holds_the_shared_lock_after_it_trims_an_idle_node(self):
        a, b = self.entry("u1000/home/a", 3000), self.entry("u1000/home/b", 10)
        said = []
        fd = K.hold_cache(str(self.root), self.size(b), said.append)
        self.addCleanup(os.close, fd)
        self.assertEqual((a.exists(), b.exists()), (False, True))
        self.assertEqual(len(said), 1)
        self.assertRegex(said[0], r"^kgate: cache over \d+ MiB: removed the 1 least recently used entries \(\d+ MiB\)\n$")
        self.assertEqual(K.trim_cache(str(self.root), 1, self.lock())[2], "another job is running on this node", "the job's lock is held")
        self.assertTrue(b.exists())

    @pruned
    def test_a_job_that_ends_trims_nothing_so_the_end_line_is_the_last_thing_it_prints(self):
        # dotfiles#493: a trim after the end line ran in the 10 s the client gives the stream to close, was cut off, and the client then blamed CMD for it
        tree = self.tmp / "wt"
        tree.mkdir()
        (tree / "f").write_text("x")
        a, b = self.entry("u1000/home/a", 3000), self.entry("u1000/home/b", 10)
        stale = self.root / "u1000/home/stale"
        job = {"id": "kgate-1-2", "root": str(tree), "cwd": str(tree), "files": ["f"], "tree": K.tree_hash(str(tree), ["f"]), "tools": {},
               "argv": ["sh", "-c", "mkdir %s && head -c 65536 /dev/zero > %s/blob && touch -d '2000-01-01' %s/blob %s" % ((stale,) * 4)],
               "uid": 1000, "gid": 1000, "own": [str(tree)], "head": None, "cache": {"root": str(self.root), "cap": self.size(a, b) + 1}}   # within the cap when the job starts
        (self.tmp / "job.json").write_text(json.dumps(job))
        done = subprocess.run([sys.executable, str(SCRIPT), "--pod", str(self.tmp / "job.json")], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(stale.exists(), "the entry CMD left over the cap is still there: it waits for the next job that starts on an idle node")
        self.assertRegex(done.stdout.splitlines()[-1], r"^kgate\[kgate-1-2\]: end \d+ exit 0$", done.stdout)
        self.assertNotIn("cache over", done.stdout)

    def test_no_cache_folder_is_no_trim(self):
        self.assertIsNone(K.hold_cache(str(self.tmp / "none"), 1, lambda _: None))

    @pruned
    def test_the_pod_trims_before_cmd_runs_and_cmd_still_runs(self):
        # the pod side as a process of its own, on this machine, with the cache pointed at a scratch folder
        tree = self.tmp / "wt"
        tree.mkdir()
        (tree / "f").write_text("x")
        old, new = self.entry("u1000/home/old", 3000), self.entry("u1000/home/new", 10)
        job = {"id": "kgate-1-2", "root": str(tree), "cwd": str(tree), "files": ["f"], "tree": K.tree_hash(str(tree), ["f"]), "argv": ["sh", "-c", "echo cmd-ran"],
               "uid": 1000, "gid": 1000, "own": [str(tree)], "head": None, "tools": {}, "cache": {"root": str(self.root), "cap": self.size(new)}}
        (self.tmp / "job.json").write_text(json.dumps(job))
        done = subprocess.run([sys.executable, str(SCRIPT), "--pod", str(self.tmp / "job.json")], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("kgate[kgate-1-2]: cache over", done.stdout)
        self.assertIn("cmd-ran", done.stdout)
        self.assertEqual((old.exists(), new.exists()), (False, True))

    def test_the_default_cap_is_eight_gib_unless_the_env_overrides_it(self):
        self.assertEqual((K.CACHE_ROOT, K.CACHE_CAP), ("/cache", int(os.environ.get("KGATE_CACHE_CAP") or 8 << 30)))


class Pieces(unittest.TestCase):
    def test_markers_across_chunks_and_unterminated_output(self):
        m = K.Markers("kgate-1-2")
        for chunk in [b"progress 10%\r", b"progress 100%\nkgate[kgate-1-2]: pe", b"ak 4096 cgroup\nkgate[kgate-1-2]: end 17 ex", b"it 3\n", b"tail without newline"]:
            m.feed(chunk)
        m.close()
        self.assertEqual(m.seen["peak"], "4096 cgroup")
        self.assertEqual(m.seen["end"], "17 exit 3")

    def test_markers_of_another_job_or_printed_by_cmd_are_ignored(self):
        m = K.Markers("kgate-1-2")
        m.feed(b"kgate: hash MISMATCH expected=a found=b\nkgate[kgate-9-9]: end 1 exit 0\nkgate[kgate-1-2]: end 5 exit 0\n")
        self.assertEqual(m.seen, {"end": "5 exit 0"})

    def test_peak_meter_reads_the_kernels_peak(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "memory.peak").write_text("12345\n")
            meter = K.PeakMeter(d)
            meter.start()
            self.assertEqual(meter.stop(), (12345, "cgroup"))

    def test_cpu_usec_reads_usage_usec_from_cpu_stat(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(K.read_cpu_usec(d), "no cpu.stat: null, not zero")
            Path(d, "cpu.stat").write_text("usage_usec 123456\nuser_usec 100000\nsystem_usec 23456\n")
            self.assertEqual(K.read_cpu_usec(d), 123456)
            Path(d, "cpu.stat").write_text("user_usec 1\n")
            self.assertIsNone(K.read_cpu_usec(d))

    @pruned
    def test_the_pod_side_reports_cpu_and_the_commands_own_run_time(self):
        tree = Path(tempfile.mkdtemp(prefix="kgate-pm-"))
        self.addCleanup(shutil.rmtree, tree, True)
        (tree / "f").write_text("x")
        cg = tree / "cg"
        cg.mkdir()
        (cg / "cpu.stat").write_text("usage_usec 987654\n")
        job = {"id": "kgate-1-2", "root": str(tree), "cwd": str(tree), "files": ["f"], "tree": K.tree_hash(str(tree), ["f"]), "argv": ["sleep", "1"],
               "uid": os.getuid(), "gid": os.getgid(), "own": [], "head": None, "tools": {}}
        (tree / "job.json").write_text(json.dumps(job))
        done = subprocess.run([sys.executable, str(SCRIPT), "--pod", str(tree / "job.json")], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "KGATE_CGROUP": str(cg)})
        m = K.Markers("kgate-1-2")
        m.feed(done.stdout.encode())
        m.close()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(m.seen["cpu"], "987654")
        t0, t1 = (float(x) for x in m.seen["clock"].split())
        self.assertTrue(1.0 <= t1 - t0 < 1.5, m.seen)

    def test_peak_meter_samples_when_the_kernel_has_no_peak(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "memory.current").write_text("777\n")
            meter = K.PeakMeter(d)
            meter.start()
            self.assertEqual(meter.stop(), (777, "sampled"))


FAKE_DELETE = r'''
def fake_delete(fake, pods):
    """The delete of a pod, shared by both fakes. FAKE_DELETE_FAIL: "N" fails the first N pod deletes with an etcd timeout, "always" fails every one.
    FAKE_DELETE_HANG: "N" makes the first N pod deletes hang. FAKE_DELETE_SLOW: "S" makes the first pod delete take S seconds of the virtual clock ("hang": until a signal cuts it
    off), and writes <fake>/delete-started when it begins (the test signals the client while it is in flight). A pod delete that succeeds is written to <fake>/deleted-pods."""
    for x in pods:   # the Secrets the quota fake of the homelab keeps (<fake>/secrets/NAME)
        if x.startswith("secret/") and os.path.exists(os.path.join(fake, "secrets", x[7:])):
            os.unlink(os.path.join(fake, "secrets", x[7:]))
    named = [x for x in pods if x.startswith("pod/")]
    if not named:
        return 0   # the sweep's label delete
    fails = os.environ.get("FAKE_DELETE_FAIL", "")
    counter = os.path.join(fake, "delete-tries")
    # Workers cancel together. Each append gives this attempt its own offset
    # without exposing an empty or partially rewritten count to a peer.
    with open(counter, "ab", buffering=0) as attempts:
        attempts.write(b"x")
        n = attempts.tell()
    if os.environ.get("FAKE_DELETE_SLOW") and n == 1:
        open(os.path.join(fake, "delete-started"), "w").write("x")
        if os.environ["FAKE_DELETE_SLOW"] == "hang":   # in flight until the signal that cuts it off
            import signal
            signal.pause()
        time.advance(float(os.environ["FAKE_DELETE_SLOW"]))   # the call took S seconds of the test's virtual clock
    if os.environ.get("FAKE_DELETE_HANG") and n <= int(os.environ["FAKE_DELETE_HANG"]):   # the first N pod deletes never answer: until the caller's timeout cuts them off
        import signal
        signal.pause()
    if fails and (fails == "always" or n <= int(fails)):
        sys.stderr.write("Error from server: etcdserver: request timed out\n")
        return 1
    with open(os.path.join(fake, "deleted-pods"), "a") as f:
        f.write("\n".join(x[4:] for x in named) + "\n")
    for x in named:   # a pod that is gone no longer counts toward the fake's quota (FAKE_QUOTA_HOLD)
        if os.path.exists(os.path.join(fake, "quota-held", x[4:])):
            os.unlink(os.path.join(fake, "quota-held", x[4:]))
    return 0

def fake_create_hang(fake):
    """FAKE_CREATE_HANG: "N" makes create number N never answer, until a signal cuts it off; <fake>/create-hangs is written when it begins. Shared by both fakes."""
    if not os.environ.get("FAKE_CREATE_HANG"):
        return
    with open(os.path.join(fake, "create-tries"), "a") as f:
        f.write("x")
    if os.path.getsize(os.path.join(fake, "create-tries")) == int(os.environ["FAKE_CREATE_HANG"]):
        open(os.path.join(fake, "create-hangs"), "w").close()
        import signal
        signal.pause()
'''

# The nodes the fake cluster lists: the homelab's own, as `kubectl get nodes` named them on 2026-12-01 (a test lists others with FAKE_NODES).
FAKE_NODE_NAMES = " ".join(("cartwmic-g14-wsl", "mac-mini-worker", "omarchy", "ubuntu-server-k8s-agent-1", "ubuntu-server-k8s-agent-2", "ubuntu-server-k8s-agent-3",
                            "ubuntu-server-k8s-agent-4", "ubuntu-server-k8s-master-1"))
# Their labels (homelab.cartwmic.com/kgate), the others have none; a test gives others with FAKE_LABELS ("name=value ...")
FAKE_NODE_LABELS = "ubuntu-server-k8s-agent-1=yes ubuntu-server-k8s-agent-2=yes ubuntu-server-k8s-agent-4=last cartwmic-g14-wsl=pinned"

FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, sys, time

class _Lazy:   # a module that is imported the first time it is used: most calls need none of these, and each import is start-up CPU in a process the client starts per call
    def __init__(self, name):
        self.name = name
    def __getattr__(self, attr):
        return getattr(__import__(self.name), attr)
hashlib, re, shlex, signal, subprocess = _Lazy('hashlib'), _Lazy('re'), _Lazy('shlex'), _Lazy('signal'), _Lazy('subprocess')
''' + FAKE_DELETE + "FAKE_NODE_NAMES, FAKE_NODE_LABELS = %r, %r\n" % (FAKE_NODE_NAMES, FAKE_NODE_LABELS) + r'''
fake = os.environ["FAKE"]
# What ssh was asked, apart from the kubectl calls: every argv, and a stand-in for the multiplexed master (ControlMaster=auto makes the ControlPath socket if it
# is not there; `-O exit` removes it), so a test sees what the client left behind.
argv = sys.argv[1:]
with open(os.path.join(fake, "ssh-argv.jsonl"), "a") as f:
    f.write(json.dumps(argv) + "\n")
opts = {argv[i + 1].partition("=")[0]: argv[i + 1].partition("=")[2] for i, x in enumerate(argv[:-1]) if x == "-o"}
socket_path = opts.get("ControlPath", "").replace("%C", hashlib.sha1(argv[-1].encode()).hexdigest())
if "-O" in argv:
    if socket_path and os.path.exists(socket_path):
        os.unlink(socket_path)
    sys.exit(0)
if opts.get("ControlMaster") == "auto" and socket_path and not os.path.exists(socket_path) and not argv[-2:-1] == ["-O"] and not argv[-1].endswith("down"):
    open(socket_path, "w").close()
host, remote = sys.argv[-2], sys.argv[-1]
def log(entry):
    with open(os.path.join(fake, "calls.jsonl"), "a") as f:
        f.write(json.dumps(entry) + "\n")
if remote == "true":
    log({"probe": host})
    sys.exit(255 if host.endswith("down") else 0)
if host.endswith("down") or host.endswith("unreachable"):
    sys.stderr.write("ssh: connect to host %s port 22: Operation timed out\n" % host)
    sys.exit(255)
prefix = "sudo kubectl --kubeconfig /etc/kubernetes/admin.conf -n kgate "
assert remote.startswith(prefix), remote
a = shlex.split(remote[len(prefix):])
log({"kubectl": a})
scenario = os.environ.get("FAKE_POD", "ready")
if os.environ.get("FAKE_WORKER_MEMORY"):
    if a[:2] == ["patch", "pod"] and "--subresource=resize" in a:
        request = json.loads(a[-1])["spec"]["containers"][0]["resources"]["requests"]
        if int(request["cpu"]) > 1:
            sys.stderr.write("exceeded quota: cpu")
            sys.exit(1)
        sys.exit(0)
    if a[0] == "exec" and a[-1] == "/sys/fs/cgroup/memory.current":
        print(os.environ["FAKE_WORKER_MEMORY"])
        sys.exit(0)
if a[:2] == ["get", "namespace"]:
    print("namespace/kgate"); sys.exit(0)
if a[:2] == ["get", "networkpolicies"]:   # the rules for unknown code and for helpers that build, or with FAKE_NO_RULE another one
    labels = [{"app": "other"}] if os.environ.get("FAKE_NO_RULE") else [{"kgate-code": "unknown"}] + ([] if os.environ.get("FAKE_NO_BUILDER_RULE") else [{"kgate-code": "builder"}])
    print(json.dumps({"items": [{"spec": {"podSelector": {"matchLabels": one}, "policyTypes": ["Egress"]}} for one in labels]})); sys.exit(0)
if a[:2] == ["get", "nodes"]:   # the cluster's nodes (FAKE_NODES: a space-separated list instead; FAKE_NODES_FAIL: the read fails)
    if os.environ.get("FAKE_NODES_FAIL"):
        sys.stderr.write("Error from server (Forbidden): nodes is forbidden\n"); sys.exit(1)
    names = os.environ.get("FAKE_NODES", FAKE_NODE_NAMES).split()
    if "json" in a:   # kgate reads the nodes as JSON: FAKE_NODES_ARM names the arm64 ones, _TAINTED the ones with a NoSchedule taint, _CORDONED and _DOWN the others that take nothing
        arm, tainted, cordoned, down = (set(os.environ.get("FAKE_NODES_" + k, "").split()) for k in ("ARM", "TAINTED", "CORDONED", "DOWN"))
        labels = dict(x.split("=") for x in os.environ.get("FAKE_LABELS", FAKE_NODE_LABELS).split())
        items = []
        for n in names:
            node = {"metadata": {"name": n, "labels": {"kubernetes.io/arch": "arm64" if n in arm else "amd64"}}, "spec": {},
                    "status": {"conditions": [{"type": "Ready", "status": "False" if n in down else "True"}]}}
            if n in labels:
                node["metadata"]["labels"]["homelab.cartwmic.com/kgate"] = labels[n]
            if n in os.environ.get("FAKE_LARGE", "").split():
                node["metadata"]["labels"]["homelab.cartwmic.com/kgate-large"] = "true"
                node["status"]["capacity"] = {"cpu": "8"}
            if n in os.environ.get("FAKE_AVX2", "").split():
                node["metadata"]["labels"]["homelab.cartwmic.com/kgate-avx2"] = "true"
            if n in cordoned:
                node["spec"]["unschedulable"] = True
            if n in tainted:
                node["spec"]["taints"] = [{"key": "homelab.cartwmic.com/omarchy", "value": "true", "effect": "NoSchedule"}]
            items.append(node)
        print(json.dumps({"items": items}))
        sys.exit(0)
    for n in names:
        print("node/" + n)
    sys.exit(0)
if a[0] == "delete":
    sys.exit(fake_delete(fake, a[1:]))
if a[:2] == ["get", "pods"] and os.environ.get("FAKE_PODS_FAIL"):
    sys.stderr.write("Error from server: etcdserver: request timed out\n"); sys.exit(1)
if a[:2] == ["get", "pods"] and os.environ.get("FAKE_PODS") and os.path.exists(os.environ["FAKE_PODS"]):   # the kgate pods the cluster holds: a file the test writes (and empties when room appears)
    print(open(os.environ["FAKE_PODS"]).read()); sys.exit(0)
if a[:2] == ["get", "pods"] or a[:2] == ["get", "secrets"]:
    print(json.dumps({"items": []})); sys.exit(0)
if a[:2] == ["create", "-f"]:
    fake_create_hang(fake)
    manifest = json.load(sys.stdin)
    log({"manifest": manifest})
    if os.environ.get("FAKE_QUOTA_CPU"):
        # A namespace ResourceQuota of requests.cpu=FAKE_QUOTA_CPU. The file <fake>/quota-full holds the cpu other jobs use of it (none when the file is not there).
        # Like the API server, the List is made item by item: the Secrets that come first go in, then the pod is refused when it does not fit, and a Secret that is
        # already there is refused (AlreadyExists) whatever happens to the pod. The pod made is logged as {"created": name}.
        limit = int(os.environ["FAKE_QUOTA_CPU"])
        used_file = os.path.join(fake, "quota-full")
        try:
            used = int(open(used_file).read())
        except FileNotFoundError:   # the test took the file away (room()), possibly between a look and a read: no one else uses the quota
            used = 0
        held = os.path.join(fake, "quota-held")   # FAKE_QUOTA_HOLD: the pods made here count toward the quota until they are deleted, as on a real cluster
        if os.environ.get("FAKE_QUOTA_HOLD") and os.path.isdir(held):
            for n in os.listdir(held):
                try:
                    used += int(open(os.path.join(held, n)).read())
                except FileNotFoundError:   # that pod was deleted between the listing and the read: it no longer counts, as on a real cluster
                    pass
        os.makedirs(os.path.join(fake, "secrets"), exist_ok=True)
        failed = False
        for item in manifest["items"]:
            name = item["metadata"]["name"]
            if item["kind"] == "Secret":
                path = os.path.join(fake, "secrets", name)
                if os.path.exists(path):
                    sys.stderr.write('Error from server (AlreadyExists): error when creating "STDIN": secrets "%s" already exists\n' % name); failed = True
                else:
                    open(path, "w").close()
                continue
            spec = item["spec"]   # the pod's request is its containers' and its native sidecars' (init containers that keep running) together
            asked = sum(int(c["resources"]["requests"]["cpu"]) for c in spec["containers"] + [i for i in spec.get("initContainers", []) if i.get("restartPolicy") == "Always"])
            counted = not os.environ.get("FAKE_QUOTA_CLASS") or spec.get("priorityClassName") == os.environ["FAKE_QUOTA_CLASS"]   # a scoped quota (FAKE_QUOTA_CLASS) counts and refuses only pods of that PriorityClass
            if os.environ.get("FAKE_CREATE_ERROR"):
                sys.stderr.write(os.environ["FAKE_CREATE_ERROR"] + "\n"); failed = True
            elif counted and used + asked > limit:
                sys.stderr.write('Error from server (Forbidden): error when creating "STDIN": pods "%s" is forbidden: exceeded quota: %s, requested: requests.cpu=%d, used: requests.cpu=%d, limited: requests.cpu=%d\n'
                                 % (name, os.environ.get("FAKE_QUOTA_NAME", "scratch-cpu"), asked, used, limit)); failed = True
            else:
                log({"created": name})
                if os.environ.get("FAKE_QUOTA_HOLD") and counted:
                    os.makedirs(held, exist_ok=True)
                    open(os.path.join(held, name), "w").write(str(asked))
        sys.exit(1 if failed else 0)
    if os.environ.get("FAKE_CREATE_PENDING"):   # the cluster is full: the pod just created is listed as waiting for room, for the jobs that look next
        pod = manifest["items"][-1]
        pod["metadata"]["creationTimestamp"] = "2026-11-16T12:00:00Z"
        pod["status"] = {"phase": "Pending", "conditions": [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": "0/7 nodes are available: 7 Insufficient cpu."}]}
        path = os.environ["FAKE_PODS"]
        items = json.load(open(path))["items"] if os.path.exists(path) else []
        json.dump({"items": items + [pod]}, open(path, "w"))
    sys.exit(0)
if a[:2] == ["get", "pod"] and any(x.startswith("jsonpath=") for x in a):
    print(os.environ.get("FAKE_LABEL", "kgate"), end=""); sys.exit(0)
if a[:2] == ["get", "pod"] and os.environ.get("FAKE_GET_FAIL"):   # the API server times out on every read of the pod
    sys.stderr.write("Error from server: etcdserver: request timed out\n"); sys.exit(1)
if a[:2] == ["get", "pod"] and os.environ.get("FAKE_GET_FAIL_FIRST") and "json" in a:   # ... on the first N reads only, then it recovers
    count_file = os.path.join(fake, "get-pod-reads")
    reads = int(open(count_file).read()) if os.path.exists(count_file) else 0
    open(count_file, "w").write(str(reads + 1))
    if reads < int(os.environ["FAKE_GET_FAIL_FIRST"]):
        sys.stderr.write("Error from server: etcdserver: request timed out\n"); sys.exit(1)
if a[:2] == ["get", "events"]:   # the kubelet's Evicted event for a pod that died (FAKE_EVICT_EVENT) outlives the pod
    items = [{"reason": "Killing", "message": "Stopping container job"}] if os.environ.get("FAKE_EVICT_EVENT") and os.path.exists(os.path.join(fake, "died")) else []   # "-": the pod is gone and no event says why
    if items and os.environ["FAKE_EVICT_EVENT"] != "-":
        items.insert(0, {"reason": "Evicted", "message": os.environ["FAKE_EVICT_EVENT"]})
    print(json.dumps({"items": items})); sys.exit(0)
if a[:2] == ["get", "pod"] and os.environ.get("FAKE_EVICT_EVENT") and os.path.exists(os.path.join(fake, "died")):   # the kubelet is deleting the evicted pod, or it is already gone
    if os.environ.get("FAKE_EVICT_GONE"):
        sys.stderr.write('Error from server (NotFound): pods "%s" not found\n' % a[2]); sys.exit(1)
    print(json.dumps({"metadata": {"deletionTimestamp": "2026-11-16T12:00:00Z"}, "status": {"phase": "Running"}})); sys.exit(0)
if a[:2] == ["get", "pod"] and os.environ.get("FAKE_EVICT") and (scenario == "evicted" or os.path.exists(os.path.join(fake, "died"))):
    # the node evicted the pod: it stays as Failed/Evicted with the kubelet's message (FAKE_POD=evicted: before it ran; else after the exec connection died)
    print(json.dumps({"spec": {"nodeName": "fake-node"}, "status": {"phase": "Failed", "reason": "Evicted", "message": os.environ["FAKE_EVICT"]}})); sys.exit(0)
if a[:2] == ["get", "pod"]:
    if scenario == "ready":
        st = {"phase": "Running", "containerStatuses": [{"ready": True, "state": {"running": {}}}]}
    elif scenario == "pullfail":
        st = {"phase": "Pending", "containerStatuses": [{"ready": False, "state": {"waiting": {"reason": "ErrImagePull", "message": "401 unauthorized"}}}]}
    elif scenario == "slow":   # the first two looks (one when the pod is placed, one when kgate waits for it) find the image still being pulled; later looks find the pod running
        reads = os.path.join(fake, "slow-reads")
        n = int(open(reads).read()) + 1 if os.path.exists(reads) else 1
        open(reads, "w").write(str(n))
        if n <= 2:
            st = {"phase": "Pending", "conditions": [{"type": "PodScheduled", "status": "True"}], "containerStatuses": [{"ready": False, "state": {"waiting": {"reason": "ContainerCreating"}}}]}
        else:
            st = {"phase": "Running", "containerStatuses": [{"ready": True, "state": {"running": {}}}]}
    elif scenario == "pulling":   # scheduled to a node, image still being pulled: not Unschedulable
        st = {"phase": "Pending", "conditions": [{"type": "PodScheduled", "status": "True"}], "containerStatuses": [{"ready": False, "state": {"waiting": {"reason": "ContainerCreating"}}}]}
    elif scenario == "slow":   # image being pulled for the first FAKE_READY_AFTER reads of the pod (the kgate client's own read after the create counts), then running
        reads = os.path.join(fake, "pod-reads")
        n = int(open(reads).read()) + 1 if os.path.exists(reads) else 1
        open(reads, "w").write(str(n))
        if n > int(os.environ.get("FAKE_READY_AFTER", 2)):
            st = {"phase": "Running", "containerStatuses": [{"ready": True, "state": {"running": {}}}]}
        else:
            st = {"phase": "Pending", "conditions": [{"type": "PodScheduled", "status": "True"}], "containerStatuses": [{"ready": False, "state": {"waiting": {"reason": "ContainerCreating"}}}]}
    else:
        st = {"phase": "Pending", "conditions": [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": "0/7 nodes are available: 7 Insufficient cpu."}]}
    if os.environ.get("FAKE_DOCKER"):   # the pod has a dind sidecar: a native sidecar reports under initContainerStatuses
        healthy = {"name": "dind", "started": True, "restartCount": 0, "state": {"running": {}}}
        died = {"name": "dind", "started": True, "restartCount": 1, "state": {"running": {}}, "lastState": {"terminated": {"exitCode": 137, "reason": "OOMKilled"}}}
        stopped = {"name": "dind", "started": True, "restartCount": 0, "state": {"terminated": {"exitCode": 137, "reason": "OOMKilled"}}}
        side, ended = healthy, os.path.exists(os.path.join(fake, "cmd-ended"))
        if os.environ["FAKE_DOCKER"] == "crash":
            st = {"phase": "Pending", "initContainerStatuses": [{"name": "dind", "started": False, "restartCount": 1, "state": {"terminated": {"exitCode": 127}}}]}
        elif ended:   # reads of the pod after CMD is over are counted (<fake>/ended-reads); "dies" and "stopped" show the daemon gone, FAKE_DOCKER_LAG reads late, as the kubelet does
            reads = os.path.join(fake, "ended-reads")
            n = int(open(reads).read()) + 1 if os.path.exists(reads) else 1
            open(reads, "w").write(str(n))
            time.advance(float(os.environ.get("FAKE_READ_S", "0")))   # the read took that long on the test's clock (the client's settle window is counted on it)
            if os.environ["FAKE_DOCKER"] in ("dies", "stopped") and n > int(os.environ.get("FAKE_DOCKER_LAG", "0")):
                side = died if os.environ["FAKE_DOCKER"] == "dies" else stopped
        if st.get("phase") == "Running":
            st["initContainerStatuses"] = [side]
    print(json.dumps({"spec": {"nodeName": "fake-node"}, "status": st})); sys.exit(0)
if a[0] == "logs":   # the sidecar's log: what the failing daemon printed
    print("fake dockerd log: line one\nfake dockerd log: cannot start"); sys.exit(0)
if a[0] == "exec" and "-c" in a and a[a.index("-c") + 1] == "dind":   # the sidecar's cgroup, read after CMD
    print("8:0 rbytes=1 wbytes=5368709120 rios=1" if "io.stat" in a[-1] else "734003200"); sys.exit(0)
if a[0] == "exec" and "-i" in a:
    job = a[2]
    data = sys.stdin.buffer.read()
    if os.environ.get("FAKE_KEEP_SENT"):   # the archive as it was sent: below, the job runs in the test's own repository, not in the sent copy
        open(os.environ["FAKE_KEEP_SENT"], "wb").write(data)
    if os.environ.get("FAKE_UNPACK_FULL"):   # the files do not fit where they go: tar fails and the pod side never starts
        sys.stderr.write("tar: repo/tracked.txt: Wrote only 4096 of 10240 bytes: No space left on device\ntar: Exiting with failure status due to previous errors\n"); sys.exit(2)
    # A real pod has a real /tmp; on a Mac /tmp is a symlink tar will not extract through, so the job's own two files go under FAKE.
    jobroot = os.path.join(fake, "jobroot")
    os.makedirs(jobroot, exist_ok=True)
    tar2 = subprocess.run(["tar", "-xf", "-", "--no-same-owner", "--warning=no-timestamp", "-C", jobroot, "tmp/%s" % job], input=data)
    # The pod unpacks onto its own empty disk. Here the shipped worktree has the path of the test's real repo, which other clients are reading at the same moment (git, the
    # hash): tar would delete and recreate each file under them, and a client that looked in between failed with "not a git repository" (dotfiles#732). The files
    # are the very ones that are there, so the worktree is left out of the unpack; whatever else the tar holds is unpacked as before.
    root = json.load(open("%s/tmp/%s/job.json" % (jobroot, job))).get("root") if tar2.returncode == 0 else None
    skip = ["--exclude", root.strip("/")] if root else []
    tar = subprocess.run(["tar", "-xf", "-", "--no-same-owner", "--warning=no-timestamp", "-C", "/", "--exclude", "tmp/kgate-*", *skip], input=data)
    if tar.returncode or tar2.returncode:
        sys.exit(1)
    if os.environ.get("FAKE_TAMPER"):
        with open(os.environ["FAKE_TAMPER"], "ab") as f:
            f.write(b"x")
    # The job file names the node cache as /cache. A real pod has that folder and it is not ours to write (dotfiles#1169): the fake pod side uses a folder
    # under FAKE instead, which is not created (a runner has no /cache either), so a run is the same in a pod, on a runner and on a laptop. The install path
    # and the shell side's trim read KGATE_CACHE_ROOT: a test that wants a cache sets it.
    cache_root = os.environ.get("KGATE_CACHE_ROOT") or os.path.join(fake, "nodecache")
    jobfile = "%s/tmp/%s/job.json" % (jobroot, job)
    spec = json.load(open(jobfile))
    if os.environ.get("FAKE_USE_SENT_TREE"):
        subprocess.run(["tar", "-xf", "-", "--no-same-owner", "-C", jobroot, root.lstrip("/")], input=data, check=True)
        spec["root"] = jobroot + root
        spec["cwd"] = jobroot + spec["cwd"]
        json.dump(spec, open(jobfile, "w"))
    if spec.get("cache"):
        spec["cache"]["root"] = os.path.join(fake, "no-node-cache")
        json.dump(spec, open(jobfile, "w"))
    env = dict(os.environ, KGATE_OUT=os.path.join(fake, "out"), KGATE_NODE="fake-node", KGATE_CACHE_ROOT=cache_root, KGATE_DOCKER_DATA=os.environ.get("KGATE_DOCKER_DATA") or fake)
    os.makedirs(env["KGATE_OUT"], exist_ok=True)
    proc = subprocess.Popen([sys.executable, "%s/tmp/%s/kgate.py" % (jobroot, job), "--pod", "%s/tmp/%s/job.json" % (jobroot, job)], env=env, stdout=subprocess.PIPE, start_new_session=bool(os.environ.get("FAKE_DIE")))
    for line in iter(proc.stdout.readline, b""):
        sys.stdout.buffer.write(line); sys.stdout.buffer.flush()
        if os.environ.get("FAKE_DIE") and b"]: running" in line:
            os.killpg(proc.pid, signal.SIGKILL); open(os.path.join(fake, "died"), "w").write("x"); sys.stderr.write("error: lost connection to pod\n"); sys.exit(255)
    code = proc.wait()
    open(os.path.join(fake, "cmd-ended"), "w").write("x")   # CMD is over: a dind sidecar the fake kills, dies from here on (FAKE_DOCKER)
    sys.exit(code)
if a[0] == "exec" and a[-1] == "/sys/fs/cgroup/memory.events":   # the container's cgroup, read after the pod was lost
    print("low 0\nhigh 0\nmax 0\noom 0\noom_kill %s" % os.environ.get("FAKE_OOM_KILLS", "0")); sys.exit(0)
if a[0] == "exec":
    out = os.path.join(fake, "out")
    os.makedirs(out, exist_ok=True)
    sys.exit(subprocess.call(["tar", "-cf", "-", "-C", out, "."], env=dict(os.environ, COPYFILE_DISABLE="1")))
sys.stderr.write("fake kubectl: unexpected " + repr(a) + "\n"); sys.exit(2)
'''

FAKE_OP = r'''#!/bin/sh
echo "$*" >> "$FAKE/op-calls"
case "${OP_SERVICE_ACCOUNT_TOKEN-}" in
"") echo unset >> "$FAKE/op-token-checks" ;;
"$FAKE_TOKEN") echo ok >> "$FAKE/op-token-checks" ;;
*) echo wrong >> "$FAKE/op-token-checks" ;;
esac
[ -n "$FAKE_OP_HANG" ] && exec sleep infinity
# real-clock: the first op call stays open so the other reads of the same reference overlap it; the test then counts one op call.
[ -n "$FAKE_OP_SLEEP" ] && sleep "$FAKE_OP_SLEEP"
[ -n "$FAKE_OP_FAIL" ] && { echo "[ERROR] item not found" >&2; exit 1; }
printf 'value-of-%s' "$(basename "$2")"
'''


FAKE_CLIENT = r'''import json, os, signal, sys, time
state, job_id, run_id, mode = sys.argv[1:5]
def term(*_):
    if mode == "ignore":
        return
    marked = os.path.exists(os.path.join(state, "active", job_id + ".cancel"))
    with open(os.path.join(state, "log.jsonl"), "a") as f:
        f.write(json.dumps({"id": job_id, "job": run_id, "exit": 143,
                            "reason": "cancelled by kgate cancel" if marked else "interrupted (SIGTERM)"}) + "\n")
    os._exit(143)
signal.signal(signal.SIGTERM, term)
print("ready", flush=True)
while True:
    signal.pause()   # until a signal: the handler above ends it, or (mode "ignore") it goes on
'''


def read_jsonl(path):
    """The records of a JSON-lines file that a fake or the client may be appending to as it is read. Only whole lines count: a line with no newline yet is half written
    (a write that crosses a page is seen in two parts), and the next read has all of it."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    return [json.loads(line) for line in data[:data.rfind(b"\n") + 1].splitlines()]


_IN_PROCESS_HOOK = ("if isinstance(K.subprocess, type(sys)):   # a client in a process of its own; one run on a test's thread has its fakes in process already\n"
                    "    import importlib.util as _ilu\n"
                    "    _ip_spec = _ilu.spec_from_file_location('kgate_test_inproc', %r)\n"
                    "    _ip = _ilu.module_from_spec(_ip_spec); _ip_spec.loader.exec_module(_ip)\n"
                    "    _ip.fakes_in_process(K, sys.argv[1], %r)\n")


def _with_fakes_in_process(text):
    """The stub with the client's `ssh` and `kubectl` answered in its own process (inproc.fakes_in_process), when the file on PATH is the fake's own text; added
    before the stub's last `sys.exit(`, after K is loaded and its constants are set. A stub of another shape is left as it is."""
    at = text.rfind("sys.exit(")
    if "loader.exec_module(K)\n" not in text or at < 0:
        return text
    digests = {"ssh": hashlib.sha256(FAKE_SSH.encode()).hexdigest(), "kubectl": hashlib.sha256(FAKE_KUBECTL.encode()).hexdigest()}
    line_start = text.rfind("\n", 0, at) + 1
    return text[:line_start] + _IN_PROCESS_HOOK % (str(Path(__file__).resolve().parent / "inproc.py"), digests) + text[line_start:]


LOAD_CLIENT = ("import importlib.machinery, importlib.util, sys\n"
               "loader = importlib.machinery.SourceFileLoader('kg', sys.argv[1])\n"
               "K = importlib.util.module_from_spec(importlib.util.spec_from_loader('kg', loader))\n"
               "loader.exec_module(K)\n")
RUN_CLIENT = "sys.exit(K.main(sys.argv[2:]))\n"
PLAIN_LAUNCH = LOAD_CLIENT + RUN_CLIENT
SETTINGS_LAUNCH = (LOAD_CLIENT + "import json\n"
                   "for key, value in json.loads(sys.argv.pop(2)).items():\n"
                   "    setattr(K, key, value)\n" + RUN_CLIENT)
NETWORK_TIMING = dict(RULE_WAIT_S=0.5, RULE_TRY_S=0.05)


def stub_launcher(tmp, name, text):
    """The command that runs the client through a stub script. A test calls launcher() again for each client it starts, and a client that has just started is still reading
    the stub: writing the file in place truncates it first, and a client that reads it then runs an empty script, exits 0 and prints nothing. The new text goes to
    another name and is renamed over the stub, so a reader has all of the old text or all of the new."""
    stub = tmp / name
    new = tmp / (name + ".new")
    new.write_text(_with_fakes_in_process(text))
    os.replace(new, stub)
    return [sys.executable, str(stub), str(SCRIPT)]


class StubLauncher(unittest.TestCase):
    def test_a_client_that_has_the_stub_open_reads_all_of_its_text_while_the_next_launch_writes_it_again(self):
        tmp = Path(tempfile.mkdtemp(prefix="kt-stub-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        command = stub_launcher(tmp, "s.py", "print('first')\n" * 1000)
        with open(command[1]) as reading:   # a client that has started and has not read the stub yet
            stub_launcher(tmp, "s.py", "print('second')\n")
            self.assertEqual(reading.read(), "print('first')\n" * 1000)
        self.assertEqual(Path(command[1]).read_text(), "print('second')\n", "the next client runs the new text")


class ReadJsonl(unittest.TestCase):
    def test_a_line_that_is_still_being_written_is_left_for_the_next_read(self):
        path = Path(tempfile.mkdtemp(prefix="kt-jsonl-")).resolve() / "calls.jsonl"
        self.addCleanup(shutil.rmtree, path.parent, True)
        self.assertEqual(read_jsonl(path), [], "no file yet")
        line = json.dumps({"manifest": {"data": "x" * 500}}) + "\n"
        path.write_text(json.dumps({"probe": "u@host"}) + "\n" + line[:300])   # a writer that has put down the first 300 bytes of its second line
        self.assertEqual(read_jsonl(path), [{"probe": "u@host"}])
        with open(path, "a") as f:
            f.write(line[300:])
        self.assertEqual(read_jsonl(path), [{"probe": "u@host"}, {"manifest": {"data": "x" * 500}}])


_COMMITTED = {}   # the .git of a repo that holds these files, committed once: a test that starts with the same files gets a copy of it, not three git processes


def commit_once(repo):
    """`git init`, `add -A` and `commit -m init` for the files in `repo`, done once for each set of file contents in this run and copied after that."""
    key = tuple((f.name, f.read_bytes()) for f in sorted(repo.iterdir()))
    if key not in _COMMITTED:
        git(repo, "init", "-q")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "init")
        _COMMITTED[key] = tempfile.mkdtemp(prefix="kt-git-")
        shutil.copytree(repo / ".git", _COMMITTED[key] + "/.git", symlinks=True)
    else:
        shutil.copytree(_COMMITTED[key] + "/.git", repo / ".git", symlinks=True)


def in_process_fakes(test):
    """The fake `ssh` and `kubectl` of a test, as programs this process can run: each one only while the file on the test's PATH is that fake's text."""
    if not hasattr(test, "in_process"):
        test.in_process = []
        test.addCleanup(inproc.settle, test.in_process)   # runs before the folder goes: added after setUp's rmtree
        for name, text in (("ssh", FAKE_SSH), ("kubectl", FAKE_KUBECTL)):
            path = test.bin / name
            if path.exists() and path.read_text() == text:
                test.in_process.append(inproc.FakeSsh(text, test.clock, SCRIPT, name))
    return test.in_process


class Black(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kt-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.fake = self.tmp / "fake"
        self.state = self.tmp / "state"
        self.home = self.tmp / "home"  # no token file here, so the real ~/.config is never read
        self.cache = self.tmp / "cache"  # the secret cache is per test: a cache hit would hide the op calls these tests count
        for d in (self.bin, self.fake, self.home):
            d.mkdir()
        self.clock = inproc.Clock()
        self.second_client = False
        patch = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.cache)})
        patch.start()
        self.addCleanup(patch.stop)
        for name, text in (("ssh", FAKE_SSH), ("op", FAKE_OP)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        (self.repo / "tracked.txt").write_text("tracked\n")
        (self.repo / ".gitignore").write_text("ignored.txt\nnode_modules/\n")
        self.profile(tools='node = "1.2.3"\n' if False else "")
        commit_once(self.repo)
        git(self.repo, "config", "remote.origin.url", "https://github.com/cartwmic/repo.git")   # one of our own: what an unknown one gets is in test_any_repository.py
        (self.repo / "untracked.txt").write_text("new\n")
        (self.repo / "tracked.txt").write_text("tracked and changed\n")
        (self.repo / "ignored.txt").write_text("stays here\n")

    def profile(self, tools="", extra="", secrets="", memory="1Gi", cpu=2):
        (self.repo / "kgate.toml").write_text('image = "%s"\ncpu = %d\nmemory = "%s"\n%s\n[tools]\n%s\n[secrets]\n%s\n' % (DIGEST, cpu, memory, extra, tools, secrets))

    def op_env(self):
        """The 1Password token and HOME every test starts with: a stand-in token, and a HOME with no token file."""
        return {"HOME": str(self.home), "OP_SERVICE_ACCOUNT_TOKEN": FAKE_TOKEN, "FAKE_TOKEN": FAKE_TOKEN}

    def kgate(self, *args, host="fake", env=None):
        base = inproc.base_environ()
        e = {**base, "PATH": "%s:%s" % (self.bin, base["PATH"]), "FAKE": str(self.fake), "XDG_STATE_HOME": str(self.state),
             "KGATE_SSH": host, "KGATE_SSH_KEY": "/dev/null", "RUN_AND_WAKE_JOB": "20261104T000000Z-abcdef", **self.op_env(), **(env or {})}
        if getattr(self, "INPROC", True) and not getattr(self, "second_client", False):
            # The client and the fake ssh run in this process, on an injected clock (tests/kgate/inproc.py). The module reads KGATE_SSH at import: each call loads it anew.
            command = self.launcher()
            stub = Path(command[1]).read_text() if len(command) >= 3 else None
            return inproc.run_client(SCRIPT, stub, [*command[3:], *args], self.repo, e, in_process_fakes(self), self.clock)
        return subprocess.run([*self.launcher(), *args], cwd=self.repo, env=e, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=120)

    # A test with another actor that moves in real time (a second client, a thread) must not run its client on the injected clock: its class sets INPROC = False, and a
    # test that starts a second client with kgate_popen runs its later kgate() calls as processes too.
    INPROC = True
    second_client = False

    def launcher(self, **settings):
        if settings:
            return [*stub_launcher(self.tmp, "configured_launch.py", SETTINGS_LAUNCH), json.dumps(settings)]
        return stub_launcher(self.tmp, "kgate_launch.py", PLAIN_LAUNCH)

    def kgate_popen(self, *args, host="fake", env=None):
        """The client as a process of its own, in a process group of its own (so a test can signal the group the way a stop does, and no test run is in it)."""
        self.second_client = True
        base = inproc.base_environ()
        e = {**base, "PATH": "%s:%s" % (self.bin, base["PATH"]), "FAKE": str(self.fake), "XDG_STATE_HOME": str(self.state),
             "KGATE_SSH": host, "KGATE_SSH_KEY": "/dev/null", "RUN_AND_WAKE_JOB": "20261104T000000Z-abcdef", **self.op_env(), **(env or {})}
        return subprocess.Popen([*self.launcher(), *args], cwd=self.repo, env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)

    def assert_network_job(self):
        """Inspect what arrived at the simulated worker before it refused to run project code."""
        with tarfile.open(self.tmp / "sent.tar") as archive:
            names = archive.getnames()
            self.assertTrue(any(name.endswith("/tracked.txt") for name in names), names)
            job, = [name for name in names if name.startswith("tmp/kgate-") and name.endswith("/job.json")]
            self.assertEqual(json.load(archive.extractfile(job))["rule"], [0.5, 0.05])

    def records(self):
        return read_jsonl(self.state / "kgate" / "log.jsonl")

    def calls(self):
        return read_jsonl(self.fake / "calls.jsonl")

    def op_token_checks(self):
        """What each fake `op` run saw in OP_SERVICE_ACCOUNT_TOKEN: ok (the token), unset, or wrong."""
        path = self.fake / "op-token-checks"
        return path.read_text().split() if path.exists() else []

    # --- the journeys

    @pruned
    def test_passes_with_cmds_exit_code_and_returns_out(self):
        done = self.kgate("--", "sh", "-c", 'echo ran-in-pod; cat tracked.txt untracked.txt; echo result > "$KGATE_OUT/result.txt"')
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("ran-in-pod", done.stdout)
        self.assertIn("tracked and changed", done.stdout)          # the uncommitted change shipped
        self.assertIn("new", done.stdout)                           # the untracked file shipped
        rec = self.records()[-1]
        shipped = json.loads((self.fake / "jobroot" / "tmp" / rec["id"] / "job.json").read_text())["files"]
        self.assertEqual(sorted(shipped), [".gitignore", "kgate.toml", "tracked.txt", "untracked.txt"])  # not ignored.txt
        self.assertEqual((rec["exit"], rec["reason"], rec["ran"], rec["cleanup"]), (0, None, True, True))
        self.assertEqual(rec["job"], "20261104T000000Z-abcdef")
        self.assertEqual(rec["node"], "fake-node")
        self.assertEqual(rec["image"], DIGEST)
        self.assertRegex(rec["tree"], r"^[0-9a-f]{40}$")
        self.assertRegex(rec["head"], r"^[0-9a-f]{40}$")
        self.assertEqual(rec["repo"], "repo")
        for key in ("start", "end", "duration_s", "peak_bytes", "peak_source", "out_files", "cmd"):
            self.assertIn(key, rec)
        self.assertEqual(rec["out_files"], 1)
        self.assertEqual((self.state / "kgate" / (rec["id"] + ".out") / "result.txt").read_text(), "result\n")
        self.assertIn("ran-in-pod", (self.state / "kgate" / rec["output"]).read_text())

    @pruned
    def test_tree_hash_in_the_pod_equals_the_one_computed_here(self):
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        rec = self.records()[-1]
        self.assertIn("kgate[%s]: hash ok %s" % (rec["id"], rec["tree"]), done.stdout)

    def test_a_profile_with_install_npm_serves_npm_ci_from_the_node_cache_and_records_it(self):
        for name, text in (("npm", FAKE_NPM), ("node", FAKE_NODE)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        (self.repo / "package.json").write_text("{}\n")
        (self.repo / "package-lock.json").write_text("lock\n")
        self.profile(extra="[install]\nnpm = true\n")
        env = {"KGATE_CACHE_ROOT": str(self.tmp / "nodecache"), "FAKE_LOG": str(self.tmp / "npm.log")}
        for _ in range(2):
            done = self.kgate("--", "sh", "-c", "npm ci && test -f node_modules/pkg/index.js", env=env)
            self.assertEqual(done.returncode, 0, done.stdout)
        first, second = self.records()[-2:]
        self.assertEqual(first["install"], "miss")
        self.assertEqual(second["install"], "hit")
        self.assertTrue(all(isinstance(r["install_s"], float) and r["install_s"] >= 0 for r in (first, second)), (first["install_s"], second["install_s"]))
        self.assertEqual(len(list((self.tmp / "nodecache" / "u1000" / "nm" / "repo").glob("*.tar"))), 1, "one folder per repo, named for the repo")
        done = self.kgate("--", "true", env=env)   # a command that never runs npm ci
        self.assertEqual((done.returncode, self.records()[-1]["install"], self.records()[-1]["install_s"]), (0, "none", 0.0))

    def test_without_install_in_the_profile_npm_ci_is_not_touched(self):
        for name, text in (("npm", FAKE_NPM), ("node", FAKE_NODE)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        (self.repo / "package.json").write_text("{}\n")
        (self.repo / "package-lock.json").write_text("lock\n")
        env = {"KGATE_CACHE_ROOT": str(self.tmp / "nodecache"), "FAKE_LOG": str(self.tmp / "npm.log")}
        done = self.kgate("--", "npm", "ci", env=env)
        self.assertEqual(done.returncode, 0, done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["install"], rec["install_s"]), ("none", 0.0))
        self.assertFalse((self.tmp / "nodecache").exists())
        self.assertEqual((self.tmp / "npm.log").read_text(), "npm ci\n")

    @pruned
    def test_a_job_that_never_ran_has_no_install_in_its_record(self):
        done = self.kgate("--profile", str(self.tmp / "missing.toml"), "--", "true")
        self.assertEqual(done.returncode, 69)
        rec = self.records()[-1]
        self.assertEqual((rec["install"], rec["install_s"]), (None, None))

    @pruned
    def test_cmd_failure_is_cmds_exit_code_not_69(self):
        done = self.kgate("--", "sh", "-c", "echo boom; exit 3")
        self.assertEqual(done.returncode, 3, done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["reason"], rec["ran"]), (3, None, True))

    def test_out_comes_back_even_when_cmd_fails(self):
        done = self.kgate("--", "sh", "-c", 'echo trace > "$KGATE_OUT/trace.txt"; exit 1')
        self.assertEqual(done.returncode, 1)
        out = self.state / "kgate" / (self.records()[-1]["id"] + ".out")
        self.assertEqual((out / "trace.txt").read_text(), "trace\n")

    @pruned
    def test_tree_hash_mismatch_is_69_and_cmd_does_not_run(self):
        marker = self.tmp / "cmd-ran"
        done = self.kgate("--", "sh", "-c", "touch %s" % marker, env={"FAKE_TAMPER": str(self.repo / "tracked.txt")})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertFalse(marker.exists())
        self.assertIn("tree hash differs", done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["ran"]), (69, False))
        self.assertIn("tree hash differs", rec["reason"])

    def test_wrong_tool_version_is_69_with_tool_expected_and_found(self):
        self.profile(tools='sh = { version = "99.99.99", cmd = "echo sh version 1.2.3" }')
        marker = self.tmp / "cmd-ran"
        done = self.kgate("--", "sh", "-c", "touch %s" % marker)
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertFalse(marker.exists())
        self.assertRegex(done.stdout, r"tool version differs: tool=sh expected=99.99.99 found=\"sh version 1.2.3\"")

    def test_right_tool_version_passes(self):
        self.profile(tools='sh = { version = "1.2.3", cmd = "echo sh version 1.2.3" }\nmissing = "1.0.0"')
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 69)
        self.assertIn("tool=missing expected=1.0.0", done.stdout)
        self.profile(tools='sh = { version = "1.2.3", cmd = "echo sh version 1.2.3" }')
        self.assertEqual(self.kgate("--", "true").returncode, 0)

    @pruned
    def test_unreachable_cluster_is_69_and_nothing_runs_here(self):
        marker = self.tmp / "cmd-ran"
        done = self.kgate("--", "sh", "-c", "touch %s" % marker, host="cartwmic@unreachable")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertFalse(marker.exists())
        self.assertIn("cluster unreachable", done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["ran"]), (69, False))
        self.assertIn("unreachable", rec["reason"])

    def test_host_list_parses_commas_lines_and_comments(self):
        self.assertEqual(K.parse_hosts("a@1, b@2\n# c@3\n\nd@4\n"), ["a@1", "b@2", "d@4"])
        self.assertEqual(K.parse_hosts("a@1"), ["a@1"])
        self.assertEqual(K.parse_hosts(""), [])
        self.assertEqual(K.parse_hosts(None), [])

    @pruned
    def test_first_reachable_host_is_used_and_named(self):
        done = self.kgate("--", "true", host="u@one-down,u@two,u@three")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("kgate: control plane u@two", done.stdout)
        self.assertEqual([c["probe"] for c in self.calls() if "probe" in c], ["u@one-down", "u@two"])
        self.assertTrue(any("kubectl" in c for c in self.calls()))

    @pruned
    def test_host_file_list_is_used_when_kgate_ssh_is_unset(self):
        (self.home / ".config" / "kgate").mkdir(parents=True)
        (self.home / ".config" / "kgate" / "host").write_text("u@one-down\nu@two\n")
        done = self.kgate("--", "true", host="", env={"HOME": str(self.home)})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("kgate: control plane u@two", done.stdout)

    @pruned
    def test_no_host_in_the_list_answers_is_69(self):
        done = self.kgate("--", "true", host="u@a-down,u@b-down")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("no control plane answered", done.stdout)
        self.assertFalse(any("kubectl" in c for c in self.calls()))

    @pruned
    def test_one_host_is_not_probed_and_prints_no_host_line(self):
        done = self.kgate("--", "true", host="u@only")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("control plane", done.stdout)
        self.assertFalse(any("probe" in c for c in self.calls()))

    @pruned
    def test_no_host_is_69_names_the_key_and_makes_no_ssh_call(self):
        marker = self.tmp / "cmd-ran"
        home = self.tmp / "no-host-home"
        home.mkdir()
        done = self.kgate("--", "sh", "-c", "touch %s" % marker, host="", env={"HOME": str(home)})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertFalse(marker.exists())
        self.assertIn("sshHosts.kgate", done.stdout)
        self.assertNotIn("cleanup", done.stdout)
        self.assertEqual(self.calls(), [])  # no ssh attempt, not even the cleanup one
        self.assertEqual(self.records()[-1]["exit"], 69)

    def test_pod_that_cannot_pull_its_image_is_69_and_is_cleaned_up(self):
        done = self.kgate("--", "true", env={"FAKE_POD": "pullfail"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("ErrImagePull", done.stdout)
        self.assertTrue(any(c.get("kubectl", [""])[0] == "delete" and any(x.startswith("pod/") for x in c["kubectl"]) for c in self.calls()))
        self.assertTrue(self.records()[-1]["cleanup"])

    @pruned
    def test_pod_that_never_gets_a_node_is_69_after_wait(self):
        done = self.kgate("--wait", "3", "--", "true", env={"FAKE_POD": "pending"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("pod did not start within 3s: Unschedulable", done.stdout)

    def pod_deletes(self):
        return [c for c in self.calls() if c.get("kubectl", [""])[0] == "delete" and any(x.startswith("pod/") for x in c["kubectl"])]

    @pruned
    def test_unschedulable_past_the_scheduling_deadline_is_75_and_the_pod_is_deleted(self):
        done = self.kgate("--sched-wait", "2", "--node", "cartwmic-g14-wsl", "--", "true", env={"FAKE_POD": "pending"})
        self.assertEqual(done.returncode, 75, done.stdout)
        line = [l for l in done.stdout.splitlines() if l.startswith("kgate: pod not scheduled within")]
        self.assertEqual(len(line), 1, done.stdout)
        self.assertIn("pod not scheduled within 2s: 0/7 nodes are available: 7 Insufficient cpu. (pinned to node cartwmic-g14-wsl); exit 75", line[0])
        self.assertTrue(self.pod_deletes())
        rec = self.records()[-1]
        self.assertEqual(rec["exit"], 75)
        self.assertFalse(rec["ran"])
        self.assertTrue(rec["cleanup"])

    @pruned
    def test_no_pin_means_no_pin_in_the_75_line(self):
        done = self.kgate("--sched-wait", "1", "--", "true", env={"FAKE_POD": "pending"})
        self.assertEqual(done.returncode, 75, done.stdout)
        self.assertNotIn("pinned", done.stdout)

    @pruned
    def test_the_scheduling_deadline_defaults_to_30_minutes(self):   # a 75 loses the job's place in the queue, so the default waits longer than a resubmit would
        self.assertEqual(K.parse_args(["--", "true"]).sched_wait, 1800)
        self.assertEqual(K.SCHED_WAIT_S, 1800)

    @pruned
    def test_scheduling_deadline_from_env_and_the_flag_wins(self):
        done = self.kgate("--", "true", env={"FAKE_POD": "pending", "KGATE_SCHED_WAIT": "1"})
        self.assertEqual(done.returncode, 75, done.stdout)
        self.assertIn("pod not scheduled within 1s", done.stdout)
        done = self.kgate("--sched-wait", "2", "--wait", "3", "--", "true", env={"FAKE_POD": "pending", "KGATE_SCHED_WAIT": "1"})
        self.assertEqual(done.returncode, 75, done.stdout)
        self.assertIn("pod not scheduled within 2s", done.stdout)

    @pruned
    def test_a_scheduled_pod_that_is_pulling_is_not_unschedulable(self):
        # scheduled, image pulling: the scheduling deadline does not apply; only --wait ends it (69)
        done = self.kgate("--sched-wait", "1", "--wait", "4", "--", "true", env={"FAKE_POD": "pulling"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("pod did not start within 4s: ContainerCreating", done.stdout)
        self.assertNotIn("pod not scheduled", done.stdout)

    def test_bad_scheduling_deadline_is_64(self):
        for args, env in ((["--sched-wait", "0"], {}), (["--sched-wait", "x"], {}), ([], {"KGATE_SCHED_WAIT": "x"}), ([], {"KGATE_SCHED_WAIT": "-5"})):
            done = self.kgate(*args, "--", "true", env=env)
            self.assertEqual(done.returncode, 64, (args, env, done.stdout))

    # --- a command that names a file the pod will not have

    def outside(self, name, text="echo hi\n"):
        """A real file next to the worktree: it exists here, and kgate does not ship it."""
        d = self.tmp / "outside"
        d.mkdir(exist_ok=True)
        (d / name).write_text(text)
        return d / name

    def refused(self, done, path):
        self.assertEqual(done.returncode, 64, done.stdout)
        self.assertIn("kgate: refused: %s is outside the worktree %s" % (path, self.repo), done.stdout)
        self.assertIn("sh -c", done.stdout)
        self.assertEqual(self.records(), [], "nothing was submitted, so the log has no record")
        self.assertEqual(self.calls(), [], "no ssh or kubectl call was made")

    @pruned
    def test_a_script_outside_the_worktree_is_refused_before_anything_is_submitted(self):
        # the 2026-11-13 loop-engine builder: kgate -- sh /tmp/.../scratchpad/unit.sh
        script = self.outside("unit.sh")
        self.refused(self.kgate("--", "sh", str(script)), script)

    @pruned
    def test_the_profile_may_live_outside_but_the_script_may_not(self):
        # the 2026-11-13 kgate-only builder: --profile /tmp/probe.toml ... -- sh /tmp/probe.sh. kgate reads the profile here, so only the script is refused.
        profile = self.outside("probe.toml", (self.repo / "kgate.toml").read_text())
        script = self.outside("probe.sh")
        self.refused(self.kgate("--profile", str(profile), "--sched-wait", "3600", "--", "sh", str(script)), script)
        done = self.kgate("--profile", str(profile), "--", "echo", "ran")
        self.assertEqual(done.returncode, 0, done.stdout)

    @pruned
    def test_a_relative_path_that_leaves_the_worktree_is_refused(self):
        self.outside("up.sh")
        done = self.kgate("--", "sh", "../outside/up.sh")
        self.refused(done, self.tmp / "outside" / "up.sh")

    @pruned
    def test_a_directory_outside_the_worktree_is_refused(self):
        self.outside("x.sh")
        self.refused(self.kgate("--", "ls", str(self.tmp / "outside")), self.tmp / "outside")

    @pruned
    def test_a_file_in_the_worktree_runs(self):
        done = self.kgate("--", "cat", str(self.repo / "tracked.txt"), "./untracked.txt")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("tracked and changed", done.stdout)

    @pruned
    def test_the_fake_pod_side_is_never_given_the_real_node_cache(self):
        # A kgate pod has /cache and does not let this suite write it (dotfiles#1169): the pod side the fake runs must be pointed at a folder of the test's own.
        done = self.kgate("--", "sh", "-c", "echo ran")
        self.assertEqual(done.returncode, 0, done.stdout)
        jobs = list((self.fake / "jobroot" / "tmp").glob("kgate-*/job.json"))
        self.assertEqual(len(jobs), 1, jobs)
        cache = json.loads(jobs[0].read_text())["cache"]
        self.assertNotEqual(cache["root"], "/cache")
        self.assertTrue(cache["root"].startswith(str(self.fake)), cache)

    @pruned
    def test_an_inline_script_runs(self):
        done = self.kgate("--", "sh", "-c", "echo inline-ran")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("inline-ran", done.stdout)

    @pruned
    def test_a_system_path_runs(self):
        done = self.kgate("--", "/bin/sh", "-c", "echo system-ran")
        self.assertEqual(done.returncode, 0, done.stdout)

    @pruned
    def test_a_pod_only_path_that_does_not_exist_here_runs(self):
        done = self.kgate("--", "echo", "/out/result.txt", "/cache/dir", str(self.tmp / "made-in-the-pod.txt"))
        self.assertEqual(done.returncode, 0, done.stdout)

    @pruned
    def test_a_location_itself_runs(self):
        # /tmp and the home folder exist in every pod; only something inside them is the user's own file
        done = self.kgate("--", "echo", "/tmp", "/var/tmp", str(self.home))
        self.assertEqual(done.returncode, 0, done.stdout)

    @pruned
    def test_outside_a_git_worktree_the_run_fails_the_old_way_not_as_a_refusal(self):
        script = self.outside("unit.sh")
        done = subprocess.run([sys.executable, str(SCRIPT), "--", "sh", str(script)], cwd=self.tmp / "outside", stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              env={**os.environ, "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "FAKE": str(self.fake), "XDG_STATE_HOME": str(self.state),
                                   "KGATE_SSH": "fake", "KGATE_SSH_KEY": "/dev/null", **self.op_env()})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertNotIn("refused", done.stdout)

    @pruned
    def test_version_commands_run_in_the_jobs_directory(self):
        # rustup picks the toolchain by directory, so a preflight that ran elsewhere would check the wrong tool
        sub = self.repo / "sub-9.8.7"
        sub.mkdir()
        (sub / "f.txt").write_text("x")
        self.profile(tools='dir = { version = "9.8.7", cmd = "pwd" }')
        done = subprocess.run([sys.executable, str(SCRIPT), "--", "pwd"], cwd=sub, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              env={**os.environ, "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "FAKE": str(self.fake),
                                   "XDG_STATE_HOME": str(self.state), "KGATE_SSH": "fake", "KGATE_SSH_KEY": "/dev/null", **self.op_env()})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("sub-9.8.7", done.stdout)

    @pruned
    def test_the_repo_is_named_for_the_origin_not_the_folder(self):
        git(self.repo, "remote", "set-url", "origin", "git@github.com:cartwmic/coordinator.git")
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.records()[-1]["repo"], "coordinator")  # the folder is "repo"

    @pruned
    def test_a_linked_worktree_of_a_clone_is_named_for_the_origin_too(self):
        git(self.repo, "remote", "set-url", "origin", "https://github.com/cartwmic/coordinator")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "second")
        linked = self.tmp / "wt-x"
        git(self.repo, "worktree", "add", "-q", str(linked), "-b", "side")
        done = subprocess.run([sys.executable, str(SCRIPT), "--", "true"], cwd=linked, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              env={**os.environ, "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "FAKE": str(self.fake),
                                   "XDG_STATE_HOME": str(self.state), "KGATE_SSH": "fake", "KGATE_SSH_KEY": "/dev/null", **self.op_env()})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.records()[-1]["repo"], "coordinator")

    @pruned
    def test_a_linked_worktree_ships_and_hashes(self):
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "second")
        linked = self.tmp / "linked"
        git(self.repo, "worktree", "add", "-q", str(linked), "-b", "side")
        (linked / "only-here.txt").write_text("linked\n")
        done = subprocess.run([sys.executable, str(SCRIPT), "--", "sh", "-c", "git rev-parse --show-toplevel && cat only-here.txt"], cwd=linked,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              env={**os.environ, "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "FAKE": str(self.fake),
                                   "XDG_STATE_HOME": str(self.state), "KGATE_SSH": "fake", "KGATE_SSH_KEY": "/dev/null", **self.op_env()})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("linked", done.stdout)
        rec = self.records()[-1]
        self.assertEqual(rec["repo"], "repo")  # named for the main repo, not the worktree folder
        self.assertIn("hash ok " + rec["tree"], done.stdout)

    @pruned
    def test_a_lost_connection_after_start_is_69_unknown_and_not_rerun(self):
        done = self.kgate("--", "sh", "-c", "echo started; sleep infinity", env={"FAKE_DIE": "1"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("lost the pod before CMD finished", done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["ran"]), (69, True))
        for text in (rec["reason"], done.stdout):
            self.assertIn("The job may have run in part. Check what it changed before starting it again", text)
        self.assertEqual(sum(1 for c in self.calls() if c.get("kubectl", [""])[0] == "exec" and "-i" in c["kubectl"]), 1)  # one exec: no rerun

    EVICTION = ("The node was low on resource: ephemeral-storage. Threshold quantity: 17.7Gi, available: 17.0Gi. "
                "Container job was using 1.15Gi, request is 0, has larger consumption of ephemeral-storage.")

    def test_a_pod_the_node_evicted_while_running_is_69_and_says_evicted(self):
        # dotfiles#484: the job read as a lost pod, with no word of why. The kubelet's message is on the Failed pod, read before the pod is deleted.
        done = self.kgate("--", "sh", "-c", "echo started; sleep infinity", env={"FAKE_DIE": "1", "FAKE_EVICT": self.EVICTION})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("kgate: evicted: " + self.EVICTION.rstrip(".") + ". " + K.LOST_WARNING + "; exit 69", done.stdout)
        self.assertNotIn("lost the pod before CMD finished", done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["reason"], rec["ran"], rec["cleanup"]), (69, "evicted: " + self.EVICTION.rstrip(".") + ". " + K.LOST_WARNING, True, True))
        self.assertEqual(sum(1 for c in self.calls() if c.get("kubectl", [""])[0] == "exec" and "-i" in c["kubectl"]), 1)  # one exec: no rerun
        self.assertEqual(sum(1 for c in self.calls() if "manifest" in c), 1, "one pod created: no retry")
        kube = [c["kubectl"] for c in self.calls() if "kubectl" in c]
        last_read = max(n for n, k in enumerate(kube) if k[:2] == ["get", "pod"])
        first_delete = min(n for n, k in enumerate(kube) if k[0] == "delete" and any(x.startswith("pod/") for x in k))
        self.assertLess(last_read, first_delete, "the status is read before the pod is deleted")

    @pruned
    def test_an_evicted_pod_that_is_already_gone_is_read_from_the_kubelets_event(self):
        # the live run of 2026-11-16: the pod was NotFound by the time kgate looked, but the kubelet's Evicted event was still there
        why = "Pod ephemeral local storage usage exceeds the total limit of containers 512Mi."
        done = self.kgate("--", "sh", "-c", "echo started; sleep infinity", env={"FAKE_DIE": "1", "FAKE_EVICT_EVENT": why})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("kgate: evicted: " + why.rstrip(".") + ". " + K.LOST_WARNING + "; exit 69", done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["reason"]), (69, "evicted: " + why.rstrip(".") + ". " + K.LOST_WARNING))

    @pruned
    def test_an_evicted_pod_already_deleted_is_read_from_the_event_too(self):
        why = "Pod ephemeral local storage usage exceeds the total limit of containers 512Mi."
        done = self.kgate("--", "sh", "-c", "echo started; sleep infinity", env={"FAKE_DIE": "1", "FAKE_EVICT_EVENT": why, "FAKE_EVICT_GONE": "1"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("kgate: evicted: " + why.rstrip(".") + ". " + K.LOST_WARNING + "; exit 69", done.stdout)

    @pruned
    def test_a_pod_that_is_gone_with_no_evicted_event_is_still_a_lost_pod(self):
        done = self.kgate("--", "sh", "-c", "echo started; sleep infinity", env={"FAKE_DIE": "1", "FAKE_EVICT_EVENT": "-"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("lost the pod before CMD finished", done.stdout)
        self.assertNotIn("evicted:", done.stdout)

    @pruned
    def test_a_pod_the_node_evicted_before_it_ran_is_69_and_says_evicted(self):
        done = self.kgate("--", "true", env={"FAKE_POD": "evicted", "FAKE_EVICT": self.EVICTION})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("kgate: evicted: " + self.EVICTION + "; exit 69", done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["reason"], rec["ran"]), (69, "evicted: " + self.EVICTION, False))

    @pruned
    def test_the_pod_carries_the_ephemeral_storage_request_and_a_profile_limit(self):
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        res = next(c["manifest"] for c in self.calls() if "manifest" in c)["items"][-1]["spec"]["containers"][0]["resources"]
        self.assertEqual((res["requests"]["ephemeral-storage"], res["limits"]["ephemeral-storage"]), ("1Gi", "12Gi"))
        self.profile(extra='ephemeral_storage = "20Gi"')
        (self.fake / "calls.jsonl").unlink()
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        res = next(c["manifest"] for c in self.calls() if "manifest" in c)["items"][-1]["spec"]["containers"][0]["resources"]
        self.assertEqual((res["requests"]["ephemeral-storage"], res["limits"]["ephemeral-storage"]), ("20Gi", "20Gi"))
        self.profile(extra='ephemeral_storage = "6Gi"\nephemeral_storage_limit = "7Gi"')
        (self.fake / "calls.jsonl").unlink()
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        res = next(c["manifest"] for c in self.calls() if "manifest" in c)["items"][-1]["spec"]["containers"][0]["resources"]
        self.assertEqual((res["requests"]["ephemeral-storage"], res["limits"]["ephemeral-storage"]), ("6Gi", "7Gi"))

    def pod_spec_sent(self):
        return next(c["manifest"] for c in self.calls() if "manifest" in c)["items"][-1]["spec"]

    @pruned
    def test_the_pod_is_in_kgate_by_default_and_in_kgate_first_when_the_profile_says_so(self):
        self.assertEqual(self.kgate("--", "true").returncode, 0)
        self.assertEqual(self.pod_spec_sent()["priorityClassName"], "kgate")
        self.profile(extra='priority_class = "kgate-first"')
        (self.fake / "calls.jsonl").unlink()
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.pod_spec_sent()["priorityClassName"], "kgate-first")

    @pruned
    def test_a_priority_class_other_than_the_three_is_refused_before_any_pod(self):
        self.profile(extra='priority_class = "homelab-critical"')
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("profile priority_class must be kgate or kgate-first or kgate-main or kgate-builder", self.records()[-1]["reason"])
        self.assertFalse(any("manifest" in c for c in self.calls()))

    @pruned
    def test_the_pod_is_in_kgate_main_when_the_profile_or_the_environment_says_so(self):
        self.profile(extra='priority_class = "kgate-main"')
        self.assertEqual(self.kgate("--", "true").returncode, 0)
        self.assertEqual(self.pod_spec_sent()["priorityClassName"], "kgate-main")
        self.assertEqual(self.records()[-1]["priority_class"], "kgate-main")

    @pruned
    def test_KGATE_PRIORITY_CLASS_wins_over_the_profile_key_and_the_default(self):
        done = self.kgate("--", "true", env={"KGATE_PRIORITY_CLASS": "kgate-main"})   # no profile key: the default is overridden
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.pod_spec_sent()["priorityClassName"], "kgate-main")
        self.assertIn("priority class kgate-main\n", done.stdout)
        self.assertEqual(self.records()[-1]["priority_class"], "kgate-main")
        self.profile(extra='priority_class = "kgate-first"')   # a profile key: the environment still wins
        (self.fake / "calls.jsonl").unlink()
        done = self.kgate("--", "true", env={"KGATE_PRIORITY_CLASS": "kgate"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.pod_spec_sent()["priorityClassName"], "kgate")
        (self.fake / "calls.jsonl").unlink()
        done = self.kgate("--", "true", env={"KGATE_PRIORITY_CLASS": ""})   # empty is unset: the profile's key stands
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.pod_spec_sent()["priorityClassName"], "kgate-first")

    @pruned
    def test_an_unknown_KGATE_PRIORITY_CLASS_is_refused_before_any_pod_even_with_a_good_profile_key(self):
        self.profile(extra='priority_class = "kgate-first"')
        done = self.kgate("--", "true", env={"KGATE_PRIORITY_CLASS": "homelab-critical"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("KGATE_PRIORITY_CLASS must be kgate or kgate-first or kgate-main or kgate-builder, got 'homelab-critical'", self.records()[-1]["reason"])
        self.assertFalse(any("manifest" in c for c in self.calls()))

    @pruned
    def test_a_profile_that_sets_no_shm_still_gets_a_default_dev_shm_counted_in_the_pods_memory(self):
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        spec = self.pod_spec_sent()
        self.assertIn({"name": "shm", "emptyDir": {"medium": "Memory", "sizeLimit": K.DEFAULT_SHM}}, spec["volumes"])
        c = spec["containers"][0]
        self.assertIn({"name": "shm", "mountPath": "/dev/shm"}, c["volumeMounts"])
        on_top = K.plus_mem("1Gi", K.DEFAULT_SHM)   # the profile's memory is 1Gi; the space for the job's files rides on top too: a third in the request, all in the limit
        self.assertEqual(c["resources"]["requests"]["memory"], K.plus_mem(on_top, K.files_booked(K.standard_files(4), None)))
        self.assertEqual(c["resources"]["limits"]["memory"], K.plus_mem(on_top, K.standard_files(4)))

    def sent(self):
        (self.fake / "calls.jsonl").unlink(missing_ok=True)
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        return self.pod_spec_sent(), done

    ON_DISK = 'files_on_disk = "this test is about files on disk"\n'

    def test_a_job_with_its_files_on_disk_gets_a_memory_backed_tmpdir_on_top_of_its_memory(self):
        self.profile(extra=self.ON_DISK)
        spec, done = self.sent()
        self.assertIn({"name": "scratch", "emptyDir": {"medium": "Memory", "sizeLimit": "256Mi"}}, spec["volumes"])
        c = spec["containers"][0]
        self.assertIn({"name": "scratch", "mountPath": "/kgate-scratch"}, c["volumeMounts"])
        self.assertIn({"name": "TMPDIR", "value": "/kgate-scratch"}, c["env"])
        self.assertNotIn("/tmp", [m["mountPath"] for m in c["volumeMounts"]], "/tmp itself is on the pod's disk unless the profile asks for tmp_tmpfs")
        self.assertNotIn("files", [m["name"] for m in c["volumeMounts"]])
        self.assertIn("files: on disk (this test is about files on disk)", done.stdout)
        self.assertEqual((self.records()[-1]["files_on_disk"], self.records()[-1]["files_in_memory"]), ("this test is about files on disk", None))
        self.assertEqual(c["resources"]["requests"]["memory"], "1536Mi", "1Gi + 256Mi shm + 256Mi TMPDIR folder: the job keeps all of its own 1Gi")
        self.assertEqual(c["resources"]["limits"]["memory"], "1536Mi")
        self.assertIn("1536Mi memory request", done.stdout)
        self.assertEqual(self.records()[-1]["scratch_tmpfs"], "256Mi", "the effective size is in the job record")

    def test_the_default_tmpdir_folder_follows_the_memory_limit_with_a_floor_and_a_cap(self):
        for limit, want in (("512Mi", "256Mi"), ("1Gi", "256Mi"), ("2Gi", "512Mi"), ("4Gi", "1Gi"), ("16Gi", "1Gi")):
            self.profile(extra=self.ON_DISK + 'memory_limit = "%s"' % limit, memory="512Mi")
            spec, _ = self.sent()
            self.assertIn({"name": "scratch", "emptyDir": {"medium": "Memory", "sizeLimit": want}}, spec["volumes"], limit)
            self.assertEqual(self.records()[-1]["scratch_tmpfs"], want, limit)

    def test_an_explicit_scratch_tmpfs_keeps_its_size_and_counts_inside_the_memory_limit_as_before(self):
        self.profile(extra=self.ON_DISK + 'scratch_tmpfs = "128Mi"')
        spec, _ = self.sent()
        self.assertIn({"name": "scratch", "emptyDir": {"medium": "Memory", "sizeLimit": "128Mi"}}, spec["volumes"])
        self.assertEqual(spec["containers"][0]["resources"]["requests"]["memory"], "1280Mi", "1Gi + 256Mi shm and nothing for the explicit folder")
        self.assertEqual(self.records()[-1]["scratch_tmpfs"], "128Mi")

    def test_a_profile_with_tmp_tmpfs_gets_no_default_tmpdir_folder(self):
        self.profile(extra=self.ON_DISK + 'tmp_tmpfs = "256Mi"')
        spec, _ = self.sent()
        self.assertEqual([v["name"] for v in spec["volumes"] if "emptyDir" in v and v["emptyDir"].get("medium")], ["tmp", "shm"])
        self.assertNotIn("TMPDIR", [e["name"] for e in spec["containers"][0]["env"]])
        self.assertEqual(spec["containers"][0]["resources"]["requests"]["memory"], "1280Mi")
        self.assertIsNone(self.records()[-1]["scratch_tmpfs"])

    def test_scratch_tmpfs_false_is_the_way_out_of_the_default(self):
        self.profile(extra=self.ON_DISK + "scratch_tmpfs = false")
        spec, _ = self.sent()
        self.assertNotIn("scratch", [v["name"] for v in spec["volumes"]])
        self.assertNotIn("TMPDIR", [e["name"] for e in spec["containers"][0]["env"]])
        self.assertEqual(spec["containers"][0]["resources"]["requests"]["memory"], "1280Mi", "only the shm rides on top")
        self.assertIsNone(self.records()[-1]["scratch_tmpfs"])

    def test_a_repo_with_no_kgate_toml_gets_the_defaults_too(self):
        (self.repo / "kgate.toml").unlink()
        git(self.repo, "rm", "-q", "--cached", "kgate.toml")
        done = self.kgate("--image", DIGEST, "--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        spec = self.pod_spec_sent()
        self.assertIn({"name": "files", "emptyDir": {"medium": "Memory", "sizeLimit": K.standard_files(4)}}, spec["volumes"])
        res = spec["containers"][0]["resources"]
        self.assertEqual(res["limits"]["cpu"], res["requests"]["cpu"])

    @pruned
    def test_a_profile_shm_replaces_the_default_in_the_pod_the_client_sends(self):
        self.profile(extra='shm = "512Mi"')
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        spec = self.pod_spec_sent()
        self.assertIn({"name": "shm", "emptyDir": {"medium": "Memory", "sizeLimit": "512Mi"}}, spec["volumes"])
        self.assertEqual(spec["containers"][0]["resources"]["requests"]["memory"], self.booked("1280Mi"), "1Gi + 512Mi shm (256Mi more than the default) + a third of the space for the job's files")
        self.assertIn("%s memory request" % self.booked("1280Mi"), done.stdout)

    def test_a_homelab_cpu_limit_sets_limits_cpu_and_none_defaults_it_to_the_request(self):
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        res = self.pod_spec_sent()["containers"][0]["resources"]
        self.assertEqual((res["requests"]["cpu"], res["limits"]["cpu"]), ("4", "4"), "no profile cpu_limit: the limit is the request, after the round-up to a slot")
        self.profile(extra="cpu_limit = 6")
        (self.fake / "calls.jsonl").unlink()
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        res = self.pod_spec_sent()["containers"][0]["resources"]
        self.assertEqual((res["requests"]["cpu"], res["limits"]["cpu"]), ("2", "6"), "a profile cpu_limit: the booking is the profile's cpu, not rounded up to a slot")
        self.assertEqual((self.records()[-1]["cpu"], self.records()[-1]["cpu_limit"]), (2, 6))
        self.assertNotIn("raised", done.stdout)

    def test_a_worker_denied_more_cpu_returns_memory_as_groups_finish(self):
        git(self.repo, "remote", "set-url", "origin", "https://github.com/cartwmic/dotfiles.git")
        self.profile(memory="512Mi", cpu=1)
        active = self.tmp / "active-1"
        active.write_text("3")
        env = {"FAKE_NODES": "wide", "FAKE_LABELS": "wide=yes", "FAKE_LARGE": "wide",
               "KGATE_SPLIT_TOKEN": "fixture", "KGATE_QUEUE_ACTIVE": str(active),
               "FAKE_WORKER_MEMORY": str(2400 << 20)}
        done = self.kgate("--", "env", "KGATE_SPLIT_URL=http://localhost",
                          "KGATE_SPLIT_POD=1", "KGATE_WORKFLOW_QUEUE=1", "true", env=env)
        self.assertEqual(done.returncode, 0, done.stdout)
        changes = [json.loads(c["kubectl"][-1])["spec"]["containers"][0]["resources"]["requests"]
                   for c in self.calls() if "--subresource=resize" in c.get("kubectl", [])]
        self.assertEqual([r["cpu"] for r in changes], ["8", "1"])
        self.assertEqual(int(changes[-1]["memory"]), 3168 << 20)
        self.assertGreaterEqual(3500 + 4864 - (int(changes[-1]["memory"]) >> 20), 4864)

    def test_wide_workflow_pool_uses_a_large_worker_and_respects_explicit_cpu(self):
        git(self.repo, "remote", "set-url", "origin", "https://github.com/cartwmic/dotfiles.git")
        self.profile(cpu=1, extra="cpu_limit = 4")
        (self.repo / "tests/t3-workflows").mkdir(parents=True)
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts/ci-par.py").write_text('print("ok")\n')
        command = ("--", "python3", "scripts/ci-par.py", "--folder", "tests/t3-workflows")
        nodes = {"FAKE_NODES": "wide pin last", "FAKE_LABELS": "wide=yes pin=pinned last=last"}
        for node in ("", "pin", "last"):
            done = self.kgate(*command, env={**nodes, "FAKE_LARGE": node})
            self.assertNotEqual(done.returncode, 0, done.stdout)
            self.assertIn("no large worker", done.stdout)
        self.profile(cpu=1, extra='cpu_limit = 4\nfiles_in_memory = "16Gi"')
        for flags in ((), ("--cpu", "4"), ("--profile", "kgate.toml"), ("--node", "pin")):
            done = self.kgate(*flags, *command, env={**nodes, "FAKE_LARGE": "wide"})
            self.assertEqual(done.returncode, 0, done.stdout)
            spec = [c["manifest"] for c in self.calls() if "manifest" in c][-1]["items"][-1]["spec"]
            job = spec["containers"][0]
            self.assertEqual(self.records()[-1]["files_in_memory"], "16Gi")
            if flags:
                self.assertEqual(job["resources"]["limits"]["cpu"], "4")
                continue
            self.assertEqual(job["resources"]["requests"]["cpu"], "8")
            self.assertNotIn("cpu", job["resources"]["limits"])
            self.assertNotIn("CI_PAR_JOBS", {x["name"] for x in job["env"]})
            self.assertIn(K.NODE_LABEL + "-large", str(spec["affinity"]))
            self.assertIsNone(self.records()[-1]["cpu_limit"])

    def test_full_linux_pool_needs_both_capacity_and_instruction_support(self):
        git(self.repo, "remote", "set-url", "origin", "https://github.com/cartwmic/dotfiles.git")
        self.profile(cpu=1, extra="cpu_limit = 4")
        script = self.repo / "scripts/ci-linux.sh"
        script.parent.mkdir()
        script.write_text("#!/bin/sh\nexit 0\n")
        script.chmod(0o755)
        node = "wide"
        nodes = {"FAKE_NODES": node, "FAKE_LABELS": "wide=yes"}
        command = ("--", "scripts/ci-linux.sh")
        for env in ({"FAKE_LARGE": node}, {"FAKE_AVX2": node}):
            done = self.kgate(*command, env={**nodes, **env})
            self.assertNotEqual(done.returncode, 0, done.stdout)
            self.assertIn("no large worker", done.stdout)
        done = self.kgate(*command, env={**nodes, "FAKE_LARGE": node, "FAKE_AVX2": node})
        self.assertEqual(done.returncode, 0, done.stdout)
        spec = [c["manifest"] for c in self.calls() if "manifest" in c][-1]["items"][-1]["spec"]
        self.assertNotIn("cpu", spec["containers"][0]["resources"]["limits"])
        self.assertIn({"name": "KGATE_WIDE_POOL", "value": "1"}, spec["containers"][0]["env"])
        for label in ("-large", "-avx2"):
            self.assertIn(K.NODE_LABEL + label, str(spec["affinity"]))

    def test_the_cpu_flag_books_more_and_lifts_a_profile_cpu_limit_below_it(self):
        self.profile(extra="cpu_limit = 4")
        for asked, booked, limit in ((4, 2, 4), (6, 3, 6)):
            done = self.kgate("--cpu", str(asked), "--", "true")
            self.assertEqual(done.returncode, 0, done.stdout)
            res = [c["manifest"] for c in self.calls() if "manifest" in c][-1]["items"][-1]["spec"]["containers"][0]["resources"]
            self.assertEqual((res["requests"]["cpu"], res["limits"]["cpu"], self.records()[-1]["cpu_limit"]), (str(booked), str(limit), limit))
            self.assertIn("kgate: --cpu %d: the job books %d cpu and may use %d\n" % (asked, booked, limit), done.stdout)
            self.assertNotIn("raised", done.stdout)

    def test_the_cpu_flag_books_half_of_the_number_typed(self):
        limit_4 = "cpu_limit = 4"
        for extra, asked, booked, limit in (("", 8, 4, 8), ("", 16, 8, 16), ("", 1, 1, 4), ("", 2, 1, 4), ("", 5, 3, 8), (limit_4, 4, 2, 4), (limit_4, 2, 1, 4), (limit_4, 7, 4, 7), ("cpu_limit = 8", 2, 1, 8)):
            with self.subTest(extra=extra, asked=asked):
                self.profile(extra=extra)   # cpu = 2 in the test profile
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                done = self.kgate("--cpu", str(asked), "--", "true")
                self.assertEqual(done.returncode, 0, done.stdout)
                self.assertEqual(self.sent_cpu(), (str(booked), (str(limit), str(limit), "-j%d" % limit)))
                self.assertEqual(self.pod_resources()["limits"]["cpu"], str(limit))
                self.assertEqual((self.records()[-1]["cpu"], self.records()[-1]["cpu_limit"]), (booked, limit))
                self.assertEqual(done.stdout.count("kgate: --cpu %d: the job books %d cpu and may use %d\n" % (asked, booked, limit)), 1, done.stdout)
                self.assertNotIn("raised", done.stdout)

    def test_without_the_cpu_flag_a_job_books_what_its_profile_says(self):
        for extra, booked, limit in (("", "4", "4"), ("cpu_limit = 8", "2", "8")):
            with self.subTest(extra=extra):
                self.profile(extra=extra)
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                done = self.kgate("--", "true")
                self.assertEqual(done.returncode, 0, done.stdout)
                res = self.pod_resources()
                self.assertEqual((res["requests"]["cpu"], res["limits"]["cpu"]), (booked, limit))
                self.assertEqual("kgate: cpu request raised from 2 to 4: a homelab pod takes whole 4-cpu slots\n" in done.stdout, not extra, done.stdout)
                self.assertNotIn("the job books", done.stdout)

    @pruned
    def test_the_pod_line_and_the_record_name_the_priority_class_and_the_cpu_limit_when_set(self):
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("Mi limit, priority class kgate\n", done.stdout)
        self.assertNotIn("cpu limit", done.stdout)
        rec = self.records()[-1]
        self.assertEqual(rec["priority_class"], "kgate")
        self.assertEqual(rec["cpu_limit"], 4, "the effective limit is recorded even when it defaults")
        self.profile(extra='priority_class = "kgate-first"\ncpu_limit = 5')
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("Mi limit, 5 cpu limit, priority class kgate-first\n", done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["priority_class"], rec["cpu_limit"]), ("kgate-first", 5))

    @pruned
    def test_a_homelab_cpu_limit_below_the_request_is_refused_before_any_pod(self):
        self.profile(extra="cpu_limit = 1")   # below the profile's cpu = 2
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("cpu_limit (1) must be at least cpu (2)", self.records()[-1]["reason"])
        self.assertFalse(any("manifest" in c for c in self.calls()))

    @pruned
    def test_a_command_that_prints_marker_lines_cannot_fake_the_outcome(self):
        done = self.kgate("--", "sh", "-c", "echo 'kgate: hash MISMATCH expected=a found=b'; echo 'kgate: end 1 exit 9'")
        self.assertEqual(done.returncode, 0, done.stdout)

    @pruned
    def test_sigterm_cleans_up_and_exits_143(self):
        import signal as sig
        e = {**os.environ, "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "FAKE": str(self.fake), "XDG_STATE_HOME": str(self.state),
             "KGATE_SSH": "fake", "KGATE_SSH_KEY": "/dev/null", **self.op_env()}
        proc = subprocess.Popen([sys.executable, str(SCRIPT), "--", "sh", "-c", "echo up; sleep infinity"], cwd=self.repo, env=e,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in proc.stdout:
            if "]: running" in line:
                break
        proc.send_signal(sig.SIGTERM)
        rest = proc.stdout.read()
        self.assertEqual(proc.wait(timeout=30), 143, rest)
        self.assertIn("interrupted (SIGTERM)", rest)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["cleanup"]), (143, True))

    @pruned
    def test_secret_unreadable_is_69_before_anything_is_created(self):
        self.profile(secrets='TOK = "op://developer/item/password"')
        done = self.kgate("--", "true", env={"FAKE_OP_FAIL": "1"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("op read op://", done.stdout)
        self.assertFalse(any("manifest" in c for c in self.calls()))

    def test_op_that_never_answers_is_69_not_a_hang(self):
        # the 30 s limit is the module's; shorten it by running the module's op_read with a fake that sleeps
        self.profile(secrets='TOK = "op://developer/item/password"')
        script = ("import importlib.machinery as m, importlib.util as u, subprocess, sys\n"
                  "orig = subprocess.run\n"
                  "subprocess.run = lambda *a, **k: orig(*a, **{**k, 'timeout': 1}) if a and a[0][:2] == ['op', 'read'] else orig(*a, **k)\n"
                  "l = m.SourceFileLoader('k', %r); s = u.spec_from_loader('k', l); mod = u.module_from_spec(s); l.exec_module(mod)\n"
                  "sys.exit(mod.main(sys.argv[1:]))\n" % str(SCRIPT))
        e = {**os.environ, "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "FAKE": str(self.fake), "XDG_STATE_HOME": str(self.state),
             "KGATE_SSH": "fake", "KGATE_SSH_KEY": "/dev/null", "FAKE_OP_HANG": "1", "PYTHONDONTWRITEBYTECODE": "1", **self.op_env()}
        done = subprocess.run([sys.executable, "-c", script, "--", "true"], cwd=self.repo, env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("gave no answer", done.stdout)
        self.assertFalse(any("manifest" in c for c in self.calls()))

    def test_secrets_reach_the_pod_as_secrets_and_never_the_log(self):
        self.profile(secrets='TOK = "op://developer/item/password"')
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        manifest = next(c["manifest"] for c in self.calls() if "manifest" in c)
        kinds = [(i["kind"], i["metadata"]["name"]) for i in manifest["items"]]
        self.assertEqual(len(kinds), 3)  # env Secret, pull Secret, Pod
        raw = json.dumps(manifest["items"][-1])
        self.assertNotIn("value-of-password", raw)
        for text in (done.stdout, (self.state / "kgate" / self.records()[-1]["output"]).read_text(), json.dumps(self.records())):
            self.assertNotIn("value-of-password", text)
        ops = (self.fake / "op-calls").read_text().split("\n")
        self.assertIn("read op://developer/item/password", ops)
        self.assertIn("read op://developer/kgate-github-packages-read/password", ops)

    @pruned
    def test_services_the_pod_cannot_provide_stay_on_the_mac_by_failing(self):
        self.profile(extra='services = ["mssql"]')   # the homelab offers docker (tests/kgate/test_docker.py) and no other service
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 69)
        self.assertIn("needs mssql", done.stdout)
        self.assertFalse(any("manifest" in c for c in self.calls()))

    def test_unpinned_image_is_69(self):
        done = self.kgate("--image", "node:24", "--", "true")
        self.assertEqual(done.returncode, 69)
        self.assertIn("pinned by digest", done.stdout)

    def test_a_pin_to_a_machine_whose_label_does_not_allow_it_is_refused_and_no_pod_is_made(self):
        for node, label in (("ubuntu-server-k8s-agent-4", "last"), ("mac-mini-worker", "not set"), ("ubuntu-server-k8s-agent-3", "no")):
            done = self.kgate("--node", node, "--", "true", env={"FAKE_LABELS": FAKE_NODE_LABELS + " ubuntu-server-k8s-agent-3=no"})
            self.assertEqual(done.returncode, 69, done.stdout)
            self.assertIn("--node %s cannot be pinned: its label %s is %s, not yes or pinned" % (node, K.NODE_LABEL, label), done.stdout)
            self.assertFalse(any("manifest" in c for c in self.calls()))

    def test_a_cluster_with_no_labelled_machine_is_69_at_once_and_names_the_label(self):
        for labels in ("", "ubuntu-server-k8s-agent-1=no cartwmic-g14-wsl=pinned"):
            done = self.kgate("--", "true", env={"FAKE_LABELS": labels})
            self.assertEqual(done.returncode, 69, done.stdout)
            self.assertIn("none carries the label %s=yes" % K.NODE_LABEL, done.stdout)
            self.assertFalse(any("manifest" in c or "created" in c for c in self.calls()))
        self.assertEqual(self.kgate("--", "true", env={"FAKE_LABELS": "ubuntu-server-k8s-agent-4=last"}).returncode, 0, "a `last` machine alone takes the job")

    @pruned
    def test_a_pin_that_names_no_node_is_refused_with_the_nodes_it_could_name_and_no_pod_is_made(self):
        done = self.kgate("--node", "agent-2", "--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("--node agent-2 is not a node of the cluster", done.stdout)
        listed = done.stdout.split("a pin can name are: ")[1].split("; exit")[0].split(", ")
        self.assertEqual(listed, ["cartwmic-g14-wsl", "ubuntu-server-k8s-agent-1", "ubuntu-server-k8s-agent-2"])   # the ones labelled yes or pinned
        self.assertFalse(any("manifest" in c or "created" in c for c in self.calls()))

    @pruned
    def test_a_pin_that_names_a_node_of_the_cluster_still_makes_its_pod(self):
        done = self.kgate("--node", "ubuntu-server-k8s-agent-2", "--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        pod = [c["manifest"] for c in self.calls() if "manifest" in c][0]["items"][-1]
        terms = pod["spec"]["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"][0]["matchExpressions"]
        self.assertIn({"key": "kubernetes.io/hostname", "operator": "In", "values": ["ubuntu-server-k8s-agent-2"]}, terms)

    @pruned
    def test_a_pin_is_read_against_the_cluster_so_a_node_added_later_is_a_valid_pin(self):
        done = self.kgate("--node", "agent-9", "--", "true", env={"FAKE_NODES": "agent-9 ubuntu-server-k8s-agent-1", "FAKE_LABELS": "agent-9=yes"})
        self.assertEqual(done.returncode, 0, done.stdout)

    @pruned
    def test_a_pin_is_refused_when_the_list_of_nodes_cannot_be_read_and_no_pod_is_made(self):
        for env in ({"FAKE_NODES_FAIL": "1"}, {"FAKE_NODES": " "}):
            done = self.kgate("--node", "ubuntu-server-k8s-agent-2", "--", "true", env=env)
            self.assertEqual(done.returncode, 69, done.stdout)
            self.assertIn("cannot check --node ubuntu-server-k8s-agent-2", done.stdout)
            self.assertFalse(any("manifest" in c for c in self.calls()))

    @pruned
    def test_a_job_with_no_pin_still_runs_when_the_nodes_cannot_be_read(self):
        for env in ({"FAKE_NODES_FAIL": "1"}, {"FAKE_NODES": " "}):   # the pod's own affinity decides then
            done = self.kgate("--", "true", env=env)
            self.assertEqual(done.returncode, 0, done.stdout)

    @pruned
    def test_outside_a_git_worktree_is_69_not_a_mac_run(self):
        marker = self.tmp / "cmd-ran"
        e = {**os.environ, "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "FAKE": str(self.fake), "XDG_STATE_HOME": str(self.state), "KGATE_SSH": "fake", **self.op_env()}
        done = subprocess.run([sys.executable, str(SCRIPT), "--", "touch", str(marker)], cwd=self.tmp, env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertFalse(marker.exists())

    def test_bad_command_line_is_64(self):
        for args in ([], ["true"], ["--wait", "x", "--", "true"], ["--"], ["--bogus", "--", "true"]):
            done = self.kgate(*args)
            self.assertEqual(done.returncode, 64, (args, done.stdout))
        self.assertEqual(self.records(), [])

    # --- the 1Password service-account token: the environment, else the token file. Never the desktop app.

    def assert_no_token(self, *texts):
        for text in texts:
            self.assertNotIn(FAKE_TOKEN, text)

    @pruned
    def test_token_from_the_environment_reaches_every_op_read(self):
        self.profile(secrets='TOK = "op://developer/item/password"')
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.op_token_checks(), ["ok", "ok"])  # the secret, then the pull credential
        rec = self.records()[-1]
        self.assert_no_token(done.stdout, (self.state / "kgate" / rec["output"]).read_text(), json.dumps(self.records()))

    @pruned
    def test_token_from_the_file_reaches_op_when_the_environment_has_none(self):
        (self.home / ".config/agent-harness").mkdir(parents=True)
        (self.home / ".config/agent-harness/op-service-token").write_text(FAKE_TOKEN + "\n")
        self.profile(secrets='TOK = "op://developer/item/password"')
        done = self.kgate("--", "true", env={"OP_SERVICE_ACCOUNT_TOKEN": ""})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.op_token_checks(), ["ok", "ok"])
        rec = self.records()[-1]
        self.assert_no_token(done.stdout, (self.state / "kgate" / rec["output"]).read_text(), json.dumps(self.records()))

    @pruned
    def test_no_token_is_69_with_the_exact_message_and_op_never_runs(self):
        self.profile(secrets='TOK = "op://developer/item/password"')
        marker = self.tmp / "cmd-ran"
        done = self.kgate("--", "sh", "-c", "touch %s" % marker, env={"OP_SERVICE_ACCOUNT_TOKEN": ""})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn(NO_TOKEN + "; exit 69, CMD was not run on this Mac", done.stdout)
        self.assertFalse(marker.exists())
        self.assertFalse((self.fake / "op-calls").exists(), "op was never run, so it could not fall back to the desktop app")
        self.assertFalse(any("manifest" in c for c in self.calls()), "no pod was created")
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["ran"], rec["reason"]), (69, False, NO_TOKEN))

    @pruned
    def test_no_token_also_refuses_a_job_that_only_needs_the_pull_credential(self):
        done = self.kgate("--", "true", env={"OP_SERVICE_ACCOUNT_TOKEN": ""})  # no profile secrets: the ghcr pull credential still needs op
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn(NO_TOKEN, done.stdout)
        self.assertFalse((self.fake / "op-calls").exists())

    @pruned
    def test_a_job_with_no_op_read_needs_no_token(self):
        # no profile secrets and an image on a registry that needs no pull credential: kgate never calls op, so no token is needed
        done = self.kgate("--image", "docker.io/library/alpine@sha256:" + "ef" * 32, "--", "true", env={"OP_SERVICE_ACCOUNT_TOKEN": ""})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertFalse((self.fake / "op-calls").exists())

    # --- the secret cache: each reference is read with `op` at most once a day

    def op_reads(self):
        path = self.fake / "op-calls"
        return path.read_text().splitlines() if path.exists() else []

    def cache_files(self):
        return sorted(p for p in (self.cache / "kgate").iterdir() if p.name != ".lock") if (self.cache / "kgate").exists() else []

    @pruned
    def test_a_second_job_the_same_day_makes_no_op_call_and_gets_the_same_secret(self):
        self.profile(secrets='TOK = "op://developer/item/password"')
        first = self.kgate("--", "true")
        self.assertEqual(first.returncode, 0, first.stdout)
        self.assertEqual(self.op_reads(), ["read op://developer/item/password", "read op://developer/kgate-github-packages-read/password"])
        secrets = [c for c in self.calls() if "manifest" in c]
        second = self.kgate("--", "true")
        self.assertEqual(second.returncode, 0, second.stdout)
        self.assertEqual(len(self.op_reads()), 2, "the second job read nothing with op")
        self.assertEqual(self.op_token_checks(), ["ok", "ok"])
        self.assertEqual(len(self.cache_files()), 2)
        self.assertEqual(secrets[0]["manifest"]["items"][0]["data"], [c for c in self.calls() if "manifest" in c][-1]["manifest"]["items"][0]["data"])

    @pruned
    def test_an_entry_over_a_day_old_is_read_again_and_replaced(self):
        self.profile(secrets='TOK = "op://developer/item/password"')
        self.assertEqual(self.kgate("--", "true").returncode, 0)
        old = time.time() - K.SECRET_CACHE_TTL - 60
        for f in self.cache_files():
            os.utime(f, (old, old))
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(len(self.op_reads()), 4, "both references were read again")
        self.assertTrue(all(f.stat().st_mtime > old + 60 for f in self.cache_files()), "the entries were rewritten")   # `old` is the age they were given; a rewrite is newer than it by more than the TTL
        self.assertEqual(self.kgate("--", "true").returncode, 0)
        self.assertEqual(len(self.op_reads()), 4, "and the new entries are used")

    @pruned
    def test_an_entry_just_under_a_day_old_is_used(self):
        self.profile(secrets='TOK = "op://developer/item/password"')
        self.assertEqual(self.kgate("--", "true").returncode, 0)
        recent = time.time() - K.SECRET_CACHE_TTL + 300
        for f in self.cache_files():
            os.utime(f, (recent, recent))
        self.assertEqual(self.kgate("--", "true").returncode, 0)
        self.assertEqual(len(self.op_reads()), 2)

    @pruned
    def test_a_failed_read_writes_no_cache_file_and_the_next_job_tries_again(self):
        self.profile(secrets='TOK = "op://developer/item/password"')
        done = self.kgate("--", "true", env={"FAKE_OP_FAIL": "1"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertEqual(self.cache_files(), [])
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(len(self.op_reads()), 3, "the failed read, then the secret and the pull credential")

    @pruned
    def test_cache_dir_is_0700_and_entries_are_0600(self):
        self.profile(secrets='TOK = "op://developer/item/password"')
        self.assertEqual(self.kgate("--", "true").returncode, 0)
        self.assertEqual(stat.S_IMODE((self.cache / "kgate").stat().st_mode), 0o700)
        self.assertEqual(len(self.cache_files()), 2)
        for f in self.cache_files():
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600, f.name)
        self.assertEqual([p.name for p in (self.cache / "kgate").iterdir() if p.name.startswith(".tmp-")], [], "no temp file is left behind")

    @pruned
    def test_a_warm_cache_needs_no_token_and_a_cold_one_still_refuses(self):
        self.profile(secrets='TOK = "op://developer/item/password"')
        self.assertEqual(self.kgate("--", "true", env={"OP_SERVICE_ACCOUNT_TOKEN": ""}).returncode, 69)
        self.assertEqual(self.kgate("--", "true").returncode, 0)
        done = self.kgate("--", "true", env={"OP_SERVICE_ACCOUNT_TOKEN": ""})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(len(self.op_reads()), 2, "no op run for the third job")

    @pruned
    def test_a_cache_that_cannot_be_written_still_returns_the_secret_and_says_so(self):
        env = {"PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "FAKE": str(self.fake), "HOME": str(self.home),
               "OP_SERVICE_ACCOUNT_TOKEN": FAKE_TOKEN, "FAKE_TOKEN": FAKE_TOKEN}
        with mock.patch.dict(os.environ, env), mock.patch.object(K.tempfile, "mkstemp", side_effect=OSError("disk full")), \
                mock.patch("sys.stderr", new=io.StringIO()) as err:
            self.assertEqual(K.op_read("op://developer/item/password"), b"value-of-password")
        self.assertIn("kgate: secret cache not written (disk full)", err.getvalue())
        self.assertEqual(self.cache_files(), [])

    @pruned
    def test_the_cache_dir_falls_back_to_dot_cache_under_home(self):
        done = self.kgate("--", "true", env={"XDG_CACHE_HOME": ""})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertTrue((self.home / ".cache" / "kgate").is_dir())

    def test_reads_of_one_reference_started_together_make_one_op_call(self):
        env = {"PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "FAKE": str(self.fake), "FAKE_OP_SLEEP": "1", "HOME": str(self.home),
               "OP_SERVICE_ACCOUNT_TOKEN": FAKE_TOKEN, "FAKE_TOKEN": FAKE_TOKEN}
        got = []
        with mock.patch.dict(os.environ, env):
            threads = [threading.Thread(target=lambda: got.append(K.op_read("op://developer/item/password"))) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)
        self.assertEqual(got, [b"value-of-password"] * 4)
        self.assertEqual(self.op_reads(), ["read op://developer/item/password"])

    @pruned
    def test_an_unusable_cache_dir_does_not_fail_the_job(self):
        self.cache.write_text("a file where the cache dir should go\n")
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(len(self.op_reads()), 1, "read with op as before (the pull credential)")
        self.assertIn("kgate: secret cache unusable at", done.stdout)

    @pruned
    def test_a_job_with_no_profile_file_or_an_old_prefer_nodes_key_is_sent_with_the_label_rule(self):
        self.profile(extra="prefer_nodes = false")
        self.assertEqual(self.kgate("--", "true").returncode, 0)
        (self.repo / "kgate.toml").unlink()
        done = self.kgate("--image", "docker.io/library/alpine@sha256:" + "ef" * 32, "--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        pods = [c["manifest"]["items"][-1]["spec"] for c in self.calls() if "manifest" in c]
        self.assertEqual(len(pods), 2)
        for spec in pods:
            (term,) = spec["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
            self.assertIn({"key": K.NODE_LABEL, "operator": "In", "values": ["yes", "last"]}, term["matchExpressions"])

    @pruned
    def test_the_pod_is_sent_the_limits(self):
        self.assertEqual(self.kgate("--cpu", "3", "--mem", "2Gi", "--", "true").returncode, 0)
        manifest = next(c["manifest"] for c in self.calls() if "manifest" in c)
        c = manifest["items"][-1]["spec"]["containers"][0]
        self.assertEqual(c["resources"]["limits"], {"memory": self.on_top("2Gi", "2Gi"), "ephemeral-storage": "12Gi", "cpu": "4"})   # the profile's memory, the default /dev/shm and the space for the job's files
        self.assertEqual(c["resources"]["requests"], {"cpu": "2", "memory": self.booked("2Gi"), "ephemeral-storage": "1Gi"})   # half of 3, rounded up

    def on_top(self, size, limit):
        """`size` plus what the pod adds on top of the profile's memory: the default /dev/shm and the space for the job's files. `limit` (the memory limit) makes no difference."""
        return K.plus_mem(size, K.plus_mem(K.standard_files(4), K.DEFAULT_SHM))

    def booked(self, size):
        """The request: like on_top, with only the booked part of the space for the files."""
        return K.plus_mem(size, K.plus_mem(K.files_booked(K.standard_files(4), None), K.DEFAULT_SHM))

    def pod_resources(self):
        manifest = next(c["manifest"] for c in self.calls() if "manifest" in c)
        return manifest["items"][-1]["spec"]["containers"][0]["resources"]

    @pruned
    def test_request_and_limit_reach_the_pod_and_the_record(self):
        self.profile(memory="256Mi", extra='memory_limit = "512Mi"')
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.pod_resources(), {"requests": {"cpu": "4", "memory": self.booked("256Mi"), "ephemeral-storage": "1Gi"}, "limits": {"memory": self.on_top("512Mi", "512Mi"), "ephemeral-storage": "12Gi", "cpu": "4"}})
        rec = self.records()[-1]
        self.assertEqual((rec["mem"], rec["mem_limit"]), ("256Mi", "512Mi"), "the record keeps the profile's figures; the pod adds the /dev/shm and the space for the job's files")
        self.assertIn("%s memory request, %s limit" % (self.booked("256Mi"), self.on_top("512Mi", "512Mi")), done.stdout)

    @pruned
    def test_without_memory_limit_the_limit_is_the_request(self):
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.pod_resources(), {"requests": {"cpu": "4", "memory": self.booked("1Gi"), "ephemeral-storage": "1Gi"}, "limits": {"memory": self.on_top("1Gi", "1Gi"), "ephemeral-storage": "12Gi", "cpu": "4"}})
        rec = self.records()[-1]
        self.assertEqual((rec["mem"], rec["mem_limit"]), ("1Gi", "1Gi"))
        self.assertIn("%s memory request, %s limit, priority class kgate\n" % (self.booked("1Gi"), self.on_top("1Gi", "1Gi")), done.stdout)

    @pruned
    def test_limit_below_request_is_refused_before_anything_is_created(self):
        marker = self.tmp / "cmd-ran"
        self.profile(memory="1Gi", extra='memory_limit = "512Mi"')
        done = self.kgate("--", "sh", "-c", "touch %s" % marker)
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("memory_limit must be at least memory", done.stdout)
        self.assertFalse(marker.exists())
        self.assertFalse(any("manifest" in c for c in self.calls()))
        self.assertEqual((self.records()[-1]["exit"], self.records()[-1]["ran"]), (69, False))

    def test_memory_limit_that_is_not_a_size_is_refused(self):
        self.profile(extra='memory_limit = "2G"')
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("memory_limit must look like 4Gi or 512Mi", done.stdout)
        self.assertFalse(any("manifest" in c for c in self.calls()))

    @pruned
    def test_mem_sets_the_request_and_the_profile_limit_stays(self):
        self.profile(memory="1Gi", extra='memory_limit = "2Gi"')
        self.assertEqual(self.kgate("--mem", "512Mi", "--", "true").returncode, 0)
        self.assertEqual(self.pod_resources(), {"requests": {"cpu": "4", "memory": self.booked("512Mi"), "ephemeral-storage": "1Gi"}, "limits": {"memory": self.on_top("2Gi", "2Gi"), "ephemeral-storage": "12Gi", "cpu": "4"}})

    @pruned
    def test_mem_above_the_profile_limit_is_refused(self):
        self.profile(memory="1Gi", extra='memory_limit = "2Gi"')
        done = self.kgate("--mem", "4Gi", "--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("memory_limit must be at least memory", done.stdout)
        self.assertFalse(any("manifest" in c for c in self.calls()))

    @pruned
    def test_mem_limit_flag_sets_the_limit(self):
        self.assertEqual(self.kgate("--mem-limit", "3Gi", "--", "true").returncode, 0)
        self.assertEqual(self.pod_resources(), {"requests": {"cpu": "4", "memory": self.booked("1Gi"), "ephemeral-storage": "1Gi"}, "limits": {"memory": self.on_top("3Gi", "3Gi"), "ephemeral-storage": "12Gi", "cpu": "4"}})

    # -- a homelab pod's CPU request is a whole number of 4-cpu slots (the nodes are split into slots that kgate pods and the pinned CI runners share)

    def sent_cpu(self):
        res = self.pod_resources()
        env = {e["name"]: e.get("value") for e in next(c["manifest"] for c in self.calls() if "manifest" in c)["items"][-1]["spec"]["containers"][0]["env"]}
        return res["requests"]["cpu"], (env["CARGO_BUILD_JOBS"], env["RAYON_NUM_THREADS"], env["MAKEFLAGS"])

    @pruned
    def test_a_request_below_a_slot_is_raised_to_four_and_the_build_parallelism_follows(self):
        for asked in (1, 2, 3):
            (self.fake / "calls.jsonl").unlink(missing_ok=True)
            self.profile(cpu=asked)
            done = self.kgate("--", "true")
            self.assertEqual(done.returncode, 0, done.stdout)
            self.assertEqual(self.sent_cpu(), ("4", ("4", "4", "-j4")), "asked %d" % asked)
            self.assertEqual(self.records()[-1]["cpu"], 4)
            self.assertEqual(done.stdout.count("cpu request raised from"), 1)
            self.assertIn("kgate: cpu request raised from %d to 4: a homelab pod takes whole 4-cpu slots\n" % asked, done.stdout)
            self.assertIn(" 4 cpu, ", done.stdout)   # the pod line says what the pod asks for

    @pruned
    def test_a_request_of_exactly_a_slot_is_unchanged_and_says_nothing(self):
        self.profile(cpu=4)
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.sent_cpu(), ("4", ("4", "4", "-j4")))
        self.assertNotIn("raised", done.stdout)

    @pruned
    def test_a_request_above_a_slot_is_rounded_up_to_whole_slots(self):
        for asked, got in ((5, 8), (6, 8), (8, 8), (12, 12)):
            (self.fake / "calls.jsonl").unlink(missing_ok=True)
            self.profile(cpu=asked)
            done = self.kgate("--", "true")
            self.assertEqual(done.returncode, 0, done.stdout)
            self.assertEqual(self.sent_cpu(), (str(got), (str(got), str(got), "-j%d" % got)), "asked %d" % asked)
            self.assertEqual(self.records()[-1]["cpu"], got)
            self.assertEqual("raised" in done.stdout, got != asked, "asked %d" % asked)

    @pruned
    def test_a_profile_cpu_is_raised_the_same_way_as_the_flag(self):
        self.profile(extra="")   # cpu = 2 in the test profile
        self.assertEqual(self.kgate("--", "true").returncode, 0)
        self.assertEqual(self.sent_cpu()[0], "4")
        (self.fake / "calls.jsonl").unlink()
        self.assertEqual(self.kgate("--cpu", "2", "--", "true").returncode, 0)
        self.assertEqual((self.sent_cpu()[0], self.pod_resources()["limits"]["cpu"]), ("1", "4"), "half is booked, and the flag's number is raised to the same 4, which is now what the job may use")

    @pruned
    def test_a_cpu_limit_of_a_whole_slot_is_kept_and_the_request_is_not_raised_to_it(self):
        self.profile(extra="cpu_limit = 4")
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        res = self.pod_resources()
        self.assertEqual((res["requests"]["cpu"], res["limits"]["cpu"]), ("2", "4"))

    def test_the_slot_total_counts_service_containers_and_the_job_container_takes_the_rise(self):
        self.assertEqual(K.SLOT_CPU, 4)
        for job, services, want in ((1, 0, 4), (4, 0, 4), (6, 0, 8), (12, 0, 12), (1, 2, 2), (2, 2, 2), (3, 2, 6), (4, 2, 6), (1, 5, 3)):
            self.assertEqual(K.slot_cpu(job, services), want, (job, services))
            self.assertEqual((want + services) % K.SLOT_CPU, 0, (job, services))

    @pruned
    def test_mem_limit_flag_below_the_request_is_refused(self):
        done = self.kgate("--mem-limit", "512Mi", "--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("memory_limit must be at least memory", done.stdout)
        self.assertFalse(any("manifest" in c for c in self.calls()))

    # --- kgate nodes

    def test_nodes_lists_the_schedulable_nodes_minus_the_excluded_ones(self):
        done = self.kgate("nodes", env={"FAKE_NODES": "ubuntu-server-k8s-agent-1 ubuntu-server-k8s-agent-2 ubuntu-server-k8s-agent-3 cartwmic-g14-wsl "
                                                       "mac-mini-worker ubuntu-server-k8s-agent-4 ubuntu-server-k8s-master-1"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(done.stdout.split(), ["ubuntu-server-k8s-agent-1", "ubuntu-server-k8s-agent-2"])
        self.assertIn(["get", "nodes", "-o", "json"], [c.get("kubectl") for c in self.calls()])

    def test_nodes_leaves_out_a_node_a_kgate_pod_cannot_land_on(self):
        # omarchy is listed but is arm64 and carries homelab.cartwmic.com/omarchy NoSchedule: no kgate pod can run there (2026-12-10)
        done = self.kgate("nodes", env={"FAKE_NODES": "ubuntu-server-k8s-agent-1 omarchy ubuntu-server-k8s-agent-2 tainted-amd64",
                                        "FAKE_LABELS": FAKE_NODE_LABELS + " omarchy=yes tainted-amd64=yes",
                                        "FAKE_NODES_ARM": "omarchy", "FAKE_NODES_TAINTED": "omarchy tainted-amd64"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(done.stdout.split(), ["ubuntu-server-k8s-agent-1", "ubuntu-server-k8s-agent-2"])

    def test_nodes_with_no_node_a_pod_can_take_is_69(self):
        done = self.kgate("nodes", env={"FAKE_NODES": "omarchy", "FAKE_NODES_ARM": "omarchy"})
        self.assertEqual(done.returncode, 69, done.stdout)

    def test_nodes_all_lists_every_machine_with_its_label_and_the_one_reason_it_takes_no_ordinary_job(self):
        names = "a-yes b-last c-pinned d-none e-odd f-arm g-tainted h-cordoned i-down"
        env = {"FAKE_NODES": names, "FAKE_LABELS": "a-yes=yes b-last=last c-pinned=pinned e-odd=true f-arm=yes g-tainted=yes h-cordoned=yes i-down=yes",
               "FAKE_NODES_ARM": "f-arm", "FAKE_NODES_TAINTED": "g-tainted", "FAKE_NODES_CORDONED": "h-cordoned", "FAKE_NODES_DOWN": "i-down"}
        done = self.kgate("nodes", "--all", env=env)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual([line.split(None, 2) for line in done.stdout.splitlines()], [
            ["a-yes", "yes", "takes jobs"], ["b-last", "last", "takes jobs when the others are full"], ["c-pinned", "pinned", "takes only a job that names it with --node"],
            ["d-none", "-", "no label"], ["e-odd", "true", "the label is not yes, last or pinned"], ["f-arm", "yes", "not amd64 (arm64)"],
            ["g-tainted", "yes", "taint homelab.cartwmic.com/omarchy"], ["h-cordoned", "yes", "cordoned"], ["i-down", "yes", "not ready"]])
        self.assertEqual(self.kgate("nodes", env=env).stdout.split(), ["a-yes"])

    def test_nodes_that_cannot_be_read_is_69(self):
        done = self.kgate("nodes", env={"FAKE_NODES_FAIL": "1"})
        self.assertEqual(done.returncode, 69, done.stdout)

    def test_nodes_takes_no_arguments(self):
        done = self.kgate("nodes", "extra")
        self.assertEqual(done.returncode, 64, done.stdout)

    # --- kgate cancel

    def active(self):
        return self.state / "kgate" / "active"

    def add_entry(self, job_id, run_id, pid, tamper_start=False, node="fake-node", cluster=None, pidns=True):
        """A registry entry for the process `pid`, as the running client would have written it. `pidns`: this test's pid namespace, or False for an entry with no such key (an older client), or the namespace's name."""
        start, command = K.proc_identity(pid)
        self.active().mkdir(parents=True, exist_ok=True)
        entry = {"id": job_id, "job": run_id, "pid": pid, "start": "other" if tamper_start else start, "proc_cmd": command,
                 "cwd": str(self.repo), "argv": ["kgate", "--", "sleep"], "cmd": "sleep infinity", "node": node}
        if cluster:
            entry["cluster"] = cluster
        if pidns is not False:
            entry["pidns"] = (os.readlink("/proc/self/ns/pid") if os.path.exists("/proc/self/ns/pid") else None) if pidns is True else pidns
        (self.active() / (job_id + ".json")).write_text(json.dumps(entry))

    def dead_entry(self, job_id, run_id, **kw):
        """An entry whose client was killed -9: the pid is gone."""
        corpse = live_client(self)
        self.add_entry(job_id, run_id, corpse.pid, **kw)
        corpse.kill()
        corpse.wait()

    def fake_client(self, job_id, run_id, mode="term"):
        """A live stand-in for a kgate client that I start, in a process group of its own (so a wrong group signal cannot reach the
        test run): on SIGTERM it writes its end line like the real one."""
        script = self.tmp / "fakeclient.py"
        script.write_text(FAKE_CLIENT)
        (self.state / "kgate").mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen([sys.executable, str(script), str(self.state / "kgate"), job_id, run_id, mode], stdout=subprocess.PIPE, text=True,
                                preexec_fn=lambda: os.setpgid(0, 0))
        def reap():
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdout.close()
        self.addCleanup(reap)
        self.assertEqual(proc.stdout.readline().strip(), "ready")
        self.add_entry(job_id, run_id, proc.pid)
        return proc

    def deletes(self):
        return [c["kubectl"] for c in self.calls() if c.get("kubectl", [""])[0] == "delete"]

    @pruned
    def test_cancel_by_kgate_id_signals_that_one_pid_and_no_other(self):
        a = self.fake_client("kgate-1700000001-111", "20261107T000000Z-aaaaaa")
        b = self.fake_client("kgate-1700000002-222", "20261107T000000Z-bbbbbb")
        done = self.kgate("cancel", "kgate-1700000001-111")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(a.wait(timeout=10), 143)
        self.assertIsNone(b.poll())                                        # the other job's client is untouched
        self.assertTrue((self.active() / "kgate-1700000002-222.json").exists())
        end = [r for r in self.records() if r["id"] == "kgate-1700000001-111"]
        self.assertEqual([r["reason"] for r in end], ["cancelled by kgate cancel"])   # the marker was there when SIGTERM came
        self.assertIn("kgate-1700000001-111 ended: exit 143 (cancelled by kgate cancel)", done.stdout)
        self.assertEqual(self.calls(), [])                                 # a live client cleans up itself; cancel touched no cluster

    @pruned
    def test_cancel_by_run_and_wake_id(self):
        a = self.fake_client("kgate-1700000001-111", "20261107T000000Z-aaaaaa")
        b = self.fake_client("kgate-1700000002-222", "20261107T000000Z-bbbbbb")
        done = self.kgate("cancel", "20261107T000000Z-bbbbbb")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(b.wait(timeout=10), 143)
        self.assertIsNone(a.poll())

    @pruned
    def test_cancel_does_not_signal_the_process_group(self):
        a = self.fake_client("kgate-1700000001-111", "20261107T000000Z-aaaaaa")
        bystander = live_client(self, preexec_fn=lambda: os.setpgid(0, a.pid))  # same group as a
        self.assertEqual(os.getpgid(bystander.pid), os.getpgid(a.pid))
        done = self.kgate("cancel", "kgate-1700000001-111")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(a.wait(timeout=10), 143)
        self.assertIsNone(bystander.poll())

    @pruned
    def test_cancel_matches_the_whole_id_only(self):
        a = self.fake_client("kgate-1700000001-111", "20261107T000000Z-aaaaaa")
        for prefix in ("kgate-1700000001", "kgate-17", "kgate", "20261107T000000Z", "20261107T000000Z-aaaaa", "*", ""):
            done = self.kgate("cancel", prefix)
            self.assertEqual(done.returncode, 64, (prefix, done.stdout))
        self.assertIsNone(a.poll())
        self.assertEqual(self.records(), [])

    @pruned
    def test_two_matches_refuse_and_signal_nothing(self):
        a = self.fake_client("kgate-1700000001-111", "20261107T000000Z-same00")
        b = self.fake_client("kgate-1700000002-222", "20261107T000000Z-same00")
        done = self.kgate("cancel", "20261107T000000Z-same00")
        self.assertEqual(done.returncode, 64, done.stdout)
        self.assertIn("2 running jobs have the id", done.stdout)
        self.assertEqual((a.poll(), b.poll()), (None, None))
        self.assertEqual(self.records(), [])

    @pruned
    def test_no_match_refuses(self):
        a = self.fake_client("kgate-1700000001-111", "20261107T000000Z-aaaaaa")
        done = self.kgate("cancel", "kgate-1700000009-999")
        self.assertEqual(done.returncode, 64, done.stdout)
        self.assertIn("nothing was signalled", done.stdout)
        self.assertIsNone(a.poll())

    @pruned
    def test_a_dead_pid_is_not_signalled_and_goes_the_orphan_way(self):
        self.dead_entry("kgate-1700000003-333", "20261107T000000Z-cccccc")
        done = self.kgate("cancel", "20261107T000000Z-cccccc")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.deletes(), [["delete", "pod/kgate-1700000003-333", "secret/kgate-1700000003-333-env", "secret/kgate-1700000003-333-pull",
                                           "--ignore-not-found", "--grace-period=0", "--wait=true"]])   # exactly these three, nothing else
        rec = self.records()[-1]
        self.assertEqual((rec["id"], rec["job"], rec["exit"], rec["cleanup"], rec["cancelled"]),
                         ("kgate-1700000003-333", "20261107T000000Z-cccccc", 143, True, True))
        self.assertEqual(rec["reason"], "cancelled by kgate cancel (client already gone)")
        self.assertFalse((self.active() / "kgate-1700000003-333.json").exists())

    @pruned
    def test_a_recycled_pid_is_not_signalled(self):
        stranger = live_client(self)                 # alive, but not the process the entry was written for
        self.add_entry("kgate-1700000004-444", "20261107T000000Z-dddddd", stranger.pid, tamper_start=True)
        done = self.kgate("cancel", "kgate-1700000004-444")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIsNone(stranger.poll())
        self.assertEqual(len(self.deletes()), 1)
        self.assertEqual(self.records()[-1]["reason"], "cancelled by kgate cancel (client already gone)")

    @pruned
    def test_orphan_stops_when_the_pod_is_not_a_kgate_pod(self):
        self.dead_entry("kgate-1700000003-333", "20261107T000000Z-cccccc")
        done = self.kgate("cancel", "kgate-1700000003-333", env={"FAKE_LABEL": "something-else"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertEqual(self.deletes(), [])
        self.assertTrue((self.active() / "kgate-1700000003-333.json").exists())    # still there to retry

    @pruned
    def test_orphan_with_an_unreachable_cluster_keeps_the_entry(self):
        self.dead_entry("kgate-1700000003-333", "20261107T000000Z-cccccc")
        done = self.kgate("cancel", "kgate-1700000003-333", host="cartwmic@unreachable")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("cluster unreachable", done.stdout)
        self.assertTrue((self.active() / "kgate-1700000003-333.json").exists())
        self.assertEqual(self.records(), [])

    @pruned
    def test_an_entry_whose_job_already_ended_only_loses_its_entry(self):
        self.dead_entry("kgate-1700000003-333", "20261107T000000Z-cccccc")
        (self.state / "kgate" / "log.jsonl").write_text(json.dumps({"id": "kgate-1700000003-333", "job": None, "exit": 0, "reason": None}) + "\n")
        done = self.kgate("cancel", "kgate-1700000003-333")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("ended: exit 0", done.stdout)
        self.assertEqual((self.calls(), len(self.records())), ([], 1))
        self.assertFalse((self.active() / "kgate-1700000003-333.json").exists())

    # --- a job that starts ends the jobs whose client is gone (dotfiles#479)

    def reaped(self, job_id):
        return [r for r in self.records() if r["id"] == job_id]

    @pruned
    def test_a_starting_job_ends_the_job_whose_client_is_gone_before_it_creates_its_own_pod(self):
        live = self.fake_client("kgate-1700000001-111", "20261107T000000Z-aaaaaa")
        self.dead_entry("kgate-1700000003-333", "20261107T000000Z-cccccc", node="agent-2")
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        mine = self.records()[-1]
        self.assertEqual(len(self.reaped("kgate-1700000003-333")), 1, "the gone client's job has an end line")
        gone, = self.reaped("kgate-1700000003-333")
        self.assertEqual((gone["exit"], gone["cleanup"], gone["cancelled"], gone["reaped_by"], gone["job"]), (143, True, True, mine["id"], "20261107T000000Z-cccccc"))
        self.assertRegex(gone["reason"], r"^ended by kgate: its client \(pid \d+\) is gone$")
        self.assertIn(["delete", "pod/kgate-1700000003-333", "secret/kgate-1700000003-333-env", "secret/kgate-1700000003-333-pull",
                       "--ignore-not-found", "--grace-period=0", "--wait=true"], self.deletes())
        kinds = [("delete", c["kubectl"][1]) if c["kubectl"][0] == "delete" else ("create",) for c in self.calls() if "kubectl" in c and c["kubectl"][0] in ("delete", "create")]
        self.assertIn(("delete", "pod/kgate-1700000003-333"), kinds, "the gone client's pod was deleted")
        self.assertLess(kinds.index(("delete", "pod/kgate-1700000003-333")), kinds.index(("create",)), "ended before this job's own pod is created")
        self.assertIn("ended kgate-1700000003-333: its client (pid ", done.stdout)
        self.assertFalse((self.active() / "kgate-1700000003-333.json").exists())
        self.assertEqual(list(self.active().glob("*.reap")), [])
        self.assertIsNone(live.poll())                                                      # the live client is not touched
        self.assertTrue((self.active() / "kgate-1700000001-111.json").exists())
        self.assertEqual(self.reaped("kgate-1700000001-111"), [])
        self.assertNotIn("pod/kgate-1700000001-111", [x for d in self.deletes() for x in d])

    def test_the_end_line_makes_kgate_cancel_report_the_reaped_job(self):
        self.dead_entry("kgate-1700000003-333", "20261107T000000Z-cccccc")
        self.assertEqual(self.kgate("--", "true").returncode, 0)
        (self.active()).mkdir(exist_ok=True)
        self.dead_entry("kgate-1700000003-333", "20261107T000000Z-cccccc")      # the same id back in the registry: its end line is already there
        before = self.deletes()
        done = self.kgate("cancel", "kgate-1700000003-333")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("ended: exit 143 (ended by kgate: its client", done.stdout)
        self.assertEqual(self.deletes(), before)

    @pruned
    def test_an_entry_that_already_has_an_end_line_only_loses_its_entry(self):
        self.dead_entry("kgate-1700000003-333", "20261107T000000Z-cccccc")
        (self.state / "kgate" / "log.jsonl").write_text(json.dumps({"id": "kgate-1700000003-333", "job": None, "exit": 0, "reason": None}) + "\n")
        self.assertEqual(self.kgate("--", "true").returncode, 0)
        self.assertFalse((self.active() / "kgate-1700000003-333.json").exists())
        self.assertEqual(len(self.reaped("kgate-1700000003-333")), 1)                       # no second end line
        self.assertNotIn("pod/kgate-1700000003-333", [x for d in self.deletes() for x in d])

    @pruned
    def test_a_delete_that_is_not_confirmed_leaves_the_entry_and_does_not_fail_the_new_job(self):
        self.dead_entry("kgate-1700000003-333", "20261107T000000Z-cccccc")
        done = self.kgate("--", "true", env={"FAKE_DELETE_FAIL": "1"})        # the first pod delete (the reap's) times out; the job's own cleanup is the second
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("could not end kgate-1700000003-333", done.stdout)
        self.assertIn("left for the next kgate job", done.stdout)
        self.assertEqual(self.reaped("kgate-1700000003-333"), [])
        self.assertTrue((self.active() / "kgate-1700000003-333.json").exists())
        self.assertEqual(self.kgate("--", "true").returncode, 0)               # the next one finishes it
        self.assertEqual(len(self.reaped("kgate-1700000003-333")), 1)
        self.assertFalse((self.active() / "kgate-1700000003-333.json").exists())

    @pruned
    def test_a_delete_that_hangs_is_cut_off_and_does_not_fail_the_new_job(self):
        self.dead_entry("kgate-1700000003-333", "20261107T000000Z-cccccc")
        command = stub_launcher(self.tmp, "short_launch.py", "import importlib.machinery, importlib.util, sys\n"
                                "loader = importlib.machinery.SourceFileLoader('kg', sys.argv[1])\n"
                                "K = importlib.util.module_from_spec(importlib.util.spec_from_loader('kg', loader))\n"
                                "loader.exec_module(K)\n"
                                "K.CLEANUP_ATTEMPT_S = 1\n"
                                "sys.exit(K.main(sys.argv[2:]))\n")
        self.launcher = lambda: command
        done = self.kgate("--", "true", env={"FAKE_DELETE_HANG": "1"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("could not end kgate-1700000003-333", done.stdout)
        self.assertTrue((self.active() / "kgate-1700000003-333.json").exists())

    @pruned
    def test_a_pod_that_is_not_kgates_is_not_deleted_and_the_new_job_runs(self):
        self.dead_entry("kgate-1700000003-333", "20261107T000000Z-cccccc")
        done = self.kgate("--", "true", env={"FAKE_LABEL": "something-else"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("is not a kgate pod; nothing deleted", done.stdout)
        self.assertEqual(self.reaped("kgate-1700000003-333"), [])
        self.assertTrue((self.active() / "kgate-1700000003-333.json").exists())

    @pruned
    def test_entries_it_cannot_judge_are_left_alone(self):
        self.dead_entry("kgate-1700000001-111", "20261107T000000Z-aaaaaa", cluster="example")       # another cluster
        self.dead_entry("kgate-1700000002-222", "20261107T000000Z-bbbbbb", pidns="pid:[4026539999]")  # another pid namespace: a live client looks gone there
        self.dead_entry("kgate-1700000003-333", "20261107T000000Z-cccccc", pidns=False)               # written by a client that did not record one
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual([r["id"] for r in self.records()][:-1], [])
        self.assertEqual(sorted(p.name for p in self.active().glob("*.json")), ["kgate-1700000001-111.json", "kgate-1700000002-222.json", "kgate-1700000003-333.json"])
        self.assertEqual([d for d in self.deletes() if d[1].startswith("pod/") and d[1] != "pod/" + self.records()[-1]["id"]], [])

    @pruned
    def test_clients_starting_while_another_holds_the_job_do_not_end_it_and_leave_no_lock_file(self):
        self.dead_entry("kgate-1700000003-333", "20261107T000000Z-cccccc")
        import fcntl
        fd = os.open(self.active() / "kgate-1700000003-333.json", os.O_RDONLY)      # another client is ending this job
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        for _ in range(2):                                                          # two more clients start while it is held
            self.assertEqual(self.kgate("--", "true").returncode, 0)
        self.assertEqual(self.reaped("kgate-1700000003-333"), [], "neither client ended a job another one holds")
        self.assertTrue((self.active() / "kgate-1700000003-333.json").exists())
        self.assertEqual([p.name for p in self.active().iterdir()], ["kgate-1700000003-333.json"], "no lock file is left behind")
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual(self.kgate("--", "true").returncode, 0)                    # once it is free, the next client ends it, once
        self.assertEqual(len(self.reaped("kgate-1700000003-333")), 1)
        self.assertEqual(list(self.active().iterdir()), [])

    @pruned
    def test_the_pod_carries_a_hard_bound_that_fits_the_longest_job_on_record(self):
        self.assertEqual(self.kgate("--", "true").returncode, 0)
        manifest = next(c["manifest"] for c in self.calls() if "manifest" in c)
        bound = manifest["items"][-1]["spec"]["activeDeadlineSeconds"]
        self.assertGreater(bound, 3 * 3600, "the longest legitimate job on record (a 30-run journey repeat) ran 3 h 3 min")
        self.assertLessEqual(bound, 4 * 3600, "past this a job nobody is waiting for must not still hold CPU (it was 8 h)")

    @pruned
    def test_a_client_that_does_not_end_in_time_is_69_and_is_not_forced(self):
        stubborn = self.fake_client("kgate-1700000005-555", "20261107T000000Z-eeeeee", mode="ignore")
        done = self.kgate("cancel", "--wait", "1", "kgate-1700000005-555")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("still running as pid %d" % stubborn.pid, done.stdout)
        self.assertIn("kill -9 %d" % stubborn.pid, done.stdout)
        self.assertIsNone(stubborn.poll())

    def test_retry_ended_legacy_job_without_namespace(self):
        for via in ("cancel", "startup"):
            with self.subTest(via=via):
                name = "kgate-1700000001-11" + str(int(via == "cancel"))
                self.dead_entry(name, None, pidns=False)
                with (self.state / "kgate" / "log.jsonl").open("a") as log:
                    log.write(json.dumps({"id": name, "exit": 143, "cleanup": False}) + "\n")
                done = self.kgate("cancel", name) if via == "cancel" else self.kgate("--", "true")
                self.assertEqual(done.returncode, 0, done.stdout)
                self.assertIn("pod/" + name, [x for d in self.deletes() for x in d])
                self.assertFalse((self.active() / (name + ".json")).exists())
                self.assertEqual(len(self.reaped(name)), 1)

    def test_cancel_preserves_clients_outside_its_view(self):
        for locked in (False, True):
            with self.subTest(locked=locked):
                name = "kgate-1700000001-11" + str(int(locked))
                self.dead_entry(name, None, pidns=True if locked else "foreign")
                entry = self.active() / (name + ".json")
                with (self.state / "kgate" / (name + ".log")).open("w") as log:
                    if locked:
                        fcntl.flock(log, fcntl.LOCK_EX)
                        entry.write_text(json.dumps({**json.loads(entry.read_text()), "locked": True}))
                    listing = self.kgate("cancel", "--list")
                    result = self.kgate("cancel", name)
                    self.assertEqual(listing.returncode, 0, listing.stdout)
                    self.assertIn(name, listing.stdout)
                    self.assertNotIn("client gone", listing.stdout)
                    self.assertEqual(result.returncode, 69, result.stdout)
                    self.assertIn("cannot verify", result.stdout)
                    self.assertTrue(entry.exists())
                    self.assertFalse(self.deletes())

    def test_list_shows_the_running_jobs_and_changes_nothing(self):
        a = self.fake_client("kgate-1700000001-111", "20261107T000000Z-aaaaaa")
        self.dead_entry("kgate-1700000003-333", "20261107T000000Z-cccccc", node="agent-2")
        before = sorted(p.name for p in self.active().iterdir())
        done = self.kgate("cancel", "--list")
        self.assertEqual(done.returncode, 0, done.stdout)
        lines = done.stdout.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[0], r"^kgate-1700000001-111 job=20261107T000000Z-aaaaaa pid=%d node=fake-node age=\S+ cwd=%s cmd=sleep infinity$" % (a.pid, re.escape(str(self.repo))))
        self.assertRegex(lines[1], r"^kgate-1700000003-333 job=20261107T000000Z-cccccc pid=\d+ \(client gone\) node=agent-2 ")
        self.assertEqual(sorted(p.name for p in self.active().iterdir()), before)
        self.assertEqual((self.calls(), self.records(), a.poll()), ([], [], None))
        self.assertIn("no kgate jobs running", self.kgate("cancel", "--list", env={"XDG_STATE_HOME": str(self.tmp / "empty")}).stdout)

    def test_cancel_command_line_errors_are_64(self):
        a = self.fake_client("kgate-1700000001-111", "20261107T000000Z-aaaaaa")
        for args in ((), ("--list", "kgate-1700000001-111"), ("--all",), ("--li",), ("--wait", "x", "kgate-1700000001-111"),
                     ("--wait", "-1", "kgate-1700000001-111"), ("one", "two")):
            done = self.kgate("cancel", *args)
            self.assertEqual(done.returncode, 64, (args, done.stdout))
            self.assertIn("kgate cancel", done.stdout)
        self.assertIsNone(a.poll())

    @pruned
    def test_usage_and_help_name_cancel_and_the_job_command_line_still_works(self):
        self.assertIn("kgate cancel", self.kgate("--help").stdout)
        done = self.kgate("--wait", "5")
        self.assertEqual(done.returncode, 64)
        self.assertIn("kgate cancel --list", done.stdout)
        self.assertEqual(self.kgate("--", "true").returncode, 0)

    @pruned
    def test_the_active_entry_exists_while_the_job_runs_and_is_gone_after(self):
        proc = self.start_job("echo up; sleep infinity")
        entries = list(self.active().glob("*.json"))
        self.assertEqual(len(entries), 1)
        e = json.loads(entries[0].read_text())
        self.assertEqual((e["pid"], e["job"], e["node"], e["id"]), (proc.pid, "20261104T000000Z-abcdef", "fake-node", entries[0].stem))
        self.assertEqual(e["thread"], "thread:test-1")   # stop_running_jobs.py matches a running job to its thread by this
        proc.terminate()
        proc.stdout.read()
        self.assertEqual(proc.wait(timeout=30), 143)
        self.assertEqual(list(self.active().iterdir()), [])

    @pruned
    def test_the_active_entry_is_gone_after_a_normal_finish_and_after_failures(self):
        self.assertEqual(self.kgate("--", "true").returncode, 0)
        self.assertEqual(self.kgate("--", "sh", "-c", "exit 3").returncode, 3)
        self.assertEqual(self.kgate("--", "true", host="cartwmic@unreachable").returncode, 69)
        (self.repo / "kgate.toml").write_bytes(b"\xff\xfe")               # reading the profile now fails in a way kgate did not expect
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("kgate error: UnicodeDecodeError", done.stdout)
        self.assertEqual(len(self.records()), 4)
        self.assertEqual(list(self.active().iterdir()), [])

    def start_job(self, shell_cmd):
        self.second_client = True   # a client in a process of its own: the cancel waits for it in real time
        e = {**os.environ, "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "FAKE": str(self.fake), "XDG_STATE_HOME": str(self.state),
             "KGATE_SSH": "fake", "KGATE_SSH_KEY": "/dev/null", "RUN_AND_WAKE_JOB": "20261104T000000Z-abcdef", "T3CODE_THREAD_ID": "thread:test-1", **self.op_env()}
        proc = subprocess.Popen([sys.executable, str(SCRIPT), "--", "sh", "-c", shell_cmd], cwd=self.repo, env=e,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)  # own group: see fake_client
        def reap():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)   # the client, the fake ssh and the pod side under it: CMD is `sleep infinity`, which would outlive the test
            proc.wait()
            proc.stdout.close()
        self.addCleanup(reap)
        for line in proc.stdout:
            if "]: running" in line:
                return proc
        self.fail("the job never reached running")

    def test_cancel_shared_run_by_parent_id_stops_both_workers(self):
        git(self.repo, "remote", "set-url", "origin", "https://github.com/cartwmic/dotfiles.git")
        (self.repo / "scripts").mkdir()
        (self.repo / "tests/t3-workflows").mkdir(parents=True)
        shutil.copy(ROOT / "scripts/ci-par.py", self.repo / "scripts")
        # The shared render is normally read by Python. This test also launches
        # it by name, so install private executables outside CI's shared memory.
        commands = Path(self.enterContext(tempfile.TemporaryDirectory(
            dir=os.environ.get("RUNNER_TEMP") or self.tmp)))
        for source, name in ((SCRIPT, "kgate"), (ROOT / "dot_local/bin/executable_kgate-split", "kgate-split"),
                             (self.bin / "ssh", "ssh"), (self.bin / "op", "op")):
            target = commands / name
            shutil.copyfile(source, target)
            target.chmod(0o700)
            self.assertTrue(os.access(target, os.X_OK), target)
        run = "20261104T000000Z-abcdef"
        env = {**os.environ, **self.op_env(), "PATH": str(commands) + os.pathsep + os.environ["PATH"],
               "FAKE": str(self.fake), "XDG_STATE_HOME": str(self.state), "KGATE_SSH": "fake",
               "KGATE_SSH_KEY": "/dev/null", "RUN_AND_WAKE_JOB": run, "KGATE_SPLIT_HOST": "127.0.0.1",
               "KGATE_SPLIT_PORTS": "0", "FAKE_NODES": "left right", "FAKE_LARGE": "left right",
               "FAKE_LABELS": "left=yes right=yes", "FAKE_POD": "pulling"}
        self.second_client = True
        proc = subprocess.Popen([str(commands / "kgate"), "--", "python3", "../scripts/ci-par.py",
                                 "t3-workflows/"], cwd=self.repo / "tests", env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            # safety-deadline: the two clients must create their pods before cancellation.
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and proc.poll() is None:
                if sum("manifest" in c for c in self.calls()) == 2:
                    break
                time.sleep(0.05)
            else:
                proc.terminate()
                self.fail(proc.communicate(timeout=15)[0])
            entries = [json.loads(p.read_text()) for p in self.active().glob("*.json")]
            self.assertEqual(len(entries), 3)
            self.assertEqual([e["pid"] for e in entries if e["job"] == run], [proc.pid])
            # A peer can see the counter after creation but before the first write.
            (self.fake / "delete-tries").touch()
            done = self.kgate("cancel", run)
            self.assertEqual(done.returncode, 0, done.stdout)
            out, _ = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 143, out)
            self.assertEqual(list(self.active().iterdir()), [])
            self.assertCountEqual([cmd[1] for cmd in self.deletes() if cmd[1].startswith("pod/")],
                                  ["pod/" + e["id"] for e in entries if e["pid"] != proc.pid])
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.communicate(timeout=15)

    @pruned
    def test_cancel_stops_a_real_client_through_the_whole_path(self):
        job = self.start_job("echo up; sleep infinity")
        other = self.start_job("echo up; sleep infinity")
        mine = [json.loads(p.read_text()) for p in self.active().glob("*.json") if json.loads(p.read_text())["pid"] == job.pid][0]
        done = self.kgate("cancel", mine["id"])
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(job.wait(timeout=30), 143)
        self.assertIsNone(other.poll())                                  # the second real client is still running
        rec = [r for r in self.records() if r["id"] == mine["id"]][0]
        self.assertEqual((rec["exit"], rec["reason"], rec["cancelled"], rec["cleanup"]), (143, "cancelled by kgate cancel", True, True))
        self.assertEqual(rec["job"], "20261104T000000Z-abcdef")
        self.assertIn(["delete", "pod/" + mine["id"], "secret/%s-env" % mine["id"], "secret/%s-pull" % mine["id"],
                       "--ignore-not-found", "--grace-period=0", "--wait=true"], self.deletes())
        self.assertEqual(len(list(self.active().glob("*.json"))), 1)     # only the other job is left
        self.assertFalse((self.active() / (mine["id"] + ".cancel")).exists())
        other.terminate()
        other.stdout.read()
        other.wait(timeout=30)


# ---------------------------------------------------------------- a second cluster, reached through kubectl

KCL_IMAGE = "registry.example/ci/runner:1@sha256:" + "cd" * 32
KCFG = {"name": "example", "path": "/nowhere/example.toml", "kubeconfig": "/nowhere/kubeconfig", "context": "example-ctx", "namespace": "jobs",
        "registries": ["registry.example", "other.example"], "tree_roots": ["Users", "Volumes", "private"], "user": "65532:65532", "deadline_s": 7200,
        "pod_labels": {"example.org/owner": "team-a", "example.org/tier": "build"}, "pod_annotations": {"example.org/evict-ok": "true"}, "cache_claim_default": None}

FAKE_KUBECTL = r'''#!/usr/bin/env python3
import json, os, shutil, sys, time

class _Lazy:   # a module that is imported the first time it is used: most calls need none of these, and each import is start-up CPU in a process the client starts per call
    def __init__(self, name):
        self.name = name
    def __getattr__(self, attr):
        return getattr(__import__(self.name), attr)
re, shlex, subprocess = _Lazy('re'), _Lazy('shlex'), _Lazy('subprocess')
''' + FAKE_DELETE + r'''
fake = os.environ["FAKE"]
argv = sys.argv[1:]
def log(entry):
    with open(os.path.join(fake, "kcalls.jsonl"), "a") as f:
        f.write(json.dumps(entry) + "\n")
log({"argv": argv})
if argv[:2] == ["--kubeconfig", os.path.join(os.environ["HOME"], ".kube", "config")] and argv[2] == "config":
    if os.environ.get("FAKE_NO_CONTEXT"):
        sys.stderr.write("error: context was not found for specified context: example-ctx\n"); sys.exit(1)
    user = {"token": "fake"} if os.environ.get("FAKE_CONFIG_TOKEN") else {"exec": {"command": "kubelogin", "args": ["get-token", "--login", "devicecode", "--tenant-id", "t"]}}
    print(json.dumps({"apiVersion": "v1", "kind": "Config", "current-context": "example-ctx",
        "clusters": [{"name": "example-ctx", "cluster": {"server": "https://cluster.example"}}],
        "contexts": [{"name": "example-ctx", "context": {"cluster": "example-ctx", "user": "u"}}],
        "users": [{"name": "u", "user": user}]}))
    sys.exit(0)
assert argv[:6] == ["--kubeconfig", os.path.join(os.environ["HOME"], ".kube", "example"), "--context", "example-ctx", "-n", "jobs"], argv
a = argv[6:]
scenario = os.environ.get("FAKE_POD", "ready")
if a[:3] == ["auth", "can-i", "create"]:
    mode = os.environ.get("FAKE_CANI", "yes")
    if mode == "yes":
        print("yes"); sys.exit(0)
    if mode == "no":
        print("no"); sys.exit(1)
    sys.stderr.write("error: You must be logged in to the server (Unauthorized)\n"); sys.exit(1)
if a[0] == "delete":
    sys.exit(fake_delete(fake, a[1:]))
if a[:2] == ["get", "pods"]:
    print(json.dumps({"items": []})); sys.exit(0)
# Pods the fake cluster took away (FAKE_LOST): what is left of each one says why. "event": the pod is gone and the namespace events say Evicted (the autoscaler's
# consolidation); "taint": gone, TaintManagerEviction; "status": the pod is left as Failed/Evicted; "disruption": the pod has a DisruptionTarget condition;
# "other": gone, and the only event is an unrelated one; "none": gone, no event; "deadline": left as Failed/DeadlineExceeded.
lostfile = os.path.join(fake, "lost-pods")
lost = dict(l.split() for l in open(lostfile).read().splitlines()) if os.path.exists(lostfile) else {}
if a[:2] == ["get", "pod"] and a[2] in lost:
    kind = lost[a[2]]
    if kind == "status":
        print(json.dumps({"status": {"phase": "Failed", "reason": "Evicted", "message": "The node was low on resource: memory."}})); sys.exit(0)
    if kind == "disruption":
        print(json.dumps({"status": {"phase": "Running", "conditions": [{"type": "DisruptionTarget", "status": "True", "reason": "DeletionByTaintManager", "message": "Taint manager: deleting due to NoExecute taint"}]}})); sys.exit(0)
    if kind in ("running-cancel", "running-evicted"):   # the pod is still there and Running, with only a stray event about it
        print(json.dumps({"status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]}})); sys.exit(0)
    if kind == "deadline":
        print(json.dumps({"status": {"phase": "Failed", "reason": "DeadlineExceeded", "message": "Pod was active on the node longer than the specified deadline"}})); sys.exit(0)
    sys.stderr.write('Error from server (NotFound): pods "%s" not found\n' % a[2]); sys.exit(1)
if a[:2] == ["get", "events"]:
    name = a[a.index("--field-selector") + 1].split("involvedObject.name=")[1]
    event = {"event": ("Evicted", "Evicted pod: Underutilized"), "taint": ("TaintManagerEviction", "Marking for deletion Pod jobs/x"),
             "cancel": ("TaintManagerEviction", "Cancelling deletion of Pod jobs/x"), "running-cancel": ("TaintManagerEviction", "Cancelling deletion of Pod jobs/x"),
             "running-evicted": ("Evicted", "Evicted pod: Underutilized"),
             "other": ("Killing", "Stopping container job")}.get(lost.get(name))
    if event is None and lost.get(name, "").startswith("reason="):   # "reason=X": gone, and the only event has reason X
        event = (lost[name][7:], "Marking for deletion Pod jobs/x" if lost[name][7:] == "TaintManagerEviction" else "a message")
    if os.environ.get("FAKE_EVENTS_FAIL"):   # the events read is refused
        sys.stderr.write('Error from server (Forbidden): events is forbidden: User "x" cannot list resource "events"\n'); sys.exit(1)
    print(json.dumps({"items": [{"reason": event[0], "message": event[1]}] if event else []})); sys.exit(0)
if a[:2] == ["create", "-f"]:
    fake_create_hang(fake)
    creates = os.path.join(fake, "creates")
    n = int(open(creates).read()) + 1 if os.path.exists(creates) else 1
    open(creates, "w").write(str(n))
    if os.environ.get("FAKE_QUOTA_ON_CREATE") == str(n) and not os.path.exists(os.path.join(fake, "quota-once")):   # refuse that one create, once
        open(os.path.join(fake, "quota-once"), "w").write("x")
        sys.stderr.write('Error from server (Forbidden): error when creating "STDIN": pods "x" is forbidden: exceeded quota: jobs, requested: requests.cpu=2, used: requests.cpu=8, limited: requests.cpu=8\n'); sys.exit(1)
    quota = os.environ.get("FAKE_QUOTA", "")   # "N": refuse the first N creates; "always": refuse every create. The used CPU changes after the first.
    if quota.startswith("long:") and n <= int(quota[5:]):   # four resources exceeded, a message over 300 characters, every request under its limited value
        names = ["limits.cpu", "limits.memory", "requests.cpu", "requests.ephemeral-storage"]
        side = lambda vals: ",".join("%s=%s" % (k, v) for k, v in zip(names, vals))
        sys.stderr.write('Error from server (Forbidden): error when creating "STDIN": pods "kgate-1794437863-45437" is forbidden: exceeded quota: jobs-quota-qqqq, requested: %s, used: %s, limited: %s\n'
                         % (side(["8", "10Gi", "2", "8Gi"]), side(["96", "160Gi", "24", "100Gi"]), side(["96", "160Gi", "24", "100Gi"]))); sys.exit(1)
    if quota and not quota.startswith("long:") and quota != "impossible" and (not os.path.exists(os.path.join(fake, "lifted")) if quota == "always" else n <= int(quota)):   # "always" ends when <fake>/lifted exists
        sys.stderr.write('Error from server (Forbidden): error when creating "STDIN": pods "x" is forbidden: exceeded quota: %s, requested: requests.cpu=2, used: requests.cpu=%d, limited: requests.cpu=8\n' % (os.environ.get("FAKE_QUOTA_NAME", "jobs"), 8 if n == 1 else 6)); sys.exit(1)
    if quota == "impossible":   # asks for more than the namespace's own limit: waiting cannot help
        sys.stderr.write('Error from server (Forbidden): error when creating "STDIN": pods "x" is forbidden: exceeded quota: jobs, requested: limits.cpu=16,requests.cpu=2, used: limits.cpu=0,requests.cpu=0, limited: limits.cpu=8,requests.cpu=8\n'); sys.exit(1)
    if os.environ.get("FAKE_CREATE_ECHO_PW"):   # a refusal that echoes the pod spec's SA password back, as an API error might
        pw = next(e["value"] for i in json.load(sys.stdin)["items"] for c in i["spec"].get("initContainers", []) for e in c["env"] if e["name"] == "MSSQL_SA_PASSWORD")
        open(os.path.join(fake, "echoed_pw"), "w").write(pw)
        sys.stderr.write("Error from server (Invalid): pod spec rejected: env MSSQL_SA_PASSWORD=%s\n" % pw); sys.exit(1)
    if os.environ.get("FAKE_CREATE_ERROR"):
        text = os.environ["FAKE_CREATE_ERROR"]
        sys.stderr.write((text if text != "1" else "Error from server (Forbidden): pods is forbidden: violates PodSecurity") + "\n"); sys.exit(1)
    active = os.path.join(os.environ["XDG_STATE_HOME"], "kgate", "active")
    entries = [json.load(open(os.path.join(active, n))) for n in sorted(os.listdir(active))] if os.path.isdir(active) else []
    manifest = json.load(sys.stdin)
    json.dump(manifest, open(os.path.join(fake, "last_manifest.json"), "w"))
    log({"manifest": manifest, "registry": entries}); sys.exit(0)
if a[:2] == ["get", "pod"] and any(x.startswith("jsonpath=") for x in a):
    print(os.environ.get("FAKE_LABEL", "kgate"), end=""); sys.exit(0)
if a[:2] == ["get", "pod"] and os.environ.get("FAKE_GET_FAIL"):   # the API server times out on every read of the pod
    sys.stderr.write("Error from server: etcdserver: request timed out\n"); sys.exit(1)
if a[:2] == ["get", "pod"]:
    polls = os.path.join(fake, "polls")
    n = int(open(polls).read()) + 1 if os.path.exists(polls) else 1
    open(polls, "w").write(str(n))
    pending = lambda msg: {"phase": "Pending", "conditions": [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": msg}]}
    last = json.load(open(os.path.join(fake, "last_manifest.json"))) if os.path.exists(os.path.join(fake, "last_manifest.json")) else {"items": [{"spec": {"volumes": []}}]}
    has_claim = any("persistentVolumeClaim" in v for i in last["items"] for v in i["spec"]["volumes"])
    rwop = "0/3 nodes are available: 3 node has pod using PersistentVolumeClaim with the same name and ReadWriteOncePod access mode. preemption: 0/3 nodes are available: 3 No preemption victims found for incoming pod."
    if scenario == "ready" or (scenario == "queued" and n > int(os.environ.get("FAKE_READY_AFTER", 3))) or (scenario == "rwop" and not has_claim) or (scenario == "rwop-r2" and not (has_claim and last["items"][0]["metadata"]["name"].endswith("-r2"))) \
            or (scenario == "rwop-r1" and not (has_claim and not last["items"][0]["metadata"]["name"].endswith("-r2"))) or (scenario == "rwop-gone" and n > 1):
        st = {"phase": "Running", "containerStatuses": [{"ready": True, "state": {"running": {}}}]}
    elif scenario in ("rwop", "rwop-gone", "rwop-r2", "rwop-r1"):   # another pod holds the ReadWriteOncePod claim (rwop-gone: it lets go before the second poll)
        st = pending(rwop)
    elif scenario == "queued":   # a full cluster: the scheduler's capacity message
        st = pending("0/3 nodes are available: 3 Insufficient cpu. preemption: 0/3 nodes are available: 3 No preemption victims found for incoming pod.")
    elif scenario == "noclaim":
        st = pending('0/3 nodes are available: persistentvolumeclaim "example-cache" not found. preemption: 0/3 nodes are available: 3 Preemption is not helpful for scheduling.')
    else:
        st = pending("0/3 nodes fit")
    if last["items"][0]["spec"].get("initContainers"):   # the SQL Server sidecar: a native sidecar reports under initContainerStatuses
        if scenario == "mssql-crash":
            st = {"phase": "Pending", "initContainerStatuses": [{"name": "mssql", "started": False, "restartCount": 1, "state": {"terminated": {"exitCode": 1}}}]}
        else:
            st["initContainerStatuses"] = [{"name": "mssql", "started": True, "restartCount": 0, "state": {"running": {}}}]
    print(json.dumps({"spec": {"nodeName": "fake-kcl-node"}, "status": st})); sys.exit(0)
def sidecar_password():
    spec = json.load(open(os.path.join(fake, "last_manifest.json")))["items"][0]["spec"]["initContainers"][0]
    return next(e["value"] for e in spec["env"] if e["name"] == "MSSQL_SA_PASSWORD")
if a[0] == "logs":
    print("Error 18456: Login failed for user sa, password %s" % sidecar_password()); print("SQL Server is starting"); sys.exit(0)
if a[0] == "exec" and "-c" in a and a[a.index("-c") + 1] == "mssql":
    if "cpu.stat" in a[-1]:
        if os.environ.get("FAKE_NO_SIDECAR_CPU"):
            sys.exit(1)
        print("usage_usec 4200000\nuser_usec 3000000\nsystem_usec 1200000"); sys.exit(0)
    print("734003200"); sys.exit(0)
if a[0] == "exec" and "-i" in a:
    pod, script = a[2], a[-1]
    job = re.sub(r"-r\d+$", "", pod)   # the pod side keeps the job id; the rerun after an eviction has the pod name "<id>-r2"
    pre, _, rest = script.partition("tar -xf - ")
    assert "tar -xf - " + rest == "tar -xf - --no-same-owner -C / && exec sh /cache/%s/kgate.sh /cache/%s" % (job, job), script
    if os.environ.get("FAKE_NO_SH"):   # an image without a shell: the runtime cannot start `sh`, and kubectl says so
        sys.stderr.write('OCI runtime exec failed: exec failed: unable to start container process: exec: "sh": executable file not found in $PATH: unknown\n'); sys.exit(126)
    checked = subprocess.run(["sh", "-c", pre + "true"], env=dict(os.environ, PATH=os.environ.get("FAKE_POD_PATH") or os.environ["PATH"]), stdout=subprocess.PIPE)   # the image's own tools
    if checked.returncode != 0:
        sys.stdout.buffer.write(checked.stdout); sys.stdout.flush(); sys.exit(checked.returncode)
    data = sys.stdin.buffer.read()
    losing = os.environ.get("FAKE_LOST", "")   # "N:kind": the first N execs lose the pod once CMD has started (kubectl exits 0, no end line)
    if losing:
        execs = os.path.join(fake, "execs")
        n = int(open(execs).read()) + 1 if os.path.exists(execs) else 1
        open(execs, "w").write(str(n))
        count, _, kinds = losing.partition(":")   # one kind per lost exec, comma separated; the last is used for any more
        kind = (kinds.split(",") or ["event"])[min(n, len(kinds.split(","))) - 1]
        if n <= int(count):
            lines = ["start 1 node=fake-kcl-node cpus=1", "hash ok x", "preflight ok 0 tools"]
            if not os.environ.get("FAKE_BEFORE_RUN"):
                lines.append("running sh")
            for line in lines:
                print("kgate[%s]: %s" % (job, line), flush=True)
            time.advance(float(os.environ.get("FAKE_LOST_DELAY", "0")))   # the pod ran that long, on the test's virtual clock
            open(lostfile, "a").write("%s %s\n" % (pod, kind))
            sys.exit(0)
    open(os.path.join(fake, "shipped.tar"), "wb").write(data)
    jobroot = os.path.join(fake, "jobroot")
    os.makedirs(jobroot, exist_ok=True)   # /cache is the pod's emptyDir; here the job's own files go under FAKE
    tar = subprocess.run(["tar", "-xf", "-", "--no-same-owner", "--warning=no-timestamp", "-C", "/", "--exclude", "cache/kgate-*"], input=data)
    tar2 = subprocess.run(["tar", "-xf", "-", "--no-same-owner", "--warning=no-timestamp", "-C", jobroot, "cache/%s" % job], input=data)
    if tar.returncode or tar2.returncode:
        sys.exit(1)
    if os.environ.get("FAKE_TAMPER"):
        with open(os.environ["FAKE_TAMPER"], "ab") as f:
            f.write(b"x")
    out = os.path.join(fake, "out")
    os.makedirs(out, exist_ok=True)
    # the pod's own env: HOME comes from the pod spec (under /cache/<id>, which here lives under FAKE)
    spec = json.load(open(os.path.join(fake, "last_manifest.json")))["items"][0]["spec"]["containers"][0]["env"]
    home = next(e["value"] for e in spec if e["name"] == "HOME")
    env = dict(os.environ, KGATE_OUT=out, KGATE_NODE="fake-kcl-node", HOME=os.path.join(jobroot, home.lstrip("/")),
               KGATE_CACHE_ROOT=os.environ.get("KGATE_CACHE_ROOT") or os.path.join(fake, "nodecache"),   # never the real /cache of a pod that runs this suite (dotfiles#1169)
               **{e["name"]: e["value"] for e in spec if e["name"].startswith(("MSSQL_", "SA_"))})
    d = "%s/cache/%s" % (jobroot, job)
    # A pod has no .git before the script runs. The test repo does, so it is set aside while the pod side runs and put back after.
    root = next(l.split("=", 1)[1] for l in open(d + "/job.sh").read().splitlines() if l.startswith("ROOT="))
    root = shlex.split(root)[0]
    aside = os.path.join(fake, "gitaside")
    shutil.move(os.path.join(root, ".git"), aside)
    try:
        code = subprocess.call(["sh", d + "/kgate.sh", d], env=env)
    finally:
        if os.path.exists(os.path.join(root, ".git")):
            shutil.move(os.path.join(root, ".git"), os.path.join(fake, "podgit"))
        shutil.move(aside, os.path.join(root, ".git"))
    sys.exit(code)
if a[0] == "exec":
    out = os.path.join(fake, "out")
    os.makedirs(out, exist_ok=True)
    sys.exit(subprocess.call(["tar", "-cf", "-", "-C", out, "."], env=dict(os.environ, COPYFILE_DISABLE="1")))
sys.stderr.write("fake kubectl: unexpected " + repr(a) + "\n"); sys.exit(2)
'''


class RealStart(unittest.TestCase):
    """The client started as a real process, once for each command. Every other journey calls the client's main in this test process (tests/kgate/inproc.py); these
    prove that the file itself runs as a script: its start-up, the exit code a process gives and the output a person sees. `report`, `prune` and `--pod` are started
    as processes by their own tests (test_report, test_prune, the PodSh tests)."""
    INPROC = False
    for _name in ("kgate", "launcher", "records", "calls", "op_env", "profile", "setUp"):
        locals()[_name] = getattr(Black, _name)

    @pruned
    def test_a_job_runs_in_a_process_and_exits_with_cmds_code(self):
        done = self.kgate("--", "sh", "-c", "echo ran-in-pod; exit 3")
        self.assertEqual(done.returncode, 3, done.stdout)
        self.assertIn("ran-in-pod", done.stdout)
        self.assertEqual(self.records()[-1]["exit"], 3)

    def test_cancel_runs_in_a_process(self):
        done = self.kgate("cancel", "--list")
        self.assertEqual((done.returncode, "no kgate jobs running" in done.stdout), (0, True), done.stdout)
        self.assertEqual(self.kgate("cancel").returncode, 64)

    def test_cluster_setup_runs_in_a_process(self):
        done = self.kgate("cluster-setup", "example")
        self.assertEqual(done.returncode, 64, done.stdout)
        self.assertIn("--from-context", done.stdout)

    def test_help_runs_in_a_process(self):
        done = self.kgate("--help")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("kgate cancel", done.stdout)


class KubectlProfile(unittest.TestCase):
    @pruned
    def test_cluster_defaults_to_homelab_and_user_follows_it(self):
        self.assertEqual(K.parse_profile("")["cluster"], "homelab")
        self.assertEqual(K.parse_profile("")["user"], "1000:1000")
        p = K.parse_profile('cluster = "example"\nephemeral_storage = "20Gi"')
        self.assertEqual((p["cluster"], p["user"], p["ephemeral_storage"]), ("example", None, "20Gi"))
        self.assertEqual(K.parse_profile('cluster = "example"\nuser = "1001:1001"')["user"], "1001:1001")

    MSSQL_IMG = "registry.example/db/sql@sha256:" + "ee" * 32
    VOL_IMG = "registry.example/tools/flyway@sha256:" + "ff" * 32

    def mssql_profile(self, extra=""):
        return 'cluster = "example"\nservices = ["mssql"]\n%s\n[mssql]\nimage = "%s"\n' % (extra, self.MSSQL_IMG)

    @pruned
    def test_mssql_is_a_service_with_its_own_sizes_and_a_digest_pinned_image(self):
        m = K.parse_profile(self.mssql_profile())["mssql"]
        self.assertEqual((m["image"], m["cpu"], m["cpu_limit"], m["memory"], m["memory_limit"], m["ready_s"]), (self.MSSQL_IMG, 2, 2, "4Gi", "4Gi", 300))
        bad = {"no table": 'cluster = "example"\nservices = ["mssql"]',
               "table without the service": 'cluster = "example"\n[mssql]\nimage = "%s"' % self.MSSQL_IMG,
               "unpinned": 'cluster = "example"\nservices = ["mssql"]\n[mssql]\nimage = "registry.example/db/sql:2019"',
               "homelab": 'services = ["mssql"]\n[mssql]\nimage = "%s"' % self.MSSQL_IMG,
               "unknown key": self.mssql_profile() + 'port = 1',
               "other service": 'cluster = "example"\nservices = ["oracle"]'}
        for what, text in bad.items():
            with self.subTest(what), self.assertRaises(K.Unavailable):
                K.parse_profile(text)

    @pruned
    def test_image_volumes_are_digest_pinned_absolute_unique_and_for_a_kubectl_cluster_only(self):
        ok = K.parse_profile('cluster = "example"\n[[image_volumes]]\nimage = "%s"\npath = "/opt/flyway"' % self.VOL_IMG)
        self.assertEqual(ok["image_volumes"], [{"image": self.VOL_IMG, "path": "/opt/flyway"}])
        one = '[[image_volumes]]\nimage = "%s"\npath = "%s"\n'
        bad = {"unpinned": 'cluster = "example"\n' + one % ("registry.example/t:1", "/opt/f"),
               "relative": 'cluster = "example"\n' + one % (self.VOL_IMG, "opt/f"),
               "dotdot": 'cluster = "example"\n' + one % (self.VOL_IMG, "/opt/../etc"),
               "trailing slash": 'cluster = "example"\n' + one % (self.VOL_IMG, "/opt/f/"),
               "duplicate": 'cluster = "example"\n' + one % (self.VOL_IMG, "/opt/f") + one % (self.VOL_IMG, "/opt/f"),
               "homelab": one % (self.VOL_IMG, "/opt/f")}
        for what, text in bad.items():
            with self.subTest(what), self.assertRaises(K.Unavailable):
                K.parse_profile(text)

    @pruned
    def test_local_hostnames_are_plain_names_never_addresses(self):
        self.assertEqual(K.parse_profile('cluster = "example"\nlocal_hostnames = ["db", "sql.internal"]')["local_hostnames"], ["db", "sql.internal"])
        for bad in ('["10.0.0.5"]', '["127.0.0.1"]', '["db:1433"]', '["a b"]', '"db"'):
            with self.subTest(bad), self.assertRaises(K.Unavailable):
                K.parse_profile('cluster = "example"\nlocal_hostnames = ' + bad)
        with self.assertRaises(K.Unavailable):
            K.parse_profile('local_hostnames = ["db"]')

    def test_cpu_limit_is_a_whole_number_on_a_kubectl_cluster(self):   # the homelab takes it too since dotfiles#<this change>: Profile.test_a_homelab_profile_may_set_a_cpu_limit...
        self.assertIsNone(K.parse_profile('cluster = "example"')["cpu_limit"])
        self.assertEqual(K.parse_profile('cluster = "example"\ncpu_limit = 5')["cpu_limit"], 5)
        for bad in ('cluster = "example"\ncpu_limit = 0', 'cluster = "example"\ncpu_limit = "5"', 'cluster = "example"\ncpu_limit = true'):
            with self.assertRaises(K.Unavailable, msg=bad):
                K.parse_profile(bad)

    @pruned
    def test_the_real_retry_loop_backs_off_5_10_20_40_60_60_and_never_past_the_deadline(self):
        """Drives Job.start_pod with a fake clock and a cluster that refuses six creates: the sleeps are the loop's own."""
        import argparse
        class Clock:
            now, slept = 1000.0, []
            def time(self):
                return self.now
            def sleep(self, secs):
                self.slept.append(secs)
                self.now += secs
        class Cluster:
            name, kind, creates = "example", "kubectl", 0
            def run(self, kargs, stdin=b""):
                if kargs[0] == "create":
                    self.creates += 1
                    ok = self.creates > 6
                    err = b"" if ok else b'Error from server (Forbidden): pods "x" is forbidden: exceeded quota: ns, requested: requests.cpu=1, used: requests.cpu=8, limited: requests.cpu=8'
                    return subprocess.CompletedProcess(kargs, 0 if ok else 1, b"", err)
                pod = {"spec": {"nodeName": "n"}, "status": {"phase": "Running", "containerStatuses": [{"ready": True}]}}
                return subprocess.CompletedProcess(kargs, 0, json.dumps(pod).encode(), b"")
        clock, real, job, job2 = Clock(), K.time, None, None
        with tempfile.TemporaryDirectory() as state:
            old_env = os.environ.get("XDG_STATE_HOME")
            os.environ["XDG_STATE_HOME"] = state
            K.time = clock
            try:
                job = K.Job(argparse.Namespace(command=["true"], wait=3600, sched_wait=600))
                job.cluster, job.console = Cluster(), False
                job.start_pod({"items": []})
                self.assertEqual(clock.slept, [5, 10, 20, 40, 60, 60])
                self.assertEqual(job.rec["quota_wait_s"], 195.0)
                clock.slept.clear()
                job2 = K.Job(argparse.Namespace(command=["true"], wait=30, sched_wait=600))     # a deadline 30 s away: the last sleep is cut to fit
                job2.cluster, job2.console = Cluster(), False
                job2.cluster.creates = -10**6
                with self.assertRaises(K.Unavailable) as ctx:
                    job2.start_pod({"items": []})
                self.assertEqual(clock.slept, [5, 10, 15])
                self.assertRegex(str(ctx.exception), r"^quota not available within 30s: exceeded quota: ns, requested")
            finally:
                for j in (job, job2):
                    if j:
                        j.log.close()
                K.time = real
                if old_env is None:
                    os.environ.pop("XDG_STATE_HOME", None)
                else:
                    os.environ["XDG_STATE_HOME"] = old_env

    def test_quota_impossible_reads_requested_against_limited(self):
        base = "exceeded quota: ns, requested: %s, used: %s, limited: %s"
        self.assertFalse(K.quota_impossible(base % ("requests.cpu=2", "requests.cpu=8", "requests.cpu=8")))
        self.assertTrue(K.quota_impossible(base % ("requests.cpu=9", "requests.cpu=0", "requests.cpu=8")))
        self.assertTrue(K.quota_impossible(base % ("limits.cpu=2,requests.memory=33Gi", "limits.cpu=0,requests.memory=0", "limits.cpu=8,requests.memory=32Gi")))
        self.assertFalse(K.quota_impossible(base % ("requests.memory=512Mi", "requests.memory=1Gi", "requests.memory=1Gi")))
        self.assertTrue(K.quota_impossible(base % ("requests.cpu=1500m", "requests.cpu=0", "requests.cpu=1")))
        self.assertFalse(K.quota_impossible("exceeded quota: unparsable"))

    @pruned
    def test_cache_pvc_is_for_a_kubectl_cluster_only_and_must_be_a_claim_name(self):
        self.assertIsNone(K.parse_profile('cluster = "example"')["cache_pvc"])
        self.assertEqual(K.parse_profile('cluster = "example"\ncache_pvc = "example-cache"')["cache_pvc"], "example-cache")
        for bad in ('cache_pvc = "x"', 'cluster = "homelab"\ncache_pvc = "x"', 'cluster = "example"\ncache_pvc = "Bad_Name"', 'cluster = "example"\ncache_pvc = 1', 'cluster = "example"\ncache_pvc = ""'):
            with self.assertRaises(K.Unavailable, msg=bad):
                K.parse_profile(bad)

    def test_bad_cluster_or_ephemeral_storage_is_refused(self):
        for bad in ('cluster = "a/b"', 'cluster = ""', 'cluster = 1', 'cluster = "example"\nephemeral_storage = "20G"', 'cluster = "example"\nephemeral_storage = 20'):
            with self.assertRaises(K.Unavailable, msg=bad):
                K.parse_profile(bad)


class KubectlPodSpec(unittest.TestCase):
    def pod(self, **kw):
        args = dict(job="kgate-1-2", image=KCL_IMAGE, cpu=8, memory="16Gi", memory_limit="24Gi", ephemeral="20Gi", uid=65532, gid=65532, roots=["/Users"])
        args.update(kw)
        items = K.pod_manifests_kubectl(KCFG, args["job"], args["image"], args["cpu"], args["memory"], args["memory_limit"], args["ephemeral"],
                                    args["uid"], args["gid"], args["roots"])["items"]
        self.assertEqual(len(items), 1, "one Pod and no Secret")
        return items[0]

    def test_it_meets_the_cluster_policy_from_its_cluster_file(self):
        pod = self.pod()
        self.assertEqual(pod["metadata"]["labels"], {"app": "kgate", "kgate-job": "kgate-1-2", "example.org/owner": "team-a", "example.org/tier": "build"})
        self.assertEqual(pod["metadata"]["annotations"], {"example.org/evict-ok": "true"})
        spec = pod["spec"]
        self.assertEqual(spec["activeDeadlineSeconds"], 7200)
        self.assertIs(spec["automountServiceAccountToken"], False)
        self.assertEqual(spec["securityContext"], {"runAsNonRoot": True, "runAsUser": 65532, "runAsGroup": 65532, "seccompProfile": {"type": "RuntimeDefault"}})
        c = spec["containers"][0]
        self.assertEqual(c["securityContext"], {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}})
        self.assertEqual(c["resources"], {"requests": {"cpu": "8", "memory": "16Gi", "ephemeral-storage": "20Gi"},
                                          "limits": {"cpu": "8", "memory": "24Gi", "ephemeral-storage": "20Gi"}})
        self.assertEqual(c["image"], KCL_IMAGE)
        self.assertEqual(c["command"], ["sleep", "86400"], "no tini in the image: a plain sleep longer than the deadline")

    def test_mssql_is_a_native_sidecar_the_job_waits_for_and_both_get_the_password(self):
        sql = {"image": "registry.example/db/sql@sha256:" + "ee" * 32, "cpu": 2, "cpu_limit": 3, "memory": "4Gi", "memory_limit": "5Gi", "ephemeral_storage": "6Gi", "ready_s": 120}
        vols = [{"image": "registry.example/tools/flyway@sha256:" + "ff" * 32, "path": "/mnt/flyway"}]
        items = K.pod_manifests_kubectl(KCFG, "kgate-1-2", KCL_IMAGE, 8, "16Gi", "24Gi", "20Gi", 65532, 65532, ["/Users"],
                                        mssql=sql, image_volumes=vols, local_hostnames=["db"], password="Aa1_secret")["items"]
        self.assertEqual(len(items), 1, "still one Pod and no Secret: the password is set on the pod itself")
        spec = items[0]["spec"]
        (side,) = spec["initContainers"]
        self.assertEqual((side["name"], side["image"], side["restartPolicy"]), ("mssql", sql["image"], "Always"))
        self.assertEqual(side["securityContext"], {"runAsUser": 10001, "runAsGroup": 0, "allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"], "add": ["NET_BIND_SERVICE"]}})
        self.assertEqual(side["resources"], {"requests": {"cpu": "2", "memory": "4Gi", "ephemeral-storage": "6Gi"},
                                             "limits": {"cpu": "3", "memory": "5Gi", "ephemeral-storage": "6Gi"}})
        self.assertEqual(side["startupProbe"]["failureThreshold"], 24)
        self.assertIn("sqlcmd", side["startupProbe"]["exec"]["command"][-1])
        env = {e["name"]: e["value"] for e in side["env"]}
        self.assertEqual((env["ACCEPT_EULA"], env["MSSQL_SA_PASSWORD"]), ("Y", "Aa1_secret"))
        job = {e["name"]: e.get("value") for e in spec["containers"][0]["env"]}
        self.assertEqual((job["MSSQL_HOST"], job["MSSQL_PORT"], job["MSSQL_SA_PASSWORD"]), ("localhost", "1433", "Aa1_secret"))
        self.assertEqual(spec["hostAliases"], [{"ip": "127.0.0.1", "hostnames": ["db"]}])
        self.assertIn({"name": "imgvol0", "mountPath": "/mnt/flyway", "readOnly": True}, spec["containers"][0]["volumeMounts"])
        self.assertIn({"name": "imgvol0", "image": {"reference": vols[0]["image"], "pullPolicy": "IfNotPresent"}}, spec["volumes"])

    def test_a_pod_without_services_has_no_sidecar_aliases_or_password(self):
        spec = self.pod()["spec"]
        self.assertNotIn("initContainers", spec)
        self.assertNotIn("hostAliases", spec)
        self.assertFalse([e for e in spec["containers"][0]["env"] if "MSSQL" in e["name"] or e["name"] == "SA_PASSWORD"])

    def test_cpu_limit_defaults_to_cpu_and_otherwise_splits_request_from_limit(self):
        c = self.pod()["spec"]["containers"][0]
        self.assertEqual((c["resources"]["requests"]["cpu"], c["resources"]["limits"]["cpu"]), ("8", "8"))
        items = K.pod_manifests_kubectl(KCFG, "kgate-1-2", KCL_IMAGE, 2, "6Gi", "10Gi", "8Gi", 65532, 65532, ["/Users"], 5)["items"]
        c = items[0]["spec"]["containers"][0]
        self.assertEqual(c["resources"], {"requests": {"cpu": "2", "memory": "6Gi", "ephemeral-storage": "8Gi"},
                                          "limits": {"cpu": "5", "memory": "10Gi", "ephemeral-storage": "8Gi"}})
        env = {e["name"]: e.get("value") for e in c["env"]}
        self.assertEqual((env["GOMAXPROCS"], env["MAKEFLAGS"], env["CARGO_BUILD_JOBS"], env["RAYON_NUM_THREADS"]), ("5", "-j5", "5", "5"))
    def test_without_cache_pvc_the_cache_is_an_emptydir_and_there_is_no_fsgroup(self):
        pod = self.pod()
        self.assertEqual([v for v in pod["spec"]["volumes"] if v["name"] == "cache"], [{"name": "cache", "emptyDir": {}}])
        self.assertNotIn("fsGroup", pod["spec"]["securityContext"])

    def test_with_cache_pvc_the_cache_is_the_claim_and_the_group_can_write_it(self):
        items = K.pod_manifests_kubectl(KCFG, "kgate-1-2", KCL_IMAGE, 8, "16Gi", "24Gi", "20Gi", 65532, 65533, ["/Users"], cache_pvc="example-cache")["items"]
        pod = items[0]
        self.assertEqual([v for v in pod["spec"]["volumes"] if v["name"] == "cache"], [{"name": "cache", "persistentVolumeClaim": {"claimName": "example-cache"}}])
        self.assertEqual(pod["spec"]["securityContext"], {"runAsNonRoot": True, "runAsUser": 65532, "runAsGroup": 65533, "fsGroup": 65533,
                                                          "fsGroupChangePolicy": "OnRootMismatch", "seccompProfile": {"type": "RuntimeDefault"}})
        self.assertEqual([m["mountPath"] for m in pod["spec"]["containers"][0]["volumeMounts"]], ["/Users", "/cache", "/out"])
        self.assertEqual(len(items), 1, "no PVC is created: the claim belongs to ops")

    def test_it_has_none_of_the_homelab_parts(self):
        text = json.dumps(self.pod())
        for word in ("hostPath", "affinity", "tolerations", "imagePullSecrets", "secretRef", "envFrom", "tini", "mac-mini-worker", "kgate-1-2-env", "kgate-1-2-pull"):
            self.assertNotIn(word, text)

    def test_the_tree_cache_and_out_are_emptydirs(self):
        pod = self.pod(roots=["/Users", "/home"])
        c = pod["spec"]["containers"][0]
        self.assertEqual([(m["name"], m["mountPath"]) for m in c["volumeMounts"]],
                         [("tree0", "/Users"), ("tree1", "/home"), ("cache", "/cache"), ("out", "/out")])
        self.assertEqual(pod["spec"]["volumes"], [{"name": n, "emptyDir": {}} for n in ("tree0", "tree1", "cache", "out")])

    def test_env_has_homes_and_go_caches_under_cache_and_gomaxprocs(self):
        env = {e["name"]: e.get("value") for e in self.pod(cpu=6)["spec"]["containers"][0]["env"]}
        self.assertEqual((env["HOME"], env["GOCACHE"], env["GOMODCACHE"], env["GOMAXPROCS"]), ("/cache/kgate-1-2/home", "/cache/go-build", "/cache/gomod", "6"))
        self.assertEqual(env["npm_config_store_dir"], "/cache/pnpm-store")
        self.assertEqual(env["npm_config_cache"], "/cache/npm")
        self.assertEqual((env["KGATE_OUT"], env["CI"], env["MAKEFLAGS"], env["CARGO_BUILD_JOBS"]), ("/out", "1", "-j6", "6"))

    def test_roots_are_the_top_directories_and_only_from_the_allow_list(self):
        self.assertEqual(K.tree_roots_for(KCFG, "/Users/me/git/r", "/Users/me/git/r/.git", "/Volumes/x/r"), ["/Users", "/Volumes"])
        self.assertEqual(K.tree_roots_for(KCFG, "/Volumes/W/r", "/private/var/r"), ["/Volumes", "/private"])
        for bad in ("/usr/src/r", "/cache/r", "/out/r", "/var/x", "/", "/home/x/r", "/tmp/r", "/etc/r", "/Users2/r"):
            with self.assertRaises(K.Unavailable, msg=bad):
                K.tree_roots_for(KCFG, bad)

    @pruned
    def test_homelab_render_is_unchanged_by_the_kubectl_adapter(self):
        want = "64bed6c5a49b93fbf3017e4d4f26583d03f9436443b0ac336c6b10a79b329bac"  # the same pin as test_default_render_is_byte_identical
        self.assertEqual(hashlib.sha256(json.dumps(K.pod_manifests("kgate-1-2", DIGEST, 3, "6Gi", None, {}, None)).encode()).hexdigest(), want)


class PodTuning(unittest.TestCase):
    """The compile caches, the worker counts and the scratch memory disk, on both kinds of cluster (candidates 3, 5 and 8 of the stack audit)."""

    def homelab(self, **kw):
        items = K.pod_manifests("kgate-1-2", DIGEST, kw.pop("cpu", 4), kw.pop("memory", "6Gi"), None, kw.pop("secret_env", {}), None, **kw)["items"]
        return items[-1]

    def kubectl(self, **kw):
        return K.pod_manifests_kubectl(KCFG, "kgate-1-2", KCL_IMAGE, 2, "6Gi", "10Gi", "8Gi", 65532, 65532, ["/Users"], kw.pop("cpu_limit", 5), **kw)["items"][0]

    def env(self, pod):
        return {e["name"]: e.get("value") for e in pod["spec"]["containers"][0]["env"]}

    @pruned
    def test_every_pod_gets_the_compile_caches_and_the_counts_from_its_cpu(self):
        for pod, cpus in ((self.homelab(), "4"), (self.kubectl(), "5")):
            env = self.env(pod)
            self.assertEqual((env["NODE_COMPILE_CACHE"], env["PYTHONPYCACHEPREFIX"]), ("/var/tmp/kgate-node-cache", "/var/tmp/kgate-pycache"), "on disk, and not in /tmp, which tmp_tmpfs puts in memory")
            self.assertEqual((env["KGATE_CPUS"], env["VITEST_MAX_WORKERS"], env["CI_PAR_JOBS"]), (cpus, cpus, cpus))
            self.assertEqual(env["KGATE_CPUS"], env["CARGO_BUILD_JOBS"], "one number for every tool")
            self.assertNotIn("TMPDIR", env, "no scratch_tmpfs, no change")
            self.assertNotIn("scratch", json.dumps(pod))

    @pruned
    def test_workers_per_cpu_multiplies_the_worker_counts_and_not_kgate_cpus(self):
        for pod, cpus, workers in ((self.homelab(per_cpu=2), "4", "8"), (self.kubectl(per_cpu=3), "5", "15")):
            env = self.env(pod)
            self.assertEqual((env["KGATE_CPUS"], env["VITEST_MAX_WORKERS"], env["CI_PAR_JOBS"]), (cpus, workers, workers))

    def test_the_counts_follow_the_cpu_limit_and_the_booking_does_not(self):
        pod = self.homelab(cpu=2, cpu_limit=4, per_cpu=2)
        res = pod["spec"]["containers"][0]["resources"]
        self.assertEqual((res["requests"]["cpu"], res["limits"]["cpu"]), ("2", "4"))
        env = self.env(pod)
        self.assertEqual([env[k] for k in ("KGATE_CPUS", "CARGO_BUILD_JOBS", "RAYON_NUM_THREADS", "MAKEFLAGS", "CI_PAR_JOBS", "VITEST_MAX_WORKERS")], ["4", "4", "4", "-j4", "8", "8"])

    @pruned
    def test_a_name_the_profile_already_sets_is_left_to_the_profile(self):
        pod = self.homelab(secret_env={"NODE_COMPILE_CACHE": b"/mine", "CI_PAR_JOBS": b"9"})
        names = [e["name"] for e in pod["spec"]["containers"][0]["env"]]
        self.assertNotIn("NODE_COMPILE_CACHE", names)
        self.assertNotIn("CI_PAR_JOBS", names)
        self.assertIn("PYTHONPYCACHEPREFIX", names)

    def test_a_caller_assignment_in_cmd_wins_in_a_real_shell(self):
        env = {e["name"]: e["value"] for e in K.tuning_env(4, 2, "64Mi")}
        out = subprocess.run(["sh", "-c", 'VITEST_MAX_WORKERS=1 printenv NODE_COMPILE_CACHE VITEST_MAX_WORKERS TMPDIR'], env=env, capture_output=True, text=True).stdout.split()
        self.assertEqual(out, ["/var/tmp/kgate-node-cache", "1", "/kgate-scratch"])

    @pruned
    def test_scratch_tmpfs_is_a_sized_memory_emptydir_mounted_where_tmpdir_points(self):
        for pod in (self.homelab(scratch="256Mi"), self.kubectl(scratch="256Mi")):
            self.assertIn({"name": "scratch", "emptyDir": {"medium": "Memory", "sizeLimit": "256Mi"}}, pod["spec"]["volumes"])
            c = pod["spec"]["containers"][0]
            self.assertIn({"name": "scratch", "mountPath": "/kgate-scratch"}, c["volumeMounts"])
            self.assertEqual(self.env(pod)["TMPDIR"], "/kgate-scratch")

    @pruned
    def test_tmp_tmpfs_is_a_sized_memory_emptydir_mounted_at_tmp_and_the_caches_stay_on_disk(self):
        for pod in (self.homelab(tmp="2Gi"), self.kubectl(tmp="2Gi")):
            self.assertIn({"name": "tmp", "emptyDir": {"medium": "Memory", "sizeLimit": "2Gi"}}, pod["spec"]["volumes"])
            c = pod["spec"]["containers"][0]
            self.assertIn({"name": "tmp", "mountPath": "/tmp"}, c["volumeMounts"])
            env = self.env(pod)
            self.assertNotIn("TMPDIR", env, "a program that names /tmp in code and one that reads TMPDIR both land in the mount")
            for path in (env["NODE_COMPILE_CACHE"], env["PYTHONPYCACHEPREFIX"]):
                self.assertFalse(path.startswith("/tmp/"), "a cache under the memory mount would take the pod's memory: " + path)
            self.assertEqual([m["mountPath"] for m in c["volumeMounts"]].count("/tmp"), 1)

    @pruned
    def test_both_memory_folders_can_be_set_and_each_gets_its_own_mount(self):
        for pod in (self.homelab(scratch="256Mi", tmp="2Gi"), self.kubectl(scratch="256Mi", tmp="2Gi")):
            mounts = {m["name"]: m["mountPath"] for m in pod["spec"]["containers"][0]["volumeMounts"]}
            self.assertEqual((mounts["scratch"], mounts["tmp"]), ("/kgate-scratch", "/tmp"))
            self.assertEqual(self.env(pod)["TMPDIR"], "/kgate-scratch")

    @pruned
    def test_shm_is_a_sized_memory_emptydir_at_dev_shm_and_its_size_is_added_to_the_memory_request_and_the_limit(self):
        # the container default for /dev/shm is 64 MiB; tests that keep their scratch there (the coordinator unit gate) fill it and fail with ENOSPC
        for pod, request, limit in ((self.homelab(shm="256Mi"), "6400Mi", "6400Mi"), (self.kubectl(shm="256Mi"), "6400Mi", "10496Mi")):
            self.assertIn({"name": "shm", "emptyDir": {"medium": "Memory", "sizeLimit": "256Mi"}}, pod["spec"]["volumes"])
            c = pod["spec"]["containers"][0]
            self.assertEqual([m for m in c["volumeMounts"] if m["mountPath"] == "/dev/shm"], [{"name": "shm", "mountPath": "/dev/shm"}])
            self.assertEqual((c["resources"]["requests"]["memory"], c["resources"]["limits"]["memory"]), (request, limit),
                             "a full /dev/shm is charged to the container's memory, so the request and the limit both carry it")

    def test_a_scratch_extra_is_added_to_the_memory_request_and_the_limit_with_the_shm(self):
        pod = self.homelab(scratch="256Mi", shm="256Mi", scratch_extra="256Mi")
        res = pod["spec"]["containers"][0]["resources"]
        self.assertEqual((res["requests"]["memory"], res["limits"]["memory"]), ("6656Mi", "6656Mi"), "6Gi + 256Mi shm + 256Mi scratch")
        pod = self.homelab(scratch="256Mi", scratch_extra="256Mi")
        self.assertEqual(pod["spec"]["containers"][0]["resources"]["requests"]["memory"], "6400Mi", "with no shm the scratch alone rides on top")
        pod = self.homelab(scratch="256Mi", shm="256Mi")
        self.assertEqual(pod["spec"]["containers"][0]["resources"]["requests"]["memory"], "6400Mi", "an explicit scratch (no extra) stays inside the limit")

    @pruned
    def test_a_pod_built_without_shm_has_no_dev_shm_mount_and_keeps_its_memory(self):
        for pod, request, limit in ((self.homelab(), "6Gi", "6Gi"), (self.kubectl(), "6Gi", "10Gi")):
            self.assertNotIn("/dev/shm", [m["mountPath"] for m in pod["spec"]["containers"][0]["volumeMounts"]])
            res = pod["spec"]["containers"][0]["resources"]
            self.assertEqual((res["requests"]["memory"], res["limits"]["memory"]), (request, limit))

    @pruned
    def test_shm_comes_with_the_other_memory_folders_each_on_its_own_mount(self):
        for pod in (self.homelab(scratch="256Mi", tmp="2Gi", shm="256Mi"), self.kubectl(scratch="256Mi", tmp="2Gi", shm="256Mi")):
            mounts = {m["name"]: m["mountPath"] for m in pod["spec"]["containers"][0]["volumeMounts"]}
            self.assertEqual((mounts["scratch"], mounts["tmp"], mounts["shm"]), ("/kgate-scratch", "/tmp", "/dev/shm"))

    @pruned
    def test_the_shm_profile_key_parses_and_a_bad_one_is_refused(self):
        self.assertEqual(K.parse_profile('image = "x"\nshm = "512Mi"\n')["shm"], "512Mi")
        self.assertIsNone(K.parse_profile('image = "x"\n')["shm"], "unset in the profile; the client applies DEFAULT_SHM")
        for text in ('shm = 256', 'shm = "lots"', 'shm = "0Mi"'):
            with self.assertRaises(K.Unavailable, msg=text):
                K.parse_profile(text)

    def test_the_default_scratch_size_is_a_quarter_of_the_limit_between_256Mi_and_1Gi(self):
        for limit, want in (("256Mi", "256Mi"), ("1Gi", "256Mi"), ("1536Mi", "384Mi"), ("3Gi", "768Mi"), ("4Gi", "1Gi"), ("64Gi", "1Gi")):
            self.assertEqual(K.default_scratch(limit), want, limit)

    @pruned
    def test_plus_mem_adds_in_whole_mi(self):
        self.assertEqual(K.plus_mem("4Gi", "256Mi"), "4352Mi")
        self.assertEqual(K.plus_mem("512Mi", "1Gi"), "1536Mi")
        self.assertEqual(K.plus_mem("4Gi", None), "4Gi")

    @pruned
    def test_the_profile_keys_parse_and_default(self):
        prof = K.parse_profile('image = "x"\nscratch_tmpfs = "256Mi"\ntmp_tmpfs = "2Gi"\nworkers_per_cpu = 2\n')
        self.assertEqual((prof["scratch_tmpfs"], prof["tmp_tmpfs"], prof["workers_per_cpu"]), ("256Mi", "2Gi", 2))
        prof = K.parse_profile('image = "x"\n')
        self.assertEqual((prof["scratch_tmpfs"], prof["tmp_tmpfs"], prof["workers_per_cpu"]), (None, None, 1))
        self.assertIs(K.parse_profile('image = "x"\nscratch_tmpfs = false\n')["scratch_tmpfs"], False, "false is the opt-out, distinct from unset")

    def test_bad_profile_values_are_refused(self):
        for text in ('scratch_tmpfs = 256', 'scratch_tmpfs = true', 'scratch_tmpfs = "lots"', 'tmp_tmpfs = 2', 'tmp_tmpfs = "lots"', 'tmp_tmpfs = "0Gi"', 'workers_per_cpu = 0', 'workers_per_cpu = 1.5', 'workers_per_cpu = true'):
            with self.assertRaises(K.Unavailable, msg=text):
                K.parse_profile(text)

    def test_the_memory_folders_must_fit_inside_the_memory_limit_together(self):
        K.check_tmpfs("1Gi")
        K.check_tmpfs("1Gi", scratch_tmpfs=None, tmp_tmpfs=None)
        K.check_tmpfs("1Gi", scratch_tmpfs="256Mi")
        K.check_tmpfs("1Gi", tmp_tmpfs="512Mi", scratch_tmpfs="256Mi")
        for sizes in ({"scratch_tmpfs": "1Gi"}, {"tmp_tmpfs": "1Gi"}, {"scratch_tmpfs": "512Mi", "tmp_tmpfs": "512Mi"}):
            with self.assertRaises(K.Unavailable, msg=str(sizes)):
                K.check_tmpfs("1Gi", **sizes)


class PodSh(unittest.TestCase):
    """The pod side on a kubectl cluster (POSIX sh, no python3) run as a process against a real temp git tree."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ks-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.tree = self.tmp / "tree"
        self.tree.mkdir()
        t = self.tree
        git(t, "init", "-q")
        (t / "a.b").write_text("one\n")
        (t / "a").mkdir()
        (t / "a" / "run.sh").write_text("#!/bin/sh\necho ran-it\n")
        (t / "a" / "run.sh").chmod(0o755)
        (t / "deep" / "er").mkdir(parents=True)
        (t / "deep" / "er" / "f").write_bytes(b"\x00\x01binary\xff")
        (t / "empty").write_text("")
        (t / "with space.txt").write_text("space\n")
        (t / "üñí.txt").write_text("unicode\n")
        (t / "crlf.txt").write_bytes(b"line\r\nline\r\n")
        (t / "utf16.txt").write_bytes("wide \u00fc\n".encode("utf-16"))
        (t / ".gitattributes").write_text("* text=auto eol=lf\nutf16.txt working-tree-encoding=UTF-16\n")   # a repo that asks git to convert line endings: the hash must still be of the bytes
        (t / "link").symlink_to("a/b")
        (t / "dangling").symlink_to("nowhere")
        self.files = sorted(os.fsdecode(f) for f in subprocess.run(["git", "-C", str(t), "ls-files", "-co", "-z"], check=True, stdout=subprocess.PIPE).stdout.split(b"\0") if f)
        self.job = self.tmp / "job"
        self.job.mkdir()
        self.cg = self.tmp / "cg"
        self.cg.mkdir()

    def run_sh(self, argv=("sh", "-c", "echo hi"), tools=None, tree=None, env=None, head="1234567890abcdef1234567890abcdef12345678", lock_main=False, cache_cap=None, install_dir=None):
        job = {"id": "kgate-1-2", "root": str(self.tree), "cwd": str(self.tree), "files": self.files, "head": head,
               "tree": tree or K.tree_hash(str(self.tree), self.files), "argv": list(argv), "tools": tools or {}, "cache_cap": cache_cap}
        self.job.mkdir(exist_ok=True)   # the script removes it at the end
        if install_dir:
            job["install_dir"] = install_dir
        (self.job / "install.sh").write_text(K.INSTALL_SH)
        (self.job / "job.sh").write_text(K.job_sh(job))
        (self.job / "files.nul").write_bytes(b"".join(os.fsencode(f) + b"\0" for f in self.files))
        (self.job / "kgate.sh").write_text(K.POD_SH)
        # A pod has no .git before the script runs (none is shipped). This tree is a real repo (the tests use git on it), so it is set aside
        # while the script runs, and the repo the script built is kept at self.podgit.
        aside, self.podgit = self.tmp / "gitaside", self.tmp / "podgit"
        shutil.rmtree(self.podgit, True)
        (self.tree / ".git").rename(aside)
        if lock_main:   # a stale ref lock: git cannot move main to the new commit
            (self.tree / ".git" / "refs" / "heads" / "main.lock").parent.mkdir(parents=True)
            (self.tree / ".git" / "refs" / "heads" / "main.lock").write_text("")
        try:
            done = subprocess.run(["sh", str(self.job / "kgate.sh"), str(self.job)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                  env={**os.environ, "HOME": str(self.tmp / "home"), "KGATE_CGROUP": str(self.cg), "KGATE_NODE": "n1", **(env or {})}, timeout=60)
        finally:
            if (self.tree / ".git").exists():
                (self.tree / ".git").rename(self.podgit)
            aside.rename(self.tree / ".git")
        return done, K.Markers("kgate-1-2")

    def test_the_install_marker_reports_a_cached_npm_ci_and_none_without_one(self):
        fake = self.tmp / "fakebin"
        fake.mkdir()
        for name, text in (("npm", FAKE_NPM), ("node", FAKE_NODE)):
            (fake / name).write_text(text)
            (fake / name).chmod(0o755)
        (self.tree / "package.json").write_text("{}\n")
        (self.tree / "package-lock.json").write_text("lock\n")
        self.files = sorted(os.fsdecode(f) for f in subprocess.run(["git", "-C", str(self.tree), "ls-files", "-co", "-z"], check=True, stdout=subprocess.PIPE).stdout.split(b"\0") if f)
        env = {"PATH": "%s:%s" % (fake, os.environ["PATH"]), "FAKE_LOG": str(self.tmp / "npm.log")}
        cache = str(self.tmp / "nodecache" / "nm" / "repo")
        seen = []
        for argv in (("sh", "-c", "npm ci && node -e 1"), ("sh", "-c", "npm ci"), ("sh", "-c", "npm run x")):
            done, _ = self.run_sh(argv=argv, env=env, install_dir=cache)
            self.assertEqual(done.returncode, 0, done.stdout)
            seen.append(self.markers(done.stdout)["install"])
            shutil.rmtree(self.tree / "node_modules", True)
        self.assertRegex(seen[0], r"^miss [0-9.]+$")
        self.assertRegex(seen[1], r"^hit [0-9.]+$")
        self.assertEqual(seen[2], "none 0.0")
        done, _ = self.run_sh(argv=("sh", "-c", "npm ci"), env=env)   # a profile without [install]: the real npm, no wrapper
        self.assertEqual(self.markers(done.stdout)["install"], "none 0.0")
        ran = [l for l in (self.tmp / "npm.log").read_text().splitlines() if l.startswith("npm ci")]
        self.assertEqual(len(ran), 2, "the real npm ci ran for the miss and for the profile without the step; the hit never reached it")

    def podgit_run(self, *args):
        return subprocess.run(["git", "--git-dir", str(self.podgit), "--work-tree", str(self.tree), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def markers(self, text):
        m = K.Markers("kgate-1-2")
        m.feed(text.encode())
        m.close()
        return m.seen

    @pruned
    def test_the_hash_git_computes_in_the_pod_equals_the_python_tree_hash(self):
        done, _ = self.run_sh()
        want = K.tree_hash(str(self.tree), self.files)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.markers(done.stdout)["hash"], "ok " + want)
        # and both equal the tree plain git writes for the same files (the executable file and the two symlinks are in it)
        (self.tree / ".git" / "info").mkdir(exist_ok=True)
        (self.tree / ".git" / "info" / "attributes").write_text("* -text -eol -filter -ident -working-tree-encoding\n")
        git(self.tree, "-c", "core.autocrlf=false", "add", "-A")
        oracle = subprocess.run(["git", "-C", str(self.tree), "write-tree"], check=True, stdout=subprocess.PIPE, text=True).stdout.strip()
        self.assertEqual(want, oracle)
        staged = subprocess.run(["git", "-C", str(self.tree), "ls-files", "-s"], stdout=subprocess.PIPE, text=True).stdout
        self.assertRegex(staged, r"100755 \w+ 0\ta/run.sh")
        self.assertRegex(staged, r"120000 \w+ 0\tlink")
        self.assertRegex(staged, r"120000 \w+ 0\tdangling")

    def test_a_changed_byte_a_changed_mode_or_a_changed_link_is_a_mismatch_and_cmd_does_not_run(self):
        base = K.tree_hash(str(self.tree), self.files)
        for what, change in (("byte", lambda: (self.tree / "a.b").write_text("ONE\n")),
                             ("mode", lambda: (self.tree / "a" / "run.sh").chmod(0o644)),
                             ("link", lambda: ((self.tree / "link").unlink(), (self.tree / "link").symlink_to("a/other")))):
            with self.subTest(what):
                change()
                done, _ = self.run_sh(argv=("sh", "-c", "echo SHOULD-NOT-RUN"), tree=base)
                self.assertEqual(done.returncode, 70, done.stdout)
                seen = self.markers(done.stdout)
                self.assertTrue(seen["hash"].startswith("MISMATCH expected=%s found=" % base), done.stdout)
                self.assertNotIn("SHOULD-NOT-RUN", done.stdout)
                self.assertNotIn("running", seen)
                self.setUp()

    def test_a_missing_file_is_a_mismatch_not_a_pass(self):
        base = K.tree_hash(str(self.tree), self.files)
        (self.tree / "a.b").unlink()
        done, _ = self.run_sh(tree=base)
        self.assertEqual(done.returncode, 70, done.stdout)
        self.assertIn("MISMATCH", done.stdout)

    @pruned
    def test_tool_versions_match_as_whole_versions_like_the_python_check(self):
        for text, want, ok in (("go version go1.25.12 linux/amd64", "1.25.12", True), ("v24.22.2", "24.22.2", True), ("rustc 11.98.0", "1.98.0", False),
                               ("rustc 1.98.01", "1.98.0", False), ("rustc 1.98.0.1", "1.98.0", False), ("x 1.98.0", "1.98.0", True),
                               ("1.98.0", "1.98.0", True), ("a.1.98.0", "1.98.0", True), ("x 1.2.3+meta", "1.2.3", True)):
            with self.subTest(text=text, want=want):
                self.assertEqual(K.version_found(text, want), ok)
                done, _ = self.run_sh(tools={"t": (want, "echo %s" % __import__("shlex").quote(text))})
                self.assertEqual(done.returncode, 0 if ok else 71, done.stdout)

    @pruned
    def test_a_wrong_tool_version_is_71_with_tool_expected_and_found_and_cmd_does_not_run(self):
        done, _ = self.run_sh(argv=("sh", "-c", "echo SHOULD-NOT-RUN"), tools={"go": ("1.25.12", "echo go version go1.24.1 linux/amd64")})
        self.assertEqual(done.returncode, 71, done.stdout)
        pre = self.markers(done.stdout)["preflight"]
        self.assertEqual(pre, 'FAILED tool=go expected=1.25.12 found="go version go1.24.1 linux/amd64" (echo go version go1.24.1 linux/amd64 exit 0)')
        self.assertNotIn("SHOULD-NOT-RUN", done.stdout)

    @pruned
    def test_a_tool_that_fails_or_prints_nothing_is_71(self):
        done, _ = self.run_sh(tools={"x": ("1.0.0", "exit 4")})
        self.assertEqual(done.returncode, 71)
        self.assertIn('found="no output" (exit 4 exit 4)', done.stdout)

    @pruned
    def test_tool_checks_run_in_the_jobs_directory_and_pass(self):
        (self.tree / "VERSION").write_text("tool 9.9.9\n")
        git(self.tree, "add", "-A")
        self.files = sorted(set(self.files) | {"VERSION"})
        done, _ = self.run_sh(tools={"a": ("9.9.9", "cat VERSION"), "b": ("2.0.0", "echo 2.0.0")})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.markers(done.stdout)["preflight"], "ok 2 tools")

    @pruned
    def test_cmd_runs_in_the_same_directory_with_its_arguments_and_its_exit_code_is_the_scripts(self):
        for code in (0, 3, 255):
            done, _ = self.run_sh(argv=("sh", "-c", 'pwd; echo "[$1]"; cat a.b; exit %d' % code, "x", "two words"))
            self.assertEqual(done.returncode, code, done.stdout)
            seen = self.markers(done.stdout)
            self.assertIn(str(self.tree), done.stdout)
            self.assertIn("[two words]", done.stdout)
            self.assertIn("one", done.stdout)
            self.assertTrue(seen["end"].endswith(" exit %d" % code), seen)
            self.assertTrue(seen["running"])

    @pruned
    def test_a_command_that_cannot_start_is_127_and_a_killed_one_is_128_plus_the_signal(self):
        done, _ = self.run_sh(argv=("no-such-command-here",))
        self.assertEqual(done.returncode, 127, done.stdout)
        done, _ = self.run_sh(argv=("sh", "-c", "kill -9 $$"))
        self.assertEqual(done.returncode, 137, done.stdout)
        self.assertTrue(self.markers(done.stdout)["end"].endswith(" exit 137"))

    @pruned
    def test_markers_are_the_ones_the_mac_side_reads_even_after_output_without_a_newline(self):
        done, _ = self.run_sh(argv=("printf", "no newline"))
        seen = self.markers(done.stdout)
        self.assertEqual(set(seen), {"start", "hash", "preflight", "running", "peak", "cpu", "clock", "install", "end"})
        self.assertRegex(seen["start"], r"^\d+ node=n1 cpus=\d+$")
        self.assertRegex(seen["end"], r"^\d+ exit 0$")

    def test_peak_memory_comes_from_memory_peak(self):
        (self.cg / "memory.peak").write_text("123456\n")
        done, _ = self.run_sh()
        self.assertEqual(self.markers(done.stdout)["peak"], "123456 cgroup")

    @pruned
    def test_no_memory_peak_is_reported_as_unknown_not_invented(self):
        done, _ = self.run_sh()
        self.assertEqual(self.markers(done.stdout)["peak"], "unknown")

    @pruned
    def test_cpu_comes_from_cpu_stat_usage_usec(self):
        (self.cg / "cpu.stat").write_text("usage_usec 7654321\nuser_usec 7000000\nsystem_usec 654321\nnr_periods 0\n")
        done, _ = self.run_sh()
        self.assertEqual(self.markers(done.stdout)["cpu"], "7654321")

    @pruned
    def test_no_cpu_stat_is_reported_as_unknown_not_invented(self):
        done, _ = self.run_sh()
        self.assertEqual(self.markers(done.stdout)["cpu"], "unknown")

    @pruned
    def test_the_commands_own_wall_time_is_the_two_clock_readings_around_it(self):
        # real-clock: the two readings are wall-clock times around a real command; only a command that takes time shows they bracket it.
        done, _ = self.run_sh(argv=("sleep", "1"))
        t0, t1 = (float(x) for x in self.markers(done.stdout)["clock"].split())
        self.assertGreaterEqual(t1 - t0, 1.0)
        self.assertLess(t1 - t0, 1.5, "setup before CMD (unpack, tree hash, preflight) is not in it")

    @pruned
    def test_the_pod_side_builds_a_one_commit_repo_whose_tree_is_the_macs_hash(self):
        done, _ = self.run_sh(argv=("sh", "-c", "git rev-parse HEAD; git log --format=%an,%ae,%cn,%s | wc -l; git status --porcelain | wc -l; echo KGATE_HEAD=$KGATE_HEAD"))
        self.assertEqual(done.returncode, 0, done.stdout)
        want = K.tree_hash(str(self.tree), self.files)
        head = self.podgit_run("rev-parse", "HEAD").stdout.strip()
        self.assertEqual(self.podgit_run("rev-parse", "HEAD^{tree}").stdout.strip(), want)
        self.assertEqual(self.podgit_run("rev-list", "--count", "HEAD").stdout.strip(), "1")
        self.assertEqual(self.podgit_run("log", "-1", "--date=raw", "--format=%an <%ae> %cn <%ce> %ad %cd").stdout.strip(), "kgate <kgate@localhost> kgate <kgate@localhost> 946684800 +0000 946684800 +0000")
        self.assertEqual(self.podgit_run("status", "--porcelain").stdout, "", "a clean worktree: the index matches the files")
        # CMD sees that repo: git works in its directory, and the Mac's real HEAD is in KGATE_HEAD
        out = done.stdout.split("\n")
        self.assertIn(head, out)
        self.assertIn("KGATE_HEAD=1234567890abcdef1234567890abcdef12345678", out)
        self.assertIn("1", [l.strip() for l in out])      # one commit; the status count line is 0

    @pruned
    def test_the_synthetic_commit_is_the_same_every_time_and_leaves_no_git_identity_in_cmds_env(self):
        self.run_sh()
        first = self.podgit_run("rev-parse", "HEAD").stdout
        done, _ = self.run_sh(argv=("sh", "-c", "env | grep -c '^GIT_\\(AUTHOR\\|COMMITTER\\)' || true"))
        self.assertEqual(self.podgit_run("rev-parse", "HEAD").stdout, first)
        self.assertIn("\n0\n", done.stdout)

    def test_a_mismatch_makes_no_commit(self):
        done, _ = self.run_sh(tree="0" * 40)
        self.assertEqual(done.returncode, 70)
        self.assertNotEqual(self.podgit_run("rev-parse", "--verify", "-q", "HEAD").returncode, 0)

    @pruned
    def test_the_jobs_own_directory_is_removed_at_the_end_pass_or_fail(self):
        for what, kw, code in (("pass", {}, 0), ("cmd fails", {"argv": ("sh", "-c", "exit 3")}, 3), ("hash mismatch", {"tree": "0" * 40}, 70),
                               ("tool mismatch", {"tools": {"x": ("1.0.0", "echo 2.0.0")}}, 71)):
            with self.subTest(what):
                done, _ = self.run_sh(**kw)
                self.assertEqual(done.returncode, code, done.stdout)
                self.assertFalse(self.job.exists(), "the job's files are gone")

    @pruned
    def test_a_dead_clients_old_job_directory_is_swept_and_a_recent_or_other_one_is_not(self):
        old, recent, other = self.tmp / "kgate-1-1", self.tmp / "kgate-2-2", self.tmp / "go-build"
        for d in (old, recent, other):
            (d / "f").parent.mkdir()
            (d / "f").write_text("x")
        two_days = __import__("time").time() - 2 * 86400
        for d in (old, other):
            os.utime(d, (two_days, two_days))
        done, _ = self.run_sh()
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(other.exists(), "only kgate-* directories are swept")

    @pruned
    def test_home_inside_the_job_directory_is_gone_for_the_next_job(self):
        home = self.job / "home"
        done, _ = self.run_sh(argv=("sh", "-c", 'mkdir -p "$HOME/.config/go" && echo x > "$HOME/.gitconfig" && echo y > "$HOME/.config/go/env"'), env={"HOME": str(home)})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertFalse(home.exists())
        done, _ = self.run_sh(argv=("sh", "-c", 'test ! -e "$HOME/.gitconfig" && test ! -e "$HOME/.config/go/env" && echo clean-home'), env={"HOME": str(home)})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("clean-home", done.stdout)

    @pruned
    def test_a_commit_that_fails_after_the_hashes_matched_is_its_own_marker_and_69_not_a_mismatch(self):
        done, _ = self.run_sh(argv=("sh", "-c", "echo SHOULD-NOT-RUN"), lock_main=True)
        self.assertEqual(done.returncode, 69, done.stdout)
        seen = self.markers(done.stdout)
        self.assertTrue(seen["commit"].startswith("FAILED git commit failed:"), done.stdout)
        self.assertNotIn("MISMATCH", done.stdout)
        self.assertNotIn("SHOULD-NOT-RUN", done.stdout)
        self.assertNotIn("running", seen)

    @pruned
    def test_no_head_on_the_mac_gives_an_empty_kgate_head(self):
        done, _ = self.run_sh(argv=("sh", "-c", 'echo "[$KGATE_HEAD]"'), head=None)
        self.assertIn("[]", done.stdout)

    # --- the cache trim (KGATE_CACHE_ROOT points the pod side's /cache at a temp dir; a pod never sets it)

    def cache_entry(self, cache, name, age, kib=2048):
        "One cache entry of about kib KiB whose files were last used age seconds ago."
        path = cache / name
        path.mkdir(parents=True)
        (path / "blob").write_bytes(b"x" * kib * 1024)
        t = time.time() - age
        os.utime(path, (t, t))
        os.utime(path / "blob", (t, t))
        return path

    def cache_file(self, parent, name, age, kib=2048):
        "One plain cache file of about kib KiB last used age seconds ago (the real caches are trimmed at file level)."
        path = parent / name
        parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * kib * 1024)
        t = time.time() - age
        os.utime(path, (t, t))
        return path

    def test_an_over_cap_cache_is_trimmed_oldest_file_first_and_the_job_still_passes(self):
        cache = self.tmp / "cache"
        old = self.cache_entry(cache / "go-build", "old", 3000)
        mid = self.cache_entry(cache / "go-build", "mid", 2000)
        new = self.cache_entry(cache / "go-build", "new", 10)
        done, _ = self.run_sh(cache_cap=3 << 20, env={"KGATE_CACHE_ROOT": str(cache)})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("over the 3072KiB cap: trimming oldest files first", done.stdout)
        self.assertRegex(done.stdout, r"removed [1-9] files in [0-9]+s, now at [0-9]+KiB \(cap 3072KiB\)")
        self.assertFalse((old / "blob").exists())
        self.assertFalse((mid / "blob").exists())
        self.assertTrue((new / "blob").exists(), "the newest file is the last to go")
        self.assertTrue((cache / "go-build").is_dir(), "the cache directory itself is never removed")
        self.assertEqual(self.markers(done.stdout)["hash"], "ok " + K.tree_hash(str(self.tree), self.files))

    @pruned
    def test_a_pnpm_store_is_trimmed_file_by_file_not_wiped_whole(self):
        "A real pnpm store holds only version directories (v3, v10, v11) over content: a trim of whole children would wipe it in one step."
        cache = self.tmp / "cache"
        blobs = cache / "pnpm-store" / "v10" / "files" / "ab"
        old = self.cache_file(blobs, "old", 3000)
        new = self.cache_file(blobs, "new", 10)
        now = time.time()
        for d in (cache / "pnpm-store", cache / "pnpm-store" / "v10", blobs):
            os.utime(d, (now, now))     # the version directories' own mtimes are the newest of all
        done, _ = self.run_sh(cache_cap=3 << 20, env={"KGATE_CACHE_ROOT": str(cache)})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertFalse(old.exists(), "the oldest file goes")
        self.assertTrue(new.exists(), "the newest file survives")
        for kept in (cache / "pnpm-store", cache / "pnpm-store" / "v10", blobs):
            self.assertTrue(kept.is_dir(), "no version or content directory is removed")
        self.assertEqual(sorted(p.name for p in cache.iterdir()), ["pnpm-store"], "nothing is written onto the claim")

    @pruned
    def test_the_pnpm_index_and_links_survive_the_trim_and_files_go_oldest_first(self):
        "pnpm 11 keeps its SQLite index at v11/index.db and whole packages in v11/links/: the trim touches only the version directories' files/ and index/ trees."
        cache = self.tmp / "cache"
        store = cache / "pnpm-store" / "v11"
        old = self.cache_file(store / "files" / "ab", "old", 3000)
        new = self.cache_file(store / "files" / "ab", "new", 10)
        index = self.cache_file(store, "index.db", 4000, kib=64)   # an old, stable store: the index is the oldest thing in it
        wal = self.cache_file(store, "index.db-wal", 4000, kib=64)
        link = self.cache_file(store / "links" / "x" / "node_modules" / "y", "pkg", 3000, kib=64)
        project = self.cache_file(store / "projects" / "p", "state", 3000, kib=64)
        # A links/ or projects/ path that merely contains a /files/ or /index/ part is still links/ or projects/ content:
        # a -path pattern's * crosses /, so it would match these and half-delete a package pnpm treats as installed.
        link_index = self.cache_file(store / "links" / "@x" / "y" / "1.0.0" / "h" / "node_modules" / "y" / "lib" / "index", "b.js", 5000, kib=64)
        project_files = self.cache_file(store / "projects" / "p" / "files", "s", 4000, kib=64)
        done, _ = self.run_sh(cache_cap=3 << 20, env={"KGATE_CACHE_ROOT": str(cache)})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertFalse(old.exists(), "the oldest files/ blob goes first")
        self.assertTrue(new.exists(), "the newest files/ blob survives")
        self.assertTrue(index.exists(), "index.db is never deleted, whatever version directory holds it")
        self.assertTrue(wal.exists(), "the -wal side file survives with it")
        self.assertTrue(link.exists(), "links/ (the global virtual store) is never touched")
        self.assertTrue(project.exists(), "projects/ is never touched")
        self.assertTrue(link_index.exists(), "a links/ path with an /index/ part is never listed")
        self.assertTrue(project_files.exists(), "a projects/ path with a /files/ part is never listed")
        self.assertTrue((store / "files" / "ab").is_dir(), "the content directory survives")

    @pruned
    def test_go_build_buckets_are_trimmed_by_file_age_not_bucket_mtime(self):
        "go-build is 256 bucket directories (00..ff) whose mtimes do not move when Go rewrites the files inside: the file ages decide."
        cache = self.tmp / "cache"
        ff_old = self.cache_file(cache / "go-build" / "ff", "old", 3000)
        ab_mid = self.cache_file(cache / "go-build" / "ab", "mid", 2000)
        new = self.cache_file(cache / "go-build" / "00", "new", 10)
        now = time.time()
        for b in ("00", "ab", "ff"):
            os.utime(cache / "go-build" / b, (now, now))    # every bucket directory's mtime is the newest of all
        done, _ = self.run_sh(cache_cap=5 << 20, env={"KGATE_CACHE_ROOT": str(cache)})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertFalse(ff_old.exists(), "the oldest file goes, whatever bucket it is in")
        self.assertTrue(ab_mid.exists())
        self.assertTrue(new.exists(), "the newest file survives")
        for b in ("00", "ab", "ff"):
            self.assertTrue((cache / "go-build" / b).is_dir(), "no bucket directory is removed")

    @pruned
    def test_an_under_cap_cache_is_left_alone(self):
        cache = self.tmp / "cache"
        keep = self.cache_entry(cache / "go-build", "keep", 3000, kib=64)
        done, _ = self.run_sh(cache_cap=8 << 30, env={"KGATE_CACHE_ROOT": str(cache)})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertTrue(keep.exists())
        self.assertNotIn("trimming", done.stdout)

    @pruned
    def test_a_cap_of_zero_disables_the_trim(self):
        cache = self.tmp / "cache"
        keep = self.cache_entry(cache / "go-build", "keep", 3000, kib=64)
        done, _ = self.run_sh(cache_cap=0, env={"KGATE_CACHE_ROOT": str(cache)})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertTrue(keep.exists())
        self.assertNotIn("trimming", done.stdout)

    def test_a_file_that_cannot_be_removed_is_skipped_and_the_job_still_passes(self):
        cache = self.tmp / "cache"
        stuck = self.cache_entry(cache / "go-build", "stuck", 3000)
        (stuck / "sub").mkdir()
        (stuck / "sub" / "blob").write_bytes(b"x" * 64 * 1024)
        (stuck / "sub").chmod(0)            # rm cannot reach into this, so this file cannot go
        free = self.cache_entry(cache / "go-build", "free", 2000)
        try:
            done, _ = self.run_sh(cache_cap=1 << 20, env={"KGATE_CACHE_ROOT": str(cache)})
        finally:
            (stuck / "sub").chmod(0o755)    # let the test's own cleanup remove what the trim could not
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertTrue((stuck / "sub" / "blob").exists(), "the undeletable file is skipped, not a failed job")
        self.assertFalse((free / "blob").exists(), "the trim goes on with the files it can remove")

    def test_a_vanished_file_is_skipped_and_the_trim_goes_on(self):
        "A file that vanished since the listing is skipped (rm -f ignores it) and the trim goes on with the rest."
        fn = re.search(r"^trim_cache\(\) \{.*?^\}", K.POD_SH, re.S | re.M).group(0)
        cache = self.tmp / "cache"
        keep = self.cache_file(cache / "go-build", "keep", 10, kib=8)
        d = str(cache / "go-build")
        script = fn + "\n" + (   # fn ends at the closing brace with no newline; keep say() on its own line
            'say() { printf "%s\\n" "$*" ; }\n'
            + 'cache_files() { printf "100 2048 /no/such/vanished\\n200 65536 %s/keep\\n" "%s" ; }\n' % (d, d)
            + "trim_cache '%s' go 4\n" % d
        )
        done = subprocess.run(["sh", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertFalse(keep.exists(), "the file that is still there goes")
        self.assertIn("over the 4KiB cap: trimming oldest files first", done.stdout)
        self.assertIn("removed 1 files", done.stdout, "the vanished file is not counted as removed")

    def test_a_cache_still_over_cap_after_the_trim_is_logged(self):
        "index.db, links/ and projects/ can exceed the cap on their own: the trim logs what is left instead of failing."
        fn = re.search(r"^trim_cache\(\) \{.*?^\}", K.POD_SH, re.S | re.M).group(0)
        cache = self.tmp / "cache"
        keep = self.cache_file(cache / "go-build", "keep", 10, kib=8)
        d = str(cache / "go-build")
        script = fn + "\n" + (   # fn ends at the closing brace with no newline; keep say() on its own line
            'say() { printf "%s\\n" "$*" ; }\n'
            + "cache_files() { : ; }\n"   # nothing is trimmable: the listing is empty
            + "trim_cache '%s' go 4\n" % d
        )
        done = subprocess.run(["sh", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertTrue(keep.exists())
        self.assertRegex(done.stdout, r"still over cap: [0-9]+KiB not trimmable")

    @pruned
    def test_a_failed_trim_never_fails_the_job(self):
        "rm cannot delete from a directory this user cannot write: the trim removes nothing, says so, and the job passes."
        cache = self.tmp / "cache"
        stuck_dir = cache / "go-build" / "ff"
        stuck = self.cache_file(stuck_dir, "stuck", 3000)
        stuck_dir.chmod(0o555)
        try:
            done, _ = self.run_sh(cache_cap=1 << 20, env={"KGATE_CACHE_ROOT": str(cache)})
        finally:
            stuck_dir.chmod(0o755)      # let the test's own cleanup remove what the trim could not
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertTrue(stuck.exists(), "the undeletable file is still there")
        self.assertRegex(done.stdout, r"removed nothing in [0-9]+s, still at [0-9]+KiB \(cap 1024KiB\)")
        self.assertEqual(self.markers(done.stdout)["hash"], "ok " + K.tree_hash(str(self.tree), self.files))

    @pruned
    def test_no_cache_cap_line_and_no_trim_without_one(self):
        cache = self.tmp / "cache"
        keep = self.cache_entry(cache / "go-build", "keep", 3000, kib=64)
        done, _ = self.run_sh(env={"KGATE_CACHE_ROOT": str(cache)})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertTrue(keep.exists())
        self.assertNotIn("trimming", done.stdout)


SUB_SHA = "1" * 40


def add_uninitialised_submodule(repo, path, sha=SUB_SHA):
    """A gitlink in the index with only an empty directory in the tree: what a clone without --recurse-submodules leaves."""
    git(repo, "update-index", "--add", "--cacheinfo", "160000,%s,%s" % (sha, path))
    (Path(repo) / path).mkdir(parents=True, exist_ok=True)


def add_initialised_submodule(repo, path, tmp):
    """A real submodule, checked out, from an invented local repo."""
    src = Path(tmp) / ("src-" + path.replace("/", "-"))
    src.mkdir()
    git(src, "init", "-q")
    (src / "lib.txt").write_text("library\n")
    git(src, "add", "-A")
    git(src, "commit", "-q", "-m", "lib")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(src), path)


class Submodules(unittest.TestCase):
    """A submodule (a gitlink in the index) is left out of the file list, the tar and the tree hash; any other directory in the list is refused."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ksm-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        (self.repo / "a.txt").write_text("a\n")
        (self.repo / "run.sh").write_text("#!/bin/sh\n")
        (self.repo / "run.sh").chmod(0o755)
        os.symlink("a.txt", self.repo / "link")
        (self.repo / "pkg").mkdir()
        (self.repo / "pkg" / "b.txt").write_text("b\n")

    def listing(self):
        skipped = []
        wt, common, files = K.worktree(str(self.repo), skipped)
        return files, skipped

    def git_hash(self, files):
        """The tree hash by git itself: a throwaway index holding exactly `files`."""
        env = {**os.environ, "GIT_INDEX_FILE": str(self.tmp / "idx")}
        run = lambda *a, **kw: subprocess.run(["git", "-c", "core.autocrlf=false", *a], cwd=self.repo, env=env, check=True, stdout=subprocess.PIPE, **kw).stdout
        run("update-index", "--add", "-z", "--stdin", input=b"".join(os.fsencode(f) + b"\0" for f in files))
        return run("write-tree").decode().strip()

    def test_an_uninitialised_submodule_is_skipped(self):
        add_uninitialised_submodule(self.repo, "vendor/lib")
        add_uninitialised_submodule(self.repo, "other")
        git(self.repo, "add", "-A")
        files, skipped = self.listing()
        self.assertEqual(skipped, ["other", "vendor/lib"])
        self.assertEqual(sorted(files), ["a.txt", "link", "pkg/b.txt", "run.sh"])

    @pruned
    def test_an_initialised_submodule_is_skipped_with_its_files(self):
        add_initialised_submodule(self.repo, "vendor/lib", self.tmp)
        git(self.repo, "add", "-A")
        self.assertTrue((self.repo / "vendor/lib/lib.txt").exists())
        files, skipped = self.listing()
        self.assertEqual(skipped, ["vendor/lib"])
        self.assertFalse([f for f in files if f.startswith("vendor/lib")], files)
        self.assertIn(".gitmodules", files)   # a plain tracked file: it ships

    @pruned
    def test_a_directory_that_is_not_a_submodule_is_still_refused(self):
        nested = self.repo / "nested"
        nested.mkdir()
        git(nested, "init", "-q")
        (nested / "x.txt").write_text("x\n")
        git(nested, "add", "-A")
        git(nested, "commit", "-q", "-m", "x")   # an untracked nested repo: `ls-files -o` lists it as a directory, not a gitlink
        with self.assertRaises(K.Unavailable) as caught:
            self.listing()
        self.assertIn("nested", str(caught.exception))
        self.assertIn("not a submodule", str(caught.exception))

    @pruned
    def test_the_hash_is_the_same_with_the_submodule_uninitialised_initialised_or_absent(self):
        files, skipped = self.listing()
        plain = K.tree_hash(str(self.repo), files)
        self.assertEqual(plain, self.git_hash(files))      # kgate's hash is git's, with an executable file and a symlink in the tree
        add_uninitialised_submodule(self.repo, "vendor/lib")
        git(self.repo, "add", "-A")
        files, skipped = self.listing()
        self.assertEqual(skipped, ["vendor/lib"])
        self.assertEqual(K.tree_hash(str(self.repo), files), plain)
        shutil.rmtree(self.repo / "vendor/lib")
        git(self.repo, "rm", "-q", "--cached", "vendor/lib")
        git(self.repo, "reset", "-q")
        (self.repo / "vendor").rmdir()
        add_initialised_submodule(self.repo, "vendor/lib", self.tmp)
        files, skipped = self.listing()
        self.assertEqual(skipped, ["vendor/lib"])
        tracked = [f for f in files if f != ".gitmodules"]
        self.assertEqual(K.tree_hash(str(self.repo), tracked), plain)

    def test_the_hash_still_catches_a_real_change(self):
        add_uninitialised_submodule(self.repo, "vendor/lib")
        files, _ = self.listing()
        before = K.tree_hash(str(self.repo), files)
        (self.repo / "a.txt").write_text("changed\n")
        self.assertNotEqual(K.tree_hash(str(self.repo), files), before)

    @pruned
    def test_the_tar_has_no_submodule_path(self):
        add_initialised_submodule(self.repo, "vendor/lib", self.tmp)
        git(self.repo, "add", "-A")
        wt, common, files = K.worktree(str(self.repo))
        import io, tarfile
        with tarfile.open(fileobj=io.BytesIO(K.archive(wt, common, files, {}, history=False))) as tar:
            names = tar.getnames()
        self.assertIn((wt + "/a.txt").lstrip("/"), names)
        self.assertEqual([n for n in names if "vendor/lib" in n], [])

    @pruned
    def test_the_history_archive_extracts_to_a_clean_tree_with_the_same_hash(self):
        """The homelab ships .git, so the gitlinks stay in HEAD and the index: each skipped submodule gets an empty directory, and git in the pod sees nothing missing."""
        add_initialised_submodule(self.repo, "vendor/my lib", self.tmp)
        add_uninitialised_submodule(self.repo, "other")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "all")
        skipped = []
        wt, common, files = K.worktree(str(self.repo), skipped)
        self.assertEqual(skipped, ["other", "vendor/my lib"])
        out = self.tmp / "pod"
        out.mkdir()
        import io, tarfile
        with tarfile.open(fileobj=io.BytesIO(K.archive(wt, common, files, {}, history=True, skipped=skipped))) as tar:
            names = tar.getnames()
            tar.extractall(out)
        pod = out / wt.lstrip("/")
        for p in skipped:
            self.assertTrue((pod / p).is_dir() and not os.listdir(pod / p), p)
        self.assertEqual([n for n in names if "/.git/modules" in n], [], "a submodule's own repository is not shipped")
        porcelain = subprocess.run(["git", "status", "--porcelain"], cwd=pod, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual((porcelain.returncode, porcelain.stdout), (0, b""))
        self.assertEqual(subprocess.run(["git", "diff", "--quiet"], cwd=pod).returncode, 0)
        pod_files, pod_skipped = K.worktree(str(pod))[2], []
        self.assertEqual(pod_files, files)
        self.assertEqual(K.tree_hash(str(pod), pod_files), K.tree_hash(wt, files))


class Archive(unittest.TestCase):
    """What is shipped: the homelab keeps .git and the shared git folder; a kubectl cluster ships the files and the extras only."""

    def repo_and_linked(self):
        tmp = Path(tempfile.mkdtemp(prefix="ka-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        main, linked = tmp / "main", tmp / "linked"
        main.mkdir()
        git(main, "init", "-q")
        (main / "f").write_text("x\n")
        git(main, "add", "-A")
        git(main, "commit", "-q", "-m", "i")
        git(main, "worktree", "add", "-q", str(linked))
        return main, linked

    def names(self, wt, history):
        wt, common, files = K.worktree(str(wt))
        data = K.archive(wt, common, files, {"cache/x/job.sh": b"j"}, history=history)
        import io, tarfile
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            return tar.getnames(), wt, common

    @pruned
    def test_the_default_still_ships_dot_git_and_the_shared_git_folder(self):
        main, linked = self.repo_and_linked()
        names, wt, common = self.names(main, True)
        self.assertIn((wt + "/.git/HEAD").lstrip("/"), names)
        names, wt, common = self.names(linked, True)
        self.assertIn((wt + "/.git").lstrip("/"), names)
        self.assertIn((common + "/HEAD").lstrip("/"), names)

    @pruned
    def test_without_history_there_is_no_git_entry_at_all_but_the_files_and_extras(self):
        main, linked = self.repo_and_linked()
        for wt in (main, linked):
            names, root, common = self.names(wt, False)
            self.assertEqual([n for n in names if re.search(r"(^|/)\.git(/|$)", n)], [])
            self.assertIn((root + "/f").lstrip("/"), names)
            self.assertIn("cache/x/job.sh", names)

    def test_a_git_file_that_vanishes_while_it_is_read_is_left_out_not_fatal(self):
        main, linked = self.repo_and_linked()
        wt, common, files = K.worktree(str(main))
        real_listdir, real_lstat = os.listdir, os.lstat
        ghost = os.path.join(common, "t3-checkpoint-index-0000")

        def listdir(path="."):
            names = real_listdir(path)
            return names + ["t3-checkpoint-index-0000"] if os.fspath(path) == common else names

        def lstat(path, *a, **k):
            if os.fspath(path) == ghost:
                raise FileNotFoundError(2, "No such file or directory", ghost)   # listed, then deleted before tar stats it
            return real_lstat(path, *a, **k)
        with mock.patch("os.listdir", listdir), mock.patch("os.lstat", lstat):
            data = K.archive(wt, common, files, {}, history=True)
        import io, tarfile
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            names = tar.getnames()
        self.assertIn((common + "/HEAD").lstrip("/"), names)
        self.assertNotIn(ghost.lstrip("/"), names)

    @pruned
    def test_a_git_file_deleted_between_stat_and_open_is_left_out(self):
        main, linked = self.repo_and_linked()
        wt, common, files = K.worktree(str(main))
        victim = os.path.join(common, "HEAD")
        real_open = open

        def fake_open(path, *a, **k):
            if os.fspath(path) == victim:
                raise FileNotFoundError(2, "No such file or directory", victim)
            return real_open(path, *a, **k)
        with mock.patch.dict(K.__dict__, {"open": fake_open}):
            data = K.archive(wt, common, files, {}, history=True)
        import io, tarfile
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            names = tar.getnames()
        self.assertNotIn(victim.lstrip("/"), names)
        self.assertIn((common + "/config").lstrip("/"), names)

    def test_a_git_file_that_shrinks_between_stat_and_read_ships_with_the_bytes_it_had_when_read(self):
        main, linked = self.repo_and_linked()
        wt, common, files = K.worktree(str(main))
        victim = os.path.join(common, "HEAD")
        real_open = open

        def shrinking_open(path, *a, **k):
            if os.fspath(path) == victim:
                with real_open(path, "wb") as f:   # shorter than the size tar stat'ed a moment ago
                    f.write(b"x\n")
            return real_open(path, *a, **k)
        with mock.patch.dict(K.__dict__, {"open": shrinking_open}):
            data = K.archive(wt, common, files, {}, history=True)
        import io, tarfile
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            self.assertEqual(tar.extractfile(victim.lstrip("/")).read(), b"x\n")
            self.assertIn((common + "/config").lstrip("/"), tar.getnames())

    @pruned
    def test_a_git_file_over_the_read_limit_is_streamed_whole(self):
        main, linked = self.repo_and_linked()
        wt, common, files = K.worktree(str(main))
        victim = os.path.join(common, "HEAD")
        want = Path(victim).read_bytes()
        with mock.patch.dict(K.__dict__, {"GIT_FILE_READ_LIMIT": 0}):
            data = K.archive(wt, common, files, {}, history=True)
        import io, tarfile
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            self.assertEqual(tar.extractfile(victim.lstrip("/")).read(), want)

    @pruned
    def test_a_worktree_file_that_shrinks_while_it_is_read_still_fails_the_job(self):
        main, linked = self.repo_and_linked()
        wt, common, files = K.worktree(str(main))
        victim = os.path.join(wt, "f")
        with open(victim, "wb") as f:
            f.write(b"long enough to shrink\n")
        real_open = __import__("tarfile").bltn_open

        def shrinking_open(path, *a, **k):
            if os.fspath(path) == victim:
                with real_open(path, "wb") as f:
                    f.write(b"x")
            return real_open(path, *a, **k)
        with mock.patch("tarfile.bltn_open", shrinking_open):
            with self.assertRaises(OSError):
                K.archive(wt, common, files, {}, history=True)

    @pruned
    def test_a_git_folder_deleted_while_it_is_read_is_left_out_with_what_it_held(self):
        # 2026-11-16 01:51Z: a job died on `.git/worktrees/proof-main-old`, a linked worktree's folder removed between the stat and the listing
        main, linked = self.repo_and_linked()
        wt, common, files = K.worktree(str(main))
        gone = os.path.join(common, "objects", "pack-gone")
        os.makedirs(gone)
        Path(gone, "inside").write_text("x")
        real_listdir = os.listdir

        def listdir(path="."):
            if os.fspath(path) == gone:
                raise FileNotFoundError(2, "No such file or directory", gone)
            return real_listdir(path)
        with mock.patch("os.listdir", listdir):
            data = K.archive(wt, common, files, {}, history=True)
        import io, tarfile
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            names = tar.getnames()
        self.assertNotIn((gone + "/inside").lstrip("/"), names)
        self.assertIn((common + "/HEAD").lstrip("/"), names)

    def lean_repo(self):
        """A repo with a second worktree, an rr-cache entry, reflogs and metadata for two linked worktrees (own, other)."""
        main, own = self.repo_and_linked()
        tmp = main.parent
        other = tmp / "other"
        git(main, "worktree", "add", "-q", "-b", "side", str(other))
        (other / "g").write_text("y\n")
        git(other, "add", "-A")
        git(other, "commit", "-q", "-m", "side")
        common = main / ".git"
        (common / "rr-cache" / "abc").mkdir(parents=True)
        (common / "rr-cache" / "abc" / "preimage").write_text("p\n")
        # names that look like the dropped ones but are not at the top of the git folder
        git(main, "branch", "logs")
        git(main, "branch", "rr-cache-notes")
        return main, own, other

    def extracted(self, wt):
        """(names, pod root) of the history archive of `wt`, extracted under a temp root."""
        w, common, files = K.worktree(str(wt))
        data = K.archive(w, common, files, {}, history=True)
        out = self.tmp_out()
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            names = tar.getnames()
            tar.extractall(out)
        return names, out, w, common

    def tmp_out(self):
        out = Path(tempfile.mkdtemp(prefix="kal-")).resolve()
        self.addCleanup(shutil.rmtree, out, True)
        return out

    @pruned
    def test_the_shared_git_folder_leaves_out_rr_cache_reflogs_and_other_worktrees(self):
        main, own, other = self.lean_repo()
        names, out, w, common = self.extracted(own)
        c = common.lstrip("/")
        own_name = os.path.basename(gitout(own, "rev-parse", "--git-dir"))
        other_name = os.path.basename(gitout(other, "rev-parse", "--git-dir"))
        self.assertNotEqual(own_name, other_name)
        under = lambda *parts: [n for n in names if n == "/".join((c,) + parts) or n.startswith("/".join((c,) + parts) + "/")]
        self.assertEqual(under("rr-cache"), [], "rr-cache stays here")
        self.assertEqual(under("logs"), [], "reflogs stay here")
        self.assertEqual(under("worktrees", other_name), [], "another worktree's metadata stays here")
        self.assertEqual(under("worktrees", own_name, "logs"), [], "the worktree's own reflogs stay here")
        self.assertIn("%s/worktrees/%s/HEAD" % (c, own_name), names, "the shipping worktree's own metadata ships")
        self.assertIn("%s/worktrees/%s/index" % (c, own_name), names)
        for kept in ("HEAD", "config", "packed-refs", "refs/heads/logs", "refs/heads/rr-cache-notes", "refs/heads/side"):
            if os.path.exists(os.path.join(common, kept)):
                self.assertIn("%s/%s" % (c, kept), names, kept)
        self.assertTrue([n for n in names if n.startswith(c + "/objects/")], "objects ship")

    @pruned
    def test_the_main_checkout_ships_no_linked_worktree_metadata(self):
        main, own, other = self.lean_repo()
        names, out, w, common = self.extracted(main)
        dot = (w + "/.git").lstrip("/")
        self.assertEqual([n for n in names if n.startswith(dot + "/worktrees/") and n != dot + "/worktrees"], [])
        self.assertEqual([n for n in names if n == dot + "/rr-cache" or n.startswith(dot + "/rr-cache/") or n == dot + "/logs" or n.startswith(dot + "/logs/")], [])
        self.assertIn(dot + "/HEAD", names)

    def pod_git(self, out, wt, common, gitdir, *args):
        """git against the extracted copy only: the .git file of a linked worktree holds an absolute path back to the real repo, so
        the folders are named explicitly."""
        env = {**os.environ, "GIT_DIR": str(out / gitdir.lstrip("/")), "GIT_COMMON_DIR": str(out / common.lstrip("/")),
               "GIT_WORK_TREE": str(out / wt.lstrip("/"))}
        done = subprocess.run(["git", *args], cwd=out / wt.lstrip("/"), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        return done.returncode, done.stdout

    @pruned
    def test_git_in_the_pod_works_without_the_left_out_folders(self):
        main, own, other = self.lean_repo()
        for wt in (own, main):
            names, out, w, common = self.extracted(wt)
            gitdir = gitout(wt, "rev-parse", "--path-format=absolute", "--git-dir")
            self.assertTrue((out / gitdir.lstrip("/") / "HEAD").is_file())
            want = gitout(wt, "rev-parse", "HEAD")
            self.assertEqual(self.pod_git(out, w, common, gitdir, "status", "--porcelain"), (0, ""))
            self.assertEqual(self.pod_git(out, w, common, gitdir, "rev-parse", "HEAD"), (0, want + "\n"))
            self.assertEqual(self.pod_git(out, w, common, gitdir, "log", "-1", "--format=%H"), (0, want + "\n"))
            rc, merged = self.pod_git(out, w, common, gitdir, "merge-tree", "--write-tree", "HEAD", "side")
            self.assertEqual(rc, 0, merged)

    @pruned
    def test_a_worktree_file_that_vanishes_still_fails_the_job(self):
        main, linked = self.repo_and_linked()
        wt, common, files = K.worktree(str(main))
        os.unlink(os.path.join(wt, "f"))
        with self.assertRaises(FileNotFoundError):
            K.archive(wt, common, files, {}, history=True)


class RepoName(unittest.TestCase):
    """The name a job logs for its repo: the origin URL's last part without .git; the folder when there is no origin."""

    def repo(self, folder, origin=None):
        tmp = Path(tempfile.mkdtemp(prefix="krn-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = tmp / folder
        repo.mkdir()
        git(repo, "init", "-q")
        if origin is not None:
            git(repo, "remote", "add", "origin", origin)
        wt, common, _ = K.worktree(str(repo))
        return K.repo_name(wt, common)

    def test_each_url_form_gives_the_last_part(self):
        for url in ("git@github.com:cartwmic/coordinator.git", "git@github.com:cartwmic/coordinator", "https://github.com/cartwmic/coordinator.git",
                    "https://github.com/cartwmic/coordinator", "https://github.com/cartwmic/coordinator/", "ssh://git@host:2222/a/b/coordinator.git",
                    "/srv/git/coordinator.git", "/srv/git/coordinator"):
            with self.subTest(url=url):
                self.assertEqual(self.repo("some-folder", url), "coordinator")

    def test_no_origin_is_the_folder(self):
        self.assertEqual(self.repo("some-folder"), "some-folder")

    def test_a_folder_that_matches_its_origin_logs_what_it_did_before(self):
        self.assertEqual(self.repo("coordinator", "git@github.com:cartwmic/coordinator.git"), "coordinator")

    def test_an_origin_with_no_name_in_it_is_the_folder(self):
        self.assertEqual(self.repo("some-folder", "/"), "some-folder")


class QuotaWaitHold(unittest.TestCase):
    """QuotaWait's hold clock, without a cluster: the time between two kgate-hold refusals is added to the deadline, any other refusal adds none."""

    def wait(self):
        job = mock.Mock()
        job.rec, job.o.wait, job.hold_s = {}, 60, 0.0
        return K.QuotaWait(job)

    refusal = "exceeded quota: %s, requested: pods=1, used: pods=1, limited: pods=1"

    def refuse(self, qw, name, at):
        with mock.patch("time.time", return_value=at):
            return qw.refused(self.refusal % name)

    @pruned
    def test_the_time_between_two_hold_refusals_is_added_to_the_deadline(self):
        qw = self.wait()
        self.refuse(qw, K.HOLD_QUOTA, 1000)
        why, _ = self.refuse(qw, K.HOLD_QUOTA, 1030)
        self.assertEqual(qw.job.hold_s, 30)
        self.assertIn("not counted against --wait", why)

    @pruned
    def test_another_quota_adds_nothing_and_ends_a_hold_stretch(self):
        qw = self.wait()
        self.refuse(qw, "scratch-cpu", 1000)
        self.refuse(qw, "scratch-cpu", 1030)
        self.assertEqual(qw.job.hold_s, 0)
        self.refuse(qw, K.HOLD_QUOTA, 1040)
        self.refuse(qw, "scratch-cpu", 1050)   # the stretch ends: the 10 s after the last hold refusal are not held
        self.refuse(qw, K.HOLD_QUOTA, 1060)    # a new one starts here, adding nothing yet
        self.assertEqual(qw.job.hold_s, 0)


class QuotaWaitHoldRecord(unittest.TestCase):
    """The hold's own record field and the limit the timeout text states."""

    def refuse(self, qw, name, at):
        with mock.patch("time.time", return_value=at):
            return qw.refused("exceeded quota: %s, requested: pods=1, used: pods=1, limited: pods=1" % name)

    def job(self):
        job = mock.Mock()
        job.rec, job.o.wait, job.hold_s = {}, 60, 0.0
        return job

    @pruned
    def test_hold_time_is_its_own_field_apart_from_quota_wait(self):
        job = self.job()
        qw = K.QuotaWait(job)
        self.refuse(qw, "scratch-cpu", 1000)
        self.refuse(qw, K.HOLD_QUOTA, 1010)
        self.refuse(qw, K.HOLD_QUOTA, 1040)
        self.assertEqual(job.rec["hold_wait_s"], 30)
        self.assertIn("quota_wait_s", job.rec)

    @pruned
    def test_no_hold_leaves_no_hold_field(self):
        job = self.job()
        self.refuse(K.QuotaWait(job), "scratch-cpu", 1000)
        self.assertNotIn("hold_wait_s", job.rec)

    @pruned
    def test_the_create_that_goes_through_counts_the_stretch_since_the_last_hold_refusal(self):
        job = self.job()
        qw = K.QuotaWait(job)
        self.refuse(qw, K.HOLD_QUOTA, 1000)
        self.refuse(qw, K.HOLD_QUOTA, 1030)
        with mock.patch("time.time", return_value=1050):
            qw.made()
        self.assertEqual(job.hold_s, 50)
        self.assertEqual(job.rec["hold_wait_s"], 50)

    @pruned
    def test_a_look_at_a_neighbour_being_placed_neither_ends_nor_adds_to_a_hold(self):
        job = self.job()
        qw = K.QuotaWait(job)
        self.refuse(qw, K.HOLD_QUOTA, 1000)
        qw.hold_tick(None)   # "another job is being placed": neither a hold nor a look that ends it
        with mock.patch("time.time", return_value=1010):
            qw.hold_tick(True)
        self.assertEqual(job.hold_s, 10)

    def test_the_timeout_names_the_real_limit_after_a_hold(self):
        job = self.job()
        qw = K.QuotaWait(job)
        qw.msg = "exceeded quota: jobs"
        self.assertEqual(str(qw.timeout()), "quota not available within 60s: exceeded quota: jobs")
        job.hold_s = 100.4
        self.assertEqual(str(qw.timeout()), "quota not available within 160s (--wait 60s plus 100s held by the cluster): exceeded quota: jobs")


class KubectlBlack(unittest.TestCase):
    """The kubectl adapter through the real script as a process against a fake kubectl: the same contract as the homelab journeys."""
    for _name in ("kgate", "records", "calls", "op_token_checks", "op_env", "active", "add_entry", "dead_entry"):
        locals()[_name] = getattr(Black, _name)

    def launcher(self):
        # The script runs through a stub that shortens two waits (quota retry, cache grace) so the tests do not sleep.
        return stub_launcher(self.tmp, "kcl_launch.py", "import importlib.machinery, importlib.util, sys\n"
                             "loader = importlib.machinery.SourceFileLoader('kg', sys.argv[1])\n"
                             "K = importlib.util.module_from_spec(importlib.util.spec_from_loader('kg', loader))\n"
                             "loader.exec_module(K)\n"
                             "K.QUOTA_FIRST_DELAY = 0.2\n"
                             "K.CACHE_BUSY_S = 0.6\n" + getattr(self, "stub_extra", "") +
                             "sys.exit(K.main(sys.argv[2:]))\n")

    def setUp(self):
        Black.setUp(self)
        (self.bin / "kubectl").write_text(FAKE_KUBECTL)
        (self.bin / "kubectl").chmod(0o755)
        (self.home / ".kube").mkdir()
        (self.home / ".kube" / "example").write_text("apiVersion: v1\n")
        self.cmd_env = {"KGATE_SSH": ""}
        self.write_cluster()

    def write_cluster(self, name="example", roots=None, drop=(), extra="", registries='["registry.example", "other.example"]', deadline=7200):
        """~/.config/kgate/clusters/<name>.toml in the test HOME. The temp dirs of these tests are under /tmp on Linux, so that top directory is a tree root here."""
        roots = roots or sorted({"Users", "Volumes", "private", self.repo.parts[1]})
        lines = {"kind": 'kind = "kubectl"', "kubeconfig": 'kubeconfig = "~/.kube/example"', "context": 'context = "example-ctx"', "namespace": 'namespace = "jobs"',
                 "registries": "registries = " + registries, "tree_roots": "tree_roots = [%s]" % ", ".join('"%s"' % r for r in roots),
                 "user": 'user = "65532:65532"', "deadline_s": "deadline_s = %d" % deadline}
        text = "\n".join(v for k, v in lines.items() if k not in drop) + "\n[pod_labels]\n\"example.org/owner\" = \"team-a\"\n\"example.org/tier\" = \"build\"\n" \
               "[pod_annotations]\n\"example.org/evict-ok\" = \"true\"\n" + extra
        path = self.home / ".config" / "kgate" / "clusters" / (name + ".toml")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def profile(self, tools="", extra="", secrets="", memory="1Gi", image=KCL_IMAGE):
        (self.repo / "kgate.toml").write_text('cluster = "example"\nimage = "%s"\ncpu = 2\nmemory = "%s"\nmemory_limit = "2Gi"\nephemeral_storage = "5Gi"\n%s\n[tools]\n%s\n[secrets]\n%s\n'
                                              % (image, memory, extra, tools, secrets))

    def run_kgate(self, *args, env=None):
        return self.kgate(*args, host="", env={**self.cmd_env, **(env or {})})

    def kcalls(self):
        return read_jsonl(self.fake / "kcalls.jsonl")

    def kubectl_args(self):
        return [c["argv"][6:] for c in self.kcalls() if "argv" in c and c["argv"][2:3] != ["config"]]

    @pruned
    def test_passes_with_cmds_exit_code_and_returns_out(self):
        done = self.run_kgate("--", "sh", "-c", 'echo ran-in-pod; cat tracked.txt untracked.txt; echo result > "$KGATE_OUT/result.txt"')
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("ran-in-pod", done.stdout)
        self.assertIn("tracked and changed", done.stdout)          # the uncommitted change shipped
        self.assertIn("new", done.stdout)                           # the untracked file shipped
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["reason"], rec["ran"], rec["cleanup"], rec["cluster"]), (0, None, True, True, "example"))
        self.assertEqual((rec["node"], rec["image"], rec["mem"], rec["mem_limit"]), ("fake-kcl-node", KCL_IMAGE, "1Gi", "2Gi"))
        self.assertIn("kgate[%s]: hash ok %s" % (rec["id"], rec["tree"]), done.stdout)
        self.assertEqual(rec["out_files"], 1)
        self.assertEqual((self.state / "kgate" / (rec["id"] + ".out") / "result.txt").read_text(), "result\n")
        import tarfile
        with tarfile.open(self.fake / "shipped.tar") as tar:   # the pod removed its copy at the end
            files = tar.extractfile("cache/%s/files.nul" % rec["id"]).read().split(b"\0")[:-1]
        self.assertFalse((self.fake / "jobroot" / "cache" / rec["id"]).exists(), "the job's own directory is gone from /cache")
        self.assertEqual(sorted(files), [b".gitignore", b"kgate.toml", b"tracked.txt", b"untracked.txt"])  # not ignored.txt

    @pruned
    def test_a_submodule_is_skipped_with_one_line_and_the_pod_hash_matches(self):
        add_initialised_submodule(self.repo, "vendor/lib", self.tmp)
        add_uninitialised_submodule(self.repo, "other")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "submodules")
        done = self.run_kgate("--", "sh", "-c", "echo ran-ok")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("ran-ok", done.stdout)
        self.assertIn("kgate: not shipping submodules: other, vendor/lib\n", done.stdout)
        self.assertEqual(done.stdout.count("not shipping submodules"), 1)
        rec = self.records()[-1]
        self.assertIn("kgate[%s]: hash ok %s" % (rec["id"], rec["tree"]), done.stdout)   # the pod rebuilt the index from the shipped list with git: same tree
        import tarfile
        with tarfile.open(self.fake / "shipped.tar") as tar:
            files = tar.extractfile("cache/%s/files.nul" % rec["id"]).read().split(b"\0")[:-1]
        self.assertEqual([f for f in files if f.startswith(b"vendor") or f == b"other"], [])

    @pruned
    def test_a_nested_repo_that_is_not_a_submodule_is_exit_69(self):
        nested = self.repo / "nested"
        nested.mkdir()
        git(nested, "init", "-q")
        (nested / "x.txt").write_text("x\n")
        git(nested, "add", "-A")
        git(nested, "commit", "-q", "-m", "x")
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("nested", done.stdout)
        self.assertEqual(self.kubectl_args(), [], "nothing reached the cluster")

    @pruned
    def test_a_submodule_path_with_a_space_is_skipped_and_the_pod_hash_matches(self):
        add_initialised_submodule(self.repo, "vendor/my lib", self.tmp)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "submodule with a space")
        done = self.run_kgate("--", "sh", "-c", "echo ran-ok")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("ran-ok", done.stdout)
        self.assertIn("kgate: not shipping submodules: vendor/my lib\n", done.stdout)
        rec = self.records()[-1]
        self.assertIn("kgate[%s]: hash ok %s" % (rec["id"], rec["tree"]), done.stdout)
        import tarfile
        with tarfile.open(self.fake / "shipped.tar") as tar:
            files = tar.extractfile("cache/%s/files.nul" % rec["id"]).read().split(b"\0")[:-1]
        self.assertEqual([f for f in files if f.startswith(b"vendor")], [])
        self.assertIn(b".gitmodules", files)

    @pruned
    def test_a_linked_worktree_whose_common_dir_is_outside_the_allow_list_is_accepted(self):
        """The common dir is not shipped on a kubectl cluster, so only the worktree's own top directory needs an emptyDir and a place on the allow-list."""
        linked = Path(tempfile.mkdtemp(prefix="kl-", dir=os.path.expanduser("~"))).resolve() / "wt"
        self.addCleanup(shutil.rmtree, linked.parent, True)
        git(self.repo, "worktree", "add", "-q", "-b", "other", str(linked))
        if linked.parts[1] == self.repo.parts[1]:
            self.skipTest("the main repo and the worktree share a top directory here")
        self.write_cluster(roots=[linked.parts[1]])   # the main repo's top directory is not a tree root
        self.repo = linked
        done = self.run_kgate("--", "sh", "-c", "git rev-parse HEAD; test ! -e .git/commondir && echo own-repo")
        self.assertEqual(done.returncode, 0, done.stdout)
        manifest = next(c["manifest"] for c in self.kcalls() if "manifest" in c)
        mounts = [m["mountPath"] for m in manifest["items"][0]["spec"]["containers"][0]["volumeMounts"]]
        self.assertEqual(mounts, ["/" + linked.parts[1], "/cache", "/out", "/dev/shm"], "no emptyDir for the common dir's top directory (the /dev/shm mount is every pod's)")

    def mssql_profile(self, extra="", sql_image="registry.example/db/sql@sha256:" + "ee" * 32, hostnames='["db"]', image=KCL_IMAGE):
        self.profile(image=image, extra='services = ["mssql"]\nlocal_hostnames = %s\n%s\n[mssql]\nimage = "%s"\nready_s = 60\n[[image_volumes]]\nimage = "registry.example/tools/flyway@sha256:%s"\npath = "/mnt/flyway"\n'
                     % (hostnames, extra, sql_image, "ff" * 32))

    def test_mssql_runs_cmd_in_the_job_container_and_the_password_stays_out_of_every_record(self):
        self.mssql_profile()
        done = self.run_kgate("--", "sh", "-c", 'echo "host=$MSSQL_HOST pw=$MSSQL_SA_PASSWORD"')
        self.assertEqual(done.returncode, 0, done.stdout)
        manifest = next(c["manifest"] for c in self.kcalls() if "manifest" in c)
        pw = {e["name"]: e["value"] for e in manifest["items"][0]["spec"]["initContainers"][0]["env"]}["MSSQL_SA_PASSWORD"]
        self.assertIn("host=localhost pw=***", done.stdout)
        self.assertIn("SQL Server ready after", done.stdout)
        self.assertIn("peak mssql 734003200 cgroup", done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["services"], rec["service_peak_bytes"]), (0, ["mssql"], 734003200))
        self.assertIn("service_ready_s", rec)
        self.assertIn("pod_start_s", rec)
        self.assertEqual(rec["service_cpu_usec"], 4200000)
        self.assertIn("cpu mssql 4200000 usec", done.stdout)
        everything = done.stdout + (done.stderr or "") + "".join(p.read_text(errors="replace") for p in self.state.rglob("*") if p.is_file())
        self.assertNotIn(pw, everything, "the generated SA password is in the pod spec only")
        execs = [a for a in self.kubectl_args() if a[0] == "exec" and "-i" in a]
        self.assertEqual(execs[0][3:5], ["-c", "job"], "a pod with two containers: CMD goes to the job container")

    @pruned
    def test_each_job_gets_its_own_password(self):
        self.mssql_profile()
        pws = []
        for _ in range(2):
            self.run_kgate("--", "true")
            manifest = [c["manifest"] for c in self.kcalls() if "manifest" in c][-1]
            pws.append(manifest["items"][0]["spec"]["initContainers"][0]["env"][1]["value"])
        self.assertNotEqual(pws[0], pws[1])

    @pruned
    def test_a_sidecar_that_never_becomes_ready_is_69_with_its_masked_log_tail_and_cmd_not_run(self):
        self.mssql_profile()
        done = self.run_kgate("--", "sh", "-c", "echo should-not-run", env={"FAKE_POD": "mssql-crash"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("SQL Server sidecar did not become ready", done.stdout)
        self.assertIn("Login failed for user sa, password ***", done.stdout)
        self.assertNotIn("should-not-run", done.stdout)
        manifest = next(c["manifest"] for c in self.kcalls() if "manifest" in c)
        pw = manifest["items"][0]["spec"]["initContainers"][0]["env"][1]["value"]
        self.assertNotIn(pw, done.stdout + (done.stderr or ""))
        self.assertTrue(self.records()[-1]["cleanup"])
        self.assert_password_nowhere(pw, done)
        self.assertIn("password ***", self.records()[-1]["reason"])
        cancel = self.kgate("cancel", self.records()[-1]["id"], host="", env=self.cmd_env)   # reads the record back and prints it
        self.assertNotIn(pw, cancel.stdout + (cancel.stderr or ""))

    def assert_password_nowhere(self, pw, done):
        """The real generated password is in no state file (log.jsonl, the job log, the registry), nor in stdout or stderr."""
        files = {str(p.relative_to(self.state)): p.read_text(errors="replace") for p in self.state.rglob("*") if p.is_file()}
        self.assertIn("kgate/log.jsonl", files)
        for name, text in files.items():
            self.assertNotIn(pw, text, name)
        self.assertNotIn(pw, done.stdout + (done.stderr or ""))

    @pruned
    def test_a_pod_create_refusal_that_echoes_the_password_is_masked_in_the_record_and_output(self):
        self.mssql_profile()
        done = self.run_kgate("--", "true", env={"FAKE_CREATE_ECHO_PW": "1"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("could not create the pod", done.stdout)
        self.assertIn("MSSQL_SA_PASSWORD=***", done.stdout)
        self.assertIn("MSSQL_SA_PASSWORD=***", self.records()[-1]["reason"])
        pw = (self.fake / "echoed_pw").read_text()
        self.assertRegex(pw, r"^Aa1_[0-9a-f]{32}$")
        self.assert_password_nowhere(pw, done)
        cancel = self.kgate("cancel", self.records()[-1]["id"], host="", env=self.cmd_env)
        self.assertNotIn(pw, cancel.stdout + (cancel.stderr or ""))

    def test_a_password_split_across_two_pipe_reads_is_masked(self):
        pw = "Aa1_" + "0123456789abcdef" * 2
        for cut in range(1, len(pw)):
            with self.subTest(cut=cut):
                job = object.__new__(K.Job)
                job.secret, job.carry, job.console = pw, b"", False
                job.log = tempfile.TemporaryFile()
                self.addCleanup(job.log.close)
                for chunk in (b"before " + pw[:cut].encode(), pw[cut:].encode() + b" after, " + pw.encode() + b" again " + pw[:5].encode()):
                    job.emit(chunk)
                job.flush()
                job.log.seek(0)
                out = job.log.read()
                self.assertNotIn(pw.encode(), out)
                self.assertEqual(out, b"before *** after, *** again " + pw[:5].encode())

    @pruned
    def test_the_sidecar_image_and_the_volume_images_must_come_from_the_cluster_registries(self):
        self.mssql_profile(sql_image="mcr.example/db/sql@sha256:" + "ee" * 32)
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 69)
        self.assertIn("[mssql] image", done.stdout)
        self.assertIn("must come from registry.example", done.stdout)
        self.assertFalse(any("manifest" in c for c in self.kcalls()))
        self.mssql_profile()
        text = (self.repo / "kgate.toml").read_text().replace("registry.example/tools/flyway", "elsewhere.example/tools/flyway")
        (self.repo / "kgate.toml").write_text(text)
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 69)
        self.assertIn("image_volumes image", done.stdout)

    @pruned
    def test_a_registries_entry_may_be_a_host_or_a_host_and_path_prefix(self):
        self.write_cluster(registries='["registry.example/team/db"]')
        sql = lambda repo: "registry.example/%s@sha256:%s" % (repo, "ee" * 32)
        job = sql("team/db/job")
        self.mssql_profile(sql_image=sql("team/db"), image=job)              # the repository equals the entry
        self.assertEqual(self.run_kgate("--", "true").returncode, 69)   # the volume image is under tools/, not admitted
        text = (self.repo / "kgate.toml").read_text().replace("registry.example/tools/flyway", "registry.example/team/db/flyway")
        (self.repo / "kgate.toml").write_text(text)
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)         # entry + "/" prefix admits the volume, equality admits the sidecar
        self.mssql_profile(sql_image=sql("team/other"), image=job)           # a sibling repo on the same host
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 69)
        self.assertIn("[mssql] image", done.stdout)
        self.assertEqual(K.registry_admits(["h.example/a/b"], "h.example/a/bc@sha256:" + "0" * 64), False)
        self.assertEqual(K.registry_admits(["h.example"], "h.example/x/y:1"), True)

    def test_a_tagged_ref_is_admitted_by_its_repository_without_the_tag(self):
        d = "@sha256:" + "ab" * 32
        self.assertTrue(K.registry_admits(["registry.example/team/db"], "registry.example/team/db:1.2" + d))
        self.assertFalse(K.registry_admits(["registry.example/team/db"], "registry.example/team/dbx:1" + d))
        self.assertTrue(K.registry_admits(["registry.example:5000/team/db"], "registry.example:5000/team/db:1" + d))
        self.assertTrue(K.registry_admits(["registry.example:5000"], "registry.example:5000/team/db:1" + d))
        self.assertTrue(K.registry_admits(["registry.example/team/db"], "registry.example/team/db" + d))

    def test_a_ref_without_a_slash_is_a_docker_hub_image_and_is_never_admitted(self):
        d = "@sha256:" + "ab" * 32
        for entry in ("registry.example", "registry.example:5000", "db", "db:1"):
            for ref in ("registry.example" + d, "registry.example:5000" + d, "db:1" + d, "db" + d):
                with self.subTest(entry=entry, ref=ref):
                    self.assertFalse(K.registry_admits([entry], ref))
        self.assertTrue(K.registry_admits(["registry.example"], "registry.example/db" + d))   # host entry, ref under it

    @pruned
    def test_an_image_volume_may_not_cover_the_cache_out_a_tree_root_or_a_system_directory(self):
        for path in ("/cache", "/out", "/cache/x", "/Users", "/Users/me/tool", "/", "/usr", "/usr/local/bin", "/etc/x", "/bin", "/sbin", "/lib", "/lib64/x", "/proc", "/sys/x", "/dev/shm", "/./usr", "/.", "/a/../usr", "/usr/", "/a//b", "/opt/./x"):
            with self.subTest(path):
                self.mssql_profile()
                text = (self.repo / "kgate.toml").read_text().replace("/mnt/flyway", path)
                (self.repo / "kgate.toml").write_text(text)
                done = self.run_kgate("--", "true")
                self.assertEqual(done.returncode, 69, done.stdout)
                self.assertIn("image_volumes path", done.stdout)

    @pruned
    def test_a_quota_refusal_is_waited_out_then_the_job_runs(self):
        done = self.run_kgate("--wait", "60", "--", "sh", "-c", "echo ran-after-quota", env={"FAKE_QUOTA": "3"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("ran-after-quota", done.stdout)
        lines = [l for l in done.stdout.splitlines() if l.startswith("kgate: waiting for quota: ")]
        self.assertEqual(len(lines), 2, "once, and once more when the message changed (used 8 to 6)")
        self.assertIn("exceeded quota: jobs, requested: requests.cpu=2, used: requests.cpu=8, limited: requests.cpu=8", lines[0])
        self.assertIn("used: requests.cpu=6", lines[1])
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["reason"], rec["cleanup"]), (0, None, True))
        self.assertGreater(rec["quota_wait_s"], 0.3)
        self.assertEqual(int((self.fake / "creates").read_text()), 4)

    @pruned
    def test_a_quota_that_never_frees_is_69_at_the_deadline_with_the_message(self):
        done = self.run_kgate("--wait", "2", "--", "true", env={"FAKE_QUOTA": "always"})
        self.assertEqual(done.returncode, 69, done.stdout)
        rec = self.records()[-1]
        self.assertRegex(rec["reason"], r"^quota not available within 2s: exceeded quota: jobs, requested: requests.cpu=2, used: requests.cpu=\d+, limited: requests.cpu=8$")
        # --wait counts from the job's start, and the quota's own clock (quota_wait_s) from the first refusal, which comes after the start-up, the tree hash and the
        # shipping. Under load that first stretch is most of a second, so quota_wait_s is --wait minus it and can be well under --wait. What kgate promises is that it
        # does not give up before --wait has passed since the job started: duration_s is measured from that same start.
        self.assertGreaterEqual(rec["duration_s"], 2)
        self.assertGreater(rec["quota_wait_s"], 0)   # it did wait for the quota
        self.assertTrue(rec["cleanup"])

    def lift_after(self, seconds):
        lift = lambda: (self.fake / "lifted").write_text("x")
        self.assertTrue(getattr(self, "INPROC", True), "the hold lifts when the injected clock gets there: a client in a process of its own does not use it")
        self.clock.at(seconds, lift)   # the client's clock is the injected one: the hold lifts when that clock gets there

    def test_a_cluster_hold_longer_than_wait_is_waited_out_not_counted_against_it(self):
        self.lift_after(5)   # the hold lasts longer than --wait 3
        done = self.run_kgate("--wait", "3", "--", "sh", "-c", "echo ran-after-the-hold", env={"FAKE_QUOTA": "always", "FAKE_QUOTA_NAME": "kgate-hold"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("ran-after-the-hold", done.stdout)
        self.assertIn("exceeded quota: kgate-hold", done.stdout)
        self.assertIn("a cluster hold: not counted against --wait", done.stdout)

    @pruned
    def test_a_held_job_still_has_its_wait_for_a_pod_that_takes_several_polls(self):
        self.lift_after(7)   # the hold lasts longer than --wait 6; the pod then needs three reads (about 4 s) to run, as a real pod does (ContainerCreating, image pull)
        done = self.run_kgate("--wait", "6", "--", "sh", "-c", "echo ran-after-the-hold", env={"FAKE_QUOTA": "always", "FAKE_QUOTA_NAME": "kgate-hold", "FAKE_POD": "queued", "FAKE_READY_AFTER": "2"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("ran-after-the-hold", done.stdout)
        rec = self.records()[-1]
        self.assertGreaterEqual(rec["hold_wait_s"], 6)   # the whole held stretch, to the create that went through
        self.assertGreaterEqual(rec["quota_wait_s"], rec["hold_wait_s"])

    @pruned
    def test_a_held_job_whose_pod_never_starts_says_the_real_limit(self):
        self.lift_after(5)
        done = self.run_kgate("--wait", "3", "--", "true", env={"FAKE_QUOTA": "always", "FAKE_QUOTA_NAME": "kgate-hold", "FAKE_POD": "pending"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertRegex(self.records()[-1]["reason"], r"^pod did not start within \d+s \(--wait 3s plus \d+s held by the cluster\): ")

    @pruned
    def test_a_full_quota_that_is_not_a_hold_still_ends_at_wait(self):
        self.lift_after(5)
        done = self.run_kgate("--wait", "3", "--", "true", env={"FAKE_QUOTA": "always", "FAKE_QUOTA_NAME": "kgate-holdish"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertRegex(self.records()[-1]["reason"], r"^quota not available within 3s: exceeded quota: kgate-holdish, ")

    @pruned
    def test_a_request_above_the_namespace_limit_is_69_at_once_not_a_wait(self):
        done = self.run_kgate("--wait", "600", "--", "true", env={"FAKE_QUOTA": "impossible"})
        self.assertEqual(done.returncode, 69, done.stdout)
        rec = self.records()[-1]
        self.assertRegex(rec["reason"], r"^request exceeds the namespace quota: exceeded quota: jobs, requested: limits.cpu=16,requests.cpu=2")
        self.assertEqual(int((self.fake / "creates").read_text()), 1)
        self.assertLess(rec["duration_s"], 30)

    def test_a_long_real_format_quota_message_is_parsed_whole_and_waits(self):
        text = ('Error from server (Forbidden): error when creating "STDIN": pods "kgate-1794437863-45437" is forbidden: exceeded quota: jobs-quota-qqqq, requested: '
                'limits.cpu=8,limits.memory=10Gi,requests.cpu=2,requests.ephemeral-storage=8Gi, used: limits.cpu=96,limits.memory=160Gi,requests.cpu=24,requests.ephemeral-storage=100Gi, '
                'limited: limits.cpu=96,limits.memory=160Gi,requests.cpu=24,requests.ephemeral-storage=100Gi')
        self.assertGreater(len(text[text.index("exceeded quota:"):]), 300, "the message is longer than what kgate prints")
        full = " ".join(text[text.index("exceeded quota:"):].split())
        self.assertFalse(K.quota_impossible(full))
        self.assertTrue(K.quota_impossible(full[:300]), "cut at 300 characters, the last limited value reads 1 (of 100Gi): the bug this test guards")
        done = self.run_kgate("--wait", "60", "--", "sh", "-c", "echo ran-after-the-long-wait", env={"FAKE_QUOTA": "long:2"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("ran-after-the-long-wait", done.stdout)
        self.assertNotIn("request exceeds the namespace quota", done.stdout)
        shown = next(l for l in done.stdout.splitlines() if l.startswith("kgate: waiting for quota: "))
        self.assertEqual(len(shown), len("kgate: waiting for quota: ") + 300, "only what is printed is cut")
        self.assertEqual(int((self.fake / "creates").read_text()), 3)

    @pruned
    def test_a_forbidden_webhook_denial_that_says_exceeded_quota_is_not_a_wait(self):
        for text in ('Error from server (Forbidden): admission webhook "quota.example.com" denied the request: exceeded quota: jobs, requested: requests.cpu=1, used: requests.cpu=0, limited: requests.cpu=8',
                     'Error from server (Forbidden): pods "x" is forbidden: policy says exceeded quota: please ask ops'):
            with self.subTest(text[:60]):
                done = self.run_kgate("--wait", "600", "--", "true", env={"FAKE_CREATE_ERROR": text})
                self.assertEqual(done.returncode, 69, done.stdout)
                self.assertTrue(self.records()[-1]["reason"].startswith("could not create the pod: "))
                self.assertNotIn("waiting for quota", done.stdout)
                self.assertLess(self.records()[-1]["duration_s"], 30)
                (self.fake / "creates").unlink()

    @pruned
    def test_exceeded_quota_text_outside_a_forbidden_create_error_is_not_a_wait(self):
        done = self.run_kgate("--wait", "600", "--", "true", env={"FAKE_CREATE_ERROR": "error: the webhook said exceeded quota: please stop"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertTrue(self.records()[-1]["reason"].startswith("could not create the pod: "))
        self.assertEqual(int((self.fake / "creates").read_text()), 1)

    @pruned
    def test_kgate_cancel_while_the_job_waits_for_quota(self):
        env = {**os.environ, "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "FAKE": str(self.fake), "XDG_STATE_HOME": str(self.state), "KGATE_SSH": "",
               "KGATE_SSH_KEY": "/dev/null", **self.op_env(), "FAKE_QUOTA": "always"}
        self.second_client = True   # a client in a process of its own: the cancel below waits for it in real time
        proc = subprocess.Popen([*self.launcher(), "--wait", "300", "--", "true"], cwd=self.repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait(), proc.stdout.close()))
        for line in proc.stdout:
            if "waiting for quota" in line:
                break
        else:
            self.fail("the job never reached the quota wait")
        job_id = next(json.loads(p.read_text())["id"] for p in (self.state / "kgate" / "active").glob("*.json"))
        done = self.run_kgate("cancel", job_id)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(proc.wait(timeout=30), 143)
        rec = [r for r in self.records() if r["id"] == job_id][0]
        self.assertEqual((rec["exit"], rec["reason"], rec["cancelled"], rec["cleanup"], rec["cluster"]), (143, "cancelled by kgate cancel", True, True, "example"))
        self.assertIn(["delete", "pod/" + job_id, "--ignore-not-found", "--grace-period=0", "--wait=true"], self.kubectl_args())
        self.assertEqual(list((self.state / "kgate" / "active").glob("*.json")), [])

    @pruned
    def test_kgate_cancel_ends_a_client_whose_first_stop_python_dropped(self):
        """Python drops an exception raised inside a __del__, and every finished kubectl call frees a Popen whose __del__ runs. A stop that lands there is lost, and a client
        whose handler had gone deaf at that first signal ran on until its --wait was out: `kgate cancel` waited its whole --wait and gave up, the way it did in CI. Here the
        first stop is sent from inside a __del__ after the first refused create; kgate cancel then asks again until the client ends."""
        self.stub_extra = ("import os, signal\n"
                           "class Dropped:\n"
                           "    def __del__(self):\n"
                           "        os.kill(os.getpid(), signal.SIGTERM)\n"
                           "once = []\n"
                           "run = K.KubectlCluster.run\n"
                           "def run_then_lose_a_stop(self, kargs, stdin=b'', timeout=None):\n"
                           "    done = run(self, kargs, stdin, timeout)\n"
                           "    if kargs[:1] == ['create'] and not once:\n"
                           "        once.append(1)\n"
                           "        Dropped()\n"
                           "    return done\n"
                           "K.KubectlCluster.run = run_then_lose_a_stop\n")
        env = {**os.environ, "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "FAKE": str(self.fake), "XDG_STATE_HOME": str(self.state), "KGATE_SSH": "",
               "KGATE_SSH_KEY": "/dev/null", **self.op_env(), "FAKE_QUOTA": "always"}
        self.second_client = True   # a client in a process of its own: the cancel below waits for it in real time
        proc = subprocess.Popen([*self.launcher(), "--wait", "300", "--", "true"], cwd=self.repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait(), proc.stdout.close()))
        seen = ""
        for line in proc.stdout:
            seen += line
            if "waiting for quota" in line:
                break
        self.assertIsNone(proc.poll(), "the client lost the first stop and goes on waiting for quota")
        job_id = next(json.loads(p.read_text())["id"] for p in (self.state / "kgate" / "active").glob("*.json"))
        done = self.run_kgate("cancel", "--wait", "20", job_id)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(proc.wait(timeout=30), 143)
        rec = [r for r in self.records() if r["id"] == job_id][0]
        self.assertEqual((rec["exit"], rec["reason"], rec["cancelled"], rec["cleanup"]), (143, "cancelled by kgate cancel", True, True))
        self.assertEqual(list((self.state / "kgate" / "active").glob("*.json")), [])

    @pruned
    def test_any_other_create_error_is_an_immediate_69(self):
        done = self.run_kgate("--wait", "600", "--", "true", env={"FAKE_CREATE_ERROR": "1"})
        self.assertEqual(done.returncode, 69, done.stdout)
        rec = self.records()[-1]
        self.assertTrue(rec["reason"].startswith("could not create the pod: "), rec["reason"])
        self.assertEqual(rec["quota_wait_s"], 0)
        self.assertEqual(int((self.fake / "creates").read_text()), 1)
        self.assertLess(rec["duration_s"], 30)

    @pruned
    def test_without_a_refusal_the_record_has_no_wait(self):
        self.run_kgate("--", "true")
        self.assertEqual(self.records()[-1]["quota_wait_s"], 0)

    @pruned
    def test_a_kubectl_cluster_asks_for_exactly_the_cpu_it_is_given(self):   # the 4-cpu slot is the homelab's; this adapter is unchanged
        for asked in (1, 3, 6):
            shutil.rmtree(self.fake / "podgit", True)   # the fake pod keeps its repo between runs
            self.assertEqual(self.run_kgate("--cpu", str(asked), "--", "true").returncode, 0)
            c = [c["manifest"] for c in self.kcalls() if "manifest" in c][-1]["items"][0]["spec"]["containers"][0]
            env = {e["name"]: e.get("value") for e in c["env"]}
            self.assertEqual((c["resources"]["requests"]["cpu"], env["CARGO_BUILD_JOBS"]), (str(asked), str(asked)))
            self.assertEqual(self.records()[-1]["cpu"], asked)
        shutil.rmtree(self.fake / "podgit", True)
        self.assertNotIn("raised", self.run_kgate("--cpu", "1", "--", "true").stdout)

    @pruned
    def test_cpu_limit_sizes_the_burst_and_the_build_jobs_not_the_request(self):
        self.profile(extra="cpu_limit = 5")
        self.assertEqual(self.run_kgate("--", "true").returncode, 0)
        c = next(c["manifest"] for c in self.kcalls() if "manifest" in c)["items"][0]["spec"]["containers"][0]
        self.assertEqual((c["resources"]["requests"]["cpu"], c["resources"]["limits"]["cpu"]), ("2", "5"))
        env = {e["name"]: e.get("value") for e in c["env"]}
        self.assertEqual((env["GOMAXPROCS"], env["MAKEFLAGS"], env["CARGO_BUILD_JOBS"], env["RAYON_NUM_THREADS"]), ("5", "-j5", "5", "5"))
        self.assertEqual((self.records()[-1]["cpu"], self.records()[-1]["cpu_limit"]), (2, 5))

    @pruned
    def test_a_kubectl_pod_line_names_a_set_cpu_limit_and_never_a_priority_class(self):   # the cluster's own policy decides the class there
        self.profile(extra="cpu_limit = 5")
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("%s limit, 5 cpu limit\n" % K.plus_mem("2Gi", K.DEFAULT_SHM), done.stdout)
        self.assertIsNone(self.records()[-1]["priority_class"])

    @pruned
    def test_KGATE_PRIORITY_CLASS_is_refused_on_a_kubectl_cluster_like_the_profile_key(self):
        done = self.run_kgate("--", "true", env={"KGATE_PRIORITY_CLASS": "kgate-main"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("KGATE_PRIORITY_CLASS is for the homelab only", self.records()[-1]["reason"])

    def test_a_kubectl_cluster_gets_no_default_tmpdir_folder(self):   # its quota is its own; the homelab default is not pushed onto it
        self.assertEqual(self.run_kgate("--", "true").returncode, 0)
        pod = next(c["manifest"] for c in self.kcalls() if "manifest" in c)["items"][0]["spec"]
        self.assertNotIn("scratch", [v["name"] for v in pod["volumes"]])
        self.assertNotIn("TMPDIR", [e["name"] for e in pod["containers"][0]["env"]])
        self.assertEqual(pod["containers"][0]["resources"]["requests"]["memory"], K.plus_mem("1Gi", K.DEFAULT_SHM))
        self.assertIsNone(self.records()[-1]["scratch_tmpfs"])

    @pruned
    def test_the_record_carries_the_effective_cpu_limit_even_when_it_defaults(self):
        self.run_kgate("--", "true")
        self.assertEqual((self.records()[-1]["cpu"], self.records()[-1]["cpu_limit"]), (2, 2))

    @pruned
    def test_a_cpu_limit_below_the_request_is_refused(self):
        self.profile(extra="cpu_limit = 1")
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("cpu_limit (1) must be at least cpu (2)", self.records()[-1]["reason"])
        self.assertFalse(any("manifest" in c for c in self.kcalls()))

    @pruned
    def test_the_archive_has_no_git_entries_and_the_pod_builds_the_repo(self):
        done = self.run_kgate("--", "sh", "-c", "git rev-parse HEAD; echo KGATE_HEAD=$KGATE_HEAD")
        self.assertEqual(done.returncode, 0, done.stdout)
        import tarfile
        with tarfile.open(self.fake / "shipped.tar") as tar:
            names = tar.getnames()
        self.assertEqual([n for n in names if re.search(r"(^|/)\.git(/|$)", n)], [])
        self.assertTrue(any(n.endswith("/tracked.txt") for n in names))
        rec = self.records()[-1]
        self.assertIn("KGATE_HEAD=" + rec["head"], done.stdout)
        self.assertIn("kgate[%s]: hash ok %s" % (rec["id"], rec["tree"]), done.stdout)
        podhead = subprocess.run(["git", "--git-dir", str(self.fake / "podgit"), "rev-parse", "HEAD^{tree}"], stdout=subprocess.PIPE, text=True).stdout.strip()
        self.assertEqual(podhead, rec["tree"])
        self.assertTrue((self.repo / ".git").is_dir(), "the Mac-side repo was only set aside by the fake pod")

    @pruned
    def test_home_is_per_job_and_a_file_one_job_writes_there_is_gone_in_the_next(self):
        self.profile(extra='cache_pvc = "example-cache"')
        first = self.run_kgate("--", "sh", "-c", 'echo secret > "$HOME/.npmrc"; echo "HOME=$HOME"')
        self.assertEqual(first.returncode, 0, first.stdout)
        second = self.run_kgate("--", "sh", "-c", 'test ! -e "$HOME/.npmrc" && echo clean-home; echo "HOME=$HOME"')
        self.assertEqual(second.returncode, 0, second.stdout)
        self.assertIn("clean-home", second.stdout)
        ids = [r["id"] for r in self.records()[-2:]]
        homes = [next(e["value"] for e in m["manifest"]["items"][0]["spec"]["containers"][0]["env"] if e["name"] == "HOME") for m in self.kcalls() if "manifest" in m]
        self.assertEqual(homes, ["/cache/%s/home" % i for i in ids])
        env = {e["name"]: e["value"] for e in next(m for m in self.kcalls() if "manifest" in m)["manifest"]["items"][0]["spec"]["containers"][0]["env"] if "value" in e}
        self.assertTrue(all(env[k].startswith("/cache/") and not env[k].startswith("/cache/kgate-") for k in ("GOCACHE", "GOMODCACHE", "npm_config_cache", "npm_config_store_dir")), "only the caches are on the disk")

    @pruned
    def test_a_kubectl_profile_that_sets_no_shm_still_gets_a_default_dev_shm_counted_in_the_pods_memory(self):
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        pod = next(c["manifest"] for c in self.kcalls() if "manifest" in c)["items"][0]
        self.assertIn({"name": "shm", "emptyDir": {"medium": "Memory", "sizeLimit": K.DEFAULT_SHM}}, pod["spec"]["volumes"])
        c = pod["spec"]["containers"][0]
        self.assertIn({"name": "shm", "mountPath": "/dev/shm"}, c["volumeMounts"])
        self.assertEqual((c["resources"]["requests"]["memory"], c["resources"]["limits"]["memory"]), (K.plus_mem("1Gi", K.DEFAULT_SHM), K.plus_mem("2Gi", K.DEFAULT_SHM)))

    @pruned
    def test_a_profile_with_cache_pvc_sends_the_claim_and_fsgroup(self):
        self.profile(extra='cache_pvc = "example-cache"')
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        pod = next(c["manifest"] for c in self.kcalls() if "manifest" in c)["items"][0]
        self.assertIn({"name": "cache", "persistentVolumeClaim": {"claimName": "example-cache"}}, pod["spec"]["volumes"])
        self.assertEqual((pod["spec"]["securityContext"]["fsGroup"], pod["spec"]["securityContext"]["fsGroupChangePolicy"]), (65532, "OnRootMismatch"))

    @pruned
    def test_cache_pvc_on_a_homelab_profile_is_refused_before_anything_is_created(self):
        (self.repo / "kgate.toml").write_text('image = "%s"\ncache_pvc = "example-cache"\n' % DIGEST)
        done = self.kgate("--", "true", host="fake")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("cache_pvc is for a profile with cluster", self.records()[-1]["reason"])
        self.assertFalse(any(c["kubectl"][0] == "create" for c in self.calls()))

    @pruned
    def test_a_job_queued_on_capacity_keeps_waiting_with_the_cache_and_does_not_fall_back(self):
        self.profile(extra='cache_pvc = "example-cache"')
        done = self.run_kgate("--wait", "60", "--", "sh", "-c", "echo ran-after-the-wait", env={"FAKE_POD": "queued"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("kgate: waiting for the pod: Unschedulable", done.stdout)
        self.assertNotIn("cache in use", done.stdout)
        self.assertEqual(int((self.fake / "creates").read_text()), 1, "the same pod throughout")
        self.assertEqual(self.records()[-1]["cache"], "pvc")

    def test_a_job_whose_claim_is_held_by_another_runs_cold_without_it(self):
        self.profile(extra='cache_pvc = "example-cache"')
        done = self.run_kgate("--wait", "60", "--", "sh", "-c", "echo ran-cold", env={"FAKE_POD": "rwop"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(done.stdout.count("cache in use by another job; running without it"), 1)
        self.assertIn("ran-cold", done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["cache"], rec["exit"], rec["reason"], rec["cleanup"]), ("fallback", 0, None, True))
        creates = [c["manifest"]["items"][0] for c in self.kcalls() if "manifest" in c]
        self.assertEqual(len(creates), 2)
        vols = lambda pod: [v for v in pod["spec"]["volumes"] if v["name"] == "cache"]
        self.assertEqual(vols(creates[0]), [{"name": "cache", "persistentVolumeClaim": {"claimName": "example-cache"}}])
        self.assertEqual(vols(creates[1]), [{"name": "cache", "emptyDir": {}}])
        self.assertNotIn("fsGroup", creates[1]["spec"]["securityContext"])
        self.assertEqual(creates[0]["metadata"]["name"], creates[1]["metadata"]["name"])
        deletes = [a for a in self.kubectl_args() if a[0] == "delete" and a[1] == "pod/" + rec["id"]]
        self.assertGreaterEqual(len(deletes), 2, "deleted before the cold pod, and again at the end")

    @pruned
    def test_a_brief_hold_shorter_than_the_grace_keeps_the_cache(self):
        self.profile(extra='cache_pvc = "example-cache"')
        done = self.run_kgate("--wait", "60", "--", "sh", "-c", "echo ran-warm", env={"FAKE_POD": "rwop-gone"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("cache in use", done.stdout)
        self.assertEqual(self.records()[-1]["cache"], "pvc")
        self.assertEqual(int((self.fake / "creates").read_text()), 1)

    @pruned
    def test_the_record_says_cache_none_without_cache_pvc_and_pvc_with_it(self):
        self.run_kgate("--", "true")
        self.assertEqual(self.records()[-1]["cache"], "none")
        self.profile(extra='cache_pvc = "example-cache"')
        self.run_kgate("--", "true")
        self.assertEqual(self.records()[-1]["cache"], "pvc")

    @pruned
    def test_a_missing_claim_is_69_at_once_with_a_clear_reason_and_the_pod_is_deleted(self):
        self.profile(extra='cache_pvc = "example-cache"')
        done = self.run_kgate("--wait", "600", "--", "true", env={"FAKE_POD": "noclaim"})
        self.assertEqual(done.returncode, 69, done.stdout)
        rec = self.records()[-1]
        self.assertRegex(rec["reason"], r'^the cache claim example-cache does not exist in jobs \(cache_pvc in the profile\)')
        self.assertTrue(rec["cleanup"])
        self.assertLess(rec["duration_s"], 30)

    @pruned
    def test_it_only_ever_talks_to_the_cluster_through_the_one_kubeconfig_and_never_to_homelab(self):
        self.run_kgate("--", "true")
        self.assertTrue(self.kcalls())
        for c in (c for c in self.kcalls() if "argv" in c):
            self.assertEqual(c["argv"][:6], ["--kubeconfig", str(self.home / ".kube" / "example"), "--context", "example-ctx", "-n", "jobs"])
        self.assertEqual(self.calls(), [], "no ssh to the homelab")
        self.assertEqual(self.op_token_checks(), [], "no 1Password read")
        self.assertFalse(any("secret" in " ".join(a) for a in self.kubectl_args()), "the Role has no Secrets")

    @pruned
    def test_the_pod_sent_is_the_cluster_pod_and_nothing_else(self):
        self.run_kgate("--", "true")
        manifest = next(c["manifest"] for c in self.kcalls() if "manifest" in c)
        self.assertEqual([i["kind"] for i in manifest["items"]], ["Pod"])
        pod = manifest["items"][0]
        self.assertEqual(pod["metadata"]["labels"]["example.org/owner"], "team-a")
        self.assertEqual(pod["spec"]["activeDeadlineSeconds"], 7200)
        c = pod["spec"]["containers"][0]
        self.assertEqual(c["resources"]["requests"], {"cpu": "2", "memory": K.plus_mem("1Gi", K.DEFAULT_SHM), "ephemeral-storage": "5Gi"})
        self.assertEqual(c["resources"]["limits"], {"cpu": "2", "memory": K.plus_mem("2Gi", K.DEFAULT_SHM), "ephemeral-storage": "5Gi"})
        top = "/" + str(self.repo).lstrip("/").split("/")[0]
        self.assertIn({"name": "tree0", "mountPath": top}, c["volumeMounts"])
        self.assertEqual(pod["spec"]["securityContext"]["runAsUser"], 65532)

    @pruned
    def test_cmd_failure_is_cmds_exit_code_not_69(self):
        done = self.run_kgate("--", "sh", "-c", "echo boom; exit 3")
        self.assertEqual(done.returncode, 3, done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["reason"], rec["ran"], rec["cleanup"]), (3, None, True, True))

    @pruned
    def test_out_comes_back_even_when_cmd_fails(self):
        done = self.run_kgate("--", "sh", "-c", 'echo trace > "$KGATE_OUT/trace.txt"; exit 1')
        self.assertEqual(done.returncode, 1)
        self.assertEqual((self.state / "kgate" / (self.records()[-1]["id"] + ".out") / "trace.txt").read_text(), "trace\n")

    @pruned
    def test_the_pod_is_deleted_and_only_the_pod(self):
        self.run_kgate("--", "true")
        rec = self.records()[-1]
        self.assertIn(["delete", "pod/" + rec["id"], "--ignore-not-found", "--grace-period=0", "--wait=true"], self.kubectl_args())

    @pruned
    def test_tree_hash_mismatch_is_69_and_cmd_does_not_run(self):
        done = self.run_kgate("--", "sh", "-c", "echo SHOULD-NOT-RUN", env={"FAKE_TAMPER": str(self.repo / "tracked.txt")})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertNotIn("SHOULD-NOT-RUN", done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["ran"], rec["cleanup"]), (69, False, True))
        self.assertRegex(rec["reason"], r"^tree hash differs: expected=[0-9a-f]{40} found=[0-9a-f]{40} \(CMD not run\)$")

    def test_wrong_tool_version_is_69_with_tool_expected_and_found(self):
        self.profile(tools='go = { version = "9.9.9", cmd = "echo go version go1.25.12" }')
        done = self.run_kgate("--", "sh", "-c", "echo SHOULD-NOT-RUN")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertNotIn("SHOULD-NOT-RUN", done.stdout)
        self.assertIn('tool version differs: tool=go expected=9.9.9 found="go version go1.25.12"', self.records()[-1]["reason"])

    @pruned
    def test_right_tool_version_passes(self):
        self.profile(tools='go = { version = "1.25.12", cmd = "echo go version go1.25.12" }')
        self.assertEqual(self.run_kgate("--", "true").returncode, 0)

    def test_the_peak_comes_back_in_the_record(self):
        (self.fake / "cg").mkdir()
        (self.fake / "cg" / "memory.peak").write_text("4242\n")
        done = self.run_kgate("--", "true", env={"KGATE_CGROUP": str(self.fake / "cg")})
        self.assertEqual(done.returncode, 0, done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["peak_bytes"], rec["peak_source"]), (4242, "cgroup"))

    def test_cpu_and_run_time_come_back_in_the_record(self):
        (self.fake / "cg").mkdir()
        (self.fake / "cg" / "cpu.stat").write_text("usage_usec 3141592\nuser_usec 3000000\nsystem_usec 141592\n")
        # real-clock: run_s is the wall time of the command alone; only a command that takes time tells it apart from the pod wait.
        done = self.run_kgate("--", "sleep", "1", env={"KGATE_CGROUP": str(self.fake / "cg")})
        self.assertEqual(done.returncode, 0, done.stdout)
        rec = self.records()[-1]
        self.assertEqual(rec["cpu_usec"], 3141592)
        self.assertTrue(1.0 <= rec["run_s"] < rec["duration_s"], rec)
        self.assertIn("pod_start_s", rec)
        self.assertNotEqual(rec["run_s"], rec["pod_start_s"], "run_s is the command alone; pod_start_s is the wait for the pod")

    def test_cpu_is_null_in_the_record_when_cpu_stat_cannot_be_read(self):
        (self.fake / "cg").mkdir()
        done = self.run_kgate("--", "true", env={"KGATE_CGROUP": str(self.fake / "cg")})
        self.assertEqual(done.returncode, 0, done.stdout)
        rec = self.records()[-1]
        self.assertIn("cpu_usec", rec)
        self.assertIsNone(rec["cpu_usec"])
        self.assertIsInstance(rec["run_s"], float)

    # --- refusals: all exit 69 before anything is created

    def refused(self, why, *args, env=None):
        done = self.run_kgate(*args, "--", "true", env=env)
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn(why, self.records()[-1]["reason"])
        self.assertFalse(any("manifest" in c for c in self.kcalls()), "nothing was created")
        return done

    @pruned
    def test_a_profile_with_secrets_is_refused(self):
        self.profile(secrets='TOK = "op://developer/item/password"')
        self.refused("cannot have [secrets]")
        self.assertEqual(self.op_token_checks(), [])

    @pruned
    def test_an_image_from_another_registry_is_refused(self):
        self.profile(image="ghcr.io/cartwmic/kgate@sha256:" + "ab" * 32)
        self.refused("must come from registry.example")

    @pruned
    def test_an_image_that_is_not_pinned_by_digest_is_refused(self):
        self.profile(image="registry.example/ci/runner:20261019")
        self.refused("pinned by digest")

    @pruned
    def test_a_root_user_is_refused(self):
        self.profile(extra='user = "0:0"')
        self.refused("non-root")

    @pruned
    def test_a_refused_profile_is_recorded_under_its_cluster_and_never_reaches_for_the_homelab(self):
        for what, setup, args in (("secrets", lambda: self.profile(secrets='TOK = "op://developer/item/password"'), ()),
                                  ("image", lambda: self.profile(image="ghcr.io/cartwmic/kgate@sha256:" + "ab" * 32), ()),
                                  ("unpinned", lambda: self.profile(image="registry.example/x:1"), ()),
                                  ("root", lambda: self.profile(extra='user = "0:0"'), ()),
                                  ("node", self.profile, ("--node", "n1"))):
            with self.subTest(what):
                setup()
                done = self.kgate(*args, "--", "true", host="fake")   # a homelab host is set: it must not be used
                self.assertEqual(done.returncode, 69, done.stdout)
                self.assertEqual(self.records()[-1]["cluster"], "example")
                self.assertEqual(self.calls(), [], "no ssh to the homelab")
                self.assertFalse(any("manifest" in c for c in self.kcalls()))

    @pruned
    def test_node_pinning_is_refused(self):
        self.refused("does not take --node", "--node", "somewhere")

    @pruned
    def test_a_missing_kubeconfig_is_69_and_names_the_one_time_setup(self):
        (self.home / ".kube" / "example").unlink()
        done = self.refused("kgate cluster-setup example --from-context example-ctx")
        self.assertIn("for cluster example is missing", done.stdout)
        self.assertEqual(self.kcalls(), [], "no kubectl ran")

    @pruned
    def test_unreachable_or_signed_out_is_69_with_the_login_hint_and_kubectls_message(self):
        for mode, msg in (("error", "error: You must be logged in to the server (Unauthorized)"), ("no", "no")):
            with self.subTest(mode):
                done = self.refused("sign in to it", env={"FAKE_CANI": mode})
                self.assertIn("context example-ctx", self.records()[-1]["reason"])
                self.assertIn(msg, self.records()[-1]["reason"])
                self.assertIn("kubectl: " + msg, done.stdout)

    @pruned
    def test_nothing_runs_here_when_the_cluster_is_unreachable(self):
        done = self.run_kgate("--", "sh", "-c", "echo RAN-HERE > ran-here.txt", env={"FAKE_CANI": "error"})
        self.assertEqual(done.returncode, 69)
        self.assertFalse((self.repo / "ran-here.txt").exists())

    def path_without(self, *missing):
        """A PATH directory with the tools the pod's own shell needs, minus `missing`: an image that lacks them."""
        d = self.tmp / ("bin-without-" + "-".join(missing))
        d.mkdir(exist_ok=True)
        for name in ("sh", "command", "printf", "tar", "git", "true"):
            found = shutil.which(name)
            if found and name not in missing and not (d / name).exists():
                (d / name).symlink_to(found)
        return str(d)

    @pruned
    def test_an_image_without_git_or_tar_is_69_with_a_clear_reason_not_a_mismatch(self):
        for tool in ("git", "tar"):
            with self.subTest(tool):
                done = self.run_kgate("--", "sh", "-c", "echo SHOULD-NOT-RUN", env={"FAKE_POD_PATH": self.path_without(tool)})
                self.assertEqual(done.returncode, 69, done.stdout)
                self.assertNotIn("SHOULD-NOT-RUN", done.stdout)
                rec = self.records()[-1]
                self.assertEqual(rec["reason"], "image lacks %s; kgate's pod side needs git, tar and sh (CMD not run)" % tool)
                self.assertNotIn("MISMATCH", done.stdout)
                self.assertFalse(rec["ran"])
                self.assertTrue(rec["cleanup"])

    @pruned
    def test_an_image_without_a_shell_is_69_naming_sh(self):
        done = self.run_kgate("--", "true", env={"FAKE_NO_SH": "1"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertEqual(self.records()[-1]["reason"], "image lacks sh; kgate's pod side needs git, tar and sh (CMD not run)")
        self.assertTrue(self.records()[-1]["cleanup"])

    def test_the_tool_check_runs_before_the_unpack_so_a_missing_tool_never_reaches_the_hash(self):
        script = K.KubectlCluster(dict(KCFG)).exec_script("kgate-1-2")
        self.assertLess(script.index("command -v"), script.index("tar -xf -"))
        self.assertIn("exit 69", script)

    @pruned
    def test_a_pod_that_never_gets_a_node_is_69_after_wait(self):
        done = self.run_kgate("--wait", "1", "--", "true", env={"FAKE_POD": "pending"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertRegex(self.records()[-1]["reason"], r"^pod did not start within 1s: Unschedulable 0/3 nodes fit")
        self.assertTrue(self.records()[-1]["cleanup"])

    # --- records, cancel, setup

    @pruned
    def test_the_record_says_which_cluster_ran_it(self):
        self.run_kgate("--", "true")
        self.assertEqual(self.records()[-1]["cluster"], "example")
        (self.repo / "kgate.toml").write_text('image = "%s"\n' % DIGEST)
        self.kgate("--", "true")
        self.assertEqual(self.records()[-1]["cluster"], "homelab")

    @pruned
    def test_cancel_of_a_dead_kubectl_cluster_client_deletes_only_its_pod(self):
        job_id = "kgate-1700000009-999"
        corpse = live_client(self)
        start, command = K.proc_identity(corpse.pid)
        (self.state / "kgate" / "active").mkdir(parents=True)
        (self.state / "kgate" / "active" / (job_id + ".json")).write_text(json.dumps({
            "id": job_id, "job": "rw-1", "pid": corpse.pid, "pidns": K.pid_namespace(), "start": start, "proc_cmd": command, "cwd": str(self.repo),
            "argv": ["kgate", "--", "x"], "cmd": "x", "node": None, "cluster": "example"}))
        corpse.kill()
        corpse.wait()
        done = self.run_kgate("cancel", job_id)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn(["delete", "pod/" + job_id, "--ignore-not-found", "--grace-period=0", "--wait=true"], self.kubectl_args())
        self.assertEqual(self.calls(), [], "no ssh")
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["cluster"], rec["cleanup"], rec["cancelled"]), (143, "example", True, True))

    @pruned
    def test_a_starting_job_ends_the_job_on_its_cluster_whose_client_is_gone(self):
        self.dead_entry("kgate-1700000009-999", "rw-1", cluster="example")
        self.dead_entry("kgate-1700000008-888", "rw-2")                       # a homelab job: not this cluster's to end
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(len([r for r in self.records() if r["id"] == "kgate-1700000009-999"]), 1, "the gone client's job has an end line")
        gone, = [r for r in self.records() if r["id"] == "kgate-1700000009-999"]
        self.assertEqual((gone["exit"], gone["cluster"], gone["cleanup"], gone["cancelled"], gone["reaped_by"]), (143, "example", True, True, self.records()[-1]["id"]))
        self.assertRegex(gone["reason"], r"^ended by kgate: its client \(pid \d+\) is gone$")
        args = self.kubectl_args()
        delete = ["delete", "pod/kgate-1700000009-999", "--ignore-not-found", "--grace-period=0", "--wait=true"]
        self.assertIn(delete, args)
        self.assertLess(args.index(delete), args.index(next(a for a in args if a[:1] == ["create"])), "ended before this job's own pod is created")
        self.assertNotIn("pod/kgate-1700000008-888", [x for a in args for x in a])
        self.assertTrue((self.active() / "kgate-1700000008-888.json").exists())
        self.assertFalse((self.active() / "kgate-1700000009-999.json").exists())

    @pruned
    def test_the_registry_entry_names_the_cluster_before_the_pod_exists(self):
        self.run_kgate("--", "true")
        entries = next(c["registry"] for c in self.kcalls() if "manifest" in c)
        self.assertEqual([e["cluster"] for e in entries], ["example"])

    # --- the cluster file

    def test_a_missing_cluster_file_is_69_naming_the_file_and_how_to_make_one(self):
        (self.home / ".config" / "kgate" / "clusters" / "example.toml").unlink()
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        reason = self.records()[-1]["reason"]
        self.assertIn(str(self.home / ".config" / "kgate" / "clusters" / "example.toml"), reason)
        self.assertIn("kgate cluster-setup example --from-context", reason)
        self.assertEqual(self.records()[-1]["cluster"], "example")
        self.assertEqual(self.calls(), [], "no homelab connection")
        self.assertFalse(any("manifest" in c for c in self.kcalls()))

    @pruned
    def test_a_missing_key_is_69_naming_the_file_and_the_key(self):
        for key in ("kind", "kubeconfig", "context", "namespace", "registries", "tree_roots", "user", "deadline_s"):
            with self.subTest(key):
                path = self.write_cluster(drop=(key,))
                done = self.run_kgate("--", "true")
                self.assertEqual(done.returncode, 69, done.stdout)
                self.assertIn("cluster file %s is missing the key %r" % (path, key), self.records()[-1]["reason"])
                self.assertFalse(any("manifest" in c for c in self.kcalls()))

    @pruned
    def test_an_invalid_cluster_file_is_69_with_the_key_and_the_value(self):
        for extra, bad_key in (('registries = []', "registries"), ('deadline_s = 5', "deadline_s"), ('user = "0:0"', "user"), ('kind = "ssh"', "kind"), ('tree_roots = ["/Users"]', "tree_roots")):
            with self.subTest(bad_key):
                text = self.write_cluster().read_text()
                lines = [l for l in text.splitlines() if not l.startswith(bad_key + " ")]
                (self.home / ".config" / "kgate" / "clusters" / "example.toml").write_text("\n".join([extra] + lines) + "\n")
                done = self.run_kgate("--", "true")
                self.assertEqual(done.returncode, 69, done.stdout)
                self.assertIn(bad_key, self.records()[-1]["reason"])
                self.assertIn("example.toml", self.records()[-1]["reason"])

    @pruned
    def test_an_unknown_key_in_the_cluster_file_is_refused(self):
        self.write_cluster()
        text = (self.home / ".config" / "kgate" / "clusters" / "example.toml").read_text()
        (self.home / ".config" / "kgate" / "clusters" / "example.toml").write_text('flavour = "x"\n' + text)
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("unknown keys: flavour", self.records()[-1]["reason"])

    @pruned
    def test_the_pod_labels_annotations_deadline_and_user_come_from_the_cluster_file(self):
        self.write_cluster(extra="")
        text = (self.home / ".config" / "kgate" / "clusters" / "example.toml").read_text()
        text = text.replace('deadline_s = 7200', 'deadline_s = 1800').replace('"example.org/tier\" = \"build"', '"example.org/tier" = "build"').replace("team-a", "team-b")
        text = text.replace('user = "65532:65532"', 'user = "1234:5678"')
        (self.home / ".config" / "kgate" / "clusters" / "example.toml").write_text(text)
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        pod = next(c["manifest"] for c in self.kcalls() if "manifest" in c)["items"][0]
        self.assertEqual(pod["metadata"]["labels"], {"app": "kgate", "kgate-job": self.records()[-1]["id"], "example.org/owner": "team-b", "example.org/tier": "build"})
        self.assertEqual(pod["metadata"]["annotations"], {"example.org/evict-ok": "true"})
        self.assertEqual(pod["spec"]["activeDeadlineSeconds"], 1800)
        self.assertEqual((pod["spec"]["securityContext"]["runAsUser"], pod["spec"]["securityContext"]["runAsGroup"]), (1234, 5678))

    @pruned
    def test_a_profile_user_overrides_the_cluster_users_default_but_not_root(self):
        self.profile(extra='user = "4321:8765"')
        self.assertEqual(self.run_kgate("--", "true").returncode, 0)
        pod = next(c["manifest"] for c in self.kcalls() if "manifest" in c)["items"][0]
        self.assertEqual(pod["spec"]["securityContext"]["runAsUser"], 4321)

    @pruned
    def test_the_cluster_files_default_cache_claim_is_used_unless_the_profile_names_one(self):
        self.write_cluster(extra="")
        path = self.home / ".config" / "kgate" / "clusters" / "example.toml"
        path.write_text('cache_claim_default = "default-cache"\n' + path.read_text())
        self.assertEqual(self.run_kgate("--", "true").returncode, 0)
        self.assertEqual(self.records()[-1]["cache"], "pvc")
        pod = next(c["manifest"] for c in self.kcalls() if "manifest" in c)["items"][0]
        self.assertIn({"name": "cache", "persistentVolumeClaim": {"claimName": "default-cache"}}, pod["spec"]["volumes"])
        self.profile(extra='cache_pvc = "own-cache"')
        self.assertEqual(self.run_kgate("--", "true").returncode, 0)
        pod = [c["manifest"] for c in self.kcalls() if "manifest" in c][-1]["items"][0]
        self.assertIn({"name": "cache", "persistentVolumeClaim": {"claimName": "own-cache"}}, pod["spec"]["volumes"])

    def set_cache_cap(self, line):
        """A top-level cache_cap key: prepended, because write_cluster's extra lands inside the last table."""
        path = self.write_cluster()
        path.write_text(line + path.read_text())
        return path

    @pruned
    def test_the_cache_cap_reaches_the_pod_side_in_job_sh(self):
        self.set_cache_cap('cache_cap = "4Gi"\n')
        self.assertEqual(self.run_kgate("--", "true").returncode, 0)
        with tarfile.open(self.fake / "shipped.tar") as tar:
            job_sh = next(tar.extractfile(m).read().decode() for m in tar.getmembers() if m.name.endswith("/job.sh"))
        self.assertIn("CACHE_CAP_KIB=4194304", job_sh)
        self.set_cache_cap("")
        self.assertEqual(self.run_kgate("--", "true").returncode, 0)
        with tarfile.open(self.fake / "shipped.tar") as tar:
            job_sh = next(tar.extractfile(m).read().decode() for m in tar.getmembers() if m.name.endswith("/job.sh"))
        self.assertIn("CACHE_CAP_KIB=8388608", job_sh, "the 8Gi default is applied when the cluster file sets no cache_cap")

    @pruned
    def test_a_cache_cap_of_zero_reaches_the_pod_side_as_zero(self):
        self.set_cache_cap("cache_cap = 0\n")
        self.assertEqual(self.run_kgate("--", "true").returncode, 0)
        with tarfile.open(self.fake / "shipped.tar") as tar:
            job_sh = next(tar.extractfile(m).read().decode() for m in tar.getmembers() if m.name.endswith("/job.sh"))
        self.assertIn("CACHE_CAP_KIB=0", job_sh)

    def test_an_invalid_cache_cap_is_refused_with_the_key_named(self):
        for line in ('cache_cap = "huge"\n', 'cache_cap = "8 Gi"\n', "cache_cap = -1\n", "cache_cap = true\n", "cache_cap = 1.5\n"):
            self.set_cache_cap(line)
            done = self.run_kgate("--", "true")
            self.assertEqual(done.returncode, 69, done.stdout)
            self.assertIn("cache_cap", self.records()[-1]["reason"])

    @pruned
    def test_a_cache_cap_above_the_maximum_is_refused_and_one_pib_is_accepted(self):
        for line in ('cache_cap = "16Ei"\n', 'cache_cap = "2Pi"\n', "cache_cap = %d\n" % ((1 << 50) + 1)):
            self.set_cache_cap(line)
            done = self.run_kgate("--", "true")
            self.assertEqual(done.returncode, 69, done.stdout)
            self.assertIn("cache_cap", self.records()[-1]["reason"])
        self.set_cache_cap('cache_cap = "1Pi"\n')   # exactly the maximum is accepted
        self.assertEqual(self.run_kgate("--", "true").returncode, 0)
        with tarfile.open(self.fake / "shipped.tar") as tar:
            job_sh = next(tar.extractfile(m).read().decode() for m in tar.getmembers() if m.name.endswith("/job.sh"))
        self.assertIn("CACHE_CAP_KIB=1099511627776", job_sh)

    @pruned
    def test_a_cache_cap_under_one_kib_is_refused_and_one_kib_is_accepted(self):
        "A cap under 1KiB would reach the pod side as cap // 1024 == 0 KiB and silently disable the trim."
        for line in ('cache_cap = "100m"\n', 'cache_cap = "0.5"\n', 'cache_cap = "1"\n', 'cache_cap = "1023"\n', "cache_cap = 500\n"):
            self.set_cache_cap(line)
            done = self.run_kgate("--", "true")
            self.assertEqual(done.returncode, 69, done.stdout)
            self.assertIn("cache_cap", self.records()[-1]["reason"])
            self.assertIn("under 1KiB", self.records()[-1]["reason"])
        self.set_cache_cap('cache_cap = "1Ki"\n')   # exactly 1KiB is accepted
        self.assertEqual(self.run_kgate("--", "true").returncode, 0)
        with tarfile.open(self.fake / "shipped.tar") as tar:
            job_sh = next(tar.extractfile(m).read().decode() for m in tar.getmembers() if m.name.endswith("/job.sh"))
        self.assertIn("CACHE_CAP_KIB=1", job_sh)

    @pruned
    def test_two_clusters_can_coexist_each_with_its_own_file_and_record(self):
        self.write_cluster(name="second")
        (self.repo / "kgate.toml").write_text(((self.repo / "kgate.toml").read_text()).replace('cluster = "example"', 'cluster = "second"'))
        self.assertEqual(self.run_kgate("--", "true").returncode, 0)
        self.assertEqual(self.records()[-1]["cluster"], "second")

    def test_a_cluster_name_that_is_a_path_is_refused(self):
        for name in ("../etc/x", "a/b", ".hidden"):
            with self.assertRaises(K.Unavailable, msg=name):
                K.parse_profile('cluster = "%s"' % name)

    # --- cluster-setup

    def setup_env(self):
        (self.home / ".kube" / "config").write_text("x")
        return {}

    @pruned
    def test_cluster_setup_writes_the_one_context_a_kubelogin_context_gets_azurecli_and_mode_600(self):
        self.setup_env()
        (self.home / ".kube" / "example").unlink()
        (self.home / ".config" / "kgate" / "clusters" / "example.toml").unlink()
        done = self.run_kgate("cluster-setup", "example", "--from-context", "example-ctx", "--namespace", "jobs")
        self.assertEqual(done.returncode, 0, done.stdout)
        path = self.home / ".kube" / "kgate-example"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        cfg = json.loads(path.read_text())
        self.assertEqual([c["name"] for c in cfg["contexts"]], ["example-ctx"])
        self.assertEqual(cfg["current-context"], "example-ctx")
        args = cfg["users"][0]["user"]["exec"]["args"]
        self.assertEqual(args[args.index("--login") + 1], "azurecli")
        self.assertEqual(args.count("--login"), 1)

    def test_cluster_setup_leaves_a_context_that_does_not_use_that_login_tool_alone(self):
        self.setup_env()
        (self.home / ".config" / "kgate" / "clusters" / "example.toml").unlink()   # no cluster file yet: --kubeconfig-out picks the path
        done = self.run_kgate("cluster-setup", "example", "--from-context", "example-ctx", "--kubeconfig-out", str(self.home / "out-kubeconfig"), env={"FAKE_CONFIG_TOKEN": "1"})
        self.assertEqual(done.returncode, 0, done.stdout)
        cfg = json.loads((self.home / "out-kubeconfig").read_text())
        self.assertEqual(cfg["users"][0]["user"], {"token": "fake"})
        self.assertEqual(stat.S_IMODE((self.home / "out-kubeconfig").stat().st_mode), 0o600)

    @pruned
    def test_cluster_setup_writes_a_skeleton_that_kgate_refuses_until_it_is_filled_in(self):
        self.setup_env()
        file = self.home / ".config" / "kgate" / "clusters" / "fresh.toml"
        done = self.run_kgate("cluster-setup", "fresh", "--from-context", "example-ctx", "--namespace", "ns-1")
        self.assertEqual(done.returncode, 0, done.stdout)
        text = file.read_text()
        self.assertIn('context = "example-ctx"', text)
        self.assertIn('namespace = "ns-1"', text)
        self.assertIn('kubeconfig = "~/.kube/kgate-fresh"', text)
        self.assertIn("registries = []", text)
        (self.repo / "kgate.toml").write_text((self.repo / "kgate.toml").read_text().replace('cluster = "example"', 'cluster = "fresh"'))
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("registries", self.records()[-1]["reason"])

    def test_cluster_setup_never_overwrites_an_existing_cluster_file(self):
        self.setup_env()
        file = self.home / ".config" / "kgate" / "clusters" / "example.toml"
        before = file.read_text()
        (self.home / ".kube" / "example").unlink()
        done = self.run_kgate("cluster-setup", "example", "--from-context", "example-ctx")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(file.read_text(), before)
        self.assertIn("already exists", done.stdout)

    @pruned
    def test_cluster_setup_without_the_context_is_69_and_writes_nothing(self):
        self.setup_env()
        (self.home / ".kube" / "example").unlink()
        (self.home / ".config" / "kgate" / "clusters" / "example.toml").unlink()
        done = self.run_kgate("cluster-setup", "example", "--from-context", "nope", "--kubeconfig-out", str(self.home / "out-kubeconfig"), env={"FAKE_NO_CONTEXT": "1"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertFalse((self.home / "out-kubeconfig").exists())

    @pruned
    def test_cluster_setup_writes_the_kubeconfig_the_cluster_file_names_and_the_job_then_passes_the_reachability_check(self):
        self.setup_env()
        (self.home / ".kube" / "example").unlink()
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        hint = self.records()[-1]["reason"]
        self.assertIn("kgate cluster-setup example --from-context example-ctx", hint)
        done = self.run_kgate("cluster-setup", "example", "--from-context", "example-ctx")   # the hint, as typed
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertTrue((self.home / ".kube" / "example").exists(), "written where the cluster file says")
        self.assertFalse((self.home / ".kube" / "kgate-example").exists())
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)

    @pruned
    def test_a_kubeconfig_out_that_differs_from_the_cluster_file_is_refused(self):
        self.setup_env()
        (self.home / ".kube" / "example").unlink()
        done = self.run_kgate("cluster-setup", "example", "--from-context", "example-ctx", "--kubeconfig-out", str(self.home / ".kube" / "elsewhere"))
        self.assertEqual(done.returncode, 64, done.stdout)
        self.assertIn("names kubeconfig", done.stdout)
        self.assertEqual(list((self.home / ".kube").glob("*")), [self.home / ".kube" / "config"])
        done = self.run_kgate("cluster-setup", "example", "--from-context", "example-ctx", "--kubeconfig-out", "~/.kube/example")   # the same path is fine
        self.assertEqual(done.returncode, 0, done.stdout)

    @pruned
    def test_cluster_setup_does_not_replace_a_kubeconfig_kgate_did_not_write(self):
        self.setup_env()
        target = self.home / ".kube" / "example"
        target.write_text('{"contexts": [{"name": "mine"}, {"name": "other"}], "users": []}')
        before = target.read_text()
        done = self.run_kgate("cluster-setup", "example", "--from-context", "example-ctx")
        self.assertEqual(done.returncode, 64, done.stdout)
        self.assertIn("was not written by kgate", done.stdout)
        self.assertEqual(target.read_text(), before)

    @pruned
    def test_cluster_setup_replaces_its_own_marked_one_context_file_and_not_a_marked_file_for_another_cluster(self):
        self.setup_env()
        target = self.home / ".kube" / "example"
        target.unlink()
        self.assertEqual(self.run_kgate("cluster-setup", "example", "--from-context", "example-ctx").returncode, 0)
        cfg = json.loads(target.read_text())
        self.assertEqual(cfg["preferences"]["extensions"], [{"name": "kgate", "extension": {"cluster": "example"}}])
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        again = self.run_kgate("cluster-setup", "example", "--from-context", "example-ctx")   # a re-run refreshes it
        self.assertEqual(again.returncode, 0, again.stdout)
        self.write_cluster(name="second")
        done = self.run_kgate("cluster-setup", "second", "--from-context", "example-ctx")   # same kubeconfig, marked for "example"
        self.assertEqual(done.returncode, 64, done.stdout)

    @pruned
    def test_cluster_setup_never_writes_the_users_own_kubeconfig(self):
        self.setup_env()
        own = self.home / ".kube" / "config"
        before = own.read_text()
        (self.home / ".config" / "kgate" / "clusters" / "example.toml").unlink()
        for target in (str(own), "~/.kube/config", str(self.home / ".kube" / ".." / ".kube" / "config")):
            done = self.run_kgate("cluster-setup", "example", "--from-context", "example-ctx", "--kubeconfig-out", target)
            self.assertEqual(done.returncode, 64, (target, done.stdout))
            self.assertIn("your own kubeconfig", done.stdout)
        self.assertEqual(own.read_text(), before)
        link = self.home / ".kube" / "link"
        link.symlink_to(own)
        done = self.run_kgate("cluster-setup", "example", "--from-context", "example-ctx", "--kubeconfig-out", str(link))
        self.assertEqual(done.returncode, 64, done.stdout)
        self.assertEqual(own.read_text(), before)

    @pruned
    def test_the_skeleton_is_mode_600_and_escapes_quotes_in_the_values(self):
        self.setup_env()
        (self.home / ".config" / "kgate" / "clusters" / "example.toml").unlink()
        (self.home / ".kube" / "example").unlink()
        done = self.run_kgate("cluster-setup", "fresh", "--from-context", "example-ctx", "--namespace", 'we"ird\\ns')
        self.assertEqual(done.returncode, 0, done.stdout)
        file = self.home / ".config" / "kgate" / "clusters" / "fresh.toml"
        self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        import tomllib
        self.assertEqual(tomllib.loads(file.read_text())["namespace"], 'we"ird\\ns')

    def test_pod_labels_may_not_set_kgates_own_labels(self):
        for label in ("app", "kgate-job"):
            with self.subTest(label):
                path = self.write_cluster()
                path.write_text(path.read_text().replace("[pod_labels]", '[pod_labels]\n"%s" = "x"' % label))
                done = self.run_kgate("--", "true")
                self.assertEqual(done.returncode, 69, done.stdout)
                self.assertIn("pod_labels may not set kgate's own labels: %s" % label, self.records()[-1]["reason"])
                self.assertFalse(any("manifest" in c for c in self.kcalls()))

    @pruned
    def test_a_different_context_or_namespace_than_the_cluster_files_is_refused_and_the_working_kubeconfig_is_left_alone(self):
        self.setup_env()
        target = self.home / ".kube" / "example"
        target.unlink()
        self.assertEqual(self.run_kgate("cluster-setup", "example", "--from-context", "example-ctx").returncode, 0)
        working = target.read_text()
        for args, key, given in ((("--from-context", "other-ctx"), "context", "other-ctx"), (("--from-context", "example-ctx", "--namespace", "elsewhere"), "namespace", "elsewhere")):
            done = self.run_kgate("cluster-setup", "example", *args)
            self.assertEqual(done.returncode, 64, done.stdout)
            self.assertIn("example.toml sets %s = " % key, done.stdout)
            self.assertIn(repr(given), done.stdout)
            self.assertEqual(target.read_text(), working, "the working kubeconfig is untouched")
        done = self.run_kgate("cluster-setup", "example", "--from-context", "example-ctx", "--namespace", "jobs")   # the same values are fine
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.run_kgate("--", "true").returncode, 0)

    def test_a_cluster_file_without_context_or_namespace_is_not_a_base_for_cluster_setup(self):
        self.setup_env()
        for key in ("context", "namespace"):
            self.write_cluster(drop=(key,))
            done = self.run_kgate("cluster-setup", "example", "--from-context", "example-ctx")
            self.assertEqual(done.returncode, 64, done.stdout)
            self.assertIn("has no `%s` key" % key, done.stdout)

    @pruned
    def test_pod_labels_of_the_wrong_type_is_the_file_and_key_error_not_a_crash(self):
        path = self.write_cluster()
        text = path.read_text().replace("[pod_labels]", "[pod_labels_gone]")
        path.write_text("pod_labels = 5\n" + text.replace("[pod_labels_gone]\n\"example.org/owner\" = \"team-a\"\n\"example.org/tier\" = \"build\"\n", ""))
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        reason = self.records()[-1]["reason"]
        self.assertIn("pod_labels must be a table of strings", reason)
        self.assertIn("example.toml", reason)
        self.assertNotIn("TypeError", done.stdout)

    def test_cluster_setup_needs_a_name_and_a_context_and_refuses_homelab(self):
        for args in ((), ("example",), ("homelab", "--from-context", "x"), ("../x", "--from-context", "x")):
            done = self.run_kgate("cluster-setup", *args)
            self.assertEqual(done.returncode, 64, (args, done.stdout))

    # -- the cluster takes the pod away (an eviction): rerun once, and only on evidence

    def pods_created(self):
        return [c["manifest"]["items"][0] for c in self.kcalls() if "manifest" in c]

    def steps(self):
        """The pod creates and pod deletes the client sent, in order."""
        out = []
        for c in self.kcalls():
            if "manifest" in c:
                out.append(("create", c["manifest"]["items"][0]["metadata"]["name"]))
            elif "argv" in c and c["argv"][6:7] == ["delete"] and c["argv"][7].startswith("pod/"):
                out.append(("delete", c["argv"][7][4:]))
        return out

    def lose(self, spec, *args, env=None, cmd=('echo ran-attempt; echo result > "$KGATE_OUT/result.txt"',)):
        (self.fake / "execs").unlink(missing_ok=True)
        return self.run_kgate(*args, "--", "sh", "-c", *cmd, env={"FAKE_LOST": spec, **(env or {})})

    def check_rerun(self, kind, why):
        done = self.lose("1:" + kind)
        self.assertEqual(done.returncode, 0, done.stdout)
        rec = self.records()[-1]
        pods = [p for p in self.pods_created() if p["metadata"]["labels"]["kgate-job"] == rec["id"]]
        self.assertEqual([p["metadata"]["name"] for p in pods], [rec["id"], rec["id"] + "-r2"], "a new pod name in the same job")
        self.assertEqual(self.steps()[-4:], [("create", rec["id"]), ("delete", rec["id"]), ("create", rec["id"] + "-r2"), ("delete", rec["id"] + "-r2")],
                         "the old pod is deleted before the new one is created, and the new one is deleted at the end")
        same = json.loads(json.dumps(pods[1]))
        same["metadata"]["name"], same["spec"]["activeDeadlineSeconds"] = pods[0]["metadata"]["name"], pods[0]["spec"]["activeDeadlineSeconds"]
        self.assertEqual(same, pods[0], "the same tree, profile and CMD: only the name and what is left of the deadline differ")
        self.assertIn("kgate: pod %s was evicted by the cluster (%s); rerunning once\n" % (rec["id"], why), done.stdout)
        self.assertEqual(done.stdout.count("rerunning once"), 1)
        self.assertEqual(done.stdout.splitlines().count("ran-attempt"), 1, "CMD ran in the second pod only")
        self.assertEqual((rec["exit"], rec["reason"], rec["ran"], rec["cleanup"], rec["attempts"]), (0, None, True, True, 2))
        self.assertEqual(rec["evicted"], [{"attempt": 1, "pod": rec["id"], "reason": why}], "the retry is in the record")
        self.assertEqual((self.state / "kgate" / (rec["id"] + ".out") / "result.txt").read_text(), "result\n")
        self.assertEqual(rec["out_files"], 1)

    @pruned
    def test_a_pod_the_autoscaler_evicted_is_rerun_once_and_the_job_passes(self):
        self.check_rerun("event", "Evicted pod: Underutilized")

    @pruned
    def test_a_pod_the_taint_manager_evicted_is_rerun(self):
        self.check_rerun("taint", "TaintManagerEviction: Marking for deletion Pod jobs/x")

    @pruned
    def test_a_pod_left_behind_as_failed_evicted_is_rerun(self):
        self.check_rerun("status", "Evicted: The node was low on resource: memory.")

    def test_a_pod_with_a_disruption_target_condition_is_rerun(self):
        self.check_rerun("disruption", "DeletionByTaintManager: Taint manager: deleting due to NoExecute taint")

    def test_two_evictions_are_69_with_both_reasons_and_no_third_pod(self):
        done = self.lose("2:event,taint")
        self.assertEqual(done.returncode, 69, done.stdout)
        rec = self.records()[-1]
        self.assertEqual(rec["reason"], "lost the pod twice: pod %s was evicted by the cluster (Evicted pod: Underutilized), the job was rerun once as pod %s-r2, "
                                        "which was evicted too (TaintManagerEviction: Marking for deletion Pod jobs/x); not rerun again" % (rec["id"], rec["id"]) + ". " + K.LOST_WARNING)
        self.assertEqual([e["pod"] for e in rec["evicted"]], [rec["id"], rec["id"] + "-r2"])
        self.assertEqual((rec["attempts"], rec["cleanup"], rec["ran"]), (2, True, True))
        self.assertEqual([s for s in self.steps() if s[0] == "create"], [("create", rec["id"]), ("create", rec["id"] + "-r2")])
        self.assertEqual(self.steps()[-1], ("delete", rec["id"] + "-r2"), "nothing is left behind")
        self.assertEqual(done.stdout.count("rerunning once"), 1)

    def test_loss_during_setup_keeps_the_original_message(self):
        done = self.lose("1:none", env={"FAKE_BEFORE_RUN": "1"})
        rec = self.records()[-1]
        self.assertEqual((done.returncode, rec["ran"]), (69, False))
        for text in (rec["reason"], done.stdout):
            self.assertIn("lost the pod before CMD finished (kubectl exit 0); the result is unknown and the job is not rerun", text)
            self.assertNotIn("Check what it changed", text)

    def test_interrupt_after_eviction_reports_the_stop_and_partial_work(self):
        self.stub_extra = """
attempt = K.Job.attempt
def stop_retry(job, *args):
    if job.rec["attempts"] == 2:
        raise KeyboardInterrupt("SIGINT", 2)
    return attempt(job, *args)
K.Job.attempt = stop_retry
"""
        (self.repo / "test_sample.py").write_text("import unittest\n")
        done = self.run_kgate("test", "test_sample.py", env={"FAKE_LOST": "1:event"})
        self.assertEqual(done.returncode, 130, done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["ran"], rec["attempts"]), (True, 2))
        for text in (rec["reason"], done.stdout.splitlines()[-1]):
            self.assertIn("interrupted (SIGINT)", text)
            self.assertIn("Check what it changed before starting it again", text)

    def test_a_lost_pod_with_no_sign_of_an_eviction_is_69_and_not_rerun(self):
        for kind in ("none", "other", "deadline"):   # no event / an unrelated event / the pod's own deadline ended it
            with self.subTest(kind):
                done = self.lose("1:" + kind)
                self.assertEqual(done.returncode, 69, done.stdout)
                rec = self.records()[-1]
                self.assertTrue(rec["reason"].startswith("lost the pod before CMD finished (kubectl exit 0); the result is unknown and the job is not rerun"), rec["reason"])   # the end reason follows it
                for text in (rec["reason"], done.stdout):
                    self.assertIn("The job may have run in part. Check what it changed before starting it again", text)
                self.assertNotIn("rerunning", done.stdout)
                self.assertEqual([p["metadata"]["name"] for p in self.pods_created() if p["metadata"]["labels"]["kgate-job"] == rec["id"]], [rec["id"]])
                self.assertNotIn("evicted", rec)
                self.assertEqual((rec["attempts"], rec["ran"], rec["cleanup"]), (1, True, True))

    def test_a_taint_manager_cancel_event_is_not_an_eviction(self):
        # Upstream uses reason TaintManagerEviction for "Cancelling deletion of Pod ..." too: the taint cleared and the pod was not deleted.
        for kind in ("cancel", "running-cancel", "running-evicted"):   # pod gone / pod still Running / a Running pod with a stray Evicted event
            with self.subTest(kind):
                done = self.lose("1:" + kind)
                self.assertEqual(done.returncode, 69, done.stdout)
                rec = self.records()[-1]
                self.assertTrue(rec["reason"].startswith("lost the pod before CMD finished (kubectl exit 0); the result is unknown and the job is not rerun"), rec["reason"])   # the end reason follows it
                self.assertNotIn("rerunning", done.stdout)
                self.assertNotIn("evicted", rec)
                self.assertEqual((rec["attempts"], rec["ran"]), (1, True))
                self.assertEqual(self.steps()[-2:], [("create", rec["id"]), ("delete", rec["id"])], "one pod; the only delete is the final cleanup, not a rerun's")
                self.assertEqual(len([p for p in self.pods_created() if p["metadata"]["labels"]["kgate-job"] == rec["id"]]), 1, "CMD was not started again")
                if kind != "cancel":   # a pod that is Running is trusted over the events: they are not even read
                    self.assertNotIn(["get", "events", "--field-selector", "involvedObject.kind=Pod,involvedObject.name=" + rec["id"], "-o", "json"], self.kubectl_args())

    @pruned
    def test_a_job_that_is_not_evicted_has_one_attempt_and_asks_nothing_about_evictions(self):
        done = self.run_kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        rec = self.records()[-1]
        self.assertEqual(rec["attempts"], 1)
        self.assertNotIn("evicted", rec)
        self.assertFalse([a for a in self.kubectl_args() if a[:2] == ["get", "events"]])

    @pruned
    def test_only_an_explicit_list_of_reasons_is_an_eviction(self):
        for reason in ("DisruptionBlocked", "FailedScheduling", "Nominated", "DisruptionTerminating", "Killing"):   # the node autoscaler says a disruption did NOT happen, or no pod went
            with self.subTest(reason):
                done = self.lose("1:reason=" + reason)
                self.assertEqual(done.returncode, 69, done.stdout)
                rec = self.records()[-1]
                self.assertTrue(rec["reason"].startswith("lost the pod before CMD finished (kubectl exit 0); the result is unknown and the job is not rerun"), rec["reason"])   # the end reason follows it
                self.assertNotIn("rerunning", done.stdout)
                self.assertNotIn("evicted", rec)
                self.assertEqual([s for s in self.steps() if s[0] == "create"][-1:], [("create", rec["id"])])
        self.assertEqual(K.EVICTION_REASONS, {"Evicted", "TaintManagerEviction", "Preempted", "Disrupted"})

    @pruned
    def test_each_allowed_reason_is_rerun(self):
        for reason in sorted(K.EVICTION_REASONS):
            with self.subTest(reason):
                shutil.rmtree(self.fake / "podgit", ignore_errors=True)   # the fake pod's tree from the last job
                done = self.lose("1:reason=" + reason)
                self.assertEqual(done.returncode, 0, done.stdout)
                rec = self.records()[-1]
                self.assertEqual(rec["attempts"], 2)
                self.assertEqual(rec["evicted"], [{"attempt": 1, "pod": rec["id"], "reason": reason + (": Marking for deletion Pod jobs/x" if reason == "TaintManagerEviction" else ": a message")}])

    @pruned
    def test_a_failed_events_read_means_no_rerun(self):
        done = self.lose("1:event", env={"FAKE_EVENTS_FAIL": "1"})
        self.assertEqual(done.returncode, 69, done.stdout)
        rec = self.records()[-1]
        self.assertTrue(rec["reason"].startswith("lost the pod before CMD finished (kubectl exit 0); the result is unknown and the job is not rerun"), rec["reason"])   # the end reason follows it
        self.assertIn(["get", "events", "--field-selector", "involvedObject.kind=Pod,involvedObject.name=" + rec["id"], "-o", "json"], self.kubectl_args())
        self.assertNotIn("evicted", rec)
        self.assertEqual([s for s in self.steps() if s[0] == "create"], [("create", rec["id"])])

    @pruned
    def test_the_rerun_pod_waits_for_quota_like_any_pod(self):
        done = self.lose("1:event", "--wait", "60", env={"FAKE_QUOTA_ON_CREATE": "2"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("exceeded quota", done.stdout)
        rec = self.records()[-1]
        self.assertEqual(rec["attempts"], 2)
        self.assertEqual(int((self.fake / "creates").read_text()), 3, "the first pod, the refused create of the second, its retry")

    @pruned
    def test_the_rerun_pod_falls_back_to_no_cache_and_the_record_names_that_pod_cache(self):
        self.profile(extra='cache_pvc = "example-cache"')
        done = self.lose("1:event", "--wait", "60", env={"FAKE_POD": "rwop-r2"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(done.stdout.count("cache in use by another job; running without it"), 1)
        rec = self.records()[-1]
        self.assertEqual((rec["attempts"], rec["cache"]), (2, "fallback"))
        vols = lambda pod: [v for v in pod["spec"]["volumes"] if v["name"] == "cache"]
        first, second, third = self.pods_created()
        self.assertEqual(vols(first), [{"name": "cache", "persistentVolumeClaim": {"claimName": "example-cache"}}])
        self.assertEqual(vols(second), [{"name": "cache", "persistentVolumeClaim": {"claimName": "example-cache"}}])
        self.assertEqual(vols(third), [{"name": "cache", "emptyDir": {}}])
        self.assertEqual([p["metadata"]["name"] for p in (second, third)], [rec["id"] + "-r2"] * 2)

    def test_the_record_says_pvc_when_the_first_pod_fell_back_and_the_rerun_pod_got_the_claim(self):
        self.profile(extra='cache_pvc = "example-cache"')
        done = self.lose("1:event", "--wait", "60", env={"FAKE_POD": "rwop-r1"})   # the claim is busy for the first pod only
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(done.stdout.count("cache in use by another job; running without it"), 1)
        rec = self.records()[-1]
        self.assertEqual((rec["attempts"], rec["cache"]), (2, "pvc"))
        vols = lambda pod: [v for v in pod["spec"]["volumes"] if v["name"] == "cache"]
        self.assertEqual([vols(p) for p in self.pods_created()][-1], [{"name": "cache", "persistentVolumeClaim": {"claimName": "example-cache"}}])

    @pruned
    def test_the_wait_deadline_covers_the_retry_and_is_not_reset(self):
        done = self.lose("1:event", "--wait", "1", env={"FAKE_LOST_DELAY": "2"})
        self.assertEqual(done.returncode, 69, done.stdout)
        rec = self.records()[-1]
        self.assertEqual(rec["reason"], "pod %s was evicted by the cluster (Evicted pod: Underutilized); not rerun: the job's --wait of 1s has passed" % rec["id"] + ". " + K.LOST_WARNING)
        self.assertEqual(rec["evicted"], [{"attempt": 1, "pod": rec["id"], "reason": "Evicted pod: Underutilized"}])
        self.assertEqual((rec["attempts"], rec["cleanup"]), (1, True))
        self.assertEqual([s for s in self.steps() if s[0] == "create"], [("create", rec["id"])])

    @pruned
    def test_the_pod_deadline_of_the_rerun_is_what_is_left_of_the_jobs(self):
        self.write_cluster(deadline=120)
        done = self.lose("1:event", env={"FAKE_LOST_DELAY": "1"})
        self.assertEqual(done.returncode, 0, done.stdout)
        first, second = self.pods_created()
        self.assertEqual(first["spec"]["activeDeadlineSeconds"], 120)
        self.assertTrue(100 <= second["spec"]["activeDeadlineSeconds"] <= 119, second["spec"]["activeDeadlineSeconds"])

    @pruned
    def test_no_pod_deadline_left_means_no_rerun(self):
        import argparse
        with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, {"XDG_STATE_HOME": state}):
            job = K.Job(argparse.Namespace(command=["true"], wait=3600, sched_wait=600))
            self.addCleanup(job.log.close)
            sent = []
            job.cluster = type("C", (), {"kind": "kubectl", "run": lambda self, kargs, stdin=b"": sent.append(kargs)})()
            job.kcfg, job.rec["attempts"], job.pod_t0 = {"deadline_s": 60}, 1, time.time() - 61
            with self.assertRaises(K.Unavailable) as caught:
                job.rerun("Evicted pod: Underutilized", None)
            self.assertEqual(str(caught.exception), "pod %s was evicted by the cluster (Evicted pod: Underutilized); not rerun: the pod deadline of 60s has passed" % job.id)
            self.assertEqual(sent, [], "nothing was deleted or created")
            self.assertEqual(job.pod, job.id)

    def test_the_sql_password_is_masked_on_the_rerun_and_is_the_same_for_both_pods(self):
        self.mssql_profile()
        done = self.lose("1:event", cmd=('echo "host=$MSSQL_HOST pw=$MSSQL_SA_PASSWORD"',))
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("rerunning once", done.stdout)
        self.assertIn("host=localhost pw=***", done.stdout)
        first, second = self.pods_created()
        pws = [{e["name"]: e["value"] for e in p["spec"]["initContainers"][0]["env"]}["MSSQL_SA_PASSWORD"] for p in (first, second)]
        self.assertEqual(pws[0], pws[1])
        self.assertRegex(pws[0], r"^Aa1_[0-9a-f]{32}$")
        self.assert_password_nowhere(pws[0], done)
        self.assertEqual(self.records()[-1]["services"], ["mssql"])
        execs = [a for a in self.kubectl_args() if a[0] == "exec" and "-i" in a]
        self.assertEqual([a[1:5] for a in execs], [["-i", self.records()[-1]["id"], "-c", "job"], ["-i", self.records()[-1]["id"] + "-r2", "-c", "job"]])

    @pruned
    def test_the_sql_password_is_masked_in_the_double_eviction_reason_too(self):
        self.mssql_profile()
        done = self.lose("2:event", cmd=("true",))
        self.assertEqual(done.returncode, 69, done.stdout)
        pw = self.pods_created()[0]["spec"]["initContainers"][0]["env"][1]["value"]
        self.assert_password_nowhere(pw, done)

    @pruned
    def test_cancel_of_a_dead_client_deletes_the_pod_it_was_on_not_the_first_one(self):
        corpse = live_client(self)
        job_id = "kgate-1700000003-333"
        start, command = K.proc_identity(corpse.pid)
        active = self.state / "kgate" / "active"
        active.mkdir(parents=True, exist_ok=True)
        (active / (job_id + ".json")).write_text(json.dumps({"id": job_id, "job": None, "pid": corpse.pid, "pidns": K.pid_namespace(), "start": start, "proc_cmd": command, "cwd": str(self.repo),
                                                              "argv": ["kgate", "--", "sleep"], "cmd": "sleep infinity", "node": "n", "cluster": "example", "pod": job_id + "-r2"}))
        corpse.kill()
        corpse.wait()
        done = self.run_kgate("cancel", job_id)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn(["delete", "pod/" + job_id + "-r2", "--ignore-not-found", "--grace-period=0", "--wait=true"], self.kubectl_args())
        self.assertIn(["get", "pod", job_id + "-r2", "--ignore-not-found", "-o", "jsonpath={.metadata.labels.app}"], self.kubectl_args())
        self.assertEqual((self.records()[-1]["id"], self.records()[-1]["exit"], self.records()[-1]["cleanup"]), (job_id, 143, True))


# ---------------------------------------------------------------- a client that gives up on a pod still deletes it (dotfiles#473)

ORPHAN_LAUNCH = ("import importlib.machinery, importlib.util, sys\n"
                 "loader = importlib.machinery.SourceFileLoader('kg', sys.argv[1])\n"
                 "K = importlib.util.module_from_spec(importlib.util.spec_from_loader('kg', loader))\n"
                 "loader.exec_module(K)\n"
                 "K.CLEANUP_FIRST_DELAY, K.CLEANUP_MAX_DELAY, K.CLEANUP_RETRY_S, K.CLEANUP_ATTEMPT_S = 0.05, 0.1, 3, 1\n"   # the delete retry waits, shortened
                 "K.POLL_RETRY_S = 1\n"                                                                                     # and the retry of a failed read of the pod
                 "sys.exit(K.main(sys.argv[2:]))\n")


class KubectlPodsStayTheSame(unittest.TestCase):
    """What the homelab's jobs do by default (files in memory, machines chosen by a label, exact bookings) must not reach the second kind of cluster: another computer runs the same
    program against one. fixtures/kubectl-pods.json holds the pods that kgate made for these profiles on 2026-12-22, before those changes. A change that means to alter them alters the fixture."""
    for _name in ("kgate", "launcher", "records", "op_env", "setUp", "write_cluster", "profile", "run_kgate", "kcalls"):
        locals()[_name] = getattr(KubectlBlack, _name)
    PROFILES = {"plain": "", "cpu limit and workers": "cpu_limit = 5\nworkers_per_cpu = 2", "memory folders": 'scratch_tmpfs = "256Mi"\ntmp_tmpfs = "512Mi"\nshm = "300Mi"',
                "no scratch": "scratch_tmpfs = false"}

    def pods(self):
        found = {}
        for name, extra in self.PROFILES.items():
            self.profile(extra=extra)
            shutil.rmtree(self.fake / "podgit", ignore_errors=True)   # each job has a pod of its own
            done = self.run_kgate("--", "true")
            self.assertEqual(done.returncode, 0, done.stdout)
            sent = [c["manifest"] for c in self.kcalls() if "manifest" in c][-1]
            found[name] = json.loads(json.dumps(sent).replace(self.records()[-1]["id"], "JOB"))
            for mount in found[name]["items"][0]["spec"]["containers"][0]["volumeMounts"]:
                if mount["name"] == "tree0":
                    mount["mountPath"] = "TREE"   # the top folder of this test's temporary repo
        return found

    def test_the_pods_are_the_ones_of_before(self):
        want = json.loads((Path(__file__).resolve().parent / "fixtures" / "kubectl-pods.json").read_text())
        self.maxDiff = None
        self.assertEqual(self.pods(), want)

    def test_the_new_keys_are_refused_there(self):
        for extra in ('files_in_memory = "3Gi"', 'files_on_disk = "a reason"'):
            self.profile(extra=extra)
            done = self.run_kgate("--", "true")
            self.assertEqual(done.returncode, 69, done.stdout)
            self.assertIn("files_in_memory and files_on_disk are for the homelab only", done.stdout)


class GiveUpDeletesThePod:
    """Both give-up paths of the client (CMD's own non-zero exit, and exit 69 "lost the pod while waiting for it") against a cluster whose API server times out
    on the delete, as etcd did on 2026-11-16: the pod must end up deleted, and the record says whether the delete was confirmed. Run for both cluster kinds."""

    def launcher(self):
        return stub_launcher(self.tmp, "orphan_launch.py", ORPHAN_LAUNCH)

    def deleted(self):
        path = self.fake / "deleted-pods"
        return path.read_text().split() if path.exists() else []

    def tries(self):
        path = self.fake / "delete-tries"
        return path.stat().st_size if path.exists() else 0

    def test_cmd_fails_and_the_first_deletes_time_out(self):
        done = self.job("--", "sh", "-c", "exit 1", env={"FAKE_DELETE_FAIL": "2"})
        self.assertEqual(done.returncode, 1, done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["reason"]), (1, None))
        self.assertIn(rec["id"], self.deleted(), "the pod was deleted")
        self.assertEqual((rec["cleanup"], rec["cleanup_attempts"]), (True, 3))
        self.assertNotIn("cleanup not confirmed", done.stdout)

    def test_the_pod_is_lost_while_waiting_and_the_first_delete_times_out(self):
        done = self.job("--", "true", env={"FAKE_GET_FAIL": "1", "FAKE_DELETE_FAIL": "1"})
        self.assertEqual(done.returncode, 69, done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["ran"]), (69, False))
        self.assertEqual(rec["reason"], "lost the pod while waiting for it: Error from server: etcdserver: request timed out")
        self.assertIn(rec["id"], self.deleted(), "the pod was deleted")
        self.assertEqual((rec["cleanup"], rec["cleanup_attempts"]), (True, 2))

    def test_a_delete_that_hangs_is_cut_off_and_tried_again(self):
        done = self.job("--", "sh", "-c", "exit 1", env={"FAKE_DELETE_HANG": "1"})
        self.assertEqual(done.returncode, 1, done.stdout)
        rec = self.records()[-1]
        self.assertIn(rec["id"], self.deleted(), "the pod was deleted")
        self.assertEqual((rec["cleanup"], rec["cleanup_attempts"]), (True, 2))

    def test_a_delete_that_never_succeeds_stops_trying_and_says_so(self):
        done = self.job("--", "sh", "-c", "exit 3", env={"FAKE_DELETE_FAIL": "always"})
        self.assertEqual(done.returncode, 3, done.stdout)    # the exit code is still CMD's
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["cleanup"]), (3, False))
        self.assertGreater(rec.get("cleanup_attempts", 0), 1, "it tried again")
        self.assertEqual(self.deleted(), [])
        self.assertIn("cleanup not confirmed for %s: Error from server: etcdserver: request timed out" % rec["id"], done.stdout)

    def test_nothing_was_created_so_one_attempt_and_no_wait(self):
        done = self.job("--", "true", env=self.unreachable_env())
        self.assertEqual(done.returncode, 69, done.stdout)
        rec = self.records()[-1]
        self.assertNotIn("cleanup_attempts", rec)
        self.assertLessEqual(self.tries(), 1)


class GiveUpHomelab(GiveUpDeletesThePod, unittest.TestCase):
    for _name in ("kgate", "records", "calls", "op_env", "profile", "setUp"):
        locals()[_name] = getattr(Black, _name)

    def job(self, *args, env=None):
        return self.kgate(*args, env=env)

    def unreachable_env(self):
        return {"FAKE_DELETE_FAIL": "always", "KGATE_SSH": "fake-unreachable"}
    test_a_delete_that_hangs_is_cut_off_and_tried_again = pruned(GiveUpDeletesThePod.test_a_delete_that_hangs_is_cut_off_and_tried_again)
    test_a_delete_that_never_succeeds_stops_trying_and_says_so = pruned(GiveUpDeletesThePod.test_a_delete_that_never_succeeds_stops_trying_and_says_so)
    test_cmd_fails_and_the_first_deletes_time_out = pruned(GiveUpDeletesThePod.test_cmd_fails_and_the_first_deletes_time_out)
    test_nothing_was_created_so_one_attempt_and_no_wait = pruned(GiveUpDeletesThePod.test_nothing_was_created_so_one_attempt_and_no_wait)
    test_the_pod_is_lost_while_waiting_and_the_first_delete_times_out = pruned(GiveUpDeletesThePod.test_the_pod_is_lost_while_waiting_and_the_first_delete_times_out)


class GiveUpKubectl(GiveUpDeletesThePod, unittest.TestCase):
    for _name in ("kgate", "records", "calls", "op_token_checks", "op_env"):
        locals()[_name] = getattr(Black, _name)
    for _name in ("setUp", "write_cluster", "profile", "run_kgate", "kcalls"):
        locals()[_name] = getattr(KubectlBlack, _name)

    def job(self, *args, env=None):
        return self.run_kgate(*args, env=env)

    def unreachable_env(self):
        return {"FAKE_DELETE_FAIL": "always", "FAKE_CANI": "no"}
    test_a_delete_that_hangs_is_cut_off_and_tried_again = pruned(GiveUpDeletesThePod.test_a_delete_that_hangs_is_cut_off_and_tried_again)
    test_a_delete_that_never_succeeds_stops_trying_and_says_so = pruned(GiveUpDeletesThePod.test_a_delete_that_never_succeeds_stops_trying_and_says_so)
    test_cmd_fails_and_the_first_deletes_time_out = pruned(GiveUpDeletesThePod.test_cmd_fails_and_the_first_deletes_time_out)
    test_nothing_was_created_so_one_attempt_and_no_wait = pruned(GiveUpDeletesThePod.test_nothing_was_created_so_one_attempt_and_no_wait)
    test_the_pod_is_lost_while_waiting_and_the_first_delete_times_out = pruned(GiveUpDeletesThePod.test_the_pod_is_lost_while_waiting_and_the_first_delete_times_out)


# ---------------------------------------------------------------- a job waits in a local queue while the cluster is full (dotfiles: kgate queue)

class OnThreads:
    """A test with more than one client runs each one on a thread of this process, on a clock they share (inproc.Sched), unless it is named in REAL: it needs a
    process (a job that sleeps in real time, a signal or SIGKILL sent to the client, a race between processes, the stub that patches fcntl.flock). Those are the
    cross-process proof for the class. The class has `stub_text()` (the launcher stub, as text) and `REAL`."""
    REAL = set()
    base_setUp = Black.setUp

    def stub_text(self):
        command = self.launcher()
        return Path(command[1]).read_text() if len(command) == 3 else None

    def setUp(self):
        self.base_setUp()
        self.clock = inproc.Sched()
        self.addCleanup(self.clock.stop)   # a client still waiting when the test ends

    def thread_mode(self):
        return self._testMethodName not in self.REAL

    def thread_client(self, *args, host="fake", env=None):
        base = inproc.base_environ()
        e = {**base, "PATH": "%s:%s" % (self.bin, base["PATH"]), "FAKE": str(self.fake), "XDG_STATE_HOME": str(self.state),
             "KGATE_SSH": host, "KGATE_SSH_KEY": "/dev/null", "RUN_AND_WAKE_JOB": "20261104T000000Z-abcdef", **self.op_env(), **(env or {})}
        return inproc.ThreadClient(SCRIPT, self.stub_text(), args, self.repo, e, in_process_fakes(self), self.clock)

    def start(self, *args, env=None, host="fake"):
        if self.thread_mode():
            return self.thread_client(*args, env=env, host=host)
        proc = self.kgate_popen(*args, env=env, host=host)
        self.addCleanup(lambda: (proc.poll() is None and os.killpg(proc.pid, 9), proc.wait(), proc.stdout.close()))
        return proc

    def kgate(self, *args, host="fake", env=None):
        if not self.thread_mode():
            return Black.kgate(self, *args, host=host, env=env)
        proc = self.thread_client(*args, host=host, env=env)
        out, _ = proc.communicate()
        return subprocess.CompletedProcess(list(args), proc.returncode, out, None)


class BrakeHomelab(OnThreads, unittest.TestCase):
    """The coordinator's pause: while `$COORDINATOR_STATE_DIR/brake/` holds any file, no pod is made. The job names every reason, looks again on a short poll, and goes on when the
    folder is empty or missing. It does not know what a reason is: the tests use made-up names."""
    for _name in ("kgate_popen", "launcher", "records", "calls", "op_env", "profile"):
        locals()[_name] = getattr(Black, _name)
    REAL = {"test_a_stop_while_paused_ends_the_job_with_no_pod", "test_waiting_keeps_the_submitted_tree_without_holding_it_in_ram",
            "test_killed_client_leaves_no_submitted_files"}

    def test_killed_client_leaves_no_submitted_files(self):
        self.brake(lag="held")
        payload = os.urandom(4096)
        (self.repo / "payload").write_bytes(payload)
        proc = self.start("--", "true", env=self.env())
        self.read_until(proc, "paused: ")
        proc.kill()
        self.assertEqual(proc.wait(timeout=60), -signal.SIGKILL)
        for path in self.state.rglob("*"):
            if path.is_file():
                self.assertNotIn(payload, path.read_bytes(), path)

    @unittest.skipUnless(Path("/proc/self/status").exists(), "Linux resident memory accounting")
    def test_waiting_keeps_the_submitted_tree_without_holding_it_in_ram(self):
        folder = self.brake(lag="held")
        payload = self.repo / "payload"
        with payload.open("wb") as f:
            f.truncate(64 * 1024 * 1024)
        suite = self.repo / "tests"
        suite.mkdir()
        case = suite / "test_snapshot.py"
        case.write_text("import unittest\nclass Snapshot(unittest.TestCase):\n    def test_original(self): print('submitted version')\n")
        proc = self.start("test", "tests", env={**self.env(), "FAKE_USE_SENT_TREE": "1"})
        self.read_until(proc, "paused: ")
        status = Path(f"/proc/{proc.pid}/status").read_text()
        resident_kib = int(re.search(r"^VmRSS:\s+(\d+)", status, re.M)[1])
        self.assertLess(resident_kib * 1024, payload.stat().st_size)
        case.write_text("raise AssertionError('edited after submission')\n")
        (folder / "lag").unlink()
        out, _ = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("submitted version", out)
        self.assertEqual(out.splitlines()[-1], "ran on the cluster, exit 0, 0 skipped")

    def brake(self, **reasons):
        folder = self.tmp / "coordinator" / "brake"
        folder.mkdir(parents=True, exist_ok=True)
        for name, text in reasons.items():
            (folder / name).write_text(text + "\n")
        return folder

    def env(self):
        return {"COORDINATOR_STATE_DIR": str(self.tmp / "coordinator"), "KGATE_BRAKE_POLL_S": "0.2"}

    def creates(self):
        return sum(1 for c in self.calls() if "manifest" in c)

    def read_until(self, proc, text):
        seen = ""
        for line in proc.stdout:
            seen += line
            if text in line:
                break
        self.assertIn(text, seen)
        return seen

    @pruned
    def test_a_job_waits_while_the_folder_holds_a_file_then_runs_when_it_is_empty(self):
        folder = self.brake(lag="2026-11-22T10:00:00.000Z Michael's oldest unanswered message has waited 90 s (limit 60 s)")
        proc = self.start("--", "sh", "-c", "echo ran-after-the-pause", env=self.env())
        seen = self.read_until(proc, "paused: ")
        self.clock.advance(1)
        self.assertIsNone(proc.poll())
        self.assertEqual(self.creates(), 0, "no pod while the pause is on")
        self.assertEqual(self.calls(), [], "not even a look at the cluster")
        (folder / "lag").unlink()
        out, _ = proc.communicate(timeout=60)
        seen += out
        self.assertEqual(proc.returncode, 0, seen)
        self.assertIn("lag: Michael's oldest unanswered message has waited 90 s (limit 60 s)", seen)
        self.assertNotIn("2026-11-22T10:00", seen, "the words are shown without the file's time")
        self.assertIn("the pause lifted after", seen)
        self.assertIn("ran-after-the-pause", seen)
        self.assertEqual(self.creates(), 1)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["ran"]), (0, True))
        self.assertGreater(rec["brake_wait_s"], 0.5)

    @pruned
    def test_a_pause_longer_than_wait_does_not_use_up_the_jobs_wait(self):
        # --wait 3, the pause holds for 5 s, and the pod still needs a second look to be running: without the pause time added to --wait the job
        # would make its pod and then fail "pod did not start within 3s" the moment the pause lifts.
        folder = self.brake(lag="2026-11-22T10:00:00.000Z the inbox is late")
        proc = self.start("--wait", "3", "--", "sh", "-c", "echo ran-after-a-long-pause", env={**self.env(), "FAKE_POD": "slow"})
        seen = self.read_until(proc, "paused: ")
        self.clock.advance(5)
        self.assertIsNone(proc.poll())
        (folder / "lag").unlink()
        out, _ = proc.communicate(timeout=60)
        seen += out
        self.assertEqual(proc.returncode, 0, seen)
        self.assertNotIn("did not start", seen)
        self.assertIn("ran-after-a-long-pause", seen)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["ran"]), (0, True))
        self.assertGreater(rec["brake_wait_s"], 4.5)

    @pruned
    def test_every_reason_is_named_on_one_line_and_the_job_waits_for_the_last_to_go(self):
        folder = self.brake(lag="2026-11-22T10:00:00Z the inbox is late", cpu="2026-11-22T10:00:01Z the host is at 95 percent cpu")
        proc = self.start("--", "true", env=self.env())
        seen = self.read_until(proc, "paused: ")
        line = next(l for l in seen.splitlines() if "paused: " in l)
        self.assertIn("cpu: the host is at 95 percent cpu; lag: the inbox is late", line)
        (folder / "lag").unlink()
        self.clock.advance(1)
        self.assertIsNone(proc.poll(), "one reason left: still paused")
        self.assertEqual(self.creates(), 0)
        (folder / "cpu").unlink()
        out, _ = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, seen + out)
        self.assertEqual(self.creates(), 1)

    @pruned
    def test_a_reason_no_one_has_heard_of_holds_the_job_and_a_new_reason_is_named_again(self):
        folder = self.brake(**{"something-new": "2026-11-22T10:00:00Z a trigger kgate has never seen"})
        proc = self.start("--", "true", env=self.env())
        seen = self.read_until(proc, "something-new: a trigger kgate has never seen")
        self.brake(**{"another-one": "2026-11-22T10:00:05Z a second trigger"})
        seen += self.read_until(proc, "another-one: a second trigger")
        for name in ("something-new", "another-one"):
            (folder / name).unlink()
        out, _ = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, seen + out)

    @pruned
    def test_an_empty_or_missing_folder_does_not_hold_the_job(self):
        self.assertEqual(self.kgate("--", "true", env=self.env()).returncode, 0)   # no folder
        self.brake()
        folder = self.tmp / "coordinator" / "brake"
        (folder / ".hidden").write_text("not a reason\n")
        (folder / "sub").mkdir()
        done = self.kgate("--", "true", env=self.env())
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("paused", done.stdout)
        self.assertNotIn("brake_wait_s", self.records()[-1])

    def test_with_no_state_dir_the_personal_profile_has_no_pause_folder_and_a_brake_folder_in_the_cwd_is_not_one(self):
        """The personal profile has no coordinator, so with COORDINATOR_STATE_DIR unset there is no pause folder: the home's coordinator folder is not read, and an empty default
        must not become the relative path `brake/` (the job's own directory). The cwd of the job here holds a `brake/` folder with a file in it."""
        for folder in (self.home / ".local" / "share" / "coordinator" / "brake", self.repo / "brake"):
            folder.mkdir(parents=True)
            (folder / "lag").write_text("2026-11-22T10:00:00Z held\n")
        done = self.kgate("--", "true", env={"COORDINATOR_STATE_DIR": "", "KGATE_BRAKE_POLL_S": "0.2"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("paused", done.stdout)
        self.assertNotIn("brake_wait_s", self.records()[-1])

    def test_the_personal_profile_still_pauses_on_an_explicit_state_dir(self):
        folder = self.brake(lag="2026-11-22T10:00:00Z held")
        proc = self.start("--", "true", env=self.env())
        self.read_until(proc, "lag: held")
        (folder / "lag").unlink()
        out, _ = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, out)

    def test_the_default_folder_is_the_work_coordinators_state_and_the_personal_profile_has_none(self):
        """With COORDINATOR_STATE_DIR unset, work reads its coordinator's folder `~/.local/share/coordinator-work/brake` and personal has none (brake_dir() is None). An explicit folder
        wins on both. The script is rendered for each profile by real chezmoi."""
        for profile, expected in (("personal", None), ("work", "coordinator-work")):
            with self.subTest(profile):
                path = self.tmp / ("kgate-" + profile)
                path.write_text(render_script(profile))
                loader = importlib.machinery.SourceFileLoader("kgate_" + profile, str(path))
                spec = importlib.util.spec_from_loader("kgate_" + profile, loader)
                module = importlib.util.module_from_spec(spec)
                loader.exec_module(module)
                with mock.patch.dict(os.environ, {"HOME": str(self.home), "COORDINATOR_STATE_DIR": ""}):
                    self.assertEqual(module.brake_dir(), expected and str(self.home / ".local" / "share" / expected / "brake"))
                    self.assertEqual(module.brake_reasons(), [], "no folder, no reasons")
                with mock.patch.dict(os.environ, {"HOME": str(self.home), "COORDINATOR_STATE_DIR": str(self.tmp / "set")}):
                    self.assertEqual(module.brake_dir(), str(self.tmp / "set" / "brake"), "an explicit folder wins on both profiles")

    @pruned
    def test_a_stop_while_paused_ends_the_job_with_no_pod(self):
        self.brake(lag="2026-11-22T10:00:00Z held")
        proc = self.start("--", "true", env=self.env())
        self.read_until(proc, "paused: ")
        os.killpg(proc.pid, signal.SIGTERM)
        out, _ = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 128 + signal.SIGTERM, out)
        self.assertEqual(self.creates(), 0)


class BrakeRerun(OnThreads, unittest.TestCase):
    """The rerun of an evicted pod (`<id>-r2`) makes a pod, so it waits for the coordinator's pause like the first one."""
    for _name in ("records", "calls", "op_env", "launcher", "write_cluster", "profile", "run_kgate", "kcalls", "pods_created"):
        locals()[_name] = getattr(KubectlBlack, _name)
    base_setUp = KubectlBlack.setUp
    kgate_popen = Black.kgate_popen
    read_until = BrakeHomelab.read_until

    @pruned
    def test_an_evicted_pod_is_not_rerun_while_the_pause_is_on_and_is_rerun_when_it_lifts(self):
        folder = self.tmp / "coordinator" / "brake"
        env = {**self.cmd_env, "FAKE_LOST": "1:event", "FAKE_LOST_DELAY": "4", "COORDINATOR_STATE_DIR": str(self.tmp / "coordinator"), "KGATE_BRAKE_POLL_S": "0.2"}
        proc = self.start("--", "sh", "-c", "echo ran-attempt", host="", env=env)
        self.clock.wait_for(self.pods_created, "the first pod")   # it is made before the pause starts
        self.assertEqual(len(self.pods_created()), 1)
        folder.mkdir(parents=True)
        (folder / "lag").write_text("2026-11-22T10:00:00Z the inbox is late\n")
        seen = self.read_until(proc, "paused: ")   # the pod is evicted 4 s in; the rerun then stops at the pause
        self.assertIn("lag: the inbox is late", seen)
        self.clock.advance(1)
        self.assertIsNone(proc.poll())
        self.assertEqual(len(self.pods_created()), 1, "no second pod while the pause is on")
        (folder / "lag").unlink()
        out, _ = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, seen + out)
        rec = self.records()[-1]
        self.assertEqual([p["metadata"]["name"] for p in self.pods_created()], [rec["id"], rec["id"] + "-r2"])
        self.assertEqual((rec["attempts"], rec["exit"]), (2, 0))
        self.assertGreater(rec["brake_wait_s"], 0.5)

    @pruned
    def test_a_pause_before_the_first_pod_and_another_before_the_rerun_add_up_and_neither_uses_up_wait(self):
        # --wait 6: the first pause (2 s) and the eviction (4 s into the pod) already take the job to 6 s, and the second pause (2 s) to 8 s. The rerun is still
        # allowed because the 4 s of pause are added to --wait, and brake_wait_s is the sum of the two waits, not the last one.
        folder = self.tmp / "coordinator" / "brake"
        folder.mkdir(parents=True)
        (folder / "lag").write_text("2026-11-22T10:00:00Z the inbox is late\n")
        env = {**self.cmd_env, "FAKE_LOST": "1:event", "FAKE_LOST_DELAY": "4", "COORDINATOR_STATE_DIR": str(self.tmp / "coordinator"), "KGATE_BRAKE_POLL_S": "0.2"}
        proc = self.start("--wait", "6", "--", "sh", "-c", "echo ran-attempt", host="", env=env)
        seen = self.read_until(proc, "paused: ")
        self.clock.advance(2)
        (folder / "lag").unlink()
        seen += self.read_until(proc, "the pause lifted after")
        self.clock.wait_for(self.pods_created, "the first pod")
        self.assertEqual(len(self.pods_created()), 1)
        (folder / "lag").write_text("2026-11-22T10:00:10Z the inbox is late again\n")
        seen += self.read_until(proc, "paused: ")   # the pod is evicted 4 s in; the rerun then stops at the second pause
        self.clock.advance(2)
        (folder / "lag").unlink()
        out, _ = proc.communicate(timeout=60)
        seen += out
        self.assertEqual(proc.returncode, 0, seen)
        rec = self.records()[-1]
        self.assertEqual((rec["attempts"], rec["exit"]), (2, 0))
        self.assertGreater(rec["brake_wait_s"], 3.8, "the two waits add up; the second did not overwrite the first")


QUEUE_LAUNCH = ("import importlib.machinery, importlib.util, sys\n"
                "loader = importlib.machinery.SourceFileLoader('kg', sys.argv[1])\n"
                "K = importlib.util.module_from_spec(importlib.util.spec_from_loader('kg', loader))\n"
                "loader.exec_module(K)\n"
                "K.QUEUE_POLL_S, K.QUEUE_LOCAL_POLL_S = 0.2, 0.1\n"      # the queue's look at the cluster, shortened
                "K.QUEUE_QUIET_S = %s\n"      # a wait on a neighbour is reported at once unless a test says otherwise
                "sys.exit(K.main(sys.argv[2:]))\n")


class QueueHomelab(OnThreads, unittest.TestCase):
    """The job profile asks 2 cpu, 1Gi and the default 1Gi of disk. A pod that waits for room and asks no more than that, and is at least as urgent, means the
    cluster has no room for this job either, so the job queues instead of creating a pod that would sit Unschedulable until --sched-wait gives 75."""
    for _name in ("kgate_popen", "records", "calls", "op_env", "profile"):
        locals()[_name] = getattr(Black, _name)
    REAL = {"test_two_clients_started_together_create_one_pod_while_the_cluster_is_full",   # a race between processes
            "test_a_job_that_is_stopped_while_queued_ends_143_creates_no_pod_and_leaves_no_ticket",   # a signal
            "test_the_entry_and_ticket_of_a_client_killed_in_a_pid_namespace_that_is_gone_are_ended_by_the_next_job"}   # SIGKILL

    def stub_text(self):
        return QUEUE_LAUNCH % getattr(self, "quiet", 0)

    def launcher(self):
        return stub_launcher(self.tmp, "queue_launch.py", self.stub_text())

    def waiting(self, name="other", cpu="2", memory="1Gi", disk="1Gi", cls="kgate", pin=None, message="0/7 nodes are available: 7 Insufficient cpu."):
        required = [{"key": "kubernetes.io/hostname", "operator": "In", "values": [pin]}] if pin else [{"key": "kubernetes.io/arch", "operator": "In", "values": ["amd64"]}]
        return {"metadata": {"name": name, "creationTimestamp": "2026-11-16T12:00:00Z"},
                "spec": {"priorityClassName": cls, "affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [{"matchExpressions": required}]}}},
                         "containers": [{"resources": {"requests": {"cpu": cpu, "memory": memory, "ephemeral-storage": disk}}}]},
                "status": {"phase": "Pending", "conditions": [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": message}]}}

    def full(self, *pods):
        path = self.tmp / "pods.json"
        path.write_text(json.dumps({"items": list(pods)}))
        return {"FAKE_PODS": str(path)}

    def creates(self):
        return sum(1 for c in self.calls() if "manifest" in c)

    def read_until(self, proc, text):
        seen = ""
        for line in proc.stdout:
            seen += line
            if text in line:
                break
        self.assertIn(text, seen)
        return seen

    def test_a_compiler_wait_blocks_only_a_pin_to_the_compiler_node(self):
        pending = self.waiting()
        expressions = pending["spec"]["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"][0]["matchExpressions"]
        expressions.extend({"key": K.NODE_LABEL + label, "operator": "In", "values": ["true"]} for label in ("-large", "-avx2"))
        env = {**self.full(pending), "FAKE_NODES": "first second", "FAKE_LABELS": "first=yes second=yes",
               "FAKE_LARGE": "first second", "FAKE_AVX2": "first"}
        other = self.kgate("--node", "second", "--", "true", env=env)
        self.assertEqual(other.returncode, 0, other.stdout)
        same = self.kgate("--wait", "1", "--node", "first", "--", "true", env=env)
        self.assertIn("the cluster is full", same.stdout)
        self.assertEqual(self.creates(), 1)

    def test_a_wait_for_a_second_host_does_not_block_another_run_on_the_first(self):
        running = self.waiting("first")
        running["spec"]["nodeName"] = "free"
        running["status"] = {"phase": "Running"}
        pending = self.waiting("second", cpu="1")
        for pod in (running, pending):
            pod["metadata"]["labels"] = {"kgate-workflow": "same-run"}
        done = self.kgate("--", "true", env=self.full(running, pending))
        self.assertEqual(done.returncode, 0, done.stdout)
        running["metadata"]["labels"]["kgate-workflow"] = "other-run"
        done = self.kgate("--wait", "1", "--", "true", env=self.full(running, pending))
        self.assertIn("the cluster is full", done.stdout)
        self.assertEqual(self.creates(), 1)

    def test_a_pending_worker_leaves_when_the_other_worker_claims_the_last_group(self):
        git(self.repo, "remote", "set-url", "origin", "https://github.com/cartwmic/dotfiles.git")
        active = self.tmp / "active-2"
        env = {**self.full(self.waiting(cpu="1")), "FAKE_NODES": "wide", "FAKE_LABELS": "wide=yes", "FAKE_LARGE": "wide",
               "KGATE_SPLIT_TOKEN": "fixture", "KGATE_QUEUE_ACTIVE": str(active)}
        proc = self.start("--", "env", "KGATE_SPLIT_URL=http://localhost",
                          "KGATE_SPLIT_POD=2", "KGATE_WORKFLOW_QUEUE=1", "true", env=env)
        self.read_until(proc, "queued: ")
        active.write_text("0")
        self.clock.advance(5)
        out, _ = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 69, out)
        record = self.records()[-1]
        self.assertEqual((self.creates(), record["ran"], record["queue_drained"]), (0, False, True))

    @pruned
    def test_a_job_submitted_to_a_full_cluster_waits_then_runs_and_does_not_exit_75(self):
        env = self.full(self.waiting())
        proc = self.start("--", "sh", "-c", "echo ran-after-the-queue", env=env)
        seen = self.read_until(proc, "queued: ")
        self.clock.advance(1)
        self.assertEqual(self.creates(), 0, "no pod while the cluster is full")
        self.assertIsNone(proc.poll())
        (self.tmp / "pods.json").unlink()   # room appears
        out, _ = proc.communicate(timeout=60)
        seen += out
        self.assertEqual(proc.returncode, 0, seen)
        self.assertIn("ran-after-the-queue", seen)
        self.assertIn("the cluster is full: 1 kgate pod already waits for room", seen)
        self.assertIn("left the queue after", seen)
        self.assertEqual(self.creates(), 1)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["ran"]), (0, True))
        self.assertGreater(rec["queue_wait_s"], 0.5)

    @pruned
    def test_a_job_with_no_waiting_pod_creates_its_pod_at_once_and_is_not_queued(self):
        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("queued", done.stdout)
        self.assertNotIn("queue_wait_s", self.records()[-1])

    @pruned
    def test_the_queue_counts_against_wait_and_ends_as_69_unschedulable_with_no_pod(self):
        done = self.kgate("--wait", "2", "--", "true", env=self.full(self.waiting()))
        self.assertEqual(done.returncode, 69, done.stdout)
        rec = self.records()[-1]
        self.assertTrue(rec["reason"].startswith("pod did not start within 2s: Unschedulable (queued, the cluster is full"), rec["reason"])
        self.assertEqual((self.creates(), rec["ran"]), (0, False))

    @pruned
    def test_a_waiting_pod_that_asks_more_does_not_hold_the_job_back(self):
        for pod in (self.waiting(cpu="6"), self.waiting(memory="5Gi"), self.waiting(disk="20Gi")):
            done = self.kgate("--", "true", env=self.full(pod))
            self.assertEqual(done.returncode, 0, done.stdout)
            self.assertNotIn("queued", done.stdout)

    @pruned
    def test_a_waiting_pod_that_is_not_out_of_room_does_not_hold_the_job_back(self):
        done = self.kgate("--", "true", env=self.full(self.waiting(message="0/7 nodes are available: 7 node(s) didn't match Pod's node affinity/selector.")))
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("queued", done.stdout)

    @pruned
    def test_a_pod_pinned_to_one_node_holds_back_only_a_job_pinned_to_that_node(self):
        pinned = self.full(self.waiting(pin="cartwmic-g14-wsl"))
        free = self.kgate("--", "true", env=pinned)
        self.assertEqual(free.returncode, 0, free.stdout)
        self.assertNotIn("queued", free.stdout)
        same = self.kgate("--wait", "1", "--node", "cartwmic-g14-wsl", "--", "true", env=pinned)
        self.assertIn("queued: ", same.stdout)
        other = self.kgate("--node", "ubuntu-server-k8s-agent-1", "--", "true", env=pinned)
        self.assertEqual(other.returncode, 0, other.stdout)
        self.assertNotIn("queued", other.stdout)
        unpinned_waits = self.kgate("--wait", "1", "--node", "ubuntu-server-k8s-agent-1", "--", "true", env=self.full(self.waiting()))   # nothing fits anywhere, so nothing fits there
        self.assertIn("queued: ", unpinned_waits.stdout)

    @pruned
    def test_an_unpinned_waiting_pod_does_not_hold_back_a_job_pinned_to_the_g14(self):
        # an unpinned pod cannot use a machine labelled `pinned`, so its wait says nothing about a job pinned to it
        done = self.kgate("--wait", "1", "--node", "cartwmic-g14-wsl", "--", "true", env=self.full(self.waiting()))
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("queued", done.stdout)

    @pruned
    def test_the_main_run_is_not_held_back_by_a_waiting_pr_gate_but_a_pr_gate_is_held_by_the_main_run(self):
        main = self.kgate("--", "true", env={**self.full(self.waiting(cls="kgate")), "KGATE_PRIORITY_CLASS": "kgate-main"})
        self.assertEqual(main.returncode, 0, main.stdout)
        self.assertNotIn("queued", main.stdout)
        first = self.kgate("--", "true", env={**self.full(self.waiting(cls="kgate")), "KGATE_PRIORITY_CLASS": "kgate-first"})
        self.assertEqual(first.returncode, 0, first.stdout)
        gate = self.kgate("--wait", "1", "--", "true", env=self.full(self.waiting(cls="kgate-main")))
        self.assertIn("queued: ", gate.stdout)
        self.assertEqual(self.creates(), 2)

    @pruned
    def test_two_clients_started_together_create_one_pod_while_the_cluster_is_full(self):
        env = {"FAKE_PODS": str(self.tmp / "pods.json"), "FAKE_CREATE_PENDING": "1", "FAKE_POD": "pending"}   # the first pod made fills the cluster
        first = self.start("--wait", "6", "--", "true", env=env)
        second = self.start("--wait", "6", "--", "true", env=env)
        out1, _ = first.communicate(timeout=60)
        out2, _ = second.communicate(timeout=60)
        self.assertEqual(self.creates(), 1, out1 + out2)
        queued = [o for o in (out1, out2) if "queued: " in o]
        self.assertEqual(len(queued), 1, out1 + out2)
        self.assertEqual(sorted((first.returncode, second.returncode)), [69, 69])

    @pruned
    def test_a_job_that_is_stopped_while_queued_ends_143_creates_no_pod_and_leaves_no_ticket(self):
        proc = self.start("--", "true", env=self.full(self.waiting()))
        self.read_until(proc, "queued: ")
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 143, out)
        self.assertEqual(self.creates(), 0)
        self.assertEqual(list((self.state / "kgate" / "queue").glob("kgate-*.json")), [])

    @pruned
    def test_a_job_that_cannot_read_the_waiting_pods_creates_its_pod(self):
        done = self.kgate("--", "true", env={"FAKE_PODS_FAIL": "1"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("could not read the waiting pods", done.stdout)
        self.assertEqual(self.creates(), 1)

    def ticket(self, name, pid, priority=-100, t=1.0, pidns="same"):
        queue = self.state / "kgate" / "queue"
        queue.mkdir(parents=True, exist_ok=True)
        ident = K.proc_identity(pid)
        (queue / (name + ".json")).write_text(json.dumps({"id": name, "pid": pid, "start": ident[0] if ident else "gone", "pidns": K.pid_namespace(), "t": t,
                                                         "shape": {"cpu": 2.0, "mem": float(1 << 30), "disk": float(1 << 30), "pin": None, "priority": priority}}))
        return queue / (name + ".json")

    @pruned
    def test_an_older_live_ticket_that_asks_no_more_holds_the_job_back_until_it_goes(self):
        holder = live_client(self)
        path = self.ticket("kgate-1-1", holder.pid)
        proc = self.start("--", "true")
        self.read_until(proc, "queued: behind kgate-1-1")
        self.assertEqual(self.creates(), 0)
        path.unlink()
        out, _ = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, out)
        self.assertEqual(self.creates(), 1)

    @pruned
    def test_a_lower_priority_ticket_does_not_hold_back_the_main_run_and_a_dead_one_holds_nobody(self):
        holder = live_client(self)
        self.ticket("kgate-1-1", holder.pid)
        main = self.kgate("--", "true", env={"KGATE_PRIORITY_CLASS": "kgate-main"})
        self.assertEqual(main.returncode, 0, main.stdout)
        self.assertNotIn("queued", main.stdout)
        dead = subprocess.Popen(["true"])
        dead.wait()
        ghost = self.ticket("kgate-2-2", dead.pid)
        done = self.kgate("--", "true", env={"KGATE_PRIORITY_CLASS": "kgate-first"})
        self.assertEqual(done.returncode, 0, done.stdout)
        plain = self.kgate("--wait", "1", "--", "true")
        self.assertIn("queued: behind kgate-1-1", plain.stdout)
        self.assertNotIn("kgate-2-2", plain.stdout)
        self.assertFalse(ghost.exists(), "a dead client's ticket is removed")


    @pruned
    def test_a_ticket_past_its_clients_wait_is_cleared_even_when_the_client_looks_alive(self):
        # another pid namespace (the pid cannot be checked) or a stopped client: its ticket must not hold later jobs until their --wait ends
        queue = self.state / "kgate" / "queue"
        holder = live_client(self)
        foreign = self.ticket("kgate-1-1", 4194000)
        foreign.write_text(json.dumps({**json.loads(foreign.read_text()), "pidns": "pid:[4026539999]", "deadline": self.clock.time() - 1000}))
        stopped = self.ticket("kgate-2-2", holder.pid)
        stopped.write_text(json.dumps({**json.loads(stopped.read_text()), "deadline": self.clock.time() - 1000}))
        done = self.kgate("--", "true", env={"KGATE_PRIORITY_CLASS": "kgate-first"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("queued", done.stdout)
        self.assertEqual((self.creates(), foreign.exists(), stopped.exists()), (1, False, False))
        self.assertEqual(list(queue.glob("kgate-*.json")), [])

    @pruned
    def test_a_foreign_ticket_still_inside_its_wait_holds_the_job_back_and_never_longer_than_that_wait(self):
        foreign = self.ticket("kgate-1-1", 4194000)
        foreign.write_text(json.dumps({**json.loads(foreign.read_text()), "pidns": "pid:[4026539999]", "deadline": self.clock.time() + 1.5 - K.QUEUE_STALE_S}))
        done = self.kgate("--wait", "30", "--", "true")   # the grace is added to the deadline: the ticket is stale in 1.5 s
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual((self.creates(), foreign.exists()), (1, False))

    # --- a client in another pid namespace: gone with its namespace, or still running in a live one (dotfiles#786)

    GONE_NAMESPACE = "pid:[4026539999]"

    def queued_client_seen_from_another_namespace(self):
        """A real client waiting in the queue for a full cluster, as a client in another pid namespace looks to this one: its entry and ticket name a namespace
        this test is not in, and a pid that is nothing here. Returns (the client, its job id)."""
        proc = self.start("--", "true", env=self.full(self.waiting()))
        self.read_until(proc, "queued: ")
        (ticket,) = (self.state / "kgate" / "queue").glob("kgate-*.json")
        entry = self.state / "kgate" / "active" / ticket.name
        for path in (ticket, entry):
            path.write_text(json.dumps({**json.loads(path.read_text()), "pidns": self.GONE_NAMESPACE, "pid": 4194000}))
        return proc, ticket.stem

    def test_the_entry_and_ticket_of_a_client_killed_in_a_pid_namespace_that_is_gone_are_ended_by_the_next_job(self):
        proc, gone = self.queued_client_seen_from_another_namespace()
        os.killpg(proc.pid, signal.SIGKILL)   # the container restart: every client in the namespace dies with no end line
        proc.wait()
        done = self.kgate("--wait", "5", "--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("queued", done.stdout, "the dead client's ticket must not hold the queue")
        (end,) = [r for r in self.records() if r["id"] == gone]
        self.assertEqual((end["exit"], end["cancelled"], end["reaped_by"]), (143, True, self.records()[-1]["id"]))
        self.assertIn("kgate: ended %s: its client" % gone, done.stdout)
        self.assertEqual(list((self.state / "kgate" / "queue").glob("kgate-*.json")), [])
        self.assertEqual(list((self.state / "kgate" / "active").glob("kgate-*.json")), [])

    @pruned
    def test_the_entry_and_ticket_of_a_client_still_running_in_another_pid_namespace_are_left_alone(self):
        proc, alive = self.queued_client_seen_from_another_namespace()
        done = self.kgate("--wait", "2", "--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("queued: behind %s" % alive, done.stdout)
        self.assertNotIn(alive, [r["id"] for r in self.records()], "the running client's job was not ended")
        self.assertEqual([c for c in self.calls() if alive in json.dumps(c.get("kubectl", []))], [], "no kubectl call touched the running client's pod")
        self.assertTrue((self.state / "kgate" / "active" / (alive + ".json")).exists())
        self.assertTrue((self.state / "kgate" / "queue" / (alive + ".json")).exists())
        self.assertIsNone(proc.poll())

    def test_a_job_ticket_carries_its_own_wait_deadline(self):
        proc = self.start("--wait", "100", "--", "true", env=self.full(self.waiting()))
        self.read_until(proc, "queued: ")
        (path,) = (self.state / "kgate" / "queue").glob("kgate-*.json")
        deadline = json.loads(path.read_text())["deadline"]
        self.assertTrue(self.clock.time() + 80 < deadline < self.clock.time() + 101, deadline)

    @pruned
    def test_jobs_started_together_on_a_cluster_with_room_do_not_report_a_queue(self):
        # a job that only waits for a neighbour's placement is not reported (the real quiet time), and polls the local queue every 0.1 s here, 0.3 s in the client, not every 3 s
        self.quiet = K.QUEUE_QUIET_S
        procs = [self.start("--", "true") for _ in range(3)]
        outs = [p.communicate(timeout=60)[0] for p in procs]
        for proc, out in zip(procs, outs):
            self.assertEqual(proc.returncode, 0, out)
            self.assertNotIn("queued", out)
            self.assertNotIn("left the queue", out)
        self.assertEqual(self.creates(), 3)
        self.assertTrue(all("queue_wait_s" not in r for r in self.records()), self.records())

    @pruned
    def test_a_wait_on_a_neighbour_that_lasts_is_reported_after_the_quiet_time(self):
        holder = live_client(self)
        self.ticket("kgate-1-1", holder.pid)
        self.quiet = 1.5
        done = self.kgate("--wait", "4", "--", "true")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("queued: behind kgate-1-1", done.stdout)
        self.assertEqual(self.creates(), 0)


QUOTA_LAUNCH = QUEUE_LAUNCH.replace("K.QUEUE_QUIET_S", "K.QUOTA_FIRST_DELAY, K.QUOTA_MAX_DELAY = @DELAYS@\nK.QUEUE_QUIET_S")   # the quota retry, shortened too

# The race admit() re-checks for under the flock: a job ahead is refused by the quota after this job's first look at the queue and before it takes the lock. With
# FAKE_RACE_TICKET set, the stub puts that ticket into the queue at the moment the client first asks for the flock, which is exactly between the two looks.
RACE_HOOK = ("import fcntl, os, shutil\n"
             "_flock, _race = fcntl.flock, os.environ.get('FAKE_RACE_TICKET')\n"
             "def flock(fd, op):\n"
             "    global _race\n"
             "    if _race and op & fcntl.LOCK_EX and str(getattr(fd, 'name', '')).endswith('/queue/.lock'):\n"
             "        shutil.copy(_race, os.path.join(os.path.dirname(os.path.realpath(fd.name)), os.path.basename(_race)))\n"
             "        _race = None\n"
             "    return _flock(fd, op)\n"
             "fcntl.flock = flock\n"
             "sys.exit(")


class QuotaHomelab(OnThreads, unittest.TestCase):
    """The homelab's namespace can carry a ResourceQuota. A create it refuses is waited out in the local queue, with the flock let go while the job sleeps, so a job
    that fits is not held up by one that does not. The fake cluster's quota is requests.cpu 12 (FAKE_QUOTA_CPU); <fake>/quota-full says how much other jobs use.
    A job books half of its --cpu: --cpu 8 asks the quota for 4, --cpu 24 for 12."""
    for _name in ("kgate_popen", "records", "calls", "op_env", "profile"):
        locals()[_name] = getattr(Black, _name)
    for _name in ("read_until",):
        locals()[_name] = getattr(QueueHomelab, _name)

    REAL = {"test_a_large_job_is_not_starved_by_a_stream_of_small_jobs_that_fit",
            "test_a_job_ordered_ahead_is_placed_while_another_sleeps_for_quota",
            "test_a_job_ahead_refused_by_the_quota_after_the_first_look_is_still_waited_behind",
            "test_a_dead_clients_quota_ticket_does_not_block_the_queue",
            "test_a_job_stopped_while_it_waits_for_quota_ends_143_and_leaves_nothing"}

    def stub_text(self):
        text = (QUOTA_LAUNCH % 0).replace("@DELAYS@", "%s, %s" % getattr(self, "delays", (0.2, 0.4)))
        polls = getattr(self, "polls", None)   # (the look at the cluster, the look at the local queue): a test that waits a long stretch of the virtual clock sets longer ones, as each look costs CPU
        if polls:
            assert "K.QUEUE_POLL_S, K.QUEUE_LOCAL_POLL_S = 0.2, 0.1\n" in text
            text = text.replace("K.QUEUE_POLL_S, K.QUEUE_LOCAL_POLL_S = 0.2, 0.1\n", "K.QUEUE_POLL_S, K.QUEUE_LOCAL_POLL_S = %s, %s\n" % polls)
        return text

    def launcher(self):
        return stub_launcher(self.tmp, "quota_launch.py", self.stub_text().replace("sys.exit(", RACE_HOOK))

    def full(self, used, limit=12):
        (self.fake / "quota-full").write_text(str(used))
        return {"FAKE_QUOTA_CPU": str(limit)}

    def room(self):
        (self.fake / "quota-full").unlink()

    def created(self):
        return sum(1 for c in self.calls() if "created" in c)

    def secrets(self):
        path = self.fake / "secrets"
        return sorted(os.listdir(path)) if path.exists() else []

    def refused_creates(self):
        return sum(1 for c in self.calls() if "manifest" in c) - self.created()

    def wait_until_secrets_are_taken_out(self, proc, refusals):
        """Wait for the fake cluster to have refused `refusals` creates and for the Secrets of the last to be gone. Between a refused create and the delete that follows it the
        Secrets are there, so a look at a fixed time can land inside that gap; what the job guarantees is that they are gone before its next try (the fake refuses a Secret that
        is still there). A client that leaves them is refused AlreadyExists, but the fake also refuses the pod for quota, so it keeps retrying and the 30 s limit here is what fails it; one that never retries never gets here."""
        t_end = self.clock.time() + 30
        while self.refused_creates() < refusals or self.secrets():
            self.assertIsNone(proc.poll(), "the job ended while the quota still refused it")
            self.assertLess(self.clock.time(), t_end, "after %d refused creates the Secrets were still there: %s" % (self.refused_creates(), self.secrets()))
            self.clock.advance(0.02)

    @pruned
    def test_a_job_the_quota_refuses_waits_in_the_queue_then_runs(self):
        env = self.full(used=12)
        proc = self.start("--cpu", "8", "--", "sh", "-c", "echo ran-after-the-quota", env=env)
        seen = self.read_until(proc, "queued: waiting for quota: exceeded quota: scratch-cpu, requested: requests.cpu=4, used: requests.cpu=12, limited: requests.cpu=12")
        self.wait_until_secrets_are_taken_out(proc, 3)   # the first create and two retries (at 0.2 s and 0.4 s)
        self.assertEqual(self.created(), 0, "no pod")
        self.assertIsNone(proc.poll())
        self.room()
        out, _ = proc.communicate(timeout=60)
        seen += out
        self.assertEqual(proc.returncode, 0, seen)
        self.assertIn("ran-after-the-quota", seen)
        self.assertEqual(seen.count("waiting for quota"), 1, "the same message is said once")
        self.assertIn("left the queue after", seen)
        self.assertEqual(self.created(), 1)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["ran"], rec["cleanup"]), (0, True, True))
        self.assertGreater(rec["quota_wait_s"], 0.5)

    def waiting_workflow(self):
        git(self.repo, "remote", "set-url", "origin", "https://github.com/cartwmic/dotfiles.git")
        active = self.tmp / "active-2"
        env = {**self.full(used=8, limit=8), "FAKE_NODES": "wide", "FAKE_LABELS": "wide=yes", "FAKE_LARGE": "wide",
               "KGATE_SPLIT_TOKEN": "fixture", "KGATE_QUEUE_ACTIVE": str(active)}
        proc = self.start("--wait", "90", "--", "env", "KGATE_SPLIT_URL=http://localhost",
                          "KGATE_SPLIT_POD=2", "KGATE_WORKFLOW_QUEUE=1", "true", env=env)
        self.read_until(proc, "queued: waiting for quota")
        self.wait_until_secrets_are_taken_out(proc, 1)
        self.assertEqual(self.created(), 0)
        return proc, active

    def test_a_second_workflow_starts_on_the_first_cpu_returned_from_a_full_pool(self):
        self.delays = (8, 8)
        proc, _ = self.waiting_workflow()
        booking = K.workflow_reservation({"cpu": 8, "memory": 4864 << 20}, 7, None, 0)
        self.full(used=booking["cpu"], limit=8)
        out, _ = proc.communicate(timeout=120)
        self.assertEqual(proc.returncode, 0, out)
        self.assertEqual(self.created_cpus(), [1])
        self.assertLess(self.records()[-1]["quota_wait_s"], self.delays[0])

    def test_a_drained_worker_releases_its_ticket_during_quota_backoff(self):
        self.delays = (60, 60)
        proc, active = self.waiting_workflow()
        (ticket,) = (self.state / "kgate" / "queue").glob("kgate-*.json")
        active.write_text("0")
        out, _ = proc.communicate(timeout=60)
        self.assertFalse(ticket.exists())
        self.assertLess(self.records()[-1]["duration_s"], self.delays[0])
        self.assertEqual(proc.returncode, 69, out)
        self.assertTrue(self.records()[-1]["queue_drained"])
        self.assertEqual(self.refused_creates(), 1)

    def refused_job(self, env, *args, wait="60"):
        """A job the quota refuses (it asks more than is free), started and waiting in the queue: the process, its ticket and what it said so far."""
        proc = self.start("--wait", wait, "--cpu", "24", *args, "--", "sh", "-c", "echo large-ran", env=env)
        said = self.read_until(proc, "queued: waiting for quota")
        (path,) = (self.state / "kgate" / "queue").glob("kgate-*.json")
        return proc, path, said

    def created_cpus(self):
        """The CPU of each pod the fake cluster accepted, in the order it accepted them."""
        asked = {}
        for c in self.calls():
            for item in c.get("manifest", {}).get("items", []):
                if item["kind"] == "Pod":
                    asked[item["metadata"]["name"]] = int(item["spec"]["containers"][0]["resources"]["requests"]["cpu"])
        return [asked[c["created"]] for c in self.calls() if "created" in c]

    @pruned
    def test_a_job_ordered_ahead_is_placed_while_another_sleeps_for_quota(self):
        self.delays = (60, 60)   # the first job sleeps a minute between its tries: holding the flock that long would stop the job ahead of it from being placed
        env = self.full(used=4)   # 8 of the 12 are free: the first job asks 12
        first, _, said = self.refused_job(env)
        second = self.kgate("--wait", "20", "--cpu", "8", "--", "sh", "-c", "echo second-ran", env={**env, "KGATE_PRIORITY_CLASS": "kgate-first"})   # a higher priority: ordered before the first
        self.assertEqual(second.returncode, 0, second.stdout)
        self.assertIn("second-ran", second.stdout)
        self.assertNotIn("another job is being placed", second.stdout)
        self.assertNotIn("queued", second.stdout)
        self.assertIsNone(first.poll(), "the first is still waiting")
        self.assertEqual(self.created(), 1)
        first.send_signal(signal.SIGTERM)
        first.communicate(timeout=30)
        self.assertIn("queued: waiting for quota", said)

    @pruned
    def test_a_job_the_quota_refused_keeps_its_place_and_runs_before_later_jobs_that_fit(self):
        # 4 of the 12 CPU are in use elsewhere. The large job (12) is refused; three small jobs (4) arrive after it and would each fit. They wait behind it.
        env = {**self.full(used=4), "FAKE_QUOTA_HOLD": "1"}
        large, ticket, _ = self.refused_job(env)
        small = [self.start("--wait", "60", "--cpu", "8", "--", "sh", "-c", "echo small-ran", env=env) for _ in range(3)]
        seen = [self.read_until(p, "queued: behind %s, which the quota refused and was first" % ticket.stem) for p in small]
        self.assertEqual((self.created(), [p.poll() for p in small]), (0, [None] * 3), "no later job takes the quota the large job waits for")
        self.room()   # the other 4 CPU are freed: the large job fits at its next try
        outs = [seen[i] + p.communicate(timeout=60)[0] for i, p in enumerate(small)]
        large_out, _ = large.communicate(timeout=60)
        self.assertEqual((large.returncode, [p.returncode for p in small]), (0, [0, 0, 0]), large_out + "".join(outs))
        self.assertIn("large-ran", large_out)
        self.assertTrue(all("small-ran" in o for o in outs))
        self.assertEqual(self.created_cpus()[0], 12, "the large job's pod is the first one the cluster accepted")
        self.assertEqual(sorted(self.created_cpus()), [4, 4, 4, 12])

    def test_a_large_job_is_not_starved_by_a_stream_of_small_jobs_that_fit(self):
        # quota 12 CPU. One small job (4) is running. The large job (12) is refused, and small jobs keep arriving, each of which would fit, so the quota is never
        # empty for the large job to take it. Without a place in line the large job waits out its whole --wait while the small ones run.
        # The small jobs run until the test lets them go (a line on a fifo), so the order does not depend on how fast a client starts: the first goes once the large
        # job is queued and the others are all waiting; the rest go once the large job has run.
        gates = []
        for name in ("first", "rest"):
            gate = self.tmp / ("gate-" + name)
            os.mkfifo(gate)
            fd = os.open(gate, os.O_RDWR)   # held open here, so a line written before the job reads it is kept
            self.addCleanup(lambda fd=fd: (os.write(fd, b"\n" * 20), os.close(fd)))   # a failed test lets every small job go
            gates.append((gate, fd))
        (first_gate, first_fd), (rest_gate, rest_fd) = gates
        env = {**self.full(used=0), "FAKE_QUOTA_HOLD": "1"}

        def small(gate):
            return self.start("--wait", "300", "--cpu", "8", "--", "sh", "-c", "read hold < %s; echo small-ran" % gate, env=env)   # --wait only ends a job that hangs

        stream = [small(first_gate)]
        self.read_until(stream[0], "pod running")
        large = self.start("--wait", "300", "--cpu", "24", "--", "sh", "-c", "echo large-ran", env=env)   # --wait only ends a job that hangs: a starved large job is seen below, when a small job is placed ahead of it
        self.read_until(large, "queued: waiting for quota")
        for _ in range(12):
            stream.append(small(rest_gate))
        for p in stream[1:]:   # each later small job says it is queued, or (if it was placed ahead of the large job) that its pod is running: one line or the other always comes
            said = ""
            for line in p.stdout:
                said += line
                if "queued: behind" in line or "pod running" in line:
                    break
            self.assertIn("queued: behind", said, "a small job that fit was placed ahead of the large one")
        os.write(first_fd, b"\n")
        large_out, _ = large.communicate(timeout=60)
        os.write(rest_fd, b"\n" * 12)
        outs = [p.communicate(timeout=90)[0] for p in stream]
        self.assertEqual(large.returncode, 0, "the large job timed out while %d small jobs ran:\n%s" % (sum("small-ran" in o for o in outs), large_out))
        self.assertIn("large-ran", large_out)
        self.assertEqual([p.returncode for p in stream], [0] * 13, "".join(outs))
        self.assertEqual(self.created_cpus()[:2], [4, 12], "after the small job that was already running, the large job's pod is the next one the cluster accepted")

    @pruned
    def test_a_small_job_does_not_wait_behind_a_job_the_quota_has_not_refused(self):
        # no refusal, no mark: a large job ahead that has not been refused yet is not a reason to wait (the older rule: only a job that asks no more holds one back)
        holder = live_client(self)
        queue = self.state / "kgate" / "queue"
        queue.mkdir(parents=True)
        ident = K.proc_identity(holder.pid)
        (queue / "kgate-1-1.json").write_text(json.dumps({"id": "kgate-1-1", "pid": holder.pid, "start": ident[0], "pidns": K.pid_namespace(), "t": 1.0,
                                                          "shape": {"cpu": 12.0, "mem": float(1 << 30), "disk": float(4 << 30), "pin": None, "priority": -100}}))
        done = self.kgate("--wait", "20", "--cpu", "8", "--", "sh", "-c", "echo small-ran", env=self.full(used=4))
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("queued", done.stdout)

    @pruned
    def test_a_job_ahead_refused_by_the_quota_after_the_first_look_is_still_waited_behind(self):
        # The job looks at the queue (nothing ahead), then asks for the flock. In between, a job ordered before it is refused by the quota and marks its ticket. The look
        # under the flock must see that ticket: the cluster shows no waiting pod (cluster_full is None), so without the second look the job would create its pod ahead of it.
        holder = live_client(self)
        ident = K.proc_identity(holder.pid)
        race = self.tmp / "kgate-1-1.json"   # not in the queue yet: the stub moves it in when the client first asks for the flock
        race.write_text(json.dumps({"id": "kgate-1-1", "pid": holder.pid, "start": ident[0], "pidns": K.pid_namespace(), "t": 1.0, "quota": True,
                                    "shape": {"cpu": 12.0, "mem": float(1 << 30), "disk": float(4 << 30), "pin": None, "priority": -100}}))   # asks more than this job: only its mark holds this job back
        proc = self.start("--wait", "60", "--cpu", "8", "--", "sh", "-c", "echo ran-after-it", env={**self.full(used=4), "FAKE_RACE_TICKET": str(race)})
        seen = self.read_until(proc, "queued: behind kgate-1-1, which the quota refused and was first")
        # The line above is what the look under the flock says when it sees the mark: a client without that look makes its pod and never says it. No pod, and still running.
        self.assertEqual((self.created(), proc.poll()), (0, None), "no pod is made ahead of the job the quota refused")
        (self.state / "kgate" / "queue" / "kgate-1-1.json").unlink()   # the job ahead gives up its place
        out, _ = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, seen + out)
        self.assertIn("ran-after-it", out)
        self.assertEqual(self.created(), 1)

    @pruned
    def test_a_dead_clients_quota_ticket_does_not_block_the_queue(self):
        env = self.full(used=4)
        large, ticket, _ = self.refused_job(env)
        large.kill()   # no cleanup: the ticket is left behind, marked
        large.wait()
        self.assertTrue(ticket.exists(), "the killed client could not remove its ticket")
        done = self.kgate("--wait", "20", "--cpu", "8", "--", "sh", "-c", "echo small-ran", env=env)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("small-ran", done.stdout)
        self.assertFalse(ticket.exists(), "the dead client's ticket is cleared")

    @pruned
    def test_a_job_that_gives_up_leaves_its_place(self):
        env = self.full(used=4)
        done = self.kgate("--wait", "2", "--cpu", "24", "--", "true", env=env)
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertEqual(list((self.state / "kgate" / "queue").glob("kgate-*.json")), [])
        after = self.kgate("--wait", "20", "--cpu", "8", "--", "sh", "-c", "echo small-ran", env=env)
        self.assertEqual(after.returncode, 0, after.stdout)

    def test_a_job_held_behind_a_refused_one_ends_at_its_wait_and_says_the_quota_is_why(self):
        env = self.full(used=4)
        large, _, _ = self.refused_job(env)
        done = self.kgate("--wait", "2", "--cpu", "8", "--", "true", env=env)
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertRegex(self.records()[-1]["reason"], r"^pod did not start within 2s: Unschedulable \(queued, behind kgate-[^,]+, which the quota refused and was first\)$")
        self.assertEqual(self.created(), 0)

    def hold(self):
        return {**self.full(used=12), "FAKE_QUOTA_NAME": "kgate-hold"}

    @pruned
    def test_a_cluster_hold_longer_than_wait_is_waited_out_not_counted_against_it(self):
        proc = self.start("--wait", "3", "--cpu", "8", "--", "sh", "-c", "echo ran-after-the-hold", env=self.hold())
        seen = self.read_until(proc, "a cluster hold: not counted against --wait")
        (path,) = (self.state / "kgate" / "queue").glob("kgate-*.json")
        before = json.loads(path.read_text())["deadline"]   # --wait 3 from the start, plus what the hold has taken so far
        self.clock.advance(5)   # past --wait 3
        self.clock.wait_for(lambda: proc.poll() is not None or json.loads(path.read_text())["deadline"] > before, "the ticket's deadline to move with the hold")
        self.assertIsNone(proc.poll(), "the hold does not end the job at --wait")
        (path,) = (self.state / "kgate" / "queue").glob("kgate-*.json")
        ticket = json.loads(path.read_text())
        self.assertGreater(ticket["deadline"], before, "the ticket's deadline moves with the hold; a later client would otherwise forget it as stale")
        self.room()
        out, _ = proc.communicate(timeout=60)
        seen += out
        self.assertEqual(proc.returncode, 0, seen)
        self.assertIn("ran-after-the-hold", seen)

    @pruned
    def test_a_held_job_still_has_its_wait_for_a_pod_that_takes_several_polls(self):
        env = {**self.hold(), "FAKE_POD": "slow", "FAKE_READY_AFTER": "2"}   # the pod needs three reads, as a real pod does (ContainerCreating, image pull)
        proc = self.start("--wait", "3", "--cpu", "8", "--", "sh", "-c", "echo ran-after-the-hold", env=env)
        seen = self.read_until(proc, "a cluster hold: not counted against --wait")
        self.clock.advance(5)   # past --wait 3
        self.room()
        out, _ = proc.communicate(timeout=60)
        seen += out
        self.assertEqual(proc.returncode, 0, seen)
        self.assertIn("ran-after-the-hold", seen)
        self.assertGreaterEqual(self.records()[-1]["hold_wait_s"], 5)

    def test_a_job_behind_a_held_job_does_not_run_out_its_wait_either(self):
        self.clock.stuck_s = None   # the clock moves only when every client and this test are waiting: a slow look at the queue on a busy host cannot spend the second job's --wait
        self.polls, self.delays = (0.2, 1), (0.2, 4)   # 30 s of the virtual clock go by below: at the shortened looks (0.1 s, 0.4 s) that is 375 looks and 1.4 s of CPU, at these 40 and 0.4 s
        env = self.hold()
        first = self.start("--wait", "20", "--cpu", "8", "--", "sh", "-c", "echo first-ran", env=env)
        seen_first = self.read_until(first, "a cluster hold: not counted against --wait")
        second = self.start("--wait", "20", "--cpu", "8", "--", "sh", "-c", "echo second-ran", env=env)
        seen_second = self.read_until(second, "queued: behind ")
        self.clock.advance(30)   # past --wait 20, for both: the clock is virtual, and a --wait this long is more than any real stall of a busy host
        self.assertIsNone(first.poll())
        self.assertIsNone(second.poll(), "the job ordered after a held job keeps waiting")
        self.room()
        out1, _ = first.communicate(timeout=60)
        out2, _ = second.communicate(timeout=60)
        self.assertEqual((first.returncode, second.returncode), (0, 0), (seen_first + out1, seen_second + out2))
        self.assertIn("first-ran", seen_first + out1)
        self.assertIn("second-ran", seen_second + out2)
        for rec in self.records():
            self.assertGreaterEqual(rec["hold_wait_s"], 30, rec)   # the held job, and the one queued behind it

    @pruned
    def test_a_request_above_the_quotas_own_limit_fails_at_once(self):
        done = self.kgate("--wait", "600", "--cpu", "32", "--", "true", env={"FAKE_QUOTA_CPU": "12"})
        self.assertEqual(done.returncode, 69, done.stdout)
        rec = self.records()[-1]
        self.assertRegex(rec["reason"], r"^request exceeds the namespace quota: exceeded quota: scratch-cpu, requested: requests.cpu=16, used: requests.cpu=0, limited: requests.cpu=12$")
        self.assertNotIn("queued", done.stdout)
        self.assertEqual((self.created(), rec["ran"], rec["cleanup"], self.secrets()), (0, False, True, []))

    @pruned
    def test_a_quota_that_never_frees_ends_at_the_deadline_with_the_message(self):
        done = self.kgate("--wait", "3", "--cpu", "8", "--", "true", env=self.full(used=12))
        self.assertEqual(done.returncode, 69, done.stdout)
        rec = self.records()[-1]
        self.assertRegex(rec["reason"], r"^quota not available within 3s: exceeded quota: scratch-cpu, requested: requests.cpu=4, used: requests.cpu=12, limited: requests.cpu=12$")
        self.assertIn("quota_wait_s", rec)
        self.assertEqual((self.created(), rec["ran"], rec["cleanup"], self.secrets()), (0, False, True, []))

    @pruned
    def test_the_quota_wait_is_never_longer_than_the_queue_wait_it_is_counted_in(self):
        # The pod's Secrets are deleted after the refusal. That delete takes 2 s here; the quota's clock starts at the refusal, so the queue's must too: quota_wait_s is
        # counted inside queue_wait_s (docs/kgate.md, "Record").
        done = self.kgate("--wait", "4", "--cpu", "8", "--", "true", env={**self.full(used=12), "FAKE_DELETE_SLOW": "2"})
        self.assertEqual(done.returncode, 69, done.stdout)
        rec = self.records()[-1]
        self.assertGreater(rec["quota_wait_s"], 2, rec)   # the delete's 2 s are part of the wait for quota
        self.assertLessEqual(rec["quota_wait_s"], rec["queue_wait_s"], rec)

    @pruned
    def test_any_other_refusal_stays_fatal_even_when_it_says_exceeded_quota(self):
        for text in ("Error from server (Forbidden): pods is forbidden: violates PodSecurity",
                     "error: the webhook said exceeded quota: please stop"):
            done = self.kgate("--wait", "600", "--cpu", "8", "--", "true", env={"FAKE_QUOTA_CPU": "12", "FAKE_CREATE_ERROR": text})
            self.assertEqual(done.returncode, 69, done.stdout)
            self.assertEqual(self.records()[-1]["reason"], "could not create the pod: " + text)
            self.assertNotIn("queued", done.stdout)

    @pruned
    def test_a_job_stopped_while_it_waits_for_quota_ends_143_and_leaves_nothing(self):
        proc = self.start("--cpu", "8", "--", "true", env=self.full(used=12))
        self.read_until(proc, "queued: waiting for quota")
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 143, out)
        self.assertEqual((self.created(), self.secrets()), (0, []))
        self.assertEqual(list((self.state / "kgate" / "queue").glob("kgate-*.json")), [])


class PodLostReason(unittest.TestCase):
    """dotfiles: 86 jobs in a week were lost pods with no reason printed. The reason is read from the cluster before the pod is deleted."""
    for _name in ("kgate", "launcher", "records", "calls", "op_env", "profile", "setUp"):
        locals()[_name] = getattr(Black, _name)

    def test_a_pod_lost_by_the_oom_killer_says_so(self):
        done = self.kgate("--", "sh", "-c", "echo started; sleep infinity", env={"FAKE_DIE": "1", "FAKE_OOM_KILLS": "1"})
        self.assertEqual(done.returncode, 69, done.stdout)
        rec = self.records()[-1]
        self.assertTrue(rec["reason"].startswith("lost the pod before CMD finished (kubectl exit 255); the result is unknown and the job is not rerun. " + K.LOST_ADVICE + "; pod end reason: "), rec["reason"])
        self.assertIn("memory cgroup killed 1 process(es) for running out of memory", rec["reason"])
        self.assertIn("container still running", rec["reason"])
        self.assertEqual(rec["lost_pod"], rec["reason"].split("pod end reason: ")[1])
        self.assertIn("pod end reason: ", done.stdout)

    @pruned
    def test_a_pod_that_is_gone_says_so_and_names_the_events(self):
        done = self.kgate("--", "sh", "-c", "echo started; sleep infinity", env={"FAKE_DIE": "1", "FAKE_EVICT_EVENT": "-", "FAKE_EVICT_GONE": "1"})
        self.assertEqual(done.returncode, 69, done.stdout)
        reason = self.records()[-1]["reason"]
        self.assertIn("pod end reason: the pod is gone (Error from server (NotFound)", reason)
        self.assertIn("event Killing: Stopping container job", reason)

    @pruned
    def test_a_failed_read_of_the_pod_while_waiting_is_retried_and_the_job_runs(self):
        # the API server times out on the first two reads of the pod (the first is the queue's own look after the create), then recovers
        done = self.kgate("--", "true", env={"FAKE_GET_FAIL_FIRST": "2"})
        self.assertEqual(done.returncode, 0, done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["ran"], rec["reason"]), (0, True, None))
        reads = [c for c in self.calls() if c.get("kubectl", [])[:2] == ["get", "pod"] and "json" in c["kubectl"]]
        self.assertGreaterEqual(len(reads), 3)

    @pruned
    def test_a_lost_pod_with_nothing_wrong_to_read_still_keeps_todays_text_first(self):
        done = self.kgate("--", "sh", "-c", "echo started; sleep infinity", env={"FAKE_DIE": "1"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertTrue(self.records()[-1]["reason"].startswith("lost the pod before CMD finished (kubectl exit 255); the result is unknown and the job is not rerun"))
        self.assertNotIn("oom", self.records()[-1]["reason"].lower())


# ---------------------------------------------------------------- a process CMD leaves behind does not keep the job alive

ORPHAN_STREAM_LAUNCH = ("import importlib.machinery, importlib.util, sys\n"
                        "loader = importlib.machinery.SourceFileLoader('kg', sys.argv[1])\n"
                        "K = importlib.util.module_from_spec(importlib.util.spec_from_loader('kg', loader))\n"
                        "loader.exec_module(K)\n"
                        "K.END_GRACE_S = 1\n"     # the wait after the end line, shortened
                        "sys.exit(K.main(sys.argv[2:]))\n")


class LeftBehindProcess:
    """CMD starts a background process that outlives it and holds the exec stream open (five coordinator jobs, 2026-11-16, held their pods for hours). The job
    returns with CMD's exit code soon after the end line and the pod is deleted. Run for both cluster kinds."""

    def launcher(self):
        return stub_launcher(self.tmp, "orphan_stream_launch.py", ORPHAN_STREAM_LAUNCH)

    # The process CMD leaves behind never ends by itself (`sleep infinity`; the delete of the pod ends it), so a client that waits for the stream to close waits
    # for ever: no bound on how long a cut takes is asserted, and a client that never cuts is stopped by the hang guard below, which fails the test.
    CUT = "CMD left a process holding the exec stream; not waiting for it"
    HANG_GUARD = 120   # real seconds: the cut is END_GRACE_S after the end line, so only a client that does not cut gets here

    def run_orphan(self, command):
        def hung(*_):
            raise AssertionError("the job is still waiting for the process CMD left behind")
        before = signal.signal(signal.SIGALRM, hung)
        signal.alarm(self.HANG_GUARD)   # safety-deadline: the client does not cut the stream
        try:
            return self.job("--", "sh", "-c", command)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, before)

    def test_a_background_process_holding_stdout_does_not_hold_the_job(self):
        done = self.run_orphan("( sleep infinity ) & echo hi; exit 3")
        self.assertEqual(done.returncode, 3, done.stdout)
        self.assertIn(self.CUT, done.stdout)
        self.assertIn("hi", done.stdout)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["reason"], rec["ran"]), (3, None, True))
        self.assertIn(rec["id"], (self.fake / "deleted-pods").read_text().split(), "the pod was deleted")
        self.assertTrue(rec["cleanup"])

    def test_the_end_and_peak_lines_still_print(self):
        done = self.run_orphan("( sleep infinity ) & exit 0")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertRegex(done.stdout, r"kgate\[[^\]]+\]: peak ")
        self.assertRegex(done.stdout, r"kgate\[[^\]]+\]: end \d+ exit 0")

    def test_a_leftover_process_that_keeps_writing_after_the_end_line_is_still_cut_off(self):
        # a stream that never goes quiet must not re-arm the grace: the cut is at END_GRACE_S after the end line, not after the last output
        # the noise is paced by a read that times out on a fifo nothing writes to (a pace for the writer, not a wait of the test)
        noise = "exec 3<> \"$KGATE_OUT/pace\"; while :; do echo noise; read -t 0.1 -u 3 _; done"
        done = self.run_orphan("mkfifo \"$KGATE_OUT/pace\"; ( exec bash -c '%s' ) & echo hi; exit 3" % noise.replace("'", "'\\''"))
        self.assertEqual(done.returncode, 3, done.stdout)
        self.assertRegex(done.stdout, r"kgate\[[^\]]+\]: end \d+ exit 3")
        self.assertIn(self.CUT, done.stdout)
        self.assertIn(self.records()[-1]["id"], (self.fake / "deleted-pods").read_text().split(), "the pod was deleted")

    def test_a_command_that_leaves_nothing_behind_does_not_wait(self):
        done = self.run_orphan("exit 4")
        self.assertEqual(done.returncode, 4, done.stdout)
        self.assertNotIn("not waiting", done.stdout)


class LeftBehindHomelab(LeftBehindProcess, unittest.TestCase):
    for _name in ("kgate", "records", "calls", "op_env", "profile", "setUp"):
        locals()[_name] = getattr(Black, _name)

    def job(self, *args, env=None):
        return self.kgate(*args, env=env)
    test_a_background_process_holding_stdout_does_not_hold_the_job = pruned(LeftBehindProcess.test_a_background_process_holding_stdout_does_not_hold_the_job)
    test_a_command_that_leaves_nothing_behind_does_not_wait = pruned(LeftBehindProcess.test_a_command_that_leaves_nothing_behind_does_not_wait)
    test_a_leftover_process_that_keeps_writing_after_the_end_line_is_still_cut_off = pruned(LeftBehindProcess.test_a_leftover_process_that_keeps_writing_after_the_end_line_is_still_cut_off)
    test_the_end_and_peak_lines_still_print = pruned(LeftBehindProcess.test_the_end_and_peak_lines_still_print)


class LeftBehindKubectl(LeftBehindProcess, unittest.TestCase):
    for _name in ("kgate", "records", "calls", "op_token_checks", "op_env"):
        locals()[_name] = getattr(Black, _name)
    for _name in ("setUp", "write_cluster", "profile", "run_kgate", "kcalls"):
        locals()[_name] = getattr(KubectlBlack, _name)

    def job(self, *args, env=None):
        return self.run_kgate(*args, env=env)
    test_a_background_process_holding_stdout_does_not_hold_the_job = pruned(LeftBehindProcess.test_a_background_process_holding_stdout_does_not_hold_the_job)
    test_a_command_that_leaves_nothing_behind_does_not_wait = pruned(LeftBehindProcess.test_a_command_that_leaves_nothing_behind_does_not_wait)
    test_a_leftover_process_that_keeps_writing_after_the_end_line_is_still_cut_off = pruned(LeftBehindProcess.test_a_leftover_process_that_keeps_writing_after_the_end_line_is_still_cut_off)
    test_the_end_and_peak_lines_still_print = pruned(LeftBehindProcess.test_the_end_and_peak_lines_still_print)


# ---------------------------------------------------------------- an interrupted client deletes its pod, or leaves the entry that finds it (dotfiles#481)

class InterruptDeletesThePod:
    """A stop of the client while its pod is Pending/Unschedulable. On 2026-11-16 a stop that signals the whole process group reached the client twice (the
    group's signal, and run-and-wake forwarding it): the second one raised inside the cleanup, the client died with the delete unfinished, and its registry
    entry went with it. Run for both cluster kinds."""
    launch = ORPHAN_LAUNCH

    def launcher(self):
        return stub_launcher(self.tmp, "orphan_launch.py", self.launch)

    def deleted(self):
        path = self.fake / "deleted-pods"
        return path.read_text().split() if path.exists() else []

    def active(self):
        return self.state / "kgate" / "active"

    def pending_client(self, env=None):
        """A client whose pod stays Pending; returns it once it is waiting for the pod, with the output read so far."""
        proc = self.job_popen("--", "true", env={"FAKE_POD": "pending", **(env or {})})
        self.addCleanup(lambda: (proc.poll() is None and os.killpg(proc.pid, 9), proc.wait(), proc.stdout.close()))
        seen = ""
        for line in proc.stdout:
            seen += line
            if "waiting for the pod: " in line:
                break
        self.assertIn("waiting for the pod: ", seen)
        return proc, seen

    def wait_for(self, path, secs=20):
        t_end = time.time() + secs
        while not path.exists():   # safety-deadline: the file never appeared
            if time.time() > t_end:
                self.fail("never appeared: %s" % path)
            time.sleep(0.05)

    def test_one_stop_while_the_pod_is_pending_deletes_it(self):
        proc, seen = self.pending_client()
        proc.send_signal(signal.SIGTERM)
        rest = seen + proc.stdout.read()
        self.assertEqual(proc.wait(timeout=60), 143, rest)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["reason"], rec["cleanup"]), (143, "interrupted (SIGTERM)", True))
        self.assertIn(rec["id"], self.deleted())
        self.assertFalse((self.active() / (rec["id"] + ".json")).exists())

    def cancel_during_a_create(self):
        """kgate cancel while the client waits for quota and its second create is in flight: that create answers nothing until the stop ends it."""
        self.launch = PLAIN_LAUNCH.replace("sys.exit(", "K.QUOTA_FIRST_DELAY = 0.2\nsys.exit(")   # the deletes keep their full time: a fake that is a process starts slowly on a busy computer
        (self.fake / "quota-full").write_text("12")
        proc = self.job_popen("--", "true", env={"FAKE_QUOTA": "always", "FAKE_QUOTA_CPU": "12", "FAKE_CREATE_HANG": "2"})
        self.addCleanup(lambda: (proc.poll() is None and os.killpg(proc.pid, 9), proc.wait(), proc.stdout.close()))
        self.wait_for(self.fake / "create-hangs", secs=120)
        job_id = next(self.active().glob("*.json")).stem
        done = self.job("cancel", job_id)
        self.assertEqual(done.returncode, 0, done.stdout)
        out = proc.stdout.read()
        self.assertEqual(proc.wait(timeout=60), 143, out)
        self.assertIn("waiting for quota", out)
        rec = self.records()[-1]
        self.assertEqual((rec["id"], rec["exit"], rec["reason"], rec["cancelled"], rec["cleanup"]), (job_id, 143, "cancelled by kgate cancel", True, True))
        self.assertIn(job_id, self.deleted())
        self.assertEqual(list(self.active().glob("*.json")), [])

    def test_kgate_cancel_during_a_create_ends_143(self):
        self.cancel_during_a_create()

    def test_kgate_cancel_during_a_create_that_is_a_process_ends_143(self):
        for path in (self.bin / "ssh", self.bin / "kubectl"):
            if path.exists():
                path.write_text(path.read_text() + "# not the fake's own text any more, so the client starts it (inproc.fakes_in_process)\n")
        self.cancel_during_a_create()

    def stop_twice(self, first, second):
        proc, seen = self.pending_client(env={"FAKE_DELETE_SLOW": "hang"})
        proc.send_signal(first)
        self.wait_for(self.fake / "delete-started")          # the cleanup's delete is in flight
        os.killpg(proc.pid, second)                          # the stop that signals the whole group: this client and the delete it runs
        rest = seen + proc.stdout.read()
        return proc, rest

    def test_a_second_sigterm_during_the_delete_does_not_stop_the_cleanup(self):
        proc, rest = self.stop_twice(signal.SIGTERM, signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=60), 143, rest)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["reason"], rec["cleanup"]), (143, "interrupted (SIGTERM)", True))
        self.assertIn(rec["id"], self.deleted(), "the pod was deleted")
        self.assertGreater(rec["cleanup_attempts"], 1, "the delete the signal cut off was tried again")
        self.assertFalse((self.active() / (rec["id"] + ".json")).exists())
        self.assertIn("kgate: exit 143 (interrupted (SIGTERM))", rest)

    def test_a_second_sigint_during_the_delete_does_not_stop_the_cleanup(self):
        proc, rest = self.stop_twice(signal.SIGINT, signal.SIGINT)
        self.assertEqual(proc.wait(timeout=60), 130, rest)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["reason"], rec["cleanup"]), (130, "interrupted (SIGINT)", True))
        self.assertIn(rec["id"], self.deleted(), "the pod was deleted")
        self.assertFalse((self.active() / (rec["id"] + ".json")).exists())

    def left_behind(self):
        """A client stopped while Pending whose delete never succeeds: returns the job id."""
        proc, seen = self.pending_client(env={"FAKE_DELETE_FAIL": "always"})
        proc.send_signal(signal.SIGTERM)
        rest = seen + proc.stdout.read()
        self.assertEqual(proc.wait(timeout=60), 143, rest)
        rec = self.records()[-1]
        self.assertEqual((rec["exit"], rec["cleanup"]), (143, False))
        self.assertEqual(self.deleted(), [])
        return rec["id"]

    def test_a_delete_that_is_not_confirmed_keeps_the_entry_and_the_next_client_deletes_the_pod(self):
        job_id = self.left_behind()
        self.assertTrue((self.active() / (job_id + ".json")).exists(), "the entry that finds the pod is kept")
        done = self.job("--", "true")                                   # the next client
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("ended %s: its client ended without confirming the pod delete; pod deleted" % job_id, done.stdout)
        self.assertIn(job_id, self.deleted())
        self.assertFalse((self.active() / (job_id + ".json")).exists())
        self.assertEqual([r["exit"] for r in self.records() if r["id"] == job_id], [143], "its own end line stays the only one")

    def test_kgate_cancel_deletes_the_pod_of_a_client_that_could_not(self):
        job_id = self.left_behind()
        done = self.job("cancel", job_id)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("ended: exit 143 (interrupted (SIGTERM))", done.stdout)
        self.assertIn(job_id, self.deleted())
        self.assertFalse((self.active() / (job_id + ".json")).exists())

    def test_a_cancel_whose_delete_fails_keeps_the_entry(self):
        stale = self.active()
        stale.mkdir(parents=True, exist_ok=True)
        corpse = live_client(self)
        start, command = K.proc_identity(corpse.pid)
        job_id = "kgate-1700000003-333"
        entry = {"id": job_id, "job": None, "pid": corpse.pid, "pidns": K.pid_namespace(), "start": start, "proc_cmd": command, "cwd": str(self.repo), "argv": ["kgate", "--", "sleep"],
                 "cmd": "sleep infinity", "node": "n", "cluster": self.cluster_name}
        (stale / (job_id + ".json")).write_text(json.dumps(entry))
        corpse.kill()
        corpse.wait()
        done = self.job("cancel", job_id, env={"FAKE_DELETE_FAIL": "always"})
        self.assertIn("delete not confirmed", done.stdout)
        self.assertTrue((stale / (job_id + ".json")).exists(), "the pod may still be there: the entry stays")
        done = self.job("cancel", job_id)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertFalse((stale / (job_id + ".json")).exists())


class InterruptHomelab(InterruptDeletesThePod, unittest.TestCase):
    for _name in ("kgate", "kgate_popen", "records", "calls", "op_env", "profile", "setUp"):
        locals()[_name] = getattr(Black, _name)
    cluster_name = "homelab"

    def job(self, *args, env=None):
        return self.kgate(*args, env=env)

    def job_popen(self, *args, env=None):
        return self.kgate_popen(*args, env=env)
    test_a_delete_that_is_not_confirmed_keeps_the_entry_and_the_next_client_deletes_the_pod = pruned(InterruptDeletesThePod.test_a_delete_that_is_not_confirmed_keeps_the_entry_and_the_next_client_deletes_the_pod)
    test_a_second_sigint_during_the_delete_does_not_stop_the_cleanup = pruned(InterruptDeletesThePod.test_a_second_sigint_during_the_delete_does_not_stop_the_cleanup)
    test_a_second_sigterm_during_the_delete_does_not_stop_the_cleanup = pruned(InterruptDeletesThePod.test_a_second_sigterm_during_the_delete_does_not_stop_the_cleanup)
    test_kgate_cancel_deletes_the_pod_of_a_client_that_could_not = pruned(InterruptDeletesThePod.test_kgate_cancel_deletes_the_pod_of_a_client_that_could_not)
    test_one_stop_while_the_pod_is_pending_deletes_it = pruned(InterruptDeletesThePod.test_one_stop_while_the_pod_is_pending_deletes_it)


class InterruptKubectl(InterruptDeletesThePod, unittest.TestCase):
    for _name in ("kgate", "kgate_popen", "records", "calls", "op_token_checks", "op_env"):
        locals()[_name] = getattr(Black, _name)
    for _name in ("setUp", "write_cluster", "profile", "run_kgate", "kcalls"):
        locals()[_name] = getattr(KubectlBlack, _name)
    cluster_name = "example"

    def job(self, *args, env=None):
        return self.run_kgate(*args, env=env)

    def job_popen(self, *args, env=None):
        return self.kgate_popen(*args, host="", env={**self.cmd_env, **(env or {})})
    test_a_delete_that_is_not_confirmed_keeps_the_entry_and_the_next_client_deletes_the_pod = pruned(InterruptDeletesThePod.test_a_delete_that_is_not_confirmed_keeps_the_entry_and_the_next_client_deletes_the_pod)
    test_a_second_sigterm_during_the_delete_does_not_stop_the_cleanup = pruned(InterruptDeletesThePod.test_a_second_sigterm_during_the_delete_does_not_stop_the_cleanup)
    test_kgate_cancel_deletes_the_pod_of_a_client_that_could_not = pruned(InterruptDeletesThePod.test_kgate_cancel_deletes_the_pod_of_a_client_that_could_not)


class SshMux:
    """The homelab adapter runs every ssh of one job through one multiplexed connection (master-1's sshd drops handshakes beyond MaxStartups 10:30:100, and a
    job waiting for a pod used to open a new ssh every 2 s, so 2026-11-16's queued jobs died with exit 69), and closes it on every way out of the job."""

    def launcher(self):
        return stub_launcher(self.tmp, "orphan_launch.py", ORPHAN_LAUNCH)

    def ssh_calls(self):
        return read_jsonl(self.fake / "ssh-argv.jsonl")

    def control_paths(self, calls):
        return {a[1].partition("=")[2] for c in calls for a in zip(c, c[1:]) if a[0] == "-o" and a[1].startswith("ControlPath=")}

    def assert_one_master_closed_last(self, hosts=None):
        calls = self.ssh_calls()
        working = [c for c in calls if "-O" not in c]
        closing = [c for c in calls if "-O" in c]
        self.assertGreater(len(working), 2, "the job made several ssh calls")
        paths = self.control_paths(calls)
        self.assertEqual(len(paths), 1, "every ssh of the job names the same ControlPath: %s" % paths)
        for c in working:
            self.assertIn("ControlMaster=auto", c)
            self.assertTrue(any(x.startswith("ControlPersist=") for x in c), c)
        self.assertTrue(closing, "the master was closed")
        self.assertEqual(calls[-len(closing):], closing, "the close is the last thing the client does with ssh")
        for c in closing:
            self.assertEqual(c[c.index("-O") + 1], "exit")
        folder = Path(next(iter(paths))).parent
        self.assertFalse(folder.exists(), "no socket or folder is left: %s" % folder)
        return working, closing

    def test_nodes_termination_closes_pending_probe(self):
        # The probe interrupts its own client once the control socket exists.
        probe = 'log({"probe": host})'
        (self.bin / "ssh").write_text(FAKE_SSH.replace(probe, probe + '; os.kill(os.getppid(), signal.SIGTERM); signal.pause()'))
        proc = self.kgate_popen("nodes", host="u@one,u@two")
        self.addCleanup(lambda: (proc.poll() is None and os.killpg(proc.pid, 9), proc.wait(), proc.stdout.close()))
        proc.communicate(timeout=20)
        self.assertTrue(self.calls())
        folder = Path(next(iter(self.control_paths(self.ssh_calls())))).parent
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.assertFalse(folder.exists())
        self.assertEqual(proc.returncode, 143)

    def test_failed_nodes_lookup_also_closes_connections(self):
        done = self.job("nodes", host="u@one-down,u@two", env={"FAKE_NODES_FAIL": "1"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assert_one_master_closed_last()

    def test_nodes_uses_fallback_and_closes_connections(self):
        done = self.job("nodes", host="u@one-down,u@two", env={"FAKE_NODES": "worker", "FAKE_LABELS": "worker=yes"})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual([c["probe"] for c in self.calls() if "probe" in c], ["u@one-down", "u@two"])
        self.assert_one_master_closed_last()

    def test_a_job_that_passes_shares_one_connection_and_closes_it(self):
        done = self.job("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assert_one_master_closed_last()

    def test_a_job_that_fails_closes_it(self):
        done = self.job("--", "true", env={"FAKE_POD": "pullfail"})
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assert_one_master_closed_last()

    def test_a_waiting_job_polls_over_the_one_connection(self):
        # --wait must outlast --sched-wait: the wait deadline starts at the job's start, the scheduling deadline at the pod's creation, so with both at 5 s a slow runner lets a poll land between them and exit 69 instead of 75
        done = self.job("--wait", "60", "--sched-wait", "5", "--", "true", env={"FAKE_POD": "pending"})
        self.assertEqual(done.returncode, 75, done.stdout)
        working, _ = self.assert_one_master_closed_last()
        polls = [c for c in working if "get pod" in c[-1] and "-o json" in c[-1]]
        self.assertGreater(len(polls), 2, "it polled more than twice, all over the same master")

    def test_a_stop_closes_it(self):
        proc = self.job_popen("--", "true", env={"FAKE_POD": "pending"})
        self.addCleanup(lambda: (proc.poll() is None and os.killpg(proc.pid, 9), proc.wait(), proc.stdout.close()))
        seen = ""
        for line in proc.stdout:
            seen += line
            if "waiting for the pod: " in line:
                break
        proc.send_signal(signal.SIGTERM)
        rest = seen + proc.stdout.read()
        self.assertEqual(proc.wait(timeout=60), 143, rest)
        self.assert_one_master_closed_last()

    def test_with_two_hosts_the_one_that_answers_gets_the_connection(self):
        done = self.job("--", "true", host="u@one-down,u@two")
        self.assertEqual(done.returncode, 0, done.stdout)
        working, closing = self.assert_one_master_closed_last()
        self.assertEqual({c[-2] if c[-1] == "true" else c[-2] for c in working if "-O" not in c}, {"u@one-down", "u@two"}, "the first host was only probed")
        self.assertEqual({c[-2] for c in working if "kubectl" in c[-1]}, {"u@two"})

    def test_kgate_cancel_closes_the_connection_it_used(self):
        proc = self.job_popen("--", "true", env={"FAKE_POD": "pending", "FAKE_DELETE_FAIL": "always"})
        self.addCleanup(lambda: (proc.poll() is None and os.killpg(proc.pid, 9), proc.wait(), proc.stdout.close()))
        for line in proc.stdout:
            if "waiting for the pod: " in line:
                break
        proc.send_signal(signal.SIGTERM)
        proc.stdout.read()
        proc.wait(timeout=60)
        job_id = self.records()[-1]["id"]
        before = len(self.ssh_calls())
        done = self.job("cancel", job_id)
        self.assertEqual(done.returncode, 0, done.stdout)
        later = self.ssh_calls()[before:]
        self.assertTrue(later and "-O" in later[-1], "cancel closed its own connection last")
        folder = Path(next(iter(self.control_paths(later)))).parent
        self.assertFalse(folder.exists())


class SshMuxHomelab(SshMux, unittest.TestCase):
    for _name in ("kgate", "kgate_popen", "records", "calls", "op_env", "profile", "setUp"):
        locals()[_name] = getattr(Black, _name)

    def job(self, *args, host="fake", env=None):
        return self.kgate(*args, host=host, env=env)

    def job_popen(self, *args, env=None):
        return self.kgate_popen(*args, env=env)
    test_a_job_that_fails_closes_it = pruned(SshMux.test_a_job_that_fails_closes_it)
    test_a_job_that_passes_shares_one_connection_and_closes_it = pruned(SshMux.test_a_job_that_passes_shares_one_connection_and_closes_it)
    test_a_stop_closes_it = pruned(SshMux.test_a_stop_closes_it)
    test_a_waiting_job_polls_over_the_one_connection = pruned(SshMux.test_a_waiting_job_polls_over_the_one_connection)
    test_kgate_cancel_closes_the_connection_it_used = pruned(SshMux.test_kgate_cancel_closes_the_connection_it_used)
    test_with_two_hosts_the_one_that_answers_gets_the_connection = pruned(SshMux.test_with_two_hosts_the_one_that_answers_gets_the_connection)


class GithubReceiptTree(unittest.TestCase):
    """github_receipt asks GitHub only for a clean tree: a dirty tree returns before any gh call."""

    def gh_calls(self, dirty):
        tmp = Path(tempfile.mkdtemp(prefix="gh-receipt-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        subprocess.run(["git", "init", "-q", str(tmp)], check=True)
        subprocess.run(["git", "-C", str(tmp), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "one"], check=True)
        if dirty:
            (tmp / "dirty.txt").write_text("x", encoding="utf-8")
        calls = []
        real = K.gh_runs
        K.gh_runs = lambda *args: calls.append(args) or []
        self.addCleanup(setattr, K, "gh_runs", real)
        job = K.Job.__new__(K.Job)   # github_receipt reads only self.rec here
        job.rec = {"head": "a" * 40, "cmd": "python3 -m unittest discover -s tests/kgate"}
        job.github_receipt(str(tmp), {"workflow": "ci.yml", "suites": ["tests/kgate"]})
        return calls

    def test_a_dirty_tree_makes_no_gh_call(self):
        self.assertEqual(self.gh_calls(dirty=True), [])

    def test_a_clean_tree_with_the_same_suite_does_ask_gh(self):   # positive control: the same call reaches gh when the tree is clean
        self.assertEqual(len(self.gh_calls(dirty=False)), 1)



class IdleTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "personal Linux timer")
    def test_idle_cli_shares_with_running_jobs_then_yields_to_a_waiting_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            git(repo, "init", "-q", "-b", "main")
            git(repo, "-c", "user.email=t@t", "-c", "user.name=test", "commit", "--allow-empty", "-qm", "base")
            git(repo, "remote", "add", "origin", "https://github.com/cartwmic/dotfiles.git")
            (root / "systemctl").write_text("#!/bin/sh\necho inactive\n")
            os.mkfifo(root / "block")
            (root / "ssh").write_text("""#!/bin/sh
for last do :; done
case "$last" in
  *'get resourcequotas'*) echo '{"items":[]}' ;;
  *'get pods -n '*)
    case "$last" in
      *"get pods -n $LOOKUP -o json") echo '{"items":[{"spec":{"nodeName":"here"}}]}' ;;
      *) echo '{"items":[{"spec":{"nodeName":"other"}}]}' ;;
    esac ;;
  *'get pods'*)
    if test -e "$HOME/started" && { test ! -e "$HOME/after-start" || test -e "$HOME/latch-read"; } && { test ! -e "$HOME/after-health" || test -e "$HOME/health-read"; }; then
      echo '{"items":[{"status":{"phase":"Pending","conditions":[{"type":"PodScheduled","status":"False","reason":"Unschedulable","message":"Insufficient cpu"}]},"metadata":{"name":"ordinary"}}]}'
    else echo '{"items":[{"status":{"phase":"Running"},"spec":{"nodeName":"node"},"metadata":{"name":"here"}},{"status":{"phase":"Running"},"spec":{"nodeName":"other"},"metadata":{"name":"there"}}]}'; fi ;;
  *'get cronjobs -A -o json')
    if test -e "$HOME/started" && test -e "$HOME/after-start"; then
      touch "$HOME/latch-read"
      cat "$HOME/after-start"
    else echo "$SCHEDULE"; fi ;;
  *'get jobs -n rustic -o json') cat "$HOME/active" ;;
  *'get --raw'*ipmi_fancontrol_target_pwm*) echo '{"data":{"result":[{"value":[0,"20"]}]}}' ;;
  *'get --raw'*etcd_disk_wal_fsync_duration_seconds_bucket*)
    if test -e "$HOME/started" && test -e "$HOME/after-health"; then
      touch "$HOME/health-read"
      cat "$HOME/after-health"
    else cat "$HOME/health"; fi ;;
  *'get namespace '*) touch "$HOME/started"; exec cat "$HOME/block" ;;
  *'touch /out/nightly-stop'*) touch "$HOME/request"; exit 1 ;;
  *) exit 2 ;;
esac
""")
            for f in ("ssh", "systemctl"):
                (root / f).chmod(0o755)
            env = dict(os.environ, HOME=tmp, XDG_STATE_HOME=tmp, KGATE_SSH="fake", PATH=tmp + ":" + os.environ["PATH"])
            log = root / "job.log"
            failover = self.failover
            def attempt():
                result = subprocess.run([sys.executable, SCRIPT, "idle", "node", "host", str(int(time.time()) + 600), log],
                                        env=env, cwd=repo, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 75, result.stderr + log.read_text())
                return result

            active = root / "active"
            health = root / "health"
            health.write_text(json.dumps(self.healthy_metrics("node")))
            finished = {"metadata": {"name": "finished"}, "status": {"active": 0}}
            active.write_text(json.dumps({"items": [finished]}))
            job = "kgate-123-45"
            for folder in ("active", "queue"):
                (root / "kgate" / folder).mkdir(parents=True)
            entry = {"id": job, "pid": os.getpid(), "pidns": K.pid_namespace(), "start": K.proc_identity(os.getpid())[0]}
            (root / "kgate/active" / (job + ".json")).write_text(json.dumps(entry))
            ticket = root / "kgate/queue" / (job + ".json")
            ticket.write_text(json.dumps(dict(entry, quota="shared")))
            self.assertIn("waiting for quota", attempt().stderr)
            ticket.unlink()
            for ns, name in (("rustic", "manual-copy"), ("db", "hourly-backup"), ("ops", "failover-check")):
                task = {"metadata": {"namespace": ns, "name": name, "uid": "id"}, "status": {"active": [{"name": "running"}]}}
                env["SCHEDULE"] = json.dumps({"items": [failover, task]})
                env["LOOKUP"] = f"{ns} -l job-name=running"
                self.assertIn(f"maintenance or backup: {ns}/running on here", attempt().stderr)
                self.assertFalse((root / "started").exists())
            ordinary = {"metadata": {"namespace": "other", "name": "ordinary"}, "status": {"active": [{"name": "running"}]}}
            owner = dict(kind="CronJob", name="rustic-stop-guard", uid="current", controller=True)
            monitor = {"metadata": {"namespace": "rustic", "name": owner["name"], "uid": owner["uid"]},
                       "status": {"active": [{"name": "probe"}]}}
            probe = {"metadata": {"name": "probe", "ownerReferences": [owner]}, "status": {"active": 1}}
            def blocked(schedule, preceding, name):
                env["SCHEDULE"] = json.dumps({"items": [failover, schedule]})
                job = {"metadata": {"name": name}, "status": {"active": 1}}
                active.write_text(json.dumps({"items": [*preceding, job]}))
                env["LOOKUP"] = "rustic -l job-name=" + name
                self.assertIn(f"maintenance or backup: rustic/{name} on here", attempt().stderr)
                self.assertFalse((root / "started").exists())
                self.assertEqual(log.read_text(), "")

            blocked(ordinary, [finished], "manual")
            blocked(ordinary, [], "manual")
            manual = "rustic-omarchy-sample-manual-20270101"
            blocked(ordinary, [], manual)
            blocked(monitor, [probe], manual)
            blocked(monitor, [finished, probe], manual)
            active.write_text(json.dumps({"items": []}))
            latch = {"metadata": {"namespace": "rustic", "name": "rustic-backup",
                                  "annotations": {"backup.cartwmic.com/stop-latched": "true"}},
                     "spec": {"suspend": True}}
            held = json.dumps({"items": [failover, latch]})
            reason = "backup stop latched: rustic/rustic-backup on cluster"
            env["SCHEDULE"] = held
            self.assertIn(reason, attempt().stderr)
            self.assertFalse((root / "started").exists())
            backup_job = "rustic-backup-29980080"
            backup_cj = {"metadata": {"namespace": "rustic", "name": "rustic-backup", "uid": "backup-uid"},
                         "status": {"active": [{"name": backup_job}]}}
            env["SCHEDULE"] = json.dumps({"items": [failover, backup_cj]})
            env["LOOKUP"] = "rustic -l job-name=" + backup_job
            self.assertIn(f"maintenance or backup: rustic/{backup_job} on here", attempt().stderr)
            self.assertFalse((root / "started").exists())
            env["SCHEDULE"] = json.dumps({"items": [failover, ordinary]})
            active.write_text(json.dumps({"items": [finished]}))
            for bad_health, expected in (
                (self.healthy_metrics("node", wal5_target="65"), "database 5m p99 65.0 ms over 50 ms on node"),
                (self.healthy_metrics("node", disk=None), "safety reading missing: disk on host"),
            ):
                health.write_text(json.dumps(bad_health))
                self.assertIn(expected, attempt().stderr)
                self.assertFalse((root / "started").exists())
            health.write_text(json.dumps(self.healthy_metrics("node")))
            from procscan import stop_at_launch
            for sig in (signal.SIGTERM, signal.SIGINT):
                with self.subTest(sig=sig):
                    case = root / sig.name
                    case.mkdir()
                    (case / "active").write_text(json.dumps({"items": [finished]}))
                    (case / "health").write_text(json.dumps(self.healthy_metrics("node")))
                    os.mkfifo(case / "block")
                    hook = stop_at_launch(case, sys.executable, first_arg=os.path.abspath(SCRIPT), sig=sig)
                    pid = case / "launch-hook/pid"
                    try:
                        with mock.patch.dict(env, hook, HOME=str(case), XDG_STATE_HOME=str(case)):
                            stopped = attempt()
                            self.assertNotIn("idle check stopped:", stopped.stderr)
                            self.assertNotIn("idle check unavailable:", stopped.stderr)
                            (Path(env["HOME"]) / "started").touch()
                        with self.assertRaises(ProcessLookupError):
                            os.kill(int(pid.read_text()), 0)
                    except BaseException:
                        if pid.exists():
                            with contextlib.suppress(ProcessLookupError):
                                os.kill(int(pid.read_text()), signal.SIGKILL)
                        raise
            waiting = "pod waiting for room"
            sample_owner = dict(kind="CronJob", name="rustic-sample-restore", uid="restore", controller=True)
            sample_job = self.manual_sample_job("rustic-sample-restore-29980080", owners=[sample_owner])
            sample_cj = self.sample_cronjob("rustic-sample-restore", "restore", active=["rustic-sample-restore-29980080"])
            manual_sample = self.manual_sample_job(manual)
            slow_db = "database 5m p99 65.0 ms over 50 ms on node"
            for schedule, jobs, stop in ((ordinary, [finished], waiting), (ordinary, [], waiting),
                                         (monitor, [probe], waiting), (monitor, [probe], reason),
                                         (sample_cj, [sample_job, manual_sample], waiting),
                                         (sample_cj, [sample_job, manual_sample], slow_db)):
                with self.subTest(schedule=schedule["metadata"]["name"], stop=stop):
                    for extra in ("after-start", "latch-read", "after-health", "health-read"):
                        (root / extra).unlink(missing_ok=True)
                    if stop == reason:
                        (root / "after-start").write_text(held)
                    if stop == slow_db:
                        (root / "after-health").write_text(json.dumps(self.healthy_metrics("node", wal5_target="65")))
                    env["SCHEDULE"] = json.dumps({"items": [failover, schedule]})
                    active.write_text(json.dumps({"items": jobs}))
                    result = attempt()
                    self.assertTrue((root / "started").exists(), result.stderr)
                    self.assertIn(stop, result.stderr)
                    self.assertIn("SIGTERM", log.read_text())
                    self.assertTrue((root / "request").exists())
                    (root / "started").unlink()
                    (root / "request").unlink()

    def test_yield_reads_the_last_failure_without_reporting_interrupted_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "test_yield.py").write_text(
                "import pathlib, signal, unittest\nclass T(unittest.TestCase):\n"
                "    def test_first(self): self.fail('before stop')\n"
                "    def test_second(self): pathlib.Path('nightly-stop').touch(); signal.pause()\n")
            env = dict(os.environ, KGATE_OUT=tmp, CI_NIGHTLY_DEADLINE=str(int(time.time()) + 30))
            cmd = [sys.executable, str(ROOT / "scripts/nightly_result.py"), "test_yield"]
            lines = []
            with (root / "result").open("w") as log:
                def write(line):
                    log.write(line)
                    lines.append(line)
                rc = K.nightly_command(cmd, tmp, env, {"stderr": subprocess.DEVNULL}, write)
                log.flush()
                self.assertEqual(K.idle_interruption_result(log), 1)
            self.assertEqual(rc, 1)
            cases = [json.loads(line.split(": ", 1)[1])[0] for line in lines if line.startswith("nightly case: ")]
            self.assertEqual(cases, ["test_yield.T.test_first"])

    @unittest.skipUnless(sys.platform == "linux", "the overnight worker runs on Linux")
    def test_yield_keeps_a_dead_worker_but_not_the_live_one(self):
        import runpy
        parse = runpy.run_path(str(ROOT / "dot_local/bin/executable_plane-item"))["nightly_failures"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.mkfifo(root / "ready")
            for suite, action in (("dead", "open('ready').close(); os._exit(9)"),
                                  ("alive", "open('ready', 'w').close(); signal.pause()")):
                (root / suite).mkdir()
                (root / suite / "test_case.py").write_text(
                    "import unittest, signal, os\nclass T(unittest.TestCase):\n"
                    "    def test_case(self): " + action + "\n")
            lines = []
            def send(line):
                lines.append(line)
                if line.startswith("nightly job: "):
                    (root / "nightly-stop").touch()
            cmd = [sys.executable, str(ROOT / "scripts/ci-par-suites.py"), "2", "dead", "alive"]
            env = dict(os.environ, CI_NIGHTLY_DEADLINE=str(int(time.time()) + 35), KGATE_OUT=tmp)
            self.assertEqual(K.nightly_command(cmd, tmp, env, {"stdout": subprocess.DEVNULL}, send), 1)
            self.assertEqual(parse(lines), {"dead / test_case.T.test_case": "running test_case (worker exited 9)"})

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("node"), "Linux overnight runner")
    def test_yield_keeps_exits_after_the_pool_before_the_shell_summary(self):
        import runpy
        parse = runpy.run_path(str(ROOT / "dot_local/bin/executable_plane-item"))["nightly_failures"]
        script = (ROOT / "scripts/ci-linux.sh").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").symlink_to(ROOT / "scripts")
            (root / "tests/kgate").mkdir(parents=True)
            (root / "tests/kgate/test_hold.py").write_text(
                "import unittest, os\nclass T(unittest.TestCase):\n    def test_case(self): os._exit(9)\n")
            (root / "ids").write_text("test_hold.T.test_case\n")
            (root / "tests/pi-trim").mkdir()
            (root / "tests/pi-trim/runtime.test.mjs").write_text(
                'import {test} from "node:test"; test("crashed", () => process.exit(9));')
            shell = ("set -eu\n. scripts/ci-wait.sh\nstatus=0 logs=. kgate_timing=ids\n"
                     "node_compile_cache= nightly_import=--import=./scripts/nightly-node.mjs\n"
                     + script[script.index("kgate_timing_ids="):script.index("# The node and bun tests ended")]
                     + script[script.index("pi_started="):script.index("vps_started=")]
                     + 'touch "$KGATE_OUT/nightly-stop"\nexec tail -f /dev/null')
            lines = []
            env = dict(os.environ, CI_NIGHTLY_DEADLINE=str(int(time.time()) + 35), KGATE_OUT=tmp)
            rc = K.nightly_command(["sh", "-c", shell], tmp, env, {"stdout": subprocess.DEVNULL}, lines.append)
            self.assertEqual(rc, 1)
            self.assertEqual(parse(lines), {"tests/kgate / test_hold.T.test_case": "running test_case (worker exited 9)",
                                            "Terminal crashed": "running Node test crashed (worker exited 9)"})

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("node"), "Linux overnight runner")
    def test_a_dead_node_file_is_reported_while_its_sibling_is_live(self):
        import runpy
        parse = runpy.run_path(str(ROOT / "dot_local/bin/executable_plane-item"))["nightly_failures"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "lost.test.mjs").write_text(
                'import {test} from "node:test"; import fs from "node:fs";\n'
                'test("lost", () => { fs.writeFileSync("pid", String(process.pid)); process.exit(9); });')
            (root / "live.test.mjs").write_text("""
import {test} from "node:test";
import fs from "node:fs";
test("live", () => new Promise(() => {
    function check() {
        const pid = fs.existsSync("pid") && Number(fs.readFileSync("pid"));
        if (pid) {
            try { process.kill(pid, 0); }
            catch (e) {
                if (e.code !== "ESRCH") throw e;
                fs.writeFileSync("nightly-stop", "");
                return;
            }
        }
        setImmediate(check);
    }
    check();
    process.stdin.resume();
}));
""")
            lines = []
            cmd = [sys.executable, str(ROOT / "scripts/ci-par.py"), "--nightly-run", "node-and-bun-tests",
                   "node", "--import=" + str(ROOT / "scripts/nightly-node.mjs"), "--test", "lost.test.mjs", "live.test.mjs"]
            env = dict(os.environ, CI_NIGHTLY_DEADLINE=str(int(time.time()) + 35), KGATE_OUT=tmp)
            rc = K.nightly_command(cmd, tmp, env, {"stdin": subprocess.PIPE, "stdout": subprocess.DEVNULL}, lines.append)
            self.assertEqual(rc, 1)
            self.assertEqual(parse(lines), {"Node lost": "running Node test lost (worker exited 9)"})

    def test_a_command_without_an_end_record_cannot_pass_or_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cmd = [sys.executable, "-c", """import os, json
with open(os.environ["CI_NIGHTLY_EVENTS"], "a") as journal:
    print(json.dumps([os.getpid(), "lost", {"start": True}]), file=journal)
"""]
            for stop in (False, True):
                lines = []
                env = dict(os.environ, CI_NIGHTLY_DEADLINE=str(int(time.time()) + 35), KGATE_OUT=tmp)
                shell = 'touch "$KGATE_OUT/nightly-stop"; exec tail -f /dev/null' if stop else 'exit 0'
                rc = K.nightly_command(["sh", "-c", '"$@"; ' + shell, "test", *cmd], tmp, env, {}, lines.append)
                self.assertEqual(rc, 1)
                self.assertIn('nightly case: ["lost", "not finished: lost"]\n', lines)

    def test_a_stalled_tool_install_names_the_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installer = root / "scripts/ci-install-tool.sh"
            installer.parent.mkdir()
            installer.write_text("#!/bin/sh\nexec tail -f /dev/null\n")
            installer.chmod(0o755)
            header = (ROOT / "scripts/ci-linux.sh").read_text().split("# --- ci-linux main ---")[0]
            lines = []
            env = dict(os.environ, CI_NIGHTLY_DEADLINE=str(int(time.time()) + 20))
            cmd = ["sh", "-c", header + '\npwsh() { return 1; }\nci_linux_start_tools ""']
            self.assertEqual(K.nightly_command(cmd, tmp, env, {}, lines.append), 124)
            self.assertIn('nightly case: ["install PowerShell", "running install PowerShell"]\n', lines)

    def test_idle_cli_checks_the_backup_queue_and_meter_before_launch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "systemctl").write_text("""#!/bin/sh
test "$3" = mac-backup.service || exit 2
echo "$BACKUP"
""")
            (root / "ssh").write_text("""#!/bin/sh
for last do :; done
case "$last" in
  *'get resourcequotas'*) echo '{"items":[]}' ;;
  *'get pods'*) echo "$PODS" ;;
  *'get cronjobs'*) echo '{"items":[{"metadata":{"name":"failover-check","namespace":"ops"}}]}' ;;
  *'get jobs'*) echo '{"items":[]}' ;;
  *'get --raw'*ipmi_fancontrol_target_pwm*ipmi_fancontrol_manual*node_textfile_mtime_seconds*host*) echo '{"data":{"result":[]}}' ;;
  *) exit 2 ;;
esac
""")
            for f in ("ssh", "systemctl"):
                (root / f).chmod(0o755)
            for backup, pods, reason in (("active", [], f"backup: mac-backup.service on {os.uname().nodename} at "),
                                          ("inactive", [{"status": {"phase": "Pending", "conditions": [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": "Insufficient memory"}]}, "metadata": {"name": "other"}}], "pod waiting for room"),
                                          ("inactive", [], "fan command missing")):
                env = dict(os.environ, HOME=tmp, XDG_STATE_HOME=tmp, KGATE_SSH="fake", BACKUP=backup,
                           PODS=json.dumps({"items": pods}), PATH=tmp + ":" + os.environ["PATH"])
                log = root / "job.log"
                result = subprocess.run([sys.executable, SCRIPT, "idle", "node", "host", str(int(time.time()) + 600), log],
                                        env=env, cwd=root, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 75, result.stderr)
                self.assertIn(reason, result.stderr)
                self.assertEqual(log.read_text(), "")

    @unittest.skipUnless(sys.platform == "linux", "the overnight worker runs on Linux")
    def test_the_deadline_stops_a_real_shard_and_keeps_only_its_unfinished_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "test_wait.py").write_text(
                "import signal, unittest\nclass T(unittest.TestCase):\n"
                "    def test_a(self): pass\n    def test_b(self): signal.pause()\n"
                "    def test_failure(self): self.fail('lost')\n")
            (root / "timing.py").write_text(
                "import signal, unittest\nclass T(unittest.TestCase):\n    def test_timer(self): signal.pause()\n")
            runner = ROOT / "scripts/ci-par.py"
            launch = """import pathlib, runpy, subprocess, sys
held = pathlib.Path(sys.argv[1]).with_name("nightly_result.py")
subprocess.Popen([sys.executable, held, "-v", "timing.T.test_timer"], stderr=subprocess.DEVNULL)
run = runpy.run_path(sys.argv[1])['run']
for case in ('test_failure', 'test_a', 'test_b'):
    run([sys.executable, '-m', 'unittest', '-v', 'test_wait.T.' + case], '.')
"""
            lines = []
            env = dict(os.environ, TMPDIR=tmp, CI_NIGHTLY_DEADLINE=str(int(time.time()) + 20))
            rc = K.nightly_command([sys.executable, "-c", launch, str(runner)], tmp, env, {}, lines.append)
            self.assertEqual(rc, 124)
            self.assertIn("nightly deadline reached\n", lines)
            records = [json.loads(line.removeprefix("nightly case: ")) for line in lines if line.startswith("nightly case: ")]
            self.assertEqual(sorted(records), [["test_wait.T.test_b", "running test_b"],
                                               ["test_wait.T.test_failure", "test_failure (test_wait.py:5)"],
                                               ["timing.T.test_timer", "running test_timer"]])

    @unittest.skipUnless(sys.platform == "linux", "the overnight worker runs on Linux")
    def test_nightly_preserves_a_failure_and_a_hang_with_the_same_test_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            for suite, body in (("first", "self.fail('failed')"), ("second", "signal.pause()")):
                folder = Path(tmp) / suite
                folder.mkdir()
                (folder / "test_retired.py").write_text(
                    "import signal, unittest\nclass T(unittest.TestCase):\n    def test_stop(self): " + body + "\n")
            for name, action in (("left", "raise RuntimeError()"), ("right", "raise RuntimeError()"), ("waiting", "signal.pause()")):
                folder = Path(tmp) / name
                folder.mkdir()
                (folder / "test_skill.py").write_text(
                    "import signal, unittest\nclass SkillTest(unittest.TestCase):\n"
                    "    @classmethod\n    def setUpClass(cls): " + action + "\n    def test_skill(self): pass\n")
            lines = []
            env = dict(os.environ, CI_NIGHTLY_DEADLINE=str(int(time.time()) + 20))
            module = Path(tmp) / "module"
            module.mkdir()
            (module / "test_skill.py").write_text(
                "import signal, unittest\ndef setUpModule(): signal.pause()\n"
                "class SkillTest(unittest.TestCase):\n    def test_skill(self): pass\n")
            cleanup = Path(tmp) / "cleanup"
            cleanup.mkdir()
            case = "import unittest, signal\nclass T(unittest.TestCase):\n    def test_case(self): pass\n"
            (cleanup / "test_a.py").write_text(case + "def tearDownModule(): signal.pause()\n")
            (cleanup / "test_b.py").write_text(case + "def setUpModule(): raise RuntimeError()\n")
            cmd = [sys.executable, str(ROOT / "scripts/ci-par-suites.py"), "7", "first", "second", "left", "right", "waiting", "module", "cleanup"]
            self.assertEqual(K.nightly_command(cmd, tmp, env, {"stdout": subprocess.DEVNULL}, lines.append), 124)
            cases = dict(json.loads(line.removeprefix("nightly case: ")) for line in lines if line.startswith("nightly case: "))
            self.assertEqual(cases, {"first / test_retired.T.test_stop": "test_stop (test_retired.py:3)",
                                     "second / test_retired.T.test_stop": "running test_stop",
                                     "left / setUpClass (test_skill.SkillTest)": "setUpClass (test_skill.py:4)",
                                     "right / setUpClass (test_skill.SkillTest)": "setUpClass (test_skill.py:4)",
                                     "waiting / setUpClass (test_skill.SkillTest)": "running setUpClass",
                                     "cleanup / tearDownModule (test_a)": "running module cleanup",
                                     "module / setUpModule (test_skill)": "running setUpModule"})

    @unittest.skipUnless(sys.platform == "linux", "the overnight worker runs on Linux")
    def test_nightly_preserves_separate_setup_and_worker_failures_in_one_directory(self):
        import runpy
        parse = runpy.run_path(str(ROOT / "dot_local/bin/executable_plane-item"))["nightly_failures"]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "jobs"
            folder.mkdir()
            (folder / "test_setup.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n"
                "    @classmethod\n    def setUpClass(cls): raise RuntimeError()\n    def test_case(self): pass\n")
            (folder / "test_exit.py").write_text("import os; os._exit(9)\n")
            lines = []
            env = dict(os.environ, CI_NIGHTLY_DEADLINE=str(int(time.time()) + 60))
            cmd = [sys.executable, str(ROOT / "scripts/ci-par-suites.py"), "2", "jobs:test_setup.py", "jobs:test_exit.py"]
            self.assertEqual(K.nightly_command(cmd, tmp, env, {"stdout": subprocess.DEVNULL}, lines.append), 1)
            cases = parse(lines + ["FAIL jobs:test_setup.py (exit 1, 0s)", "FAIL jobs:test_exit.py (exit 9, 0s)"])
            self.assertEqual(cases, {"jobs / setUpClass (test_setup.T)": "setUpClass (test_setup.py:4)",
                                     "jobs:test_exit.py": "worker exited 9 before reporting a failure"})

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("node"), "Linux Node runner")
    def test_nightly_keeps_the_failed_callback_and_the_blocked_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "cases.test.mjs").write_text(
                'import { test } from "node:test";\n'
                'test("first failure", () => { throw Error("expected"); });\n'
                'test("finished", () => {});\n'
                'import { channel } from "node:diagnostics_channel";\n'
                'test("still waiting", t => { channel("ci.test.step").publish({ t, name: "load the profile" });\n'
                'return new Promise(() => setInterval(() => {}, 1000)); });\n')
            env = dict(os.environ, CI_NIGHTLY_DEADLINE=str(int(time.time()) + 20))
            lines = []
            cmd = ["node", "--import", str(ROOT / "scripts/nightly-node.mjs"), "--test", "cases.test.mjs"]
            self.assertEqual(K.nightly_command(cmd, tmp, env, {"stdout": subprocess.DEVNULL}, lines.append), 124)
            records = dict(json.loads(line.removeprefix("nightly case: ")) for line in lines if line.startswith("nightly case: "))
            self.assertEqual(set(records), {"Node first failure", "Node still waiting"})
            self.assertEqual(records["Node still waiting"], "running load the profile")

    @staticmethod
    def manual_sample_job(name="rustic-omarchy-sample-manual-20270101", command=None, secret="rustic-sampler", stoppable="true", owners=None, init_containers=None, volumes=None, mounts=None, host_network=False, pvc_vol_ro=True, pvc_mount_ro=True, container_extra=None, extra_containers=None, config_items=None, init_args=None, image="docker.io/amazon/aws-cli:2.37.9@sha256:0000", env=None, config_name="rustic-config-sample", claim_name="rustic-nfs", uid=None):
        meta = {"name": name, "labels": {"backup.cartwmic.com/stoppable": stoppable}}
        if uid is not None:
            meta["uid"] = uid
        if owners is not None:
            meta["ownerReferences"] = owners
        cm = {"name": config_name}
        if config_items is not None:
            cm["items"] = config_items
        default_vols = [
            {"name": "tools", "emptyDir": {}},
            {"name": "cache", "emptyDir": {}},
            {"name": "restore", "emptyDir": {"sizeLimit": "2Gi"}},
            {"name": "config", "configMap": cm},
            {"name": "data-omarchy-backup", "persistentVolumeClaim": {"claimName": claim_name, "readOnly": pvc_vol_ro}},
        ]
        default_mounts = [
            {"name": "tools", "mountPath": "/tools"},
            {"name": "config", "mountPath": "/config"},
            {"name": "cache", "mountPath": "/cache"},
            {"name": "data-omarchy-backup", "mountPath": "/data-omarchy-backup", "readOnly": pvc_mount_ro},
            {"name": "restore", "mountPath": "/restore"},
        ]
        default_inits = [{
            "name": "fetch-rustic",
            "image": "docker.io/library/alpine:3.22@sha256:1111",
            "command": ["sh", "-c"],
            "args": ["install -m 0755 /tmp/rustic /tools/rustic"] if init_args is None else init_args,
            "volumeMounts": [{"name": "tools", "mountPath": "/tools"}],
        }]
        main_container = {
            "name": "rustic",
            "image": image,
            "command": ["sh", "/config/sample-restore.sh"] if command is None else command,
            "env": [{"name": "PATH", "value": "/tools:/config:/usr/local/bin:/usr/bin:/bin"}] if env is None else env,
            "envFrom": [{"secretRef": {"name": secret}}] if secret else [],
            "volumeMounts": default_mounts if mounts is None else mounts,
            **(container_extra or {}),
        }
        pod_spec = {
            "volumes": default_vols if volumes is None else volumes,
            "initContainers": default_inits if init_containers is None else init_containers,
            "containers": [main_container, *(extra_containers or [])],
        }
        if host_network:
            pod_spec["hostNetwork"] = True
        return {"metadata": meta, "spec": {"template": {"spec": pod_spec}}, "status": {"active": 1}}

    @classmethod
    def sample_cronjob(cls, name, uid, active=(), config_name="rustic-config-sample", claim_name="rustic-nfs"):
        template = cls.manual_sample_job(name + "-tmpl", config_name=config_name, claim_name=claim_name)["spec"]
        return {
            "metadata": {"namespace": "rustic", "name": name, "uid": uid},
            "spec": {"jobTemplate": {"spec": template}},
            "status": {"active": [{"name": job} for job in active]},
        }

    @staticmethod
    def healthy_metrics(node="here", leader=None, up=None, has=None, wal1_target="15", wal5_target="14", wal2m_target="12", wal2m_n_target="9",
                        wal1_peer="7", wal5_peer="8", wal2m_peer="6", wal2m_n_peer="9", ready="1", mem="64", temp="55", disk="0.04"):
        target = "etcd-" + node
        peers = [target, "etcd-peer-a", "etcd-peer-b"]
        leader = leader or "etcd-peer-a"
        items = []
        for pod in peers:
            is_target = pod == target
            items.append({"metric": {"kind": "up", "pod": pod}, "value": [0, (up or {}).get(pod, "1")]})
            items.append({"metric": {"kind": "has", "pod": pod}, "value": [0, (has or {}).get(pod, "1")]})
            items.append({"metric": {"kind": "leader", "pod": pod}, "value": [0, "1" if pod == leader else "0"]})
            items.append({"metric": {"kind": "wal1", "pod": pod}, "value": [0, wal1_target if is_target else wal1_peer]})
            items.append({"metric": {"kind": "wal5", "pod": pod}, "value": [0, wal5_target if is_target else wal5_peer]})
            items.append({"metric": {"kind": "wal2m", "pod": pod}, "value": [0, wal2m_target if is_target else wal2m_peer]})
            items.append({"metric": {"kind": "wal2m_n", "pod": pod}, "value": [0, wal2m_n_target if is_target else wal2m_n_peer]})
        for kind, val in (("ready", ready), ("mem", mem), ("temp", temp), ("disk", disk)):
            if val is not None:
                items.append({"metric": {"kind": kind}, "value": [0, val]})
        return {"data": {"result": items}}

    def room(self, fan="20", backup="inactive", pods=(), schedules=None, quotas=()):
        cluster = mock.Mock()
        def read(args, timeout):
            if args[1] == "nodes":
                node = {"metadata": {"labels": {K.NODE_LABEL: "yes"}}, "status": {"allocatable": {"cpu": "4"}}}
                return subprocess.CompletedProcess(args, 0, json.dumps({"items": [node]}))
            if args[1] == "resourcequotas":
                return subprocess.CompletedProcess(args, 0, json.dumps({"items": list(quotas)}))
            if args[1] == "cronjobs":
                return subprocess.CompletedProcess(args, 0, json.dumps({"items": schedules if schedules is not None else [self.failover]}))
            if args[1] == "jobs":
                return subprocess.CompletedProcess(args, 0, b'{"items":[]}')
            if args[1] == "pods":
                payload = {"items": list(pods)}
            elif "etcd_disk_wal_fsync_duration_seconds_bucket" in args[2]:
                payload = self.healthy_metrics("here")
            else:
                payload = {"data": {"result": [] if fan is None else [{"value": [0, fan]}]}}
            return subprocess.CompletedProcess(args, 0, json.dumps(payload))
        cluster.run.side_effect = read
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, XDG_STATE_HOME=tmp), mock.patch.object(
                K.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, backup)):
            return K.idle_room(cluster, "host", "here")

    def test_only_a_fresh_manual_setting_and_no_backup_allow_the_slot(self):
        self.assertIsNone(self.room("40"))
        for value in (None, "41", "0", "NaN"):
            self.assertTrue(self.room(value))
        self.assertEqual(self.room(backup="activating"), f"backup: mac-backup.service on {os.uname().nodename}")
        self.assertEqual(self.room(schedules=[]), "maintenance status missing")
        active = {"active": [{"name": "active"}]}
        self.assertIn("failover-check/active", self.room(schedules=[dict(self.failover, status=active)]))
        backup = {"metadata": {"namespace": "db", "name": "db-backup"}, "status": active}
        self.assertIn("db/active", self.room(schedules=[self.failover, backup]))

    failover = {"metadata": {"namespace": "failover-check", "name": "failover-check"}}

    def test_only_the_exact_monitor_owner_is_exempt_and_its_stop_still_blocks(self):
        meta = {"namespace": "rustic", "name": "rustic-stop-guard", "uid": "live"}
        monitor = {"metadata": meta, "status": {"active": [{"name": "probe"}]}}
        ref = dict(kind="CronJob", name=meta["name"], uid="live", controller=True)
        job = {"metadata": {"name": "probe", "ownerReferences": [ref]}, "status": {"active": 1}}
        tasks = {"cronjobs": [self.failover, monitor], "jobs": [job], "pods": [{"spec": {"nodeName": "west"}}]}
        def read(args):
            if args[0] == "pods":
                name = tasks["jobs"][0]["metadata"]["name"] if tasks["jobs"] else "sample"
                self.assertEqual(args, ["pods", "-n", "rustic", "-l", "job-name=" + name, "-o", "json"])
            return {"items": tasks[args[0]]}
        def reason():
            return K.idle_maintenance(read)
        self.assertIsNone(reason())
        for field, wrong in (("uid", "old"), ("name", "rustic-stop-guard-other"), ("controller", False)):
            original = ref[field]
            ref[field] = wrong
            self.assertIn("rustic/probe on west", reason())
            ref[field] = original
        job["metadata"] = {"name": "rustic-stop-guard-manual"}
        self.assertIn("rustic-stop-guard-manual on west", reason())
        job["metadata"] = {"name": "rustic-omarchy-sample-manual-20270101"}
        self.assertIn("rustic-omarchy-sample-manual-20270101 on west", reason())
        def missing_node(args):
            if args[0] == "pods":
                raise subprocess.TimeoutExpired("get pods", 5)
            return {"items": tasks[args[0]]}
        self.assertIn("rustic-omarchy-sample-manual-20270101 on node unknown", K.idle_maintenance(missing_node))
        tasks["jobs"] = []
        backup_cj = {"metadata": dict(meta, name="rustic-backup", uid="backup-uid"), "status": {"active": [{"name": "sample"}]}}
        tasks["cronjobs"].append(backup_cj)
        self.assertIn("sample on west", reason())
        tasks["cronjobs"].pop()
        restore = {"metadata": dict(meta, name="rustic-sample-restore", uid="restore-uid"), "status": {}}
        restore["spec"] = {"suspend": True}
        restore["metadata"]["annotations"] = {"backup.cartwmic.com/stop-latched": "true"}
        tasks["cronjobs"].append(restore)
        self.assertIn("stop latched", reason())

    def test_known_sample_restores_are_exempt_while_forged_and_unknown_jobs_block(self):
        monitor = {"metadata": {"namespace": "rustic", "name": "rustic-stop-guard", "uid": "mon-uid"},
                   "status": {"active": [{"name": "probe"}]}}
        quarterly = self.sample_cronjob("rustic-sample-restore", "q-uid", active=["rustic-sample-restore-29980080"],
                                        config_name="rustic-config-quarterly", claim_name="rustic-nfs-quarterly")
        weekly = self.sample_cronjob("rustic-omarchy-sample", "w-uid", active=["rustic-omarchy-sample-29990000"],
                                     config_name="rustic-config-weekly", claim_name="rustic-nfs-weekly")
        q_owner = dict(kind="CronJob", name="rustic-sample-restore", uid="q-uid", controller=True)
        w_owner = dict(kind="CronJob", name="rustic-omarchy-sample", uid="w-uid", controller=True)
        jobs = [
            {"metadata": {"name": "probe", "ownerReferences": [dict(kind="CronJob", name="rustic-stop-guard", uid="mon-uid", controller=True)]}, "status": {"active": 1}},
            self.manual_sample_job("rustic-sample-restore-29980080", owners=[q_owner], config_name="rustic-config-quarterly", claim_name="rustic-nfs-quarterly"),
            self.manual_sample_job("rustic-omarchy-sample-29990000", owners=[w_owner], config_name="rustic-config-weekly", claim_name="rustic-nfs-weekly"),
            self.manual_sample_job("rustic-omarchy-sample-manual-livecm", config_name="rustic-config-weekly", claim_name="rustic-nfs-weekly"),
            self.manual_sample_job("rustic-sample-restore-manual-livecm", config_name="rustic-config-quarterly", claim_name="rustic-nfs-quarterly"),
        ]
        tasks = {"cronjobs": [self.failover, monitor, quarterly, weekly], "jobs": list(jobs), "pods": [{"spec": {"nodeName": "west"}}]}
        read = lambda args: {"items": tasks[args[0]]}
        self.assertIsNone(K.idle_maintenance(read))
        # Latched stop on any rustic CronJob still blocks even while sample restores run
        for cj in (quarterly, weekly):
            cj["spec"]["suspend"] = True
            cj["metadata"]["annotations"] = {"backup.cartwmic.com/stop-latched": "true"}
            self.assertIn(f"backup stop latched: rustic/{cj['metadata']['name']} on cluster", K.idle_maintenance(read))
            cj["spec"].pop("suspend")
            cj["metadata"].pop("annotations")
        # Forged, modified (even with matching controller UID), or unknown jobs must block
        for bad in (
            self.manual_sample_job("rustic-backup-manual-1", config_name="rustic-config-weekly"),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", command=["sh", "/config/run-backup.sh"]),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", secret="rustic-writer"),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", stoppable="false"),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", init_containers=[{"name": "fetch-rustic", "envFrom": [{"secretRef": {"name": "rustic-writer"}}], "volumeMounts": [{"name": "tools", "mountPath": "/tools"}]}]),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", init_containers=[{"name": "copy-data", "volumeMounts": [{"name": "data-omarchy-backup", "mountPath": "/data-omarchy-backup", "readOnly": True}]}]),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", init_containers=[{"name": "fetch-rustic", "volumeMounts": [{"name": "tools", "mountPath": "/tools"}, {"name": "data-omarchy-backup", "mountPath": "/data", "readOnly": True}]}]),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", init_containers=[{"name": "fetch-rustic", "volumeMounts": [{"name": "tools", "mountPath": "/tools"}]}, {"name": "extra", "volumeMounts": []}]),
            # Isolated read-only volume and mount checks (all other fields including live /config stay valid)
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", pvc_vol_ro=False),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", pvc_mount_ro=False),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", pvc_vol_ro=False, pvc_mount_ro=False),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", mounts=[{"name": "tools", "mountPath": "/tools"}]),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", mounts=[{"name": "tools", "mountPath": "/tools"}, {"name": "config", "mountPath": "/config", "subPath": "run-backup.sh"}]),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", mounts=[{"name": "tools", "mountPath": "/tools"}, {"name": "config", "mountPath": "/config"}, {"name": "tools", "mountPath": "/config/sample-restore.sh"}]),
            # Non-live ConfigMap even under rustic-config-* prefix blocks; items remapping, modified init args, swapped image, unexpected env block
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-copy"),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", config_items=[{"key": "run-backup.sh", "path": "sample-restore.sh"}]),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", init_args=["cp /tmp/a /tools/rustic"]),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", image="docker.io/library/busybox:latest"),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", env=[{"name": "LD_PRELOAD", "value": "/tools/evil.so"}]),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", volumes=[{"name": "tools", "hostPath": {"path": "/tmp"}}]),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", volumes=[{"name": "tools", "emptyDir": {}}, {"name": "config", "configMap": {"name": "custom-copy-script"}}], mounts=[{"name": "tools", "mountPath": "/tools"}, {"name": "config", "mountPath": "/config"}]),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", host_network=True),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", container_extra={"lifecycle": {"postStart": {"exec": {"command": ["sh", "-c", "cp /data-omarchy-backup/x /restore/x"]}}}}),
            self.manual_sample_job("rustic-omarchy-sample-manual-bad", config_name="rustic-config-weekly", container_extra={"livenessProbe": {"exec": {"command": ["sh", "-c", "cp /data-omarchy-backup/x /restore/x"]}}}),
            # Owned jobs must match their own live CronJob template (isolated claim-name and ConfigMap-name swaps fail only template equality)
            self.manual_sample_job("rustic-sample-restore-owned-wrong-claim", owners=[q_owner], config_name="rustic-config-quarterly", claim_name="rustic-nfs-weekly"),
            self.manual_sample_job("rustic-sample-restore-owned-wrong-cm", owners=[q_owner], config_name="rustic-config-weekly", claim_name="rustic-nfs-quarterly"),
            self.manual_sample_job("rustic-sample-restore-owned-bad-cmd", owners=[q_owner], config_name="rustic-config-quarterly", claim_name="rustic-nfs-quarterly", command=["sh", "/config/run-backup.sh"]),
            self.manual_sample_job("rustic-sample-restore-owned-copy", owners=[q_owner], config_name="rustic-config-quarterly", claim_name="rustic-nfs-quarterly", extra_containers=[{"name": "copy", "command": ["sh", "-c", "cp /data /tmp"]}]),
            self.manual_sample_job("rustic-sample-restore-owned-items", owners=[q_owner], config_name="rustic-config-quarterly", claim_name="rustic-nfs-quarterly", config_items=[{"key": "run-backup.sh", "path": "sample-restore.sh"}]),
            self.manual_sample_job("rustic-sample-restore-owned-init", owners=[q_owner], config_name="rustic-config-quarterly", claim_name="rustic-nfs-quarterly", init_args=["echo copy > /tools/rustic"]),
            self.manual_sample_job("rustic-omarchy-sample-owned-hook", owners=[w_owner], config_name="rustic-config-weekly", claim_name="rustic-nfs-weekly", container_extra={"lifecycle": {"postStart": {"exec": {"command": ["sh", "-c", "true"]}}}}),
            {"metadata": {"name": "rustic-sample-restore-owned-bare", "ownerReferences": [q_owner]}, "status": {"active": 1}},
            self.manual_sample_job("rustic-omarchy-sample-wrong-uid", config_name="rustic-config-weekly", claim_name="rustic-nfs-weekly", owners=[dict(kind="CronJob", name="rustic-omarchy-sample", uid="wrong-uid", controller=True)]),
            self.manual_sample_job("rustic-sample-restore-stale-uid", config_name="rustic-config-quarterly", claim_name="rustic-nfs-quarterly", owners=[dict(kind="CronJob", name="rustic-sample-restore", uid="stale", controller=True)]),
            {"metadata": {"name": "unknown-job"}, "status": {"active": 1}},
        ):
            tasks["jobs"] = [*jobs, bad]
            self.assertIn(f"maintenance or backup: rustic/{bad['metadata']['name']} on west", K.idle_maintenance(read))
        # Named temporary exception: exact job name, UID, ConfigMap name, and live ConfigMap SHA-256 pass; any mismatch blocks
        exc = K.TEMPORARY_MANUAL_SAMPLE_EXCEPTION
        cm_good = {"data": {"sample-restore.sh": "echo ok\n"}}
        cm_bad = {"data": {"sample-restore.sh": "echo copy\n"}}
        cm_sha = K.configmap_content_sha256(cm_good)
        cm_state = {"cm": cm_good}
        def read_with_cm(args):
            if args[0] == "configmap":
                self.assertEqual(args, ["configmap", "-n", "rustic", exc["configmap"], "-o", "json"])
                return cm_state["cm"]
            return {"items": tasks[args[0]]}
        exc_job = self.manual_sample_job(exc["job"], uid=exc["uid"], config_name=exc["configmap"], claim_name="rustic-nfs-weekly")
        with mock.patch.dict(K.TEMPORARY_MANUAL_SAMPLE_EXCEPTION, sha256=cm_sha):
            tasks["jobs"] = [*jobs, exc_job]
            self.assertIsNone(K.idle_maintenance(read_with_cm))
            # Same job name + UID + ConfigMap name, but changed ConfigMap content -> refused
            cm_state["cm"] = cm_bad
            self.assertIn(f"maintenance or backup: rustic/{exc['job']} on west", K.idle_maintenance(read_with_cm))
            # Changed content back to good, but other job name or other UID using the same ConfigMap -> refused
            cm_state["cm"] = cm_good
            for other in (
                self.manual_sample_job("rustic-omarchy-sample-manual-other", uid=exc["uid"], config_name=exc["configmap"], claim_name="rustic-nfs-weekly"),
                self.manual_sample_job(exc["job"], uid="00000000-0000-0000-0000-000000000000", config_name=exc["configmap"], claim_name="rustic-nfs-weekly"),
            ):
                tasks["jobs"] = [*jobs, other]
                self.assertIn(f"maintenance or backup: rustic/{other['metadata']['name']} on west", K.idle_maintenance(read_with_cm))

    def test_idle_health_enforces_database_and_physical_disk_limits(self):
        def check(payload, state=None):
            return K.idle_health(lambda args: payload, "here", "host", state=state)

        # Query enforces fresh raw timestamps (< 60s), host/node/SSD filters, ms scaling, 0.99 quantile, distinct 1m/5m WAL windows, and valid 2m sample count
        q = K.idle_health_query("here", "host")
        self.assertIn('kube_node_status_condition{node="here",condition="Ready",status="true"} and (time() - timestamp(kube_node_status_condition{node="here",condition="Ready",status="true"}) < 60) and on(instance, job) (up == 1)', q)
        self.assertIn('node_memory_MemAvailable_bytes and (time() - timestamp(node_memory_MemAvailable_bytes) < 60) and on(instance, job) (up == 1) and on(instance) node_uname_info{nodename="here"}', q)
        self.assertIn('node_hwmon_temp_celsius and (time() - timestamp(node_hwmon_temp_celsius) < 60) and on(instance, job) (up == 1) and on(instance) node_uname_info{nodename="host"}', q)
        self.assertIn('rate(node_disk_io_time_seconds_total[5m]) and on(instance, job, device) (time() - timestamp(node_disk_io_time_seconds_total) < 60) and on(instance, job) (up == 1) and on(instance,device) (node_disk_info{model=~".*(?i:ssd|nvme).*"} and on(instance) node_uname_info{nodename="host"})', q)
        self.assertIn('max by (pod) (time() - timestamp(etcd_disk_wal_fsync_duration_seconds_bucket{job="kube-etcd"})) < 60', q)
        self.assertIn('label_replace(1000 * histogram_quantile(0.99, sum by (le, pod) (rate(etcd_disk_wal_fsync_duration_seconds_bucket{job="kube-etcd"}[1m]))) and on(pod)', q)
        self.assertIn('label_replace(1000 * histogram_quantile(0.99, sum by (le, pod) (rate(etcd_disk_wal_fsync_duration_seconds_bucket{job="kube-etcd"}[5m]))) and on(pod)', q)
        self.assertIn('label_replace(1000 * min_over_time(histogram_quantile(0.99, sum by (le, pod) (rate(etcd_disk_wal_fsync_duration_seconds_bucket{job="kube-etcd"}[1m])))[2m15s:15s]) and on(pod)', q)
        self.assertIn('"kind", "wal5"', q)
        self.assertIn("count_over_time((histogram_quantile(", q)
        self.assertIn(">= 0)[2m15s:15s])", q)
        # Boundary passes: 5m p99 == 50, mem == 16, temp == 84.9, disk busy high (no cutoff), brief 1m spike with dip (wal2m == 20)
        self.assertIsNone(check(self.healthy_metrics("here", wal1_target="150", wal5_target="50", wal2m_target="20", wal2m_n_target="9", mem="16", temp="84.9", disk="0.92")))
        # Recovered current reading (wal1 <= 100) does not stop even if earlier aligned samples were > 100 ms
        self.assertIsNone(check(self.healthy_metrics("here", wal1_target="15", wal2m_target="100.1", wal2m_n_target="9")))
        # Missing any scalar reading fails closed
        for key in ("ready", "mem", "temp", "disk"):
            self.assertIn(f"safety reading missing: {key}", check(self.healthy_metrics("here", **{key: None})))
        # Missing any etcd member or metric fails closed
        base = self.healthy_metrics("here")
        for kind in ("up", "has", "leader", "wal1", "wal5", "wal2m", "wal2m_n"):
            trimmed = {"data": {"result": [r for r in base["data"]["result"]
                                           if not (r["metric"].get("kind") == kind and r["metric"].get("pod") == "etcd-peer-b")]}}
            self.assertTrue(check(trimmed), kind)
        # Invalid values (NaN, Inf, negative) fail closed
        for bad in ("NaN", "Inf", "-1"):
            self.assertIn("invalid", check(self.healthy_metrics("here", disk=bad)))
            self.assertIn("invalid", check(self.healthy_metrics("here", wal5_target=bad)))
        # Safety limits and incomplete 2m history (8 aligned 15s samples span only 105s, not 2m)
        self.assertIn("over 50 ms", check(self.healthy_metrics("here", wal5_target="50.1")))
        self.assertIn("history incomplete", check(self.healthy_metrics("here", wal2m_n_target="8")))
        self.assertIn("history incomplete", check(self.healthy_metrics("here", wal1_target="150", wal2m_target="150", wal2m_n_target="3")))
        self.assertIn("over 100 ms for 2m", check(self.healthy_metrics("here", wal1_target="100.1", wal2m_target="100.1", wal2m_n_target="9")))
        self.assertIn("at or over 1000 ms", check(self.healthy_metrics("here", wal1_peer="1000")))
        self.assertIn("at or over 1000 ms", check(self.healthy_metrics("here", wal5_peer="1000")))
        self.assertIn("member down", check(self.healthy_metrics("here", up={"etcd-peer-b": "0"})))
        self.assertIn("has no leader", check(self.healthy_metrics("here", has={"etcd-peer-b": "0"})))
        self.assertIn("leader missing or split", check(self.healthy_metrics("here", leader="etcd-nobody")))
        self.assertIn("node not ready", check(self.healthy_metrics("here", ready="0")))
        self.assertIn("under 16 GiB", check(self.healthy_metrics("here", mem="15.9")))
        self.assertIn("at or over 85 C", check(self.healthy_metrics("here", temp="85")))
        # Leader change mid-run stops, while repeated brief 1m spikes with recovery in the 2m window do not
        lstate = {}
        self.assertIsNone(check(self.healthy_metrics("here", leader="etcd-peer-a", wal1_target="130", wal2m_target="20"), state=lstate))
        self.assertIsNone(check(self.healthy_metrics("here", leader="etcd-peer-a", wal1_target="130", wal2m_target="20"), state=lstate))
        self.assertIn("leader changed", check(self.healthy_metrics("here", leader="etcd-peer-b"), state=lstate))
        # Malformed node or sensor name is refused at CLI before any query
        bad = subprocess.run([sys.executable, SCRIPT, "idle", 'bad"node', "host", str(int(time.time()) + 60), "/dev/null"],
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(bad.returncode, K.USAGE)

    @unittest.skipUnless(sys.platform == "linux", "personal Linux timer")
    def test_resumed_writer_over_database_limit_stops_a_running_test_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            scripts = repo / "scripts"
            scripts.mkdir(parents=True)
            (repo / "kgate.toml").write_text(
                'image = "docker.io/library/alpine@sha256:' + '0' * 64 + '"\n'
                'cpu = 1\nmemory = "1Gi"\nfiles_in_memory = "1Gi"\n'
            )
            (scripts / "ci-linux.sh").write_text(
                "#!/bin/sh\n"
                "set -eu\n"
                "python3 -c 'import pathlib, signal, sys, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_waiting(self):\n"
                "        pathlib.Path(sys.argv[1]).write_text(\"running\")\n"
                "        signal.pause()\n"
                "suite = unittest.defaultTestLoader.loadTestsFromTestCase(T)\n"
                "unittest.TextTestRunner(verbosity=2).run(suite)\n"
                "' \"$LIVE_READY\"\n"
            )
            (scripts / "ci-linux.sh").chmod(0o755)
            git(repo, "init", "-q", "-b", "main")
            git(repo, "add", ".")
            git(repo, "-c", "user.email=t@t", "-c", "user.name=test", "commit", "-qm", "base")
            git(repo, "remote", "add", "origin", "https://github.com/cartwmic/dotfiles.git")
            (root / "systemctl").write_text("#!/bin/sh\necho inactive\n")
            (root / "health-base").write_text(json.dumps(self.healthy_metrics("node")))
            sample_owner = dict(kind="CronJob", name="rustic-sample-restore", uid="restore", controller=True)
            sample_cj = self.sample_cronjob("rustic-sample-restore", "restore", active=["rustic-sample-restore-29980080"])
            sample_job = self.manual_sample_job("rustic-sample-restore-29980080", owners=[sample_owner])
            manual_sample = self.manual_sample_job("rustic-omarchy-sample-manual-20270101")
            (root / "schedules").write_text(json.dumps({"items": [self.failover, sample_cj]}))
            (root / "active").write_text(json.dumps({"items": [sample_job, manual_sample]}))
            (root / "pod_out").mkdir()
            (root / "ssh").write_text(r"""#!/bin/sh
for last do :; done
case "$last" in
  *'get namespace '*) echo "namespace/kgate" ;;
  *'get nodes -o json'*) echo '{"items":[{"metadata":{"name":"node","labels":{"homelab.cartwmic.com/kgate":"yes","homelab.cartwmic.com/kgate-large":"true","homelab.cartwmic.com/kgate-avx2":"true"}},"status":{"allocatable":{"cpu":"4"},"conditions":[{"type":"Ready","status":"True"}]}}]}' ;;
  *'get resourcequotas'*) echo '{"items":[]}' ;;
  *'get pods -o json'*) echo '{"items":[]}' ;;
  *'get cronjobs -A -o json'*) cat "$HOME/schedules" ;;
  *'get jobs -n rustic -o json'*) cat "$HOME/active" ;;
  *'get --raw'*ipmi_fancontrol_target_pwm*) echo '{"data":{"result":[{"value":[0,"20"]}]}}' ;;
  *'get --raw'*etcd_disk_wal_fsync_duration_seconds_bucket*)
    python3 -c '
import json, os, re, sys, urllib.parse
payload = json.loads(open(sys.argv[1]).read())
ready = os.path.exists(sys.argv[2])
mode = os.environ.get("FAULT_MODE", "wal5")
m = re.search(r"query=([^ \x27\"]+)", sys.argv[3])
q = urllib.parse.unquote(m.group(1)) if m else ""
arms = q.split(" or ")
# Evaluate the sent disk arm against synthetic host/device series (another host SSD + target HDD stay healthy)
disk_arm = next((a for a in arms if "\"kind\", \"disk\"" in a), "")
dm_host = re.search(r"node_uname_info\{nodename=\"([^\"]+)\"\}", disk_arm)
dm_model = re.search(r"node_disk_info\{model=~\"([^\"]+)\"\}", disk_arm)
dm_fresh = re.search(r"time\(\) - timestamp\(node_disk_io_time_seconds_total\) < (\d+)", disk_arm)
target_ssd_lost = (mode == "disk-pre") or (mode == "disk-mid" and ready)
disks = [
    {"host": "other-host", "model": "NVMe SSD", "age": 5, "val": 0.05},
    {"host": "host", "model": "PERC HDD", "age": 5, "val": 0.05},
    {"host": "host", "model": "Samsung SSD 870 EVO", "age": 120 if target_ssd_lost else 5, "val": 0.04},
]
matched_disks = [
    d["val"] for d in disks
    if (not dm_host or d["host"] == dm_host.group(1))
    and (not dm_model or re.fullmatch(dm_model.group(1), d["model"]))
    and (not dm_fresh or d["age"] < int(dm_fresh.group(1)))
]
payload["data"]["result"] = [r for r in payload["data"]["result"] if r["metric"].get("kind") != "disk"]
if matched_disks:
    payload["data"]["result"].append({"metric": {"kind": "disk"}, "value": [0, f"{max(matched_disks):.4f}"]})
if mode == "wal5" and ready:
    # Synthetic cumulative WAL buckets for etcd-node: slow tail in minutes 2..5 ago (5m p99=121.0ms, 5m p50=15.3ms), recovered in last 1m (1m p99=15.9ms)
    snaps = {
        300: [(0.008, 0), (0.016, 0), (0.032, 0), (0.064, 0), (0.128, 0)],
        60:  [(0.008, 0), (0.016, 20), (0.032, 20), (0.064, 100), (0.128, 120)],
        0:   [(0.008, 0), (0.016, 120), (0.032, 120), (0.064, 200), (0.128, 220)],
    }
    def eval_hq(scale, quant, window_s):
        start, end = snaps[window_s], snaps[0]
        deltas = [(le, e - s) for (le, s), (_, e) in zip(start, end)]
        rank = quant * deltas[-1][1]
        prev_le, prev_c = 0.0, 0
        for le, c in deltas:
            if c >= rank:
                return scale * (prev_le + (rank - prev_c) / (c - prev_c) * (le - prev_le))
            prev_le, prev_c = le, c
        return scale * deltas[-1][0]
    parsed = {}
    for arm in arms:
        km = re.search(r"\"kind\",\s*\"(wal[15])\"", arm)
        qm = re.search(r"histogram_quantile\(\s*([0-9.]+)\s*,", arm)
        wm = re.search(r"etcd_disk_wal_fsync_duration_seconds_bucket\{[^}]*\}\[(\d+)m\]", arm)
        sm = re.search(r"label_replace\(\s*([0-9.]+)\s*\*\s*histogram_quantile", arm)
        if km and qm and wm:
            parsed[km.group(1)] = (float(sm.group(1)) if sm else 1.0, float(qm.group(1)), int(wm.group(1)) * 60)
    for item in payload["data"]["result"]:
        kind = item["metric"].get("kind")
        if kind in ("wal1", "wal5") and item["metric"].get("pod") == "etcd-node":
            item["value"][1] = f"{eval_hq(*parsed[kind]):.4f}"
print(json.dumps(payload))
' "$HOME/health-base" "$LIVE_READY" "$last" ;;
  *'apply -f -'*) cat >/dev/null; echo "pod created" ;;
  *'get pod '*' -o json'*) echo '{"metadata":{"name":"job"},"spec":{"nodeName":"node"},"status":{"phase":"Running","containerStatuses":[{"name":"job","ready":true,"state":{"running":{}}}]}}' ;;
  *'get pod '*) echo "Running" ;;
  *'exec -i '*kgate.py*)
    # Unpack the real transmitted tar archive and execute the transmitted kgate.py --pod job.json entry point
    pod=$(printf '%s\n' "$last" | sed -n 's/.*exec -i \([^ ]*\) .*/\1/p')
    printf '%s' "$pod" > "$HOME/running-pod"
    python3 -c '
import json, os, subprocess, sys
home, pod = sys.argv[1], sys.argv[2]
data = sys.stdin.buffer.read()
jobroot = os.path.join(home, "jobroot")
os.makedirs(jobroot, exist_ok=True)
subprocess.run(["tar", "-xf", "-", "--no-same-owner", "--warning=no-timestamp", "-C", jobroot, "tmp/" + pod], input=data, check=True)
jobfile = os.path.join(jobroot, "tmp", pod, "job.json")
spec = json.load(open(jobfile))
root_path = spec["root"]
subprocess.run(["tar", "-xf", "-", "--no-same-owner", "--warning=no-timestamp", "-C", jobroot, root_path.lstrip("/")], input=data, check=True)
spec["root"] = jobroot + root_path
spec["cwd"] = jobroot + spec["cwd"]
if spec.get("cache"):
    spec["cache"]["root"] = os.path.join(home, "no-node-cache")
json.dump(spec, open(jobfile, "w"))
env = dict(os.environ, KGATE_OUT=os.path.join(home, "pod_out"), KGATE_NODE="node")
sys.exit(subprocess.call([sys.executable, os.path.join(jobroot, "tmp", pod, "kgate.py"), "--pod", jobfile], env=env))
' "$HOME" "$pod" ;;
  *'exec '*touch*/out/nightly-stop*)
    target=$(printf '%s\n' "$last" | sed -n 's/.*exec \([^ ]*\) -- touch.*/\1/p')
    test "$target" = "$(cat "$HOME/running-pod")" || exit 1
    touch "$HOME/pod_out/nightly-stop"
    touch "$HOME/stop-delivered" ;;
  *'exec '*tar*)
    tar -cf - -C "$HOME/pod_out" . ;;
  *'delete '*) echo "deleted" ;;
  *) exit 0 ;;
esac
""")
            for f in ("ssh", "systemctl"):
                (root / f).chmod(0o755)
            for mode, expect_started, expected_reason in (
                ("disk-pre", False, "safety reading missing: disk on host"),
                ("disk-mid", True, "safety reading missing: disk on host"),
                ("wal5", True, "database 5m p99 121.0 ms over 50 ms on node"),
            ):
                with self.subTest(mode=mode):
                    for marker in ("worker-running", "stop-delivered", "running-pod"):
                        (root / marker).unlink(missing_ok=True)
                    for child in (root / "pod_out").iterdir():
                        child.unlink()
                    deadline = int(time.time()) + 120
                    log = root / f"job-{mode}.log"
                    env = dict(os.environ, HOME=tmp, XDG_STATE_HOME=tmp, KGATE_SSH="fake",
                               LIVE_READY=str(root / "worker-running"), FAULT_MODE=mode,
                               PATH=tmp + ":" + os.environ["PATH"])
                    result = subprocess.run([sys.executable, SCRIPT, "idle", "node", "host", str(deadline), log],
                                            env=env, cwd=repo, capture_output=True, text=True, timeout=60)
                    job_log = log.read_text() if log.exists() else ""
                    self.assertEqual(result.returncode, 75, result.stderr + "\nLOG:\n" + job_log)
                    self.assertIn(expected_reason, result.stderr)
                    if not expect_started:
                        self.assertFalse((root / "worker-running").exists(), result.stderr + "\nLOG:\n" + job_log)
                        self.assertFalse((root / "stop-delivered").exists(), result.stderr)
                    else:
                        self.assertTrue((root / "worker-running").exists(), result.stderr + "\nLOG:\n" + job_log)
                        self.assertTrue((root / "stop-delivered").exists(), result.stderr)
                        running_pod = (root / "running-pod").read_text()
                        self.assertRegex(job_log, rf"kgate\[{re.escape(running_pod)}\]: end \d+ exit 75")
                        self.assertNotIn("nightly deadline reached", job_log)
                        self.assertNotIn("nightly case:", job_log)
                        self.assertNotIn("SIGTERM", job_log)

    @unittest.skipUnless(sys.platform == "linux", "the overnight worker runs on Linux")
    def test_waiting_command_takes_the_slot_released_by_the_night_worker(self):
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=1) as pool:
            root = Path(tmp)
            env = dict(os.environ, KGATE_OUT=tmp, CI_NIGHTLY_DEADLINE=str(int(time.time()) + 35))
            slot = "import fcntl; f=open('slot','w'); "
            take = "fcntl.flock(f,fcntl.LOCK_EX); "
            idle = slot + take + "print('running',flush=True); import signal; signal.pause()"
            ordinary = slot + """
try:
    fcntl.flock(f,fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print('waiting',flush=True)
    fcntl.flock(f,fcntl.LOCK_EX)
print('started')
"""
            with tempfile.TemporaryFile() as ready:
                worker = pool.submit(K.nightly_command, [sys.executable, "-c", idle], tmp, env,
                                     {"stdout": ready}, self.fail)
                while not os.fstat(ready.fileno()).st_size and not worker.done():
                    time.sleep(0.01)
                self.assertFalse(worker.done())
                with subprocess.Popen([sys.executable, "-c", ordinary], cwd=tmp,
                                      stdout=subprocess.PIPE, text=True) as job:
                    self.assertEqual(job.stdout.readline().strip(), "waiting")
                    pod = {"metadata": {"name": "ordinary"}, "status": {"phase": "Pending", "conditions": [
                        {"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": "Insufficient cpu"}]}}
                    reason = K.idle_capacity([pod], "here")
                    self.assertEqual(reason, "pod waiting for room: ordinary")
                    (root / "nightly-stop").touch()
                    self.assertEqual(worker.result(timeout=10), 75)
                    self.assertEqual(job.communicate(timeout=5)[0].strip(), "started")
                    self.assertEqual(job.returncode, 0)

    def test_shared_quota_leaves_room_for_another_clients_job(self):
        nodes = [{"metadata": {"labels": {K.NODE_LABEL: label}}, "status": {"allocatable": {"cpu": cpu}}}
                 for label, cpu in (("yes", "4"), ("last", "2"), ("disabled", "32"))]
        for key, reserve in (("requests.cpu", 4), ("requests.example/kgate-slot", 1)):
            with self.subTest(key=key):
                usage = {"hard": {key: "16"}, "used": {}}
                quotas = [{"metadata": {"name": "kgate-cpu"}, "status": usage}]
                for free in (reserve + 1, reserve):
                    usage["used"][key] = str(16 - free)
                    before = K.idle_quota(quotas, nodes, starting=True)
                    self.assertEqual(before, None if free > reserve else "no spare quota for " + key)
                    usage["used"][key] = str(17 - free)
                    self.assertEqual(K.idle_quota(quotas, nodes, starting=False), before)

    def test_waiting_pod_is_named_even_when_quota_is_full(self):
        key = "requests.example/kgate-slot"
        quota = {"metadata": {"name": "kgate-cpu"}, "status": {"used": {key: "3"}, "hard": {key: "3"}}}
        pod = {"metadata": {"name": "ordinary"}, "status": {"phase": "Pending", "conditions": [
            {"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": "Insufficient memory"}]}}
        self.assertEqual(self.room(quotas=[quota]), "no spare quota for " + key)
        self.assertEqual(self.room(pods=[pod], quotas=[quota]), "pod waiting for room: ordinary")

    def test_waiting_sibling_needs_a_different_host(self):
        labels = {"kgate-workflow": "one"}
        running = {"metadata": {"labels": labels}, "status": {"phase": "Running"}, "spec": {"nodeName": "here"}}
        condition = {"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": "Insufficient cpu"}
        waiting = {"metadata": {"labels": labels, "name": "ordinary"}, "status": {"phase": "Pending", "conditions": [condition]}}
        self.assertIsNone(K.idle_capacity([waiting, running], "here"))
        running["spec"]["nodeName"] = "elsewhere"
        self.assertEqual(K.idle_capacity([waiting, running], "here"), "pod waiting for room: ordinary")
        condition["message"] = "node affinity mismatch"
        self.assertIsNone(K.idle_capacity([waiting], "here"))

    def test_only_a_wait_for_space_on_this_machine_displaces_the_check(self):
        pod = {"metadata": {"name": "ordinary"}, "status": {"phase": "Pending"}}
        self.assertIsNone(self.room(pods=[pod]))
        pod["status"]["conditions"] = [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable",
                                        "message": "Insufficient memory"}]
        self.assertEqual(self.room(pods=[pod]), "pod waiting for room: ordinary")
        pin = {"key": "kubernetes.io/hostname", "operator": "In", "values": ["elsewhere"]}
        pod["spec"] = {"affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
            "nodeSelectorTerms": [{"matchExpressions": [pin]}]}}}}
        self.assertIsNone(self.room(pods=[pod]))
        pin["values"] = ["here"]
        self.assertEqual(self.room(pods=[pod]), "pod waiting for room: ordinary")
        pod["spec"]["nodeName"] = "here"
        self.assertIsNone(self.room(pods=[pod]))

    def test_unavailable_before_the_command_is_not_a_test_failure(self):
        with tempfile.NamedTemporaryFile("w") as log:
            self.assertEqual(K.idle_result(69, log), 75)
            log.write("kgate[kgate-123-45]: running [scripts/ci-linux.sh]\n")
            log.flush()
            self.assertEqual(K.idle_result(69, log), 1)
            self.assertEqual(K.idle_result(143, log), 1)
            self.assertEqual(K.idle_result(0, log), 0)

    def test_a_failure_during_the_probe_is_not_a_skip(self):
        with mock.patch.object(K, "Cluster"), mock.patch.object(K, "idle_room", side_effect=[None, "busy"]), \
             mock.patch.object(K.subprocess, "Popen") as start:
            child = start.return_value
            child.poll.return_value = 75
            child.returncode = 75
            child.wait.side_effect = subprocess.TimeoutExpired("job", 3)
            self.assertEqual(K.idle_run("node", "host", time.time() + 60, None), 1)
            child.terminate.assert_not_called()

    def test_a_regular_test_takes_the_place_of_an_idle_run(self):
        with mock.patch.object(K, "Cluster"), mock.patch.object(K, "idle_room", side_effect=[None, "busy"]), \
             mock.patch.object(K.subprocess, "Popen") as start:
            child = start.return_value
            child.poll.return_value = None
            child.wait.side_effect = [subprocess.TimeoutExpired("job", 3), 143]
            self.assertEqual(K.idle_run("node", "host", time.time() + 60, None), 75)
            child.terminate.assert_called_once()


class PackageDir(unittest.TestCase):
    """The temporary shipping archive opens in KGATE_PACKAGE_DIR (when set and writable), else the work folder,
    falling back to self.state on OSError; logs, active markers, and outputs stay in self.state, and the package
    stays unlinked so a crash leaves nothing behind."""
    for _name in ("setUp", "profile", "op_env", "kgate", "kgate_popen", "launcher", "records"):
        locals()[_name] = getattr(Black, _name)

    def _deleted_package_fds(self, pid):
        """Non-empty unlinked open files held by `pid` (Linux /proc/<pid>/fd)."""
        fd_dir = Path("/proc/%d/fd" % pid)
        found = []
        for entry in fd_dir.iterdir():
            try:
                target = os.readlink(entry)
                size = os.stat(entry).st_size
            except OSError:
                continue
            if target.endswith(" (deleted)") and size > 0:
                found.append(target)
        return found

    def _pending_client(self, env=None):
        proc = self.kgate_popen("--", "true", env={"FAKE_POD": "pending", **(env or {})})
        self.addCleanup(lambda: (proc.poll() is None and os.killpg(proc.pid, signal.SIGKILL), proc.wait(), proc.stdout.close()))
        seen = ""
        for line in proc.stdout:
            seen += line
            if "waiting for the pod: " in line:
                break
        self.assertIn("waiting for the pod: ", seen)
        return proc, seen

    def _assert_package_dir(self, proc_or_fd, expected_dir, excluded_dirs=(), untouched_dirs=(), mtime_sentinel=None):
        """Prove the unlinked package file opened in `expected_dir` on both Linux (/proc) and macOS (dir mtime / permissions)."""
        expected_real = expected_dir.resolve()
        if Path("/proc/self/fd").is_dir():
            if isinstance(proc_or_fd, int):
                fds = self._deleted_package_fds(proc_or_fd)
                self.assertTrue(any(p.startswith(str(expected_real) + "/") for p in fds), fds)
                for other in excluded_dirs:
                    other_real = other.resolve()
                    self.assertFalse(any(p.startswith(str(other_real) + "/") for p in fds), fds)
            else:
                self.assertTrue(os.readlink("/proc/self/fd/%d" % proc_or_fd.fileno()).startswith(str(expected_real) + "/"))
        elif mtime_sentinel is not None:
            # On macOS (no O_TMPFILE), TemporaryFile creates and unlinks a directory entry, updating expected_dir's mtime.
            self.assertGreater(os.stat(expected_dir).st_mtime, mtime_sentinel)
            for other in untouched_dirs:
                self.assertEqual(os.stat(other).st_mtime, mtime_sentinel)

    def test_open_package_file_prefers_env_then_work_dir_then_state(self):
        pkg_dir = self.tmp / "pkg"
        work_dir = self.tmp / "work"
        state_dir = self.tmp / "state-only"
        for d in (pkg_dir, work_dir, state_dir):
            d.mkdir()
        # Both work_dir and state_dir are read-only so only pkg_dir can succeed (proves placement without /proc).
        work_dir.chmod(0o555)
        state_dir.chmod(0o555)
        self.addCleanup(work_dir.chmod, 0o755)
        self.addCleanup(state_dir.chmod, 0o755)

        fallbacks = []
        sentinel = 1_000_000_000
        os.utime(pkg_dir, (sentinel, sentinel))
        with K.open_package_file(str(work_dir), str(state_dir), env={"KGATE_PACKAGE_DIR": str(pkg_dir)}, on_fallback=fallbacks.append) as f:
            self.assertEqual(os.fstat(f.fileno()).st_dev, os.stat(pkg_dir).st_dev)
            self._assert_package_dir(f, pkg_dir, mtime_sentinel=sentinel)
            self.assertEqual(os.listdir(pkg_dir), [])
        self.assertEqual(fallbacks, [])

        # Make work_dir writable while state_dir stays read-only: only work_dir can succeed.
        work_dir.chmod(0o755)
        os.utime(work_dir, (sentinel, sentinel))
        with K.open_package_file(str(work_dir), str(state_dir), env={}, on_fallback=fallbacks.append) as f:
            self.assertEqual(os.fstat(f.fileno()).st_dev, os.stat(work_dir).st_dev)
            self._assert_package_dir(f, work_dir, mtime_sentinel=sentinel)
            self.assertEqual(os.listdir(work_dir), [])
        self.assertEqual(fallbacks, [])

        ro_dir = self.tmp / "ro"
        ro_dir.mkdir()
        ro_dir.chmod(0o555)
        self.addCleanup(ro_dir.chmod, 0o755)

        # Bad KGATE_PACKAGE_DIR with writable work_dir and read-only state_dir must fail (proves it goes straight to state_dir, not work_dir).
        for bad_env in ({"KGATE_PACKAGE_DIR": str(ro_dir)}, {"KGATE_PACKAGE_DIR": str(self.tmp / "missing")}):
            with self.assertRaises(OSError):
                K.open_package_file(str(work_dir), str(state_dir), env=bad_env)

        state_dir.chmod(0o755)
        for bad_env in ({"KGATE_PACKAGE_DIR": str(ro_dir)}, {"KGATE_PACKAGE_DIR": str(self.tmp / "missing")}):
            fallbacks.clear()
            os.utime(state_dir, (sentinel, sentinel))
            os.utime(work_dir, (sentinel, sentinel))
            with K.open_package_file(str(work_dir), str(state_dir), env=bad_env, on_fallback=fallbacks.append) as f:
                self._assert_package_dir(f, state_dir, untouched_dirs=(work_dir,), mtime_sentinel=sentinel)
                self.assertEqual(os.listdir(state_dir), [])
            self.assertEqual(len(fallbacks), 1)
            self.assertEqual(fallbacks[0]["preferred"], bad_env["KGATE_PACKAGE_DIR"])
            self.assertEqual(fallbacks[0]["used"], str(state_dir))
            self.assertTrue(fallbacks[0]["error"])

        fallbacks.clear()
        os.utime(state_dir, (sentinel, sentinel))
        with K.open_package_file(str(ro_dir), str(state_dir), env={}, on_fallback=fallbacks.append) as f:
            self._assert_package_dir(f, state_dir, mtime_sentinel=sentinel)
            self.assertEqual(os.listdir(state_dir), [])
        self.assertEqual(len(fallbacks), 1)
        self.assertEqual(fallbacks[0]["preferred"], str(ro_dir))
        self.assertEqual(fallbacks[0]["used"], str(state_dir))
        self.assertTrue(fallbacks[0]["error"])

    def test_package_uses_work_folder_and_keeps_state_files(self):
        before_repo = sorted(os.listdir(self.repo))
        sentinel = 1_000_000_000
        os.utime(self.repo, (sentinel, sentinel))
        proc, seen = self._pending_client()
        kgate_state = (self.state / "kgate").resolve()
        self._assert_package_dir(proc.pid, self.repo, excluded_dirs=(kgate_state,), mtime_sentinel=sentinel)
        self.assertNotIn("could not open shipping package", seen)
        self.assertEqual(sorted(os.listdir(self.repo)), before_repo)
        self.assertTrue(list((kgate_state / "active").glob("*.json")))
        self.assertTrue(list(kgate_state.glob("*.log")))

        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=30)
        self.assertEqual(sorted(os.listdir(self.repo)), before_repo)
        self.assertEqual([p.name for p in kgate_state.iterdir() if p.name.startswith("tmp")], [])

        done = self.kgate("--", "sh", "-c", 'ls -a; echo ok > "$KGATE_OUT/result.txt"')
        self.assertEqual(done.returncode, 0, done.stdout)
        rec = self.records()[-1]
        self.assertNotIn("package_fallback", rec)
        self.assertTrue((kgate_state / "log.jsonl").is_file())
        self.assertTrue((kgate_state / (rec["id"] + ".log")).is_file())
        self.assertEqual((kgate_state / (rec["id"] + ".out") / "result.txt").read_text(), "ok\n")
        shipped_lines = [line.strip() for line in done.stdout.splitlines()]
        self.assertFalse(any(line.startswith("tmp") for line in shipped_lines), shipped_lines)

    def test_package_uses_env_dir_when_set_and_writable(self):
        pkg_dir = self.tmp / "pkg"
        pkg_dir.mkdir()
        sentinel = 1_000_000_000
        os.utime(pkg_dir, (sentinel, sentinel))
        os.utime(self.repo, (sentinel, sentinel))
        proc, seen = self._pending_client(env={"KGATE_PACKAGE_DIR": str(pkg_dir)})
        kgate_state = (self.state / "kgate").resolve()
        self._assert_package_dir(proc.pid, pkg_dir, excluded_dirs=(kgate_state, self.repo), untouched_dirs=(self.repo,), mtime_sentinel=sentinel)
        self.assertEqual(os.stat(self.repo).st_mtime, sentinel)
        self.assertNotIn("could not open shipping package", seen)
        self.assertEqual(os.listdir(pkg_dir), [])

        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=30)
        self.assertEqual(os.listdir(pkg_dir), [])

    def test_package_falls_back_to_state_when_env_dir_unwritable_or_missing(self):
        ro_pkg = self.tmp / "ro-pkg"
        ro_pkg.mkdir()
        ro_pkg.chmod(0o555)
        self.addCleanup(ro_pkg.chmod, 0o755)
        kgate_state = (self.state / "kgate").resolve()
        state_str = str(self.state / "kgate")
        sentinel = 1_000_000_000

        for bad in (self.tmp / "missing-pkg", ro_pkg):
            os.utime(self.repo, (sentinel, sentinel))
            proc, seen = self._pending_client(env={"KGATE_PACKAGE_DIR": str(bad)})
            if Path("/proc/self/fd").is_dir():
                self._assert_package_dir(proc.pid, kgate_state, excluded_dirs=(self.repo,))
            self.assertEqual(os.stat(self.repo).st_mtime, sentinel)
            self.assertNotIn("could not open shipping package", seen)
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=30)
            self.assertEqual([p.name for p in kgate_state.iterdir() if p.name.startswith("tmp")], [])

        done = self.kgate("--", "true", env={"KGATE_PACKAGE_DIR": str(ro_pkg)})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("could not open shipping package", done.stdout)
        fb = self.records()[-1].get("package_fallback")
        self.assertEqual(fb["preferred"], str(ro_pkg))
        self.assertEqual(fb["used"], state_str)
        self.assertTrue(fb["error"])

    def test_package_falls_back_to_state_when_work_folder_unwritable(self):
        self.repo.chmod(0o555)
        self.addCleanup(self.repo.chmod, 0o755)
        kgate_state = (self.state / "kgate").resolve()
        state_str = str(self.state / "kgate")

        proc, seen = self._pending_client()
        if Path("/proc/self/fd").is_dir():
            self._assert_package_dir(proc.pid, kgate_state, excluded_dirs=(self.repo,))
        self.assertNotIn("could not open shipping package", seen)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=30)
        self.assertEqual([p.name for p in kgate_state.iterdir() if p.name.startswith("tmp")], [])

        done = self.kgate("--", "true")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("could not open shipping package", done.stdout)
        fb = self.records()[-1].get("package_fallback")
        self.assertEqual(fb["preferred"], str(self.repo.resolve()))
        self.assertEqual(fb["used"], state_str)
        self.assertTrue(fb["error"])

    def test_work_profile_opens_package_in_state_only(self):
        work_script = self.tmp / "kgate-work"
        work_script.write_text(render_script("axon-work-computer"))
        loader = importlib.machinery.SourceFileLoader("kgate_work_pkg", str(work_script))
        spec = importlib.util.spec_from_loader("kgate_work_pkg", loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        self.assertNotIn("KGATE_PACKAGE_DIR", module.__doc__ or "")

        pkg_dir = self.tmp / "work-pkg"
        work_dir = self.tmp / "work-checkout"
        state_dir = self.tmp / "work-state"
        for d in (pkg_dir, work_dir, state_dir):
            d.mkdir()
        state_dir.chmod(0o555)
        self.addCleanup(state_dir.chmod, 0o755)
        with self.assertRaises(OSError):
            module.open_package_file(str(work_dir), str(state_dir), env={"KGATE_PACKAGE_DIR": str(pkg_dir)})

        state_dir.chmod(0o755)
        fallbacks = []
        sentinel = 1_000_000_000
        os.utime(state_dir, (sentinel, sentinel))
        os.utime(work_dir, (sentinel, sentinel))
        os.utime(pkg_dir, (sentinel, sentinel))
        with module.open_package_file(
            str(work_dir), str(state_dir), env={"KGATE_PACKAGE_DIR": str(pkg_dir)}, on_fallback=fallbacks.append
        ) as f:
            self._assert_package_dir(f, state_dir, untouched_dirs=(work_dir, pkg_dir), mtime_sentinel=sentinel)
            self.assertEqual(os.listdir(state_dir), [])
        self.assertEqual(fallbacks, [])


if __name__ == "__main__":
    unittest.main()
