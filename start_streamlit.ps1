# Launch the Public Portfolio Streamlit App (auto-starts loopback A2A silos :8001 & :8002)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$StreamlitExe = Join-Path $PSScriptRoot ".venv\Scripts\streamlit.exe"
if (-not (Test-Path $StreamlitExe)) {
    Write-Error "Virtual environment not found at .venv. Run: python -m venv .venv; .\.venv\Scripts\pip install -r requirements.txt"
    exit 1
}

Write-Host "Starting Agentic Wealth Portfolio Streamlit App on http://localhost:8501 ..." -ForegroundColor Green
& $StreamlitExe run streamlit_app.py --server.port 8501
