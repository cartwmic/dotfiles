"""The in-process runner (gh_inproc.py) against real starts: the same calls through both must give the same exit code, standard output, standard error and
files. This is what lets the other tests run the wrapper in the test process. GH_WRAPPER_REAL_STARTS=1 makes every other test use real starts too."""
import json
import os
import re
import shutil
import signal
import unittest

import gh_inproc
from test_gh_wrapper import CLEAN, GUARDED, PLANTED, WrapperBase
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))

VOLATILE = {"utc", "ts", "at", "duration_s", "dur_s", "id", "pid", "time", "elapsed_s", "claude_s", "seconds"}      # clocks and process ids differ between any two runs


def stable(value):
    """`value` read from JSON, with the clocks and ids removed."""
    if isinstance(value, dict):
        return {k: stable(v) for k, v in value.items() if k not in VOLATILE}
    if isinstance(value, list):
        return [stable(v) for v in value]
    return value


UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def side_files(*roots):
    """Every file under `roots` (except the wrapper's own copy and the repositories) as {path: text}, a JSON-lines file with its clocks and ids removed."""
    found = {}
    for root in roots:
        for base, _dirs, names in os.walk(root):
            for name in names:
                path = os.path.join(base, name)
                with open(path, "rb") as f:
                    raw = f.read().decode(errors="replace")
                if name.endswith(".jsonl"):
                    raw = json.dumps([stable(json.loads(line)) for line in raw.splitlines()], sort_keys=True)
                elif name.endswith(".json"):
                    raw = json.dumps(stable(json.loads(raw)), sort_keys=True)
                if name == "device-id" and os.path.basename(base) == "gh":      # a real gh on PATH (CI's /usr/bin/gh) writes its telemetry device id, a fresh UUID per home
                    raw = UUID.sub("<uuid>", raw)
                found[os.path.relpath(path, root) + "@" + os.path.basename(root)] = raw
    return found


class Parity(WrapperBase):
    CASES = (
        ("an allowed read of another repository, handed over to the real gh", ["pr", "view", "5"], {}, "other", ""),
        ("a clean write to the guarded repository, checked then handed over", ["pr", "comment", "5", "--body", CLEAN], {}, "guarded", ""),
        ("a blocked write", ["pr", "comment", "5", "--body", PLANTED], {}, "guarded", ""),
        ("a flag the table does not hold, refused", ["pr", "comment", "5", "--no-such-flag", "x"], {}, "guarded", ""),
        ("a clean body on standard input, run as a child", ["pr", "comment", "5", "--body-file", "-"], {}, "guarded", CLEAN + "\n"),
        ("a planted body on standard input", ["pr", "comment", "5", "--body-file", "-"], {}, "guarded", PLANTED + "\n"),
        ("a body of bytes that are not ASCII on standard input", ["pr", "comment", "5", "--body-file", "-"], {}, "guarded", "café ☃\n".encode()),
        ("standard input passed on to the real gh for another repository", ["pr", "comment", "5", "-R", "someone/other", "--body-file", "-"], {}, "guarded", "from stdin\n"),
        ("the real gh's exit code", ["pr", "view", "5"], {"FAKE_GH_EXIT": "3"}, "other", ""),
        ("the real gh killed by a signal after a hand-over", ["pr", "view", "5"], {"FAKE_GH_SIGNAL": "15"}, "other", ""),
        ("the real gh killed by a signal while a child", ["pr", "comment", "5", "--body-file", "-"], {"FAKE_GH_SIGNAL": "15"}, "guarded", CLEAN),
        ("a logged watch with the layers on", ["run", "watch", "9"], {}, "other", "layers"),
        ("a plain api read with the layers on", ["api", "repos/a/b/branches/main"], {}, "other", "layers"),
        ("an override with an ask", ["pr", "comment", "5", "--body", PLANTED], {"LEAK_GUARD_SKIP": "ask 3: test reason"}, "guarded", ""),
        ("an override with no ask", ["pr", "comment", "5", "--body", PLANTED], {"LEAK_GUARD_SKIP": "no ask"}, "guarded", ""),
        ("no real gh on PATH", ["pr", "view", "5"], {"PATH": "__WBIN__:/usr/bin:/bin"}, "other", ""),
    )

    def run_both(self, args, env, cwd, stdin):
        layers = stdin == "layers"      # a case that turns the budget layers on has no standard input
        if layers:
            d = self.home / ".config" / "gh-wrapper"
            d.mkdir(parents=True, exist_ok=True)
            (d / "budget").write_text("on\n")
        stdin = "" if layers else stdin
        env = {k: v.replace("__WBIN__", str(self.wbin)) for k, v in env.items()}
        self.use_process_fake("FAKE_GH_SIGNAL" in env)
        results = []
        for run in (gh_inproc.run, gh_inproc.run_for_real):
            shutil.rmtree(self.home / ".local", ignore_errors=True)
            self.reset()
            results.append((run(self.wbin / "gh", args, self.env(env), cwd=cwd, stdin=stdin),
                            side_files(self.fake, self.home / ".local", self.home / ".config" / "gh-wrapper")))
        return results

    def test_every_call_gives_the_same_exit_code_output_and_files_in_this_process_as_in_a_real_start(self):
        for name, args, env, where, stdin in self.CASES:
            with self.subTest(name):
                cwd = self.guarded_cwd if where == "guarded" else self.other_cwd
                (mine, mine_files), (real, real_files) = self.run_both(args, env, cwd, stdin)
                self.assertEqual(mine, real)
                self.assertEqual(mine_files, real_files)

    def test_a_call_leaves_this_process_as_it_found_it(self):
        before = (dict(os.environ), os.getcwd(), os.umask(0o22), list(os.sys.path), {n: signal.getsignal(n) for n in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)},
                  os.getppid, os.execv, os.execve, os.sys.argv, os.sys.stdin, os.sys.stdout, os.sys.stderr, set(os.listdir("/proc/self/fd")))
        for args, env, stdin in ((["pr", "comment", "5", "--body-file", "-"], {}, CLEAN), (["pr", "view", "5"], {"FAKE_GH_EXIT": "2"}, ""),
                                 (["pr", "comment", "5", "--body", PLANTED], {}, "")):
            gh_inproc.run(self.wbin / "gh", args, self.env(env), cwd=self.other_cwd, stdin=stdin)
        after = (dict(os.environ), os.getcwd(), os.umask(0o22), list(os.sys.path), {n: signal.getsignal(n) for n in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)},
                 os.getppid, os.execv, os.execve, os.sys.argv, os.sys.stdin, os.sys.stdout, os.sys.stderr, set(os.listdir("/proc/self/fd")))
        self.assertEqual(before[:-1], after[:-1])
        self.assertLessEqual(len(after[-1]), len(before[-1]) + 1)      # the listing's own descriptor


if __name__ == "__main__":
    unittest.main()
