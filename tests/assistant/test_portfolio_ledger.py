# -*- coding: utf-8 -*-
"""组合账本（D-40）：现金约束、一标的一仓、T+1、止损优先、净值曲线。"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from src.assistant import backtest_replay as module
from src.assistant.backtest import RoundConfig
from src.assistant.backtest_replay import ReplayConfig, replay
from src.assistant.domain import Bar
from src.assistant.enums import Action, Stage
from src.assistant.engine.stage import StageDebounceState
from src.assistant.portfolio_ledger import LedgerHolding, LedgerOrder, PortfolioLedger

DAY = date(2026, 11, 2)


def _bar(day: date, *, open_: float, high: float, low: float, close: float) -> Bar:
    return Bar(trade_date=day, open=open_, high=high, low=low, close=close, volume=1_000_000.0)


def _flat(days: int = 6, price: float = 10.0) -> list[Bar]:
    return [
        _bar(DAY + timedelta(days=i), open_=price, high=price + 0.05, low=price - 0.05, close=price)
        for i in range(days)
    ]


def _order(
    *,
    code: str = "600000",
    trigger: float = 10.0,
    shares: int = 1000,
    order_date: date = DAY,
    valid_days: int = 2,
    stop_loss: float | None = 9.0,
    take_profit: float | None = 11.0,
) -> LedgerOrder:
    return LedgerOrder(
        code=code,
        branch_id="b1",
        order_date=order_date,
        trigger_type="price_lte",
        shares=shares,
        remaining_days=valid_days,
        trigger_price=trigger,
        stop_loss=stop_loss,
        take_profit=take_profit,
        scenario="回踩买入",
        stage=Stage.S1.value,
        action=Action.BUY.value,
    )


def _ledger(capital: float = 100_000.0, **kwargs) -> PortfolioLedger:
    return PortfolioLedger(capital=capital, round_config=RoundConfig(), **kwargs)


class TestOrders:
    def test_position_blocks_new_order(self) -> None:
        ledger = _ledger()
        ledger.holdings["600000"] = LedgerHolding(
            code="600000", shares=100, entry_date=DAY, entry_price=10.0, cost_basis=10.0, max_hold=60
        )
        placed = ledger.place(DAY, [{"code": "600000", "shares": 100, "trigger_type": "price_lte",
                                     "trigger_price": 10.0, "valid_days": 2}])
        assert placed == 0
        assert ledger.counters["orders_blocked_holding"] == 1

    def test_zero_share_order_is_skipped(self) -> None:
        ledger = _ledger()
        placed = ledger.place(DAY, [{"code": "600000", "shares": 0, "trigger_type": "price_lte",
                                     "trigger_price": 10.0}])
        assert placed == 0
        assert ledger.counters["orders_zero_shares"] == 1

    def test_new_order_replaces_old(self) -> None:
        ledger = _ledger()
        ledger.place(DAY, [{"code": "600000", "shares": 100, "trigger_type": "price_lte",
                            "trigger_price": 10.0, "valid_days": 2}])
        ledger.place(DAY, [{"code": "600000", "shares": 300, "trigger_type": "price_lte",
                            "trigger_price": 9.8, "valid_days": 2}])
        assert ledger.orders["600000"].shares == 300
        assert ledger.counters["orders_replaced"] == 1


class TestFills:
    def test_order_never_fills_on_its_own_day(self) -> None:
        ledger = _ledger()
        ledger.place(DAY, [{"code": "600000", "shares": 1000, "trigger_type": "price_lte",
                            "trigger_price": 10.5, "valid_days": 2}])
        bars = _flat(2)
        assert ledger.fill(DAY, {"600000": bars}) == 0
        assert not ledger.holdings

    def test_fill_next_day_charges_cost_and_opens_round(self) -> None:
        ledger = _ledger()
        ledger.orders["600000"] = _order()
        bars = _flat(3)
        assert ledger.fill(DAY + timedelta(days=1), {"600000": bars}) == 1
        holding = ledger.holdings["600000"]
        assert holding.shares == 1000
        assert holding.entry_price == pytest.approx(10.0)
        # 成本进摊薄成本，不从入场价里扣
        assert holding.cost_basis > holding.entry_price
        assert holding.round_index == 0
        assert ledger.rounds[0].entry_date == DAY + timedelta(days=1)
        assert not ledger.rounds[0].closed
        assert ledger.cash < 100_000.0

    def test_expired_order_does_not_fill(self) -> None:
        ledger = _ledger()
        ledger.orders["600000"] = _order(valid_days=1)
        bars = [_bar(DAY + timedelta(days=1), open_=11.5, high=11.6, low=11.4, close=11.5)]
        assert ledger.fill(DAY + timedelta(days=1), {"600000": bars}) == 0
        assert ledger.counters["orders_expired"] == 1
        assert "600000" not in ledger.orders

    def test_cash_scales_down_to_whole_lots(self) -> None:
        # 1000 股 ×10 元 = 1 万，现金只有 3,500 → 只能买 300 股
        ledger = _ledger(capital=3_500.0)
        ledger.orders["600000"] = _order(shares=1000)
        bars = _flat(3)
        assert ledger.fill(DAY + timedelta(days=1), {"600000": bars}) == 1
        assert ledger.holdings["600000"].shares == 300
        assert ledger.counters["fills_scaled_down"] == 1

    def test_cash_below_one_lot_rejects(self) -> None:
        ledger = _ledger(capital=500.0)
        ledger.orders["600000"] = _order(shares=1000)
        bars = _flat(3)
        assert ledger.fill(DAY + timedelta(days=1), {"600000": bars}) == 0
        assert ledger.counters["fills_rejected_cash"] == 1
        assert not ledger.holdings

    def test_same_day_exit_blocks_reentry(self) -> None:
        ledger = _ledger()
        ledger.holdings["600000"] = LedgerHolding(
            code="600000", shares=100, entry_date=DAY, entry_price=10.0,
            cost_basis=10.0, max_hold=60, stop_loss=9.95,
        )
        ledger.rounds.append(
            module.PlanRound(code="600000", branch_id="b0", entry_date=DAY, entry_price=10.0)
        )
        ledger.holdings["600000"].round_index = 0
        drop = [_bar(DAY + timedelta(days=1), open_=9.8, high=9.9, low=9.5, close=9.6)]
        ledger.begin_day(DAY + timedelta(days=1))
        assert ledger.settle(DAY + timedelta(days=1), {"600000": drop}) == 1
        placed = ledger.place(DAY + timedelta(days=1), [
            {"code": "600000", "shares": 100, "trigger_type": "price_lte",
             "trigger_price": 9.5, "valid_days": 2},
        ])
        assert placed == 0
        assert ledger.counters["orders_blocked_same_day_exit"] == 1


class TestExits:
    def _open(self, ledger: PortfolioLedger, **kwargs) -> LedgerHolding:
        ledger.orders["600000"] = _order(**kwargs)
        ledger.fill(DAY + timedelta(days=1), {"600000": _flat(3)})
        return ledger.holdings["600000"]

    def test_stop_loss_wins_over_take_profit(self) -> None:
        ledger = _ledger()
        self._open(ledger, stop_loss=9.0, take_profit=11.0)
        wild = [_bar(DAY + timedelta(days=2), open_=10.0, high=11.5, low=8.5, close=10.0)]
        assert ledger.settle(DAY + timedelta(days=2), {"600000": wild}) == 1
        row = ledger.rounds[0]
        assert row.closed and row.exit_reason == "stop_loss"
        assert row.exit_price == pytest.approx(9.0)

    def test_gap_down_fills_at_open(self) -> None:
        ledger = _ledger()
        self._open(ledger, stop_loss=9.0)
        gap = [_bar(DAY + timedelta(days=2), open_=8.0, high=8.2, low=7.8, close=8.0)]
        ledger.settle(DAY + timedelta(days=2), {"600000": gap})
        assert ledger.rounds[0].exit_price == pytest.approx(8.0)

    def test_take_profit_fills(self) -> None:
        ledger = _ledger()
        self._open(ledger, stop_loss=9.0, take_profit=10.5)
        up = [_bar(DAY + timedelta(days=2), open_=10.1, high=10.8, low=10.0, close=10.6)]
        ledger.settle(DAY + timedelta(days=2), {"600000": up})
        assert ledger.rounds[0].exit_reason == "take_profit"
        assert ledger.rounds[0].exit_price == pytest.approx(10.5)

    def test_max_hold_forces_close_at_close_price(self) -> None:
        ledger = _ledger()
        ledger.round_config = RoundConfig(max_hold_days=2)
        self._open(ledger, stop_loss=None, take_profit=None)
        flat = [_flat(4)[2], _flat(4)[3]]
        for bar in flat:
            ledger.settle(bar.trade_date, {"600000": [bar]})
        row = ledger.rounds[0]
        assert row.closed and row.exit_reason == "max_hold"
        assert row.days_held == 2
        assert row.exit_price == pytest.approx(flat[-1].close)

    def test_closed_round_has_full_pnl_breakdown(self) -> None:
        ledger = _ledger()
        self._open(ledger, stop_loss=9.0, take_profit=None)
        down = [_bar(DAY + timedelta(days=2), open_=9.5, high=9.6, low=8.9, close=9.0)]
        ledger.settle(DAY + timedelta(days=2), {"600000": down})
        row = ledger.rounds[0]
        assert row.gross_pnl == pytest.approx((9.0 - 10.0) * 1000)
        assert row.cost > 0
        assert row.net_pnl == pytest.approx(row.gross_pnl - row.cost)

    def test_suspended_day_does_not_advance_hold_days(self) -> None:
        ledger = _ledger()
        self._open(ledger)
        ledger.settle(DAY + timedelta(days=5), {"600000": _flat(1)})
        assert ledger.holdings["600000"].days_held == 0


class TestCorporateActions:
    def _open(self, ledger: PortfolioLedger) -> None:
        ledger.orders["600000"] = _order(shares=1000, stop_loss=None, take_profit=None)
        ledger.fill(DAY + timedelta(days=1), {"600000": _flat(3)})

    def test_cash_dividend_goes_to_cash_not_price(self) -> None:
        from src.assistant.data.dividend import DividendEvent

        ledger = _ledger(capital=100_000.0)
        ledger.dividend_events = {
            "600000": [DividendEvent(code="600000", ex_date=DAY + timedelta(days=2),
                                     cash_per_share=1.0)],
        }
        ledger._events_by_day = {
            ("600000", DAY + timedelta(days=2)): ledger.dividend_events["600000"],
        }
        self._open(ledger)
        before = ledger.cash
        flat = [_bar(DAY + timedelta(days=2), open_=10.0, high=10.1, low=9.9, close=10.0)]
        ledger.settle(DAY + timedelta(days=2), {"600000": flat})
        assert ledger.cash == pytest.approx(before + 1000 * 1.0)
        assert ledger.dividend_cash == pytest.approx(1000.0)
        assert ledger.counters["dividend_payouts"] == 1

    def test_dividend_tax_is_deducted(self) -> None:
        from src.assistant.data.dividend import DividendEvent

        ledger = _ledger(capital=100_000.0)
        ledger.dividend_tax_rate = 0.10
        event = DividendEvent(code="600000", ex_date=DAY + timedelta(days=2), cash_per_share=1.0)
        ledger._events_by_day = {("600000", DAY + timedelta(days=2)): [event]}
        self._open(ledger)
        before = ledger.cash
        flat = [_bar(DAY + timedelta(days=2), open_=10.0, high=10.1, low=9.9, close=10.0)]
        ledger.settle(DAY + timedelta(days=2), {"600000": flat})
        assert ledger.cash == pytest.approx(before + 1000 * 1.0 * 0.9)

    def test_share_bonus_increases_shares_and_keeps_cost(self) -> None:
        from src.assistant.data.dividend import DividendEvent

        ledger = _ledger(capital=100_000.0)
        event = DividendEvent(code="600000", ex_date=DAY + timedelta(days=2),
                              transfer_per_share=0.4)
        ledger._events_by_day = {("600000", DAY + timedelta(days=2)): [event]}
        self._open(ledger)
        holding = ledger.holdings["600000"]
        total_cost = holding.cost_basis * holding.shares
        flat = [_bar(DAY + timedelta(days=2), open_=10.0, high=10.1, low=9.9, close=10.0)]
        ledger.settle(DAY + timedelta(days=2), {"600000": flat})
        assert holding.shares == 1400
        assert holding.cost_basis * holding.shares == pytest.approx(total_cost, rel=1e-9)
        assert ledger.counters["share_bonus_applied"] == 1


class TestViews:
    def test_position_view_marks_todays_buy_unsellable(self) -> None:
        ledger = _ledger()
        ledger.orders["600000"] = _order()
        ledger.fill(DAY + timedelta(days=1), {"600000": _flat(3)})
        view = ledger.position_view("600000", DAY + timedelta(days=1))
        assert view.shares == 1000 and view.available_to_sell == 0
        later = ledger.position_view("600000", DAY + timedelta(days=2))
        assert later.available_to_sell == 1000

    def test_portfolio_view_tracks_cash_and_value(self) -> None:
        ledger = _ledger()
        ledger.orders["600000"] = _order()
        ledger.fill(DAY + timedelta(days=1), {"600000": _flat(3)})
        view = ledger.portfolio_view({"600000": 12.0})
        assert view.total_capital == pytest.approx(100_000.0)
        assert view.holding_market_value == pytest.approx(12_000.0)
        assert view.cash_available == pytest.approx(ledger.cash)

    def test_mark_builds_equity_curve(self) -> None:
        ledger = _ledger()
        entry = ledger.mark(DAY, {})
        assert entry["equity"] == pytest.approx(100_000.0)
        assert entry["market_value"] == 0.0
        assert ledger.curve[-1]["day"] == DAY


class TestSummary:
    def test_summary_reports_drawdown_and_counters(self) -> None:
        ledger = _ledger()
        ledger.orders["600000"] = _order(stop_loss=9.0, take_profit=None)
        ledger.fill(DAY + timedelta(days=1), {"600000": _flat(3)})
        ledger.mark(DAY + timedelta(days=1), {"600000": 10.0})
        down = [_bar(DAY + timedelta(days=2), open_=9.0, high=9.2, low=8.8, close=9.0)]
        ledger.settle(DAY + timedelta(days=2), {"600000": down})
        ledger.mark(DAY + timedelta(days=2), {"600000": 9.0})
        summary = ledger.summary()
        assert summary["basis"] == "ledger"
        assert summary["final_equity"] < 100_000.0
        assert summary["max_drawdown_pct"] < 0
        assert summary["counters"]["fills"] == 1
        assert len(summary["curve"]) == 2
        assert summary["not_modelled"]


class TestReplayIntegration:
    def _patch(self, monkeypatch) -> None:
        from types import SimpleNamespace

        from src.assistant.domain import KeyLevel

        def fake(guard_input):
            branch = SimpleNamespace(
                branch_id="b1",
                scenario="回踩买入",
                trigger_type=SimpleNamespace(value="price_lte"),
                trigger_price=10.0,
                pct_change=None,
                action=Action.BUY,
                shares=1000,
                valid_days=2,
            )
            return SimpleNamespace(
                result=SimpleNamespace(
                    code=guard_input.view.code,
                    plans=(branch,),
                    key_levels=(KeyLevel(price=9.4, kind="support", source="重要均线"),),
                    stage_result=SimpleNamespace(stage=SimpleNamespace(value=Stage.S1.value)),
                    conclusion=SimpleNamespace(trend="上升", advice=Action.BUY),
                ),
                stage_state=StageDebounceState(stage=Stage.S1, as_of=guard_input.expected_data_date),
            )

        monkeypatch.setattr(module, "run_guard_chain", fake)

    def test_ledger_mode_produces_real_equity_and_health(self, monkeypatch) -> None:
        from tests.assistant.helpers import make_bars, trending

        self._patch(monkeypatch)
        bars = make_bars(trending(200))
        days = [bar.trade_date for bar in bars][-40:]
        result = replay(
            days=days,
            bars_by_code={"600000": bars},
            config=ReplayConfig(
                min_bars=60,
                lookback_bars=120,
                progress_every=0,
                portfolio_mode="ledger",
                initial_capital=100_000.0,
            ),
        )
        assert result.stats["portfolio_mode"] == "ledger"
        ledger_stats = result.stats["ledger"]
        assert ledger_stats["capital"] == pytest.approx(100_000.0)
        assert ledger_stats["days"] == len(days)
        assert len(ledger_stats["curve"]) == len(days)
        # 账本模式下的 B21 用真实净值，不再是「最大并发 × 名义本金」
        assert result.stats["b21"]["basis"] == "ledger"
        assert result.stats["b21"]["capital"] == pytest.approx(100_000.0)
        assert result.stats["health"]["available"] is True
        # 账本把成交回写了持仓，连续观望才从「不适用」变成真指标
        assert result.stats["health"]["position_tracking"] is True
        assert result.stats["health"]["max_watch_days"]["applicable"] is True

    def test_ledger_mode_rejects_starting_holdings(self) -> None:
        with pytest.raises(ValueError, match="起点持仓"):
            ReplayConfig(portfolio_mode="ledger", holdings={"600000": 100})

    def test_ledger_mode_rejects_resume(self) -> None:
        from tests.assistant.helpers import make_bars, trending

        bars = make_bars(trending(120))
        state = module.ReplayState(last_day=bars[100].trade_date)
        with pytest.raises(ValueError, match="断点续跑"):
            replay(
                days=[bar.trade_date for bar in bars][-10:],
                bars_by_code={"600000": bars},
                config=ReplayConfig(min_bars=60, lookback_bars=120, progress_every=0,
                                    portfolio_mode="ledger"),
                state=state,
            )
