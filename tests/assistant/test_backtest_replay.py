# -*- coding: utf-8 -*-
"""历史计划回放驱动（D-24）：切片、防抖累积、去重、断点续跑、规模护栏。"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from src.assistant import backtest_replay as module
from src.assistant.backtest import PlanRound
from src.assistant.backtest_replay import (
    B21_NOTIONAL,
    ReplayConfig,
    ReplayState,
    _b21_metrics,
    _drop_overlaps,
    _exit_levels,
    _health_metrics,
    _plan_rows,
    load_state,
    market_views_from_index,
    replay,
    save_state,
)
from src.assistant.config.overrides import default_param_set
from src.assistant.data.dividend import DividendEvent
from src.assistant.domain import Bar, KeyLevel, MarketView
from src.assistant.enums import Action, Stage, TriggerType
from src.assistant.engine.stage import StageDebounceState

DAY0 = date(2026, 11, 2)


def _bar(day: date, *, open_: float, high: float, low: float, close: float) -> Bar:
    return Bar(trade_date=day, open=open_, high=high, low=low, close=close, volume=1_000_000.0)


def _series(days: int = 8, start: float = 10.5) -> list[Bar]:
    """平盘偏弱的日线，便于手工指定触发日的 low/high。"""
    out: list[Bar] = []
    for i in range(days):
        day = DAY0 + timedelta(days=i)
        base = start - 0.02 * i
        out.append(_bar(day, open_=base, high=base + 0.1, low=base - 0.1, close=base))
    return out


def _days(bars: list[Bar]) -> list[date]:
    """可用交易日：首根 K 线不足以判（min_bars=2），从第二根开始。"""
    return [bar.trade_date for bar in bars[1:]]


def _branch(price: float = 10.0, valid_days: int = 2) -> SimpleNamespace:
    return SimpleNamespace(
        branch_id="b1",
        scenario="回踩买入",
        trigger_type=TriggerType.PRICE_LTE,
        trigger_price=price,
        pct_change=None,
        action=Action.BUY,
        shares=100,
        valid_days=valid_days,
    )


def _outcome(code: str = "600000", *, plans=None, trend: str = "上升", key_levels=None) -> SimpleNamespace:
    return SimpleNamespace(
        result=SimpleNamespace(
            code=code,
            plans=tuple(plans or ()),
            key_levels=key_levels if key_levels is not None else (
                KeyLevel(price=9.4, kind="support", source="重要均线"),
            ),
            stage_result=SimpleNamespace(stage=SimpleNamespace(value=Stage.S1.value)),
            conclusion=SimpleNamespace(trend=trend, advice=Action.BUY),
        ),
        stage_state=StageDebounceState(stage=Stage.S1, as_of=DAY0),
    )


def _patch_chain(monkeypatch, fn) -> None:
    monkeypatch.setattr(module, "run_guard_chain", fn)


class TestGuards:
    def test_rejects_too_short_lookback(self) -> None:
        with pytest.raises(ValueError):
            ReplayConfig(lookback_bars=10, min_bars=60)

    def test_replay_requires_bars(self) -> None:
        with pytest.raises(ValueError):
            replay(days=[DAY0], bars_by_code={}, config=_config())

    def test_rejects_non_positive_exit_factor(self) -> None:
        with pytest.raises(ValueError):
            _config(take_profit_factor=0)
        with pytest.raises(ValueError):
            _config(stop_loss_factor=-1)


class TestSlicingAndSkip:
    def test_stale_day_is_skipped_not_guessed(self, monkeypatch) -> None:
        """T 日 K 线未发布 → 该标的当日不跑，绝不拿旧结论冒充当日。"""
        calls: list[date] = []

        def fake_chain(inp):  # noqa: ANN001, ANN202
            calls.append(inp.expected_data_date)
            return _outcome()

        _patch_chain(monkeypatch, fake_chain)
        bars = _series(8)[:5]
        days = _days(bars) + [bars[-1].trade_date + timedelta(days=1)]

        result = replay(days=days, bars_by_code={"600000": bars}, config=_config())

        assert len(calls) == 4
        assert result.counters["skipped_stale_bars"] == 1

    def test_insufficient_bars_skipped(self, monkeypatch) -> None:
        _patch_chain(monkeypatch, lambda inp: _outcome())
        bars = _series(8)

        result = replay(
            days=[bar.trade_date for bar in bars],
            bars_by_code={"600000": bars},
            config=_config(min_bars=10),
        )

        assert result.days == 0, "一根都跑不了的日子不算已回放"
        assert result.counters["skipped_insufficient_bars"] == 8
        assert result.counters["skipped_days"] == 8

    def test_market_missing_counted(self, monkeypatch) -> None:
        _patch_chain(monkeypatch, lambda inp: _outcome())
        bars = _series(8)

        result = replay(days=_days(bars), bars_by_code={"600000": bars}, config=_config())

        assert result.days == 7
        assert result.counters["market_missing_days"] == 7

    def test_guard_runs_use_growing_calendar(self, monkeypatch) -> None:
        """防前视：传给守卫链的交易日只能到当天，不能提前把未来日历塞进去。"""
        seen: list[int] = []

        def fake_chain(inp):  # noqa: ANN001, ANN202
            seen.append(len(inp.trading_days or ()))
            return _outcome()

        _patch_chain(monkeypatch, fake_chain)
        bars = _series(5)

        replay(days=_days(bars), bars_by_code={"600000": bars}, config=_config())

        assert seen == [1, 2, 3, 4], "日历长度跟着日子增长，不能一次给全量"

    def test_generated_at_is_after_close(self, monkeypatch) -> None:
        stamps: list[datetime] = []

        def fake_chain(inp):  # noqa: ANN001, ANN202
            stamps.append(inp.generated_at)
            return _outcome()

        _patch_chain(monkeypatch, fake_chain)
        bars = _series(4)

        replay(days=_days(bars), bars_by_code={"600000": bars}, config=_config())

        assert [stamp.hour for stamp in stamps] == [20, 20, 20]


class TestRounds:
    def test_trigger_and_stop_loss_produce_closed_round(self, monkeypatch) -> None:
        bars = _series(8)
        # 计划在 bars[2] 当日生成（T+1 才生效）：bars[3] 回踩触发，bars[4] 跌破支撑 9.4
        bars[3] = _bar(bars[3].trade_date, open_=10.3, high=10.4, low=9.9, close=10.2)
        bars[4] = _bar(bars[4].trade_date, open_=9.3, high=9.5, low=9.0, close=9.1)
        plan_day = bars[2].trade_date

        def fake_chain(inp):  # noqa: ANN001, ANN202
            if inp.expected_data_date == plan_day:
                return _outcome(plans=[_branch()])
            return _outcome()

        _patch_chain(monkeypatch, fake_chain)

        result = replay(days=_days(bars), bars_by_code={"600000": bars}, config=_config())

        closed = [row for row in result.rounds if row.closed]
        assert len(closed) == 1
        round_ = closed[0]
        assert round_.entry_date == bars[3].trade_date, "计划次日才可触发"
        assert round_.entry_price == 10.0  # 未跳空，按触发价成交
        assert round_.exit_date == bars[4].trade_date
        assert round_.exit_reason == "stop_loss"
        assert round_.exit_price == 9.4  # 出场价取当日关键支撑
        assert round_.net_pnl < 0
        assert result.stats["closed"] == 1
        assert result.stats["sample_sufficient"] is False  # 样本不足不报胜率
        assert result.stats["win_rate"] is None
        assert result.plans == 1
        assert result.stats["triggered"] == 1
        assert result.stats["open_positions"] == 0
        assert result.stats["untriggered"] == 0

    def test_exit_levels_pick_nearest_support_and_resistance(self) -> None:
        result = SimpleNamespace(
            key_levels=(
                KeyLevel(price=8.0, kind="support", source="前低"),
                KeyLevel(price=9.5, kind="support", source="均线"),
                KeyLevel(price=11.0, kind="resistance", source="前高"),
                KeyLevel(price=13.0, kind="resistance", source="箱体上沿"),
            )
        )

        stop_loss, take_profit = _exit_levels(result, 10.0)

        assert stop_loss == 9.5
        assert take_profit == 11.0

    def test_exit_factors_scale_structural_distance_only(self) -> None:
        """出场系数只缩放结构位距离，不改入场计划；缺阻力时不凭空造止盈价。"""
        levels = (
            KeyLevel(price=9.5, kind="support", source="均线"),
            KeyLevel(price=11.0, kind="resistance", source="前高"),
        )
        outcome = _outcome(plans=[_branch()], key_levels=levels)
        base = _plan_rows(outcome.result, DAY0)[0]
        assert (base["stop_loss"], base["take_profit"]) == (9.5, 11.0)

        scaled = _plan_rows(
            outcome.result, DAY0, take_profit_factor=2.0, stop_loss_factor=0.5
        )[0]
        assert scaled["stop_loss"] == pytest.approx(9.75)
        assert scaled["take_profit"] == pytest.approx(12.0)
        assert scaled["date"] == base["date"]
        assert scaled["trigger_price"] == base["trigger_price"]
        assert scaled["shares"] == base["shares"]

        no_resistance = _outcome(plans=[_branch()])
        row = _plan_rows(no_resistance.result, DAY0, take_profit_factor=2.0)[0]
        assert row["take_profit"] is None

    def test_exit_factors_recorded_in_stats(self, monkeypatch) -> None:
        bars = _series(8)
        _patch_chain(monkeypatch, lambda inp: _outcome())
        result = replay(
            days=_days(bars),
            bars_by_code={"600000": bars},
            config=_config(take_profit_factor=1.5, stop_loss_factor=0.8),
        )
        assert result.stats["exit_factors"] == {
            "take_profit_factor": 1.5,
            "stop_loss_factor": 0.8,
            "max_hold_days": 60,
        }

    def test_replay_stats_include_b21_and_health(self, monkeypatch) -> None:
        bars = _series(8)
        bars[3] = _bar(bars[3].trade_date, open_=10.3, high=10.4, low=9.9, close=10.2)
        bars[4] = _bar(bars[4].trade_date, open_=9.3, high=9.5, low=9.0, close=9.1)
        plan_day = bars[2].trade_date

        def fake_chain(inp):  # noqa: ANN001, ANN202
            if inp.expected_data_date == plan_day:
                return _outcome(plans=[_branch()])
            return _outcome()

        _patch_chain(monkeypatch, fake_chain)
        result = replay(days=_days(bars), bars_by_code={"600000": bars}, config=_config())

        assert result.stats["b21"]["trades"] == 1
        assert result.stats["b21"]["basis"] == "fixed_notional"
        assert result.stats["health"]["available"] is True
        assert "action_distribution" in result.stats["health"]
        assert "checks" in result.stats["health"]

    def test_b21_metrics_use_fixed_notional_and_bucket_actions(self) -> None:
        days = [DAY0 + timedelta(days=i) for i in range(60)]
        bars = [
            _bar(day, open_=10.0, high=10.2, low=9.8, close=10.0)
            for day in days
        ]
        win = PlanRound(
            code="600000",
            branch_id="b1",
            action=Action.ADD.value,
            entry_date=days[2],
            entry_price=10.0,
            exit_date=days[10],
            exit_price=11.0,
            exit_reason="take_profit",
            days_held=8,
            closed=True,
        )
        loss = PlanRound(
            code="600000",
            branch_id="b2",
            action=Action.ADD.value,
            entry_date=days[20],
            entry_price=10.0,
            exit_date=days[30],
            exit_price=8.0,
            exit_reason="stop_loss",
            days_held=10,
            closed=True,
        )
        probe = PlanRound(
            code="600001",
            branch_id="b3",
            action=Action.PROBE.value,
            entry_date=days[35],
            entry_price=10.0,
            exit_date=days[40],
            exit_price=10.5,
            exit_reason="take_profit",
            days_held=5,
            closed=True,
        )
        metrics = _b21_metrics(
            [win, loss, probe],
            {"600000": bars, "600001": bars},
            days,
            cost_bps=3.0,
        )
        assert metrics["basis"] == "fixed_notional"
        assert metrics["notional"] == B21_NOTIONAL
        assert metrics["trades"] == 3
        assert metrics["win_rate"] == pytest.approx(2 / 3, abs=1e-4)
        assert metrics["net_pnl"] < 0, "两笔大亏一笔小赚，合计应为负"
        assert metrics["max_drawdown_pct"] < 0
        assert set(metrics["by_month"]) == {"2026-11", "2026-12"}
        assert metrics["by_action"][Action.ADD.value]["trades"] == 2
        assert metrics["by_code"]["600000"]["trades"] == 2
        assert metrics["by_sector"]["未映射"]["trades"] == 3
        assert metrics["probe"]["trades"] == 1
        assert metrics["capital"] >= B21_NOTIONAL
        assert metrics["annualized_return_pct"] is not None

    def test_health_metrics_flags_overactive_rewrites_and_flips(self) -> None:
        days = [DAY0 + timedelta(days=i) for i in range(244)]
        advice = {
            "600000": [
                (days[0], Action.ADD.value),
                (days[1], Action.WATCH.value),
                (days[2], Action.WATCH.value),
                (days[3], Action.ADD.value),
            ],
            "600001": [(days[0], Action.HOLD.value), (days[1], Action.HOLD.value)],
        }
        stages = {
            "600000": [
                (days[0], Stage.S1.value),
                (days[1], Stage.S1.value),
                (days[2], Stage.S2.value),
                (days[3], Stage.S3.value),
            ],
            "600001": [(days[0], Stage.S1.value), (days[1], Stage.S1.value)],
        }
        from collections import Counter

        health = _health_metrics(
            advice,
            stages,
            # 用真实 rule_id：两条都是「有条件允许」阶段的改写，不在绝对规则集合里，
            # 所以整批改写都算「越权」，判据应当判越界。
            Counter({"stage_s4_wait_confirm": 3, "stage_s1_no_countertrend_trim": 1}),
            2,
            days,
            flip_cap=0.25,
            stage_cap=8,
        )
        assert health["available"] is True
        assert health["flip_rate"]["median"] == pytest.approx(1 / 3, abs=1e-3)
        assert health["stage_switch_per_year"]["median"] == pytest.approx(1.0, abs=0.01)
        assert health["max_watch_days"]["max"] == 2
        assert health["rewrite_attribution"]["single_rule_share"] == 0.75
        assert health["rewrite_attribution"]["other_rules_share"] == 1.0
        assert health["checks"]["flip_rate"] is False
        assert health["checks"]["rewrite_conflict"] is False
        assert "max_watch_days" not in health["checks"], "连续观望 D-46 起不再是硬判据"
        assert health["max_watch_days"]["applicable"] is False

    def test_stage_switch_check_ignores_s5_round_trips(self) -> None:
        """S1→S5→S1 是「犹豫后回到原判断」，不该按 2 次切换判越界。

        需求 §5.4 第③条的目的是检测策略反复改主意导致的塌缩；S5 是「判不出来」的
        兜底态，不是一种方向判断。逐次口径把它记成 2 次，合并口径记 0 次。
        """
        days = [DAY0 + timedelta(days=i) for i in range(244)]
        # 逐次：S1 S5 S1 S5 S1 → 4 次切换 / 1 年 = 4；方向性转换：全 S1 → 0
        stages = {
            "600000": [
                (days[0], Stage.S1.value),
                (days[1], Stage.S5.value),
                (days[2], Stage.S1.value),
                (days[3], Stage.S5.value),
                (days[4], Stage.S1.value),
            ]
        }
        advice = {"600000": [(d, Action.HOLD.value) for d in days[:5]]}
        from collections import Counter

        health = _health_metrics(
            advice, stages, Counter(), 0, days, flip_cap=0.25, stage_cap=8
        )
        assert health["stage_switch_per_year"]["median"] == pytest.approx(4.0, abs=0.01)
        assert health["stage_core_transition_per_year"]["median"] == pytest.approx(0.0, abs=0.01)
        assert health["stage_switch_per_year"]["basis"] == "diagnostic"
        assert health["stage_core_transition_per_year"]["basis"] == "checks"
        assert health["checks"]["stage_switch"] is True, "S5 往返不该判越界"

    def test_stage_switch_check_still_flags_real_direction_flips(self) -> None:
        """合并 S5 后仍要能抓到真正的方向来回：S1→S3→S1→S3 是 3 次转换。"""
        days = [DAY0 + timedelta(days=i) for i in range(244)]
        stages = {
            "600000": [
                (days[0], Stage.S1.value),
                (days[1], Stage.S3.value),
                (days[2], Stage.S1.value),
                (days[3], Stage.S3.value),
            ]
        }
        advice = {"600000": [(d, Action.HOLD.value) for d in days[:4]]}
        from collections import Counter

        health = _health_metrics(
            advice, stages, Counter(), 0, days, flip_cap=0.25, stage_cap=8
        )
        assert health["stage_core_transition_per_year"]["median"] == pytest.approx(3.0, abs=0.01)
        assert health["checks"]["stage_switch"] is True
        # 同样的序列按更紧的线（严格档 6）仍应过，但 8 次方向转换必然越界
        tight = _health_metrics(
            advice, stages, Counter(), 0, days, flip_cap=0.25, stage_cap=2
        )
        assert tight["checks"]["stage_switch"] is False, "真方向翻转必须能被判越界"

    def test_rewrite_conflict_ignores_absolute_rules(self) -> None:
        """S3/S5 是需求明文的绝对禁买规则，需求自己要求它们「占绝大多数」，
        所以它们占比高不是「规则与评分表冲突」，判据只看这两条之外的改写。"""
        days = [DAY0 + timedelta(days=i) for i in range(244)]
        advice = {"600000": [(d, Action.WATCH.value) for d in days[:3]]}
        stages = {"600000": [(d, Stage.S5.value) for d in days[:3]]}
        from collections import Counter

        health = _health_metrics(
            advice,
            stages,
            Counter({
                "stage_s5_no_structure": 836,
                "stage_s4_wait_confirm": 28,
                "stage_s4_no_scale_in": 1,
            }),
            836,
            days,
            flip_cap=0.25,
            stage_cap=8,
        )
        rewrite = health["rewrite_attribution"]
        assert rewrite["single_rule_share"] == pytest.approx(836 / 865, abs=1e-4)
        assert rewrite["structural_share"] == pytest.approx(836 / 865, abs=1e-4)
        assert rewrite["other_rules_share"] == pytest.approx(29 / 865, abs=1e-4)
        assert rewrite["dominant_rule"] == "stage_s5_no_structure"
        assert rewrite["single_rule_basis"] == "diagnostic"
        assert health["checks"]["rewrite_conflict"] is True, "S5 独占不该判越界"

    def test_rewrite_conflict_flags_overreach_by_conditional_rules(self) -> None:
        """S1/S2/S4 是「有条件允许」的阶段；它们被大量改写才说明规则越权。"""
        days = [DAY0 + timedelta(days=i) for i in range(244)]
        advice = {"600000": [(d, Action.WATCH.value) for d in days[:3]]}
        stages = {"600000": [(d, Stage.S4.value) for d in days[:3]]}
        from collections import Counter

        health = _health_metrics(
            advice,
            stages,
            Counter({"stage_s5_no_structure": 70, "stage_s4_wait_confirm": 30}),
            0,
            days,
            flip_cap=0.25,
            stage_cap=8,
        )
        assert health["rewrite_attribution"]["other_rules_share"] == pytest.approx(0.3, abs=1e-4)
        assert health["checks"]["rewrite_conflict"] is True, "刚好 30% 不该越界"

        over = _health_metrics(
            advice,
            stages,
            Counter({"stage_s5_no_structure": 60, "stage_s4_wait_confirm": 40}),
            0,
            days,
            flip_cap=0.25,
            stage_cap=8,
        )
        assert over["checks"]["rewrite_conflict"] is False, "40% 越界"

    def test_rewrite_conflict_is_none_without_rewrites(self) -> None:
        """没有任何改写时是「无可判据」，不是「通过」——两者不能混。"""
        days = [DAY0 + timedelta(days=i) for i in range(244)]
        advice = {"600000": [(d, Action.HOLD.value) for d in days[:3]]}
        stages = {"600000": [(d, Stage.S1.value) for d in days[:3]]}
        from collections import Counter

        health = _health_metrics(
            advice, stages, Counter(), 0, days, flip_cap=0.25, stage_cap=8
        )
        assert health["rewrite_attribution"]["total"] == 0
        assert health["checks"]["rewrite_conflict"] is None
        assert health["rewrite_attribution"]["dominant_rule"] is None

    def test_overlap_is_not_double_counted(self, monkeypatch) -> None:
        """同一标的已有未平回合时，后续触发不再建仓（组合层约束的保守近似）。"""
        bars = _series(8)
        for idx in (3, 4):
            bars[idx] = _bar(bars[idx].trade_date, open_=10.3, high=10.4, low=9.9, close=10.2)
        plan_days = {bars[2].trade_date, bars[3].trade_date}

        def fake_chain(inp):  # noqa: ANN001, ANN202
            if inp.expected_data_date in plan_days:
                return _outcome(plans=[_branch(valid_days=3)])
            return _outcome()

        _patch_chain(monkeypatch, fake_chain)

        result = replay(days=_days(bars), bars_by_code={"600000": bars}, config=_config())

        assert result.counters["overlap_skipped"] == 1
        entries = [row.entry_date for row in result.rounds if row.entry_date]
        assert entries == [bars[3].trade_date]


class TestStateAndCheckpoint:
    def test_checkpoint_roundtrip(self, tmp_path) -> None:
        state = ReplayState(
            last_day=DAY0,
            days_done=1,
            rounds=[PlanRound(code="600000", branch_id="b1", closed=True, entry_date=DAY0)],
            stages={"600000": StageDebounceState(stage=Stage.S1, as_of=DAY0)},
            previous={"600000": ("上升", "买入")},
            counters={"guard_runs": 1},
        )
        path = tmp_path / "checkpoint.json"

        save_state(state, path)
        loaded = load_state(path)

        assert loaded is not None
        assert loaded.last_day == DAY0
        assert loaded.rounds[0].code == "600000"
        assert loaded.stages["600000"].stage is Stage.S1
        assert loaded.previous["600000"] == ("上升", "买入")
        assert loaded.counters["guard_runs"] == 1

    def test_broken_checkpoint_is_ignored(self, tmp_path) -> None:
        path = tmp_path / "checkpoint.json"
        path.write_text("{not json", encoding="utf-8")

        assert load_state(path) is None

    def test_missing_checkpoint_is_none(self, tmp_path) -> None:
        assert load_state(tmp_path / "nope.json") is None

    def test_resume_does_not_reprocess_days(self, monkeypatch, tmp_path) -> None:
        _patch_chain(monkeypatch, lambda inp: _outcome())
        bars = _series(8)
        days = _days(bars)
        path = tmp_path / "checkpoint.json"
        cfg = _config()

        first = replay(
            days=days,
            bars_by_code={"600000": bars},
            config=cfg,
            checkpoint_path=path,
            state=ReplayState(),
        )
        assert first.days == 7

        loaded = load_state(path)
        assert loaded is not None
        again = replay(
            days=days,
            bars_by_code={"600000": bars},
            config=cfg,
            checkpoint_path=path,
            state=loaded,
        )

        assert again.days == 0, "已回放过的交易日不能重复跑"
        assert again.counters["guard_runs"] == 7, "续跑不新增回放次数"
        assert loaded.days_done == 7

    def test_max_days_truncates_and_flags(self, monkeypatch) -> None:
        _patch_chain(monkeypatch, lambda inp: _outcome())
        bars = _series(8)

        result = replay(
            days=_days(bars),
            bars_by_code={"600000": bars},
            config=_config(max_days=3),
        )

        assert result.days == 3
        assert result.truncated is True

    def test_checkpoint_written_periodically(self, monkeypatch, tmp_path) -> None:
        _patch_chain(monkeypatch, lambda inp: _outcome())
        bars = _series(8)
        path = tmp_path / "checkpoint.json"

        replay(
            days=_days(bars),
            bars_by_code={"600000": bars},
            config=_config(checkpoint_every=2),
            checkpoint_path=path,
        )

        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["last_day"] == bars[-1].trade_date.isoformat()
        assert payload["days_done"] == 7

    def test_stage_state_carries_across_days(self, monkeypatch) -> None:
        """跨日防抖不能每天重置：第二天必须看到第一天的 stage。"""
        seen: list[str | None] = []

        def fake_chain(inp):  # noqa: ANN001, ANN202
            seen.append(inp.stage_state.stage.value if inp.stage_state.stage else None)
            return _outcome()

        _patch_chain(monkeypatch, fake_chain)
        bars = _series(4)

        replay(days=_days(bars), bars_by_code={"600000": bars}, config=_config())

        assert seen[0] is None
        assert seen[1:] == ["S1", "S1"]


class TestIntegration:
    def test_real_guard_chain_runs_over_window(self) -> None:
        """接真守卫链跑一段，确认逐日切片不会因数据不足/参数缺失抛错。"""
        from tests.assistant.helpers import make_bars, trending

        bars = make_bars(trending(200))
        days = [bar.trade_date for bar in bars][-6:]

        result = replay(
            days=days,
            bars_by_code={"600000": bars},
            config=ReplayConfig(min_bars=60, lookback_bars=120, progress_every=0),
        )

        assert result.days == 6
        assert result.stats["calc_version"].startswith("cv1-")
        assert "by_stage" in result.stats and "by_code" in result.stats
        assert result.counters["guard_runs"] == 6
        assert any("组合层资金曲线" in item for item in result.stats["not_modelled"])

    def test_replay_result_serializes(self) -> None:
        from tests.assistant.helpers import make_bars, trending

        bars = make_bars(trending(200))
        result = replay(
            days=[bar.trade_date for bar in bars][-3:],
            bars_by_code={"600000": bars},
            config=ReplayConfig(min_bars=60, lookback_bars=120, progress_every=0),
        )

        payload = json.loads(json.dumps(result.as_dict(), ensure_ascii=False))
        assert payload["days"] == 3
        assert isinstance(payload["stats"], dict)


def _config(**kwargs) -> ReplayConfig:
    base = {
        "lookback_bars": 60,
        "min_bars": 2,
        "params": default_param_set(),
        "progress_every": 0,
    }
    base.update(kwargs)
    return ReplayConfig(**base)


def test_drop_overlaps_keeps_first_entry() -> None:
    first = PlanRound(
        code="600000", branch_id="a", entry_date=DAY0, exit_date=DAY0 + timedelta(days=3), closed=True
    )
    second = PlanRound(
        code="600000",
        branch_id="b",
        entry_date=DAY0 + timedelta(days=1),
        exit_date=DAY0 + timedelta(days=5),
        closed=True,
    )
    third = PlanRound(
        code="600000",
        branch_id="c",
        entry_date=DAY0 + timedelta(days=6),
        exit_date=DAY0 + timedelta(days=8),
        closed=True,
    )

    accepted, dropped = _drop_overlaps([second, third], [first])

    assert [row.branch_id for row in accepted] == ["c"]
    assert dropped == 1


def test_overlap_is_scoped_per_code() -> None:
    """去重必须按标的分组：A 的持仓不能挡住 B 的入场（早年漏了这个过滤，
    10 只 × 460 天只剩 10 笔成交）。"""
    open_a = PlanRound(code="600000", branch_id="a", entry_date=DAY0, closed=False)
    new_b = PlanRound(
        code="000001",
        branch_id="b",
        entry_date=DAY0 + timedelta(days=1),
        exit_date=DAY0 + timedelta(days=4),
        closed=True,
    )

    accepted, dropped = _drop_overlaps([new_b], [open_a])

    assert dropped == 0
    assert accepted == [new_b]


def test_same_code_open_position_blocks_reentry() -> None:
    open_a = PlanRound(code="600000", branch_id="a", entry_date=DAY0, closed=False)
    later_a = PlanRound(code="600000", branch_id="b", entry_date=DAY0 + timedelta(days=2), closed=True)

    accepted, dropped = _drop_overlaps([later_a], [open_a])

    assert dropped == 1
    assert accepted == []


def test_drop_overlaps_keeps_untriggered_rows() -> None:
    """未触发（entry=None）不代表持仓，不能被去重逻辑吃掉。"""
    untriggered = PlanRound(code="600000", branch_id="x", closed=False, note="有效期内未触发")

    accepted, dropped = _drop_overlaps([untriggered], [])

    assert [row.branch_id for row in accepted] == ["x"]
    assert dropped == 0


# ---- 大盘注入（D-30）------------------------------------------------------
def _index_series(count: int, *, start: float = 3000.0, step: float = 6.0,
                  start_day: date = date(2026, 1, 5)) -> list[Bar]:
    """构造一段单调上行的指数日线（MA20 在上方且向上 → 应为偏强档）。"""
    out: list[Bar] = []
    for i in range(count):
        day = start_day + timedelta(days=i)
        close = start + step * i
        out.append(_bar(day, open_=close - 2, high=close + 3, low=close - 4, close=close))
    return out


class TestEntryGate:
    """入场硬门槛（对照实验）：偏弱日不新开仓，但缺数据不算偏弱。"""

    def _market(self, days, regime: str) -> dict:
        return {day: MarketView(regime=regime) for day in days}

    def test_gate_off_is_product_default(self) -> None:
        assert ReplayConfig().entry_gate == "off"

    def test_rejects_unknown_gate(self) -> None:
        with pytest.raises(ValueError):
            ReplayConfig(entry_gate="market_crashed")

    def test_gate_helper_blocks_nothing_when_off(self) -> None:
        plans = [{"code": "600000", "action": "买入"}]

        kept, blocked = module._apply_entry_gate(plans, MarketView(regime="偏弱"), "off")

        assert kept == plans and blocked == 0

    def test_gate_helper_blocks_only_弱(self) -> None:
        plans = [{"code": "600000"}, {"code": "600001"}]

        assert module._apply_entry_gate(plans, MarketView(regime="偏弱"), "market_weak") == ([], 2)
        for regime in ("中性", "偏强"):
            kept, blocked = module._apply_entry_gate(plans, MarketView(regime=regime), "market_weak")
            assert kept == plans and blocked == 0

    def test_missing_or_degraded_market_does_not_block(self) -> None:
        """「没有数据」不等于「环境差」：缺失与降级（regime 为空）都不拦。"""
        plans = [{"code": "600000"}]

        assert module._apply_entry_gate(plans, None, "market_weak") == (plans, 0)
        degraded = MarketView(regime="", regime_degraded=True)
        assert module._apply_entry_gate(plans, degraded, "market_weak") == (plans, 0)

    def test_weak_market_blocks_all_entries_in_replay(self, monkeypatch) -> None:
        _patch_chain(monkeypatch, lambda inp: _outcome(plans=[_branch(price=10.0)]))
        bars = _series(8)
        days = _days(bars)

        result = replay(
            days=days,
            bars_by_code={"600000": bars},
            config=_config(entry_gate="market_weak"),
            market_by_day=self._market(days, "偏弱"),
        )

        assert result.counters["gated_plans"] == len(days)
        assert result.stats["entry_gate"] == {"gate": "market_weak", "blocked_plans": len(days)}
        # 计划数照记（与对照组可比），挡掉的是回合
        assert result.plans == len(days)
        assert result.rounds == ()
        assert result.stats["closed"] == 0

    def test_same_day_strong_market_keeps_entries(self, monkeypatch) -> None:
        _patch_chain(monkeypatch, lambda inp: _outcome(plans=[_branch(price=10.0)]))
        bars = _series(8)
        days = _days(bars)

        result = replay(
            days=days,
            bars_by_code={"600000": bars},
            config=_config(entry_gate="market_weak"),
            market_by_day=self._market(days, "偏强"),
        )

        assert "gated_plans" not in result.counters
        assert result.rounds, "偏强日不该被门槛拦掉"


class TestMarketViews:
    def test_regime_computed_for_each_day(self) -> None:
        bars = _index_series(60)
        days = [bar.trade_date for bar in bars[-3:]]

        views = market_views_from_index(bars, days, symbol="sh000001")

        assert set(views) == set(days)
        first = views[days[0]]
        assert first.index_code == "sh000001"
        assert first.regime, "有效档必须给出档位名，不能留空"
        assert first.regime_degraded is False
        assert first.pct_change > 0

    def test_width_stays_unavailable(self) -> None:
        """涨跌家数回放拿不到：宽度必须留空，别用 0 或 1 假装有数据。"""
        bars = _index_series(60)

        views = market_views_from_index(bars, [bars[-1].trade_date])

        view = views[bars[-1].trade_date]
        assert view.advance_ratio is None
        assert view.width_degraded is True

    def test_no_future_bars_leak(self) -> None:
        """T 只用 ≤T 的日线：把 T 之后的暴跌接在后面，T 的档位不能变。"""
        bars = _index_series(60)
        day = bars[40].trade_date
        crash = [
            _bar(day + timedelta(days=i + 1), open_=1000.0, high=1000.0, low=900.0, close=900.0)
            for i in range(19)
        ]

        plain = market_views_from_index(bars[:41], [day])
        with_future = market_views_from_index(bars[:41] + crash, [day])

        assert plain[day] == with_future[day]

    def test_insufficient_bars_is_omitted_not_guessed(self) -> None:
        bars = _index_series(10)

        views = market_views_from_index(bars, [bars[-1].trade_date], min_bars=30)

        assert views == {}, "根数不够就不放进去，由回放层记成大盘缺失"

    def test_day_without_index_bar_is_omitted(self) -> None:
        bars = _index_series(60)
        missing = bars[-1].trade_date + timedelta(days=5)

        views = market_views_from_index(bars, [missing])

        assert missing not in views


class TestTotalReturnMode:
    """含分红口径（D-31）：统计要自报口径，``not_modelled`` 不能自相矛盾。"""

    @staticmethod
    def _run(adjust: str, events=None, tax: float = 0.0):
        from tests.assistant.helpers import make_bars, trending

        bars = make_bars(trending(200))
        days = [bar.trade_date for bar in bars][-6:]
        return replay(
            days=days,
            bars_by_code={"600000": bars},
            config=ReplayConfig(
                min_bars=60, lookback_bars=120, progress_every=0,
                adjust=adjust, dividend_tax_rate=tax,
            ),
            dividend_events=events,
        )

    def test_raw_mode_keeps_dividend_unmodelled(self) -> None:
        result = self._run("raw")

        assert result.stats["adjust"] == "raw"
        assert any(item.startswith("分红再投") for item in result.stats["not_modelled"])
        assert "dividend_events_applied" not in result.stats

    def test_total_return_rewrites_not_modelled(self) -> None:
        from tests.assistant.helpers import make_bars, trending

        bars = make_bars(trending(200))
        event = DividendEvent(code="600000", ex_date=bars[-80].trade_date, cash_per_share=1.0)
        result = self._run("total_return", events={"600000": [event]})

        assert result.stats["adjust"] == "total_return"
        assert result.stats["dividend_events_applied"] == 1
        modeled = result.stats["not_modelled"]
        assert not any(item.startswith("分红再投与") for item in modeled)
        assert any("税前全额" in item for item in modeled)

    def test_tax_rate_recorded_in_not_modelled(self) -> None:
        from tests.assistant.helpers import make_bars, trending

        bars = make_bars(trending(200))
        event = DividendEvent(code="600000", ex_date=bars[-80].trade_date, cash_per_share=1.0)
        result = self._run("total_return", events={"600000": [event]}, tax=0.10)

        assert result.stats["dividend_tax_rate"] == pytest.approx(0.10)
        assert any("10% 红利税" in item for item in result.stats["not_modelled"])

    def test_codes_without_events_are_counted(self) -> None:
        result = self._run("total_return", events={})

        assert result.counters["dividend_codes_without_events"] == 1
        assert result.stats["dividend_events_applied"] == 0
        assert any("没有分红事件记录" in item for item in result.stats["not_modelled"])

    def test_rejects_unknown_adjust(self) -> None:
        with pytest.raises(ValueError, match="adjust"):
            ReplayConfig(adjust="qfq")


class TestMaxWatchDaysDiagnostic:
    """D-46（2026-12-01 裁决）：连续观望降为诊断读数，塌缩仍由 §5.4 三道校验抓。"""

    def _health(self, *, watch_days: int = 300, position_tracking: bool = True):
        days = [DAY0 + timedelta(days=i) for i in range(watch_days + 4)]
        # 一只标的全程观望 → 连续观望 = 整个区间，远超 20 日线
        advice = {"600000": [(d, Action.WATCH.value) for d in days[:watch_days]]}
        stages = {"600000": [(d, Stage.S5.value) for d in days[:watch_days]]}
        from collections import Counter

        return _health_metrics(
            advice,
            stages,
            Counter(),
            0,
            days,
            flip_cap=0.25,
            stage_cap=8,
            watch_cap=20,
            position_tracking=position_tracking,
        )

    def test_long_watch_no_longer_blocks_all_passed(self) -> None:
        """同样的全观望输入：旧口径被 max_watch_days 判死，新口径由其余判据决定。"""
        health = self._health(watch_days=300)
        assert health["max_watch_days"]["max"] == 300
        assert health["max_watch_days"]["cap"] == 20
        assert health["max_watch_days"]["basis"] == "diagnostic"
        # 关键：超线不再进入 checks —— 不再因为「等得久」本身被判死
        assert "max_watch_days" not in health["checks"]
        # 全观望 + 零买入这一种真塌缩仍由 action_distribution 拦住（见下一个测试），
        # 所以这里不要求 all_passed is True，只要求失败原因不是连续观望。
        assert health["checks"]["action_distribution"] is False
        assert health["all_passed"] is False

    def test_diagnostic_field_is_not_silently_dropped(self) -> None:
        health = self._health(watch_days=460)
        field = health["max_watch_days"]
        assert field["max"] == 460
        assert field["applicable"] is True
        assert "不参与通过判定" in field["note"]
        assert "§5.4 三道" in field["note"]

    def test_real_stall_is_still_caught_by_flip_rate(self) -> None:
        # 真塌缩：advice 在同一档卡死且反复翻转 → flip_rate 超线，仍应判不过
        days = [DAY0 + timedelta(days=i) for i in range(244)]
        advice = {
            "600000": [
                (d, Action.HOLD.value if i % 2 == 0 else Action.WATCH.value)
                for i, d in enumerate(days)
            ]
        }
        stages = {"600000": [(d, Stage.S1.value) for d in days]}
        from collections import Counter

        health = _health_metrics(
            advice, stages, Counter(), 0, days,
            flip_cap=0.25, stage_cap=8, position_tracking=True,
        )
        assert health["checks"]["flip_rate"] is False
        assert health["all_passed"] is False, "真塌缩必须仍被硬判据拦住"

    def test_real_stall_is_still_caught_by_action_distribution(self) -> None:
        # 全程观望 + 零买入侧 → action_distribution 判不过（§5.4 第①条的直接实现）
        health = self._health(watch_days=300)
        assert health["checks"]["action_distribution"] is False
        assert health["all_passed"] is False

    def test_fixed_position_view_still_marks_not_applicable(self) -> None:
        health = self._health(watch_days=300, position_tracking=False)
        assert health["max_watch_days"]["applicable"] is False
        assert "max_watch_days" not in health["checks"]
