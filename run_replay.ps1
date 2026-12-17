param(
    [string]$Start,
    [string]$End
)

$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    $python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path $python)) {
        throw 'Virtual environment not found. Run uv sync first.'
    }
    $replayArgs = @('-m', 'prime.project_cli', 'replay')
    if ($Start) { $replayArgs += @('--start', $Start) }
    if ($End) { $replayArgs += @('--end', $End) }
    & $python @replayArgs
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
}
finally {
    Pop-Location
}
