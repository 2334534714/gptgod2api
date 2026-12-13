$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$taskPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $taskPython)) {
    & (Join-Path $PSScriptRoot 'deploy.ps1') -NoStart
    if ($LASTEXITCODE -ne 0) { throw 'Failed to deploy Python 3.11 virtual environment.' }
}
& $taskPython -m gptgodpool
exit $LASTEXITCODE
