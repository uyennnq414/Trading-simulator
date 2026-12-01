"""Bộ thu thập dữ liệu thị trường (tùy chọn) cho Trading Simulator: SSI hoặc NEO, không chạy song song.

Chạy độc lập với backend/frontend; bản demo không cần lệnh này.

    python collect.py status                 trạng thái, ngày đã thu, ngày đã công bố
    python collect.py start                  thu tự động 08:55–15:05 mỗi ngày giao dịch (giữ cửa sổ mở)
    python collect.py start --background     như trên, chạy nền; log ở logs/collector
    python collect.py stop                   dừng an toàn (ghi nốt, đóng kết nối, nhả khóa)
    python collect.py history                SSI: tải bù lịch sử OHLCV/tổng hợp cho biểu đồ 1 tháng
                                             (ghi file bổ sung cho mọi ngày mô phỏng: demo, SSI, NEO)
    python collect.py history --date 2026-11-17 --overwrite   tải tới phiên 17/11, ghi lại file bổ sung
    python collect.py check 2026-11-25       kiểm tra chất lượng + tương thích, không công bố
    python collect.py publish 2026-11-25     kiểm tra rồi công bố vào kho Historical (không ghi đè)

Nhà cung cấp lấy từ DATA_PROVIDER trong .env (DISABLED | SSI | NEO). Khóa API chỉ đọc từ .env, không in ra log.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV_PYTHON = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _use_project_python() -> None:
    """Chạy lại bằng Python của .venv (đã cài phụ thuộc) nếu đang dùng Python khác."""
    if os.environ.get("TRADING_SIMULATOR_COLLECTOR_CHILD") == "1" or not VENV_PYTHON.is_file():
        return
    try:
        same = Path(sys.executable).resolve() == VENV_PYTHON.resolve()
    except OSError:
        same = False
    if not same:
        env = {**os.environ, "TRADING_SIMULATOR_COLLECTOR_CHILD": "1"}
        raise SystemExit(subprocess.call([str(VENV_PYTHON), str(Path(__file__).resolve()), *sys.argv[1:]],
                                         cwd=ROOT, env=env))


def _spawn_background(arguments: list[str]) -> int:
    log_dir = ROOT / "logs" / "collector"
    log_dir.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "TRADING_SIMULATOR_COLLECTOR_CHILD": "1"}
    with (log_dir / "console.log").open("ab") as output:
        options: dict = {"cwd": ROOT, "env": env, "stdin": subprocess.DEVNULL, "stdout": output, "stderr": output,
                         "close_fds": True}
        if os.name == "nt":
            options["creationflags"] = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                                        | getattr(subprocess, "DETACHED_PROCESS", 0)
                                        | getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            options["start_new_session"] = True
        process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), *arguments], **options)
    print(f"Bộ thu thập chạy nền (PID {process.pid}). Log: logs/collector. Dừng: python collect.py stop")
    return 0


def _day(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError("Ngày theo dạng YYYY-MM-DD") from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start", help="Thu tự động theo lịch mỗi ngày giao dịch.")
    start.add_argument("--background", action="store_true", help="Chạy nền, trả lại cửa sổ ngay.")
    start.add_argument("--now", action="store_true", help="Không chờ 08:55 (chạy thử trong giờ giao dịch).")
    start.add_argument("--once", action="store_true", help="Chỉ một ngày rồi thoát.")
    stop = sub.add_parser("stop", help="Dừng bộ thu thập đang chạy.")
    stop.add_argument("--wait", type=int, default=90, help="Số giây chờ dừng hẳn (mặc định 90).")
    sub.add_parser("status", help="Trạng thái bộ thu thập và kho dữ liệu.")
    history = sub.add_parser("history", help="SSI: tải bù lịch sử OHLCV/tổng hợp ngày (biểu đồ 1 tháng).")
    history.add_argument("--date", type=_day, help="Phiên mốc (mặc định: phiên gần nhất đã kết thúc).")
    history.add_argument("--overwrite", action="store_true",
                         help="Ghi lại file bổ sung đã có (ví dụ lần trước SSI chưa trả đủ nến ngày).")
    history.add_argument("--offline", action="store_true",
                         help="Không gọi SSI: chỉ dựng lại file bổ sung từ data/collector/SSI/ssi_lich_su.sqlite đã có.")
    for name, text in (("check", "Kiểm tra một ngày đã thu (không công bố)."),
                       ("publish", "Kiểm tra rồi công bố một ngày vào kho Historical.")):
        command = sub.add_parser(name, help=text)
        command.add_argument("date", type=_day)
        command.add_argument("--provider", choices=("SSI", "NEO"),
                             help="Thư mục nhà cung cấp cần xử lý (mặc định theo DATA_PROVIDER).")
    args = parser.parse_args()

    if args.command == "start" and args.background:
        return _spawn_background(["start", *(["--now"] if args.now else []), *(["--once"] if args.once else [])])

    sys.path.insert(0, str(ROOT / "src"))
    from trading_simulator.data.collector import pipeline as P

    name = P.provider()
    target = getattr(args, "provider", None) or name
    if target in P.PROVIDERS:
        P.prepare_environment(target)
    from trading_simulator.data.collector.ket_noi.neo.logs import setup_logging
    setup_logging(ROOT / "logs" / "collector", "collector")

    if args.command == "status":
        print(json.dumps(P.status(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "stop":
        if not P.request_stop():
            print("Không có bộ thu thập nào đang chạy.")
            return 0
        print("Đã gửi yêu cầu dừng; đang chờ bộ thu thập ghi nốt và đóng kết nối...")
        deadline = time.monotonic() + max(args.wait, 1)
        while time.monotonic() < deadline:
            if P.lock_info() is None:
                print("Bộ thu thập đã dừng.")
                return 0
            time.sleep(1)
        print("Bộ thu thập chưa dừng hẳn; chạy lại 'python collect.py status' để kiểm tra.")
        return 1
    if target == "DISABLED":
        print("DATA_PROVIDER=DISABLED: bộ thu thập đang tắt. Đặt DATA_PROVIDER=SSI hoặc NEO trong .env để dùng "
              "(tùy chọn; bản demo không cần).")
        return 0
    if args.command == "start":
        return asyncio.run(P.Runner(target, run_now=args.now, once=args.once).run())

    P.acquire_lock(target, args.command)    # không đọc file đang được bộ thu thập khác ghi
    try:
        if args.command == "history":
            if target != "SSI" and not P.ssi_supplement_enabled():
                print("BLOCKED: NEO không có API lịch sử OHLCV/tổng hợp ngày; nhóm này lấy từ SSI. "
                      "Thêm SSI_API_KEY/SSI_API_SECRET (chỉ đọc dữ liệu) vào .env rồi chạy lại.")
                return 2
            result = {} if args.offline else asyncio.run(P.ssi_history(args.date, end_of_day=False))
            # Nến ngày cho biểu đồ 1 tháng của mọi ngày mô phỏng (demo, SSI, NEO), không chỉ ngày SSI đã công bố.
            result["supplements"] = P.history_supplements(overwrite=args.overwrite)
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            return 0
        if args.command == "check":
            from trading_simulator.data.collector.du_lieu.quality import write_report
            source = P.work_dir(target) / f"{args.date.isoformat()}.sqlite"
            if not source.is_file():
                print(f"Không có file thu thập {args.date} trong data/collector/{target}.")
                return 1
            report, metrics = write_report(source, P.work_dir(target) / "reports")
            problems, info = P.check_day(source, args.date)
            if not metrics.get("ok"):
                problems.insert(0, "Báo cáo chất lượng chưa đạt")
            print(json.dumps({"trading_date": args.date.isoformat(), "provider": target,
                              "quality_report": P._relative(report), "quality_ok": bool(metrics.get("ok")),
                              "eligible": not problems, "problems": problems,
                              "matching": "QUOTE_AND_TRADE" if info.get("trades") else "QUOTE_ONLY",
                              "vn30_count": len(info.get("vn30", []))}, ensure_ascii=False, indent=2))
            return 0 if not problems else 1
        result = P.publish(target, args.date)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0 if result.get("published") else 1
    finally:
        P.release_lock()


if __name__ == "__main__":
    _use_project_python()
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.stderr.reconfigure(errors="backslashreplace")
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Đã dừng.")
        raise SystemExit(130)
    except Exception as exc:  # noqa: BLE001 - lỗi cấu hình/kết nối: báo ngắn, không in secret
        name = type(exc).__name__
        print(f"{'BLOCKED' if name == 'Blocked' else 'Lỗi'}: {exc}", file=sys.stderr)
        raise SystemExit(2 if name == "Blocked" else 1)
