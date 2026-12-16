"""Personal workflow receipt entry point. Run only through suite-proof.ts."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
import types

KERNEL = Path(__file__).parent
BIN = Path.home() / ".local" / "bin"
HELPER = BIN / "suite-receipt"


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def installed_module(path, data):
    """Load the exact bytes checked by the caller, without importing cached bytecode."""
    mod = types.ModuleType(path.stem)
    mod.__file__ = str(path)
    exec(compile(data, str(path), "exec"), mod.__dict__)
    return mod


def pinned_module(path, digest):
    data = path.read_bytes()
    if sha256_bytes(data) != digest:
        raise ValueError("installed tool digest mismatch")
    return installed_module(path, data)


def pinned_tree(pin):
    # Reuse the ordinary tree calculation without its PATH search or module override.
    class Tree(shared.Tree):
        def __init__(self):
            self.path = str(BIN / "kgate")
            self.kgate_sha = pin
            self.kg = pinned_module(Path(self.path), pin)
            self.cwd = os.getcwd()
            self.wt = self.repo = self.rel_cwd = None

    return Tree()


def write_json(path, rec):
    """Atomic write of one JSON file. False when it is not in place; the caller decides what that means."""
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(rec, f)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


OBL_PARSERS = ("unittest", "unittest-counted", "pytest", "obl-replay", "declared")
OBL_SCHEMA = 1
OBL_KEYS = ("schema", "suite", "argv", "head", "base", "author", "producer", "coverage", "watches", "env", "runner_sha256", "wrapper_sha256", "helper_sha256", "kgate_sha256")
COMMIT = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
JOB_ID = re.compile(r"kgate-[0-9]+-[0-9]+")
RECEIPT_TAG = b"OBL-RECEIPT "
# The only workflow-suite commands: one change shard each, four CPUs, 1Gi request and limit. Any other spelling is refused.
WORKFLOW_ARGVS = [
    ["kgate", "--cpu", "4", "--mem", "1Gi", "--mem-limit", "1Gi", "--", "scripts/ci-suite", "--change-shard", "1/2", "tests/t3-workflows"],
    ["kgate", "--cpu", "4", "--mem", "1Gi", "--mem-limit", "1Gi", "--", "scripts/ci-suite", "--change-shard", "2/2", "tests/t3-workflows"],
]


def valid_watch(p):
    return isinstance(p, str) and bool(p) and not p.startswith(("/", "-")) and os.path.normpath(p) == p and ".." not in p.split("/")


def load_binding(path, runner_sha, wrapper_sha):
    """(binding, sha256 of its bytes). change.ts writes the file; this checks its shape, and every value is checked again against the run."""
    with open(path, "rb") as f:
        data = f.read()
    rec = json.loads(data)
    if not isinstance(rec, dict) or type(rec.get("schema")) is not int or rec.get("schema") != OBL_SCHEMA or set(rec) != set(OBL_KEYS):
        raise ValueError("binding must be schema 1 with exactly the keys " + ", ".join(OBL_KEYS))
    if helper_sha != rec["helper_sha256"] or runner_sha != rec["runner_sha256"] or wrapper_sha != rec["wrapper_sha256"]:
        raise ValueError("installed tool digest mismatch")
    argv, env = rec["argv"], rec["env"]
    checks = [
        (isinstance(rec["suite"], str) and shared.SUITE_NAME.match(rec["suite"]), "suite"),
        (isinstance(argv, list) and argv[:1] == ["kgate"] and all(isinstance(a, str) for a in argv), "argv"),
        (all(isinstance(rec[k], str) and COMMIT.fullmatch(rec[k]) for k in ("head", "base")), "head and base"),
        (all(isinstance(rec[k], str) and rec[k] for k in ("author", "producer")), "author and producer"),
        (all(isinstance(rec[k], str) and DIGEST.fullmatch(rec[k]) for k in ("runner_sha256", "wrapper_sha256", "helper_sha256", "kgate_sha256")), "installed tool sha256"),
        (isinstance(rec["coverage"], list) and bool(rec["coverage"]) and all(isinstance(c, str) and c for c in rec["coverage"]), "coverage"),
        (isinstance(rec["watches"], list) and all(valid_watch(p) for p in rec["watches"]), "watches"),
        (isinstance(env, dict) and all(isinstance(v, str) for k, v in env.items()), "env"),
    ]
    bad = [name for ok, name in checks if not ok]
    if bad:
        raise ValueError("binding field(s) invalid: " + ", ".join(bad))
    return rec, sha256_bytes(data)


def git(wt, *args):
    """(exit code, stdout) of git run in wt. A missing git reads as a failure."""
    try:
        done = subprocess.run(["git", *args], cwd=wt, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except OSError:
        return 127, ""
    return done.returncode, done.stdout.strip()


def git_head(wt):
    code, out = git(wt, "rev-parse", "HEAD")
    return out if code == 0 else None


def watch_now(mod, wt, paths):
    """Host-side digests of the watched paths (relative to the worktree), taken with the runner's own digest."""
    full = [os.path.join(wt, p) for p in paths]
    got = mod.watch_digests(full)
    return {p: got[f] for p, f in zip(paths, full)}


# Recheck the bytes in the child after any lock wait. Execute only that buffer, without a PATH
# lookup, interpreter chosen by the script, second file read or cached bytecode.
PINNED_CLIENT = """
import hashlib, sys
digest, path = sys.argv[1:3]
with open(path, "rb") as f:
    source = f.read()
if hashlib.sha256(source).hexdigest() != digest:
    sys.exit("kgate digest mismatch")
sys.argv = sys.argv[2:]
exec(compile(source, path, "exec"), {"__name__": "__main__", "__file__": path})
"""


def run_kgate_obl(argv, sig, tr):
    """Correlate the client announcement with the local log by job and process id."""
    try:
        command = [sys.executable, "-I", "-c", PINNED_CLIENT, tr.kgate_sha, tr.path, *argv[1:]]
        child = subprocess.Popen(command, stdout=subprocess.PIPE)
    except OSError as e:
        print("proof_receipt: cannot start kgate: %s" % e, file=sys.stderr)
        return 127, None
    sig.child = child
    sig.forward()
    job = None
    for line in child.stdout:
        if job is None:
            match = re.match(rb"kgate: pod (kgate-[0-9]+-[0-9]+) on ", line)
            if match and match[1].endswith(b"-" + str(child.pid).encode()):
                job = match[1].decode()
                print(line.decode().strip(), flush=True)
    code = child.wait()
    return (128 - code if code < 0 else code), job


def worker_evidence(folder, job, command, inputs):
    """Read the same host records on fresh runs and cache hits. Never parse job metadata out of CMD output."""
    if not isinstance(job, str) or not JOB_ID.fullmatch(job):
        return None, "pod-unproven"
    try:
        with open(os.path.join(folder, "log.jsonl"), "rb") as f:
            rows = [json.loads(line) for line in f if job.encode() in line]
        row, = [r for r in rows if isinstance(r, dict) and r.get("id") == job]
        if (row.get("ran") is not True or row.get("cleanup") is not True or type(row.get("exit")) is not int
                or row.get("tree") != inputs["tree"] or row.get("head") != inputs["head"]
                or row.get("cwd") != os.getcwd() or row.get("cmd") != shlex.join(command)
                or not row.get("node") or row.get("output") != job + ".log"):
            return None, "job-mismatch"
        with open(os.path.join(folder, job + ".log"), "rb") as f:
            raw = f.read()
    except (OSError, ValueError):
        return None, "job-unreadable"
    tag = ("kgate[" + job + "]: ").encode()
    # kgate prints argv as JSON before the command, then a blank line and the peak meter.
    start = b"\n" + tag + b"running " + json.dumps(command).encode() + b"\n"
    end = b"\n" + tag + b"peak "
    if raw.count(start) != 1 or raw.count(end) != 1:
        return None, "job-framing"
    before, _, tail = raw.partition(start)
    body, _, trailer = tail.partition(end)
    if tag + b"hash ok " + inputs["tree"].encode() + b"\n" not in before or tag + b"end " not in trailer:
        return None, "job-incomplete"
    output, receipt = split_receipt(body)
    if output is None:
        return None, receipt
    return (row["node"], output, receipt, row["exit"]), None


def split_receipt(stdout):
    """(CMD's output bytes, receipt dict), or (None, reason). The runner writes CMD's bytes and one newline, then one receipt line.
    Exactly one receipt tag may appear, and it must start the last line; anything else fails closed."""
    if not stdout.endswith(b"\n") or stdout.count(RECEIPT_TAG) != 1:
        return None, "receipt-missing-or-repeated"
    cut = stdout.rfind(b"\n", 0, len(stdout) - 1) + 1
    line = stdout[cut:-1]
    if cut == 0 or not line.startswith(RECEIPT_TAG):
        return None, "receipt-not-last-line"
    try:
        rec = json.loads(line[len(RECEIPT_TAG):])
    except ValueError:
        return None, "receipt-not-json"
    if not isinstance(rec, dict):
        return None, "receipt-not-object"
    return stdout[:cut - 1], rec


def number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def check_receipt(rec, output, want):
    """The reasons the runner's receipt does not prove this run. Each claim is compared with what the host expects; none is trusted alone."""
    reasons = []

    def need(ok, reason):
        if not ok:
            reasons.append(reason)

    runner_reasons = rec.get("reasons")
    need(rec.get("ok") is True and runner_reasons == [], "runner-not-ok")
    if isinstance(runner_reasons, list) and all(isinstance(r, str) for r in runner_reasons):
        reasons.extend(runner_reasons)   # deadline, drain-timeout, idle-cpu reach the log line this way
    need(rec.get("nonce") == want["nonce"], "nonce-mismatch")
    need(rec.get("runner_sha256") in (None, want["runner_sha"]), "runner-sha-mismatch")
    need(rec.get("cmd") == want["cmd"] and type(rec.get("exit")) is int and rec["exit"] == 0, "cmd-not-passed")
    need(rec.get("skip_parser") == want["parser"] and type(rec.get("skips")) is int and rec["skips"] == 0 and rec.get("home_removed") is True, "skips-or-teardown")
    need(type(rec.get("output_bytes")) is int and rec["output_bytes"] == len(output) and rec.get("output_sha256") == sha256_bytes(output), "output-not-intact")
    env_json = json.dumps(want["env"], sort_keys=True).encode("utf-8")
    need(rec.get("env_names") == sorted(want["env"]) and rec.get("env_sha256") == sha256_bytes(env_json), "env-mismatch")
    before, after = rec.get("watched_before"), rec.get("watched_after")
    need(isinstance(before, dict) and before == after and before == want["watch"] and "unreadable" not in before.values(), "watched-changed")
    need(want["pod"] is not None and rec.get("hostname") == want["pod"], "pod-identity-mismatch")
    # This checks recording integrity only. The hostname above must match the actual job.
    cgroup = rec.get("cgroup")
    need(isinstance(cgroup, str) and bool(cgroup.strip()) and rec.get("cgroup_sha256") == sha256_bytes(cgroup.encode()), "cgroup-unexpected")
    # The guard fields. Off: no deadline and no idle guard, so deadline_s is null. On: a deadline in (0, 300].
    off = want["deadline_off"]
    need(rec.get("deadline_off") is off, "deadline-mismatch")
    ds = rec.get("deadline_s")
    need(ds is None if off else (number(ds) and 0 < ds <= 300), "deadline-s-invalid")
    need(number(rec.get("wall_s")) and rec["wall_s"] >= 0, "wall-s-invalid")
    need(rec.get("cpu_util") is None or (number(rec.get("cpu_util")) and rec["cpu_util"] >= 0), "cpu-util-invalid")
    return reasons


def obl_argv(argv, runner, parser, binding, nonce, deadline_off=False):
    """kgate's flags and its `--`, then the inline runner with the host's own flags, then CMD. Watches and environment come from the binding only."""
    k = argv.index("--")
    flags = [f for p in binding["watches"] for f in ("--watch", p)]
    flags += [f for name, value in sorted(binding["env"].items()) for f in ("--env", name + "=" + value)]
    guard = ["--deadline-off"] if deadline_off else []
    return argv[:k + 1] + ["python3", "-I", "-c", runner.decode("utf-8"), "--skip-parser", parser, "--nonce", nonce] + guard + flags + ["--"] + argv[k + 1:]


def failures_dir():
    return os.path.join(shared.receipts_dir(), "obl-failures")


def record_failure(name, rec):
    """Keep a failed run's receipt in its own folder. Reads never look there, so a failure is never reused. False when it cannot be written."""
    try:
        os.makedirs(failures_dir(), exist_ok=True)
        return write_json(os.path.join(failures_dir(), name + "-" + secrets.token_hex(8) + ".json"), rec)
    except OSError:
        return False


def run_obligation(argv, base, sig, finish, t0, lock_wait, lock_poll, refused):
    """A proof run. The host binding fixes every input; kgate runs the installed runner with CMD inside it. A pass is remembered only when
    every host check holds on return. Any other result leaves a failure receipt that is never reused, and exits nonzero."""
    if os.environ.get("SUITE_RECEIPT_DISABLE") == "1":
        return refused("an obligation proof run cannot be disabled (SUITE_RECEIPT_DISABLE)")
    if "SUITE_RECEIPT_KGATE_MODULE" in os.environ:
        return refused("an obligation proof run cannot override the installed kgate")
    parser = os.environ.get("SUITE_RECEIPT_SKIP_PARSER") or ""
    if parser not in OBL_PARSERS:
        return refused("parser-missing: SUITE_RECEIPT_SKIP_PARSER must name one of " + ", ".join(OBL_PARSERS) + "; nothing is defaulted")
    try:
        runner = (KERNEL / "proof_run.py").read_bytes()
        runner_sha = sha256_bytes(runner)
        wrapper_sha = shared.sha256_file(__file__)
        binding, bind_sha = load_binding(os.environ.get("SUITE_RECEIPT_OBL_INPUT") or "", runner_sha, wrapper_sha)
        mod = installed_module(KERNEL / "proof_run.py", runner)
        if any(not mod.ENV_NAME.fullmatch(k) or k in mod.ISOLATED_ENV for k in binding["env"]):
            return refused("invalid or isolated environment variable")
    except Exception as e:   # no binding, no proof: refuse rather than run uncached
        return refused("an obligation proof run needs the installed runner and a valid host binding in SUITE_RECEIPT_OBL_INPUT (%s)" % type(e).__name__)
    bkey = sha256_bytes(json.dumps({"binding": bind_sha, "argv": argv}, sort_keys=True).encode("utf-8"))
    if binding["suite"] != base["suite"] or binding["argv"] != argv:
        return refused("the suite or kgate command does not match the host binding", bkey)
    cmd = argv[argv.index("--") + 1:]
    workflow_suite = "tests/t3-workflows"
    if binding["suite"] == workflow_suite or (cmd[:1] == ["scripts/ci-suite"] and any(workflow_suite in a or a.startswith("--change-shard") for a in cmd)):
        if parser != "unittest-counted" or binding["suite"] != workflow_suite or binding["env"] or argv not in WORKFLOW_ARGVS:
            return refused("the workflow suite runs only as one of these exact commands, with the unittest-counted parser and no extra environment: "
                           + " | ".join(" ".join(a) for a in WORKFLOW_ARGVS), bkey)
    try:
        tr = pinned_tree(binding["kgate_sha256"])
    except Exception:
        return refused("the installed kgate is unavailable or does not match its binding", bkey)
    try:
        tree = tr.hash()
    except Exception as e:   # a tree that cannot be hashed cannot be bound: refuse
        return refused("an obligation proof run needs a hashable tree (%s)" % type(e).__name__, bkey)
    base.update(tree=tree, rel_cwd=tr.rel_cwd, repo=tr.repo)
    head = git_head(tr.wt)
    if head != binding["head"] or git(tr.wt, "merge-base", "--is-ancestor", binding["base"], head)[0] != 0:
        return refused("HEAD is not the bound head, or the bound base is not its ancestor", bkey)
    watch_host = watch_now(mod, tr.cwd, binding["watches"])
    if "unreadable" in watch_host.values():
        return refused("unreadable watched path", bkey)
    inputs = {"binding": bind_sha, "parser": parser, "cwd": tr.cwd, "argv": argv, "suite": base["suite"], "rel_cwd": tr.rel_cwd, "tree": tree, "head": head,
              "runner": runner_sha, "wrapper": wrapper_sha, "helper": helper_sha, "kgate": tr.kgate_sha, "profile": shared.profile_sha(argv[1:], tr.wt), "watch": watch_host}
    if os.environ.get(mod.DEADLINE_OFF_ENV) == "1":
        inputs["deadline_off"] = True   # only when on: the key of every run that was not off is unchanged
    key = sha256_bytes(json.dumps(inputs, sort_keys=True).encode("utf-8"))
    shared.prune()

    def done(code, outcome, reasons, receipt=None, runner=None, starts=0, **extra):
        """Log the run's row, then settle the result. A row that was not written fails the run; a pass this run just wrote is then forgotten."""
        measured = runner if isinstance(runner, dict) else {}
        wall, util = measured.get("wall_s"), measured.get("cpu_util")
        written = finish(code, outcome, key=key, reasons=reasons, lane="obl-proof", starts=starts, deadline_off=inputs.get("deadline_off") is True,
                         wall_s=wall if number(wall) else None, cpu_util=util if number(util) else None, **extra)
        result, unlink, note = shared.settle(dict(ok=code == 0, outcome=outcome, exit=code, reasons=reasons, suite=base["suite"], tree=tree, key=key),
                                             written, receipt is not None and outcome == "pass")
        if note:
            print(note, file=sys.stderr, flush=True)
        if unlink:
            try:
                os.unlink(receipt)
            except OSError:
                pass
        return result

    def evidence(job, nonce):
        if not isinstance(nonce, str) or not re.fullmatch(key + "-[0-9a-f]{32}", nonce):
            return None, None, ["nonce-invalid"]
        proof = obl_argv(argv, runner, parser, binding, nonce, inputs.get("deadline_off") is True)
        got, error = worker_evidence(tr.kg.state_dir(), job, proof[proof.index("--") + 1:], inputs)
        if error:
            return None, None, [error]
        node, output, receipt, recorded_exit = got
        reasons = check_receipt(receipt, output, {"nonce": nonce, "runner_sha": runner_sha, "parser": parser,
                                "cmd": argv[argv.index("--") + 1:], "env": binding["env"], "watch": watch_host, "pod": job,
                                "deadline_off": inputs.get("deadline_off") is True})
        if recorded_exit != 0:
            reasons.append("job-failed")
        if parser in ("unittest", "unittest-counted"):  # Check the original output on both fresh executions and cache hits.
            recount = mod.count_skips(parser, output.decode("utf-8", errors="replace"), "")
            if recount is None:
                reasons.append("host-recount-unparsable")
            elif recount != 0:
                reasons.append("host-recount-skips-%d" % recount)
        return {"inputs": inputs, "pod": job, "node": node, "receipt": receipt}, output, reasons

    def changed():
        try:
            return (tr.hash() != tree or git_head(tr.wt) != head or watch_now(mod, tr.cwd, binding["watches"]) != watch_host
                    or shared.sha256_file(os.environ["SUITE_RECEIPT_OBL_INPUT"]) != bind_sha
                    or shared.sha256_file(__file__) != wrapper_sha or shared.sha256_file(KERNEL / "proof_run.py") != runner_sha
                    or shared.sha256_file(HELPER) != helper_sha
                    or shared.sha256_file(tr.path) != tr.kgate_sha
                    or shared.profile_sha(argv[1:], tr.wt) != inputs["profile"])
        except Exception:
            return True

    def hit(outcome):
        # Local consistency only. The nonce correlates records, but a writer with access to
        # both files can replace them together. Authority comes from the independent host.
        rec = shared.read_receipt(key, tree)
        obl = rec.get("obl") if rec else None
        if not isinstance(obl, dict) or rec.get("ok") is not True or obl.get("inputs") != inputs:
            return None
        cached = obl.get("receipt")
        if not isinstance(cached, dict):
            return None
        verified, _, errors = evidence(obl.get("pod"), cached.get("nonce"))
        if errors or verified != obl or changed():
            return None
        print("proof_receipt: HIT %s: tree %s passed %s in %ss; kgate not run" % (base["suite"], tree[:12], rec.get("utc"), rec.get("seconds")), flush=True)
        return done(0, outcome, [])

    found = hit("hit")
    if found is not None:
        return found
    try:
        _lock_fd, waited, expired = shared.take_lock(key, sig, lock_wait, lock_poll)
    except shared.Stopped:
        return done(128 + sig.signum, "interrupted", ["stopped while waiting for the lock"])
    found = hit("hit-after-wait" if waited else "hit")
    if found is not None:
        return found

    if expired or changed():
        return refused("lock expired or proof inputs changed before launch", key)
    nonce = key + "-" + secrets.token_hex(16)
    if inputs.get("deadline_off") is True:
        print("suite-receipt: deadline and idle guards OFF (SUITE_RECEIPT_DEADLINE_OFF)", file=sys.stderr, flush=True)
    code, job = run_kgate_obl(obl_argv(argv, runner, parser, binding, nonce, inputs.get("deadline_off") is True), sig, tr)
    verified, output, reasons = evidence(job, nonce)
    if sig.signum is not None:
        reasons.append("signal-%d" % sig.signum)
    if code != 0:
        reasons.append("kgate-exit-%d" % code)
    if changed():
        reasons.append("tree-or-input-changed")

    if not reasons:
        rec = {"key": key, "utc": shared.utc(), "ok": True, "suite": base["suite"], "tree": tree, "rel_cwd": tr.rel_cwd, "argv": argv,
               "seconds": round(time.monotonic() - t0, 3),
               "obl": verified}
        try:
            saved = write_json(shared.receipt_file(key), rec)
        except OSError:
            saved = False
        if not saved:
            reasons.append("persistence-failed")
    if reasons:
        stopped = sig.signum is not None
        exit_code = 128 + sig.signum if stopped else (code or 1)
        failure = {"ok": False, "key": key, "utc": shared.utc(), "suite": base["suite"], "tree": tree, "argv": argv, "reasons": reasons,
                   "kgate_exit": code, "inputs": inputs, "pod": job, "obl": verified}
        if not record_failure(key, failure):
            return refused("cannot save failed run: " + ", ".join(reasons), key, outcome="execution-failure")
        return done(exit_code, "interrupted" if stopped else "fail", reasons, runner=(verified or {}).get("receipt"), starts=1, lock_wait_expired=expired)
    return done(0, "pass", [], receipt=shared.receipt_file(key), runner=verified["receipt"], starts=1, lock_wait_expired=expired)


def main(args, digest, refused, base):
    """The checked launcher owns refusal reporting even when neither file can be loaded."""
    global shared, helper_sha
    helper_sha = digest
    try:
        shared = pinned_module(HELPER, helper_sha)
    except OSError:
        return refused("receipt helper unreadable", outcome="execution-failure")
    except ValueError:
        return refused("receipt helper changed")

    t0 = time.monotonic()
    suite, run, argv = shared.parse_run(args)
    if suite is None:
        return refused(run, outcome="bad-input")
    base.update(suite=suite, run=run or os.environ.get("SUITE_RECEIPT_RUN") or None)
    if not shared.in_git_repo():
        return refused("not inside a git repo")
    try:
        lock_wait = float(os.environ.get("SUITE_RECEIPT_LOCK_WAIT") or 1800)
        lock_poll = float(os.environ.get("SUITE_RECEIPT_LOCK_POLL") or 0.5)
        if lock_wait < 0 or lock_poll <= 0:
            raise ValueError
    except ValueError:
        return refused("invalid receipt lock wait or poll interval", outcome="bad-input")
    sig = shared.Signals()

    def finish(code, outcome, **extra):
        """The run's row. True when it was written; the caller decides what that means for the run."""
        seconds = round(time.monotonic() - t0, 3)
        fields = dict(seconds=seconds, **base, **extra)
        if fields.get("wall_s") is None:
            fields["wall_s"] = seconds
        return shared.write_line(shared.log_path(), shared.row("run", outcome, code, fields))

    return run_obligation(argv, base, sig, finish, t0, lock_wait, lock_poll, refused)
