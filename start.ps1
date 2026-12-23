# One command on Windows (PowerShell):  .\start.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$before = Get-Content pyproject.toml -Raw
$off = $env:SWITCHYARD_AUTO_UPDATE -eq "0" -or ((Test-Path ".env") -and (Select-String -Path .env -Pattern "^SWITCHYARD_AUTO_UPDATE=0" -Quiet))
if (-not $off -and (Test-Path ".git") -and (Get-Command git -ErrorAction SilentlyContinue)) {
  $ErrorActionPreference = "Continue"  # git writes normal messages to stderr
  $env:GIT_TERMINAL_PROMPT = "0"
  if ((git symbolic-ref --short -q HEAD) -eq "main") {
    git pull --quiet --ff-only
    if ($LASTEXITCODE -ne 0) { Write-Host "Could not update, starting the version you have." }
  }
  $ErrorActionPreference = "Stop"
}
if (-not (Test-Path ".venv")) {
  Write-Host "Setting up a private Python environment in .venv (first run only)..."
  py -3 -m venv .venv
  .\.venv\Scripts\python.exe -m pip install --quiet --upgrade pip
  .\.venv\Scripts\python.exe -m pip install --quiet -e .
} elseif ($before -ne (Get-Content pyproject.toml -Raw)) {
  .\.venv\Scripts\python.exe -m pip install --quiet -e .
}
& .\.venv\Scripts\switchyard.exe serve @args
