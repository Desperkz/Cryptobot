from dataclasses import replace
from decimal import Decimal as D
import json

import pytest

from trading_bot.backtester.realistic_execution import TrendPosition
from trading_bot.backtester.trend_validation import PROTOCOL, drawdown, epoch, evaluate, windows
from trading_bot.bot import _trend_cluster_allowed
from trading_bot.config import load_config
from trading_bot.models import Candle, Direction, Signal, TradingStyle
from trading_bot.strategy_engine.trend_breakout_4h import FOUR_HOURS_MS as BAR, cluster_allows


def signal():
    return Signal("SOLUSDT", Direction.LONG, TradingStyle.SWING, D(100), D(98), D(116), D(".7"),
                  "test", "4h", {"strategy":"TREND_BREAKOUT_4H","signal_bar_close_time":BAR-1,
                                 "trailing_callback_rate_pct":"3"})


def candle(i=1, high=101, low=99):
    return Candle(i*BAR, D(100), D(high), D(low), D(100), D(1), (i+1)*BAR-1)


def test_cluster_is_over_positions_including_closed_ones_and_restarts():
    groups = {"L1":["SOLUSDT","ADAUSDT"]}
    s = signal()
    def row(sym, stamp=BAR-1):
        return {"symbol":sym,"status":"CLOSED","metadata":json.dumps({"signal_metadata":{
            "strategy":"TREND_BREAKOUT_4H","signal_bar_close_time":stamp}})}
    assert not _trend_cluster_allowed(s,[row("ADAUSDT")],groups)
    assert _trend_cluster_allowed(s,[row("ADAUSDT",2*BAR-1),row("XRPUSDT")],groups)
    assert not _trend_cluster_allowed(s,[row("XRPUSDT"),row("BTCUSDT")],groups)
    assert not cluster_allows("XRPUSDT", ["XRPUSDT"], groups)


def test_no_fill_on_signal_bar_and_stop_first_on_entry_bar():
    cfg = load_config("config.yaml",".env.example")
    with pytest.raises(ValueError):
        TrendPosition.open(signal(),candle(0),cfg)
    pos = TrendPosition.open(signal(),candle(),cfg)
    assert pos.entry == D("100.05")
    pos.advance(candle(high=117,low=97),[])
    assert pos.reason=="stop" and abs(pos.net+1)<D("1e-20")
    assert pos.fees>0 and pos.slip>0 and pos.gross<0


def test_funding_direction_and_partial_quantities():
    cfg = load_config("config.yaml",".env.example")
    pos = TrendPosition.open(signal(),candle(),cfg)
    qty=pos.qty
    pos.advance(candle(high=105),[(BAR+2,D(".1"),D(100))])
    assert pos.funding == 0 and pos.qty == qty*D(".75")
    assert pos.stop > pos.entry
    pos.advance(candle(2),[(2*BAR+3,D(".001"),D(100))])
    assert pos.funding == qty*D(".75")*D(".1")
    short = replace(signal(),direction=Direction.SHORT,stop_loss=D(102),take_profit=D(84))
    pos = TrendPosition.open(short,candle(),cfg)
    assert pos.entry == D("99.95")
    pos.advance(candle(2),[(2*BAR+5,D(".001"),D(100))],last=True)
    assert pos.funding < 0 and pos.fees > 0 and pos.slip > 0 and pos.qty == 0


def test_disjoint_calendar_windows_and_no_promotion_for_one_side():
    p=json.loads(PROTOCOL.read_bytes())
    w=list(windows(p))
    assert len(w)==13
    assert w[0]==tuple(map(epoch,("2023-01-01","2023-07-01","2023-10-01")))
    assert all(a[2]==b[1] for a,b in zip(w,w[1:]))
    assert w[-1][2]==epoch("2026-10-01")
    rows=[dict(net_r=D(1),direction="SHORT",entry_ms=epoch(str(year)+"-02-01")) for year in [2024,2025] for _ in range(80)]
    checks,_,_=evaluate(rows,[D(1)],p["criteria"])
    assert not all(c[2] for c in checks)
    assert drawdown([3,-5,1,-6])==9
