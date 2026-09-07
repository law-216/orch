#Requires -Version 5.1
<#
.SYNOPSIS
    Phase 4B M7 -- compile packaging\installer.iss into the Windows
    installer artifact, from the ALREADY-BUILT dist\Orch\ produced by
    build-windows.ps1.

.DESCRIPTION
    Requires Inno Setup 6 (ISCC.exe) to already be installed -- this
    script does not install it. Never bundles a signing step: M7 only
    creates a signing SEAM (see installer.iss's own "SIGNING" comment) --
    this produces an honestly-labeled UNSIGNED private-beta installer.
#>

[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$DistExe = Join-Path $RepoRoot "dist\Orch\Orch.exe"
$IssFile = Join-Path $PSScriptRoot "installer.iss"

if (-not (Test-Path $DistExe)) {
    throw "build-installer.ps1: '$DistExe' not found -- run packaging\build-windows.ps1 first."
}

$IsccPath = $null
$OnPath = Get-Command "ISCC.exe" -ErrorAction SilentlyContinue
if ($OnPath) {
    $IsccPath = $OnPath.Source
}
else {
    $CandidatePaths = @(
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "${env:ProgramFiles}\Inno Setup 6\ISCC.exe",
        "${env:LOCALAPPDATA}\Programs\Inno Setup 6\ISCC.exe"
    )
    $IsccPath = $CandidatePaths | Where-Object { Test-Path $_ } | Select-Object -First 1
}

if (-not $IsccPath) {
    throw "build-installer.ps1: ISCC.exe (Inno Setup 6) was not found on PATH or in the usual install locations. " +
          "Install Inno Setup 6 (https://jrsoftware.org/isinfo.php) and re-run."
}

Write-Host "==> Compiling installer with $IsccPath" -ForegroundColor Cyan
& $IsccPath $IssFile
if ($LASTEXITCODE -ne 0) { throw "ISCC.exe failed with exit code $LASTEXITCODE." }

Write-Host ""
Write-Host "Installer artifact written under packaging\Output\ (see installer.iss's OutputDir)." -ForegroundColor Green
