"""Which CI suites run their python3 calls through the pyfork shim, and which run real python3.

scripts/ci-linux.sh builds the shim (scripts/ci-pyfork-client.c) and starts the fork server (scripts/ci-pyfork-server.py) when pyfork is on.
The shim's folder is CI_PY_FORK_BIN's folder. A suite's child (scripts/ci-par-suites.py, scripts/ci-par-fork.py) then has that folder first
on PATH and its sys.executable is the shim, so its python3 calls are served by the server.

A folder listed in scripts/ci-pyfork-real.txt runs real python3 instead, with its shim variables and folder removed from its environment.
The server is the parent of every worker it forks, so a test that walks the process tree, a process group, or the CPU its children used cannot
see what a served call started. The list says why each folder is on it. The runners themselves (ci-par.py and the two forkers) are started
as real python3, so a listed folder's process chain is the same as it is with pyfork off.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LIST = os.path.join(HERE, "ci-pyfork-real.txt")
SHIM_VARIABLES = ("CI_PY_FORK_SOCK", "CI_PY_FORK_BIN", "CI_PY_FORK_REAL_PYTHON")


def real_suites(path=LIST):
    """{folder: reason} for the folders in the list. A line is a folder, then `#` and why the folder runs real python3."""
    listed = {}
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            name, _, reason = raw.partition("#")
            name = name.strip()
            if name:
                listed[os.path.normpath(name)] = reason.strip()
    return listed


def plan(folder, environ, path=LIST):
    """What a child of FOLDER runs, decided from ENVIRON only (nothing is changed here).

    Returns a dict: mode ("off" with no shim, "real" for a listed folder, "pyfork" otherwise), path (the PATH to set, or None to keep it),
    pop (variables to remove), and executable (sys.executable to set, or None to keep it).
    """
    shim = environ.get("CI_PY_FORK_BIN", "")
    if not shim or not os.access(shim, os.X_OK):
        return {"mode": "off", "path": None, "pop": (), "executable": None}
    shim_dir = os.path.dirname(shim)
    if os.path.normpath(folder) in real_suites(path):
        kept = [p for p in environ.get("PATH", "").split(os.pathsep) if p and os.path.normpath(p) != os.path.normpath(shim_dir)]
        return {"mode": "real", "path": os.pathsep.join(kept), "pop": SHIM_VARIABLES, "executable": None}
    path_value = os.pathsep.join([shim_dir, environ.get("PATH", "")])
    return {"mode": "pyfork", "path": path_value, "pop": (), "executable": shim}


def child(folder, environ):
    """For a process the pool starts itself (not a suite child): (executable, environment) to start it with. The shim when pyfork applies
    to FOLDER, else sys.executable and a copy of ENVIRON. Nothing is changed here."""
    decided = plan(folder, environ)
    env = dict(environ)
    if decided["path"] is not None:
        env["PATH"] = decided["path"]
    for name in decided["pop"]:
        env.pop(name, None)
    return decided["executable"] or sys.executable, env


def enter(folder, environ=None):
    """In a suite's child, before its test modules are imported: apply plan() to the process. Returns the mode."""
    environ = os.environ if environ is None else environ
    decided = plan(folder, environ)
    if decided["path"] is not None:
        environ["PATH"] = decided["path"]
    for name in decided["pop"]:
        environ.pop(name, None)
    if decided["executable"] is not None:
        sys.executable = decided["executable"]
    return decided["mode"]
