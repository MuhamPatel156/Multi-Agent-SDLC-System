[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$BackupFile,
    [string]$DatabaseName = "sdlc",
    [string]$DatabaseUser = "sdlc",
    [string]$HostName = "127.0.0.1",
    [int]$Port = 5433,
    [switch]$ConfirmRestore
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $BackupFile)) {
    throw "Backup file not found: $BackupFile"
}
if (-not $ConfirmRestore) {
    throw "Refusing destructive restore without -ConfirmRestore switch."
}
if (-not (Get-Command pg_restore -ErrorAction SilentlyContinue)) {
    throw "pg_restore was not found on PATH. Install PostgreSQL client tools."
}

Write-Host "Restoring $BackupFile into $DatabaseName on ${HostName}:$Port ..."
& pg_restore -h $HostName -p $Port -U $DatabaseUser -d $DatabaseName --clean --if-exists $BackupFile
if ($LASTEXITCODE -ne 0) {
    throw "pg_restore failed with exit code $LASTEXITCODE."
}
Write-Host "Restore complete." -ForegroundColor Green
