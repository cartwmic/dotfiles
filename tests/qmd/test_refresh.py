"""Black-box tests for dot_local/bin/executable_qmd-refresh.

The real script runs as a real process (and the real perl flock). Only qmd and heavy-gate are fakes (first on PATH):
the fake qmd logs its argv and QMD_EMBED_PARALLELISM and can fail, sleep or ignore TERM; the fake heavy-gate logs its argv
and runs the job in the FOREGROUND like the real one (so signal timing is realistic) and can sleep before the job or
delete the embedding model first (cache eviction while waiting). QMD_REFRESH_SCRIPT points the suite at a mutated copy.
The real gate is exercised by hand (PR body), not here.
"""
import fcntl
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from fake_clock import FakeClock, Hold  # noqa: E402
from old_suite import pruned  # noqa: E402
import procscan  # noqa: E402  (finds and signals processes from /proc, with no pkill or ps to start: tests/support/procscan.py)

SCRIPT = Path(os.environ.get("QMD_REFRESH_SCRIPT") or Path(__file__).resolve().parents[2] / "dot_local/bin/executable_qmd-refresh")
AGENT_REFUSE = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_agent-refuse"
MODEL = "hf_ggml-org_embeddinggemma-300M-Q8_0.gguf"

FAKE_QMD = r"""#!/bin/sh
echo "qmd $* | par=${QMD_EMBED_PARALLELISM:-unset}" >> "$FAKE/calls"
pwd -P > "$FAKE/cwd"
cmd=$1
if [ "$cmd" = embed ] && [ -e "${FAKE_DB:-/nonexistent}" ]; then   # what qmd does to the vectors: -f clears them first, then rows are added
  case " $* " in *" -f "*) [ -n "${FAKE_NOCLEAR:-}" ] || sqlite3 "$FAKE_DB" "delete from content_vectors";; esac
  [ -n "${FAKE_NOWRITE:-}" ] || sqlite3 "$FAKE_DB" "insert or replace into content_vectors values ('new$', 0, strftime('%Y-%m-%dT%H:%M:%fZ','now'))"
  rm -f "$FAKE_DB-wal" "$FAKE_DB-shm"   # qmd closes its database cleanly: no sidecar files are left, as on the real index
fi
echo "$cmd ctx=${QMD_EMBED_CONTEXT_SIZE:-unset}" >> "$FAKE/ctx"
if [ "${FAKE_QMD_SLEEP:-}" = "$cmd" ]; then
  [ -z "${FAKE_QMD_DEAF:-}" ] || trap '' TERM
  # an orphan: a TERM-deaf process whose parent has exited (reparented to init), so it is in no process tree under the wrapper
  [ -z "${FAKE_QMD_ORPHAN:-}" ] || ( ( trap '' TERM; exec sh -c 'echo $$ > "$FAKE/orphan.pid.tmp"; mv "$FAKE/orphan.pid.tmp" "$FAKE/orphan.pid"; exec sleep infinity' ) & )
  echo $$ > "$FAKE/qmd.pid.tmp"; mv "$FAKE/qmd.pid.tmp" "$FAKE/qmd.pid"
  if [ -n "${FAKE_QMD_HOLD:-}" ]; then
    read _ < "$FAKE_QMD_HOLD"
  else
    sleep infinity &
    wait
  fi
fi
[ "${FAKE_QMD_FAIL:-}" = "$cmd" ] && exit "${FAKE_QMD_CODE:-3}"
exit 0
"""
FAKE_GATE = r"""#!/bin/sh
echo "heavy-gate $1 $2 $3 $4 $5 | $7 $8 $9" >> "$FAKE/calls"
echo "nice=$("$FAKE_PYTHON" -ISB -c 'import os, sys; print(os.getpriority(os.PRIO_PROCESS, int(sys.argv[1])))' $$)" >> "$FAKE/nice"  # not ps: it prints "-" at the idle class
if [ -n "${FAKE_GATE_SLEEP:-}" ]; then echo $$ > "$FAKE/gate.pid"; exec sleep infinity; fi
[ -z "${FAKE_GATE_EVICT:-}" ] || rm -f "$FAKE_GATE_EVICT"
shift 3
"$@"
"""


FAKE_EXPORT = r"""#!/bin/sh
echo "export cwd=$(pwd -P)" >> "$FAKE/calls"
exit "${FAKE_EXPORT_CODE:-0}"
"""


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def until(cond, secs=10):
    end = time.time() + secs
    while time.time() < end:  # safety-deadline: hang guard for test condition
        if cond():
            return True
        time.sleep(0.05)
    if cond():
        return True
    return False


DEFAULT = object()


class Env:
    def __init__(self, model=True, cleanup=False, embed=True, conf=DEFAULT):
        """The refresh.conf these tests start with. cleanup=False (the default) writes cleanup=off, and embed=True (the default) writes embed=on:
        the refresh-step tests need embed on, because no file or embed=off means update only. cleanup=True writes no file at all (the
        missing-file case: embed off, so no cleanup either); test_cleanup writes its own. conf: the exact text of the file, or None for no file.
        A shared FakeClock is placed first on PATH so the installed qmd-refresh script runs unchanged without real-time sleeps."""
        if conf is DEFAULT:
            conf = None if cleanup else "cleanup=off\nembed=%s\n" % ("on" if embed else "off")
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fake, self.bin, self.home = (self.root / n for n in ("fake", "bin", "home"))
        for d in (self.fake, self.bin, self.home):
            d.mkdir()
        (self.bin / "qmd").write_text(FAKE_QMD)
        (self.bin / "qmd-export").write_text(FAKE_EXPORT)
        (self.bin / "heavy-gate").write_text(FAKE_GATE)
        (self.bin / "agent-refuse").write_text(AGENT_REFUSE.read_text())   # the real one: qmd-refresh refuses through it
        for f in (self.bin / "qmd", self.bin / "heavy-gate", self.bin / "qmd-export", self.bin / "agent-refuse"):
            f.chmod(0o755)
        # The sqlite3 this computer's own PATH finds: in the cluster's test image the one in /usr/bin does not fit the library there and stops, the one in /usr/local/bin works.
        (self.bin / "sqlite3").symlink_to(shutil.which("sqlite3"))
        self.cache = self.root / "cache"
        self.state = self.root / "state"
        self.model = self.cache / "qmd" / "models" / MODEL
        if model:
            self.model.parent.mkdir(parents=True)
            self.model.write_text("x")
        if conf is not None:
            (self.root / "config" / "qmd").mkdir(parents=True)
            (self.root / "config" / "qmd" / "refresh.conf").write_text(conf)
        self.env = dict(os.environ, HOME=str(self.home), FAKE=str(self.fake), FAKE_PYTHON=_sys.executable, FAKE_DB=str(self.cache / "qmd" / "index.sqlite"), XDG_CACHE_HOME=str(self.cache),
                        XDG_STATE_HOME=str(self.state), XDG_CONFIG_HOME=str(self.root / "config"), AGENT_HARNESS_GUARD_LOG=str(self.root / "guard.jsonl"),
                        PATH="%s:/usr/bin:/bin:/usr/sbin:/sbin" % self.bin, QMD_REFRESH_GRACE="1")
        self.clock = FakeClock(self.root, self.env, start=int(time.time()))
        for k in ("QMD_BIN", "QMD_EMBED_PARALLELISM", "QMD_EMBED_MODEL", "QMD_CONFIG_DIR"):
            self.env.pop(k, None)
        self.procs = []

    def popen(self, *args, new_session=False, quiet=False, **env):
        """quiet: the output goes nowhere, for a test that only waits for the exit and never reads it (a full pipe would block the wrapper)."""
        out = subprocess.DEVNULL if quiet else subprocess.PIPE
        p = subprocess.Popen(["/bin/sh", str(SCRIPT), *args], env=dict(self.env, **env), text=True,
                             stdout=out, stderr=out, start_new_session=new_session)
        self.procs.append(p)
        return p

    def run(self, *args, **env):
        p = self.popen(*args, **env)
        self.out, self.err = p.communicate(timeout=60)
        return p.returncode

    def run_with(self, cmd, code):
        return self.run(FAKE_QMD_FAIL=cmd, FAKE_QMD_CODE=str(code))

    def qmd_pid(self, secs=10):
        f = self.fake / "qmd.pid"
        self.assert_started = until(f.exists, secs)
        return int(f.read_text()) if f.exists() else None

    @property
    def calls(self):
        f = self.fake / "calls"
        return f.read_text().splitlines() if f.exists() else []

    @property
    def qmd_calls(self):
        return [c for c in self.calls if c.startswith("qmd")]

    @property
    def ctx_calls(self):
        f = self.fake / "ctx"
        return f.read_text().splitlines() if f.exists() else []

    @property
    def index(self):
        return self.cache / "qmd" / "index.sqlite"

    @property
    def ectx(self):
        return self.state / "qmd-refresh" / "embed-context"

    def make_index(self, vectors):
        """A qmd index file as far as qmd-refresh looks at it: a content_vectors table with that many rows."""
        self.index.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(str(self.index))
        db.execute("pragma journal_mode=wal")   # as qmd's index is; once closed it has no -wal/-shm, and sqlite3 -readonly then fails to open it
        db.execute("create table content_vectors (hash text, seq integer, embedded_at text)")
        db.executemany("insert into content_vectors values (?, 0, '2020-01-01T00:00:00.000Z')", [("h%d" % i,) for i in range(vectors)])
        db.commit()
        db.close()

    def rows_in_index(self):
        db = sqlite3.connect(str(self.index))
        try:
            return db.execute("select count(*) from content_vectors").fetchone()[0]
        finally:
            db.close()

    @property
    def stamp(self):
        return self.state / "qmd-refresh" / "last-success"

    @property
    def lockfile(self):
        return self.state / "qmd-refresh" / "lock"

    def cleanup(self):
        self.clock.resume()
        for p in self.procs:
            if p.poll() is None:
                p.kill()
        for pid in procscan.with_environment("FAKE=%s" % self.fake):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        pid = self.fake / "qmd.pid"
        if pid.exists():
            try:
                os.kill(int(pid.read_text()), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass
        procscan.kill_matching(str(self.root))
        for p in self.procs:
            for stream in (p.stdout, p.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=5)
        self.clock.close()
        self.tmp.cleanup()


class Base(unittest.TestCase):
    def make(self, **kw):
        e = Env(**kw)
        self.addCleanup(e.cleanup)
        return e

    def setUp(self):
        self.e = self.make()


class RefreshTest(Base):
    def test_update_then_embed_in_one_gate_call_with_the_low_memory_flags(self):
        self.assertEqual(self.e.run(), 0, self.e.err)
        gate = [c for c in self.e.calls if c.startswith("heavy-gate")]
        self.assertEqual(gate, ["heavy-gate --wait 7200 -- sh -c | sh %s embed" % (self.e.bin / "qmd")])
        self.assertEqual((self.e.fake / "nice").read_text().split(), ["nice=10"], "heavy-gate itself runs niced")
        self.assertEqual(self.e.qmd_calls, [
            "qmd update | par=unset",
            "qmd embed --timeout 0 --max-docs-per-batch 50 --max-batch-mb 8 | par=1",
        ])

    def test_both_priority_checks_hold_at_the_idle_class_and_refuse_a_wrong_priority(self):
        # The morning run of the full check is at the idle class. macOS has none: there the same runs are at the normal one.
        idle = (lambda: os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))) if hasattr(os, "SCHED_IDLE") else None
        checks = ["test_cleanup.CleanupTest.test_first_run_ends_the_same_gate_job_with_a_plain_cleanup",
                  "test_refresh.RefreshTest.test_update_then_embed_in_one_gate_call_with_the_low_memory_flags"]
        real = SCRIPT.read_text()
        self.assertEqual(real.count(" nice -n 10 perl "), 1)
        for start, seen in ((" nice -n 10 perl ", None), (" nice -n 5 perl ", "nice=5"), (" perl ", "nice=0")):
            with self.subTest(start=start):
                wrapper = self.e.root / "wrapper"
                wrapper.write_text(real.replace(" nice -n 10 perl ", start))
                done = subprocess.run([_sys.executable, "-B", "-m", "unittest", *checks], cwd=Path(__file__).parent, env={**os.environ, "QMD_REFRESH_SCRIPT": str(wrapper)},
                                      preexec_fn=idle, capture_output=True, text=True, timeout=120)
                self.assertIn("Ran 2 tests", done.stderr)
                self.assertEqual(done.returncode == 0, seen is None, done.stderr)
                if seen:
                    self.assertEqual(done.stderr.count("['%s'] != ['nice=10']" % seen), 2, done.stderr)

    def test_success_writes_the_stamp_and_status_reads_it(self):
        self.assertEqual(self.e.run(), 0)
        self.assertRegex(self.e.stamp.read_text(), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ok: update \+ embed\n$")
        self.assertEqual(self.e.run("status"), 0)
        self.assertIn("ok: update + embed", self.e.out)
        self.assertNotIn("running now", self.e.out, "the lock file stays but is not held")

    def test_status_before_any_refresh(self):
        self.assertEqual(self.e.run("status"), 0)
        self.assertIn("never refreshed", self.e.out)
        self.assertEqual(self.e.calls, [])

    def test_wait_is_passed_to_the_gate(self):
        self.assertEqual(self.e.run("--wait", "90"), 0)
        self.assertTrue(any(c.startswith("heavy-gate --wait 90 -- ") for c in self.e.calls))
        self.assertEqual(self.e.run("--wait=15"), 0)
        self.assertTrue(any(c.startswith("heavy-gate --wait 15 -- ") for c in self.e.calls))

    def test_bad_arguments(self):
        for args in (["--wait", "soon"], ["--wait"], ["--bogus"], ["now"]):
            self.assertEqual(self.e.run(*args), 2, args)
        self.assertEqual(self.e.calls, [])
        self.assertEqual(self.e.run("--help"), 0)
        self.assertIn("usage: qmd-refresh", self.e.out)

    def test_no_embed_runs_update_only(self):
        self.assertEqual(self.e.run("--no-embed"), 0)
        self.assertEqual(self.e.qmd_calls, ["qmd update | par=unset"])
        self.assertTrue(any(" sh %s noembed " % (self.e.bin / "qmd") in c + " " for c in self.e.calls))
        self.assertIn("ok: update\n", self.e.stamp.read_text())

    def test_dry_run_runs_nothing(self):
        self.assertEqual(self.e.run("--dry-run"), 0)
        self.assertEqual(self.e.calls, [])
        self.assertFalse(self.e.state.exists(), "no lock, no stamp")
        self.assertIn("--timeout 0 --max-docs-per-batch 50 --max-batch-mb 8", self.e.out)
        self.assertIn("QMD_EMBED_PARALLELISM=1", self.e.out)

    def test_update_failure_skips_embed_keeps_the_status_and_the_old_stamp(self):
        self.assertEqual(self.e.run(), 0)
        old = self.e.stamp.read_text()
        (self.e.fake / "calls").unlink()
        self.assertEqual(self.e.run_with("update", 7), 7)
        self.assertEqual(self.e.qmd_calls, ["qmd update | par=unset"])
        self.assertEqual(self.e.stamp.read_text(), old)
        self.assertIn("failed with status 7", self.e.err)

    def test_embed_failure_is_reported_and_not_stamped(self):
        self.assertEqual(self.e.run_with("embed", 4), 4)
        self.assertFalse(self.e.stamp.exists())

    def test_qmd_bin_overrides_path(self):
        alt = self.e.root / "alt-qmd"
        alt.write_text('#!/bin/sh\necho alt "$@" >> "$FAKE/calls"\n')
        alt.chmod(0o755)
        self.assertEqual(self.e.run("--no-embed", QMD_BIN=str(alt)), 0)
        self.assertIn("alt update", self.e.calls)

    def test_missing_tools(self):
        (self.e.bin / "qmd").unlink()
        self.assertEqual(self.e.run(), 127)
        self.assertIn("qmd not found", self.e.err)
        e = self.make()
        (e.bin / "heavy-gate").unlink()
        self.assertEqual(e.run(), 127)
        self.assertIn("heavy-gate not found", e.err)

    def test_falls_back_to_the_mise_shim(self):
        (self.e.bin / "qmd").unlink()
        shim = self.e.home / ".local/share/mise/shims"
        shim.mkdir(parents=True)
        (shim / "qmd").write_text('#!/bin/sh\necho shim "$@" >> "$FAKE/calls"\n')
        (shim / "qmd").chmod(0o755)
        self.assertEqual(self.e.run("--no-embed"), 0, self.e.err)
        self.assertIn("shim update", self.e.calls)


class EmbedContextTest(Base):
    """QMD 2.8.3 embeds only the last 512-token batch of a chunk of 511+ tokens (tobi/qmd#897). QMD_EMBED_CONTEXT_SIZE=506
    makes it clip the input instead, but vectors made earlier stay wrong until `qmd embed -f`."""

    FORCE = "qmd embed -f --timeout 0 --max-docs-per-batch 50 --max-batch-mb 8 | par=1"
    PLAIN = "qmd embed --timeout 0 --max-docs-per-batch 50 --max-batch-mb 8 | par=1"

    def test_the_embed_job_sees_the_context_size_and_update_does_not_need_it(self):
        self.assertEqual(self.e.run(), 0, self.e.err)
        self.assertEqual(self.e.ctx_calls, ["update ctx=unset", "embed ctx=506"])

    def test_a_context_size_in_the_callers_environment_is_overridden(self):
        self.assertEqual(self.e.run(QMD_EMBED_CONTEXT_SIZE="4096"), 0)
        self.assertEqual(self.e.ctx_calls, ["update ctx=4096", "embed ctx=506"])

    def test_no_index_yet_means_every_vector_is_made_with_it(self):
        self.assertEqual(self.e.run(), 0)
        self.assertEqual(self.e.ectx.read_text().strip(), "506")
        self.assertNotIn("NOTE", self.e.err)
        self.e.run("status")
        self.assertIn("made with QMD_EMBED_CONTEXT_SIZE=506", self.e.out)

    def test_the_test_index_is_a_wal_database_without_sidecar_files(self):
        """The precondition that made `sqlite3 -readonly` fail on the real index (#85 left a re-embed unconfirmed), and a guard against bringing it back."""
        self.e.make_index(3)
        self.assertFalse(Path(str(self.e.index) + "-wal").exists() or Path(str(self.e.index) + "-shm").exists())
        # macOS's sqlite3 cannot open such a database with -readonly (the bug); the Linux one in CI can, so the script is also
        # checked statically: no read-only open anywhere.
        self.assertNotIn("sqlite3 -readonly", SCRIPT.read_text())
        out = subprocess.run(["sqlite3", str(self.e.index), "pragma journal_mode"], capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "wal")

    def test_an_index_without_vectors_counts_as_new(self):
        self.e.make_index(0)
        self.assertEqual(self.e.run(), 0)
        self.assertEqual(self.e.ectx.read_text().strip(), "506")
        self.assertNotIn("NOTE", self.e.err)

    def test_an_index_that_has_vectors_from_before_is_flagged_not_redone(self):
        self.e.make_index(3)
        self.e.run("status")
        self.assertIn("may predate QMD_EMBED_CONTEXT_SIZE=506", self.e.out)
        self.assertEqual(self.e.run(), 0)
        self.assertEqual(self.e.qmd_calls[-1], self.PLAIN, "never -f on its own")
        self.assertIn("NOTE", self.e.err)
        self.assertIn("qmd-refresh --reembed", self.e.err)
        self.assertFalse(self.e.ectx.exists(), "unknown vectors are not blessed")
        self.assertEqual(self.e.run(), 0)
        self.assertIn("NOTE", self.e.err, "and it keeps saying so")
        self.e.run("status")
        self.assertIn("may predate", self.e.out)

    def test_reembed_forces_one_full_embed_and_records_it(self):
        self.e.make_index(3)
        self.assertEqual(self.e.run("--reembed"), 0, self.e.err)
        self.assertEqual(self.e.qmd_calls, ["qmd update | par=unset", self.FORCE])
        self.assertEqual(self.e.ctx_calls[-1], "embed ctx=506")
        self.assertEqual(self.rows("embedded_at < '2021'"), 0, "the old vectors are gone")
        self.assertEqual(self.e.ectx.read_text().strip(), "506")
        self.assertNotIn("NOTE", self.e.err)
        self.assertEqual(self.e.run(), 0)
        self.assertEqual(self.e.qmd_calls[-1], self.PLAIN, "the next run is a plain one")
        self.assertNotIn("NOTE", self.e.err)

    def rows(self, where="1"):
        db = sqlite3.connect(str(self.e.index))
        try:
            return db.execute("select count(*) from content_vectors where " + where).fetchone()[0]
        finally:
            db.close()

    def test_an_interrupted_reembed_after_the_clear_is_finished_by_a_plain_run_without_clearing_again(self):
        self.e.make_index(3)
        self.assertEqual(self.e.run("--reembed", FAKE_QMD_FAIL="embed", FAKE_QMD_CODE="9"), 9)
        self.assertRegex(self.e.ectx.read_text().strip(), r"^reembed \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.000Z$")
        self.assertEqual(self.rows("embedded_at < '2021'"), 0, "the fake cleared the old rows before failing")
        self.assertFalse(self.e.stamp.exists())
        self.e.run("status")
        self.assertIn("full re-embed was started", self.e.out)
        (self.e.fake / "calls").unlink()
        self.assertEqual(self.e.run(), 0)
        self.assertEqual(self.e.qmd_calls, ["qmd update | par=unset", self.PLAIN])
        self.assertEqual(self.e.ectx.read_text().strip(), "506")
        self.assertNotIn("NOTE", self.e.err)

    def test_a_forced_run_that_failed_before_clearing_is_not_certified_by_the_next_plain_run(self):
        self.e.make_index(3)
        self.assertEqual(self.e.run("--reembed", FAKE_QMD_FAIL="embed", FAKE_QMD_CODE="9", FAKE_NOCLEAR="1"), 9)
        self.assertEqual(self.rows("embedded_at < '2021'"), 3, "nothing was cleared")
        self.assertEqual(self.e.run(), 0)
        self.assertIn("NOTE", self.e.err)
        self.assertTrue(self.e.ectx.read_text().startswith("reembed "), "still not confirmed")
        self.e.run("status")
        self.assertIn("not confirmed", self.e.out)
        self.assertEqual(self.e.run("--reembed"), 0)
        self.assertEqual(self.e.ectx.read_text().strip(), "506", "a real re-embed does confirm it")
        self.assertEqual(self.rows("embedded_at < '2021'"), 0)

    def test_a_forced_run_that_exits_zero_without_clearing_is_not_certified(self):
        """qmd returns 0 without embedding when another embed holds its own lock (cli/qmd.js, before the clear)."""
        self.e.make_index(3)
        self.assertEqual(self.e.run("--reembed", FAKE_NOCLEAR="1", FAKE_NOWRITE="1"), 0)
        self.assertIn("NOTE", self.e.err)
        self.assertTrue(self.e.ectx.read_text().startswith("reembed "))
        self.assertEqual(self.rows("embedded_at < '2021'"), 3)

    def test_reembed_without_the_model_clears_nothing(self):
        e = self.make(model=False)
        e.make_index(3)
        self.assertEqual(e.run("--reembed"), 0)
        self.assertEqual(e.qmd_calls, ["qmd update | par=unset"])
        self.assertFalse(e.ectx.exists())

    def test_reembed_contradicting_no_embed_is_a_usage_error(self):
        self.assertEqual(self.e.run("--reembed", "--no-embed"), 2)
        self.assertEqual(self.e.calls, [])

    def test_reembed_with_another_embed_model_is_ignored(self):
        self.e.make_index(3)
        self.assertEqual(self.e.run("--reembed", QMD_EMBED_MODEL="hf:x/y/z.gguf"), 0)
        self.assertEqual(self.e.qmd_calls, ["qmd update | par=unset"])
        self.assertIn("--reembed ignored", self.e.err)
        self.assertFalse(self.e.ectx.exists())

    def test_dry_run_shows_the_setting_and_the_force_flag(self):
        self.assertEqual(self.e.run("--dry-run", "--reembed"), 0)
        self.assertIn("QMD_EMBED_CONTEXT_SIZE=506", self.e.out)
        self.assertIn("embed -f --timeout 0", self.e.out)
        self.assertEqual(self.e.calls, [])
        self.assertFalse(self.e.state.exists())


class EmbedSwitchTest(Base):
    """embed=on|off in refresh.conf (docs/qmd.md "Embedding switch"): off, or no file, means export and update only."""

    def test_embed_off_runs_export_and_update_only_and_never_checks_the_model(self):
        e = self.make(model=False, embed=False)
        self.assertEqual(e.run(), 0, e.err)
        self.assertEqual(e.qmd_calls, ["qmd update | par=unset"])
        self.assertEqual([c.split(" ")[0] for c in e.calls], ["heavy-gate", "export", "qmd"])
        self.assertTrue(any(" sh %s noembed " % (e.bin / "qmd") in c + " " for c in e.calls))
        self.assertRegex(e.stamp.read_text(), r"ok: update\n$")
        self.assertIn("done: update", e.err)
        self.assertNotIn("embedding model", e.err, "no model message: the model is not looked at")
        self.assertFalse(e.ectx.exists())

    def test_embed_off_with_the_model_on_disk_still_does_not_embed(self):
        e = self.make(embed=False)
        e.make_index(3)
        self.assertEqual(e.run(), 0, e.err)
        self.assertEqual(e.qmd_calls, ["qmd update | par=unset"])
        e.run("status")
        self.assertIn("embed: off", e.out)
        self.assertIn("left as they are", e.out)
        self.assertNotIn("run qmd-refresh --reembed", e.out, "no advice to embed while embed is off")

    def test_no_file_means_embed_off(self):
        e = self.make(cleanup=True)
        self.assertEqual(e.run(), 0, e.err)
        self.assertEqual(e.qmd_calls, ["qmd update | par=unset"])

    def test_embed_on_runs_embed_and_no_embed_still_skips_it(self):
        e = self.make(embed=True)
        self.assertEqual(e.run(), 0, e.err)
        self.assertEqual(len(e.qmd_calls), 2)
        e.run("status")
        self.assertIn("embed: on", e.out)
        e2 = self.make(embed=True)
        self.assertEqual(e2.run("--no-embed"), 0, e2.err)
        self.assertEqual(e2.qmd_calls, ["qmd update | par=unset"])

    def test_reembed_is_refused_whenever_embed_is_off_and_logged(self):
        for label, kw in (("embed=off", dict(embed=False)), ("no file", dict(cleanup=True))):
            e = self.make(**kw)
            e.make_index(3)
            self.assertEqual(e.run("--reembed"), 2, label)
            self.assertEqual(e.calls, [], label)
            self.assertIn("--reembed needs embed=on", e.err, label)
            self.assertEqual(e.err.count("qmd-refresh: "), 1, label)
            self.assertFalse(e.state.exists(), "nothing started: " + label)
            self.assertEqual(e.rows_in_index(), 3, "the vectors are untouched: " + label)
            records = [json.loads(l) for l in (e.root / "guard.jsonl").read_text().splitlines()]
            self.assertEqual([(r["rule"], r["tool"], r["exit"]) for r in records], [("reembed-needs-embed", "qmd-refresh", 2)], label)

    def test_the_dry_run_says_embed_is_off(self):
        e = self.make(embed=False)
        self.assertEqual(e.run("--dry-run"), 0)
        self.assertEqual(e.calls, [])
        self.assertIn("embed: off (embed=on is not in", e.out)
        self.assertNotIn("QMD_EMBED_CONTEXT_SIZE=506 QMD_EMBED_PARALLELISM", e.out)
        self.assertIn("noembed", e.out)


class ExportStepTest(Base):
    def test_export_runs_first_inside_the_same_gate_job(self):
        self.assertEqual(self.e.run(), 0, self.e.err)
        order = [c.split(" ")[0] for c in self.e.calls]
        self.assertEqual(order, ["heavy-gate", "export", "qmd", "qmd"])
        self.assertEqual(len([c for c in self.e.calls if c.startswith("heavy-gate")]), 1)

    def test_no_export_skips_it(self):
        self.assertEqual(self.e.run("--no-export"), 0)
        self.assertFalse(any(c.startswith("export") for c in self.e.calls))
        self.assertEqual(len(self.e.qmd_calls), 2)

    def test_a_failing_export_fails_the_job_before_update(self):
        self.assertEqual(self.e.run(FAKE_EXPORT_CODE="5"), 5)
        self.assertEqual(self.e.qmd_calls, [])
        self.assertFalse(self.e.stamp.exists())

    def test_a_missing_exporter_is_reported_but_not_fatal(self):
        (self.e.bin / "qmd-export").unlink()
        self.assertEqual(self.e.run(), 0, self.e.err)
        self.assertIn("qmd-export not found", self.e.err)
        self.assertEqual(len(self.e.qmd_calls), 2)

    def test_qmd_export_bin_overrides_and_home_bin_is_a_fallback(self):
        (self.e.bin / "qmd-export").unlink()
        alt = self.e.root / "alt-export"
        alt.write_text('#!/bin/sh\necho alt-export >> "$FAKE/calls"\n')
        alt.chmod(0o755)
        self.assertEqual(self.e.run(QMD_EXPORT_BIN=str(alt)), 0, self.e.err)
        self.assertIn("alt-export", self.e.calls)
        hb = self.e.home / ".local/bin"
        hb.mkdir(parents=True)
        (hb / "qmd-export").write_text('#!/bin/sh\necho home-export >> "$FAKE/calls"\n')
        (hb / "qmd-export").chmod(0o755)
        self.assertEqual(self.e.run(), 0, self.e.err)
        self.assertIn("home-export", self.e.calls)

    def test_dry_run_names_the_exporter(self):
        self.assertEqual(self.e.run("--dry-run"), 0)
        self.assertIn("export: %s" % (self.e.bin / "qmd-export"), self.e.out)
        self.assertEqual(self.e.calls, [])


class ModelGuardTest(Base):
    """qmd downloads a missing model by itself and has no offline switch, so the wrapper must not let it try."""

    def assert_update_only(self, e, rc, hint="qmd pull"):
        self.assertEqual(rc, 0, e.err)
        self.assertEqual(e.qmd_calls, ["qmd update | par=unset"])
        self.assertIn(hint, e.err)

    def test_no_model(self):
        e = self.make(model=False)
        self.assert_update_only(e, e.run())
        self.assertIn("ok: update (embed skipped", e.stamp.read_text())

    def test_other_quantization_does_not_count(self):
        e = self.make(model=False)
        d = e.model.parent
        d.mkdir(parents=True)
        (d / "hf_ggml-org_embeddinggemma-300M-Q4_K_M.gguf").write_text("x")
        (d / "hf_ggml-org_embeddinggemma-300M-Q8_0.gguf.etag").write_text("x")
        self.assert_update_only(e, e.run())

    def test_model_evicted_while_waiting_for_the_gate(self):
        self.assert_update_only(self.e, self.e.run(FAKE_GATE_EVICT=str(self.e.model)))

    def config(self, embed):
        cfg = self.e.root / "config" / "qmd"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "index.yml").write_text("collections: {}\nmodels:\n  embed: %s\n  rerank: x\n" % embed)

    def test_a_different_configured_model_means_update_only_even_if_a_file_like_it_exists(self):
        self.config("hf:acme/some-repo/other-Q4.gguf")
        # node-llama-cpp names this file hf_acme_some-repo_other-Q4.gguf; whatever it is called, we must not embed
        for name in ("hf_acme_other-Q4.gguf", "hf_acme_some-repo_other-Q4.gguf"):
            (self.e.model.parent / name).write_text("x")
        self.assert_update_only(self.e, self.e.run(), "pinned")

    def test_the_pinned_model_in_the_config_embeds(self):
        self.config("hf:ggml-org/embeddinggemma-300M-GGUF/embeddinggemma-300M-Q8_0.gguf")
        self.assertEqual(self.e.run(), 0, self.e.err)
        self.assertEqual(len(self.e.qmd_calls), 2)

    def test_quoted_value_and_other_indent_are_read(self):
        cfg = self.e.root / "config" / "qmd"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "index.yml").write_text("models:\n    embed: 'hf:acme/x/y.gguf'\n")
        self.assert_update_only(self.e, self.e.run(), "pinned")

    def test_env_model_means_update_only_whatever_the_config_says(self):
        self.config("hf:ggml-org/embeddinggemma-300M-GGUF/embeddinggemma-300M-Q8_0.gguf")
        self.assert_update_only(self.e, self.e.run(QMD_EMBED_MODEL="hf:acme/repo/env.gguf"), "pinned")

    def test_the_job_runs_in_the_state_dir_so_a_project_local_qmd_config_is_not_picked_up(self):
        work = self.e.root / "work"
        (work / ".qmd").mkdir(parents=True)
        p = subprocess.run(["/bin/sh", str(SCRIPT), "--no-embed"], env=self.e.env, cwd=work, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual((self.e.fake / "cwd").read_text().strip(), str((self.e.state / "qmd-refresh").resolve()))


class StatusPassThroughTest(Base):
    """Only wrapper-made outcomes are reported out of band; a real status is never reinterpreted."""

    def test_real_statuses_survive_and_do_not_stamp(self):
        for cmd in ("update", "embed"):
            for code in (64, 73, 75):
                with self.subTest(cmd=cmd, code=code):
                    self.assertEqual(self.e.run_with(cmd, code), code, self.e.err)
                    self.assertFalse(self.e.stamp.exists())
                    self.assertNotIn("another refresh", self.e.err)
                    self.assertNotIn("skipped", self.e.err)


class LockTest(Base):
    def setUp(self):
        self.e = self.make()

    def hold(self, e):
        """Hold the lock the way a live job does, from a separate process."""
        e.lockfile.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen(["perl", "-e", 'use Fcntl qw(:flock); open(F, ">>", shift); flock(F, LOCK_EX); print "held\\n"; $|=1; <STDIN>',
                                   str(e.lockfile)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (holder.stdin.close(), holder.kill(), holder.wait(), holder.stdout.close()))
        self.assertEqual(holder.stdout.readline().strip(), "held")
        return holder

    def test_held_lock_refuses_and_touches_nothing(self):
        self.hold(self.e)
        self.assertEqual(self.e.run(), 75)
        self.assertIn("another refresh is running", self.e.err)
        self.assertEqual(self.e.qmd_calls, [])
        self.assertFalse(self.e.stamp.exists())
        self.e.run("status")
        self.assertIn("running now", self.e.out)

    def test_a_dead_holder_leaves_nothing_to_clean_up(self):
        holder = self.hold(self.e)
        holder.kill()
        holder.wait()
        self.assertEqual(self.e.run(), 0, self.e.err)

    def test_concurrent_starts_run_exactly_one(self):
        gate = Hold(self.e.fake / "concurrent.hold")
        self.addCleanup(gate.close)
        # Launch all six refreshes together with the lock free so they genuinely race for the lock.
        ps = [self.e.popen(FAKE_QMD_SLEEP="update", FAKE_QMD_HOLD=str(gate.path)) for _ in range(6)]
        self.assertTrue(until(lambda: sum(p.poll() is not None for p in ps) >= 5, 30), "five losers exited 75")
        self.assertIsNotNone(self.e.qmd_pid())
        gate.release(6)
        codes = sorted(p.wait(timeout=60) for p in ps)
        self.assertEqual(codes, [0, 75, 75, 75, 75, 75])
        self.assertEqual(self.e.calls.count("qmd update | par=unset"), 1)

    def test_a_killed_wrapper_does_not_free_the_lock_while_its_job_lives(self):
        gate = Hold(self.e.fake / "orphan.hold")
        self.addCleanup(gate.close)
        p = self.e.popen(FAKE_QMD_SLEEP="embed", FAKE_QMD_HOLD=str(gate.path))
        qpid = self.e.qmd_pid()
        self.assertTrue(self.e.assert_started)
        p.kill()          # SIGKILL: no trap runs, the job is orphaned (it keeps the pipes open, so do not communicate())
        p.wait(timeout=10)
        p.stdout.close()
        p.stderr.close()
        self.assertTrue(alive(qpid))
        self.assertEqual(self.e.run(), 75, "the orphaned job still holds the lock")
        gate.release()
        self.assertTrue(until(lambda: self.e.run() == 0, 15), "free once the whole job is gone")


class SignalTest(Base):
    def setUp(self):
        self.e = self.make()

    def start_embed(self, **env):
        self.e.clock.pause()
        self.addCleanup(self.e.clock.resume)
        p = self.e.popen(FAKE_QMD_SLEEP="embed", **env)
        qpid = self.e.qmd_pid(60)   # waits for the job's pid file: 60 s is a hang guard, a loaded machine can be slow to get the job going
        self.assertTrue(self.e.assert_started, "job never started")
        return p, qpid

    def test_each_signal_stops_the_job_and_frees_the_lock(self):
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(sig=sig.name):
                (self.e.fake / "qmd.pid").unlink(missing_ok=True)
                p, qpid = self.start_embed()   # the embed blocks on sleep infinity: a run that ends did not wait it out
                p.send_signal(sig)
                self.e.clock.resume()
                p.communicate(timeout=60)   # hang guard: a wrapper that waited out the embed fails here, however slow the machine is
                self.assertEqual(p.returncode, 143)
                self.assertTrue(until(lambda: not alive(qpid), 60), "qmd child survived")
                self.assertFalse(self.e.stamp.exists())
                self.assertEqual(self.e.run(), 0, "the lock is free again")
                (self.e.fake / "calls").unlink()
                self.e.stamp.unlink()

    def test_a_job_that_ignores_term_is_killed_after_the_grace_period(self):
        p, qpid = self.start_embed(FAKE_QMD_DEAF="1")
        p.send_signal(signal.SIGTERM)
        self.e.clock.resume()
        _, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 143)
        self.assertTrue(until(lambda: not alive(qpid), 5), "TERM-resistant job survived")
        self.assertIn("sending KILL", err)
        self.assertGreaterEqual(self.e.clock.sleeps().count("0.2"), 5, "grace period elapsed before KILL")

    def test_ctrl_c_reaches_the_whole_foreground_process_group(self):
        """A terminal sends SIGINT to every process of the foreground group, including the wrapper's own sleep."""
        for where, env in (("in the job", dict(FAKE_QMD_SLEEP="embed")), ("in the gate", dict(FAKE_GATE_SLEEP="1"))):
            with self.subTest(where=where):
                (self.e.fake / "qmd.pid").unlink(missing_ok=True)
                self.e.clock.reset(int(time.time()))
                self.e.clock.pause()
                self.addCleanup(self.e.clock.resume)
                p = self.e.popen(new_session=True, **env)
                if where == "in the job":
                    qpid = self.e.qmd_pid()
                    self.assertTrue(self.e.assert_started)
                else:
                    gate = self.e.fake / "gate.pid"
                    self.assertTrue(until(lambda: gate.exists() and gate.read_text().strip()))   # the fake creates the file, then writes the pid: wait for the pid
                    qpid = int(gate.read_text())
                self.assertTrue(until(lambda: self.e.clock.sleep_count() >= 1), "wrapper entered its wait sleep")
                os.killpg(p.pid, signal.SIGINT)
                self.e.clock.resume()
                p.communicate(timeout=30)
                self.assertEqual(p.returncode, 143)
                self.assertTrue(until(lambda: not alive(qpid), 5), "job survived Ctrl-C")
                self.assertEqual([x.name for x in (self.e.state / "qmd-refresh").glob("run.*")], [], "run dir left behind")
                self.assertEqual(self.e.run(), 0, "the lock is free again")
                for n in ("calls", "qmd.pid", "gate.pid"):
                    (self.e.fake / n).unlink(missing_ok=True)
                self.e.stamp.unlink(missing_ok=True)

    def job_pids(self):
        """Every process of the job a test started, whatever its parent or process group: the ones whose environment carries this test's FAKE folder.
        procscan reads /proc/PID/environ; on macOS, where there is no /proc, it reads the `ps eww` line the test read before."""
        return procscan.with_environment("FAKE=%s" % self.e.fake)

    def kill_leftover_job(self):
        """Clears what a failed subtest left of the job: a TERM-deaf process holds the lock and the pipes, and every later
        subtest would then fail on it (a busy lock, exit 75, and a survivor) instead of on its own account. It kills every process of the job, the
        TERM-deaf sleep it started too, and returns when none is left. It runs after a subtest's assertions, so it cannot make one pass, and it
        asserts nothing: it runs in a `finally`, where a failed assertion would hide the one that is being raised. A job it could not clear fails
        the next run's lock check."""
        def clear():
            for pid in self.job_pids():
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            return not self.job_pids()
        until(clear, 5)

    def test_a_signal_at_any_moment_of_startup_leaves_nothing_running(self):
        for stage in ("before_job", "before_setpgrp", "at_job_pid", "in_wait_loop"):
            with self.subTest(stage=stage):
                nice_stub = self.e.bin / "nice"
                try:
                    self.e.clock.reset(int(time.time()))
                    self.e.clock.pause()
                    if stage == "before_setpgrp":
                        # Hold inside nice (after the wrapper forked child=$!, BEFORE perl starts and calls setpgrp), so only killtree/tree-KILL can stop it.
                        nice_stub.write_text('#!/bin/sh\ntrap "" TERM\necho $$ > "$FAKE/nice.pid.tmp"; mv "$FAKE/nice.pid.tmp" "$FAKE/nice.pid"\nsleep infinity & wait\n')
                        nice_stub.chmod(0o755)
                    p = self.e.popen(FAKE_QMD_SLEEP="update", FAKE_QMD_DEAF="1", QMD_REFRESH_GRACE="1", quiet=True)
                    if stage == "before_setpgrp":
                        nice_pid = self.e.fake / "nice.pid"
                        self.assertTrue(until(lambda: nice_pid.exists() and nice_pid.read_text().strip(), 30), "nice child never started")
                        self.assertTrue(until(lambda: self.e.clock.sleep_count() >= 1, 30), "wrapper never entered wait loop")
                    elif stage == "at_job_pid":
                        self.assertIsNotNone(self.e.qmd_pid())
                    elif stage == "in_wait_loop":
                        self.assertIsNotNone(self.e.qmd_pid())
                        self.assertTrue(until(lambda: self.e.clock.sleep_count() >= 1))
                    p.send_signal(signal.SIGTERM)
                    self.e.clock.resume()
                    p.wait(timeout=30)   # the wrapper's exit, not the end of its pipes: a survivor that holds them must fail the assertion below, not a timeout
                    self.assertIn(p.returncode, (143, -signal.SIGTERM))
                    self.assertTrue(until(lambda: not self.job_pids(), 8), "a job process survived: %s" % self.job_pids())
                    nice_stub.unlink(missing_ok=True)
                    self.assertEqual(self.e.run(), 0, "the lock is free again")
                    for n in ("calls", "qmd.pid", "nice.pid"):
                        (self.e.fake / n).unlink(missing_ok=True)
                    self.e.stamp.unlink(missing_ok=True)
                finally:
                    nice_stub.unlink(missing_ok=True)
                    self.e.clock.resume()
                    self.kill_leftover_job()   # after the assertions: a failed subtest leaves nothing running for the next one

    def test_a_ps_that_lists_nothing_does_not_end_the_stop_before_the_kill(self):
        """The stop asks ps whether the job still runs. A ps that failed (no fork to run it, a signal) lists nothing, which read as "nothing runs":
        the stop ended with no KILL, exited, and a TERM-deaf job went on holding the pipes and the lock (the CI flake of this test)."""
        ps = subprocess.run(["sh", "-c", "command -v ps"], capture_output=True, text=True).stdout.strip()
        (self.e.bin / "ps").write_text('#!/bin/sh\n[ -e "$FAKE/failps" ] && exit 1\nexec %s "$@"\n' % ps)
        (self.e.bin / "ps").chmod(0o755)
        try:
            p, qpid = self.start_embed(FAKE_QMD_DEAF="1", quiet=True)
            (self.e.fake / "failps").write_text("x")   # from here every ps lists nothing
            p.send_signal(signal.SIGTERM)
            self.e.clock.resume()
            p.wait(timeout=20)
            self.assertEqual(p.returncode, 143)
            self.assertTrue(until(lambda: not alive(qpid), 5), "the TERM-deaf job survived the stop")
            self.assertTrue(until(lambda: not self.job_pids(), 5), "a process of the job survived the stop: %s" % self.job_pids())
        finally:
            self.e.clock.resume()
            self.kill_leftover_job()

    def test_a_stop_runs_few_commands(self):
        """Every ps and pgrep the stop runs is a fork, and on a loaded machine a fork is slow, so the stop must not run many. It once ran
        a ps per pid over a list that grew every turn, and counted its grace period in turns: a stop took 30 to 50 s (the CI flake)."""
        for n in ("ps", "pgrep"):
            path = subprocess.run(["sh", "-c", "command -v " + n], capture_output=True, text=True).stdout.strip()
            (self.e.bin / n).write_text('#!/bin/sh\necho %s >> "$FAKE/forks"\nexec %s "$@"\n' % (n, path))
            (self.e.bin / n).chmod(0o755)
        forks = self.e.fake / "forks"
        p, qpid = self.start_embed(FAKE_QMD_DEAF="1")
        before = len(forks.read_text().split()) if forks.exists() else 0
        p.send_signal(signal.SIGTERM)
        self.e.clock.resume()
        _, err = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 143)
        self.assertIn("sending KILL", err)
        ran = len(forks.read_text().split()) - before
        self.assertLess(ran, 50, "the stop ran %d ps and pgrep commands (about 25 is normal, over 90 is the old, slow stop)" % ran)
        self.assertTrue(until(lambda: not alive(qpid), 5), "TERM-resistant job survived")

    def test_an_orphaned_job_process_is_stopped_too(self):
        """A process of the job whose parent exited is no longer under the wrapper in the process tree; it must still be stopped.
        This is what the startup race left behind (a process forked while the signal arrived): a TERM-deaf job process holding the pipes."""
        self.e.clock.pause()
        self.addCleanup(self.e.clock.resume)
        p = self.e.popen(FAKE_QMD_SLEEP="update", FAKE_QMD_ORPHAN="1")
        self.assertTrue(until((self.e.fake / "orphan.pid").exists), "the orphan never started")
        opid = int((self.e.fake / "orphan.pid").read_text())
        self.assertTrue(alive(opid))
        p.send_signal(signal.SIGTERM)
        self.e.clock.resume()
        p.communicate(timeout=30)
        self.assertEqual(p.returncode, 143)
        self.assertTrue(until(lambda: not alive(opid), 5), "the orphaned job process survived")
        self.assertEqual(self.e.run(), 0, "the lock is free again")

    def test_signal_while_still_waiting_for_the_gate(self):
        self.e.clock.pause()
        self.addCleanup(self.e.clock.resume)
        p = self.e.popen(FAKE_GATE_SLEEP="1")
        gate = self.e.fake / "gate.pid"
        self.assertTrue(until(lambda: gate.exists() and gate.read_text().strip()))   # the fake creates the file, then writes the pid: wait for the pid
        gpid = int(gate.read_text())
        p.send_signal(signal.SIGTERM)
        self.e.clock.resume()
        p.communicate(timeout=30)
        self.assertEqual(p.returncode, 143)
        self.assertTrue(until(lambda: not alive(gpid), 5), "waiting gate survived")
        self.assertEqual(self.e.qmd_calls, [], "the job never started")
        self.assertEqual(self.e.run(), 0)


if __name__ == "__main__":
    unittest.main()
