# Terminal 3: Start Google ADK Developer Web UI (Wealth Orchestrator) on http://127.0.0.1:8000
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$AdkExe = Join-Path $PSScriptRoot ".venv\Scripts\adk.exe"
if (-not (Test-Path $AdkExe)) {
    Write-Error "Virtual environment not found at .venv. Run: python -m venv .venv; .\.venv\Scripts\pip install -r requirements.txt"
    exit 1
}

Write-Host "Starting Google ADK Web UI (Wealth Orchestrator) on http://127.0.0.1:8000 ..." -ForegroundColor Green
Write-Host "Make sure Terminals 1 (:8001) and 2 (:8002) are running first!" -ForegroundColor DarkGray
& $AdkExe web --host 127.0.0.1 --port 8000 --reload_agents .
