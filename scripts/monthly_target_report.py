from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and save the bot v2.1 monthly target report.")
    parser.add_argument(
        "--url",
        default="http://127.0.0.1:8888/monthly-target-plan",
        help="Control API monthly target endpoint.",
    )
    parser.add_argument(
        "--output-dir",
        default="data/reports",
        help="Directory for timestamped JSON reports.",
    )
    parser.add_argument("--history", type=Path, help="Read an exported history.sqlite3 offline")
    parser.add_argument("--month", help="UTC month YYYY-MM for --history")
    args = parser.parse_args()

    if args.history:
        from trading_bot.analytics.r_report import monthly_metrics
        from trading_bot.config import load_config
        root = Path(__file__).resolve().parents[1]
        risk = load_config(root/"config.server.paper.yaml", root/".env.example").risk.risk_per_trade_pct
        with closing(sqlite3.connect(args.history.resolve().as_uri()+"?mode=ro", uri=True)) as db:
            cutoff = datetime.fromisoformat(db.execute(
                "SELECT captured_utc FROM series WHERE series='main'").fetchone()[0])
            if cutoff.tzinfo is None:
                cutoff = cutoff.replace(tzinfo=timezone.utc)
            cutoff = cutoff.astimezone(timezone.utc)
            start = datetime.strptime(args.month or cutoff.strftime("%Y-%m"), "%Y-%m").replace(tzinfo=timezone.utc)
            if start >= cutoff:
                parser.error("month is after snapshot")
            end = min(cutoff, start.replace(year=start.year+start.month//12, month=start.month%12+1))
            payload = {"realized_r": monthly_metrics(db, start, end, risk, archive=True)}
    else:
        if args.month:
            parser.error("--month requires --history")
        with urllib.request.urlopen(args.url, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if "error" in payload:
            raise SystemExit(f"monthly target report failed: {payload['error']}")
        if "realized_r_error" in payload:
            raise SystemExit(payload["realized_r_error"])
        if "realized_r" not in payload:
            raise SystemExit("control API lacks realized_r; update the service or use --history")
    for scope in ("paper", "shadow"):
        block = payload["realized_r"].get(scope, {})
        for key in ("strategies", "direction_alignment"):
            for label, metrics in block.get(key, {}).items():
                print(scope, label, json.dumps(metrics, ensure_ascii=False))

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    report_path = output_dir / f"monthly_target_report_{stamp}.json"
    latest_path = output_dir / "monthly_target_report_latest.json"
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    report_path.write_text(text, encoding="utf-8")
    latest_path.write_text(text, encoding="utf-8")
    print(str(report_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
