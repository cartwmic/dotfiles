"""A copy of a folder that holds git repositories, where the object files are hard links.

`git clone --local` links the objects of the repository it copies, because git never changes an object file in place: a commit writes a new
object (a new file), `gc` and `repack` write new files and remove old ones, and every object is mode 0444. So a test's copy of a fixture
repository (a template made once, copied for each test) can share the template's object files and still be its own repository. Everything
else (the working tree, `index`, `HEAD`, refs, `config`, hooks) is copied for real: a test writes files in place, and a hard link would write
through to the template. Where a link cannot be made (another filesystem), the file is copied.
"""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import old_suite  # noqa: E402

_EMPTY_GIT = None


def init_empty(dst):
    """Initialize an empty git repository at `dst` (creating it if needed). Under CI_OLD_SUITE=1 runs `git init -q` directly;
    otherwise caches one empty seed per process and copies it via `copytree`."""
    global _EMPTY_GIT
    dst = Path(dst)
    if old_suite.OLD:
        dst.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(dst)], check=True)
        return
    if _EMPTY_GIT is None or _EMPTY_GIT[0] != os.getpid() or not _EMPTY_GIT[1].exists():
        seed = Path(tempfile.mkdtemp(prefix="gitcopy-empty-"))
        atexit.register(shutil.rmtree, seed, True)
        subprocess.run(["git", "init", "-q", str(seed)], check=True)
        _EMPTY_GIT = (os.getpid(), seed)
    copytree(_EMPTY_GIT[1], dst, dirs_exist_ok=True)


def _in_git_objects(parts):
    """True when `parts` (the names from the copied folder's own name down to a file) go through an `objects` folder of a git folder (.git or *.git)."""
    return "objects" in parts and any(p == ".git" or p.endswith(".git") for p in parts[:parts.index("objects")])


def copytree(src, dst, **kw):
    """shutil.copytree(src, dst, symlinks=True, **kw), with the files under a git folder's objects/ hard-linked."""
    root, top = os.fspath(src), os.path.basename(os.path.normpath(os.fspath(src)))

    def copy(s, d, *, follow_symlinks=True):
        if not os.path.islink(s) and _in_git_objects([top, *os.path.relpath(s, root).split(os.sep)]):
            try:
                os.link(s, d)
                return d
            except OSError:   # another filesystem, or a limit on links
                pass
        return shutil.copy2(s, d, follow_symlinks=follow_symlinks)
    return shutil.copytree(src, dst, symlinks=True, copy_function=copy, **kw)
