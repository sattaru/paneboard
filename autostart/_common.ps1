# Shared helpers for the Paneboard auto-start scripts. Dot-sourced; not meant to be run alone.
$script:ShortcutName = 'Paneboard server.lnk'
$script:DockRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$script:ServePy = Join-Path $script:DockRoot 'serve.py'

function Get-StartupFolder([string]$TargetFolder) {
    if ($TargetFolder) { return $TargetFolder }
    return [Environment]::GetFolderPath('Startup')
}

function Resolve-DockPython([string]$PythonPath, [int]$Port = 8765) {
    $WhatIfPreference = $false  # module auto-loading must not print WhatIf noise
    # Prefer the Python that currently runs serve.py (owner of the listener on 127.0.0.1:$Port), else the first python on PATH.
    $exe = $null
    if ($PythonPath) { $exe = $PythonPath }
    if (-not $exe) {
        try {
            $line = (netstat -ano -p TCP | Select-String -Pattern ('127\.0\.0\.1:' + $Port + '\s+\S+\s+LISTENING\s+(\d+)') | Select-Object -First 1)
            if ($line) {
                $procId = [int]$line.Matches[0].Groups[1].Value
                $p = Get-Process -Id $procId -ErrorAction Stop
                if ($p.Path -and ($p.Path -match 'python')) { $exe = $p.Path }
            }
        } catch { }
    }
    if (-not $exe) {
        $cmd = Get-Command python.exe -ErrorAction SilentlyContinue | Where-Object { $_.Source -notmatch 'WindowsApps' } | Select-Object -First 1
        if ($cmd) { $exe = $cmd.Source }
    }
    if (-not $exe -or -not (Test-Path -LiteralPath $exe)) { throw 'Python 3 was not found. Install Python 3 or pass -PythonPath.' }
    $dir = Split-Path -Parent $exe
    $w = Join-Path $dir 'pythonw.exe'
    if (Test-Path -LiteralPath $w) { return @{ Target = $w; Args = ('"{0}"' -f $script:ServePy); Hidden = $true; Python = $exe } }
    # No pythonw.exe: run python.exe through a hidden PowerShell window.
    $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $a = '-NoProfile -WindowStyle Hidden -Command "& ''{0}'' ''{1}''"' -f $exe.Replace("'", "''"), $script:ServePy.Replace("'", "''")
    return @{ Target = $ps; Args = $a; Hidden = $false; Python = $exe }
}

function Read-DockShortcut([string]$Path) {
    $sh = New-Object -ComObject WScript.Shell
    $l = $sh.CreateShortcut($Path)
    return [pscustomobject]@{
        Path = $Path; Target = $l.TargetPath; Arguments = $l.Arguments
        WorkingDirectory = $l.WorkingDirectory; WindowStyle = $l.WindowStyle; Description = $l.Description
    }
}

function Show-DockShortcut($o) {
    Write-Host ('  Target:            {0}' -f $o.Target)
    Write-Host ('  Arguments:         {0}' -f $o.Arguments)
    Write-Host ('  Working directory: {0}' -f $o.WorkingDirectory)
    Write-Host ('  Window style:      {0} (7 = minimized, no window for pythonw)' -f $o.WindowStyle)
}

function Test-DockPort([int]$Port = 8765) {
    try {
        $r = Invoke-WebRequest -Uri ('http://127.0.0.1:{0}/index.html' -f $Port) -UseBasicParsing -TimeoutSec 3
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}
