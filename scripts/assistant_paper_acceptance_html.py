# -*- coding: utf-8 -*-
"""生成 §9.2 纸面回看的**可勾选 HTML 验收表**（Markdown 打不了勾，所以单独出 HTML）。

分工原则：
- **脚本已核验**的项（11 项 × 50 张 = 550 格）→ 表里只显示结论，不占用人工；
- **必须人眼判断**的项才留 checkbox，并且**每项都配它真正需要的载体**：
  - 阶段 / 关键价位 / 风险 → 配 **K 线图**（MA5/10/20 + 箱体 + support/resistance/invalid + 成交量）；
  - 估值极端值 → 配 **PE/PB 分位历史序列图**（这条要看的是序列，不是 K 线）；
  - 分红与公告一致 → 配 **除权事件明细表**（要对的是年报公告，也不是看图）。
  这一步是用户反馈「缺乏图表，无法人眼看图做出判断」后的修正：在此之前第 2 部分只有数字。
- 勾选状态存 localStorage，可导出 JSON。

用法::

    ./envs/dsa-dev/Scripts/python.exe scripts/assistant_paper_acceptance_html.py
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import assistant_paper_charts as charts  # noqa: E402 - 同目录脚本
from assistant_paper_autocheck import Raw, recompute  # noqa: E402 - 复用独立复算，避免两套口径

CARDS = Path("deliverables/paper-review-batch-20261202/cards")
OUT = Path("deliverables/paper-acceptance-20261203/§9.2人工验收表.html")
AUTO = Path("deliverables/paper-acceptance-20261203/自动核验结果.json")

#: 7 张代表卡（覆盖 S1-S5 + 严重/无风险 + 有/无计划 + 试探仓）
PICKS = [
    ("000423", "2026-11-23", "S1 上升 · 3 分支买入计划（买入侧最完整）"),
    ("000538", "2026-11-24", "S2 高位震荡（全批仅 2 张）"),
    ("000672", "2026-11-20", "S3 下跌 · 全批唯一「严重」· 最低分 6.60"),
    ("002415", "2026-11-24", "S4 低位筑底 · 含「试探建仓」（v2.2 必选样本）"),
    ("301589", "2026-11-20", "S5 无结构（窄幅横盘，v2.2 必选样本）"),
    ("601009", "2026-11-26", "全批最高分 · 无风险 · 3 分支（对照组）"),
    ("600901", "2026-11-20", "观望且条件计划为空（P-4 口径分歧样本）"),
]

#: 需要人工判断的项。``fill`` 说明本项额外要渲染什么载体
MANUAL = [
    ("m1", "阶段与肉眼判断一致（S1–S5）",
     "看下方 K 线：按 §5.14 口径自判阶段——MA20 方向（斜率）、价格在 MA20 上下、"
     "箱体是否成立、pos20 位置。须与卡片一致；不一致要能指出是哪个判据不同。",
     "脚本已核「卡片阶段 = 独立复算阶段」50/50；这一项验的是**复算结果对不对得上图上形态**。",
     "kline"),
    ("m2", "关键价位是真实支撑/阻力",
     "看 K 线里的虚线：support（蓝）应落在图上可见的低点/MA20，resistance（橙）应落在前高，"
     "invalid（红）应在支撑下方。若某条线穿在图上明显不是支撑/阻力的位置，判不通过。",
     "脚本已核「价位数值 = 由原始 K 线重算」50/50；这一项验的是**这些价位在图上是否真的成立**。",
     "kline"),
    ("m3", "风险无夸大 / 无漏项",
     "看 K 线形态 + 下方风险表：图上明显的风险（破位、连阴、箱体下沿失守）是否已标；"
     "已标的信号是否在图上找得到依据。",
     "脚本已核「等级枚举 / 触发依据非空 / SEC-2 与 DIV-3 触发条件」50/50；"
     "「漏标」只能靠人眼看图。",
     "risk"),
    ("m4", "分红与公告一致",
     "看展开里的除权明细：拿「每 10 股派 X 元」与最近年报/交易所公告核对。"
     "TTM 口径差异须在卡外注明，不得直接判错。**这不是看图项**，要给的是这张表。",
     "脚本已核「连续年数 / TTM 股息率 = 由除权事件重算」50/50；"
     "**库内事件是否等于真实公告**只能人工对比。",
     "dividend"),
    ("m5", "估值极端值可解释",
     "看展开里的 PE/PB 分位序列图（橙虚线为 0.2/0.8 边界）：分位若处在 ≤0.05 或 ≥0.95 的极端区，"
     "要能解释是「真实历史极值」还是「样本不足」。**这项看的是序列，不是 K 线。**",
     "脚本已核「样本行数 ≥ 500」50/50；分位数值本身**不可复算**（见顶部 ⚠ 说明）。",
     "pctile"),
]

AUTO_ITEMS = [
    ("①阶段", "卡片阶段 = 独立复算阶段"),
    ("②趋势", "趋势三档 = 独立复算"),
    ("②位置", "位置标签 = 独立复算（仅二元，四类不可验）"),
    ("③价位", "support/resistance/invalid 数值 = 由原始 K 线重算"),
    ("④计划机械项", "股数整百 / 有效期 1 日 / 失效条件非空 / 金额自洽 / 占比自洽 / 不越档位"),
    ("⑤风险机械项", "等级枚举 / 触发依据非空 / SEC-2 与 DIV-3 触发条件"),
    ("⑥评分拆解", "技术面 7 分项 / 五维和 / 总分 = 独立复算"),
    ("⑦分红", "连续年数 / TTM 股息率 = 由除权事件重算"),
    ("⑧估值样本", "样本行数 ≥ 500（分位数值不可复算）"),
    ("⑨建议↔阶段", "建议落在该阶段允许集合内；严重风险不给买入类"),
    ("⑩大盘/板块档位", "大盘 2×2 与板块三档 = 独立复算"),
]

DECISIONS = [
    ("P-1", "轻档目标占比实际取 10.0%，需求写「轻 &lt;10%」——10% 并不小于 10%",
     "engine/plan.py:377-383 用 tier_light_max 作目标占比；presets.py 该项 standard=0.1",
     "档位边界是闭区间还是开区间？若判越界须改代码并重跑。",
     "影响 ④计划机械项的「不越档位」判定"),
    ("P-2", "位置标签只有二元「高位/低位」，需求 FR-2.5 写「位置主指标 4 类」",
     "engine/guard_chain.py:383、engine/stage.py:159 均为 \"高位\" if pos20 >= 0.5 else \"低位\"；"
     "50 张卡只出现这两种取值",
     "「4 类」是指标（价格分位/回撤/均线偏离/箱体位置）还是标签档位？",
     "第 2 项（四类）结构上无法验收"),
    ("P-3", "50 张卡零减仓、零清仓，条件计划全是买入侧",
     "scripts/assistant_paper_review.py:165 传空 PositionView()、:174 holding_market_value=0，"
     "脚本无持仓输入参数 → 出场侧分支结构上不可能生成",
     "是否补「带持仓/成本」的样本卡？还是明确本轮只验买入侧？",
     "第 4 项出场侧模板验不到"),
    ("P-4", "同为「观望」，条件计划有的 1 条、有的全空",
     "000538 11-20 有「结构未成形，今日不设单」1 条不操作分支；600901 四天全空",
     "空 = 合规，还是应统一出「不操作」占位分支？",
     "第 4 项（哪种是规范）"),
    ("P-5", "风险样本高度集中：「严重」5 张全是 000672 同一情形",
     "50 张卡风险分布：观察 31 / 警示 14 / 严重 5（全为 000672）；"
     "多信号叠加 / 分红中断 / 财报爆雷 / 数据缺失在本批未出现",
     "是否按 §9.1 B7–B12 另构造六类样本？",
     "第 5 项（漏项只能验到已出现的类型）"),
]


def load_auto() -> dict[str, Any]:
    if not AUTO.is_file():
        return {}
    return json.loads(AUTO.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 逐卡素材（图 + 判据表 + 风险表 + 分红表）
# ---------------------------------------------------------------------------
def card_visuals(raw: Raw, code: str, day: str, card_text: str) -> dict[str, Any]:
    rc = recompute(raw, code, day)
    bars = raw.bars(code, day)[-120:]
    val_all = raw.valuation(code, day)
    val_rows = val_all[-260:]

    title = f"{code} · {day} · 日 K（最近 {len(bars)} 根）· 收盘 {rc['close']:.2f}"
    kline = charts.kline_svg(
        bars,
        levels=rc["levels"],
        box=dict(high=rc["box_high"], low=rc["box_low"], valid=rc["box_valid"]),
        show=120,
        title=title,
    )
    pctile = charts.pctile_svg(
        [(r[0], r[3], r[4]) for r in val_rows],
        title=f"{code} · PE/PB 分位序列（库内共 {len(val_all)} 行）",
    )
    div_rows = raw.con.execute(
        "select ex_date, cash_per_share, plan from assistant_dividend_event "
        "where code=? order by ex_date asc", (code,)
    ).fetchall()
    div_table = charts.dividend_table(div_rows, day=day)

    ma5 = sum(b[4] for b in bars[-5:]) / 5
    ma10 = sum(b[4] for b in bars[-10:]) / 10
    div_yield_txt = rc["div_yield"] if rc["div_yield"] is not None else "—"
    slope_word = "向上" if rc["slope"] > 0.003 else ("向下" if rc["slope"] < -0.003 else "走平")
    facts = [
        ("收盘", f"{rc['close']:.2f}", "卡片当日收盘"),
        ("MA5 / MA10 / MA20", f"{ma5:.2f} / {ma10:.2f} / {rc['ma']:.2f}", "图上三条均线末端值"),
        ("MA20 斜率", f"{rc['slope']:+.4f}", f"θ=±0.003 → {slope_word}"),
        ("均线排列", f"{rc['alignment']}/3", "MA5>MA10、MA10>MA20、MA5>MA20 成立条数"),
        ("pos20", f"{rc['pos20']:.2f}", "近 20 日收盘分位；≥0.5 记高位"),
        ("箱体", f"{rc['box_low']:.2f} ~ {rc['box_high']:.2f}（宽 {rc['box_width']:.2%}）",
         f"{'成立' if rc['box_valid'] else '不成立'}；上沿碰 {rc['up_touches']} 次 / "
         f"下沿碰 {rc['down_touches']} 次；宽度上限 15%"),
        ("复算阶段 / 趋势", f"{rc['stage']} / {rc['trend']}", "独立复算结果，应与卡片一致"),
        ("技术面分", f"{rc['tech']:.2f}", "7 分项之和（base 50 ± ma12/slope12/align6/pos6/vol4/lvl4）"),
        ("大盘 / 板块", f"{rc['market_regime'] or '—'} / {rc['sector_strength'] or '—'}",
         f"板块 {rc['sector_name'] or '未映射'}；合计调整 {rc['market_adj']:+.2f}"),
        ("分红", f"连续 {rc['continuity']} 年 · TTM 股息率 {div_yield_txt}",
         "由除权事件独立重算；与公告一致性须对下表"),
        ("估值样本", f"{len(val_all)} 行",
         f"库内 PE 分位 {rc['stored_pe']} / 3 年样本重算 {rc['pe_pct']}（口径差异见顶部说明）"),
        ("复算总分", f"{rc['total']:.2f}", "五维合计，应与卡片总分一致"),
    ]
    risk_rows = ""
    risk_m = re.search(r"## 5\. 风险\n(.*?)## 6\.", card_text, re.S)
    if risk_m:
        body = [ln for ln in risk_m.group(1).splitlines() if ln.startswith("|")]
        if len(body) > 2:
            risk_rows = ('<table class="mini"><thead><tr><th>等级</th><th>代码</th>'
                         '<th>触发依据</th><th>动作</th><th>改档</th></tr></thead><tbody>')
            for ln in body[2:]:
                cells = [c.strip() for c in ln.strip("|").split("|")]
                if len(cells) < 5:
                    continue
                cls = "bad" if cells[0] == "严重" else ("warn" if cells[0] == "警示" else "")
                # 卡片列序：等级 | 代码 | 描述 | 动作 | 影响建议(是/否=是否改档)
                risk_rows += (f'<tr><td class="{cls}">{charts._e(cells[0])}</td>'
                              f'<td><code>{charts._e(cells[1])}</code></td>'
                              f'<td>{charts._e(cells[2])}</td>'
                              f'<td>{charts._e(cells[3])}</td>'
                              f'<td class="num">{charts._e(cells[4])}</td></tr>')
            risk_rows += "</tbody></table>"
    if not risk_rows:
        risk_rows = '<div class="empty">本卡无风险信号（空 ≠ 已核查无风险，见 P-5 样本覆盖说明）</div>'

    return dict(rc=rc, kline=kline, pctile=pctile, div=div_table,
                facts=charts.facts_table(facts), risks=risk_rows)


def _manual_item(cid: str, mid: str, name: str, crit: str, note: str) -> str:
    return f"""
      <div class="item">
        <label class="row"><input type="checkbox" data-k="{cid}:{mid}">
          <span class="name">{charts._e(name)}</span></label>
        <div class="crit">{crit}</div>
        <div class="note">ℹ️ {note}</div>
        <input type="text" class="memo" data-m="{cid}:{mid}" placeholder="不通过时写明现象（可留空）">
      </div>"""


def build(auto: dict[str, Any], visuals: dict[str, dict[str, Any]]) -> str:
    stats = auto.get("item_stats", {})
    mismatches = auto.get("mismatches", [])
    total_ok = sum(v.get("ok", 0) for v in stats.values())
    total_bad = sum(v.get("mismatch", 0) for v in stats.values())

    auto_rows = ""
    for key, desc in AUTO_ITEMS:
        s = stats.get(key, {})
        ok, bad = s.get("ok", 0), s.get("mismatch", 0)
        cls = "ok" if bad == 0 else "bad"
        mark = "✅" if bad == 0 else "❌"
        auto_rows += (f"<tr><td>{key}</td><td>{desc}</td>"
                      f"<td class='num {cls}'>{mark} {ok}/50</td>"
                      f"<td class='num'>{bad}</td></tr>\n")

    dec_rows = ""
    for pid, issue, evidence, question, impact in DECISIONS:
        dec_rows += f"""
        <div class="card dec">
          <div class="name"><span class="tag">{pid}</span> {issue}</div>
          <div class="crit"><b>证据：</b>{evidence}</div>
          <div class="q"><b>需要你定：</b>{question}</div>
          <div class="note"><b>影响：</b>{impact}</div>
          <div class="opts">
            <label><input type="radio" name="d{pid}" value="A" data-d="{pid}"> 接受现状</label>
            <label><input type="radio" name="d{pid}" value="B" data-d="{pid}"> 需改（下方写明）</label>
            <input type="text" class="memo" data-dm="{pid}" placeholder="选「需改」时写明怎么改">
          </div>
        </div>"""

    mismatch_block = ""
    if mismatches:
        rows = "".join(f"<tr><td><code>{m['card']}</code></td><td>{m['item']}</td>"
                       f"<td>{m['detail']}</td></tr>\n" for m in mismatches)
        mismatch_block = (f'<h2>❌ 自动核验发现的不一致</h2>'
                          f'<table><thead><tr><th>卡</th><th>核验项</th><th>详情</th></tr></thead>'
                          f'<tbody>{rows}</tbody></table>')

    card_sections = []
    for code, day, why in PICKS:
        cid = f"{code}-{day}"
        v = visuals[cid]
        items = "".join(_manual_item(cid, mid, name, crit, note)
                        for mid, name, crit, note, _fill in MANUAL)
        card_sections.append(f"""
      <div class="card">
        <div class="name" style="font-size:14.5px">
          <code>{code}</code> {day}
          <span class="sub" style="font-weight:400"> — {why}</span>
          <a href="../paper-review-batch-20261202/cards/{code}-{day}.md" class="lnk">原卡 →</a>
        </div>
        {v["kline"]}
        <h4>判据（脚本独立复算，可对着图核）</h4>
        {v["facts"]}
        <h4>风险（卡片原文，m3 对照此表与图形）</h4>
        {v["risks"]}
        <details>
          <summary>PE/PB 分位序列图 —— m5 看这个，不是 K 线</summary>
          {v["pctile"]}
        </details>
        <details>
          <summary>除权事件明细 —— m4 拿这个对公告</summary>
          {v["div"]}
        </details>
        <h4>本卡逐项判断</h4>
        {items}
      </div>""")

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>§9.2 纸面回看 · 人工验收表（含图）</title>
<style>
:root{{--bg:#fafafa;--fg:#1a1a1a;--mut:#666;--line:#e0e0e0;--card:#fff;
--ok:#0a7d33;--bad:#c62828;--warn:#b26a00;--accent:#1565c0}}
*{{box-sizing:border-box}}
body{{margin:0;padding:18px 22px;font:13px/1.6 -apple-system,"Segoe UI","PingFang SC",
"Microsoft YaHei",sans-serif;background:var(--bg);color:var(--fg)}}
h1{{font-size:19px;margin:0 0 4px}}
h2{{font-size:15px;margin:22px 0 8px;padding-bottom:4px;border-bottom:1px solid var(--line)}}
h4{{font-size:12.5px;margin:12px 0 4px;color:#444}}
p{{margin:6px 0}}
.sub{{color:var(--mut);font-size:12px}}
table{{border-collapse:collapse;width:100%;background:var(--card);margin:8px 0;font-size:12.5px}}
th,td{{border:1px solid var(--line);padding:5px 8px;text-align:left;vertical-align:top}}
th{{background:#f0f0f0;font-weight:600}}
table.mini{{font-size:12px;margin:4px 0 8px}}
.num{{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}}
.ok{{color:var(--ok);font-weight:600}}
.bad{{color:var(--bad);font-weight:600}}
.warn{{color:var(--warn);font-weight:600}}
code{{background:#f2f2f2;padding:1px 4px;border-radius:3px;font-size:12px}}
a{{color:var(--accent)}}
.lnk{{font-size:12px;margin-left:8px}}
.chart{{width:100%;height:auto;display:block;background:var(--card);
border:1px solid var(--line);border-radius:6px;margin:8px 0}}
.ct{{font-size:11.5px;font-weight:600;fill:#333}}
.ax{{font-size:9.5px;fill:#888}}
.lg{{font-size:9.5px;fill:#666}}
.lv{{font-size:9.5px;font-weight:600}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:6px;
padding:10px 12px;margin:10px 0}}
.card.dec{{border-left:3px solid var(--warn)}}
.row{{display:flex;align-items:center;gap:8px;cursor:pointer;font-weight:600;font-size:13.5px}}
.row input{{width:16px;height:16px;cursor:pointer;flex:none}}
.crit{{margin:6px 0 4px;color:#333}}
.note{{color:var(--mut);font-size:12px;background:#f6f6f6;padding:5px 8px;border-radius:4px}}
.q{{margin:6px 0;color:var(--warn)}}
.memo{{width:100%;margin-top:6px;padding:5px 8px;border:1px solid var(--line);
border-radius:4px;font:inherit;font-size:12px}}
.opts{{margin-top:8px;display:flex;flex-wrap:wrap;gap:10px;align-items:center}}
.opts label{{cursor:pointer;font-size:12.5px}}
.tag{{background:var(--warn);color:#fff;padding:1px 6px;border-radius:3px;
font-size:11px;font-weight:600}}
.item{{border-top:1px dashed var(--line);padding:8px 0}}
.banner{{background:#e8f5e9;border:1px solid #a5d6a7;border-radius:6px;padding:10px 12px;margin:10px 0}}
.bar{{position:sticky;top:0;background:var(--bg);padding:8px 0;margin-bottom:8px;
border-bottom:1px solid var(--line);z-index:5;display:flex;gap:12px;align-items:center;flex-wrap:wrap}}
button{{padding:5px 12px;border:1px solid var(--line);background:#fff;border-radius:4px;
cursor:pointer;font:inherit;font-size:12px}}
button:hover{{background:#f0f0f0}}
#prog{{font-weight:600}}
.gate{{background:#fff8e1;border:1px solid #ffe082;border-radius:6px;padding:10px 12px;margin:10px 0}}
.gate label{{display:block;margin:5px 0;cursor:pointer}}
details{{margin:6px 0}}
summary{{cursor:pointer;font-size:12.5px;font-weight:600;color:#444;padding:4px 0}}
.empty{{color:var(--mut);font-size:12px;padding:8px;background:#f6f6f6;border-radius:4px}}
</style></head><body>

<h1>§9.2 纸面回看 · 人工验收表（含图）</h1>
<p class="sub">规则 <code>cv1-b12691a3c5</code> · 参数 <code>70b866b7de</code> ·
50 张卡（10 只 × 5 交易日）· 生成脚本 <code>scripts/assistant_paper_acceptance_html.py</code> +
图表 <code>scripts/assistant_paper_charts.py</code>（纯内嵌 SVG，无外部资源）</p>

<div class="bar">
  <span id="prog">已勾 0 / {len(MANUAL) * len(PICKS)}</span>
  <button onclick="exportJSON()">导出 JSON</button>
  <button onclick="clearAll()">清空</button>
  <span class="sub">勾选状态存本机 localStorage，刷新不丢。涨红跌绿。</span>
</div>

<h2>0. 先看结论：脚本已经替你验掉了多少</h2>

<div class="banner">
  <b>自动核验：{total_ok} 格通过 / {total_bad} 格不一致。</b>
  11 项 × 50 张 = 550 格机械核验全部由脚本完成，<b>不需要你勾</b>。
  核验方式是<b>独立复算</b>——不 import 任何 <code>src.assistant.engine.*</code> 函数，
  MA / 斜率 / pos20 / 箱体 / 关键价位 / 技术面分项 / 五维加减分 / 阶段短路 / 分红事实 /
  风险触发条件全部重写一遍，直接从 SQLite 原始表取数。
</div>

<table><thead><tr><th style="width:110px">核验项</th><th>脚本验的是什么</th>
<th style="width:90px">结果</th><th style="width:70px">不一致</th></tr></thead>
<tbody>{auto_rows}</tbody></table>
{mismatch_block}

<div class="gate">
  <b>⚠️ 必须说清的口径限制：估值分位不可复算</b>
  <p style="margin:6px 0">库内 <code>pe_pctile</code> / <code>pb_pctile</code> 是入库时按
  <b>1990 年起的全量历史</b>逐日推进算好的，而库里只保留 3 年（约 730 行）。用这 730 行重算会
  <b>系统性偏低 0.07～0.10</b>（实测 000423：库内 0.2525 / 3 年样本 0.1619 / 全样本 0.1626）。
  这不是前视偏差，是样本长度不同。</p>
  <p style="margin:6px 0">所以：<b>评分与 DIV-3 / SEC-2 用的库内分位无法用现有数据验证</b>。
  下方每张卡的「分位序列图」画的是<b>库内实际存储值</b>（即引擎真正用到的那个），
  它能帮你判断「极端值是否真实」，但<b>不能</b>证明这个值本身算对了。</p>
</div>

<h2>1. 需要你裁决的 5 个口径（不是验收，是决策）</h2>
<p class="sub">这 5 项脚本无法替你决定——它们是「需求怎么写」与「实现怎么算」的冲突，
或样本结构性缺口。请逐项选「接受现状」或「需改」。</p>
{dec_rows}

<h2>2. 需要人眼判断的 5 项 × 7 张代表卡（已配图）</h2>
<p class="sub">每张卡都带 <b>K 线图</b>（MA5/10/20 + 箱体 + 支撑/压力/失效位 + 成交量），
展开里有 <b>PE/PB 分位序列图</b>与<b>除权明细表</b>。7 张覆盖 S1–S5、严重/无风险、
有/无计划、含试探仓。<b>5 项里有 3 项看图（阶段/价位/风险），2 项不是看图</b>：
估值极端值看分位序列、分红一致看公告明细表——载体已各自配对。</p>
{"".join(card_sections)}

<h2>3. 验收结论</h2>
<div class="card">
  <div class="row"><span class="name">人工项通过数</span></div>
  <div class="crit">已勾 <b id="prog2">0</b> / {len(MANUAL) * len(PICKS)}</div>
  <div class="gate" style="margin-top:8px">
    <b>结论（勾完再选）：</b>
    <label><input type="radio" name="verdict" value="pass" data-v="v"> 通过</label>
    <label><input type="radio" name="verdict" value="conditional" data-v="v"> 有条件通过（下方写明阻塞前提）</label>
    <label><input type="radio" name="verdict" value="fail" data-v="v"> 不通过</label>
    <input type="text" class="memo" data-m="verdict" placeholder="有条件通过时写明前提；不通过时写明原因">
  </div>
</div>

<p class="sub" style="margin-top:16px">
结论只覆盖「卡片是否反映引擎真值 + 阶段/价位是否对得上盘面」。
<b>不覆盖</b> §9.1 B1–B50、推送链路、LLM 文案层、飞书入站。
<b>不因为本表通过就认为参数已被验证最优</b>——R29 锁定的 5 项风险参数仍缺触发样本。
</p>

<script>
/* 存储键沿用 v1 —— 用户在旧版表里已经填过 P-1~P-5（存在 v1 键），换新键会把填写全丢掉。
   这里改成：以 v1 为准，额外合并 v2（若用户在新页填过），避免任何一方被覆盖。 */
const KEY='dsa_paper_acceptance_v1';
const KEY_ALT='dsa_paper_acceptance_v2';
function read(k){{try{{return JSON.parse(localStorage.getItem(k)||'{{}}')}}catch(e){{return {{}}}}}}
function save(s){{localStorage.setItem(KEY,JSON.stringify(s))}}
let S=Object.assign({{}}, read(KEY_ALT), read(KEY));
function bind(){{
  document.querySelectorAll('input[type=checkbox][data-k]').forEach(el=>{{
    const k=el.dataset.k;
    if(S[k])el.checked=true;
    el.onchange=()=>{{S[k]=el.checked;save(S);prog()}};
  }});
  // 备注框有两种：逐卡/逐项用 data-m，口径裁决用 data-dm。
  // 旧实现只绑了 data-m，导致「选需改后写的说明」永远存不下来（实测 memoP2 读回为空）。
  document.querySelectorAll('input[type=text]').forEach(el=>{{
    let k=null;
    if(el.dataset.m!==undefined) k='memo:'+el.dataset.m;
    else if(el.dataset.dm!==undefined) k='memo:dec:'+el.dataset.dm;
    if(!k) return;
    if(S[k])el.value=S[k];
    el.oninput=()=>{{S[k]=el.value;save(S)}};
  }});
  document.querySelectorAll('input[type=radio][data-d]').forEach(el=>{{
    const k='dec:'+el.dataset.d;
    if(S[k]===el.value)el.checked=true;
    el.onchange=()=>{{S[k]=el.value;save(S)}};
  }});
  document.querySelectorAll('input[type=radio][data-v]').forEach(el=>{{
    const k='verdict';
    if(S[k]===el.value)el.checked=true;
    el.onchange=()=>{{S[k]=el.value;save(S)}};
  }});
}}
function prog(){{
  const all=[...document.querySelectorAll('input[type=checkbox][data-k]')];
  const n=all.filter(x=>x.checked).length;
  document.getElementById('prog').textContent='已勾 '+n+' / '+all.length;
  document.getElementById('prog2').textContent=n;
}}
function exportJSON(){{
  const blob=new Blob([JSON.stringify(S,null,2)],{{type:'application/json'}});
  const a=document.createElement('a');
  a.href=URL.createObjectURL(blob);
  a.download='paper-acceptance-result.json';
  a.click();
}}
function clearAll(){{
  if(!confirm('清空所有勾选与备注？'))return;
  localStorage.removeItem(KEY);S={{}};location.reload();
}}
bind();prog();
</script>
</body></html>
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/cache/pool20.db")
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()

    raw = Raw(args.db)
    visuals: dict[str, dict[str, Any]] = {}
    for code, day, _why in PICKS:
        text = (CARDS / f"{code}-{day}.md").read_text(encoding="utf-8")
        visuals[f"{code}-{day}"] = card_visuals(raw, code, day, text)

    html = build(load_auto(), visuals)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(html.encode("utf-8"))
    print(f"wrote {out} ({out.stat().st_size} bytes)")
    stats = load_auto().get("item_stats", {})
    print("自动核验:", sum(v.get("ok", 0) for v in stats.values()), "ok /",
          sum(v.get("mismatch", 0) for v in stats.values()), "mismatch")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
