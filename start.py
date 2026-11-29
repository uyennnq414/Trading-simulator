"""Start FastAPI and Streamlit locally without changing project data."""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from stop import pid_alive, stop_entry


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


def process_flags() -> int:
    if os.name != "nt":
        return 0
    return subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW


def spawn(role: str, argv: list[str], env: dict[str, str], stdout_path: Path, stderr_path: Path) -> tuple[dict, subprocess.Popen]:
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
    return {
        "pid": process.pid,
        "role": role,
        "command": argv[1:],
        "executable": os.path.relpath(VENV_PYTHON, ROOT),
        "process_group": process.pid if os.name != "nt" else None,
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
    }, process


def wait_until_ready(process: subprocess.Popen, path: str, role: str) -> None:
    opener = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + 45
    while process.poll() is None and time.monotonic() < deadline:
        try:
            with opener.open(path, timeout=1) as response:
                if response.status == 200:
                    return
        except (OSError, URLError):
            time.sleep(0.25)
    exit_code = process.poll()
    if exit_code is not None:
        raise RuntimeError(f"{role} đã thoát khi khởi động (mã {exit_code}); xem log trong .local.")
    raise RuntimeError(f"{role} chưa sẵn sàng; xem log trong .local.")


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
    # Historical Replay là chế độ giao dịch duy nhất; SSI/NEO chỉ dùng cho bộ thu thập (collect.py).
    parser.add_argument("--source", choices=("SQLITE_HISTORICAL",), default="SQLITE_HISTORICAL")
    parser.add_argument("--historical-at", help="Mốc lịch sử ISO 8601 có múi giờ, ví dụ 2026-11-13T10:00:00+07:00.")
    parser.add_argument("--confirm-switch", action="store_true", help="Xác nhận lưu trữ phiên hiện tại và mở phiên CASH mới.")
    parser.add_argument("--restart-backend", action="store_true",
                        help="Chỉ khởi động lại FastAPI (đổi ngày từ giao diện); Streamlit đang chạy được giữ nguyên.")
    args = parser.parse_args()
    if args.confirm_switch and (args.source is None or args.read_only_startup):
        parser.error("--confirm-switch cần --source và chế độ vận hành có ghi nghiệp vụ.")
    if args.historical_at and args.source != "SQLITE_HISTORICAL":
        parser.error("--historical-at cần --source SQLITE_HISTORICAL")
    if args.historical_at:
        from datetime import datetime

        try:
            if datetime.fromisoformat(args.historical_at).utcoffset() is None:
                raise ValueError
        except ValueError:
            parser.error("--historical-at phải là thời gian ISO 8601 có múi giờ.")

    if not VENV_PYTHON.is_file():
        raise RuntimeError("Chưa có .venv. Chạy python setup.py trước.")
    version = python_version(VENV_PYTHON)
    if version is None or version[:2] != (3, 12) or version < (3, 12, 10):
        raise RuntimeError(".venv cần Python 3.12.10 trở lên trong nhánh 3.12. Chạy python setup.py để sửa môi trường.")
    if not (ROOT / ".env").is_file():
        raise RuntimeError("Thiếu .env. Chạy python setup.py (bản demo không cần khóa API).")
    if not DATABASE.is_file():
        raise RuntimeError("Thiếu database SQLite. Với clone mới, chạy python setup.py --initialize-database.")

    previous: dict = {}
    if STATE_FILE.is_file():
        try:
            previous = json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("Không đọc được .local/runtime-processes.json; kiểm tra trước khi khởi động.") from exc
    frontend_entry = previous.get("frontend")
    if args.restart_backend:
        # Day switch from the UI: keep the running Streamlit (no "Connection error"), replace only FastAPI.
        if not frontend_entry or not pid_alive(int(frontend_entry["pid"])):
            raise RuntimeError("Streamlit chưa chạy; dùng python start.py để mở cả hai tiến trình.")
        if previous.get("backend") and not stop_entry(previous["backend"]):
            raise RuntimeError("Không dừng được FastAPI hiện tại; kiểm tra tiến trình.")
        deadline = time.monotonic() + 30
        while True:
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", 8000)) != 0:
                    break
            if time.monotonic() > deadline:
                raise RuntimeError("Cổng 8000 chưa được giải phóng; chạy python stop.py rồi start.py.")
            time.sleep(0.5)
    else:
        active = [entry for entry in (previous.get("backend"), frontend_entry) if entry and pid_alive(int(entry["pid"]))]
        if active:
            raise RuntimeError("Có tiến trình từ lần chạy trước còn hoạt động; chạy python stop.py trước.")
        for port in (8000, 8501):
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    raise RuntimeError(f"Cổng {port} đang được sử dụng; kiểm tra tiến trình hiện có.")

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.setdefault("PYTHONFAULTHANDLER", "1")
    source_path = str(ROOT / "src")
    env["PYTHONPATH"] = source_path + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["MARKET_DATA_SOURCE"] = args.source  # luôn SQLITE_HISTORICAL, kể cả khi .env cũ còn SSI_REALTIME
    if args.historical_at:
        env["HISTORICAL_AS_OF"] = args.historical_at
    if args.read_only_startup:
        env["TRADING_SIMULATOR_READ_ONLY_STARTUP"] = "1"
    if args.confirm_switch:
        from uuid import uuid4

        env["TRADING_SIMULATOR_CONFIRM_SWITCH"] = uuid4().hex
    read_only = env.get("TRADING_SIMULATOR_READ_ONLY_STARTUP", "").strip().casefold() in {"1", "true", "yes"}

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
    state: dict = {"backend": None, "frontend": None, "read_only_startup": read_only}
    new_frontend = not args.restart_backend
    try:
        state["backend"], backend = spawn("backend", backend_args, env, STATE_DIR / "backend-console.log", STATE_DIR / "backend-console-error.log")
        wait_until_ready(backend, "http://127.0.0.1:8000/health", "FastAPI")
        if new_frontend:
            state["frontend"], frontend = spawn("frontend", frontend_args, env, STATE_DIR / "frontend-console.log", STATE_DIR / "frontend-console-error.log")
            wait_until_ready(frontend, "http://127.0.0.1:8501/_stcore/health", "Streamlit")
        else:
            state["frontend"] = frontend_entry
        temp_file = STATE_FILE.with_suffix(".tmp")
        temp_file.write_text(json.dumps(state, indent=2), encoding="utf-8")
        temp_file.replace(STATE_FILE)
    except BaseException:
        if new_frontend:
            terminate_new_process(state["frontend"])
        terminate_new_process(state["backend"])
        raise

    print("FastAPI:   http://127.0.0.1:8000")
    print("Streamlit: http://127.0.0.1:8501")
    if read_only:
        print("ReadOnlyStartup: bật; scheduler nghiệp vụ và phục hồi lệnh chờ được tắt.")
    print("Dừng hai tiến trình bằng: python stop.py")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.stderr.reconfigure(errors="backslashreplace")
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Không khởi động được: {exc}", file=sys.stderr)
        raise SystemExit(1)
