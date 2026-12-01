"""Prepare the local TRADING SIMULATOR environment (Python 3.12.10+)."""

from __future__ import annotations

import argparse
from datetime import datetime
import gzip
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import uuid
from pathlib import Path


ROOT = Path(__file__).resolve().parent
STANDARD = (3, 12, 10)
VENV = ROOT / ".venv"
DEMO_ASSETS = ROOT / "data_sample" / "historical_demo"
DEMO_ARCHIVES = (
    "2026-11-09.sqlite", "2026-11-10.sqlite", "2026-11-11.sqlite",
    "2026-11-12.sqlite", "2026-11-13.sqlite", "2026-11-17.sqlite",
    "2026-11-17_supplement_demo.sqlite",
    # Official VN30 constituents (verified, effective 2025-11-26..2026-11-26) and
    # the 27/11 index/flag observations.
    "2026-11-27_supplement.sqlite",
    # SSI daily bars + securities summary of the VN30 basket, 28/09-27/11/2026 (actual prices), for the
    # 1-month chart. Newer days: collect.py history / thu_bieu_do_thang.bat.
    "2026-11-27_supplement_ssi_bundle.sqlite",
)
# Demo days removed from the package (thin data: 04/11 no Trade, 06/11 Trade of 2 symbols only). An earlier install
# left them in data/market_data, where the app still lists them: move them to data/retired_demo (not read by the app).
RETIRED_DEMO = ("2026-11-04.sqlite", "2026-11-06.sqlite")


def run(command: list[str], *, cwd: Path = ROOT, check: bool = True) -> subprocess.CompletedProcess:
    print("Đang chạy tác vụ cài đặt/cấu hình cần thiết...")
    return subprocess.run(command, cwd=cwd, check=check)


def version_of(executable: str, prefix: tuple[str, ...] = ()) -> tuple[int, int, int] | None:
    try:
        result = subprocess.run(
            [executable, *prefix, "-I", "--version"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = (result.stdout or result.stderr).strip().removeprefix("Python ")
    try:
        parts = tuple(int(part) for part in value.split(".")[:3])
    except ValueError:
        return None
    return parts if result.returncode == 0 and len(parts) == 3 else None


def compatible(version: tuple[int, int, int] | None) -> bool:
    return version is not None and version[:2] == STANDARD[:2] and version >= STANDARD


def python_candidates(explicit: str | None) -> list[tuple[str, tuple[str, ...]]]:
    candidates: list[tuple[str, tuple[str, ...]]] = []
    if explicit:
        candidates.append((explicit, ()))
    else:
        candidates.append((sys.executable, ()))
        local = ROOT / ".local" / "python-3.12.10" / "tools" / ("python.exe" if os.name == "nt" else "python3")
        candidates.append((str(local), ()))
        if os.name == "nt":
            candidates.append((shutil.which("py") or "py", ("-3.12",)))
            candidates.extend((shutil.which(name) or name, ()) for name in ("python.exe", "python3.exe", "python"))
        else:
            candidates.extend((shutil.which(name) or name, ()) for name in ("python3.12", "python3", "python"))
    unique: list[tuple[str, tuple[str, ...]]] = []
    seen: set[tuple[str, tuple[str, ...]]] = set()
    for item in candidates:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def select_base_python(explicit: str | None) -> tuple[str, tuple[str, ...], tuple[int, int, int]]:
    found: list[tuple[str, tuple[str, ...], tuple[int, int, int]]] = []
    venv_prefix = str(VENV.resolve())
    for executable, prefix in python_candidates(explicit):
        if not shutil.which(executable) and not Path(executable).is_file():
            continue
        try:
            resolved = str(Path(executable).resolve())
        except OSError:
            resolved = executable
        if resolved.casefold().startswith(venv_prefix.casefold()):
            continue
        version = version_of(executable, prefix)
        if compatible(version):
            found.append((executable, prefix, version))
    if not found:
        raise RuntimeError(
            "Không tìm thấy Python 3.12.10 trở lên thuộc nhánh 3.12. "
            "Cài Python 3.12.10 từ python.org, bật Python Launcher/PATH rồi chạy lại setup.py."
        )
    return next((item for item in found if item[2] == STANDARD), max(found, key=lambda item: item[2]))


def venv_python() -> Path:
    return VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def ensure_venv(*, recreate: bool, explicit_python: str | None) -> tuple[Path, tuple[int, int, int]]:
    target = venv_python()
    current = version_of(str(target)) if target.is_file() else None
    cfg_ok = (VENV / "pyvenv.cfg").is_file()
    if not recreate and compatible(current) and cfg_ok:
        return target, current  # type: ignore[return-value]

    executable, prefix, base_version = select_base_python(explicit_python)
    if VENV.exists() or VENV.is_symlink():
        if VENV.is_symlink() or (hasattr(VENV, "is_junction") and VENV.is_junction()):
            raise RuntimeError(".venv là liên kết/junction; không tự di chuyển để tránh ảnh hưởng dữ liệu bên ngoài.")
        state_dir = ROOT / ".local"
        state_dir.mkdir(parents=True, exist_ok=True)
        backup = state_dir / f"venv-backup-{uuid.uuid4().hex}"
        shutil.move(str(VENV), str(backup))
        print(f"Đã giữ môi trường cũ tại {backup.relative_to(ROOT)}")

    run([executable, *prefix, "-I", "-m", "venv", str(VENV)])
    created = version_of(str(target))
    if not compatible(created):
        raise RuntimeError("Không khởi chạy được Python tương thích trong .venv mới.")
    print(f"Base Python: {'.'.join(map(str, base_version))}")
    return target, created  # type: ignore[return-value]


def ensure_env_file() -> None:
    env_file = ROOT / ".env"
    if env_file.exists():
        print("Giữ nguyên .env hiện có.")
        return
    example = ROOT / ".env.example"
    if not example.is_file():
        raise RuntimeError("Thiếu .env.example; không tạo .env rỗng.")
    shutil.copy2(example, env_file)
    print("Đã tạo .env từ .env.example; điền credential riêng trên máy này.")


def install_historical_demo() -> bool:
    """Extract the bundled read-only market archives without replacing local files."""
    archives = [(DEMO_ASSETS / (name + ".gz"), name) for name in DEMO_ARCHIVES]
    bundled = [path for path, _ in archives if path.is_file()]
    if not bundled:
        return False
    if len(bundled) != len(archives):
        raise RuntimeError("Bộ dữ liệu lịch sử đi kèm thiếu file. Hãy giải nén lại ZIP đầy đủ.")
    directory = ROOT / "data" / "market_data"
    directory.mkdir(parents=True, exist_ok=True)
    retired_dir = ROOT / "data" / "retired_demo"
    for name in RETIRED_DEMO:
        for path in (directory / name, directory / f"{name}-wal", directory / f"{name}-shm"):
            if not path.is_file():
                continue
            try:
                retired_dir.mkdir(parents=True, exist_ok=True)
                os.replace(path, retired_dir / path.name)
            except OSError:
                print(f"Chưa gỡ được {path.name} (file đang được ứng dụng mở). Chạy stop.bat rồi chạy lại install.bat.")
                continue
            if path.name == name:
                print(f"Đã gỡ ngày demo cũ {name} khỏi danh sách (chuyển sang data/retired_demo).")
    for archive, name in archives:
        destination = directory / name
        if destination.exists():
            continue
        with tempfile.TemporaryDirectory(prefix="demo-import-", dir=directory) as temporary:
            prepared = Path(temporary) / name
            with gzip.open(archive, "rb") as source, prepared.open("xb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)
            try:
                os.link(prepared, destination)
            except FileExistsError:
                pass
    print("Dữ liệu thị trường demo (sáu ngày + nến ngày SSI 28/09–27/11 cho biểu đồ 1 tháng) đã sẵn sàng.")
    return True


def install_dependencies(python: Path) -> None:
    metadata_path = ROOT / "pyproject.toml"
    lock_path = ROOT / "requirements-ssi.lock"
    if not metadata_path.is_file() or not lock_path.is_file():
        raise RuntimeError("Thiếu pyproject.toml hoặc requirements-ssi.lock.")
    with metadata_path.open("rb") as handle:
        metadata = tomllib.load(handle)
    project = metadata["project"]
    requirements = list(metadata.get("build-system", {}).get("requires", []))
    requirements.extend(project.get("dependencies", []))
    for group in project.get("optional-dependencies", {}).values():
        requirements.extend(group)

    pip = [str(python), "-I", "-m", "pip", "--disable-pip-version-check"]
    with tempfile.TemporaryDirectory(prefix="trading-simulator-wheels-") as temp_dir:
        run([
            *pip, "download", "--only-binary=:all:", "--no-deps", "--require-hashes",
            "--dest", temp_dir, "-r", str(lock_path),
        ])
        wheels = sorted(str(path) for path in Path(temp_dir).glob("*.whl"))
        if not wheels:
            raise RuntimeError("Lock dependency không có wheel cài đặt được.")
        run([*pip, "install", "--only-binary=:all:", "--no-compile", *wheels, *requirements])

    site_packages = Path(subprocess.check_output(
        [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        cwd=ROOT,
        text=True,
    ).strip())
    source = os.path.relpath(ROOT / "src", site_packages)
    (site_packages / "trading_simulator_src.pth").write_text(source + "\n", encoding="ascii")


def upgrade_database(python: Path, database: Path) -> None:
    """Existing database at an older revision: back it up, then migrate to Alembic head (no manual step)."""
    import sqlite3
    with sqlite3.connect(database) as connection:
        try:
            current = connection.execute("SELECT version_num FROM alembic_version").fetchone()
        except sqlite3.Error:
            current = None
    head = subprocess.run(
        [str(python), "-c", "from alembic.config import Config; from alembic.script import ScriptDirectory; "
                            "print(ScriptDirectory.from_config(Config('alembic.ini')).get_current_head())"],
        cwd=ROOT, check=True, capture_output=True, text=True,
    ).stdout.strip()
    if current is not None and current[0] == head:
        print("Database đã ở phiên bản mới nhất; giữ nguyên dữ liệu.")
        return
    backup_dir = ROOT / "data" / "backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"trading_simulator-{datetime.now():%Y%m%d-%H%M%S}.db"
    with sqlite3.connect(database) as source, sqlite3.connect(backup) as target:
        source.backup(target)
    print(f"Database bản cũ ({current[0] if current else 'chưa rõ'}): đã sao lưu vào {backup.relative_to(ROOT)}, đang nâng cấp...")
    run([str(python), "-m", "alembic", "upgrade", "head"])
    print("Đã nâng cấp database lên phiên bản mới nhất.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--initialize-database", action="store_true", help="Chỉ tạo DB mới và chạy Alembic khi DB chưa tồn tại.")
    parser.add_argument("--recreate-venv", action="store_true", help="Giữ .venv hiện tại trong .local rồi tạo môi trường mới.")
    parser.add_argument("--python", help="Đường dẫn Python 3.12 tương thích để tạo .venv.")
    args = parser.parse_args()

    python, version = ensure_venv(recreate=args.recreate_venv, explicit_python=args.python)
    print(f"Project Python: {'.'.join(map(str, version))} (chuẩn 3.12.10+ trong nhánh 3.12).")
    ensure_env_file()
    install_dependencies(python)
    historical_demo = install_historical_demo()

    database = ROOT / "data" / "trading_simulator.db"
    if args.initialize_database and not database.exists():
        database.parent.mkdir(parents=True, exist_ok=True)
        run([str(python), "-m", "alembic", "upgrade", "head"])
        print("Đã khởi tạo database SQLite mới ở Alembic head.")
    elif database.exists():
        upgrade_database(python, database)
    else:
        print("Database chưa được tạo. Với clone mới, chạy setup.py --initialize-database.")

    if database.exists():
        result = subprocess.run(
            [str(python), "-B", "-m", "trading_simulator.data.ingestion.business_config_seed"],
            cwd=ROOT,
            check=False,
        )
        if result.returncode == 2:
            print("Business seed chưa đầy đủ; cấu hình hiện có được giữ nguyên. Xem độ phủ lịch trong README.md.")
        elif result.returncode != 0:
            raise RuntimeError("Business seed không hoàn tất; database không được migrate bởi bước seed.")
        else:
            print("Business seed insert-only đã hoàn tất; cấu hình/lịch sử hiện có được giữ nguyên.")
        if historical_demo:
            result = subprocess.run(
                [str(python), "-B", "-m", "trading_simulator.data.ingestion.business_config_seed", "--historical-demo"],
                cwd=ROOT,
                check=False,
            )
            if result.returncode == 2:
                print("Lịch demo còn ngày chưa có cấu hình; dữ liệu hiện hữu đã được giữ.")
            elif result.returncode != 0:
                raise RuntimeError("Seed cấu hình demo chưa hoàn tất. Kiểm tra revision hoặc dữ liệu đi kèm.")
    else:
        print("Bỏ qua seed vì chưa có database.")

    print("Cài đặt hoàn tất. Mở ứng dụng: start.bat (Windows) hoặc python start.py; trình duyệt tự mở http://127.0.0.1:8501.")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.stderr.reconfigure(errors="backslashreplace")
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Setup dừng: {exc}", file=sys.stderr)
        raise SystemExit(1)
