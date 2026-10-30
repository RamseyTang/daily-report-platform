param([switch]$SkipFrontend)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

function Find-Python {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        foreach ($version in @("3.12", "3.11")) {
            & py "-$version" -c "import sys; print(sys.executable)" *> $null
            if ($LASTEXITCODE -eq 0) {
                return [pscustomobject]@{ FilePath = "py"; Args = @("-$version") }
            }
        }
    }
    if (Get-Command python -ErrorAction SilentlyContinue) {
        $version = & python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
        if ($version -in @("3.11", "3.12")) {
            return [pscustomobject]@{ FilePath = "python"; Args = @() }
        }
    }
    $BundledPython = Join-Path $env:USERPROFILE ".cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
    if (Test-Path $BundledPython) {
        $version = & $BundledPython -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
        if ($version -in @("3.11", "3.12")) {
            return [pscustomobject]@{ FilePath = $BundledPython; Args = @() }
        }
    }
    throw "Python 3.11 or 3.12 x64 is required. Install it from python.org and add it to PATH."
}

if (-not (Test-Path "backend\.env")) {
    throw "Missing backend\.env. The migration package should include it; do not overwrite it with .env.example."
}
if (-not (Test-Path "backend\data\daily_report.db")) {
    throw "Missing backend\data\daily_report.db. Business history cannot be restored without it."
}

$VenvPython = Join-Path $Root "backend\.venv\Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    $Python = Find-Python
    Write-Host "[*] Creating Windows Python virtual environment..."
    & $Python.FilePath @($Python.Args) -m venv "backend\.venv"
    if ($LASTEXITCODE -ne 0) { throw "Failed to create Python virtual environment." }
}

Write-Host "[*] Installing backend dependencies..."
& $VenvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw "Failed to upgrade pip." }
& $VenvPython -m pip install -r "backend\requirements.txt"
if ($LASTEXITCODE -ne 0) { throw "Failed to install backend dependencies." }

if (-not $SkipFrontend) {
    if (-not (Get-Command npm.cmd -ErrorAction SilentlyContinue)) {
        throw "Node.js 20 or 22 LTS is required. Install it, then rerun setup.ps1."
    }
    Write-Host "[*] Installing frontend dependencies..."
    $NpmCache = Join-Path $Root ".run\npm-cache"
    New-Item -ItemType Directory -Force -Path $NpmCache | Out-Null
    Push-Location "frontend"
    try { & npm.cmd ci --cache $NpmCache } finally { Pop-Location }
    if ($LASTEXITCODE -ne 0) { throw "Failed to install frontend dependencies." }
}

Write-Host "[*] Running offline migration check..."
& (Join-Path $PSScriptRoot "verify.ps1") -Offline
if ($LASTEXITCODE -ne 0) { throw "Offline migration check failed." }
Write-Host "[+] Environment is ready. Run .\windows\start.ps1 to start the app."
