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
from src.assistant.portfolio_ledger import (
    LedgerHolding,
    LedgerOrder,
    PendingSell,
    PortfolioLedger,
)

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


class TestSellWriteback:
    """D-41 遗留缺口：守卫链的减仓/清仓建议回写成交（次日开盘）。"""

    def _hold(self, ledger: PortfolioLedger, shares: int = 1000, entry: date = DAY) -> LedgerHolding:
        ledger.holdings["600000"] = LedgerHolding(
            code="600000", shares=shares, entry_date=entry, entry_price=10.0,
            cost_basis=10.0, max_hold=60,
        )
        ledger.rounds.append(
            module.PlanRound(code="600000", branch_id="b0", entry_date=entry, entry_price=10.0)
        )
        ledger.holdings["600000"].round_index = 0
        return ledger.holdings["600000"]

    def test_clear_executes_at_next_open(self) -> None:
        ledger = _ledger()
        self._hold(ledger)
        assert ledger.queue_sell(DAY, "600000", "advice_clear") is True
        nxt = DAY + timedelta(days=1)
        bars = [_bar(nxt, open_=10.8, high=11.0, low=10.6, close=10.9)]
        assert ledger.execute_sells(nxt, {"600000": bars}) == 1
        row = ledger.rounds[0]
        assert row.closed and row.exit_reason == "advice_clear"
        # 卖在次日开盘，不是当日收盘
        assert row.exit_price == pytest.approx(10.8)
        assert "600000" not in ledger.holdings
        assert ledger.cash > 100_000.0

    def test_advice_never_fills_on_its_own_day(self) -> None:
        ledger = _ledger()
        self._hold(ledger)
        ledger.queue_sell(DAY, "600000", "advice_clear")
        bars = _flat(3)
        assert ledger.execute_sells(DAY, {"600000": bars}) == 0
        assert ledger.holdings["600000"].shares == 1000

    def test_trim_sells_half_rounded_to_lot(self) -> None:
        ledger = _ledger()
        self._hold(ledger, shares=1000)
        ledger.queue_sell(DAY, "600000", "advice_trim")
        nxt = DAY + timedelta(days=1)
        assert ledger.execute_sells(nxt, {"600000": _flat(3)}) == 1
        holding = ledger.holdings["600000"]
        assert holding.shares == 500
        assert holding.sold_shares == 500
        assert ledger.counters["partial_exits"] == 1
        # 回合还没闭合，已实现部分挂在 holding 上；平价卖出只亏成本
        assert holding.realized_gross == pytest.approx(0.0, abs=1e-6)
        assert holding.realized_pnl < 0
        assert not ledger.rounds[0].closed

    def test_trim_below_one_lot_clears_the_position(self) -> None:
        ledger = _ledger()
        self._hold(ledger, shares=100)
        ledger.queue_sell(DAY, "600000", "advice_trim")
        nxt = DAY + timedelta(days=1)
        assert ledger.execute_sells(nxt, {"600000": _flat(3)}) == 1
        assert "600000" not in ledger.holdings
        assert ledger.rounds[0].exit_reason == "advice_trim"

    def test_trim_then_clear_settles_the_whole_round(self) -> None:
        ledger = _ledger()
        self._hold(ledger)
        d1, d2, d3 = (DAY + timedelta(days=i) for i in (1, 2, 3))
        up = [_bar(d1, open_=11.0, high=11.2, low=10.9, close=11.0),
              _bar(d2, open_=12.0, high=12.2, low=11.9, close=12.0),
              _bar(d3, open_=13.0, high=13.2, low=12.9, close=13.0)]
        ledger.queue_sell(DAY, "600000", "advice_trim")
        assert ledger.execute_sells(d1, {"600000": up}) == 1
        ledger.begin_day(d2)
        ledger.queue_sell(d1, "600000", "advice_clear")
        assert ledger.execute_sells(d2, {"600000": up}) == 1
        row = ledger.rounds[0]
        assert row.closed and row.exit_reason == "advice_clear"
        # 500 股赚 1 元 + 500 股赚 2 元 = 1500 元（未扣成本），不能只算最后一批
        assert row.gross_pnl == pytest.approx(1500.0)
        assert row.net_pnl < row.gross_pnl

    def test_same_day_advice_cannot_sell_what_was_bought_today(self) -> None:
        ledger = _ledger()
        ledger.orders["600000"] = _order()
        nxt = DAY + timedelta(days=1)
        ledger.fill(nxt, {"600000": _flat(3)})
        assert ledger.queue_sell(nxt, "600000", "advice_clear") is True
        wide = {"600000": [_bar(nxt + timedelta(days=i), open_=10.0, high=10.1,
                                low=9.9, close=10.0) for i in range(4)]}
        # 挂单当日绝不成交（order_date 守卫先于 T+1 生效）
        assert ledger.execute_sells(nxt, wide) == 0
        assert "600000" in ledger.pending_sells
        # 次一交易日就合法了
        assert ledger.execute_sells(nxt + timedelta(days=1), wide) == 1

    def test_t_plus_one_guard_blocks_a_stale_sell_order(self) -> None:
        # 当日买入的股数即使挂着前一天的卖单也不可卖：T+1 是硬约束，不因挂单早而豁免
        ledger = _ledger()
        today = DAY + timedelta(days=1)
        self._hold(ledger, entry=today)
        ledger.pending_sells["600000"] = PendingSell(
            code="600000", order_date=DAY, reason="advice_clear", ratio=1.0
        )
        assert ledger.execute_sells(today, {"600000": _flat(3)}) == 0
        assert ledger.counters["sell_blocked_t1"] == 1
        assert ledger.holdings["600000"].shares == 1000

    def test_suspended_day_defers_the_sell(self) -> None:
        ledger = _ledger()
        self._hold(ledger)
        ledger.queue_sell(DAY, "600000", "advice_clear")
        nxt = DAY + timedelta(days=1)
        assert ledger.execute_sells(nxt, {}) == 0
        assert ledger.counters["sell_blocked_suspended"] == 1
        assert "600000" in ledger.pending_sells
        assert ledger.execute_sells(nxt + timedelta(days=1), {"600000": _flat(3)}) == 1

    def test_queued_sell_is_dropped_when_stop_loss_closes_first(self) -> None:
        ledger = _ledger()
        self._hold(ledger)
        ledger.holdings["600000"].stop_loss = 9.5
        ledger.queue_sell(DAY, "600000", "advice_trim")
        nxt = DAY + timedelta(days=1)
        crash = [_bar(nxt, open_=9.4, high=9.5, low=9.0, close=9.2)]
        ledger.begin_day(nxt)
        assert ledger.settle(nxt, {"600000": crash}) == 1
        assert ledger.execute_sells(nxt, {"600000": crash}) == 0
        assert ledger.counters["sell_dropped_closed"] == 1
        # 止损优先：出场原因仍是 stop_loss，不是 advice_trim
        assert ledger.rounds[0].exit_reason == "stop_loss"

    def test_open_trimmed_position_reports_realized_pnl(self) -> None:
        ledger = _ledger()
        self._hold(ledger)
        d1 = DAY + timedelta(days=1)
        ledger.queue_sell(DAY, "600000", "advice_trim")
        ledger.execute_sells(d1, {"600000": [_bar(d1, open_=11.0, high=11.4, low=10.8, close=11.2)]})
        ledger.mark(d1, {"600000": 11.2})
        summary = ledger.summary()
        assert summary["open_positions_trimmed"] == 1
        assert summary["open_position_realized_pnl"] > 0

    def test_unknown_reason_and_missing_holding_are_rejected(self) -> None:
        ledger = _ledger()
        with pytest.raises(ValueError, match="未知的卖出原因"):
            ledger.queue_sell(DAY, "600000", "advice_hold")
        assert ledger.queue_sell(DAY, "000001", "advice_clear") is False
        assert ledger.counters["sell_skipped_no_holding"] == 1


class TestSellWritebackReplay:
    """回放层：开关校验、关闭时逐笔不变、打开时真的把清仓建议做成成交。"""

    def _chain(self, monkeypatch, *, clear_when_holding: bool) -> None:
        from types import SimpleNamespace

        from src.assistant.domain import KeyLevel

        def fake(guard_input):
            shares = getattr(guard_input.view.position, "shares", 0)
            branch = SimpleNamespace(
                branch_id="b1",
                scenario="回踩买入",
                trigger_type=SimpleNamespace(value="price_lte"),
                # 触发价设成远高于市价，保证次日开盘必成交（本用例要测的是卖出侧）
                trigger_price=1000.0,
                pct_change=None,
                action=Action.BUY,
                shares=1000,
                valid_days=2,
            )
            plans = () if (clear_when_holding and shares > 0) else (branch,)
            advice = Action.CLEAR if (clear_when_holding and shares > 0) else Action.BUY
            return SimpleNamespace(
                result=SimpleNamespace(
                    code=guard_input.view.code,
                    plans=plans,
                    key_levels=(KeyLevel(price=9.4, kind="support", source="重要均线"),),
                    stage_result=SimpleNamespace(stage=SimpleNamespace(value=Stage.S1.value)),
                    conclusion=SimpleNamespace(trend="上升", advice=advice),
                ),
                stage_state=StageDebounceState(stage=Stage.S1, as_of=guard_input.expected_data_date),
            )

        monkeypatch.setattr(module, "run_guard_chain", fake)

    def _run(self, **kwargs):
        from tests.assistant.helpers import make_bars, trending

        bars = make_bars(trending(200))
        days = [bar.trade_date for bar in bars][-40:]
        return replay(
            days=days,
            bars_by_code={"600000": bars},
            config=ReplayConfig(
                min_bars=60,
                lookback_bars=120,
                progress_every=0,
                portfolio_mode="ledger",
                initial_capital=100_000.0,
                **kwargs,
            ),
        )

    def test_switch_requires_ledger_mode(self) -> None:
        with pytest.raises(ValueError, match="portfolio_mode=ledger"):
            ReplayConfig(portfolio_mode="off", sell_writeback="next_open")

    def test_unknown_switch_value_rejected(self) -> None:
        with pytest.raises(ValueError, match="sell_writeback"):
            ReplayConfig(portfolio_mode="ledger", sell_writeback="next_close")

    def test_off_is_byte_identical_to_baseline(self, monkeypatch) -> None:
        self._chain(monkeypatch, clear_when_holding=False)
        base = self._run()
        off = self._run(sell_writeback="off")
        assert [r.net_pnl for r in base.rounds] == [r.net_pnl for r in off.rounds]
        assert off.stats["sell_writeback"] == "off"
        assert off.stats["ledger"]["final_equity"] == base.stats["ledger"]["final_equity"]

    def test_clear_advice_is_filled_next_open(self, monkeypatch) -> None:
        self._chain(monkeypatch, clear_when_holding=True)
        result = self._run(sell_writeback="next_open")
        assert result.stats["sell_writeback"] == "next_open"
        counters = result.stats["ledger"]["counters"]
        assert counters.get("sell_queued_advice_clear", 0) >= 1
        assert counters.get("exit_advice_clear", 0) >= 1
        reasons = [row.exit_reason for row in result.rounds if row.closed]
        assert "advice_clear" in reasons
        # 卖出回写后不会长期满仓不动：持仓天数应显著短于「一直拿着」
        assert max(row.days_held for row in result.rounds if row.closed) < 10

    def test_trim_once_switch(self) -> None:
        ledger = PortfolioLedger(capital=100_000.0, round_config=RoundConfig(), trim_once=True)
        ledger.holdings["600000"] = LedgerHolding(
            code="600000", shares=1000, entry_date=DAY, entry_price=10.0,
            cost_basis=10.0, max_hold=60,
        )
        assert ledger.queue_sell(DAY, "600000", "advice_trim") is True
        assert ledger.execute_sells(DAY + timedelta(days=1), {"600000": _flat(3)}) == 1
        assert ledger.holdings["600000"].shares == 500
        # 同一个回合第二次减仓建议不再执行
        assert ledger.queue_sell(DAY + timedelta(days=1), "600000", "advice_trim") is False
        assert ledger.counters["sell_skipped_already_trimmed"] == 1
        # 清仓不受「只减一次」限制
        assert ledger.queue_sell(DAY + timedelta(days=2), "600000", "advice_clear") is True
        assert ledger.execute_sells(DAY + timedelta(days=3), {"600000": _flat(5)}) == 1

    def test_trim_once_requires_writeback(self) -> None:
        with pytest.raises(ValueError, match="sell_trim_once"):
            ReplayConfig(portfolio_mode="ledger", sell_trim_once=True)


class TestDualCoords:
    """D-45：账本按不复权价结算，技术面用含分红序列，两者靠两个换算桥连接。"""

    def test_plan_prices_are_converted_to_cash_coords(self) -> None:
        day = DAY
        rows = [
            {"code": "600000", "date": day, "trigger_price": 9.0,
             "stop_loss": 8.1, "take_profit": 10.8, "shares": 1000},
            {"code": "000001", "date": day, "trigger_price": 20.0,
             "stop_loss": None, "take_profit": None, "shares": 100},
        ]
        factors = {"600000": {day: 0.9}}
        converted = module._to_cash_coords(rows, factors, day)
        # 复权价 ÷ 0.9 = 现金价；没登记的标的原样保留
        assert converted[0]["trigger_price"] == pytest.approx(10.0)
        assert converted[0]["stop_loss"] == pytest.approx(9.0)
        assert converted[0]["take_profit"] == pytest.approx(12.0)
        assert converted[0]["shares"] == 1000
        assert converted[1]["trigger_price"] == pytest.approx(20.0)
        assert converted[1]["stop_loss"] is None
        # 不改原对象：换算只产出新行，调用方可能还要用原始计划计数
        assert rows[0]["trigger_price"] == pytest.approx(9.0)

    def test_position_cost_is_scaled_into_technical_coords(self) -> None:
        ledger = _ledger()
        ledger.holdings["600000"] = LedgerHolding(
            code="600000", shares=1000, entry_date=DAY, entry_price=12.0,
            cost_basis=12.0, max_hold=60,
        )
        raw = ledger.position_view("600000", DAY + timedelta(days=1))
        scaled = ledger.position_view("600000", DAY + timedelta(days=1), factor=0.9)
        assert raw.cost_basis == pytest.approx(12.0)
        assert scaled.cost_basis == pytest.approx(10.8)
        assert scaled.shares == raw.shares

    def _run(self, monkeypatch, **kwargs):
        from tests.assistant.helpers import make_bars, trending

        def fake(guard_input):
            from types import SimpleNamespace

            from src.assistant.domain import KeyLevel

            branch = SimpleNamespace(
                branch_id="b1", scenario="回踩买入",
                trigger_type=SimpleNamespace(value="price_lte"),
                trigger_price=1000.0, pct_change=None, action=Action.BUY,
                shares=1000, valid_days=2,
            )
            return SimpleNamespace(
                result=SimpleNamespace(
                    code=guard_input.view.code, plans=(branch,),
                    key_levels=(KeyLevel(price=9.4, kind="support", source="重要均线"),),
                    stage_result=SimpleNamespace(stage=SimpleNamespace(value=Stage.S1.value)),
                    conclusion=SimpleNamespace(trend="上升", advice=Action.BUY),
                ),
                stage_state=StageDebounceState(stage=Stage.S1, as_of=guard_input.expected_data_date),
            )

        monkeypatch.setattr(module, "run_guard_chain", fake)
        bars = make_bars(trending(200))
        days = [bar.trade_date for bar in bars][-40:]
        return replay(
            days=days, bars_by_code={"600000": bars},
            config=ReplayConfig(min_bars=60, lookback_bars=120, progress_every=0,
                                portfolio_mode="ledger", initial_capital=100_000.0, **kwargs),
        )

    def test_no_events_means_no_bridge(self, monkeypatch) -> None:
        # 没有分红事件时复权序列 == 原始序列，双坐标必须退化成单坐标（逐笔一致）
        raw = self._run(monkeypatch, adjust="raw")
        dual = self._run(monkeypatch, adjust="total_return")
        assert dual.stats["coords"]["bridged_codes"] == 0
        assert [r.net_pnl for r in raw.rounds] == [r.net_pnl for r in dual.rounds]
        assert raw.stats["ledger"]["final_equity"] == dual.stats["ledger"]["final_equity"]

    def test_event_creates_a_bridge_and_keeps_cash_in_raw_scale(self, monkeypatch) -> None:
        from tests.assistant.helpers import make_bars, trending

        def fake(guard_input):
            from types import SimpleNamespace

            from src.assistant.domain import KeyLevel

            branch = SimpleNamespace(
                branch_id="b1", scenario="回踩买入",
                trigger_type=SimpleNamespace(value="price_lte"),
                trigger_price=1000.0, pct_change=None, action=Action.BUY,
                shares=1000, valid_days=2,
            )
            return SimpleNamespace(
                result=SimpleNamespace(
                    code=guard_input.view.code, plans=(branch,),
                    key_levels=(KeyLevel(price=9.4, kind="support", source="重要均线"),),
                    stage_result=SimpleNamespace(stage=SimpleNamespace(value=Stage.S1.value)),
                    conclusion=SimpleNamespace(trend="上升", advice=Action.BUY),
                ),
                stage_state=StageDebounceState(stage=Stage.S1, as_of=guard_input.expected_data_date),
            )

        monkeypatch.setattr(module, "run_guard_chain", fake)
        bars = make_bars(trending(200))
        mid = bars[170].trade_date
        from src.assistant.data.dividend import DividendEvent

        events = {"600000": (DividendEvent(code="600000", ex_date=mid, cash_per_share=0.5),)}
        days = [bar.trade_date for bar in bars][-40:]
        result = replay(
            days=days, bars_by_code={"600000": bars},
            config=ReplayConfig(min_bars=60, lookback_bars=120, progress_every=0,
                                portfolio_mode="ledger", initial_capital=100_000.0,
                                adjust="total_return"),
            dividend_events=events,
        )
        assert result.stats["coords"]["bridged_codes"] == 1
        assert result.stats["adjust"] == "dual(raw_cash+total_return_tech)"
        # 成交价必须是**原始价**（当日开盘），不是被复权因子压过的价
        opens = {bar.trade_date: bar.open for bar in bars}
        filled = [row for row in result.rounds if row.entry_price]
        assert filled, "应当至少成交一笔"
        for row in filled:
            assert row.entry_price == pytest.approx(opens[row.entry_date])
