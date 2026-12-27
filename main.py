"""Bot de futuros perpetuos en BingX: cruce de medias con avisos a Telegram.

DRY_RUN=true                  solo señales (no necesita claves de BingX)
DRY_RUN=false, SANDBOX=true   órdenes en la demo VST de BingX
DRY_RUN=false, SANDBOX=false  órdenes con dinero real
"""
import logging
import os
import sys
import time

import ccxt
import pandas as pd
import requests

logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                    format="%(asctime)s %(levelname)s %(message)s")


def env_flag(name: str) -> bool:
    """Activado salvo que ponga 'false': así una errata nunca activa el modo real."""
    return os.getenv(name, "true").strip().lower() != "false"


TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
BINGX_API_KEY = os.getenv("BINGX_API_KEY")
BINGX_API_SECRET = os.getenv("BINGX_API_SECRET")

SYMBOL = os.getenv("SYMBOL", "BTC/USDT:USDT")
TIMEFRAME = os.getenv("TIMEFRAME", "1h")
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "60"))
FAST_MA = int(os.getenv("FAST_MA", "20"))
SLOW_MA = int(os.getenv("SLOW_MA", "50"))
LEVERAGE = int(os.getenv("LEVERAGE", "5"))
MARGIN_USDT = float(os.getenv("MARGIN_USDT", "20"))
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "3"))  # % del precio; 0 = sin stop
SANDBOX = env_flag("SANDBOX")
DRY_RUN = env_flag("DRY_RUN")


def check_config():
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("Faltan TELEGRAM_TOKEN o TELEGRAM_CHAT_ID")
    if not DRY_RUN and not (BINGX_API_KEY and BINGX_API_SECRET):
        raise RuntimeError("Con DRY_RUN=false hacen falta las claves de BingX")
    if not 0 < FAST_MA < SLOW_MA:
        raise RuntimeError("FAST_MA debe ser menor que SLOW_MA")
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
    if not exchange.market(SYMBOL).get("linear"):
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


def closed_candles(exchange):
    """Solo velas cerradas: la vela en curso puede dar cruces que luego desaparecen."""
    candles = exchange.fetch_ohlcv(SYMBOL, TIMEFRAME, limit=SLOW_MA + 5)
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


def trade(exchange, signal):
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
    open_position(exchange, signal)


def process(exchange, last_seen):
    """Revisa la última vela cerrada y devuelve su marca de tiempo."""
    candles = closed_candles(exchange)
    ts, price = candles[-1][0], candles[-1][4]
    if ts <= last_seen:
        return last_seen, None
    return ts, (get_signal(candles), price)


def main():
    check_config()
    mode = "SOLO SEÑALES" if DRY_RUN else ("DEMO (VST)" if SANDBOX else "ÓRDENES REALES")
    exchange = build_exchange()
    if not DRY_RUN:
        prepare_account(exchange)

    # La vela ya cerrada al arrancar se da por vista: un reinicio no repite órdenes
    candles = closed_candles(exchange)
    last_seen = candles[-1][0]
    fast, slow = moving_averages(candles)
    trend = "alcista" if fast.iloc[-1] > slow.iloc[-1] else "bajista"
    send_telegram(f"🤖 Bot BingX iniciado\nPar: {SYMBOL} ({TIMEFRAME})\nModo: {mode}\n"
                  f"Tendencia actual: {trend}\nEsperando el próximo cruce.")
    logging.info("Bot iniciado | %s | %s | %s", SYMBOL, TIMEFRAME, mode)

    last_error = None
    while True:
        time.sleep(CHECK_INTERVAL)
        try:
            last_seen, result = process(exchange, last_seen)
            if result and result[0]:
                signal, price = result
                emoji = "🟢" if signal == "long" else "🔴"
                send_telegram(f"{emoji} SEÑAL {signal.upper()}\n"
                              f"Par: {SYMBOL} ({TIMEFRAME})\nCierre: {price}")
                if not DRY_RUN:
                    trade(exchange, signal)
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
