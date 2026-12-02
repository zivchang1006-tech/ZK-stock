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


def filter_rows_by_target_date(rows: list[dict], target_ymd: str) -> tuple[list[dict], str]:
    dated_rows = []
    for r in rows:
        d_raw = r.get("Date") or r.get("日期") or r.get("交易日期") or ""
        d_norm = normalize_ymd(d_raw)
        if d_norm:
            dated_rows.append((d_norm, r))

    if not dated_rows:
        return rows, target_ymd

    exact_matches = [r for d_norm, r in dated_rows if d_norm == target_ymd]
    if exact_matches:
        return exact_matches, target_ymd

    latest_date = max(d_norm for d_norm, _ in dated_rows)
    return [r for d_norm, r in dated_rows if d_norm == latest_date], latest_date


def get_taifex_futures_positions(trading_date: str) -> tuple[int, float, float]:
    target_ymd = normalize_ymd(trading_date)
    url = f"{TAIFEX_OPENAPI_HOST}/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
    raw_rows = request_json(url)
    if not raw_rows:
        raise ValueError("TAIFEX 三大法人期貨未平倉 OpenAPI 回傳為空")

    rows, used_date = filter_rows_by_target_date(raw_rows, target_ymd)
    if used_date != target_ymd:
        print(f"⚠️ 三大法人期貨尚無 {target_ymd}，使用 {used_date}")

    f_oi = 0
    mtx_inst_net = 0
    tmf_inst_net = 0
    found_f_oi = False

    for r in rows:
        code = str(r.get("ContractCode") or r.get("契約") or "").strip()
        item = str(r.get("Item") or r.get("身分別") or "").strip()
        net_val = extract_open_interest_net(r)

        is_tx = (code == "TX" or "臺股期貨" in code or "台股期貨" in code)
        is_mtx = (code == "MTX" or "小型臺指" in code or "小型台指" in code)
        is_tmf = (code == "TMF" or "微型臺指" in code or "微型台指" in code)

        if is_tx and ("外資" in item or "Foreign" in item) and not found_f_oi:
            f_oi = net_val
            found_f_oi = True
        elif is_mtx:
            mtx_inst_net += net_val
        elif is_tmf:
            tmf_inst_net += net_val

    daily_url = f"{TAIFEX_OPENAPI_HOST}/v1/DailyMarketReportFut"
    daily_raw_rows = request_json(daily_url)
    daily_rows, daily_used_date = filter_rows_by_target_date(daily_raw_rows, target_ymd)
    if daily_used_date != target_ymd:
        print(f"⚠️ 期貨每日行情尚無 {target_ymd}，使用 {daily_used_date}")

    mtx_total_oi = tmf_total_oi = 0
    for r in daily_rows:
        session = str(r.get("TradingSession") or r.get("交易時段") or "").strip()
        if "盤後" in session or "After" in session:
            continue

        contract = str(r.get("Contract") or r.get("契約") or "").strip()
        oi_val = int(clean_num(r.get("OpenInterest") or r.get("未沖銷契約量") or r.get("未平倉量")))

        if contract == "MTX" or "小型臺指" in contract or "小型台指" in contract:
            mtx_total_oi += oi_val
        elif contract == "TMF" or "微型臺指" in contract or "微型台指" in contract:
            tmf_total_oi += oi_val

    mtx_retail = round((-mtx_inst_net / mtx_total_oi) * 100, 2) if mtx_total_oi > 0 else 0.0
    tmf_retail = round((-tmf_inst_net / tmf_total_oi) * 100, 2) if tmf_total_oi > 0 else 0.0
    return f_oi, mtx_retail, tmf_retail


def get_taifex_top_traders(trading_date: str) -> tuple[int, int]:
    """
    嘗試期交所大額交易人查詢頁 GET/POST；若網頁結構改版或尚未公布則印出提示並回傳 0, 0，
    方便後續於儀表板「手動補登 / 微調數據」填入玩股網或財經M平方數值。
    """
    url = "https://www.taifex.com.tw/cht/3/largeTraderFutQry"
    query_date = trading_date.replace("-", "/")
    headers = {
        "Referer": url,
        "Origin": "https://www.taifex.com.tw",
        "Content-Type": "application/x-www-form-urlencoded",
    }

    SESSION.get(url, timeout=20)
    payload = {
        "queryStartDate": query_date,
        "queryEndDate": query_date,
        "commodityId": "TXF",
    }
    resp = SESSION.post(url, data=payload, headers=headers, timeout=30)
    resp.raise_for_status()
    resp.encoding = "utf-8"

    soup = BeautifulSoup(resp.text, "html.parser")
    for tr in soup.select("table tr"):
        cells = [td.get_text(" ", strip=True) for td in tr.select("th, td")]
        joined = " ".join(cells)
        if ("臺股期貨" in joined or "台股期貨" in joined) and ("所有契約" not in joined and "全部" not in joined):
            nums = []
            for cell in cells:
                cleaned = cell.replace(",", "").replace("%", "").strip()
                if cleaned.isdigit() and len(cleaned) == 6 and cleaned.startswith("20"):
                    continue
                try:
                    nums.append(float(cleaned))
                except ValueError:
                    continue
            if len(nums) >= 8:
                top5 = int(round(nums[0] - nums[2]))
                top10 = int(round(nums[4] - nums[6]))
                if top5 != 0 or top10 != 0:
                    return top5, top10

    print(f"⚠️ ({trading_date}) 大額交易人自動抓取無有效資料，維持 0（可於網頁手動補登）")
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

    history = load_history()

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
        f_oi, mtx_retail, tmf_retail = get_taifex_futures_positions(trading_date)
        print(f"5. 期貨籌碼：外資={f_oi}, 小台散戶={mtx_retail}%, 微台散戶={tmf_retail}%")
    except Exception as exc:
        print(f"⚠️ 5. 期貨籌碼抓取值略過：{exc}")

    top5 = top10 = 0
    try:
        top5, top10 = get_taifex_top_traders(trading_date)
        print(f"6. 五大/十大：{top5} / {top10}")
    except Exception as exc:
        print(f"⚠️ 6. 五大/十大抓取值略過：{exc}")

    pc_ratio = 0.0
    try:
        pc_ratio = get_taifex_pc_ratio()
        print(f"7. P/C比：{pc_ratio}%")
    except Exception as exc:
        print(f"⚠️ 7. P/C比抓取值略過：{exc}")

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
        "f_opt": 0.0,
        "mtx_retail": mtx_retail,
        "tmf_retail": tmf_retail,
        "tsm_adr": tsm_adr,
        "tsm_chg": tsm_chg,
    }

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
