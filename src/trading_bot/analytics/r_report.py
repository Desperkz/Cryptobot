"""Read-only realized R metrics. Never combine Shadow copies into a balance."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html import escape
import json

from trading_bot.market_regime_detector.detector import counter_trend, regime_direction


def number(value):
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def recorded_cost_r(meta, risk):
    # Summary fees already include entry. Entry slippage is embedded in the fill
    # whereas summary.slippage_cost only covers closing slices.
    summary = meta.get("paper_execution_summary") or {}
    execution = meta.get("execution") or {}
    parts = [number(summary.get(k)) for k in ("fees", "slippage_cost", "funding_cost")]
    slip = execution.get("entrySlippageCost")
    if slip is None:
        slip = (meta.get("entry_order") or {}).get("entrySlippageCost")
    if execution.get("simulatedFillModel") and slip is None:
        return None
    parts.append(number(slip if slip is not None else 0))
    if risk and risk > 0 and None not in parts:
        return sum(parts) / risk
    return None


def alignment(side, sig):
    regime = sig.get("regime")
    direction = regime_direction(regime, sig.get("regime_momentum_pct"))
    if not regime and sig.get("regime_direction") in ("UP", "DOWN"):
        direction = sig["regime_direction"]
    if direction == "NONE":
        if not regime or regime == "UNKNOWN" or (regime == "MOMENTUM" and number(sig.get("regime_momentum_pct")) is None):
            return "UNKNOWN"
        return "NEUTRAL"
    return "AGAINST" if counter_trend(side, direction) else "ALIGNED"


def aggregate(rows, risk_fraction):
    n = len(rows)
    rs = [r for r,_,_ in rows]
    costs = [c for _,c,_ in rows if c is not None]
    tp = [hit for _,_,hit in rows if hit is not None]
    total = sum(rs, Decimal(0))
    return dict(n=n, avg_r=float(total/n) if n else None, sum_r=float(total),
                tp1_known=len(tp), tp1_hits=sum(tp), tp1_rate=sum(tp)/len(tp) if tp else None,
                costs_known=len(costs), costs_r=float(sum(costs)) if costs else None,
                avg_cost_r=float(sum(costs)/len(costs)) if costs else None,
                scenario_pct=float(100*Decimal(str(risk_fraction))*total))


def performance(rows, start, end, risk_fraction):
    groups = defaultdict(list)
    sides = defaultdict(list)
    invalid = 0
    for row in rows:
        if row["status"] != "CLOSED":
            continue
        try:
            closed = datetime.fromisoformat(str(row["closed_at"]))
            if not closed.tzinfo:
                closed = closed.replace(tzinfo=timezone.utc)
            if not start <= closed < end:
                continue
            meta = row.get("metadata") or {}
            if isinstance(meta, str):
                meta = json.loads(meta)
            sig = meta.get("signal_metadata") or {}
            strategy = row.get("strategy") or sig.get("strategy") or meta.get("strategy") or "UNKNOWN"
            side = row["direction"]
            r = number(row.get("r_multiple"))
            risk = number(row.get("risk_amount"))
            if r is None and risk and risk>0 and number(row.get("realized_pnl")) is not None:
                r = number(row["realized_pnl"])/risk
            if r is None or side not in ("LONG","SHORT"):
                raise ValueError("invalid row")
            tags = meta.get("filled_partial_targets")
            hits = "TP1" in tags if isinstance(tags, list) else None
            events = meta.get("paper_executions") or meta.get("shadow_executions") or []
            if any(e.get("target")=="TP1" for e in events):
                hits = True
            item = (r, recorded_cost_r(meta, risk), hits)
            key = side + "/" + alignment(side,sig)
            groups[strategy].append(item)
            sides[key].append(item)
        except (ValueError, KeyError, AttributeError, TypeError, InvalidOperation):
            invalid += 1
    def summarize(data):
        return {k:aggregate(v, risk_fraction) for k,v in sorted(data.items())}
    return dict(strategies=summarize(groups), direction_alignment=summarize(sides), excluded=invalid)


def monthly_metrics(db, start, end, risk_fraction, *, archive=False):
    result = dict(start_utc=start.isoformat(), end_exclusive_utc=end.isoformat(),
                  risk_fraction=float(risk_fraction), formula="risk_fraction * n * avg_r * 100")
    for scope, table in (("paper","trades"),("shadow","shadow_trades")):
        if archive:
            table = "main__"+table
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            continue
        cols = "direction,status,closed_at,risk_amount,realized_pnl,r_multiple,metadata"
        if scope=="shadow":
            cols += ",strategy"
        extra = " AND mode='PAPER_TRADING'" if scope=="paper" else ""
        cur = db.execute(f"SELECT {cols} FROM {table} WHERE status='CLOSED' AND datetime(closed_at)>=datetime(?) "
                         f"AND datetime(closed_at)<=datetime(?) {extra}",(start.isoformat(),end.isoformat()))
        result[scope] = performance((dict(zip(cols.split(","),row)) for row in cur),start,end,risk_fraction)
    return result


def daily_text(paper, shadow, start, end):
    lines = [f"{start:%d.%m %H:%M} – {end:%d.%m.%Y %H:%M} UTC",
             "n · средний R · TP1 · сумма R · расходы R · сценарий при фиксированном риске"]
    names = {"ALIGNED":"по режиму","AGAINST":"против","NEUTRAL":"без направления","UNKNOWN":"нет данных"}
    for name, block in (("Paper",paper), ("Shadow",shadow)):
        lines.append(f"<b>{name}</b>")
        if not block["strategies"]:
            lines.append("Нет закрытий")
        for k in ("strategies","direction_alignment"):
            if k == "direction_alignment" and block[k]:
                lines.append("LONG/SHORT × режим 4H")
            for label, v in block[k].items():
                if k=="direction_alignment":
                    side, state = label.split("/")
                    label = side+" "+names[state]
                tp = f"{v['tp1_rate']:.0%}" if v["tp1_known"] else "—"
                costs = f"{v['costs_r']:.2f}" if v["costs_known"] else "—"
                if 0 < v["costs_known"] < v["n"]:
                    costs += f" ({v['costs_known']}/{v['n']})"
                if 0 < v["tp1_known"] < v["n"]:
                    tp += f" ({v['tp1_known']}/{v['n']})"
                lines.append(f"{escape(label)}  {v['n']} · {v['avg_r']:+.3f} · {tp} · {v['sum_r']:+.2f} · {costs} · {v['scenario_pct']:+.2f}%")
        if block["excluded"]:
            lines.append(f"Неполных записей вне расчёта {block['excluded']}")
    return "\n".join(lines)


async def send_daily(db, notifier, now, utc_time, risk_fraction):
    hour, minute = map(int, utc_time.split(":"))
    end = now.astimezone(timezone.utc).replace(hour=hour,minute=minute,second=0,microsecond=0)
    if now < end or not notifier.enabled:
        return
    key = "daily_paper_r_v1"
    if await db.load_operational_state(key) == end.isoformat():
        return
    start = end-timedelta(days=1)
    paper = await db.closed_report_trades(start, end, shadow=False)
    shadow = await db.closed_report_trades(start, end, shadow=True)
    report = daily_text(performance(paper,start,end,risk_fraction),
                        performance(shadow,start,end,risk_fraction),start,end)
    if await notifier.daily_report(None, details=report):
        await db.save_operational_state(key, end.isoformat())
