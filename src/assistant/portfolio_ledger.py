# -*- coding: utf-8 -*-
"""组合账本：逐日推进的现金、持仓与净值曲线（需求 §9.4.2 的组合口径）。

## 为什么要单独一个模块

``backtest.simulate_rounds`` 是**前瞻**的：拿到 T 日的条件计划后，直接用 T 之后的
K 线把整个回合模拟完。它算得准「这一笔会怎样」，但**不跟踪持仓**——守卫链每天看到的
``PositionView`` 恒为空，于是「持有 / 减仓 / 清仓」三类建议永远不出现，B21 的
「最长连续观望」就成了区间长度本身，是个假指标。

本模块反过来做：**逐日向前推进**，每天先结算昨天以前挂的单和已持有的仓，再把结算后的
持仓交给守卫链，得当日结论与当日新挂单。这样：

- 持仓状态是真实演化出来的，守卫链能看到「我手里有 3000 股、成本 12.4、浮盈 8%」；
- 现金会被真的花掉，资金耗尽就买不了（现有回合口径不下这个约束）；
- 日终净值曲线是「现金 + 持仓市值」，回撤与年化不再需要「最大并发 × 名义本金」去凑分母。

## 与既有回合口径的关系

两者**并存、不互相替代**。``portfolio_mode="off"`` 时行为与改动前逐笔一致；
``"ledger"`` 时走本模块。两套结果不能混着比：前者的 ``net_pnl`` 是「守卫链给的股数」，
后者的 ``net_pnl`` 同口径（同样是守卫链给的股数），但多了现金约束与持仓互斥，
所以成交笔数会变少。

## 本模块不做的（会写进 ``notes``，不假装做过）

- 做 T 分支、分级止损的多档减仓：卡片的 ``T仓买入/卖出`` 与分批减仓没有成交模型；
- 部分成交、涨跌停无法成交、停牌期间的价格假设：停牌日只是「不推进、不判定」；
- 守卫链的**卖出类建议**不回写成交：它不是回合起点，硬造一个「减仓成交」会让
  出场归因（止损/止盈/到期）失真。卖出仍由结构止损/止盈/最长持驱动。

## 为什么必须用不复权价

账本记的是**真金白银**：买入扣现金、卖出收现金、市值按市价。而 ``total_return`` 的
前复权序列是把历史价乘以「未来除权事件的因子」得到的，锚在最新价——同一笔 1000 股，
复权价可能只有真实价的七成。一旦拿复权价去扣现金，就会出现「花了 5 万买了实际值 7 万的
股票」，净值被系统性低估，且低估幅度随该股送转强度变化。

所以账本**只认不复权价**（需求 §4.6.4 的原始口径），分红按现金流派发、送股按比例增加
股数。代价是不复权序列在除权日有跳空，技术面会看到一次「假跌破」——这是实盘用不复权
图看盘时同样存在的事实，不掩盖。
"""

from __future__ import annotations

import logging
import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable, Mapping, Sequence

from src.assistant.backtest import PlanRound, RoundConfig, _trigger_hit
from src.assistant.data.dividend import DividendEvent
from src.assistant.domain import Bar, PortfolioView, PositionView

__all__ = ["LedgerHolding", "LedgerOrder", "PortfolioLedger"]

logger = logging.getLogger(__name__)

#: A 股最小交易单位；只在现金不足需要缩量时才按手取整，不改变守卫链给的原始股数
LOT_SIZE = 100

#: 成交与净值曲线的日条目键
CURVE_KEYS = ("day", "cash", "market_value", "equity", "holdings")


def _round_lot(shares: float) -> int:
    """按手向下取整；不足一手返回 0。"""
    if shares <= 0:
        return 0
    return int(shares // LOT_SIZE) * LOT_SIZE


@dataclass
class LedgerOrder:
    """一条待成交的条件买入单。

    ``remaining_days`` 是**剩余有效交易日数**，口径与 ``simulate_rounds`` 的
    ``window = bars after plan_date[:valid_days]`` 一致：挂单从下单日的下一个交易日
    才开始参与判定，当天收盘价绝不回头成交。
    """

    code: str
    branch_id: str
    order_date: date
    trigger_type: str
    shares: int
    remaining_days: int
    trigger_price: float | None = None
    pct_change: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    scenario: str = ""
    stage: str = ""
    action: str = ""

    def as_plan(self) -> dict[str, Any]:
        """转成 ``_trigger_hit`` 认识的映射。"""
        return {
            "trigger_type": self.trigger_type,
            "trigger_price": self.trigger_price,
            "pct_change": self.pct_change,
        }


@dataclass
class LedgerHolding:
    """一笔实际持仓。``cost_basis`` 含买入成本，用于守卫链算浮盈。"""

    code: str
    shares: int
    entry_date: date
    entry_price: float
    cost_basis: float
    max_hold: int
    branch_id: str = ""
    stop_loss: float | None = None
    take_profit: float | None = None
    scenario: str = ""
    stage: str = ""
    action: str = ""
    days_held: int = 0
    buy_cost: float = 0.0
    round_index: int = -1


@dataclass
class PortfolioLedger:
    """逐日推进的组合账本。

    :param capital: 初始资金，同时作为 ``PortfolioView.total_capital``（用户填的固定金额，
        不随净值浮动，否则仓位上限会跟着收益一起膨胀）
    :param round_config: 成本与最长持有；``cost_bps`` 买卖各收一次
    :param lot_size: 现金不足缩量时的取整单位
    """

    capital: float
    round_config: RoundConfig = field(default_factory=RoundConfig)
    lot_size: int = LOT_SIZE
    #: 分红事件（按标的）：只在持仓期间、除权日当天派现与送股
    dividend_events: Mapping[str, Sequence[DividendEvent]] = field(default_factory=dict)
    #: 红利税率，按固定比例一次性扣除（不按持有期差别化，见模块说明）
    dividend_tax_rate: float = 0.0

    cash: float = field(init=False)
    holdings: dict[str, LedgerHolding] = field(default_factory=dict, init=False)
    orders: dict[str, LedgerOrder] = field(default_factory=dict, init=False)
    rounds: list[PlanRound] = field(default_factory=list, init=False)
    curve: list[dict[str, Any]] = field(default_factory=list, init=False)
    counters: Counter = field(default_factory=Counter, init=False)
    #: 累计到账的现金分红（税后）
    dividend_cash: float = field(default=0.0, init=False)
    #: 当日刚平掉的标的：当天不再买回，避免「早上止损、下午又接」这种同一天来回
    _exited_today: set[str] = field(default_factory=set, init=False)

    def __post_init__(self) -> None:
        if self.capital <= 0:
            raise ValueError("初始资金必须为正")
        if self.lot_size <= 0:
            raise ValueError("lot_size 必须为正")
        if not 0 <= self.dividend_tax_rate < 1:
            raise ValueError("dividend_tax_rate 必须落在 [0, 1)")
        self.cash = float(self.capital)
        #: 除权日索引：``(code, ex_date) -> 事件``，避免每天扫全部分红记录
        self._events_by_day: dict[tuple[str, date], list[DividendEvent]] = {}
        for code, events in self.dividend_events.items():
            for event in events:
                if event.is_material:
                    self._events_by_day.setdefault((code, event.ex_date), []).append(event)

    # -- 下单 ---------------------------------------------------------------
    def place(self, day: date, rows: Iterable[Mapping[str, Any]]) -> int:
        """把当日守卫链的买入计划挂成条件单；返回实际挂上的条数。

        **一标的一仓一单**：已持仓的不再挂（等价于 ``_drop_overlaps`` 的组合层近似），
        已有挂单的被当日新单替换（实盘每天重挂条件单，旧价不该一直挂着）。
        """
        placed = 0
        for row in rows:
            code = str(row.get("code") or "")
            if not code:
                continue
            if code in self.holdings:
                self.counters["orders_blocked_holding"] += 1
                continue
            if code in self._exited_today:
                self.counters["orders_blocked_same_day_exit"] += 1
                continue
            if code in self.orders:
                self.counters["orders_replaced"] += 1
            shares = int(row.get("shares") or 0)
            if shares <= 0:
                self.counters["orders_zero_shares"] += 1
                continue
            valid_days = int(row.get("valid_days") or self.round_config.default_valid_days)
            self.orders[code] = LedgerOrder(
                code=code,
                branch_id=str(row.get("branch_id") or ""),
                order_date=day,
                trigger_type=str(row.get("trigger_type") or ""),
                shares=shares,
                remaining_days=max(1, valid_days),
                trigger_price=row.get("trigger_price"),
                pct_change=row.get("pct_change"),
                stop_loss=row.get("stop_loss"),
                take_profit=row.get("take_profit"),
                scenario=str(row.get("scenario") or ""),
                stage=str(row.get("stage") or ""),
                action=str(row.get("action") or ""),
            )
            placed += 1
            self.counters["orders_placed"] += 1
        return placed

    # -- 出场 ---------------------------------------------------------------
    def settle(self, day: date, bars_by_code: Mapping[str, Sequence[Bar]]) -> int:
        """结算存量持仓：先派息送股，再止损 / 止盈 / 到期强平；返回平掉的笔数。

        判定顺序是**止损优先**（需求 §9.4.3 的保守假设）。跳空越过价位时按开盘价成交，
        不给更优价格。停牌（当日无 K 线）不推进 ``days_held``，也不算到期。
        """
        closed = 0
        for code in list(self.holdings):
            holding = self.holdings[code]
            self._apply_corporate_action(holding, day)
            bar = self._bar_on(day, bars_by_code.get(code))
            if bar is None:
                self.counters["holding_days_without_bar"] += 1
                continue
            holding.days_held += 1
            price, reason = self._exit_price(holding, bar)
            if price is None:
                continue
            self._close_position(holding, day, price, reason)
            closed += 1
        return closed

    def _apply_corporate_action(self, holding: LedgerHolding, day: date) -> None:
        """除权日派现与送股。

        派现直接进现金；送股按 ``(1 + 送股 + 转增)`` 增加股数并重算每股成本，总成本不变。
        零股向下取整——A 股零股可卖但不能再买，向下取整只会略微低估股数，不会凭空放大。
        """
        events = self._events_by_day.get((holding.code, day))
        if not events:
            return
        cash_per_share = sum(event.cash_per_share for event in events)
        extra_ratio = sum(
            event.bonus_per_share + event.transfer_per_share for event in events
        )
        if cash_per_share > 0:
            amount = holding.shares * cash_per_share * (1 - self.dividend_tax_rate)
            self.cash += amount
            self.dividend_cash += amount
            self.counters["dividend_payouts"] += 1
        if extra_ratio > 0:
            # 浮点：1.4 − 1.0 = 0.3999999999999999，直接取整会少一股，补一个极小量
            added = int(math.floor(holding.shares * extra_ratio + 1e-9))
            if added > 0:
                holding.shares += added
                holding.cost_basis = holding.cost_basis * (holding.shares - added) / holding.shares
                self.counters["share_bonus_applied"] += 1
                self.counters["share_bonus_shares"] += added

    def _exit_price(self, holding: LedgerHolding, bar: Bar) -> tuple[float | None, str]:
        if holding.stop_loss is not None and bar.low <= holding.stop_loss:
            price = bar.open if bar.open < holding.stop_loss else holding.stop_loss
            return float(price), "stop_loss"
        if holding.take_profit is not None and bar.high >= holding.take_profit:
            price = bar.open if bar.open > holding.take_profit else holding.take_profit
            return float(price), "take_profit"
        if holding.max_hold and holding.days_held >= holding.max_hold:
            return float(bar.close), "max_hold"
        return None, ""

    def _close_position(
        self, holding: LedgerHolding, day: date, price: float, reason: str
    ) -> None:
        shares = holding.shares
        gross = (price - holding.entry_price) * shares
        sell_cost = price * shares * self.round_config.cost_bps / 10_000.0
        net = gross - holding.buy_cost - sell_cost
        self.cash += price * shares - sell_cost
        self.counters[f"exit_{reason}"] += 1
        if holding.round_index >= 0:
            row = self.rounds[holding.round_index]
            row.exit_date = day
            row.exit_price = price
            row.exit_reason = reason
            row.days_held = holding.days_held
            row.gross_pnl = round(gross, 2)
            row.cost = round(holding.buy_cost + sell_cost, 2)
            row.net_pnl = round(net, 2)
            row.closed = True
        del self.holdings[holding.code]
        self._exited_today.add(holding.code)

    # -- 成交 ---------------------------------------------------------------
    def fill(self, day: date, bars_by_code: Mapping[str, Sequence[Bar]]) -> int:
        """判定挂单是否成交；返回成交笔数。

        现金不足时按可用现金**缩量到整手**（够一手就买，不够就拒单并计数），
        而不是直接放弃——「钱不够」和「信号不成立」要分开记。
        """
        filled = 0
        for code in list(self.orders):
            order = self.orders[code]
            if order.order_date >= day:
                # 当日收盘后才挂的单，最早次日参与；同一交易日 repeat 调用也不成交
                continue
            bar = self._bar_on(day, bars_by_code.get(code))
            if bar is None:
                continue
            if order.remaining_days <= 0:
                self._drop_order(code, "orders_expired")
                continue
            price = _trigger_hit(order.as_plan(), bar)
            if price is None:
                order.remaining_days -= 1
                if order.remaining_days <= 0:
                    self._drop_order(code, "orders_expired")
                continue
            if self._open_position(order, day, float(price)):
                filled += 1
            self.orders.pop(code, None)
        return filled

    def _open_position(self, order: LedgerOrder, day: date, price: float) -> bool:
        if price <= 0:
            self.counters["fills_rejected_price"] += 1
            return False
        unit_cost = price * self.round_config.cost_bps / 10_000.0
        per_share = price + unit_cost
        affordable = _round_lot(self.cash / per_share) if per_share > 0 else 0
        shares = min(order.shares, affordable)
        if shares <= 0:
            # 有钱但不够一手 → 拒单；一分钱都没有 → 记「资金耗尽」，两者性质不同
            if affordable == 0 and self.cash < price * self.lot_size:
                self.counters["fills_rejected_cash"] += 1
            else:
                self.counters["fills_rejected_lot"] += 1
            return False
        if shares < order.shares:
            self.counters["fills_scaled_down"] += 1
        buy_cost = price * shares * self.round_config.cost_bps / 10_000.0
        self.cash -= price * shares + buy_cost
        holding = LedgerHolding(
            code=order.code,
            shares=shares,
            entry_date=day,
            entry_price=price,
            cost_basis=(price * shares + buy_cost) / shares,
            max_hold=self.round_config.max_hold_days,
            branch_id=order.branch_id,
            stop_loss=order.stop_loss,
            take_profit=order.take_profit,
            scenario=order.scenario,
            stage=order.stage,
            action=order.action,
            buy_cost=buy_cost,
            round_index=len(self.rounds),
        )
        self.holdings[order.code] = holding
        self.rounds.append(
            PlanRound(
                code=order.code,
                branch_id=order.branch_id,
                scenario=order.scenario,
                stage=order.stage,
                action=order.action,
                shares=shares,
                entry_date=day,
                entry_price=price,
            )
        )
        self.counters["fills"] += 1
        return True

    def _drop_order(self, code: str, counter: str) -> None:
        self.orders.pop(code, None)
        self.counters[counter] += 1

    # -- 净值 ---------------------------------------------------------------
    def mark(self, day: date, closes: Mapping[str, float]) -> dict[str, Any]:
        """日终按收盘价结算，写入净值曲线并返回该日条目。"""
        market_value = 0.0
        detail: dict[str, float] = {}
        for code, holding in self.holdings.items():
            close = closes.get(code)
            price = float(close) if close is not None else holding.entry_price
            value = price * holding.shares
            market_value += value
            detail[code] = round(value, 2)
        entry = {
            "day": day,
            "cash": round(self.cash, 2),
            "market_value": round(market_value, 2),
            "equity": round(self.cash + market_value, 2),
            "holdings": detail,
        }
        self.curve.append(entry)
        if not self.holdings and self.cash < float(self.capital) * 0.10:
            self.counters["cash_floor_days"] += 1
        return entry

    def begin_day(self, day: date) -> None:
        """每个交易日开始时清掉「当日已平仓」标记。"""
        self._exited_today.clear()

    # -- 给守卫链的视图 -----------------------------------------------------
    def portfolio_view(self, closes: Mapping[str, float]) -> PortfolioView:
        """动态组合视图：总资金固定为初始资金，现金与持仓市值是当期真值。"""
        market_value = 0.0
        for code, holding in self.holdings.items():
            close = closes.get(code)
            market_value += (float(close) if close is not None else holding.entry_price) * holding.shares
        return PortfolioView(
            total_capital=self.capital,
            cash_available=max(0.0, self.cash),
            holding_market_value=market_value,
        )

    def position_view(self, code: str, day: date) -> PositionView:
        """单标的持仓视图；当日买入的股数按 T+1 标为不可卖。"""
        holding = self.holdings.get(code)
        if holding is None:
            return PositionView()
        sellable = 0 if holding.entry_date >= day else holding.shares
        return PositionView(
            shares=holding.shares,
            cost_basis=holding.cost_basis,
            sellable_shares=sellable,
        )

    # -- 汇总 ---------------------------------------------------------------
    def summary(self) -> dict[str, Any]:
        """账本自身的汇总（与回合统计分开，避免两套口径混在一张表里）。"""
        equity = [row["equity"] for row in self.curve]
        peak = equity[0] if equity else self.capital
        max_dd = 0.0
        max_dd_day = self.curve[0]["day"].isoformat() if self.curve else ""
        for row in self.curve:
            peak = max(peak, row["equity"])
            dd = row["equity"] / peak - 1 if peak else 0.0
            if dd < max_dd:
                max_dd, max_dd_day = dd, row["day"].isoformat()
        final = equity[-1] if equity else self.capital
        days = len(self.curve)
        years = days / 244 if days else 0.0
        cagr = None
        if years > 0 and final > 0 and self.capital > 0:
            cagr = (final / self.capital) ** (1 / years) - 1
        return {
            "basis": "ledger",
            "capital": round(self.capital, 2),
            "final_equity": round(final, 2),
            "final_cash": round(self.cash, 2),
            "final_holdings": len(self.holdings),
            "days": days,
            "total_return_pct": round(final / self.capital - 1, 4) if self.capital else 0.0,
            "annualized_return_pct": round(cagr, 4) if cagr is not None else None,
            "max_drawdown_pct": round(max_dd, 4),
            "max_drawdown_day": max_dd_day,
            "avg_exposure_pct": round(
                sum(
                    row["market_value"] / row["equity"]
                    for row in self.curve
                    if row["equity"] > 0
                )
                / days,
                4,
            )
            if days
            else 0.0,
            "max_holdings": max(
                (len(row["holdings"]) for row in self.curve), default=0
            ),
            "counters": dict(self.counters),
            "dividend_cash": round(self.dividend_cash, 2),
            "dividend_tax_rate": self.dividend_tax_rate,
            "curve": [
                {
                    "day": row["day"].isoformat(),
                    "cash": row["cash"],
                    "market_value": row["market_value"],
                    "equity": row["equity"],
                }
                for row in self.curve
            ],
            "not_modelled": [
                "做 T 分支与分级止损多档减仓（无成交模型）",
                "部分成交、涨跌停无法成交；停牌日只冻结不判定",
                "守卫链的卖出类建议不回写成交，出场只认结构止损/止盈/最长持有",
                "红利税按固定比例一次性扣除，不按持有期差别化；送股零股向下取整",
                "价格用不复权序列，除权日的跳空不作技术面修正",
            ],
        }

    # -- 内部 ---------------------------------------------------------------
    @staticmethod
    def _bar_on(day: date, bars: Sequence[Bar] | None) -> Bar | None:
        """取当日 K 线；停牌或无数据返回 ``None``（不拿旧 bar 冒充当日）。"""
        if not bars:
            return None
        # 回放按交易日顺序推进，当日 bar 一般在末尾；从后往前找命中率最高
        for bar in reversed(bars):
            if bar.trade_date == day:
                return bar
            if bar.trade_date < day:
                return None
        return None


def ledger_equity_pairs(ledger: PortfolioLedger) -> list[tuple[date, float]]:
    """账本曲线转 ``_b21_metrics`` 认识的 ``(day, equity)`` 序列。"""
    return [(row["day"], row["equity"]) for row in ledger.curve]
