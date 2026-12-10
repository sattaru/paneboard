<#
.SYNOPSIS
  Report whether the Paneboard auto-start shortcut is installed and whether the server answers on 127.0.0.1:8765.
  -TargetFolder checks a different folder (for testing).
#>
[CmdletBinding()]
param([string]$TargetFolder)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '_common.ps1')

$lnk = Join-Path (Get-StartupFolder $TargetFolder) $script:ShortcutName
if (Test-Path -LiteralPath $lnk) {
    Write-Host "Auto-start: INSTALLED ($lnk)"
    $o = Read-DockShortcut $lnk
    Show-DockShortcut $o
    if (-not (Test-Path -LiteralPath $o.Target)) { Write-Host '  WARNING: the shortcut target does not exist. Re-run install-autostart.ps1.' }
} else {
    Write-Host "Auto-start: NOT installed ($lnk does not exist)"
}
if (Test-DockPort) { Write-Host 'Server: ANSWERING on http://127.0.0.1:8765/' } else { Write-Host 'Server: not answering on 127.0.0.1:8765' }
