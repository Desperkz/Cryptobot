import json
import sqlite3
from decimal import Decimal
from scripts.direction_gate_replay import collect, infer_change, BAR


def test_key_priority_and_missing_data():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    for name, r in [("main__trades", "-1"), ("main__shadow_trades", "4")]:
        db.execute(f"create table {name}(id,created_at,status,symbol,direction,metadata,r_multiple)")
        for i, regime in enumerate(["TREND_DOWN", "MOMENTUM", "TREND_UP"]):
            meta = {"signal_metadata": {"strategy":"SQUEEZE_BREAKOUT", "regime":regime,
                    "momentum":9, "signal_bar_close_time":i or None}}
            db.execute(f"insert into {name} values(?,?,?,?,?,?,?)", (i, i, "CLOSED", "BTCUSDT", "SHORT", json.dumps(meta), r))
    rows, counts = collect(db)
    assert counts["missing"] == counts["duplicates"] == 2
    assert [x[1] for x in rows] == [None, False]
    assert [x[2] for x in rows] == [Decimal("-1")]*2
    db.close()


def test_only_last_six_closed_bars():
    cache = {"SOLUSDT": {i*BAR-1: Decimal(100 if i < 6 else 90 if i==6 else 120) for i in range(1,8)}}
    assert infer_change("SOLUSDT", 6*BAR+200, cache, None) == -10
    del cache["SOLUSDT"][2*BAR-1]
    assert infer_change("SOLUSDT", 6*BAR+200, cache, None) is None
