import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scripts import monthly_target_report
from trading_bot.analytics.r_report import alignment, monthly_metrics, performance, send_daily
from trading_bot.database.repository import Database
from trading_bot.telegram_notifier.notifier import TelegramNotifier

END = datetime(2026, 12, 18, 21, tzinfo=timezone.utc)
START = END - timedelta(days=1)


def sample(side="LONG", regime="TREND_DOWN", r="-1", *, hit=False):
    return {
        "status": "CLOSED", "closed_at": START.isoformat(), "direction": side,
        "risk_amount": "5", "r_multiple": r, "realized_pnl": "10",
        "metadata": {
            "signal_metadata": {"strategy": "SQZ", "regime": regime},
            "filled_partial_targets": ["TP1"] if hit else [],
            "paper_execution_summary": {"fees": "0.2", "slippage_cost": "0.1", "funding_cost": "-0.05"},
            "execution": {"entrySlippageCost": "0.15"},
        },
    }


def test_realized_r_accounting_includes_costs_once_and_utc_window():
    first = sample()
    second = sample("SHORT", "MOMENTUM", None, hit=True)
    second["metadata"]["signal_metadata"]["regime_momentum_pct"] = "-2"
    summary = performance([first, second, dict(first, status="OPEN"),
                           dict(first, closed_at=END.isoformat()), dict(first, metadata="{")], START, END, .005)
    assert summary["excluded"] == 1
    group = summary["strategies"]["SQZ"]
    assert group == dict(n=2, avg_r=.5, sum_r=1, tp1_hits=1, tp1_known=2, tp1_rate=.5,
                         costs_known=2, costs_r=.16, avg_cost_r=.08, scenario_pct=.5)
    assert summary["direction_alignment"]["LONG/AGAINST"]["sum_r"] == -1
    assert summary["direction_alignment"]["SHORT/ALIGNED"]["sum_r"] == 2


def test_legacy_unknowns_are_not_zero_costs_or_missed_tp1():
    s = sample(regime="MOMENTUM")
    del s["metadata"]["filled_partial_targets"]
    del s["metadata"]["paper_execution_summary"]
    result = performance([s], START, END, .005)
    row = result["direction_alignment"]["LONG/UNKNOWN"]
    assert row["tp1_rate"] is None and row["costs_r"] is None
    assert alignment("LONG", {"regime": "RANGE"}) == "NEUTRAL"
    assert alignment("SHORT", {"regime_direction": "UP"}) == "AGAINST"
    s["metadata"]["paper_executions"] = [{"target": "TP1"}]
    assert performance([s], START, END, .005)["strategies"]["SQZ"]["tp1_rate"] == 1


def test_offline_monthly_cli_separates_main_and_shadow(tmp_path, monkeypatch):
    path = tmp_path / "history.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE series(series,captured_utc)")
        db.execute("INSERT INTO series VALUES('main', ?)", (END.isoformat(),))
        for shadow in (True, False):
            table = "main__shadow_trades" if shadow else "main__trades"
            db.execute(f"CREATE TABLE {table}(direction,status,closed_at,risk_amount,realized_pnl,"
                       "r_multiple,metadata,mode,strategy)")
            for mode in (["SHADOW_PAPER"] if shadow else ["PAPER_TRADING", "OTHER"]):
                db.execute(f"INSERT INTO {table} VALUES ('SHORT','CLOSED',?,'5','5','1',?,?,'T4H')",
                           (START.isoformat(), json.dumps(sample()["metadata"]), mode))
        db.commit()
    monkeypatch.setattr(sys, "argv", ["monthly_target_report.py", "--history", str(path),
                                     "--month", "2026-12", "--output-dir", str(tmp_path)])
    assert monthly_target_report.main() == 0
    report = json.loads((tmp_path / "monthly_target_report_latest.json").read_text(encoding="utf-8"))["realized_r"]
    assert report["paper"]["strategies"]["SQZ"]["n"] == 1
    assert report["shadow"]["strategies"]["T4H"]["scenario_pct"] == .5
    assert report["end_exclusive_utc"] == END.isoformat()


@pytest.mark.asyncio
async def test_daily_window_sqlite_delivery_and_restart(tmp_path):
    path = tmp_path / "daily.db"
    db = Database(f"sqlite+aiosqlite:///{path}")
    await db.connect()
    notifier = SimpleNamespace(enabled=True, daily_report=AsyncMock(side_effect=[False, True]))
    try:
        with closing(sqlite3.connect(path)) as conn:
            for mode, date in [("PAPER_TRADING", START), ("OTHER", START), ("PAPER_TRADING", END)]:
                conn.execute("INSERT INTO trades(symbol,direction,quantity,entry_price,stop_loss,take_profit,"
                             "mode,status,closed_at,metadata,r_multiple) VALUES "
                             "('ADA','LONG','1','100','99','101',?,'CLOSED',?,?,'-1')",
                             (mode, date.isoformat(), json.dumps(sample()["metadata"])))
            conn.commit()
            assert monthly_metrics(conn, START, END, .005)["paper"]["strategies"]["SQZ"]["n"] == 1
        await send_daily(db, notifier, END - timedelta(seconds=1), "21:00", .005)
        notifier.daily_report.assert_not_awaited()
        await send_daily(db, notifier, END, "21:00", .005)
        assert await db.load_operational_state("daily_paper_r_v1") is None
        await send_daily(db, notifier, END, "21:00", .005)
        await db.close()
        await db.connect()
        await send_daily(db, notifier, END, "21:00", .005)
        assert notifier.daily_report.await_count == 2
        text = notifier.daily_report.await_args.kwargs["details"]
        assert "SQZ  1" in text and "LONG против" in text and "Нет закрытий" in text
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_telegram_details_pages_use_confirmed_delivery():
    bot = TelegramNotifier("test", "test")
    bot._send_now = AsyncMock(return_value=True)
    try:
        assert await bot.daily_report(None, details="SQZ 12 · +0.100\n" * 400)
        assert bot._send_now.await_count > 1
        assert all(len(c.args[0]) <= 4096 for c in bot._send_now.await_args_list)
        bot.enabled = False
        assert not await bot.daily_report(None, details="test")
    finally:
        await bot.close()


def test_report_api_has_read_only_ledger_and_soft_failure(tmp_path, monkeypatch):
    import bot_control_v2 as api
    path = tmp_path / "trades.db"
    monkeypatch.setattr(api, "DB_PATH", str(path))
    monkeypatch.setattr(api, "api_config", lambda: {"risk": {"risk_per_trade_pct": .005}})
    monkeypatch.setattr(api, "api_strategy_scorecard", lambda: {"summary": {}, "strategies": []})
    report = api.api_monthly_target_plan()
    assert "realized_r_error" in report and "realized_r" not in report
    assert not path.exists()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE trades(direction,status,closed_at,risk_amount,realized_pnl,"
                     "r_multiple,metadata,mode)")
        conn.execute("INSERT INTO trades VALUES ('SHORT','CLOSED',datetime('now','start of month'),"
                     "'5','5','1',?,'PAPER_TRADING')", (json.dumps(sample()["metadata"]),))
        conn.commit()
    result = api.api_monthly_target_plan()["realized_r"]["paper"]["strategies"]["SQZ"]
    assert result["n"] == 1 and result["scenario_pct"] == .5
