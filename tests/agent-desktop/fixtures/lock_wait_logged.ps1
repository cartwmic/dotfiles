$script:desktopSession = 0
function Get-Process {
    param($Name)
    if ($Name -eq 'LogonUI') {
        Add-Content -LiteralPath (Join-Path $env:AD_STUB_STATE 'calls.log') -Value "LogonUI session $script:desktopSession"
        [pscustomobject]@{SessionId=$script:desktopSession}
    }
}
function Start-Sleep { param($Milliseconds) $script:desktopSession = 1 }
