[CmdletBinding()]
param(
    [ValidateRange(1024, 65535)]
    [int]$Port = 8000,
    [switch]$AllowNonSqliteDatabase
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectRoot

if (-not (Test-Path -LiteralPath ".env")) {
    Copy-Item -LiteralPath ".env.example" -Destination ".env"
    Write-Host "Created .env from .env.example (mock LLM + local SQLite)."
}

$dbLine = Get-Content -LiteralPath ".env" | Where-Object {
    $_ -match '^\s*DATABASE_URL\s*=' -and $_ -notmatch '^\s*#'
} | Select-Object -Last 1
$dbUrl = if ($dbLine) { ($dbLine -replace '^\s*DATABASE_URL\s*=\s*', '').Trim().Trim('"').Trim("'") } else { "sqlite:///./sdlc.db" }
if ($dbUrl -and $dbUrl -notmatch '^sqlite:') {
    if (-not $AllowNonSqliteDatabase) {
        throw "Configured DATABASE_URL is not SQLite. To protect existing databases, this launcher will not run migrations against it. Use a fresh local SQLite .env, or rerun with -AllowNonSqliteDatabase only after confirming the target database is a development database."
    }
}

$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $VenvPython)) {
    $created = $false
    foreach ($version in @("3.13", "3.14")) {
        try {
            & py "-$version" -m venv .venv
            if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $VenvPython)) {
                $created = $true
                break
            }
        } catch {
            # Try the next supported Python version.
        }
    }
    if (-not $created) {
        throw "Python 3.13 or 3.14 was not found. Install Python from python.org and ensure the Windows py launcher is available."
    }
}

if (Get-Command uv -ErrorAction SilentlyContinue) {
    Write-Host "Installing locked project dependencies with uv into .venv..."
    uv sync --locked --extra dev --python $VenvPython
    if ($LASTEXITCODE -ne 0) { throw "uv dependency installation failed. Check internet access and your Python package policy." }
} else {
    Write-Host "Installing project dependencies with pip into .venv..."
    & $VenvPython -m pip install -e ".[dev]"
    if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed. Check internet access and your Python package policy." }
}

Write-Host "Applying database migrations..."
& $VenvPython -m alembic upgrade head
if ($LASTEXITCODE -ne 0) { throw "Database migration failed. No server was started." }

Write-Host "Starting the Multi-Agent SDLC dashboard..." -ForegroundColor Green
Write-Host "Open http://127.0.0.1:$Port/ in your browser."
Write-Host "API docs: http://127.0.0.1:$Port/docs"
Write-Host "Press Ctrl+C in this window to stop the server."
& $VenvPython -m uvicorn multi_agent_sdlc.main:app --host 127.0.0.1 --port $Port
