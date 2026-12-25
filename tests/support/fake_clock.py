"""One shared controlled clock for tests whose programs call `sleep` and `date +%s`.

Install a `FakeClock` in a test's `setUp` to put `sleep` and `date` shims first on the child
process's `PATH` without changing any installed product script:

- Auto-advancing (default): `sleep N` (whole or fractional seconds) records `N`, advances the
  millisecond clock immediately, runs an optional `on_sleep` hook, and returns 0. `date +%s`
  reads the same clock. `sleep infinity` / `sleep inf` execs the real `sleep` so signal/kill
  targets block until signalled.
- Paused / stepped (`stepped=True` or `clock.pause()`): `sleep N` records `N`, waits for a
  newline on the tick FIFO (`clock.step()`), then advances the clock and returns. `clock.resume()`
  switches back to auto-advancing and unblocks any waiting sleepers.

Test-owned jobs that need to stay alive until released should block on a `Hold` FIFO
(`read _ < <fifo>`) instead of polling with `sleep`.
"""
import os
import shutil
import time
from pathlib import Path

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
if [ "$ms" -gt 0 ] && [ -f "$CLOCK_DIR/paused" ]; then
  read _ < "$CLOCK_DIR/tick" || exit 1
fi
if [ -f "$CLOCK_DIR/on_sleep" ]; then
  hook="$CLOCK_DIR/on_sleep.run.$$"
  if mv "$CLOCK_DIR/on_sleep" "$hook" 2>/dev/null; then
    sh "$hook"
    rm -f "$hook"
  fi
fi
read cur < "$CLOCK_DIR/clock_ms" 2>/dev/null || cur=0
next=$((cur + ms))
printf '%s\n' "$next" > "$CLOCK_DIR/clock_ms.tmp.$$" && mv "$CLOCK_DIR/clock_ms.tmp.$$" "$CLOCK_DIR/clock_ms"
'''

_DATE_SHIM = r'''#!/bin/sh
CLOCK_DIR={clock_dir}
REAL_DATE={real_date}
if [ "$#" -eq 1 ] && [ "$1" = "+%s" ]; then
  read cur < "$CLOCK_DIR/clock_ms" 2>/dev/null || cur=0
  echo $((cur / 1000))
else
  exec "$REAL_DATE" "$@"
fi
'''

_PY_SITECUSTOMIZE = r'''import os as _os
import time as _time
from pathlib import Path as _Path

_dir_env = _os.environ.get("FAKE_CLOCK_DIR")
if _dir_env:
    _clock_dir = _Path(_dir_env)
    _clock_ms = _clock_dir / "clock_ms"
    _sleeps = _clock_dir / "sleeps"
    _paused = _clock_dir / "paused"
    _tick = _clock_dir / "tick"

    def _fake_sleep(secs):
        ms = max(0, int(round(float(secs) * 1000)))
        with _sleeps.open("a") as fh:
            fh.write(f"{secs}\n")
        if ms > 0 and _paused.exists():
            with _tick.open("r") as fh:
                fh.readline()
        try:
            cur = int(_clock_ms.read_text().strip())
        except (OSError, ValueError):
            cur = 0
        tmp = _clock_dir / f"clock_ms.tmp.{_os.getpid()}"
        tmp.write_text(f"{cur + ms}\n")
        _os.replace(tmp, _clock_ms)

    _time.sleep = _fake_sleep
'''


def _sh_quote(text):
    return "'" + str(text).replace("'", "'\"'\"'") + "'"


class Hold:
    """A FIFO gate that holds a test-owned shell job alive until `release()` without `sleep`."""

    def __init__(self, path):
        self.path = Path(path)
        if not self.path.exists():
            os.mkfifo(self.path)
        self._fd = os.open(self.path, os.O_RDWR)
        self._released = False

    @property
    def cmd(self):
        return f"read _ < {_sh_quote(self.path)}"

    def release(self, count=1):
        if self._fd is None:
            return
        self._released = True
        os.write(self._fd, b"\n" * count)

    def write_text(self, _text=""):
        """Drop-in alias for file-based release markers (`release.write_text("")`)."""
        self.release()

    def close(self):
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None


class FakeClock:
    """Shared PATH-based virtual clock (`sleep` + `date +%s`) for subprocess tests."""

    def __init__(self, root, env=None, *, start=1_000_000, stepped=False, python=False, name="clock"):
        self.root = Path(root)
        self.bin_dir = self.root / f"{name}bin"
        self.state_dir = self.root / f"{name}state"
        self.py_dir = self.root / f"{name}py"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.clock_ms_file = self.state_dir / "clock_ms"
        self.sleeps_file = self.state_dir / "sleeps"
        self.paused_file = self.state_dir / "paused"
        self.on_sleep_file = self.state_dir / "on_sleep"
        self.tick_fifo = self.state_dir / "tick"
        self.clock_ms_file.write_text(f"{int(start) * 1000}\n")
        os.mkfifo(self.tick_fifo)
        self._tick_fd = os.open(self.tick_fifo, os.O_RDWR)
        if stepped:
            self.paused_file.write_text("1\n")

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
        """Also intercept `time.sleep` in Python subprocesses via `sitecustomize.py` on `PYTHONPATH`."""
        self.py_dir.mkdir(parents=True, exist_ok=True)
        (self.py_dir / "sitecustomize.py").write_text(_PY_SITECUSTOMIZE)
        if env is not None:
            prev = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{self.py_dir}:{prev}" if prev else str(self.py_dir)
            env["FAKE_CLOCK_DIR"] = str(self.state_dir)

    def close(self):
        if self._tick_fd is not None:
            try:
                os.close(self._tick_fd)
            finally:
                self._tick_fd = None

    def now_ms(self):
        return int(self.clock_ms_file.read_text().strip())

    def now(self):
        return self.now_ms() // 1000

    def sleeps(self):
        try:
            return [line for line in self.sleeps_file.read_text().splitlines() if line]
        except FileNotFoundError:
            return []

    def sleep_count(self):
        return len(self.sleeps())

    def pause(self):
        self.paused_file.write_text("1\n")

    def is_paused(self):
        return self.paused_file.exists()

    def reset(self, start=1_000_000):
        self.clock_ms_file.write_text(f"{int(start) * 1000}\n")
        self.sleeps_file.unlink(missing_ok=True)
        self.on_sleep_file.unlink(missing_ok=True)
        self.paused_file.unlink(missing_ok=True)

    def resume(self, unblock=32):
        self.paused_file.unlink(missing_ok=True)
        if self._tick_fd is not None and unblock > 0:
            os.write(self._tick_fd, b"\n" * unblock)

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
