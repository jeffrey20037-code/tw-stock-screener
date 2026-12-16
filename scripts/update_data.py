"""台股全市場盤後資料更新腳本（供 GitHub Actions 每日自動排程執行）。

自動抓取上市（TWSE）與上櫃（TPEx）普通股與官方 ISIN 中文股名，
透過 yfinance 分批下載 1 年還原歷史股價，批量計算：
- MA5 / MA10 / MA20 / MA60 均線排列與乖離率
- 布林通道（20日 ± 2σ）
- MACD（12, 26, 9）
- 台股標準 KD（9, 3, 3）
- RSI（6日 / 14日）
- 近 10 日向上跳空未回補缺口
- 近 120 日量價分佈（Volume Profile: POC / VAH / VAL）

輸出至：
- docs/data/summary.json（全市場摘要排行，供網頁秒開）
- docs/data/charts/{code}.json（個股近 180 日 K 線與指標，點選時即時載入）
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import html as _html
import json
import os
from pathlib import Path
import re
import time
from typing import Any

import numpy as np
import pandas as pd
import requests
import ta
import yfinance as yf

TW_TZ = timezone(timedelta(hours=8))
COMMON_STOCK_RE = re.compile(r"^[1-9]\d{3}$")
ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "docs" / "data"
CHARTS_DIR = DATA_DIR / "charts"


def _parse_int(val: Any) -> int:
    if val is None:
        return 0
    s = str(val).replace(",", "").strip()
    try:
        return int(float(s))
    except ValueError:
        return 0


def _extract_tpex_name(item: dict[str, Any]) -> str:
    for key in ("CompanyName", "Name", "SecuritiesCompanyName", "CompanyAbbreviation", "名稱"):
        val = item.get(key)
        if val and str(val).strip():
            return str(val).strip()
    for k, v in item.items():
        if "name" in str(k).lower() and v and str(v).strip():
            return str(v).strip()
    return ""


def fetch_isin_name_map() -> dict[str, dict[str, str]]:
    """從證交所官方 ISIN 清單抓取全部上市（strMode=2）與上櫃（strMode=4）中文名稱與產業族群。"""
    name_map: dict[str, dict[str, str]] = {}
    headers = {"User-Agent": "Mozilla/5.0"}
    row_re = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
    td_re = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
    tag_re = re.compile(r"<[^>]+>")
    code_name_re = re.compile(r"^([1-9]\d{3})[ \t\u3000]+(.+)$")
    for mode, market, suffix in ((2, "TWSE", ".TW"), (4, "TPEx", ".TWO")):
        try:
            resp = requests.get(
                f"https://isin.twse.com.tw/isin/C_public.jsp?strMode={mode}",
                headers=headers,
                timeout=25,
            )
            resp.encoding = "big5"
            text = _html.unescape(resp.text)
            for row_html in row_re.findall(text):
                tds = [tag_re.sub("", c).strip() for c in td_re.findall(row_html)]
                if len(tds) < 5:
                    continue
                m = code_name_re.match(tds[0])
                if not m:
                    continue
                code, clean = m.group(1), m.group(2).strip()
                sector = tds[4].strip() if len(tds) > 4 else ""
                if not sector and (code.startswith("91") or clean.endswith("-DR")):
                    sector = "存託憑證(TDR)"
                if clean:
                    name_map[f"{code}{suffix}"] = {
                        "code": code,
                        "name": clean,
                        "market": market,
                        "sector": sector,
                    }
        except Exception as e:
            print(f"[WARN] ISIN ({market}) failed: {e}")
    return name_map


def fetch_tw_universe() -> tuple[list[str], dict[str, dict[str, str]]]:
    """整合證交所 ISIN、TWSE 與 TPEx Open API 取得完整上市櫃普通股清單、中文名稱與產業族群。"""
    meta_map = fetch_isin_name_map()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
    }

    # TWSE Open API
    try:
        r = requests.get(
            "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
            headers=headers,
            timeout=20,
        )
        r.raise_for_status()
        for item in r.json():
            code = str(item.get("Code", "")).strip()
            if COMMON_STOCK_RE.match(code):
                t = f"{code}.TW"
                prev = meta_map.get(t, {})
                name = str(item.get("Name", "")).strip() or prev.get("name", "")
                meta_map[t] = {"code": code, "name": name, "market": "TWSE", "sector": prev.get("sector", "")}
    except Exception as e:
        print(f"[WARN] TWSE API failed: {e}")

    # TPEx Open API
    try:
        r = requests.get(
            "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
            headers={**headers, "Referer": "https://www.tpex.org.tw/"},
            timeout=20,
        )
        r.raise_for_status()
        for item in r.json():
            code = str(item.get("SecuritiesCompanyCode", "")).strip()
            if COMMON_STOCK_RE.match(code):
                t = f"{code}.TWO"
                prev = meta_map.get(t, {})
                name = _extract_tpex_name(item) or prev.get("name", "")
                meta_map[t] = {"code": code, "name": name, "market": "TPEx", "sector": prev.get("sector", "")}
    except Exception as e:
        print(f"[WARN] TPEx API failed (ISIN names preserved): {e}")

    tickers = sorted(meta_map.keys())
    print(f"[INFO] Universe size: {len(tickers)} stocks (named: {sum(1 for v in meta_map.values() if v.get('name'))}, sectored: {sum(1 for v in meta_map.values() if v.get('sector'))})")
    return tickers, meta_map


def fetch_daily_institutional_chips() -> tuple[str, dict[str, dict[str, int]]]:
    """抓取證交所（TWSE T86）與櫃買中心（TPEx）當日三大法人買賣超（單位：張）。

    回傳: (trade_date_iso, {code: {"f": 外資張數, "t": 投信張數, "d": 自營商張數}})
    """
    chips: dict[str, dict[str, int]] = {}
    trade_date = ""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
    }

    # 1. 上市 TWSE T86
    try:
        r = requests.get(
            "https://www.twse.com.tw/rwd/zh/fund/T86?response=json&selectType=ALLBUT0999",
            headers=headers,
            timeout=25,
        )
        r.raise_for_status()
        j = r.json()
        raw_date = str(j.get("date", "")).strip()
        if len(raw_date) == 8 and raw_date.isdigit():
            trade_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
        fields = [str(f).strip() for f in j.get("fields", [])]
        rows = j.get("data", [])

        def _find_idx(keywords: tuple[str, ...], exclude: tuple[str, ...] = ()) -> int:
            for idx, name in enumerate(fields):
                if all(k in name for k in keywords) and not any(ex in name for ex in exclude):
                    return idx
            return -1

        idx_code = 0
        idx_f = _find_idx(("外陸資", "買賣超"))
        if idx_f < 0:
            idx_f = _find_idx(("外資", "買賣超"), exclude=("自營商",))
        idx_t = _find_idx(("投信", "買賣超"))
        idx_d = _find_idx(("自營商", "買賣超"), exclude=("外資", "外陸資", "自行買賣", "避險"))
        for row in rows:
            if not row or len(row) <= max(idx_code, idx_f, idx_t, idx_d):
                continue
            code = str(row[idx_code]).strip()
            if not COMMON_STOCK_RE.match(code):
                continue
            f_lots = int(round(_parse_int(row[idx_f]) / 1000.0)) if idx_f >= 0 else 0
            t_lots = int(round(_parse_int(row[idx_t]) / 1000.0)) if idx_t >= 0 else 0
            d_lots = int(round(_parse_int(row[idx_d]) / 1000.0)) if idx_d >= 0 else 0
            chips[code] = {"f": f_lots, "t": t_lots, "d": d_lots}
        print(f"[INFO] TWSE T86 chips loaded: {len(chips)} stocks (date={trade_date})")
    except Exception as e:
        print(f"[WARN] TWSE T86 chips failed: {e}")

    # 2. 上櫃 TPEx 三大法人（優先使用官網 dailyTrade JSON，失敗再退回 OpenAPI）
    tpex_count = 0
    if trade_date:
        try:
            slash_date = trade_date.replace("-", "/")
            r = requests.get(
                f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={slash_date}&response=json",
                headers={**headers, "Referer": "https://www.tpex.org.tw/"},
                timeout=25,
            )
            r.raise_for_status()
            tables = r.json().get("tables") or []
            rows = tables[0].get("data", []) if tables else []
            for row in rows:
                if not row or len(row) < 23:
                    continue
                code = str(row[0]).strip()
                if not COMMON_STOCK_RE.match(code):
                    continue
                chips[code] = {
                    "f": int(round(_parse_int(row[10]) / 1000.0)),
                    "t": int(round(_parse_int(row[13]) / 1000.0)),
                    "d": int(round(_parse_int(row[22]) / 1000.0)),
                }
                tpex_count += 1
            print(f"[INFO] TPEx dailyTrade chips loaded: {tpex_count} stocks (date={trade_date})")
        except Exception as e:
            print(f"[WARN] TPEx dailyTrade chips failed: {e}")

    if tpex_count == 0:
        try:
            r = requests.get(
                "https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading",
                headers={**headers, "Referer": "https://www.tpex.org.tw/"},
                timeout=25,
            )
            r.raise_for_status()
            for item in r.json():
                code = str(item.get("SecuritiesCompanyCode", "")).strip()
                if not COMMON_STOCK_RE.match(code):
                    continue
                if not trade_date:
                    roc = str(item.get("Date", "")).strip()
                    if len(roc) == 7 and roc.isdigit():
                        yr = int(roc[:3]) + 1911
                        trade_date = f"{yr}-{roc[3:5]}-{roc[5:7]}"

                def _pick_net(keys: tuple[str, ...]) -> int:
                    for k_name, v in item.items():
                        kl = k_name.strip().lower().replace(" ", "")
                        if all(sub in kl for sub in keys):
                            return int(round(_parse_int(v) / 1000.0))
                    return 0

                f_lots = _pick_net(("foreign", "diff")) or _pick_net(("foreign", "net"))
                t_lots = _pick_net(("trust", "diff")) or _pick_net(("trust", "net"))
                d_lots = _pick_net(("dealer", "diff")) or _pick_net(("dealer", "net"))
                chips[code] = {"f": f_lots, "t": t_lots, "d": d_lots}
                tpex_count += 1
            print(f"[INFO] TPEx OpenAPI chips loaded: {tpex_count} stocks")
        except Exception as e:
            print(f"[WARN] TPEx OpenAPI chips failed: {e}")

    return trade_date, chips


def update_chips_history(trade_date: str, daily_chips: dict[str, dict[str, int]], keep_days: int = 90) -> dict[str, dict[str, dict[str, int]]]:
    """將每日三大法人買賣超累積寫入 docs/data/chips_history.json（保留近 90 個交易日）。"""
    hist_path = DATA_DIR / "chips_history.json"
    history: dict[str, dict[str, dict[str, int]]] = {}
    if hist_path.exists():
        try:
            history = json.loads(hist_path.read_text(encoding="utf-8"))
        except Exception:
            history = {}

    if trade_date and daily_chips:
        history[trade_date] = daily_chips
        sorted_dates = sorted(history.keys())[-keep_days:]
        history = {d: history[d] for d in sorted_dates}
        hist_path.write_text(json.dumps(history, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        print(f"[INFO] chips_history.json updated ({len(history)} trading days)")
    return history


def download_prices(tickers: list[str], chunk_size: int = 50) -> dict[str, pd.DataFrame]:
    stock_map: dict[str, pd.DataFrame] = {}
    total_batches = (len(tickers) + chunk_size - 1) // chunk_size

    for b_idx, start in enumerate(range(0, len(tickers), chunk_size), start=1):
        batch = tickers[start : start + chunk_size]
        raw = None
        for attempt in range(2):
            try:
                raw = yf.download(
                    tickers=batch,
                    period="1y",
                    interval="1d",
                    auto_adjust=True,
                    group_by="ticker",
                    threads=True,
                    progress=False,
                )
                if raw is not None and not raw.empty:
                    break
            except Exception as e:
                if attempt == 1:
                    print(f"[WARN] Batch {b_idx}/{total_batches} failed: {e}")
            time.sleep(2.5)

        if raw is not None and not raw.empty:
            if isinstance(raw.columns, pd.MultiIndex):
                lvl0 = set(raw.columns.get_level_values(0))
                for t in batch:
                    if t in lvl0:
                        sub = raw[t].dropna(how="all").copy()
                        if not sub.empty and {"Open", "High", "Low", "Close", "Volume"}.issubset(sub.columns):
                            sub.index = pd.to_datetime(sub.index).tz_localize(None)
                            stock_map[t] = sub[["Open", "High", "Low", "Close", "Volume"]].sort_index()
            elif len(batch) == 1 and {"Open", "High", "Low", "Close", "Volume"}.issubset(raw.columns):
                sub = raw[["Open", "High", "Low", "Close", "Volume"]].dropna(how="all").copy()
                sub.index = pd.to_datetime(sub.index).tz_localize(None)
                stock_map[batch[0]] = sub.sort_index()

        if b_idx % 5 == 0 or b_idx == total_batches:
            print(f"[INFO] Downloaded batch {b_idx}/{total_batches} (loaded {len(stock_map)} stocks)")
        time.sleep(1.2)

    return stock_map


def detect_unfilled_upward_gaps(df: pd.DataFrame, lookback: int = 10, min_gap_pct: float = 0.5) -> list[dict[str, Any]]:
    if len(df) < 2:
        return []
    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)
    dates = df.index
    n = len(df)
    gaps: list[dict[str, Any]] = []
    for i in range(n - 1, max(1, n - lookback) - 1, -1):
        prev_h, curr_l = highs[i - 1], lows[i]
        if prev_h <= 0 or np.isnan(prev_h) or np.isnan(curr_l):
            continue
        if curr_l > prev_h:
            gap_pct = (curr_l - prev_h) / prev_h * 100.0
            if gap_pct < min_gap_pct:
                continue
            if i < n - 1 and float(np.nanmin(lows[i + 1 :])) <= prev_h:
                continue
            d = dates[i]
            gaps.append(
                {
                    "date": d.strftime("%Y-%m-%d") if hasattr(d, "strftime") else str(d),
                    "gap_low": round(float(prev_h), 2),
                    "gap_high": round(float(curr_l), 2),
                    "gap_pct": round(float(gap_pct), 2),
                }
            )
    return gaps


def compute_volume_profile(df: pd.DataFrame, lookback: int = 120, bins: int = 45) -> dict[str, Any]:
    window = df.tail(lookback)
    lows = window["Low"].to_numpy(dtype=float)
    highs = window["High"].to_numpy(dtype=float)
    vols_lots = window["Volume"].to_numpy(dtype=float) / 1000.0

    p_min, p_max = float(np.nanmin(lows)), float(np.nanmax(highs))
    if p_max <= p_min:
        return {
            "poc": round(p_min, 2),
            "vah": round(p_max, 2),
            "val": round(p_min, 2),
            "levels": [round(p_min, 2)],
            "volumes": [round(float(np.nansum(vols_lots)), 1)],
        }

    edges = np.linspace(p_min, p_max, bins + 1)
    centers = (edges[:-1] + edges[1:]) / 2.0
    bin_vols = np.zeros(bins, dtype=float)
    width = (p_max - p_min) / bins

    for lo, hi, v in zip(lows, highs, vols_lots):
        if np.isnan(lo) or np.isnan(hi) or np.isnan(v) or v <= 0:
            continue
        lo_i = max(0, min(bins - 1, int(np.floor((lo - p_min) / width))))
        hi_i = max(lo_i, min(bins - 1, int(np.floor((hi - p_min) / width))))
        bin_vols[lo_i : hi_i + 1] += v / (hi_i - lo_i + 1)

    poc_idx = int(np.argmax(bin_vols))
    poc = float(centers[poc_idx])
    target = float(bin_vols.sum()) * 0.70
    cum = float(bin_vols[poc_idx])
    left = right = poc_idx
    while cum < target and (left > 0 or right < bins - 1):
        lv = bin_vols[left - 1] if left > 0 else -1.0
        rv = bin_vols[right + 1] if right < bins - 1 else -1.0
        if rv >= lv and right < bins - 1:
            right += 1
            cum += float(bin_vols[right])
        elif left > 0:
            left -= 1
            cum += float(bin_vols[left])
        else:
            break

    return {
        "poc": round(poc, 2),
        "vah": round(float(edges[right + 1]), 2),
        "val": round(float(edges[left]), 2),
        "levels": [round(float(x), 2) for x in centers],
        "volumes": [round(float(x), 1) for x in bin_vols],
    }


def _round_list(series: pd.Series, digits: int = 2) -> list[float | None]:
    return [None if pd.isna(v) else round(float(v), digits) for v in series]


def analyze_stock(
    df: pd.DataFrame,
    meta: dict[str, str],
    ticker: str,
    min_avg_vol_lots: float,
    watchlist_codes: set[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    work = df.sort_index().copy()
    for col in ("Open", "High", "Low", "Close", "Volume"):
        work[col] = pd.to_numeric(work[col], errors="coerce")
    work = work.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
    if len(work) < 60:
        return None

    work["MA5"] = work["Close"].rolling(5).mean()
    work["MA10"] = work["Close"].rolling(10).mean()
    work["MA20"] = work["Close"].rolling(20).mean()
    work["MA60"] = work["Close"].rolling(60).mean()
    work["Vol_Lots"] = work["Volume"] / 1000.0
    work["Vol_MA5_Lots"] = work["Vol_Lots"].rolling(5).mean()

    macd_ind = ta.trend.MACD(close=work["Close"], window_slow=26, window_fast=12, window_sign=9)
    work["MACD_DIF"] = macd_ind.macd()
    work["MACD_DEA"] = macd_ind.macd_signal()
    work["MACD_OSC"] = macd_ind.macd_diff()

    bb_ind = ta.volatility.BollingerBands(close=work["Close"], window=20, window_dev=2)
    work["BB_UP"] = bb_ind.bollinger_hband()
    work["BB_MID"] = bb_ind.bollinger_mavg()
    work["BB_LOW"] = bb_ind.bollinger_lband()

    low_9 = work["Low"].rolling(9).min()
    high_9 = work["High"].rolling(9).max()
    rsv = ((work["Close"] - low_9) / (high_9 - low_9).replace(0, np.nan) * 100.0).fillna(50.0).clip(0.0, 100.0).to_numpy(dtype=float)
    k_arr = np.empty(len(rsv), dtype=float)
    d_arr = np.empty(len(rsv), dtype=float)
    kp, dp = 50.0, 50.0
    for idx_kd, rv in enumerate(rsv):
        kp = (2.0 / 3.0) * kp + (1.0 / 3.0) * rv
        dp = (2.0 / 3.0) * dp + (1.0 / 3.0) * kp
        k_arr[idx_kd] = kp
        d_arr[idx_kd] = dp
    work["K9"] = k_arr
    work["D9"] = d_arr

    work["RSI6"] = ta.momentum.RSIIndicator(close=work["Close"], window=6).rsi()
    work["RSI14"] = ta.momentum.RSIIndicator(close=work["Close"], window=14).rsi()

    last, prev = work.iloc[-1], work.iloc[-2]
    avg_vol_5 = float(last["Vol_MA5_Lots"])
    code_check = meta.get("code", ticker.split(".")[0])
    if avg_vol_5 < min_avg_vol_lots and code_check not in (watchlist_codes or set()):
        return None

    close_v, prev_c = float(last["Close"]), float(prev["Close"])
    chg_pct = (close_v - prev_c) / prev_c * 100.0 if prev_c > 0 else 0.0
    ma5, ma10, ma20, ma60 = float(last["MA5"]), float(last["MA10"]), float(last["MA20"]), float(last["MA60"])
    ma_bull = bool(close_v > ma5 > ma20 > ma60)
    above_ma20 = bool(close_v > ma20)
    bias20 = (close_v - ma20) / ma20 * 100.0 if ma20 > 0 else 0.0

    dif_n, dea_n, osc_n = float(last["MACD_DIF"]), float(last["MACD_DEA"]), float(last["MACD_OSC"])
    dif_p, dea_p, osc_p = float(prev["MACD_DIF"]), float(prev["MACD_DEA"]), float(prev["MACD_OSC"])
    macd_gc = bool(dif_n > dea_n and dif_p <= dea_p)
    macd_pos = bool(osc_n > 0 and osc_p <= 0)
    macd_strong = bool(dif_n > dea_n and osc_n > osc_p and dif_n > 0)
    macd_bull = bool(macd_gc or macd_pos or macd_strong)

    gaps = detect_unfilled_upward_gaps(work, lookback=10, min_gap_pct=0.5)
    has_gap = len(gaps) > 0
    latest_gap = gaps[0] if has_gap else None

    vp = compute_volume_profile(work, lookback=120, bins=45)
    poc, vah, val = float(vp["poc"]), float(vp["vah"]), float(vp["val"])
    above_poc = bool(close_v >= poc)
    breakout_vah = bool(close_v > vah)
    dist_poc = (close_v - poc) / poc * 100.0 if poc > 0 else 0.0

    score = 0
    tags: list[str] = []
    if ma_bull:
        score += 25
        tags.append("均線多頭")
    elif above_ma20:
        score += 10
        tags.append("站上MA20")
    if macd_gc or macd_pos:
        score += 25
        tags.append("MACD金叉/翻紅")
    elif macd_strong:
        score += 15
        tags.append("MACD多頭增強")
    if has_gap:
        score += 25
        tags.append(f"向上跳空未補({latest_gap['gap_pct']}%)")
    if above_poc:
        score += 15
        tags.append("站上POC")
    if breakout_vah:
        score += 10
        tags.append("突破VAH壓力")

    code = meta.get("code", ticker.split(".")[0])
    summary = {
        "code": code,
        "name": meta.get("name", ""),
        "market": meta.get("market", "TPEx" if ticker.endswith(".TWO") else "TWSE"),
        "sector": meta.get("sector", ""),
        "ticker": ticker,
        "close": round(close_v, 2),
        "chg_pct": round(chg_pct, 2),
        "vol_lots": int(round(float(last["Vol_Lots"]))),
        "avg_vol5": int(round(avg_vol_5)),
        "ma5": round(ma5, 2),
        "ma10": round(ma10, 2),
        "ma20": round(ma20, 2),
        "ma60": round(ma60, 2),
        "bias20": round(bias20, 2),
        "ma_bull": ma_bull,
        "macd_dif": round(dif_n, 3),
        "macd_osc": round(osc_n, 3),
        "macd_gc": macd_gc,
        "macd_bull": macd_bull,
        "k9": round(float(last["K9"]), 1),
        "d9": round(float(last["D9"]), 1),
        "rsi6": round(float(last["RSI6"]), 1) if pd.notna(last["RSI6"]) else None,
        "rsi14": round(float(last["RSI14"]), 1) if pd.notna(last["RSI14"]) else None,
        "bb_up": round(float(last["BB_UP"]), 2) if pd.notna(last["BB_UP"]) else None,
        "bb_mid": round(float(last["BB_MID"]), 2) if pd.notna(last["BB_MID"]) else None,
        "bb_low": round(float(last["BB_LOW"]), 2) if pd.notna(last["BB_LOW"]) else None,
        "has_gap": has_gap,
        "gap_date": latest_gap["date"] if latest_gap else "",
        "gap_pct": latest_gap["gap_pct"] if latest_gap else 0.0,
        "poc": poc,
        "vah": vah,
        "val": val,
        "above_poc": above_poc,
        "dist_poc": round(dist_poc, 2),
        "score": score,
        "tags": " ".join(f"[{t}]" for t in tags),
    }

    tail = work.tail(240)
    chart_payload = {
        "code": code,
        "dates": [d.strftime("%Y-%m-%d") for d in tail.index],
        "open": _round_list(tail["Open"]),
        "high": _round_list(tail["High"]),
        "low": _round_list(tail["Low"]),
        "close": _round_list(tail["Close"]),
        "vol": [int(round(float(v))) for v in tail["Vol_Lots"]],
        "ma5": _round_list(tail["MA5"]),
        "ma10": _round_list(tail["MA10"]),
        "ma20": _round_list(tail["MA20"]),
        "ma60": _round_list(tail["MA60"]),
        "bb_up": _round_list(tail["BB_UP"]),
        "bb_mid": _round_list(tail["BB_MID"]),
        "bb_low": _round_list(tail["BB_LOW"]),
        "dif": _round_list(tail["MACD_DIF"], 3),
        "dea": _round_list(tail["MACD_DEA"], 3),
        "osc": _round_list(tail["MACD_OSC"], 3),
        "k9": _round_list(tail["K9"], 1),
        "d9": _round_list(tail["D9"], 1),
        "rsi6": _round_list(tail["RSI6"], 1),
        "rsi14": _round_list(tail["RSI14"], 1),
        "vp": vp,
        "gaps": gaps,
    }
    return summary, chart_payload


def generate_demo_dataset() -> tuple[dict[str, pd.DataFrame], dict[str, dict[str, str]]]:
    """產生本地預覽用的逼真範例台股資料（供首次部署前驗證網站畫面）。"""
    rng = np.random.default_rng(42)
    samples = [
        ("2330", "台積電", "TWSE", 980.0, 0.0022, 32000),
        ("2317", "鴻海", "TWSE", 195.0, 0.0018, 55000),
        ("2454", "聯發科", "TWSE", 1320.0, 0.0015, 8500),
        ("2382", "廣達", "TWSE", 285.0, 0.0019, 24000),
        ("3231", "緯創", "TWSE", 112.0, 0.0012, 41000),
        ("8299", "群聯", "TPEx", 540.0, 0.0025, 4200),
        ("3293", "鈊象", "TPEx", 890.0, 0.0020, 3100),
        ("5347", "世界", "TPEx", 96.0, 0.0008, 15000),
        ("2603", "長榮", "TWSE", 215.0, 0.0014, 19000),
        ("2881", "富邦金", "TWSE", 88.0, 0.0009, 22000),
    ]
    dates = pd.bdate_range(end=datetime.now(TW_TZ).date(), periods=180)
    stock_map: dict[str, pd.DataFrame] = {}
    meta_map: dict[str, dict[str, str]] = {}
    for idx, (code, name, market, base_p, drift, avg_lots) in enumerate(samples):
        suffix = ".TW" if market == "TWSE" else ".TWO"
        ticker = f"{code}{suffix}"
        rets = rng.normal(drift, 0.017, size=len(dates))
        closes = base_p * np.cumprod(1.0 + rets)
        if idx in (0, 1, 5):
            closes[-4:] *= 1.035  # 製造近期向上跳空
        opens = closes * (1.0 + rng.normal(0, 0.005, size=len(dates)))
        highs = np.maximum(opens, closes) * (1.0 + np.abs(rng.normal(0.008, 0.005, size=len(dates))))
        lows = np.minimum(opens, closes) * (1.0 - np.abs(rng.normal(0.008, 0.005, size=len(dates))))
        if idx in (0, 1, 5):
            lows[-4] = highs[-5] * 1.018
            opens[-4] = max(opens[-4], lows[-4] * 1.002)
            closes[-4] = max(closes[-4], opens[-4] * 1.01)
            highs[-4] = max(highs[-4], closes[-4] * 1.008)
        vols = np.maximum(500.0, rng.normal(avg_lots, avg_lots * 0.3, size=len(dates))) * 1000.0
        stock_map[ticker] = pd.DataFrame(
            {"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vols},
            index=dates,
        )
        meta_map[ticker] = {"code": code, "name": name, "market": market}
    return stock_map, meta_map


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true", help="產生範例資料以供本地測試")
    parser.add_argument("--min-vol", type=float, default=float(os.environ.get("MIN_AVG_VOL_LOTS", "0")))
    args = parser.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CHARTS_DIR.mkdir(parents=True, exist_ok=True)

    if args.demo:
        stock_map, meta_map = generate_demo_dataset()
        min_vol = 0.0
        chips_history: dict[str, dict[str, dict[str, int]]] = {}
    else:
        tickers, meta_map = fetch_tw_universe()
        chip_date, daily_chips = fetch_daily_institutional_chips()
        chips_history = update_chips_history(chip_date, daily_chips, keep_days=90)
        stock_map = download_prices(tickers)
        min_vol = args.min_vol

    summaries: list[dict[str, Any]] = []
    latest_trade_date = ""

    # 清除舊的個股圖表檔案
    for old_f in CHARTS_DIR.glob("*.json"):
        old_f.unlink(missing_ok=True)

    watchlist_codes: set[str] = set()
    wl_path = DATA_DIR / "watchlist.json"
    if wl_path.exists():
        try:
            loaded_wl = json.loads(wl_path.read_text(encoding="utf-8"))
            if isinstance(loaded_wl, list):
                watchlist_codes = {str(c).strip().upper() for c in loaded_wl if str(c).strip()}
        except Exception:
            watchlist_codes = set()

    for ticker, df in stock_map.items():
        try:
            res = analyze_stock(
                df,
                meta_map.get(ticker, {}),
                ticker,
                min_avg_vol_lots=min_vol,
                watchlist_codes=watchlist_codes,
            )
        except Exception:
            continue
        if res is None:
            continue
        summary, chart = res
        code_s = summary["code"]
        f_arr, t_arr, d_arr = [], [], []
        for dt_str in chart["dates"]:
            rec = chips_history.get(dt_str, {}).get(code_s)
            f_arr.append(rec["f"] if rec else None)
            t_arr.append(rec["t"] if rec else None)
            d_arr.append(rec["d"] if rec else None)
        chart["foreign"] = f_arr
        chart["trust"] = t_arr
        chart["dealer"] = d_arr
        summary["foreign"] = next((v for v in reversed(f_arr) if v is not None), None)
        summary["trust"] = next((v for v in reversed(t_arr) if v is not None), None)
        summary["dealer"] = next((v for v in reversed(d_arr) if v is not None), None)

        summaries.append(summary)
        if chart["dates"] and chart["dates"][-1] > latest_trade_date:
            latest_trade_date = chart["dates"][-1]
        (CHARTS_DIR / f"{code_s}.json").write_text(
            json.dumps(chart, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )

    summaries.sort(key=lambda x: (x["score"], x["avg_vol5"]), reverse=True)
    payload = {
        "updated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S (台灣時間)"),
        "trade_date": latest_trade_date,
        "is_demo": args.demo,
        "total_loaded": len(stock_map),
        "total_qualified": len(summaries),
        "min_avg_vol_lots": min_vol,
        "stocks": summaries,
    }
    (DATA_DIR / "summary.json").write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    print(f"[DONE] Saved {len(summaries)} qualified stocks (trade_date={latest_trade_date}) to {DATA_DIR}")


if __name__ == "__main__":
    main()
