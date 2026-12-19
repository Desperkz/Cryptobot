"""Systemd override for the two frozen labs. No scan, ingestion or schema changes."""
import asyncio
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from trading_bot.research.diversified_shadow import PublicClient, monitor, status


def exits_only(action, table, column, *_):
    if action == sqlite3.SQLITE_UPDATE and table == "positions" and column in {
        "status", "closed_ms", "exit_price", "net_usdt", "reason", "costs", "last_ms", "next_ms",
    }:
        return sqlite3.SQLITE_OK
    if action in {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_FUNCTION}:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


async def drain(directory):
    snapshot = json.loads((directory/"status.json").read_bytes())
    with closing(sqlite3.connect((directory/"shadow.sqlite3").resolve().as_uri()+"?mode=rw", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.set_authorizer(exits_only)
        manifest = json.loads(db.execute("SELECT value FROM meta WHERE key='manifest'").fetchone()[0])
        if (manifest != snapshot["protocol"] or manifest["mode"] != "SHADOW_ONLY"
                or manifest["order_capability"] is not False):
            raise ValueError("Unexpected Shadow source")
        client = PublicClient()
        try:
            await monitor(db, client, int(time.time()*1000))
        finally:
            await client.close()
        extra = {k: snapshot[k] for k in ("rules_version", "statistics_since_ms", "previous_cohort",
                 "source_feed", "changes", "paused_strategies", "cost_budget_limit_fraction") if k in snapshot}
        extra["admissions_paused"] = True
        return status(db, manifest, directory, [], strategies=[g["strategy"] for g in snapshot["groups"]], extra=extra)


if __name__ == "__main__":
    print(len(asyncio.run(drain(Path.cwd().parent/"data"))["open_positions"]))
