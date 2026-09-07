#Requires -Version 5.1
<#
.SYNOPSIS
    Phase 4B M7 -- deterministic Windows release build for Orch.

.DESCRIPTION
    DETERMINISTIC RELEASE BUILD: this script NEVER packages whatever
    happens to be installed in a developer's ambient/current Python venv
    or global `node_modules`. It creates a FRESH, throwaway Python venv
    under `packaging\.release-venv` (deleted and recreated every run) and
    installs EXACTLY the versions pinned in
    `packaging\requirements-release.lock.txt` (`--no-deps` for `orch`
    itself, so nothing outside that lockfile can sneak in transitively).
    Frontend dependencies are installed via `npm ci` (not `npm install`)
    whenever `web\package-lock.json` exists, so the exact locked
    dependency tree is what actually gets built -- never a resolver
    picking up newer transitive versions.

    This does not produce byte-for-byte reproducible binaries (build
    timestamps, absolute paths, compiler/SDK versions are out of scope) --
    it guarantees every DEPENDENCY VERSION is identical across runs, which
    is what "deterministic" means for this milestone.

    Produces `dist\Orch\` (onedir: `Orch.exe`, `OrchLauncher.exe`, and a
    shared `_internal\` payload including bundled `web\dist`) -- see
    `packaging\orch.spec`.

.PARAMETER SkipFrontend
    Skip the `web/` build step (reuse whatever is already in `web\dist`).
    Only for fast local iteration -- never use this for an actual release
    build; the release build must always build the frontend fresh from
    the locked `package-lock.json`.

.PARAMETER SkipVenvRecreate
    Reuse an existing `packaging\.release-venv` instead of deleting and
    recreating it. Only for fast local iteration against an already-known-
    good venv -- never use this for an actual release build.
#>

[CmdletBinding()]
param(
    [switch]$SkipFrontend,
    [switch]$SkipVenvRecreate
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$PackagingDir = $PSScriptRoot
$VenvDir = Join-Path $PackagingDir ".release-venv"
$LockFile = Join-Path $PackagingDir "requirements-release.lock.txt"
$SpecFile = Join-Path $PackagingDir "orch.spec"
$WebDir = Join-Path $RepoRoot "web"
$DistPath = Join-Path $RepoRoot "dist"
$WorkPath = Join-Path $RepoRoot "build"

function Write-Step($message) {
    Write-Host ""
    Write-Host "==> $message" -ForegroundColor Cyan
}

# ---------------------------------------------------------------------------
# 1. Frontend: `npm ci` (locked tree, never a resolver-driven `npm install`)
#    + a real production build.
# ---------------------------------------------------------------------------

if (-not $SkipFrontend) {
    Write-Step "Building frontend (web/) from locked dependencies"

    $LockJson = Join-Path $WebDir "package-lock.json"
    if (-not (Test-Path $LockJson)) {
        throw "build-windows.ps1: '$LockJson' not found -- a release build requires a committed package-lock.json."
    }

    Push-Location $WebDir
    try {
        npm ci
        if ($LASTEXITCODE -ne 0) { throw "npm ci failed with exit code $LASTEXITCODE." }

        npm run build
        if ($LASTEXITCODE -ne 0) { throw "npm run build failed with exit code $LASTEXITCODE." }
    }
    finally {
        Pop-Location
    }

    $IndexHtml = Join-Path $WebDir "dist\index.html"
    if (-not (Test-Path $IndexHtml)) {
        throw "build-windows.ps1: frontend build did not produce '$IndexHtml'."
    }
}
else {
    Write-Step "Skipping frontend build (-SkipFrontend) -- reusing existing web\dist"
}

# ---------------------------------------------------------------------------
# 2. A fresh, isolated Python venv -- never the developer's ambient one.
# ---------------------------------------------------------------------------

if ((-not $SkipVenvRecreate) -and (Test-Path $VenvDir)) {
    Write-Step "Removing existing release venv"
    Remove-Item -Recurse -Force $VenvDir
}

if (-not (Test-Path $VenvDir)) {
    Write-Step "Creating isolated release venv"
    py -3.13 -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "Creating the release venv failed with exit code $LASTEXITCODE." }
}

$VenvPython = Join-Path $VenvDir "Scripts\python.exe"

Write-Step "Installing pinned release dependencies (packaging\requirements-release.lock.txt)"
& $VenvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw "pip upgrade failed with exit code $LASTEXITCODE." }

& $VenvPython -m pip install --no-cache-dir -r $LockFile
if ($LASTEXITCODE -ne 0) { throw "Installing $LockFile failed with exit code $LASTEXITCODE." }

Write-Step "Installing orch itself (--no-deps -- every real dependency already came from the lockfile above)"
& $VenvPython -m pip install --no-cache-dir --no-deps $RepoRoot
if ($LASTEXITCODE -ne 0) { throw "Installing orch failed with exit code $LASTEXITCODE." }

# ---------------------------------------------------------------------------
# 3. PyInstaller, using ONLY the pinned release venv's interpreter.
# ---------------------------------------------------------------------------

Write-Step "Running PyInstaller (packaging\orch.spec)"
& $VenvPython -m PyInstaller --noconfirm --clean --distpath $DistPath --workpath $WorkPath $SpecFile
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE." }

Write-Step "Build complete: $DistPath\Orch\"
Write-Host "  Orch.exe          -- console CLI"
Write-Host "  OrchLauncher.exe  -- windowed browser-backed launcher"
Write-Host ""
Write-Host "This build is UNSIGNED (see packaging/installer.iss's honest 'unsigned beta build' labeling)." -ForegroundColor Yellow
Write-Host "Next: packaging\build-installer.ps1 to produce the Inno Setup installer artifact." -ForegroundColor Yellow
