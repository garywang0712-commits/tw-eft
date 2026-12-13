#!/usr/bin/env python3
"""
全自動抓取台灣「上市＋上櫃基金規模（市值）前 100 大」ETF（含主動式 ETF 與上櫃債券 ETF）：
1. 全市場 360+ 檔上市櫃 ETF 規模計算：
   - 串接證交所 MIS all_etf.txt（已發行受益權單位數 c、前日單位差異 d、成交價 e、預估淨值 f、折溢價 g、前日淨值 h、時區分類 k）
   - 合併證交所 OpenAPI STOCK_DAY_ALL（上市成交量／收盤價）與櫃買中心 OpenAPI tpex_mainboard_daily_close_quotes（上櫃成交量／收盤價）
   - 精算基金規模（億元）= 已發行受益權單位數 × 淨值 ÷ 10^8，依規模由大到小取前 100 大！
2. 7 大基金類型自動分類：
   - 市值型、高股息、科技／主題型、主動式、債券型、海外股權型、槓桿／反向型
3. 每日持股明細（含數值權重 weightPct 與張數 sharesLots，支援前端圓餅比例圖）與 T 日 vs T-1 日進出比對：
   - 主動式 ETF：FinMind TaiwanStockActiveETFHolding + TaiwanStockActiveETFHoldingChange（含相鄰兩日自動差分備援）
   - 元大旗下 ETF：元大官方 API（0050 / 0056 / 00713 / 00940 等）
   - 統一主動式：統一投信官網（00981A）
   - 選配 FUBON_API_KEY：富邦新一代 ETF Holdings API
   - 全台股 ETF 通用備援：MoneyDJ 持股明細頁（補齊國泰 00878、群益 00919、復華 00929、富邦 006208 等權重比例）
4. 依據各 ETF 換股邏輯 × 證交所 BWIBBU_ALL 自動演算下次換股預測名單。
"""

import argparse
import datetime as dt
from html.parser import HTMLParser
import json
import os
import re
import shutil
import sys
from typing import Any, Dict, List, Optional, Tuple

import requests

TWSE_DAY_ALL_URL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TWSE_BWIBBU_ALL_URL = "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL"
TPEX_DAY_ALL_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TWSE_MIS_ETF_NAV_URL = "https://mis.twse.com.tw/stock/data/all_etf.txt"
YUANTA_WEIGHTS_URL = "https://www.yuantaetfs.com/api/StkWeights?date=&fundid={fund_id}"
EZMONEY_PORTFOLIO_URL = "https://www.ezmoney.com.tw/ETF/Fund/Info?fundCode={fund_code}"
FUBON_HOLDINGS_URL = "https://api.fugle.tw/marketdata/v1.0/stock/historical/etf-holdings/{symbol}"
FINMIND_API_URL = "https://api.finmindtrade.com/api/v4/data"
MONEYDJ_HOLDINGS_URL = "https://www.moneydj.com/ETF/X/Basic/Basic0007a.xdjhtm?etfid={etf_code}.TW"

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


class SimpleTableParser(HTMLParser):
    """輕量級 HTML 表格解析器（不依賴 lxml/beautifulsoup）。"""

    def __init__(self) -> None:
        super().__init__()
        self.tables: List[List[List[str]]] = []
        self._in_table = False
        self._in_row = False
        self._in_cell = False
        self._cur_table: List[List[str]] = []
        self._cur_row: List[str] = []
        self._cur_cell: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t == "table":
            self._in_table = True
            self._cur_table = []
        elif t == "tr" and self._in_table:
            self._in_row = True
            self._cur_row = []
        elif t in ("td", "th") and self._in_row:
            self._in_cell = True
            self._cur_cell = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            self._in_cell = False
            self._cur_row.append("".join(self._cur_cell).strip())
        elif t == "tr" and self._in_row:
            self._in_row = False
            if self._cur_row:
                self._cur_table.append(self._cur_row)
        elif t == "table" and self._in_table:
            self._in_table = False
            if self._cur_table:
                self.tables.append(self._cur_table)

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cur_cell.append(data)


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
    s = str(v).replace(",", "").replace("%", "").strip()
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


def fetch_yuanta_holdings(etf_code: str) -> Optional[Tuple[Dict[str, Dict[str, Any]], str]]:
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
        return (holdings, "元大投信官方 PCF") if holdings else None
    except Exception:
        return None


def fetch_ezmoney_holdings(etf_code: str) -> Optional[Tuple[Dict[str, Dict[str, Any]], str]]:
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
        return (holdings, "統一投信官方 PCF") if holdings else None
    except Exception:
        return None


def fetch_finmind_active_holdings(
    etf_code: str, token: str, start_date: str
) -> Optional[Tuple[Dict[str, Dict[str, Any]], Optional[Dict[str, Dict[str, Any]]], str]]:
    """
    透過 FinMind TaiwanStockActiveETFHolding 抓取主動式 ETF 持股明細。
    同時取出「最新一日」與「前一交易日」持股，方便即時計算 T vs T-1 異動。
    """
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
        dates = sorted({str(r.get("date", "")) for r in rows if r.get("date")})
        if not dates:
            return None
        latest_date = dates[-1]
        prev_date = dates[-2] if len(dates) >= 2 else None

        def build_map(target_date: str) -> Dict[str, Dict[str, Any]]:
            out: Dict[str, Dict[str, Any]] = {}
            for r in rows:
                if str(r.get("date", "")) != target_date:
                    continue
                sc = str(r.get("component_stock_id", "")).strip()
                if not sc:
                    continue
                out[sc] = {
                    "code": sc,
                    "name": str(r.get("component_stock_name", "")).strip(),
                    "shares": to_float(r.get("shares")) or 0.0,
                    "weight": to_float(r.get("weight")),
                }
            return out

        latest_h = build_map(latest_date)
        prev_h = build_map(prev_date) if prev_date else None
        return (latest_h, prev_h, latest_date) if latest_h else None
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
                "code": sc,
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


def fetch_fubon_holdings(etf_code: str, api_key: str) -> Optional[Tuple[Dict[str, Dict[str, Any]], str]]:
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
        return (holdings, "富邦行情 API") if holdings else None
    except Exception:
        return None


def fetch_moneydj_holdings(etf_code: str) -> Optional[Tuple[Dict[str, Dict[str, Any]], str]]:
    """通用備援：從 MoneyDJ ETF 持股明細頁抓取前大成分股權重（涵蓋國泰、群益、復華、富邦等台股 ETF）。"""
    try:
        resp = requests.get(
            MONEYDJ_HOLDINGS_URL.format(etf_code=etf_code),
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15,
        )
        resp.raise_for_status()
        parser = SimpleTableParser()
        parser.feed(resp.text)
        holdings: Dict[str, Dict[str, Any]] = {}
        for table in parser.tables:
            if not table or len(table) < 2:
                continue
            header_text = "".join(table[0])
            if not any(k in header_text for k in ("持股", "標的", "成分股", "比例", "權重")):
                continue
            for row in table[1:]:
                if len(row) < 2:
                    continue
                name_raw = row[0].strip()
                w_val = to_float(row[1])
                if not name_raw or w_val is None or w_val <= 0 or w_val > 100:
                    continue
                if any(skip in name_raw for skip in ("合計", "總計", "日期", "標的名稱")):
                    continue
                # 嘗試拆出股票代號（如 "2330 台積電" 或 "台積電(2330)"）
                m_code = re.search(r"\b([0-9]{4}[A-Z]?)\b", name_raw)
                sc = m_code.group(1) if m_code else name_raw[:12]
                nm = re.sub(r"\(?[0-9]{4}[A-Z]?\)?", "", name_raw).strip() or name_raw
                holdings[sc] = {
                    "code": sc,
                    "name": nm,
                    "shares": 0.0,
                    "weight": round(w_val, 2),
                }
        return (holdings, "MoneyDJ 公開持股") if len(holdings) >= 3 else None
    except Exception:
        return None


def compute_holdings_diff(today_h: Dict[str, Dict[str, Any]], prev_h: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    added, removed, daily_moves = [], [], []
    has_shares = any((v.get("shares") or 0) > 0 for v in today_h.values()) and any(
        (v.get("shares") or 0) > 0 for v in prev_h.values()
    )

    for sc in set(today_h.keys()) | set(prev_h.keys()):
        t_item, p_item = today_h.get(sc), prev_h.get(sc)
        t_sh = (t_item.get("shares") or 0.0) if t_item else 0.0
        p_sh = (p_item.get("shares") or 0.0) if p_item else 0.0
        t_wt = t_item.get("weight") if t_item else 0.0
        p_wt = p_item.get("weight") if p_item else 0.0
        wt_chg = round((t_wt or 0.0) - (p_wt or 0.0), 2) if (t_wt is not None or p_wt is not None) else None

        nm = (t_item or p_item).get("name", "").strip()
        label = f"{nm} ({sc})" if (nm and sc and nm != sc) else (nm or sc)

        if has_shares:
            diff_lots = int(round((t_sh - p_sh) / 1000.0))
            if diff_lots == 0:
                continue
            if p_sh == 0 and t_sh > 0:
                action = "新買進"
                added.append(label)
            elif t_sh == 0 and p_sh > 0:
                action = "清倉"
                removed.append(label)
            else:
                action = "加碼" if diff_lots > 0 else "減碼"
            daily_moves.append({
                "code": sc,
                "stock": label,
                "action": action,
                "diffLots": diff_lots,
                "weightChange": wt_chg,
                "currentLots": int(round(t_sh / 1000.0)),
                "currentWeight": t_wt,
            })
        else:
            if wt_chg is None or abs(wt_chg) < 0.05:
                continue
            if not p_item and t_item:
                action = "新買進"
                added.append(label)
            elif not t_item and p_item:
                action = "清倉"
                removed.append(label)
            else:
                action = "權重上調" if wt_chg > 0 else "權重下調"
            daily_moves.append({
                "code": sc,
                "stock": label,
                "action": action,
                "diffLots": 0,
                "weightChange": wt_chg,
                "currentLots": None,
                "currentWeight": t_wt,
            })

    if has_shares:
        daily_moves.sort(key=lambda x: abs(x["diffLots"]), reverse=True)
    else:
        daily_moves.sort(key=lambda x: abs(x["weightChange"] or 0.0), reverse=True)
    return {"added": added[:10], "removed": removed[:10], "dailyMoves": daily_moves[:16]}


def build_stock_universe(twse_day_rows: List[Dict[str, Any]], bwibbu_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    bw_map: Dict[str, Dict[str, Any]] = {}
    for r in bwibbu_rows:
        code = str(r.get("Code", "")).strip()
        if is_common_stock(code):
            bw_map[code] = {
                "name": str(r.get("Name", "")).strip(),
                "yield": to_float(r.get("DividendYield")),
                "pe": to_float(r.get("PEratio")),
                "pb": to_float(r.get("PBratio")),
            }
    universe: List[Dict[str, Any]] = []
    for r in twse_day_rows:
        code = str(r.get("Code", "")).strip()
        if not is_common_stock(code):
            continue
        bw = bw_map.get(code, {})
        universe.append({
            "code": code,
            "name": str(r.get("Name", "")).strip() or bw.get("name", ""),
            "close": to_float(r.get("ClosingPrice")),
            "tradeValue": to_float(r.get("TradeValue")) or 0.0,
            "yield": bw.get("yield"),
            "pe": bw.get("pe"),
            "pb": bw.get("pb"),
        })
    return universe


def next_review_label(review_months: List[int], today: dt.date) -> str:
    for m in sorted(review_months):
        if m >= today.month:
            return f"{today.year}/{m:02d} 定審"
    return f"{today.year + 1}/{min(review_months):02d} 定審"


def predict_next_rebalance(etf_code: str, universe: List[Dict[str, Any]], today: dt.date) -> Optional[Dict[str, Any]]:
    rule = STATIC_RULES.get(etf_code)
    if not rule:
        return None
    if etf_code in ("0050", "006208"):
        cands = rule.get("officialCandidates", [])
        return {
            "nextReview": next_review_label(rule["reviewMonths"], today),
            "predictedAdd": cands[:3],
            "predictedRemove": ["市值排名落後末段成分股（依審核基準日收盤市值排序）"],
            "impactNote": "依據臺灣 50 官方候補名單與自由流通市值排序自動追蹤",
        }
    if etf_code == "00981A":
        return {
            "nextReview": "每日動態調整（無固定定審日）",
            "predictedAdd": ["每日盤後自動偵測 FinMind / PCF 買超前段個股"],
            "predictedRemove": ["每日盤後自動偵測 FinMind / PCF 賣超前段個股"],
            "impactNote": "主動式 ETF 每日盤後自動比對 T 日與 T-1 日持股張數異動",
        }
    if not universe:
        return None
    liquid = [s for s in universe if s["tradeValue"] >= 80_000_000 and (s["yield"] or 0) > 0]
    if etf_code in ("0056", "00919", "00878", "00940", "00713", "00929"):
        if etf_code == "00713":
            scored = sorted(
                [s for s in liquid if (s["pe"] or 999) < 18],
                key=lambda x: ((x["yield"] or 0) * 1.2 - (x["pe"] or 15) * 0.15),
                reverse=True,
            )
            low_score = sorted([s for s in liquid if (s["pe"] or 0) > 30], key=lambda x: x["yield"] or 0)
        elif etf_code == "00940":
            scored = sorted(
                [s for s in liquid if (s["pe"] or 999) < 20 and (s["pb"] or 99) < 3.5],
                key=lambda x: x["yield"] or 0,
                reverse=True,
            )
            low_score = sorted(liquid, key=lambda x: x["yield"] or 0)
        else:
            scored = sorted(liquid, key=lambda x: x["yield"] or 0, reverse=True)
            low_score = sorted(liquid, key=lambda x: x["yield"] or 0)
        top_add = [f"{s['name']} ({s['code']}) {s['yield']:.1f}%" for s in scored[:4]]
        top_rem = [f"{s['name']} ({s['code']}) {s['yield']:.1f}%" for s in low_score[:2]]
        return {
            "nextReview": next_review_label(rule["reviewMonths"], today),
            "predictedAdd": top_add,
            "predictedRemove": top_rem,
            "impactNote": f"依 {etf_code} 選股邏輯與證交所最新殖利率／本益比（BWIBBU）動態演算潛在候選名單",
        }
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch Top 100 Taiwan Listed+OTC ETFs by AUM with Holdings & Diff")
    parser.add_argument("--top", type=int, default=100, help="保留前 N 檔（依基金規模排序）")
    parser.add_argument("--out", default="data/etfs.json", help="輸出 JSON 路徑")
    args = parser.parse_args()

    out_dir = os.path.dirname(args.out) or "."
    os.makedirs(out_dir, exist_ok=True)
    prev_path = os.path.join(out_dir, "etfs_prev.json")
    holdings_prev_path = os.path.join(out_dir, "holdings_prev.json")
    if os.path.exists(args.out):
        shutil.copyfile(args.out, prev_path)

    prev_holdings_all: Dict[str, Dict[str, Dict[str, Any]]] = {}
    if os.path.exists(holdings_prev_path):
        try:
            with open(holdings_prev_path, encoding="utf-8") as f:
                prev_holdings_all = json.load(f)
        except Exception:
            prev_holdings_all = {}

    fubon_key = os.environ.get("FUBON_API_KEY", "").strip()
    finmind_token = os.environ.get("FINMIND_TOKEN", "").strip()
    finmind_start = (dt.date.today() - dt.timedelta(days=14)).strftime("%Y-%m-%d")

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

        today_h: Optional[Dict[str, Dict[str, Any]]] = None
        finmind_prev_h: Optional[Dict[str, Dict[str, Any]]] = None
        holdings_date = today_str
        holdings_source = ""
        added: List[str] = []
        removed: List[str] = []
        daily_moves: List[Dict[str, Any]] = []

        # 1. 主動式 ETF 優先透過 FinMind 抓取每日持股 + 買賣異動
        if cat == "主動式" and finmind_token:
            fm_chg = fetch_finmind_active_changes(code, finmind_token, finmind_start)
            if fm_chg and fm_chg.get("dailyMoves"):
                daily_moves = fm_chg["dailyMoves"]
                holdings_date = fm_chg.get("date") or today_str
            fm_res = fetch_finmind_active_holdings(code, finmind_token, finmind_start)
            if fm_res:
                today_h, finmind_prev_h, fm_date = fm_res
                holdings_date = fm_date or holdings_date
                holdings_source = "FinMind 主動式每日持股"

        # 2. 元大 / 統一 / 富邦 API
        if not today_h:
            res = fetch_yuanta_holdings(code) or fetch_ezmoney_holdings(code) or fetch_fubon_holdings(code, fubon_key)
            if res:
                today_h, holdings_source = res

        # 3. 通用備援：MoneyDJ（補齊國泰 00878、群益 00919、復華 00929、富邦 006208 等持股比例圖，略過純債券與槓反以節省時間）
        if not today_h and cat not in ("債券型", "槓桿／反向型"):
            res = fetch_moneydj_holdings(code)
            if res:
                today_h, holdings_source = res

        net_flow_lots = int(round((m["unitDiff"] or 0.0) / 1000.0))
        top_holdings: List[Dict[str, Any]] = [
            {"code": "", "name": "市場別／基金類型", "weight": f"{mkt.get('market', '上市／上櫃')}｜{cat}", "weightPct": None, "sharesLots": None},
            {"code": "", "name": "前日淨申購／贖回", "weight": f"{net_flow_lots:+,} 張", "weightPct": None, "sharesLots": None},
        ]

        if today_h:
            # 補上當日最新持股張數與權重至 FinMind dailyMoves
            if daily_moves:
                for mv in daily_moves:
                    sc = mv.get("code", "")
                    if sc and sc in today_h:
                        mv["currentLots"] = int(round((today_h[sc].get("shares") or 0.0) / 1000.0))
                        mv["currentWeight"] = today_h[sc].get("weight")
                        if finmind_prev_h and sc in finmind_prev_h:
                            pw = finmind_prev_h[sc].get("weight")
                            tw = today_h[sc].get("weight")
                            if pw is not None and tw is not None:
                                mv["weightChange"] = round(tw - pw, 2)
                added = [mv["stock"] for mv in daily_moves if mv["diffLots"] > 0][:8]
                removed = [mv["stock"] for mv in daily_moves if mv["diffLots"] < 0][:8]
            else:
                prev_ref = finmind_prev_h or prev_holdings_all.get(code)
                if prev_ref:
                    diff = compute_holdings_diff(today_h, prev_ref)
                    added, removed, daily_moves = diff["added"], diff["removed"], diff["dailyMoves"]

            # 轉成前 10 大持股（含數值 weightPct 與 sharesLots 供圓餅圖使用）
            sorted_h = sorted(
                today_h.values(),
                key=lambda x: (x.get("weight") or 0.0, x.get("shares") or 0.0),
                reverse=True,
            )[:10]
            top_holdings = []
            for h in sorted_h:
                lots = int(round((h.get("shares") or 0.0) / 1000.0)) if (h.get("shares") or 0) > 0 else None
                wp = round(h["weight"], 2) if h.get("weight") is not None else None
                if wp is not None and lots is not None:
                    w_txt = f"{wp:.2f}%｜{lots:,} 張"
                elif wp is not None:
                    w_txt = f"{wp:.2f}%"
                elif lots is not None:
                    w_txt = f"{lots:,} 張"
                else:
                    w_txt = "—"
                sc = h.get("code", "")
                nm = h.get("name", "")
                disp_name = f"{nm} ({sc})" if (nm and sc and nm != sc) else (nm or sc)
                top_holdings.append({
                    "code": sc,
                    "name": disp_name,
                    "weight": w_txt,
                    "weightPct": wp,
                    "sharesLots": lots,
                })
            new_holdings_all[code] = today_h

        summary = "每日主動進出" if cat == "主動式" else ("含換股預測" if pred else f"{cat}")
        if daily_moves:
            buy_cnt = sum(1 for x in daily_moves if (x.get("diffLots") or 0) > 0 or ((x.get("diffLots") or 0) == 0 and (x.get("weightChange") or 0) > 0))
            sell_cnt = sum(1 for x in daily_moves if (x.get("diffLots") or 0) < 0 or ((x.get("diffLots") or 0) == 0 and (x.get("weightChange") or 0) < 0))
            summary = f"買 {buy_cnt} / 賣 {sell_cnt}"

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
            "latestReviewDate": f"自動同步：{holdings_date}",
            "holdingsDate": holdings_date,
            "holdingsSource": holdings_source,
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
        "source": "TWSE MIS all_etf.txt (AUM) + TWSE/TPEx + BWIBBU + FinMind Active ETF + PCF/MoneyDJ Holdings",
        "etfs": etf_items,
    }

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(f"Saved top {len(etf_items)} Taiwan Listed+OTC ETFs by AUM to {args.out}")


if __name__ == "__main__":
    main()
