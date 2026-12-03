#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
台股盤後籌碼自動抓取腳本（修正版）
用法：在與 data.json 同一資料夾執行
  python fetch_tw_stock.py

需要：pip install requests
"""

import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

TW_TZ = timezone(timedelta(hours=8))
DATA_FILE = Path("data.json")
BACKUP_FILE = Path("data_backup.json")

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    ),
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
    if s in ("", "-", "--", "X", "除息", "除權", "NULL", "null", "None"):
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
                    f"回應內容為空 (HTTP {resp.status_code}, "
                    f"Content-Type={resp.headers.get('Content-Type')})"
                )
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
    volume = round(
        clean_num(latest.get("TradeValue") or latest.get("成交金額")) / 100_000_000, 1
    )
    index_value = round(
        clean_num(latest.get("TAIEX") or latest.get("發行量加權股價指數")), 2
    )
    return trading_date, index_value, volume


def get_twse_institutional_amounts(trading_date: str) -> tuple[float, float, float]:
    ymd = trading_date.replace("-", "")
    url = f"{TWSE_HOST}/rwd/zh/fund/BFI82U"
    data = request_json(
        url, {"response": "json", "dayDate": ymd, "type": "day"}, retries=3, delay=2.5
    )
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
    data = request_json(
        url, {"response": "json", "date": ymd, "selectType": "MS"}, retries=3, delay=2.5
    )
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


def get_exact_date_rows(rows: list, target_ymd: str) -> tuple[list, str]:
    dated_rows = []
    for r in rows or []:
        d_raw = r.get("Date") or r.get("日期") or r.get("交易日期") or ""
        d_norm = normalize_ymd(d_raw)
        if d_norm:
            dated_rows.append((d_norm, r))

    if not dated_rows:
        return [], ""

    exact_matches = [r for d_norm, r in dated_rows if d_norm == target_ymd]
    if exact_matches:
        return exact_matches, target_ymd

    latest_date = max(d_norm for d_norm, _ in dated_rows)
    return [], latest_date


def is_mtx_contract(val: str) -> bool:
    s = str(val).strip()
    return s in ("MTX", "小型臺指", "小型台指", "小型臺指期貨") or (
        s.startswith("小型") and "臺指" in s
    )


def is_tmf_contract(val: str) -> bool:
    s = str(val).strip()
    return s in ("TMF", "微型臺指", "微型台指", "微型臺指期貨") or (
        s.startswith("微型") and "臺指" in s
    )


def is_tx_contract(val: str) -> bool:
    s = str(val).strip()
    return (
        s in ("TX", "臺股期貨", "台股期貨") or "臺股期貨" in s
    ) and not is_mtx_contract(s) and not is_tmf_contract(s)


def is_regular_month(month_str: str) -> bool:
    """只保留標準月份代碼（如 202612），排除週別（含 W 或長度不符）。"""
    m = re.sub(r"\s+", "", str(month_str))
    return bool(re.fullmatch(r"\d{6}", m))


def get_taifex_futures_positions(
    trading_date: str, fallback_tuple: tuple[int, float, float]
) -> tuple[int, float, float]:
    """
    僅在期交所資料日期與目標交易日完全一致時才更新；
    若未更新則保留原值，避免跨日錯置與洗掉歷史資料。
    """
    fb_oi, fb_mtx, fb_tmf = fallback_tuple
    target_ymd = normalize_ymd(trading_date)

    url = (
        f"{TAIFEX_OPENAPI_HOST}/v1/"
        "MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
    )
    raw_rows = request_json(url)
    rows, latest_inst_date = get_exact_date_rows(raw_rows or [], target_ymd)

    if not rows:
        print(
            f"⚠️ 期貨三大法人尚無 {target_ymd} 資料"
            f"（API 最新為 {latest_inst_date}），保留原值 {fb_oi}"
        )
        return fb_oi, fb_mtx, fb_tmf

    f_oi = fb_oi
    mtx_inst_net = 0
    tmf_inst_net = 0

    for r in rows:
        code = str(
            r.get("ContractCode") or r.get("契約") or r.get("契約名稱") or ""
        ).strip()
        item = str(r.get("Item") or r.get("身分別") or "").strip()
        net_val = extract_open_interest_net(r)

        if is_tx_contract(code) and ("外資" in item or "Foreign" in item):
            f_oi = net_val
        if is_mtx_contract(code):
            mtx_inst_net += net_val
        elif is_tmf_contract(code):
            tmf_inst_net += net_val

    daily_url = f"{TAIFEX_OPENAPI_HOST}/v1/DailyMarketReportFut"
    daily_raw_rows = request_json(daily_url)
    daily_rows, latest_daily_date = get_exact_date_rows(daily_raw_rows or [], target_ymd)

    if not daily_rows:
        print(
            f"⚠️ 期貨全市場尚無 {target_ymd} 資料"
            f"（API 最新為 {latest_daily_date}），"
            f"保留原散戶比 {fb_mtx}% / {fb_tmf}%"
        )
        return f_oi, fb_mtx, fb_tmf

    mtx_month_map = {}
    tmf_month_map = {}

    for r in daily_rows:
        session = str(r.get("TradingSession") or r.get("交易時段") or "").strip()
        if "盤後" in session or "After" in session:
            continue

        contract = str(
            r.get("Contract") or r.get("契約") or r.get("ContractCode") or ""
        ).strip()
        # 關鍵修正：實際欄位名是 ContractMonth(Week)
        month = str(
            r.get("ContractMonth(Week)")
            or r.get("ContractMonth")
            or r.get("到期月份(週別)")
            or r.get("DeliveryMonth")
            or ""
        ).strip()
        if not is_regular_month(month):
            continue

        oi_raw = r.get("OpenInterest")
        if oi_raw is None:
            for k, v in r.items():
                if any(w in str(k) for w in ["未沖銷契約量", "未平倉量", "OpenInterest"]):
                    oi_raw = v
                    break
        oi_val = int(clean_num(oi_raw))
        if oi_val < 0:
            oi_val = 0

        if contract == "MTX" or is_mtx_contract(contract):
            if month not in mtx_month_map or oi_val > mtx_month_map[month]:
                mtx_month_map[month] = oi_val
        elif contract == "TMF" or is_tmf_contract(contract):
            if month not in tmf_month_map or oi_val > tmf_month_map[month]:
                tmf_month_map[month] = oi_val

    mtx_total_oi = sum(mtx_month_map.values())
    tmf_total_oi = sum(tmf_month_map.values())

    mtx_retail = fb_mtx
    if mtx_total_oi > 1000:
        calc_mtx = round((-mtx_inst_net / mtx_total_oi) * 100, 2)
        # 防護：超出合理範圍就不覆蓋
        if -150.0 <= calc_mtx <= 150.0:
            mtx_retail = calc_mtx
        else:
            print(f"⚠️ 小台散戶比異常 {calc_mtx}%，保留原值 {fb_mtx}%")

    tmf_retail = fb_tmf
    if tmf_total_oi > 1000:
        calc_tmf = round((-tmf_inst_net / tmf_total_oi) * 100, 2)
        if -150.0 <= calc_tmf <= 150.0:
            tmf_retail = calc_tmf
        else:
            print(f"⚠️ 微台散戶比異常 {calc_tmf}%，保留原值 {fb_tmf}%")

    print(
        f"🎯 期貨計算: 外資OI={f_oi} | "
        f"小台散戶={mtx_retail}% (淨={mtx_inst_net}, OI={mtx_total_oi}) | "
        f"微台散戶={tmf_retail}% (淨={tmf_inst_net}, OI={tmf_total_oi})"
    )
    return f_oi, mtx_retail, tmf_retail


def get_taifex_pc_ratio(trading_date: str, fallback_pc: float) -> float:
    target_ymd = normalize_ymd(trading_date)
    url = f"{TAIFEX_OPENAPI_HOST}/v1/PutCallRatio"
    rows = request_json(url)
    matched_rows, latest_pc_date = get_exact_date_rows(rows or [], target_ymd)
    if not matched_rows:
        print(
            f"⚠️ P/C 比尚無 {target_ymd} 資料"
            f"（API 最新為 {latest_pc_date}），保留既有 {fallback_pc}%"
        )
        return fallback_pc

    latest = matched_rows[-1]
    # 優先使用成交量比（與多數盤後儀表板一致）
    for key in ("PutCallVolumeRatio%", "PutCallOIRatio%"):
        if key in latest and clean_num(latest[key]) > 0:
            return round(clean_num(latest[key]), 2)

    for k, v in latest.items():
        if any(w in str(k) for w in ["比率", "Ratio", "PutCall", "P/C"]):
            val = clean_num(v)
            if val > 0:
                return round(val, 2)
    return fallback_pc


def get_taifex_large_traders(
    trading_date: str, fallback_top5: int, fallback_top10: int
) -> tuple[int, int]:
    """
    五大／十大淨額（口）= 買超口數 - 賣超口數
    使用近月契約、TypeOfTraders=0（全部大額交易人）
    """
    target_ymd = normalize_ymd(trading_date)
    url = f"{TAIFEX_OPENAPI_HOST}/v1/OpenInterestOfLargeTradersFutures"
    try:
        rows = request_json(url)
    except Exception as exc:
        print(f"⚠️ 大額交易人 API 失敗，保留原值：{exc}")
        return int(fallback_top5 or 0), int(fallback_top10 or 0)

    matched, latest = get_exact_date_rows(rows or [], target_ymd)
    if not matched:
        print(
            f"⚠️ 大額交易人尚無 {target_ymd} 資料"
            f"（API 最新為 {latest}），保留原值"
        )
        return int(fallback_top5 or 0), int(fallback_top10 or 0)

    tx_rows = [
        r for r in matched
        if str(r.get("Contract") or "") == "TX"
        and str(r.get("TypeOfTraders")) == "0"
    ]
    if not tx_rows:
        return int(fallback_top5 or 0), int(fallback_top10 or 0)

    # 優先近月（6 位數字月分），其次全月份 999912
    def month_key(r):
        m = str(r.get("SettlementMonth") or "")
        if re.fullmatch(r"\d{6}", m):
            return (0, m)
        if m == "999912":
            return (1, m)
        return (2, m)

    tx_rows.sort(key=month_key)
    chosen = tx_rows[0]
    top5 = int(clean_num(chosen.get("Top5Buy"))) - int(clean_num(chosen.get("Top5Sell")))
    top10 = int(clean_num(chosen.get("Top10Buy"))) - int(clean_num(chosen.get("Top10Sell")))
    print(
        f"🎯 大額交易人: 近月={chosen.get('SettlementMonth')} "
        f"Top5淨={top5} Top10淨={top10}"
    )
    return top5, top10


def get_taifex_foreign_options(
    trading_date: str, fallback_f_opt: float
) -> float:
    """
    外資臺指選擇權淨未平倉（萬口）= (Call淨OI + Put淨OI) / 10000
    """
    target_ymd = normalize_ymd(trading_date)
    url = (
        f"{TAIFEX_OPENAPI_HOST}/v1/"
        "MarketDataOfMajorInstitutionalTradersDetailsOfCallsAndPutsBytheDate"
    )
    try:
        rows = request_json(url)
    except Exception as exc:
        print(f"⚠️ 選擇權三大法人 API 失敗，保留原值：{exc}")
        return float(fallback_f_opt or 0.0)

    matched, latest = get_exact_date_rows(rows or [], target_ymd)
    if not matched:
        print(
            f"⚠️ 外資選擇權尚無 {target_ymd} 資料"
            f"（API 最新為 {latest}），保留原值"
        )
        return float(fallback_f_opt or 0.0)

    net_oi = 0
    for r in matched:
        code = str(r.get("ContractCode") or "")
        item = str(r.get("Item") or "")
        if "臺指" in code and "外資" in item:
            net_oi += int(clean_num(r.get("OpenInterest(Net)")))

    # 萬口
    val = round(net_oi / 10000.0, 2)
    print(f"🎯 外資選擇權淨OI={net_oi} 口 → {val} 萬")
    return val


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


def load_history() -> list:
    if not DATA_FILE.exists():
        return []
    with DATA_FILE.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, list) else []


def save_history(history: list) -> None:
    if DATA_FILE.exists():
        BACKUP_FILE.write_text(DATA_FILE.read_text(encoding="utf-8"), encoding="utf-8")
    temp_file = DATA_FILE.with_suffix(".json.tmp")
    with temp_file.open("w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)
    temp_file.replace(DATA_FILE)


def get_stock_data() -> None:
    now_tw = datetime.now(TW_TZ)
    print(f"開始更新台股盤後資料：{now_tw:%Y-%m-%d %H:%M:%S} (台灣時間)")

    history = load_history()
    existing_by_date = {item.get("date"): item for item in history if item.get("date")}

    trading_date, index_value, volume = get_twse_index_and_volume()
    print(f"1. 大盤量價：{trading_date}, 指數={index_value}, 量={volume}億")

    if index_value <= 0:
        raise ValueError("大盤指數為 0，中止寫入以保護既有資料")

    prev_record = existing_by_date.get(trading_date) or {}

    foreign = prev_record.get("foreign", 0.0)
    trust = prev_record.get("trust", 0.0)
    dealer = prev_record.get("dealer", 0.0)
    try:
        foreign, trust, dealer = get_twse_institutional_amounts(trading_date)
        print(f"2. 三大法人：外資={foreign}, 投信={trust}, 自營={dealer}")
    except Exception as exc:
        print(f"⚠️ 2. 三大法人尚未公布，保留既有值：{exc}")

    margin = prev_record.get("margin", 0.0)
    try:
        margin = get_twse_margin(trading_date)
        print(f"3. 融資餘額：{margin}億")
    except Exception as exc:
        print(f"⚠️ 3. 融資餘額尚未更新，保留既有值：{exc}")

    usd = prev_record.get("usd", 0.0)
    try:
        usd = get_usd_twd()
        print(f"4. 美元台幣：{usd}")
    except Exception as exc:
        print(f"⚠️ 4. 美元台幣抓取值略過：{exc}")

    f_oi = int(prev_record.get("f_oi", 0) or 0)
    mtx_retail = float(prev_record.get("mtx_retail", 0.0) or 0.0)
    tmf_retail = float(prev_record.get("tmf_retail", 0.0) or 0.0)
    try:
        f_oi, mtx_retail, tmf_retail = get_taifex_futures_positions(
            trading_date, (f_oi, mtx_retail, tmf_retail)
        )
        print(
            f"5. 期貨籌碼：外資={f_oi}, 小台散戶={mtx_retail}%, 微台散戶={tmf_retail}%"
        )
    except Exception as exc:
        print(f"⚠️ 5. 期貨籌碼抓取值略過：{exc}")

    top5 = int(prev_record.get("top5", 0) or 0)
    top10 = int(prev_record.get("top10", 0) or 0)
    try:
        top5, top10 = get_taifex_large_traders(trading_date, top5, top10)
        print(f"6. 五大/十大：{top5} / {top10}")
    except Exception as exc:
        print(f"⚠️ 6. 五大/十大抓取值略過：{exc}")

    pc_ratio = float(prev_record.get("pc_ratio", 0.0) or 0.0)
    try:
        pc_ratio = get_taifex_pc_ratio(trading_date, pc_ratio)
        print(f"7. P/C比：{pc_ratio}%")
    except Exception as exc:
        print(f"⚠️ 7. P/C比抓取值略過：{exc}")

    f_opt = float(prev_record.get("f_opt", 0.0) or 0.0)
    try:
        f_opt = get_taifex_foreign_options(trading_date, f_opt)
        print(f"8. 外資選擇權：{f_opt} 萬")
    except Exception as exc:
        print(f"⚠️ 8. 外資選擇權抓取值略過：{exc}")

    tsm_adr = prev_record.get("tsm_adr", 0.0)
    tsm_chg = prev_record.get("tsm_chg", 0.0)
    try:
        tsm_adr, tsm_chg = get_tsm_adr()
        print(f"9. 台積電ADR：{tsm_adr} ({tsm_chg})")
    except Exception as exc:
        print(f"⚠️ 9. 台積電ADR抓取值略過：{exc}")

    updated_record = {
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

    merged_map = {item.get("date"): item for item in history if item.get("date")}
    merged_map[trading_date] = updated_record
    new_history = sorted(
        merged_map.values(), key=lambda x: str(x.get("date", "")), reverse=True
    )
    save_history(new_history)
    print(f"✅ 更新完成：{trading_date}；共累積 {len(new_history)} 筆歷史紀錄")


if __name__ == "__main__":
    try:
        get_stock_data()
    except Exception as exc:
        print(f"❌ 更新失敗：{exc}", file=sys.stderr)
        raise
