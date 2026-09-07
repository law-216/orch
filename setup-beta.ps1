<#
.SYNOPSIS
    Orch private-beta setup/verification for Windows 11.

.DESCRIPTION
    Checks for required tooling (Git, Python 3.13+, Node.js 20+, and the
    Claude Code / Codex CLIs), creates/reuses a repo-local Python virtual
    environment, installs Orch in editable mode with its dev+ui extras,
    builds the web frontend, verifies the `orch` command resolves from that
    environment, and runs `orch doctor` (a read-only diagnostic -- no model
    calls, no login initiation, no credential handling of any kind) to
    report AI-provider authentication status.

    Safe to run more than once: it reuses an existing virtual environment
    and node_modules/build output rather than deleting them, and never
    performs a destructive cleanup. This is also the intended way to
    refresh dependencies/build output after `git pull origin main` during
    the private beta.

    This script never stores, requests, or transmits provider credentials.
    Missing AI-provider authentication is reported as guidance, never
    treated as a setup failure -- see BETA_SETUP.md.

.NOTES
    Run this script directly (".\setup-beta.ps1" or
    "powershell -ExecutionPolicy Bypass -File .\setup-beta.ps1"). Do not
    dot-source it -- see BETA_SETUP.md's execution-policy guidance.
#>

[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

$RepoRoot = $PSScriptRoot
if (-not $RepoRoot) {
    $RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
}

$script:HasFailure = $false

function Write-Section {
    param([Parameter(Mandatory)][string]$Title)
    Write-Host ""
    Write-Host "== $Title ==" -ForegroundColor Cyan
}

function Write-Pass {
    param([Parameter(Mandatory)][string]$Message)
    Write-Host "  [PASS] $Message" -ForegroundColor Green
}

function Write-SetupWarning {
    param([Parameter(Mandatory)][string]$Message)
    Write-Host "  [WARNING] $Message" -ForegroundColor Yellow
}

function Write-SetupFailure {
    param([Parameter(Mandatory)][string]$Message)
    Write-Host "  [FAIL] $Message" -ForegroundColor Red
    $script:HasFailure = $true
}

function Get-CommandVersionText {
    <#
        Resolves $Command on PATH and returns the first line of its
        version output, or $null if the command cannot be found/run. Never
        throws -- a missing/misbehaving tool is reported by the caller as
        FAIL/WARNING, never an uncaught script error.
    #>
    param(
        [Parameter(Mandatory)][string]$Command,
        [string[]]$VersionArgs = @('--version')
    )
    $resolved = Get-Command $Command -ErrorAction SilentlyContinue
    if (-not $resolved) {
        return $null
    }
    try {
        $output = & $resolved.Source @VersionArgs 2>&1
        $first = $output | Select-Object -First 1
        if ($null -eq $first) {
            return $null
        }
        return $first.ToString().Trim()
    } catch {
        return $null
    }
}

function Resolve-PythonExecutable {
    <#
        Prefers the Python Launcher for Windows pinned to 3.13 (the exact
        version Orch's pyproject.toml requires), then falls back to a
        generic 'python'/'python3' on PATH. Returns $null if nothing
        resolves. Never hard-codes an absolute path -- every candidate is
        resolved from PATH via Get-Command.
    #>
    $launcher = Get-Command py -ErrorAction SilentlyContinue
    if ($launcher) {
        try {
            $probe = & $launcher.Source '-3.13' '--version' 2>&1
            if ($LASTEXITCODE -eq 0) {
                $first = $probe | Select-Object -First 1
                return [PSCustomObject]@{
                    Path        = $launcher.Source
                    Args        = @('-3.13')
                    VersionText = $first.ToString().Trim()
                }
            }
        } catch {
            # Fall through to the generic candidates below.
        }
    }

    foreach ($name in @('python', 'python3')) {
        $resolved = Get-Command $name -ErrorAction SilentlyContinue
        if ($resolved) {
            try {
                $probe = & $resolved.Source '--version' 2>&1
                $first = $probe | Select-Object -First 1
                if ($first) {
                    return [PSCustomObject]@{
                        Path        = $resolved.Source
                        Args        = @()
                        VersionText = $first.ToString().Trim()
                    }
                }
            } catch {
                continue
            }
        }
    }

    return $null
}

function Invoke-Native {
    <#
        Runs $FilePath with $ArgumentList, optionally inside
        $WorkingDirectory (restored afterward via Push-Location/
        Pop-Location regardless of success/failure), and returns $true iff
        the process exited 0. Centralizes this so every external tool
        invocation below (pip, npm, orch) is checked the same way.
    #>
    param(
        [Parameter(Mandatory)][string]$FilePath,
        [Parameter(Mandatory)][string[]]$ArgumentList,
        [string]$WorkingDirectory
    )
    $pushed = $false
    if ($WorkingDirectory) {
        Push-Location $WorkingDirectory
        $pushed = $true
    }
    try {
        & $FilePath @ArgumentList
        return ($LASTEXITCODE -eq 0)
    } finally {
        if ($pushed) {
            Pop-Location
        }
    }
}

Write-Host "Orch Private Beta Setup" -ForegroundColor Magenta
Write-Host "Repository: $RepoRoot"

# ---------------------------------------------------------------------------
# 1. Required tooling checks -- PASS/WARNING/FAIL, versions reported where
#    available. Git/Python/Node/npm are required (FAIL blocks setup);
#    Claude/Codex CLIs are WARNING-only here (their absence blocks nothing
#    in this section -- `orch doctor` below reports their real status).
# ---------------------------------------------------------------------------

Write-Section "Checking required tools"

$gitVersion = Get-CommandVersionText -Command 'git'
if ($gitVersion) {
    Write-Pass "Git found: $gitVersion"
} else {
    Write-SetupFailure "Git was not found on PATH."
    Write-Host "    Suggested install: winget install --id Git.Git -e"
    Write-Host "    Or download from: https://git-scm.com/download/win"
}

$pythonInfo = Resolve-PythonExecutable
$pythonReady = $false
if ($pythonInfo) {
    if ($pythonInfo.VersionText -match 'Python (\d+)\.(\d+)') {
        $pyMajor = [int]$Matches[1]
        $pyMinor = [int]$Matches[2]
        if (($pyMajor -gt 3) -or ($pyMajor -eq 3 -and $pyMinor -ge 13)) {
            Write-Pass "Python found: $($pythonInfo.VersionText)"
            $pythonReady = $true
        } else {
            Write-SetupFailure "Python found ($($pythonInfo.VersionText)) but Orch requires Python >= 3.13 (see pyproject.toml)."
            Write-Host "    Suggested install: winget install --id Python.Python.3.13 -e"
        }
    } else {
        Write-SetupFailure "Could not parse a Python version from: $($pythonInfo.VersionText)"
    }
} else {
    Write-SetupFailure "Python 3.13+ was not found on PATH (checked 'py -3.13', 'python', 'python3')."
    Write-Host "    Suggested install: winget install --id Python.Python.3.13 -e"
    Write-Host "    Or download from: https://www.python.org/downloads/"
}

if ($pythonReady) {
    $pipOk = Invoke-Native -FilePath $pythonInfo.Path -ArgumentList ($pythonInfo.Args + @('-m', 'pip', '--version'))
    if ($pipOk) {
        Write-Pass "pip is available via '$($pythonInfo.Path) -m pip'."
    } else {
        Write-SetupFailure "pip is not available via 'python -m pip' for the resolved Python installation."
    }
}

$nodeVersion = Get-CommandVersionText -Command 'node'
$nodeCommand = (Get-Command node -ErrorAction SilentlyContinue)
if ($nodeVersion -and $nodeVersion -match 'v(\d+)\.') {
    $nodeMajor = [int]$Matches[1]
    if ($nodeMajor -ge 20) {
        Write-Pass "Node.js found: $nodeVersion"
    } else {
        Write-SetupFailure "Node.js found ($nodeVersion) but Orch's web UI requires Node.js 20+ (see README.md)."
        Write-Host "    Suggested install: winget install --id OpenJS.NodeJS.LTS -e"
    }
} else {
    Write-SetupFailure "Node.js was not found on PATH."
    Write-Host "    Suggested install: winget install --id OpenJS.NodeJS.LTS -e"
    Write-Host "    Or download from: https://nodejs.org/"
}

$npmCommand = Get-Command npm -ErrorAction SilentlyContinue
if ($npmCommand) {
    $npmVersion = Get-CommandVersionText -Command 'npm'
    Write-Pass "npm found: $npmVersion"
} else {
    Write-SetupFailure "npm was not found on PATH (normally installed alongside Node.js)."
}

$claudeVersion = Get-CommandVersionText -Command 'claude'
if ($claudeVersion) {
    Write-Pass "Claude Code CLI found: $claudeVersion"
} else {
    Write-SetupWarning "Claude Code CLI ('claude') was not found on PATH."
    Write-Host "    Suggested install: npm install -g @anthropic-ai/claude-code"
    Write-Host "    (Alternative: winget install --id Anthropic.ClaudeCode -e)"
}

$codexVersion = Get-CommandVersionText -Command 'codex'
if ($codexVersion) {
    Write-Pass "Codex CLI found: $codexVersion"
} else {
    Write-SetupWarning "Codex CLI ('codex') was not found on PATH."
    Write-Host "    Suggested install: npm install -g @openai/codex"
}

if ($script:HasFailure) {
    Write-Host ""
    Write-Host "Required tooling is missing or does not meet Orch's minimum version." -ForegroundColor Red
    Write-Host "Install/upgrade the tools marked [FAIL] above, then re-run this script." -ForegroundColor Red
    exit 1
}

# ---------------------------------------------------------------------------
# 2. Repo-local virtual environment -- created once, reused on every
#    subsequent run (idempotent; never deleted/recreated automatically).
# ---------------------------------------------------------------------------

Write-Section "Python virtual environment"

$VenvPath = Join-Path $RepoRoot '.venv'
$VenvPython = Join-Path $VenvPath 'Scripts\python.exe'
$VenvOrch = Join-Path $VenvPath 'Scripts\orch.exe'
$VenvActivate = Join-Path $VenvPath 'Scripts\Activate.ps1'

if (Test-Path $VenvPython) {
    Write-Pass "Using existing virtual environment: $VenvPath"
} else {
    Write-Host "  Creating virtual environment: $VenvPath"
    $created = Invoke-Native -FilePath $pythonInfo.Path -ArgumentList ($pythonInfo.Args + @('-m', 'venv', $VenvPath))
    if (-not $created -or -not (Test-Path $VenvPython)) {
        Write-SetupFailure "Could not create the virtual environment at $VenvPath."
        exit 1
    }
    Write-Pass "Virtual environment created: $VenvPath"
}

# ---------------------------------------------------------------------------
# 3. Install Orch (editable) with its dev+ui extras -- exactly the command
#    README.md documents, run inside the repo-local venv. Safe to re-run:
#    pip only installs/updates what actually changed.
# ---------------------------------------------------------------------------

Write-Section "Installing Orch (editable, [dev,ui,api-anthropic] extras)"

Invoke-Native -FilePath $VenvPython -ArgumentList @('-m', 'pip', 'install', '--upgrade', 'pip') -WorkingDirectory $RepoRoot | Out-Null

# `api-anthropic` (keyring + the `anthropic` SDK) is installed by default as
# of Phase 4A M6: the Providers GUI now lets a normal beta user add an
# Anthropic API connection, store its credential, and assign it as Primary
# Worker -- a supported, user-facing flow, not just an internal seam. See
# `orch.credentials`/`orch.providers.anthropic_api` for what these two
# packages are for; the existing Claude/Codex subscription workflow needs
# neither and is unaffected by their presence.
$installOk = Invoke-Native -FilePath $VenvPython -ArgumentList @('-m', 'pip', 'install', '-e', '.[dev,ui,api-anthropic]') -WorkingDirectory $RepoRoot
if (-not $installOk) {
    Write-SetupFailure "'pip install -e .[dev,ui,api-anthropic]' failed. See the output above for details."
    exit 1
}
Write-Pass "Orch installed (editable) with [dev,ui] extras."

# ---------------------------------------------------------------------------
# 4. Build the web frontend -- exactly README.md's documented workflow.
#    'npm install'/'npm run build' are themselves idempotent; this never
#    deletes node_modules or web/dist first.
# ---------------------------------------------------------------------------

Write-Section "Building the web frontend"

$WebDir = Join-Path $RepoRoot 'web'
$npmPath = $npmCommand.Source

$npmInstallOk = Invoke-Native -FilePath $npmPath -ArgumentList @('install') -WorkingDirectory $WebDir
if (-not $npmInstallOk) {
    Write-SetupFailure "'npm install' failed in web/. See the output above for details."
    exit 1
}

$npmBuildOk = Invoke-Native -FilePath $npmPath -ArgumentList @('run', 'build') -WorkingDirectory $WebDir
if (-not $npmBuildOk) {
    Write-SetupFailure "'npm run build' failed in web/. See the output above for details."
    exit 1
}
Write-Pass "Frontend built: web\dist"

# ---------------------------------------------------------------------------
# 5. Verify the `orch` command resolves from THIS environment.
# ---------------------------------------------------------------------------

Write-Section "Verifying the orch command"

if (-not (Test-Path $VenvOrch)) {
    Write-SetupFailure "orch executable not found at $VenvOrch after installation."
    exit 1
}

$orchVersionOutput = & $VenvOrch '--version' 2>&1
if ($LASTEXITCODE -ne 0) {
    Write-SetupFailure "'$VenvOrch --version' did not run successfully."
    exit 1
}
Write-Pass "orch resolves: $orchVersionOutput"

# ---------------------------------------------------------------------------
# 6. AI-provider status -- `orch doctor --json` is a READ-ONLY diagnostic
#    (no model calls, no login initiation, no credential handling). Its
#    process exit code reflects only whether the diagnostic itself ran;
#    "not authenticated yet" is normal on a first-time beta setup and is
#    reported as guidance here, never treated as a script failure.
# ---------------------------------------------------------------------------

Write-Section "Checking AI provider status (orch doctor)"

$doctorOutput = & $VenvOrch 'doctor' '--json' 2>&1
$doctorExitCode = $LASTEXITCODE

if ($doctorExitCode -ne 0) {
    Write-SetupWarning "'orch doctor' could not complete the diagnostic (exit code $doctorExitCode)."
    Write-Host ($doctorOutput | Out-String)
} else {
    $doctorJsonText = $doctorOutput | Out-String
    try {
        $doctorResult = $doctorJsonText | ConvertFrom-Json
    } catch {
        $doctorResult = $null
        Write-SetupWarning "Could not parse 'orch doctor --json' output."
    }

    if ($doctorResult) {
        foreach ($connection in $doctorResult.connections) {
            $roleText = if ($connection.roles.Count -gt 0) { $connection.roles -join ', ' } else { 'unassigned' }
            $label = "$($connection.display_name) ($roleText)"

            if (-not $connection.runtime_supported) {
                # Declared for future use only -- Orch never attempted to
                # reach it, so this is never a setup failure or a
                # provider-auth problem. Informational only.
                Write-Host "  [INFO] $label -- not supported by this Orch version yet."
                continue
            }

            if ($connection.status -eq 'available') {
                Write-Pass "$label -- ready."
            } elseif ($connection.status -eq 'unavailable') {
                Write-SetupWarning "$label -- CLI not found. $($connection.detail_message)"
            } elseif ($connection.login_command) {
                Write-SetupWarning "$label -- not authenticated yet. Run: $($connection.login_command)"
            } else {
                Write-SetupWarning "$label -- $($connection.detail_message)"
            }
        }
        Write-Host ""
        if ($doctorResult.overall_status -eq 'ready') {
            Write-Pass "All AI providers are authenticated and ready."
        } else {
            Write-SetupWarning "One or more AI providers still need attention (see above)."
            Write-Host "  This is expected on a first-time setup. Orch's own tooling is installed correctly --"
            Write-Host "  finish authenticating with your OWN Claude/ChatGPT accounts, then re-run this script"
            Write-Host "  (or just 'orch doctor') to confirm."
        }
    }
}

# ---------------------------------------------------------------------------
# 7. Done -- print the exact, venv-aware launch workflow. Never assumes
#    'orch' is (or should be) installed globally.
# ---------------------------------------------------------------------------

Write-Section "Setup complete"
Write-Host ""
Write-Host "Activate this environment in a new PowerShell session with:"
Write-Host "    $VenvActivate" -ForegroundColor Cyan
Write-Host "  (If PowerShell blocks this with an execution-policy error, see BETA_SETUP.md.)"
Write-Host ""
Write-Host "Or run Orch directly without activating anything:"
Write-Host "    $VenvOrch ui" -ForegroundColor Cyan
Write-Host ""
Write-Host "Then open:"
Write-Host "    http://127.0.0.1:8765" -ForegroundColor Cyan
Write-Host ""

exit 0
