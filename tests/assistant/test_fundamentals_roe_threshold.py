# -*- coding: utf-8 -*-
"""ROE 连续下滑降幅门槛（2026-12-01 裁决）：挡住银行长期缓降误报，真暴跌照计。"""

from __future__ import annotations

from datetime import date

from src.assistant.data.fundamentals import fundamental_view_from_reports, parse_report_rows

# A 股标准报告期（从新到旧）；_prev_period 只认这些日期，断档即停
_PERIODS = [
    "2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31", "2025-09-30",
    "2025-06-30", "2025-03-31", "2024-12-31",
]
_NOTICE = {
    "2026-09-30": "2026-10-31", "2026-06-30": "2026-08-31",
    "2026-03-31": "2026-04-30", "2025-12-31": "2026-04-30",
    "2025-09-30": "2025-10-31", "2025-06-30": "2025-08-31",
    "2025-03-31": "2025-04-30", "2024-12-31": "2025-04-30",
}


def _row(report_date: str, *, roe_yoy: float, revenue_yoy: float = 5.0,
         profit_yoy: float = 5.0) -> dict:
    return {
        "REPORT_DATE": report_date,
        "NOTICE_DATE": _NOTICE[report_date],
        "REPORT_DATE_NAME": report_date[:4] + "年" + report_date[5:7] + "月",
        "ROEJQTZ": roe_yoy,
        "TOTALOPERATEREVETZ": revenue_yoy,
        "PARENTNETPROFITTZ": profit_yoy,
        "PARENTNETPROFIT": 1e8,
    }


def _view(roe_yoys, *, revenue_yoys=None, profit_yoys=None):
    rows = [
        _row(
            period,
            roe_yoy=yoy,
            revenue_yoy=(revenue_yoys or [5.0] * len(roe_yoys))[i],
            profit_yoy=(profit_yoys or [5.0] * len(roe_yoys))[i],
        )
        for i, (period, yoy) in enumerate(zip(_PERIODS, roe_yoys))
    ]
    reports = parse_report_rows("600000", rows)
    return fundamental_view_from_reports(reports, date(2026, 11, 1))


def test_bank_slow_decline_is_not_progressive_deterioration() -> None:
    """601009 实测形态：连续 15 期同比 −3.7%~−7.1%，但 ROE 绝对水平仍 10%+。"""
    view = _view([-3.7, -5.4, -6.1, -7.1])
    assert view.roe_declining_periods == 0


def test_threshold_boundary_is_twenty_percent() -> None:
    """p25 = −19.11% 取整到 −20%；−19.9 不计、−20.0 计。"""
    assert _view([-19.9, -19.5]).roe_declining_periods == 0
    assert _view([-20.0, -20.5]).roe_declining_periods == 2


def test_sharp_decline_still_counts() -> None:
    assert _view([-35.0, -42.0, -58.0]).roe_declining_periods == 3


def test_revenue_and_profit_keep_the_original_rule() -> None:
    """营收/利润没有加门槛：同比为负即计一期，哪怕只跌 1%。"""
    view = _view([5.0, 5.0], revenue_yoys=[-1.0, -1.5], profit_yoys=[-2.0, -2.5])
    assert view.revenue_declining_periods == 2
    assert view.profit_declining_periods == 2
    assert view.roe_declining_periods == 0


def test_positive_roe_yoy_breaks_the_streak() -> None:
    """门槛只改「多负才算」，不改「转正即断」。"""
    assert _view([-30.0, 5.0, -30.0]).roe_declining_periods == 1
