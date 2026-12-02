# -*- coding: utf-8 -*-
"""R29 / D-47 逐项定稿的防漂移断言（逐项依据见 deliverables/param-finalization-20261202/）。

这里钉的是**裁决状态与数值基线**，不是过程：

- 24 项里 19 项定稿、5 项保持初值；数值零改动（``param_hash`` 与 10×5 批量纸面回看记录一致）。
- 一旦有人悄悄翻标记或改数值，用例就会红，提醒同步更新 D-47、需求 §10.2.2、CHANGELOG
  与 ``calc_version``，避免「参数变了但结论没跟着变」。
"""

from __future__ import annotations

from src.assistant.config.overrides import ParamSet
from src.assistant.config.presets import PARAM_SPECS, get_spec, validate_all
from src.assistant.enums import Preset

#: R29 定稿（强 8 / 中 8 / 弱 3）——数值锁定，但「定稿」不等于证明最优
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

#: R29 保持初值——D-6 / D-28 判定「触发太少，调它们等于拿噪声当证据」
PENDING_KEYS: frozenset[str] = frozenset(
    {
        "risk_severe_drop_pct",
        "risk_pctile_low",
        "risk_pctile_high",
        "stop_l1_ratio",
        "stop_l2_pct",
    }
)


def test_r29_covers_exactly_the_24_provisional_specs() -> None:
    assert len(FINALIZED_KEYS) == 19
    assert len(PENDING_KEYS) == 5
    assert FINALIZED_KEYS.isdisjoint(PENDING_KEYS)
    assert (FINALIZED_KEYS | PENDING_KEYS) <= set(PARAM_SPECS)


def test_finalized_and_pending_states_match_r29() -> None:
    for key in FINALIZED_KEYS:
        assert get_spec(key).provisional is False, f"{key} 应在 R29 定稿"
    for key in PENDING_KEYS:
        assert get_spec(key).provisional is True, f"{key} 证据不足，不该翻成已定稿"


def test_only_five_specs_remain_provisional() -> None:
    pending = {key for key, spec in PARAM_SPECS.items() if spec.provisional}
    assert pending == PENDING_KEYS
    assert len(PARAM_SPECS) == 50
    assert sum(1 for spec in PARAM_SPECS.values() if not spec.provisional) == 45


def test_pending_specs_document_why_they_are_not_finalized() -> None:
    """保留项必须写明原因，防止有人只翻标记不留依据。"""
    for key in PENDING_KEYS:
        assert "R29 保持 provisional" in get_spec(key).description
    for key in FINALIZED_KEYS:
        assert "R29 保持 provisional" not in get_spec(key).description


def test_values_unchanged_so_param_hash_is_stable() -> None:
    """翻 ``provisional`` 只改元数据；数值零改动的实证是三档指纹与 2026-12-02 基线一致。

    70b866b7de 与 ``deliverables/paper-review-batch-20261202/批量纸面回看实测.md``
    记录的标准档参数哈希一致；一旦数值被改，这里会红，须同步更新 D-47 与全部基线结论。
    """
    assert ParamSet.build(Preset.STANDARD).param_hash.startswith("70b866b7de")
    assert ParamSet.build(Preset.LOOSE).param_hash.startswith("52bb1d7320")
    assert ParamSet.build(Preset.STRICT).param_hash.startswith("e677fa6b6b")
    validate_all()  # 注册表 / 档位关系 / 权重结构仍自洽
