[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $ProjectRoot

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "Docker CLI was not found. Install/start Docker Desktop, then run this script again."
}

docker info *> $null
if ($LASTEXITCODE -ne 0) {
    throw "Docker Desktop is not running. Start Docker Desktop and retry."
}

docker build --pull --file "docker/sandbox/Dockerfile" --tag "multi-agent-sdlc-sandbox:python313" "docker/sandbox"
if ($LASTEXITCODE -ne 0) {
    throw "Sandbox image build failed."
}

Write-Host "Sandbox image ready: multi-agent-sdlc-sandbox:python313" -ForegroundColor Green
