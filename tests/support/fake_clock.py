"""One shared controlled clock for tests whose programs call shell `sleep`/`date +%s` or Python `time.sleep`/`time.monotonic`/`time.time`/`time.perf_counter`.

Install a `FakeClock` in a test's `setUp` to put `sleep` and `date` shims first on `PATH`
(and optionally `sitecustomize.py` first on `PYTHONPATH` + `FAKE_CLOCK_DIR` for Python
subprocesses and `inproc.run_script`) without changing any installed product script:

- Auto-advancing (default): `sleep N` / `time.sleep(N)` records `N`, appends the millisecond
  delta atomically (`O_APPEND`) to `deltas`, and returns immediately. Shell `date +%s` reads
  `(start_ms + sum(deltas)) // 1000`. Python `time.monotonic()`, `time.time()`,
  `time.perf_counter()`, and their `*_ns` counterparts add `sum(deltas)` to the real clock
  so Python deadline loops finish immediately while kernel blocking timeouts (such as
  `Popen.communicate(timeout=1)` on a hung `sleep infinity` child) still expire normally.
- Paused / stepped (`stepped=True` or `clock.pause()`): sleeps block on a per-generation tick
  FIFO until `clock.step()` or `clock.resume()`. Each `pause()` creates a fresh FIFO, and
  `resume()` unlinks and closes the old FIFO so every waiting sleeper wakes immediately with
  no leftover ticks on a later `pause()`.
- Lock-free clock state: appending to `deltas` needs no lock directory, so concurrent
  processes cannot lose steps, move backwards, or leave a stale lock behind if killed with
  `SIGKILL`.
- One-line real-time opt-out: `with clock.real_time(env, "reason"):` temporarily strips the
  clock shims and `FAKE_CLOCK_DIR` from `env` for a test that genuinely needs real time.

Test-owned jobs that need to stay alive until released should block on a `Hold` FIFO
(`read _ < <fifo>`) instead of polling with `sleep`.
"""
import contextlib
import os
import shutil
import sys
import threading
import time
from pathlib import Path

_SUPPORT_DIR = str(Path(__file__).resolve().parent)

_REAL_TIME_FNS = (
    time.sleep,
    time.monotonic,
    time.monotonic_ns,
    time.time,
    time.time_ns,
    time.perf_counter,
    time.perf_counter_ns,
)
_ACTIVE_CLOCK_DIR = None

_SLEEP_SHIM = r'''#!/bin/sh
CLOCK_DIR={clock_dir}
REAL_SLEEP={real_sleep}
raw=${{1:-0}}
case $raw in
  infinity|inf) exec "$REAL_SLEEP" "$raw" ;;
esac
case $raw in
  *.*)
    sec=${{raw%%.*}}
    frac=${{raw#*.}}000
    frac=${{frac%"${{frac#???}}"}}
    ;;
  *)
    sec=$raw
    frac=000
    ;;
esac
sec=${{sec:-0}}
while [ "${{#sec}}" -gt 1 ] && [ "${{sec#0}}" != "$sec" ]; do sec=${{sec#0}}; done
while [ "${{#frac}}" -gt 1 ] && [ "${{frac#0}}" != "$frac" ]; do frac=${{frac#0}}; done
case $sec$frac in
  *[!0-9]*) ms=0 ;;
  *) ms=$((sec * 1000 + frac)) ;;
esac
printf '%s\n' "$raw" >> "$CLOCK_DIR/sleeps"
if [ "$ms" -gt 0 ]; then
  tf=
  {{ read tf < "$CLOCK_DIR/paused"; }} 2>/dev/null || tf=
  if [ -n "$tf" ]; then
    {{ read _ < "$CLOCK_DIR/$tf"; }} 2>/dev/null || :
  fi
fi
if [ -f "$CLOCK_DIR/on_sleep" ]; then
  hook="$CLOCK_DIR/on_sleep.run.$$"
  if mv "$CLOCK_DIR/on_sleep" "$hook" 2>/dev/null; then
    sh "$hook"
    rm -f "$hook"
  fi
fi
if [ "$ms" -gt 0 ]; then
  printf '%s\n' "$ms" >> "$CLOCK_DIR/deltas"
fi
'''

_DATE_SHIM = r'''#!/bin/sh
CLOCK_DIR={clock_dir}
REAL_DATE={real_date}
if [ "$#" -eq 1 ] && [ "$1" = "+%s" ]; then
  start=0
  {{ read start < "$CLOCK_DIR/start_ms"; }} 2>/dev/null || start=0
  sum=0
  if [ -f "$CLOCK_DIR/deltas" ]; then
    {{
      while IFS= read -r d; do
        case $d in ''|*[!0-9]*) ;; *) sum=$((sum + d)) ;; esac
      done < "$CLOCK_DIR/deltas"
    }} 2>/dev/null || :
  fi
  echo $(((start + sum) / 1000))
else
  exec "$REAL_DATE" "$@"
fi
'''

_PY_SITECUSTOMIZE = '''import os as _os
import sys as _sys

if _os.environ.get("FAKE_CLOCK_DIR"):
    _support = {support_dir!r}
    _added = _support not in _sys.path
    if _added:
        _sys.path.insert(0, _support)
    try:
        import fake_clock as _fc
        _fc._activate_from_env()
    finally:
        if _added:
            try:
                _sys.path.remove(_support)
            except ValueError:
                pass
'''


def _sh_quote(text):
    return "'" + str(text).replace("'", "'\"'\"'") + "'"


def _append_line(path, line):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, (line + "\n").encode("ascii"))
    finally:
        os.close(fd)


def _read_offset_ms(deltas_path):
    try:
        data = deltas_path.read_text(encoding="ascii")
    except OSError:
        return 0
    total = 0
    for tok in data.split():
        try:
            total += int(tok)
        except ValueError:
            pass
    return total


def _apply_python_clock(clock_dir, thread_id=None):
    """Patch Python's `time` clock/sleep functions against `clock_dir` using the raw unpatched originals."""
    cdir = Path(clock_dir)
    deltas = cdir / "deltas"
    sleeps = cdir / "sleeps"
    paused = cdir / "paused"
    orig_sleep, orig_mono, orig_mono_ns, orig_time, orig_time_ns, orig_perf, orig_perf_ns = _REAL_TIME_FNS

    def _on_thread():
        return thread_id is None or threading.get_ident() == thread_id

    def _fake_sleep(secs):
        if not _on_thread():
            return orig_sleep(secs)
        # Keep stdlib subprocess.Popen._wait(timeout=N) on real sleep so Python 3.14's polling
        # fallback neither busy-spins nor pollutes the virtual clock.
        try:
            if sys._getframe(1).f_globals.get("__name__") == "subprocess":
                return orig_sleep(secs)
        except ValueError:
            pass
        val = float(secs)
        ms = max(1, int(round(val * 1000))) if val > 0 else 0
        _append_line(sleeps, str(secs))
        if ms > 0:
            try:
                tf = paused.read_text(encoding="ascii").strip()
            except OSError:
                tf = ""
            if tf:
                try:
                    with open(cdir / tf, "r", encoding="ascii") as fh:
                        fh.readline()
                except OSError:
                    pass
            _append_line(deltas, str(ms))

    time.sleep = _fake_sleep
    time.monotonic = lambda: orig_mono() + (_read_offset_ms(deltas) / 1000.0 if _on_thread() else 0.0)
    time.monotonic_ns = lambda: orig_mono_ns() + (_read_offset_ms(deltas) * 1_000_000 if _on_thread() else 0)
    time.time = lambda: orig_time() + (_read_offset_ms(deltas) / 1000.0 if _on_thread() else 0.0)
    time.time_ns = lambda: orig_time_ns() + (_read_offset_ms(deltas) * 1_000_000 if _on_thread() else 0)
    time.perf_counter = lambda: orig_perf() + (_read_offset_ms(deltas) / 1000.0 if _on_thread() else 0.0)
    time.perf_counter_ns = lambda: orig_perf_ns() + (_read_offset_ms(deltas) * 1_000_000 if _on_thread() else 0)


def _activate_from_env():
    """Called by generated `sitecustomize.py` inside child Python processes."""
    global _ACTIVE_CLOCK_DIR
    clock_dir = os.environ.get("FAKE_CLOCK_DIR")
    if not clock_dir:
        return
    resolved = str(Path(clock_dir).resolve())
    if _ACTIVE_CLOCK_DIR == resolved:
        return
    _apply_python_clock(resolved, thread_id=threading.get_ident())
    _ACTIVE_CLOCK_DIR = resolved


@contextlib.contextmanager
def inproc_clock(clock_dir):
    """Patch Python `time.*` in-process for `inproc.run_script`, safely handling nested calls."""
    global _ACTIVE_CLOCK_DIR
    resolved = str(Path(clock_dir).resolve())
    if _ACTIVE_CLOCK_DIR == resolved:
        yield
        return
    prev_dir = _ACTIVE_CLOCK_DIR
    saved = (
        time.sleep,
        time.monotonic,
        time.monotonic_ns,
        time.time,
        time.time_ns,
        time.perf_counter,
        time.perf_counter_ns,
    )
    _apply_python_clock(resolved, thread_id=threading.get_ident())
    _ACTIVE_CLOCK_DIR = resolved
    try:
        yield
    finally:
        (
            time.sleep,
            time.monotonic,
            time.monotonic_ns,
            time.time,
            time.time_ns,
            time.perf_counter,
            time.perf_counter_ns,
        ) = saved
        _ACTIVE_CLOCK_DIR = prev_dir


class Hold:
    """A FIFO gate that holds a test-owned shell job alive until `release()` without `sleep`."""

    def __init__(self, path):
        self.path = Path(path)
        if not self.path.exists():
            os.mkfifo(self.path)
        self._fd = os.open(self.path, os.O_RDWR)

    @property
    def cmd(self):
        return f"read _ < {_sh_quote(self.path)}"

    def release(self, count=1):
        if self._fd is None:
            return
        os.write(self._fd, b"\n" * count)

    def close(self):
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None


class FakeClock:
    """Shared virtual clock (`sleep` + `date +%s` on PATH, optional Python `sitecustomize.py` on PYTHONPATH)."""

    def __init__(self, root, env=None, *, start=1_000_000, stepped=False, python=False, name="clock"):
        self.root = Path(root)
        self.bin_dir = self.root / f"{name}bin"
        self.state_dir = self.root / f"{name}state"
        self.py_dir = self.root / f"{name}py"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.start_ms_file = self.state_dir / "start_ms"
        self.deltas_file = self.state_dir / "deltas"
        self.sleeps_file = self.state_dir / "sleeps"
        self.paused_file = self.state_dir / "paused"
        self.on_sleep_file = self.state_dir / "on_sleep"
        self._gen = 0
        self._tick_fd = None
        self._tick_path = None
        self.start_ms_file.write_text(f"{int(start) * 1000}\n", encoding="ascii")
        self.deltas_file.write_text("", encoding="ascii")
        if stepped:
            self.pause()

        real_sleep = shutil.which("sleep") or "/bin/sleep"
        real_date = shutil.which("date") or "/bin/date"
        (self.bin_dir / "sleep").write_text(_SLEEP_SHIM.format(
            clock_dir=_sh_quote(self.state_dir), real_sleep=_sh_quote(real_sleep)))
        (self.bin_dir / "date").write_text(_DATE_SHIM.format(
            clock_dir=_sh_quote(self.state_dir), real_date=_sh_quote(real_date)))
        for prog in ("sleep", "date"):
            (self.bin_dir / prog).chmod(0o755)
        if env is not None:
            env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        if python:
            self.install_python(env)

    def install_python(self, env=None):
        """Intercept Python `time.sleep`/`time.monotonic`/`time.time`/`time.perf_counter` in subprocesses and `inproc.run_script`."""
        self.py_dir.mkdir(parents=True, exist_ok=True)
        (self.py_dir / "sitecustomize.py").write_text(_PY_SITECUSTOMIZE.format(support_dir=_SUPPORT_DIR))
        if env is not None:
            prev = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{self.py_dir}:{prev}" if prev else str(self.py_dir)
            env["FAKE_CLOCK_DIR"] = str(self.state_dir)

    @contextlib.contextmanager
    def real_time(self, env, reason):
        """One-line opt-out for a test that genuinely needs real wall-clock time."""
        if not reason or not str(reason).strip():
            raise ValueError("real_time() requires a non-empty reason")
        saved = {k: env.get(k) for k in ("PATH", "PYTHONPATH", "FAKE_CLOCK_DIR")}
        try:
            env["PATH"] = ":".join(p for p in env.get("PATH", "").split(":") if p and p != str(self.bin_dir))
            pyp = ":".join(p for p in env.get("PYTHONPATH", "").split(":") if p and p != str(self.py_dir))
            if pyp:
                env["PYTHONPATH"] = pyp
            else:
                env.pop("PYTHONPATH", None)
            env.pop("FAKE_CLOCK_DIR", None)
            yield
        finally:
            for k, v in saved.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v

    def close(self):
        self.resume()

    def now_ms(self):
        start = int(self.start_ms_file.read_text(encoding="ascii").strip())
        return start + _read_offset_ms(self.deltas_file)

    def now(self):
        return self.now_ms() // 1000

    def advance_cmd(self, seconds):
        """Shell snippet that advances this virtual clock by `seconds` without calling `sleep`."""
        ms = max(1, int(round(float(seconds) * 1000))) if float(seconds) > 0 else 0
        return f"printf '%s\\n' {ms} >> {_sh_quote(self.deltas_file)}"

    def sleeps(self):
        try:
            return [line for line in self.sleeps_file.read_text().splitlines() if line]
        except FileNotFoundError:
            return []

    def sleep_count(self):
        return len(self.sleeps())

    def pause(self):
        """Block later sleeps on a fresh per-generation tick FIFO until `step()` or `resume()`."""
        if self.paused_file.exists() and self._tick_fd is not None:
            return
        self._gen += 1
        name = f"tick.{self._gen}"
        fifo = self.state_dir / name
        os.mkfifo(fifo)
        self._tick_fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
        self._tick_path = fifo
        tmp = self.state_dir / f"paused.tmp.{os.getpid()}"
        tmp.write_text(f"{name}\n", encoding="ascii")
        os.replace(tmp, self.paused_file)

    def is_paused(self):
        return self.paused_file.exists()

    def reset(self, start=1_000_000):
        self.resume()
        pid = os.getpid()
        tmp_start = self.state_dir / f"start_ms.tmp.{pid}"
        tmp_start.write_text(f"{int(start) * 1000}\n", encoding="ascii")
        os.replace(tmp_start, self.start_ms_file)
        tmp_deltas = self.state_dir / f"deltas.tmp.{pid}"
        tmp_deltas.write_text("", encoding="ascii")
        os.replace(tmp_deltas, self.deltas_file)
        self.sleeps_file.unlink(missing_ok=True)
        self.on_sleep_file.unlink(missing_ok=True)

    def resume(self):
        """Switch back to auto-advancing and unblock every sleeper waiting on the current generation FIFO."""
        self.paused_file.unlink(missing_ok=True)
        if self._tick_path is not None:
            self._tick_path.unlink(missing_ok=True)
            self._tick_path = None
        if self._tick_fd is not None:
            try:
                os.close(self._tick_fd)
            finally:
                self._tick_fd = None

    def tick(self, n=1):
        if self._tick_fd is not None and n > 0:
            os.write(self._tick_fd, b"\n" * n)

    def step(self, polls=1, wait_fn=None, done=None):
        """Release `polls` paused sleeps one at a time, waiting for each next sleep (or `done()`)."""
        for _ in range(polls):
            before = self.sleep_count()
            self.tick(1)
            cond = lambda b=before: self.sleep_count() > b or (done is not None and done())
            if wait_fn is not None:
                wait_fn(cond)
            else:
                end = time.monotonic() + 120
                while time.monotonic() < end:  # safety-deadline: hang guard for a stepped clock tick
                    if cond():
                        break
                    time.sleep(0.005)
                else:
                    raise AssertionError("stepped clock did not reach its next sleep")

    def set_on_sleep(self, shell_script):
        self.on_sleep_file.write_text(shell_script)
