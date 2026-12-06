# The test library's PowerShell host: one pwsh process that runs many `pwsh -NoProfile [-ExecutionPolicy X] -File SCRIPT ARGS` calls,
# each as a new pwsh -File would, for about a tenth of the CPU of starting pwsh per call. windows_testlib.py starts it and sends calls;
# test_pwsh_host.py holds it to real pwsh -File, case by case.
#
# usage: pwsh -NoProfile -File pwsh_host.ps1 REQUESTS RESULTS   (two FIFOs: one JSON call a line in, one result line out)
# A call is {"argv": [pwsh's arguments], "env": {...}, "cwd": "...", "out": FILE, "err": FILE}; its result is the exit code, followed by
# " dirty" when the call loaded an in-memory assembly (Add-Type -TypeDefinition), which no later call may see: the caller starts a new host.
#
# Each call gets a new runspace (so no variable, function, alias, module or preference survives from one call to the next) on a host
# that shares this console's UI (so output, errors and colours format as -File formats them). Per call: the process environment and
# working folder are set, fd 1 and 2 point at the call's files, the script runs as the pipeline's own command with its errors merged
# into Out-Default, `exit N` comes back through SetShouldExit as it does for -File (ConsoleHost sets the same rethrow flag), a
# terminating error is printed to stderr and exits 1, and a script that ends without `exit` exits 0.
# What one process cannot give: $PID is the host's for every call.
param([string]$Requests, [string]$Results)
$hostSource = @'
using System;
using System.Globalization;
using System.Management.Automation;
using System.Management.Automation.Host;
using System.Runtime.InteropServices;
public static class Fd {
    [DllImport("libc", SetLastError = true)] public static extern int open(string path, int flags, int mode);
    [DllImport("libc", SetLastError = true)] public static extern int fcntl(int fd, int cmd, int arg);
    [DllImport("libc", SetLastError = true)] public static extern int dup2(int a, int b);
    [DllImport("libc", SetLastError = true)] public static extern int close(int fd);
    [DllImport("libc", SetLastError = true)] public static extern int chdir(string path);
    [DllImport("libc", SetLastError = true)] public static extern int setenv(string n, string v, int o);
    [DllImport("libc", SetLastError = true)] public static extern int unsetenv(string n);
}
public class CallHost : PSHost {
    readonly PSHost inner; readonly Guid id = Guid.NewGuid(); public int? Code;
    public CallHost(PSHost inner) { this.inner = inner; }
    public override string Name { get { return inner.Name; } }
    public override Version Version { get { return inner.Version; } }
    public override Guid InstanceId { get { return id; } }
    public override CultureInfo CurrentCulture { get { return inner.CurrentCulture; } }
    public override CultureInfo CurrentUICulture { get { return inner.CurrentUICulture; } }
    public override PSHostUserInterface UI { get { return inner.UI; } }
    public override PSObject PrivateData { get { return inner.PrivateData; } }
    public override void SetShouldExit(int exitCode) { Code = exitCode; }
    public override void EnterNestedPrompt() { throw new NotSupportedException(); }
    public override void ExitNestedPrompt() { throw new NotSupportedException(); }
    public override void NotifyBeginApplication() { }
    public override void NotifyEndApplication() { }
}
'@
# Compiling the C# above costs about 0.5 CPU-s a start; loading it from a dll costs about 0.05. So the first host to start compiles it to a dll
# in the temp folder, named by a hash of the source and the pwsh version (a changed source or pwsh makes a new name, never a stale load), and
# every later host loads that file. The dll is written under a name of its own and renamed into place, so a host never loads a half-written file.
$hostKey = [BitConverter]::ToString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes($hostSource + $PSVersionTable.PSVersion))).Replace('-', '').Substring(0, 16)
$hostDll = Join-Path ([IO.Path]::GetTempPath()) "pwsh-host-$hostKey.dll"
if (-not [IO.File]::Exists($hostDll)) {
    $part = "$hostDll.$PID.part"
    Add-Type -TypeDefinition $hostSource -OutputAssembly $part
    [IO.File]::Move($part, $hostDll, $true)
}
Add-Type -Path $hostDll
$flags = [Reflection.BindingFlags]'NonPublic,Public,Instance'
$iss = [initialsessionstate]::CreateDefault2()
$conOut = [Console]::Out; $conErr = [Console]::Error; $conEnc = [Console]::OutputEncoding; $conIn = [Console]::InputEncoding   # a call may swap them (SetOut): put back after every call
$save1 = [Fd]::fcntl(1, 1030, 3); $save2 = [Fd]::fcntl(2, 1030, 3)   # F_DUPFD_CLOEXEC: no call's child inherits them
function Get-Dynamic { @([AppDomain]::CurrentDomain.GetAssemblies() | Where-Object { $_.IsDynamic -or -not $_.Location }).Count }

$in = [IO.StreamReader]::new($Requests)   # .NET opens with O_CLOEXEC, so no call's child holds either FIFO
$out = [IO.StreamWriter]::new($Results); $out.AutoFlush = $true
while ($null -ne ($line = $in.ReadLine())) {
    $c = ConvertFrom-Json $line -AsHashtable
    foreach ($k in @([Environment]::GetEnvironmentVariables().Keys)) { if (-not $c.env.ContainsKey($k)) { [Environment]::SetEnvironmentVariable($k, [System.Management.Automation.Language.NullString]::Value); [void][Fd]::unsetenv($k) } }
    foreach ($k in $c.env.Keys) { [Environment]::SetEnvironmentVariable($k, $c.env[$k]); [void][Fd]::setenv($k, $c.env[$k], 1) }
    # pwsh puts its own module folders around PSModulePath at start (user, shared, $PSHOME), so each call gets the same
    [void][System.Management.Automation.ModuleIntrinsics].GetMethod('SetModulePath', [Reflection.BindingFlags]'NonPublic,Static').Invoke($null, @())
    [void][Fd]::setenv('PSModulePath', [Environment]::GetEnvironmentVariable('PSModulePath'), 1)
    [void][Fd]::chdir($c.cwd); [Environment]::CurrentDirectory = $c.cwd
    $i = [array]::IndexOf([string[]]$c.argv, '-File')
    # each later argument bound as -File binds it: "-Name" a parameter name, "-Name:value" a name and value, anything else a value
    $cmd = [System.Management.Automation.Runspaces.Command]::new($c.argv[$i + 1], $false, $false)
    foreach ($a in @($c.argv | Select-Object -Skip ($i + 2))) {
        if ($a.Length -gt 1 -and $a[0] -eq '-') {
            $k = $a.IndexOf(':')
            if ($k -lt 0 -or $k -eq $a.Length - 1) { $cmd.Parameters.Add([System.Management.Automation.Runspaces.CommandParameter]::new($a.TrimEnd(':'))) }
            else {
                $val = $a.Substring($k + 1); $b = $false
                if ([bool]::TryParse($val, [ref]$b)) { $val = $b } elseif ($val -eq '$true') { $val = $true } elseif ($val -eq '$false') { $val = $false }
                $cmd.Parameters.Add([System.Management.Automation.Runspaces.CommandParameter]::new($a.Substring(0, $k), $val))
            }
        } else { $cmd.Parameters.Add([System.Management.Automation.Runspaces.CommandParameter]::new([System.Management.Automation.Language.NullString]::Value, $a)) }
    }
    $cmd.MergeMyResults([System.Management.Automation.Runspaces.PipelineResultTypes]::Error, [System.Management.Automation.Runspaces.PipelineResultTypes]::Output)
    $dyn = Get-Dynamic
    $h = [CallHost]::new($Host)
    $rs = [runspacefactory]::CreateRunspace($h, $iss); $rs.Open()
    $ctx = $rs.GetType().GetProperty('ExecutionContext', $flags).GetValue($rs)
    $ctx.GetType().GetProperty('ScriptCommandProcessorShouldRethrowExit', $flags).SetValue($ctx, $true)
    $ps = [powershell]::Create(); $ps.Runspace = $rs
    [void]$ps.Commands.AddCommand($cmd); [void]$ps.AddCommand('Out-Default')
    $o = [Fd]::open($c.out, 577, 420); $e = [Fd]::open($c.err, 577, 420)   # O_WRONLY|O_CREAT|O_TRUNC, 0644
    [Console]::Out.Flush(); [Console]::Error.Flush()
    [void][Fd]::dup2($o, 1); [void][Fd]::dup2($e, 2); [void][Fd]::close($o); [void][Fd]::close($e)
    $rc = 0
    try {
        [void]$ps.Invoke()
        $rc = if ($null -ne $h.Code) { $h.Code } else { 0 }
    } catch {
        $x = $_.Exception
        if ($null -ne $h.Code) { $rc = $h.Code } else {
            $er = if ($x.InnerException -is [System.Management.Automation.IContainsErrorRecord]) { $x.InnerException.ErrorRecord } elseif ($x -is [System.Management.Automation.IContainsErrorRecord]) { $x.ErrorRecord } else { $_ }
            $r0 = $PSStyle.OutputRendering; $PSStyle.OutputRendering = 'Ansi'; [Console]::Error.Write(($er | Out-String)); $PSStyle.OutputRendering = $r0
            $rc = 1
        }
    } finally {
        try { [Console]::Out.Flush(); [Console]::Error.Flush() } catch { }
        $conOut.Flush(); $conErr.Flush()
        [void][Fd]::dup2($save1, 1); [void][Fd]::dup2($save2, 2)
        [Console]::SetOut($conOut); [Console]::SetError($conErr)
        if ([Console]::OutputEncoding.WebName -ne $conEnc.WebName) { [Console]::OutputEncoding = $conEnc }
        if ([Console]::InputEncoding.WebName -ne $conIn.WebName) { [Console]::InputEncoding = $conIn }
        $ps.Dispose(); $rs.Dispose()
    }
    $dirty = if ((Get-Dynamic) -ne $dyn) { ' dirty' } else { '' }
    $out.WriteLine("$rc$dirty")
}
