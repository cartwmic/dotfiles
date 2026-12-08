"""The qmd search log (docs/qmd.md, "Search log"): the wrapper's log line and qmd-search-stats.

Run directly: python3 tests/qmd/test_search_log.py

The wrapper runs as a real process against a fake mise shim in a scratch HOME, under every POSIX shell the machine has (sh, bash --posix
and dash). In CI a missing dash fails the run instead of skipping it. qmd-search-stats runs against a fake QMD_BIN.
"""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402

WRAPPER = REPO / "dot_local/bin/executable_qmd"
STATS = REPO / "dot_local/bin/executable_qmd-search-stats"
SYS = "/usr/bin:/bin:/usr/sbin:/sbin"
IN_CI = bool(os.environ.get("CI"))


def shells():
    out = [["/bin/sh"]]
    bash = shutil.which("bash")
    if bash:
        out.append([bash, "--posix"])
    dash = shutil.which("dash")
    if dash:
        out.append([dash])
    return out


def load_stats():
    loader = importlib.machinery.SourceFileLoader("qmd_search_stats", str(STATS))
    spec = importlib.util.spec_from_loader("qmd_search_stats", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class WrapperBase(unittest.TestCase):
    """A scratch HOME with a fake mise shim and the wrapper; `go` runs the wrapper under one shell."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "mise/shims").mkdir(parents=True)
        (self.root / "bin").mkdir()
        self.wrapper = self.root / "bin/qmd"
        self.wrapper.write_text(WRAPPER.read_text())
        self.wrapper.chmod(0o755)
        self.state = self.root / "state"
        self.log = self.state / "agent-ops/search.jsonl"
        self.env = dict(HOME=str(self.root), PATH="%s:%s" % (self.root / "bin", SYS), MISE_DATA_DIR=str(self.root / "mise"),
                        XDG_STATE_HOME=str(self.state), LC_ALL="C.utf8")
        self.shim('printf "%s|" "$@"; echo; echo err >&2; exit 7\n')

    def shim(self, body):
        p = self.root / "mise/shims/qmd"
        p.write_text("#!/bin/sh\n" + body)
        p.chmod(0o755)

    def go(self, shell, *args, env=None, cwd=None, raw=False):
        e = dict(self.env, **(env or {}))
        e = {k: v for k, v in e.items() if v is not None}
        return subprocess.run(shell + [str(self.wrapper), *args], env=e, cwd=cwd or self.root, capture_output=True, timeout=30,
                              text=not raw)

    def lines(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()]

    def each_shell(self):
        found = shells()
        if IN_CI and not any(s[0].endswith("dash") for s in found):
            self.fail("dash is not installed; CI must run the wrapper under dash")
        for sh in found:
            with self.subTest(shell=" ".join(sh)):
                yield sh


class LogLineTest(WrapperBase):
    def test_one_valid_line_with_the_five_fields(self):
        for sh in self.each_shell():
            self.log.unlink(missing_ok=True)
            r = self.go(sh, "search", "two words", "-n", "5", env=dict(CLAUDECODE="1"))
            self.assertEqual(r.returncode, 7)
            self.assertEqual(r.stdout, "search|two words|-n|5|\n")
            (line,) = self.lines()
            self.assertEqual(sorted(line), ["args", "cwd", "harness", "sub", "ts"])
            self.assertRegex(line["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            self.assertEqual(line["harness"], "claude")
            self.assertEqual(line["cwd"], str(self.root))
            self.assertEqual(line["sub"], "search")
            self.assertEqual(line["args"], ["search", "two words", "-n", "5"])

    def test_escapes_a_quote_and_a_backslash(self):
        for sh in self.each_shell():
            self.log.unlink(missing_ok=True)
            self.go(sh, "search", 'a"b\\c\\"d')
            self.assertEqual(self.lines()[0]["args"], ["search", 'a"b\\c\\"d'])

    def test_sub_is_the_first_word_that_is_not_an_option(self):
        cases = [(("search", "x"), "search"), (("--index", "foo", "search", "x"), "search"), (("--index=foo", "get", "x"), "get"),
                 (("--full", "search", "x"), "search"), (("-n", "5", "search", "x"), "5"), ((), None), (("--version",), None)]
        for sh in self.each_shell():
            for args, sub in cases:
                self.log.unlink(missing_ok=True)
                self.go(sh, *args)
                self.assertEqual(self.lines()[0]["sub"], sub, args)
                self.assertEqual(self.lines()[0]["args"], list(args))

    def test_a_control_character_or_a_long_element_is_null(self):
        for sh in self.each_shell():
            self.log.unlink(missing_ok=True)
            self.go(sh, "search", "a\nb", "x" * 301, "y" * 300)
            self.assertEqual(self.lines()[0]["args"], ["search", None, None, "y" * 300])

    def test_a_loop_guard_or_a_missing_shim_logs_nothing(self):
        for sh in self.each_shell():
            r = self.go(sh, "x", env=dict(QMD_PATH_WRAPPER="1"))
            self.assertEqual(r.returncode, 127)
            (self.root / "mise/shims/qmd").unlink()
            r = self.go(sh, "x")
            self.assertEqual(r.returncode, 127)
            self.assertFalse(self.state.exists())
            self.shim("exit 0\n")

    def test_no_date_still_logs_with_an_empty_ts(self):
        nodate = self.root / "nodate"
        nodate.mkdir()
        (nodate / "mkdir").symlink_to(shutil.which("mkdir"))   # the first write needs mkdir; date is the one tool left out
        for sh in self.each_shell():
            self.log.unlink(missing_ok=True)
            base = self.go(sh, "search", "x", env=dict(PATH=str(self.root / "bin") + ":" + str(nodate)))
            self.assertEqual((base.returncode, base.stdout, base.stderr), (7, "search|x|\n", "err\n"))
            self.assertEqual(self.lines()[-1]["ts"], "")


class OutputUnchangedTest(WrapperBase):
    def run_pair(self, sh, prepare):
        """The wrapper's stdout, stderr and exit code with the log in a bad state, against the same run with search-log.off."""
        prepare()
        got = self.go(sh, "search", "x y")
        off = self.root / "off"
        (off / "agent-ops").mkdir(parents=True, exist_ok=True)
        (off / "agent-ops/search-log.off").write_text("")
        ref = self.go(sh, "search", "x y", env=dict(XDG_STATE_HOME=str(off)))
        self.assertEqual((got.returncode, got.stdout, got.stderr), (ref.returncode, ref.stdout, ref.stderr))
        self.assertEqual(got.stderr, "err\n")
        self.assertFalse((off / "agent-ops/search.jsonl").exists())

    def test_unwritable_state_folder(self):
        for sh in self.each_shell():
            def prepare():
                shutil.rmtree(self.state, ignore_errors=True)
                self.state.mkdir()
                self.state.chmod(0o500)
                self.addCleanup(self.state.chmod, 0o700)
            if os.geteuid() == 0:
                self.skipTest("root writes anywhere")
            self.run_pair(sh, prepare)

    def test_a_directory_at_the_log_path(self):
        for sh in self.each_shell():
            def prepare():
                shutil.rmtree(self.state, ignore_errors=True)
                self.log.mkdir(parents=True)
            self.run_pair(sh, prepare)

    def test_search_log_off_writes_nothing(self):
        for sh in self.each_shell():
            shutil.rmtree(self.state, ignore_errors=True)
            (self.state / "agent-ops").mkdir(parents=True)
            (self.state / "agent-ops/search-log.off").write_text("")
            r = self.go(sh, "search", "x")
            self.assertEqual(r.returncode, 7)
            self.assertFalse(self.log.exists())

    def test_the_shim_sees_the_same_env_argv_and_umask_with_the_log_on_and_off(self):
        self.shim('echo "umask=$(umask)"; printf "arg=%s\\n" "$@"; env | sort\n')
        keep = {k: "KEEP" for k in "d n s x line a p h f sub ts r v".split()}
        for sh in self.each_shell():
            shutil.rmtree(self.state, ignore_errors=True)
            on = self.go(sh, "search", "a b", "--index", "z", env=keep)
            off_dir = self.root / "off2"
            (off_dir / "agent-ops").mkdir(parents=True, exist_ok=True)
            (off_dir / "agent-ops/search-log.off").write_text("")
            off = self.go(sh, "search", "a b", "--index", "z", env=dict(keep, XDG_STATE_HOME=str(off_dir)))
            norm = lambda r: r.stdout.replace(str(off_dir), "STATE").replace(str(self.state), "STATE")
            self.assertEqual(norm(on), norm(off))
            self.assertNotIn("_qmdlog_", on.stdout)
            self.assertTrue(self.log.exists())


class WriteTest(WrapperBase):
    def test_modes_under_two_umasks(self):
        for sh in self.each_shell():
            for umask, parent in (("022", 0o755), ("0", 0o777)):
                shutil.rmtree(self.state, ignore_errors=True)
                state = self.root / "newparent/.local/state"
                shutil.rmtree(self.root / "newparent", ignore_errors=True)
                cmd = "umask %s; exec \"$@\"" % umask
                subprocess.run(["/bin/sh", "-c", cmd, "sh"] + sh + [str(self.wrapper), "search", "x"],
                               env=dict(self.env, XDG_STATE_HOME=str(state)), capture_output=True, timeout=30)
                mode = lambda p: stat.S_IMODE(p.stat().st_mode)
                self.assertEqual(mode(state.parent), parent, umask)
                self.assertEqual(mode(state), parent, umask)
                self.assertEqual(mode(state / "agent-ops"), 0o700)
                self.assertEqual(mode(state / "agent-ops/search.jsonl"), 0o600)

    def test_an_existing_agent_ops_folder_is_left_alone(self):
        for sh in self.each_shell():
            shutil.rmtree(self.state, ignore_errors=True)
            (self.state / "agent-ops").mkdir(parents=True)
            (self.state / "agent-ops").chmod(0o755)
            self.go(sh, "search", "x")
            self.assertEqual(stat.S_IMODE((self.state / "agent-ops").stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(self.log.stat().st_mode), 0o600)

    def test_concurrent_calls_do_not_split_or_interleave_lines(self):
        word = "é" * 290
        args = ["search"] + [word, word, "日" * 200]
        for loc in ("C", "C.utf8"):
            for sh in self.each_shell():
                shutil.rmtree(self.state, ignore_errors=True)
                with ThreadPoolExecutor(20) as ex:
                    list(ex.map(lambda i: self.go(sh, *args, str(i), env=dict(LC_ALL=loc)), range(50)))
                data = self.log.read_bytes()
                rows = data.split(b"\n")
                self.assertEqual(rows.pop(), b"")
                self.assertEqual(len(rows), 50, (loc, sh))
                for row in rows:
                    json.loads(row)
                    self.assertLess(len(row) + 1, 4096)


class FourKilobyteTest(WrapperBase):
    def check(self, sh, args, cwd=None, env=None):
        self.log.unlink(missing_ok=True)
        r = self.go(sh, *args, cwd=cwd, env=env, raw=True)
        self.assertEqual(r.returncode, 7)
        data = self.log.read_bytes()
        self.assertEqual(data.count(b"\n"), 1)
        self.assertLess(len(data), 4096)
        return data

    def test_worst_cases_stay_under_4096_bytes(self):
        long_cwd = self.root / ("ü" * 80 + "/" + "日" * 80 + "/" + "x" * 60)
        long_cwd.mkdir(parents=True)
        cases = {
            "multi-byte cwd and args": (["search"] + ["日" * 290] * 6, long_cwd),
            "5000 empty args": ([""] * 5000, None),
            "5000 quote args": (['"'] * 5000, None),
            "5000-byte first word": (["x" * 5000, "search"], None),
            "escapes and a long arg": (['"\\' * 140] * 5 + ["z" * 290], None),
            "300-character args": (["日" * 300] * 30, None),
        }
        for loc in ("C", "C.utf8"):
            for sh in self.each_shell():
                for name, (args, cwd) in cases.items():
                    with self.subTest(case=name, locale=loc):
                        data = self.check(sh, args, cwd, dict(LC_ALL=loc))
                        json.loads(data)

    def test_raw_invalid_utf8_is_written_as_is_and_is_not_strict_json(self):
        for sh in self.each_shell():
            self.log.unlink(missing_ok=True)
            r = subprocess.run(sh + [str(self.wrapper), "search", b"\xff\xfe bad"], env=self.env, cwd=self.root,
                               capture_output=True, timeout=30)
            self.assertEqual(r.returncode, 7)
            data = self.log.read_bytes()
            self.assertIn(b"\xff\xfe bad", data)
            with self.assertRaises(ValueError):
                json.loads(data)
            self.assertLess(len(data), 4096)


class LabelTest(WrapperBase):
    """The pinned names, each read from that harness's own tool shell (probed 2026-12-08 on the personal Linux host)."""

    PINNED = {"ANTIGRAVITY_AGENT": "agy", "PI_CODING_AGENT": "pi", "CLAUDECODE": "claude"}

    def label(self, sh, **env):
        self.log.unlink(missing_ok=True)
        self.go(sh, "search", "x", env=env)
        return self.lines()[0]["harness"]

    def test_each_pinned_name_alone_gives_its_label(self):
        for sh in self.each_shell():
            for name, label in self.PINNED.items():
                self.assertEqual(self.label(sh, **{name: "1"}), label, name)

    def test_names_that_prove_nothing_give_unknown(self):
        for sh in self.each_shell():
            for name in ("PI_CACHE_RETENTION", "PI_SESSION_ID", "T3CODE_THREAD_ID", "T3CODE_HOME", "CLAUDE_AGENT_SDK_VERSION", "CLAUDE_CODE_SESSION_ID",
                         "CODEX_HOME", "CURSOR_TRACE_ID", "AGY_SHIM_ACTIVE", "ANTIGRAVITY_CONVERSATION_ID"):
                self.assertEqual(self.label(sh, **{name: "1"}), "unknown", name)
            self.assertEqual(self.label(sh, CLAUDECODE=""), "unknown")
            self.assertEqual(self.label(sh), "unknown")

    def test_the_fixed_order_gives_the_right_label_for_the_usual_nestings(self):
        for sh in self.each_shell():
            self.assertEqual(self.label(sh, CLAUDECODE="1", PI_CODING_AGENT="1"), "pi")      # Pi run from Claude Code
            self.assertEqual(self.label(sh, CLAUDECODE="1", ANTIGRAVITY_AGENT="1"), "agy")   # agy run from Claude Code
            self.assertEqual(self.label(sh, CLAUDECODE="1", T3CODE_HOME="x", PI_CACHE_RETENTION="1"), "claude")

    def test_the_fixed_order_mislabels_these_nestings(self):
        """Documented in docs/qmd.md: no harness unsets another's name, so the reverse nestings log the outer one."""
        for sh in self.each_shell():
            self.assertEqual(self.label(sh, PI_CODING_AGENT="1", CLAUDECODE="1"), "pi")      # Claude Code started from Pi (really claude)
            self.assertEqual(self.label(sh, ANTIGRAVITY_AGENT="1", PI_CODING_AGENT="1"), "agy")   # Pi started from agy (really pi)
            self.assertEqual(self.label(sh, ANTIGRAVITY_AGENT="1", CLAUDECODE="1"), "agy")   # Claude Code started from agy (really claude)


class ManagedSetTest(unittest.TestCase):
    def managed(self, profile):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            cfg = Path(tmp) / "chezmoi.yaml"
            cfg.write_text("data:\n  profile: %s\n" % profile)
            r = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--config-format", "yaml",
                                "--destination", str(home), "managed"], capture_output=True, text=True, env=source_tree.chezmoi_env(home),
                               timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        return set(r.stdout.split())

    @unittest.skipUnless(shutil.which("chezmoi"), "no chezmoi")
    def test_the_off_switch_is_managed_on_the_work_profile_only(self):
        want = {".local/state", ".local/state/agent-ops", ".local/state/agent-ops/search-log.off"}  # target paths; the source folders are private_
        self.assertTrue(want <= self.managed("axon-work-computer"))
        for profile in ("personal", "termux"):
            m = self.managed(profile)
            self.assertFalse({p for p in m if p.startswith(".local/state")}, profile)
        self.assertIn(".local/bin/qmd-search-stats", self.managed("personal"))
        self.assertNotIn(".local/bin/qmd-search-stats", self.managed("termux"))


def fake_qmd(root, replies):
    """A QMD_BIN that records its argv (one line per call, in `argv`) and answers by the query word: hit, miss or error."""
    p = root / "fakeqmd"
    p.write_text("""#!/bin/sh
printf '%s\\n' "$*" >> "ROOT/argv"
printf '%s\\n' "$XDG_STATE_HOME" >> "ROOT/xdg"
for a in "$@"; do
  case $a in
    hitword) echo '[{"file":"a.md"}]'; exit 0 ;;
    missword) echo '[]'; exit 0 ;;
    errword) echo 'boom' >&2; exit 1 ;;
    textword) echo 'not json'; exit 0 ;;
  esac
done
echo '[]'
""".replace("ROOT", str(root)))
    p.chmod(0o755)
    return p


class StatsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cwd = self.root / "work"
        self.cwd.mkdir()
        self.real_log = self.root / "state/agent-ops/search.jsonl"

    def rec(self, harness="claude", args=("search", "hitword"), ts="2026-12-07T10:00:00Z", **kw):
        d = dict(ts=ts, harness=harness, cwd=str(self.cwd), sub="search", args=list(args))
        d.update(kw)
        return json.dumps(d)

    def run_stats(self, lines, *, raw=None):
        log = self.root / "log.jsonl"
        log.write_bytes(raw if raw is not None else ("\n".join(lines) + "\n").encode())
        fake = fake_qmd(self.root, None)
        env = dict(os.environ, QMD_BIN=str(fake), XDG_STATE_HOME=str(self.root / "state"))
        return subprocess.run([sys.executable, "-I", str(STATS), "--log", str(log)], env=env, capture_output=True, text=True, timeout=60)

    def test_a_fixture_log(self):
        lines = [
            self.rec("claude", ("search", "hitword")),
            self.rec("claude", ("search", "missword"), ts="2026-12-08T10:00:00Z"),
            self.rec("pi", ("search", "missword"), ts="2026-12-15T10:00:00Z"),
            self.rec("unknown", ("search", "errword")),
            self.rec("agy", ("search", "textword")),
            self.rec("claude", ("search", "hitword"), ts=""),
            self.rec("claude", ("search", "hitword"), ts="not a time"),
            self.rec("claude", ("search", None)),
            self.rec("claude", ("search", "hitword"), args_cut=True),
            self.rec("claude", ("search", "hitword"), cwd=str(self.root / "gone")),
            self.rec("claude", ("search", "bad\ufffdword")),
            json.dumps(dict(ts="2026-12-07T10:00:00Z", harness="claude", cwd="/", sub="refresh", args=["refresh"])),
            "{this is not json",
        ]
        r = self.run_stats(lines)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout
        self.assertTrue(out.startswith("Zero hits are measured against the index as it is now, not as it was when each search ran.\n"))
        self.assertIn("lines: 11 search, 1 other (qmd-refresh and the like), 1 unparseable", out)
        self.assertIn("unknown harness: 9.1% (1 of 11)", out)
        row = {l.split()[0]: l.split() for l in out.splitlines() if l.split() and l.split()[0] in ("claude", "pi", "agy", "unknown", "all")}
        # harness searches replayed zero-hit errors skipped
        self.assertEqual(row["claude"][1:6], ["8", "4", "1", "0", "4"])
        self.assertEqual(row["pi"][1:6], ["1", "1", "1", "0", "0"])
        self.assertEqual(row["agy"][1:6], ["1", "0", "0", "1", "0"])
        self.assertEqual(row["unknown"][1:6], ["1", "0", "0", "1", "0"])
        self.assertIn("replay errors: 28.6% (2 of 7)", out)
        self.assertIn("not replayed (an argument was not logged): 1", out)
        self.assertIn("not replayed (arguments cut): 1", out)
        self.assertIn("not replayed (cwd gone): 1", out)
        self.assertIn("not replayed (invalid UTF-8): 1", out)
        self.assertRegex(out, r"2026-W50\s+\d+")
        self.assertRegex(out, r"2026-W51\s+1")
        self.assertRegex(out, r"no timestamp\s+2")
        # the replay's own log writes went to a scratch folder, never to the real state
        self.assertFalse(self.real_log.exists())

    def test_an_empty_or_missing_log(self):
        r = self.run_stats([], raw=b"")
        self.assertEqual((r.returncode, "no searches logged" in r.stdout), (0, True))
        r = subprocess.run([sys.executable, "-I", str(STATS), "--log", str(self.root / "missing")], capture_output=True, text=True)
        self.assertEqual((r.returncode, "no searches logged" in r.stdout), (0, True))

    def test_zero_hit_share_is_na_when_nothing_replays(self):
        r = self.run_stats([self.rec(args=("search", None))])
        self.assertIn("n/a", r.stdout)

    def test_a_raw_invalid_utf8_line_is_counted_not_replayed(self):
        good = self.rec().encode()
        bad = b'{"ts":"2026-12-07T10:00:00Z","harness":"claude","cwd":"%s","sub":"search","args":["search","\xff\xfe"]}' % str(self.cwd).encode()
        r = self.run_stats(None, raw=good + b"\n" + bad + b"\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("lines: 2 search, 0 other (qmd-refresh and the like), 0 unparseable", r.stdout)
        self.assertIn("not replayed (invalid UTF-8): 1", r.stdout)

    def test_replay_argv(self):
        mod = load_stats()
        fmt = ["--format", "json"]
        cases = [
            (["search", "-c", "notes", "x"], fmt + ["search", "-c", "notes", "x"]),
            (["search", "-n", "5", "x"], fmt + ["search", "-n", "5", "x"]),
            (["--index", "idx", "search", "-c", "notes", "x"], fmt + ["--index", "idx", "search", "-c", "notes", "x"]),
            (["search", "--format", "csv", "x"], fmt + ["search", "x"]),
            (["search", "--format=csv", "x"], fmt + ["search", "x"]),
            (["search", "--", "--format", "x"], fmt + ["search", "--", "--format", "x"]),
        ]
        for args, want in cases:
            self.assertEqual(mod.replay_argv(args), want, args)

    def test_the_replay_runs_with_the_rewritten_argv_and_a_scratch_state_folder(self):
        r = self.run_stats([self.rec(args=("search", "-c", "notes", "--format", "csv", "hitword"))])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.root / "argv").read_text(), "--format json search -c notes hitword\n")
        state = (self.root / "xdg").read_text().strip()
        self.assertNotEqual(state, str(self.root / "state"))


if __name__ == "__main__":
    unittest.main()
