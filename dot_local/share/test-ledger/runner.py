"""test-ledger run: run the Linux suites on every cluster node through kgate, and write the run file that `judge` and `gate` read.

Used by dot_local/bin/executable_test-ledger (`run`). The pieces that do not touch the cluster are plain functions here, so
tests/test-ledger/test_runner.py can pin them; the orchestration (`run_suites`) takes the kgate command and the clock as arguments.

The run file (r12 design 5 fields, plus the additions of part 1): {run_id, commit, pr, merge_base, nodes, job_ids, nodes_done,
nodes_missing:[{node, why}], suites:"all"|[folder...], run_list:[[folder, pattern]...], jobs:[{node, job_id, state, exit, wall_s}],
wall_s, started, ended}. Job states: done | timeout | not_scheduled | unavailable. Only `done` keeps its rows.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import uuid

HEX40 = re.compile(r"^[0-9a-f]{40}$")
SHORT_HEX = re.compile(r"^[0-9a-f]{4,40}$")
UNAVAILABLE = 69
NOT_SCHEDULED = 75
USAGE = 64
NODE_LIMIT_S = int(os.environ.get("NOSKIP_NODE_LIMIT_S", "2700"))  # the per-node limit `run` enforces (r12 design 1)
DEFAULT_REMOTE = "https://github.com/cartwmic/dotfiles.git"
DEFAULT_REPO = "cartwmic/dotfiles"
POD = re.compile(r"\bpod (kgate-\d+-\d+)\b")


class Terminated(Exception):
    """SIGTERM reached `run`: run_suites cancels the kgate jobs it started, then this propagates."""


class RunError(Exception):
    """A refusal or usage error: `code` is the exit status, `message` is printed."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def resolve_commit(commit, gh="gh", repo=DEFAULT_REPO):
    """A full 40-hex sha. A short id goes to `gh api` first: GitHub fetches by full id only (a short id is read as a ref name)."""
    if HEX40.match(commit):
        return commit
    if not SHORT_HEX.match(commit):
        raise RunError(2, "--commit %s is not a commit id" % commit)
    proc = subprocess.run([gh, "api", "repos/%s/commits/%s" % (repo, commit), "--jq", ".sha"], capture_output=True, text=True)
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not HEX40.match(sha):
        raise RunError(2, "--commit %s cannot be resolved to a full sha (gh api: %s)" % (commit, (proc.stderr or "no answer").strip()))
    return sha


def git(cwd, *args):
    proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RunError(3, "git %s failed: %s" % (" ".join(args), proc.stderr.strip()))
    return proc.stdout.strip()


def fetch_commit(clone, remote, sha, pr=None):
    """Fetch main and the commit into `clone` (checked out at sha). With pr, the commit must be the PR's head now, or the head moved (exit 3)."""
    git(clone, "init", "-q")
    git(clone, "config", "remote.origin.url", remote)   # kgate reads from it whose code this is; without it the suites run as unknown code (docs/kgate.md, "Any repository")
    git(clone, "fetch", "-q", remote, "refs/heads/main")
    main = git(clone, "rev-parse", "FETCH_HEAD")
    if pr is not None:
        git(clone, "fetch", "-q", remote, "refs/pull/%s/head" % pr)
        head = git(clone, "rev-parse", "FETCH_HEAD")
        if head != sha:
            raise RunError(3, "head moved: PR %s's head is %s, not %s" % (pr, head, sha))
    else:
        git(clone, "fetch", "-q", remote, sha)
    if git(clone, "rev-parse", "--verify", sha + "^{commit}") != sha:
        raise RunError(3, "commit %s is not in the fetched history" % sha)
    git(clone, "checkout", "-q", "--detach", sha)
    merge_base = git(clone, "merge-base", sha, main)
    return merge_base


def _runlist():
    """runlist.py, loaded from beside this file (test-ledger's own installed parser, never the PR head's)."""
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location("runlist", os.path.join(here, "runlist.py"))
    runlist = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runlist)
    return runlist


def js_list_for(clone, folders):
    """[[folder, runner, [file...]]] for a --suites run: the JS test files that scripts/ci-linux.sh runs under each folder, and the
    runner (node or bun) it runs them with. A --suites run runs them itself, since it does not run ci-linux.sh."""
    runlist = _runlist()
    with open(os.path.join(clone, "scripts/ci-linux.sh"), encoding="utf-8") as f:
        runs = runlist.js_runs(f.read())
    out = []
    for folder in folders:
        for runner_name, files in runs:
            mine = [name for name in files if name.startswith(folder + "/")]
            if mine:
                out.append([folder, runner_name, mine])
    return out


def run_list_for(clone, suites_file=None):
    """(run_list, suites) from the clone's scripts/ci-linux.sh, or from a --suites file (one folder per line)."""
    runlist = _runlist()
    if suites_file is None:
        with open(os.path.join(clone, "scripts/ci-linux.sh"), encoding="utf-8") as f:
            try:
                run_list = [list(s) for s in runlist.linux_suites(f.read(), clone)]
            except runlist.RunListError as err:
                raise RunError(3, "scripts/ci-linux.sh cannot be read for its run list: %s" % err)
        return run_list, "all"
    folders = []
    with open(suites_file, encoding="utf-8") as f:
        for line in f:
            folder = line.strip()
            if not folder:
                continue
            if not os.path.isdir(os.path.join(clone, folder)):
                raise RunError(2, "--suites names %s, which is not a folder of the tree" % folder)
            folders.append(folder)
    if not folders:
        raise RunError(2, "--suites file names no suite")
    with open(os.path.join(clone, "scripts/ci-linux.sh"), encoding="utf-8") as f:
        try:
            patterns = dict(runlist.linux_suites(f.read(), clone))
        except runlist.RunListError as err:
            raise RunError(3, "scripts/ci-linux.sh cannot be read for its run list: %s" % err)
    return [[folder, patterns.get(folder, "test*.py")] for folder in folders], folders


def js_command(runner_name, files):
    """The command that runs JS test files as ci-linux.sh does: node with the same strip-types flags, or bun."""
    words = ["node", "--experimental-strip-types", "--disable-warning=ExperimentalWarning", "--test"] if runner_name == "node" else ["bun", "test"]
    return " ".join(shlex.quote(word) for word in words + list(files))


def node_command(clone, run_id, node, commit, run_list, suites, js_list=()):
    """The shell command one node runs, written as a file in the clone. The hook is on PYTHONPATH, and node_line.py wraps the suites,
    prints the node line and writes the node-done sentinel. A full run (suites == "all") runs scripts/ci-linux.sh itself; a --suites
    run runs unittest discover on each of its folders, then the JS test files under them (js_list), without ci-linux.sh's setup:
    see docs/no-skip-gate.md."""
    body = ["sh scripts/ci-linux.sh"] if suites == "all" else [
        "python3 -m unittest discover -s %s -p %s" % (shlex.quote(folder), shlex.quote(pattern)) for folder, pattern in run_list] + [
        js_command(runner_name, files) for _folder, runner_name, files in js_list]
    offline = (
        'if [ -x "$(pwd)/scripts/ci-offline/git" ]; then '
        'ci_offline_git=$(command -v git 2>/dev/null || true); '
        'case "$ci_offline_git" in ""|*/scripts/ci-offline/git) ;; *) CI_OFFLINE_REAL_GIT=$ci_offline_git; export CI_OFFLINE_REAL_GIT ;; esac; '
        'ci_offline_ch=$(command -v chezmoi 2>/dev/null || true); '
        'case "$ci_offline_ch" in ""|*/scripts/ci-offline/chezmoi) ;; *) CI_OFFLINE_REAL_CHEZMOI=$ci_offline_ch; export CI_OFFLINE_REAL_CHEZMOI ;; esac; '
        'PATH="$(pwd)/scripts/ci-offline:$PATH"; '
        'fi'
    )
    lines = ["NOSKIP_ROOT=\"$(pwd)\"", "export NOSKIP_ROOT", "NOSKIP_RUN_ID=%s" % run_id, "export NOSKIP_RUN_ID",
             "NOSKIP_COMMIT=%s" % commit, "export NOSKIP_COMMIT", "NOSKIP_NODE=%s" % node, "export NOSKIP_NODE",
             "PYTHONPATH=\"$(pwd)/.no-skip-hook\"", "export PYTHONPATH",
             offline,
             "PATH=\"$(pwd)/.no-skip-hook/bin:$PATH\"", "export PATH",
             "python3 .no-skip-hook/node_line.py -- sh -c '%s'" % "; ".join(body).replace("'", "'\\''")]
    return "\n".join(lines) + "\n"


def write_atomic(path, doc):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def classify(timed_out, rc, sentinel):
    """(state, exit) for one finished node job. `done` only from the node's own sentinel: kgate's code 69/75 means nothing then."""
    if sentinel is not None:
        return "done", sentinel["exit"]
    if timed_out:
        return "timeout", rc
    if rc == NOT_SCHEDULED:
        return "not_scheduled", rc
    if rc == USAGE:
        raise RunError(3, "kgate refused the job (usage, exit 64)")
    return "unavailable", rc


def pod_id(log_path):
    """The kgate job id (kgate-<t0>-<pid>) that kgate printed into its log, or None if it has not printed one yet. Reads the finished
    job's output (the sentinel's folder is named by it); cancelling does not use it."""
    with open(log_path, encoding="utf-8") as f:
        found = POD.search(f.read())
    return found.group(1) if found else None


LISTED = re.compile(r"^(kgate-\d+-\d+) job=\S+ pid=(\d+)", re.M)


def job_id_for_pid(kgate, clone, pid):
    """The id of the running kgate job whose kgate process has this pid, from `kgate cancel --list`; None if it is not listed (yet)."""
    proc = subprocess.run([kgate, "cancel", "--list"], capture_output=True, text=True, cwd=clone)
    for found in LISTED.finditer(proc.stdout):
        if int(found.group(2)) == pid:
            return found.group(1)
    return None


def cancel_job(kgate, clone, job):
    """Cancel one started kgate job, once: `kgate cancel <id>`, the id found by the pid of the kgate this run spawned. The id is in the
    registry from the moment the job is queued, so a job that has not printed its pod id is cancelled too. Not listed yet: retried."""
    if job["cancelled"]:
        return
    job_id = job_id_for_pid(kgate, clone, job["proc"].pid)
    if job_id is None:
        return
    job["job_id"] = job_id
    subprocess.run([kgate, "cancel", job_id], capture_output=True, text=True, cwd=clone)
    job["cancelled"] = True


def read_sentinel(state_root, job_id, run_id):
    path = os.path.join(state_root, job_id + ".out", "test-results", "node-done.json")
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    if doc.get("run_id") != run_id or not isinstance(doc.get("exit"), int):
        return None
    return doc


TERM_WAIT_S = 30   # after SIGTERM, a kgate gets this long to delete its pod and Secrets before it is killed


def run_suites(kgate, clone, run_id, commit, run_list, suites, state_root, limit_s=NODE_LIMIT_S, clock=time.monotonic, sleep=time.sleep,
               poll_s=1.0, nodes=None, js_list=(), logs_dir=None):
    """Run the suites on every node. Returns the run file's dict (not yet written). Raises RunError.

    The kgate logs go to logs_dir, outside the clone, so kgate's packed tree never changes under it (its hash check would fail).
    Every node's command file is written before the first kgate starts, so all nodes ship the same tree.
    """
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    t0 = clock()
    if nodes is None:
        proc = subprocess.run([kgate, "nodes"], capture_output=True, text=True, cwd=clone)
        if proc.returncode != 0:
            raise RunError(3, "kgate nodes failed (exit %d): %s" % (proc.returncode, proc.stderr.strip()))
        nodes = proc.stdout.split()
    if not nodes:
        raise RunError(3, "kgate nodes lists no node")
    cmd_dir = os.path.join(clone, ".no-skip-cmd")
    os.makedirs(cmd_dir, exist_ok=True)
    own_logs = logs_dir is None
    if own_logs:
        logs_dir = tempfile.mkdtemp(prefix="test-ledger-logs-")
    os.makedirs(logs_dir, exist_ok=True)
    for node in nodes:
        with open(os.path.join(cmd_dir, "%s.sh" % node), "w", encoding="utf-8") as f:
            f.write(node_command(clone, run_id, node, commit, run_list, suites, js_list))
    jobs = []
    try:
        for node in nodes:
            # kgate runs with cwd = the clone, so the command path is relative: the pod's tree holds the same file.
            log = open(os.path.join(logs_dir, "%s.log" % node), "w", encoding="utf-8")
            jobs.append({"node": node, "log": log, "t0": None, "job_id": None, "timed_out": False, "cancelled": False,
                         "state": None, "exit": None, "wall_s": None, "proc": None})
            # --wait bounds only the pod's start; the per-node limit is limit_s, enforced below (the same value).
            jobs[-1]["proc"] = subprocess.Popen([kgate, "--node", node, "--wait", str(int(limit_s)), "--", "sh",
                                                 os.path.join(".no-skip-cmd", "%s.sh" % node)],
                                                cwd=clone, stdout=log, stderr=subprocess.STDOUT)
            jobs[-1]["t0"] = clock()
        pending = list(jobs)
        while pending:
            for job in list(pending):
                if job["job_id"] is None:
                    job["job_id"] = pod_id(job["log"].name)
                rc = job["proc"].poll()
                if rc is None:
                    if clock() - job["t0"] > limit_s:
                        job["timed_out"] = True
                    if job["timed_out"]:
                        cancel_job(kgate, clone, job)   # retried at each poll until the registry lists the job
                    continue
                job["proc"].wait()
                job["log"].close()
                if job["job_id"] is None:   # the pod line can be written after the first look: read the whole log now
                    job["job_id"] = pod_id(job["log"].name)
                job["wall_s"] = round(clock() - job["t0"], 1)
                sentinel = read_sentinel(state_root, job["job_id"], run_id) if job["job_id"] else None
                job["state"], job["exit"] = classify(job["timed_out"], rc, sentinel)
                pending.remove(job)
            if pending:
                sleep(poll_s)
    finally:
        # Any exit before every job has finished (SIGTERM, a usage error from kgate) cancels the jobs still running. kgate's own
        # SIGTERM handler deletes its pod and Secrets, so it gets TERM_WAIT_S before a kill.
        for job in jobs:
            if job["proc"] is not None and job["proc"].poll() is None:
                cancel_job(kgate, clone, job)
                job["proc"].terminate()
                try:
                    job["proc"].wait(timeout=TERM_WAIT_S)
                except subprocess.TimeoutExpired:
                    job["proc"].kill()
                    job["proc"].wait()
            job["log"].close()
        if own_logs:
            shutil.rmtree(logs_dir, ignore_errors=True)
    done = [j for j in jobs if j["state"] == "done"]
    doc = {
        "run_id": run_id, "nodes": nodes, "job_ids": [j["job_id"] for j in jobs],
        "nodes_done": [j["node"] for j in done],
        "nodes_missing": [{"node": j["node"], "why": j["state"]} for j in jobs if j["state"] != "done"],
        "suites": suites, "run_list": run_list,
        "jobs": [{"node": j["node"], "job_id": j["job_id"], "state": j["state"], "exit": j["exit"], "wall_s": j["wall_s"]} for j in jobs],
        "started": started, "ended": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    doc["wall_s"] = round(clock() - t0, 1)
    if not done:
        raise RunError(3, "no node finished: nothing to judge (%s)" % ", ".join("%s=%s" % (j["node"], j["state"]) for j in jobs))
    return doc
