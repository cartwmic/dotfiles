"""Contract: a call through windows_testlib.PwshHost gives what `pwsh -File` gives, case by case.

Sandbox.run sends every call through one PowerShell process (pwsh_host.ps1) instead of starting pwsh per call. These cases run each
script both ways and compare exit code, stdout and stderr byte for byte: output and error formatting (with colour), `exit N`, a
terminating error, a script that ends on a failing native command, -File's argument binding, environment and working folder (as
PowerShell and its child processes see them), PSModulePath, and state one call could leave for the next (variables, preferences,
functions, aliases, modules, a removed environment variable). $PID is the one known difference: every call through the host has the
host's. A second: after a script swaps the console's writer ([Console]::SetOut), pwsh -File still prints Write-Output to stdout and the
host does not. No script under test swaps it; the batch driver does, and keeps its own output; the call after a swap (k.ps1 then c.ps1)
must match, and does.
"""
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import windows_testlib as wt

SCRIPTS = {
    "a.ps1": 'param($x)\nWrite-Output "a got $x foo=$env:FOO cwd=$((Get-Location).Path)"\nWrite-Host "host line"\n'
             '$global:Leak = 1\nWrite-Error "bad thing"\n[Console]::Error.WriteLine("raw err")\nexit 3\n',
    "b.ps1": 'Write-Output "b leak=$global:Leak foo=$env:FOO bar=$env:BAR"\nsh -c "echo native out; echo native err >&2"\n'
             'Get-ChildItem -Name | Sort-Object\n$r = [pscustomobject]@{ A = 1; B = "two" }\n$r\nthrow "thrown"\n',
    "c.ps1": 'Write-Output ("c " + ($args -join "|"))\nif ($env:FOO) { exit 0 } else { exit 7 }\n',
    "e.ps1": 'param([string]$Name, [switch]$Force, [int]$N = 2)\nWrite-Output "name=$Name force=$Force n=$N rest=$($args -join "|")"\n'
             'Write-Warning "warned"\nWrite-Verbose "verbose" -Verbose\n$PSScriptRoot\n$MyInvocation.MyCommand.Name\nGet-Item nope\n',
    "f.ps1": '$plain = 5\n$ErrorActionPreference = "Stop"\n$global:ProgressPreference = "SilentlyContinue"\n$global:ErrorActionPreference = "Stop"\n'
             'function global:Leaky { 1 }\nSet-Alias -Name lk -Value Get-Date -Scope Global\nImport-Module ScheduledTasks -ErrorAction SilentlyContinue\n'
             'sh -c "exit 4"\n',
    "g.ps1": 'Write-Output "plain=$plain eap=$ErrorActionPreference pp=$ProgressPreference fn=$([bool](Get-Command Leaky -EA SilentlyContinue)) '
             'al=$([bool](Get-Alias lk -EA SilentlyContinue)) mods=$((Get-Module).Name -join ",")"\n',
    "i.ps1": 'Write-Output "mp=$env:PSModulePath cp=$PSCommandPath sr=$PSScriptRoot pwd=$PWD host=$($Host.Name) '
             'enc=$([Console]::OutputEncoding.WebName) oe=$($OutputEncoding.WebName) ev=$ErrorView or=$($PSStyle.OutputRendering)"\n',
    "k.ps1": '[Console]::SetOut([IO.StringWriter]::new())\n[Console]::SetError([IO.StringWriter]::new())\n[Console]::Out.Write("to the swapped writer")\n',
    "n.ps1": 'sh -c "pwd -P"\n(Get-Location).Path\n[Environment]::CurrentDirectory\n',
    "j.ps1": 'sh -c "echo native sees FOO2=`${FOO2-unset}"\nWrite-Output "ps sees [$env:FOO2] $(Test-Path env:FOO2)"\n',
}


class PwshHostContractTest(unittest.TestCase):
    def setUp(self):
        wt.pwsh()
        self.d = Path(tempfile.mkdtemp(prefix="rad-pwsh-contract-"))
        self.addCleanup(__import__("shutil").rmtree, self.d, True)
        for name, text in SCRIPTS.items():
            (self.d / name).write_text(text)
        for w, f in (("w1", "f1"), ("w2", "f2")):
            (self.d / w).mkdir()
            (self.d / w / f).write_text("x")
        mods = self.d / "mods" / "ScheduledTasks"
        mods.mkdir(parents=True)
        (mods / "ScheduledTasks.psm1").write_text("function Get-X { 1 }\n")
        self.base = dict(os.environ, PSModulePath=str(self.d / "mods"))

    def calls(self):
        d, base, f = self.d, self.base, lambda name, *rest: ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(self.d / name), *rest]
        return [
            (f("a.ps1", "one"), dict(base, FOO="1"), d / "w1"),
            (f("b.ps1"), dict(base, BAR="2"), d / "w2"),
            (f("c.ps1", "x y", "z"), dict(base), d / "w1"),
            (f("c.ps1", "q"), dict(base, FOO="9"), d / "w2"),
            (f("e.ps1", "-Name", "bob", "-Force", "-N:5"), dict(base), d / "w1"),
            (f("e.ps1", "pos", "-Force:$false"), dict(base), d / "w2"),
            (f("f.ps1"), dict(base), d / "w1"),
            (f("g.ps1"), dict(base), d / "w1"),
            (f("i.ps1"), dict(base), d / "w2"),
            (f("k.ps1"), dict(base), d / "w1"),
            (f("c.ps1", "after", "k"), dict(base), d / "w1"),
            (f("j.ps1"), dict(base, FOO2="x"), d / "w1"),
            (f("j.ps1"), dict(base), d / "w1"),
            (f("n.ps1"), dict(base), d / "w2"),   # a native child, PowerShell's location and .NET's current folder all see the call's working folder
            (f("n.ps1"), dict(base), d / "w1"),
        ]

    def test_every_call_through_the_host_matches_pwsh_file(self):
        once = self.calls()
        # The `pwsh -File` reference runs share nothing (each has its own script, environment and working folder, and the scripts only read), so
        # they run side by side, and the host starts beside them. Only the host's own calls must run one after another: each leaves state for the next.
        # Four at a time: all 13 at once finished no sooner (6.0 s against 4.8 s) and cost 6 more CPU seconds in runtime start-up contention.
        with ThreadPoolExecutor(max_workers=4) as pool:
            wanted = [pool.submit(subprocess.run, [wt.pwsh(), *argv], env=env, cwd=cwd, capture_output=True, text=True, timeout=120)
                      for argv, env, cwd in once]
            calls = once * 2   # the host runs every case twice: the second round on a host that has already run them all
            host = wt.PwshHost()
            self.addCleanup(host.close)
            got = [host.run([wt.pwsh(), *argv], env, cwd, 120) for argv, env, cwd in calls]
            want = [f.result() for f in wanted] * 2
        for i, (w, g) in enumerate(zip(want, got)):
            with self.subTest(call=i, argv=calls[i][0][4:]):
                self.assertEqual((g.returncode, g.stdout, g.stderr), (w.returncode, w.stdout, w.stderr))

    def test_a_call_that_compiles_a_type_retires_the_host(self):
        (self.d / "h.ps1").write_text('Add-Type -TypeDefinition "public static class RadT1 { public static int V = 1; }"\n[RadT1]::V\n')
        first = wt.PwshHost.get()
        r = wt.Sandbox.run(types_box(self), self.d / "h.ps1", env=self.base, cwd=self.d)
        self.assertEqual((r.returncode, r.stdout), (0, "1\n"), r.stderr)
        self.assertIsNot(wt.PwshHost.get(), first, "a host that compiled a type must not run the next call")

    def test_a_call_past_its_timeout_raises_as_subprocess_run_does_and_the_next_call_gets_a_new_host(self):
        (self.d / "slow.ps1").write_text('Write-Output "started"\n[Console]::Out.Flush()\nStart-Sleep -Seconds 30\n')
        first = wt.PwshHost.get()
        # real-clock: exercise host replacement after a real PowerShell request timeout
        with self.assertRaises(subprocess.TimeoutExpired):
            wt.Sandbox.run(types_box(self), self.d / "slow.ps1", env=self.base, cwd=self.d, timeout=0.5)
        r = wt.Sandbox.run(types_box(self), self.d / "c.ps1", "after", env=dict(self.base, FOO="1"), cwd=self.d)
        self.assertEqual((r.returncode, r.stdout), (0, "c after\n"))
        self.assertIsNot(wt.PwshHost.get(), first)


def types_box(test):
    """Sandbox.run needs only `self.work` for its default folder; these tests pass the folder."""
    return type("Box", (), {"work": test.d})()


if __name__ == "__main__":
    unittest.main()
