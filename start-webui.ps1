<#
.SYNOPSIS
    One-click launcher for LLM Worker local Web UI on Windows.
#>
[CmdletBinding()]
param(
    [int]$Port = 0,
    [string]$HostAddr = "127.0.0.1",
    [string]$ConfigPath = "",
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$entryScript = Join-Path $scriptDir "llm_worker.py"
if (-not (Test-Path -LiteralPath $entryScript)) {
    $entryScript = Join-Path $scriptDir "scripts\llm_worker.py"
}
if (-not (Test-Path -LiteralPath $entryScript)) {
    Write-Error "找不到 llm_worker.py（已检查同级目录与 scripts 子目录）: $scriptDir"
    exit 1
}

$pyExe = $null
$pyArgsPrefix = @()
$cmdPython = Get-Command python -ErrorAction SilentlyContinue
if ($cmdPython) {
    $pyExe = $cmdPython.Source
} elseif (Get-Command py -ErrorAction SilentlyContinue) {
    $pyExe = (Get-Command py).Source
    $pyArgsPrefix = @("-3")
} else {
    foreach ($ver in @("Python313", "Python312", "Python311", "Python310")) {
        $cand = Join-Path $env:LocalAppData "Programs\Python\$ver\python.exe"
        if (Test-Path -LiteralPath $cand) { $pyExe = $cand; break }
    }
}

if (-not $pyExe) {
    Write-Error "未找到可用的 Python 3.10+ 解释器。"
    exit 1
}

$uiArgs = @("-X", "utf8", $entryScript, "ui", "--host", $HostAddr, "--port", [string]$Port)
if ($NoBrowser) { $uiArgs += "--no-browser" }
if ($ConfigPath) { $uiArgs += @("--config", $ConfigPath) }

& $pyExe @pyArgsPrefix @uiArgs
exit $LASTEXITCODE
