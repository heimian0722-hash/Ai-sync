$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

if (-not (Test-Path "$root\.venv")) {
  uv venv --python 3.11 "$root\.venv"
}
uv pip install --python "$root\.venv\Scripts\python.exe" pyinstaller

& "$root\.venv\Scripts\pyinstaller.exe" `
  --noconfirm `
  --clean `
  --onefile `
  --noconsole `
  --name "AiSync" `
  "$root\app.py"

Write-Output "BUILD DONE: $root\dist\AiSync.exe"
Get-Item "$root\dist\AiSync.exe" | Select-Object Name, @{N='SizeMB';E={[math]::Round($_.Length/1MB,2)}}, FullName
