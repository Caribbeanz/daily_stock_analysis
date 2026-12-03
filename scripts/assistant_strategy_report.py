"""把既有账本回放结果排成一份**自包含 HTML 策略报告**（只读，不重算指标）。

设计纪律
--------
* 所有指标直接取自 ``backtest_replay.replay`` 写出的 JSON，本脚本**不重算任何策略指标**；
  唯一的计算是「展示层变换」：归一化到 100、画图的坐标映射、波动率/相关性这两种
  「与大盘对比」的描述统计（它们不在回放指标里，且只用于对比展示，不进评分）。
* 大盘序列取自**回放同一个库**里的 ``sh000001``（作为 code 存在 assistant_stock_daily），
  保证同源同区间；外部新浪 CSV 只作为离线备用，默认不用。
* 报告如实写明不利结论（双坐标使回撤 6/6 变差、ROE 门槛改了收益且 t 不显著、
  卖出回写未采纳、连续观望已降为诊断读数），不把实验包装成改进。
* 输出单文件 HTML：样式与 SVG 全部内嵌，无 CDN / JS 依赖，可离线打开。

用法::

    python scripts/assistant_strategy_report.py \
      --case 红利主区间=dx_main_div_roe_fix.json:pool20.db \
      --case 红利2024=dx_oos_div_roe_fix.json:pool20.db \
      --case 蓝筹主区间=dx_main_blue_roe_fix.json:blue20.db \
      --case 蓝筹2024=dx_oos_blue_roe_fix.json:blue20.db \
      --case 随机主区间=dx_main_rand_roe_fix.json:random20.db \
      --case 随机2024=dx_oos_rand_roe_fix.json:random20.db \
      --out deliverables/strategy-report-20261201/策略报告.html
"""

from __future__ import annotations

import argparse
import html
import json
import math
import sqlite3
import statistics as st
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "data" / "cache"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 中国习惯：涨红跌绿
UP = "#c0392b"
DOWN = "#1e8449"
INK = "#1f2933"
MUTED = "#617080"
LINE = "#e3e8ef"
ACCENT = "#1f5f99"
WARN = "#b7791f"


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _pct(value: Any, digits: int = 2) -> str:
    if value is None:
        return "—"
    return f"{float(value) * 100:.{digits}f}%"


def _money(value: Any, signed: bool = True) -> str:
    if value is None:
        return "—"
    return f"{float(value):+,.0f}" if signed else f"{float(value):,.0f}"


def _num(value: Any, digits: int = 2) -> str:
    if value is None:
        return "—"
    return f"{float(value):.{digits}f}"


def _price(value: Any) -> str:
    """成交价必须保留小数。曾误用 ``:,.0f`` 把 6.09/5.77 都显示成 6，
    看起来像「同价买入却大亏」，是报告显示错误，不是回测错误。"""
    if value is None:
        return "—"
    return f"{float(value):,.2f}"


def _load(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def _index_from_db(db: Path, code: str = "sh000001") -> list[tuple[str, float]]:
    """从回放同一个库读指数收盘；与策略同源同区间，避免跨源对齐误差。"""
    with sqlite3.connect(str(db)) as con:
        rows = con.execute(
            "select trade_date, close from assistant_stock_daily "
            "where code=? and close is not null order by trade_date",
            (code,),
        ).fetchall()
    return [(str(d), float(c)) for d, c in rows]


def _index_from_csv(path: Path) -> list[tuple[str, float]]:
    import csv

    with path.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    out = []
    for row in rows:
        try:
            out.append((str(row["date"]), float(row["close"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _normalize(values: Sequence[float]) -> list[float]:
    if not values:
        return []
    base = values[0]
    if not base:
        return [100.0] * len(values)
    return [100.0 * v / base for v in values]


def _drawdowns(values: Sequence[float]) -> list[float]:
    """按净值序列算逐日回撤（负值，单位比例）。仅用于展示，不重算 B21 的最大回撤。"""
    out: list[float] = []
    peak = -math.inf
    for v in values:
        peak = max(peak, v)
        out.append((v / peak - 1.0) if peak > 0 else 0.0)
    return out


def _stats_for_compare(equity: Sequence[float], benchmark: Sequence[float]) -> dict[str, float | None]:
    """波动/相关/beta：描述「与大盘波动对比」，不进评分、不作为绩效结论。"""
    n = min(len(equity), len(benchmark))
    if n < 3:
        return {"corr": None, "vol_strategy": None, "vol_bench": None, "beta": None}
    er = [(equity[i] / equity[i - 1] - 1.0) for i in range(1, n)]
    br = [(benchmark[i] / benchmark[i - 1] - 1.0) for i in range(1, n)]
    if len(er) < 2:
        return {"corr": None, "vol_strategy": None, "vol_bench": None, "beta": None}
    se, be = st.stdev(er), st.stdev(br)
    if not se or not be:
        return {"corr": None, "vol_strategy": se, "vol_bench": be, "beta": None}
    cov = sum((a - st.mean(er)) * (b - st.mean(br)) for a, b in zip(er, br)) / (len(er) - 1)
    return {
        "corr": cov / (se * be),
        "vol_strategy": se * math.sqrt(244),
        "vol_bench": be * math.sqrt(244),
        "beta": cov / (be * be),
    }


# ---------------------------------------------------------------------------
# SVG 组件（纯字符串生成，无 JS）
# ---------------------------------------------------------------------------
def _svg_lines(
    dates: Sequence[str],
    series: Sequence[tuple[str, str, Sequence[float]]],
    *,
    title: str,
    ylabel: str = "",
    width: int = 940,
    height: int = 290,
) -> str:
    pad_l, pad_r, pad_t, pad_b = 62, 18, 34, 48
    iw, ih = width - pad_l - pad_r, height - pad_t - pad_b
    values = [v for _, _, vals in series for v in vals if isinstance(v, (int, float))]
    if not values:
        return f'<div class="empty">{_e(title)}：无数据</div>'
    lo, hi = min(values), max(values)
    if lo == hi:
        lo, hi = lo - 1, hi + 1
    pad = (hi - lo) * 0.06
    lo, hi = lo - pad, hi + pad

    def px(i: int) -> float:
        return pad_l + iw * i / max(1, len(dates) - 1)

    def py(v: float) -> float:
        return pad_t + ih * (hi - v) / (hi - lo)

    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{_e(title)}" class="chart">',
        f'<text x="{pad_l}" y="20" class="ct">{_e(title)}</text>',
    ]
    for k in range(5):
        gy = pad_t + ih * k / 4
        gv = hi - (hi - lo) * k / 4
        parts.append(
            f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{width - pad_r}" y2="{gy:.1f}" stroke="{LINE}"/>'
        )
        parts.append(
            f'<text x="{pad_l - 8}" y="{gy + 4:.1f}" text-anchor="end" class="ax">{gv:.0f}</text>'
        )
    for k in range(6):
        i = int((len(dates) - 1) * k / 5) if len(dates) > 1 else 0
        parts.append(
            f'<text x="{px(i):.1f}" y="{height - pad_b + 20}" text-anchor="middle" class="ax">'
            f"{_e(dates[i][:7])}</text>"
        )
    for name, color, vals in series:
        points = " ".join(
            f"{px(i):.1f},{py(v):.1f}"
            for i, v in enumerate(vals)
            if isinstance(v, (int, float))
        )
        parts.append(
            f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="2.1" '
            f'stroke-linejoin="round"/>'
        )
    lx = pad_l + 8
    for name, color, _ in series:
        parts.append(
            f'<rect x="{lx}" y="{pad_t + 8}" width="13" height="3" fill="{color}"/>'
            f'<text x="{lx + 18}" y="{pad_t + 13}" class="lg">{_e(name)}</text>'
        )
        lx += 24 + len(name) * 12
    if ylabel:
        parts.append(f'<text x="{pad_l}" y="{height - 10}" class="ax">{_e(ylabel)}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _svg_drawdown(dates: Sequence[str], dd: Sequence[float], *, title: str, width: int = 940, height: int = 210) -> str:
    pad_l, pad_r, pad_t, pad_b = 62, 18, 30, 46
    iw, ih = width - pad_l - pad_r, height - pad_t - pad_b
    if not dd:
        return f'<div class="empty">{_e(title)}：无数据</div>'
    floor = min(dd) * 1.12 or -0.01
    floor = min(floor, -0.01)

    def px(i: int) -> float:
        return pad_l + iw * i / max(1, len(dates) - 1)

    def py(v: float) -> float:
        return pad_t + ih * (0.0 - v) / (0.0 - floor)

    pts = " ".join(f"{px(i):.1f},{py(v):.1f}" for i, v in enumerate(dd))
    poly = f"{pad_l},{py(0):.1f} {pts} {px(len(dd) - 1):.1f},{py(0):.1f}"
    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{_e(title)}" class="chart">',
        f'<text x="{pad_l}" y="19" class="ct">{_e(title)}</text>',
    ]
    for k in range(4):
        v = floor * k / 3
        gy = py(v)
        parts.append(
            f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{width - pad_r}" y2="{gy:.1f}" stroke="{LINE}"/>'
        )
        parts.append(
            f'<text x="{pad_l - 8}" y="{gy + 4:.1f}" text-anchor="end" class="ax">{v * 100:.0f}%</text>'
        )
    for k in range(6):
        i = int((len(dates) - 1) * k / 5) if len(dates) > 1 else 0
        parts.append(
            f'<text x="{px(i):.1f}" y="{height - pad_b + 20}" text-anchor="middle" class="ax">'
            f"{_e(dates[i][:7])}</text>"
        )
    parts.append(f'<polygon points="{poly}" fill="{WARN}" opacity="0.20"/>')
    parts.append(f'<polyline points="{pts}" fill="none" stroke="{WARN}" stroke-width="1.6"/>')
    parts.append("</svg>")
    return "".join(parts)


def _svg_bars(
    items: Sequence[tuple[str, float]],
    *,
    title: str,
    width: int = 940,
    height: int = 250,
) -> str:
    if not items:
        return f'<div class="empty">{_e(title)}：无数据</div>'
    pad_l, pad_r, pad_t, pad_b = 66, 18, 34, 52
    iw, ih = width - pad_l - pad_r, height - pad_t - pad_b
    vals = [v for _, v in items]
    hi = max(vals + [0.0])
    lo = min(vals + [0.0])
    if hi == lo:
        hi, lo = hi + 1, lo - 1
    span = hi - lo
    hi += span * 0.10
    lo -= span * 0.10

    def py(v: float) -> float:
        return pad_t + ih * (hi - v) / (hi - lo)

    zero = py(0)
    slot = iw / len(items)
    bw = min(slot * 0.72, 34)
    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{_e(title)}" class="chart">',
        f'<text x="{pad_l}" y="20" class="ct">{_e(title)}</text>',
    ]
    for k in range(5):
        v = hi - (hi - lo) * k / 4
        gy = pad_t + ih * k / 4
        parts.append(
            f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{width - pad_r}" y2="{gy:.1f}" stroke="{LINE}"/>'
        )
        parts.append(
            f'<text x="{pad_l - 8}" y="{gy + 4:.1f}" text-anchor="end" class="ax">{v / 1000:.0f}k</text>'
        )
    parts.append(f'<line x1="{pad_l}" y1="{zero:.1f}" x2="{width - pad_r}" y2="{zero:.1f}" stroke="{INK}" stroke-width="1"/>')
    step = max(1, len(items) // 12)
    for i, (label, v) in enumerate(items):
        cx = pad_l + slot * (i + 0.5)
        top = min(py(v), zero)
        h = max(1.5, abs(py(v) - zero))
        color = UP if v >= 0 else DOWN
        parts.append(
            f'<rect x="{cx - bw / 2:.1f}" y="{top:.1f}" width="{bw:.1f}" height="{h:.1f}" fill="{color}" opacity="0.88"><title>{_e(label)}: {v:,.0f}</title></rect>'
        )
        if i % step == 0 or i == len(items) - 1:
            parts.append(
                f'<text x="{cx:.1f}" y="{height - pad_b + 20}" text-anchor="middle" class="ax">{_e(label[-7:])}</text>'
            )
    parts.append("</svg>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# HTML 片段
# ---------------------------------------------------------------------------
def _table(headers: Sequence[str], rows: Iterable[Sequence[Any]], *, cls: str = "") -> str:
    out = [f'<table class="{_e(cls)}">', "<thead><tr>"]
    out.extend(f"<th>{_e(h)}</th>" for h in headers)
    out.append("</tr></thead><tbody>")
    for row in rows:
        out.append("<tr>")
        out.extend(f"<td>{_e(c)}</td>" for c in row)
        out.append("</tr>")
    out.append("</tbody></table>")
    return "".join(out)


def _params_section() -> str:
    """参数表取自注册表 standard 档；R29 后只把证据不足的项标为初值。"""
    from src.assistant.config.overrides import ParamSet
    from src.assistant.config.presets import PARAM_SPECS, Preset

    groups: dict[str, list[tuple[str, Any, bool, str]]] = {}
    for key, spec in PARAM_SPECS.items():
        value = spec.value_for(Preset.STANDARD)
        groups.setdefault(spec.group, []).append((key, value, spec.provisional, spec.description))
    pending = [key for key, spec in PARAM_SPECS.items() if spec.provisional]
    param_hash = ParamSet.build(Preset.STANDARD).param_hash[:10]
    group_names = {
        "stage": "阶段判定", "action": "动作门槛", "weight": "评分权重", "risk": "风险规则",
        "position": "仓位规则", "plan": "条件计划", "display": "展示与推送",
        "backtest": "回测健康度", "schedule": "调度",
    }
    if pending:
        pending_text = (
            f"仍标 <span class='tag'>初值</span> 的 {len(pending)} 项是 "
            + "、".join(f"<code>{_e(key)}</code>" for key in pending)
            + "，证据不足，等复核后再定。"
        )
    else:
        pending_text = (
            "原 5 项证据不足的风险参数（<code>risk_severe_drop_pct</code> / "
            "<code>risk_pctile_low</code> / <code>risk_pctile_high</code> / "
            "<code>stop_l1_ratio</code> / <code>stop_l2_pct</code>）已按用户 2026-12-03 "
            "决定锁定；<strong>「锁定」不等于「验证通过」</strong>——它们仍未经回看，"
            "只是按用户决定先固定数值。"
        )
    parts = [
        '<section id="params"><h2>一、策略参数</h2>',
        '<p class="note">取自参数注册表 <code>standard</code> 档（共 '
        f"{len(PARAM_SPECS)} 项）。R29 / D-47 已对原 24 项 <code>provisional</code> "
        "初值逐项裁决：<strong>19 项有依据定稿、5 项按用户决定锁定</strong>；"
        "<strong>数值零改动</strong>，"
        f"<code>param_hash</code> 仍为 <code>{param_hash}…</code>，"
        "全部回测基线继续有效。"
        + pending_text
        + "逐项依据与强度见 "
        "<code>deliverables/param-finalization-20261202/</code>。"
        "实际回放口径见下表，二者不一致时以回放口径为准。</p>",
    ]
    # 参数表自带 <code>/<span> 标签，不能走会再转义一次的 _table()，否则
    # <code>key</code> 会显示成字面文本、说明里的「<」会变成 &amp;lt;（旧版双重转义）。
    # 这里就地拼一次，每个字段只转义一次，标签原样保留。
    rows: list[str] = []
    for group, items in groups.items():
        for key, value, provisional, desc in items:
            status = '<span class="tag">初值</span>' if provisional else "已定"
            rows.append(
                "<tr>"
                f"<td>{_e(group_names.get(group, group))}</td>"
                f"<td><code>{_e(key)}</code></td>"
                f"<td>{_e(value)}</td>"
                f"<td>{status}</td>"
                f"<td>{_e(desc[:110])}</td>"
                "</tr>"
            )
    parts.append(
        '<table class="param-table"><thead><tr>'
        + "".join(f"<th>{_e(h)}</th>" for h in ("分组", "参数", "标准档取值", "状态", "说明"))
        + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
    )
    parts.append("</section>")
    return "".join(parts)


def _runtime_section(case: Mapping[str, Any]) -> str:
    stats = case["data"]["stats"]
    coords = stats.get("coords") or {}
    health = stats.get("health") or {}
    rows = [
        ("坐标模式", f"{_e(coords.get('mode'))}｜技术面 {_e(coords.get('technical'))}｜现金 {_e(coords.get('cash'))}"),
        ("价格口径", _e(stats.get("adjust"))),
        ("初始资金", _money((stats.get("ledger") or {}).get("capital"), False)),
        ("卖出建议回写", _e(stats.get("sell_writeback")) + ("（减仓只一次）" if stats.get("sell_trim_once") else "")),
        ("红利率 / 股息税", f"{_num(stats.get('dividend_tax_rate'), 2)}"),
        ("入场门禁", _e((stats.get("entry_gate") or {}).get("gate"))),
        ("出场规则系数", "止盈 " + _num((stats.get("exit_factors") or {}).get("take_profit_factor"))
         + " ×（阻力−入场）/ 止损 " + _num((stats.get("exit_factors") or {}).get("stop_loss_factor"))
         + " ×（入场−支撑）/ 最长 " + str((stats.get("exit_factors") or {}).get("max_hold_days")) + " 个交易日"),
        ("回放交易日", str(stats.get("trading_days_replayed"))),
        ("版本", _e(stats.get("calc_version"))),
        ("阶段切换判据", _num((health.get("stage_core_transition_per_year") or {}).get("median")) + " 次/年"
         + "（方向性转换，通过判据）"),
        ("连续观望", _num((health.get("max_watch_days") or {}).get("median")) + " 日（诊断读数，不参与通过判定）"),
    ]
    return (
        '<section id="runtime"><h2>二、实际回放口径</h2>'
        + _table(["项目", "取值"], rows, cls="kv")
        + "</section>"
    )


def _core_cards(case: Mapping[str, Any]) -> str:
    stats = case["data"]["stats"]
    b21 = stats.get("b21") or {}
    ledger = stats.get("ledger") or {}
    cards = [
        ("年化收益", _pct(ledger.get("annualized_return_pct"))),
        ("期末净值", _money(ledger.get("final_equity"), False)),
        ("最大回撤", _pct(ledger.get("max_drawdown_pct"))),
        ("区间收益", _pct(ledger.get("total_return_pct"))),
        ("闭合回合", str(b21.get("trades"))),
        ("胜率", _pct(b21.get("win_rate"), 1)),
        ("盈亏比", _num(b21.get("payoff"))),
        ("平均仓位", _pct(ledger.get("avg_exposure_pct"), 1)),
    ]
    parts = ['<div class="cards">']
    for label, value in cards:
        parts.append(f'<div class="card"><span class="k">{_e(label)}</span><span class="v">{_e(value)}</span></div>')
    parts.append("</div>")
    return "".join(parts)


def _bucket_rows(buckets: Mapping[str, Any]) -> list[list[str]]:
    rows = []
    for key, v in sorted(
        buckets.items(), key=lambda kv: (kv[1] or {}).get("net_pnl", 0), reverse=True
    ):
        v = v or {}
        rows.append(
            [
                _e(key),
                str(v.get("trades")),
                _pct(v.get("win_rate"), 1),
                _money(v.get("net_pnl")),
                _money(v.get("avg_pnl")),
                _num(v.get("payoff")),
                _num(v.get("avg_days"), 1),
            ]
        )
    return rows


def _case_section(case: Mapping[str, Any], idx: int) -> str:
    data = case["data"]
    stats = data["stats"]
    b21 = stats.get("b21") or {}
    ledger = stats.get("ledger") or {}
    rounds = data.get("rounds") or []
    idx_rows = case.get("index") or []
    dates = [row["day"] for row in ledger.get("curve") or []]
    equity = [float(row["equity"]) for row in ledger.get("curve") or []]
    bench_map = dict(idx_rows)
    bench = [bench_map.get(d) for d in dates]
    bench_aligned = [v for v in bench if v is not None]
    if len(bench_aligned) == len(equity) and len(equity) >= 3:
        cmp = _stats_for_compare(equity, bench_aligned)
        cmp_rows = [
            ["策略年化波动", _pct(cmp["vol_strategy"])],
            ["上证年化波动", _pct(cmp["vol_bench"])],
            ["日收益相关系数", _num(cmp["corr"], 3)],
            ["Beta（对上证）", _num(cmp["beta"], 3)],
            ["策略区间收益", _pct(ledger.get("total_return_pct"))],
            ["上证区间收益", _pct(bench_aligned[-1] / bench_aligned[0] - 1.0)],
        ]
        chart_series = [
            ("策略净值", ACCENT, _normalize(equity)),
            ("上证指数", MUTED, _normalize(bench_aligned)),
        ]
        cmp_table = _table(["对比项", "数值"], cmp_rows, cls="kv")
    else:
        cmp_table = '<p class="warn">该区间没有对齐的上证日线，跳过波动对比。</p>'
        chart_series = [("策略净值", ACCENT, _normalize(equity))]

    by_year = b21.get("by_year") or {}
    year_rows = [
        [y, str(v.get("trades")), _pct(v.get("win_rate"), 1), _money(v.get("net_pnl")), _money(v.get("avg_pnl"))]
        for y, v in sorted(by_year.items())
    ]
    by_month = b21.get("by_month") or {}
    month_rows = [
        [m, str(v.get("trades")), _pct(v.get("win_rate"), 1), _money(v.get("net_pnl"))]
        for m, v in sorted(by_month.items())
    ]
    monthly_bars = [(m, float(v.get("net_pnl") or 0)) for m, v in sorted(by_month.items())]
    yearly_bars = [(y, float(v.get("net_pnl") or 0)) for y, v in sorted(by_year.items())]

    round_rows = [
        [
            r.get("code"), r.get("entry_date"), r.get("exit_date"), r.get("exit_reason"),
            str(r.get("days_held")), _price(r.get("entry_price")), _price(r.get("exit_price")),
            _money(r.get("net_pnl")),
        ]
        for r in rounds
        if r.get("closed")
    ][:80]

    parts = [
        f'<section id="case-{idx}" class="case">',
        f'<h2>{idx}. {_e(case["label"])}</h2>',
        _core_cards(case),
        '<div class="grid2">',
        "<div>" + _svg_lines(dates, chart_series, title="净值 vs 上证（起点=100）") + "</div>",
        "<div>" + _svg_drawdown(dates, _drawdowns(equity), title="净值回撤（逐日）") + "</div>",
        "</div>",
        '<h3>与大盘波动对比</h3>' + cmp_table,
        '<h3>年度盈亏</h3>',
        _table(["年份", "回合", "胜率", "净盈亏", "单笔均值"], year_rows),
        _svg_bars(yearly_bars, title="按出场年份的净盈亏"),
        '<h3>月度盈亏</h3>',
        _table(["月份", "回合", "胜率", "净盈亏"], month_rows),
        _svg_bars(monthly_bars, title="按出场月份的净盈亏"),
        '<h3>个股验证</h3>',
        _table(
            ["代码", "回合", "胜率", "净盈亏", "单笔", "盈亏比", "平均持有"],
            _bucket_rows(b21.get("by_code") or {}),
        ),
        "<h3>板块 / 阶段 / 动作</h3>",
        '<div class="grid3">',
        "<div><b>板块</b>" + _table(["板块", "回合", "胜率", "净盈亏"], [[r[0], r[1], r[2], r[3]] for r in _bucket_rows(b21.get("by_sector") or {})]) + "</div>",
        "<div><b>阶段</b>" + _table(["阶段", "回合", "胜率", "净盈亏"], [[r[0], r[1], r[2], r[3]] for r in _bucket_rows(b21.get("by_stage") or {})]) + "</div>",
        "<div><b>动作</b>" + _table(["动作", "回合", "胜率", "净盈亏"], [[r[0], r[1], r[2], r[3]] for r in _bucket_rows(b21.get("by_action") or {})]) + "</div>",
        "</div>",
        f"<details><summary>逐笔闭合回合（前 {len(round_rows)} 笔）</summary>",
        _table(
            ["代码", "入场", "出场", "出场原因", "持有日", "入场价", "出场价", "净盈亏"],
            round_rows,
        ),
        "</details>",
        "</section>",
    ]
    return "".join(parts)


def _health_section(cases: Sequence[Mapping[str, Any]]) -> str:
    rows = []
    for case in cases:
        h = case["data"]["stats"].get("health") or {}
        checks = h.get("checks") or {}
        rows.append(
            [
                case["label"],
                "✅" if h.get("all_passed") else "❌",
                "✅" if checks.get("action_distribution") else "❌",
                "✅" if checks.get("flip_rate") else "❌",
                "✅" if checks.get("stage_switch") else "❌",
                "✅" if checks.get("rewrite_conflict") else "❌",
                _num((h.get("max_watch_days") or {}).get("median")) + " 日（诊断）",
            ]
        )
    return (
        '<section id="health"><h2>链路健康度</h2>'
        '<p class="note">五项中「连续观望」自 2026-12-01 起为诊断读数（D-46 / R27），'
        '不参与通过判定；塌缩仍由需求 §5.4 三道反向校验承担。</p>'
        + _table(
            ["区间", "全部通过", "动作分布", "翻转率", "阶段切换", "改写归因", "连续观望"],
            rows,
        )
        + "</section>"
    )


def _cross_section(cases: Sequence[Mapping[str, Any]]) -> str:
    rows = []
    for case in cases:
        s = case["data"]["stats"]
        L = s.get("ledger") or {}
        rows.append(
            [
                case["label"],
                _pct(L.get("annualized_return_pct")),
                _pct(L.get("total_return_pct")),
                _pct(L.get("max_drawdown_pct")),
                _pct(L.get("avg_exposure_pct"), 1),
                _money(L.get("final_equity"), False),
                str(s.get("closed")),
            ]
        )
    return (
        '<section id="cross"><h2>跨样本对照</h2>'
        '<p class="note">三样本 × 两区间，全部使用同一口径（双坐标 + ROE −20% 门槛 + '
        '卖出回写 off）。「随机」池为对照组，不参与策略结论。</p>'
        + _table(
            ["区间", "年化", "区间收益", "最大回撤", "平均仓位", "期末净值", "闭合回合"],
            rows,
        )
        + "</section>"
    )


def _exit_rules_section() -> str:
    """把逐笔回合里最容易误读的出场规则写清楚（用户 2026-12-01 六问）。"""
    return """
<section id="exit-rules"><h2>出场规则说明（逐笔回合怎么读）</h2>
<ol>
<li><b>最长持有 60 个交易日</b>：来自 <code>src/assistant/backtest.py</code> 的
    <code>RoundConfig.max_hold_days=60</code>。<span class="warn">它不是「到 60 天给一条卖出建议」——
    账本 <code>settle()</code> 每天推进 <code>days_held</code>，达到 60 就**直接按当日收盘成交平仓**
    （出场原因记 <code>max_hold</code>），不经过守卫链、不挂单、不产生建议。</span>
    守卫链只决定买/卖建议与仓位，出场成交统一由账本规则驱动；守卫链里没有 max_hold 这条规则。
    实测红利·主 28 笔、蓝筹·主 26 笔属于这类强平。
    它是回测参数而非需求 §5.5 的止损阈值，也不等于卡片历史保留 60 日（那是另一回事）。</li>
<li><b>take_profit 不是固定百分比</b>：回放里 <code>take_profit_factor=1.0</code>、<code>stop_loss_factor=1.0</code>
    是**结构位距离的缩放系数**，不是「涨 X% 止盈 / 跌 Y% 止损」的阈值。出场价取自当日结论的关键价位：
    <b>最近支撑（低于入场价）作止损、最近阻力（高于入场价）作止盈</b>（需求 §5.3 结构破坏口径）；
    系数为 2.0 时才是「入场价 + 2 ×（阻力−入场价）」。没有支撑/阻力时出场价为 <code>None</code>，
    不凭空造一个百分比。</li>
<li><b>止损时买卖价不一样，亏损来自价差 × 股数</b>：逐笔回合的入场/出场价是成交价，
    例如 <code>601077</code> 是 <b>6.01 入 → 5.80 出</b>，价差 −0.21 × 700 股 ≈ −1,470，加双边成本后
    净亏约 −1,898。<span class="warn">旧版报告把价格用整数格式显示成「6→6」，看起来像同价成交却大亏，
    那是**报告显示错误**，不是回测错误；现改为两位小数。</span></li>
<li><b>止损条件</b>：<code>portfolio_ledger._exit_price</code>——当日最低价 <code>bar.low ≤ stop_loss</code>
    即触发，成交价取 min(开盘价, 止损价)：跳空低开时按开盘成交、盘中触及按止损价成交。
    优先级为「止损 → 止盈 → 最长持有」，止损先判；有效跌破按需求 §5.5 的 L1/L2 分级止损失真，
    回测里简化为整笔平仓（做 T 与分级减仓未建模）。</li>
<li><b>为什么价格有小数</b>：技术面用含分红前复权序列，计划价位又是结构位（均线/箱体/前高前低算出来的），
    本来就不是整数；挂单时按当日 <code>adj/raw</code> 因子换算到现金坐标，因此逐笔保留两位小数。</li>
<li><b>卖出建议回写（D-44）是什么</b>：守卫链每天会给「减仓 / 清仓」建议，但原版账本只生成建议、
    <b>不回写成交</b>（出场只认止损/止盈/到期）。D-44 给它加了 <code>queue_sell</code> /
    <code>execute_sells</code>：T 日收盘后的建议最早 T+1 开盘成交，清仓全平、减仓卖一半（取整手）、
    T+1 硬约束、停牌顺延。实测收益方向不一致（双坐标下年化差 +4.68pp、t=2.42，但单坐标仅 t=1.06），
    <b>结论对坐标选择敏感，未采纳为默认</b>，开关 <code>sell_writeback</code> 保持 <code>off</code>，
    只留作对照。</li>
</ol>
</section>
"""


def _caveats() -> str:
    return """
<section id="caveats"><h2>口径、局限与已否结论</h2>
<ul>
<li><b>双坐标（D-45，已采纳为唯一口径）</b>：技术面用含分红前复权序列，现金按不复权价结算；
    计划价位在下单日按 adj/raw 换算，持仓浮盈按当日因子换算。实测收益无变化（−0.15pp，t=−0.08），
    但最大回撤 <b>6/6 一致变差</b>（均值 −1.06pp，t=−8.83）——除权日「假跌破」原本在替策略自动减仓。
    旧账本基线（16.40% / 15.53% / −14.35% 等）已作废，不得再引用。</li>
<li><b>ROE −20% 门槛（2026-12-01 裁决）</b>：挡住 601009 那 15 期缓降误报，但<b>真实改变了收益</b>：
    红利·主年化 11.80% → 17.46%，随机·主 −11.83% → −8.25%，其余四区间逐笔不变。
    年化差均值 +1.54pp、t=1.52（<b>不显著</b>），影响只来自两只标的，不能当成发现 alpha。</li>
<li><b>卖出建议回写（D-44，未采纳）</b>：机制已补齐（次日开盘成交、T+1、停牌顺延），
    但双坐标下年化差 +4.68pp / t=2.42 只在两个区间成立，同池相邻年份配对结论反向；
    单坐标下 t 仅 1.06。结论对坐标选择敏感，默认保持 <code>off</code>。</li>
<li><b>连续观望（D-46）</b>：实测中位 214–460 日 vs 20 日线差一个数量级，已降为诊断读数，
    真实链路塌缩仍由动作分布 / 翻转率 ≤25% / 阶段切换 ≤8 次/年三道硬判据抓。</li>
<li><b>数据边界</b>：本地库自 2023-11-17 起，做不出第三个独立年度；审计意见接口实测不可得，
    字段保持 False 并注明「未核查」而非「核查后没问题」；回测不含部分成交、涨跌停无法成交、
    做 T 与分级止损的多档减仓，红利税按固定比例一次性扣除。</li>
<li><b>用途</b>：本报告是策略验证与调参材料，<b>不构成投资建议</b>；回测结果不进评分、不进卡片、不进推送。</li>
</ul></section>
"""


def build_html(cases: Sequence[Mapping[str, Any]], *, generated: str) -> str:
    css = f"""
:root {{ --ink:{INK}; --muted:{MUTED}; --line:{LINE}; --up:{UP}; --down:{DOWN}; --accent:{ACCENT}; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; padding:0 0 28px; background:#f6f8fb; color:var(--ink);
  font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
  font-size:12.5px; line-height:1.42; }}
.wrap {{ max-width:1240px; margin:0 auto; padding:0 16px; }}
header {{ background:linear-gradient(135deg,#17324d,#1f5f99); color:#fff; padding:18px 0 16px; margin-bottom:12px; }}
header h1 {{ margin:0 0 4px; font-size:22px; letter-spacing:.4px; }}
header .meta {{ opacity:.86; font-size:11.5px; }}
section {{ background:#fff; border:1px solid var(--line); border-radius:8px; padding:14px 16px; margin:0 0 12px; }}
h2 {{ font-size:17px; margin:0 0 9px; padding-bottom:5px; border-bottom:2px solid var(--accent); }}
h3 {{ font-size:14px; margin:14px 0 6px; color:#274060; }}
.note {{ color:var(--muted); font-size:11.5px; margin:0 0 8px; }}
.warn {{ color:var(--up); font-size:11.5px; }}
table {{ width:100%; border-collapse:collapse; font-size:11.5px; margin:5px 0 9px; }}
th,td {{ border-bottom:1px solid var(--line); padding:3px 6px; text-align:right; }}
th:first-child,td:first-child {{ text-align:left; }}
th {{ background:#f1f5f9; color:#40536b; font-weight:600; white-space:nowrap; }}
tbody tr:hover {{ background:#fafcff; }}
code {{ background:#eef2f7; padding:0 4px; border-radius:3px; font-size:11px; }}
.tag {{ background:#fff4d6; color:#8a5a00; border-radius:3px; padding:0 4px; font-size:10px; white-space:nowrap; }}
.cards {{ display:grid; grid-template-columns:repeat(8,1fr); gap:7px; margin:8px 0 12px; }}
.card {{ background:#f7f9fc; border:1px solid var(--line); border-radius:6px; padding:7px 9px; }}
.card .k {{ display:block; color:var(--muted); font-size:10.5px; white-space:nowrap; }}
.card .v {{ display:block; font-size:16px; font-weight:650; margin-top:2px; }}
.grid2,.grid3 {{ display:grid; gap:9px; }}
.grid2 {{ grid-template-columns:1fr 1fr; }}
.grid3 {{ grid-template-columns:repeat(3,1fr); }}
.grid3 table {{ font-size:11px; }}
.chart {{ width:100%; height:auto; display:block; }}
.ct {{ font-size:12px; font-weight:600; fill:#274060; }}
.ax {{ font-size:10px; fill:#8090a0; }}
.lg {{ font-size:10px; fill:#5c6b7a; }}
.empty {{ padding:10px; background:#f8fafc; color:var(--muted); border-radius:5px; }}
details {{ margin-top:6px; }}
summary {{ cursor:pointer; color:var(--accent); font-size:11.5px; padding:3px 0; }}
ul,ol {{ padding-left:18px; margin:6px 0; }}
li {{ margin-bottom:4px; }}
.kv td:first-child {{ width:32%; }}
@media(max-width:1000px) {{ .cards {{ grid-template-columns:repeat(4,1fr); }} .grid2,.grid3 {{ grid-template-columns:1fr; }} }}
"""
    body = [
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        "<title>股票分析助手 · 策略验证报告</title>",
        f"<style>{css}</style></head><body>",
        "<header><div class='wrap'><h1>股票分析助手 · 策略验证报告</h1>",
        f"<div class='meta'>生成时间：{_e(generated)}　｜　口径：双坐标 + ROE −20% 门槛　｜　"
        "数据源：账本回放 JSON 与同源上证日线</div></div></header>",
        "<div class='wrap'>",
        '<section id="summary"><h2>摘要</h2>',
        '<p class="note">本报告只排版既有回放结果，不重算策略指标；'
        '用于验证策略与参数，不构成投资建议。下列不利结论如实列出，详见末节。</p>',
        _cross_section(cases),
        "</section>",
        _params_section(),
        _runtime_section(cases[0]),
        _exit_rules_section(),
        _health_section(cases),
    ]
    for i, case in enumerate(cases, start=3):
        body.append(_case_section(case, i))
    body.append(_caveats())
    body.append("</div></body></html>")
    return "".join(body)


def _parse_case(raw: str) -> tuple[str, Path, Path]:
    """LABEL=replay.json:index.db"""
    if "=" not in raw or ":" not in raw:
        raise argparse.ArgumentTypeError("格式应为 名称=回放.json:指数库.db")
    label, rest = raw.split("=", 1)
    replay, db = rest.rsplit(":", 1)
    replay_path = Path(replay)
    db_path = Path(db)
    if not replay_path.is_absolute():
        candidate = ROOT / replay_path
        replay_path = candidate if candidate.exists() else CACHE / replay_path
    if not db_path.is_absolute():
        candidate = ROOT / db_path
        db_path = candidate if candidate.exists() else CACHE / db_path
    return label, replay_path, db_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", required=True, type=_parse_case,
                        help="可重复：名称=回放.json:指数库.db")
    parser.add_argument("--index-csv", default=None,
                        help="指数库无法读取时的备用 CSV（date,close 列）")
    parser.add_argument("--out", required=True, help="输出 HTML 路径")
    args = parser.parse_args()

    cases: list[dict[str, Any]] = []
    for label, replay_path, db_path in args.case:
        data = _load(replay_path)
        try:
            idx = _index_from_db(db_path)
        except Exception:
            if not args.index_csv:
                raise
            idx = _index_from_csv(Path(args.index_csv))
        cases.append({"label": label, "data": data, "index": idx})
        print(f"读入 {label}: {replay_path.name}, 指数 {len(idx)} 根")

    out = Path(args.out)
    if not out.is_absolute():
        out = ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    html_text = build_html(cases, generated=generated)
    out.write_text(html_text, encoding="utf-8", newline="\n")
    print(f"报告已生成: {out} ({len(html_text):,} bytes)")


if __name__ == "__main__":
    main()
