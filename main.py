"""Bot de futuros perpetuos en BingX: cruce de medias con avisos a Telegram.

DRY_RUN=true                  solo señales (no necesita claves de BingX)
DRY_RUN=false, SANDBOX=true   órdenes en la demo VST de BingX
DRY_RUN=false, SANDBOX=false  órdenes con dinero real

SYMBOL=ALL revisa todos los perpetuos USDT (solo señales)

Solo se entra a favor de la media de tendencia (TREND_MA). El cruce contrario
cierra la posición aunque vaya contra la tendencia.
"""
import logging
import os
import re
import sys
import time

import ccxt
import pandas as pd
import requests

logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                    format="%(asctime)s %(levelname)s %(message)s")


def env(name: str, default: str = "") -> str:
    """Una variable vacía o con solo espacios cuenta como no definida."""
    return os.getenv(name, "").strip() or default


def env_flag(name: str) -> bool:
    """Activado salvo que ponga 'false': así una errata nunca activa el modo real."""
    return env(name, "true").lower() != "false"


TELEGRAM_TOKEN = env("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = env("TELEGRAM_CHAT_ID")
BINGX_API_KEY = env("BINGX_API_KEY")
BINGX_API_SECRET = env("BINGX_API_SECRET")

SYMBOL = env("SYMBOL", "BTC/USDT:USDT")
TIMEFRAME = env("TIMEFRAME", "4h")
CHECK_INTERVAL = int(env("CHECK_INTERVAL", "60"))
FAST_MA = int(env("FAST_MA", "20"))
SLOW_MA = int(env("SLOW_MA", "50"))
TREND_MA = int(env("TREND_MA", "200"))  # largos solo por encima, cortos por debajo; 0 = sin filtro
MAX_SIGNALS = int(env("MAX_SIGNALS", "5"))  # SYMBOL=ALL: mejores señales por vela; 0 = todas
MIN_VOLUME_24H = float(env("MIN_VOLUME_24H", "10000000"))  # SYMBOL=ALL: en USDT; 0 = sin mínimo
CANDLES = max(SLOW_MA, TREND_MA) + 100  # margen para que el ATR se estabilice
LEVERAGE = int(env("LEVERAGE", "5"))
MARGIN_USDT = float(env("MARGIN_USDT", "20"))
STOP_LOSS_PCT = float(env("STOP_LOSS_PCT", "3"))  # % del precio; 0 = sin stop
SANDBOX = env_flag("SANDBOX")
DRY_RUN = env_flag("DRY_RUN")
SCAN_ALL = SYMBOL.upper() == "ALL"
REFERENCE = "BTC/USDT:USDT"  # marca cuándo ha cerrado una vela nueva
# Acciones, materias primas y divisas (NCSK..., NCFX...): cierran en fin de semana
NOT_CRYPTO = re.compile(r"NC[A-Z]{2}\w*2[A-Z]{3}-")


def check_config():
    if SCAN_ALL and not DRY_RUN:
        raise RuntimeError("SYMBOL=ALL es solo para señales: pon DRY_RUN=true")
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("Faltan TELEGRAM_TOKEN o TELEGRAM_CHAT_ID")
    if not DRY_RUN and not (BINGX_API_KEY and BINGX_API_SECRET):
        raise RuntimeError("Con DRY_RUN=false hacen falta las claves de BingX")
    if not 0 < FAST_MA < SLOW_MA:
        raise RuntimeError("FAST_MA debe ser menor que SLOW_MA")
    if not 0 <= TREND_MA <= 1000:
        raise RuntimeError("TREND_MA debe estar entre 0 y 1000")
    if MAX_SIGNALS < 0 or MIN_VOLUME_24H < 0:
        raise RuntimeError("MAX_SIGNALS y MIN_VOLUME_24H no pueden ser negativos")
    if LEVERAGE < 1 or MARGIN_USDT <= 0:
        raise RuntimeError("LEVERAGE y MARGIN_USDT deben ser positivos")
    if not 0 <= STOP_LOSS_PCT < 100 / LEVERAGE:
        raise RuntimeError(f"STOP_LOSS_PCT debe ser menor que {100 / LEVERAGE:g} con x{LEVERAGE}")


def send_telegram(text: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            data={"chat_id": TELEGRAM_CHAT_ID, "text": text[:4000]},
            timeout=15,
        )
        if not r.ok:
            logging.error("Telegram respondió %s: %s", r.status_code, r.text)
    except requests.RequestException as e:
        # No registrar la excepción completa: incluye la URL con el token
        logging.error("No se pudo contactar con Telegram (%s)", type(e).__name__)


def build_exchange():
    config = {"options": {"defaultType": "swap"}, "enableRateLimit": True}
    if not DRY_RUN:
        config.update(apiKey=BINGX_API_KEY, secret=BINGX_API_SECRET)
    exchange = ccxt.bingx(config)
    # Las señales usan el mercado real; la demo solo se usa para enviar órdenes
    if SANDBOX and not DRY_RUN:
        exchange.set_sandbox_mode(True)
    exchange.load_markets()
    if not SCAN_ALL and not exchange.market(SYMBOL).get("linear"):
        raise RuntimeError("SYMBOL debe ser un perpetuo USDT, p. ej. BTC/USDT:USDT")
    return exchange


def prepare_account(exchange):
    if not exchange.fetch_position_mode(SYMBOL)["hedged"]:
        raise RuntimeError("Activa el modo cobertura (Hedge Mode) en los futuros de BingX")
    try:
        exchange.set_margin_mode("isolated", SYMBOL)
    except ccxt.BaseError as e:
        logging.warning("No se pudo fijar el margen aislado: %s", e)
    for side in ("LONG", "SHORT"):
        exchange.set_leverage(LEVERAGE, SYMBOL, {"side": side})


def fetch_candles(exchange, symbol):
    """Si BingX bloquea la consulta (109429), espera lo que pide y reintenta una vez."""
    try:
        return exchange.fetch_ohlcv(symbol, TIMEFRAME, limit=CANDLES)
    except ccxt.BaseError as e:
        block = re.search(r"109429.*retry after time:\s*(\d+)", str(e), re.S)
        if not block:
            raise
        wait = max(0, int(block[1]) - exchange.milliseconds()) / 1000 + 5
        logging.warning("BingX ha bloqueado las velas; reintento en %.0f s", wait)
        time.sleep(wait)
        return exchange.fetch_ohlcv(symbol, TIMEFRAME, limit=CANDLES)


def closed_candles(exchange, symbol=SYMBOL):
    """Solo velas cerradas: la vela en curso puede dar cruces que luego desaparecen."""
    candles = fetch_candles(exchange, symbol)
    duration = exchange.parse_timeframe(TIMEFRAME) * 1000
    now = exchange.milliseconds()
    closed = [c for c in candles if c[0] + duration <= now]
    if len(closed) < SLOW_MA + 1:
        raise RuntimeError(f"BingX solo ha devuelto {len(closed)} velas cerradas")
    return closed


def moving_averages(candles):
    close = pd.Series([c[4] for c in candles])
    return close.rolling(FAST_MA).mean(), close.rolling(SLOW_MA).mean()


def get_signal(candles):
    fast, slow = moving_averages(candles)
    before = fast.iloc[-2] - slow.iloc[-2]
    now = fast.iloc[-1] - slow.iloc[-1]
    if before <= 0 < now:
        return "long"
    if before >= 0 > now:
        return "short"
    return None


def trend_average(candles):
    return pd.Series([c[4] for c in candles]).rolling(TREND_MA).mean()


def with_trend(close, average, signal):
    """¿El cruce va a favor de la tendencia? Sin historial suficiente (NaN), no."""
    return bool(close > average if signal == "long" else close < average)


def is_entry(candles, signal):
    return not TREND_MA or with_trend(candles[-1][4], trend_average(candles).iloc[-1], signal)


def trend_distance(candles):
    """Cuántos ATR separan el cierre de la media de tendencia. Menos = cruce más temprano."""
    high, low, close = (pd.Series([c[i] for c in candles]) for i in (2, 3, 4))
    previous = close.shift()
    ranges = pd.concat([high - low, (high - previous).abs(), (low - previous).abs()], axis=1)
    atr = ranges.max(axis=1).ewm(alpha=1 / 14, adjust=False).mean().iloc[-1]
    gap = abs(close.iloc[-1] - trend_average(candles).iloc[-1])
    return float(gap / atr) if atr > 0 else float("inf")


def open_positions(exchange):
    """{'long': cantidad, 'short': cantidad}. Si la consulta falla, no se opera."""
    positions = {}
    for p in exchange.fetch_positions([SYMBOL]):
        size = abs(float(p.get("contracts") or 0))
        if size:
            positions[p["side"]] = size
    return positions


def close_position(exchange, side, amount):
    order_side = "sell" if side == "long" else "buy"
    exchange.create_order(SYMBOL, "market", order_side, amount, None,
                          {"hedged": True, "reduceOnly": True})
    send_telegram(f"🔵 Posición {side.upper()} cerrada\nPar: {SYMBOL}")


def open_position(exchange, side):
    exchange.set_leverage(LEVERAGE, SYMBOL, {"side": side.upper()})
    price = float(exchange.fetch_ticker(SYMBOL)["last"])
    amount = float(exchange.amount_to_precision(SYMBOL, MARGIN_USDT * LEVERAGE / price))
    params = {"hedged": True}
    stop_text = "sin stop loss"
    if STOP_LOSS_PCT:
        direction = -1 if side == "long" else 1
        stop = float(exchange.price_to_precision(
            SYMBOL, price * (1 + direction * STOP_LOSS_PCT / 100)))
        params["stopLoss"] = {"triggerPrice": stop}
        stop_text = f"Stop loss: {stop}"
    order_side = "buy" if side == "long" else "sell"
    exchange.create_order(SYMBOL, "market", order_side, amount, None, params)
    send_telegram(f"✅ Abierto {side.upper()} x{LEVERAGE}\nPar: {SYMBOL}\n"
                  f"Cantidad: {amount}\nPrecio aprox.: {price}\n{stop_text}")


def trade(exchange, signal, entry):
    """Cierra la posición contraria; abre la nueva solo si el cruce es una entrada."""
    positions = open_positions(exchange)
    opposite = "short" if signal == "long" else "long"
    if opposite in positions:
        # Si el cierre falla, lanza error y no se abre la contraria
        close_position(exchange, opposite, positions[opposite])
    if signal in positions:
        return
    try:
        exchange.cancel_all_orders(SYMBOL)  # stops huérfanos de la operación anterior
    except ccxt.BaseError as e:
        logging.warning("No se pudieron cancelar órdenes pendientes: %s", e)
    if entry:
        open_position(exchange, signal)


def process(exchange, last_seen):
    """Revisa la última vela cerrada y devuelve su marca de tiempo."""
    candles = closed_candles(exchange)
    ts, price = candles[-1][0], candles[-1][4]
    if ts <= last_seen:
        return last_seen, None
    signal = get_signal(candles)
    return ts, (signal, price, bool(signal) and is_entry(candles, signal))


def all_symbols(exchange):
    exchange.load_markets(True)  # incluye las monedas nuevas
    return sorted(m["symbol"] for m in exchange.markets.values()
                  if m.get("swap") and m.get("linear") and m.get("quote") == "USDT"
                  and m.get("active") and str(m["info"].get("status")) == "1"
                  and not NOT_CRYPTO.match(m["id"]))


def send_lines(title, lines):
    """Agrupa las señales en mensajes que quepan en Telegram."""
    for i in range(0, len(lines), 40):
        send_telegram(title + "\n" + "\n".join(lines[i:i + 40]))
        time.sleep(1)


def liquid_symbols(exchange):
    """(pares con volumen suficiente, volumen de 24 h en USDT de cada par)."""
    symbols = all_symbols(exchange)
    tickers = exchange.fetch_tickers()
    volume = {s: float(tickers.get(s, {}).get("quoteVolume") or 0) for s in symbols}
    liquid = [s for s in symbols if volume[s] >= MIN_VOLUME_24H]
    if not liquid:
        raise RuntimeError("Ningún par supera MIN_VOLUME_24H")
    return liquid, volume


def scan(exchange, ts):
    """Busca cruces en la vela que abrió en ts y envía los mejores."""
    symbols, volume = liquid_symbols(exchange)
    found, skipped, error = [], 0, None
    for symbol in symbols:
        try:
            candles = closed_candles(exchange, symbol)
            if candles[-1][0] != ts:
                skipped += 1
                continue
            signal = get_signal(candles)
            if signal and is_entry(candles, signal):
                distance = trend_distance(candles) if TREND_MA else 0.0
                found.append((distance, -volume[symbol], symbol, signal, candles[-1][4]))
        except ccxt.BaseError as e:  # un par con fallos no detiene el resto
            skipped += 1
            error = error or f"{symbol}: {str(e)[:250]}"
        except Exception:  # p. ej. moneda nueva con poco historial
            skipped += 1
    if error:
        logging.warning("Error de BingX en algún par, p. ej. %s", error)
    logging.info("Revisados %d pares | %d señales | %d omitidos",
                 len(symbols) - skipped, len(found), skipped)
    if skipped == len(symbols):
        raise RuntimeError("No se pudo revisar ningún par")

    # Primero las más cercanas a la media de tendencia; a igualdad, las de más volumen
    best = sorted(found)[:MAX_SIGNALS or None]
    lines = []
    for distance, negative_volume, symbol, signal, price in best:
        emoji = "🟢" if signal == "long" else "🔴"
        detail = f"a {distance:.1f} ATR de la SMA{TREND_MA} | " if TREND_MA else ""
        lines.append(f"{emoji} {signal.upper()} {symbol.split(':')[0]}: {price}\n"
                     f"     {detail}vol. 24h {-negative_volume / 1e6:.0f} M")
    send_lines(f"📊 Mejores cruces ({TIMEFRAME}): {len(best)} de {len(found)}", lines)


def filter_text():
    return f"SMA{TREND_MA}" if TREND_MA else "sin filtro"


def run_scanner(exchange):
    last_seen = closed_candles(exchange, REFERENCE)[-1][0]
    total = len(liquid_symbols(exchange)[0])
    send_telegram(f"🤖 Bot BingX iniciado\nPares: {total} ({TIMEFRAME})\n"
                  f"Filtro de tendencia: {filter_text()}\n"
                  f"Modo: SOLO SEÑALES\nEsperando el cierre de la próxima vela.")
    logging.info("Bot iniciado | %d pares | %s", total, TIMEFRAME)
    last_error = None
    while True:
        time.sleep(CHECK_INTERVAL)
        try:
            ts = closed_candles(exchange, REFERENCE)[-1][0]
            if ts > last_seen:
                scan(exchange, ts)
                last_seen = ts
            last_error = None
        except Exception as e:
            logging.exception("Error en el escaneo")
            if type(e).__name__ != last_error:
                last_error = type(e).__name__
                send_telegram(f"⚠️ Error en el escaneo\n{last_error}: {str(e)[:300]}")


def main():
    check_config()
    mode = "SOLO SEÑALES" if DRY_RUN else ("DEMO (VST)" if SANDBOX else "ÓRDENES REALES")
    exchange = build_exchange()
    if SCAN_ALL:
        run_scanner(exchange)
    if not DRY_RUN:
        prepare_account(exchange)

    # La vela ya cerrada al arrancar se da por vista: un reinicio no repite órdenes
    candles = closed_candles(exchange)
    last_seen = candles[-1][0]
    fast, slow = moving_averages(candles)
    trend = "alcista" if fast.iloc[-1] > slow.iloc[-1] else "bajista"
    send_telegram(f"🤖 Bot BingX iniciado\nPar: {SYMBOL} ({TIMEFRAME})\nModo: {mode}\n"
                  f"Tendencia actual: {trend}\nFiltro de tendencia: {filter_text()}\n"
                  f"Esperando el próximo cruce.")
    logging.info("Bot iniciado | %s | %s | %s", SYMBOL, TIMEFRAME, mode)

    last_error = None
    while True:
        time.sleep(CHECK_INTERVAL)
        try:
            last_seen, result = process(exchange, last_seen)
            if result and result[0]:
                signal, price, entry = result
                if entry:
                    emoji = "🟢" if signal == "long" else "🔴"
                    title = f"{emoji} SEÑAL {signal.upper()}"
                else:  # no abre nada, pero sigue siendo la salida de la posición contraria
                    other = "SHORT" if signal == "long" else "LONG"
                    title = f"⚪ Cruce contra tendencia: solo salida de {other}"
                send_telegram(f"{title}\nPar: {SYMBOL} ({TIMEFRAME})\nCierre: {price}")
                if not DRY_RUN:
                    trade(exchange, signal, entry)
            last_error = None
        except Exception as e:
            logging.exception("Error en el ciclo")
            if type(e).__name__ != last_error:  # evita repetir el mismo aviso cada minuto
                last_error = type(e).__name__
                send_telegram(f"⚠️ Error (las órdenes no se reintentan). Revisa BingX.\n"
                              f"{last_error}: {str(e)[:300]}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        logging.exception("El bot se ha detenido")
        send_telegram(f"⛔ Bot detenido\n{type(e).__name__}: {str(e)[:300]}")
        sys.exit(1)
