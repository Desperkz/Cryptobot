"""Matched SQZ direction replay. No search, no exchange access, no database writes."""
import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

from trading_bot.market_regime_detector.detector import counter_trend, regime_direction

BAR = 14_400_000
CUT = "2026-10-14"


def infer_change(symbol, stamp, cache, directory):
    if symbol not in cache:
        path = directory / (symbol + "-klines.json") if directory else None
        cache[symbol] = {int(x[6]): D(x[4]) for x in json.loads(path.read_bytes())} if path and path.exists() else {}
    prices = cache[symbol]
    last = ((stamp + 1) // BAR) * BAR - 1
    if not all(last - k*BAR in prices for k in range(6)):
        return None
    return (prices[last] / prices[last - 5*BAR] - 1) * 100


def collect(db, directory=None):
    counts, selected, cache = Counter(), {}, {}
    for name in ("main__trades", "main__shadow_trades"):
        for row in db.execute(f"SELECT * FROM {name} WHERE status='CLOSED' ORDER BY created_at,id"):
            d = dict(row)
            meta = json.loads(d["metadata"])
            sig = meta.get("signal_metadata") or {}
            strategy = d.get("strategy") or sig.get("strategy") or meta.get("strategy") or ""
            if not strategy.startswith(("SQZ_", "P8_SQZ_", "SQUEEZE_BREAKOUT")):
                continue
            counts["raw"] += 1
            stamp = sig.get("signal_bar_close_time")
            if not stamp or not str(stamp).isdigit() or int(stamp) <= 0:
                counts["missing"] += 1
                continue
            key = (d["symbol"], d["direction"], int(stamp))
            if key in selected:
                counts["duplicates"] += 1
                continue
            r = D(str(d["r_multiple"]))
            if not r.is_finite():
                raise ValueError(key)
            regime = sig.get("regime")
            pct = sig.get("regime_momentum_pct")
            if regime == "MOMENTUM" and pct is None and sig.get("market_data_base_url") == "https://fapi.binance.com":
                pct = infer_change(key[0], key[2], cache, directory)
                # An inconsistent reconstruction cannot identify a historical MOMENTUM regime.
                if pct is not None and abs(pct) > 4:
                    counts["recovered"] += 1
                else:
                    pct = None
            side = regime_direction(regime, pct)
            unknown = not regime or (regime == "MOMENTUM" and side == "NONE")
            decision = None if unknown else not counter_trend(d["direction"], side)
            date = datetime.fromtimestamp(key[2]/1000, timezone.utc).date().isoformat()
            selected[key] = (date, decision, r, name)
            if name == "main__trades":
                counts["paper"] += 1
                if "TP1" in (meta.get("filled_partial_targets") or []):
                    counts["tp1"] += 1
                    fill = D(d["entry_price"])
                    price = fill * (D("1.002") if d["direction"] == "LONG" else D("0.998"))
                    old = (meta.get("protection") or {}).get("breakeven_price")
                    if old and (price-D(old)) * (1 if d["direction"] == "LONG" else -1) > 0:
                        counts["better_stop"] += 1
    return list(selected.values()), counts


def report(rows, c):
    lines = [
        "# SQZ · проверка направления 4H · 19 декабря 2026", "",
        "Только закрытые сделки из main__trades и main__shadow_trades. Ключ — символ, сторона и signal_bar_close_time. "
        "Приоритет у Paper, затем у самой ранней записи и меньшего ID. Месяц определяется по закрытию сигнальной свечи UTC. "
        "Результат взят из r_multiple. Параметры зафиксированы до расчёта.",
        "", f"Исходных строк {c['raw']}, без времени сигнальной свечи {c['missing']}, повторов {c['duplicates']}. "
        f"Уникальных сигналов {len(rows)}, из них Paper {c['paper']}. Восстановлено знаков MOMENTUM по шести закрытым "
        f"свечам 4H Binance USDⓈ-M за подтверждённый период {c['recovered']}. Для старого источника знак не угадывался.",
        "", "Изолирован только запрет встречного направления. Нет повторного отбора по другим условиям входа. "
        "Неизвестное направление входит в исходную выборку и вынесено отдельно. В строке «Сопоставимые» только сигналы с определённым решением.",
        "", "| Период UTC | Выборка | n | Средний R | Выигрыши | Сумма R |",
        "|---|---|---:|---:|---:|---:|",
    ]
    known = [r for r in rows if r[1] is not None]
    periods = [("Все", rows), ("Сопоставимые", known), ("До 14.10", [r for r in rows if r[0] < CUT]),
               ("С 14.10", [r for r in rows if r[0] >= CUT])]
    periods += [(m, [r for r in rows if r[0][:7] == m]) for m in sorted({r[0][:7] for r in rows})]
    for label, rs in periods:
        for title, state in (("Как было", "all"), ("После фильтра", True), ("Отклонены", False), ("Нет данных", None)):
            vals = [r for _, keep, r, _ in rs if state == "all" or keep is state]
            n = len(vals)
            metrics = f"{sum(vals)/n:+.3f} | {100*sum(x>0 for x in vals)/n:.1f}% | {sum(vals):+.3f}" if n else "— | — | —"
            lines.append(f"| {label} | {title} | {n} | {metrics} |")
    keep = [r for _, ok, r, _ in known if ok]
    reject = [r for _, ok, r, _ in known if not ok]
    lines += ["", "## Вывод", "",
              f"Отсечено убытков {sum(-r for r in reject if r<0):.2f}R, упущено прибыли {sum(r for r in reject if r>0):.2f}R. "
              f"Изменение на сопоставимых сигналах {-sum(reject):+.2f}R. Остаток {sum(keep):+.2f}R. "
              "Сигналы могут совпадать по времени. Это исторический разбор без замещающих сделок, прибыльность будущих входов не доказана.",
              "", "## Безубыток", "",
              f"В дедуплицированном Paper достигли TP1 {c['tp1']} сделок. Новый расчёт от исполнения даёт более выгодный уровень "
              f"в {c['better_stop']} случаях. Для SHORT №116 вход 53.6281725 даёт 53.520916155 вместо 53.6400. "
              "В этой сделке TP1 не сработал. Изменение стопа после TP1 не могло спасти её. "
              "В выгрузке нет полной внутрисвечной траектории после TP1. Результат изменённых выходов не приписан фильтру. "
              "20 б.п. — фиксированный запас. Фандинг и разрывы цены могут превысить его.",
              "", "Запуск из корня проекта при установленном пакете", "",
              "`python scripts/direction_gate_replay.py history.sqlite3 --bars data --report docs/direction_gate_replay_20261219.md`",
              "", "В каталоге data нужны SYMBOL-klines.json с ответами /fapi/v1/klines (4h), включая ONDOUSDT c октября 2026. "
              "Без котировок недостающие знаки остаются неизвестными."]
    return "\n".join(lines)+"\n"


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("history", type=Path)
    p.add_argument("--bars", type=Path)
    p.add_argument("--report", type=Path)
    args = p.parse_args()
    with closing(sqlite3.connect(args.history.resolve().as_uri()+"?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        result = report(*collect(conn, args.bars))
    if args.report:
        args.report.write_text(result, encoding="utf-8", newline="\n")
    print(result, end="")
