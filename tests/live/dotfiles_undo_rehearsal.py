#!/usr/bin/env python3
"""Rehearse dotfiles-undo on two real versions of this repository, in a scratch home: install OLD, install NEW over it, undo, forward.

    python3 tests/live/dotfiles_undo_rehearsal.py OLD NEW        (two commits of main, OLD the earlier one)

Two judges read the files after each step, and neither is the command: a picture of the whole home (type, mode and hash of every path) against the one taken
when that version was installed, and `chezmoi verify` with that version's source. The undo and the forward run with a PATH that holds nothing but a `systemctl`
that does nothing, and, where `unshare` can do it, with no network at all.

The setup scripts are not run: they would install programs and reach the real service manager whatever the home is. The files they write are covered by
tests/dotfiles-undo. The first two installs do use the network, for the skill archives the source names. Exit 0 only when every path is back both times.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import work_data  # noqa: E402

UNDO = ROOT / "dot_local/bin/executable_dotfiles-undo"
KEYS = ".ssh/authorized_keys"


def picture(home):
    seen = {}
    for folder, dirs, files in os.walk(home):
        for name in dirs + files:
            path = os.path.join(folder, name)
            rel = os.path.relpath(path, home)
            if rel.startswith((".local/state", ".cache")):   # the command's own store, and chezmoi's cache
                continue
            mode = os.lstat(path).st_mode
            if os.path.islink(path):
                seen[rel] = (mode, os.readlink(path))
            elif os.path.isdir(path):
                seen[rel] = (mode, "")
            else:
                seen[rel] = (mode, hashlib.sha256(Path(path).read_bytes()).hexdigest())
    return seen


def main(old, new):
    work = Path(tempfile.mkdtemp(prefix="dotfiles-undo-rehearsal-"))
    try:
        home, source, empty = work / "home", work / "source", work / "bin"
        for folder in (home, empty, work / "cfg"):
            folder.mkdir()
        (empty / "systemctl").write_text("#!/bin/sh\n")
        (empty / "op").write_text("#!/bin/sh\nexit 1\n")   # no 1Password: the templates fall back, as on a CI runner
        for stub in empty.iterdir():
            stub.chmod(0o755)
        config = work / "cfg/chezmoi.json"
        config.write_text(json.dumps({"data": {**work_data.data_for("personal"), "profile": "personal"}}))
        subprocess.run(["git", "clone", "-q", "--shared", "--no-checkout", str(ROOT), str(source)], check=True)
        flags = ["--config", str(config), "--source", str(source), "--destination", str(home), "--cache", str(work / "cache")]
        env = {name: value for name, value in os.environ.items() if not name.startswith(("OP_", "XDG_", "MISE_", "CHEZMOI_"))}
        env.update(HOME=str(home), PATH="%s:%s" % (empty, os.environ["PATH"]), DOTFILES_UNDO_CHEZMOI_ARGS=" ".join(flags))

        def chezmoi(*args):
            return subprocess.run(["chezmoi", "--no-tty", *flags, *args, "--exclude=scripts"], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env)

        def undo(*args, **more):
            done = subprocess.run([*more.get("before", []), sys.executable, str(UNDO), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, env={**env, **more.get("env", {})})
            if done.returncode:
                sys.exit("dotfiles-undo %s exited %d\n%s%s" % (" ".join(args), done.returncode, done.stdout, done.stderr))
            return done.stdout

        def checkout(version):
            subprocess.run(["git", "-C", str(source), "checkout", "-q", "--force", version], check=True)

        def install(version):
            checkout(version)
            done = chezmoi("apply", "--force")
            if done.returncode:
                sys.exit("installing %s failed: %s" % (version, done.stderr[-2000:]))

        install(old)
        at_old = picture(home)
        checkout(new)
        undo("save", "--from", old)
        install(new)
        undo("save", "--applied")
        at_new = picture(home)
        differ = [path for path in set(at_old) | set(at_new) if at_old.get(path) != at_new.get(path)]
        print("old %s: %d paths. new %s: %d paths. %d differ." % (old[:12], len(at_old), new[:12], len(at_new), len(differ)))
        print("%s: %s between the two versions" % (KEYS, "not installed" if KEYS not in at_new else "differs" if KEYS in differ else "the same"))
        owners = json.loads((home / ".local/state/dotfiles-undo/state.json").read_text())["owners"]
        offline = ["unshare", "-rn"] if subprocess.run(["unshare", "-rn", "true"], capture_output=True).returncode == 0 else []
        offline = [shutil.which(offline[0]), *offline[1:]] if offline else []
        print("network during the undo and the forward: %s" % ("none at all" if offline else "not cut off (no unshare here), only the programs that use it are absent"))
        failed = False
        for args, version, want in ((("undo",), old, at_old), (("forward", "--forward"), new, at_new)):
            said = undo(*args[1:], before=offline, env={"PATH": str(empty)})
            got = picture(home)
            wrong = sorted(path for path in set(want) | set(got) if want.get(path) != got.get(path))
            left = [path for path in wrong if path in owners and path not in want]   # a file that is the owner's once it exists stays
            wrong = [path for path in wrong if path not in left]
            checkout(version)
            verify = chezmoi("verify").returncode
            failed = failed or bool(wrong) or verify != 0
            print("%s: the command says: %s" % (args[0], re.search(r".* files compared.*", said)[0]))
            print("%s: compared here: %d paths, %d not back%s; %d of the owner's left; chezmoi verify against %s: exit %d" % (
                args[0], len(set(want) | set(got)), len(wrong), "".join("\n  ~/" + path for path in wrong), len(left), version[:12], verify))
            print("%s: %s: %s" % (args[0], KEYS, "left alone" if KEYS in re.sub(r"(?m)^(?!  left alone).*$", "", said) else "as in that version" if got.get(KEYS) == want.get(KEYS) else "NOT as in that version"))
        for row in (home / ".local/state/dotfiles-undo/log.jsonl").read_text().splitlines():
            row = json.loads(row)
            print("log: " + json.dumps({key: row.get(key) for key in ("ts", "action", "outcome", "left", "restored", "compared", "changed", "mismatched")}))
        print("REHEARSAL " + ("FAILED" if failed else "PASSED"))
        return 1 if failed else 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    sys.exit(main(*sys.argv[1:]))
