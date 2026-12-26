"""A slice of the source tree for a chezmoi call that needs only a little of it.

chezmoi reads the source before every call. For `execute-template` the cost is mostly the .chezmoitemplates folder (about 30 files, 150 ms of CPU
a call); the rest of the 1,400 files adds little. A test that renders one template does not need the other templates, so it can render from a
slice: the special files at the root (.chezmoidata*, .chezmoiignore, .chezmoiremove, ...), the stand-in .chezmoiexternal.toml from source_tree.py (never
the real one, so a slice has the same no-download guard as the full copy), and only what the text being rendered can reach.

What the text can reach is found by reading it, the way a person would:
  - every quoted string (or backtick string) that names a file of .chezmoitemplates (`template "hub"`, `includeTemplate "hub" .`) or a
    file of the source (`include "dot_config/mise/config.toml"`, `include ".texts/op-shim-connect"`) is kept;
  - each kept .chezmoitemplates file, and each kept `.tmpl` file (`includeTemplate "dir/x.md.tmpl"` runs it), is read the same way (a template
    can call another).
A text that names the source folder itself (`.chezmoi.sourceDir`, `.chezmoi.sourceFile`, `.chezmoi.workingTree`) cannot be sliced by reading it:
`source_for` returns the full no-network copy for it. One form can: `joinPath <x>.chezmoi.sourceDir "some/folder"`, a fixed folder of the source
(fleet_seat globs the canonical skills this way); the slice keeps everything under that folder, as the full copy has it. A name that matches no file is left alone: the render fails the same way on both
(no such template). tests/support/test_source_slice.py renders each template the converted suites use from the
full copy and from its slice and requires the same output and exit code.

Not for whole-tree `managed`, a bare `apply` or `status`, or a container-mode `.chezmoiignore` test that globs `run_*`: those stay on
`source_tree.source()`. `keep=` adds source files by hand, and `apply_source(*keep)` builds a slice with `.chezmoiignore`'s templates and
`keep` for targeted `apply PATH`, `cat PATH`, or non-container `.chezmoiignore` checks.
"""
import atexit
import hashlib
import os
import re
import shutil
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_tree  # noqa: E402

REPO = source_tree.REPO
TEMPLATES = ".chezmoitemplates"
# A text that looks at the source tree itself. (`glob` and `stat` of an absolute path, such as one under the home folder, read the machine, not the
# source; reaching the source through them takes `.chezmoi.sourceDir`, which is named here.)
WALKS = re.compile(r"sourceDir|sourceFile|workingTree")
# A walk of one fixed folder of the source: `joinPath .chezmoi.sourceDir "dir"` (or `.ctx.chezmoi.sourceDir`, `$.chezmoi.sourceDir`).
FOLDER_WALK = re.compile(r'joinPath\s+[$\w.]*\bchezmoi\.sourceDir\s+"([^"\\\n]+)"')
QUOTED = re.compile(r'"((?:[^"\\\n]|\\.)*)"|`([^`]*)`')
_slices = {}
_root = None
_lock = threading.Lock()  # one build per set of files, and one slice folder name, when tests render from several threads


def _slice_root():
    global _root
    if _root is None:
        _root = Path(tempfile.mkdtemp(prefix="dotfiles-slice-"))
        atexit.register(shutil.rmtree, _root, ignore_errors=True)
    return _root


def _specials():
    """The root entries chezmoi itself reads, other than the externals file (the slice gets the stand-in) and the templates folder."""
    return [p.name for p in sorted(REPO.iterdir())
            if p.name.startswith(".chezmoi") and p.name not in (source_tree.EXTERNALS, TEMPLATES)]


def _tracked(rel):
    """True for a repo-relative path that is a file or a link (not a folder) and inside the repo."""
    if not rel or rel.startswith(("/", "../")) or "/../" in rel or rel.startswith(".git/") or rel == ".git":
        return False
    p = REPO / rel
    return p.is_symlink() or p.is_file()


_closures = {}


def closure(*texts):
    """The repo-relative files `texts` can reach, or None if a text walks the source tree (use the full copy). Worked out once per set of texts
    in a process (the repo does not change under a run, as the slices made from it assume); each call gets its own set."""
    key = tuple(texts)
    if key not in _closures:
        _closures[key] = _closure(texts)
    found = _closures[key]
    return None if found is None else set(found)


def _closure(texts):
    files = set()
    seen = set()
    queue = list(texts)
    while queue:
        text = queue.pop()
        for m in FOLDER_WALK.finditer(text):
            folder = _folder(m.group(1))
            if folder is None:
                return None
            files |= folder
        if WALKS.search(FOLDER_WALK.sub("", text)):
            return None
        for m in QUOTED.finditer(text):
            token = m.group(1) if m.group(1) is not None else m.group(2)
            for rel in (TEMPLATES + "/" + token, token):
                if rel not in seen and _tracked(rel):
                    seen.add(rel)
                    files.add(rel)
                    if rel.startswith(TEMPLATES + "/") or rel.endswith(".tmpl"):  # `includeTemplate` runs both kinds as templates
                        queue.append((REPO / rel).read_text(errors="replace"))
    return frozenset(files)


def _folder(rel):
    """Every file and link under the repo-relative folder `rel`, as the full copy holds them (no .git), or None for a name that is not a folder of the repo."""
    rel = rel.strip("/")
    if not rel or rel.startswith("../") or "/../" in rel or rel == ".." or rel.split("/")[0] == ".git" or not (REPO / rel).is_dir() or (REPO / rel).is_symlink():
        return None
    out = set()
    for dirpath, dirnames, filenames in os.walk(REPO / rel):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        base = Path(dirpath).relative_to(REPO)
        out |= {str(base / n) for n in filenames}
        out |= {str(base / d) for d in dirnames if (Path(dirpath) / d).is_symlink()}
    return out


def _link(rel, dst):
    src = REPO / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_symlink():
        os.symlink(os.readlink(src), dst)
    else:
        source_tree._link_or_copy(src, dst)


def _build(files):
    shared = source_tree.shared_root()
    if shared is not None:   # one slice per set of files for the whole run: the first process to need it builds it, the rest find it
        return source_tree.build_once(shared / ("slice-" + hashlib.sha256("\n".join(sorted(files)).encode()).hexdigest()[:16]), lambda part, final: _fill(part, files))
    out = _slice_root() / ("slice-%d" % len(_slices))
    out.mkdir()
    try:
        _fill(out, files)
    except BaseException:
        shutil.rmtree(out, ignore_errors=True)
        raise
    return out


def _fill(out, files):
    for name in _specials():
        src = REPO / name
        if src.is_dir():
            shutil.copytree(src, out / name, symlinks=True, copy_function=source_tree._link_or_copy)
        else:
            _link(name, out / name)
    (out / source_tree.EXTERNALS).write_text(source_tree.externals_file().read_text())
    placed = set(_specials()) | {source_tree.EXTERNALS}   # a text that includes the externals file reads the stand-in, never the real one
    for rel in sorted(files - placed):
        _link(rel, out / rel)
    source_tree.offline_skills(out, source_tree.externals_file().parent)


def source_for(*texts, keep=()):
    """The path of a source for chezmoi to render `texts` from (strings: the templates a call will execute): a slice, made once per process
    for each set of files, or the full no-network copy when a text walks the source tree. `keep` names more repo-relative files to put in."""
    files = closure(*texts)
    if files is None:
        return source_tree.source()
    files |= {str(k) for k in keep}
    key = frozenset(files)
    with _lock:
        if key not in _slices:
            _slices[key] = _build(files)
    return _slices[key]


_RUN_GLOB = re.compile(r'joinPath\s+[$\w.]*\bchezmoi\.sourceDir\s+"run_\*"')


def apply_source(*keep):
    """A minimal no-network source slice for targeted `chezmoi apply PATH` / `chezmoi cat PATH` or `.chezmoiignore` renders on `keep`:
    keeps root `.chezmoi*` specials, stand-in externals, `keep` (files or whole subdirectories), and every template/include reachable
    from `keep` and `.chezmoiignore`. Falls back to the full copy when CI_OLD_SUITE=1 or any kept template walks the source tree."""
    if os.environ.get("CI_OLD_SUITE") == "1":
        return source_tree.source()
    ignore_text = _RUN_GLOB.sub('""', (REPO / ".chezmoiignore").read_text(errors="replace"))
    texts = [ignore_text]
    expanded = []
    for rel in keep:
        p = REPO / rel
        if p.is_dir() and not p.is_symlink():
            for sub in sorted(_folder(rel) or ()):
                expanded.append(sub)
                if sub.endswith((".tmpl", "/" + source_tree.EXTERNALS)):
                    texts.append((REPO / sub).read_text(errors="replace"))
        else:
            expanded.append(str(rel))
            if p.is_file():
                texts.append(p.read_text(errors="replace"))
    return source_for(*texts, keep=expanded)
