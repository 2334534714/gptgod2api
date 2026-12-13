param(
    [switch]$NoStart,
    [switch]$Dev,
    [switch]$Recreate
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

function Find-Python311 {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        try {
            $exe = (& py -3.11 -c "import sys; print(sys.executable if sys.version_info[:2] == (3, 11) else '')" 2>$null | Select-Object -First 1)
            if ($LASTEXITCODE -eq 0 -and $exe) {
                $exe = $exe.Trim()
                if ($exe -and (Test-Path -LiteralPath $exe)) {
                    return $exe
                }
            }
        } catch {}
    }

    $candidates = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\python.exe'),
        (Join-Path $env:ProgramFiles 'Python311\python.exe'),
        (Join-Path ${env:ProgramFiles(x86)} 'Python311\python.exe'),
        'C:\Python311\python.exe'
    )
    foreach ($p in $candidates) {
        if ($p -and (Test-Path -LiteralPath $p)) {
            $exe = (& $p -c "import sys; print(sys.executable if sys.version_info[:2] == (3, 11) else '')" 2>$null | Select-Object -First 1)
            if ($LASTEXITCODE -eq 0 -and $exe) {
                $exe = $exe.Trim()
                if ($exe -and (Test-Path -LiteralPath $exe)) {
                    return $exe
                }
            }
        }
    }

    foreach ($cmd in @('python3.11', 'python')) {
        $found = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($found) {
            $exe = (& $found.Source -c "import sys; print(sys.executable if sys.version_info[:2] == (3, 11) else '')" 2>$null | Select-Object -First 1)
            if ($LASTEXITCODE -eq 0 -and $exe) {
                $exe = $exe.Trim()
                if ($exe -and (Test-Path -LiteralPath $exe)) {
                    return $exe
                }
            }
        }
    }

    throw 'Python 3.11 was not found on this machine. Please install Python 3.11 (https://www.python.org/downloads/release/python-3119/) and retry.'
}

Write-Host '[GPTGodPool] Detecting local Python 3.11...'
$pyExe = Find-Python311
Write-Host "[GPTGodPool] Found Python 3.11: $pyExe"

$venvDir = Join-Path $PSScriptRoot '.venv'
$venvPython = Join-Path $venvDir 'Scripts\python.exe'

if ($Recreate -and (Test-Path -LiteralPath $venvDir)) {
    Write-Host '[GPTGodPool] Recreating .venv...'
    Remove-Item -LiteralPath $venvDir -Recurse -Force
}

if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host '[GPTGodPool] Creating virtual environment .venv with Python 3.11...'
    & $pyExe -m venv $venvDir
    if ($LASTEXITCODE -ne 0) { throw 'Failed to create Python 3.11 virtual environment.' }
} else {
    & $venvPython -c "import sys; print('[GPTGodPool] Reusing existing .venv Python', sys.version.split()[0])"
}

Write-Host '[GPTGodPool] Upgrading pip and installing dependencies...'
& $venvPython -m pip install -U pip
if ($LASTEXITCODE -ne 0) { throw 'pip upgrade failed.' }

$installSpec = if ($Dev) { '.[dev]' } else { '.' }
& $venvPython -m pip install --prefer-binary -e $installSpec
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }

$envFile = Join-Path $PSScriptRoot '.env'
$envExample = Join-Path $PSScriptRoot '.env.example'
if (-not (Test-Path -LiteralPath $envFile) -and (Test-Path -LiteralPath $envExample)) {
    Copy-Item -LiteralPath $envExample -Destination $envFile
    Write-Host '[GPTGodPool] Created .env from .env.example.'
}

Write-Host '[GPTGodPool] Deployment complete! WebUI: http://127.0.0.1:8048 (Admin key: data\admin.key)'
if ($NoStart) {
    exit 0
}

Write-Host '[GPTGodPool] Starting service...'
& $venvPython -m gptgodpool
exit $LASTEXITCODE
