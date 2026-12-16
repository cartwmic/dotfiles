"""The gh wrapper's PR role gate: the decision half (AGENT-312 PR 2a).

scripts/gh-wrapper loads this file by its installed path (~/.local/share/gh-wrapper/lib/role_gate.py), with spec_from_file_location, only for a call it
has classed as protected (pr create, pr merge, and their gh api forms) or unresolved, and only on the installed personal Linux wrapper with policy on.
Nothing imports it by name, nothing puts it in sys.modules, and nothing is cached: each gh call loads it afresh. Stdlib only.

decide(kind, facts, home) returns (verdict, role, reason, stage):
  verdict  allow | refuse_a | refuse_b | refuse_c | fault
  role     allow | error | bound | fault: seat_bind.role's answer, or fault when it gave none
  reason   one word for the log (identity, pr_open, unresolved, or a pr-open check reason)
  stage    None, or "lookup" when the role could not be read; the wrapper then applies its fault rule

Decision table (the same in docs/gh-wrapper.md and seats/CONTRACT.md):
  role allow (another seat, no thread, a confirmed miss)     -> allow, identity
  role error (malformed thread, ledger unreadable)           -> refuse_b, identity
  role bound, pr_create, every pr-open check passes          -> allow, pr_open
  role bound, pr_create, a pr-open check fails               -> refuse_a, that check's reason
  role bound, pr_merge, api_rest_create/merge, api_graphql   -> refuse_a, identity
  role bound, unresolved                                     -> refuse_c, unresolved
  role cannot be read                                        -> fault, lookup
"""
import os
import re
import importlib.util
import subprocess

PR_OPEN_SHELLS = ("/usr/bin/sh", "/bin/sh", "/usr/bin/dash", "/bin/dash", "/usr/bin/bash", "/bin/bash")


def load_seat_bind(home):
    """seats/seat_bind.py from its installed path, loaded by spec (not imported, not put in sys.modules). ImportError when it is not there."""
    path = os.path.join(home, ".local", "share", "agent-harness", "seats", "seat_bind.py")
    if os.path.realpath(path) != path:
        raise ImportError("seat_bind.py is not at its installed path")
    spec = importlib.util.spec_from_file_location("gh_seat_bind", path)
    if spec is None or spec.loader is None:
        raise ImportError("no loader for seat_bind.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def lookup_role(home):
    """'allow', 'error' or 'bound' from seat_bind.role, called once with the environment pinned to this home: XDG_STATE_HOME and
    COORDINATOR_STATE_DIR are set in a copy, never in os.environ. None when it gives no such answer or raises."""
    try:
        seat_bind = load_seat_bind(home)
        env = dict(os.environ)
        env["XDG_STATE_HOME"] = os.path.join(home, ".local", "state")
        env["COORDINATOR_STATE_DIR"] = os.path.join(home, ".local", "share", "coordinator")
        answer = seat_bind.role(env, "")
    except KeyboardInterrupt:
        raise
    except BaseException:
        return None
    return answer if answer in ("allow", "error", "bound") else None


def git_out(args):
    """stdout of a git command run in this directory (stripped), or None when it fails or takes more than 5 s."""
    try:
        done = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.decode("utf-8", "replace").strip()


def origin_repo(url):
    """OWNER/REPO from a remote URL, read as pr-open reads it (pr-open:111): strip .git and trailing slashes, last two fields split on / or :."""
    url = re.sub(r"/*$", "", re.sub(r"\.git$", "", url))
    parts = re.split(r"[/:]", url)
    return "%s/%s" % (parts[-2], parts[-1]) if len(parts) >= 2 else None


def proc_identity(pid):
    """(realpath of the executable, raw command line) of a process. OSError when /proc cannot say."""
    exe = os.path.realpath("/proc/%d/exe" % pid)
    with open("/proc/%d/cmdline" % pid, "rb") as f:
        return exe, f.read()


def parent_pid(pid):
    with open("/proc/%d/status" % pid) as f:
        for line in f:
            if line.startswith("PPid:"):
                return int(line.split()[1])
    raise ValueError("no PPid for %d" % pid)


def environ_names(pid=None):
    """Variable names in this process's environment (pid None) or in /proc/<pid>/environ."""
    if pid is None:
        return set(os.environ)
    with open("/proc/%d/environ" % pid, "rb") as f:
        raw = f.read()
    return {item.split(b"=", 1)[0].decode("utf-8", "replace") for item in raw.split(b"\0") if item}


def caller_check(home):
    """(True, "") when the shell that runs gh is the installed pr-open, with no shell function or startup variable, else (False, reason).

    The shell is the caller's parent. When that parent and its own parent have the same executable and the same command line, it is a `$(...)` fork of
    pr-open's shell, and the shell is the grandparent. Nothing deeper is looked at. A copy at another path, another file with the same name, and a helper
    child of pr-open are all refused. Raises OSError or ValueError when /proc cannot answer (the caller turns that into a refusal)."""
    shell = os.getppid()
    parent = parent_pid(shell)
    if parent > 1 and proc_identity(shell) == proc_identity(parent):
        shell = parent
    exe, cmd = proc_identity(shell)
    if exe not in PR_OPEN_SHELLS:
        return False, "ancestry"
    argv = cmd.split(b"\0")
    if len(argv) < 2 or not argv[1]:
        return False, "ancestry"
    script = os.path.join(os.readlink("/proc/%d/cwd" % shell), argv[1].decode("utf-8", "surrogateescape"))
    want = os.stat(os.path.join(home, ".local", "bin", "pr-open"))
    key = (want.st_dev, want.st_ino)
    if (os.stat(script).st_dev, os.stat(script).st_ino) != key:
        return False, "ancestry"
    fds = "/proc/%d/fd" % shell
    if not any((os.stat(os.path.join(fds, n)).st_dev, os.stat(os.path.join(fds, n)).st_ino) == key for n in os.listdir(fds)):
        return False, "ancestry"
    for name in environ_names() | environ_names(shell):
        if name.startswith("BASH_FUNC_") or name in ("BASH_ENV", "ENV"):
            return False, "shell_env"
    return True, ""


def pr_open_check(facts, home):
    """(True, "pr_open") when this is pr-open opening a PR from a feature branch of this directory's own origin, else (False, reason). Every check holds:
    exactly one --head, not empty and not main or master (an owner: prefix is dropped first); exactly one --repo that names cwd's origin; the head is not
    the origin/HEAD default; the caller is the installed pr-open's shell. Lookups run in cwd, which is why the repo must match cwd's origin."""
    heads, repos = facts["heads"], facts["repos"]
    if not heads:
        return False, "head_missing"
    if len(heads) > 1:
        return False, "head_multiple"
    branch = heads[0].split(":", 1)[-1]
    if not branch:
        return False, "head_empty"
    if branch in ("main", "master"):
        return False, "head_default"
    if len(repos) != 1:
        return False, "head_repo"
    url = git_out(["git", "remote", "get-url", "origin"])
    origin = origin_repo(url) if url else None
    if origin is None or origin.lower() != repos[0].lower():
        return False, "head_repo"
    ref = git_out(["git", "symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD"])
    if not ref:
        return False, "head_lookup"
    default = ref.split("/", 1)[1] if "/" in ref else ref
    if branch == default:
        return False, "head_default"
    try:
        ok, reason = caller_check(home)
    except (OSError, ValueError):
        return False, "ancestry"
    return (True, "pr_open") if ok else (False, reason)


def decide(kind, facts, home):
    """(verdict, role, reason, stage) for a protected or unresolved call; see the table at the top of this file. `facts` are the heads and repos of a
    pr_create (the wrapper's own parse) and None for the other kinds. Does not catch an error of its own check: the wrapper treats one as a fault."""
    role = lookup_role(home)
    if role is None:
        return "fault", "fault", "fault", "lookup"
    if role == "allow":
        return "allow", "allow", "identity", None
    if role == "error":
        return "refuse_b", "error", "identity", None
    if kind == "unresolved":
        return "refuse_c", "bound", "unresolved", None
    if kind == "pr_create":
        ok, reason = pr_open_check(facts, home)
        return ("allow" if ok else "refuse_a"), "bound", reason, None
    return "refuse_a", "bound", "identity", None
