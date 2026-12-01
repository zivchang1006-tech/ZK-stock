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

TWSE_HOST = "https://" + "://twse.com.tw"
TWSE_OPENAPI_HOST = "https://" + "://twse.com.tw"
TAIFEX_OPENAPI_HOST = "https://" + "://taifex.com.tw"
YAHOO_CHART_HOST = "https://" + "://yahoo.com"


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
        custom_headers["Referer"] = "https://" + "://twse.com.tw/"
    elif "taifex.com.tw" in url:
        custom_headers["Referer"] = "https://" + "://taifex.com.tw/"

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


def get_latest_date_rows(rows: list[dict]) -> list[dict]:
    if not rows:
        return []
    date_keys = ["Date", "日期", "TradingDate", "交易日期"]
    dk = next((k for k in date_keys if k in rows[0]), None)
    if not dk:
        return rows
    latest_date = max(str(r.get(dk, "")).strip() for r in rows)
    return [r for r in rows if str(r.get(dk, "")).strip() == latest_date]


def calc_long_minus_short(row: dict, long_keywords: list[str], short_keywords: list[str]) -> int:
    long_val = None
    short_val = None
    for k, v in row.items():
        ks = str(k)
        if any(w in ks for w in long_keywords):
            long_val = clean_num(v)
        elif any(w in ks for w in short_keywords):
            short_val = clean_num(v)
    if long_val is not None and short_val is not None:
        return int(long_val - short_val)
    return 0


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


def get_taifex_futures_positions() -> tuple[int, float, float]:
    url = f"{TAIFEX_OPENAPI_HOST}/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
    all_rows = request_json(url)
    rows = get_latest_date_rows(all_rows)
    if not rows:
        raise ValueError("TAIFEX 三大法人期貨未平倉 OpenAPI 回傳為空")

    print("🔍 [Step 1] 三大法人期貨第1筆欄位:", list(rows[0].keys()))

    f_oi = 0
    for r in rows:
        name = str(r.get("ContractCode") or r.get("Contract") or r.get("商品名稱") or r.get("契約名稱") or "").strip()
        identity = str(r.get("Identity") or r.get("身分別") or "").strip()
        row_str = f"{name} {identity}"

        is_tx = (name == "TX" or "臺股期貨" in name or "台股期貨" in name) and (
            "小型" not in row_str and "微型" not in row_str and "MTX" not in row_str and "TMF" not in row_str
        )
        if is_tx and "外資" in identity:
            net_oi = None
            for k, v in r.items():
                if any(w in str(k) for w in ["多空淨額未平倉口數", "OpenInterestNetLot", "OpenInterestNetVolume"]):
                    net_oi = int(clean_num(v))
                    break
            if net_oi is None:
                net_oi = calc_long_minus_short(
                    r,
                    long_keywords=["多方未平倉口數", "LongOpenInterestLot", "LongOpenInterestVolume"],
                    short_keywords=["空方未平倉口數", "ShortOpenInterestLot", "ShortOpenInterestVolume"],
                )
            f_oi = net_oi
            print(f"✅ [Step 1] 抓到外資台指期未平倉淨額: {f_oi} 口 (原始列: {r})")
            break

    return f_oi, 0.0, 0.0


def get_taifex_top_traders() -> tuple[int, int]:
    url = f"{TAIFEX_OPENAPI_HOST}/v1/LargeTradersOpenInterestPositionForFutures"
    all_rows = request_json(url)
    rows = get_latest_date_rows(all_rows)
    if not rows:
        raise ValueError("TAIFEX 大額交易人 OpenAPI 回傳為空")

    print("🔍 [Step 2&3] 大額交易人第1筆欄位:", list(rows[0].keys()))

    tx_rows = []
    for r in rows:
        code = str(r.get("ContractCode") or r.get("Contract") or r.get("契約名稱") or r.get("商品名稱") or "").strip()
        if (code == "TX" or "臺股期貨" in code or "台股期貨" in code) and (
            "小型" not in code and "微型" not in code and "MTX" not in code and "TMF" not in code
        ):
            tx_rows.append(r)

    top5 = 0
    top10 = 0
    for r in tx_rows:
        row_str = str(r)
        month = str(r.get("DeliveryMonth") or r.get("到期月份(週別)") or r.get("ContractMonth") or "").strip()
        trader_type = str(r.get("TraderType") or r.get("交易人類別") or r.get("身分別") or "").strip()

        is_specific = "特定" in trader_type or "Specific" in trader_type or "特定" in row_str
        is_all_month = any(m in month for m in ["全部", "All", "ALL", "999999"])

        if not is_specific and is_all_month:
            top5 = calc_long_minus_short(
                r,
                long_keywords=["Top5TradersLongOpenInterest", "前五大交易人買方未沖銷部位數", "前五大買方"],
                short_keywords=["Top5TradersShortOpenInterest", "前五大交易人賣方未沖銷部位數", "前五大賣方"],
            )
            top10 = calc_long_minus_short(
                r,
                long_keywords=["Top10TradersLongOpenInterest", "前十大交易人買方未沖銷部位數", "前十大買方"],
                short_keywords=["Top10TradersShortOpenInterest", "前十大交易人賣方未沖銷部位數", "前十大賣方"],
            )
            print(f"✅ [Step 2&3] 抓到五大淨額={top5} 口, 十大淨額={top10} 口 (原始列: {r})")
            break

    if top5 == 0 and top10 == 0 and tx_rows:
        print("⚠️ [Step 2&3] 未匹配到全部月份列，印出 TX 前兩列供核對:", tx_rows[:2])

    return top5, top10


def get_taifex_pc_ratio() -> float:
    url = f"{TAIFEX_OPENAPI_HOST}/v1/PutCallRatio"
    rows = request_json(url)
    if not rows:
        raise ValueError("TAIFEX PutCallRatio 回傳為空")
    latest = rows[-1]
    val = latest.get("PutCallOpenInterestRatio") or latest.get("買賣權未平倉量比率%") or latest.get("Put/Call Ratio")
    return round(clean_num(val), 2)


def get_taifex_foreign_options_value() -> float:
    url = f"{TAIFEX_OPENAPI_HOST}/v1/MarketDataOfMajorInstitutionalTradersDetailsOfOptionsContractsBytheDate"
rows = get_latest_date_rows(request_json(url))
total_thousand = 0.0
for r in rows:
name = str(r.get("ContractCode") or r.get("商品名稱") or "")
identity = str(r.get("Identity") or r.get("身分別") or "")
if ("臺指選擇權" in name or name == "TXO") and "外資" in identity:
net_val = clean_num(r.get("OpenInterestNetContractValue") or r.get("多空淨額未平倉契約金額"))
total_thousand += net_val
return round(total_thousand / 10, 1)
def get_tsm_adr() -> tuple[float, float]:
url = f"{YAHOO_CHART_HOST}/v8/finance/chart/TSM"
payload = request_json(url, {"range": "5d", "interval": "1d"})
result = payload["chart"]["result"][0]
meta = result.get("meta", {})
price = meta.get("regularMarketPrice")
previous = meta.get("chartPreviousClose") or meta.get("previousClose")
if price is None or previous is None:
closes = [v for v in result["indicators"]["quote"][0]["close"] if v is not None]
price, previous = closes[-1], closes[-2]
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
foreign, trust, dealer = get_twse_institutional_amounts(trading_date)
print(f"2. 三大法人：外資={foreign}, 投信={trust}, 自營={dealer}")
margin = get_twse_margin(trading_date)
print(f"3. 融資餘額：{margin}億")
usd = get_usd_twd()
print(f"4. 美元台幣：{usd}")
f_oi, mtx_retail, tmf_retail = get_taifex_futures_positions()
print(f"5. 期貨籌碼：外資={f_oi}, 小台散戶={mtx_retail}%, 微台散戶={tmf_retail}%")
top5, top10 = get_taifex_top_traders()
print(f"6. 五大/十大：{top5} / {top10}")
pc_ratio = get_taifex_pc_ratio()
print(f"7. P/C比：{pc_ratio}%")
f_opt = get_taifex_foreign_options_value()
print(f"8. 外資選擇權：{f_opt}萬")
tsm_adr, tsm_chg = get_tsm_adr()
print(f"9. 台積電ADR：{tsm_adr} ({tsm_chg})")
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
if name == "main":
try:
get_stock_data()
except Exception as exc:
print(f"❌ 更新失敗：{exc}", file=sys.stderr)
raise
