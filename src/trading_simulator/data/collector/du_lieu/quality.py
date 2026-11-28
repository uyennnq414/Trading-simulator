"""
Báo cáo chất lượng dữ liệu một ngày (mục A3; kiểm tra K1 trong đặc tả phương pháp).

Đo: độ phủ thời gian trong phiên khớp lệnh liên tục, khoảng hở lớn nhất, số mã, số bản ghi theo nguồn,
tỷ lệ lệch kiểm tra chéo averagePrice, các sự kiện kết nối lại / lỗi, và ĐỐI CHIẾU CHÉO NEO ↔ SSI: tổng khối lượng
khớp và giá cuối của từng mã (bản ghi NEO cuối ngày) so với tổng hợp cuối ngày SSI (securitiesSummary/ngay_ma) — hai
nguồn độc lập, khớp nhau thì chứng minh luồng NEO không mất khớp lệnh nào của sàn. Mục này chỉ có khi lịch sử SSI đã
có ngày đó (tai_lich_su chạy sau 15:05 sẽ ghi lại báo cáo).
Lưu ý: bộ ghi chỉ lưu khi dữ liệu THAY ĐỔI, nên "phút có dữ liệu" đo cả kết nối lẫn mức độ sôi động.
"""

import sqlite3
from datetime import datetime, time
from pathlib import Path

from trading_simulator.data.collector.cau_hinh import VN_TZ

CONTINUOUS = ((time(9, 15), time(11, 30)), (time(13, 0), time(14, 30)))


def _minute_buckets(day: str) -> list[int]:
    d = datetime.fromisoformat(day).date()
    out = []
    for a, b in CONTINUOUS:
        start = int(datetime.combine(d, a, VN_TZ).timestamp() // 60)
        end = int(datetime.combine(d, b, VN_TZ).timestamp() // 60)
        out.extend(range(start, end))
    return out


def build_report(db_path: Path) -> tuple[str, dict]:
    conn = sqlite3.connect(db_path)
    q = lambda sql, *a: conn.execute(sql, a).fetchall()  # noqa: E731
    day = (q("SELECT value FROM meta WHERE key='trading_date'") or [[db_path.stem]])[0][0]
    minutes = _minute_buckets(day)
    mset = set(minutes)

    by_src = q("SELECT src, COUNT(*), COUNT(DISTINCT symbol) FROM quote GROUP BY src ORDER BY src")
    fast_src = next((s for s in ("ws", "ssi_vn30", "rest_vn30") if any(r[0] == s for r in by_src)), None)

    metrics: dict = {"day": day, "size_mb": round(db_path.stat().st_size / 1e6, 1), "fast_src": fast_src}
    lines = [f"# Báo cáo chất lượng dữ liệu ngày {day}", "",
             f"- Tệp: `{db_path.name}` ({metrics['size_mb']} MB)", ""]

    lines += ["## Bản ghi theo nguồn", "", "| Nguồn | Số bản ghi | Số mã |", "| --- | --- | --- |"]
    lines += [f"| {s} | {n:,} | {k} |" for s, n, k in by_src] or ["| (không có) | 0 | 0 |"]

    if fast_src:
        rows = q("SELECT symbol, ts_ms FROM quote WHERE src=? ORDER BY ts_ms", fast_src)
        any_min = {ts // 60000 for _, ts in rows} & mset
        per_sym: dict[str, set] = {}
        for sym, ts in rows:
            per_sym.setdefault(sym, set()).add(ts // 60000)
        cov = sorted(len(v & mset) / len(minutes) for v in per_sym.values()) if minutes else []
        in_session = sorted(ts for _, ts in rows if ts // 60000 in mset)
        gaps = [(b - a) / 1000 for a, b in zip(in_session, in_session[1:])
                if a // 60000 in mset and b // 60000 in mset]
        # bỏ khoảng nghỉ trưa khỏi khoảng hở
        gaps = [g for g in gaps if g < 80 * 60]
        metrics.update({
            "uptime_pct": round(100 * len(any_min) / len(minutes), 1) if minutes else 0,
            "median_symbol_cov_pct": round(100 * cov[len(cov) // 2], 1) if cov else 0,
            "max_gap_s": round(max(gaps), 1) if gaps else None,
            "symbols_fast": len(per_sym),
        })
        lines += ["", f"## Độ phủ trong phiên khớp lệnh liên tục ({fast_src})", "",
                  f"- Phút có dữ liệu (ít nhất 1 mã): **{metrics['uptime_pct']}%** trên {len(minutes)} phút",
                  f"- Độ phủ trung vị theo mã: {metrics['median_symbol_cov_pct']}% số phút",
                  f"- Khoảng hở lớn nhất giữa hai bản ghi: {metrics['max_gap_s']} giây",
                  f"- Số mã: {metrics['symbols_fast']}"]

    chk = q("SELECT SUM(avg_check=1), SUM(avg_check=0) FROM quote")[0]
    ok, bad = chk[0] or 0, chk[1] or 0
    metrics["avg_check_fail_pct"] = round(100 * bad / (ok + bad), 2) if ok + bad else None
    lines += ["", "## Kiểm tra chéo giá trung bình", "",
              f"- Tổng giá trị ÷ tổng khối lượng so với averagePrice: {ok:,} khớp, {bad:,} lệch quá 1 bước giá"
              + (f" ({metrics['avg_check_fail_pct']}%)" if metrics["avg_check_fail_pct"] is not None else "")]

    idx = q("SELECT src, index_code, COUNT(*) FROM idx GROUP BY src, index_code")
    ses = q("SELECT market_code, GROUP_CONCAT(DISTINCT status) FROM session GROUP BY market_code")
    lines += ["", "## Chỉ số và phiên", ""]
    lines += [f"- {s} {c}: {n:,} bản ghi" for s, c, n in idx] or ["- Không có dữ liệu chỉ số"]
    lines += [f"- Phiên {m}: {st}" for m, st in ses]

    ev = q("SELECT kind, COUNT(*) FROM event GROUP BY kind")
    errs = q("SELECT ts, detail FROM event WHERE kind IN ('error','reconnect','mode') ORDER BY ts LIMIT 30")
    metrics["events"] = dict(ev)
    lines += ["", "## Sự kiện của bộ ghi", ""]
    lines += [f"- {k}: {n}" for k, n in ev]
    if errs:
        lines += ["", "| Thời điểm | Chi tiết |", "| --- | --- |"] + [f"| {t[11:19]} | {d[:150]} |" for t, d in errs]

    lines += _doi_chieu_ssi(conn, day, metrics)

    verdict = []
    if fast_src is None:
        verdict.append("KHÔNG có dữ liệu VN30 tốc độ cao")
    elif metrics["uptime_pct"] < 95:
        verdict.append(f"Độ phủ {metrics['uptime_pct']}% < 95% mục tiêu")
    if metrics["avg_check_fail_pct"] and metrics["avg_check_fail_pct"] > 1:
        verdict.append("Tỷ lệ lệch kiểm tra chéo > 1%")
    metrics["ok"] = not verdict
    lines += ["", "## Kết luận", "", "**ĐẠT**" if not verdict else "**CẦN XEM LẠI:** " + "; ".join(verdict)]
    conn.close()
    return "\n".join(lines) + "\n", metrics


def _doi_chieu_ssi(conn, day: str, metrics: dict) -> list[str]:
    """So bản ghi NEO cuối cùng của từng mã với tổng hợp ngày SSI cùng ngày. Chỉ để thông tin, không đổi kết luận."""
    from trading_simulator.data.collector.du_lieu import lich_su as LS
    if not LS.co_lich_su():
        return []
    ssi = LS.ngay_ma(tu=day, den=day)
    if not len(ssi):
        return ["", "## Đối chiếu chéo với SSI", "", "- Lịch sử SSI chưa có ngày này (chạy `py cong_cu/tai_lich_su.py` sau 15:05)."]
    neo = conn.execute("SELECT q.symbol, q.last_price, q.total_vol FROM quote q JOIN (SELECT symbol, MAX(id) id FROM quote "
                       "GROUP BY symbol) z ON q.id = z.id").fetchall()
    s = {r.symbol: (r.dong, r.kl_khop) for r in ssi.itertuples()}
    chung = [(m, g, v, *s[m]) for m, g, v in neo if m in s and v]
    if not chung:
        return []
    kl_dung = sum(v == kl for _, _, v, _, kl in chung)
    gia_dung = sum(g == d for _, g, _, d, _ in chung)
    lech = sorted(chung, key=lambda x: -abs((x[2] or 0) - (x[4] or 0)))[:5]
    chi_neo = sorted(m for m, _, v in neo if v and m not in s)
    metrics["ssi_kl_khop_pct"] = round(100 * kl_dung / len(chung), 1)
    ssi_ca_hai = str(metrics.get("fast_src") or "").startswith("ssi")
    ten = "Bộ ghi (SSI trực tiếp)" if ssi_ca_hai else "NEO"
    out = ["", "## Đối chiếu chéo với SSI (tổng hợp cuối ngày)", "",
           f"- Số mã có ở cả hai nguồn: {len(chung)}",
           f"- Tổng khối lượng khớp {ten} = SSI: **{kl_dung}/{len(chung)} mã ({metrics['ssi_kl_khop_pct']}%)**",
           f"- Giá cuối {ten} = giá đóng cửa SSI: {gia_dung}/{len(chung)} mã"]
    if ssi_ca_hai:
        out.append("- Ngày này bộ ghi lấy dữ liệu trực tiếp từ SSI: hai bên cùng một nhà cung cấp, đây là kiểm tra bộ ghi "
                   "không bỏ sót khớp lệnh, KHÔNG phải kiểm chứng độc lập như ngày ghi bằng NEO.")
    if kl_dung < len(chung):
        out += ["", "| Mã | KL NEO | KL SSI |", "| --- | --- | --- |"] + [
            f"| {m} | {v:,} | {int(kl or 0):,} |" for m, _, v, _, kl in lech if v != kl]
    if chi_neo:
        out.append(f"- Có giao dịch ở {ten} nhưng SSI chưa có tổng hợp: {len(chi_neo)} mã ({', '.join(chi_neo[:15])}"
                   + (", …" if len(chi_neo) > 15 else "") + ")")
    return out


def write_report(db_path: Path, out_dir: Path) -> tuple[Path, dict]:
    text, metrics = build_report(db_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{db_path.stem}.md"
    out.write_text(text, encoding="utf-8")
    return out, metrics
