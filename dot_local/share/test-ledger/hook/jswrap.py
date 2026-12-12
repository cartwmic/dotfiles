"""test-ledger's JS recording, shared by the node and bun wrappers (hook/bin/node, hook/bin/bun).

In a cluster pod the command file (dot_local/share/test-ledger/runner.py) puts the wrappers first on PATH. A test run of node or
bun (`node ... --test`, `bun test`) then gets a junit reporter beside its normal one. Before it execs the real program, the
wrapper writes <out>/test-results/js-<pid>.start = {"root": NOSKIP_ROOT, "files": [the test files given]}. The exec keeps the
pid, so the xml the program writes is js-<pid>.xml. ledger.py pairs the two and turns every junit testcase into one row.
Any other call execs the real program unchanged, and so does a test run inside a test (NOSKIP_IN_TEST, or NOSKIP_JS_OUTER
set by an outer wrapper, so a child node process is not recorded twice).
"""
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile

TEST_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts")


def out_folder():
    return os.path.join(os.environ.get("NOSKIP_OUT") or os.environ.get("KGATE_OUT") or "/out", "test-results")


def real_binary(name, own_dir):
    """The first executable `name` on PATH outside the wrapper's own folder, or None."""
    own = os.path.abspath(own_dir)
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if not folder or os.path.abspath(folder) == own:
            continue
        path = os.path.join(folder, name)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def fail(message):
    sys.stderr.write("test-ledger: %s\n" % message)
    sys.exit(127)


def test_files(name, args):
    """The test files a run names: for node, the words after --test; for bun, the words after `test` that end in a JS suffix."""
    if name == "node":
        words = args[args.index("--test") + 1:]
    else:
        words = args[1:]
    return [w for w in words if not w.startswith("-") and w.endswith(TEST_SUFFIXES)]


def is_test_run(name, args):
    if name == "node":
        return "--test" in args
    return args[:1] == ["test"]


def recording_argv(name, real, args, xml):
    """The command with a junit reporter added. node: the normal (spec) reporter stays on stdout. bun: junit goes to the xml file."""
    if name == "node":
        return [real, "--test-reporter=spec", "--test-reporter-destination=stdout", "--test-reporter=junit",
                "--test-reporter-destination=" + xml] + args
    return [real, "test", "--reporter=junit", "--reporter-outfile=" + xml] + args[1:]


def write_atomic(path, doc):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, sort_keys=True)
    os.replace(tmp, path)


def bun_binary(own_dir, root):
    """A real bun. None on PATH: the pinned one from the tree's install script, kept in the cache ci-linux.sh uses (bun-<pin>-<arch>)."""
    real = real_binary("bun", own_dir)
    if real:
        return real
    version = None
    try:
        with open(os.path.join(root, "scripts", "ci-tool-pins.txt"), encoding="utf-8") as f:
            for line in f:
                fields = line.split()
                if fields[:1] == ["bun"] and len(fields) > 1:
                    version = fields[1]
                    break
    except OSError as err:
        fail("bun is not on PATH and its pin cannot be read: %s" % err)
    if version is None:
        fail("bun is not on PATH and scripts/ci-tool-pins.txt has no bun pin")
    cache_base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    cache_dir = os.path.join(cache_base, "dotfiles-ci", "bun-%s-%s" % (version, platform.machine()))
    cached = os.path.join(cache_dir, "bun")
    if os.access(cached, os.X_OK):
        return cached
    tmp = tempfile.mkdtemp(prefix="jswrap-bun-")
    try:
        subprocess.run(["sh", os.path.join(root, "scripts", "ci-install-tool.sh"), "bun", tmp], check=True)
        os.makedirs(cache_dir, exist_ok=True)
        part = cached + ".part"
        shutil.copyfile(os.path.join(tmp, "bun"), part)
        os.chmod(part, 0o755)
        os.replace(part, cached)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return cached


def run(name, own_dir, args):
    """Exec the real program for `name` (node or bun, with its wrapper folder `own_dir` left off PATH). Never returns."""
    root = os.environ.get("NOSKIP_ROOT")
    if name == "bun":
        real = bun_binary(own_dir, root or os.getcwd())
    else:
        real = real_binary(name, own_dir)
    if real is None:
        fail("no %s on PATH outside the recording wrapper" % name)
    recording = (root and is_test_run(name, args) and not os.environ.get("NOSKIP_IN_TEST") and not os.environ.get("NOSKIP_JS_OUTER"))
    if not recording:
        os.execv(real, [real] + args)
    folder = out_folder()
    os.makedirs(folder, exist_ok=True)
    pid = os.getpid()
    write_atomic(os.path.join(folder, "js-%d.start" % pid), {"root": root, "files": test_files(name, args)})
    env = dict(os.environ, NOSKIP_JS_OUTER="1")
    xml = os.path.join(folder, "js-%d.xml" % pid)
    os.execve(real, recording_argv(name, real, args, xml), env)
