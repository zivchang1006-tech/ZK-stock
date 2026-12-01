import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from bs4 import BeautifulSoup
import requests

TW_TZ = timezone(timedelta(hours=8))
DATA_FILE = Path("data.json")

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "Connection": "keep-alive",
})

TWSE_HOST = "https://www.twse.com.tw"
TWSE_OPENAPI_HOST = "https://openapi.twse.com.tw"
TAIFEX_OPENAPI_HOST = "https://openapi.taifex.com.tw"
YAHOO_CHART_HOST = "https://query1.finance.yahoo.com"


def clean_num(val) -> float:
    if val is None:
        return 0.0
    s = str(val).replace(",", "").replace("%", "").replace("+", "").strip()
    if s in ("", "-", "--", "X", "除息", "除權"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def request_json(url: str, params: dict = None, retries: int = 4, delay: float = 3.0):
    last_err = None
    custom_headers = {}
    if "twse.com.tw" in url:
        custom_headers["Referer"] = "https://www.twse.com.tw/"
    elif "taifex.com.tw" in url:
        custom_headers["Referer"] = "https://www.taifex.com.tw/"
        custom_headers["Origin"] = "https://www.taifex.com.tw"

    for attempt in range(1, retries + 1):
        try:
            resp = SESSION.get(url, params=params, headers=custom_headers, timeout=30)
            resp.raise_for_status()
            raw_text = resp.text or ""
            if not raw_text.strip():
                raise ValueError(
                    f"回應內容為空 (HTTP {resp.status_code}, Content-Type={resp.headers.get('Content-Type')})"
                )
            try:
                return resp.json()
            except ValueError as json_err:
                snippet = raw_text.strip()[:120].replace("\n", " ")
                raise ValueError(
                    f"非合法 JSON (HTTP {resp.status_code}, len={len(raw_text)}, 片段='{snippet}'): {json_err}"
                )
        except Exception as exc:
            last_err = exc
            print(f"⚠️ 第 {attempt}/{retries} 次連線失敗 ({url}): {exc}")
            if attempt < retries:
                time.sleep(delay * attempt)
    raise last_err


def roc_to_iso(roc_str: str) -> str:
    s = str(roc_str).strip()
    if "/" in s:
        parts = s.split("/")
        return f"{int(parts[0]) + 1911}-{int(parts[1]):02d}-{int(parts[2]):02d}"
    if len(s) == 7 and s.isdigit():
        return f"{int(s[:3]) + 1911}-{s[3:5]}-{s[5:7]}"
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s


def normalize_ymd(date_str: str) -> str:
    return "".join(ch for ch in str(date_str) if ch.isdigit())


def get_twse_index_and_volume() -> tuple[str, float, float]:
    try:
        url = f"{TWSE_HOST}/rwd/zh/afterTrading/FMTQIK"
        data = request_json(url, {"response": "json"}, retries=2, delay=2.0)
        rows = data.get("data") or []
        if rows:
            latest = rows[-1]
            trading_date = roc_to_iso(latest[0])
            volume = round(clean_num(latest[2]) / 100_000_000, 1)
            index_value = round(clean_num(latest[4]), 2)
            return trading_date, index_value, volume
    except Exception as exc:
        print(f"⚠️ 證交所主站連線受阻，切換至 OpenAPI 備援線路: {exc}")

    openapi_url = f"{TWSE_OPENAPI_HOST}/v1/exchangeReport/FMTQIK"
    rows = request_json(openapi_url, retries=3, delay=3.0)
    if not rows:
        raise ValueError("TWSE FMTQIK 主站與 OpenAPI 皆無回傳資料")
    latest = rows[-1]
    trading_date = roc_to_iso(latest.get("Date") or latest.get("日期") or "")
    volume = round(clean_num(latest.get("TradeValue") or latest.get("成交金額")) / 100_000_000, 1)
    index_value = round(clean_num(latest.get("TAIEX") or latest.get("發行量加權股價指數")), 2)
    return trading_date, index_value, volume


def get_twse_institutional_amounts(trading_date: str) -> tuple[float, float, float]:
    ymd = trading_date.replace("-", "")
    url = f"{TWSE_HOST}/rwd/zh/fund/BFI82U"
    data = request_json(url, {"response": "json", "dayDate": ymd, "type": "day"}, retries=3, delay=2.5)
    rows = data.get("data") or []
    if not rows:
        raise ValueError(f"TWSE BFI82U ({trading_date}) 三大法人資料尚未公布或為空")

    foreign = trust = dealer = 0.0
    for r in rows:
        name = str(r[0]).strip()
        diff_yi = clean_num(r[3]) / 100_000_000
        if "外資" in name:
            foreign += diff_yi
        elif "投信" in name:
            trust += diff_yi
        elif "自營商" in name:
            dealer += diff_yi
    return round(foreign, 2), round(trust, 2), round(dealer, 2)


def get_twse_margin(trading_date: str) -> float:
    ymd = trading_date.replace("-", "")
    url = f"{TWSE_HOST}/rwd/zh/marginTrading/MI_MARGN"
    data = request_json(url, {"response": "json", "date": ymd, "selectType": "MS"}, retries=3, delay=2.5)
    tables = data.get("tables") or []

    for tbl in tables:
        for r in tbl.get("data") or []:
            row_label = str(r[0]).strip() if len(r) > 0 else ""
            if "融資金額" in row_label:
                for col_idx in (5, 4, 6, 3):
                    if len(r) > col_idx:
                        val = round(clean_num(r[col_idx]) / 100_000, 2)
                        if val > 100:
                            return val
    raise ValueError(f"TWSE MI_MARGN ({trading_date}) 找不到有效融資金額")


def get_usd_twd() -> float:
    url = f"{YAHOO_CHART_HOST}/v8/finance/chart/TWD=X"
    payload = request_json(url, {"range": "5d", "interval": "1d"})
    meta = payload["chart"]["result"][0]["meta"]
    price = meta.get("regularMarketPrice") or meta.get("previousClose")
    if not price:
        raise ValueError("Yahoo Finance 無法取得 USD/TWD 匯率")
    return round(float(price), 3)


def extract_open_interest_net(row: dict) -> int:
    """只抓「未平倉淨口數」，避免誤抓當日交易淨量 TradingVolume(Net)。"""
    priority_keys = [
        "OpenInterest(Net)",
        "多空淨額未平倉口數",
        "OpenInterestNetLot",
        "OpenInterestNetVolume",
    ]
    for pk in priority_keys:
        if pk in row and str(row[pk]).strip() != "":
            return int(clean_num(row[pk]))

    for k, v in row.items():
        ks = str(k)
        if ("OpenInterest" in ks or "未平倉" in ks) and ("Net" in ks or "淨" in ks):
            return int(clean_num(v))
    return 0


def filter_rows_by_target_date(rows: list[dict], target_ymd: str) -> list[dict]:
    """優先篩選符合 target_ymd 的列；若當天尚無資料，則退回最新日期的列。"""
    dated_rows = []
    for r in rows:
        d_raw = r.get("Date") or r.get("日期") or r.get("交易日期") or ""
        d_norm = normalize_ymd(d_raw)
        if d_norm:
            dated_rows.append((d_norm, r))

    if not dated_rows:
        return rows

    exact_matches = [r for d_norm, r in dated_rows if d_norm == target_ymd]
    if exact_matches:
        return exact_matches

    latest_date = max(d_norm for d_norm, _ in dated_rows)
    print(f"⚠️ 期交所資料尚無 {target_
