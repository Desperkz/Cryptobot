from decimal import Decimal as D
from types import SimpleNamespace
import pytest
import paper_monitor_v2 as monitor
from trading_bot.bot import _plan_with_paper_entry_fill
from trading_bot.config import load_config
from trading_bot.models import Direction, Signal, TradingStyle, TradingMode, RiskPlan
from trading_bot.trade_manager.exit_plan import ExitPlanBuilder


@pytest.mark.parametrize("side,factor", [("SHORT", "0.998"), ("LONG", "1.002")])
def test_fill_wins_over_signal_and_stale_protection(side, factor):
    cfg = load_config("config.yaml", ".env.example")
    assert cfg.trade_management.breakeven_offset_bps == 20
    signal = Signal("SOLUSDT", Direction(side), TradingStyle.INTRADAY,
                    D("53.65"), D("54.87"), D("50.72"), D(".8"), "test", "15m")
    fill = D("53.628")
    expected = fill * D(factor)
    builder = ExitPlanBuilder(cfg.trade_management)
    assert builder.build_protection(signal, signal.style, effective_entry_price=fill).breakeven_price == expected
    old = {"protection": {"breakeven_price": "53.64"}}
    assert monitor._breakeven_price(side, fill, old) == expected
    plan = RiskPlan(symbol=signal.symbol, direction=signal.direction, entry_price=signal.entry_price,
                    stop_loss=signal.stop_loss, take_profit=signal.take_profit, quantity=D(1),
                    notional=D(54), initial_margin=D(27), leverage=2, risk_amount=D(2),
                    reward_amount=D(4), risk_pct=D(".005"), reward_risk=D(2),
                    protection=builder.build_protection(signal, signal.style))
    result = SimpleNamespace(execution_metadata={"averageFillPrice": str(fill)})
    stored = _plan_with_paper_entry_fill(plan, result, TradingMode.PAPER_TRADING)
    assert stored.entry_price == fill and stored.protection.breakeven_price == expected
    assert stored.partial_take_profits == plan.partial_take_profits
