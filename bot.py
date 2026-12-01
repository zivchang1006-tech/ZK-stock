import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
import requests

TW_TZ = timezone(timedelta(hours=8))
DATA_FILE = Path("data.json")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
}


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


def request_json(url: str, params: dict = None):
    resp = requests.get(url, params=params, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    return resp.json()


def get_twse_index_and_volume() -> tuple[str, float, float]:
    """取得最新交易日、加權指數收盤及成交金額(億)。"""
    data = request_json("https://twse.com.tw", {"response": "json"})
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
    """取得三大法人現貨買賣超(億)。"""
    ymd = trading_date.replace("-", "")
    data = request_json("https://twse.com.tw", {"response": "json", "dayDate": ymd, "type": "day"})
    rows = data.get("data") or []
    if not rows:
        raise ValueError(f"TWSE BFI82U ({trading_date}) 三大法人資料尚未公布或為空")

    foreign = trust = dealer = 0.0
    for r in rows:
        name = r[0].strip()
        diff_yi = clean_num(r[3]) / 100_000_000
        if "外資及陸資(不含外資自營商)" in name or "外資自營商" in name:
            foreign += diff_yi
        elif "投信" in name:
            trust += diff_yi
        elif "自營商" in name:
            dealer += diff_yi
    return round(foreign, 2), round(trust, 2), round(dealer, 2)


def get_twse_margin(trading_date: str) -> float:
    """取得大盤融資餘額(億)。"""
    ymd = trading_date.replace("-", "")
    data = request_json("https://twse.com.tw", {"response": "json", "date": ymd, "selectType": "MS"})
    tables = data.get("tables") or []
    for tbl in tables:
        for r in tbl.get("data") or []:
            if "融資金額" in str(r[0]):
                # 單位為千元，除以 100,000 轉為億元
                return round(clean_num(r[5]) / 100_000, 1)
    raise ValueError(f"TWSE MI_MARGN ({trading_date}) 找不到融資金額欄位")


def get_usd_twd() -> float:
    """取得美元兌台幣匯率。"""
    payload = request_json("https://yahoo.com", {"range": "5d", "interval": "1d"})
    meta = payload["chart"]["result"][0]["meta"]
    price = meta.get("regularMarketPrice") or meta.get("previousClose")
    if not price:
        raise ValueError("Yahoo Finance 無法取得 USD/TWD 匯率")
    return round(float(price), 3)


def get_taifex_futures_positions() -> tuple[int, float, float]:
    """取得外資台指期淨未平倉、小台與微台散戶多空比(%)。"""
    rows = request_json("https://taifex.com.tw")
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

    # 取得全市場未平倉口數計算散戶比例
    daily_rows = request_json("https://taifex.com.tw")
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
    """取得台指期五大及十大交易人淨未平倉口數。"""
    rows = request_json("https://taifex.com.tw")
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


def get_taifex_pc_ratio() -> float:
    """取得臺指選擇權 Put/Call 未平倉比(%)。"""
    rows = request_json("https://taifex.com.tw")
    if not rows:
        raise ValueError("TAIFEX PutCallRatio 回傳為空")
    latest = rows[-1]
    val = latest.get("PutCallOpenInterestRatio") or latest.get("買賣權未平倉量比率%") or latest.get("Put/Call Ratio")
    return round(clean_num(val), 2)


def get_taifex_foreign_options_value() -> float:
    """取得外資臺指選擇權淨未平倉契約金額(萬元)。"""
    rows = request_json("https://taifex.com.tw")
    total_thousand = 0.0
    for r in rows:
        name = str(r.get("ContractCode") or r.get("商品名稱") or "")
        identity = str(r.get("Identity") or r.get("身分別") or "")
        if ("臺指選擇權" in name or name == "TXO") and "外資" in identity:
            net_val = clean_num(r.get("OpenInterestNetContractValue") or r.get("多空淨額未平倉契約金額"))
            total_thousand += net_val
    return round(total_thousand / 10, 1)


def get_tsm_adr() -> tuple[float, float]:
    """取得台積電 ADR 最新價格及漲跌價差。"""
    payload = request_json("https://yahoo.com", {"range": "5d", "interval": "1d"})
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
    foreign, trust, dealer = get_twse_institutional_amounts(trading_date)
    margin = get_twse_margin(trading_date)
    usd = get_usd_twd()
    f_oi, mtx_retail, tmf_retail = get_taifex_futures_positions()
    top5, top10 = get_taifex_top_traders()
    pc_ratio = get_taifex_pc_ratio()
    f_opt = get_taifex_foreign_options_value()
    tsm_adr, tsm_chg = get_tsm_adr()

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
    # 移除同日舊資料與測試假資料，將最新交易日插入最上方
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
