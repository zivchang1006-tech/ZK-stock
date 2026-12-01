import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import requests

TW_TZ = timezone(timedelta(hours=8))
DATA_FILE = Path("data.json")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
}

TWSE_HOST = "https://www.twse.com.tw"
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


def request_json(url: str, params: dict = None, retries: int = 3, delay: float = 2.0):
    last_err = None
    custom_headers = dict(HEADERS)
    if "twse.com.tw" in url:
        custom_headers["Referer"] = "https://www.twse.com.tw/"
    elif "taifex.com.tw" in url:
        custom_headers["Referer"] = "https://www.taifex.com.tw/"

    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, params=params, headers=custom_headers, timeout=25)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(delay * attempt)
    raise last_err


def get_twse_index_and_volume() -> tuple[str, float, float]:
    url = f"{TWSE_HOST}/rwd/zh/afterTrading/FMTQIK"
    data = request_json(url, {"response": "json"})
    rows = data.get("data") or []
    if not rows:
        raise ValueError("TWSE FMTQIK 大盤成交資訊回傳為空")
    latest = rows[-1]
    roc_parts = latest[0].strip().split("/")
    trading_date = f"{int(roc_parts[0]) + 1911}-{int(roc_parts[1]):02d}-{int(roc_parts[2]):02d}"
    volume = round(clean_num(latest[2]) / 100_000_000, 1)
    index_value = round(clean_num(latest[4]), 2)
    return trading_date, index_value, volume


def get_twse_institutional_amounts(trading_date: str) -> tuple[float, float, float]:
    ymd = trading_date.replace("-", "")
    url = f"{TWSE_HOST}/rwd/zh/fund/BFI82U"
    data = request_json(url, {"response": "json", "dayDate": ymd, "type": "day"})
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
    data = request_json(url, {"response": "json", "date": ymd, "selectType": "MS"})
    tables = data.get("tables") or []
    for tbl in tables:
        for r in tbl.get("data") or []:
            if "融資金額" in str(r[0]):
                return round(clean_num(r[5]) / 100_000, 1)
    raise ValueError(f"TWSE MI_MARGN ({trading_date}) 找不到融資金額欄位")


def get_usd_twd() -> float:
    url = f"{YAHOO_CHART_HOST}/v8/finance/chart/TWD=X"
    payload = request_json(url, {"range": "5d", "interval": "1d"})
    meta = payload["chart"]["result"][0]["meta"]
    price = meta.get("regularMarketPrice") or meta.get("previousClose")
    if not price:
        raise ValueError("Yahoo Finance 無法取得 USD/TWD 匯率")
    return round(float(price), 3)


def get_taifex_futures_positions() -> tuple[int, float, float]:
    url = f"{TAIFEX_OPENAPI_HOST}/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
    rows = request_json(url)
    if not rows:
        raise ValueError("TAIFEX 三大法人期貨未平倉 OpenAPI 回傳為空")

    f_oi = 0
    for r in rows:
        row_text = str(r)
        if ("TX" in row_text or "臺股期貨" in row_text or "台股期貨" in row_text) and "外資" in row_text:
            for k, v in r.items():
                if any(word in str(k) for word in ["淨", "Net", "未平倉", "OI", "Lot", "口"]):
                    num = int(clean_num(v))
                    if num != 0:
                        f_oi = num
                        break
            break

    return f_oi, 0.0, 0.0


def get_taifex_top_traders() -> tuple[int, int]:
    url = f"{TAIFEX_OPENAPI_HOST}/v1/LargeTradersOpenInterestPositionForFutures"
    rows = request_json(url)
    if not rows:
        raise ValueError("TAIFEX 大額交易人 OpenAPI 回傳為空")

    print("🔍 期交所大額交易人 第一筆資料:", rows[0])

    top5 = 0
    top10 = 0
    matched = False

    for r in rows:
        row_text = str(r)
        # 篩選「臺股期貨 / TX」且為「全部月份 / All / 999999」的總計列（排除特定人或單一月份）
        is_tx = ("TX" in row_text or "臺股期貨" in row_text or "台股期貨" in row_text)
        is_all_month = ("全部" in row_text or "All" in row_text or "999999" in row_text)
        # 優先取一般交易人（非特定法人），若無區分則直接取該列
        is_not_specific = ("特定" not in row_text)

        if is_tx and is_all_month and is_not_specific:
            b5 = s5 = b10 = s10 = 0.0
            for k, v in r.items():
                key_str = str(k)
                if ("5" in key_str or "五" in key_str) and ("Buy" in key_str or "Long" in key_str or "買" in key_str):
                    b5 = clean_num(v)
                elif ("5" in key_str or "五" in key_str) and ("Sell" in key_str or "Short" in key_str or "賣" in key_str):
                    s5 = clean_num(v)
                elif ("10" in key_str or "十" in key_str) and ("Buy" in key_str or "Long" in key_str or "買" in key_str):
                    b10 = clean_num(v)
                elif ("10" in key_str or "十" in key_str) and ("Sell" in key_str or "Short" in key_str or "賣" in key_str):
                    s10 = clean_num(v)

            if b5 != 0 or s5 != 0 or b10 != 0 or s10 != 0:
                top5 = int(b5 - s5)
                top10 = int(b10 - s10)
                matched = True
                print(f"🎯 命中五大/十大列: {r} -> top5={top5}, top10={top10}")
                break

    if not matched:
        print("⚠️ 尚未命中五大/十大列，請檢查上方第一筆資料欄位格式")

    return top5, top10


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
        previous = meta.get("chartPreviousClose") or meta.get("previousClose")
    return round(float(price), 2), round(float(price) - float(previous), 2)


def load_history() -> list[dict]:
    if not DATA_FILE.exists():
        return []
    with DATA_FILE.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, list) else []


def save_history(history: list[dict]) -> None:
    temp_file = DATA_FILE.with_suffix(".json.tmp")
    with temp_file.open("w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)
    temp_file.replace(DATA_FILE)


def get_stock_data() -> None:
    now_tw = datetime.now(TW_TZ)
    print(f"開始更新台股盤後資料：{now_tw:%Y-%m-%d %H:%M:%S} (台灣時間)")

    trading_date, index_value, volume = get_twse_index_and_volume()
    print(f"1. 大盤量價：{trading_date}, 指數={index_value}, 量={volume}億")

    if index_value <= 0:
        raise ValueError("大盤指數為 0，中止寫入以保護既有資料")

    foreign = trust = dealer = 0.0
    try:
        foreign, trust, dealer = get_twse_institutional_amounts(trading_date)
        print(f"2. 三大法人：外資={foreign}, 投信={trust}, 自營={dealer}")
    except Exception as exc:
        print(f"⚠️ 2. 三大法人抓取值略過：{exc}")

    margin = 0.0
    try:
        margin = get_twse_margin(trading_date)
        print(f"3. 融資餘額：{margin}億")
    except Exception as exc:
        print(f"⚠️ 3. 融資餘額抓取值略過：{exc}")

    usd = 0.0
    try:
        usd = get_usd_twd()
        print(f"4. 美元台幣：{usd}")
    except Exception as exc:
        print(f"⚠️ 4. 美元台幣抓取值略過：{exc}")

    f_oi = 0
    mtx_retail = tmf_retail = 0.0
    try:
        f_oi, mtx_retail, tmf_retail = get_taifex_futures_positions()
        print(f"5. 期貨籌碼：外資={f_oi}")
    except Exception as exc:
        print(f"⚠️ 5. 期貨籌碼抓取值略過：{exc}")

    top5 = top10 = 0
    try:
        top5, top10 = get_taifex_top_traders()
        print(f"6. 五大/十大：{top5} / {top10}")
    except Exception as exc:
        print(f"⚠️ 6. 五大/十大抓取值略過：{exc}")

    tsm_adr = tsm_chg = 0.0
    try:
        tsm_adr, tsm_chg = get_tsm_adr()
        print(f"9. 台積電ADR：{tsm_adr} ({tsm_chg})")
    except Exception as exc:
        print(f"⚠️ 9. 台積電ADR抓取值略過：{exc}")

    record = {
        "date": trading_date,
        "update_time": now_tw.strftime("%Y-%m-%d %H:%M"),
        "index": index_value,
        "vol": volume,
        "margin": margin,
        "usd": usd,
        "foreign": foreign,
        "trust": trust,
        "dealer": dealer,
        "f_oi": f_oi,
        "top5": top5,
        "top10": top10,
        "pc_ratio": 0.0,
        "f_opt": 0.0,
        "mtx_retail": mtx_retail,
        "tmf_retail": tmf_retail,
        "tsm_adr": tsm_adr,
        "tsm_chg": tsm_chg,
    }

    history = load_history()
    history = [item for item in history if item.get("date") not in (trading_date, "2026-11-25")]
    history.insert(0, record)
    save_history(history)
    print(f"✅ 更新完成：{trading_date}；共累積 {len(history)} 筆歷史紀錄")


if __name__ == "__main__":
    try:
        get_stock_data()
    except Exception as exc:
        print(f"❌ 更新失敗：{exc}", file=sys.stderr)
        raise
