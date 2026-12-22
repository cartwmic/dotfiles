#!/usr/bin/env python3
"""Rehearse dotfiles-undo on real versions of this repository in a scratch home, by the path a machine takes: main's own commands bring it, then plain `dotfiles-undo` works.

    python3 tests/live/dotfiles_undo_rehearsal.py [MAIN [OTHER]]     (commits; default: origin/main, and the main commit 100 before it)

  0. MAIN is installed.                                  1. This checkout (A) is installed by MAIN's dotfiles-apply.
  2. `dotfiles-undo save --from A`: the record begins.   3. `dotfiles-apply` once more: nothing is pending, so A is recorded as finished.
  4. OTHER, with this checkout's undo in it (B), is installed by A's dotfiles-apply.
  5. Plain `dotfiles-undo` goes to A, and `--to` the copy it printed goes forward to B.

Two judges read the files after step 5, and neither is the command: a picture of the whole home (type, mode and hash of every path) against the one taken when that
version was installed, and `chezmoi status` with that version's source. The undo runs with a PATH that holds only programs that fail, and with no network where `unshare` can do that.

The setup scripts are taken out of each version, but for the two of dotfiles-undo: they would install programs and reach the real service manager whatever the home is.
The files they write are covered by tests/dotfiles-undo. The installs do use the network, for the skill archives the source names. Exit 0 only when every path is back both times.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for name in ("tests/support", "tests/dotfiles-undo", "tests/dotfiles-apply"):
    sys.path.insert(0, str(ROOT / name))
import scratch_home  # noqa: E402
import test_dotfiles_apply  # noqa: E402
import test_dotfiles_undo  # noqa: E402
import work_data  # noqa: E402

UNDO_PARTS = ("dot_local/bin/executable_dotfiles-undo", "dot_local/bin/executable_dotfiles-apply", "dot_local/bin/executable_dotfiles-update.tmpl",
              "run_onchange_before_00_save_undo_copy.sh.tmpl", "run_onchange_after_99_undo_installed.sh.tmpl")


def run(*command, env, code=0, cwd=None):
    done = subprocess.run([str(part) for part in command], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, cwd=cwd)
    if code is not None and done.returncode != code:
        sys.exit("%s exited %d\n%s%s" % (" ".join(str(part) for part in command[:4]), done.returncode, done.stdout[-3000:], done.stderr[-3000:]))
    return done.stdout + done.stderr


def main(main_ref="origin/main", other_ref="origin/main~100"):
    work = Path(tempfile.mkdtemp(prefix="dotfiles-undo-rehearsal-"))
    try:
        home, source, author, stubs, dead = (work / name for name in ("home", "source", "author", "stubs", "dead"))
        env = dict(scratch_home.folders(work), GIT_CONFIG_NOSYSTEM="1", LANG="C.UTF-8", PATH="%s:%s:/usr/local/bin:/usr/bin:/bin" % (stubs, home / ".local/bin"), GATE_GREEN=str(work / "green"),
                   GATE_REMOTE=str(work / "up.git"), GATE_LOG=str(work / "gate"), MAIN_BATCH_MEASURES=str(work / "measures"), PYTHONDONTWRITEBYTECODE="1")
        for folder in (home, stubs, dead, work / "cfg"):
            folder.mkdir()
        for name, text in (("systemctl", ""), ("op", "exit 1\n"), ("t3", "echo '[]'\n"), ("ci-main-status", test_dotfiles_apply.GATE)):   # no service manager, no 1Password, no T3
            (stubs / name).write_text(text if text.startswith("#!") else "#!/bin/sh\n" + text)
            (stubs / name).chmod(0o755)
        for name in ("chezmoi", "git", "python3"):
            os.symlink(shutil.which(name), stubs / name)
        for name in ("chezmoi", "gh", "curl", "claude", "npm", "op", "t3"):
            (dead / name).write_text("#!/bin/sh\necho %s >> '%s'\nexit 1\n" % (name, work / "called"))
            (dead / name).chmod(0o755)
        for name in ("git", "python3"):   # the command reads the source's commit with git
            os.symlink(shutil.which(name), dead / name)
        config = work / "cfg/chezmoi.json"
        config.write_text(json.dumps({"data": {**work_data.data_for("personal"), "profile": "personal"}}))
        flags = ["--config", str(config), "--source", str(source), "--destination", str(home), "--cache", str(work / "cache")]
        env.update(DOTFILES_APPLY_CHEZMOI_ARGS=" ".join(flags), DOTFILES_UNDO_CHEZMOI_ARGS=" ".join(flags), DOTFILES_APPLY_OVERRIDE="a rehearsal in a scratch home")
        run("git", "init", "-q", "--bare", "-b", "main", work / "up.git", env=env)
        run("git", "clone", "-q", work / "up.git", author, env=env)

        def version(subject, ref=None):
            """Commit a tree of this repository (None: this checkout as it stands) without its setup scripts, and call it green."""
            for path in author.iterdir():
                if path.name != ".git":
                    shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
            if ref:
                run("sh", "-c", 'git -C "$1" archive "$2" | tar -x -C "$3"', "sh", ROOT, ref, author, env=env)
            here = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-co", "--exclude-standard"], capture_output=True, text=True, check=True, env=env).stdout.splitlines()
            for name in UNDO_PARTS if ref == other_ref else () if ref else [name for name in here if os.path.lexists(ROOT / name)]:
                (author / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / name, author / name, follow_symlinks=False)
            if ref == other_ref:
                (author / "dot_local/bin/executable_dotfiles-update").unlink(missing_ok=True)   # its name before this change
            for path in [*author.glob("run_*"), *author.glob(".chezmoiscripts/**/run_*")]:
                if path.name not in UNDO_PARTS:
                    path.unlink()
            run("git", "add", "-A", "-f", cwd=author, env=env)
            run("git", *test_dotfiles_undo.GIT, "commit", "-qm", subject, cwd=author, env=env)
            run("git", "push", "-q", "origin", "HEAD:main", cwd=author, env=env)
            commit = run("git", "rev-parse", "HEAD", cwd=author, env=env).strip()
            (work / "green").write_text(commit)
            return commit

        def picture():
            test_dotfiles_undo.DotfilesUndo.home = home
            return test_dotfiles_undo.DotfilesUndo.picture()

        def apply(commit, step):
            said = run("dotfiles-apply", "--contains", commit, "--whole-commit", env=env)
            print("%s: dotfiles-apply: %s" % (step, re.findall(r"(?m)^dotfiles-apply: ((?:applied|nothing).*)$", said)[-1]))

        def record():
            path = home / ".local/state/dotfiles-undo/installed.json"
            kept = json.loads(path.read_text()) if path.exists() else {}
            return "%.12s %s, finished: %s" % (kept["version"], kept["subject"], kept["finished"]) if kept else "none"

        zero = version("main", main_ref)
        run("git", "clone", "-q", work / "up.git", source, env=env)
        run("chezmoi", "--no-tty", *flags, "apply", "--force", env=env)
        print("0: main %s is installed, dotfiles-undo there: %s" % (zero[:12], (home / ".local/bin/dotfiles-undo").exists()))
        for name in ("dotfiles-apply", "dotfiles-update"):
            if (home / ".local/bin" / name).read_text() != run("git", "-C", ROOT, "show", "%s:dot_local/bin/executable_%s" % (main_ref, name), env=env):
                sys.exit("the installed %s is not main's" % name)
        a = version("A: this checkout")
        apply(a, "1")
        print("1: the record: %s" % record())
        run("dotfiles-undo", "save", "--from", a, env=env)
        print("2: the record: %s" % record())
        apply(a, "3")
        print("3: the record: %s" % record())
        at_a = picture()
        b = version("B: another version", other_ref)
        apply(b, "4")
        print("4: the record: %s" % record())
        at_b = picture()
        differ = [path for path in set(at_a) | set(at_b) if at_a.get(path) != at_b.get(path)]
        print("A %s: %d paths. B %s: %d paths. %d differ." % (a[:12], len(at_a), b[:12], len(at_b), len(differ)))
        offline = [shutil.which("unshare"), "-rn"] if subprocess.run(["sh", "-c", "unshare -rn true"], capture_output=True).returncode == 0 else []
        print("network during the undo and the forward: %s" % ("none at all" if offline else "not cut off (no unshare here); the programs that use it fail"))
        failed, back = False, []
        for args, commit, want in (([], a, at_a), (back, b, at_b)):
            said = run(*offline, stubs / "python3", home / ".local/bin/dotfiles-undo", *args, env={**env, "PATH": "%s:/usr/bin:/bin" % dead}, code=None)
            back[:] = ["--to", (re.findall(r"dotfiles-undo --to (\S+)", said) or ["none"])[-1]]
            row = json.loads((home / ".local/state/dotfiles-undo/log.jsonl").read_text().splitlines()[-1])
            got = picture()
            wrong = sorted(path for path in set(want) | set(got) if want.get(path) != got.get(path))
            named = [path for path in wrong if "~/" + path in row.get("left_alone", {})]
            unnamed = [path for path in wrong if path not in named]
            run("git", "-C", source, "checkout", "-q", "--detach", commit, env=env)
            verify = run("chezmoi", "--no-tty", *flags, "status", "--exclude=scripts", env=env).splitlines()   # what this version would still change
            verify = [line for line in verify if not (line.startswith(" D ") and row.get("left_alone", {}).get("~/" + line[3:]) == "a folder is never removed")]
            run("git", "-C", source, "checkout", "-q", "main", env=env)
            failed = failed or bool(unnamed) or bool(verify) or row["outcome"] != "restored" or row["restored"] != commit
            print("5: dotfiles-undo %s: exit %d, %s, now at %.12s. %s compared, %s changed, %s mismatched, %d left and named." % (
                " ".join(args) or "(plain)", row["exit"], row["outcome"], row["restored"], row.get("compared"), row.get("changed"), row.get("mismatched"), len(row.get("left_alone", {}))))
            print("   judged here: %d paths; differs and was named by the command: %d%s; differs and was not named: %d%s; chezmoi would still change, but for those: %d%s" % (
                len(set(want) | set(got)), len(named), "".join("\n     ~/" + path for path in named), len(unnamed), "".join("\n     ~/" + path for path in unnamed), len(verify), "".join("\n     " + line for line in verify)))
            if row["exit"]:
                print(said)
        print("programs called that need the network or an AI: %s" % ((work / "called").read_text().split() if (work / "called").exists() else "none"))
        print("REHEARSAL " + ("FAILED" if failed else "PASSED"))
        return 1 if failed else 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    if len(sys.argv) > 3 or "-h" in sys.argv or "--help" in sys.argv:
        sys.exit(__doc__)
    sys.exit(main(*sys.argv[1:]))
