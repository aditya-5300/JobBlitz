$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$projectPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $projectPython)) {
    throw 'Project environment missing. Follow the Windows setup steps in README.md first.'
}
& $projectPython -m uvicorn src.api.main:app --reload --host 127.0.0.1 --port 8000
exit $LASTEXITCODE
