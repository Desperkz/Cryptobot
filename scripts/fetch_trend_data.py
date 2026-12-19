"""Download public USD-M bars and actual funding events only. No API keys."""
import argparse
import datetime as dt
import json
import time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

SYMBOLS = "BTCUSDT XRPUSDT SOLUSDT DOGEUSDT ADAUSDT LTCUSDT AVAXUSDT WLDUSDT PUMPUSDT".split()
START = 1661990400000  # warmup from 2022-09-01 UTC
END = 1797652800000  # 2026-12-19 04:00 UTC exclusive


def download(symbol, kind, end, start=START):
    bars = kind == "klines"
    cursor = start
    rows = []
    while cursor < end:
        params = dict(symbol=symbol, startTime=cursor, endTime=end-1, limit=1000)
        if bars:
            params["interval"] = "4h"
        url = f"https://fapi.binance.com/fapi/v1/{kind}?" + urlencode(params)
        for attempt in range(5):
            try:
                with urlopen(url, timeout=30) as response:
                    batch = json.load(response)
                if not isinstance(batch, list):
                    raise ValueError(str(batch)[:100])
                break
            except Exception:
                if attempt == 4:
                    raise
                time.sleep(2**attempt)
        if not batch:
            break
        times = [r[0] if bars else r["fundingTime"] for r in batch]
        if times != sorted(set(times)) or not cursor <= times[0] <= times[-1] < end:
            raise ValueError(f"{symbol} invalid page {cursor}")
        rows.extend(batch)
        cursor = (batch[-1][6] if bars else times[-1])+1
        time.sleep(.18)
    if not rows:
        raise ValueError(symbol+" empty "+kind)
    return rows


def main(directory):
    directory.mkdir(exist_ok=True, parents=True)
    for symbol in [*SYMBOLS, "ONDOUSDT"]:
        for kind in ("klines", "fundingRate"):
            if symbol == "ONDOUSDT" and kind != "klines":
                continue
            path = directory / f"{symbol}-{kind}.json"
            if path.exists():
                continue
            rows = download(symbol, kind, END, 1790812800000 if symbol == "ONDOUSDT" else START)
            first = rows[0][0] if kind == "klines" else rows[0]["fundingTime"]
            print(symbol, kind, len(rows), dt.datetime.fromtimestamp(first/1000, dt.timezone.utc), flush=True)
            tmp = path.with_suffix(".part")
            tmp.write_text(json.dumps(rows, separators=(",", ":")), encoding="utf-8")
            tmp.replace(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    main(parser.parse_args().directory)
