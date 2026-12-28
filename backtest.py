"""Backtest del cruce de medias del bot. Solo usa datos públicos: no necesita claves.

    python backtest.py                                   BTC, 1h, 2 años
    python backtest.py --symbol ETH/USDT:USDT --days 365

Las medias, el filtro de tendencia, el margen, el apalancamiento y el stop salen de las
variables de main.py.
"""
import argparse
import time

import ccxt
import pandas as pd

import main as bot

DAY = 86_400_000


def download(exchange, symbol, timeframe, start, end):
    """Velas cerradas entre start y end, pedidas por tramos de 1000."""
    duration = exchange.parse_timeframe(timeframe) * 1000
    rows, since = {}, start
    while since < end:
        until = min(since + 1000 * duration, end)
        for c in exchange.fetch_ohlcv(symbol, timeframe, since=since, limit=1000,
                                      params={"until": until}):
            if start <= c[0] and c[0] + duration <= end:
                rows[c[0]] = c
        since = until
    return [rows[t] for t in sorted(rows)]


def download_funding(exchange, symbol, start, end):
    """[(momento, tasa)]. Tramos de 40 días para no pasar de 1000 registros."""
    rates, since = {}, start
    while since < end:
        until = min(since + 40 * DAY, end)
        for f in exchange.fetch_funding_rate_history(symbol, since=since, limit=1000,
                                                     params={"until": until}):
            if start <= f["timestamp"] <= end:
                rates[f["timestamp"]] = f["fundingRate"]
        since = until
    return sorted(rates.items())


def simulate(candles, funding, fee, slippage, begin=0, filtered=True):
    """Entra en la apertura siguiente al cruce; sale por stop o por cruce contrario.

    Las velas anteriores a begin solo sirven para calcular las medias.
    """
    close = pd.Series([c[4] for c in candles])
    diff = (close.rolling(bot.FAST_MA).mean() - close.rolling(bot.SLOW_MA).mean()).tolist()
    trend = bot.trend_average(candles).tolist() if filtered and bot.TREND_MA else None
    notional = bot.MARGIN_USDT * bot.LEVERAGE
    trades, position, signal, entry_ok = [], None, None, False

    def close_position(price, ts):
        side, entry, opened = position
        exit_price = price * (1 - side * slippage)
        gross = side * (exit_price / entry - 1) * notional
        fees = fee * notional * (1 + exit_price / entry)
        # Con tasa positiva los largos pagan y los cortos cobran (aprox. sobre el nocional)
        paid = sum(side * rate * notional for t, rate in funding if opened < t <= ts)
        trades.append({"ts": ts, "side": side, "net": gross - fees - paid,
                       "fees": fees, "funding": paid})

    for i, (ts, open_, high, low, last, *_) in enumerate(candles):
        if signal:  # cruce confirmado al cierre de la vela anterior
            if position and position[0] != signal:
                close_position(open_, ts)
                position = None
            if not position and entry_ok:
                position = (signal, open_ * (1 + signal * slippage), ts)
        if position and bot.STOP_LOSS_PCT:
            side, entry, _ = position
            stop = entry * (1 - side * bot.STOP_LOSS_PCT / 100)
            if (low <= stop) if side == 1 else (high >= stop):
                # Si la vela abre ya pasado el stop, se sale a la apertura (peor)
                close_position(min(open_, stop) if side == 1 else max(open_, stop), ts)
                position = None
        signal = None
        if i >= bot.SLOW_MA and ts >= begin:
            if diff[i - 1] <= 0 < diff[i]:
                signal = 1
            elif diff[i - 1] >= 0 > diff[i]:
                signal = -1
        if signal:
            side_name = "long" if signal == 1 else "short"
            entry_ok = trend is None or bot.with_trend(last, trend[i], side_name)
    if position:  # lo que quede abierto se valora al último cierre
        close_position(candles[-1][4], candles[-1][0])
    return trades


def report(title, trades):
    print(f"\n== {title} ==")
    if not trades:
        print("Sin operaciones")
        return
    equity = peak = drawdown = 0.0
    streak = worst_streak = 0
    for t in trades:
        equity += t["net"]
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
        streak = streak + 1 if t["net"] <= 0 else 0
        worst_streak = max(worst_streak, streak)
    wins = sum(t["net"] > 0 for t in trades)
    print(f"Operaciones:          {len(trades)}")
    print(f"Ganadoras:            {100 * wins / len(trades):.1f} %")
    print(f"Resultado neto:       {equity:+.2f} USDT")
    print(f"Media por operación:  {equity / len(trades):+.3f} USDT")
    print(f"  solo largos:        {sum(t['net'] for t in trades if t['side'] == 1):+.2f}")
    print(f"  solo cortos:        {sum(t['net'] for t in trades if t['side'] == -1):+.2f}")
    print(f"Comisiones pagadas:   {sum(t['fees'] for t in trades):.2f} USDT")
    print(f"Financiación neta:    {sum(t['funding'] for t in trades):+.2f} USDT (+ = pagada)")
    print(f"Peor caída:           {drawdown:.2f} USDT (entre operaciones cerradas)")
    print(f"Peor racha:           {worst_streak} pérdidas seguidas")


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbol", default="BTC/USDT:USDT")
    parser.add_argument("--timeframe", default=bot.TIMEFRAME)
    parser.add_argument("--days", type=int, default=730)
    parser.add_argument("--fee", type=float, default=0.05, help="%% por orden")
    parser.add_argument("--slippage", type=float, default=0.02, help="%% por orden")
    args = parser.parse_args()

    exchange = ccxt.bingx({"options": {"defaultType": "swap"}, "enableRateLimit": True})
    exchange.load_markets()
    end = int(time.time() * 1000)
    start = end - args.days * DAY
    print("Descargando datos...")
    duration = exchange.parse_timeframe(args.timeframe) * 1000
    warmup = max(bot.SLOW_MA, bot.TREND_MA) * duration
    history = download(exchange, args.symbol, args.timeframe, start - warmup, end)
    candles = [c for c in history if c[0] >= start]
    if len(candles) < bot.SLOW_MA + 2:
        raise SystemExit(f"Muy pocas velas: {len(candles)}")
    funding = download_funding(exchange, args.symbol, start, end)

    covered = (candles[-1][0] - candles[0][0]) / DAY
    expected = (candles[-1][0] - candles[0][0]) // duration + 1
    print(f"\n{args.symbol} {args.timeframe} | medias {bot.FAST_MA}/{bot.SLOW_MA} | "
          f"filtro {bot.filter_text()} | x{bot.LEVERAGE}, margen {bot.MARGIN_USDT:g} | "
          f"stop {bot.STOP_LOSS_PCT:g} %")
    print(f"Datos: {covered:.0f} de {args.days} días pedidos, {len(candles)} velas "
          f"({expected - len(candles)} huecos), {len(funding)} cobros de financiación")
    if covered < args.days * 0.95 or not funding:
        print("AVISO: datos incompletos; el resultado no cubre todo lo pedido.")

    costs = args.fee / 100, args.slippage / 100
    trades = simulate(history, funding, *costs, begin=start)
    middle = (candles[0][0] + candles[-1][0]) / 2
    report("Todo el periodo", trades)
    report("Primera mitad", [t for t in trades if t["ts"] <= middle])
    report("Segunda mitad", [t for t in trades if t["ts"] > middle])
    if bot.TREND_MA:
        report("Comparación: sin filtro de tendencia",
               simulate(history, funding, *costs, begin=start, filtered=False))
    hold = (candles[-1][4] / candles[0][1] - 1) * 100
    print(f"\nReferencia: el precio se movió {hold:+.1f} % en el periodo.")
    print("Un resultado pasado positivo no garantiza ganancias futuras.")


if __name__ == "__main__":
    run()
