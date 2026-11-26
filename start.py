"""Start FastAPI and Streamlit locally without changing project data."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent
VENV_PYTHON = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
DATABASE = ROOT / "data" / "trading_simulator.db"
STATE_DIR = ROOT / ".local"
STATE_FILE = STATE_DIR / "runtime-processes.json"


def python_version(executable: Path) -> tuple[int, int, int] | None:
    try:
        output = subprocess.check_output([str(executable), "-I", "--version"], text=True, stderr=subprocess.STDOUT, timeout=8)
        parts = tuple(int(part) for part in output.strip().split()[-1].split(".")[:3])
        return parts if len(parts) == 3 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def process_flags() -> int:
    if os.name != "nt":
        return 0
    return getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)


def spawn(role: str, argv: list[str], env: dict[str, str], stdout_path: Path, stderr_path: Path) -> dict:
    with stdout_path.open("ab") as stdout, stderr_path.open("ab") as stderr:
        process = subprocess.Popen(
            argv,
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            creationflags=process_flags(),
            start_new_session=(os.name != "nt"),
            close_fds=True,
        )
    time.sleep(0.8)
    if process.poll() is not None:
        raise RuntimeError(f"{role} đã thoát ngay khi khởi động; xem log trong .local.")
    return {
        "pid": process.pid,
        "role": role,
        "command": argv[1:],
        "executable": os.path.relpath(VENV_PYTHON, ROOT),
        "process_group": process.pid if os.name != "nt" else None,
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def terminate_new_process(entry: dict | None) -> None:
    if not entry:
        return
    pid = int(entry["pid"])
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False)
        else:
            os.killpg(pid, 15)
    except (OSError, ValueError):
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--read-only-startup", action="store_true", help="Khởi động API ở chế độ chỉ xem, tắt scheduler ghi nghiệp vụ.")
    args = parser.parse_args()

    if not VENV_PYTHON.is_file():
        raise RuntimeError("Chưa có .venv. Chạy python setup.py trước.")
    version = python_version(VENV_PYTHON)
    if version is None or version[:2] != (3, 12) or version < (3, 12, 10):
        raise RuntimeError(".venv cần Python 3.12.10 trở lên trong nhánh 3.12. Chạy python setup.py để sửa môi trường.")
    if not (ROOT / ".env").is_file():
        raise RuntimeError("Thiếu .env. Chạy python setup.py và điền cấu hình SSI trên máy này.")
    if not DATABASE.is_file():
        raise RuntimeError("Thiếu database SQLite. Với clone mới, chạy python setup.py --initialize-database.")

    if STATE_FILE.is_file():
        try:
            previous = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("Không đọc được .local/runtime-processes.json; kiểm tra trước khi khởi động.") from exc
        active = [entry for entry in (previous.get("backend"), previous.get("frontend")) if entry and pid_alive(int(entry["pid"]))]
        if active:
            raise RuntimeError("Có tiến trình từ lần chạy trước còn hoạt động; chạy python stop.py trước.")

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    source_path = str(ROOT / "src")
    env["PYTHONPATH"] = source_path + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    if args.read_only_startup:
        env["TRADING_SIMULATOR_READ_ONLY_STARTUP"] = "1"

    backend_args = [
        str(VENV_PYTHON), "-m", "uvicorn", "trading_simulator.app.main:app",
        "--app-dir", "src", "--host", "127.0.0.1", "--port", "8000",
    ]
    frontend_args = [
        str(VENV_PYTHON), "-m", "streamlit", "run", "src/trading_simulator/app/streamlit_app.py",
        "--server.address", "127.0.0.1", "--server.port", "8501",
        "--server.headless", "true", "--browser.gatherUsageStats", "false",
        "--client.showErrorDetails", "none",
    ]
    state: dict = {"backend": None, "frontend": None, "read_only_startup": bool(args.read_only_startup)}
    try:
        state["backend"] = spawn("backend", backend_args, env, STATE_DIR / "backend-console.log", STATE_DIR / "backend-console-error.log")
        state["frontend"] = spawn("frontend", frontend_args, env, STATE_DIR / "frontend-console.log", STATE_DIR / "frontend-console-error.log")
        temp_file = STATE_FILE.with_suffix(".tmp")
        temp_file.write_text(json.dumps(state, indent=2), encoding="utf-8")
        temp_file.replace(STATE_FILE)
    except Exception:
        terminate_new_process(state["frontend"])
        terminate_new_process(state["backend"])
        raise

    print("FastAPI:   http://127.0.0.1:8000")
    print("Streamlit: http://127.0.0.1:8501")
    if args.read_only_startup:
        print("ReadOnlyStartup: bật; scheduler nghiệp vụ và phục hồi lệnh chờ được tắt.")
    print("Dừng hai tiến trình bằng: python stop.py")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Không khởi động được: {exc}", file=sys.stderr)
        raise SystemExit(1)
