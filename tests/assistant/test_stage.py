# -*- coding: utf-8 -*-
"""阶段判定与防抖测试（需求 §5.14.2）。"""

from __future__ import annotations

from datetime import date

import pytest

from src.assistant.domain import DataQuality, StageResult
from src.assistant.engine.stage import StageDebounceState, apply_debounce, detect_stage
from src.assistant.enums import Stage, StageConfidence
from tests.assistant.helpers import boxed, make_view, std_params, trending, wide_oscillation


def _quality(n: int, sufficient: bool = True, gap: int = 0) -> DataQuality:
    return DataQuality(sufficient=sufficient, bars_used=n, gap_days=gap)


def test_uptrend_is_s1() -> None:
    view = make_view(trending(n=150, drift=0.005))
    result = detect_stage(view, std_params(), _quality(150))
    assert result.stage is Stage.S1
    assert result.confidence is StageConfidence.HIGH
    assert "斜率" in result.rationale()


def test_downtrend_is_s3() -> None:
    view = make_view(trending(n=150, drift=-0.005))
    result = detect_stage(view, std_params(), _quality(150))
    assert result.stage is Stage.S3
    assert any("低于" in r for r in result.reasons)


def test_box_at_high_is_s2() -> None:
    view = make_view(boxed(n=150, last_at="high"))
    result = detect_stage(view, std_params(), _quality(150))
    assert result.stage is Stage.S2
    assert result.metrics["pos20"] >= 0.5
    assert result.metrics["box"]["valid"] is True


def test_box_at_low_is_s4() -> None:
    view = make_view(boxed(n=150, last_at="low"))
    result = detect_stage(view, std_params(), _quality(150))
    assert result.stage is Stage.S4
    assert result.metrics["pos20"] < 0.5


def test_wide_range_is_s5_and_confidence_capped() -> None:
    """箱体不成立且有足够数据 → S5（不是假震荡），置信度最高只能「中」。"""
    view = make_view(wide_oscillation())
    result = detect_stage(view, std_params(), _quality(len(view.bars)))
    assert result.stage is Stage.S5
    assert result.confidence in (StageConfidence.MEDIUM, StageConfidence.LOW)


def test_insufficient_bars_is_s0() -> None:
    view = make_view(trending(n=150))
    result = detect_stage(view, std_params(), _quality(150, sufficient=False, gap=5))
    assert result.stage is Stage.S0
    assert result.blocked is True


def test_s0_reason_not_silent() -> None:
    """S0 必须显式说明原因，禁止默认成 S2/S5（需求 §5.14.2）。"""
    view = make_view(trending(n=30))
    result = detect_stage(view, std_params(), DataQuality(sufficient=False, bars_used=30, gap_days=6, reason="数据缺口 6 日 > 3 日"))
    assert result.stage is Stage.S0
    assert "缺口" in result.reasons[0]


def test_debounce_requires_consecutive_days() -> None:
    """连续 2 日满足新阶段条件才切换（标准档）。"""
    raw_s3 = detect_stage(make_view(trending(n=150, drift=-0.005)), std_params(), _quality(150))
    state = StageDebounceState(stage=Stage.S1)

    stage1, state1 = apply_debounce(raw_s3, state, days=2, trade_date=date(2026, 11, 20))
    assert stage1.stage is Stage.S1, "第 1 日不得切换"
    assert state1.pending_stage is Stage.S3
    assert state1.pending_days == 1

    stage2, state2 = apply_debounce(raw_s3, state1, days=2, trade_date=date(2026, 11, 21))
    assert stage2.stage is Stage.S3, "第 2 日才切换"
    assert stage2.switched is True
    assert "阶段切换 S1→S3" in stage2.reasons[0]


def test_debounce_resets_when_condition_breaks() -> None:
    raw_s3 = detect_stage(make_view(trending(n=150, drift=-0.005)), std_params(), _quality(150))
    raw_s1 = detect_stage(make_view(trending(n=150, drift=0.005)), std_params(), _quality(150))
    state = StageDebounceState(stage=Stage.S1)
    _, s1 = apply_debounce(raw_s3, state, days=2, trade_date=date(2026, 11, 20))
    stage2, s2 = apply_debounce(raw_s1, s1, days=2, trade_date=date(2026, 11, 21))
    assert stage2.stage is Stage.S1
    assert s2.pending_days == 0


def test_s0_takes_effect_immediately() -> None:
    """数据不足立即降 S0（fail-safe），不能拿旧阶段顶替。"""
    raw_s0 = detect_stage(make_view(trending(n=30)), std_params(), _quality(30, sufficient=False, gap=8))
    stage, state = apply_debounce(raw_s0, StageDebounceState(stage=Stage.S1), days=2, trade_date=date(2026, 11, 20))
    assert stage.stage is Stage.S0
    assert state.stage is Stage.S0


def test_recovery_from_s0_immediate() -> None:
    raw_s1 = detect_stage(make_view(trending(n=150, drift=0.005)), std_params(), _quality(150))
    stage, _ = apply_debounce(raw_s1, StageDebounceState(stage=Stage.S0), days=3, trade_date=date(2026, 11, 20))
    assert stage.stage is Stage.S1


def test_confidence_downgraded_while_pending() -> None:
    """未确认的新阶段沿用旧阶段时，置信度不能保持上一档的高置信。"""
    raw_s3 = detect_stage(make_view(trending(n=150, drift=-0.005)), std_params(), _quality(150))
    stage, _ = apply_debounce(raw_s3, StageDebounceState(stage=Stage.S1), days=3, trade_date=date(2026, 11, 20))
    assert stage.stage is Stage.S1
    assert stage.confidence is not StageConfidence.HIGH


def test_invalid_debounce_days_rejected() -> None:
    raw = detect_stage(make_view(trending(n=150)), std_params(), _quality(150))
    with pytest.raises(ValueError):
        apply_debounce(raw, StageDebounceState(), days=0, trade_date=date(2026, 11, 20))


# ---------------------------------------------------------------------------
# D-42：防抖的三道闸门（S5 加长确认 / 上升趋势回调维持 / 最小驻留期）
# ---------------------------------------------------------------------------
def _raw(stage: Stage, **metrics) -> StageResult:
    return StageResult(
        stage=stage,
        confidence=StageConfidence.MEDIUM,
        reasons=(),
        metrics=metrics,
    )


def test_s5_needs_more_days_than_normal_switch() -> None:
    """进入 S5（无结构）要凑满 s5_days，而不是普通 days。"""
    s5 = _raw(Stage.S5)
    state = StageDebounceState(stage=Stage.S1, dwell_days=1)
    for i in range(2):
        result, state = apply_debounce(
            s5, state, days=2, trade_date=date(2026, 11, 20 + i), s5_days=3, min_dwell=1
        )
        assert result.stage is Stage.S1, f"第 {i + 1} 日不该切"
    result, _ = apply_debounce(s5, state, days=2, trade_date=date(2026, 11, 23), s5_days=3, min_dwell=1)
    assert result.stage is Stage.S5


def test_s5_days_does_not_slow_leaving_s5() -> None:
    """从 S5 转出仍用普通 days——不能因为「无结构要久确认」让转正也变慢。"""
    raw_s1 = _raw(Stage.S1)
    state = StageDebounceState(stage=Stage.S5, dwell_days=1)
    _, state = apply_debounce(raw_s1, state, days=2, trade_date=date(2026, 11, 20), s5_days=5, min_dwell=1)
    result, _ = apply_debounce(raw_s1, state, days=2, trade_date=date(2026, 11, 21), s5_days=5, min_dwell=1)
    assert result.stage is Stage.S1, "S5→S1 只该等 2 日"


def test_min_dwell_blocks_immediate_reswitch() -> None:
    """刚切过去不到 min_dwell 日，条件再成立也不许切。"""
    raw_s3 = _raw(Stage.S3)
    state = StageDebounceState(stage=Stage.S1, dwell_days=1)
    _, state = apply_debounce(raw_s3, state, days=2, trade_date=date(2026, 11, 20), min_dwell=5)
    assert state.stage is Stage.S1, "第 2 日切换，dwell=1 → 被驻留期挡住"
    assert state.pending_days == 1, "驻留期内待确认计数照常累积"
    # 待确认已满足 days=2，驻留期一过就能立刻切
    for i in range(4):
        _, state = apply_debounce(raw_s3, state, days=2, trade_date=date(2026, 11, 21 + i), min_dwell=5)
        if state.stage is Stage.S3:
            break
    assert state.stage is Stage.S3


def test_dwell_days_grow_while_stage_holds() -> None:
    raw_s1 = _raw(Stage.S1)
    state = StageDebounceState(stage=Stage.S1, dwell_days=3)
    _, state = apply_debounce(raw_s1, state, days=2, trade_date=date(2026, 11, 20))
    assert state.dwell_days == 4


def test_pullback_keeps_s1_when_trend_intact() -> None:
    """跌破 MA 但斜率仍向上、均线仍多头 → 仍是上升趋势，不落「无结构」。"""
    raw_s5 = _raw(Stage.S5, close=9.8, ma=10.0, slope=0.02, alignment=3)
    state = StageDebounceState(stage=Stage.S1, dwell_days=1)
    for i in range(4):
        result, state = apply_debounce(
            raw_s5, state, days=2, trade_date=date(2026, 11, 20 + i),
            s5_days=3, min_dwell=1, pullback_eps=0.03,
        )
        assert result.stage is Stage.S1
    assert any("回调未破趋势" in reason for reason in result.reasons)


def test_pullback_not_applied_when_slope_turns_negative() -> None:
    raw_s5 = _raw(Stage.S5, close=9.8, ma=10.0, slope=-0.001, alignment=3)
    state = StageDebounceState(stage=Stage.S1, dwell_days=1)
    for i in range(3):
        result, state = apply_debounce(
            raw_s5, state, days=2, trade_date=date(2026, 11, 20 + i),
            s5_days=3, min_dwell=1, pullback_eps=0.03,
        )
    assert result.stage is Stage.S5


def test_pullback_not_applied_when_drop_exceeds_tolerance() -> None:
    raw_s5 = _raw(Stage.S5, close=9.0, ma=10.0, slope=0.02, alignment=3)
    state = StageDebounceState(stage=Stage.S1, dwell_days=1)
    for i in range(3):
        result, state = apply_debounce(
            raw_s5, state, days=2, trade_date=date(2026, 11, 20 + i),
            s5_days=3, min_dwell=1, pullback_eps=0.03,
        )
    assert result.stage is Stage.S5


def test_pullback_ignored_without_metrics() -> None:
    """缺指标时不猜，照常走 S5 确认（不能让缺数据把趋势冻住）。"""
    raw_s5 = _raw(Stage.S5)
    state = StageDebounceState(stage=Stage.S1, dwell_days=1)
    for i in range(3):
        result, state = apply_debounce(
            raw_s5, state, days=2, trade_date=date(2026, 11, 20 + i),
            s5_days=3, min_dwell=1, pullback_eps=0.03,
        )
    assert result.stage is Stage.S5


@pytest.mark.parametrize("kwargs", [{"s5_days": 0}, {"min_dwell": 0}])
def test_invalid_debounce_params_rejected(kwargs) -> None:
    raw = _raw(Stage.S5)
    with pytest.raises(ValueError):
        apply_debounce(raw, StageDebounceState(), days=2, trade_date=date(2026, 11, 20), **kwargs)
