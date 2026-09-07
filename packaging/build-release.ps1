#Requires -Version 5.1
<#
.SYNOPSIS
    Phase 4B M8 -- produce a signed release bundle for a given channel.

.DESCRIPTION
    Consumes M7's existing build-windows.ps1 + build-installer.ps1 output
    (does not duplicate their logic): builds the deterministic Windows
    binaries + installer, computes the ACTUAL built installer's sha256/
    size, and (only with -Sign) calls `orch.updater.sign_release` to
    produce a signed release manifest.

    VERSION CONSISTENCY GATE: refuses to proceed if `src/orch/__init__.py`
    (`orch.__version__`) or `packaging/installer.iss` (`MyAppVersion`)
    disagree with `pyproject.toml`'s `[project].version` -- the single
    authoritative source (see this milestone's audit "version drift
    risk"). This is a RELEASE-TIME check, never a runtime one.

    PRIVATE KEY NEVER GENERATED HERE: pass -Sign AND set
    $env:ORCH_RELEASE_SIGNING_KEY_PATH to an externally-provisioned key
    file to actually produce a signed manifest. Without -Sign, this is a
    dry run that only builds binaries/the installer and reports the
    hash/size that WOULD be signed -- every developer can run this without
    ever touching real signing material.

    NEVER PUBLISHES ANYTHING: this script only writes local files under
    packaging\Output\. Hosting/publishing the artifact and manifest
    publicly is a deliberate, separate, later step (see this milestone's
    plan) -- never performed by this script.

.PARAMETER Channel
    stable | beta | dev -- which channel this release's signed manifest
    declares (see `orch.updater.channels`).

.PARAMETER KeyId
    The `key_id` this signature should be verified under (see
    `orch.updater.trust_root.TRUSTED_UPDATE_KEYS`). Must already be a key
    id real installed Orch builds trust, or the manifest will be signed
    but no installed Orch will accept it -- that is intentional friction
    for key rotation (see this milestone's plan, "key rotation seam").

.PARAMETER Sign
    Actually invoke `orch.updater.sign_release` (requires
    $env:ORCH_RELEASE_SIGNING_KEY_PATH). Without this switch, the script
    builds + computes hash/size and prints what WOULD be signed, but
    writes no manifest.

.PARAMETER SkipBuild
    Reuse whatever is already in dist\Orch\ / packaging\Output\ instead of
    rebuilding -- only for fast local iteration on the signing step
    itself; never for an actual release.
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("stable", "beta", "dev")]
    [string]$Channel,

    [string]$KeyId = "orch-update-2026-01",

    [switch]$Sign,
    [switch]$SkipBuild
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$PackagingDir = $PSScriptRoot
$OutputDir = Join-Path $PackagingDir "Output"

function Write-Step($message) {
    Write-Host ""
    Write-Host "==> $message" -ForegroundColor Cyan
}

# ---------------------------------------------------------------------------
# 1. Version consistency gate.
# ---------------------------------------------------------------------------

Write-Step "Resolving authoritative version from pyproject.toml"

$PyprojectPath = Join-Path $RepoRoot "pyproject.toml"
$VersionMatch = Select-String -Path $PyprojectPath -Pattern '^version\s*=\s*"([^"]+)"' | Select-Object -First 1
if (-not $VersionMatch) { throw "Could not find 'version = ""...""' in $PyprojectPath." }
$Version = $VersionMatch.Matches[0].Groups[1].Value

$InitPath = Join-Path $RepoRoot "src\orch\__init__.py"
$InitMatch = Select-String -Path $InitPath -Pattern '__version__\s*=\s*"([^"]+)"' | Select-Object -First 1
if (-not $InitMatch) { throw "Could not find '__version__ = ""...""' in $InitPath." }
$InitVersion = $InitMatch.Matches[0].Groups[1].Value
if ($InitVersion -ne $Version) {
    throw "Version drift: pyproject.toml has '$Version' but src\orch\__init__.py has '$InitVersion'. Fix before releasing."
}

$IssPath = Join-Path $PackagingDir "installer.iss"
$IssMatch = Select-String -Path $IssPath -Pattern '#define MyAppVersion "([^"]+)"' | Select-Object -First 1
if (-not $IssMatch) { throw "Could not find '#define MyAppVersion ""...""' in $IssPath." }
$IssVersion = $IssMatch.Matches[0].Groups[1].Value
if ($IssVersion -ne $Version) {
    throw "Version drift: pyproject.toml has '$Version' but packaging\installer.iss has '$IssVersion'. " +
          "Update installer.iss's MyAppVersion before releasing."
}

Write-Host "  Version $Version is consistent across pyproject.toml / __init__.py / installer.iss."

# ---------------------------------------------------------------------------
# 2. Build binaries + installer (M7's existing scripts, unmodified).
# ---------------------------------------------------------------------------

if (-not $SkipBuild) {
    Write-Step "Building deterministic Windows binaries"
    & (Join-Path $PackagingDir "build-windows.ps1")
    if ($LASTEXITCODE -ne 0) { throw "build-windows.ps1 failed with exit code $LASTEXITCODE." }

    Write-Step "Building the Inno Setup installer"
    & (Join-Path $PackagingDir "build-installer.ps1")
    if ($LASTEXITCODE -ne 0) { throw "build-installer.ps1 failed with exit code $LASTEXITCODE." }
}
else {
    Write-Step "Skipping build (-SkipBuild) -- reusing existing dist\Orch\ / packaging\Output\"
}

$InstallerFilename = "OrchSetup-$Version-unsigned.exe"
$InstallerPath = Join-Path $OutputDir $InstallerFilename
if (-not (Test-Path $InstallerPath)) {
    throw "Expected installer not found at '$InstallerPath'. Run without -SkipBuild first."
}

# ---------------------------------------------------------------------------
# 3. Hash/size of the ACTUAL built artifact -- never a previously-recorded
# or assumed value.
# ---------------------------------------------------------------------------

Write-Step "Computing installer hash/size"
$Hash = (Get-FileHash -Path $InstallerPath -Algorithm SHA256).Hash.ToLowerInvariant()
$Size = (Get-Item $InstallerPath).Length
Write-Host "  sha256: $Hash"
Write-Host "  size:   $Size bytes"

# ---------------------------------------------------------------------------
# 4. Build + (optionally) sign the canonical manifest.
# ---------------------------------------------------------------------------

$PublishedAt = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ss+00:00")
$ManifestPath = Join-Path $OutputDir "manifest-$Channel-$Version.json"
# No real hosting decision has been made yet (see this milestone's plan,
# "recommended hosting architecture") -- this URL is a deliberate,
# obviously-fake placeholder. Nothing publishes this artifact anywhere;
# replace this once a real host is chosen, in a LATER, separate step.
$ArtifactUrl = "https://REPLACE-WITH-REAL-HOSTING-URL/$InstallerFilename"

if (-not $Sign) {
    Write-Step "Dry run (-Sign not passed) -- no manifest written, no key touched"
    Write-Host "  Would sign: channel=$Channel version=$Version filename=$InstallerFilename key_id=$KeyId"
    Write-Host "  Set `$env:ORCH_RELEASE_SIGNING_KEY_PATH and pass -Sign to actually produce $ManifestPath."
    exit 0
}

if (-not $env:ORCH_RELEASE_SIGNING_KEY_PATH) {
    throw "-Sign was passed but `$env:ORCH_RELEASE_SIGNING_KEY_PATH is not set. This script never generates a key -- " +
          "see orch.updater.sign_release's module docstring."
}

Write-Step "Signing release manifest"
python -m orch.updater.sign_release `
    --channel $Channel `
    --version $Version `
    --published-at $PublishedAt `
    --filename $InstallerFilename `
    --url $ArtifactUrl `
    --sha256 $Hash `
    --size $Size `
    --key-id $KeyId `
    --output $ManifestPath
if ($LASTEXITCODE -ne 0) { throw "orch.updater.sign_release failed with exit code $LASTEXITCODE." }

Write-Host ""
Write-Host "Signed manifest: $ManifestPath" -ForegroundColor Green
Write-Host "Installer:       $InstallerPath" -ForegroundColor Green
Write-Host ""
Write-Host "NOTHING HAS BEEN PUBLISHED. The artifact URL above is a placeholder -- hosting/publishing is a" -ForegroundColor Yellow
Write-Host "separate, deliberate later step, not performed by this script." -ForegroundColor Yellow
