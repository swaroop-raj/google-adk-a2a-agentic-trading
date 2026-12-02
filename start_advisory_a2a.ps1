# Terminal 1: Start the Siloed Allocation Advisory A2A Server on http://127.0.0.1:8001
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$UvicornExe = Join-Path $PSScriptRoot ".venv\Scripts\uvicorn.exe"
if (-not (Test-Path $UvicornExe)) {
    Write-Error "Virtual environment not found at .venv. Run: python -m venv .venv; .\.venv\Scripts\pip install -r requirements.txt"
    exit 1
}

Write-Host "Starting Siloed Allocation Advisory A2A Server on http://127.0.0.1:8001 ..." -ForegroundColor Cyan
Write-Host "Agent Card URL: http://127.0.0.1:8001/.well-known/agent-card.json" -ForegroundColor DarkGray
& $UvicornExe allocation_silo_agent.a2a_server:a2a_app --host 127.0.0.1 --port 8001
