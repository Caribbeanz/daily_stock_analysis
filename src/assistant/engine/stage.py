# -*- coding: utf-8 -*-
"""阶段判定 S0–S5 + 防抖（需求 §5.14.2 / 技术方案 §4.3）。

**判定顺序是硬约束（短路）**：``S0 数据校验 → S3 下行 → S1 上升 → S4/S2（箱体 + pos20 二分）→ S5 兜底``。
下行优先是为了不把「下跌中继」误判成箱体低吸机会；S5 放最后保证「有足够数据必有一档」。

> 这里的 ``S1–S5`` 是**阶段码**；``S0`` 表示「无法判定」，与守卫序 S0（数据校验步）同名不同义。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from typing import Sequence

from src.assistant.config.overrides import ParamSet
from src.assistant.domain import DataQuality, StockView, StageResult
from src.assistant.engine.indicators import (
    average,
    detect_box,
    ma_alignment_score,
    price_position,
    relative_slope,
    sma,
)
from src.assistant.enums import Stage, StageConfidence


def _confidence_by_evidence(evidence: int) -> StageConfidence:
    if evidence >= 3:
        return StageConfidence.HIGH
    if evidence == 2:
        return StageConfidence.MEDIUM
    return StageConfidence.LOW


def detect_stage(view: StockView, params: ParamSet, quality: DataQuality) -> StageResult:
    """确定性阶段判定（不含防抖；防抖由 :func:`apply_debounce` 负责）。"""
    if not quality.sufficient:
        return StageResult(
            stage=Stage.S0,
            confidence=StageConfidence.LOW,
            reasons=(quality.reason or "数据不足",) + tuple(quality.flags),
            metrics={"bars_used": quality.bars_used, "gap_days": quality.gap_days},
        )

    ma_window = int(params.get("ma_window"))
    slope_k = int(params.get("slope_k"))
    theta = float(params.get("stage_theta"))
    eps = float(params.get("stage_epsilon"))
    box_lookback = int(params.get("box_lookback"))
    box_width_max = float(params.get("box_width_max"))
    box_touch_min = int(params.get("box_touch_min"))
    box_touch_tol = float(params.get("box_touch_tol"))

    bars = list(view.bars)
    closes = [bar.close for bar in bars]
    close = closes[-1]

    ma_series = [val for val in sma(closes, ma_window) if val is not None]
    if not ma_series:
        return StageResult(
            stage=Stage.S0,
            confidence=StageConfidence.LOW,
            reasons=(f"MA{ma_window} 无法计算",),
            metrics={"bars_used": len(bars)},
        )
    ma = ma_series[-1]
    slope = relative_slope(ma_series, slope_k)
    pos20 = price_position(bars, 20 if len(bars) >= 20 else len(bars))
    alignment = ma_alignment_score(closes, ma_window)
    box = detect_box(
        bars,
        lookback=box_lookback,
        width_max=box_width_max,
        touch_min=box_touch_min,
        touch_tol=box_touch_tol,
    )
    vol_ma20 = average([bar.volume for bar in bars[-20:]]) if len(bars) >= 20 else average([b.volume for b in bars])

    metrics = {
        "close": close,
        "ma": round(ma, 4),
        "slope": round(slope, 6),
        "pos20": round(pos20, 4),
        "alignment": alignment,
        "theta": theta,
        "epsilon": eps,
        "box": box.as_dict() if box else None,
        "volume_ma20": round(vol_ma20, 2),
    }

    above = close > ma * (1 + eps)
    below = close < ma * (1 - eps)
    flat_slope = abs(slope) <= theta
    up_slope = slope > theta
    down_slope = slope < -theta

    # ---- S3 下行优先（避免把下跌中继当箱体低吸）--------------------------
    if below and down_slope:
        below_days = _consecutive_below_ma(closes, ma_series, eps)
        evidence = 2 + (1 if alignment <= 1 else 0) + (1 if below_days >= 2 else 0)
        reasons = [
            f"收盘 {close:.2f} 低于 MA{ma_window}×(1-ε)={ma * (1 - eps):.2f}",
            f"MA{ma_window} 斜率 {slope:+.4f} < -θ({-theta:.4f})",
        ]
        if alignment <= 1:
            reasons.append("均线空头排列")
        if below_days >= 2:
            reasons.append(f"连续 {below_days} 日收于 MA{ma_window} 下方")
        return StageResult(
            stage=Stage.S3,
            confidence=_confidence_by_evidence(evidence),
            reasons=tuple(reasons),
            metrics=metrics,
        )

    # ---- S1 上升趋势 -----------------------------------------------------
    if above and up_slope:
        # 冲突处理（需求 §5.14.2）：长期筑底后刚站上 MA20 → 归 S4 并标「右侧确认未完成」
        if box is not None and box.valid and pos20 < 0.5 and close <= box.high:
            return StageResult(
                stage=Stage.S4,
                confidence=StageConfidence.LOW,
                reasons=(
                    f"站上 MA{ma_window} 但未突破箱体上沿 {box.high:.2f}",
                    "右侧确认未完成（放量 + 突破上沿才算确认）",
                ),
                metrics=metrics,
            )
        evidence = 2 + (1 if alignment >= 2 else 0) + (1 if pos20 >= 0.5 else 0)
        if alignment < 2:
            # 价在 MA20 上方但均线缠绕 → 按 S5 处理并标「上升未确认」
            return StageResult(
                stage=Stage.S5,
                confidence=StageConfidence.LOW,
                reasons=(
                    f"收盘站上 MA{ma_window} 但均线排列仅 {alignment}/3 项成立",
                    "上升未确认（均线缠绕）",
                ),
                metrics=metrics,
            )
        reasons = [
            f"收盘 {close:.2f} 高于 MA{ma_window}×(1+ε)={ma * (1 + eps):.2f}",
            f"MA{ma_window} 斜率 {slope:+.4f} > θ({theta:.4f})",
            f"均线多头排列 {alignment}/3 项成立",
        ]
        return StageResult(
            stage=Stage.S1,
            confidence=_confidence_by_evidence(evidence),
            reasons=tuple(reasons),
            metrics=metrics,
        )

    # ---- S2 / S4：走平 + 箱体成立，按 pos20 二分 -------------------------
    if flat_slope and box is not None and box.valid:
        stage = Stage.S2 if pos20 >= 0.5 else Stage.S4
        evidence = 2 + (1 if box.up_touches >= 3 and box.down_touches >= 3 else 0)
        pos_label = "高位" if pos20 >= 0.5 else "低位"
        reasons = [
            f"MA{ma_window} 斜率 {slope:+.4f} 在 ±θ({theta:.4f}) 内",
            f"箱体成立：宽度 {box.width:.2%} ≤ {box_width_max:.0%}，上沿触碰 {box.up_touches} 次 / 下沿 {box.down_touches} 次",
            f"pos20={pos20:.2f} → {pos_label}（上沿 {box.high:.2f} / 下沿 {box.low:.2f}）",
        ]
        return StageResult(
            stage=stage,
            confidence=_confidence_by_evidence(evidence),
            reasons=tuple(reasons),
            metrics=metrics,
        )

    # ---- S5 兜底 --------------------------------------------------------
    reasons: list[str] = []
    if not flat_slope:
        reasons.append(f"MA{ma_window} 斜率 {slope:+.4f} 超出 ±θ，但方向与价格位置不一致")
    if box is None:
        reasons.append("箱体样本不足，无法定义上下沿")
    elif not box.valid:
        if box.width > box_width_max:
            reasons.append(f"箱体宽度 {box.width:.2%} > 上限 {box_width_max:.0%}，箱体不成立")
        else:
            reasons.append(
                f"上下沿触碰不足（上 {box.up_touches} 次 / 下 {box.down_touches} 次 < {box_touch_min}）"
            )
    if flat_slope and box is not None and not box.valid:
        reasons.append("窄幅无序或方向选择前收敛，策略为不动")
    return StageResult(
        stage=Stage.S5,
        # 需求 §5.14.2：S5 置信度最高只能到「中」（「没有结构」本身是弱结论）
        confidence=StageConfidence.MEDIUM if len(reasons) <= 1 else StageConfidence.LOW,
        reasons=tuple(reasons) or ("有足够数据但不满足 S1–S4 任一",),
        metrics=metrics,
    )


def _consecutive_below_ma(closes: Sequence[float], ma_series: Sequence[float], eps: float) -> int:
    """连续收于 MA 下方的天数（对齐到序列尾部）。"""
    count = 0
    for close, ma in zip(reversed(closes), reversed(ma_series)):
        if close < ma * (1 - eps):
            count += 1
        else:
            break
    return count


# ---------------------------------------------------------------------------
# 防抖（需求 §5.14.2：连续 N 日满足新阶段条件才切换）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class StageDebounceState:
    """跨日阶段状态（落在调度层内存或快照读回，不进 L1）。

    ``dwell_days`` 是当前阶段**已连续确认的交易日数**，只服务最小驻留期闸门；
    老检查点没有这个字段时按 0 起始，最多让第一段驻留短一点，不影响正确性。
    """

    stage: Stage | None = None
    pending_stage: Stage | None = None
    pending_days: int = 0
    as_of: date | None = None
    dwell_days: int = 0


def apply_debounce(
    raw: StageResult,
    state: StageDebounceState,
    *,
    days: int,
    trade_date: date,
    s5_days: int | None = None,
    min_dwell: int = 1,
    pullback_eps: float = 0.0,
) -> tuple[StageResult, StageDebounceState]:
    """把「原始判定」收敛为「确认阶段」。

    例外（立即生效，不需凑满天数）：
    - **首次判定**（无历史）→ 直接确认；
    - **S0**（数据不足）→ 立即生效（fail-safe，不能拿旧阶段顶替数据缺口）；
    - **从 S0 恢复**→ 立即生效（数据已修复，无需再等）。

    两个额外的收敛闸门（都只让切换**更难**发生，不放宽）：

    - ``s5_days``：**进入 S5（无结构）**要连续更多日。S5 的定义是「不满足 S1–S4 任一」，
      是「没有正面证据」的结论，比「有正面证据」更容易被一天的噪音满足——所以退出趋势
      比进入趋势更容易发生，实测阶段切换中位 19 次/年里绝大部分是 S1↔S5、S3↔S5 来回。
      反向（S5→S1/S3）仍用 ``days``，不让「从无结构转出」变迟钝。
    - ``min_dwell``：**最小驻留期**——刚切过去的阶段至少待满这么多交易日才允许再切。
      ``pending_days`` 在驻留期内照常累积，所以驻留期一满、条件仍成立就立刻切，滞后等于
      驻留期本身而不是驻留期 + 确认天数。S0 不受此限（数据问题必须立刻反映）。
    - ``pullback_eps``：**上升趋势中的回调不算无结构**。``detect_stage`` 的短路顺序里
      「跌破 MA 但斜率仍向上」不满足 S1（要 above）也不满足 S3（要 down_slope），会落进
      S5 兜底——实测这是 S1→S5 的最大来源（占 S1 掉 S5 的 2/3）。可「价格回踩 MA、中期
      斜率没坏、均线仍多头」是上涨中的回调，既不是无结构，更不该禁止买入（S5 禁买）。
      给 ``pullback_eps > 0`` 时，这种形态维持原阶段；回调超过该幅度、或斜率转负、
      或均线转空，就照常走 S5 的确认流程。
    """
    if days < 1:
        raise ValueError(f"防抖天数必须 ≥1：{days}")
    if s5_days is not None and s5_days < 1:
        raise ValueError(f"S5 确认天数必须 ≥1：{s5_days}")
    if min_dwell < 1:
        raise ValueError(f"最小驻留期必须 ≥1：{min_dwell}")

    def _state(stage: Stage, dwell: int, pending: Stage | None = None, pending_n: int = 0):
        return StageDebounceState(
            stage=stage, pending_stage=pending, pending_days=pending_n,
            as_of=trade_date, dwell_days=dwell,
        )

    previous = state.stage
    if previous is None:
        return (
            _finalize(raw, previous, raw.stage, switched=False),
            _state(raw.stage, 1),
        )

    if raw.stage is Stage.S0 or previous is Stage.S0:
        switched = raw.stage is not previous
        return (
            _finalize(raw, previous, raw.stage, switched=switched),
            _state(raw.stage, 1 if switched else state.dwell_days + 1),
        )

    if raw.stage is previous:
        return (
            _finalize(raw, previous, previous, switched=False),
            _state(previous, state.dwell_days + 1),
        )

    # 上升趋势中的回调：跌破 MA 但斜率没坏、均线仍多头 → 维持 S1，不落「无结构」
    if (
        pullback_eps > 0
        and previous is Stage.S1
        and raw.stage is Stage.S5
        and _uptrend_pullback(raw, pullback_eps)
    ):
        held = _finalize(raw, previous, previous, switched=False)
        held = replace(
            held,
            reasons=held.reasons + (f"回调未破趋势（回踩容忍 {pullback_eps:.1%}），维持上升趋势",),
        )
        return held, _state(previous, state.dwell_days + 1)

    required = s5_days if (raw.stage is Stage.S5 and s5_days) else days
    pending_stage = state.pending_stage
    pending_days = state.pending_days + 1 if pending_stage is raw.stage else 1

    # 驻留期未满：不切，但 pending 继续累积（满了以后条件仍成立就能立刻切）
    if state.dwell_days + 1 < min_dwell:
        return (
            _finalize(raw, previous, previous, switched=False,
                      pending_stage=raw.stage, pending_days=pending_days),
            _state(previous, state.dwell_days + 1, raw.stage, pending_days),
        )

    if pending_days >= required:
        return (
            _finalize(raw, previous, raw.stage, switched=True),
            _state(raw.stage, 1),
        )

    return (
        _finalize(raw, previous, previous, switched=False, pending_stage=raw.stage, pending_days=pending_days),
        _state(previous, state.dwell_days + 1, raw.stage, pending_days),
    )


def _uptrend_pullback(raw: StageResult, tolerance: float) -> bool:
    """「跌破 MA 但趋势没坏」——回踩而不是破位。

    三条同时成立才算回调：① 中期斜率仍为正（MA20 还在抬）；② 均线多头排列至少 2 项；
    ③ 跌幅未超过 ``tolerance``。任一不满足就按真的走弱处理，照常走 S5 的确认流程。
    指标缺失一律返回 ``False``（宁可让阶段照旧切走，也不用缺数据把趋势冻住）。
    """
    metrics = raw.metrics
    close = metrics.get("close")
    ma = metrics.get("ma")
    slope = metrics.get("slope")
    alignment = metrics.get("alignment")
    if not all(isinstance(v, (int, float)) for v in (close, ma, slope, alignment)):
        return False
    if slope <= 0 or alignment < 2 or ma <= 0:
        return False
    return close > ma * (1 - tolerance)


def _finalize(
    raw: StageResult,
    previous: Stage | None,
    confirmed: Stage,
    *,
    switched: bool,
    pending_stage: Stage | None = None,
    pending_days: int = 0,
) -> StageResult:
    """把「确认阶段」写回结果；保留原始判定的指标与理由用于展示。"""
    reasons = list(raw.reasons)
    if switched and previous is not None:
        reasons.insert(0, f"阶段切换 {previous.value}→{confirmed.value}")
    elif pending_stage is not None:
        reasons.append(f"待确认切换 {confirmed.value}→{pending_stage.value}（{pending_days} 日）")
    return StageResult(
        stage=confirmed,
        confidence=raw.confidence if confirmed is raw.stage else _downgrade(raw.confidence),
        reasons=tuple(reasons),
        metrics=raw.metrics,
        previous_stage=previous,
        switched=switched,
        pending_stage=pending_stage,
        pending_days=pending_days,
    )


def _downgrade(confidence: StageConfidence) -> StageConfidence:
    """未确认的新阶段沿用旧阶段时，置信度降一档（不能拿旧阶段冒充高置信）。"""
    if confidence is StageConfidence.HIGH:
        return StageConfidence.MEDIUM
    return StageConfidence.LOW
