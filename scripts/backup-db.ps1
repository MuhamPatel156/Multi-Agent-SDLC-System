[CmdletBinding()]
param(
    [string]$OutputDir = "backups",
    [string]$DatabaseName = "sdlc",
    [string]$DatabaseUser = "sdlc",
    [string]$HostName = "127.0.0.1",
    [int]$Port = 5433
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command pg_dump -ErrorAction SilentlyContinue)) {
    throw "pg_dump was not found on PATH. Install PostgreSQL client tools or run inside the postgres container."
}

New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
$timestamp = Get-Date -Format "yyyyMMdd-HHmmss"
$outFile = Join-Path $OutputDir "$DatabaseName-$timestamp.dump"

Write-Host "Creating PostgreSQL backup at $outFile ..."
& pg_dump -h $HostName -p $Port -U $DatabaseUser -Fc -f $outFile $DatabaseName
if ($LASTEXITCODE -ne 0) {
    throw "pg_dump failed with exit code $LASTEXITCODE."
}
Write-Host "Backup complete: $outFile" -ForegroundColor Green
