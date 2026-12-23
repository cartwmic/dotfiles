#!/usr/bin/env python3
"""Every ten minutes: are the files of the safety checks still what chezmoi wrote? If not twice in a row, tell the Coordinator thread. No model.

The browse-only check cannot catch every way to change one of these files, so this looks at the result. check-files.timer starts it, on the personal desktop only
(the check-files row of schedule-approvals.yaml). It reads `chezmoi status --exclude=scripts` on the listed files (check_files.json) that chezmoi manages. A first
column that is not blank means: changed or deleted since chezmoi last wrote it, and an apply would change it back. A setting a person changes in a file chezmoi only
adds entries to shows nothing.

    check_files_watch.py          look once
    check_files_watch.py --show   look once, print what it found, send and save nothing

Two looks in a row with a loss make one message, with the file and the command that puts it back; no second one until that file has been good again. A look that fails
(a time-out, an error, chezmoi busy with another apply) is "could not check", never "good": two in a row make one message that says so. A message that could not be sent is
tried again at the next look and leaves a row that ends in -failed in ~/.local/state/agent-ops/workflows.jsonl, which the watchdog reports. The other rows there: check-files-told,
check-files-good (a file it told about is good again) and check-files-retired. State: ~/.local/state/agent-harness/check-files.json.

When this script or check_files.py is gone, the copy in the dotfiles folder does the look (check-files.service starts it), so their own loss is told like any other.

It also looks whether the file that switches off the check of what each thread may use (OFF) is there, and tells about it in the same way, also when the owner made it and when chezmoi does not answer.

It does not see any other file chezmoi does not manage: a compiled copy (__pycache__), ~/.claude/settings.local.json, that check's saved answers. Nor a changed check in the dotfiles folder that was applied,
nor this script changed so that it ends without a look.
Once chezmoi no longer manages this script (its change was reverted) it stops its own timer.
"""
import datetime
import importlib.util
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

sys.dont_write_bytecode = True   # no compiled copy beside the checks or in the dotfiles folder
LOOKS = 2            # looks in a row before it tells
CHEZMOI_S = 150      # one chezmoi call; the unit allows more than three of them and two sends
SEND_S = 30
ME = ".local/share/agent-harness/hooks/check_files_watch.py"
SOURCE = ".local/share/chezmoi"
TRUST = SOURCE + "/run_after_90_codex_hook_trust.sh.tmpl"   # an apply of a file runs no script, and Codex skips a hook that is not trusted
OFF = ".config/agent-harness/caller-limits.off"
UNREAD = "?"         # the key of "could not check" beside the files in the saved state


class CouldNotCheck(Exception):
    pass


def state_folder(home):
    return Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state")


# --- what to say: no file, no program ------------------------------------------------------------------------------------

def lost(status, home):
    """The files `chezmoi status` says were changed or deleted since chezmoi wrote them, as paths below home."""
    names = []
    for line in status.splitlines():
        if len(line) < 4 or line[2] != " ":
            raise CouldNotCheck("chezmoi status printed a line that is not a status: %s" % line[:80])
        if line[0] != " ":
            names.append(os.path.relpath(line[3:], home))
    return names


def judge(saved, found, off=()):
    """(the state to save, the keys to tell about now, the keys that are good again after a message) from the last state and this look. `found` is the lost files, or None for
    "could not check", which says nothing about the files: their counts stay. `off` is [OFF] when the switch is there; that is known in both cases."""
    now = dict(saved)
    bad = [*([UNREAD] if found is None else found), *off]
    for key in bad:
        old = saved.get(key, {})
        now[key] = {"looks": old.get("looks", 0) + 1, "told": old.get("told", False)}
    good = [key for key in saved if key not in bad and (found is not None or key == OFF)]
    for key in good:
        del now[key]
    return now, [k for k, v in now.items() if k in bad and v["looks"] >= LOOKS and not v["told"]], [k for k in good if saved[k].get("told")]


def message(keys, host, why):
    files = sorted(k for k in keys if k not in (UNREAD, OFF))
    parts = []
    if OFF in keys:
        parts.append("The check of what each thread may use is switched off on %s: ~/%s is there. If that is not on purpose, switch it on again in a plain terminal with: rm ~/%s" % (host, OFF, OFF))
    if UNREAD in keys:
        parts.append("The ten-minute look at the files of the safety checks on %s could not check them, twice in a row: %s. This is not a loss, but one would go unseen. "
                     "See for yourself with: python3 %s --show" % (host, why, Path(__file__).resolve()))
    if files:
        parts.append("%s of the safety checks on %s changed or went away, and did not come back in ten minutes: %s. If nobody did this on purpose, look at who did, and put %s back in a plain terminal with: "
                     "chezmoi apply --force --parent-dirs %s%s" % ("A file" if len(files) == 1 else "Files", host, ", ".join("~/" + f for f in files), "it" if len(files) == 1 else "them", " ".join("~/" + f for f in files),
                                                         " && chezmoi execute-template < ~/%s | sh" % TRUST if any(f.startswith(".codex/") for f in files) else ""))
    return "\n\n".join(parts)


# --- the machine ---------------------------------------------------------------------------------------------------------

def run(*command, seconds, text=None):
    try:
        done = subprocess.run(command, input=text, capture_output=True, text=True, errors="replace", timeout=seconds, **({} if text is not None else {"stdin": subprocess.DEVNULL}))
    except subprocess.TimeoutExpired:
        raise CouldNotCheck("%s did not answer in %d s" % (" ".join(command[:2]), seconds))
    except OSError as error:
        raise CouldNotCheck("%s did not start: %s" % (command[0], error.strerror))
    if done.returncode != 0:
        said = (done.stderr or done.stdout).strip().splitlines() or ["no output"]
        raise CouldNotCheck("%s: exit %d: %s" % (" ".join(command[:2]), done.returncode, said[-1][:200]))
    return done.stdout


def load(path):
    spec = importlib.util.spec_from_file_location("check_files", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.CheckFiles


def listed(home, managed):
    """The managed files that are on the list; this script and the list itself always, because a damaged list may leave them out."""
    here = Path(__file__).resolve().parent
    try:
        matcher = load(here / "check_files.py")
    except Exception:
        matcher = load(home / SOURCE / "dot_local/share/agent-harness/hooks/check_files.py")
    try:
        entries = json.loads((here / "check_files.json").read_text())
    except (OSError, ValueError):
        try:
            entries = json.loads(run("chezmoi", "--no-tty", "cat", str(home / ME.replace("_watch.py", ".json")), seconds=CHEZMOI_S))
        except (CouldNotCheck, ValueError):
            entries = None   # the built-in list
    files = matcher(str(home), entries)
    return [name for name in managed if name in (ME, ME.replace("_watch.py", ".json")) or files.writes(str(home / name))]


def look(home):
    """The lost files. None once chezmoi no longer manages this script."""
    managed = run("chezmoi", "--no-tty", "managed", "--include=files,symlinks", seconds=CHEZMOI_S).splitlines()
    if managed and ME not in managed:
        return None
    names = listed(home, managed)
    if not names:
        raise CouldNotCheck("chezmoi manages none of the listed files")
    status = run("chezmoi", "--no-tty", "status", "--exclude=scripts", "--path-style=absolute", *(str(home / n) for n in names), seconds=CHEZMOI_S)
    return lost(status, home)


def send(home, text):
    """None when T3 took the message, else why not. T3 may name the full id of the thread; it is tried once with that."""
    thread = os.environ.get("AGENT_COORDINATOR_THREAD_ID", "").strip()
    try:
        thread = thread or (state_folder(home) / "agent-ops/coordinator-thread-id").read_text().strip()
    except OSError:
        pass
    if not thread:
        return "no Coordinator thread id"
    for again in (True, False):
        try:
            run("t3", "thread", "send", thread, "-", seconds=SEND_S, text=text)
            return None
        except CouldNotCheck as error:
            other = re.search(r"Did you mean `([\w:.-]+)`\?", str(error))
            if not again or not other or other.group(1) == thread:
                return str(error)
            thread = other.group(1)


def log(home, outcome, **more):
    path = state_folder(home) / "agent-ops/workflows.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "workflow": "check-files", "run": uuid.uuid4().hex, "stage": "check-files",
           "outcome": outcome, **more}
    with open(path, "a") as handle:
        handle.write(json.dumps(row) + "\n")


def main(argv):
    home = Path(os.path.expanduser("~"))
    path = state_folder(home) / "agent-harness/check-files.json"
    try:
        saved = {k: v for k, v in json.loads(path.read_text()).items() if isinstance(v, dict)}
    except (OSError, ValueError, AttributeError):
        saved = {}
    why, off = "", [OFF] * os.path.lexists(home / OFF)   # needs no chezmoi, so it counts when chezmoi does not answer too
    try:
        found = look(home)
        if found is None:
            print("check-files: chezmoi no longer manages this look; stopping its timer")
            if "--show" not in argv:
                log(home, "check-files-retired")
                subprocess.run(["systemctl", "--user", "disable", "--now", "check-files.timer"], timeout=SEND_S, check=False)
            return 0
    except Exception as error:   # any fault of this look is "could not check"
        found, why = None, str(error) if isinstance(error, CouldNotCheck) else "%s: %s" % (type(error).__name__, error)
    seen = ["could not check: " + why] if found is None else ["changed since chezmoi wrote them: " + ", ".join(found)] if found else []
    print("check-files: " + ("; ".join(seen + ["switched off by ~/" + f for f in off]) or "good"))
    if "--show" in argv:
        return 0
    now, tell, good = judge(saved, found, off)
    if tell:
        error = send(home, message(tell, os.uname().nodename, why))
        for key in tell:
            now[key]["told"] = error is None
        log(home, "check-files-told" if error is None else "check-files-send-failed", files=[k for k in tell if k != UNREAD], detail=error or why)
    if good:
        log(home, "check-files-good", files=[k for k in good if k != UNREAD])
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    part.write_text(json.dumps(now, indent=1) + "\n")
    os.replace(part, path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
