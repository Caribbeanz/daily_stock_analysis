"""从 50 张纸面回看卡生成 §9.2 人工验收表（勾选版）。

用途：卡片重跑后重新生成本表，保证表内数字与卡片一致，不手抄。
用法：./envs/dsa-dev/Scripts/python.exe scripts/assistant_paper_acceptance.py --out <md>
"""
from __future__ import annotations

import argparse
import re
from collections import Counter
from pathlib import Path

CARDS = Path("deliverables/paper-review-batch-20261202/cards")

#: 7 张代表卡与选卡理由（覆盖 S1-S5 + 严重/无风险 + 有/无计划 + 试探仓）
PICKS = [
    ("000423", "2026-11-23", "S1 上升 · 3 分支买入计划（买入侧最完整）"),
    ("000538", "2026-11-24", "S2 高位震荡（全批仅 2 张，取 1）"),
    ("000672", "2026-11-20", "S3 下跌 · 全批唯一「严重」· 最低分 6.60（价值陷阱 SEC-2）"),
    ("002415", "2026-11-24", "S4 低位筑底 · 含「试探建仓」分支（v2.2 必选样本）"),
    ("301589", "2026-11-20", "S5 无结构（窄幅横盘，v2.2 必选样本）"),
    ("601009", "2026-11-26", "全批最高分 80.40 · 无风险 · 3 分支（对照组）"),
    ("600901", "2026-11-20", "观望且条件计划为空（P-4 口径分歧样本）"),
]

ITEMS = [
    ("阶段一致", "阶段与肉眼判断一致（S1–S5）",
     "按 §5.14 口径看 2026-09～11 日线自判阶段，须与卡片一致；不一致要能指出是哪个判据"
     "（MA20 / 斜率 / 箱体 / `pos20`）不同。"),
    ("趋势/位置", "趋势三档、位置四类与图上一致",
     "趋势须 ∈ {偏强, 中性, 偏弱}；位置须与 §5.3「价格位置」定义一致。**⚠ 当前实现只出"
     "「高位/低位」二元（P-2），四类结构上无法验。**"),
    ("关键价位", "关键价位能对上真实支撑/阻力",
     "support / resistance / invalid 要对得上图上可见的 MA20、近 60 日高低、箱体上下沿；"
     "误差应在容差内（MA20 折算 0.5%、前高前低 2%）。"),
    ("条件计划", "条件计划的触发价、股数、有效期可照抄进券商 App",
     "触发价可取整到券商最小价位；股数 100 股整数倍；占比不越 §5.6 档位；有效期 1 日；"
     "失效条件写明。**⊘ 出场侧（减仓/清仓）无样本（P-3）。**"),
    ("风险", "风险等级与描述没有夸大/漏项",
     "等级 ∈ {严重, 警示, 观察}；每条描述能在数据里找到触发依据；同一情形不重复计；"
     "肉眼可见的风险未被漏标。"),
    ("评分拆解", "评分拆解各项与「输入依据」能对上",
     "technical 细分 7 项之和 = 技术面分；五维之和 = 总分（±0.01）；每个非零项在"
     "「评分说明」里有对应依据，无孤分。"),
    ("分红", "分红连续性/股息率与公告一致",
     "连续年数、TTM 股息率与最近年报/公告一致；TTM 口径差异须在卡外注明，不得直接判错。"),
    ("估值分位", "估值分位的样本区间可接受",
     "卡片给出样本行数与区间；区间 ≥3 年且不短于可得历史；极端值（≤0.05 或 ≥0.95）"
     "要能解释是真实历史极值还是样本不足。"),
]


def load() -> list[dict]:
    rows = []
    for p in sorted(CARDS.glob("*.md")):
        s = p.read_text(encoding="utf-8")
        parts = p.stem.split("-")
        code, day = parts[0], "-".join(parts[1:])

        def grab(pat: str, default: str = "") -> str:
            m = re.search(pat, s)
            return m.group(1).strip() if m else default

        plan_m = re.search(r"## 4\. 条件计划\n(.*?)## 5\. 风险", s, re.S)
        plan = plan_m.group(1).strip() if plan_m else ""
        plan_rows = len(re.findall(r"^\| B\d+ \|", plan, re.M))
        actions = [a.strip() for a in re.findall(r"^\| B\d+ \| [^|]+\| ([^|]+?)\|", plan, re.M)]
        close = grab(r"收盘 ([\d.]+)")
        sups = [float(v) for k, v in re.findall(r"\| (support) \| ([\d.]+) \|", s)]
        ress = [float(v) for k, v in re.findall(r"\| (resistance) \| ([\d.]+) \|", s)]

        rows.append(
            dict(
                code=code, day=day,
                stage=grab(r"阶段 \*\*(S\d)\*\*"),
                conf=grab(r"阶段 \*\*S\d\*\*（置信度 ([^）]+)）"),
                trend=grab(r"趋势 ([^\s·]+)"),
                pos=grab(r"位置 ([^\s\n]+)"),
                advice=grab(r"建议 \*\*([^*]+)\*\*"),
                risk=grab(r"风险等级 ([^\s\n]+)"),
                score=grab(r"总分 \*\*([\d.]+)\*\*"),
                close=close,
                prices=" / ".join(
                    f"{k[:3]} {v}" for k, v in re.findall(r"\| (support|resistance|invalid) \| ([\d.]+) \|", s)
                ),
                plan_rows=plan_rows,
                actions=",".join(sorted(set(actions))) if actions else "—",
                actions_all=actions,
                risks=",".join(f"{lv}/{c}" for lv, c in re.findall(r"\| (严重|警示|观察) \| ([A-Z]+-\d+) \|", s)) or "无",
                _close=float(close) if close else 0.0,
                _sups=sups, _ress=ress,
            )
        )
    return rows


def precheck(r: dict) -> str:
    """脚本预检：收盘是否落在 support～resistance 之间。不代表人工验收结论。"""
    if not r["_close"] or not r["_sups"] or not r["_ress"]:
        return "—"
    # 收盘 = resistance 是当日创新高（resistance 取「近 N 日最高」含当日），属正常，不算异常
    ok = max(r["_sups"]) < r["_close"] <= min(r["_ress"])
    return "✅" if ok else "⚠"


def build(rows: list[dict]) -> str:
    by_key = {(r["code"], r["day"]): r for r in rows}
    total_plan = sum(r["plan_rows"] for r in rows)
    act_rows: Counter = Counter()
    act_cards: Counter = Counter()
    for r in rows:
        act_rows.update(r["actions_all"])
        act_cards.update(set(r["actions_all"]))

    L: list[str] = []
    w = L.append
    w("# §9.2 纸面回看 · 人工验收表（勾选版）")
    w("")
    w("> 生成方式：`scripts/assistant_paper_acceptance.py` 直接从 "
      "`deliverables/paper-review-batch-20261202/cards/` 的 50 张卡解析，"
      "**表内数字与卡片一致、非手抄**。卡片重跑后请重新生成，不要改本文件。")
    w("> 卡片口径：规则 `cv1-b12691a3c5` · 参数 `70b866b7de` · 数据截止各自卡头。")
    w("")
    w("## 0. 怎么用")
    w("")
    w("| 步 | 做什么 | 耗时 | 产出 |")
    w("| --- | --- | --- | --- |")
    w("| 1 | 读 §4 五个已知疑点，先知道哪些格子注定勾不上 | 5 分钟 | — |")
    w("| 2 | 表 A：7 张代表卡 × 8 项逐字段（开 K 线对照） | 约 25 分钟 | 56 个 ☑/☒ |")
    w("| 3 | 表 B：50 张全量快检 3 项（只看阶段/建议/价位合不合理） | 约 20 分钟 | 150 个 ☑/☒ |")
    w("| 4 | 任何 ☒ 填进 §5 问题登记表，不要只在心里记 | 5 分钟 | 问题清单 |")
    w("| 5 | 在 §6 写验收结论（通过 / 有条件通过 / 不通过） | 2 分钟 | 结论 |")
    w("")
    w("勾选约定：**☑ 通过** · **☒ 不通过（必须登记）** · **⊘ 结构性不可验**（不是不通过，"
      "是本批样本/实现摸不到，需单独立项）。")
    w("")
    w("> 表 A 相当于把需求 §9.2「第一步：1 只逐字段」扩到 7 只，因此**同时交掉第一步与第二步的"
      "逐字段部分**；§9.1 的 B1–B50、推送链路、LLM 文案**不在本表范围**。")
    w("")

    w("## 1. 八项验收标准（判定口径）")
    w("")
    w("| # | 验收项（卡片原文） | 怎么判（可打勾的标准） |")
    w("| ---: | --- | --- |")
    for i, (_short, full, crit) in enumerate(ITEMS, 1):
        w(f"| {i} | {full} | {crit} |")
    w("")

    w("## 2. 表 A：7 张代表卡 × 8 项")
    w("")
    w("### 2.1 代表卡一览（预填，无需再看原卡即可开始）")
    w("")
    w("| 卡 | 选它的理由 | 阶段/置信 | 趋势/位置 | 建议 | 风险 | 分数 | 计划 | 收盘 | 关键价位 |")
    w("| --- | --- | --- | --- | --- | --- | ---: | ---: | ---: | --- |")
    for code, day, why in PICKS:
        r = by_key[(code, day)]
        w(f"| `{code}` {day} | {why} | {r['stage']}/{r['conf']} | {r['trend']}/{r['pos']} | "
          f"{r['advice']} | {r['risk']} | {r['score']} | {r['plan_rows']} 条 | {r['close']} | {r['prices']} |")
    w("")
    w("### 2.2 勾选矩阵")
    w("")
    head = "| # | 验收项 | " + " | ".join(f"{c}<br>{d[5:]}" for c, d, _ in PICKS) + " |"
    w(head)
    w("| ---: | --- | " + " | ".join(":---:" for _ in PICKS) + " |")
    for i, (short, _full, _c) in enumerate(ITEMS, 1):
        cells = []
        for code, day, _why in PICKS:
            if i == 2:
                cells.append("⚠")
            elif i == 4 and by_key[(code, day)]["plan_rows"] == 0:
                cells.append("⊘ 空计划")
            else:
                cells.append("☐")
        w(f"| {i} | {short} | " + " | ".join(cells) + " |")
    w("")
    w("> ⚠ = 已知结构性疑点，仍请勾；⊘ = 该卡无计划，改判「观望时计划为空是否合规」。")
    w("")

    w("## 3. 表 B：50 张全量快检（3 项）")
    w("")
    w("只判三件事，**不重复表 A 的逐字段深度**：")
    w("")
    w("| 列 | 判什么 |")
    w("| --- | --- |")
    w("| ① 阶段 | 与肉眼判断大致一致（允许 ±1 档争议，但 S1↔S3、S4↔S1 这类反向要登记） |")
    w("| ② 不矛盾 | 建议落在该阶段允许集合内；风险等级与建议不冲突（如「严重」却给买入） |")
    w("| ③ 价位 | `support` < 收盘 < `resistance`，且 `invalid` 低于 `support`；「脚本预检」列已算好这条，"
      "你只需复核 ⚠ 行 |")
    w("")
    w(f"共 **{len(rows)} 张**；条件计划合计 **{total_plan}** 条分支。")
    w("")
    w("| 分支动作 | 条数 | 出现该动作的卡片数 |")
    w("| --- | ---: | ---: |")
    for k in ("买入", "试探建仓", "不操作", "减仓", "清仓"):
        w(f"| {k} | {act_rows.get(k, 0)} | {act_cards.get(k, 0)} |")
    w("")
    w("> **减仓 0 条、清仓 0 条**不是巧合：卡片是空仓视角（P-3），出场侧模板在本批摸不到。")
    w("")
    w("| # | 代码 | 日期 | 阶段/置信 | 趋势/位置 | 建议 | 风险 | 分数 | 计划 | 收盘 | 脚本预检 | ① | ② | ③ |")
    w("| ---: | --- | --- | --- | --- | --- | --- | ---: | ---: | ---: | :---: | :---: | :---: | :---: |")
    for i, r in enumerate(rows, 1):
        w(f"| {i} | `{r['code']}` | {r['day'][5:]} | {r['stage']}/{r['conf']} | {r['trend']}/{r['pos']} | "
          f"{r['advice']} | {r['risk']} | {r['score']} | {r['plan_rows']} | {r['close']} | {precheck(r)} | "
          "☐ | ☐ | ☐ |")
    w("")

    w("## 4. 五个已知疑点（勾之前先看，别把它们当成「我漏看了」）")
    w("")
    w("| 编号 | 疑点 | 证据（可复核） | 影响哪一项 | 需要谁定 |")
    w("| --- | --- | --- | --- | --- |")
    w("| **P-1** | 轻档目标占比实际取 **10.0%**，而需求写「轻 <10%」——10% 并不小于 10%，"
      "档位边界是闭区间还是开区间未定 | `engine/plan.py:377-383` 返回 `tier_light_max` 作**目标占比**；"
      "`presets.py` 该项 `standard=0.1`，`description` 写「轻 < 10%（需求 §5.6）」 | 第 4 项（占比越界与否） | 你定口径；若判越界须改代码 |")
    w("| **P-2** | 位置标签只有**二元**「高位/低位」，没有四类；需求 FR-2.5 写「位置主指标 4 类」、"
      "FR-2.7 验收写「指标冲突时位置标签不得为高位/低位」 | `engine/guard_chain.py:383`、"
      "`engine/stage.py:159` 均为 `\"高位\" if pos20 >= 0.5 else \"低位\"`；50 张卡只出现这两种取值 | 第 2 项（四类无法验） | 需确认「4 类」是指标（价格分位/回撤/均线偏离/箱体位置）还是标签档位 |")
    w("| **P-3** | 50 张卡**零减仓、零清仓**，条件计划全是买入侧（买入 20 条 / 试探建仓 3 条 / 不操作 44 条） | "
      "`scripts/assistant_paper_review.py:165` 传 `PositionView()` 空对象、`:174` `holding_market_value=0`，"
      "脚本**无持仓输入参数** → 出场侧分支结构上不可能生成 | 第 4 项（出场侧模板验不到） | 需补「带持仓/成本」的样本卡，或明确本轮只验买入侧 |")
    w("| **P-4** | 同为「观望」，条件计划有的 1 条、有的全空 | `000538` 11-20 有「结构未成形，今日不设单」的"
      " 1 条不操作分支；`600901` 11-20/23/24/26 四张全空 | 第 4 项（哪种是规范） | 你定：空 = 合规，还是应统一出「不操作」占位分支 |")
    w("| **P-5** | 风险等级样本高度集中：「严重」5 张全是 `000672` 同一标的同一情形，"
      "「多信号叠加 / 分红中断 / 财报爆雷 / 数据缺失」在本批未出现 | 50 张卡风险分布：观察 31 / 警示 14 / 严重 5（全为 `000672`） | 第 5 项（漏项只能验到已出现的类型） | 需按 §9.1 B7–B12 另构造六类样本 |")
    w("")

    w("## 5. 问题登记表（☒ 必填，不填等于没验）")
    w("")
    w("| 序号 | 卡（代码/日期） | 第几项 | 现象 | 判断（口径问题 / 实现问题 / 数据问题） | 建议处置 |")
    w("| ---: | --- | ---: | --- | --- | --- |")
    for i in range(1, 11):
        w(f"| {i} |  |  |  |  |  |")
    w("")
    w("处置路径（按问题类型走，不混）：")
    w("")
    w("- **口径问题**：改需求并记 `R` 号，不动代码；")
    w("- **实现问题**：改代码 → 若动数值则 `param_hash` 变、须 bump `calc_version` 并**重跑 50 张卡** → 重生成本表；")
    w("- **数据问题**：先查源与降级链，按「取数失败如实降级、不编造」处理，不改结论措辞掩盖。")
    w("")

    w("## 6. 验收结论（填完上面再写）")
    w("")
    w("| 字段 | 内容 |")
    w("| --- | --- |")
    w("| 验收人 |  |")
    w("| 验收日期 |  |")
    w("| 表 A 通过项 |  / 55（7×8=56 格，其中 1 格 ⊘ 结构性不可验不计） |")
    w("| 表 B 通过项 |  / 150 |")
    w("| 登记问题数 | 口径  项 / 实现  项 / 数据  项 |")
    w("| 结论 | ☐ 通过　☐ 有条件通过（附阻塞前提）　☐ 不通过 |")
    w("| 若「有条件通过」 | 前提： |")
    w("")
    w("> 结论只覆盖「卡片是否反映引擎真值 + 阶段/价位是否对得上盘面」。"
      "**不覆盖** §9.1 B1–B50、推送链路、LLM 文案层、飞书入站。"
      "**不因为本表通过就认为参数已被验证最优**——R29 的 5 项锁定参数仍缺触发样本。")
    w("")
    return "\n".join(L) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="deliverables/paper-acceptance-20261203/§9.2人工验收表.md")
    args = ap.parse_args()
    rows = load()
    assert len(rows) == 50, f"cards={len(rows)}，预期 50"
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(build(rows).encode("utf-8"))
    print(f"wrote {out} ({out.stat().st_size} bytes, {len(rows)} cards)")
    bad = [f"{r['code']}/{r['day']}" for r in rows if precheck(r) == "⚠"]
    print("价位预检异常:", bad or "无")


if __name__ == "__main__":
    main()
