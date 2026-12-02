# Terminal 2: Start the Siloed Guardrailed Trade Execution A2A Server on http://127.0.0.1:8002
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$UvicornExe = Join-Path $PSScriptRoot ".venv\Scripts\uvicorn.exe"
if (-not (Test-Path $UvicornExe)) {
    Write-Error "Virtual environment not found at .venv. Run: python -m venv .venv; .\.venv\Scripts\pip install -r requirements.txt"
    exit 1
}

Write-Host "Starting Siloed Trade Execution A2A Server on http://127.0.0.1:8002 ..." -ForegroundColor Yellow
Write-Host "Agent Card URL: http://127.0.0.1:8002/.well-known/agent-card.json" -ForegroundColor DarkGray
& $UvicornExe trade_silo_agent.a2a_server:a2a_app --host 127.0.0.1 --port 8002
