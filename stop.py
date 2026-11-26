"""Stop only the application processes recorded by start.py."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / ".local" / "runtime-processes.json"
VENV_ROOT = (ROOT / ".venv").resolve()


def windows_process_info(pid: int) -> tuple[str, str] | None:
    """Return executable and command line through native Windows process APIs."""
    if os.name != "nt":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.QueryFullProcessImageNameW.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)
    ]
    kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    ntdll.NtQueryInformationProcess.restype = ctypes.c_long
    access = 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
    handle = kernel32.OpenProcess(access, False, pid)
    if not handle:
        return None
    try:
        image_buffer = ctypes.create_unicode_buffer(32768)
        image_size = ctypes.c_ulong(len(image_buffer))
        if not kernel32.QueryFullProcessImageNameW(handle, 0, image_buffer, ctypes.byref(image_size)):
            return None

        class UnicodeString(ctypes.Structure):
            _fields_ = [
                ("Length", ctypes.c_ushort),
                ("MaximumLength", ctypes.c_ushort),
                ("Buffer", ctypes.c_void_p),
            ]

        required = ctypes.c_ulong(0)
        # ProcessCommandLineInformation is 60 on supported Windows versions.
        ntdll.NtQueryInformationProcess(handle, 60, None, 0, ctypes.byref(required))
        if not required.value:
            return image_buffer.value, ""
        command_buffer = ctypes.create_string_buffer(required.value + 2)
        status = ntdll.NtQueryInformationProcess(
            handle, 60, command_buffer, len(command_buffer), ctypes.byref(required)
        )
        if status != 0:
            return image_buffer.value, ""
        command = ctypes.cast(command_buffer, ctypes.POINTER(UnicodeString)).contents
        command_line = ctypes.wstring_at(command.Buffer, command.Length // 2) if command.Buffer else ""
        return image_buffer.value, command_line
    finally:
        kernel32.CloseHandle(handle)


def process_info(pid: int) -> tuple[str, str] | None:
    if os.name == "nt":
        return windows_process_info(pid)
    proc = Path("/proc") / str(pid)
    if proc.is_dir():
        try:
            raw = (proc / "cmdline").read_bytes().split(b"\0")
            command = " ".join(item.decode(errors="replace") for item in raw if item)
            executable = raw[0].decode(errors="replace") if raw else ""
            return executable, command
        except OSError:
            return None
    # macOS does not expose /proc; ps is the native process-inspection utility.
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, check=False)
        command = result.stdout.strip()
        if result.returncode or not command:
            return None
        executable = command.split(maxsplit=1)[0].strip('"')
        return executable, command
    except OSError:
        return None


def path_is_within_venv(path: str) -> bool:
    try:
        # Keep the lexical path: on POSIX, .venv/bin/python is commonly a symlink
        # to the system interpreter even though it was launched from this project.
        candidate = Path(os.path.abspath(path))
        lexical_venv = Path(os.path.abspath(ROOT / ".venv"))
        candidate.relative_to(lexical_venv)
        return True
    except (OSError, ValueError):
        return False


def command_matches(role: str, command: str) -> bool:
    normalized = command.replace("\\", "/").lower()
    if role == "backend":
        return "uvicorn" in normalized and "trading_simulator.app.main:app" in normalized
    if role == "frontend":
        return "streamlit" in normalized and "streamlit_app.py" in normalized
    return False


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def stop_entry(entry: dict) -> bool:
    role = str(entry.get("role") or entry.get("command") or "")
    if role not in {"backend", "frontend"}:
        command_text = " ".join(entry.get("command", [])) if isinstance(entry.get("command"), list) else str(entry.get("command", ""))
        role = "backend" if "uvicorn" in command_text else "frontend" if "streamlit" in command_text else ""
    try:
        pid = int(entry["pid"])
    except (KeyError, TypeError, ValueError):
        print("Bỏ qua mục tiến trình không hợp lệ trong state file.")
        return False
    if not pid_alive(pid):
        print(f"Tiến trình {role or 'ứng dụng'} (PID {pid}) đã dừng.")
        return True

    info = process_info(pid)
    if not info or not path_is_within_venv(info[0]) or not command_matches(role, info[1]):
        print(f"Giữ nguyên PID {pid}: không xác minh được đây là tiến trình {role or 'ứng dụng'} của .venv dự án.")
        return False

    try:
        if os.name == "nt":
            result = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False)
            if result.returncode != 0 and pid_alive(pid):
                print(f"Không dừng được PID {pid}; xem quyền tiến trình.")
                return False
        elif entry.get("process_group") == pid:
            os.killpg(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except (OSError, ProcessLookupError):
        if pid_alive(pid):
            print(f"Không dừng được PID {pid}.")
            return False

    deadline = time.monotonic() + 5
    while pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    if pid_alive(pid) and os.name != "nt":
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    if pid_alive(pid):
        print(f"PID {pid} vẫn còn hoạt động; giữ state file để kiểm tra tiếp.")
        return False
    print(f"Đã dừng {role} (PID {pid}).")
    return True


def main() -> int:
    argparse.ArgumentParser(description=__doc__).parse_args()
    if not STATE_FILE.exists():
        print("Không có state file; không có tiến trình nào được ghi nhận.")
        return 0
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("Không đọc được .local/runtime-processes.json; không dừng PID nào.") from exc

    results = [stop_entry(entry) for entry in (state.get("backend"), state.get("frontend")) if entry]
    if all(results):
        STATE_FILE.unlink(missing_ok=True)
    elif not results:
        STATE_FILE.unlink(missing_ok=True)
    return 0 if all(results) else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Không dừng được ứng dụng: {exc}", file=sys.stderr)
        raise SystemExit(1)
