# Test stand-in for the lock script's 4 s wait (see LockAfterRowsTest): a function named like the cmdlet, which PowerShell prefers, that writes
# the call to the stub task module's call log in order instead of waiting. Nothing locks here, so there is nothing to wait for.
function Start-Sleep { param([Parameter(Position = 0)]$Seconds)
    Add-Content -LiteralPath (Join-Path $env:AD_STUB_STATE 'calls.log') -Value "waited $Seconds s" }
