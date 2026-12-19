from __future__ import annotations

import csv
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from trading_bot.models import Candle, Direction, Signal, SymbolFilters, TradingStyle, to_decimal
from trading_bot.backtester.realistic_execution import ExecutionAssumptions, simulate_realistic_trade
from trading_bot.risk_manager import RiskManager


@dataclass(frozen=True)
class BacktestResult:
    trades: int
    wins: int
    losses: int
    realized_pnl: Decimal
    max_drawdown_pct: Decimal
    profit_factor: Decimal
    approved_for_trading: bool


class BacktestEngine:
    def __init__(self, risk_manager: RiskManager, filters: SymbolFilters) -> None:
        self.risk_manager = risk_manager
        self.filters = filters
        self.execution_assumptions = ExecutionAssumptions()

    def run_naive_signal_backtest(
        self,
        candles: list[Candle],
        equity_usdt: Decimal,
        min_trades: int = 30,
        min_profit_factor: Decimal = Decimal("1.1"),
        min_max_drawdown_pct: Decimal = Decimal("-25"),
    ) -> BacktestResult:
        """Simple EMA-style smoke backtest.

        This is intentionally conservative and should be replaced with research-grade
        walk-forward tests before any real deployment.
        """
        if len(candles) < 260:
            return BacktestResult(0, 0, 0, Decimal("0"), Decimal("0"), Decimal("0"), False)

        balance = equity_usdt
        peak = balance
        max_drawdown = Decimal("0")
        wins = 0
        losses = 0
        gross_profit = Decimal("0")
        gross_loss = Decimal("0")

        index = 220
        while index < len(candles) - 10:
            current = candles[index]
            prev = candles[index - 20]
            direction = Direction.LONG if current.close > prev.close else Direction.SHORT
            atr_proxy = abs(current.close - prev.close) / Decimal("2")
            if atr_proxy <= 0:
                index += 1
                continue
            if direction == Direction.LONG:
                stop = current.close - atr_proxy
                take = current.close + (atr_proxy * Decimal("1.5"))
            else:
                stop = current.close + atr_proxy
                take = current.close - (atr_proxy * Decimal("1.5"))
            signal = Signal(
                symbol=self.filters.symbol,
                direction=direction,
                style=TradingStyle.INTRADAY,
                entry_price=current.close,
                stop_loss=stop,
                take_profit=take,
                confidence=Decimal("0.5"),
                reason="naive backtest signal",
            )
            try:
                plan = self.risk_manager.calculate_plan(signal, balance, self.filters)
            except Exception:
                index += 1
                continue

            execution = simulate_realistic_trade(
                candles,
                index,
                direction,
                plan.entry_price,
                plan.stop_loss,
                plan.take_profit,
                plan.quantity,
                plan.risk_amount,
                max_bars=40,
                assumptions=self.execution_assumptions,
                partial_targets=[
                    {
                        "name": target.name,
                        "price": target.price,
                        "quantity": target.quantity,
                        "move_stop_to_breakeven": target.move_stop_to_breakeven,
                        "activate_trailing": target.activate_trailing,
                    }
                    for target in plan.partial_take_profits
                ] or None,
            )
            pnl = execution.net_pnl
            exit_index = execution.exit_index
            balance += pnl
            if pnl > 0:
                wins += 1
                gross_profit += pnl
            elif pnl < 0:
                losses += 1
                gross_loss += abs(pnl)
            peak = max(peak, balance)
            if peak > 0:
                max_drawdown = min(max_drawdown, (balance - peak) / peak * Decimal("100"))
            index = exit_index

        trades = wins + losses
        profit_factor = gross_profit / gross_loss if gross_loss > 0 else gross_profit
        approved = trades >= min_trades and profit_factor >= min_profit_factor and max_drawdown >= min_max_drawdown_pct
        return BacktestResult(trades, wins, losses, balance - equity_usdt, max_drawdown, profit_factor, approved)


def load_candles_csv(path: str | Path) -> list[Candle]:
    candles: list[Candle] = []
    with Path(path).open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            candles.append(
                Candle(
                    open_time=int(row.get("open_time") or row.get("timestamp") or 0),
                    open=to_decimal(row["open"]),
                    high=to_decimal(row["high"]),
                    low=to_decimal(row["low"]),
                    close=to_decimal(row["close"]),
                    volume=to_decimal(row.get("volume", "0")),
                    close_time=int(row.get("close_time") or row.get("timestamp") or 0),
                    quote_volume=to_decimal(row.get("quote_volume", "0")),
                )
            )
    return candles


def trend_window(data, events, cfg, start: int, end: int):
    """Replay one independent calendar window, in timestamp order across symbols."""
    from trading_bot.backtester.realistic_execution import TrendPosition
    from trading_bot.execution.entry_pricing import rebase_signal_to_market
    from trading_bot.strategy_engine.trend_breakout_4h import (
        FOUR_HOURS_MS, TrendBreakout4hStrategy, cluster_allows,
    )

    strategy = TrendBreakout4hStrategy()
    indices = {sym: {c.open_time: i for i, c in enumerate(seq)} for sym, seq in data.items()}
    trades, active, curve = [], {}, []
    realized = Decimal(0)
    rejected = 0
    for ts in range(start, end, FOUR_HOURS_MS):
        taken = []
        for symbol, candles in data.items():
            idx = indices[symbol].get(ts)
            if idx is None or idx < strategy.min_bars or symbol in active:
                continue
            if len(active) >= cfg.risk.max_concurrent_positions:
                break
            history = candles[max(0, idx-499):idx]
            if history[-1].close_time != ts-1:
                raise ValueError("missing signal bar")
            signal = strategy.generate(symbol, [], [], history, now_ms=ts)
            if not signal:
                continue
            if not cluster_allows(symbol, taken, cfg.risk.correlation_groups):
                rejected += 1
                continue
            signal, _ = rebase_signal_to_market(signal, candles[idx].open, cfg.risk.max_entry_drift_r)
            if signal:
                active[symbol] = TrendPosition.open(signal, candles[idx], cfg)
                taken.append(symbol)
        marked = Decimal(0)
        for symbol, pos in list(active.items()):
            bar = data[symbol][indices[symbol][ts]]
            pos.advance(bar, events[symbol].get(ts, ()), last=ts + FOUR_HOURS_MS == end)
            if pos.qty:
                marked += pos.mark(bar)
            else:
                realized += pos.net
                trades.append(dict(symbol=symbol, direction=pos.side, entry_ms=pos.start,
                                   closed_ms=bar.close_time, exit=pos.reason, gross_r=pos.gross,
                                   fees_r=pos.fees, slippage_r=pos.slip, funding_r=pos.funding,
                                   net_r=pos.net))
                del active[symbol]
        curve.append(realized + marked)
    if active:
        raise ValueError("unsettled position at window boundary")
    return trades, curve, rejected
