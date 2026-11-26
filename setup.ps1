param(
    [switch]$InitializeDatabase,
    [switch]$RecreateVenv,
    [string]$PythonPath
)

$ErrorActionPreference = "Stop"
$ProjectRoot = $PSScriptRoot
Set-Location -LiteralPath $ProjectRoot

$StandardPython = [version]"3.12.10"
$InstallHelp = "Install Python 3.12.10 for Windows from https://www.python.org/downloads/release/python-31210/ and enable the Python launcher or add Python to PATH. Then rerun .\setup.ps1."
$VenvPath = Join-Path $ProjectRoot ".venv"
$VenvPython = Join-Path $VenvPath "Scripts\python.exe"

function Get-PythonVersion {
    param([string]$Executable, [string[]]$LauncherArgs = @())

    if (-not $Executable -or -not (Test-Path -LiteralPath $Executable -PathType Leaf)) {
        return $null
    }
    $ErrorActionPreference = "Continue"
    $Result = & $Executable @LauncherArgs -I --version 2>$null
    if ($LASTEXITCODE -eq 0 -and [string]$Result -match '^Python\s+(\d+\.\d+\.\d+)$') {
        return [version]$Matches[1]
    }
    return $null
}

function Test-CompatiblePython {
    param([version]$Version)

    return ($null -ne $Version -and $Version.Major -eq 3 -and
        $Version.Minor -eq 12 -and $Version -ge $StandardPython)
}

$VenvVersion = Get-PythonVersion $VenvPython
if ($RecreateVenv -or -not (Test-CompatiblePython $VenvVersion) -or
    -not (Test-Path -LiteralPath (Join-Path $VenvPath "pyvenv.cfg") -PathType Leaf)) {
    $Candidates = @()
    if ($PythonPath) {
        $ResolvedPython = Resolve-Path -LiteralPath $PythonPath -ErrorAction SilentlyContinue
        if ($ResolvedPython) {
            $Candidates += @{ Exe = $ResolvedPython.Path; PythonArgs = @() }
        }
    } else {
        $Candidates += @{
            Exe = (Join-Path $ProjectRoot ".local\python-3.12.10\tools\python.exe")
            PythonArgs = @()
        }
        $Launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue
        if ($Launcher) {
            $Candidates += @{ Exe = $Launcher.Source; PythonArgs = @("-3.12") }
        }
        foreach ($Python in (Get-Command python.exe,python3.exe -CommandType Application -All -ErrorAction SilentlyContinue)) {
            $Candidates += @{ Exe = $Python.Source; PythonArgs = @() }
        }
    }

    $Selected = $null
    $SelectedVersion = $null
    foreach ($Candidate in $Candidates) {
        $Version = Get-PythonVersion $Candidate.Exe $Candidate.PythonArgs
        if (Test-CompatiblePython $Version) {
            if ($null -eq $Selected -or $Version -eq $StandardPython -or $Version -gt $SelectedVersion) {
                $Selected = $Candidate
                $SelectedVersion = $Version
            }
            if ($Version -eq $StandardPython) { break }
        }
    }
    if ($null -eq $Selected) { throw "No compatible Python interpreter found. $InstallHelp" }

    if (Test-Path -LiteralPath $VenvPath) {
        $StateDirectory = Join-Path $ProjectRoot ".local"
        New-Item -ItemType Directory -Force -Path $StateDirectory | Out-Null
        foreach ($Path in @($VenvPath, $StateDirectory)) {
            if ((Get-Item -LiteralPath $Path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw "Review the linked directory before repairing .venv: $Path"
            }
        }
        $BackupName = "venv-backup-" + [guid]::NewGuid().ToString("N")
        Move-Item -LiteralPath $VenvPath -Destination (Join-Path $StateDirectory $BackupName)
        Write-Host "Moved the previous .venv to .local\$BackupName."
    }

    $BasePython = $Selected.Exe
    $BasePythonArgs = $Selected.PythonArgs
    & $BasePython @BasePythonArgs -I -m venv $VenvPath
    if ($LASTEXITCODE -ne 0) { throw "Could not create .venv with Python $SelectedVersion." }
    $VenvVersion = Get-PythonVersion $VenvPython
    if (-not (Test-CompatiblePython $VenvVersion)) { throw "The new .venv Python could not be started." }
}
Write-Host "Project Python: $VenvVersion (standard: $StandardPython)."

if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot ".env"))) {
    Copy-Item -LiteralPath (Join-Path $ProjectRoot ".env.example") -Destination (Join-Path $ProjectRoot ".env")
    Write-Host "Created .env from .env.example. Add your own SSI credentials locally."
} else {
    Write-Host "Kept existing .env unchanged."
}

# Verify locked wheels separately: pip's hash mode requires every dependency to be pinned.
# Load all declared dependencies without building the project or any source distribution.
$InstallDependencies = @'
from pathlib import Path
import os
import subprocess
import sys
import sysconfig
import tempfile
import tomllib

root = Path.cwd()
with (root / "pyproject.toml").open("rb") as config:
    metadata = tomllib.load(config)

project = metadata["project"]
requirements = list(metadata.get("build-system", {}).get("requires", []))
requirements.extend(project["dependencies"])
for group in project.get("optional-dependencies", {}).values():
    requirements.extend(group)

pip = [sys.executable, "-I", "-m", "pip", "--disable-pip-version-check"]
with tempfile.TemporaryDirectory(prefix="trading-simulator-wheels-") as folder:
    subprocess.run(
        [*pip, "download", "--only-binary=:all:", "--no-deps", "--require-hashes",
         "--dest", folder, "-r", str(root / "requirements-ssi.lock")],
        check=True,
    )
    wheels = sorted(str(path) for path in Path(folder).glob("*.whl"))
    if not wheels:
        raise RuntimeError("The dependency lock contains no installable wheels.")
    subprocess.run(
        [*pip, "install", "--only-binary=:all:", "--no-compile",
         *wheels, *requirements],
        check=True,
    )

# Make the source package available to the project interpreter without an editable build.
site_packages = Path(sysconfig.get_path("purelib"))
source = os.path.relpath(root / "src", site_packages)
(site_packages / "trading_simulator_src.pth").write_text(source + "\n", encoding="ascii")
'@
$InstallDependencies | & $VenvPython -I -
if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed." }

$DatabasePath = Join-Path $ProjectRoot "data\trading_simulator.db"
if ($InitializeDatabase -and -not (Test-Path -LiteralPath $DatabasePath)) {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $DatabasePath) | Out-Null
    & $VenvPython -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) { throw "Initial SQLite migration failed; inspect the Alembic error before retrying." }
    Write-Host "Initialized the new SQLite database at the current Alembic head."
} elseif (Test-Path -LiteralPath $DatabasePath) {
    Write-Host "Kept existing SQLite database and revision; no migration was run."
} else {
    Write-Host "No database created. For a new clone only, rerun with -InitializeDatabase."
}

$SeedIncomplete = $false
if (Test-Path -LiteralPath $DatabasePath) {
    # Offline, insert-only seed. The module checks supported revisions 0027/0028 and preserves all
    # existing versions/history; it never runs Alembic or requests market data.
    & $VenvPython -B -m trading_simulator.data.ingestion.business_config_seed
    $SeedExitCode = $LASTEXITCODE
    if ($SeedExitCode -eq 2) {
        $SeedIncomplete = $true
        Write-Warning "Business seed PARTIAL. See NEEDS_CALENDAR/BLOCKED dates above; existing configuration was preserved."
    } elseif ($SeedExitCode -ne 0) {
        throw "Business seed could not finish. Review the reported cause; setup did not migrate the existing database."
    }
} else {
    $SeedIncomplete = $true
}

if ($SeedIncomplete) {
    Write-Host "Environment setup finished; business configuration is not complete. See the calendar coverage section in README.md."
} else {
    Write-Host "Setup complete. Use .\start.ps1 to launch the local API and Streamlit UI."
}
