"""Restart the local app with another historical day from the UI (Historical Replay is the only mode).

Only FastAPI is restarted (``start.py --restart-backend``); the running Streamlit stays connected and reloads
once the backend serves the new day. A full stop/start is the fallback when that is not possible.

The FastAPI lifespan configures the market source, the historical clock and the
simulation session at startup. Rather than re-wiring those objects inside a
running process, the UI launches a detached helper (this file run as a script)
that runs the existing ``stop.py`` and ``start.py`` with the chosen arguments.
The browser reconnects to Streamlit automatically once the new processes are up.

Windows: ``stop.py`` uses ``taskkill /T`` which also kills children of the
Streamlit process. The helper therefore re-launches itself once ("detach" stage)
and the first copy exits immediately, so the worker is no longer a descendant of
Streamlit when ``stop.py`` runs. Only plain arguments are passed; no shell is used.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
LOG_FILE = PROJECT_ROOT / ".local" / "runtime-switch.log"


def historical_days() -> tuple[date, ...]:
    """Days in the Historical store: the six packaged demo days plus days published by collect.py."""
    from trading_simulator.data.ingestion.historical_data_loader import HistoricalDataLoader

    return HistoricalDataLoader().available_days()


def start_arguments(source: str, *, day: date | None = None, new_session: bool = True) -> list[str]:
    """Build ``start.py`` arguments; ``new_session`` opens a fresh 1 tỷ VND session."""
    if source != "SQLITE_HISTORICAL":
        raise ValueError("Chỉ hỗ trợ Historical Replay (SQLite lịch sử); giao dịch realtime đã tắt.")
    if day not in historical_days():
        raise ValueError("Ngày mô phỏng không có trong kho dữ liệu Historical.")
    args = ["--source", "SQLITE_HISTORICAL", "--historical-at", f"{day.isoformat()}T09:00:00+07:00"]
    return [*args, "--confirm-switch"] if new_session else args


def _spawn(command: list[str]) -> None:
    LOG_FILE.parent.mkdir(exist_ok=True)
    with LOG_FILE.open("ab") as output:
        if os.name == "nt":
            flags = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            subprocess.Popen(
                command, cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                creationflags=flags, close_fds=True,
            )
        else:
            subprocess.Popen(
                command, cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                start_new_session=True, close_fds=True,
            )


def schedule_restart(arguments: list[str]) -> None:
    """Called by the UI: start the detach stage and return immediately."""
    if not (PROJECT_ROOT / "start.py").is_file() or not (PROJECT_ROOT / "stop.py").is_file():
        raise RuntimeError("Không tìm thấy start.py/stop.py trong thư mục dự án.")
    _spawn([sys.executable, str(Path(__file__).resolve()), "detach", sys.executable, *arguments])


def _log(message: str) -> None:
    LOG_FILE.parent.mkdir(exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as output:
        output.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}\n")


def _main(argv: list[str]) -> int:
    stage, python, args = argv[0], argv[1], argv[2:]
    if stage == "detach":
        # Re-launch as the worker and exit, leaving the worker without a live parent.
        _spawn([python, str(Path(__file__).resolve()), "work", python, *args])
        return 0
    time.sleep(1.0)  # let the UI finish its response
    # Preferred: restart FastAPI only. Streamlit keeps running, so the page never shows "Connection error";
    # it waits for the backend of the new day and reloads by itself.
    _log("Khởi động lại FastAPI: start.py --restart-backend " + " ".join(args))
    quick = subprocess.run([python, "start.py", "--restart-backend", *args], cwd=PROJECT_ROOT, check=False)
    _log(f"start.py --restart-backend kết thúc với mã {quick.returncode}")
    if quick.returncode == 0:
        return 0
    _log("Dừng ứng dụng hiện tại: stop.py")
    stopped = subprocess.run([python, "stop.py"], cwd=PROJECT_ROOT, check=False)
    _log(f"stop.py kết thúc với mã {stopped.returncode}")
    for _ in range(30):  # wait for ports 8000/8501 to be released
        if subprocess.run([python, "-c", _PORTS_FREE], cwd=PROJECT_ROOT, check=False).returncode == 0:
            break
        time.sleep(1.0)
    _log("Khởi động lại: start.py " + " ".join(args))
    started = subprocess.run([python, "start.py", *args], cwd=PROJECT_ROOT, check=False)
    _log(f"start.py kết thúc với mã {started.returncode}")
    return started.returncode


_PORTS_FREE = (
    "import socket,sys\n"
    "for p in (8000,8501):\n"
    "    s=socket.socket(); s.settimeout(0.3)\n"
    "    busy=s.connect_ex(('127.0.0.1',p))==0; s.close()\n"
    "    if busy: sys.exit(1)\n"
)


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
