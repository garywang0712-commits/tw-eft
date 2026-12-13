#!/usr/bin/env python3
"""
全自動抓取台灣「上市＋上櫃基金規模（市值）前 100 大」ETF（含主動式 ETF 與上櫃債券 ETF）：
1. 全市場 360+ 檔上市櫃 ETF 規模計算：
   - 串接證交所 MIS all_etf.txt（已發行受益權單位數 c、前日單位差異 d、成交價 e、預估淨值 f、折溢價 g、前日淨值 h、時區分類 k）
   - 合併證交所 OpenAPI STOCK_DAY_ALL（上市成交量／收盤價）與櫃買中心 OpenAPI tpex_mainboard_daily_close_quotes（上櫃成交量／收盤價）
   - 精算基金規模（億元）= 已發行受益權單位數 × 淨值 ÷ 10^8，依規模由大到小取前 100 大！
2. 7 大基金類型自動分類：
   - 市值型、高股息、科技／主題型、主動式、債券型、海外股權型、槓桿／反向型
3. 每日持股明細與 T 日 vs T-1 日張數進出比對（元大官方 API、統一 00981A、選配 FUBON_API_KEY 全覆蓋）
4. 依據各 ETF 換股邏輯 × 證交所 BWIBBU_ALL 自動演算下次換股預測名單。
"""

import argparse
import datetime as dt
import json
import os
import re
import shutil
import sys
from typing import Any, Dict, List, Optional

import requests

TWSE_DAY_ALL_URL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TWSE_BWIBBU_ALL_URL = "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL"
TPEX_DAY_ALL_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TWSE_MIS_ETF_NAV_URL = "https://mis.twse.com.tw/stock/data/all_etf.txt"
YUANTA_WEIGHTS_URL = "https://www.yuantaetfs.com/api/StkWeights?date=&fundid={fund_id}"
EZMONEY_PORTFOLIO_URL = "https://www.ezmoney.com.tw/ETF/Fund/Info?fundCode={fund_code}"
FUBON_HOLDINGS_URL = "https://api.fugle.tw/marketdata/v1.0/stock/historical/etf-holdings/{symbol}"
FINMIND_API_URL = "https://api.finmindtrade.com/api/v4/data"

YUANTA_FUND_IDS: Dict[str, str] = {
    "0050": "1066",
    "0056": "1084",
    "00713": "1140",
    "00940": "1195",
}

EZMONEY_FUND_CODES: Dict[str, str] = {
    "00981A": "49YTW",
}

STATIC_RULES: Dict[str, Dict[str, Any]] = {
    "0050": {
        "category": "市值型",
        "indexName": "富時臺灣50指數",
        "divFreq": "半年配（1、7月）",
        "constituentCount": 50,
        "reviewMonths": [3, 6, 9, 12],
        "reviewSchedule": "每年 3、6、9、12 月定審，第 3 個星期五盤後生效",
        "transitionDays": "一般調整",
        "officialCandidates": ["世芯-KY (3661)", "彰銀 (2801)", "台化 (1326)", "和泰車 (2207)", "瑞昱 (2379)"],
        "logic": {
            "universe": "臺灣證券交易所上市公司普通股",
            "criteria": "挑選總市值最大前 50 家公司，依自由流通量調整市值加權",
            "buffer": "設有市值排名資格篩選與候補名單機制",
            "cap": "市值加權，大型權值股比重高",
        },
    },
    "006208": {
        "category": "市值型",
        "indexName": "富時臺灣50指數",
        "divFreq": "半年配（7、11月）",
        "constituentCount": 50,
        "reviewMonths": [3, 6, 9, 12],
        "reviewSchedule": "每年 3、6、9、12 月定審，第 3 個星期五盤後生效",
        "transitionDays": "一般調整",
        "officialCandidates": ["世芯-KY (3661)", "彰銀 (2801)", "台化 (1326)", "和泰車 (2207)", "瑞昱 (2379)"],
        "logic": {
            "universe": "臺灣證券交易所上市公司普通股",
            "criteria": "完全複製臺灣 50 指數，投資成分股金額不低於淨資產 90%",
            "buffer": "3 月同步檢驗年度流動性標準",
            "cap": "市值加權，級距式低經理費",
        },
    },
    "0056": {
        "category": "高股息",
        "indexName": "臺灣高股息指數",
        "divFreq": "季配（1、4、7、10月）",
        "constituentCount": 50,
        "reviewMonths": [6, 12],
        "reviewSchedule": "每年 6、12 月半年度定審（3、9 月權重檢視）",
        "transitionDays": "5 個交易日過渡期",
        "logic": {
            "universe": "臺灣 50 與臺灣中型 100 指數（150 檔）",
            "criteria": "預測未來 1 年現金股利殖利率最高 50 檔，採殖利率加權",
            "buffer": "第 35 名納入、第 66 名剔除緩衝區",
            "cap": "審核生效日起 5 個交易日逐步再平衡",
        },
    },
    "00878": {
        "category": "高股息",
        "indexName": "MSCI臺灣ESG永續高股息精選30指數",
        "divFreq": "季配（2、5、8、11月）",
        "constituentCount": 30,
        "reviewMonths": [5, 11],
        "reviewSchedule": "每年 5、11 月半年度定審",
        "transitionDays": "月底生效",
        "logic": {
            "universe": "MSCI 臺灣指數（大型與中型股）",
            "criteria": "MSCI ESG 評級 BB 以上，篩選高股息分數前 30 檔",
            "buffer": "既有成分股爭議分數門檻較寬鬆以降低週轉率",
            "cap": "金融與大型電子股並重",
        },
    },
    "00919": {
        "category": "高股息",
        "indexName": "臺灣指數公司特選臺灣上市上櫃精選高息指數",
        "divFreq": "季配（3、6、9、12月）",
        "constituentCount": 40,
        "reviewMonths": [5, 12],
        "reviewSchedule": "每年 5、12 月定審",
        "transitionDays": "依公告生效日執行",
        "logic": {
            "universe": "上市櫃普通股，日均成交額逾 8,000 萬、近四季 ROE 為正",
            "criteria": "5 月依已公告股利率排序；12 月依預估股利率與前三季 EPS 成長率排序",
            "buffer": "至少 20 檔屬前 150 大市值、7 檔屬前 50 大市值",
            "cap": "具收益平準金制度",
        },
    },
    "00929": {
        "category": "科技／主題型",
        "indexName": "臺灣指數公司特選臺灣上市上櫃科技優息指數",
        "divFreq": "月配息",
        "constituentCount": 40,
        "reviewMonths": [3, 6, 9, 12],
        "reviewSchedule": "每年 6 月定審成分股；3、9、12 月權重定審",
        "transitionDays": "依公告生效日執行",
        "logic": {
            "universe": "上市櫃電子科技類股發行市值前 200 大且達 50 億元",
            "criteria": "依股息殖利率遞減排序取前 40 名",
            "buffer": "第 28 名以內納入、第 52 名以後剔除",
            "cap": "聚焦半導體與電子科技高息股",
        },
    },
    "00940": {
        "category": "高股息",
        "indexName": "臺灣指數公司特選臺灣價值高息指數",
        "divFreq": "月配息",
        "constituentCount": 50,
        "reviewMonths": [5, 11],
        "reviewSchedule": "每年 5、11 月定期審核",
        "transitionDays": "5 個交易日分批調整",
        "logic": {
            "universe": "上市櫃前 300 大市值股票",
            "criteria": "融合價值投資指標（自由現金流、ROE、本益比）與高股息篩選 50 檔",
            "buffer": "每年兩次定期審核",
            "cap": "5 個交易日過渡期降低市場衝擊",
        },
    },
    "00713": {
        "category": "高股息",
        "indexName": "臺灣指數公司特選高股息低波動股價指數",
        "divFreq": "季配（3、6、9、12月）",
        "constituentCount": 50,
        "reviewMonths": [6, 12],
        "reviewSchedule": "每年 6、12 月第 7 個交易日審核",
        "transitionDays": "8 個交易日調整過渡期",
        "logic": {
            "universe": "台股大型與中型股",
            "criteria": "結合高股息、獲利穩定度、營運現金流與低波動因子選取 50 檔",
            "buffer": "半年審核一次，逢高獲利了結高估值個股",
            "cap": "單一成分股權重上限 10%",
        },
    },
    "00981A": {
        "category": "主動式",
        "indexName": "績效指標：發行量加權股價報酬指數（主動選股）",
        "divFreq": "季配（3、6、9、12月，具平準金）",
        "constituentCount": None,
        "reviewMonths": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12],
        "reviewSchedule": "無固定審核週期，經理人每日靈活調整持股",
        "transitionDays": "每日盤後揭露最新持股張數（PCF）",
        "logic": {
            "universe": "台灣上市櫃市值前 300 大企業（至少 60% 大型股）",
            "criteria": "以「大型、創新、成長」為核心主動選股，追求超額報酬",
            "buffer": "無固定換股週期，每日彈性加減碼",
            "cap": "每日盤後追蹤張數變化最具參考價值",
        },
    },
}


def classify_fund_type(code: str, name: str, timezone_k: str = "1") -> str:
    """7 大基金類型自動分類。"""
    if code.endswith(("L", "R")) or any(w in name for w in ("正2", "反1", "正向2倍", "反向1倍")):
        return "槓桿／反向型"
    if code.endswith(("A", "D")) or "主動" in name:
        return "主動式"
    if code.endswith("B") or "債" in name:
        return "債券型"
    if any(w in name for w in ("高股息", "高息", "優息", "息", "股利")):
        return "高股息"
    if timezone_k in ("2", "3", "4") or any(w in name for w in ("美", "日", "歐", "全球", "S&P", "NASDAQ", "費城", "費半", "滬深", "中國", "香港", "恆生", "越南", "印度", "FANG", "標普")):
        return "海外股權型"
    if any(w in name for w in ("科技", "半導體", "AI", "電動車", "5G", "IC", "生技", "金融", "綠能", "PCB", "關鍵", "智能", "創新")):
        return "科技／主題型"
    return "市值型"


def to_float(v: Any) -> Optional[float]:
    if v is None:
        return None
    s = str(v).replace(",", "").strip()
    if not s or s in ("-", "--", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def is_common_stock(code: str) -> bool:
    return bool(re.match(r"^[1-9]\d{3}$", code))


def fetch_json(url: str, headers: Optional[Dict[str, str]] = None) -> Any:
    resp = requests.get(url, headers=headers or {"User-Agent": "Mozilla/5.0"}, timeout=30)
    resp.raise_for_status()
    return resp.json()


def fetch_all_etf_mis() -> List[Dict[str, Any]]:
    """從證交所 MIS all_etf.txt 取得全台灣上市＋上櫃 ETF（含已發行單位數 c 與預估淨值 f）。"""
    items: Dict[str, Dict[str, Any]] = {}
    payload = fetch_json(TWSE_MIS_ETF_NAV_URL)
    for group in payload.get("a1", []):
        for m in group.get("msgArray", []):
            code = str(m.get("a", "")).strip()
            if not code or not code.startswith("00"):
                continue
            # 略過外幣交易加掛子代號（如 00679K / 0050U 等，若需可放開）
            if code.endswith(("K", "U")):
                continue
            issued_units = to_float(m.get("c")) or 0.0
            unit_diff = to_float(m.get("d")) or 0.0
            price = to_float(m.get("e"))
            nav = to_float(m.get("f"))
            prev_nav = to_float(m.get("h"))
            prem = to_float(m.get("g"))
            tz_k = str(m.get("k", "1")).strip()
            eff_nav = nav if (nav and nav > 0) else (prev_nav if (prev_nav and prev_nav > 0) else price)
            aum_billion = round(issued_units * eff_nav / 1e8, 2) if (issued_units > 0 and eff_nav) else None
            items[code] = {
                "code": code,
                "name": str(m.get("b", "")).strip(),
                "issuedUnits": issued_units,
                "unitDiff": unit_diff,
                "price": price,
                "nav": nav or prev_nav,
                "premiumPct": prem,
                "aumBillion": aum_billion,
                "tzK": tz_k,
                "date": str(m.get("i", "")).strip(),
            }
    return list(items.values())


def fetch_market_volumes() -> Dict[str, Dict[str, Any]]:
    """合併上市（TWSE）與上櫃（TPEx）每日成交量與收盤價。"""
    vol_map: Dict[str, Dict[str, Any]] = {}
    # 1. 上市 TWSE
    try:
        for r in fetch_json(TWSE_DAY_ALL_URL):
            c = str(r.get("Code", "")).strip()
            if c.startswith("00"):
                vol_map[c] = {
                    "market": "上市",
                    "close": to_float(r.get("ClosingPrice")),
                    "volumeLots": int(round((to_float(r.get("TradeVolume")) or 0.0) / 1000.0)),
                }
    except Exception as exc:
        print(f"[WARN] TWSE STOCK_DAY_ALL failed: {exc}", file=sys.stderr)

    # 2. 上櫃 TPEx（包含全部上櫃債券 ETF）
    try:
        for r in fetch_json(TPEX_DAY_ALL_URL):
            c = str(r.get("SecuritiesCompanyCode", "")).strip()
            if c.startswith("00"):
                vol_map[c] = {
                    "market": "上櫃",
                    "close": to_float(r.get("Close")),
                    "volumeLots": int(round((to_float(r.get("TradingShares")) or 0.0) / 1000.0)),
                }
    except Exception as exc:
        print(f"[WARN] TPEx daily quotes failed: {exc}", file=sys.stderr)
    return vol_map


def fetch_yuanta_holdings(etf_code: str) -> Optional[Dict[str, Dict[str, Any]]]:
    fund_id = YUANTA_FUND_IDS.get(etf_code)
    if not fund_id:
        return None
    try:
        rows = fetch_json(YUANTA_WEIGHTS_URL.format(fund_id=fund_id))
        holdings: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            sc = str(r.get("code", "")).strip()
            if sc:
                holdings[sc] = {
                    "code": sc,
                    "name": str(r.get("name", "")).strip(),
                    "shares": to_float(r.get("qty")) or 0.0,
                    "weight": to_float(r.get("weights")),
                }
        return holdings or None
    except Exception:
        return None


def fetch_ezmoney_holdings(etf_code: str) -> Optional[Dict[str, Dict[str, Any]]]:
    fund_code = EZMONEY_FUND_CODES.get(etf_code)
    if not fund_code:
        return None
    try:
        resp = requests.get(
            EZMONEY_PORTFOLIO_URL.format(fund_code=fund_code),
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=25,
        )
        resp.raise_for_status()
        m = re.search(r'"AssetDetail"\s*:\s*(\[.*?\])', resp.text, re.S)
        if not m:
            return None
        holdings: Dict[str, Dict[str, Any]] = {}
        for r in json.loads(m.group(1)):
            sc = str(r.get("DetailCode", "")).strip()
            if sc:
                holdings[sc] = {
                    "code": sc,
                    "name": str(r.get("DetailName", "")).strip(),
                    "shares": to_float(r.get("Share")) or 0.0,
                    "weight": to_float(r.get("NavRate")),
                }
        return holdings or None
    except Exception:
        return None


def fetch_finmind_active_holdings(etf_code: str, token: str, start_date: str) -> Optional[Dict[str, Dict[str, Any]]]:
    """透過 FinMind TaiwanStockActiveETFHolding 抓取主動式 ETF 最新一日持股明細。"""
    if not token:
        return None
    try:
        resp = requests.get(
            FINMIND_API_URL,
            params={"dataset": "TaiwanStockActiveETFHolding", "data_id": etf_code, "start_date": start_date},
            headers={"Authorization": f"Bearer {token}"},
            timeout=25,
        )
        resp.raise_for_status()
        rows = resp.json().get("data", [])
        if not rows:
            return None
        latest_date = max(str(r.get("date", "")) for r in rows)
        holdings: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            if str(r.get("date", "")) != latest_date:
                continue
            sc = str(r.get("component_stock_id", "")).strip()
            if not sc:
                continue
            holdings[sc] = {
                "code": sc,
                "name": str(r.get("component_stock_name", "")).strip(),
                "shares": to_float(r.get("shares")) or 0.0,
                "weight": to_float(r.get("weight")),
            }
        return holdings or None
    except Exception as exc:
        print(f"[WARN] FinMind active holdings failed for {etf_code}: {exc}", file=sys.stderr)
        return None


def fetch_finmind_active_changes(etf_code: str, token: str, start_date: str) -> Optional[Dict[str, Any]]:
    """透過 FinMind TaiwanStockActiveETFHoldingChange 抓取主動式 ETF 當日實際買賣股數增減。"""
    if not token:
        return None
    try:
        resp = requests.get(
            FINMIND_API_URL,
            params={"dataset": "TaiwanStockActiveETFHoldingChange", "data_id": etf_code, "start_date": start_date},
            headers={"Authorization": f"Bearer {token}"},
            timeout=25,
        )
        resp.raise_for_status()
        rows = resp.json().get("data", [])
        if not rows:
            return None
        latest_date = max(str(r.get("date", "")) for r in rows)
        daily_moves: List[Dict[str, Any]] = []
        for r in rows:
            if str(r.get("date", "")) != latest_date:
                continue
            buy_sh = to_float(r.get("buy")) or 0.0
            sell_sh = to_float(r.get("sell")) or 0.0
            net_lots = int(round((buy_sh - sell_sh) / 1000.0))
            if net_lots == 0:
                continue
            sc = str(r.get("component_stock_id") or r.get("stock_id_component") or "").strip()
            nm = str(r.get("component_stock_name") or r.get("name") or "").strip()
            label = f"{nm} ({sc})" if (nm and sc) else (nm or sc or "成分股")
            daily_moves.append({
                "stock": label,
                "action": "買進／加碼" if net_lots > 0 else "賣出／減碼",
                "diffLots": net_lots,
                "weightChange": None,
            })
        if not daily_moves:
            return None
        daily_moves.sort(key=lambda x: abs(x["diffLots"]), reverse=True)
        return {"date": latest_date, "dailyMoves": daily_moves[:15]}
    except Exception as exc:
        print(f"[WARN] FinMind active changes failed for {etf_code}: {exc}", file=sys.stderr)
        return None


def fetch_fubon_holdings(etf_code: str, api_key: str) -> Optional[Dict[str, Dict[str, Any]]]:
    if not api_key:
        return None
    try:
        data = fetch_json(
            FUBON_HOLDINGS_URL.format(symbol=etf_code),
            headers={"X-API-KEY": api_key, "User-Agent": "Mozilla/5.0"},
        )
        days = data.get("data", [])
        if not days:
            return None
        holdings: Dict[str, Dict[str, Any]] = {}
        for c in days[0].get("components", []):
            sc = str(c.get("symbol", "")).strip()
            if sc:
                holdings[sc] = {
                    "code": sc,
                    "name": str(c.get("name", "")).strip(),
                    "shares": to_float(c.get("quantity")) or 0.0,
                    "weight": to_float(c.get("weight")),
                }
        return holdings or None
    except Exception:
        return None


def compute_holdings_diff(today_h: Dict[str, Dict[str, Any]], prev_h: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    added, removed, daily_moves = [], [], []
    for sc in set(today_h.keys()) | set(prev_h.keys()):
        t_item, p_item = today_h.get(sc), prev_h.get(sc)
        t_sh = t_item["shares"] if t_item else 0.0
        p_sh = p_item["shares"] if p_item else 0.0
        diff_lots = int(round((t_sh - p_sh) / 1000.0))
        if diff_lots == 0:
            continue
        label = f"{(t_item or p_item)['name']} ({sc})"
        t_wt = t_item.get("weight") if t_item else 0.0
        p_wt = p_item.get("weight") if p_item else 0.0
        wt_chg = round((t_wt or 0.0) - (p_wt or 0.0), 2) if (t_wt is not None or p_wt is not None) else None
        if p_sh == 0 and t_sh > 0:
            action = "新買進"
            added.append(label)
        elif t_sh == 0 and p_sh > 0:
            action = "清倉"
            removed.append(label)
        else:
            action = "加碼" if diff_lots > 0 else "減碼"
        daily_moves.append({"stock": label, "action": action, "diffLots": diff_lots, "weightChange": wt_chg})
    daily_moves.sort(key=lambda x: abs(x["diffLots"]), reverse=True)
    return {"added": added[:10], "removed": removed[:10], "dailyMoves": daily_moves[:15]}


def next_review_label(review_months: List[int], today: dt.date) -> str:
    if not review_months:
        return "依公開說明書"
    for m in sorted(set(review_months)):
        if m >= today.month:
            return f"{today.year}/{m:02d} 定期審核"
    return f"{today.year + 1}/{min(review_months):02d} 定期審核"


def build_stock_universe(day_rows: List[Dict[str, Any]], bwibbu_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    val_map = {}
    for r in bwibbu_rows:
        c = str(r.get("Code", "")).strip()
        if is_common_stock(c):
            val_map[c] = {
                "yield": to_float(r.get("DividendYield")) or 0.0,
                "pe": to_float(r.get("PEratio")),
                "pb": to_float(r.get("PBratio")),
            }
    stocks = []
    for r in day_rows:
        c = str(r.get("Code", "")).strip()
        if is_common_stock(c) and c in val_map:
            m = val_map[c]
            stocks.append({
                "code": c,
                "name": str(r.get("Name", "")).strip(),
                "tradeValue": to_float(r.get("TradeValue")) or 0.0,
                "yield": m["yield"],
                "pe": m["pe"],
                "pb": m["pb"],
            })
    return stocks


def predict_next_rebalance(code: str, stocks: List[Dict[str, Any]], today: dt.date) -> Optional[Dict[str, Any]]:
    rule = STATIC_RULES.get(code)
    if not rule or not stocks:
        return None
    next_rev = next_review_label(rule.get("reviewMonths", []), today)
    if code in ("0050", "006208"):
        return {
            "nextReview": next_rev,
            "estChangeCount": "依市值前 50 名動態",
            "predictedAdd": rule.get("officialCandidates", [])[:4],
            "predictedRemove": ["市值落出緩衝區個股"],
            "impactNote": "依據富時臺灣 50 指數官方候補順位自動追蹤",
            "ruleBasis": "官方候補名單 + 總市值排序",
        }
    if code == "00981A":
        return {
            "nextReview": "每日盤後動態調整",
            "estChangeCount": "主動式每日進出追蹤",
            "predictedAdd": ["市值前 300 大創新成長股"],
            "predictedRemove": ["依每日 PCF 張數比對偵測"],
            "impactNote": "主動式 ETF 每日盤後自動比對 T 日與 T-1 日持股張數異動",
            "ruleBasis": "主動選股（大型＋創新＋成長）× 每日 PCF 比對",
        }
    if code == "00919":
        pool = sorted([s for s in stocks if s["tradeValue"] >= 80_000_000 and s["pe"] and s["pe"] > 0], key=lambda s: s["yield"], reverse=True)
        return {
            "nextReview": next_rev,
            "estChangeCount": "自動演算 Top 5 候選",
            "predictedAdd": [f"{s['name']} ({s['code']}) {s['yield']:.1f}%" for s in pool[:5]],
            "predictedRemove": ["殖利率落後緩衝區個股"],
            "impactNote": "自動篩選日成交額逾 8,000 萬且獲利為正之高殖利率標的",
            "ruleBasis": "TWSE BWIBBU 殖利率 × 日成交額 > 8,000 萬 × PE > 0",
        }
    if code == "00940":
        pool = sorted([s for s in stocks if s["tradeValue"] >= 50_000_000 and s["pe"] and 0 < s["pe"] <= 15], key=lambda s: (s["yield"] * 0.7) + ((15 - s["pe"]) * 0.3), reverse=True)
        return {
            "nextReview": next_rev,
            "estChangeCount": "自動演算 Top 5 候選",
            "predictedAdd": [f"{s['name']} ({s['code']}) {s['yield']:.1f}%" for s in pool[:5]],
            "predictedRemove": ["高本益比／低殖利率剔除區"],
            "impactNote": "自動結合高殖利率與低本益比（PE ≤ 15）價值因子評分排序",
            "ruleBasis": "價值因子（PE ≤ 15）× 高殖利率 × 流動性門檻",
        }
    if code in ("0056", "00878", "00713", "00929"):
        liquid = sorted(stocks, key=lambda s: s["tradeValue"], reverse=True)[:150]
        if code == "00929":
            liquid = [s for s in liquid if s["code"].startswith(("23", "24", "30", "32", "34", "35", "36", "37", "49", "52", "53", "61", "62", "64", "65", "66", "80", "82"))]
        if code == "00713":
            liquid = [s for s in liquid if s["pe"] and 0 < s["pe"] <= 18]
        liquid.sort(key=lambda s: s["yield"], reverse=True)
        return {
            "nextReview": next_rev,
            "estChangeCount": "自動演算 Top 4 候選",
            "predictedAdd": [f"{s['name']} ({s['code']}) {s['yield']:.1f}%" for s in liquid[:4]],
            "predictedRemove": ["殖利率跌出緩衝區個股"],
            "impactNote": f"自動從高流動性母體依 {code} 規則模型篩選最新高分候選股",
            "ruleBasis": rule["logic"]["criteria"],
        }
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch Top N Taiwan ETFs by AUM (TWSE + TPEx)")
    parser.add_argument("--top", type=int, default=100, help="Number of top ETFs by Fund Size (AUM)")
    parser.add_argument("--out", default="data/etfs.json", help="Output JSON path")
    args = parser.parse_args()

    out_dir = os.path.dirname(args.out) or "."
    os.makedirs(out_dir, exist_ok=True)
    prev_etf_path = os.path.join(out_dir, "etfs_prev.json")
    holdings_prev_path = os.path.join(out_dir, "holdings_prev.json")

    if os.path.exists(args.out):
        shutil.copyfile(args.out, prev_etf_path)

    prev_holdings_all: Dict[str, Dict[str, Dict[str, Any]]] = {}
    if os.path.exists(holdings_prev_path):
        try:
            with open(holdings_prev_path, encoding="utf-8") as f:
                prev_holdings_all = json.load(f)
        except Exception:
            prev_holdings_all = {}

    finmind_token = os.environ.get("FINMIND_TOKEN", "").strip()
    fubon_key = os.environ.get("FUBON_API_KEY", "").strip()
    finmind_start = (dt.datetime.now(dt.timezone(dt.timedelta(hours=8))) - dt.timedelta(days=7)).strftime("%Y-%m-%d")
    all_mis_etfs = fetch_all_etf_mis()
    vol_map = fetch_market_volumes()

    try:
        twse_day_rows = fetch_json(TWSE_DAY_ALL_URL)
        bwibbu_rows = fetch_json(TWSE_BWIBBU_ALL_URL)
    except Exception as exc:
        print(f"[WARN] Stock universe fetch partial: {exc}", file=sys.stderr)
        twse_day_rows, bwibbu_rows = [], []

    now_tw = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    today_str = now_tw.strftime("%Y/%m/%d")
    stock_universe = build_stock_universe(twse_day_rows, bwibbu_rows)

    # 依「基金規模（市值 aumBillion）」由大到小排序，取全台灣上市＋上櫃前 100 大 ETF
    all_mis_etfs.sort(key=lambda x: x["aumBillion"] or 0.0, reverse=True)
    top_mis = all_mis_etfs[: args.top]

    new_holdings_all = dict(prev_holdings_all)
    etf_items: List[Dict[str, Any]] = []

    for m in top_mis:
        code = m["code"]
        name = m["name"]
        mkt = vol_map.get(code, {})
        price = mkt.get("close") if mkt.get("close") is not None else m["price"]
        nav = m["nav"]
        prem = m["premiumPct"]
        if prem is None and price is not None and nav and nav > 0:
            prem = round((price - nav) / nav * 100.0, 2)

        rule = STATIC_RULES.get(code, {})
        cat = rule.get("category") or classify_fund_type(code, name, m["tzK"])
        pred = predict_next_rebalance(code, stock_universe, now_tw.date())

        fm_chg = fetch_finmind_active_changes(code, finmind_token, finmind_start) if cat == "主動式" else None
        today_h = (
            (fetch_finmind_active_holdings(code, finmind_token, finmind_start) if cat == "主動式" else None)
            or fetch_yuanta_holdings(code)
            or fetch_ezmoney_holdings(code)
            or fetch_fubon_holdings(code, fubon_key)
        )
        added, removed, daily_moves = [], [], []
        if fm_chg and fm_chg.get("dailyMoves"):
            daily_moves = fm_chg["dailyMoves"]
        net_flow_lots = int(round((m["unitDiff"] or 0.0) / 1000.0))
        top_holdings = [
            {"name": "市場別／基金類型", "weight": f"{mkt.get('market', '上市／上櫃')}｜{cat}"},
            {"name": "前日淨申購／贖回", "weight": f"{net_flow_lots:+,} 張"},
        ]

        if today_h:
            sorted_h = sorted(today_h.values(), key=lambda x: x.get("weight") or 0.0, reverse=True)[:5]
            top_holdings = [
                {
                    "name": f"{h['name']} ({h['code']})",
                    "weight": f"{h['weight']:.2f}%｜{int(round(h['shares']/1000)):,} 張" if h.get("weight") is not None else f"{int(round(h['shares']/1000)):,} 張",
                }
                for h in sorted_h
            ]
            if not daily_moves and code in prev_holdings_all:
                diff = compute_holdings_diff(today_h, prev_holdings_all[code])
                added, removed, daily_moves = diff["added"], diff["removed"], diff["dailyMoves"]
            new_holdings_all[code] = today_h

        summary = "每日主動進出" if cat == "主動式" else ("含換股預測" if pred else f"{cat}")
        if daily_moves:
            summary = f"當日異動 {len(daily_moves)} 檔"

        etf_items.append({
            "id": code,
            "name": name,
            "category": cat,
            "market": mkt.get("market", "上市／上櫃"),
            "price": price,
            "nav": nav,
            "premiumPct": prem,
            "volume": mkt.get("volumeLots"),
            "aumBillion": m["aumBillion"],
            "beneficiariesWan": None,
            "ytdReturn": None,
            "divFreq": rule.get("divFreq", "依投信公告"),
            "div2026": f"前日淨申贖：{net_flow_lots:+,} 張（上市＋上櫃規模前 {args.top} 大）",
            "constituentCount": len(today_h) if today_h else rule.get("constituentCount"),
            "indexName": rule.get("indexName", "依公開說明書"),
            "reviewMonths": rule.get("reviewMonths", [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12] if cat in ("主動式", "債券型") else [6, 12]),
            "reviewSchedule": rule.get("reviewSchedule", "每日動態調整" if cat == "主動式" else ("每月月底債券指數再平衡" if cat == "債券型" else "依公開說明書定期審核")),
            "transitionDays": rule.get("transitionDays", "每日盤後 PCF 揭露" if cat == "主動式" else "依指數公司公告"),
            "latestReviewDate": f"自動同步：{today_str}",
            "rebalanceSummary": summary,
            "predictedNext": pred,
            "added": added,
            "removed": removed,
            "dailyMoves": daily_moves,
            "candidates": rule.get("officialCandidates", []),
            "topHoldings": top_holdings,
            "logic": rule.get("logic", {
                "universe": f"{mkt.get('market', '臺灣上市櫃')} {cat} 標的",
                "criteria": "依該檔 ETF 公開說明書與投資策略執行",
                "buffer": "主動每日彈性調整" if cat == "主動式" else "定期審核汰換",
                "cap": "依投信每日 PCF 公告為主",
            }),
            "snapshotDate": today_str,
        })

    with open(holdings_prev_path, "w", encoding="utf-8") as f:
        json.dump(new_holdings_all, f, ensure_ascii=False)

    payload = {
        "updatedAt": now_tw.isoformat(),
        "count": len(etf_items),
        "sortBy": "aumBillion",
        "source": "TWSE MIS all_etf.txt (AUM) + TWSE STOCK_DAY_ALL + TPEx Daily Quotes + BWIBBU + PCF Diff",
        "etfs": etf_items,
    }

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(f"Saved top {len(etf_items)} Taiwan Listed+OTC ETFs by AUM to {args.out}")


if __name__ == "__main__":
    main()
