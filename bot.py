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
    mtx_inst_net = 0
    tmf_inst_net = 0

    for r in rows:
        name = str(r.get("ContractCode") or r.get("商品名稱") or "")
        identity = str(r.get("Identity") or r.get("身分別") or "")
        net_oi = int(clean_num(r.get("OpenInterestNetLot") or r.get("多空淨額未平倉口數")))

        if ("臺股期貨" in name or name == "TX") and "外資" in identity:
            f_oi = net_oi
        elif "小型臺指" in name or name == "MTX":
            mtx_inst_net += net_oi
        elif "微型臺指" in name or name == "TMF":
            tmf_inst_net += net_oi

    daily_url = f"{TAIFEX_OPENAPI_HOST}/v1/DailyMarketReportFut"
    daily_rows = request_json(daily_url)
    mtx_total_oi = tmf_total_oi = 0
    for r in daily_rows:
        if str(r.get("TradingSession") or r.get("交易時段")) not in ("一般", "Regular", ""):
            continue
        code = str(r.get("Contract") or r.get("契約") or "")
        oi = int(clean_num(r.get("OpenInterest") or r.get("未沖銷契約量")))
        if code == "MTX":
            mtx_total_oi += oi
        elif code == "TMF":
            tmf_total_oi += oi

    mtx_retail = round((-mtx_inst_net / mtx_total_oi) * 100, 2) if mtx_total_oi > 0 else 0.0
    tmf_retail = round((-tmf_inst_net / tmf_total_oi) * 100, 2) if tmf_total_oi > 0 else 0.0
    return f_oi, mtx_retail, tmf_retail


def get_taifex_top_traders() -> tuple[int, int]:
    url = f"{TAIFEX_OPENAPI_HOST}/v1/LargeTradersOpenInterestPositionForFutures"
    rows = request_json(url)
    top5 = top10 = 0
    for r in rows:
        code = str(r.get("ContractCode") or r.get("契約名稱") or "")
        month = str(r.get("DeliveryMonth") or r.get("到期月份(週別)") or "")
        if ("臺股期貨" in code or code == "TX") and ("全部" in month or "All" in month):
            b5 = clean_num(r.get("Top5TradersLongOpenInterest") or r.get("前五大交易人買方未沖銷部位數"))
            s5 = clean_num(r.get("Top5TradersShortOpenInterest") or r.get("前五大交易人賣方未沖銷部位數"))
            b10 = clean_num(r.get("Top10TradersLongOpenInterest") or r.get("前十大交易人買方未沖銷部位數"))
            s10 = clean_num(r.get("Top10TradersShortOpenInterest") or r.get("前十大交易人賣方未沖銷部位數"))
            top5 = int(b5 - s5)
            top10 = int(b10 - s10)
            break
    return top5, top10


def get_taifex_futures_positions() -> tuple[int, float, float]:
    url = f"{TAIFEX_OPENAPI_HOST}/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
    rows = request_json(url)
    if not rows:
        raise ValueError("TAIFEX 三大法人期貨未平倉 OpenAPI 回傳為空")

    f_oi = 0
    matched = False

    for r in rows:
        # 相容期交所 OpenAPI 常見中英文欄位名稱
        code = str(
            r.get("ContractCode")
            or r.get("Contract")
            or r.get("契約名稱")
            or r.get("商品名稱")
            or ""
        ).strip()
        identity = str(
            r.get("Identity")
            or r.get("Item")
            or r.get("身分別")
            or ""
        ).strip()
        net_raw = (
            r.get("OpenInterestNetLot")
            or r.get("OpenInterestNetVolume")
            or r.get("多空淨額未平倉口數")
            or r.get("多空淨額口數")
        )

        # 篩選「臺股期貨 / 台股期貨 / TX」且身分別為「外資」
        if (code in ("TX", "臺股期貨", "台股期貨") or "臺股期貨" in code) and "外資" in identity:
            f_oi = int(clean_num(net_raw))
            matched = True
            print(f"DEBUG 外資台指期命中列: code={code}, identity={identity}, net_raw={net_raw} -> {f_oi}")
            break

    if not matched:
        print("⚠️ 未匹配到外資台指期，第一筆資料 keys:", list(rows[0].keys()))
        print("⚠️ 第一筆範例:", rows[0])

    # Stage 1 先專注外資期未平倉，小台/微台留待 Stage 2 處理
    return f_oi, 0.0, 0.0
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
    history = [item for item in history if item.get("date") != trading_date]
    history.insert(0, record)
    save_history(history)
    print(f"✅ 更新完成：{trading_date}；共累積 {len(history)} 筆歷史紀錄")


if __name__ == "__main__":
    try:
        get_stock_data()
    except Exception as exc:
        print(f"❌ 更新失敗：{exc}", file=sys.stderr)
        raise
