#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
台股盤後籌碼自動抓取腳本
- 現貨：證交所 TWSE
- 期貨／選擇權：期交所 OpenAPI 優先
- 若期交所尚未更新：改抓 FinMind API 當備援
- 抓不到的欄位寫 0，不沿用前一日

環境變數（可選）：
  FINMIND_TOKEN  FinMind API token（免費註冊即可提高額度）
                 https://finmindtrade.com/analysis/#/data/api

用法：
  python bot.py
  會讀寫同目錄的 data.json
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

# ───────────────────────── 基本設定 ─────────────────────────
TW_TZ = timezone(timedelta(hours=8))
DATA_FILE = Path("data.json")
BACKUP_FILE = Path("data_backup.json")

SESSION = requests.Session()
SESSION.headers.update(
    {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "Connection": "keep-alive",
    }
)

TWSE_HOST = "https://www.twse.com.tw"
TAIFEX_OPENAPI = "https://openapi.taifex.com.tw"
FINMIND_API = "https://api.finmindtrade.com/api/v4/data"
YAHOO_CHART = "https://query1.finance.yahoo.com"

# 可選：從環境變數讀 FinMind token
FINMIND_TOKEN = os.environ.get("FINMIND_TOKEN", "").strip()


# ───────────────────────── 工具函式 ─────────────────────────
def now_tw() -> datetime:
    return datetime.now(TW_TZ)


def today_iso() -> str:
    return now_tw().strftime("%Y-%m-%d")


def clean_num(val: Any) -> float:
    if val is None:
        return 0.0
    s = str(val).replace(",", "").replace("%", "").replace("+", "").strip()
    if s in ("", "-", "--", "X", "除息", "除權", "nan", "None"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def normalize_ymd(s: str) -> str:
    """各種日期字串 → YYYY-MM-DD"""
    s = str(s).strip().replace("/", "-")
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    # 民國年 115/12/09
    m = re.match(r"^(\d{2,3})[/-](\d{1,2})[/-](\d{1,2})", s)
    if m:
        y = int(m.group(1)) + 1911
        return f"{y:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return s


def request_json(
    url: str,
    params: dict = None,
    headers: dict = None,
    retries: int = 3,
    delay: float = 2.0,
) -> Any:
    last_err = None
    hdrs = {}
    if "twse.com.tw" in url:
        hdrs["Referer"] = "https://www.twse.com.tw/"
    elif "taifex.com.tw" in url:
        hdrs["Referer"] = "https://www.taifex.com.tw/"
        hdrs["Origin"] = "https://www.taifex.com.tw"
    if headers:
        hdrs.update(headers)

    for attempt in range(1, retries + 1):
        try:
            r = SESSION.get(url, params=params, headers=hdrs, timeout=35)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(delay * attempt)
    print(f"  ⚠️ 請求失敗 {url}: {last_err}")
    return None


def finmind_get(dataset: str, data_id: str, start_date: str, end_date: str = None) -> List[dict]:
    """呼叫 FinMind API，回傳 data 陣列（失敗回傳 []）"""
    params = {
        "dataset": dataset,
        "data_id": data_id,
        "start_date": start_date,
        "end_date": end_date or start_date,
    }
    headers = {}
    if FINMIND_TOKEN:
        headers["Authorization"] = f"Bearer {FINMIND_TOKEN}"
        params["token"] = FINMIND_TOKEN

    raw = request_json(FINMIND_API, params=params, headers=headers, retries=2)
    if not isinstance(raw, dict):
        return []
    if raw.get("msg") not in ("success", "Success", None) and raw.get("status") not in (200, None):
        # free 方案限制訊息
        msg = raw.get("msg") or raw.get("message") or ""
        if msg and "level" in str(msg).lower():
            print(f"  ⚠️ FinMind 權限不足 ({dataset}/{data_id}): {msg}")
        return []
    data = raw.get("data") or []
    return data if isinstance(data, list) else []


# ───────────────────────── 現貨：證交所 ─────────────────────────
def fetch_twse_index_volume(date_iso: str = "") -> Tuple[Optional[str], float, float]:
    """回傳指定日（或最新日）的 (date_iso, index, volume_億)。找不到則指數/量為 0。"""
    data = request_json(
        f"{TWSE_HOST}/rwd/zh/afterTrading/FMTQIK",
        params={"response": "json"},
    )
    rows = (data or {}).get("data") or []
    parsed = []
    for row in rows:
        try:
            d = normalize_ymd(row[0])
            vol = clean_num(row[2]) / 1e8
            idx = clean_num(row[4])
            if idx > 0:
                parsed.append((d, idx, round(vol, 1)))
        except Exception:
            continue
    if not parsed:
        return None, 0.0, 0.0
    if date_iso:
        for d, idx, vol in parsed:
            if d == date_iso:
                return d, idx, vol
        return date_iso, 0.0, 0.0
    d, idx, vol = parsed[-1]
    return d, idx, vol


def fetch_twse_institutional(date_iso: str) -> Tuple[float, float, float]:
    """外資 / 投信 / 自營商 現貨買賣超（億）"""
    ymd = date_iso.replace("-", "")
    data = request_json(
        f"{TWSE_HOST}/rwd/zh/fund/BFI82U",
        params={"response": "json", "dayDate": ymd, "type": "day"},
    )
    foreign = trust = dealer = 0.0
    for row in (data or {}).get("data") or []:
        name = str(row[0])
        if "合計" in name:
            continue
        diff = clean_num(row[3]) / 1e8
        # 「外資及陸資(不含外資自營商)」含有「自營」字樣，不能用「自營」排除外資
        if "外資自營商" in name:
            continue
        if name.startswith("自營商"):
            dealer += diff
        elif "投信" in name:
            trust += diff
        elif "外資" in name:
            foreign += diff
    return round(foreign, 2), round(trust, 2), round(dealer, 2)


def fetch_twse_margin(date_iso: str) -> float:
    """融資餘額（億）"""
    ymd = date_iso.replace("-", "")
    data = request_json(
        f"{TWSE_HOST}/rwd/zh/marginTrading/MI_MARGN",
        params={"response": "json", "date": ymd, "selectType": "MS"},
    )
    for tbl in (data or {}).get("tables") or []:
        for row in tbl.get("data") or []:
            if "融資金額" in str(row[0]):
                # 餘額通常在最後一欄，單位仟元 → 億 = /1e5
                return round(clean_num(row[-1]) / 1e5, 2)
    return 0.0


# ───────────────────────── 匯率 / 台積電 ADR ─────────────────────────
def _yahoo_daily_closes(symbol: str, range_: str = "15d") -> List[Tuple[str, float]]:
    data = request_json(
        f"{YAHOO_CHART}/v8/finance/chart/{symbol}",
        params={"interval": "1d", "range": range_},
    )
    out = []
    try:
        result = data["chart"]["result"][0]
        ts = result["timestamp"]
        closes = result["indicators"]["quote"][0]["close"]
        for t, c in zip(ts, closes):
            if c is None:
                continue
            d = datetime.fromtimestamp(int(t), tz=timezone.utc).strftime("%Y-%m-%d")
            out.append((d, float(c)))
    except Exception:
        pass
    return out


def fetch_usd_twd(date_iso: str = "") -> float:
    bars = _yahoo_daily_closes("TWD=X", "10d")
    if date_iso:
        for d, c in bars:
            if d == date_iso:
                return round(c, 3)
        return 0.0
    return round(bars[-1][1], 3) if bars else 0.0


def fetch_tsm_adr(date_iso: str = "") -> Tuple[float, float, float]:
    """台積電 ADR。台灣交易日 D 對應「日期早於 D」的最近一個美股收盤。"""
    bars = _yahoo_daily_closes("TSM", "20d")
    if not bars:
        return 0.0, 0.0, 0.0
    if date_iso:
        usable = [(d, c) for d, c in bars if d < date_iso]
    else:
        usable = bars
    if not usable:
        return 0.0, 0.0, 0.0
    price = usable[-1][1]
    prev = usable[-2][1] if len(usable) >= 2 else 0.0
    chg = round(price - prev, 2) if prev else 0.0
    pct = round((chg / prev) * 100, 2) if prev else 0.0
    return round(price, 2), chg, pct


# ───────────────────────── 期貨：期交所 OpenAPI ─────────────────────────
def _taifex_inst_rows() -> List[dict]:
    return (
        request_json(
            f"{TAIFEX_OPENAPI}/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
        )
        or []
    )


def _match_date(row_date: str, target_iso: str) -> bool:
    return normalize_ymd(row_date) == target_iso


def fetch_taifex_foreign_oi(date_iso: str) -> Optional[int]:
    """外資台指期（大台）淨未平倉口數，找不到回傳 None"""
    rows = _taifex_inst_rows()
    for row in rows:
        if not _match_date(str(row.get("Date", "")), date_iso):
            continue
        code = str(row.get("ContractCode") or row.get("Name") or "")
        item = str(row.get("Item") or "")
        if ("臺股期貨" in code or code in ("TX", "TXF")) and "外資" in item:
            # OpenInterest(Net) 或 多空未平倉口數淨額
            for key in (
                "OpenInterest(Net)",
                "OpenInterestNet",
                "多空未平倉口數淨額",
                "OpenInterest",
            ):
                if key in row and str(row[key]).strip() not in ("", "-"):
                    return int(clean_num(row[key]))
            # 自己算 long - short
            long_v = clean_num(
                row.get("OpenInterest(Long)")
                or row.get("多方未平倉口數")
                or 0
            )
            short_v = clean_num(
                row.get("OpenInterest(Short)")
                or row.get("空方未平倉口數")
                or 0
            )
            if long_v or short_v:
                return int(long_v - short_v)
    return None


def fetch_taifex_retail(date_iso: str) -> Tuple[Optional[float], Optional[float]]:
    """
    小台 / 微台 散戶多空比（%）
    公式：-(三大法人淨未平倉) / 全市場未平倉 * 100
    """
    rows = _taifex_inst_rows()
    # 依商品彙總法人淨 OI 與（若有）全市場 OI
    inst_net = {"MTX": 0.0, "TMF": 0.0}
    # 有些 API 沒給全市場 OI，需另抓 DailyMarketReport
    found_date = False
    for row in rows:
        if not _match_date(str(row.get("Date", "")), date_iso):
            continue
        found_date = True
        code = str(row.get("ContractCode") or "")
        item = str(row.get("Item") or "")
        if item not in ("外資及陸資", "外資", "投信", "自營商"):
            continue
        long_v = clean_num(row.get("OpenInterest(Long)") or row.get("多方未平倉口數") or 0)
        short_v = clean_num(row.get("OpenInterest(Short)") or row.get("空方未平倉口數") or 0)
        net = long_v - short_v
        if "小台" in code or code in ("MTX", "MXF"):
            inst_net["MTX"] += net
        elif "微型台指" in code or "微台" in code or code == "TMF":
            inst_net["TMF"] += net

    if not found_date:
        return None, None

    # 全市場未平倉：從 DailyMarketReportFut 加總
    total_oi = {"MTX": 0.0, "TMF": 0.0}
    daily = request_json(f"{TAIFEX_OPENAPI}/v1/DailyMarketReportFut") or []
    for row in daily:
        # 欄位名稱各版本可能不同
        d = str(row.get("Date") or row.get("TradingDate") or "")
        if d and not _match_date(d, date_iso):
            continue
        name = str(row.get("Contract") or row.get("ContractName") or row.get("商品名稱") or "")
        oi = clean_num(
            row.get("OpenInterest")
            or row.get("未平倉合約數")
            or row.get("Open Interest")
            or 0
        )
        if "小型臺指" in name or "小台" in name or name.startswith("MTX"):
            total_oi["MTX"] += oi
        elif "微型臺指" in name or "微台" in name or name.startswith("TMF"):
            total_oi["TMF"] += oi

    def ratio(net: float, total: float) -> Optional[float]:
        if total <= 0:
            return None
        return round((-net / total) * 100, 2)

    return ratio(inst_net["MTX"], total_oi["MTX"]), ratio(inst_net["TMF"], total_oi["TMF"])


def fetch_taifex_pc_ratio(date_iso: str) -> Optional[float]:
    """P/C 成交量比 %"""
    rows = request_json(f"{TAIFEX_OPENAPI}/v1/PutCallRatio") or []
    for row in rows:
        if _match_date(str(row.get("Date", "")), date_iso):
            v = clean_num(row.get("PutCallVolumeRatio%") or row.get("PutCallVolumeRatio"))
            if v > 0:
                return round(v, 2)
    return None


def fetch_taifex_top_traders(date_iso: str) -> Tuple[Optional[int], Optional[int]]:
    """近月台指期 前五大 / 前十大 淨部位"""
    rows = request_json(f"{TAIFEX_OPENAPI}/v1/OpenInterestOfLargeTradersFutures") or []
    top5 = top10 = None
    for row in rows:
        if not _match_date(str(row.get("Date", "")), date_iso):
            continue
        contract = str(row.get("Contract") or row.get("ContractName") or "")
        # 只要臺股期貨
        if not any(x in contract for x in ("TX", "臺股", "台指")):
            continue
        # 近月 / 全部月份：優先近月
        month = str(row.get("SettlementMonth") or row.get("ContractMonth(Week)") or "")
        trader_type = str(row.get("TypeOfTraders") or "")
        # TypeOfTraders: 0=全部交易人, 1=特定法人
        if trader_type not in ("0", "全部交易人", ""):
            continue
        buy5 = clean_num(row.get("Top5Buy") or 0)
        sell5 = clean_num(row.get("Top5Sell") or 0)
        buy10 = clean_num(row.get("Top10Buy") or 0)
        sell10 = clean_num(row.get("Top10Sell") or 0)
        # 近月優先
        is_near = ("W" not in month)  # 粗略
        if top5 is None or is_near:
            top5 = int(buy5 - sell5)
            top10 = int(buy10 - sell10)
    return top5, top10


def fetch_taifex_foreign_opt(date_iso: str) -> Optional[float]:
    """外資選擇權淨未平倉（買權淨 + 賣權淨）/ 10000 → 萬口"""
    rows = (
        request_json(
            f"{TAIFEX_OPENAPI}/v1/MarketDataOfMajorInstitutionalTradersDetailsOfOptionsContractsBytheDate"
        )
        or []
    )
    call_net = put_net = 0.0
    found = False
    for row in rows:
        if not _match_date(str(row.get("Date", "")), date_iso):
            continue
        item = str(row.get("Item") or "")
        if "外資" not in item:
            continue
        found = True
        # 可能有 Call/Put 分開的列
        cp = str(row.get("CallPut") or row.get("買賣權") or row.get("ContractName") or "")
        long_v = clean_num(row.get("OpenInterest(Long)") or row.get("多方未平倉口數") or 0)
        short_v = clean_num(row.get("OpenInterest(Short)") or row.get("空方未平倉口數") or 0)
        net = long_v - short_v
        if "賣" in cp or "Put" in cp or "put" in cp:
            put_net += net
        else:
            call_net += net
    if not found:
        return None
    return round((call_net + put_net) / 10000.0, 2)


# ───────────────────────── 備援：FinMind ─────────────────────────
def fetch_finmind_foreign_oi(date_iso: str) -> Optional[int]:
    rows = finmind_get("TaiwanFuturesInstitutionalInvestors", "TX", date_iso, date_iso)
    for row in rows:
        if str(row.get("institutional_investors", "")) in ("外資", "外資及陸資"):
            long_v = clean_num(row.get("long_open_interest_balance_volume"))
            short_v = clean_num(row.get("short_open_interest_balance_volume"))
            return int(long_v - short_v)
    return None


def fetch_finmind_retail(date_iso: str) -> Tuple[Optional[float], Optional[float]]:
    """
    用 FinMind 三大法人 OI 推算散戶多空比。
    全市場未平倉優先用「三大法人多方OI + 空方OI 的平均 * 2 不準」，
    改用：散戶淨 = -法人淨；若能從其他來源拿 total 更好。
    這裡用「法人多單合計 + 法人空單合計」的最大值當近似全市場
    （實際上全市場 OI = max(全部多方, 全部空方)，而全部多方 = 法人多方 + 散戶多方）。
    更精準做法：全市場 OI ≈ 法人多方 + 法人空方 的「較大邊」不正確。
    正確：全市場 OI = 所有多方合計 = 法人多方 + 散戶多方。
    我們只有法人，沒有散戶，所以需要 total OI。

    改用經驗算法與 Acai 對齊：
      retail_ratio = -inst_net / (inst_long + inst_short + abs(inst_net)) * 100  ← 仍偏差
    實際上官方 total OI 常接近 法人多+散戶多。

    實務上 FinMind 沒給 total OI 時，若 MTX/TMF 法人資料存在，
    我們改從「散戶多空比常見公式」需要 total。
    若算不出準確值就回傳 None，不要亂填。
    """
    def inst_net_and_long_short(data_id: str) -> Tuple[Optional[float], float, float]:
        rows = finmind_get("TaiwanFuturesInstitutionalInvestors", data_id, date_iso, date_iso)
        if not rows:
            return None, 0.0, 0.0
        net = long_sum = short_sum = 0.0
        for row in rows:
            lv = clean_num(row.get("long_open_interest_balance_volume"))
            sv = clean_num(row.get("short_open_interest_balance_volume"))
            long_sum += lv
            short_sum += sv
            net += lv - sv
        return net, long_sum, short_sum

    # 全市場未平倉：期交所 Daily 在 FinMind 的 open_interest 常為 0，
    # 改用「法人多單 + 法人空單」不正確。
    # 改策略：若有 TAIFEX daily 已失敗，用「散戶多空比 = -net / (long+short - abs(net)/2)」近似不穩。
    # 最穩：只在能拿到合理 total 時計算。
    # 參考市場慣用：total_oi ≈ 前一交易日量級，但這不適合自動化。
    #
    # 這裡改用：從 FinMind 法人資料 + 假設
    # 全市場 OI = 法人多方合計 + 法人空方合計 - 法人淨的絕對值？仍錯。
    #
    # 正確身份恒等式：
    #   全市場多方 OI = 法人多方 + 散戶多方
    #   全市場空方 OI = 法人空方 + 散戶空方
    #   全市場 OI = 全市場多方 = 全市場空方
    #   散戶淨 = 散戶多 - 散戶空 = - 法人淨
    #   散戶多空比 = 散戶淨 / 全市場 OI
    # 所以一定要全市場 OI。
    #
    # 嘗試用 TAIFEX OpenAPI daily 再抓一次；失敗則回 None。
    daily = request_json(f"{TAIFEX_OPENAPI}/v1/DailyMarketReportFut") or []
    total = {"MTX": 0.0, "TMF": 0.0}
    for row in daily:
        d = str(row.get("Date") or row.get("TradingDate") or "")
        if d and not _match_date(d, date_iso):
            continue
        name = str(row.get("Contract") or row.get("ContractName") or row.get("商品名稱") or "")
        oi = clean_num(row.get("OpenInterest") or row.get("未平倉合約數") or 0)
        if "小型臺指" in name or "小台" in name or "MTX" in name:
            total["MTX"] += oi
        elif "微型臺指" in name or "微台" in name or "TMF" in name:
            total["TMF"] += oi

    mtx_net, _, _ = inst_net_and_long_short("MTX")
    tmf_net, _, _ = inst_net_and_long_short("TMF")

    def ratio(net: Optional[float], tot: float) -> Optional[float]:
        if net is None or tot <= 0:
            return None
        return round((-net / tot) * 100, 2)

    # 若 daily OI 仍為 0，用「法人 long+short」當下限推估（會低估 total → 高估比例），
    # 僅在完全沒有 total 時啟用，並標記不穩；實務上 12/09 TAIFEX daily 可能也延遲。
    # 改為：若 total 為 0，回傳 None，讓呼叫端保留舊值或人工補。
    return ratio(mtx_net, total["MTX"]), ratio(tmf_net, total["TMF"])


def fetch_retail_ratio(date_iso: str) -> Tuple[float, float]:
    """小台/微台散戶多空比 = -法人淨未平倉 / 全市場未平倉。資料不足就回 0。"""
    total = _market_oi(date_iso)
    out = []
    for code in ("MTX", "TMF"):
        net = _inst_net_from_finmind(date_iso, code)
        if net is None or total.get(code, 0) <= 0:
            print(f"  ⚠️ {code} 散戶比資料不足，寫 0")
            out.append(0.0)
        else:
            out.append(round((-net / total[code]) * 100, 2))
    return out[0], out[1]


def _inst_net_from_finmind(date_iso: str, data_id: str) -> Optional[float]:
    rows = finmind_get("TaiwanFuturesInstitutionalInvestors", data_id, date_iso, date_iso)
    if not rows:
        return None
    net = 0.0
    for row in rows:
        net += clean_num(row.get("long_open_interest_balance_volume")) - clean_num(
            row.get("short_open_interest_balance_volume")
        )
    return net


def _market_oi(date_iso: str) -> Dict[str, float]:
    daily = request_json(f"{TAIFEX_OPENAPI}/v1/DailyMarketReportFut") or []
    total = {"MTX": 0.0, "TMF": 0.0}
    for row in daily:
        if not _match_date(str(row.get("Date") or ""), date_iso):
            continue
        if str(row.get("TradingSession") or "") not in ("一般", ""):
            continue
        contract = str(row.get("Contract") or "")
        oi = clean_num(row.get("OpenInterest") or 0)
        if contract in total and oi > 0:
            total[contract] += oi
    return total


def fetch_finmind_retail_approx(date_iso: str) -> Tuple[Optional[float], Optional[float]]:
    return fetch_retail_ratio(date_iso)


def fetch_finmind_foreign_opt(date_iso: str) -> Optional[float]:
    rows = finmind_get("TaiwanOptionInstitutionalInvestors", "TXO", date_iso, date_iso)
    if not rows:
        return None
    call_net = put_net = 0.0
    for row in rows:
        if str(row.get("institutional_investors", "")) not in ("外資", "外資及陸資"):
            continue
        lv = clean_num(row.get("long_open_interest_balance_volume"))
        sv = clean_num(row.get("short_open_interest_balance_volume"))
        net = lv - sv
        cp = str(row.get("call_put") or "")
        if "賣" in cp:
            put_net += net
        else:
            call_net += net
    return round((call_net + put_net) / 10000.0, 2)


# ───────────────────────── 合併抓取 ─────────────────────────
def merge_keep(old: dict, new: dict, fields: List[str]) -> dict:
    """new 有有效值才覆蓋；0 且 old 非 0 時保留 old（避免 API 空窗寫 0）"""
    out = dict(old)
    for f in fields:
        if f not in new:
            continue
        nv = new[f]
        ov = old.get(f)
        # 允許合法的 0（例如真正持平），但若新值是 0 且舊值明顯有資料，多數期貨欄位視為缺值
        if f in (
            "f_oi",
            "top5",
            "top10",
            "pc_ratio",
            "f_opt",
            "mtx_retail",
            "tmf_retail",
        ):
            if nv is None:
                continue
            if nv == 0 and ov not in (None, 0, 0.0, "0"):
                # 可能是 API 空窗，保留舊值
                continue
            out[f] = nv
        else:
            if nv is None:
                continue
            out[f] = nv
    return out


def fetch_all_for_date(date_iso: str, prev_row: Optional[dict] = None) -> dict:
    print(f"\n抓取日期：{date_iso}")
    row: Dict[str, Any] = {
        "date": date_iso,
        "update_time": now_tw().strftime("%Y-%m-%d %H:%M"),
    }

    d, idx, vol = fetch_twse_index_volume(date_iso)
    row["index"] = idx
    row["vol"] = vol
    print(f"  1. 大盤：指數={idx}, 量={vol}億")

    foreign, trust, dealer = fetch_twse_institutional(date_iso)
    row["foreign"] = foreign
    row["trust"] = trust
    row["dealer"] = dealer
    print(f"  2. 三大法人：外資={foreign}, 投信={trust}, 自營={dealer}")

    margin = fetch_twse_margin(date_iso)
    row["margin"] = margin
    print(f"  3. 融資餘額：{margin}億")

    usd = fetch_usd_twd(date_iso)
    row["usd"] = usd
    print(f"  4. 美元台幣：{usd}")

    f_oi = fetch_taifex_foreign_oi(date_iso)
    src = "TAIFEX"
    if f_oi is None:
        f_oi = fetch_finmind_foreign_oi(date_iso)
        src = "FinMind" if f_oi is not None else "無資料→0"
    row["f_oi"] = int(f_oi or 0)
    print(f"  5. 外資期未平倉：{row['f_oi']}（{src}）")

    mtx, tmf = fetch_retail_ratio(date_iso)
    row["mtx_retail"] = float(mtx or 0)
    row["tmf_retail"] = float(tmf or 0)
    print(f"  6. 散戶比：小台={row['mtx_retail']}%, 微台={row['tmf_retail']}%")

    top5, top10 = fetch_taifex_top_traders(date_iso)
    row["top5"] = int(top5 or 0)
    row["top10"] = int(top10 or 0)
    if top5 is None:
        print("  ⚠️ 大額交易人尚無資料，寫 0")
    print(f"  7. 五大/十大：{row['top5']} / {row['top10']}")

    pc = fetch_taifex_pc_ratio(date_iso)
    row["pc_ratio"] = float(pc or 0)
    if pc is None:
        print("  ⚠️ P/C 比尚無資料，寫 0")
    print(f"  8. P/C比：{row['pc_ratio']}%")

    f_opt = fetch_taifex_foreign_opt(date_iso)
    src = "TAIFEX"
    if f_opt is None:
        f_opt = fetch_finmind_foreign_opt(date_iso)
        src = "FinMind" if f_opt is not None else "無資料→0"
    row["f_opt"] = float(f_opt or 0)
    print(f"  9. 外資選擇權：{row['f_opt']} 萬（{src}）")

    price, chg, pct = fetch_tsm_adr(date_iso)
    row["tsm_adr"] = price
    row["tsm_chg"] = chg
    row["tsm_pct"] = pct
    print(f" 10. 台積電ADR：{price} ({chg:+}, {pct}%)")

    return row


# ───────────────────────── 資料檔 ─────────────────────────
def load_data() -> List[dict]:
    if not DATA_FILE.exists():
        return []
    try:
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"讀取 data.json 失敗：{e}")
        return []


def save_data(records: List[dict]) -> None:
    records = sorted(records, key=lambda x: x.get("date", ""), reverse=True)
    if DATA_FILE.exists():
        BACKUP_FILE.write_text(DATA_FILE.read_text(encoding="utf-8"), encoding="utf-8")
    DATA_FILE.write_text(
        json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def upsert(records: List[dict], row: dict) -> List[dict]:
    date = row["date"]
    for i, r in enumerate(records):
        if r.get("date") == date:
            merged = dict(r)
            merged.update({k: v for k, v in row.items() if v is not None})
            records[i] = merged
            return records
    records.append(row)
    return records


def recent_trading_dates(n: int = 2) -> List[str]:
    data = request_json(
        f"{TWSE_HOST}/rwd/zh/afterTrading/FMTQIK",
        params={"response": "json"},
    )
    dates = []
    for row in (data or {}).get("data") or []:
        try:
            d = normalize_ymd(row[0])
            if clean_num(row[4]) > 0:
                dates.append(d)
        except Exception:
            continue
    if dates:
        return dates[-n:]
    return [resolve_target_date()]


def resolve_target_date() -> str:
    days = recent_trading_dates(1)
    return days[-1] if days else today_iso()


def main() -> None:
    print(f"開始更新台股盤後資料：{now_tw().strftime('%Y-%m-%d %H:%M:%S')}（台灣時間）")
    if FINMIND_TOKEN:
        print("FinMind token：已設定")
    else:
        print("FinMind token：未設定（仍可使用免費額度）")

    records = load_data()
    # 連最近兩個交易日一起重抓，避免前一日被延遲資料或 0 覆蓋後沒補上
    targets = recent_trading_dates(2)
    print("本次更新：", ", ".join(targets))
    for target in targets:
        row = fetch_all_for_date(target)
        records = upsert(records, row)
    save_data(records)
    print(f"\n更新完成：{', '.join(targets)}；共累積 {len(records)} 筆歷史紀錄")
    print(f"已寫入 {DATA_FILE.resolve()}")


if __name__ == "__main__":
    main()
