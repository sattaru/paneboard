<#
.SYNOPSIS
  Remove 'Paneboard server.lnk' from your Startup folder. Touches nothing else and does not stop a running server.
  -WhatIf / -TargetFolder work as in install-autostart.ps1.
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param([string]$TargetFolder)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '_common.ps1')

$lnk = Join-Path (Get-StartupFolder $TargetFolder) $script:ShortcutName
if (-not (Test-Path -LiteralPath $lnk)) { Write-Host "Not installed: $lnk does not exist. Nothing to do."; return }
if ($WhatIfPreference) { Write-Host "WhatIf: would remove $lnk"; Show-DockShortcut (Read-DockShortcut $lnk); return }
if ($PSCmdlet.ShouldProcess($lnk, 'Remove shortcut')) {
    Remove-Item -LiteralPath $lnk
    Write-Host "Removed $lnk"
}
