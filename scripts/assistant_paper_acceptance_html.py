# -*- coding: utf-8 -*-
"""生成 §9.2 纸面回看的**可勾选 HTML 验收表**（Markdown 打不了勾，所以单独出 HTML）。

分工原则：
- **脚本已核验**的项（阶段/趋势/位置/价位/评分/分红/风险机械项/计划机械项/建议↔阶段/
  大盘板块档位，共 11 项 × 50 张 = 550 格）→ 表里只显示结论，不占用人工；
- **必须人眼看图**的项才留 checkbox：阶段是否对得上真实盘面、价位是否是真实支撑/阻力、
  风险有无漏标/夸大、分红是否与公告一致、估值极端值解释。
- 勾选状态存 localStorage，可导出 JSON。

用法::

    ./envs/dsa-dev/Scripts/python.exe scripts/assistant_paper_acceptance_html.py
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

CARDS = Path("deliverables/paper-review-batch-20261202/cards")
OUT = Path("deliverables/paper-acceptance-20261203/§9.2人工验收表.html")
AUTO = Path("deliverables/paper-acceptance-20261203/自动核验结果.json")

#: 7 张代表卡（覆盖 S1-S5 + 严重/无风险 + 有/无计划 + 试探仓），选卡理由
PICKS = [
    ("000423", "2026-11-23", "S1 上升 · 3 分支买入计划（买入侧最完整）"),
    ("000538", "2026-11-24", "S2 高位震荡（全批仅 2 张）"),
    ("000672", "2026-11-20", "S3 下跌 · 全批唯一「严重」· 最低分 6.60"),
    ("002415", "2026-11-24", "S4 低位筑底 · 含「试探建仓」（v2.2 必选样本）"),
    ("301589", "2026-11-20", "S5 无结构（窄幅横盘，v2.2 必选样本）"),
    ("601009", "2026-11-26", "全批最高分 · 无风险 · 3 分支（对照组）"),
    ("600901", "2026-11-20", "观望且条件计划为空（P-4 口径分歧样本）"),
]

#: 需要人眼看图的项（脚本无法判定）
MANUAL = [
    ("m1", "阶段与肉眼判断一致",
     "对照 2026-09～11 日线，按 §5.14 口径自判阶段，须与卡片一致。不一致要能指出是哪个判据"
     "（MA20 / 斜率 / 箱体 / pos20）不同。",
     "脚本已核「卡片阶段 = 独立复算阶段」50/50；这一项验的是**复算结果是否对得上真实盘面**。"),
    ("m2", "关键价位是真实支撑/阻力",
     "support / resistance / invalid 要对得上图上可见的 MA20、近 60 日高低、箱体上下沿；"
     "误差应在容差内（MA20 折算 0.5%、前高前低 2%）。",
     "脚本已核「价位数值 = 由原始 K 线重算」50/50；这一项验的是**这些价位在图上是否真的是支撑/阻力**。"),
    ("m3", "风险无夸大 / 无漏项",
     "每条描述能在数据里找到触发依据；同一情形不重复计；**肉眼可见的风险未被漏标**。",
     "脚本已核「等级枚举 / 触发依据非空 / SEC-2 与 DIV-3 触发条件」50/50；"
     "「漏标」只能靠人眼看图与公告。"),
    ("m4", "分红与公告一致",
     "连续年数、TTM 股息率与最近年报/公告一致；TTM 口径差异须在卡外注明，不得直接判错。",
     "脚本已核「连续年数 / TTM 股息率 = 由除权事件重算」50/50；"
     "**库内事件是否与真实公告一致**需要外部核对。"),
    ("m5", "估值极端值可解释",
     "卡片给出样本行数与区间；极端值（≤0.05 或 ≥0.95）要能解释是真实历史极值还是样本不足。",
     "脚本已核「样本行数 ≥ 500」50/50；**分位口径本身不可复算**（见下方 ⚠ 说明）。"),
]

#: 脚本已核验的项（展示结论，不需人工）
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

#: 需用户裁决的口径（不是验收，是决策）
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


def build(auto: dict[str, Any]) -> str:
    stats = auto.get("item_stats", {})
    mismatches = auto.get("mismatches", [])
    total_ok = sum(v.get("ok", 0) for v in stats.values())
    total_bad = sum(v.get("mismatch", 0) for v in stats.values())

    auto_rows = ""
    for key, desc in AUTO_ITEMS:
        s = stats.get(key, {})
        ok = s.get("ok", 0)
        bad = s.get("mismatch", 0)
        cls = "ok" if bad == 0 else "bad"
        mark = "✅" if bad == 0 else "❌"
        auto_rows += (
            f"<tr><td>{key}</td><td>{desc}</td>"
            f"<td class='num {cls}'>{mark} {ok}/50</td>"
            f"<td class='num'>{bad}</td></tr>\n"
        )

    manual_rows = ""
    for mid, name, crit, note in MANUAL:
        manual_rows += f"""
        <div class="card">
          <label class="row"><input type="checkbox" data-k="{mid}">
            <span class="name">{name}</span></label>
          <div class="crit">{crit}</div>
          <div class="note">ℹ️ {note}</div>
          <input type="text" class="memo" data-m="{mid}" placeholder="不一致时写明现象（可留空）">
        </div>"""

    pick_rows = ""
    for code, day, why in PICKS:
        pick_rows += (
            f"<tr><td><a href='../paper-review-batch-20261202/cards/{code}-{day}.md'>"
            f"<code>{code}</code> {day}</a></td><td>{why}</td></tr>\n"
        )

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
        rows = "".join(
            f"<tr><td><code>{m['card']}</code></td><td>{m['item']}</td>"
            f"<td>{m['detail']}</td></tr>\n" for m in mismatches
        )
        mismatch_block = f"""
        <h2>❌ 自动核验发现的不一致</h2>
        <table><thead><tr><th>卡</th><th>核验项</th><th>详情</th></tr></thead>
        <tbody>{rows}</tbody></table>"""

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>§9.2 纸面回看 · 人工验收表</title>
<style>
:root{{--bg:#fafafa;--fg:#1a1a1a;--mut:#666;--line:#e0e0e0;--card:#fff;
--ok:#0a7d33;--bad:#c62828;--warn:#b26a00;--accent:#1565c0}}
*{{box-sizing:border-box}}
body{{margin:0;padding:18px 22px;font:13px/1.6 -apple-system,"Segoe UI","PingFang SC",
"Microsoft YaHei",sans-serif;background:var(--bg);color:var(--fg)}}
h1{{font-size:19px;margin:0 0 4px}}
h2{{font-size:15px;margin:20px 0 8px;padding-bottom:4px;border-bottom:1px solid var(--line)}}
h3{{font-size:13px;margin:12px 0 6px}}
p{{margin:6px 0}}
.sub{{color:var(--mut);font-size:12px;margin:0 0 12px}}
table{{border-collapse:collapse;width:100%;background:var(--card);margin:8px 0;font-size:12.5px}}
th,td{{border:1px solid var(--line);padding:5px 8px;text-align:left;vertical-align:top}}
th{{background:#f0f0f0;font-weight:600}}
.num{{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}}
.ok{{color:var(--ok);font-weight:600}}
.bad{{color:var(--bad);font-weight:600}}
code{{background:#f2f2f2;padding:1px 4px;border-radius:3px;font-size:12px}}
a{{color:var(--accent)}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:6px;
padding:10px 12px;margin:8px 0}}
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
.banner{{background:#e8f5e9;border:1px solid #a5d6a7;border-radius:6px;padding:10px 12px;margin:10px 0}}
.banner.bad{{background:#ffebee;border-color:#ef9a9a}}
.bar{{position:sticky;top:0;background:var(--bg);padding:8px 0;margin-bottom:8px;
border-bottom:1px solid var(--line);z-index:5;display:flex;gap:12px;align-items:center;flex-wrap:wrap}}
button{{padding:5px 12px;border:1px solid var(--line);background:#fff;border-radius:4px;
cursor:pointer;font:inherit;font-size:12px}}
button:hover{{background:#f0f0f0}}
#prog{{font-weight:600}}
.gate{{background:#fff8e1;border:1px solid #ffe082;border-radius:6px;padding:10px 12px;margin:10px 0}}
.gate label{{display:block;margin:5px 0;cursor:pointer}}
</style></head><body>

<h1>§9.2 纸面回看 · 人工验收表</h1>
<p class="sub">规则 <code>cv1-b12691a3c5</code> · 参数 <code>70b866b7de</code> ·
50 张卡（10 只 × 5 交易日）· 生成脚本 <code>scripts/assistant_paper_acceptance_html.py</code></p>

<div class="bar">
  <span id="prog">已勾 0 / {len(MANUAL) * len(PICKS)}</span>
  <button onclick="exportJSON()">导出 JSON</button>
  <button onclick="clearAll()">清空</button>
  <span class="sub" style="margin:0">勾选状态存本机 localStorage，刷新不丢。</span>
</div>

<h2>0. 先看结论：脚本已经替你验掉了多少</h2>

<div class="banner">
  <b>自动核验：{total_ok} 格通过 / {total_bad} 格不一致。</b>
  11 项 × 50 张卡 = 550 格机械核验全部由脚本完成，<b>不需要你勾</b>。
  核验方式是<b>独立复算</b>——不 import 任何 <code>src.assistant.engine.*</code> 函数，
  MA / 斜率 / pos20 / 箱体 / 关键价位 / 技术面分项 / 五维加减分 / 阶段短路 / 分红事实 /
  风险触发条件全部重写一遍，直接从 SQLite 原始表取数。
  <b>否则就是拿引擎输出验引擎输出，实现写错了也查不出来。</b>
</div>

<table><thead><tr><th style="width:110px">核验项</th><th>脚本验的是什么</th>
<th style="width:90px">结果</th><th style="width:70px">不一致</th></tr></thead>
<tbody>{auto_rows}</tbody></table>
{mismatch_block}

<div class="gate">
  <b>⚠️ 一处必须说清的口径限制：估值分位不可复算</b>
  <p style="margin:6px 0">库内 <code>pe_pctile</code> / <code>pb_pctile</code> 是入库时按
  <b>1990 年起的全量历史</b>逐日推进算好的（<code>assistant_ingest_history.py</code>），
  而库里只保留 3 年（730 行）。用这 730 行重算会<b>系统性偏低 0.07～0.10</b>
  （实测 000423：库内 0.2525 / 3 年样本 0.1619 / 全样本 0.1626）。</p>
  <p style="margin:6px 0">所以：<b>评分与 DIV-3 / SEC-2 用的库内分位无法用现有数据验证</b>。
  这不是前视偏差（库内值既不等于「全样本」也不等于「只用过去」），而是样本长度不同。
  要真正验证它，必须重新拉 1990 起的估值历史。</p>
</div>

<h2>1. 需要你裁决的 5 个口径（不是验收，是决策）</h2>
<p class="sub">这 5 项脚本无法替你决定——它们是「需求怎么写」与「实现怎么算」的冲突，
或样本结构性缺口。请逐项选「接受现状」或「需改」。</p>
{dec_rows}

<h2>2. 需要人眼看图的 5 项 × 7 张代表卡</h2>
<p class="sub">脚本能证明「卡片忠实反映了引擎真值」，但证明不了「引擎真值对得上真实盘面」。
  只有这两件事都成立，§9.2 才算通过。7 张代表卡覆盖 S1–S5、严重/无风险、有/无计划、含试探仓。</p>

<h3>2.1 代表卡</h3>
<table><thead><tr><th style="width:170px">卡（点开看原文）</th><th>选它的理由</th></tr></thead>
<tbody>{pick_rows}</tbody></table>

<h3>2.2 逐张勾选</h3>
{"".join(_card_block(code, day, why, manual_rows) for code, day, why in PICKS)}

<h2>3. 验收结论</h2>
<div class="card">
  <label class="row"><span class="name">人工项通过数</span></label>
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
const KEY='dsa_paper_acceptance_v1';
function load(){{try{{return JSON.parse(localStorage.getItem(KEY)||'{{}}')}}catch(e){{return {{}}}}}}
function save(s){{localStorage.setItem(KEY,JSON.stringify(s))}}
let S=load();
function bind(){{
  document.querySelectorAll('input[type=checkbox][data-k]').forEach(el=>{{
    const k=el.dataset.k;
    if(S[k])el.checked=true;
    el.onchange=()=>{{S[k]=el.checked;save(S);prog()}};
  }});
  document.querySelectorAll('input[type=text][data-m]').forEach(el=>{{
    const k='memo:'+el.dataset.m;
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


def _card_block(code: str, day: str, why: str, manual_rows: str) -> str:
    return f"""
    <div class="card">
      <div class="name" style="font-size:14px">
        <a href="../paper-review-batch-20261202/cards/{code}-{day}.md">
        <code>{code}</code> {day}</a>
        <span class="sub" style="font-weight:400"> — {why}</span>
      </div>
      <div data-scope="{code}-{day}">
        {manual_rows.replace('data-k="', f'data-k="{code}-{day}:').replace('data-m="', f'data-m="{code}-{day}:')}
      </div>
    </div>"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()
    auto = load_auto()
    html = build(auto)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(html.encode("utf-8"))
    print(f"wrote {out} ({out.stat().st_size} bytes)")
    stats = auto.get("item_stats", {})
    print("自动核验:", sum(v.get("ok", 0) for v in stats.values()), "ok /",
          sum(v.get("mismatch", 0) for v in stats.values()), "mismatch")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
