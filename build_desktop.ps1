# Builds the TaskBuddy Windows desktop onedir bundle.
# Run from the project root:  .\build_desktop.ps1
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$venv = Join-Path $PSScriptRoot '.desktop-venv'
$python = Join-Path $venv 'Scripts\python.exe'
if (-not (Test-Path $python)) {
    throw "missing .desktop-venv; create it with: py -3.11 -m venv .desktop-venv, then pip install --index-url https://pypi.org/simple -r requirements.txt pywebview pyinstaller"
}

& $python -m PyInstaller --noconfirm --clean TaskBuddy.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

$exe = Join-Path $PSScriptRoot 'dist\TaskBuddy\TaskBuddy.exe'
if (-not (Test-Path $exe)) { throw "expected $exe was not produced" }

$hash = (Get-FileHash $exe -Algorithm SHA256).Hash.ToLower()
$size = (Get-Item $exe).Length
Write-Output "EXE_PATH=$exe"
Write-Output "EXE_SHA256=$hash"
Write-Output "EXE_SIZE=$size"
