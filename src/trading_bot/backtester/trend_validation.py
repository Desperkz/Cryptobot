"""Pre-registered chronological TREND_BREAKOUT_4H test. No optimizer."""
import csv
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal as D
import hashlib
import json
from pathlib import Path

from trading_bot.backtester.engine import trend_window
from trading_bot.models import Candle
from trading_bot.strategy_engine.trend_breakout_4h import FOUR_HOURS_MS as BAR

PROTOCOL = Path(__file__).resolve().parents[3]/"docs/trend_breakout_4h_protocol_20261219.json"
LOCK = "14ad394519ba329f683c29687aa7b5477cc1c1286555cb62ff61aed8714228c8"


def utc(ms):
    return datetime.fromtimestamp(ms/1000, timezone.utc).date().isoformat()


def epoch(value):
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp()*1000)


def shift(start, months):
    v = datetime.fromtimestamp(start/1000, timezone.utc)
    y, m = divmod(v.month-1+months, 12)
    return int(v.replace(year=v.year+y, month=m+1).timestamp()*1000)


def windows(p):
    ts = epoch(p["oos_utc"])
    limit = epoch(p["holdout_end_exclusive"])
    while ts < limit:
        end = shift(ts, p["test_months"])
        assert end <= limit
        yield shift(ts, -p["train_months"]), ts, end
        ts = end


def market_data(directory, p):
    data, events, sources = {}, {}, []
    end = epoch(p["descriptive_end_exclusive_utc"])
    for symbol in p["symbols"]:
        def read(kind):
            raw = (directory/f"{symbol}-{kind}.json").read_bytes()
            return json.loads(raw), hashlib.sha256(raw).hexdigest()
        raw, h1 = read("klines")
        rates, h2 = read("fundingRate")
        bars = [Candle.from_binance(x) for x in raw]
        if (bars[-1].close_time != end-1 or any(
                c.open_time != bars[0].open_time + i*BAR or c.close_time != c.open_time+BAR-1
                or c.open_time % BAR or not 0 < c.low <= min(c.open,c.close) <= max(c.open,c.close) <= c.high
                for i,c in enumerate(bars))):
            raise ValueError("bad 4h data "+symbol)
        previous = {c.close_time+1:c.close for c in bars}
        ev = defaultdict(list)
        missing = 0
        prev = bars[0].open_time
        for row in rates:
            t = int(row["fundingTime"])
            if t < prev and t < bars[0].open_time:
                continue
            if not prev <= t < end or t-prev > 9*3600000 or row["symbol"] != symbol:
                raise ValueError("funding gap "+symbol)
            prev = t
            bar = t//BAR*BAR
            mark = row.get("markPrice")
            if not mark or D(mark) == 0:
                if bar not in previous:
                    continue
                mark = previous[bar]
                missing += 1
            ev[bar].append((t,D(row["fundingRate"]),D(mark)))
        if end-prev>9*3600000:
            raise ValueError("incomplete funding "+symbol)
        data[symbol], events[symbol] = bars, ev
        sources.append([symbol,utc(bars[0].open_time),len(bars),sum(map(len,ev.values())),missing,h1,h2])
    return data, events, sources


def drawdown(curve):
    peak = worst = D(0)
    for x in curve:
        peak = max(peak,x)
        worst = max(worst,peak-x)
    return worst


def metrics(rows):
    vals = [t["net_r"] for t in rows]
    n = len(vals)
    gains = sum((v for v in vals if v>0), D(0))
    losses = -sum((v for v in vals if v<0), D(0))
    return (n, sum(vals,D(0)), sum(vals,D(0))/n if n else D(0),
            gains/losses if losses else D("Infinity") if gains else D(0))


def evaluate(rows, curve, criteria):
    from itertools import accumulate
    n, net, avg, pf = metrics(rows)
    sides = {d: metrics([r for r in rows if r["direction"] == d]) for d in ("LONG","SHORT")}
    years = {y: metrics([r for r in rows if utc(r["entry_ms"])[:4] == str(y)]) for y in range(2023,2027)}
    dd = max(drawdown(curve),drawdown(accumulate(r["net_r"] for r in rows)))
    positive = sum(years[y][1]>0 for y in (2024,2025,2026))
    complete = sum(years[y][1]>0 for y in (2024,2025))
    checks = [
        ("Сделок ≥ 150", n, n>=criteria["n"]),
        ("PF ≥ 1,20", f"{pf:.4f}", pf>=D(str(criteria["profit_factor"]))),
        ("Средний R ≥ 0,10",f"{avg:+.4f}",avg>=D(str(criteria["average_r"]))),
        *[(d+" ≥ 0R",f"{v[1]:+.3f}R",v[0]>0 and v[1]>=criteria["min_each_side_sum_r"]) for d,v in sides.items()],
        ("Плюсовых лет ≥ 2 из 3", f"{positive}/3, полных в плюсе {complete}",complete>=criteria["positive_years"]),
        ("Просадка ≤ 15R",f"{dd:.3f}R",dd<=criteria["max_drawdown_r"]),
    ]
    return checks, years, sides


def run(directory, output, cfg):
    raw = PROTOCOL.read_bytes().replace(b"\r\n",b"\n")
    if hashlib.sha256(raw).hexdigest()!=LOCK:
        raise ValueError("changed protocol")
    p = json.loads(raw)
    if (cfg.risk.taker_fee_bps,cfg.risk.slippage_bps,cfg.trade_management.breakeven_offset_bps,
        cfg.risk.max_entry_drift_r,cfg.risk.max_concurrent_positions) != (4,5,20,D(".35"),4):
        raise ValueError("changed execution assumptions")
    data, events, sources = market_data(directory,p)
    train = epoch(p["start_utc"])
    oos = epoch(p["oos_utc"])
    end = epoch(p["holdout_end_exclusive"])
    last = epoch(p["descriptive_end_exclusive_utc"])
    lines = ["# TREND_BREAKOUT_4H · walk-forward · 19 декабря 2026", "",
             "Протокол до запуска [JSON](trend_breakout_4h_protocol_20261219.json). SHA-256 `"+LOCK+"`.",
             "Параметры стратегии не менялись. Скользящие 6 календарных месяцев дают историю для индикаторов, "
             "далее 3 месяца независимого от подбора теста без пересечения окон. Первое полугодие 2023 и неполный "
             "IV квартал 2026 вынесены за пределы допуска. Последний период уже использовался для выбора стратегии.", "",
             "| Обучение с | Тест с | До, исключая | n | Сумма R | Средний R | PF |",
             "|---|---|---|---:|---:|---:|---:|"]
    rows, curve, offset, blocks = [], [], D(0), 0
    ledger = []
    def period(start, finish, label):
        result, equity, skipped = trend_window(data,events,cfg,start,finish)
        for t in result:
            ledger.append(dict(window=label,**t))
        return result,equity,skipped
    first,_,_ = period(train,oos,"warmup")
    for history,begin,finish in windows(p):
        batch,equity,skip = period(begin,finish,"OOS "+utc(begin))
        n,net,avg,pf = metrics(batch)
        lines.append(f"| {utc(history)} | {utc(begin)} | {utc(finish)} | {n} | {net:+.3f} | {avg:+.4f} | {pf:.3f} |")
        rows.extend(batch)
        curve.extend(offset+x for x in equity)
        offset += net
        blocks += skip
        print("completed",utc(begin),flush=True)
    extra,_,_ = period(end,last,"observed")
    checks, years, sides = evaluate(rows,curve,p["criteria"])
    approved = all(x[2] for x in checks)
    lines += ["","## Проверка допуска", "", "| Требование | Факт | Выполнено |","|---|---:|---|"]
    lines.extend(f"| {name} | {value} | {'да' if ok else 'нет'} |" for name,value,ok in checks)
    lines += ["", "**Решение — "+("кандидат в Paper" if approved else "оставить в Shadow")+".**",
              "", "| Срез | n | Сумма R | Средний R | PF |","|---|---:|---:|---:|---:|"]
    for label, (n,net,avg,pf) in [
            ("Вне подбора",metrics(rows)), *sides.items(),
            *[(str(y),v) for y,v in years.items()],
            ("I полугодие 2023, справочно", metrics(first)), ("Октябрь–19 декабря 2026, справочно",metrics(extra))]:
        lines.append(f"| {label} | {n} | {net:+.3f} | {avg:+.4f} | {pf:.3f} |")
    costs = {k:sum(r[k] for r in rows) for k in ("gross_r","fees_r","slippage_r","funding_r")}
    lines += ["",f"До расходов {costs['gross_r']:+.3f}R. Комиссии {costs['fees_r']:.3f}R, проскальзывание "
              f"{costs['slippage_r']:.3f}R, фандинг как расход {costs['funding_r']:+.3f}R. Лимит кластера отклонил {blocks} сигналов.",
              "Для 2023 в основной таблице учтено только второе полугодие, для 2026 — январь–сентябрь. "
              "В проверке двух прибыльных лет неполный 2026 год не заменяет полный год.", "",
              "## Исполнение и ограничения", "",
              "На входе известны только закрытые 4H. Канал исключает сигнальную свечу. Условия EMA и первого пробоя "
              "зеркальны. На следующем открытии переносим уровни с ограничением смещения 0,35R. За свечу максимум "
              "два входа и один на группу из correlation_groups. Приоритет задан порядком символов снимка. "
              "Одновременно до четырёх позиций, по одной на символ. Использована текущая вселенная, что создаёт смещение отбора. "
              "Это проверка чистой стратегии с лимитами, без реконструкции прежней ликвидности, прочих стратегий и всех блокировок бота.",
              "", "Комиссия 4 б.п. и проскальзывание 5 б.п. на сторону. Ставки фандинга по событиям Binance, по остатку позиции "
              "до выхода внутри свечи. При отсутствии markPrice используется последнее известное закрытие 4H. "
              "1R — плановый убыток по стопу с комиссией и проскальзыванием. Входная свеча включена. При конфликте стоп первый, "
              "при гэпе учитывается худшая цена открытия. TP1 закрывает 25% при 2R, далее безубыток 20 б.п. от исполнения "
              "и трейлинг 3 ATR в пределах стратегии со следующей свечи. Остаток закрывается при 8R либо в конце окна. "
              "Просадка — максимум по закрытым результатам и по переоценке на закрытиях 4H с расходами. Внутрисвечной "
              "траектории нет. Тиковое округление, задержки и очередность внутри 4H не моделировались.",
              "", "## Данные", "", "Публичные [свечи](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Kline-Candlestick-Data) и [фандинг](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Get-Funding-Rate-History) Binance USDⓈ-M. Срез 19.12.2026 04:00 UTC. До января 2023 только прогрев. "
              "Каждый актив доступен с начала своей непрерывной истории и после прогрева. Числа включают прогрев.",
              "", "| Инструмент | Первая 4H | Свечей | Начислений | Без markPrice |", "|---|---|---:|---:|---:|"]
    lines.extend("| "+" | ".join(map(str,s[:5]))+" |" for s in sources)
    lines += ["", "## Повторный запуск", "", "```", "python scripts/fetch_trend_data.py data",
              "python walkforward.py --trend-4h --data-dir data --output docs/trend_breakout_4h_walkforward_20261219.md",
              "```","", "Рядом с отчётом находятся журнал входов CSV и контрольные суммы исходных файлов JSON."]
    output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text("\n".join(lines)+"\n",encoding="utf-8",newline="\n")
    with output.with_suffix(".csv").open("w",encoding="utf-8",newline="") as file:
        writer = csv.DictWriter(file,fieldnames=list(ledger[0]),lineterminator="\n")
        writer.writeheader()
        writer.writerows(ledger)
    output.with_suffix(".json").write_text(json.dumps({r[0]:dict(klines_sha256=r[5],funding_sha256=r[6]) for r in sources},indent=2)+"\n",encoding="utf-8",newline="\n")
    print(checks)
    return approved
