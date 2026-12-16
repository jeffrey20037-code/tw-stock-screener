#!/usr/bin/env python3
"""一次性補抓近 60 個交易日上市（TWSE）與上櫃（TPEx）三大法人買賣超歷史籌碼（單位：張），
並同步回寫至 docs/data/chips_history.json、docs/data/summary.json 與全部 docs/data/charts/*.json。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "docs" / "data"
CHARTS_DIR = DATA_DIR / "charts"
CHIPS_HISTORY_PATH = DATA_DIR / "chips_history.json"
SUMMARY_PATH = DATA_DIR / "summary.json"
COMMON_STOCK_RE = re.compile(r"^[1-9]\d{3}$")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
}


def _parse_int(val) -> int:
    if val is None:
        return 0
    s = str(val).replace(",", "").strip()
    try:
        return int(float(s))
    except ValueError:
        return 0


def fetch_twse_day(session: requests.Session, iso_date: str) -> dict[str, dict[str, int]]:
    ymd = iso_date.replace("-", "")
    url = f"https://www.twse.com.tw/rwd/zh/fund/T86?response=json&date={ymd}&selectType=ALLBUT0999"
    out: dict[str, dict[str, int]] = {}
    for attempt in range(3):
        try:
            r = session.get(url, headers=HEADERS, timeout=20)
            r.raise_for_status()
            j = r.json()
            if j.get("stat") != "OK":
                return out
            fields = [str(f).strip() for f in j.get("fields", [])]
            rows = j.get("data", [])

            def _find(kws: tuple[str, ...], ex: tuple[str, ...] = ()) -> int:
                for i, name in enumerate(fields):
                    if all(k in name for k in kws) and not any(e in name for e in ex):
                        return i
                return -1

            idx_f = _find(("外陸資", "買賣超"))
            if idx_f < 0:
                idx_f = _find(("外資", "買賣超"), ex=("自營商",))
            idx_t = _find(("投信", "買賣超"))
            idx_d = _find(("自營商", "買賣超"), ex=("外資", "外陸資", "自行買賣", "避險"))
            need = max(0, idx_f, idx_t, idx_d)
            for row in rows:
                if not row or len(row) <= need:
                    continue
                code = str(row[0]).strip()
                if not COMMON_STOCK_RE.match(code):
                    continue
                out[code] = {
                    "f": int(round(_parse_int(row[idx_f]) / 1000.0)) if idx_f >= 0 else 0,
                    "t": int(round(_parse_int(row[idx_t]) / 1000.0)) if idx_t >= 0 else 0,
                    "d": int(round(_parse_int(row[idx_d]) / 1000.0)) if idx_d >= 0 else 0,
                }
            return out
        except Exception as e:
            if attempt == 2:
                print(f"[WARN] TWSE {iso_date} failed: {e}")
            time.sleep(1.2)
    return out


def fetch_tpex_day(session: requests.Session, iso_date: str) -> dict[str, dict[str, int]]:
    slash_date = iso_date.replace("-", "/")
    url = f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={slash_date}&response=json"
    out: dict[str, dict[str, int]] = {}
    for attempt in range(3):
        try:
            r = session.get(url, headers={**HEADERS, "Referer": "https://www.tpex.org.tw/"}, timeout=20)
            r.raise_for_status()
            j = r.json()
            tables = j.get("tables") or []
            if not tables:
                return out
            rows = tables[0].get("data") or []
            for row in rows:
                if not row or len(row) < 23:
                    continue
                code = str(row[0]).strip()
                if not COMMON_STOCK_RE.match(code):
                    continue
                # 欄位已核對：10=外資合計買賣超, 13=投信買賣超, 22=自營商合計買賣超（單位：股 -> 除 1000 為張）
                out[code] = {
                    "f": int(round(_parse_int(row[10]) / 1000.0)),
                    "t": int(round(_parse_int(row[13]) / 1000.0)),
                    "d": int(round(_parse_int(row[22]) / 1000.0)),
                }
            return out
        except Exception as e:
            if attempt == 2:
                print(f"[WARN] TPEx {iso_date} failed: {e}")
            time.sleep(1.2)
    return out


def main() -> None:
    ref_chart = json.loads((CHARTS_DIR / "2330.json").read_text(encoding="utf-8"))
    target_dates = ref_chart["dates"][-60:]
    print(f"[INFO] Backfilling {len(target_dates)} trading days: {target_dates[0]} ~ {target_dates[-1]}")

    history: dict[str, dict[str, dict[str, int]]] = {}
    if CHIPS_HISTORY_PATH.exists():
        try:
            history = json.loads(CHIPS_HISTORY_PATH.read_text(encoding="utf-8"))
        except Exception:
            history = {}

    session = requests.Session()
    for i, dt in enumerate(target_dates, 1):
        twse = fetch_twse_day(session, dt)
        tpex = fetch_tpex_day(session, dt)
        day_map = {**twse, **tpex}
        if day_map:
            history[dt] = day_map
        if i % 10 == 0 or i == len(target_dates):
            print(f"[PROGRESS] {i}/{len(target_dates)} ({dt}): TWSE={len(twse)}, TPEx={len(tpex)}, total={len(day_map)}", flush=True)
        time.sleep(0.35)

    # Keep latest 90 trading days sorted
    sorted_dates = sorted(history.keys())[-90:]
    history = {d: history[d] for d in sorted_dates}
    CHIPS_HISTORY_PATH.write_text(json.dumps(history, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"[INFO] Saved chips_history.json with {len(history)} trading days.")

    # Inject into all chart JSONs
    updated_charts = 0
    for p in CHARTS_DIR.glob("*.json"):
        d = json.loads(p.read_text(encoding="utf-8"))
        code = str(d.get("code") or p.stem)
        dates = d.get("dates") or []
        f_arr, t_arr, d_arr = [], [], []
        for dt in dates:
            rec = history.get(dt, {}).get(code)
            if rec:
                f_arr.append(rec.get("f", 0))
                t_arr.append(rec.get("t", 0))
                d_arr.append(rec.get("d", 0))
            else:
                f_arr.append(None)
                t_arr.append(None)
                d_arr.append(None)
        d["foreign"] = f_arr
        d["trust"] = t_arr
        d["dealer"] = d_arr
        p.write_text(json.dumps(d, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        updated_charts += 1

    # Update latest chips in summary.json
    summary = json.loads(SUMMARY_PATH.read_text(encoding="utf-8"))
    latest_dt = sorted_dates[-1] if sorted_dates else ""
    latest_map = history.get(latest_dt, {})
    for s in summary.get("stocks", []):
        rec = latest_map.get(s["code"])
        if rec:
            s["foreign"] = rec.get("f", 0)
            s["trust"] = rec.get("t", 0)
            s["dealer"] = rec.get("d", 0)
    SUMMARY_PATH.write_text(json.dumps(summary, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"[DONE] Updated {updated_charts} chart JSONs and summary.json (latest chip date={latest_dt}).")


if __name__ == "__main__":
    main()
