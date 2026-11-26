param([switch]$ReadOnlyStartup)

$ErrorActionPreference = "Stop"
$ProjectRoot = $PSScriptRoot
Set-Location -LiteralPath $ProjectRoot

$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$DatabasePath = Join-Path $ProjectRoot "data\trading_simulator.db"
$StateDirectory = Join-Path $ProjectRoot ".local"
$StatePath = Join-Path $StateDirectory "runtime-processes.json"

if (-not (Test-Path -LiteralPath $VenvPython)) { throw "Run .\setup.ps1 first; .venv is missing." }
$PythonVersion = & {
    $ErrorActionPreference = "Continue"
    & $VenvPython -I --version 2>$null
}
$VersionMatch = [regex]::Match([string]$PythonVersion, '^Python (3\.12\.\d+)$')
if ($LASTEXITCODE -ne 0 -or -not $VersionMatch.Success -or
    [version]$VersionMatch.Groups[1].Value -lt [version]"3.12.10") {
    throw "Project .venv requires a working Python 3.12.10 or later 3.12 patch. Run .\setup.ps1 to repair it."
}
if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot ".env"))) { throw "Run .\setup.ps1 first; .env is missing." }
if (-not (Test-Path -LiteralPath $DatabasePath)) { throw "SQLite database is missing. On a new clone run .\setup.ps1 -InitializeDatabase." }

if (Test-Path -LiteralPath $StatePath) {
    $Previous = Get-Content -LiteralPath $StatePath -Raw | ConvertFrom-Json
    foreach ($Entry in @($Previous.backend, $Previous.frontend)) {
        if ($Entry -and (Get-Process -Id ([int]$Entry.pid) -ErrorAction SilentlyContinue)) {
            throw "A process started by this script is still running (PID $($Entry.pid)); use .\stop.ps1 first."
        }
    }
}

$BackendArgs = @(
    "-m", "uvicorn", "trading_simulator.app.main:app",
    "--app-dir", "src", "--host", "127.0.0.1", "--port", "8000"
)
$FrontendArgs = @(
    "-m", "streamlit", "run", "src/trading_simulator/app/streamlit_app.py",
    "--server.address", "127.0.0.1", "--server.port", "8501",
    "--server.headless", "true", "--browser.gatherUsageStats", "false",
    "--client.showErrorDetails", "none"
)

$Backend = $null
$Frontend = $null
$PreviousPythonPath = $env:PYTHONPATH
$BackendOutput = Join-Path $StateDirectory "backend-console.log"
$BackendError = Join-Path $StateDirectory "backend-console-error.log"
$FrontendOutput = Join-Path $StateDirectory "frontend-console.log"
$FrontendError = Join-Path $StateDirectory "frontend-console-error.log"
try {
    New-Item -ItemType Directory -Force -Path $StateDirectory | Out-Null
    $PreviousReadOnlyMode = $env:TRADING_SIMULATOR_READ_ONLY_STARTUP
    try {
        $SourcePath = Join-Path $ProjectRoot "src"
        if ([string]::IsNullOrWhiteSpace($PreviousPythonPath)) {
            $env:PYTHONPATH = $SourcePath
        } else {
            $env:PYTHONPATH = $SourcePath + [IO.Path]::PathSeparator + $PreviousPythonPath
        }
        if ($ReadOnlyStartup) { $env:TRADING_SIMULATOR_READ_ONLY_STARTUP = "1" }
        $Backend = Start-Process -FilePath $VenvPython -ArgumentList $BackendArgs `
            -WorkingDirectory $ProjectRoot -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput $BackendOutput -RedirectStandardError $BackendError
        Start-Sleep -Seconds 1
        if ($Backend.HasExited) { throw "FastAPI process exited during startup; inspect the application log." }

        $Frontend = Start-Process -FilePath $VenvPython -ArgumentList $FrontendArgs `
            -WorkingDirectory $ProjectRoot -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput $FrontendOutput -RedirectStandardError $FrontendError
        if ($Frontend.HasExited) { throw "Streamlit process exited during startup; inspect the process output." }
    } finally {
        if ($ReadOnlyStartup) {
            if ($null -eq $PreviousReadOnlyMode) {
                Remove-Item Env:TRADING_SIMULATOR_READ_ONLY_STARTUP -ErrorAction SilentlyContinue
            } else {
                $env:TRADING_SIMULATOR_READ_ONLY_STARTUP = $PreviousReadOnlyMode
            }
        }
        if ([string]::IsNullOrWhiteSpace($PreviousPythonPath)) {
            Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
        } else {
            $env:PYTHONPATH = $PreviousPythonPath
        }
    }

    [ordered]@{
        backend = @{ pid = $Backend.Id; command = "uvicorn trading_simulator.app.main:app" }
        frontend = @{ pid = $Frontend.Id; command = "streamlit streamlit_app.py" }
        read_only_startup = [bool]$ReadOnlyStartup
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $StatePath -Encoding utf8

    Write-Host "FastAPI:   http://127.0.0.1:8000  (PID $($Backend.Id))"
    Write-Host "Streamlit: http://127.0.0.1:8501  (PID $($Frontend.Id))"
    if ($ReadOnlyStartup) { Write-Host "Read-only startup: settlement/EOD scheduler and pending-order recovery are disabled." }
    Write-Host "Stop both processes with .\stop.ps1. Each service has its own terminal window."
} catch {
    if ($Frontend -and -not $Frontend.HasExited) { Stop-Process -Id $Frontend.Id -Force -ErrorAction SilentlyContinue }
    if ($Backend -and -not $Backend.HasExited) { Stop-Process -Id $Backend.Id -Force -ErrorAction SilentlyContinue }
    throw
}
