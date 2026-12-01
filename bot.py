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
                return round(clean_num(r[5]) / 100_000, 2)
    raise ValueError(f"TWSE MI_MARGN ({trading_date}) 找不到融資金額欄位")


def get_usd_twd() -> float:
    url = f"{YAHOO_CHART_HOST}/v8/finance/chart/TWD=X"
    payload = request_json(url, {"range": "5d", "interval": "1d"})
    meta = payload["chart"]["result"][0]["meta"]
    price = meta.get("regularMarketPrice") or meta.get("previousClose")
    if not price:
        raise ValueError("Yahoo Finance 無法取得 USD/TWD 匯率")
    return round(float(price), 3)


def extract_net_oi(row: dict) -> int:
    # 依優先順序尋找多空淨額未平倉口數欄位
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
            print(f"🎯 外資台指期命中: {r} -> f_oi={f_oi}")
        elif "MTX" in row_text or "小型臺指" in row_text or "小型台指" in row_text:
            mtx_inst_net += net_val
        elif "TMF" in row_text or "微型臺指" in row_text or "微型台指" in row_text:
            tmf_inst_net += net_val

    if not found_f_oi:
        print("⚠️ 未命中外資台指期，第一筆資料:", rows[0])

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

    print("🔍 大額交易人第一筆資料:", rows[0])

    top5 = top10 = 0
    for r in rows:
        row_text = str(r)
        is_tx = ("TX" in row_text or "臺股期貨" in row_text or "台股期貨" in row_text) and (
            "小型" not in row_text and "微型" not in row_text and "MTX" not in row_text and "TMF" not in row_text
        )
        if is_tx and "特定" not in row_text:
            b5 = s5 = b10 = s10 = 0.0
            for k, v in r.items():
                ks = str(k)
                if ("5" in ks or "五" in ks) and ("Buy" in ks or "Long" in ks or "買" in ks):
                    b5 = clean_num(v)
                elif ("5" in ks or "五" in ks) and ("Sell" in ks or "Short" in ks or "賣" in ks):
                    s5 = clean_num(v)
                elif ("10" in ks or "十" in ks) and ("Buy" in ks or "Long" in ks or "買" in ks):
                    b10 = clean_num(v)
                elif ("10" in ks or "十" in ks) and ("Sell" in ks or "Short" in ks or "賣" in ks):
                    s10 = clean_num(v)
            if b5 != 0 or s5 != 0 or b10 != 0 or s10 != 0:
                top5 = int(b5 - s5)
                top10 = int(b10 - s10)
                print(f"🎯 大額交易人命中: {r} -> top5={top5}, top10={top10}")
                if "近月" in row_text or "全部" in row_text or "All" in row_text:
                    break

    return top5, top10


def get_taifex_pc_ratio() -> float:
    url = f"{TAIFEX_OPENAPI_HOST}/v1/PutCallRatio"
    rows = request_json(url)
    if not rows:
        raise ValueError("TAIFEX PutCallRatio 回傳為空")
    latest = rows[-1]
    for k, v in latest.items():
        if any(w in str(k) for w in ["比率", "Ratio", "PutCall", "P/C"]):
            val = clean_num(v)
            if val > 0:
                return round(val, 2)
    return 0.0


def get_taifex_foreign_options_value() -> float:
    url = f"{TAIFEX_OPENAPI_HOST}/v1/MarketDataOfMajorInstitutionalTradersDetailsOfOptionsContractsBytheDate"
    rows = request_json(url)
    if not rows:
        return 0.0
    total_thousand = 0.0
    for r in rows:
        row_text = str(r)
        if ("TXO" in row_text or "臺指選擇權" in row_text or "台指選擇權" in row_text) and "外資" in row_text:
            for k, v in r.items():
                if any(w in str(k) for w in ["金額", "Value", "淨額"]):
                    val = clean_num(v)
                    if "買權" in row_text or "Call" in row_text:
                        total_thousand += val
                    elif "賣權" in row_text or "Put" in row_text:
                        total_thousand -= val
                    break
    return round(total_thousand / 10, 1)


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
        print(f"5. 期貨籌碼：外資={f_oi}, 小台散戶={mtx_retail}%, 微台散戶={tmf_retail}%")
    except Exception as exc:
        print(f"⚠️ 5. 期貨籌碼抓取值略過：{exc}")

    top5 = top10 = 0
    try:
        top5, top10 = get_taifex_top_traders()
        print(f"6. 五大/十大：{top5} / {top10}")
    except Exception as exc:
        print(f"⚠️ 6. 五大/十大抓取值略過：{exc}")

    pc_ratio = 0.0
    try:
        pc_ratio = get_taifex_pc_ratio()
        print(f"7. P/C比：{pc_ratio}%")
    except Exception as exc:
        print(f"⚠️ 7. P/C比抓取值略過：{exc}")

    f_opt = 0.0
    try:
        f_opt = get_taifex_foreign_options_value()
        print(f"8. 外資選擇權：{f_opt}萬")
    except Exception as exc:
        print(f"⚠️ 8. 外資選擇權抓取值略過：{exc}")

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
        "pc_ratio": pc_ratio,
        "f_opt": f_opt,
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
