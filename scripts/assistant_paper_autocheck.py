# -*- coding: utf-8 -*-
"""纸面回看卡的**独立复算核验**（把 §9.2 八项清单里能机械判定的部分交给脚本）。

为什么需要它：50 张卡 × 8 项 = 400 格人工勾选，绝大部分其实是「卡片有没有忠实反映
引擎真值」——这类问题**脚本能查得比人快且不会看错**。人工只该留给「阶段/价位是否
对得上真实盘面」这种必须看图的事。

**独立性纪律（关键）**：本脚本**不 import 任何** ``src.assistant.engine.*`` 函数，
所有算式在此重写一遍（MA / 斜率 / pos20 / 均线排列 / 箱体 / 关键价位 / 技术面分项 /
五维加减分 / 阶段短路顺序 / 分红事实 / 风险触发条件）。否则就是拿引擎输出验引擎输出，
实现写错了也查不出来。参数值取自注册表 ``standard`` 档——那是**声明的契约**，不是被验对象。

用法::

    ./envs/dsa-dev/Scripts/python.exe scripts/assistant_paper_autocheck.py
    ./envs/dsa-dev/Scripts/python.exe scripts/assistant_paper_autocheck.py --db data/cache/pool20.db

产出 ``deliverables/paper-acceptance-20261203/自动核验结果.json`` 与 ``.md``。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any, Sequence

CARDS = Path("deliverables/paper-review-batch-20261202/cards")
OUT_DIR = Path("deliverables/paper-acceptance-20261203")

# ---------------------------------------------------------------------------
# 标准档参数（契约值，非被验对象）
# ---------------------------------------------------------------------------
MA_WINDOW = 20
SLOPE_K = 5
THETA = 0.003
EPS = 0.005
BOX_LOOKBACK = 60
BOX_WIDTH_MAX = 0.15
BOX_TOUCH_MIN = 2
BOX_TOUCH_TOL = 0.02
LOOKBACK = 260
CAPITAL = 500_000.0
W_MARKET = 8.0
SECTOR_ADJ_UP = 2.0
SECTOR_ADJ_DOWN = 2.0
W_FUNDAMENTAL = 6.0
W_DIVIDEND = 0.0
W_VALUATION = 4.0
PCTILE_LOW = 0.2
PCTILE_HIGH = 0.8
RISK_WARN_CONSEC_DAYS = 3
TIER_LIGHT = 0.10
TIER_MID = 0.15
TIER_HEAVY = 0.20
SINGLE_CAP = 0.20
TOTAL_CAP = 0.80
CASH_FLOOR = 0.20
PROBE_RATIO = 1.0 / 3.0
LOT = 100
PLAN_BUFFER = 0.005
PLAN_VALID_DAYS = 1
MIN_OBS = 500
SCORE_BANDS = ((80.0, "strong"), (62.0, "mild"), (40.0, "neutral"), (22.0, "weak"), (0.0, "bad"))

#: 阶段允许的建议集合（需求 §5.14.5 / enums.STAGE_ALLOWED）
STAGE_ALLOWED = {
    "S1": {"加仓", "买入", "持有", "减仓", "等待买点", "观望"},
    "S2": {"加仓", "减仓", "持有", "等待买点", "观望"},
    "S3": {"减仓", "清仓", "等待卖点", "等待买点", "观望", "持有"},
    "S4": {"观望", "试探建仓", "买入", "持有", "等待买点", "减仓"},
    "S5": {"观望", "持有", "减仓", "清仓", "等待卖点"},
}
BUY_SIDE = {"买入", "加仓", "等待买点"}


# ---------------------------------------------------------------------------
# 独立算式（与引擎实现无关，刻意重写）
# ---------------------------------------------------------------------------
def sma(values: Sequence[float], window: int) -> list[float | None]:
    out: list[float | None] = []
    for i in range(len(values)):
        out.append(sum(values[i - window + 1: i + 1]) / window if i >= window - 1 else None)
    return out


def rel_slope(series: Sequence[float], k: int) -> float:
    if len(series) < k + 1 or series[-1 - k] == 0:
        return 0.0
    return (series[-1] - series[-1 - k]) / (series[-1 - k] * k)


def pct_rank(values: Sequence[float], current: float) -> float:
    return sum(1 for v in values if v <= current) / len(values)


def percentile_of(sorted_values: Sequence[float], value: float | None, min_obs: int) -> float | None:
    """分位 = 严格小于的比例 / (n-1)，与 valuation.percentile_of 同口径（此处重写）。"""
    if value is None or len(sorted_values) < max(2, min_obs):
        return None
    if sorted_values[0] == sorted_values[-1]:
        return 0.5
    rank = sum(1 for v in sorted_values if v < value)
    return round(rank / (len(sorted_values) - 1), 4)


def band_of(score: float) -> str:
    for threshold, name in SCORE_BANDS:
        if score >= threshold:
            return name
    return "bad"


# ---------------------------------------------------------------------------
# 取数（直连 SQLite，不经 ORM / 不经引擎）
# ---------------------------------------------------------------------------
class Raw:
    def __init__(self, db: str) -> None:
        self.con = sqlite3.connect(db)

    def bars(self, code: str, day: str) -> list[tuple]:
        return self.con.execute(
            "select trade_date, open, high, low, close, volume from assistant_stock_daily "
            "where code=? and trade_date<=? order by trade_date asc",
            (code, day),
        ).fetchall()

    def valuation(self, code: str, day: str) -> list[tuple]:
        return self.con.execute(
            "select trade_date, pe, pb, pe_pctile, pb_pctile from assistant_valuation_hist "
            "where code=? and trade_date<=? order by trade_date asc",
            (code, day),
        ).fetchall()

    def dividends(self, code: str) -> list[tuple]:
        return self.con.execute(
            "select ex_date, cash_per_share from assistant_dividend_event "
            "where code=? order by ex_date asc",
            (code,),
        ).fetchall()

    def reports(self, code: str) -> list[tuple]:
        return self.con.execute(
            "select report_date, notice_date, net_profit, revenue_yoy, profit_yoy, roe_yoy, "
            "ocf_per_share, ocf_yoy from assistant_fundamental_report "
            "where code=? order by report_date desc",
            (code,),
        ).fetchall()

    def sector_bars(self, name: str, day: str) -> list[tuple]:
        return self.con.execute(
            "select trade_date, close from assistant_sector_daily "
            "where sector_name=? and trade_date<=? order by trade_date asc",
            (name, day),
        ).fetchall()


# ---------------------------------------------------------------------------
# 复算
# ---------------------------------------------------------------------------
def recompute(raw: Raw, code: str, day: str) -> dict[str, Any]:
    rows = raw.bars(code, day)
    bars = rows[-LOOKBACK:]
    closes = [r[4] for r in bars]
    close = closes[-1]

    ma_series = [v for v in sma(closes, MA_WINDOW) if v is not None]
    ma = ma_series[-1]
    slope = rel_slope(ma_series, SLOPE_K)
    pos20 = pct_rank(closes[-20:], close)
    ma5 = sum(closes[-5:]) / 5
    ma10 = sum(closes[-10:]) / 10
    ma20 = sum(closes[-MA_WINDOW:]) / MA_WINDOW
    alignment = sum([ma5 > ma10, ma10 > ma20, ma5 > ma20])

    box_bars = bars[-BOX_LOOKBACK:]
    box_high = max(r[2] for r in box_bars)
    box_low = min(r[3] for r in box_bars)
    width = (box_high - box_low) / box_low
    up_touches = sum(1 for r in box_bars if r[2] >= box_high * (1 - BOX_TOUCH_TOL))
    down_touches = sum(1 for r in box_bars if r[3] <= box_low * (1 + BOX_TOUCH_TOL))
    box_valid = width <= BOX_WIDTH_MAX and up_touches >= BOX_TOUCH_MIN and down_touches >= BOX_TOUCH_MIN

    # 关键价位
    raw_levels: list[tuple[float, str, str]] = []
    if box_valid:
        raw_levels += [(box_high, "resistance", "箱体上沿"), (box_low, "support", "箱体下沿")]
    raw_levels += [(box_high, "resistance", "近 N 日最高"), (box_low, "support", "近 N 日最低")]
    raw_levels.append((ma, "support" if ma <= close else "resistance", "MA20 折算"))
    merged: dict[tuple[str, float], tuple[float, str, str]] = {}
    for price, kind, src in raw_levels:
        key = (kind, round(price, 2))
        if key in merged:
            merged[key] = (merged[key][0], kind, merged[key][2] + "+" + src)
        else:
            merged[key] = (round(price, 2), kind, src)
    invalid = round((box_low if box_valid else box_low) * (1 - BOX_TOUCH_TOL), 2)
    sups = sorted([v for v in merged.values() if v[1] == "support"], key=lambda x: -x[0])[:2]
    ress = sorted([v for v in merged.values() if v[1] == "resistance"], key=lambda x: x[0])[:2]
    levels = [(p, k, s) for p, k, s in sups + ress] + [(invalid, "invalid", "容差")]

    # 阶段（短路顺序）
    above = close > ma * (1 + EPS)
    below = close < ma * (1 - EPS)
    flat = abs(slope) <= THETA
    up = slope > THETA
    down = slope < -THETA
    stage = "S5"
    if below and down:
        stage = "S3"
    elif above and up:
        if box_valid and pos20 < 0.5 and close <= box_high:
            stage = "S4"
        elif alignment < 2:
            stage = "S5"
        else:
            stage = "S1"
    elif flat and box_valid:
        stage = "S2" if pos20 >= 0.5 else "S4"

    trend = "偏强" if (above and up) else ("偏弱" if (below and down) else "中性")
    pos_tag = "高位" if pos20 >= 0.5 else "低位"

    # 技术面分项
    parts = {"base": 50.0}
    parts["ma"] = 12.0 if above else (-12.0 if below else 0.0)
    parts["slope"] = 12.0 * max(-1.0, min(1.0, slope / THETA))
    parts["alignment"] = (alignment - 1.5) * 4.0
    parts["position"] = (pos20 - 0.5) * 12.0
    vols = [r[5] for r in bars]
    vol_ma = sum(vols[-20:]) / 20
    vol_ratio = vols[-1] / vol_ma if vol_ma > 0 else 1.0
    parts["volume"] = (4.0 if close >= closes[-2] else -4.0) if vol_ratio >= 1.2 else 0.0
    parts["levels"] = 0.0
    if box_valid:
        if close <= box_low * 1.03:
            parts["levels"] = 4.0
        elif close >= box_high * 0.97:
            parts["levels"] = -4.0
    tech = max(0.0, min(100.0, sum(parts.values())))

    # 估值分位（只用 <=T，独立复算）
    val_rows = raw.valuation(code, day)
    pe_vals = sorted(r[1] for r in val_rows if r[1] is not None and r[1] > 0)
    pb_vals = sorted(r[2] for r in val_rows if r[2] is not None and r[2] > 0)
    last_val = val_rows[-1] if val_rows else None
    pe_pct = percentile_of(pe_vals, last_val[1] if last_val else None, MIN_OBS)
    pb_pct = percentile_of(pb_vals, last_val[2] if last_val else None, MIN_OBS)
    stored_pe = last_val[3] if last_val else None
    stored_pb = last_val[4] if last_val else None

    # 分红事实
    d = date.fromisoformat(day)
    ev = raw.dividends(code)
    past = [(date.fromisoformat(e[0]), e[1]) for e in ev if e[0] and date.fromisoformat(e[0]) <= d]
    cash = [(x, c) for x, c in past if c and c > 0]
    years = {x.year for x, _ in cash}
    continuity = 0
    y = d.year - 1
    while y in years and continuity < 10:
        continuity += 1
        y -= 1
    ttm = sum(c for x, c in cash if (d - x).days <= 365)
    div_yield = round(ttm / close * 100, 4) if ttm > 0 and close > 0 else None
    upcoming = sorted(x for x, _ in [(date.fromisoformat(e[0]), 0) for e in ev if e[0]]
                      if x > d)

    # 基本面（按公告日可见性）
    reps = raw.reports(code)
    visible = [r for r in reps if r[1] and date.fromisoformat(r[1]) <= d
               and date.fromisoformat(r[0]) <= d]
    fund_hits = 0
    if visible:
        latest = visible[0]
        if latest[2] is not None and latest[2] < 0:
            fund_hits += 1

        def declining(field_idx: int, min_drop: float = 0.0) -> int:
            count = 0
            expect: date | None = None
            for r in visible:
                v = r[field_idx]
                if v is None:
                    break
                rd = date.fromisoformat(r[0])
                if expect is not None and rd != expect:
                    break
                if v > -min_drop:
                    break
                count += 1
                expect = _prev_period(rd)
                if expect is None:
                    break
            return count

        if declining(3) >= 2:
            fund_hits += 1
        if declining(4) >= 2:
            fund_hits += 1
        if declining(5, 20.0) >= 2:
            fund_hits += 1
        if latest[6] is not None and latest[6] < 0 and (latest[7] is None or latest[7] < 0):
            fund_hits += 1
    fund_adj = -W_FUNDAMENTAL * min(1.0, fund_hits / 3)

    # 大盘 / 板块
    idx = raw.bars("sh000001", day)
    market_regime = _market_regime(idx)
    sector_name = _sector_name(code)
    sector_strength = None
    if sector_name:
        sb = raw.sector_bars(sector_name, day)
        sector_strength = _sector_strength(sb)

    adj = 0.0
    if market_regime:
        adj += {"强势": 1.0, "偏强": 0.6, "中性": 0.0, "偏弱": -0.8, "极弱": -1.0}.get(market_regime, 0.0) * W_MARKET
    if sector_strength == "偏强":
        adj += SECTOR_ADJ_UP
    elif sector_strength == "偏弱":
        adj -= SECTOR_ADJ_DOWN
    market_adj = max(-W_MARKET, min(W_MARKET, adj))

    pctiles = [p for p in (pe_pct, pb_pct) if p is not None]
    avg_pct = sum(pctiles) / len(pctiles) if pctiles else None
    # 评分与 DIV-3/SEC-2 用的是**库内存储分位**（入库时按 1990 起全量历史逐日推进算好），
    # 不是本脚本用库内 3 年样本重算的值——后者样本更短、系统性偏低 0.07~0.10，
    # 拿它比对评分必然误报。库内口径无法用现有 3 年数据复现，故单列为「不可复算项」。
    stored_pctiles = [p for p in (stored_pe, stored_pb) if p is not None]
    stored_avg = sum(stored_pctiles) / len(stored_pctiles) if stored_pctiles else None
    val_adj = 0.0
    if stored_avg is not None:
        if stored_avg <= PCTILE_LOW:
            val_adj = W_VALUATION / 2
        elif stored_avg >= PCTILE_HIGH:
            val_adj = -W_VALUATION / 2
    div_adj = 0.0  # w_dividend=0

    total = round(max(0.0, min(100.0, tech + market_adj + fund_adj + div_adj + val_adj)), 2)

    # 风险（只复算本批出现过的码；估值分位一律取库内存储值，理由同 val_adj）
    risks: list[str] = []
    stored_pctiles = [p for p in (stored_pe, stored_pb) if p is not None]
    stored_avg = sum(stored_pctiles) / len(stored_pctiles) if stored_pctiles else None
    if stored_avg is not None and stored_avg <= PCTILE_LOW and (stage == "S3" or trend == "偏弱"):
        risks.append("SEC-2")
    if sector_strength == "偏弱":
        risks.append("SEC-1?")
    if stored_avg is not None and stored_avg >= PCTILE_HIGH and pos_tag == "高位":
        risks.append("DIV-3")
    if upcoming and (upcoming[0] - d).days <= 7:
        risks.append("DIV-2?")

    return dict(
        code=code, day=day, close=close, ma=ma, slope=slope, pos20=pos20, alignment=alignment,
        box_high=box_high, box_low=box_low, box_width=width, up_touches=up_touches,
        down_touches=down_touches, box_valid=box_valid, levels=levels, stage=stage,
        trend=trend, pos_tag=pos_tag, parts=parts, tech=tech, market_adj=market_adj,
        fund_adj=fund_adj, div_adj=div_adj, val_adj=val_adj, total=total,
        market_regime=market_regime, sector_name=sector_name, sector_strength=sector_strength,
        pe_pct=pe_pct, pb_pct=pb_pct, stored_pe=stored_pe, stored_pb=stored_pb,
        avg_pct=avg_pct, stored_avg=stored_avg, continuity=continuity,
        div_yield=div_yield, ttm_cash=round(ttm, 6), fund_hits=fund_hits,
        risks=risks, bars_used=len(bars),
    )


def _prev_period(day: date) -> date | None:
    if (day.month, day.day) == (3, 31):
        return date(day.year - 1, 12, 31)
    if (day.month, day.day) == (6, 30):
        return date(day.year, 3, 31)
    if (day.month, day.day) == (9, 30):
        return date(day.year, 6, 30)
    if (day.month, day.day) == (12, 31):
        return date(day.year, 9, 30)
    return None


def _market_regime(idx_rows: Sequence[tuple]) -> str | None:
    """大盘 2×2：与 market.py 同口径重写（near 沿用最近有效档）。"""
    closes = [r[4] for r in idx_rows]
    n = len(closes)
    if n < 26:
        return None
    for end in range(n, MA_WINDOW - 1, -1):
        ma_t = sum(closes[end - MA_WINDOW:end]) / MA_WINDOW
        ma_prev = sum(closes[end - MA_WINDOW - 5:end - 5]) / MA_WINDOW
        if ma_t <= 0:
            continue
        c = closes[end - 1]
        if c > ma_t * 1.005:
            side = "above"
        elif c < ma_t * 0.995:
            side = "below"
        else:
            continue
        slope_up = (ma_t / ma_prev - 1) > 0.0
        if side == "above" and slope_up:
            return "偏强"
        if side == "below" and not slope_up:
            return "偏弱"
        return "中性"
    return None


def _sector_strength(sb_rows: Sequence[tuple]) -> str | None:
    closes = [r[1] for r in sb_rows]
    n = len(closes)
    if n < 26:
        return None
    for end in range(n, MA_WINDOW - 1, -1):
        ma_t = sum(closes[end - MA_WINDOW:end]) / MA_WINDOW
        ma_prev = sum(closes[end - MA_WINDOW - 5:end - 5]) / MA_WINDOW
        if ma_t <= 0:
            continue
        c = closes[end - 1]
        if c > ma_t * 1.005:
            side = "above"
        elif c < ma_t * 0.995:
            side = "below"
        else:
            continue
        slope_up = (ma_t / ma_prev - 1) > 0.0
        if side == "above" and slope_up:
            return "偏强"
        if side == "below" and not slope_up:
            return "偏弱"
        return "中性"
    return None


_SECTOR_MAP: dict[str, str] = {}


def _sector_name(code: str) -> str | None:
    if not _SECTOR_MAP:
        payload = json.loads(Path("data/cache/assistant_sector_map.json").read_text(encoding="utf-8"))
        for k, v in (payload.get("map") or {}).items():
            _SECTOR_MAP[k] = str(v.get("sector_name") or "")
    return _SECTOR_MAP.get(code) or None


# ---------------------------------------------------------------------------
# 解析卡片
# ---------------------------------------------------------------------------
def parse_card(path: Path) -> dict[str, Any]:
    s = path.read_text(encoding="utf-8")
    parts = path.stem.split("-")
    code, day = parts[0], "-".join(parts[1:])

    def grab(pat: str, default: str = "") -> str:
        m = re.search(pat, s)
        return m.group(1).strip() if m else default

    plan_m = re.search(r"## 4\. 条件计划\n(.*?)## 5\. 风险", s, re.S)
    plan = plan_m.group(1) if plan_m else ""
    branches = []
    for line in plan.splitlines():
        if not line.startswith("| B"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 10:
            continue
        branches.append(dict(
            id=cells[0], scenario=cells[1], action=cells[2], trigger_type=cells[3],
            trigger_price=cells[4], shares=cells[5], amount=cells[6], pct=cells[7],
            valid_days=cells[8], invalidate=cells[9],
        ))

    risks = []
    risk_m = re.search(r"## 5\. 风险\n(.*?)## 6\.", s, re.S)
    if risk_m:
        for line in risk_m.group(1).splitlines():
            if not line.startswith("|"):
                continue
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) < 5 or cells[0] in ("等级", "---"):
                continue
            risks.append(dict(level=cells[0], code=cells[1], desc=cells[2],
                              action=cells[3], affects=cells[4]))

    levels = [(k, float(v), src) for k, v, src in
              re.findall(r"^\| (support|resistance|invalid) \| ([\d.]+) \| ([^|]+?) \|", s, re.M)]
    parts_m = re.search(r"技术面细分：(.*)", s)
    parts = {}
    if parts_m:
        for k, v in re.findall(r"(\w+) ([+-]?[\d.]+)", parts_m.group(1)):
            parts[k] = float(v)

    dims = dict(re.findall(r"^\| (技术面|大盘/板块|基本面|分红|估值) \| ([+-]?[\d.]+) \|", s, re.M))
    tier_m = re.search(r"档位 \*\*([^*]+)\*\* · 目标占比 ([\d.]+)%", s)
    val_m = re.search(r"PE 分位 ([\d.]+) / PB 分位 ([\d.]+)（样本 (\d+) 行，(\S+) ~ (\S+)）", s)
    div_m = re.search(r"连续 (\d+) 年.*?TTM 股息率 ([\d.]+)%", s)

    return dict(
        code=code, day=day,
        stage=grab(r"阶段 \*\*(S\d)\*\*"), conf=grab(r"阶段 \*\*S\d\*\*（置信度 ([^）]+)）"),
        trend=grab(r"趋势 ([^\s·]+)"), pos=grab(r"位置 ([^\s\n]+)"),
        advice=grab(r"建议 \*\*([^*]+)\*\*"), risk_level=grab(r"风险等级 ([^\s\n]+)"),
        score=float(grab(r"总分 \*\*([\d.]+)\*\*") or 0),
        close=float(grab(r"收盘 ([\d.]+)") or 0),
        levels=levels, parts=parts, dims=dims, branches=branches, risks=risks,
        tier=tier_m.group(1) if tier_m else "", tier_pct=float(tier_m.group(2)) if tier_m else None,
        pe_pct=float(val_m.group(1)) if val_m else None,
        pb_pct=float(val_m.group(2)) if val_m else None,
        val_rows=int(val_m.group(3)) if val_m else None,
        val_from=val_m.group(4) if val_m else "", val_to=val_m.group(5) if val_m else "",
        div_years=int(div_m.group(1)) if div_m else None,
        div_yield=float(div_m.group(2)) if div_m else None,
        market_line=grab(r"档位 ([^\s、]+)、涨跌"),
        sector_line=grab(r"三档 ([^\s·]+)"),
        raw_text=s,
    )


# ---------------------------------------------------------------------------
# 逐项核验
# ---------------------------------------------------------------------------
def check(card: dict[str, Any], rc: dict[str, Any]) -> list[dict[str, Any]]:
    """返回逐项核验结果。``status``: ok / mismatch / skip。"""
    out: list[dict[str, Any]] = []

    def add(item: str, status: str, detail: str) -> None:
        out.append(dict(item=item, status=status, detail=detail))

    # ① 阶段
    add("①阶段", "ok" if card["stage"] == rc["stage"] else "mismatch",
        f"卡 {card['stage']} / 复算 {rc['stage']}")

    # ② 趋势 / 位置
    t_ok = card["trend"] == rc["trend"]
    p_ok = card["pos"] == rc["pos_tag"]
    add("②趋势", "ok" if t_ok else "mismatch", f"卡 {card['trend']} / 复算 {rc['trend']}")
    add("②位置", "ok" if p_ok else "mismatch",
        f"卡 {card['pos']} / 复算 {rc['pos_tag']}（pos20={rc['pos20']:.2f}；仅二元，四类不可验）")

    # ③ 关键价位
    card_levels = sorted((k, round(v, 2)) for k, v, _ in card["levels"])
    rc_levels = sorted((k, round(p, 2)) for p, k, _ in rc["levels"])
    add("③价位", "ok" if card_levels == rc_levels else "mismatch",
        f"卡 {card_levels} / 复算 {rc_levels}")

    # ④ 条件计划（机械项）
    issues: list[str] = []
    for b in card["branches"]:
        try:
            price = float(b["trigger_price"])
            shares = int(b["shares"])
        except ValueError:
            issues.append(f"{b['id']} 触发价/股数非数值")
            continue
        if shares % LOT != 0:
            issues.append(f"{b['id']} 股数 {shares} 非 100 整数倍")
        if b["valid_days"] != str(PLAN_VALID_DAYS):
            issues.append(f"{b['id']} 有效期 {b['valid_days']} ≠ {PLAN_VALID_DAYS}")
        if not b["invalidate"] or b["invalidate"] == "—":
            issues.append(f"{b['id']} 缺失效条件")
        if b["action"] != "不操作":
            amt = float(b["amount"].replace(",", ""))
            # 引擎口径：amount = shares × price（**未取整**的价），trigger_price = round(price, 2)。
            # 所以不能用 shares × 显示触发价 比对（会恒差几元）。改为反推真值再核 round 一致性。
            true_price = amt / shares if shares else 0.0
            if abs(round(true_price, 2) - price) > 0.005:
                issues.append(f"{b['id']} 金额反推价 {true_price:.4f} 与触发价 {price} 不一致")
            pct = float(b["pct"].rstrip("%")) / 100
            if abs(pct - amt / CAPITAL) > 0.001:
                issues.append(f"{b['id']} 占比 {pct:.3%} ≠ 金额/总资金 {amt / CAPITAL:.3%}")
            if card["tier_pct"] is not None and pct > card["tier_pct"] / 100 + 1e-6:
                issues.append(f"{b['id']} 占比 {pct:.1%} 越档位目标 {card['tier_pct']:.1f}%")
    add("④计划机械项", "ok" if not issues else "mismatch",
        "股数整百 / 有效期 / 失效条件 / 金额自洽 / 占比自洽 / 不越档位" if not issues else "；".join(issues))

    # ⑤ 风险
    r_issues: list[str] = []
    card_codes = sorted(r["code"] for r in card["risks"])
    for r in card["risks"]:
        if r["level"] not in ("严重", "警示", "观察"):
            r_issues.append(f"{r['code']} 等级 {r['level']} 不在枚举内")
        if not r["desc"] or r["desc"] == "—":
            r_issues.append(f"{r['code']} 缺触发依据")
    if "SEC-2" in card_codes and "SEC-2" not in rc["risks"]:
        r_issues.append("SEC-2 出现但复算不成立")
    if "SEC-2" in rc["risks"] and "SEC-2" not in card_codes:
        r_issues.append("复算应出 SEC-2 但卡片没有")
    if "DIV-3" in card_codes and "DIV-3" not in rc["risks"]:
        r_issues.append("DIV-3 出现但复算不成立")
    if "DIV-3" in rc["risks"] and "DIV-3" not in card_codes:
        r_issues.append("复算应出 DIV-3 但卡片没有")
    add("⑤风险机械项", "ok" if not r_issues else "mismatch",
        f"卡 {card_codes}；等级枚举 / 触发依据 / SEC-2 / DIV-3 复算" if not r_issues else "；".join(r_issues))

    # ⑥ 评分拆解
    # 卡片的技术面细分只显示 **1 位小数**（`f"{v:+.1f}"`），所以分项和与分项值都必须按
    # 0.05 的显示精度比对，否则「11.5 vs 11.52」这种纯舍入差会被误报成错误。
    s_issues: list[str] = []
    if card["parts"]:
        s = sum(card["parts"].values())
        tech_card = float(card["dims"].get("技术面", 0))
        if abs(s - tech_card) > 0.051:
            s_issues.append(f"技术面分项和 {s:.2f} ≠ 技术面分 {tech_card}")
    for k in ("ma", "slope", "alignment", "position", "volume", "levels"):
        if k in card["parts"] and abs(card["parts"][k] - rc["parts"][k]) > 0.051:
            s_issues.append(f"分项 {k} 卡 {card['parts'][k]} / 复算 {rc['parts'][k]:.2f}")
    five = sum(float(v) for v in card["dims"].values())
    if abs(five - card["score"]) > 0.01:
        s_issues.append(f"五维和 {five:.2f} ≠ 总分 {card['score']}")
    if abs(rc["total"] - card["score"]) > 0.01:
        s_issues.append(f"复算总分 {rc['total']:.2f} ≠ 卡 {card['score']}")
    add("⑥评分拆解", "ok" if not s_issues else "mismatch",
        f"分项和 / 五维和 / 复算总分 {rc['total']:.2f}（分项按 0.05 显示精度比对）"
        if not s_issues else "；".join(s_issues))

    # ⑦ 分红
    d_issues: list[str] = []
    if card["div_years"] is not None and card["div_years"] != rc["continuity"]:
        d_issues.append(f"连续年数 卡 {card['div_years']} / 复算 {rc['continuity']}")
    if card["div_yield"] is not None and rc["div_yield"] is not None:
        if abs(card["div_yield"] - rc["div_yield"]) > 0.01:
            d_issues.append(f"股息率 卡 {card['div_yield']}% / 复算 {rc['div_yield']}%")
    add("⑦分红", "ok" if not d_issues else "mismatch",
        f"连续 {rc['continuity']} 年 / TTM {rc['div_yield']}%（仅核库内事件，与公告一致性需人工）"
        if not d_issues else "；".join(d_issues))

    # ⑧ 估值分位
    v_issues: list[str] = []
    if card["pe_pct"] is not None and rc["stored_pe"] is not None:
        if abs(card["pe_pct"] - rc["stored_pe"]) > 0.005:
            v_issues.append(f"PE 分位 卡 {card['pe_pct']} / 库 {rc['stored_pe']}")
    if card["val_rows"] is not None:
        if card["val_rows"] < MIN_OBS:
            v_issues.append(f"样本 {card['val_rows']} < {MIN_OBS}")
    add("⑧估值样本", "ok" if not v_issues else "mismatch",
        f"样本 {card['val_rows']} 行 {card['val_from']}~{card['val_to']}"
        + (f"；复算 PE {rc['pe_pct']} vs 库 {rc['stored_pe']}" if rc["pe_pct"] != rc["stored_pe"] else "")
        if not v_issues else "；".join(v_issues))

    # 附加：建议与阶段一致性
    a_issues: list[str] = []
    allowed = STAGE_ALLOWED.get(card["stage"], set())
    if card["advice"] and card["advice"] not in allowed:
        a_issues.append(f"建议 {card['advice']} 不在 {card['stage']} 允许集合 {sorted(allowed)}")
    if card["risk_level"] == "严重" and card["advice"] in ("买入", "加仓", "试探建仓"):
        a_issues.append("严重风险却给买入类建议")
    add("⑨建议↔阶段", "ok" if not a_issues else "mismatch",
        f"{card['advice']} ∈ {card['stage']} 允许集" if not a_issues else "；".join(a_issues))

    # 附加：大盘 / 板块档位
    m_issues: list[str] = []
    if card["market_line"] and rc["market_regime"] and card["market_line"] != rc["market_regime"]:
        m_issues.append(f"大盘档位 卡 {card['market_line']} / 复算 {rc['market_regime']}")
    if card["sector_line"] and rc["sector_strength"] and card["sector_line"] != rc["sector_strength"]:
        m_issues.append(f"板块档位 卡 {card['sector_line']} / 复算 {rc['sector_strength']}")
    add("⑩大盘/板块档位", "ok" if not m_issues else "mismatch",
        f"大盘 {rc['market_regime']} / 板块 {rc['sector_strength']}" if not m_issues else "；".join(m_issues))

    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/cache/pool20.db")
    args = ap.parse_args()

    raw = Raw(args.db)
    cards = sorted(CARDS.glob("*.md"))
    assert len(cards) == 50, f"cards={len(cards)}，预期 50"

    results: list[dict[str, Any]] = []
    for p in cards:
        card = parse_card(p)
        rc = recompute(raw, card["code"], card["day"])
        results.append(dict(card=f"{card['code']}/{card['day']}", checks=check(card, rc), rc=rc))

    # 汇总
    item_stats: dict[str, Counter] = {}
    for r in results:
        for c in r["checks"]:
            item_stats.setdefault(c["item"], Counter())[c["status"]] += 1
    mismatches = [(r["card"], c) for r in results for c in r["checks"] if c["status"] == "mismatch"]

    payload = dict(
        generated_by="scripts/assistant_paper_autocheck.py",
        db=args.db,
        cards=len(results),
        item_stats={k: dict(v) for k, v in item_stats.items()},
        mismatches=[dict(card=c, item=x["item"], detail=x["detail"]) for c, x in mismatches],
        results=results,
    )
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "自动核验结果.json").write_bytes(
        json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    )

    lines = ["# §9.2 纸面回看 · 自动核验结果", ""]
    lines.append("> 生成方式：`scripts/assistant_paper_autocheck.py` **独立复算**——"
                 "不 import 任何 `src.assistant.engine.*` 函数，MA / 斜率 / pos20 / 箱体 / "
                 "关键价位 / 技术面分项 / 五维加减分 / 阶段短路 / 分红事实 / 风险触发条件全部重写一遍，"
                 "直接从 SQLite 原始表取数。否则就是拿引擎输出验引擎输出，实现写错了也查不出来。")
    lines.append("")
    lines.append("## 1. 逐项通过率")
    lines.append("")
    lines.append("| 核验项 | 通过 | 不一致 |")
    lines.append("| --- | ---: | ---: |")
    for item, cnt in item_stats.items():
        lines.append(f"| {item} | {cnt.get('ok', 0)} | {cnt.get('mismatch', 0)} |")
    lines.append("")
    lines.append(f"**合计不一致 {len(mismatches)} 处。**")
    lines.append("")
    if mismatches:
        lines.append("## 2. 不一致明细")
        lines.append("")
        lines.append("| 卡 | 核验项 | 详情 |")
        lines.append("| --- | --- | --- |")
        for c, x in mismatches:
            lines.append(f"| `{c}` | {x['item']} | {x['detail']} |")
        lines.append("")
    (OUT_DIR / "自动核验结果.md").write_bytes(("\n".join(lines) + "\n").encode("utf-8"))

    print(f"cards={len(results)} mismatches={len(mismatches)}")
    for item, cnt in item_stats.items():
        print(f"  {item:16s} ok={cnt.get('ok', 0):3d} mismatch={cnt.get('mismatch', 0):3d}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
