# -*- coding: utf-8 -*-
"""阶段抖动诊断：原始判定 vs 防抖后，切换从哪来、能不能压到 ≤8 次/年。

只做诊断，不改任何判定逻辑。用法::

    python scripts/assistant_stage_diag.py \
        --db data/cache/pool20.db --codes 000423 000538 ... \
        --start 2025-01-02 --end 2026-11-26 --index sh000001 \
        --adjust total_return --dividend-tax 0.10

输出四块：

1. **切换频率**：每只标的原始切换 / 确认切换，折算成次/年，与 `stage_switch_cap=8` 对比；
2. **转移矩阵**：谁在切给谁——如果主要是 S5↔S4 这种相邻抖动，加滞回就够；如果是
   S1↔S3 跨越式翻转，说明判定条件本身在边界上打架，加天数治标不治本；
3. **切换间隔**：两次切换之间隔了多少个交易日——间隔极短的才是抖动，间隔长的可能是真趋势转换；
4. **参数扫描**：`stage_debounce_days` 取 1–8 时的确认切换次数，直接看单调性与拐点。
"""

from __future__ import annotations

import argparse
import statistics
import sys
from bisect import bisect_right
from collections import Counter
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.assistant.config.overrides import ParamSet, Preset  # noqa: E402
from src.assistant.data.dividend import apply_total_return  # noqa: E402
from src.assistant.data.storage import AssistantStore  # noqa: E402
from src.assistant.domain import DataQuality, PositionView, StockView  # noqa: E402
from src.assistant.engine.stage import (  # noqa: E402
    StageDebounceState,
    apply_debounce,
    detect_stage,
)
from src.assistant.enums import SourceTag  # noqa: E402

TRADING_DAYS_PER_YEAR = 244


def _parse_days(start: str, end: str) -> tuple[date, date]:
    return date.fromisoformat(start), date.fromisoformat(end)


def _switch_count(values: list[str]) -> int:
    return sum(1 for i in range(1, len(values)) if values[i] != values[i - 1])


def _run_one(
    code: str,
    bars,
    days: list[date],
    params: ParamSet,
    *,
    lookback: int,
    min_bars: int,
    debounce: int,
    s5_days: int | None = None,
    min_dwell: int = 1,
    pullback_eps: float = 0.0,
) -> dict:
    """逐日算原始阶段与确认阶段；返回序列与统计。"""
    dates = [bar.trade_date for bar in bars]
    raw_seq: list[tuple[date, str]] = []
    conf_seq: list[tuple[date, str]] = []
    state = StageDebounceState()
    quality = DataQuality(sufficient=True, bars_used=0, gap_days=0)
    for day in days:
        idx = bisect_right(dates, day)
        if idx < min_bars:
            continue
        if dates[idx - 1] != day:
            continue
        window = bars[max(0, idx - lookback):idx]
        view = StockView(
            code=code, name=code, bars=window,
            position=PositionView(), source_tag=SourceTag.D1,
        )
        raw = detect_stage(view, params, quality)
        conf, state = apply_debounce(
            raw, state, days=debounce, trade_date=day,
            s5_days=s5_days, min_dwell=min_dwell, pullback_eps=pullback_eps,
        )
        raw_seq.append((day, raw.stage.value))
        conf_seq.append((day, conf.stage.value))
    years = len(conf_seq) / TRADING_DAYS_PER_YEAR if conf_seq else 0.0
    raw_switches = _switch_count([s for _, s in raw_seq])
    conf_switches = _switch_count([s for _, s in conf_seq])
    gaps: list[int] = []
    last = None
    for i, (_, stage) in enumerate(conf_seq):
        if i and stage != conf_seq[i - 1][1]:
            if last is not None:
                gaps.append(i - last)
            last = i
    transitions = Counter(
        (conf_seq[i - 1][1], conf_seq[i][1])
        for i in range(1, len(conf_seq))
        if conf_seq[i][1] != conf_seq[i - 1][1]
    )
    return {
        "code": code,
        "bars": len(conf_seq),
        "years": years,
        "raw_switches": raw_switches,
        "conf_switches": conf_switches,
        "raw_per_year": raw_switches / years if years else 0.0,
        "conf_per_year": conf_switches / years if years else 0.0,
        "gaps": gaps,
        "transitions": transitions,
        "raw_seq": raw_seq,
        "conf_seq": conf_seq,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--codes", nargs="+", required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--preset", default="standard")
    parser.add_argument("--adjust", choices=["raw", "total_return"], default="total_return")
    parser.add_argument("--dividend-tax", type=float, default=0.10)
    parser.add_argument("--lookback", type=int, default=260)
    parser.add_argument("--min-bars", type=int, default=60)
    parser.add_argument("--debounce", type=int, default=None, help="缺省用参数集里的值")
    parser.add_argument("--s5-days", type=int, default=None, help="进入 S5 的确认天数；缺省用参数集")
    parser.add_argument("--min-dwell", type=int, default=None, help="阶段最小驻留期（交易日）")
    parser.add_argument("--pullback-eps", type=float, default=None, help="上升趋势回调容忍度")
    parser.add_argument("--sweep", default="1,2,3,4,5,6,8", help="防抖天数扫描序列")
    args = parser.parse_args(argv)

    start, end = _parse_days(args.start, args.end)
    store = AssistantStore(Path(args.db))
    params = ParamSet.build(Preset(args.preset))
    debounce = args.debounce if args.debounce is not None else int(params.get("stage_debounce_days"))
    s5_days = (
        args.s5_days if args.s5_days is not None
        else (int(params.get("stage_s5_confirm_days") or 0) or None)
    )
    min_dwell = (
        args.min_dwell if args.min_dwell is not None
        else int(params.get("stage_min_dwell_days") or 1)
    )
    pullback_eps = (
        args.pullback_eps if args.pullback_eps is not None
        else float(params.get("stage_pullback_eps") or 0.0)
    )

    bars_by_code = {}
    for code in args.codes:
        bars = store.load_bars(code, end=end)
        bars = [bar for bar in bars if bar.trade_date <= end]
        if not bars:
            print(f"跳过 {code}：库里没有日线")
            continue
        if args.adjust == "total_return":
            events = store.load_dividend_events([code]).get(code, ())
            if events:
                bars = list(apply_total_return(bars, events, tax_rate=args.dividend_tax).bars)
        bars_by_code[code] = bars
    if not bars_by_code:
        print("没有可用标的")
        return 1

    # 交易日：以标的日线并集为准，但只统计回放区间内的
    all_days = sorted({bar.trade_date for bars in bars_by_code.values() for bar in bars})
    days = [day for day in all_days if start <= day <= end]

    results = {
        code: _run_one(code, bars, days, params, lookback=args.lookback,
                       min_bars=args.min_bars, debounce=debounce,
                       s5_days=s5_days, min_dwell=min_dwell, pullback_eps=pullback_eps)
        for code, bars in bars_by_code.items()
    }

    print(f"\n{'=' * 78}")
    print(f"阶段抖动诊断 · {args.db} · {start} ~ {end} · {args.adjust}")
    print(f"防抖 {debounce} 日 · S5 确认 {s5_days or debounce} 日 · "
          f"最小驻留 {min_dwell} 日 · 回调容忍 {pullback_eps:.1%}")
    print(f"{'=' * 78}\n")
    print(f"{'代码':<8s} {'交易日':>6s} {'原始切换':>8s} {'原始/年':>8s} {'确认切换':>8s} {'确认/年':>8s} {'被吃掉':>7s}")
    for code, row in results.items():
        eaten = row["raw_switches"] - row["conf_switches"]
        flag = "" if row["conf_per_year"] <= 8 else "  ❌"
        print(
            f"{code:<8s} {row['bars']:6d} {row['raw_switches']:8d} {row['raw_per_year']:8.1f} "
            f"{row['conf_switches']:8d} {row['conf_per_year']:8.1f} {eaten:7d}{flag}"
        )
    med_conf = statistics.median(r["conf_per_year"] for r in results.values())
    med_raw = statistics.median(r["raw_per_year"] for r in results.values())
    print(f"\n中位：原始 {med_raw:.1f} 次/年 → 确认 {med_conf:.1f} 次/年（通过线 ≤8）")

    print("\n" + "-" * 78)
    print("转移矩阵（确认阶段，全部标的合计）")
    print("-" * 78)
    total_trans: Counter = Counter()
    for row in results.values():
        total_trans.update(row["transitions"])
    for (src, dst), count in total_trans.most_common(15):
        print(f"  {src} → {dst}  {count:4d} 次")
    adjacent = sum(
        n for (a, b), n in total_trans.items()
        if {a, b} <= {"S4", "S5"} or {a, b} <= {"S1", "S4"} or {a, b} <= {"S2", "S4"}
    )
    print(f"\n  相邻/半相邻抖动（S4↔S5、S1↔S4、S2↔S4）：{adjacent}/{sum(total_trans.values())}")

    print("\n" + "-" * 78)
    print("切换间隔（确认阶段，交易日）")
    print("-" * 78)
    all_gaps = [gap for row in results.values() for gap in row["gaps"]]
    if all_gaps:
        short = sum(1 for gap in all_gaps if gap <= 5)
        mid = sum(1 for gap in all_gaps if 5 < gap <= 20)
        long_ = sum(1 for gap in all_gaps if gap > 20)
        print(f"  ≤5 日（抖动）：{short} 次 · 6–20 日：{mid} 次 · >20 日：{long_} 次")
        print(f"  中位间隔 {statistics.median(all_gaps):.0f} 日，最短 {min(all_gaps)} 日")
    else:
        print("  无切换")

    print("\n" + "-" * 78)
    print("防抖天数扫描（确认切换中位次/年）")
    print("-" * 78)
    for value in [int(item) for item in args.sweep.split(",") if item.strip()]:
        rates = []
        for code, bars in bars_by_code.items():
            row = _run_one(code, bars, days, params, lookback=args.lookback,
                           min_bars=args.min_bars, debounce=value,
                           s5_days=s5_days, min_dwell=min_dwell, pullback_eps=pullback_eps)
            rates.append(row["conf_per_year"])
        print(f"  days={value:<2d}  中位 {statistics.median(rates):5.1f} 次/年  "
              f"最高 {max(rates):5.1f}  {'✅' if statistics.median(rates) <= 8 else '❌'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
