"""The source tree the tests in this folder run chezmoi on, with no network.

chezmoi downloads every archive in .chezmoiexternal.toml whenever it reads the source (`managed`, `cat`, `apply`, `status`, ... for any
target; only `execute-template` and `data` do not). No flag turns that off: `--exclude=externals` and `--refresh-externals=never` still
download on an empty cache. A GitHub 503 on one of those archives once failed the whole profile-coverage step (the CI run of dotfiles#907).
These tests check what the source declares, not what an upstream archive holds, so they read a copy of the source in which each archive
URL points at a small archive generated here (`file://`), shaped by that external's own `include` pattern. Everything else in the copy is
the real file, so the real chezmoi still reads the real externals table, and templates that read `.chezmoiexternal.toml` (the seat files)
still can.

`chezmoi_env()` also points HTTPS_PROXY at a closed port, so a test that reaches the network anyway fails on every run, with the address
in the message, instead of once in a while when GitHub is slow.

It also puts a stub `op` first on PATH that refuses, so a template or run script that calls the 1Password CLI during a test cannot reach the real one
(or a shim for it) on the machine that runs the tests.
"""
import atexit
import contextlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
EXTERNALS = ".chezmoiexternal.toml"
# A `url = "....tar.gz"` line and the first `include = ["..."]` after it in the same table.
ARCHIVE = re.compile(r'url = "(https://[^"\n]+\.tar\.gz)"\n(?:(?!\n\[)[^\n]*\n)*?\s*include = \["([^"\n]+)"\]')
_source = None


def _link_or_copy(src, dst):
    try:
        os.link(src, dst)
    except OSError:  # another filesystem
        shutil.copy2(src, dst)


def _stand_in_archive(include):
    """A .tar.gz with one file that `include` (for example `*/skills/review-map/**`) matches, under one top folder like a GitHub archive."""
    if not (include.startswith("*/") and include.endswith("/**")):
        raise AssertionError("tests/support/source_tree.py cannot build an archive for include %r: teach _stand_in_archive its shape" % include)
    # SKILL.md is the name tests/profiles/test_formal_verification.py looks for in the statechart external: change both together.
    member = "top/" + include[2:-2] + "/SKILL.md"
    data = b"stand-in for the pinned archive; see tests/support/source_tree.py\n"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(member)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def source():
    """The path of the copy, made once per process and removed when the process ends."""
    global _source
    if _source is None:
        root = Path(tempfile.mkdtemp(prefix="dotfiles-source-"))
        atexit.register(shutil.rmtree, root, ignore_errors=True)
        copy = root / "source"
        shutil.copytree(REPO, copy, symlinks=True, ignore=shutil.ignore_patterns(".git"), copy_function=_link_or_copy)
        text = (REPO / EXTERNALS).read_text()
        for n, (url, include) in enumerate(ARCHIVE.findall(text)):
            stand_in = root / ("archive-%d.tar.gz" % n)
            stand_in.write_bytes(_stand_in_archive(include))
            text = text.replace(url, stand_in.as_uri())
        if re.search(r'url\s*=\s*"https?://', text):
            raise AssertionError("%s still has an https URL after the stand-ins: a test would download it" % EXTERNALS)
        (copy / EXTERNALS).unlink()  # a hard link to the repo's file, so write a new one
        (copy / EXTERNALS).write_text(text)
        _source = copy
    return _source


TEMPLATES = ".chezmoitemplates"
# A literal template name: `template "x"` or `includeTemplate "x"`. The `template` action takes only a literal; includeTemplate can take any
# expression, and a template can read the folder as files ("...chezmoitemplates..." in a string): for either, `template_subset` gives up.
_REF = re.compile(r'\b(?:template|includeTemplate)\s+"([^"]+)"')
_DEFINE = re.compile(r'\bdefine\s+"([^"]+)"')
_UNTRACEABLE = re.compile(r'\bincludeTemplate\s+[^"\s]|"[^"\n]*chezmoitemplates')
_subsets = {}


def templates_needed(source, text):
    """The files under SOURCE/.chezmoitemplates that rendering TEXT can reach (relative names), or None when that cannot be read off the text:
    an includeTemplate whose name is not a literal, a template that reads the folder by path, or a name found nowhere."""
    source = Path(source)
    texts = [text]  # execute-template renders only TEXT: unlike managed or apply, it does not run .chezmoiignore or the other special files
    defined = set(_DEFINE.findall(text))
    need, seen = set(), set()
    while texts:
        t = texts.pop()
        if _UNTRACEABLE.search(t):
            return None
        for name in _REF.findall(t):
            if name in seen or name in defined:
                continue
            seen.add(name)
            shared, own = source / TEMPLATES / name, source / name  # includeTemplate looks in .chezmoitemplates first, then the source dir
            if shared.is_file():
                need.add(name)
            elif not own.is_file():
                return None
            t2 = (shared if shared.is_file() else own).read_text()
            defined.update(_DEFINE.findall(t2))
            texts.append(t2)
    return frozenset(need)


def template_subset(source, text):
    """A source dir for one `chezmoi execute-template` of TEXT on SOURCE that prints the same bytes for less cpu, or SOURCE itself.

    chezmoi parses every file in .chezmoitemplates on every call, whether the template uses it or not, and that is most of a call's cost:
    on the dev host, with GOMAXPROCS=1, about 60 of 90-110 ms, growing with the number of files (one: 39 ms, 28: 116, without GOMAXPROCS).
    The subset is SOURCE with its .chezmoitemplates holding only the files TEXT can reach (`templates_needed`): every other top-level entry
    of SOURCE is a link to it, and each kept template a link to its file, so nothing can differ from the real file (`subset_drift` checks).
    Made once per process for each SOURCE and set of templates. When the set cannot be read off TEXT, SOURCE is returned unchanged.
    tests/support/test_source_tree.py renders every template in the repo both ways and fails on any difference."""
    source = Path(source)
    need = templates_needed(source, text)
    if need is None:
        return source
    key = (str(source), need)
    if key not in _subsets:
        root = Path(tempfile.mkdtemp(prefix="dotfiles-subset-"))
        atexit.register(shutil.rmtree, root, ignore_errors=True)
        for entry in source.iterdir():
            if entry.name != TEMPLATES:
                (root / entry.name).symlink_to(entry)
        (root / TEMPLATES).mkdir()  # real folders down to each file: chezmoi does not read templates under a linked folder
        for name in need:
            (root / TEMPLATES / name).parent.mkdir(parents=True, exist_ok=True)
            (root / TEMPLATES / name).symlink_to(source / TEMPLATES / name)
        _subsets[key] = root
    return _subsets[key]


def subset_drift(source, tree):
    """Entries of a template_subset TREE that are not links to the same path in SOURCE: [] when the tree is sound."""
    bad = []
    for p in sorted(Path(tree).rglob("*")):
        rel = p.relative_to(tree)
        if p.is_symlink():
            if Path(os.readlink(p)) != Path(source) / rel:
                bad.append(str(rel))
        elif not p.is_dir() or rel.parts[0] != TEMPLATES:
            bad.append(str(rel))
    return bad


# Special files chezmoi runs as templates whenever it reads the source state (managed, cat, ...; not execute-template).
SPECIAL = (".chezmoiignore", ".chezmoiremove", EXTERNALS)
_PREFIXES = ("create_", "modify_", "remove_", "run_", "symlink_", "encrypted_", "private_", "readonly_", "empty_", "executable_", "exact_", "external_")
_targets = None


def _target_name(name):
    """The target name of one source path component (chezmoi's attribute prefixes and suffixes off; dot_ is a dot; literal_ ends it)."""
    if name.endswith(".literal"):
        return name[:-len(".literal")]
    if name.endswith(".tmpl"):
        name = name[:-len(".tmpl")]
    changed = True
    while changed:
        changed = False
        if name.startswith("literal_"):
            return name[len("literal_"):]
        for p in _PREFIXES:
            if name.startswith(p):
                name, changed = name[len(p):], True
        if name.startswith("dot_"):
            return "." + name[len("dot_"):]
    return name


def target_sources():
    """{target path relative to the destination: source file} for every file in the copy (`source()`), made once per process."""
    global _targets
    if _targets is None:
        _targets = {}
        src = source()
        for root, dirs, files in os.walk(src):
            rel = Path(root).relative_to(src)
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for f in files:
                if f.startswith("."):
                    continue
                target = Path(*[_target_name(c) for c in rel.parts], _target_name(f))
                _targets.setdefault(str(target), []).append(Path(root) / f)
    return _targets


def state_templates_needed(targets=()):
    """The shared templates a source-state read of the copy (managed, or cat of TARGETS) can run: what the special files reach, plus what
    each target's own template reaches. None when that cannot be told (a target that is no single source file, or a name not literal)."""
    src = source()
    texts = [(src / f).read_text() for f in SPECIAL if (src / f).is_file()]
    for t in targets:
        files = target_sources().get(t)
        if not files or len(files) != 1:
            return None
        if files[0].name.endswith(".tmpl"):
            texts.append(files[0].read_text())
    need = set()
    for t in texts:
        n = templates_needed(src, t)
        if n is None:
            return None
        need |= n
    return frozenset(need)


_parked = {}


@contextlib.contextmanager
def trimmed_templates(need):
    """For the length of the block, the copy's .chezmoitemplates holds only NEED (hard links to the same files, so the same bytes); the full
    folder is parked beside the copy and put back after, even on an error. The copy is this process's own (`source()`), and a test process
    runs its chezmoi calls one at a time, so nothing else reads it meanwhile."""
    src = source()
    full, park = src / TEMPLATES, src.parent / "templates-full"
    if need not in _parked:
        d = src.parent / ("templates-%d" % len(_parked))
        d.mkdir()
        for name in need:
            (d / name).parent.mkdir(parents=True, exist_ok=True)
            _link_or_copy(full / name, d / name)
        _parked[need] = d
    trimmed = _parked[need]
    os.rename(full, park)
    try:
        os.rename(trimmed, full)
        try:
            yield
        finally:
            os.rename(full, trimmed)
    finally:
        os.rename(park, full)


_no_op = None


def no_op_dir():
    """A folder holding an `op` that refuses; made once per process and removed when it ends."""
    global _no_op
    if _no_op is None:
        _no_op = Path(tempfile.mkdtemp(prefix="no-op-"))
        atexit.register(shutil.rmtree, _no_op, ignore_errors=True)
        stub = _no_op / "op"
        stub.write_text("#!/bin/sh\necho 'op: refused: a test must not reach 1Password' >&2\nexit 1\n")
        stub.chmod(0o755)
    return _no_op


def chezmoi_env(home, **extra):
    """The environment for a chezmoi subprocess: HOME set, no proxy exemptions, a proxy that refuses every connection, and an `op` that refuses."""
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("NO_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")}
    env.update(HOME=str(home), HTTPS_PROXY="http://127.0.0.1:1", HTTP_PROXY="http://127.0.0.1:1", **extra)
    env["PATH"] = "%s%s%s" % (no_op_dir(), os.pathsep, env.get("PATH", ""))
    return env


class ScratchChezmoi:
    """chezmoi that reads nothing of this machine: the copy of the source, a config of its own that names only the profile (so no
    `hooks.read-source-state` and none of the machine's data), an empty destination, and `chezmoi_env()` with HOME set to it.
    A test run on a machine this repo manages therefore sees what a bare CI runner sees.

    No template can reach 1Password from here: `chezmoi_env()` puts an `op` that refuses first on PATH (`no_op_dir()`), and
    the `op` shim in .chezmoitemplates runs the first `op` on PATH that is not itself. (Under `personal` no template calls `op` at
    all; the one that does, dot_pi/private_agent/private_models.json.tmpl, renders only under the work profile. This holds for any
    profile a test names.)"""

    def __init__(self, profile="personal"):
        self.root = Path(tempfile.mkdtemp(prefix="dotfiles-chezmoi-"))
        atexit.register(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = self.root / "chezmoi.yaml"
        self.config.write_text("data:\n  profile: %s\n" % profile)

    def run(self, *args, **options):
        """chezmoi ARGS as subprocess.run runs it: stdin closed, stdout and stderr captured, 180 seconds, OPTIONS (text=True, ...) added."""
        options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "timeout": 180, **options}
        return subprocess.run(["chezmoi", "--source", str(source()), "--config", str(self.config), "--config-format", "yaml", "--destination", str(self.home),
                               *[str(a) for a in args]], env=chezmoi_env(self.home), **options)


def main(argv):
    """For a test that is not Python: `python3 tests/support/source_tree.py CHEZMOI-ARGS...` runs chezmoi with `{source}` in the arguments replaced
    by the copy, in `chezmoi_env()` with a throwaway HOME (so an empty cache), and passes its output and exit code through."""
    with tempfile.TemporaryDirectory(prefix="dotfiles-home-") as home:
        args = [a.replace("{source}", str(source())) for a in argv]
        return subprocess.run(["chezmoi", *args], env=chezmoi_env(home)).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
