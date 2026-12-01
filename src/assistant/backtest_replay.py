# -*- coding: utf-8 -*-
"""历史计划回放驱动（D-24）：把「逐日重跑守卫链 → 当日计划 → 后续行情模拟」连成一条批处理。

## 为什么单独一个模块

:mod:`src.assistant.backtest` 只做**回合模拟**（计划 + 日线 → 回合），它是纯函数、不知道
计划从哪来。要在 250 个交易日上跑 walk-forward，还需要一层驱动：

- **逐日切片**：第 T 天只能用 ≤ T 的 K 线跑守卫链（防前视偏差，§9.4.3），模拟阶段才允许看 T 之后；
- **跨日状态**：阶段防抖（连续 N 日才切换）与「上一日趋势/建议」必须**顺着日子累积**，
  否则每天都是「第一天」，防抖规则形同虚设；
- **可中断**：几百个交易日 × 十几只标的是分钟级任务，必须能断点续跑、能看进度；
- **规模护栏**：参数网格容易爆炸，一次运行只允许一套参数，并可用 ``max_days`` 截断。

## 口径（每条都能在需求里找到出处）

- **不用未来数据**：守卫链输入截到 T 日收盘；T 日 K 线尚未发布（`bars[-1].trade_date != T`）
  的日子**跳过该标的**并在报告里计数，绝不拿 T-1 的结论冒充 T 日（§8.3 不推测）。
- **回合口径不重写**：成交价、跳空、T+1、同日先止损、未闭合不计分母、样本 ≥30 才给胜率，
  全部沿用 :func:`src.assistant.backtest.simulate_rounds` / `summarize_rounds`。
- **出场价来自计划结构**：计划分支本身不带止损/止盈（§5.11 的失效条件是文字），因此回放
  按**当日关键价位**取「入场价下方最近的支撑」作止损、「上方最近的阻力」作止盈（§5.3 结构
  破坏口径）；取不到就只剩 `max_hold_days` 强制平仓，并在 `exit_rules_missing` 里计数。
- **不建模组合联动**：持仓视图是固定的（不随回放中的成交变化），资金/股数按配置的
  一次算定；这会让「资金耗尽后不再买」这类约束缺失，已写进 ``not_modelled``。
- **大盘缺失照实说**：没注入指数序列时 `market=None`，M1 环境档与「大盘 ≤ 警示」不会触发，
  报告里用 `market_missing_days` 明写，避免把偏乐观的结果当成真实表现。

## 不做的

参数网格扫描、多参数并行、组合层资金曲线、分红、做 T、分级止损多档——这些是后续扩展；
报告里的 ``not_modelled`` 会逐条列出，不假装覆盖。
"""

from __future__ import annotations

import json
import logging
import statistics
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from src.assistant.backtest import PlanRound, RoundConfig, simulate_rounds, summarize_rounds
from src.assistant.config.overrides import ParamSet, default_param_set
from src.assistant.data.dividend import (
    DividendEvent,
    apply_total_return,
    yield_percentile_series,
    yield_series,
)
from src.assistant.data.fundamentals import FundamentalReport, fundamental_view_from_reports
from src.assistant.data.valuation import ValuationRow, valuation_view
from src.assistant.domain import Bar, MarketView, PortfolioView, PositionView, SectorView, StockView
from src.assistant.engine.guard_chain import GuardChainInput, run_guard_chain
from src.assistant.engine.market import market_line_from_bars
from src.assistant.portfolio_ledger import PortfolioLedger, ledger_equity_pairs
from src.assistant.engine.sector import (
    SectorStrengthParams,
    STRENGTH_STRONG,
    STRENGTH_WEAK,
    sector_strength_from_bars,
)
from src.assistant.engine.stage import StageDebounceState
from src.assistant.enums import Action, BUY_SIDE, RuleId, SourceTag, Stage
from src.assistant.versioning import RuleFingerprint

__all__ = [
    "ReplayConfig",
    "ReplayResult",
    "ReplayState",
    "SectorSeries",
    "load_state",
    "market_views_from_index",
    "replay",
    "save_state",
    "sector_view_for_day",
]

logger = logging.getLogger(__name__)

#: 买入方向动作；与 `backtest._BUY_ACTIONS` 同口径（卖出分支不作为回合起点）
_BUY_ACTIONS = frozenset({Action.BUY, Action.ADD, Action.PROBE})

#: 快照生成时刻固定为收盘后（守卫链只把它写进结果，不参与判定）
_GENERATED_AT = time(20, 0)


def market_views_from_index(
    index_bars: Sequence[Bar],
    days: Sequence[date],
    *,
    symbol: str = "sh000001",
    index_name: str = "上证指数",
    min_bars: int = 30,
) -> dict[date, MarketView]:
    """按交易日算 M1 环境档，构造 ``{日期: MarketView}`` 供回放注入。

    - **不碰未来**：每个 T 只用 ``trade_date <= T`` 的指数日线，不补点、不平滑。
    - **不拿旧档冒充当日**：T 当天没有指数 K 线就不给（不能用上一交易日的档位顶上），
      与个股「T 日无 K 线即跳过」同一条纪律。
    - **算不出就不放**：数据不足 ``min_bars`` 根、或两因子都取不到有效档（落缓冲带且往前
      也找不到有效档）时**不往字典里放**，由回放层如实记成「大盘缺失」，不猜档位。
    - **宽度留空**：涨跌家数的历史序列回放拿不到，``advance_ratio=None``、
      ``width_degraded=True``，对应的「市场宽度恶化」风险项因此不会触发（写进 `not_modelled`）。
    """
    out: dict[date, MarketView] = {}
    ordered = sorted(index_bars, key=lambda bar: bar.trade_date)
    for day in days:
        upto = [bar for bar in ordered if bar.trade_date <= day]
        if len(upto) < min_bars or upto[-1].trade_date != day:
            continue
        line = market_line_from_bars(upto, index_name=index_name)
        if not line.available:
            continue
        out[day] = MarketView(
            index_code=symbol,
            index_name=line.index_name or index_name,
            pct_change=line.pct_change or 0.0,
            regime=line.regime,
            regime_degraded=False,
            advance_ratio=None,
            width_degraded=True,
        )
    return out


@dataclass(frozen=True)
class SectorSeries:
    """一个板块的指数日线 + 逐日涨跌，供回放按日切片（一次建索引，避免每天重扫）。"""

    name: str
    code: str
    bars: tuple[Bar, ...]
    pct: Mapping[date, float]
    dates: tuple[date, ...]

    @classmethod
    def build(cls, name: str, code: str, bars: Sequence[Bar]) -> "SectorSeries":
        ordered = tuple(sorted(bars, key=lambda bar: bar.trade_date))
        return cls(
            name=name,
            code=code,
            bars=ordered,
            pct=_pct_by_day(ordered),
            dates=tuple(bar.trade_date for bar in ordered),
        )

    def upto(self, day: date) -> tuple[Bar, ...]:
        """``trade_date <= day`` 的前缀（回放不允许看未来，§9.4.3）。"""
        return self.bars[: bisect_right(self.dates, day)]


def _pct_by_day(bars: Sequence[Bar]) -> dict[date, float]:
    """逐日涨跌幅（百分点）；前一根收盘非正的日子直接不给值，不插值。"""
    out: dict[date, float] = {}
    for prev, cur in zip(bars, bars[1:]):
        if prev.close > 0:
            out[cur.trade_date] = (cur.close / prev.close - 1) * 100
    return out


def sector_view_for_day(
    series: SectorSeries,
    day: date,
    index_pct: Mapping[date, float],
    *,
    depth: int = 10,
    params: SectorStrengthParams | None = None,
) -> SectorView | None:
    """板块序列 → 当日 ``SectorView``（三档 + 当日 rs_t + 近 N 日相对强度）。

    与实盘 :meth:`AssistantPipeline._sector_context` 同口径，两处差异如实写在这里：

    1. **当日涨跌幅由序列自算**：回放没有板块一览的历史，``pct_change`` 只能取板块指数
       「今收 / 昨收 − 1」；实盘用的是板块一览的当日涨跌幅。两者通常一致，尾差来自
       指数与一览的取整/口径，报告里单独注明。
    2. **当日序列缺失就不给 rs_t**：板块指数若还停在 T−1（实盘见过晚一天发布），
       ``pct_change`` 与 ``rs_t`` 都留空、``degraded=True``，**不拿昨天的差冒充今天**；
       三档仍按 T−1 的序列判（§5.10：降级只注记 + 降置信度，不改档）。
    """
    upto = series.upto(day)
    if not upto:
        return None
    pct_today = series.pct.get(day)
    strength = sector_strength_from_bars(
        upto,
        pct_change=pct_today,
        market_pct=index_pct.get(day),
        as_of_day=day,
        params=params,
    )
    history: list[float] = []
    for bar_day in series.dates[: len(upto)][-depth:]:
        base = index_pct.get(bar_day)
        if base is None or bar_day not in series.pct:
            continue
        history.append(round(series.pct[bar_day] - base, 4))
    if history and strength.rs_t is not None:
        # 末位用当日 rs_t 覆盖：它已按「当日板块涨跌 − 当日大盘涨跌」算过，口径同实盘
        history[-1] = round(float(strength.rs_t), 4)
    return SectorView(
        sector_code=series.code,
        sector_name=series.name,
        # 当日板块 K 线未出时这里只能是 0：真正判档与判风险都不用 pct_change，不会误判成「平盘」
        pct_change=float(pct_today or 0.0),
        strength=strength.strength,
        rs_t=strength.rs_t,
        history_rs_t=tuple(history),
        degraded=strength.degraded,
    )


@dataclass(frozen=True)
class ReplayConfig:
    """一次回放的配置。

    :param lookback_bars: 每天喂给守卫链的最大 K 线根数（够算 MA60 + 分位即可，别把十年数据塞进去）
    :param min_bars: 少于这个根数不判（指标不足时的结论没有意义）
    :param params: 参数集；**一次运行只允许一套**，参数网格请多次调用（避免组合爆炸）
    :param portfolio: 固定的持仓视图；回放不追踪成交后的资金变化
    :param round_config: 回合模拟参数（成本、最长持有、样本门槛）
    :param max_days: 规模护栏，超过就截断并在报告里标 ``truncated``
    :param progress_every: 每处理多少个交易日打一条进度日志
    :param checkpoint_every: 每多少个交易日写一次检查点
    """

    lookback_bars: int = 260
    min_bars: int = 60
    params: ParamSet = field(default_factory=default_param_set)
    portfolio: PortfolioView = field(
        default_factory=lambda: PortfolioView(
            total_capital=500_000.0, cash_available=400_000.0, holding_market_value=0.0
        )
    )
    round_config: RoundConfig = field(default_factory=RoundConfig)
    #: 回放起点就持有的标的与股数（不填即全部按「未持仓」处理，建议会偏「等待买点」）
    holdings: Mapping[str, int] = field(default_factory=dict)
    #: 持仓成本（缺省用当日收盘，仅影响盈亏展示，不影响守卫链判定）
    cost_basis: Mapping[str, float] = field(default_factory=dict)
    #: 回放用的数据来源标签：库里看不出原始来源，默认 D1；只有 D3 会影响判定，
    #: 因此 D1/D2 在此等价。若明确知道历史数据曾降级，传 D3 让风险项如实触发。
    source_tag: SourceTag = SourceTag.D1
    #: 价格口径：``raw`` = 不复权（与 L1 一致）；``total_return`` = 含分红再投
    #: （前复权口径，除权日不再凭空下跌，股息按除权日价格再投）
    adjust: str = "raw"
    #: 红利税率：0 = 税前全额；持股 1 个月–1 年按 10%。只影响 ``total_return`` 口径
    dividend_tax_rate: float = 0.0
    #: 入场硬门槛（**只做对照实验用，默认关闭**）：
    #: ``off`` = 现有行为（大盘档只经 ``w_market`` 加减分，不拦入场）；
    #: ``market_weak`` = 当日大盘档为「偏弱」时不新开仓（只挡建仓，不影响止损止盈与出场）。
    #: 大盘档缺失/降级一律**不拦**——「没有数据」不等于「环境差」，这条与其它处的口径一致。
    entry_gate: str = "off"
    #: 出场系数（**只做对照实验，默认 1.0 = 现有结构位**）：
    #: ``take_profit_factor`` 把「入场价 → 最近阻力」的距离按比例缩放，
    #: ``stop_loss_factor`` 同理缩放「入场价 → 最近支撑」的距离。
    #: 只改出场价位，不改入场计划、守卫链或评分；``1.0`` 之外的值不进产品默认。
    take_profit_factor: float = 1.0
    stop_loss_factor: float = 1.0
    #: 组合口径：``off`` = 现有行为（固定持仓视图，回合由 ``simulate_rounds`` 前瞻模拟）；
    #: ``ledger`` = 逐日推进的组合账本（成交→持仓→现金→净值），守卫链每天看到真实持仓。
    #: 两套结果不能混着比：账本模式多了现金约束与一标的一仓，成交笔数必然更少。
    portfolio_mode: str = "off"
    #: 账本模式的初始资金；缺省取 ``portfolio.total_capital``（不回退到别的数）
    initial_capital: float | None = None
    #: 卖出建议回写（**只做对照实验，默认 off**）：
    #: ``off`` = 现状（守卫链的减仓/清仓只记账不成交，出场只认止损/止盈/到期）；
    #: ``next_open`` = 次日开盘执行——清仓全平、减仓卖一半（比例见 ``portfolio_ledger._SELL_RATIO``）。
    #: 只在 ``portfolio_mode="ledger"`` 下有意义；回合口径没有持仓状态可减。
    sell_writeback: str = "off"
    #: 减仓只执行一次（对照实验，需 ``sell_writeback != "off"``）：守卫链的「减仓」是持续
    #: 状态，趋势没转好就天天给；按比例天天减会变成慢性清仓。默认 False = 每次建议都减。
    sell_trim_once: bool = False
    max_days: int | None = None
    progress_every: int = 20
    checkpoint_every: int = 20

    def __post_init__(self) -> None:
        if self.lookback_bars < self.min_bars:
            raise ValueError("lookback_bars 不能小于 min_bars")
        if self.min_bars < 2:
            raise ValueError("min_bars 至少为 2")
        if self.adjust not in ("raw", "total_return"):
            raise ValueError("adjust 只能是 raw 或 total_return")
        if not 0 <= self.dividend_tax_rate < 1:
            raise ValueError("dividend_tax_rate 必须落在 [0, 1)")
        if self.entry_gate not in ("off", "market_weak"):
            raise ValueError("entry_gate 只能是 off 或 market_weak")
        if self.take_profit_factor <= 0 or self.stop_loss_factor <= 0:
            raise ValueError("出场系数必须为正数")
        if self.portfolio_mode not in ("off", "ledger"):
            raise ValueError("portfolio_mode 只能是 off 或 ledger")
        if self.initial_capital is not None and self.initial_capital <= 0:
            raise ValueError("initial_capital 必须为正")
        if self.sell_writeback not in ("off", "next_open"):
            raise ValueError("sell_writeback 只能是 off 或 next_open")
        if self.sell_writeback != "off" and self.portfolio_mode != "ledger":
            # 回合口径没有持仓演化，卖出建议无处回写：静默忽略等于「开了开关没生效」
            raise ValueError("sell_writeback 只能在 portfolio_mode=ledger 下开启")
        if self.sell_trim_once and self.sell_writeback == "off":
            raise ValueError("sell_trim_once 需要先打开 sell_writeback")
        if self.portfolio_mode == "ledger" and self.holdings:
            # 起点持仓要扣现金、要算成本，账本没有「凭空多出一笔仓位」的口径；
            # 与其静默忽略，不如直接拒绝，免得结果里多出解释不清的收益
            raise ValueError("账本模式不支持起点持仓（holdings），请用空仓起步的口径")

    def position(self, code: str, last_close: float = 0.0) -> PositionView:
        """起点持仓视图；没登记的标的一律按未持仓（不猜测）。"""
        shares = int(self.holdings.get(code) or 0)
        if shares <= 0:
            return PositionView()
        basis = float(self.cost_basis.get(code) or 0.0)
        return PositionView(shares=shares, cost_basis=basis if basis > 0 else last_close)


@dataclass
class ReplayState:
    """可续跑的回放状态（检查点就是它的 JSON 形态）。"""

    last_day: date | None = None
    days_done: int = 0
    rounds: list[PlanRound] = field(default_factory=list)
    stages: dict[str, StageDebounceState] = field(default_factory=dict)
    previous: dict[str, tuple[str, str]] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)

    def bump(self, key: str, n: int = 1) -> None:
        self.counters[key] = self.counters.get(key, 0) + n


@dataclass(frozen=True)
class ReplayResult:
    """回放结果：回合 + 统计 + 明确的降级计数。"""

    days: int
    days_skipped: int
    plans: int
    rounds: tuple[PlanRound, ...]
    stats: Mapping[str, Any]
    counters: Mapping[str, int]
    truncated: bool = False
    checkpoint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "days": self.days,
            "days_skipped": self.days_skipped,
            "plans": self.plans,
            "truncated": self.truncated,
            "checkpoint": self.checkpoint,
            "counters": dict(self.counters),
            "rounds": [_round_to_dict(row) for row in self.rounds],
            "stats": dict(self.stats),
        }


def _round_to_dict(row: PlanRound) -> dict[str, Any]:
    return {
        "code": row.code,
        "branch_id": row.branch_id,
        "scenario": row.scenario,
        "stage": row.stage,
        "action": row.action,
        "shares": row.shares,
        "entry_date": row.entry_date.isoformat() if row.entry_date else None,
        "entry_price": row.entry_price,
        "exit_date": row.exit_date.isoformat() if row.exit_date else None,
        "exit_price": row.exit_price,
        "exit_reason": row.exit_reason,
        "days_held": row.days_held,
        "gross_pnl": row.gross_pnl,
        "cost": row.cost,
        "net_pnl": row.net_pnl,
        "closed": row.closed,
        "note": row.note,
    }


def _round_from_dict(raw: Mapping[str, Any]) -> PlanRound:
    def _day(value: Any) -> date | None:
        return date.fromisoformat(value) if isinstance(value, str) and value else None

    return PlanRound(
        code=str(raw.get("code") or ""),
        branch_id=str(raw.get("branch_id") or ""),
        scenario=str(raw.get("scenario") or ""),
        stage=str(raw.get("stage") or ""),
        action=str(raw.get("action") or ""),
        shares=int(raw.get("shares") or 0),
        entry_date=_day(raw.get("entry_date")),
        entry_price=raw.get("entry_price"),
        exit_date=_day(raw.get("exit_date")),
        exit_price=raw.get("exit_price"),
        exit_reason=str(raw.get("exit_reason") or ""),
        days_held=int(raw.get("days_held") or 0),
        gross_pnl=float(raw.get("gross_pnl") or 0.0),
        cost=float(raw.get("cost") or 0.0),
        net_pnl=float(raw.get("net_pnl") or 0.0),
        closed=bool(raw.get("closed")),
        note=str(raw.get("note") or ""),
    )


def _stage_to_dict(state: StageDebounceState) -> dict[str, Any]:
    return {
        "stage": state.stage.value if state.stage else None,
        "pending_stage": state.pending_stage.value if state.pending_stage else None,
        "pending_days": state.pending_days,
        "as_of": state.as_of.isoformat() if state.as_of else None,
    }


def _stage_from_dict(raw: Mapping[str, Any]) -> StageDebounceState:
    from src.assistant.enums import Stage  # noqa: PLC0415 - 仅反序列化时需要

    def _stage(value: Any) -> Stage | None:
        if not isinstance(value, str) or not value:
            return None
        try:
            return Stage(value)
        except ValueError:
            return None

    as_of = raw.get("as_of")
    return StageDebounceState(
        stage=_stage(raw.get("stage")),
        pending_stage=_stage(raw.get("pending_stage")),
        pending_days=int(raw.get("pending_days") or 0),
        as_of=date.fromisoformat(as_of) if isinstance(as_of, str) and as_of else None,
    )


def save_state(state: ReplayState, path: str | Path) -> Path:
    """把检查点写成 JSON（原子替换，避免中断后拿到半个文件）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "last_day": state.last_day.isoformat() if state.last_day else None,
        "days_done": state.days_done,
        "counters": state.counters,
        "rounds": [_round_to_dict(row) for row in state.rounds],
        "stages": {code: _stage_to_dict(value) for code, value in state.stages.items()},
        "previous": {code: list(pair) for code, pair in state.previous.items()},
    }
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    tmp.replace(target)
    return target


def load_state(path: str | Path) -> ReplayState | None:
    """读检查点；坏文件按「没有检查点」处理（留日志，不静默丢数据）。"""
    source = Path(path)
    if not source.is_file():
        return None
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("回放检查点读不出来，按从头开始处理：%s", exc)
        return None
    if not isinstance(raw, dict):
        return None
    last = raw.get("last_day")
    return ReplayState(
        last_day=date.fromisoformat(last) if isinstance(last, str) and last else None,
        days_done=int(raw.get("days_done") or 0),
        rounds=[_round_from_dict(item) for item in raw.get("rounds") or [] if isinstance(item, dict)],
        stages={
            str(code): _stage_from_dict(value)
            for code, value in (raw.get("stages") or {}).items()
            if isinstance(value, dict)
        },
        previous={
            str(code): (str(pair[0]), str(pair[1]))
            for code, pair in (raw.get("previous") or {}).items()
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        },
        counters={str(k): int(v) for k, v in (raw.get("counters") or {}).items()},
    )


# ---------------------------------------------------------------------------
# 计划 → 回合入参
# ---------------------------------------------------------------------------
def _exit_levels(result: Any, entry_price: float) -> tuple[float | None, float | None]:
    """按当日关键价位给出场价：最近支撑作止损、最近阻力作止盈（§5.3 结构破坏口径）。"""
    supports = [lvl.price for lvl in result.key_levels if lvl.kind == "support" and lvl.price < entry_price]
    resistances = [
        lvl.price for lvl in result.key_levels if lvl.kind == "resistance" and lvl.price > entry_price
    ]
    return (max(supports) if supports else None, min(resistances) if resistances else None)


def _plan_rows(
    result: Any,
    day: date,
    *,
    take_profit_factor: float = 1.0,
    stop_loss_factor: float = 1.0,
) -> list[dict[str, Any]]:
    """把一个标的当日结论里的买入分支摊平成 ``simulate_rounds`` 的入参。

    出场系数只缩放**结构位到入场价的距离**，不换参照物：``2.0`` 的止盈＝入场价 +
    2 ×（最近阻力 − 入场价）。没有阻力/支撑时仍是 ``None``，不凭空造出场价。
    """
    rows: list[dict[str, Any]] = []
    for branch in result.plans:
        if branch.action not in _BUY_ACTIONS:
            continue
        entry = branch.trigger_price
        stop_loss, take_profit = (None, None)
        if isinstance(entry, (int, float)) and entry > 0:
            entry_price = float(entry)
            stop_loss, take_profit = _exit_levels(result, entry_price)
            if stop_loss is not None:
                stop_loss = entry_price - (entry_price - stop_loss) * stop_loss_factor
            if take_profit is not None:
                take_profit = entry_price + (take_profit - entry_price) * take_profit_factor
        rows.append(
            {
                "code": result.code,
                "branch_id": branch.branch_id,
                "date": day,
                "trigger_type": branch.trigger_type.value,
                "trigger_price": branch.trigger_price,
                "pct_change": branch.pct_change,
                "action": branch.action.value,
                "shares": branch.shares,
                "valid_days": branch.valid_days,
                "scenario": branch.scenario,
                "stage": result.stage_result.stage.value,
                "stop_loss": stop_loss,
                "take_profit": take_profit,
            }
        )
    return rows


def _to_cash_coords(
    rows: Iterable[Mapping[str, Any]],
    factors: Mapping[str, Mapping[date, float]],
    day: date,
) -> list[dict[str, Any]]:
    """把计划价位从**技术面坐标**（含分红前复权）换算到**现金坐标**（不复权）。

    只换算价格字段（``trigger_price`` / ``stop_loss`` / ``take_profit``），股数、有效期、
    动作、场景一概不动——换算的是「同一个价位在两套坐标下的数值」，不是改计划。

    因子取**下单当日**的 ``adj_close / raw_close``：成交发生在之后的交易日，若中间跨了
    除权日，换算后的价位会与当日真实价位有一点偏差（分红越大偏得越多）。这是双坐标
    必须付的代价，换来的是「除权日不再假跌破」，已在 ``not_modelled`` 写明。
    """
    out: list[dict[str, Any]] = []
    for row in rows:
        price_factor = (factors.get(str(row.get("code"))) or {}).get(day, 1.0)
        new = dict(row)
        if price_factor and price_factor != 1.0:
            for key in ("trigger_price", "stop_loss", "take_profit"):
                value = new.get(key)
                if isinstance(value, (int, float)) and value > 0:
                    new[key] = float(value) / price_factor
        out.append(new)
    return out


def _apply_entry_gate(
    plans: list[dict[str, Any]], market: MarketView | None, gate: str
) -> tuple[list[dict[str, Any]], int]:
    """入场硬门槛（**对照实验**）：``market_weak`` 在偏弱日不新开仓。

    只挡**建仓**，不碰止损止盈与出场逻辑——已持仓该止损还是止损。大盘档缺失或降级
    （``regime`` 为空）一律**不拦**：「没有数据」不等于「环境差」，与守卫链其它处的
    降级口径一致；把缺数据当偏弱会让回放早期的数据缺口变成人为的空仓期。
    """
    if gate == "off" or not plans:
        return plans, 0
    if market is None or market.regime != "偏弱":
        return plans, 0
    return [], len(plans)


#: B21 单笔名义本金。回放不建模组合资金约束，所以回撤/年化按「每笔固定 10 万名义」
#: 汇总，而不是真实资金曲线；初始资金取「最大并发持仓 × 10 万」，让回撤有一个可比的分母。
B21_NOTIONAL = 100_000.0
#: 年化换算用的交易日数（A 股约 244 日/年）
TRADING_DAYS_PER_YEAR = 244


def _notional_pnl(row: PlanRound, cost_bps: float, notional: float = B21_NOTIONAL) -> float:
    """把一笔已闭合回合折算成「固定名义本金」口径的净盈亏（双边成本照收）。"""
    if not row.closed or not row.entry_price or not row.exit_price or row.entry_price <= 0:
        return 0.0
    shares = notional / row.entry_price
    gross = (row.exit_price - row.entry_price) * shares
    cost = notional * cost_bps / 10_000.0 + row.exit_price * shares * cost_bps / 10_000.0
    return gross - cost


def _bucket_stats(pairs: Sequence[tuple[PlanRound, float]]) -> dict[str, Any]:
    """一组回合的 B21 基础统计；样本不足仍给计数，胜率/赔率照算但由调用方决定是否引用。

    空桶也返回**同构**的零值结构（``win_rate=None`` 表示「无样本」而不是 0%），
    否则账本模式下「有净值但没有闭合回合」会让调用方在取字段时炸掉。
    """
    if not pairs:
        return {
            "trades": 0,
            "wins": 0,
            "win_rate": None,
            "net_pnl": 0.0,
            "avg_pnl": 0.0,
            "payoff": None,
            "avg_days": None,
        }
    pnls = [pnl for _, pnl in pairs]
    wins = [pnl for pnl in pnls if pnl > 0]
    losses = [pnl for pnl in pnls if pnl < 0]
    avg_win = statistics.mean(wins) if wins else 0.0
    avg_loss = abs(statistics.mean(losses)) if losses else 0.0
    return {
        "trades": len(pnls),
        "wins": len(wins),
        "win_rate": round(len(wins) / len(pnls), 4),
        "net_pnl": round(sum(pnls), 2),
        "avg_pnl": round(statistics.mean(pnls), 2),
        "payoff": round(avg_win / avg_loss, 3) if avg_loss else None,
        "avg_days": round(statistics.mean([row.days_held for row, _ in pairs]), 1),
    }


def _b21_metrics(
    rounds: Sequence[PlanRound],
    bars_by_code: Mapping[str, Sequence[Bar]],
    days: Sequence[date],
    *,
    cost_bps: float,
    notional: float = B21_NOTIONAL,
    sector_by_code: Mapping[str, str] | None = None,
    equity_curve: Sequence[tuple[date, float]] | None = None,
) -> dict[str, Any]:
    """B21 必备指标：胜率 + 盈亏比 + 回撤 + 年化 + 分年/月/阶段/动作/试探仓。

    **两种口径，不能混着比**：

    - 缺省（``equity_curve=None``）：每笔固定 ``notional`` 名义本金，不建模资金耗尽与
      复利；初始资金取「最大并发持仓 × notional」，逐日按收盘价 mark-to-market。回撤与
      年化是「单笔等额名义」口径，不是真实组合资金收益率。
    - 给了 ``equity_curve``（组合账本模式）：直接用账本的真实净值曲线，盈亏取每笔
      ``net_pnl``（已含双边成本），初始资金是账本本金。这才是「50 万会变成多少」。
    """
    ledger_mode = equity_curve is not None
    closed = [row for row in rounds if row.closed]
    pairs = [
        (row, row.net_pnl if ledger_mode else _notional_pnl(row, cost_bps, notional))
        for row in closed
    ]
    basis = "ledger" if ledger_mode else "fixed_notional"
    if not pairs and not ledger_mode:
        return {
            "basis": basis,
            "notional": notional,
            "trades": 0,
            "note": "无闭合回合，不计算回撤/年化",
        }

    bars_close = {
        code: {bar.trade_date: bar.close for bar in bars}
        for code, bars in bars_by_code.items()
    }
    max_concurrent = 0
    for day in days:
        concurrent = sum(
            1
            for row, _ in pairs
            if row.entry_date and row.exit_date and row.entry_date <= day < row.exit_date
        )
        max_concurrent = max(max_concurrent, concurrent)

    if ledger_mode:
        equity = [(day, value) for day, value in equity_curve]
        capital = equity[0][1] if equity else 0.0
        final = equity[-1][1] if equity else capital
        total = final - capital
    else:
        capital = max(1, max_concurrent) * notional
        equity = []
        for day in days:
            realized = sum(pnl for row, pnl in pairs if row.exit_date and row.exit_date <= day)
            unrealized = 0.0
            for row, _ in pairs:
                if not (row.entry_date and row.exit_date and row.entry_date <= day < row.exit_date):
                    continue
                close = bars_close.get(row.code, {}).get(day)
                if close is None or not row.entry_price:
                    continue
                unrealized += (close - row.entry_price) * (notional / row.entry_price)
            equity.append((day, capital + realized + unrealized))
        total = sum(pnl for _, pnl in pairs)
        final = capital + total

    if not equity:
        return {"basis": basis, "trades": 0, "note": "无净值曲线，不计算回撤/年化"}

    peak = equity[0][1]
    max_dd = 0.0
    max_dd_day = equity[0][0]
    for day, value in equity:
        peak = max(peak, value)
        dd = value / peak - 1 if peak else 0.0
        if dd < max_dd:
            max_dd, max_dd_day = dd, day

    years = len(equity) / TRADING_DAYS_PER_YEAR if equity else 0.0
    cagr = (final / capital) ** (1 / years) - 1 if years > 0 and capital > 0 and final > 0 else None

    def group(key_fn) -> dict[str, dict[str, Any]]:
        buckets: dict[str, list[tuple[PlanRound, float]]] = {}
        for row, pnl in pairs:
            buckets.setdefault(key_fn(row), []).append((row, pnl))
        return {key: _bucket_stats(items) for key, items in sorted(buckets.items())}

    baseline = _bucket_stats(pairs)
    wins = [pnl for _, pnl in pairs if pnl > 0]
    losses = [pnl for _, pnl in pairs if pnl < 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    probe = [(row, pnl) for row, pnl in pairs if row.action == Action.PROBE.value]
    # 单笔收益率的分母：账本模式用初始资金（一笔占多少本金本来就随净值变），
    # 固定名义模式才用 notional。混用会把两个口径的「单笔收益」放在一起比。
    denom = capital if ledger_mode and capital else (notional or 1.0)
    return {
        "basis": basis,
        "note": (
            f"组合账本：初始资金 {capital:,.0f} 元，逐日按收盘价 mark-to-market，"
            f"含现金约束与一标的一仓；期末净值 {final:,.0f} 元"
            if ledger_mode
            else (
                f"每笔 {notional:,.0f} 元名义本金；初始资金 {capital:,.0f} 元"
                f"（最大并发 {max_concurrent} 笔）；逐日收盘 mark-to-market；"
                "不建模资金耗尽、复利与仓位上限"
            )
        ),
        "notional": None if ledger_mode else notional,
        "capital": round(capital, 2),
        "max_concurrent": max_concurrent,
        "trades": baseline["trades"],
        "win_rate": baseline["win_rate"],
        "payoff": baseline["payoff"],
        "profit_factor": round(gross_profit / gross_loss, 3) if gross_loss else None,
        "net_pnl": baseline["net_pnl"],
        "avg_pnl": baseline["avg_pnl"],
        "avg_return_pct": round(baseline["avg_pnl"] / denom, 4),
        "std_return_pct": round(
            statistics.pstdev([pnl / denom for _, pnl in pairs]), 4
        )
        if len(pairs) > 1
        else 0.0,
        "avg_days": baseline["avg_days"],
        "final_equity": round(final, 2),
        "total_return_pct": round(total / capital, 4),
        "annualized_return_pct": round(cagr, 4) if cagr is not None else None,
        "max_drawdown_pct": round(max_dd, 4),
        "max_drawdown_day": max_dd_day.isoformat(),
        "max_drawdown_amount": round(max_dd * (peak if peak else capital), 2),
        "by_year": group(lambda row: row.exit_date.strftime("%Y") if row.exit_date else "未知"),
        "by_month": group(
            lambda row: row.exit_date.strftime("%Y-%m") if row.exit_date else "未知"
        ),
        "by_stage": group(lambda row: row.stage or "未知"),
        "by_action": group(lambda row: row.action or "未知"),
        "by_code": group(lambda row: row.code),
        "by_sector": group(
            lambda row: (sector_by_code or {}).get(row.code, "未映射")
        ),
        "probe": _bucket_stats(probe),
    }


def _health_metrics(
    advice_series: Mapping[str, Sequence[tuple[date, str]]],
    stage_series: Mapping[str, Sequence[tuple[date, str]]],
    gate_hits: Counter,
    gate_buy_rewrites: int,
    days: Sequence[date],
    *,
    flip_cap: float,
    stage_cap: int,
    watch_cap: int = 20,
    rewrite_cap: float = 0.30,
    position_tracking: bool = False,
) -> dict[str, Any]:
    """链路健康度五项（需求 §9.4.2）：动作分布 / 改写归因 / 翻转率 / 阶段切换 / 连续观望。

    ``position_tracking`` 是「守卫链是否真的看到持仓」的开关：固定持仓视图的回放里
    `持有/减仓/清仓` 恒为 0，「连续观望」必然等于区间长度，这一项只能标不适用；
    账本模式把成交回写了持仓，五项才全部可判。
    """
    counts: Counter = Counter()
    for series in advice_series.values():
        for _, advice in series:
            counts[advice] += 1
    total = sum(counts.values())
    distribution = {
        key: {"count": value, "pct": round(value / total, 4)}
        for key, value in sorted(counts.items())
    } if total else {}
    hold_watch = (counts.get(Action.HOLD.value, 0) + counts.get(Action.WATCH.value, 0)) / total \
        if total else 0.0
    buy_side = (counts.get(Action.ADD.value, 0) + counts.get(Action.WAIT_BUY.value, 0)) / total \
        if total else 0.0

    flip_rates: list[float] = []
    for series in advice_series.values():
        values = [advice for _, advice in series]
        if len(values) < 2:
            continue
        flips = sum(1 for i in range(1, len(values)) if values[i] != values[i - 1])
        flip_rates.append(flips / (len(values) - 1))
    flip_median = round(statistics.median(flip_rates), 4) if flip_rates else None
    flip_mean = round(statistics.mean(flip_rates), 4) if flip_rates else None

    years = len(days) / TRADING_DAYS_PER_YEAR if days else 0.0
    switches: list[float] = []
    transitions: list[float] = []
    for series in stage_series.values():
        values = [stage for _, stage in series]
        if len(values) < 2 or years <= 0:
            continue
        changes = sum(1 for i in range(1, len(values)) if values[i] != values[i - 1])
        switches.append(changes / years)
        # 附加观察：把 S5（无结构）当中转站合并掉，只数「方向性阶段」之间的转换。
        # S1→S5→S1 是一次「短暂离开又回来」，逐次口径记 2 次切换，合并后记 0 次；
        # S1→S5→S3 是一次真正的多转空，逐次记 2 次，合并后记 1 次。
        core = [stage for stage in values if stage != Stage.S5.value]
        core_changes = sum(1 for i in range(1, len(core)) if core[i] != core[i - 1])
        transitions.append(core_changes / years)
    switch_median = round(statistics.median(switches), 2) if switches else None
    switch_max = round(max(switches), 2) if switches else None
    core_median = round(statistics.median(transitions), 2) if transitions else None
    core_max = round(max(transitions), 2) if transitions else None

    watch_values = {Action.WATCH.value, Action.WAIT_BUY.value, Action.WAIT_SELL.value}
    streaks: list[int] = []
    for series in advice_series.values():
        longest = current = 0
        for _, advice in series:
            if advice in watch_values:
                current += 1
                longest = max(longest, current)
            else:
                current = 0
        streaks.append(longest)

    gate_total = sum(gate_hits.values())
    # 「S3 禁止买入」与「S5 只允许持有/观望」是需求 §5.14.5 明文规定的**绝对**规则，
    # 需求 §9.4.2 自己写了「S3/S5 的买入类改写应占绝大多数」——所以它们的占比高是
    # 设计要求，不是「某规则独大 = 与评分表冲突」。判据因此只看**其余规则**的合计占比：
    # 若 S1/S2/S4 这些「有条件允许」的阶段被大量改写，才说明有规则在越权。
    structural = {
        RuleId.S3_NO_BUY.value,
        RuleId.S5_NO_STRUCTURE.value,
    }
    structural_hits = sum(count for key, count in gate_hits.items() if key in structural)
    other_hits = gate_total - structural_hits
    dominant = max(gate_hits.items(), key=lambda kv: kv[1]) if gate_hits else None
    rewrite = {
        "total": gate_total,
        "by_rule": {
            key: {"count": value, "share": round(value / gate_total, 4)}
            for key, value in sorted(gate_hits.items())
        } if gate_total else {},
        "buy_rewrites": gate_buy_rewrites,
        "buy_rewrite_share": round(gate_buy_rewrites / gate_total, 4) if gate_total else 0.0,
        # 通过判据：绝对规则（S3/S5）之外的改写合计占比
        "structural_rules": sorted(structural),
        "structural_share": round(structural_hits / gate_total, 4) if gate_total else 0.0,
        "other_rules_share": round(other_hits / gate_total, 4) if gate_total else 0.0,
        # 诊断读数：占比最高的单条规则。需求 §9.4.2 原判据「单一规则 ≤30%」与同格的
        # 「S3/S5 应占绝大多数」互斥（S5 一家就 93–100%），保留此数只作观察。
        "dominant_rule": dominant[0] if dominant else None,
        "single_rule_share": (
            round(dominant[1] / gate_total, 4) if gate_total and dominant else 0.0
        ),
        "single_rule_basis": "diagnostic",
    }
    watch_max = max(streaks) if streaks else None
    # 固定持仓视图下回放从不把成交回写持仓，守卫链永远看到「未持仓」：持有/减仓/清仓
    # 恒 0，「连续观望」必然等于整个区间长度。那一项不能当策略真的连续观望了 460 天，
    # 只能标不适用；账本模式把成交回写了持仓，这一项才成为真指标。
    # 通过判据用**方向性转换**（合并 S5 中转），不是逐次切换。理由见 D-42：
    # 这道线（需求 §5.4 第③条）的目的是检测「策略反复改主意」导致的塌缩，而 S5 是
    # 「判不出来」的兜底态，不是一种方向判断。S1→S5→S1 语义上是「犹豫了一下又回到原
    # 判断」，不是改主意；按逐次计会把它记成 2 次切换，把「犹豫」当成「转向」。
    # 逐次数字仍保留在 stage_switch_per_year 里作诊断读数，不参与判定。
    #
    # 改写归因同理（D-43）：需求 §9.4.2 原判据「单一规则 ≤30%」与同格的「S3/S5 应占
    # 绝大多数」互斥，实测 S5 一家 93–100%，该判据恒假。改为只看绝对规则之外的改写占比。
    # 连续观望（D-46，2026-12-01 用户裁决）：从硬判据降为诊断读数。
    # 需求 §9.4.2 那一行原文是「≤20 个交易日｜超线 → 检查是否被 S5 或阶段门长期压死」——
    # 后半句是**触发排查**的诊断动作，不是「策略必须每 20 天有动作」。实测中位 214–460 日、
    # 6/6 越线，460 等于整个区间；这不是「稍微超线」，而是这条为高换手策略定的线与
    # 「中长期分红股、等结构买点」的形态根本不匹配。为过线只能把策略改成频繁交易，
    # 那才是真的伤害被测量的对象。
    # **塌缩仍有硬判据在抓**：§5.4 三道反向校验——① 连续 3 日观望已在 action_distribution
    # （观望/持有占比 ≤85% 且 buy_side>0）；② 翻转率 ≤25% 在 flip_rate；③ 阶段切换
    # ≤8 次/年在 stage_switch（方向性转换口径）。实测翻转率仅 2.4%–10.1% 全过，说明
    # 阶段切换并没有传导成 advice 卡死。这里只降级一项，其余四项硬判据全部保留。
    checks = {
        "action_distribution": bool(total and hold_watch <= 0.85 and buy_side > 0),
        "flip_rate": flip_median is None or flip_median <= flip_cap,
        "stage_switch": core_median is None or core_median <= stage_cap,
        "rewrite_conflict": (
            rewrite["other_rules_share"] <= rewrite_cap if gate_total else None
        ),
    }
    applicable = {key: value for key, value in checks.items() if value is not None}
    notes = (
        [
            "账本模式已把成交回写持仓，持有/减仓/清仓与连续观望都是真实序列；",
            "买入类仍无法区分正式建仓与试探仓的占比（动作分布按 advice 七档统计）。",
        ]
        if position_tracking
        else [
            "回放不把模拟成交回写持仓：advice 始终是未持仓视角，持有/减仓/清仓恒 0；",
            "买入类只能用「等待买点」近似，无法区分正式建仓与试探；",
            "「连续观望」因此不适用，已标为 null 而不是 460 天。",
        ]
    )
    return {
        "available": total > 0,
        "position_tracking": position_tracking,
        "notes": notes,
        "trading_years": round(years, 3),
        "action_distribution": distribution,
        "hold_plus_watch_pct": round(hold_watch, 4),
        "buy_side_pct": round(buy_side, 4),
        "flip_rate": {"median": flip_median, "mean": flip_mean, "cap": flip_cap},
        "stage_switch_per_year": {
            "median": switch_median,
            "max": switch_max,
            "cap": stage_cap,
            "basis": "diagnostic",
            "note": "诊断读数：逐次计数（含经 S5 往返）。不参与通过判定，"
                    "与方向性转换的差额说明有多少切换是「犹豫后回到原判断」",
        },
        "stage_core_transition_per_year": {
            "median": core_median,
            "max": core_max,
            "cap": stage_cap,
            "basis": "checks",
            "note": "通过判据：把 S5（无结构）当中转站合并后只数方向性转换；"
                    "需求 §5.4 第③条「阶段切换 ≤8 次/年」按此口径判定",
        },
        "max_watch_days": {
            "max": watch_max,
            "median": round(statistics.median(streaks), 1) if streaks else None,
            "cap": watch_cap,
            "applicable": position_tracking,
            "basis": "diagnostic",
            "note": "诊断读数，不参与通过判定（D-46）：需求 §9.4.2 原文是「超线 → 检查是否"
                    "被 S5 或阶段门长期压死」的排查动作。实测中位 214–460 日 vs 20 日线差一个"
                    "数量级，为高换手策略定的线与中长期等买点形态不匹配。塌缩仍由 §5.4 三道"
                    "反向校验（action_distribution / flip_rate / stage_switch）硬判据抓。",
            "reason": None if position_tracking else "回放不跟踪持仓，连续观望必然等于区间长度",
        },
        "rewrite_attribution": rewrite,
        "checks": checks,
        "all_passed": all(applicable.values()),
    }


def _drop_overlaps(rounds: Iterable[PlanRound], taken: list[PlanRound]) -> tuple[list[PlanRound], int]:
    """**同一标的**已有未平仓回合时，后面的触发不再建仓（组合层约束的保守近似）。

    返回 ``(可接受的新回合, 被跳过的条数)``。按入场日排序，逐条与**该标的**已接受的回合
    比较时间区间，重叠即判「当时已有持仓」，不重复计一次暴露。

    注意必须按 ``code`` 分组：不同标的各占各的仓位，早年实现漏了这个过滤，
    结果一只标的的持仓会把整个组合的后续入场全部挡掉（10 只 × 460 天只成交 10 笔）。
    """
    accepted: list[PlanRound] = []
    dropped = 0
    for row in sorted(rounds, key=lambda r: (r.entry_date or date.max)):
        if row.entry_date is None:  # 未触发/卖出分支：不影响仓位，原样保留
            accepted.append(row)
            continue
        same_code = [other for other in list(taken) + accepted if other.code == row.code]
        busy = any(
            other.entry_date
            and other.closed
            and other.exit_date
            and other.entry_date <= row.entry_date <= other.exit_date
            for other in same_code
        ) or any(
            other.entry_date and not other.closed and other.entry_date <= row.entry_date
            for other in same_code
        )
        if busy:
            dropped += 1
            continue
        accepted.append(row)
    return accepted, dropped


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def replay(
    *,
    days: Sequence[date],
    bars_by_code: Mapping[str, Sequence[Bar]],
    config: ReplayConfig | None = None,
    market_by_day: Mapping[date, MarketView] | None = None,
    dividend_events: Mapping[str, Sequence[DividendEvent]] | None = None,
    sector_by_code: Mapping[str, str] | None = None,
    sector_bars_by_name: Mapping[str, Sequence[Bar]] | None = None,
    sector_code_by_name: Mapping[str, str] | None = None,
    index_bars: Sequence[Bar] | None = None,
    valuations_by_code: Mapping[str, Sequence[ValuationRow]] | None = None,
    fundamentals_by_code: Mapping[str, Sequence[FundamentalReport]] | None = None,
    state: ReplayState | None = None,
    checkpoint_path: str | Path | None = None,
) -> ReplayResult:
    """在给定交易日上逐日回放守卫链并模拟回合。

    ``days`` 由调用方给（交易日历或库内 K 线日期都行），模块不自己猜；``bars_by_code``
    是**完整历史**（守卫链每天自己截到 T，模拟阶段要用 T 之后的行情）。
    传入 ``state`` 可续跑；给 ``checkpoint_path`` 会按 ``checkpoint_every`` 落盘。

    ``dividend_events`` 只在 ``config.adjust == "total_return"`` 时生效：把不复权序列
    折算成含分红序列（前复权），这样「除权日掉价」不再被当成下跌，股息也不会漏算。

    ``sector_by_code`` / ``sector_bars_by_name`` 把板块层接进回放：前者是「代码 → 板块名」，
    后者是「板块名 → 板块指数日线」。给了之后每天按 ≤T 的板块序列复算三档与 rs_t，
    评分里的 ``sector_adj_up/down`` 与风险里的 SEC-1 才真正会动——在此之前板块分恒为 0。
    ``index_bars`` 只用于算「大盘当日涨跌」（rs_t 的减项），缺省时退回 ``market_by_day``
    的涨跌幅（M1 档算不出来、没进字典的日子就没有减项）。

    ``valuations_by_code`` 是 L1 估值行（PE/PB + 当日分位），``dividend_events`` 同时兼作
    分红事实的输入（连续年数 / 是否中断 / 股息率）；两者合起来填 ``ValuationView``，
    ``w_valuation``/``w_dividend`` 与 DIV-1/2/3 才不再是空转。分位在落库时已按
    「只用 ≤该日的样本」算好，回放按日期取最近一条，**不做前视**。
    """
    cfg = config or ReplayConfig()
    work = state or ReplayState()
    ordered = sorted({day for day in days})
    codes = sorted({code for code, bars in bars_by_code.items() if bars})
    if not codes:
        raise ValueError("没有可用 K 线，无法回放")

    history: dict[str, list[Bar]] = {
        code: sorted(bars_by_code[code], key=lambda bar: bar.trade_date) for code in codes
    }
    #: 不复权原始序列：账本结算、现金、市值、派息全部只认这一份。
    #: **必须是浅拷贝**：下面把 ``history[code]`` 换成复权序列时改的是同一个 dict，
    #: 直接赋值会让两套坐标指到同一个 list，账本就会拿复权价扣现金（这个坑踩过）
    raw_history: dict[str, list[Bar]] = dict(history)
    #: 双坐标换算因子 ``adj_close / raw_close``（按标的、按交易日）：
    #: 技术面用含分红序列、现金用原始价，两套坐标的桥就这两个用途——
    #: ① 计划价位从技术面坐标换算到现金坐标（挂单前）；② 持仓成本换算到技术面坐标（喂守卫链）。
    coord_factor: dict[str, dict[date, float]] = {}
    #: 不复权收盘价索引：股息率的分母、以及任何「现金数 ÷ 价格」的比值都要用它
    raw_close_index: dict[str, dict[date, float]] = {}
    dividend_applied = dividend_skipped = dividend_missing = 0
    dividend_cash = 0.0
    if cfg.adjust == "total_return" and cfg.portfolio_mode != "ledger":
        events_map = dividend_events or {}
        for code in codes:
            events = list(events_map.get(code) or ())
            if not events:
                dividend_missing += 1
                continue
            outcome = apply_total_return(history[code], events, tax_rate=cfg.dividend_tax_rate)
            history[code] = list(outcome.bars)
            dividend_applied += outcome.applied
            dividend_skipped += outcome.skipped
            dividend_cash += outcome.cash_per_share
    elif cfg.adjust == "total_return":
        # **双坐标（D-45）**：账本按不复权价结算（前复权价与固定现金不在同一坐标系，
        # 用它扣现金会把净值系统性算低），但技术面必须用含分红序列——否则除权日的
        # 跳空会被当成「跌破」，MA 与结构位也会被一次分红永久压低。
        # 以前这里是「账本模式下技术面也退回原始价」，代价是除权日出现假跌破；现补齐。
        events_map = dividend_events or {}
        for code in codes:
            events = list(events_map.get(code) or ())
            if not events:
                dividend_missing += 1
                continue
            outcome = apply_total_return(raw_history[code], events, tax_rate=cfg.dividend_tax_rate)
            adjusted = list(outcome.bars)
            history[code] = adjusted
            dividend_applied += outcome.applied
            dividend_skipped += outcome.skipped
            dividend_cash += outcome.cash_per_share
            coord_factor[code] = {
                raw.trade_date: (adj.close / raw.close if raw.close else 1.0)
                for raw, adj in zip(raw_history[code], adjusted)
            }
            raw_close_index[code] = {bar.trade_date: bar.close for bar in raw_history[code]}
    calc_version = RuleFingerprint(param_hash=cfg.params.param_hash).calc_version()
    if cfg.adjust == "total_return":
        work.bump("dividend_events_applied", dividend_applied)
        work.bump("dividend_events_skipped", dividend_skipped)
        work.bump("dividend_codes_without_events", dividend_missing)

    # ---- 板块层：一次建索引，避免每天重扫整段板块历史 -------------------
    sector_map = {
        str(code): str(name) for code, name in (sector_by_code or {}).items() if name
    }
    sector_codes = {str(name): str(code) for name, code in (sector_code_by_name or {}).items()}
    series_by_name: dict[str, SectorSeries] = {}
    for name, bars in (sector_bars_by_name or {}).items():
        if bars:
            series_by_name[str(name)] = SectorSeries.build(
                str(name), sector_codes.get(str(name), ""), bars
            )
    series_of_code = {
        code: series_by_name[name] for code, name in sector_map.items() if name in series_by_name
    }
    sector_layer = bool(sector_map)
    if index_bars:
        # rs_t 的减项用指数**原始日线**算：不依赖 M1 档位算得出来（档位落在缓冲带时
        # market_by_day 里那天是缺的，但「大盘涨跌」仍然有值，SEC-1 不该因此断档）
        index_pct = _pct_by_day(sorted(index_bars, key=lambda bar: bar.trade_date))
    else:
        index_pct = {day: view.pct_change for day, view in (market_by_day or {}).items()}
    sector_view_cache: dict[tuple[str, date], SectorView | None] = {}

    # ---- 估值与分红事实：按日期建索引，每天只做一次 bisect ----------------
    valuation_series: dict[str, tuple[tuple[date, ...], tuple[ValuationRow, ...]]] = {}
    for code, rows in (valuations_by_code or {}).items():
        # 变量名别用 ordered：外层 ordered 是回放交易日列表，覆盖了会让循环拿到估值行
        series_rows = tuple(sorted(rows, key=lambda row: row.trade_date))
        if series_rows:
            valuation_series[code] = (
                tuple(row.trade_date for row in series_rows),
                series_rows,
            )
    events_by_code = {code: tuple(items) for code, items in (dividend_events or {}).items()}
    reports_by_code = {
        code: tuple(sorted(items, key=lambda item: item.report_date, reverse=True))
        for code, items in (fundamentals_by_code or {}).items()
        if items
    }
    # 股息率分位用**不复权**的原始 K 线算：复权因子会把早期价格整体压低，
    # 股息率水平随之虚高，分位（相对排序）也会被季节性的除权节奏带偏
    yield_pct_by_code: dict[str, dict[date, float]] = {}
    for code in codes:
        series = yield_series(bars_by_code.get(code) or (), events_by_code.get(code, ()))
        if series:
            yield_pct_by_code[code] = yield_percentile_series(series)

    processed = 0
    plans_total = 0
    truncated = False
    #: 链路健康度要逐日建议/阶段序列；断点续跑没有历史序列，只能如实标不可用
    advice_series: dict[str, list[tuple[date, str]]] = {}
    stage_series: dict[str, list[tuple[date, str]]] = {}
    gate_hits: Counter = Counter()
    gate_buy_rewrites = 0
    resumed = bool(work.rounds) or work.last_day is not None
    #: 账本模式：逐日推进的真实持仓与现金；``off`` 时整个流程与改动前一致
    ledger: PortfolioLedger | None = None
    if cfg.portfolio_mode == "ledger":
        if resumed:
            # 账本状态不在 ReplayState 里，续跑会静默丢掉持仓与现金
            raise ValueError("账本模式不支持断点续跑（checkpoint），请一次性跑完")
        ledger = PortfolioLedger(
            capital=float(cfg.initial_capital or cfg.portfolio.total_capital),
            round_config=cfg.round_config,
            dividend_events=dividend_events or {},
            dividend_tax_rate=cfg.dividend_tax_rate,
            trim_once=cfg.sell_trim_once,
        )
    closes_by_day: dict[date, dict[str, float]] = {}
    last_close: dict[str, float] = {}
    if ledger is not None:
        # 市值与净值只能按**不复权价**算：复权价锚在最新价，拿它乘股数得到的不是钱
        for code in codes:
            for bar in raw_history[code]:
                closes_by_day.setdefault(bar.trade_date, {})[code] = bar.close

    for position, day in enumerate(ordered):
        if work.last_day is not None and day <= work.last_day:
            continue
        if cfg.max_days is not None and processed >= cfg.max_days:
            truncated = True
            break

        day_closes = closes_by_day.get(day, {})
        if ledger is not None:
            # 停牌标的当日没有 bar：沿用最近一次收盘价估值，不用成本价冒充市价
            last_close.update(day_closes)
            # 先用今日 K 线结算存量仓与挂单，再让守卫链看到更新后的持仓——
            # 顺序反了就会拿昨天的持仓帮今天做决策，等价于前视一个交易日的仓位状态
            ledger.begin_day(day)
            ledger.settle(day, raw_history)
            # 止损优先，其次才是主动减仓；两者都在买入判定之前，卖出的钱当天可以再买
            # （A 股当日卖出资金可用不可取，这里按可用处理，已在 not_modelled 注明）
            ledger.execute_sells(day, raw_history)
            ledger.fill(day, raw_history)
            day_portfolio = ledger.portfolio_view(last_close)
        else:
            day_portfolio = cfg.portfolio

        day_plans: list[dict[str, Any]] = []
        ran = 0
        for code in codes:
            bars = history[code]
            upto = [bar for bar in bars if bar.trade_date <= day]
            if len(upto) < cfg.min_bars:
                work.bump("skipped_insufficient_bars")
                continue
            if upto[-1].trade_date != day:
                # T 日 K 线还没出（停牌/数据滞后）：不拿旧结论冒充当日结论
                work.bump("skipped_stale_bars")
                continue
            window = upto[-cfg.lookback_bars :]
            # 双坐标下的当日复权因子：技术面序列 × 它 = 现金价；只在账本模式才会 != 1
            factor = (coord_factor.get(code) or {}).get(day, 1.0)
            # 股息率 = 每股现金分红 ÷ 收盘价，分子是现金、分母也必须是现金价
            raw_close = window[-1].close
            if coord_factor:
                raw_close = (raw_close_index.get(code) or {}).get(day, raw_close)
            trend, advice = work.previous.get(code, ("", ""))
            valuation_row: ValuationRow | None = None
            series_meta = valuation_series.get(code)
            if series_meta is not None:
                idx = bisect_right(series_meta[0], day) - 1
                if idx >= 0:
                    valuation_row = series_meta[1][idx]
            view = StockView(
                code=code,
                name=code,
                bars=window,
                position=(
                    # 成本是不复权的现金数，而 window 的收盘价是复权价：不换算的话
                    # 浮盈会被累计分红因子系统性抬高（2 年 10% 股息就是 +10pp 的假浮盈）
                    ledger.position_view(code, day, factor=factor)
                    if ledger is not None
                    else cfg.position(code, window[-1].close)
                ),
                source_tag=cfg.source_tag,
                valuation=valuation_view(
                    [valuation_row] if valuation_row is not None else [],
                    events_by_code.get(code, ()),
                    day,
                    raw_close,
                    yield_percentile=yield_pct_by_code.get(code, {}).get(day),
                ),
                fundamental=fundamental_view_from_reports(reports_by_code.get(code, ()), day),
            )
            sector: SectorView | None = None
            series = series_of_code.get(code)
            if series is not None:
                key = (series.name, day)
                if key not in sector_view_cache:
                    sector_view_cache[key] = sector_view_for_day(series, day, index_pct)
                sector = sector_view_cache[key]
            if sector_layer or series_by_name:
                if sector is None:
                    work.bump("sector_missing_code_days")
                else:
                    work.bump("sector_view_days")
                    if sector.degraded:
                        work.bump("sector_degraded_days")
                    if sector.rs_t is None:
                        work.bump("sector_rs_missing_days")
                    if sector.strength == STRENGTH_STRONG:
                        work.bump("sector_strong_days")
                    elif sector.strength == STRENGTH_WEAK:
                        work.bump("sector_weak_days")
            outcome = run_guard_chain(
                GuardChainInput(
                    view=view,
                    portfolio=day_portfolio,
                    params=cfg.params,
                    calc_version=calc_version,
                    generated_at=datetime.combine(day, _GENERATED_AT),
                    market=(market_by_day or {}).get(day),
                    # 板块区没接入时保持「只注记」的老行为；接入后按真实映射标，
                    # 没映射上才出 SEC-3「映射失败」（与实盘 pipeline 同一条口径）
                    sector=sector,
                    sector_mapped=True if not sector_layer else code in sector_map,
                    expected_data_date=day,
                    trading_days=ordered[: position + 1],
                    stage_state=work.stages.get(code, StageDebounceState()),
                    previous_trend=trend or None,
                    previous_advice=Action(advice) if advice else None,
                )
            )
            work.stages[code] = outcome.stage_state
            work.previous[code] = (
                outcome.result.conclusion.trend,
                outcome.result.conclusion.advice.value if outcome.result.conclusion.advice else "",
            )
            work.bump("guard_runs")
            ran += 1
            advice = getattr(outcome.result.conclusion, "advice", None)
            if advice is not None:
                advice_series.setdefault(code, []).append((day, advice.value))
                if (
                    ledger is not None
                    and cfg.sell_writeback != "off"
                    and advice in (Action.TRIM, Action.CLEAR)
                ):
                    # 建议是收盘后得出的，最早次日开盘成交；挂不上（没持仓）只计数
                    ledger.queue_sell(
                        day,
                        code,
                        "advice_clear" if advice is Action.CLEAR else "advice_trim",
                    )
            stage_series.setdefault(code, []).append(
                (day, outcome.result.stage_result.stage.value)
            )
            hit = getattr(outcome.result.conclusion, "stage_gate_hit", None)
            if hit is not None:
                gate_hits[hit.rule_id.value] += 1
                if hit.stage in (Stage.S3, Stage.S5) and hit.candidate in BUY_SIDE:
                    gate_buy_rewrites += 1
            day_plans.extend(
                _plan_rows(
                    outcome.result,
                    day,
                    take_profit_factor=cfg.take_profit_factor,
                    stop_loss_factor=cfg.stop_loss_factor,
                )
            )

        if ran and not (market_by_day or {}).get(day):
            # 只统计「真正跑过守卫链」的日子：没跑成的日子不算大盘缺失
            work.bump("market_missing_days")
        if not ran:
            work.bump("skipped_days")

        if day_plans:
            # 门槛前的计划数照记：对照组与实验组「生成了多少计划」必须可比，
            # 被门槛挡掉多少单独进 gated_plans
            plans_total += len(day_plans)
            kept, blocked = _apply_entry_gate(
                day_plans, (market_by_day or {}).get(day), cfg.entry_gate
            )
            if blocked:
                work.bump("gated_plans", blocked)
            day_plans = kept

        if day_plans:
            if ledger is not None:
                # 账本模式：把计划挂成条件单，成交与出场都由账本在后续交易日推进，
                # 这里不做前瞻模拟——否则同一笔会被「模拟一遍 + 账本再走一遍」算两次
                if coord_factor:
                    # 计划价位来自复权序列，账本按不复权价成交：不换算就是拿「复权价 10 元」
                    # 去撮合「真实价 12 元」，要么永不成交，要么在错误的价位成交
                    day_plans = _to_cash_coords(day_plans, coord_factor, day)
                ledger.place(day, day_plans)
                missing = sum(1 for plan in day_plans if plan.get("stop_loss") is None)
                if missing:
                    work.bump("exit_rules_missing", missing)
            else:
                simulated = simulate_rounds(day_plans, history, config=cfg.round_config)
                accepted, dropped = _drop_overlaps(simulated, work.rounds)
                if dropped:
                    work.bump("overlap_skipped", dropped)
                work.rounds.extend(accepted)
                missing = sum(1 for plan in day_plans if plan.get("stop_loss") is None)
                if missing:
                    work.bump("exit_rules_missing", missing)

        if ledger is not None:
            ledger.mark(day, last_close)

        if ran:
            processed += 1  # 一个标的都没跑成的日子不算「已回放」，但仍要推进 last_day 以便续跑
        work.days_done += 1
        work.last_day = day
        if checkpoint_path and processed % max(1, cfg.checkpoint_every) == 0:
            save_state(work, checkpoint_path)
        if cfg.progress_every and processed % cfg.progress_every == 0:
            logger.info(
                "回放进度：%s（第 %d 个交易日），累计计划 %d 条、回合 %d 个",
                day.isoformat(),
                processed,
                plans_total,
                len(work.rounds),
            )

    if ledger is not None:
        # 账本模式的回合由账本自己累积（成交→出场），不回写 work.rounds 会拿到空列表
        work.rounds = list(ledger.rounds)
    checkpoint = str(save_state(work, checkpoint_path)) if checkpoint_path else ""
    stats = summarize_rounds(work.rounds, config=cfg.round_config)
    # 把「未触发」从「未平仓」里拆出来：前者根本没建仓，混在一起会让 open 数字失真
    untriggered = sum(1 for row in work.rounds if row.entry_date is None)
    stats["triggered"] = len(work.rounds) - untriggered
    stats["untriggered"] = untriggered
    stats["open_positions"] = len(work.rounds) - int(stats["closed"]) - untriggered
    modeled = list(stats.get("not_modelled") or [])
    if cfg.adjust == "total_return" or ledger is not None:
        # 分红一旦进模型，就必须把「已建模」的和「仍未建模」的分开说清楚：
        # 不做这一步，报告会继续挂着「分红再投未建模」，与结果自相矛盾。
        modeled = [item for item in modeled if not item.startswith("分红再投")]
        if ledger is not None:
            modeled.append(
                "账本按不复权价结算：分红在除权日按持仓股数派现"
                f"（税率 {cfg.dividend_tax_rate:.0%}），送股/转增按比例增加股数"
            )
        elif cfg.dividend_tax_rate > 0:
            modeled.append(
                f"分红按除权日再投、按 {cfg.dividend_tax_rate:.0%} 红利税一次性扣除"
                "（实际按持有期差别化：≤1 月 20%、1 月–1 年 10%、>1 年免征）"
            )
        else:
            modeled.append("分红按除权日再投、税前全额（未计红利税，高估股息收益）")
        if dividend_skipped:
            modeled.append(f"{dividend_skipped} 次除权事件因缺前一交易日 K 线未能折算")
        if dividend_missing:
            modeled.append(f"{dividend_missing} 只标的没有分红事件记录（按无分红处理，可能低估）")
    if sector_layer:
        unmapped = sorted(set(codes) - set(sector_map))
        modeled.append(
            "板块当日涨跌幅由板块指数序列自算（实盘用板块一览的当日涨跌幅），两者可能有尾差"
        )
        modeled.append(
            "板块 2×2 阈值（20 日线 / 5 日斜率 / 0.5% 缓冲带）用默认值，尚未进参数注册表"
        )
        if unmapped:
            modeled.append(
                f"{len(unmapped)} 只未映射到板块，板块分恒 0：{', '.join(unmapped)}"
            )
    if valuation_series or events_by_code:
        modeled.append(
            "估值分位按 ≤T 的样本滚动计算（样本 <500 根不给分位）；PE≤0/PB≤0 不参与分位"
        )
        modeled.append("股息率为税前 TTM（近 365 天每股现金分红 ÷ 收盘价），未扣红利税")
    stats["sector"] = {
        "enabled": sector_layer,
        "mapped_codes": len(set(codes) & set(sector_map)),
        "unmapped_codes": sorted(set(codes) - set(sector_map)) if sector_layer else [],
        "sectors": sorted(series_by_name) if sector_layer else [],
        # 序列覆盖随数据补齐会变，而 calc_version 不会：不记下来，同一版本号的两次回放
        # 结果对不上时无从判断是规则改了还是数据补了
        "series": {
            name: [len(series.bars), series.bars[0].trade_date.isoformat(),
                   series.bars[-1].trade_date.isoformat()]
            for name, series in sorted(series_by_name.items())
        } if sector_layer else {},
        "view_code_days": work.counters.get("sector_view_days", 0),
        "missing_code_days": work.counters.get("sector_missing_code_days", 0),
        "degraded_code_days": work.counters.get("sector_degraded_days", 0),
        "strong_code_days": work.counters.get("sector_strong_days", 0),
        "weak_code_days": work.counters.get("sector_weak_days", 0),
    }
    stats["valuation"] = {
        "codes_with_rows": sum(1 for code in codes if code in valuation_series),
        "codes_with_events": sum(1 for code in codes if events_by_code.get(code)),
        "codes_with_yield_pctile": sum(1 for code in codes if yield_pct_by_code.get(code)),
    }
    stats["fundamental"] = {
        "codes_with_reports": len(reports_by_code),
        "reports": sum(len(items) for items in reports_by_code.values()),
    }
    stats["not_modelled"] = modeled + (
        [
            "账本模式已建模现金约束与一标的一仓；仍不建模部分成交、涨跌停与停牌期价格",
            (
                "双坐标：技术面用含分红前复权序列，现金按不复权价结算；计划价位在下单日"
                "按 adj/raw 因子换算到现金价，跨除权日成交时换算价与当日真实价有偏差"
                if coord_factor
                else "价格只用不复权序列：除权日的跳空会进技术面（已知假跌破，见 coords）"
            ),
            (
                "卖出建议按次日开盘回写（清仓全平、减仓卖一半），停牌顺延、不顺延撤销"
                if cfg.sell_writeback != "off"
                else "守卫链的卖出类建议不回写成交，出场只认结构止损/止盈/最长持有"
            ),
            "卖出所得资金当日即可再买入（A 股实为可用不可取，此处按可用处理）",
        ]
        if ledger is not None
        else [
            "组合层资金曲线与「资金耗尽不再买」约束",
        ]
    ) + [
        "大盘缺失日：M1 环境档与「大盘 ≤ 警示」风险不触发（见 market_missing_days）",
    ]
    stats["adjust"] = (
        "dual(raw_cash+total_return_tech)"
        if coord_factor
        else ("raw+dividend_cash" if ledger is not None else cfg.adjust)
    )
    #: 两套坐标必须能一眼看清：技术面吃什么价、现金吃什么价。混着用就会像
    #: D-41 那样「除权日假跌破」，或者反过来「拿复权价扣现金、净值被算低」
    stats["coords"] = {
        "technical": "total_return" if cfg.adjust == "total_return" else "raw",
        "cash": "raw" if ledger is not None else None,
        "bridged_codes": len(coord_factor),
        "mode": (
            "dual" if coord_factor
            else ("single" if ledger is not None else "technical_only")
        ),
    }
    stats["sell_writeback"] = cfg.sell_writeback
    stats["sell_trim_once"] = cfg.sell_trim_once
    stats["dividend_tax_rate"] = cfg.dividend_tax_rate
    #: 入场门槛（对照实验）：``off`` 是产品默认；``blocked_plans`` 是「偏弱日被挡掉的计划数」。
    #: 记在这里是为了让两组对照能看出「差的是门槛还是别的」。
    stats["entry_gate"] = {
        "gate": cfg.entry_gate,
        "blocked_plans": work.counters.get("gated_plans", 0),
    }
    #: 出场系数（对照实验）：1.0/1.0 才是产品口径，写进统计防止不同组混着比。
    stats["exit_factors"] = {
        "take_profit_factor": cfg.take_profit_factor,
        "stop_loss_factor": cfg.stop_loss_factor,
        "max_hold_days": cfg.round_config.max_hold_days,
    }
    if cfg.adjust == "total_return":
        stats["dividend_events_applied"] = dividend_applied
        stats["dividend_cash_per_share_total"] = round(dividend_cash, 6)
    stats["b21"] = _b21_metrics(
        work.rounds,
        history,
        ordered,
        cost_bps=cfg.round_config.cost_bps,
        sector_by_code=sector_map,
        equity_curve=ledger_equity_pairs(ledger) if ledger is not None else None,
    )
    if ledger is not None:
        # 账本自身口径单列：净值曲线、资金耗尽、缩量与被拒单数都在这里，
        # 与回合统计分开，避免「一笔赚多少」和「50 万变多少」混成一张表
        stats["ledger"] = ledger.summary()
        stats["portfolio_mode"] = "ledger"
    else:
        stats["portfolio_mode"] = "off"
    if resumed:
        stats["health"] = {
            "available": False,
            "reason": "断点续跑不保留逐日建议/阶段序列，健康度需从起点重跑",
        }
    else:
        stats["health"] = _health_metrics(
            advice_series,
            stage_series,
            gate_hits,
            gate_buy_rewrites,
            ordered,
            flip_cap=float(cfg.params.get("flip_rate_cap")),
            stage_cap=int(cfg.params.get("stage_switch_cap")),
            position_tracking=ledger is not None,
        )
    stats["calc_version"] = calc_version
    stats["trading_days_replayed"] = processed
    stats["plans"] = plans_total
    return ReplayResult(
        days=processed,
        days_skipped=work.counters.get("skipped_days", 0),
        plans=plans_total,
        rounds=tuple(work.rounds),
        stats=stats,
        counters=dict(work.counters),
        truncated=truncated,
        checkpoint=checkpoint,
    )
