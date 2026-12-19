[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectRoot
$SdlcExe = Join-Path $ProjectRoot ".venv\Scripts\sdlc.exe"
if (-not (Test-Path -LiteralPath $SdlcExe)) {
    throw "Project environment not found. Run .\run-local.ps1 once to install dependencies."
}

# The showcase must remain deterministic and must not make paid provider calls.
$PreviousProvider = $env:LLM_PROVIDER
try {
    $env:LLM_PROVIDER = "mock"
    & $SdlcExe demo
    if ($LASTEXITCODE -ne 0) {
        throw "The demonstration workflow failed. Review the output above."
    }
} finally {
    if ($null -eq $PreviousProvider) {
        Remove-Item Env:\LLM_PROVIDER -ErrorAction SilentlyContinue
    } else {
        $env:LLM_PROVIDER = $PreviousProvider
    }
}
