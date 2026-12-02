"""Read-only chezmoi calls, memoised within one test process.

`run(cmd, home, **options)` runs the chezmoi argv `cmd` as subprocess.run does, or returns the result of an earlier call in this process
with the same input: the argv, stdin, environment and working directory, the bytes of the --config file, and a digest of the --source tree
(each file's path, size and mtime, taken once per process: the tests treat their source trees as read-only), and what the caller's
scratch home holds (`home`: its --destination and HOME; every path, link target and file's bytes in it, taken at each call). The one
input left out of the key is where that home is, and a result is reused only when neither its stdout nor its stderr names the home or the
config file it was made with. An output that depends on where those are has the path in it, so it is never reused; every other output
is the same bytes chezmoi would print again.

Only subcommands that write nothing are memoised (READS), and only results with exit code 0: a call that fails runs every time, on its
own. Anything else is passed straight to subprocess.run.

`execute(cmd, **options)` is the unmemoised half, for a caller with no scratch home to key on: an execute-template runs on
source_tree.template_subset, the source with only the shared templates its text reaches (see there). `run` goes through it too.
"""
import hashlib
import os
import subprocess

READS = {"execute-template", "cat", "managed", "data", "source-path", "target-path"}
_results = {}
_digests = {}
_named = set()
HOME = "\0HOME"


def _digest(source):
    if source not in _digests:
        h = hashlib.sha1()
        for root, dirs, files in os.walk(source, followlinks=True):
            dirs[:] = sorted(d for d in dirs if d != ".git")
            for f in sorted(files):
                p = os.path.join(root, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                h.update(("%s\0%d\0%d\n" % (os.path.relpath(p, source), st.st_size, st.st_mtime_ns)).encode())
        _digests[source] = h.hexdigest()
    return _digests[source]


def _home(home):
    """What the scratch home holds: each entry's relative path, and a file's bytes or a link's target."""
    h = hashlib.sha1()
    for root, dirs, files in os.walk(home):
        dirs.sort()
        for name in sorted(dirs + files):
            p = os.path.join(root, name)
            h.update(os.path.relpath(p, home).encode("utf-8", "surrogateescape") + b"\0")
            if os.path.islink(p):
                h.update(b"L" + os.readlink(p).encode("utf-8", "surrogateescape"))
            elif os.path.isfile(p):
                with open(p, "rb") as f:
                    h.update(b"F" + hashlib.sha1(f.read()).digest())
            h.update(b"\n")
    return h.hexdigest()


def _key(cmd, home, options):
    home = str(home)
    argv, config, prev = [], None, None
    for a in map(str, cmd):
        if prev == "--config":
            config = a
            with open(a, "rb") as f:
                argv.append(("config", hashlib.sha1(f.read()).hexdigest()))
        elif prev == "--source":
            argv.append(("source", a, _digest(a)))
        else:
            argv.append(a.replace(home, HOME))
        prev = a
    env = options.get("env")
    env = tuple(sorted((k, v.replace(home, HOME)) for k, v in (os.environ if env is None else env).items()))
    stdin = options.get("input")
    return (tuple(argv), env, _home(home), stdin, str(options.get("cwd")), options.get("stdin"), bool(options.get("text") or options.get("universal_newlines"))), config


def _names(out, paths):
    if out is None:
        return False
    if isinstance(out, bytes):
        out = out.decode("utf-8", "surrogateescape")
    return any(p and p in out for p in paths)


def _state_read(cmd, options):
    """managed or cat on the test process's own source copy: the call runs while the copy's .chezmoitemplates holds only the shared templates
    the special files and the cat targets reach (source_tree.trimmed_templates). A call that fails that way runs again on the whole folder,
    so a missing template can only cost time, never change a result. Any other source, or targets that cannot be traced, runs as given."""
    import source_tree
    check = options.pop("check", False)
    i = cmd.index("--source") + 1
    need = None
    if cmd[i] == str(source_tree.source()):
        targets = []
        if "cat" in cmd:
            dest = cmd[cmd.index("--destination") + 1] if "--destination" in cmd[:-1] else (options.get("env") or os.environ).get("HOME")
            for a in cmd[cmd.index("cat") + 1:]:
                if a.startswith("-"):
                    targets = None
                    break
                rel = os.path.relpath(a, dest) if dest and os.path.isabs(a) else None
                if rel is None or rel.startswith(".."):
                    targets = None
                    break
                targets.append(rel)
        need = None if targets is None else source_tree.state_templates_needed(targets)
    if need is None:
        r = subprocess.run(cmd, **options)
    else:
        with source_tree.trimmed_templates(need):
            r = subprocess.run(cmd, **options)
        shadow = os.environ.get("TEMPLATE_SUBSET_SHADOW")
        if shadow or r.returncode != 0:
            full = subprocess.run(cmd, **options)
            if shadow:
                same = (full.returncode, full.stdout, full.stderr) == (r.returncode, r.stdout, r.stderr)
                with open(shadow, "a") as f:
                    f.write("state " + ("rerun\n" if r.returncode != 0 and full.returncode == 0 else "same\n" if same else "DIFF %r\n" % ({"argv": cmd, "subset": (r.returncode, r.stdout, r.stderr), "full": (full.returncode, full.stdout, full.stderr)},)))
            r = full
    if check:
        r.check_returncode()
    return r


def execute(cmd, **options):
    """subprocess.run(CMD, **OPTIONS), except that a chezmoi execute-template call runs on source_tree.template_subset: its --source with
    only the shared templates the text can reach, not all of them, which is most of the cost of a call. A result that names the subset's
    path is thrown away and the call runs again on the source it was given, so no output tells the two apart. `check` is applied to the
    result that is returned. With TEMPLATE_SUBSET_SHADOW set to a file, every subset call is also run on the full source and a line is
    appended to that file: `rerun` when the subset's output named its path (so the full source's result is used anyway), `same`, or
    `DIFF` with both results when the exit code, stdout or stderr differ (a diagnostic; the full source's result is returned)."""
    cmd = [str(a) for a in cmd]
    if "--source" in cmd[:-1] and ("managed" in cmd or "cat" in cmd):
        return _state_read(cmd, options)
    if "execute-template" not in cmd or "--source" not in cmd[:-1]:
        return subprocess.run(cmd, **options)
    import source_tree
    check = options.pop("check", False)
    i = cmd.index("--source") + 1
    stdin = options.get("input")
    if isinstance(stdin, bytes):
        stdin = stdin.decode("utf-8", "surrogateescape")
    text = "\n".join([stdin or ""] + cmd[cmd.index("execute-template") + 1:])
    subset = cmd[i] if (cmd[i], text) in _named else str(source_tree.template_subset(cmd[i], text))
    if subset == cmd[i]:
        r = subprocess.run(cmd, **options)
    else:
        r = subprocess.run(cmd[:i] + [subset] + cmd[i + 1:], **options)
        r.args = cmd
        shadow = os.environ.get("TEMPLATE_SUBSET_SHADOW")
        names = _names(r.stdout, (subset,)) or _names(r.stderr, (subset,))
        if names:
            _named.add((cmd[i], text))  # it prints the source path: later calls with this text go straight to the full source
        if shadow or names:
            full = subprocess.run(cmd, **options)
            if shadow:
                same = (full.returncode, full.stdout, full.stderr) == (r.returncode, r.stdout, r.stderr)
                with open(shadow, "a") as f:
                    f.write("rerun\n" if names else "same\n" if same else "DIFF %r\n" % ({"argv": cmd, "stdin": stdin, "subset": (r.returncode, r.stdout, r.stderr), "full": (full.returncode, full.stdout, full.stderr)},))
            r = full
    if check:
        r.check_returncode()
    return r


def run(cmd, home, **options):
    if not any(str(a) in READS for a in cmd):
        return subprocess.run(cmd, **options)
    key, config = _key(cmd, home, options)
    hit = _results.get(key)
    if hit is not None:
        return subprocess.CompletedProcess(list(cmd), hit.returncode, hit.stdout, hit.stderr)
    r = execute(cmd, **options)
    if r.returncode == 0 and not (_names(r.stdout, (str(home), config)) or _names(r.stderr, (str(home), config))):
        _results[key] = r
    return r


def batch_text(texts):
    """One template that renders each of TEXTS in turn, and a function that splits its output back into one string per text (or None
    when the output does not split cleanly). Each text sits in its own `{{ with . }}` block, so a variable it declares is not seen by the
    next, and is followed by a marker made for this call. The caller renders each text on its own whenever the joined call fails."""
    mark = "@@batch-%s-" % os.urandom(8).hex()
    text = "".join('{{ with . }}%s{{ end }}{{ "%s%d@@" }}' % (t, mark, i) for i, t in enumerate(texts))

    def split(out):
        parts = []
        for i in range(len(texts)):
            end = "%s%d@@" % (mark, i)
            if out.count(end) != 1:
                return None
            part, out = out.split(end, 1)
            parts.append(part)
        return parts if out == "" else None
    return text, split

