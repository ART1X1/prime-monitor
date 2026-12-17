param(
    [string]$Start = '2025-01-07',
    [string]$End = '2026-08-31'
)

$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    $python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path $python)) {
        throw 'Virtual environment not found. Run uv sync first.'
    }
    & $python -m prime.project_cli replay --start $Start --end $End
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
}
finally {
    Pop-Location
}
