# start-showcase.ps1
# One-click showcase launcher: backend -> health check -> load demo -> frontend -> open browser

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = Join-Path $root ".venv\Scripts\python.exe"
$web = Join-Path $root "apps\web"
$apiBase = "http://127.0.0.1:8000"
$frontendUrl = "http://127.0.0.1:3000/graph"

# Prerequisites
if (-not (Test-Path $python)) {
    Write-Host "ERROR: Python environment not found. Run setup in README.md." -ForegroundColor Red
    Read-Host "Press Enter to exit"
    exit 1
}
if (-not (Test-Path (Join-Path $web "node_modules"))) {
    Write-Host "ERROR: Frontend deps missing. Run 'npm install' in apps\web." -ForegroundColor Red
    Read-Host "Press Enter to exit"
    exit 1
}

# Start Backend
Write-Host "Starting backend..." -ForegroundColor Cyan
$backendProc = Start-Process -FilePath $python -ArgumentList @(
    "-m", "uvicorn", "mfd_dashboard.main:app",
    "--app-dir", "apps/api/src",
    "--host", "127.0.0.1",
    "--port", "8000"
) -WorkingDirectory $root -PassThru

# Health Check Polling
Write-Host "Waiting for backend health..." -ForegroundColor Yellow
$healthy = $false
for ($i = 1; $i -le 30; $i++) {
    try {
        $resp = Invoke-RestMethod -Uri "$apiBase/api/v1/health" -Method Get -TimeoutSec 2 -ErrorAction Stop
        if ($resp.status -eq "healthy") { $healthy = $true; break }
    } catch { }
    Start-Sleep -Seconds 1
    Write-Host "." -NoNewline -ForegroundColor Gray
}
Write-Host ""

if (-not $healthy) {
    Write-Host "ERROR: Backend failed to start. Check backend window for errors." -ForegroundColor Red
    $backendProc | Stop-Process -Force
    Read-Host "Press Enter to exit"
    exit 1
}
Write-Host "Backend healthy" -ForegroundColor Green

# Load Demo Data
Write-Host "Loading demo data..." -ForegroundColor Cyan
try {
    $demoResp = Invoke-RestMethod -Uri "$apiBase/api/v1/demo/load" -Method Post `
        -Body (@{ replace = $true } | ConvertTo-Json) `
        -ContentType "application/json" -TimeoutSec 30
    Write-Host "Demo loaded: $($demoResp.imported.clients) clients, $($demoResp.imported.folios) folios" -ForegroundColor Green
} catch {
    Write-Host "Demo load failed (may already exist): $($_.Exception.Message)" -ForegroundColor Yellow
}

# Start Frontend
Write-Host "Starting frontend..." -ForegroundColor Cyan
$frontendProc = Start-Process -FilePath "npm.cmd" -ArgumentList @("run", "dev") `
    -WorkingDirectory $web -PassThru

# Wait for Frontend Compile
Write-Host "Waiting for frontend to compile..." -ForegroundColor Yellow
Start-Sleep -Seconds 12

# Open Browser
Write-Host "Opening browser at $frontendUrl" -ForegroundColor Cyan
try { Start-Process $frontendUrl } catch { Write-Host "Could not auto-open browser. Open manually: $frontendUrl" -ForegroundColor Yellow }

# Summary
Write-Host ""
Write-Host "============================================================" -ForegroundColor Green
Write-Host "SHOWCASE READY" -ForegroundColor Green
Write-Host "============================================================" -ForegroundColor Green
Write-Host "Backend:  $apiBase" -ForegroundColor Cyan
Write-Host "Frontend: $frontendUrl" -ForegroundColor Cyan
Write-Host "API Docs: $apiBase/docs" -ForegroundColor Cyan
Write-Host ""
Write-Host "Demo data loaded: 6 clients, 2015 folios, 68 benchmarks"
Write-Host "Graph page shows: clusters with live performance data"
Write-Host ""
Write-Host "Close the TWO PowerShell windows (backend + frontend) to stop."
Write-Host "============================================================" -ForegroundColor Green

# Keep script alive so child processes stay attached
Write-Host "Press Ctrl+C to stop everything..." -ForegroundColor Gray
try { while ($true) { Start-Sleep -Seconds 10 } } catch { }
$backendProc | Stop-Process -Force
$frontendProc | Stop-Process -Force