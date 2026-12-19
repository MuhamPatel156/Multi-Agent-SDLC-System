[CmdletBinding()]
param(
    [switch]$WithPostgres
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectRoot
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $VenvPython)) {
    throw "Project environment not found. Run .\run-local.ps1 once to install dependencies."
}

if ($WithPostgres) {
    $testUrl = $env:SDLC_POSTGRES_TEST_URL
    if (-not $testUrl -or $testUrl -notmatch '/sdlc_test(?:\?|$)') {
        throw "Set SDLC_POSTGRES_TEST_URL to an isolated database whose name is sdlc_test. Never point this test command at your normal sdlc database."
    }
    Write-Host "Running tests with isolated PostgreSQL database sdlc_test..."
} else {
    Remove-Item Env:\SDLC_POSTGRES_TEST_URL -ErrorAction SilentlyContinue
    Write-Host "Running isolated SQLite/unit/API tests (PostgreSQL tests will be skipped)..."
}

& $VenvPython -m pytest -v -rs
if ($LASTEXITCODE -ne 0) { throw "pytest failed." }
& $VenvPython -m ruff check .
if ($LASTEXITCODE -ne 0) { throw "Ruff failed." }
& $VenvPython -m mypy src tests
if ($LASTEXITCODE -ne 0) { throw "mypy failed." }
& $VenvPython -m compileall -q src tests
if ($LASTEXITCODE -ne 0) { throw "Python compilation failed." }
Write-Host "All requested checks passed." -ForegroundColor Green
