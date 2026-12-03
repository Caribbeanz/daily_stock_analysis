# -*- coding: utf-8 -*-
"""R29 / D-47 逐项定稿的防漂移断言（逐项依据见 deliverables/param-finalization-20261202/）。

这里钉的是**裁决状态与数值基线**，不是过程：

- 24 项里 19 项有依据定稿、5 项**证据不足但按用户 2026-12-03 决定锁定**；24 项现均为
  ``provisional=False``，50 项注册表里不再有 ``provisional=True``。
- 「锁定」不等于「验证通过」：5 项的 description 必须写明「用户接受该风险后锁定」与
  「不等于已验证」，防止后来者把「不再标初值」误读成「已回看」。
- 数值零改动，三档 ``param_hash`` 与 2026-12-02 基线一致；一旦有人改数值，这里会红，
  提醒同步更新 D-47、需求 §10.2.2、CHANGELOG 与 ``calc_version``。
"""

from __future__ import annotations

from src.assistant.config.overrides import ParamSet
from src.assistant.config.presets import PARAM_SPECS, get_spec, validate_all
from src.assistant.enums import Preset

#: R29 有依据定稿（强 8 / 中 8 / 弱 3）——数值锁定，但「定稿」不等于证明最优
FINALIZED_KEYS: frozenset[str] = frozenset(
    {
        # 阶段判定 7
        "stage_theta",
        "stage_epsilon",
        "box_touch_min",
        "box_touch_tol",
        "stage_s5_confirm_days",
        "stage_min_dwell_days",
        "stage_pullback_eps",
        # 动作门槛 4
        "advice_margin",
        "probe_ratio",
        "volume_confirm_multiple",
        "probe_shrink_ratio",
        # 维度权重 6
        "w_market",
        "sector_adj_up",
        "sector_adj_down",
        "w_fundamental",
        "w_dividend",
        "w_valuation",
        # 风险 1
        "risk_warn_consec_days",
        # 条件计划 1
        "plan_buffer_pct",
    }
)

#: 2026-12-03 用户复核后锁定：D-6 / D-28 判其触发太少、本无回看证据，用户接受风险
LOCKED_BY_DECISION_KEYS: frozenset[str] = frozenset(
    {
        "risk_severe_drop_pct",
        "risk_pctile_low",
        "risk_pctile_high",
        "stop_l1_ratio",
        "stop_l2_pct",
    }
)

ALL_R29_KEYS = FINALIZED_KEYS | LOCKED_BY_DECISION_KEYS


def test_r29_covers_exactly_the_24_provisional_specs() -> None:
    assert len(FINALIZED_KEYS) == 19
    assert len(LOCKED_BY_DECISION_KEYS) == 5
    assert FINALIZED_KEYS.isdisjoint(LOCKED_BY_DECISION_KEYS)
    assert ALL_R29_KEYS <= set(PARAM_SPECS)


def test_all_24_specs_are_no_longer_provisional() -> None:
    for key in FINALIZED_KEYS:
        assert get_spec(key).provisional is False, f"{key} 应在 R29 定稿"
    for key in LOCKED_BY_DECISION_KEYS:
        assert get_spec(key).provisional is False, f"{key} 已按用户决定锁定，应不再挂初值"


def test_no_spec_remains_provisional() -> None:
    pending = [key for key, spec in PARAM_SPECS.items() if spec.provisional]
    assert pending == [], f"仍有 {len(pending)} 项标初值：{pending}"
    assert len(PARAM_SPECS) == 50


def test_locked_specs_say_locked_not_validated() -> None:
    """锁定项必须写明「用户决定」与「不等于已验证」，防止被误读成已回看。"""
    for key in LOCKED_BY_DECISION_KEYS:
        desc = get_spec(key).description
        assert "用户决定" in desc, f"{key} 未写明这是用户决定"
        assert "不等于已验证" in desc, f"{key} 未声明锁定不等于验证"
    for key in FINALIZED_KEYS:
        assert "不等于已验证" not in get_spec(key).description


def test_values_unchanged_so_param_hash_is_stable() -> None:
    """锁定只改元数据；数值零改动的实证是三档指纹与 2026-12-02 基线一致。

    70b866b7de 与 ``deliverables/paper-review-batch-20261202/批量纸面回看实测.md``
    记录的标准档参数哈希一致；一旦数值被改，这里会红，须同步更新 D-47 与全部基线结论。
    """
    assert ParamSet.build(Preset.STANDARD).param_hash.startswith("70b866b7de")
    assert ParamSet.build(Preset.LOOSE).param_hash.startswith("52bb1d7320")
    assert ParamSet.build(Preset.STRICT).param_hash.startswith("e677fa6b6b")
    validate_all()  # 注册表 / 档位关系 / 权重结构仍自洽
