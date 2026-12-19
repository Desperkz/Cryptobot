import sqlite3
from pathlib import Path
import pytest
import yaml
from trading_bot.config import load_config
from scripts.diversified_exit_only import exits_only


def test_paper_profiles_only_differ_in_deployment_paths_and_port():
    configs = []
    for name in ("config.yaml", "config.server.paper.yaml"):
        app = load_config(name, ".env.example")
        assert app.mode.value == "PAPER_TRADING"
        assert str(app.risk.risk_per_trade_pct) == "0.005"
        assert not app.risk.adaptive_kelly_enabled and not app.risk.dynamic_sizing_enabled
        assert app.strategy.mode_for_strategy("MEAN_REVERSION") == "shadow"
        assert app.strategy.enabled_strategies == ["SQUEEZE_BREAKOUT"]
        assert not any(getattr(app.strategy, flag) for flag in (
            "shadow_parallel_lab_enabled", "shadow_conditional_lab_enabled", "shadow_conditional_lab_v2_enabled",
            "shadow_revalidation_enabled", "p8_shadow_enabled"))
        doc = yaml.safe_load(Path(name).read_bytes())
        for section, key in (("database", "url"), ("web", "port"), ("logging", "file")):
            del doc[section][key]
        configs.append(doc)
    assert configs[0] == configs[1]


def test_exit_override_blocks_insert_delete_and_changes_to_entry():
    db = sqlite3.connect(":memory:")
    db.execute("create table positions (entry, status)")
    db.execute("insert into positions values (1,'OPEN')")
    db.set_authorizer(exits_only)
    db.execute("update positions set status='CLOSED' where status='OPEN'")
    for sql in ("delete from positions", "insert into positions values (2,'OPEN')", "update positions set entry=3"):
        with pytest.raises(sqlite3.DatabaseError):
            db.execute(sql)
    assert db.execute("select * from positions").fetchall() == [(1,"CLOSED")]
    db.close()
