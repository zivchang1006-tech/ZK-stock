import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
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

    for attempt in range(1, retries + 1):
        try:
            resp = SESSION.get(url, params=params, headers=custom_headers, timeout=30)
            resp.raise_for_status()
            return resp.json()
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
            if "融資金額" in str(r[0]):
                val = round(clean_num(r[5]) / 100_000, 2)
                if val > 0:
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


def extract_net_oi(row: dict) -> int:
    priority_keys = [
        "多空淨額未平倉口數",
        "多空淨額口數",
        "OpenInterestNetLot",
        "OpenInterestNetVolume",
    ]
    for pk in priority_keys:
        if pk in row and str(row[pk]).strip() != "":
            return int(clean_num(row[pk]))
    for k, v in row.items():
        ks = str(k)
        if ("淨額" in ks or "Net" in ks) and ("口" in ks or "Lot" in ks or "Volume" in ks or "OI" in ks):
            return int(clean_num(v))
    return 0


def get_taifex_futures_positions() -> tuple[int, float, float]:
    url = f"{TAIFEX_OPENAPI_HOST}/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
    rows = request_json(url)
    if not rows:
        raise ValueError("TAIFEX 三大法人期貨未平倉 OpenAPI 回傳為空")

    f_oi = 0
    mtx_inst_net = 0
    tmf_inst_net = 0
    found_f_oi = False

    for r in rows:
        row_text = str(r)
        net_val = extract_net_oi(r)
        is_tx = ("TX" in row_text or "臺股期貨" in row_text or "台股期貨" in row_text) and (
            "小型" not in row_text and "微型" not in row_text and "MTX" not in row_text and "TMF" not in row_text
        )
        if is_tx and "外資" in row_text and not found_f_oi:
            f_oi = net_val
            found_f_oi = True
        elif "MTX" in row_text or "小型臺指" in row_text or "小型台指" in row_text:
            mtx_inst_net += net_val
        elif "TMF" in row_text or "微型臺指" in row_text or "微型台指" in row_text:
            tmf_inst_net += net_val

    daily_url = f"{TAIFEX_OPENAPI_HOST}/v1/DailyMarketReportFut"
    daily_rows = request_json(daily_url)
    mtx_total_oi = tmf_total_oi = 0
    for r in daily_rows:
        row_text = str(r)
        if "盤後" in row_text or "After" in row_text:
            continue
        oi_val = 0
        for k, v in r.items():
            ks = str(k)
            if any(w in ks for w in ["未沖銷契約量", "未平倉量", "OpenInterest"]):
                oi_val = int(clean_num(v))
                if oi_val > 0:
                    break
        if "MTX" in row_text or "小型臺指" in row_text or "小型台指" in row_text:
            mtx_total_oi += oi_val
        elif "TMF" in row_text or "微型臺指" in row_text or "微型台指" in row_text:
            tmf_total_oi += oi_val

    mtx_retail = round((-mtx_inst_net / mtx_total_oi) * 100, 2) if mtx_total_oi > 0 else 0.0
    tmf_retail = round((-tmf_inst_net / tmf_total_oi) * 100, 2) if tmf_total_oi > 0 else 0.0
    return f_oi, mtx_retail, tmf_retail


def get_taifex_top_traders() -> tuple[int, int]:
    url = f"{TAIFEX_OPENAPI_HOST}/v1/LargeTradersOpenInterestPositionForFutures"
    rows = request_json(url)
    if not rows:
        raise ValueError("TAIFEX 大額交易人 OpenAPI 回傳為空")

    print("🔍 大額交易人第一筆:", rows[0])

    tx_rows = [
        r for r in rows
        if ("TX" in str(r) or "臺股期貨" in str(r) or "台股期貨" in str(r))
        and "小型" not in str(r) and "微型" not in str(r) and "MTX" not in str(r) and "TMF" not in str(r)
    ]

    if not tx_rows:
        print("⚠️ 找不到 TX 列，改取第一筆測試:", rows[0])
        tx_rows = [rows[0]]
    else:
        print("🔍 TX 相關列數:", len(tx_rows), "第一筆 TX 列:", tx_rows[0])

    for r in tx_rows:
        b5 = s5 = b10 = s10 = 0.0
        for k, v in r.items():
            ks = str(k)
            has_5 = ("5" in ks or "五" in ks) and ("10" not in ks and "十" not in ks)
            has_10 = ("10" in ks or "十" in ks)
            is_buy = any(w in ks for w in ["買", "Buy", "Long", "多"])
            is_sell = any(w in ks for w in ["賣", "Sell", "Short", "空"])

            if has_5 and is_buy and b5 == 0.0:
                b5 = clean_num(v)
            elif has_5 and is_sell and s5 == 0.0:
                s5 = clean_num(v)
            elif has_10 and is_buy and b10 == 0.0:
                b10 = clean_num(v)
            elif has_10 and is_sell and s10 == 0.0:
                s10 = clean_num(v)

        if b5 != 0 or s5 != 0 or b10 != 0 or s10 != 0:
            top5 = int(b5 - s5)
            top10 = int(b10 - s10)
            print(f"🎯 命中五大/十大列: {r} -> top5={top5}, top10={top10}")
            if "近月" in str(r) or "全部" in str(r) or "All" in str(r):
                return top5, top10
            return top5, top10

    return 0, 0


def get_taifex_pc_ratio() -> float:
    url = f"{TAIFEX_OPENAPI_HOST}/v1/PutCallRatio"
    rows = request_json(url)
    if not rows:
        raise ValueError("TAIFEX PutCallRatio 回傳為空")

    sorted_rows = sorted(
        rows,
        key=lambda x: str(x.get("Date") or x.get("日期") or x.get("交易日期") or ""),
    )
    latest = sorted_rows[-1]
    for k, v in latest.items():
        if any(w in str(k) for w in ["比率", "Ratio", "PutCall", "P/C"]):
            val = clean_num(v)
            if val > 0:
                return round(val, 2)
    return 0.0


def get_tsm_adr() -> tuple[float, float]:
    url = f"{YAHOO_CHART_HOST}/v8/finance/chart/TSM"
    payload = request_json(url, {"range": "5d", "interval": "1d"})
    result = payload["chart"]["result"][0]
    closes = [v for v in result["indicators"]["quote"][0]["close"] if v is not None]
    if len(closes) >= 2:
        previous, price = closes[-2], closes[-1]
    else:
        meta = result.get("meta", {})
        price = meta.get("regularMarketPrice")
        previous
