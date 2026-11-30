"""把回放 JSON 的 B21 指标摊成一份 Markdown 报告（只读，不重算、不写库）。

B21 要求「完整回合胜率 + 全部配套指标（分阶段、试探仓、链路健康度五项）」。指标本身
已经由 ``backtest_replay.replay`` 写进 ``stats["b21"]`` / ``stats["health"]``，本脚本只负责
把已有数字排版，避免出现第二套口径。

用法::

    python scripts/assistant_b21_report.py --replay data/cache/b21_main_div.json
    python scripts/assistant_b21_report.py --replay a.json --replay b.json --out b21.md
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]


def _money(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value):+,.0f}"


def _amount(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value):,.0f}"


def _pct(value: Any, digits: int = 2) -> str:
    if value is None:
        return "—"
    return f"{float(value) * 100:.{digits}f}%"


def _ok(value: Any) -> str:
    if value is None:
        return "—"
    return "✅" if value else "❌"


def _core_table(stats: Mapping[str, Any]) -> list[str]:
    b21 = stats.get("b21") or {}
    if not b21.get("trades") and b21.get("basis") != "ledger":
        return ["_无闭合回合：不计算胜率、回撤与年化。_", ""]
    rows = [
        "| 指标 | 数值 |",
        "| --- | --- |",
        f"| 口径 | {b21.get('note', '')} |",
        f"| 闭合回合 | {b21.get('trades')} |",
        f"| 胜率 | {_pct(b21.get('win_rate'))} |",
        f"| 盈亏比 | {b21.get('payoff') if b21.get('payoff') is not None else '—'} |",
        f"| 利润因子 | {b21.get('profit_factor') if b21.get('profit_factor') is not None else '—'} |",
        f"| 单笔均盈亏 | {_money(b21.get('avg_pnl'))} |",
        f"| 单笔收益标准差 | {_pct(b21.get('std_return_pct'))} |",
        f"| 累计净盈亏 | {_money(b21.get('net_pnl'))} |",
        f"| 期末净值 | {_amount(b21.get('final_equity'))} |",
        f"| 区间总收益 | {_pct(b21.get('total_return_pct'))} |",
        f"| 年化收益 | {_pct(b21.get('annualized_return_pct'))} |",
        f"| 最大回撤 | {_pct(b21.get('max_drawdown_pct'))}（{b21.get('max_drawdown_day', '—')}） |",
        f"| 平均持有天数 | {b21.get('avg_days', '—')} |",
        "",
    ]
    return rows


def _bucket_table(title: str, buckets: Mapping[str, Any], key_header: str) -> list[str]:
    if not buckets:
        return []
    rows = [
        f"**{title}**",
        "",
        f"| {key_header} | 回合 | 胜率 | 净盈亏 | 单笔 | 盈亏比 | 平均持有 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for key, item in buckets.items():
        rows.append(
            f"| {key} | {item.get('trades', 0)} | {_pct(item.get('win_rate'))} | "
            f"{_money(item.get('net_pnl'))} | {_money(item.get('avg_pnl'))} | "
            f"{item.get('payoff') if item.get('payoff') is not None else '—'} | "
            f"{item.get('avg_days', '—')} |"
        )
    rows.append("")
    return rows


def _ledger_table(stats: Mapping[str, Any]) -> list[str]:
    """组合账本口径：现金约束下的真实净值（与上面的「单笔等额名义」分开写）。"""
    ledger = stats.get("ledger") or {}
    if not ledger:
        return []
    counters = ledger.get("counters") or {}
    rows = [
        "**组合账本（现金约束下的真实净值）**",
        "",
        "| 指标 | 数值 |",
        "| --- | --- |",
        f"| 初始资金 | {_money(ledger.get('capital'))} |",
        f"| 期末净值 | {_money(ledger.get('final_equity'))} |",
        f"| 期末现金 | {_money(ledger.get('final_cash'))} |",
        f"| 区间总收益 | {_pct(ledger.get('total_return_pct'))} |",
        f"| 年化收益 | {_pct(ledger.get('annualized_return_pct'))} |",
        f"| 最大回撤 | {_pct(ledger.get('max_drawdown_pct'))}（{ledger.get('max_drawdown_day', '—')}） |",
        f"| 平均仓位（市值/净值） | {_pct(ledger.get('avg_exposure_pct'))} |",
        f"| 最多同时持仓 | {ledger.get('max_holdings', '—')} 只 |",
        f"| 期末未平仓 | {ledger.get('final_holdings', '—')} 只 |",
        f"| 成交 / 挂单 | {counters.get('fills', 0)} / {counters.get('orders_placed', 0)} |",
        f"| 挂单过期未触发 | {counters.get('orders_expired', 0)} |",
        f"| 因已持仓未挂 | {counters.get('orders_blocked_holding', 0)} |",
        f"| 现金不足缩量 / 拒单 | {counters.get('fills_scaled_down', 0)} / "
        f"{counters.get('fills_rejected_cash', 0)} |",
        f"| 出场构成（止损/止盈/到期） | {counters.get('exit_stop_loss', 0)} / "
        f"{counters.get('exit_take_profit', 0)} / {counters.get('exit_max_hold', 0)} |",
        "",
    ]
    return rows


def _health_table(stats: Mapping[str, Any]) -> list[str]:
    health = stats.get("health") or {}
    if not health.get("available"):
        return [f"_链路健康度不可用：{health.get('reason', '未采集')}_", ""]
    flip = health.get("flip_rate") or {}
    switch = health.get("stage_switch_per_year") or {}
    core = health.get("stage_core_transition_per_year") or {}
    watch = health.get("max_watch_days") or {}
    rewrite = health.get("rewrite_attribution") or {}
    checks = health.get("checks") or {}
    watch_label = watch.get("max", "—") if watch.get("applicable", True) else "不适用"
    rows = [
        "**链路健康度五项**",
        "",
        "| 指标 | 数值 | 通过线 | 结论 |",
        "| --- | --- | --- | --- |",
        f"| 动作分布：持有+观望 | {_pct(health.get('hold_plus_watch_pct'))} | ≤85% | {_ok(checks.get('action_distribution'))} |",
        f"| 动作分布：买入类（等待买点近似） | {_pct(health.get('buy_side_pct'))} | >0 | {_ok(checks.get('action_distribution'))} |",
        f"| 建议翻转率（中位） | {_pct(flip.get('median'))} | ≤{_pct(flip.get('cap'))} | {_ok(checks.get('flip_rate'))} |",
        f"| 阶段切换（方向性转换，次/年） | {core.get('median', '—')} | ≤{core.get('cap', '—')} | {_ok(checks.get('stage_switch'))} |",
        f"| 　└ 逐次切换（诊断读数） | {switch.get('median', '—')} | — | — |",
        f"| 最长连续观望（日） | {watch_label} | ≤{watch.get('cap', '—')} | {_ok(checks.get('max_watch_days'))} |",
        f"| 改写归因：绝对规则外占比 | {_pct(rewrite.get('other_rules_share'))} | ≤30% | {_ok(checks.get('rewrite_conflict'))} |",
        f"| 　└ 绝对规则（S3/S5）占比 | {_pct(rewrite.get('structural_share'))} | — | — |",
        f"| 　└ 单一规则占比（诊断读数） | {_pct(rewrite.get('single_rule_share'))} | — | — |",
        "",
        f"- 改写总数 {rewrite.get('total', 0)}，其中 S3/S5 买入类改写 {rewrite.get('buy_rewrites', 0)}"
        f"（{_pct(rewrite.get('buy_rewrite_share'))}）",
        f"- 全部适用项通过：{_ok(health.get('all_passed'))}",
    ]
    if rewrite.get("dominant_rule"):
        rows.append(
            f"- 占比最高的规则是 `{rewrite['dominant_rule']}`（{_pct(rewrite.get('single_rule_share'))}）。"
            "S3/S5 是需求明文规定的绝对禁买规则、需求自己要求它们「占绝大多数」，"
            "所以这两条占比高不是「规则与评分表冲突」，判据只看这两条之外的改写。"
        )
    for note in health.get("notes") or ():
        rows.append(f"- {note}")
    rows.append("")
    return rows


def build_report(path: Path) -> str:
    payload = json.loads(path.read_text(encoding="utf-8"))
    stats = payload.get("stats") or {}
    b21 = stats.get("b21") or {}
    lines = [
        f"# B21 回放指标 · {path.name}",
        "",
        f"- 规则版本：`{stats.get('calc_version', '—')}`",
        f"- 回放交易日：{stats.get('trading_days_replayed', '—')}",
        f"- 价格口径：{stats.get('adjust', '—')} / 红利税 {stats.get('dividend_tax_rate', '—')}",
        f"- 出场系数：{stats.get('exit_factors', '—')}",
        "",
        "## 一、核心指标",
        "",
    ]
    lines += _core_table(stats)
    lines += _ledger_table(stats)
    lines += _bucket_table("分年度", b21.get("by_year") or {}, "年度")
    lines += _bucket_table("分阶段", b21.get("by_stage") or {}, "阶段")
    missing_stages = [
        stage for stage in ("S1", "S2", "S3", "S4", "S5")
        if stage not in (b21.get("by_stage") or {})
    ]
    if missing_stages:
        lines += [
            f"- 无闭合回合的阶段：{'、'.join(missing_stages)}（按 0 计，不报胜率）。",
            "",
        ]
    lines += _bucket_table("分板块", b21.get("by_sector") or {}, "板块")
    lines += _bucket_table("分标的", b21.get("by_code") or {}, "标的")
    lines += _bucket_table("分动作", b21.get("by_action") or {}, "动作")
    lines += _bucket_table("试探仓", {"试探建仓": b21["probe"]} if b21.get("probe", {}).get("trades") else {}, "分桶")
    lines += ["## 二、链路健康度", ""]
    lines += _health_table(stats)
    lines += [
        "> 口径提醒：B21 的回撤/年化是「每笔固定名义本金」口径，不是真实组合资金曲线；",
        "> 结果仅作方案验证记录，不进评分、卡片或推送（需求 §9.4.5）。",
        "",
    ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", action="append", required=True, help="回放结果 JSON，可多次")
    parser.add_argument("--out", default=None, help="Markdown 输出路径；缺省打印到 stdout")
    args = parser.parse_args(argv)
    chunks = [build_report(Path(item)) for item in args.replay]
    text = "\n\n---\n\n".join(chunks)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8", newline="\n")
        print(f"已写入 {out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
