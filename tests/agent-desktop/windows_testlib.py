"""Shared helpers for test_windows_files.py and test_windows_bridge.py: run the Windows scripts under PowerShell 7 on Linux.

Nothing here touches a real desktop. The scripts run with LOCALAPPDATA, USERPROFILE and HOME pointed at a temp folder, a stub
`ScheduledTasks` module on PSModulePath (the real module exists only on Windows), and stub `curl.exe` and `tar.exe` on PATH.
pwsh must be on PATH (under `mise exec aqua:PowerShell/PowerShell@7.7.0 --` locally; on GitHub's runner it is installed).
A missing pwsh is a failure, never a skip.
"""
import atexit
import base64
import ctypes
import hashlib
import io
import json
import locale
import os
import select
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

# Settings for every pwsh these tests start (a host, a `-File` reference run, a probe). They are inherited, and none changes what a script does.
# TieredPGO=0 stops the .NET runtime adding profiling code to the methods it compiles in a process's first moments, which is most of a short run.
# Telemetry and the update check are start-up work on every start. Measured on the whole tests/agent-desktop suite on the timed machine (3 runs each
# way): pod CPU 62.6 s -> 52.6 s, wall unchanged. On a second, slower node TieredPGO=0 alone gave about 80 percent of that saving.
# TC_CallCountingDelayMs=2710 (hex: 10 000 ms) keeps the runtime from re-compiling hot methods at the fast tier while a process is still starting up: each
# test process and each PowerShell host lives under a minute, and most of its methods are called a few dozen times, so the second compile never pays. The
# value is read as hex by the runtime. Measured on the CI-shaped run (`--split 4`, 4-CPU Linux pod, 248 tests): pod CPU 144-167 s
# (7 runs) -> 127-134 s (3 runs); 30 s and 60 s delays gave the same, so 10 s.
for _name, _value in (("POWERSHELL_TELEMETRY_OPTOUT", "1"), ("POWERSHELL_UPDATECHECK", "Off"), ("DOTNET_TieredPGO", "0"), ("DOTNET_TC_CallCountingDelayMs", "2710")):
    os.environ.setdefault(_name, _value)

REPO = Path(__file__).resolve().parents[2]
WINDOWS = REPO / "windows"
VERSION = "1.3.1"
ASSET = "agent-desktop-v%s-x86_64-pc-windows-msvc.tar.gz" % VERSION
RELEASE = "https://github.com/vercel-labs/agent-desktop/releases/download/v%s" % VERSION
TASK_NAME = "agent-desktop"
EIGHT = ("shot", "windows", "focus", "move", "click", "type", "key", "cursor")

STUB_MODULE = r'''
# Stand-in for the Windows ScheduledTasks module. State lives in $env:AD_STUB_STATE.
# The module is slow to load on Windows (over a second), so the agent-desktop client must never call it: every call is logged
# as "module <Name>" and the bridge tests assert there are none during a call. install.ps1 may use it.
$script:State = $env:AD_STUB_STATE
function Write-Call([string]$Text) { Add-Content -LiteralPath (Join-Path $script:State 'calls.log') -Value $Text }
function New-ScheduledTaskAction { param([string]$Execute, [string]$Argument)
    [pscustomobject]@{ Execute = $Execute; Arguments = $Argument } }
function New-ScheduledTaskPrincipal { param([string]$UserId, [string]$LogonType, [string]$RunLevel)
    [pscustomobject]@{ UserId = $UserId; LogonType = $LogonType; RunLevel = $RunLevel } }
function New-ScheduledTaskTrigger { param([switch]$AtLogOn, [string]$User)
    [pscustomobject]@{ Type = $(if ($AtLogOn) { 'LogOn' } else { 'Other' }); UserId = $User } }
function New-ScheduledTaskSettingsSet { param([string]$MultipleInstances, [switch]$AllowStartIfOnBatteries,
        [switch]$DontStopIfGoingOnBatteries, $ExecutionTimeLimit)
    # the real module reports the limit as an ISO 8601 duration, and zero as PT0S
    $limit = 'PT0S'
    if ($ExecutionTimeLimit -and $ExecutionTimeLimit.TotalSeconds -gt 0) { $limit = 'PT' + [int]$ExecutionTimeLimit.TotalMinutes + 'M' }
    [pscustomobject]@{ MultipleInstances = $MultipleInstances; AllowStartIfOnBatteries = [bool]$AllowStartIfOnBatteries
        DontStopIfGoingOnBatteries = [bool]$DontStopIfGoingOnBatteries; ExecutionTimeLimit = $limit } }
function Register-ScheduledTask { param([string]$TaskName, $Action, $Principal, $Settings, $Trigger, [switch]$Force)
    Write-Call "Register-ScheduledTask $TaskName"
    $task = [pscustomobject]@{ TaskName = $TaskName; Actions = @($Action); Principal = $Principal; Settings = $Settings
        Triggers = @($Trigger | Where-Object { $_ }); HasTrigger = ($null -ne $Trigger) }
    ConvertTo-Json -InputObject $task -Depth 5 | Set-Content -LiteralPath (Join-Path $script:State 'task.json') -Encoding UTF8
    $task
}
function Get-ScheduledTask { [CmdletBinding()] param([string]$TaskName)
    Write-Call "module Get-ScheduledTask"
    $f = Join-Path $script:State 'task.json'
    if (-not (Test-Path -LiteralPath $f)) { Write-Error "No MSFT_ScheduledTask objects found with property 'TaskName' equal to '$TaskName'"; return }
    ConvertFrom-Json (Get-Content -LiteralPath $f -Raw)
}
function Start-ScheduledTask { param([string]$TaskName) Write-Call "module Start-ScheduledTask $TaskName" }
function Unregister-ScheduledTask { param([string]$TaskName, $Confirm) Write-Call "module Unregister-ScheduledTask $TaskName" }
Export-ModuleMember -Function *
'''

# Stand-in for schtasks.exe, which is what the client and install.ps1 use to start and end the task (43 ms against 1.1 s for the
# module). Modes, from AD_STUB_MODE: absent (no such task: /Run and /Query exit 1), none (starts nothing), answer (writes the
# answer to the oldest request at once), registered (runs the action install.ps1 registered as a background worker, as the real
# task does, unless a worker is still running: the task allows one instance).
SCHTASKS_STUB = r'''#!/usr/bin/env python3
import json, os, shlex, subprocess, sys

state = os.environ["AD_STUB_STATE"]
mode = os.environ.get("AD_STUB_MODE", "none")
args = sys.argv[1:]
verb = args[0].lower() if args else ""
name = args[args.index("/TN") + 1] if "/TN" in args else ""

def log(text):
    with open(os.path.join(state, "calls.log"), "a") as f:
        f.write(text + "\n")

def alive(pid):
    try:
        with open("/proc/%d/stat" % pid) as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False

def workers():
    path = os.path.join(state, "workers.pids")
    pids = [int(x) for x in open(path).read().split()] if os.path.exists(path) else []
    return [p for p in pids if alive(p)]

log("schtasks %s %s" % (args[0] if args else "", name))
if verb == "/query":
    if mode == "absent":
        sys.stderr.write("ERROR: The system cannot find the file specified.\n"); sys.exit(1)
    print("TaskName Next Run Time Status"); sys.exit(0)
if verb == "/end":
    for pid in workers():
        os.kill(pid, 9)
    sys.exit(0)
if verb != "/run":
    sys.stderr.write("stub schtasks: unsupported %s\n" % verb); sys.exit(2)
if mode == "absent":
    sys.stderr.write("ERROR: The system cannot find the file specified.\n"); sys.exit(1)
local = os.path.join(os.environ["LOCALAPPDATA"], "agent-desktop")
if mode == "answer":
    requests = sorted(n for n in os.listdir(local) if n.startswith("request-") and n.endswith(".json")) if os.path.isdir(local) else []
    if requests:
        src = os.path.join(local, requests[0])
        with open(src) as f: data = f.read()
        with open(os.path.join(state, "seen-request.json"), "w") as f: f.write(data)
        n = len([x for x in os.listdir(state) if x.startswith("seen-request-")])   # one file per request, in the order they came, for a list of calls run in one go
        with open(os.path.join(state, "seen-request-%04d.json" % n), "w") as f: f.write(data)
        rid = requests[0][len("request-"):-len(".json")]
        answer = {"exit": int(os.environ.get("AD_STUB_EXIT", "0")), "stdout": os.environ.get("AD_STUB_STDOUT", ""), "stderr": os.environ.get("AD_STUB_STDERR", "")}
        tmp = os.path.join(local, "answer-%s.tmp" % rid)
        with open(tmp, "w") as f: json.dump(answer, f)
        os.rename(tmp, os.path.join(local, "answer-%s.json" % rid))
    sys.exit(0)
if mode == "registered":
    if workers():
        log("schtasks ignored: a worker is running (one instance only)"); sys.exit(0)
    with open(os.path.join(state, "task.json")) as f: task = json.load(f)
    action = task["Actions"][0]
    if action["Execute"] != "powershell.exe":
        sys.stderr.write("unexpected task program %s\n" % action["Execute"]); sys.exit(1)
    argline = action["Arguments"].replace("-WindowStyle Hidden ", "")
    env = {k: os.environ[k] for k in ("PATH", "HOME", "USERPROFILE", "LOCALAPPDATA", "USERNAME", "USERDOMAIN", "COMPUTERNAME", "AGENT_DESKTOP_LOCK_PROCESS") if k in os.environ}
    pwsh = None
    for d in os.environ["PATH"].split(os.pathsep):
        if os.path.isfile(os.path.join(d, "pwsh")): pwsh = os.path.join(d, "pwsh"); break
    out = open(os.path.join(state, "worker-output.txt"), "a")
    proc = subprocess.Popen([pwsh] + shlex.split(argline), env=env, cwd=os.environ["AD_STUB_WORKER_CWD"], stdout=out, stderr=out, stdin=subprocess.DEVNULL, start_new_session=True)
    with open(os.path.join(state, "workers.pids"), "a") as f: f.write("%d\n" % proc.pid)
    log("worker started pid-recorded")
sys.exit(0)
'''

CURL_STUB = r'''#!/bin/sh
# stub curl.exe: curl.exe ... -o FILE URL. Serves the files in $AD_STUB_RELEASE by URL basename and logs every call.
out=""; url=""
while [ $# -gt 0 ]; do
  case $1 in
    -o|--output) out=$2; shift 2 ;;
    http*) url=$1; shift ;;
    *) shift ;;
  esac
done
echo "curl $url" >> "$AD_STUB_STATE/calls.log"
src="$AD_STUB_RELEASE/${url##*/}"
[ -f "$src" ] || { echo "curl: (22) 404 $url" >&2; exit 22; }
cp "$src" "$out"
'''

TAR_STUB = r'''#!/bin/sh
echo "tar $*" >> "$AD_STUB_STATE/calls.log"
exec /usr/bin/tar "$@"
'''

REG_STUB = r'''#!/bin/sh
# stub reg.exe for HKCU\Environment: the user PATH value lives in $AD_STUB_STATE/user-path.txt, its kind in user-path.kind
echo "reg $*" >> "$AD_STUB_STATE/calls.log"
case $1 in
  query)
    [ -f "$AD_STUB_STATE/user-path.txt" ] || { echo "ERROR: The system was unable to find the specified registry key or value." >&2; exit 1; }
    kind=REG_EXPAND_SZ; [ -f "$AD_STUB_STATE/user-path.kind" ] && kind=$(cat "$AD_STUB_STATE/user-path.kind")
    printf '\nHKEY_CURRENT_USER\\Environment\n    Path    %s    %s\n\n' "$kind" "$(cat "$AD_STUB_STATE/user-path.txt")" ;;
  add)
    shift
    while [ $# -gt 0 ]; do
      case $1 in
        /t) printf '%s' "$2" > "$AD_STUB_STATE/user-path.kind"; shift 2 ;;
        /d) printf '%s' "$2" > "$AD_STUB_STATE/user-path.txt"; shift 2 ;;
        *) shift ;;
      esac
    done
    echo "The operation completed successfully." ;;
esac
'''

TASKLIST_STUB = r'''#!/bin/sh
# stub tasklist: prints what the real one prints for /FI "IMAGENAME eq LogonUI.exe", from $AD_STUB_TASKLIST (default: no process)
echo "tasklist $*" >> "$AD_STUB_STATE/calls.log"
if [ -n "$AD_STUB_TASKLIST" ]; then
  echo "Image Name                     PID Session Name        Session#    Mem Usage"
  echo "========================= ======== ================ =========== ============"
  echo "$AD_STUB_TASKLIST"
else
  echo "INFO: No tasks are running which match the specified criteria."
fi
'''

CSC_STUB = r'''#!/bin/sh
# stub for csc.exe: records the call and writes the "exe" named by /out: (a text file holding the source it was given).
echo "csc $*" >> "$AD_STUB_STATE/calls.log"
if [ -n "$AD_STUB_CSC_FAIL" ]; then echo "error CS1002: ; expected" ; exit 1; fi
out=""; src=""
for a in "$@"; do
  case "$a" in /out:*) out="${a#/out:}" ;; *.cs) src="$a" ;; esac
done
{ echo "stub client built from"; cat "$src"; } > "$out"
'''

# The compiled client is called in the tests through this shim: the C# source of windows/agent-desktop-client.cs is compiled
# once per test run into a DLL (PowerShell 7 does that with Roslyn), and the shim runs its Run() with the console streams.
CLIENT_SHIM = r'''$ErrorActionPreference = 'Stop'
Add-Type -Path $env:AD_CLIENT_DLL
exit ([AgentDesktopClient]::Run([string[]]$args, [Console]::Out, [Console]::Error))
'''

# Runs many calls in one PowerShell, for calls that are only checked by their exit code and output (a bad call: it is refused before
# anything is written). Each line of CALLS is one call: its arguments, each as "x" and the base64 of its UTF-8 text, separated by spaces.
# The driver runs the call in this process with the console streams captured, and writes one line per call: the exit code, then the base64
# of stdout and of stderr. $env:AD_CLIENT_DLL set: the call goes to the compiled client's Run(); otherwise it runs the script, whose
# `exit` ends only that script when it is run with the call operator.
BATCH_DRIVER = r'''param([string]$Script, [string]$CallsFile, [string]$OutFile)
$ErrorActionPreference = 'Stop'
if ($env:AD_CLIENT_DLL) { Add-Type -Path $env:AD_CLIENT_DLL }
$b64 = { param([string]$t) [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($t)) }
$lines = New-Object Collections.Generic.List[string]
foreach ($line in [IO.File]::ReadAllLines($CallsFile)) {
    $argv = New-Object Collections.Generic.List[string]
    foreach ($cell in ($line -split ' ')) { if ($cell.Length -gt 0) { $argv.Add([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($cell.Substring(1)))) } }
    $so = New-Object IO.StringWriter
    $se = New-Object IO.StringWriter
    [Console]::SetOut($so)
    [Console]::SetError($se)
    $rc = 0
    try {
        $callArgs = $argv.ToArray()
        if ($env:AD_CLIENT_DLL) { $rc = [AgentDesktopClient]::Run($callArgs, $so, $se) }
        else {
            $global:LASTEXITCODE = 0
            $piped = & $Script @callArgs | Out-String
            $so.Write($piped)
            $rc = $global:LASTEXITCODE
        }
    } catch {
        $se.Write([string]$_)
        $rc = 1
    }
    $lines.Add(('{0} {1} {2}' -f $rc, (& $b64 $so.ToString()), (& $b64 $se.ToString())))
}
[IO.File]::WriteAllLines($OutFile, $lines.ToArray())
'''

_client_dll = []


def _start_client_dll():
    folder = Path(tempfile.mkdtemp(prefix="rad-client-"))
    atexit.register(shutil.rmtree, folder, True)
    dll = folder / "AgentDesktopClient.dll"
    env = dict(os.environ, AD_CLIENT_SRC=str(WINDOWS / "agent-desktop-client.cs"), AD_CLIENT_OUT=str(dll))
    proc = subprocess.Popen(
        [pwsh(), "-NoProfile", "-Command",
         "Add-Type -TypeDefinition ([IO.File]::ReadAllText($env:AD_CLIENT_SRC)) -OutputAssembly $env:AD_CLIENT_OUT"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    return dll, proc


def _finish_client_dll(dll, proc):
    stdout, stderr = proc.communicate(timeout=300)
    if proc.returncode != 0 or not dll.exists():
        raise AssertionError("windows/agent-desktop-client.cs does not compile: %s%s" % (stdout, stderr))
    _client_dll.append(dll)


def client_dll():
    """Compile windows/agent-desktop-client.cs once per test process and return the DLL's path."""
    if not _client_dll:
        _finish_client_dll(*_start_client_dll())
    return _client_dll[0]


UI_STUB = r'''#!/bin/sh
# stub for Vercel's agent-desktop.exe: records its argv, one bracketed word per argument, next to itself.
# It reads nothing from the environment, because the scheduled task's environment is not the caller's.
d=$(dirname "$0")
line=""
for a in "$@"; do line="$line [$a]"; done
echo "$line" >> "$d/ui-calls.txt"
echo "stub ui out"
echo "stub ui err" >&2
if [ -f "$d/ui-exit" ]; then exit "$(cat "$d/ui-exit")"; fi
exit 0
'''


def pwsh():
    path = shutil.which("pwsh")
    if not path:
        raise AssertionError("pwsh is not on PATH. Run under: mise exec aqua:PowerShell/PowerShell@7.7.0 -- python3 tests/agent-desktop/test_x.py")
    return path


def executable(path, text):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def release_files(directory, checksum_ok=True):
    """Make a fake Vercel release: the archive with a stub agent-desktop.exe in it, and checksums.txt."""
    directory.mkdir(parents=True, exist_ok=True)
    archive = directory / ASSET
    buf = io.BytesIO()
    data = b"#!/bin/sh\necho vercel stub\n"
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("agent-desktop.exe")
        info.size = len(data)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(data))
    archive.write_bytes(buf.getvalue())
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if not checksum_ok:
        digest = "0" * 64
    other = hashlib.sha256(b"other").hexdigest()
    (directory / "checksums.txt").write_text("%s  agent-desktop-v%s-aarch64-apple-darwin.tar.gz\n%s  %s\n" % (other, VERSION, digest, ASSET))
    return archive


class PwshHost:
    """One pwsh process (tests/agent-desktop/pwsh_host.ps1) that runs `pwsh -NoProfile -File` calls as a new pwsh would, for `Sandbox.run`.

    Starting pwsh costs about 0.7 CPU seconds; a call through the host costs a new runspace. test_pwsh_host.py holds the host to real
    pwsh -File on output, errors, exit codes, argument binding, environment, working folder and state left behind. Each test process (and
    each forked child) has its own host. A call that times out kills the host, as subprocess.run kills pwsh; a call that compiles a type
    (the host reports it) retires the host, so no later call sees the type."""

    _mine = None   # (pid, host): a forked child must not share its parent's host

    @classmethod
    def get(cls):
        if cls._mine is None or cls._mine[0] != os.getpid() or cls._mine[1].proc.poll() is not None:
            cls._mine = (os.getpid(), cls())
        return cls._mine[1]

    @classmethod
    def retire(cls):
        if cls._mine is not None and cls._mine[0] == os.getpid():
            cls._mine[1].close()
            cls._mine = None

    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="rad-pwsh-host-"))
        req, res = self.dir / "requests", self.dir / "results"
        os.mkfifo(req)
        os.mkfifo(res)
        self.log = self.dir / "host.log"
        with open(self.log, "wb") as log:
            self.proc = subprocess.Popen([pwsh(), "-NoProfile", "-File", str(Path(__file__).with_name("pwsh_host.ps1")), str(req), str(res)],
                                         stdout=log, stderr=log, start_new_session=True)
        self.owner = os.getpid()
        end = time.monotonic() + 120
        # safety-deadline: stop if the host never opens the request FIFO
        while True:   # the host opens the requests FIFO first; a host that dies before then must fail the test, not hang it
            try:
                fd = os.open(req, os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError:
                if self.proc.poll() is not None or time.monotonic() > end:
                    self.proc.kill()
                    raise AssertionError("the pwsh host did not start: %s" % self.log.read_text(errors="replace")[-2000:])
                time.sleep(0.02)
        os.set_blocking(fd, True)
        self.req = open(fd, "w", encoding="utf-8")
        self.res = open(res, "rb", buffering=0)
        self.buf = b""
        self.n = 0
        atexit.register(self.close)

    def close(self):
        if os.getpid() != self.owner:   # a forked child's copy: the host is its parent's
            return
        if self.proc.poll() is None:
            try:
                self.req.close()   # end of requests: the host leaves its loop and exits
                self.proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.kill()
                self.proc.wait()
        shutil.rmtree(self.dir, True)

    def _line(self, deadline):
        # safety-deadline: fail if the host never finishes its response
        while b"\n" not in self.buf:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.res], [], [], left)[0]:
                return None
            chunk = os.read(self.res.fileno(), 4096)
            if not chunk:
                raise AssertionError("the pwsh host died: %s" % self.log.read_text(errors="replace")[-2000:])
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode()

    def run(self, argv, env, cwd, timeout):
        self.n += 1
        out, err = self.dir / ("out-%d" % self.n), self.dir / ("err-%d" % self.n)
        self.req.write(json.dumps({"argv": list(argv[1:]), "env": dict(env), "cwd": str(cwd), "out": str(out), "err": str(err)}) + "\n")
        self.req.flush()
        line = self._line(time.monotonic() + timeout)
        enc = locale.getpreferredencoding(False)   # what subprocess.run(text=True) decodes with
        read = lambda f: f.read_text(encoding=enc) if f.exists() else ""
        if line is None:
            self.proc.kill()
            self.proc.wait()
            o, e = read(out), read(err)
            PwshHost.retire()
            raise subprocess.TimeoutExpired(argv, timeout, output=o, stderr=e)
        o, e = read(out), read(err)
        out.unlink(missing_ok=True)
        err.unlink(missing_ok=True)
        if line.endswith(" dirty"):
            PwshHost.retire()
        return subprocess.CompletedProcess(list(argv), int(line.split()[0]), o, e)


class AnswerWorker:
    """A scheduled-task worker that is already running: it takes each request file the moment the client writes it and answers it, as the stub
    schtasks.exe does in its `answer` mode, but without waiting for the client to start the task. The client only starts the task after
    StartAfterMs (300 ms) of no answer, which a batch of calls would otherwise idle through once per call.

    It waits on inotify, not on a clock: the thread sleeps in select() until the kernel says a file moved into the folder. `stop()` wakes it through
    a pipe, ends it, and raises what it hit. Used by `Sandbox.run_many(..., worker=True)`; the answer's exit code, stdout and stderr come from
    AD_STUB_EXIT, AD_STUB_STDOUT and AD_STUB_STDERR in `env`, and the requests are kept as seen-request*.json in the stub's state folder."""
    IN_CLOSE_WRITE, IN_MOVED_TO = 0x8, 0x80

    def __init__(self, box, env):
        libc = ctypes.CDLL(None, use_errno=True)
        self.folder = box.local / "agent-desktop"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.state, self.env = box.state, env
        self.error = None
        self.fd = libc.inotify_init1(os.O_CLOEXEC)
        if self.fd < 0 or libc.inotify_add_watch(self.fd, os.fsencode(str(self.folder)), self.IN_CLOSE_WRITE | self.IN_MOVED_TO) < 0:
            raise OSError(ctypes.get_errno(), "inotify")
        self.wake_r, self.wake_w = os.pipe()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        try:
            while True:
                ready = select.select([self.fd, self.wake_r], [], [])[0]
                if self.wake_r in ready:
                    return
                os.read(self.fd, 65536)
                self._answer_new()
        except BaseException as e:
            self.error = e

    def _answer_new(self):
        for path in sorted(self.folder.glob("request-*.json")):
            rid = path.name[len("request-"):-len(".json")]   # a second-resolution id: calls in one second can share it, so a request is taken by claiming the file
            claimed = self.folder / ("claimed-" + rid)
            try:
                os.rename(path, claimed)   # as the real worker does: the client's later delete of the request then finds nothing
            except OSError:
                continue
            data = claimed.read_text()
            claimed.unlink()
            (self.state / "seen-request.json").write_text(data)
            n = len([x for x in os.listdir(self.state) if x.startswith("seen-request-")])
            (self.state / ("seen-request-%04d.json" % n)).write_text(data)
            tmp = self.folder / ("answer-%s.tmp" % rid)
            tmp.write_text(json.dumps({"exit": int(self.env.get("AD_STUB_EXIT", "0")), "stdout": self.env.get("AD_STUB_STDOUT", ""),
                                       "stderr": self.env.get("AD_STUB_STDERR", "")}))
            os.rename(tmp, self.folder / ("answer-%s.json" % rid))

    def stop(self):
        os.write(self.wake_w, b"x")
        self.thread.join()
        for fd in (self.fd, self.wake_r, self.wake_w):
            os.close(fd)
        if self.error:
            raise self.error


class Sandbox:
    """A throwaway Windows-like home: USERPROFILE, LOCALAPPDATA, stub task module, stub curl.exe and tar.exe."""

    def __init__(self, testcase):
        self.tmp = Path(tempfile.mkdtemp(prefix="rad-win-"))
        testcase.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.local = self.home / "AppData" / "Local"
        self.state = self.tmp / "state"       # the stub task module's state
        self.release = self.tmp / "release"
        self.stubbin = self.tmp / "stubbin"
        self.mods = self.tmp / "modules"
        self.elsewhere = self.tmp / "elsewhere"   # the worker's and the caller's other working folders
        self.work = self.tmp / "work"
        for d in (self.home, self.local, self.state, self.stubbin, self.mods / "ScheduledTasks", self.elsewhere, self.work):
            d.mkdir(parents=True, exist_ok=True)
        (self.mods / "ScheduledTasks" / "ScheduledTasks.psm1").write_text(STUB_MODULE)
        executable(self.stubbin / "curl.exe", CURL_STUB)
        executable(self.stubbin / "tar.exe", TAR_STUB)
        executable(self.stubbin / "reg.exe", REG_STUB)
        executable(self.stubbin / "schtasks.exe", SCHTASKS_STUB)
        executable(self.stubbin / "tasklist", TASKLIST_STUB)
        executable(self.stubbin / "csc.exe", CSC_STUB)
        self.ui_calls = self.tmp / "ui-calls.txt"
        self.ui_exe = self.tmp / "ui-stub.exe"
        executable(self.ui_exe, UI_STUB)
        self.bin = self.home / ".local" / "bin"
        self.vercel = self.home / ".local" / "share" / "agent-desktop" / "vercel"
        self.log = self.local / "agent-desktop" / "agent-desktop.log"
        self.processes = []
        testcase.addCleanup(self.stop_processes)

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_DESKTOP_")}
        env.update(
            HOME=str(self.home), USERPROFILE=str(self.home), LOCALAPPDATA=str(self.local),
            USERNAME="michael", USERDOMAIN="WORKGROUP", COMPUTERNAME="G14",  # USERDOMAIN as an OpenSSH session sets it
            PSModulePath=str(self.mods), AD_STUB_STATE=str(self.state), AD_STUB_RELEASE=str(self.release),
            AD_STUB_WORKER_CWD=str(self.elsewhere), AGENT_DESKTOP_CSC=str(self.stubbin / "csc.exe"), AGENT_DESKTOP_LOCK_PROCESS=self.lock_name,
            PATH=os.pathsep.join([str(self.stubbin), env["PATH"]]),
        )
        env.update(extra)
        return env

    def run(self, script, *args, env=None, cwd=None, timeout=120):
        """Run a script as `pwsh -File` would and return the CompletedProcess (text mode), through the test process's PwshHost."""
        return PwshHost.get().run([pwsh(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), *args],
                                  env or self.env(), cwd or self.work, timeout)

    def run_many(self, script, calls, env=None, cwd=None, client_dll=None, timeout=300, worker=False):
        """Run several calls of a script (or, with `client_dll`, of the compiled client) in ONE PowerShell and return one result per call,
        each with `returncode`, `stdout` and `stderr` as `run()` gives them. For calls checked only by what they print and their exit code;
        a call that must leave a mark on the sandbox, or run alongside a worker, goes through `run()`. `worker=True` answers every request at once
        through an AnswerWorker (for calls whose subject is the request, not the client starting the task)."""
        driver = self.tmp / "batch-driver.ps1"
        if not driver.exists():
            driver.write_text(BATCH_DRIVER)
        enc = lambda text: "x" + base64.b64encode(text.encode("utf-8")).decode("ascii")
        calls_file, out_file = self.tmp / "batch-calls.txt", self.tmp / "batch-out.txt"
        calls_file.write_text("".join(" ".join(enc(a) for a in argv) + "\n" for argv in calls))
        out_file.unlink(missing_ok=True)
        env = dict(env or self.env())
        if client_dll:
            env["AD_CLIENT_DLL"] = str(client_dll)
        answering = AnswerWorker(self, env) if worker else None
        try:
            r = PwshHost.get().run([pwsh(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(driver), str(script), str(calls_file), str(out_file)],
                                   env, cwd or self.work, timeout)
        finally:
            if answering:
                answering.stop()
        if r.returncode != 0 or not out_file.exists():
            raise AssertionError("the batch driver failed (exit %s): %s%s" % (r.returncode, r.stdout, r.stderr))
        results = []
        for line in out_file.read_text().splitlines():
            rc, out, err = line.split(" ")
            dec = lambda cell: base64.b64decode(cell).decode("utf-8")
            results.append(types.SimpleNamespace(returncode=int(rc), stdout=dec(out), stderr=dec(err)))
        if len(results) != len(calls):
            raise AssertionError("the batch driver answered %d of %d calls" % (len(results), len(calls)))
        return results

    def client_shim(self):
        """A script that runs the compiled client (windows/agent-desktop-client.cs) the way the agent-desktop.exe command would."""
        shim = self.tmp / "client-shim.ps1"
        if not shim.exists():
            shim.write_text(CLIENT_SHIM)
        return shim

    def install(self, source=None, **extra):
        """Run windows/install.ps1 (or the copy in `source`) with the release served from self.release."""
        env = self.env(**extra)
        return self.run((source or WINDOWS) / "install.ps1", env=env)

    def fresh_install(self):
        """What `install()` returns on this empty sandbox, without running install.ps1 again.

        install.ps1 on an empty sandbox with the stub release takes about 5 CPU seconds under PowerShell 7 and gives the same files every time,
        except for the sandbox folder in some paths. It runs once per test process, in a template sandbox; each call here copies the template's
        home and stub state into this sandbox and swaps the template's folder for this one in the files that hold it. The template's output is
        returned the same way, so a test reads the same stdout it would have read. Tests of install.ps1's other paths (a second run, another
        source, a failing compiler, a prepared PATH) still call `install()`."""
        template = _install_template()
        old, new = str(template.box.tmp), str(self.tmp)
        for name in ("home", "state"):
            shutil.copytree(template.box.tmp / name, self.tmp / name, symlinks=True, dirs_exist_ok=True)
        for tree in (self.home, self.state):
            for path in tree.rglob("*"):
                if path.is_file() and not path.is_symlink():
                    data = path.read_bytes()
                    if old.encode() in data:
                        path.write_bytes(data.replace(old.encode(), new.encode()))
        return subprocess.CompletedProcess(template.result.args, template.result.returncode,
                                           template.result.stdout.replace(old, new), template.result.stderr.replace(old, new))

    def user_path(self):
        f = self.state / "user-path.txt"
        return f.read_text() if f.exists() else None

    def ui_argv_lines(self):
        return self.ui_calls.read_text().splitlines() if self.ui_calls.exists() else []

    def set_ui_exit(self, code):
        (self.tmp / "ui-exit").write_text(str(code))

    def seen_requests(self):
        """Every request the stub task took, in order (seen-request.json is only the latest)."""
        return [json.loads(p.read_text()) for p in sorted(self.state.glob("seen-request-*.json"))]

    def calls(self):
        f = self.state / "calls.log"
        return f.read_text().splitlines() if f.exists() else []

    def task(self):
        return json.loads((self.state / "task.json").read_text())

    def log_lines(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def state_files(self):
        d = self.local / "agent-desktop"
        return sorted(p.name for p in d.iterdir()) if d.exists() else []

    # This sandbox's own name for the lock screen process (Linux keeps 15 characters): the product looks for AGENT_DESKTOP_LOCK_PROCESS,
    # so a fake lock screen in one test process is not seen by another that runs at the same time (lane K runs this folder too).
    @property
    def lock_name(self):
        return "LogonUI-" + hashlib.sha1(str(self.tmp).encode()).hexdigest()[:7]

    def start_fake_lock_screen(self):
        """A process named LogonUI, which is what Windows runs while the screen is locked."""
        fake = self.tmp / self.lock_name
        shutil.copy("/bin/sleep", fake)
        proc = subprocess.Popen([str(fake), "300"])
        self.processes.append(proc)
        return proc

    def stop_processes(self):
        for proc in self.processes:
            proc.kill()
            proc.wait()
        for pid in self.worker_pids():
            try:
                os.kill(pid, 9)
            except OSError:
                pass

    def worker_pids(self):
        f = self.state / "workers.pids"
        return [int(x) for x in f.read_text().split()] if f.exists() else []

    def live_workers(self):
        out = []
        for pid in self.worker_pids():
            try:
                if Path("/proc/%d/stat" % pid).read_text().rsplit(")", 1)[1].split()[0] != "Z":
                    out.append(pid)
            except OSError:
                pass
        return out

    def count_calls(self, prefix):
        return len([c for c in self.calls() if c.startswith(prefix)])

    def wait_for(self, what, check, timeout=60):
        end = time.monotonic() + timeout
        # safety-deadline: fail if the worker never reaches the expected state
        while time.monotonic() < end:
            got = check()
            if got:
                return got
            time.sleep(0.05)
        raise AssertionError("timed out waiting for " + what)


class _Template:
    """The one install.ps1 run that `Sandbox.fresh_install` copies."""
    pass


_template = []


def _install_template():
    if not _template:
        class Owner:   # no test owns the template: it goes when the process ends
            def addCleanup(self, fn, *args):
                atexit.register(fn, *args)
        t = _Template()
        t.box = Sandbox(Owner())
        release_files(t.box.release)
        t.result = t.box.install()
        if t.result.returncode != 0:
            raise AssertionError("install.ps1 failed on an empty sandbox: %s%s" % (t.result.stdout, t.result.stderr))
        _template.append(t)
    return _template[0]


def prepare_shared():
    """For scripts/ci-par-fork.py's `ci_par_prepare`: compile the client and run the template install once, before a split suite forks its parts,
    so the parts copy them instead of each paying pwsh for both. Starts the compiler subprocess directly (no threads before os.fork()) so both
    pwsh runs overlap without making the parent process multi-threaded."""
    dll_job = None if _client_dll else _start_client_dll()
    try:
        _install_template()
    finally:
        if dll_job is not None:
            _finish_client_dll(*dll_job)


class WindowsTestCase(unittest.TestCase):
    def setUp(self):
        pwsh()   # fails the test, never skips, when PowerShell 7 is missing
