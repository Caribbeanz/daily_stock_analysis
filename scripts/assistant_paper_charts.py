# -*- coding: utf-8 -*-
"""纸面回看验收用的内嵌 SVG 图表（纯字符串生成，无 JS、无外部资源）。

为什么单独一个模块：``§9.2人工验收表`` 的第 2 部分要求人「看图和卡片对不对」，而在此之前
那张表**只有数字没有图**——用户明确反馈「缺乏图表，无法人眼看图做出判断」。没有图，
「阶段是否对得上真实盘面」「价位是不是真实支撑/阻力」这两项根本无法判。

产出三类图，各自对应一项人工判断：

1. :func:`kline_svg` —— 日 K 线 + MA5/10/20 + 箱体上下沿 + support/resistance/invalid
   水平线 + 成交量。用于看阶段（S1–S5）与关键价位是否落在图上真实的位置。
2. :func:`pctile_svg` —— PE/PB 历史分位序列 + 0.2/0.8 边界。用于判断估值极端值是否
   真实历史极值（原本被误归为「看图项」，其实要看的是这条序列，不是 K 线）。
3. :func:`dividend_table` —— 除权事件明细。分红「与公告一致」要对照公告，同样不是看图，
   表格才是对的载体。

配色遵循 A 股习惯：**涨红跌绿**。
"""
from __future__ import annotations

from datetime import date
from typing import Any, Sequence

__all__ = ["kline_svg", "pctile_svg", "dividend_table", "facts_table"]

UP = "#c62828"      # 涨（红）
DOWN = "#0a7d33"    # 跌（绿）
MA5 = "#f9a825"
MA10 = "#1565c0"
MA20 = "#6a1b9a"
GRID = "#e6e6e6"
AXIS = "#888"
SUP = "#1565c0"
RES = "#ef6c00"
INV = "#c62828"
BOX_FILL = "#eceff1"
VOL_UP = "#ef9a9a"
VOL_DOWN = "#a5d6a7"

PAD_L, PAD_R, PAD_T, PAD_B = 56, 104, 50, 26


def _e(text: Any) -> str:
    return (
        str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _sma(values: Sequence[float], window: int) -> list[float | None]:
    out: list[float | None] = []
    for i in range(len(values)):
        out.append(sum(values[i - window + 1: i + 1]) / window if i >= window - 1 else None)
    return out


def kline_svg(
    bars: Sequence[tuple],
    *,
    levels: Sequence[tuple[float, str, str]] = (),
    box: dict[str, Any] | None = None,
    show: int = 120,
    title: str = "",
    width: int = 940,
    price_h: int = 300,
    vol_h: int = 74,
) -> str:
    """日 K 线 + 均线 + 箱体 + 关键价位 + 成交量（最近 ``show`` 根）。

    ``bars``：``(trade_date, open, high, low, close, volume)`` 升序，末日即卡片日期。
    ``levels``：``(price, kind, source)``，kind ∈ support/resistance/invalid。
    ``box``：``{high, low, valid, width, up_touches, down_touches}`` 或 ``None``。
    """
    if not bars:
        return f'<div class="empty">{_e(title)}：无 K 线数据</div>'

    full = list(bars)
    closes_all = [b[4] for b in full]
    ma_all = {k: _sma(closes_all, k) for k in (5, 10, 20)}

    bars = full[-show:]
    offset = len(full) - len(bars)
    n = len(bars)
    closes = [b[4] for b in bars]
    highs = [b[2] for b in bars]
    lows = [b[3] for b in bars]
    vols = [b[5] or 0.0 for b in bars]

    hi = max(highs)
    lo = min(lows)
    for price, _k, _s in levels:
        hi = max(hi, price)
        lo = min(lo, price)
    if box:
        hi = max(hi, box["high"])
        lo = min(lo, box["low"])
    if hi <= lo:
        hi, lo = lo + 1.0, lo - 1.0
    pad = (hi - lo) * 0.05
    hi, lo = hi + pad, lo - pad

    iw = width - PAD_L - PAD_R
    ih = price_h - PAD_T - PAD_B

    def px(i: int) -> float:
        return PAD_L + iw * (i + 0.5) / max(1, n)

    def py(v: float) -> float:
        return PAD_T + ih * (hi - v) / (hi - lo)

    step = iw / max(1, n)
    body_w = max(1.2, step * 0.62)

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {price_h + vol_h}" role="img" '
        f'aria-label="{_e(title)}" class="chart">',
        f'<text x="{PAD_L}" y="18" class="ct">{_e(title)}</text>',
    ]

    # 网格与左轴
    for k in range(5):
        gy = PAD_T + ih * k / 4
        gv = hi - (hi - lo) * k / 4
        parts.append(f'<line x1="{PAD_L}" y1="{gy:.1f}" x2="{width - PAD_R}" y2="{gy:.1f}" '
                     f'stroke="{GRID}"/>')
        parts.append(f'<text x="{PAD_L - 7}" y="{gy + 4:.1f}" text-anchor="end" class="ax">'
                     f'{gv:.2f}</text>')

    # 箱体带
    if box and box.get("valid"):
        y1, y2 = py(box["high"]), py(box["low"])
        parts.append(
            f'<rect x="{PAD_L}" y="{y1:.1f}" width="{iw}" height="{max(1.0, y2 - y1):.1f}" '
            f'fill="{BOX_FILL}" opacity="0.75"/>'
        )

    # 关键价位水平线（右侧贴标签）
    kind_color = {"support": SUP, "resistance": RES, "invalid": INV}
    kind_name = {"support": "支撑", "resistance": "压力", "invalid": "失效位"}

    # 标签避让：把「价位标签 + 收盘标注」放一起，按 y 排序后自上而下保证间距 ≥ LABEL_GAP。
    # 旧实现是「逐个往下推 + 只查已画过的」，会把标签推到下一个更靠下的标签位置上
    # （实测 7 张图里 5 张出现 0.9~9.9px 重叠，文字糊在一起）——所以必须先排序再顺序扫描。
    LABEL_GAP = 11.5
    items: list[tuple[float, str]] = [(py(price), f"L{i}") for i, (price, _k, _s)
                                      in enumerate(sorted(levels, key=lambda x: x[0], reverse=True))]
    items.append((py(closes[-1]), "CLOSE"))
    items.sort()
    draw_y: dict[str, float] = {}
    prev = -1e9
    for y, key in items:
        ly = max(y, prev + LABEL_GAP)
        draw_y[key] = ly
        prev = ly
    # 整体若越过价格区下边界，则整体上移，避免标签跑进成交量区
    if draw_y:
        overflow = max(draw_y.values()) - (price_h - PAD_B + 8)
        if overflow > 0:
            draw_y = {k: v - overflow for k, v in draw_y.items()}

    ordered_levels = sorted(levels, key=lambda x: x[0], reverse=True)
    for i, (price, kind, _src) in enumerate(ordered_levels):
        y = py(price)
        ly = draw_y[f"L{i}"]
        color = kind_color.get(kind, AXIS)
        parts.append(
            f'<line x1="{PAD_L}" y1="{y:.1f}" x2="{width - PAD_R}" y2="{y:.1f}" '
            f'stroke="{color}" stroke-width="1.1" stroke-dasharray="5,3" opacity="0.85"/>'
        )
        # 标签被推开时画一条细引线，避免读者误读成「标签就在这条高度上」
        if abs(ly - y) > 0.6:
            parts.append(
                f'<line x1="{width - PAD_R - 6}" y1="{y:.1f}" x2="{width - PAD_R + 2}" y2="{ly:.1f}" '
                f'stroke="{color}" stroke-width="0.7" opacity="0.55"/>'
            )
        parts.append(
            f'<text x="{width - PAD_R + 5}" y="{ly + 3.5:.1f}" class="lv" fill="{color}">'
            f'{kind_name.get(kind, kind)} {price:.2f}</text>'
        )

    # K 线烛台
    for i, (_d, o, h, l, c, _v) in enumerate(bars):
        x = px(i)
        color = UP if c >= o else DOWN
        bw = abs(py(c) - py(o))
        top = min(py(o), py(c))
        parts.append(f'<line x1="{x:.1f}" y1="{py(h):.1f}" x2="{x:.1f}" y2="{py(l):.1f}" '
                     f'stroke="{color}" stroke-width="0.9"/>')
        parts.append(
            f'<rect x="{x - body_w / 2:.1f}" y="{top:.1f}" width="{body_w:.1f}" '
            f'height="{max(0.9, bw):.1f}" fill="{color}" stroke="{color}" stroke-width="0.5"/>'
        )

    # 均线
    for window, color, label in ((5, MA5, "MA5"), (10, MA10, "MA10"), (20, MA20, "MA20")):
        series = ma_all[window][offset:]
        pts = " ".join(
            f"{px(i):.1f},{py(v):.1f}" for i, v in enumerate(series) if v is not None
        )
        if pts:
            parts.append(f'<polyline points="{pts}" fill="none" stroke="{color}" '
                         f'stroke-width="1.5" stroke-linejoin="round"/>')

    # 末日竖线标记
    last_x = px(n - 1)
    parts.append(f'<line x1="{last_x:.1f}" y1="{PAD_T}" x2="{last_x:.1f}" '
                 f'y2="{price_h - PAD_B}" stroke="#333" stroke-width="0.8" '
                 f'stroke-dasharray="3,3" opacity="0.6"/>')

    # 右轴收盘标注（用避让后的 y，且画在最上层，避免被价位标签压住）
    close_y = draw_y["CLOSE"]
    parts.append(
        f'<text x="{width - PAD_R + 5}" y="{close_y + 3.5:.1f}" class="lv" '
        f'fill="#111" font-weight="700">收 {closes[-1]:.2f}</text>'
    )

    # 成交量
    vt = price_h
    vh = vol_h - 20
    vmax = max(vols) if vols and max(vols) > 0 else 1.0
    parts.append(f'<line x1="{PAD_L}" y1="{vt}" x2="{width - PAD_R}" y2="{vt}" stroke="{GRID}"/>')
    for i, (_d, o, c, v) in enumerate([(b[0], b[1], b[4], b[5]) for b in bars]):
        x = px(i)
        hgt = vh * (v or 0.0) / vmax
        color = VOL_UP if c >= o else VOL_DOWN
        parts.append(f'<rect x="{x - body_w / 2:.1f}" y="{vt + vh - hgt:.1f}" '
                     f'width="{body_w:.1f}" height="{max(0.5, hgt):.1f}" fill="{color}"/>')
    parts.append(f'<text x="{PAD_L - 7}" y="{vt + 10}" text-anchor="end" class="ax">量</text>')

    # 时间轴
    for k in range(6):
        i = int((n - 1) * k / 5) if n > 1 else 0
        parts.append(f'<text x="{px(i):.1f}" y="{price_h + vol_h - 4}" text-anchor="middle" '
                     f'class="ax">{_e(str(bars[i][0])[:7])}</text>')

    # 图例
    lx = PAD_L + 4
    legend = [("MA5", MA5), ("MA10", MA10), ("MA20", MA20)]
    if box and box.get("valid"):
        legend.append(("箱体", "#90a4ae"))
    for name, color in legend:
        parts.append(f'<rect x="{lx}" y="{PAD_T - 12}" width="12" height="3" fill="{color}"/>')
        parts.append(f'<text x="{lx + 16}" y="{PAD_T - 8}" class="lg">{_e(name)}</text>')
        lx += 22 + len(name) * 11

    parts.append("</svg>")
    return "".join(parts)


def pctile_svg(
    rows: Sequence[tuple],
    *,
    show: int = 260,
    title: str = "",
    width: int = 940,
    height: int = 210,
) -> str:
    """PE/PB 历史分位序列（``rows`` = ``(trade_date, pe_pctile, pb_pctile)`` 升序）。

    用于判断「估值分位是否极端、极端值是不是真实历史极值」。0.2 / 0.8 画参考线
    （对应 ``risk_pctile_low`` / ``risk_pctile_high``）。
    """
    if not rows:
        return f'<div class="empty">{_e(title)}：无估值分位数据</div>'
    rows = list(rows)[-show:]
    n = len(rows)
    iw = width - PAD_L - PAD_R
    ih = height - 30 - 26
    top = 30

    def px(i: int) -> float:
        return PAD_L + iw * (i + 0.5) / max(1, n)

    def py(v: float) -> float:
        return top + ih * (1.0 - v)

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{_e(title)}" class="chart">',
        f'<text x="{PAD_L}" y="18" class="ct">{_e(title)}</text>',
    ]
    for v in (0.0, 0.2, 0.5, 0.8, 1.0):
        y = py(v)
        dash = "4,3" if v in (0.2, 0.8) else ""
        color = "#ef6c00" if v in (0.2, 0.8) else GRID
        parts.append(f'<line x1="{PAD_L}" y1="{y:.1f}" x2="{width - PAD_R}" y2="{y:.1f}" '
                     f'stroke="{color}" stroke-dasharray="{dash}"/>')
        parts.append(f'<text x="{PAD_L - 7}" y="{y + 4:.1f}" text-anchor="end" class="ax">'
                     f'{v:.1f}</text>')

    for idx, color, label in ((1, "#1565c0", "PE 分位"), (2, "#6a1b9a", "PB 分位")):
        pts = " ".join(
            f"{px(i):.1f},{py(r[idx]):.1f}"
            for i, r in enumerate(rows) if len(r) > idx and r[idx] is not None
        )
        if pts:
            parts.append(f'<polyline points="{pts}" fill="none" stroke="{color}" '
                         f'stroke-width="1.6" stroke-linejoin="round"/>')

    last = rows[-1]
    for idx, color, label in ((1, "#1565c0", "PE"), (2, "#6a1b9a", "PB")):
        if len(last) > idx and last[idx] is not None:
            parts.append(f'<text x="{width - PAD_R + 4}" y="{py(last[idx]) + 3.5:.1f}" '
                         f'class="lv" fill="{color}">{label} {last[idx]:.2f}</text>')

    for k in range(5):
        i = int((n - 1) * k / 4) if n > 1 else 0
        parts.append(f'<text x="{px(i):.1f}" y="{height - 6}" text-anchor="middle" '
                     f'class="ax">{_e(str(rows[i][0])[:7])}</text>')
    parts.append("</svg>")
    return "".join(parts)


def dividend_table(events: Sequence[tuple], *, day: str, limit: int = 8) -> str:
    """除权事件明细（``events`` = ``(ex_date, cash_per_share, plan)``，升序）。

    「分红与公告一致」不是看图项，要拿这张表去对年报/公告的每 10 股派现金额。
    """
    past = [e for e in events if e[0] and e[0] <= day]
    if not past:
        return '<div class="empty">无除权事件记录（按无分红处理；需与公告核对是否真的没分红）</div>'
    rows = past[-limit:][::-1]
    out = [
        '<table class="mini"><thead><tr><th>除权日</th><th class="num">每股现金(元)</th>'
        '<th>方案（库内记录）</th></tr></thead><tbody>'
    ]
    for ex, cash, plan in rows:
        cash_txt = f"{cash:.4f}" if isinstance(cash, (int, float)) else "—"
        ten = f"{cash * 10:.2f}" if isinstance(cash, (int, float)) and cash else "—"
        out.append(
            f'<tr><td>{_e(ex)}</td><td class="num">{cash_txt}'
            f'<span class="sub2">（每 10 股 {ten}）</span></td>'
            f'<td>{_e(plan or "—")}</td></tr>'
        )
    out.append("</tbody></table>")
    return "".join(out)


def facts_table(facts: Sequence[tuple[str, str, str]]) -> str:
    """判据表：``(项目, 数值, 说明)``。让人不必自己从图上量数字。"""
    if not facts:
        return ""
    out = ['<table class="mini"><thead><tr><th>判据</th><th>数值</th><th>说明</th></tr></thead><tbody>']
    for name, value, note in facts:
        out.append(f'<tr><td>{_e(name)}</td><td><code>{_e(value)}</code></td>'
                   f'<td class="sub2">{_e(note)}</td></tr>')
    out.append("</tbody></table>")
    return "".join(out)


def _unused_date_guard(d: date) -> None:  # pragma: no cover - 仅保持 import 有意义
    _ = d
