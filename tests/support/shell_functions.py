"""Test stubs as exported bash functions: the same stub text, run in a subshell of the calling script instead of a new sh process.

A stub file on PATH costs a fork, /bin/sh and (on macOS, where sh is bash) a bash start for every call. The same text as the body of an exported
function, `name() ( set +u +e; <text> )`, costs only the fork: `exit` and `exec` act as they do in a file (they end the subshell), the caller's
`set -u`/`set -e` and variables do not reach it and its variables do not reach the caller. bash imports exported functions in every bash it starts,
also as sh and in subshells (checked on macos-15, bash 3.2.57). Anything that is not bash (a Go or Python child, zsh) does not see them, so the
stub file stays on PATH as well, and a caller that removes a stub file to test a missing tool must drop its function too (`exported` takes only
the names it is given).
"""
import os
import subprocess

_cache = {}


def exported(stubs):
    """The environment entries (BASH_FUNC_<name>%%) that define each stub {name: file text with its #! line} as an exported function."""
    key = tuple(sorted(stubs.items()))
    if key not in _cache:
        defs = "".join("%s() ( set +u +e\n%s\n)\n" % (name, body(text)) for name, text in key)
        out = subprocess.run(["/bin/bash", "-c", defs + "export -f %s\nenv -0" % " ".join(stubs)], capture_output=True, check=True,
                             env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")}).stdout.decode()
        _cache[key] = dict(e.split("=", 1) for e in out.split("\0") if e.startswith("BASH_FUNC_"))
        missing = [n for n in stubs if not any(k.startswith("BASH_FUNC_%s" % n) for k in _cache[key])]
        if missing:
            raise RuntimeError("bash did not export %s" % missing)
    return dict(_cache[key])


def body(text):
    """A stub file's text without its #! line."""
    lines = text.split("\n")
    if not lines[0].startswith("#!"):
        raise ValueError("a stub starts with #!: %r" % lines[0])
    return "\n".join(lines[1:]).rstrip("\n")
