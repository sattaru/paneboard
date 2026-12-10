<#
.SYNOPSIS
  Start the Paneboard server at login by adding 'Paneboard server.lnk' to YOUR Startup folder.
.DESCRIPTION
  Current user only. No admin rights, no registry edits, no scheduled tasks.
  -WhatIf        Show the shortcut that would be created and write nothing.
  -TargetFolder  Create the shortcut in this folder instead of the real Startup folder (for testing).
  -PythonPath    Use this python.exe instead of detecting it.
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param([string]$TargetFolder, [string]$PythonPath)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '_common.ps1')

$folder = Get-StartupFolder $TargetFolder
$lnk = Join-Path $folder $script:ShortcutName
$py = Resolve-DockPython $PythonPath
if (-not (Test-Path -LiteralPath $script:ServePy)) { throw "serve.py not found at $script:ServePy" }
$plan = [pscustomobject]@{ Path = $lnk; Target = $py.Target; Arguments = $py.Args; WorkingDirectory = $script:DockRoot; WindowStyle = 7 }

if ($WhatIfPreference) {
    Write-Host "WhatIf: would create $lnk"
    Show-DockShortcut $plan
    Write-Host 'Nothing was written.'
    return
}
if (-not $PSCmdlet.ShouldProcess($lnk, 'Create shortcut')) { return }
if (-not (Test-Path -LiteralPath $folder)) { New-Item -ItemType Directory -Path $folder | Out-Null }
$sh = New-Object -ComObject WScript.Shell
$l = $sh.CreateShortcut($lnk)
$l.TargetPath = $py.Target
$l.Arguments = $py.Args
$l.WorkingDirectory = $script:DockRoot
$l.WindowStyle = 7
$l.Description = 'Starts the Paneboard server (127.0.0.1:8765) when you sign in.'
$l.Save()
Write-Host "Created $lnk"
Show-DockShortcut (Read-DockShortcut $lnk)
Write-Host 'Paneboard will start at your next sign-in. To start it now, run the shortcut once or: python serve.py'
