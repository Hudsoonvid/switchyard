# One command on Windows (PowerShell):  .\start.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not (Test-Path ".venv")) {
  Write-Host "Setting up a private Python environment in .venv (first run only)..."
  py -3 -m venv .venv
  .\.venv\Scripts\python.exe -m pip install --quiet --upgrade pip
  .\.venv\Scripts\python.exe -m pip install --quiet -e .
}
& .\.venv\Scripts\switchyard.exe serve @args
