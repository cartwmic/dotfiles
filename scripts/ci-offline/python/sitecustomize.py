"""Turn Git background maintenance off whenever a Python test runs in this repo.

Loaded by Python at start-up when this folder is on PYTHONPATH (set by kgate and
personal ~/.zshenv). Imports only `os` and `sys` at start-up and does nothing until
`unittest` or `pytest` is imported, so non-test Python scripts and ordinary Git
commands stay untouched.

When `unittest` or `pytest` loads, walks up from the working directory (and
sys.argv[0]) for `scripts/ci-offline/git-bin/git`. If found, records the real
`git` path in `CI_OFFLINE_REAL_GIT` and prepends `scripts/ci-offline/git-bin` to
PATH (wrapping only `git`, never `chezmoi`).
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_TARGETS = ("unittest", "pytest")


def _chain_later_sitecustomize():
    """Run any sitecustomize.py that appears later on sys.path (never earlier, avoiding loops)."""
    seen_here = False
    for entry in sys.path:
        base = os.path.abspath(entry or os.curdir)
        if base == _HERE:
            seen_here = True
            continue
        if not seen_here:
            continue
        candidate = os.path.join(base, "sitecustomize.py")
        if os.path.isfile(candidate):
            import importlib.util
            spec = importlib.util.spec_from_file_location("_ci_offline_chained_sitecustomize", candidate)
            if spec and spec.loader:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            return


def _find_git_bin():
    """Find `scripts/ci-offline/git-bin` above cwd, sys.argv[0], or CI_OFFLINE_ROOT."""
    starts = []
    try:
        starts.append(os.getcwd())
    except OSError:
        pass
    if sys.argv and sys.argv[0] and sys.argv[0] not in ("-c", "-m", "-"):
        starts.append(os.path.dirname(os.path.abspath(sys.argv[0])))
    env_root = os.environ.get("CI_OFFLINE_ROOT")
    if env_root:
        starts.append(env_root)
    checked = set()
    for start in starts:
        cur = os.path.abspath(start)
        while cur not in checked:
            checked.add(cur)
            git_bin = os.path.join(cur, "scripts", "ci-offline", "git-bin")
            if os.path.isfile(os.path.join(git_bin, "git")) and os.access(os.path.join(git_bin, "git"), os.X_OK):
                return git_bin
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    return None


def _is_offline_dir(entry):
    norm = entry.rstrip(os.sep)
    return norm.endswith("scripts/ci-offline") or norm.endswith("scripts/ci-offline/git-bin")


def _find_real_git(parts):
    for d in parts:
        if _is_offline_dir(d):
            continue
        candidate = os.path.join(d, "git")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _activate():
    sys.meta_path[:] = [f for f in sys.meta_path if not isinstance(f, _TestWatcher)]
    git_bin = _find_git_bin()
    if not git_bin:
        return
    parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    if any(_is_offline_dir(p) for p in parts):
        return
    if not os.environ.get("CI_OFFLINE_REAL_GIT"):
        found = _find_real_git(parts)
        if found:
            os.environ["CI_OFFLINE_REAL_GIT"] = found
    os.environ["PATH"] = git_bin + (os.pathsep + os.environ["PATH"] if os.environ.get("PATH") else "")


class _TestWatcher(object):
    """Meta-path finder that activates once `unittest` or `pytest` is imported."""

    def find_spec(self, name, path=None, target=None):
        if name not in _TARGETS:
            return None
        spec = None
        for finder in list(sys.meta_path):
            if finder is self:
                continue
            find = getattr(finder, "find_spec", None)
            if find is None:
                continue
            spec = find(name, path, target)
            if spec is not None:
                break
        loader = getattr(spec, "loader", None)
        if loader is None or not hasattr(loader, "exec_module"):
            return None
        real_exec = loader.exec_module

        def exec_module(module):
            real_exec(module)
            _activate()

        loader.exec_module = exec_module
        return spec


def _start():
    if any(t in sys.modules for t in _TARGETS):
        _activate()
        return
    sys.meta_path.insert(0, _TestWatcher())


_chain_later_sitecustomize()
_start()
