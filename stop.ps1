$ErrorActionPreference = "Stop"
$ProjectRoot = $PSScriptRoot
$StatePath = Join-Path $ProjectRoot ".local\runtime-processes.json"
if (-not (Test-Path -LiteralPath $StatePath)) {
    $State = [pscustomobject]@{ backend = $null; frontend = $null }
} else {
    $State = Get-Content -LiteralPath $StatePath -Raw | ConvertFrom-Json
}
$Targets = @(
    @{ entry = $State.backend; match = "uvicorn\s+trading_simulator\.app\.main:app" },
    @{ entry = $State.frontend; match = "streamlit\s+run\s+.*streamlit_app\.py" }
)
foreach ($Target in $Targets) {
    $Entry = $Target.entry
    if (-not $Entry) { continue }
    $ProcessInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $([int]$Entry.pid)" -ErrorAction SilentlyContinue
    if (-not $ProcessInfo) { continue }
    if ($ProcessInfo.CommandLine -notmatch $Target.match) {
        Write-Warning "PID $($Entry.pid) no longer matches the recorded app command; left it running."
        continue
    }
    Stop-Process -Id ([int]$Entry.pid) -Force
    Write-Host "Stopped $($Entry.command) (PID $($Entry.pid))."
}

# A Windows venv launcher may leave its Python child alive. Only target the
# exact app commands whose interpreter path is inside this project.
$AppProcesses = Get-CimInstance Win32_Process -Filter "name = 'python.exe'" | Where-Object {
    $_.CommandLine -and $_.CommandLine.Contains($ProjectRoot) -and
    $_.CommandLine -match '(uvicorn\s+trading_simulator\.app\.main:app|streamlit\s+run\s+src/trading_simulator/app/streamlit_app\.py)'
}
foreach ($AppProcess in $AppProcesses) {
    Stop-Process -Id $AppProcess.ProcessId -Force -ErrorAction SilentlyContinue
    Write-Host "Stopped remaining project app process (PID $($AppProcess.ProcessId))."
}
if (Test-Path -LiteralPath $StatePath) { Remove-Item -LiteralPath $StatePath -Force }
